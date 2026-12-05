"""The cantastorie-worker service in the Render Blueprint (task 3.2).

The worker runs the story workflow from the web's image. It deploys only
through CI, holds its secrets as dashboard values (sync: false), and holds no
Clerk key, so it can never approve or publish. Render documents no Blueprint
key that leaves one service out of preview environments, so a preview copy of
the worker is made inert instead: it gets the in-process engine and blank
Temporal secrets, and refuses to start.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from src.config import Settings
from src.workshop import worker as worker_module

BLUEPRINT = Path(__file__).resolve().parents[1] / "render.yaml"
SECRETS = {
    "OPENROUTER_API_KEY",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "SENTRY_DSN",
    "TEMPORAL_ADDRESS",
    "TEMPORAL_NAMESPACE",
    "TEMPORAL_API_KEY",
    "TEMPORAL_PAYLOAD_KEY",
}


def _service(name: str) -> dict[str, Any]:
    services = yaml.safe_load(BLUEPRINT.read_text())["services"]
    (service,) = [s for s in services if s["name"] == name]
    return service


def _env(name: str) -> dict[str, dict[str, Any]]:
    return {e["key"]: e for e in _service(name)["envVars"]}


def test_the_worker_is_a_docker_background_worker_beside_the_web() -> None:
    worker = _service("cantastorie-worker")
    assert worker["type"] == "worker"
    assert worker["runtime"] == "docker"
    assert worker["plan"] == "starter"
    assert worker["region"] == "frankfurt"
    assert worker["branch"] == "main"
    assert worker["autoDeploy"] is False
    assert worker["dockerCommand"] == "python -m src.workshop.worker"


def test_the_worker_runs_the_temporal_engine_on_the_webs_queue() -> None:
    worker, web = _env("cantastorie-worker"), _env("cantastorie")
    assert worker["PIPELINE_ENGINE"]["value"] == "temporal"
    assert worker["TEMPORAL_TASK_QUEUE"]["value"] == web["TEMPORAL_TASK_QUEUE"]["value"]


@pytest.mark.parametrize("name", ["cantastorie", "cantastorie-worker"])
def test_secrets_are_dashboard_values_never_in_the_blueprint(name: str) -> None:
    env = _env(name)
    for key in SECRETS:
        assert env[key].get("sync") is False, f"{name} {key}"
        assert "value" not in env[key], f"{name} {key}"


def test_the_worker_holds_no_clerk_key_so_it_cannot_approve() -> None:
    assert not [key for key in _env("cantastorie-worker") if key.startswith("CLERK_")]


def test_the_web_engine_is_a_dashboard_switch_that_defaults_in_process() -> None:
    engine = _env("cantastorie")["PIPELINE_ENGINE"]
    assert engine.get("sync") is False
    assert engine["previewValue"] == "inprocess"
    assert Settings(_env_file=None).pipeline_engine == "inprocess"  # type: ignore[call-arg]


def test_a_preview_copy_of_the_worker_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Production values underneath, so the preview overrides must win.
    monkeypatch.setenv("TEMPORAL_ADDRESS", "cantastorie.abc12.tmprl.cloud:7233")
    monkeypatch.setenv("TEMPORAL_NAMESPACE", "cantastorie.abc12")
    monkeypatch.setenv("R2_PENDING_BUCKET", "cantastorie-pending")
    for key, entry in _env("cantastorie-worker").items():
        if "previewValue" in entry:
            monkeypatch.setenv(key, str(entry["previewValue"]))
        elif "value" in entry:
            monkeypatch.setenv(key, str(entry["value"]))
    monkeypatch.setenv("CONTENT_DIR", str(tmp_path))
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.temporal_api_key.get_secret_value() == ""
    assert settings.r2_endpoint_url == ""

    async def run(_: Settings) -> None:
        raise AssertionError("a preview worker must not start")

    monkeypatch.setattr(worker_module, "run", run)
    with pytest.raises(SystemExit):
        worker_module.main(settings)
