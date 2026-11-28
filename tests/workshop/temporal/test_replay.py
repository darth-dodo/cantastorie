"""Replay recorded histories (move-pipeline-to-temporal task 2.10).

A change to StoryRunWorkflow that would break a run already open fails here
with a non-determinism error, before it ships. Two committed histories
(``histories/``, recorded with the fixed test-only payload key in harness.py)
are replayed: the Italian happy path, and a run that revises once and redraws
once, so a change to either loop is caught too (review F3 on #220). A history
recorded fresh in this run is replayed as well.

To re-record the committed histories after an intended change guarded by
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

HISTORIES = Path(__file__).parent / "histories"


def _revise_and_redraw() -> Fakes:
    """A gate that fails once and an image that fails once."""
    return Fakes(
        safety=OutputModel(safety_report(failing=("no_romance",)), safety_report()),
        judge=OutputModel(image_report(failing=("calm",)), image_report()),
        images=CountingTransport(redrawing_image_handler()),
    )


# name: (run id, fakes, activities the recorded run must have scheduled)
COMMITTED = {
    "story_run_it_linear": ("5eed0000000000000000000000000001", Fakes, {"illustrate": 1}),
    "story_run_it_revise_redraw": (
        "5eed0000000000000000000000000002",
        _revise_and_redraw,
        {"revise": 1, "illustrate": 2},
    ),
}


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
    outcome = loop.run_until_complete(bench.run(run, _revise_and_redraw()))
    assert outcome.failure is None
    assert "revise" in outcome.scheduled and outcome.scheduled.count("illustrate") == 2
    return loop.run_until_complete(outcome.handle.fetch_history())


def test_a_history_recorded_now_with_a_revise_and_a_redraw_replays(
    recorded: WorkflowHistory,
    loop: asyncio.AbstractEventLoop,  # noqa: F811
) -> None:
    _replay(recorded, loop)


@pytest.mark.parametrize("name", sorted(COMMITTED))
def test_a_committed_history_replays(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
    name: str,
) -> None:
    run_id, fakes, expected = COMMITTED[name]
    path = HISTORIES / f"{name}.json"
    if os.environ.get("CANTASTORIE_RECORD_HISTORY") == "1":
        bench = harness(env, tmp_path, s3)
        run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="it"), run_id=run_id)
        outcome = loop.run_until_complete(bench.run(run, fakes()))
        assert outcome.failure is None
        history = loop.run_until_complete(outcome.handle.fetch_history())
        path.parent.mkdir(exist_ok=True)
        path.write_text(history.to_json() + "\n")
    history = WorkflowHistory.from_json(f"story-run-{run_id}", path.read_text())
    scheduled = [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.activity_task_scheduled_event_attributes.activity_type.name
    ]
    for activity_name, count in expected.items():
        assert scheduled.count(activity_name) == count, activity_name
    _replay(history, loop)
