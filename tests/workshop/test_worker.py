"""The worker process (move-pipeline-to-temporal task 3.1).

``python -m src.workshop.worker`` connects with the app's client (codec and
Pydantic converter on), and runs one Worker on TEMPORAL_TASK_QUEUE with the
story workflow, the step activities, one activity at a time on a one-thread
executor, and the shared sandbox runner. It starts logging and Sentry the way
the web does, and refuses to start without the engine settings.
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import SecretStr

from src.config import Settings
from src.workshop import worker as worker_module
from src.workshop.temporal.activities import StoryActivities
from src.workshop.temporal.sandbox import WORKFLOW_RUNNER
from src.workshop.temporal.workflow import StoryRunWorkflow
from tests.workshop.temporal.fakes import settings as base_settings

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD_KEY = base64.b64encode(b"k" * 32).decode()


def engine_settings(tmp_path: Path, **update: Any) -> Settings:
    return base_settings(tmp_path).model_copy(
        update={
            "pipeline_engine": "temporal",
            "temporal_address": "example.tmprl.cloud:7233",
            "temporal_namespace": "cantastorie.abc12",
            "temporal_api_key": SecretStr("key"),
            "temporal_payload_key": SecretStr(PAYLOAD_KEY),
            **update,
        }
    )


class RecordedWorker:
    instances: ClassVar[list[RecordedWorker]] = []

    def __init__(self, client: object, **kwargs: Any) -> None:
        self.client = client
        self.kwargs = kwargs
        self.ran = False
        RecordedWorker.instances.append(self)

    async def run(self) -> None:
        self.ran = True


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[RecordedWorker]:
    RecordedWorker.instances = []
    monkeypatch.setattr(worker_module, "Worker", RecordedWorker)
    return RecordedWorker.instances


def test_the_task_queue_defaults_to_story_runs() -> None:
    assert Settings(_env_file=None).temporal_task_queue == "story-runs"  # type: ignore[call-arg]


def test_run_builds_one_worker_on_the_task_queue_with_the_app_client(
    monkeypatch: pytest.MonkeyPatch, recorded: list[RecordedWorker], tmp_path: Path
) -> None:
    settings = engine_settings(tmp_path, temporal_task_queue="story-runs-test")
    client = object()
    connected: list[Settings] = []

    async def connect(given: Settings) -> object:
        connected.append(given)
        return client

    monkeypatch.setattr(worker_module, "connect", connect)
    asyncio.run(worker_module.run(settings))

    assert connected == [settings]
    (worker,) = recorded
    assert worker.ran
    assert worker.client is client
    kwargs = worker.kwargs
    assert kwargs["task_queue"] == "story-runs-test"
    assert kwargs["workflows"] == [StoryRunWorkflow]
    assert kwargs["max_concurrent_activities"] == 1
    assert kwargs["activity_executor"]._max_workers == 1
    assert kwargs["workflow_runner"] is WORKFLOW_RUNNER


def test_the_worker_registers_exactly_the_step_activities(
    monkeypatch: pytest.MonkeyPatch, recorded: list[RecordedWorker], tmp_path: Path
) -> None:
    settings = engine_settings(tmp_path)

    async def connect(_: Settings) -> object:
        return object()

    monkeypatch.setattr(worker_module, "connect", connect)
    asyncio.run(worker_module.run(settings))

    (worker,) = recorded
    registered = {fn.__name__ for fn in worker.kwargs["activities"]}
    expected = StoryActivities(settings, store=None, s3=object()).registered()  # type: ignore[arg-type]
    assert registered == {fn.__name__ for fn in expected}


def test_main_starts_logging_tracing_and_sentry_before_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = engine_settings(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(worker_module, "configure_logging", lambda s: calls.append("logging"))
    monkeypatch.setattr(worker_module, "init_observability", lambda s: calls.append("tracing"))
    monkeypatch.setattr(worker_module, "init_error_monitoring", lambda s: calls.append("sentry"))

    async def run(given: Settings) -> None:
        assert given is settings
        calls.append("worker")

    monkeypatch.setattr(worker_module, "run", run)
    worker_module.main(settings)
    assert calls == ["logging", "tracing", "sentry", "worker"]


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        ({"pipeline_engine": "inprocess"}, "PIPELINE_ENGINE=temporal"),
        ({"r2_pending_bucket": ""}, "R2_PENDING_BUCKET"),
    ],
)
def test_main_refuses_to_start_without_the_engine_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, update: dict[str, Any], reason: str
) -> None:
    settings = engine_settings(tmp_path, **update)

    async def run(_: Settings) -> None:
        raise AssertionError("the worker must not start")

    monkeypatch.setattr(worker_module, "run", run)
    with pytest.raises(SystemExit) as refused:
        worker_module.main(settings)
    assert reason in str(refused.value)


def test_python_dash_m_refuses_when_the_engine_is_off(tmp_path: Path) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TEMPORAL_", "PIPELINE_", "SENTRY_", "LANGSMITH_"))
    }
    env["PIPELINE_ENGINE"] = "inprocess"
    done = subprocess.run(
        [sys.executable, "-m", "src.workshop.worker"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0
    assert "PIPELINE_ENGINE=temporal" in done.stderr
