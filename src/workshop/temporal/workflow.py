"""StoryRunWorkflow: one story run, one activity per pipeline step (ADR-012).

The workflow only sequences activities, so it stays deterministic: write,
safety, revise while the gate fails (at most MAX_REVISIONS times), narrate
pages and choice labels, illustrate and judge with at most
IMAGE_SAFETY_MAX_REGENERATIONS redraws per failing slot, assemble, the Italian
prompts, stage, and mark_staged last. The bounds and the rejections live in
the pipeline functions the activities call, shared with the in-process engine.

On a failure no retry can fix it calls mark_failed with the step's bead and
fails, so a re-queued run can start again under the same workflow id
("allow duplicate failed only") and find its cached artifacts. The run ends at
staged: nothing here publishes, and approval stays an HTTP action.

A change to the order of activities while runs are open needs
``workflow.patched``; the replay test in CI runs a recorded history.
"""

from __future__ import annotations

import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from temporalio import workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, ApplicationError

if TYPE_CHECKING:
    from temporalio.client import Client, WorkflowHandle

    from src.pipeline.models import Story

with workflow.unsafe.imports_passed_through():
    from src.pipeline.steps.revise import MAX_REVISIONS
    from src.workshop.temporal.activities import (
        AssembleInput,
        FailInput,
        IllustrateInput,
        JudgeInput,
        ReviseInput,
        RunRef,
        SafetyCheck,
        StagedInput,
        StageInput,
        StoryActivities,
        StoryStep,
    )
    from src.workshop.temporal.retries import STEP_RETRY_POLICY

WORKFLOW_EXECUTION_TIMEOUT = timedelta(hours=2)
# A provider step's start-to-close timeout is the whole run's: Temporal retries
# a StartToClose timeout whatever the retry policy says, and a step timed out
# while a request is in flight could be sent again and bill twice. With this
# bound the workflow ends before a step could time out, and a step that hangs
# is ended by its clients' own timeouts (a read timeout is never retried). A
# dead worker is found by the heartbeat timeout (RunRef.heartbeat_timeout_seconds,
# a minute by default); every provider step beats.
_PROVIDER = WORKFLOW_EXECUTION_TIMEOUT
_SHORT = timedelta(minutes=5)
_RECORD = timedelta(minutes=1)

# The bead each step activity reports for a failure, as the in-process engine
# names it (src/workshop/manager.py BEADS).
FAILED_BEADS = {
    "write": "write",
    "safety": "safety",
    "revise": "revise",
    "narrate_pages": "narrate",
    "narrate_choice_labels": "narrate",
    "illustrate": "illustrate",
    "judge_images": "illustrate",
    "assemble": "assemble",
    "narrate_prompts": "narrate",
    "stage": "assemble",
}
# Steps that call a provider: the run's timeout, and a heartbeat.
PROVIDER_STEPS = frozenset(
    {
        "write",
        "safety",
        "revise",
        "narrate_pages",
        "narrate_choice_labels",
        "illustrate",
        "judge_images",
        "narrate_prompts",
    }
)


def workflow_id(run_id: str) -> str:
    """The workflow id holds the random run id and nothing else."""
    return f"story-run-{run_id}"


async def start_story_run(
    client: Client, run: RunRef, *, task_queue: str
) -> WorkflowHandle[StoryRunWorkflow, str]:
    """Start one run's workflow; a second start for a live or finished run is refused."""
    return await client.start_workflow(
        StoryRunWorkflow.run,
        run,
        id=workflow_id(run.run_id),
        task_queue=task_queue,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        execution_timeout=WORKFLOW_EXECUTION_TIMEOUT,
    )


class StepFailed(Exception):
    """A step failed past its retries; carries the bead and the reason."""

    def __init__(self, bead: str | None, reason: str) -> None:
        super().__init__(reason)
        self.bead = bead
        self.reason = reason


def _reason(error: ActivityError) -> str:
    cause = error.cause
    if isinstance(cause, ApplicationError):
        return cause.message
    return str(cause) if cause is not None else str(error)


@workflow.defn
class StoryRunWorkflow:
    @workflow.run
    async def run(self, run: RunRef) -> str:
        self._heartbeat = timedelta(seconds=run.heartbeat_timeout_seconds)
        try:
            await self._record(StoryActivities.mark_running, run)
            prefix = await self._steps(run)
            await self._record(
                StoryActivities.mark_staged,
                StagedInput(run=run, story_id=prefix.rsplit("/", 1)[-1]),
            )
        except StepFailed as failed:
            # Best effort: if even this write fails, the record is reconciled
            # from the closed workflow on the next progress read (group 4).
            with contextlib.suppress(StepFailed):
                await self._record(
                    StoryActivities.mark_failed,
                    FailInput(run=run, error=failed.reason, failed_step=failed.bead),
                )
            raise ApplicationError(
                f"story run failed at {failed.bead or 'a record write'}", non_retryable=True
            ) from None
        return prefix

    async def _steps(self, run: RunRef) -> str:
        story: Story = await self._step(StoryActivities.write, run)
        gate = await self._step(
            StoryActivities.safety, SafetyCheck(run=run, story=story, attempt=0)
        )
        revisions = 0
        # The safety activity rejects finally once MAX_REVISIONS rewrites are spent.
        while gate.failures and revisions < MAX_REVISIONS:
            revisions += 1
            story = await self._step(
                StoryActivities.revise, ReviseInput(run=run, story=story, failures=gate.failures)
            )
            gate = await self._step(
                StoryActivities.safety, SafetyCheck(run=run, story=story, attempt=revisions)
            )

        story = await self._step(StoryActivities.narrate_pages, StoryStep(run=run, story=story))
        story = await self._step(
            StoryActivities.narrate_choice_labels, StoryStep(run=run, story=story)
        )

        # The judge activity rejects finally once a failing slot has had its redraws.
        regenerations: dict[str, int] = {}
        while True:
            illustrations = await self._step(
                StoryActivities.illustrate,
                IllustrateInput(run=run, story=story, regenerations=regenerations),
            )
            judged = await self._step(
                StoryActivities.judge_images,
                JudgeInput(
                    run=run, story=story, illustrations=illustrations, regenerations=regenerations
                ),
            )
            if judged.redraws is None:
                break
            regenerations = judged.redraws

        assembled = await self._step(
            StoryActivities.assemble,
            AssembleInput(run=run, story=story, illustrations=illustrations),
        )
        await self._step(StoryActivities.narrate_prompts, run)
        prefix: str = await self._step(
            StoryActivities.stage, StageInput(run=run, assembled=assembled)
        )
        return prefix

    async def _step(self, activity: Any, arg: Any) -> Any:
        name = activity.__name__
        provider = name in PROVIDER_STEPS
        try:
            return await workflow.execute_activity_method(
                activity,
                arg,
                start_to_close_timeout=_PROVIDER if provider else _SHORT,
                heartbeat_timeout=self._heartbeat if provider else None,
                retry_policy=STEP_RETRY_POLICY,
            )
        except ActivityError as error:
            raise StepFailed(FAILED_BEADS.get(name), _reason(error)) from error

    async def _record(self, activity: Any, arg: Any) -> None:
        """A record write: retried with the default policy, it holds no provider call."""
        try:
            await workflow.execute_activity_method(
                activity,
                arg,
                start_to_close_timeout=_RECORD,
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2,
                    maximum_attempts=5,
                ),
            )
        except ActivityError as error:
            raise StepFailed(None, _reason(error)) from error
