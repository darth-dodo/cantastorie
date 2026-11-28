"""Replay recorded histories (move-pipeline-to-temporal task 2.10).

A change to StoryRunWorkflow that would break a run already open fails here
with a non-determinism error, before it ships. Two histories are replayed: a
committed one (``histories/``, recorded with the fixed test-only payload key
in harness.py) and one recorded fresh in this run with a revise and a redraw.

To re-record the committed history after an intended change guarded by
``workflow.patched``, run this file with ``CANTASTORIE_RECORD_HISTORY=1``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from src.workshop.records import StoryRequest
from src.workshop.temporal.client import data_converter
from src.workshop.temporal.sandbox import WORKFLOW_RUNNER
from src.workshop.temporal.workflow import StoryRunWorkflow
from tests.workshop.temporal.fakes import (
    CountingTransport,
    Fakes,
    OutputModel,
    image_report,
    redrawing_image_handler,
    safety_report,
)
from tests.workshop.temporal.harness import TEST_PAYLOAD_KEY, env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

COMMITTED = Path(__file__).parent / "histories" / "story_run_it_linear.json"
COMMITTED_RUN_ID = "5eed0000000000000000000000000001"


def _replay(history: WorkflowHistory, loop: asyncio.AbstractEventLoop) -> None:  # noqa: F811
    replayer = Replayer(
        workflows=[StoryRunWorkflow],
        workflow_runner=WORKFLOW_RUNNER,
        data_converter=data_converter(TEST_PAYLOAD_KEY),
    )
    loop.run_until_complete(replayer.replay_workflow(history))


@pytest.fixture
def recorded(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> WorkflowHistory:
    """A run that revises once and redraws once, recorded now."""
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="it"))
    fakes = Fakes(
        safety=OutputModel(safety_report(failing=("no_romance",)), safety_report()),
        judge=OutputModel(image_report(failing=("calm",)), image_report()),
        images=CountingTransport(redrawing_image_handler()),
    )
    outcome = loop.run_until_complete(bench.run(run, fakes))
    assert outcome.failure is None
    assert "revise" in outcome.scheduled and outcome.scheduled.count("illustrate") == 2
    return loop.run_until_complete(outcome.handle.fetch_history())


def test_a_history_recorded_now_with_a_revise_and_a_redraw_replays(
    recorded: WorkflowHistory,
    loop: asyncio.AbstractEventLoop,  # noqa: F811
) -> None:
    _replay(recorded, loop)


def test_the_committed_history_replays(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    if os.environ.get("CANTASTORIE_RECORD_HISTORY") == "1":
        bench = harness(env, tmp_path, s3)
        run = bench.submit(
            StoryRequest(theme="the_sleepy_sea", language="it"), run_id=COMMITTED_RUN_ID
        )
        outcome = loop.run_until_complete(bench.run(run, Fakes()))
        assert outcome.failure is None
        history = loop.run_until_complete(outcome.handle.fetch_history())
        COMMITTED.parent.mkdir(exist_ok=True)
        COMMITTED.write_text(history.to_json() + "\n")
    history = WorkflowHistory.from_json(f"story-run-{COMMITTED_RUN_ID}", COMMITTED.read_text())
    assert len(history.events) > 20
    _replay(history, loop)
