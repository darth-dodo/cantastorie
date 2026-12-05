"""The web's side of a Temporal run (ADR-012 decisions 4, 6, 7 and 11).

Submit starts the run's workflow; a second start for the same run is refused
by the server and counted as success, so two web instances cannot run it
twice. Progress is read from the run record, never from the worker. A run
whose workflow closed without updating its record (the worker died on its
last write, or the run was terminated) is marked failed on its next progress
read, which describes the workflow at most once per reap_min_interval_seconds.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError

from src.observability import family_hash
from src.workshop.records import ConcurrentModificationError
from src.workshop.temporal.activities import RunRef
from src.workshop.temporal.client import connect
from src.workshop.temporal.workflow import start_story_run, workflow_id

if TYPE_CHECKING:
    from src.config import Settings
    from src.workshop.records import RunRecord, RunStore

logger = logging.getLogger(__name__)

# How a workflow can close without staging, in the words the failed note uses.
_CLOSED_WITHOUT_STAGING = {
    WorkflowExecutionStatus.FAILED: "failed",
    WorkflowExecutionStatus.TIMED_OUT: "timed out",
    WorkflowExecutionStatus.TERMINATED: "terminated",
    WorkflowExecutionStatus.CANCELED: "cancelled",
}


class TemporalRuns:
    """Start, describe and reconcile Temporal runs. One per process: the
    describe throttle lives here."""

    def __init__(self, settings: Settings, *, client: Client | None = None) -> None:
        self._settings = settings
        self._client = client
        # run id -> monotonic time of its last describe.
        self._described: dict[str, float] = {}

    async def client(self) -> Client:
        if self._client is None:
            self._client = await connect(self._settings)
        return self._client

    async def start(self, record: RunRecord) -> None:
        """Start the run's workflow; one already started for it is success."""
        try:
            await self._start(record)
        except WorkflowAlreadyStartedError:
            logger.info(
                "run_already_started", extra={"event": "run_already_started", "run_id": record.id}
            )

    async def _start(self, record: RunRecord) -> None:
        await start_story_run(
            await self.client(),
            RunRef(run_id=record.id, family_token=record.family_token),
            task_queue=self._settings.temporal_task_queue,
        )

    async def closed_reason(self, run_id: str) -> str | None:
        """How the run's workflow closed without staging, or None while it is
        open or when it completed."""
        handle = (await self.client()).get_workflow_handle(workflow_id(run_id))
        description = await handle.describe()
        return _CLOSED_WITHOUT_STAGING.get(description.status) if description.status else None

    async def reconcile(self, store: RunStore, record: RunRecord) -> RunRecord:
        """Mark a live Temporal record failed when its workflow has closed.

        Throttled per run; a describe that fails (Temporal unreachable) leaves
        the record as it is, so the progress poll never errors on it."""
        if record.engine != "temporal" or record.state not in ("queued", "running"):
            self._described.pop(record.id, None)
            return record
        now = time.monotonic()
        last = self._described.get(record.id)
        if last is not None and now - last < self._settings.reap_min_interval_seconds:
            return record
        self._described[record.id] = now
        try:
            reason = await self.closed_reason(record.id)
        except Exception as error:
            logger.warning(
                "run_describe_failed",
                extra={
                    "event": "run_describe_failed",
                    "run_id": record.id,
                    "error_type": type(error).__name__,
                },
            )
            return record
        if reason is None:
            return record
        failed = record.advance(
            "failed",
            error=f"the run's workflow {reason} before it updated the run",
            failed_step=record.current_step,
        )
        try:
            await asyncio.to_thread(store.save, failed)
        except ConcurrentModificationError:
            # The worker wrote first (mark_failed or mark_staged): show its record.
            fresh = await asyncio.to_thread(store.load, record.family_token, record.id)
            return fresh or record
        self._described.pop(record.id, None)
        logger.warning(
            "run_reconciled",
            extra={
                "event": "run_reconciled",
                "run_id": record.id,
                "family": family_hash(record.family_token),
                "closed": reason,
                "failed_step": record.current_step,
            },
        )
        return failed
