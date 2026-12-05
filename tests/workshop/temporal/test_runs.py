"""Starting and describing a run's workflow from the web (task group 4).

Against the local time-skipping test server, with the app's client (codec on):
a second start for the same run is treated as success and starts nothing
(design decision 4), and a workflow closed without updating its record is
named by how it closed (decision 7). No worker runs here, so a started run
stays queued on the server, as with a worker that is down.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from temporalio.client import WorkflowExecutionStatus

from src.workshop.records import StoryRequest
from src.workshop.temporal.runs import NO_WORKFLOW, TemporalRuns
from src.workshop.temporal.workflow import workflow_id
from tests.workshop.temporal.harness import (  # noqa: F401
    FAMILY_TOKEN,
    Harness,
    env,
    harness,
    loop,
    s3,
)

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

REQUEST = StoryRequest(theme="the_sleepy_sea", language="en", premise="Lucy and the moon")


async def _runs(bench: Harness) -> TemporalRuns:
    settings = bench.settings.model_copy(update={"temporal_task_queue": bench.task_queue})
    return TemporalRuns(settings, client=await bench.client())


def test_a_second_start_for_the_same_run_is_success_and_starts_nothing(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    tmp_path: Path,
    s3: S3Client,  # noqa: F811
) -> None:
    bench = harness(env, tmp_path, s3)
    record = bench.store.load(FAMILY_TOKEN, bench.submit(REQUEST).run_id)
    assert record is not None

    async def start_twice() -> tuple[str, str, WorkflowExecutionStatus | None]:
        runs = await _runs(bench)
        handle = env.client.get_workflow_handle(workflow_id(record.id))
        await runs.start(record)
        first = await handle.describe()
        await runs.start(record)  # a second web instance, or a double submit
        second = await handle.describe()
        await handle.terminate()
        return first.run_id, second.run_id, second.status

    first_run, second_run, status = loop.run_until_complete(start_twice())

    assert first_run == second_run
    assert status == WorkflowExecutionStatus.RUNNING


def test_closed_reason_names_a_workflow_that_closed_without_staging(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    tmp_path: Path,
    s3: S3Client,  # noqa: F811
) -> None:
    bench = harness(env, tmp_path, s3)
    record = bench.store.load(FAMILY_TOKEN, bench.submit(REQUEST).run_id)
    assert record is not None

    async def describe_before_and_after_terminate() -> tuple[str | None, str | None]:
        runs = await _runs(bench)
        await runs.start(record)
        live = await runs.closed_reason(record.id)
        await env.client.get_workflow_handle(workflow_id(record.id)).terminate()
        return live, await runs.closed_reason(record.id)

    live, closed = loop.run_until_complete(describe_before_and_after_terminate())

    assert live is None
    assert closed == "terminated"


def test_closed_reason_names_a_run_with_no_workflow(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    tmp_path: Path,
    s3: S3Client,  # noqa: F811
) -> None:
    # The web died between saving the record and starting its workflow.
    bench = harness(env, tmp_path, s3)
    record = bench.store.load(FAMILY_TOKEN, bench.submit(REQUEST).run_id)
    assert record is not None

    async def describe() -> str | None:
        return await (await _runs(bench)).closed_reason(record.id)

    assert loop.run_until_complete(describe()) == NO_WORKFLOW
