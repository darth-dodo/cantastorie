"""No child or family data in clear in the engine (move-pipeline-to-temporal task 2.9).

The recorded history of a run with a premise holds neither the premise nor the
family token in clear: every input, result and failure is AES-GCM ciphertext.
The workflow id is derived from the random run id alone.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING

import pytest

from src.workshop.records import StoryRequest
from src.workshop.temporal.codec import ENCRYPTED_ENCODING
from tests.workshop.temporal.fakes import Fakes, OutputModel, safety_report
from tests.workshop.temporal.harness import FAMILY_TOKEN, env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

PREMISE = "Una volpe di nome Lucia trova una chiave dorata nel bosco"


def _encodings(node: object) -> list[str]:
    """Every payload encoding in a history's JSON form."""
    found: list[str] = []
    if isinstance(node, dict):
        metadata = node.get("metadata")
        if isinstance(metadata, dict) and "encoding" in metadata:
            found.append(str(metadata["encoding"]))
        for value in node.values():
            found.extend(_encodings(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_encodings(value))
    return found


@pytest.mark.parametrize("rejected", [False, True])
def test_a_run_history_holds_no_premise_or_family_token_in_clear(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
    rejected: bool,
) -> None:
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="it", premise=PREMISE))
    # A rejected run also carries failure messages that quote the story.
    fakes = (
        Fakes(safety=OutputModel(safety_report(failing=("no_romance",)))) if rejected else Fakes()
    )
    outcome = loop.run_until_complete(bench.run(run, fakes))
    assert (outcome.failure is not None) is rejected

    history = loop.run_until_complete(outcome.handle.fetch_history())
    raw = history.to_json()
    for secret in (PREMISE, "Lucia", FAMILY_TOKEN, "volpe", "The water sings"):
        assert secret not in raw
    encodings = _encodings(json.loads(raw))
    assert encodings
    assert set(encodings) == {base64.b64encode(ENCRYPTED_ENCODING).decode()}


def test_the_workflow_id_is_the_run_id_alone(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="en", premise=PREMISE))
    outcome = loop.run_until_complete(bench.run(run, Fakes()))
    assert outcome.handle.id == f"story-run-{run.run_id}"
    assert FAMILY_TOKEN not in outcome.handle.id
