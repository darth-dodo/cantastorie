"""A TemporalRuns with the server calls replaced, for the route tests.

Start and describe are faked; the already-started rule, the describe throttle
and the reconcile-on-read logic are the real ones (src/workshop/temporal/runs.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from temporalio.exceptions import WorkflowAlreadyStartedError

from src.workshop.temporal.runs import TemporalRuns
from src.workshop.temporal.workflow import workflow_id

if TYPE_CHECKING:
    from src.config import Settings
    from src.workshop.records import RunRecord


class FakeTemporalRuns(TemporalRuns):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.started: list[str] = []
        self.described: list[str] = []
        # run id -> how its workflow closed ("failed", "terminated", ...).
        self.closed: dict[str, str] = {}
        self.start_error: Exception | None = None
        self.describe_error: Exception | None = None

    async def _start(self, record: RunRecord) -> None:
        if record.id in self.started:
            raise WorkflowAlreadyStartedError(workflow_id(record.id), "StoryRunWorkflow")
        if self.start_error is not None:
            raise self.start_error
        self.started.append(record.id)

    async def closed_reason(self, run_id: str) -> str | None:
        self.described.append(run_id)
        if self.describe_error is not None:
            raise self.describe_error
        return self.closed.get(run_id)
