"""Workshop run manager (AI-387, ADR-005): in-process pipeline execution.

One run at a time, as an asyncio background task in the same FastAPI process —
not a queue framework. The pipeline is I/O-bound API calls behind sync code,
so generation runs in a thread via asyncio.to_thread and an asyncio.Lock keeps
single-run concurrency. Every state change is persisted to the RunStore before
anything else happens; in particular the *running* state hits R2 before the
first step executes, so a crash mid-generation always leaves a record that
resume_on_boot() can find.

Resume costs nothing repeated: the step functions run against the
content-addressed ArtifactCache, so completed steps are pure lookups
(docs/adr/ADR-005 — "a restart re-buys nothing").
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import sentry_sdk

from src.observability import failed_step, family_hash, run_context
from src.pipeline.generate import generate_story
from src.pipeline.steps.assemble import ContentRulesViolation
from src.pipeline.steps.image_safety import ImageSafetyRejectedError
from src.pipeline.steps.revise import StoryRejectedError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.config import Settings
    from src.workshop.records import RunRecord, RunStore, StoryRequest

from src.workshop.records import new_run

# The reaper's error note, kept distinct from a pipeline-step failure so the
# rested screen can tell "the workshop restarted" apart from "narrate exploded".
INTERRUPTED_NOTE = "run interrupted — the workshop restarted while this was generating"

# The operator face submits under this pseudo-family token; it is exempt from
# the per-family caps below. Moved here from routes/workshop.py (AI-411) so the
# exemption lives beside the enforcement.
OPERATOR_TOKEN = "operator"

logger = logging.getLogger(__name__)


def _safety_rejection_fields(error: Exception) -> dict[str, object] | None:
    """Log fields for a gate rejecting a story, or None for any other error.

    The text gate, the image gate and the content limits reject stories as an
    expected outcome, and their messages quote the judge or the story. They are
    logged by criterion name and count, never with a traceback.
    """
    story_id: str | None
    if isinstance(error, (StoryRejectedError, ImageSafetyRejectedError)):
        criteria, count, story_id = error.criteria, len(error.failures), error.story.id
    elif isinstance(error, ContentRulesViolation):
        criteria = sorted({f"content_rules/{v.rule}" for v in error.violations})
        count, story_id = len(error.violations), None
    else:
        return None
    fields: dict[str, object] = {
        "outcome": "safety_rejected",
        "criteria": ",".join(criteria),
        "failure_count": count,
    }
    if story_id is not None:
        fields["story_id"] = story_id
    return fields


# The rested screen speaks in six beads; finer timed steps fold into them.
BEADS = ("write", "revise", "safety", "narrate", "illustrate", "assemble")
_STEP_BEADS = {"image_safety": "illustrate", "narrate_prompts": "narrate", "stage": "assemble"}


def _failed_bead(error: Exception) -> str | None:
    """The bead a run stopped on (#172), from the step the error was raised
    in. A gate rejection is raised after its loop, so it is named by type."""
    step = failed_step(error)
    if step is None:
        if isinstance(error, StoryRejectedError):
            return "safety"
        if isinstance(error, ImageSafetyRejectedError):
            return "illustrate"
        return None
    bead = _STEP_BEADS.get(step, step)
    return bead if bead in BEADS else None


GLOBAL_CAP_MESSAGE = "the story workshop is resting for today — tomorrow brings more"
# Share of the global daily cap at which the operator is warned (H4).
GLOBAL_CAP_ALERT_RATIO = 0.8


class RunCapExceeded(Exception):
    """A non-operator family hit a run cap. `active` is the blocking run when
    the one-active-run rule fired, None when a daily cap fired; `service_wide`
    marks the global daily cap (H4) rather than the family's own."""

    def __init__(
        self, message: str, *, active: RunRecord | None = None, service_wide: bool = False
    ) -> None:
        super().__init__(message)
        self.active = active
        self.service_wide = service_wide

    @property
    def reason(self) -> str:
        if self.active is not None:
            return "active_run"
        return "global_cap" if self.service_wide else "daily_cap"


def blocking_cap(runs: list[RunRecord], daily_cap: int) -> RunCapExceeded | None:
    """The cap a family would hit by starting a run now, or None.

    One run at a time (a queued or running run blocks), then a daily cap on
    runs started today (UTC). The make screen asks this up front; submit()
    raises it.
    """
    for run in runs:
        if run.state in ("queued", "running"):
            return RunCapExceeded(
                "a story is already being made for this family",
                active=run,
            )
    today = datetime.now(UTC).date()
    started_today = 0
    for run in runs:
        created = run.created_at
        if created.tzinfo is None:  # records persisted before tz-aware writes
            created = created.replace(tzinfo=UTC)
        if created.date() == today:
            started_today += 1
    if started_today >= daily_cap:
        return RunCapExceeded("that's all the stories for today — tomorrow brings more")
    return None


def _generate_staged_story(request: StoryRequest, settings: Settings, run_id: str) -> str:
    """Default generation seam: one generate_story pass for the run's one
    story. Returns its staged R2 prefix (pending/staged/{story-id}).

    The run id is the story id's nonce (H1): no other run, in this family or
    any other, can derive the same id and stage over this run's story. A
    resumed run passes the same id, so it finds its own cache again."""
    return generate_story(
        request.theme,
        request.language,
        settings,
        shape=request.shape,
        premise=request.premise,
        run_nonce=run_id,
    )


class RunManager:
    """Submit, execute, and resume workshop runs against a RunStore."""

    def __init__(
        self,
        store: RunStore,
        settings: Settings,
        *,
        generate: Callable[[StoryRequest, Settings, str], str] | None = None,
    ) -> None:
        self._store = store
        self._settings = settings
        self._generate = generate or _generate_staged_story
        self._lock = asyncio.Lock()
        # Throttle state for reap_stale: the progress poll calls it every ~2s,
        # but a sweep only matters relative to run_stale_after_seconds. None means
        # "never reaped", so the first call always runs.
        self._last_reap_at: datetime | None = None
        # Runs this process owns, from submit (or boot resume) until execute ends.
        # Their heartbeat is not refreshed while they wait on the lock or generate,
        # so the reaper must skip them or it fails a run that is only queued.
        self._inflight: set[str] = set()

    @property
    def store(self) -> RunStore:
        return self._store

    async def submit(self, family_token: str, request: StoryRequest) -> RunRecord:
        is_operator = family_token == OPERATOR_TOKEN
        if not is_operator:
            self._enforce_caps(family_token)
        self._count_global_run(refuse=not is_operator)
        # The flag is read here and kept on the record (ADR-012 decision 11).
        record = new_run(family_token, request, engine=self._settings.pipeline_engine)
        self._store.save(record)
        if record.engine != "temporal":
            # Only an in-process run reaches execute, which releases the claim.
            self._inflight.add(record.id)
        logger.info(
            "run_submitted",
            extra={
                "event": "run_submitted",
                "run_id": record.id,
                "family": family_hash(family_token),
                "theme": request.theme,
                "language": request.language,
                "shape": request.shape,
                "has_premise": request.premise is not None,
            },
        )
        return record

    def _enforce_caps(self, family_token: str) -> None:
        runs = self._store.list_runs(family_token=family_token)
        cap = blocking_cap(runs, self._settings.parent_daily_run_cap)
        if cap is not None:
            logger.info(
                "run_cap_rejected",
                extra={
                    "event": "run_cap_rejected",
                    "family": family_hash(family_token),
                    "reason": cap.reason,
                    "active_run_id": cap.active.id if cap.active is not None else None,
                    "daily_cap": self._settings.parent_daily_run_cap,
                },
            )
            raise cap

    def global_cap(self) -> RunCapExceeded | None:
        """The service-wide daily cap, if today's runs have reached it (H4).
        A read only: the make screen asks this up front without counting."""
        count = self._store.daily_run_count(datetime.now(UTC).date())
        if count >= self._settings.global_daily_run_cap:
            return RunCapExceeded(GLOBAL_CAP_MESSAGE, service_wide=True)
        return None

    def _count_global_run(self, *, refuse: bool) -> None:
        """Count this submit toward today's service-wide total (H4).

        The increment comes first and is a conditional write, so concurrent
        submits each see their own total and the cap cannot be overshot by a
        race. A refused family submit stays counted, but it only happens once
        the day is already spent. The operator is warned once at 80% and once
        at the cap: exactly one submit sees each total.
        """
        cap = self._settings.global_daily_run_cap
        count = self._store.increment_daily_runs(datetime.now(UTC).date())
        near = math.ceil(cap * GLOBAL_CAP_ALERT_RATIO)
        if count == near and near < cap:
            self._alert_global_cap("global_run_cap_near", "nearly reached", count, cap)
        if count == cap:
            self._alert_global_cap("global_run_cap_reached", "reached", count, cap)
        if refuse and count > cap:
            logger.info(
                "global_run_cap_rejected",
                extra={"event": "global_run_cap_rejected", "count": count, "cap": cap},
            )
            raise RunCapExceeded(GLOBAL_CAP_MESSAGE, service_wide=True)

    @staticmethod
    def _alert_global_cap(event: str, state: str, count: int, cap: int) -> None:
        logger.warning(event, extra={"event": event, "count": count, "cap": cap})
        sentry_sdk.capture_message(
            f"Global daily run cap {state}: {count} of {cap}", level="warning"
        )

    async def execute(self, record: RunRecord) -> RunRecord:
        self._inflight.add(record.id)
        try:
            return await self._execute(record)
        finally:
            self._inflight.discard(record.id)

    async def _execute(self, record: RunRecord) -> RunRecord:
        async with self._lock:
            if record.state == "queued":
                record = record.advance("running")
                self._store.save(record)
            fields = {"run_id": record.id, "family": family_hash(record.family_token)}
            logger.info("run_started", extra={"event": "run_started", **fields})
            started = time.perf_counter()
            try:
                with run_context(record.id):
                    prefix = await asyncio.to_thread(
                        self._generate, record.request, self._settings, record.id
                    )
                record = record.advance("staged", story_id=prefix.rsplit("/", 1)[-1])
                logger.info(
                    "run_staged",
                    extra={
                        "event": "run_staged",
                        **fields,
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "story_id": record.story_id,
                    },
                )
            except Exception as error:
                # Swallowed to land the run failed, so no integration sees it —
                # report explicitly (a no-op when Sentry is not initialized).
                # Sentry's logging integration files no events (observability.py),
                # so the logger.exception below is not a duplicate report.
                failure = {
                    "event": "run_failed",
                    **fields,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "error_type": type(error).__name__,
                }
                rejection = _safety_rejection_fields(error)
                if rejection is not None:
                    # An expected domain outcome, not a crash: no exc_info, since
                    # the traceback's last line would carry the judge's free text.
                    # Criterion names and counts only (B6 privacy ruling).
                    logger.warning("run_failed", extra={**failure, **rejection})
                else:
                    logger.exception("run_failed", extra=failure)
                sentry_sdk.capture_exception(error)
                record = record.advance("failed", error=str(error), failed_step=_failed_bead(error))
            self._store.save(record)
            return record

    def reap_stale(self, runs: list[RunRecord] | None = None) -> list[RunRecord]:
        """Retire live runs (queued/running) whose heartbeat is too old to belong
        to a process that is still alive — a deploy or crash left them stranded
        (AI-417). Each transitions to failed with INTERRUPTED_NOTE. Terminal and
        review-waiting states (staged/approved/rejected/failed) are never swept.
        The threshold is generous by design so a genuinely-slow run is safe.

        Pass ``runs`` when the caller has just listed the store (the bench does)
        to sweep that list instead of reading every record again (AI-465).

        Throttled by reap_min_interval_seconds: the progress poll calls this every
        ~2s, so without a gate the store is swept continuously. Skipping a sweep
        returns an empty list (no callers use the return on the poll path)."""
        now = datetime.now(UTC)
        if self._last_reap_at is not None and (now - self._last_reap_at) < timedelta(
            seconds=self._settings.reap_min_interval_seconds
        ):
            return []
        self._last_reap_at = now
        cutoff = now - timedelta(seconds=self._settings.run_stale_after_seconds)
        # One sweep, filtered in memory: list_runs already fetches every record
        # and filters state in Python, so two state-filtered calls doubled the
        # R2 round-trips for no gain.
        swept = self._store.list_runs() if runs is None else runs
        # A Temporal run lives on the worker; its progress read reconciles it.
        live = [
            r
            for r in swept
            if r.state in ("queued", "running")
            and r.engine != "temporal"
            and r.id not in self._inflight
        ]
        reaped: list[RunRecord] = []
        for record in live:
            updated = record.updated_at
            if updated.tzinfo is None:  # records persisted before tz-aware writes
                updated = updated.replace(tzinfo=UTC)
            if updated < cutoff:
                failed = record.advance("failed", error=INTERRUPTED_NOTE)
                self._store.save(failed)
                reaped.append(failed)
                logger.warning(
                    "run_reaped",
                    extra={
                        "event": "run_reaped",
                        "run_id": record.id,
                        "family": family_hash(record.family_token),
                        "prior_state": record.state,
                        "stale_seconds": int((now - updated).total_seconds()),
                    },
                )
        return reaped

    async def resume_on_boot(self) -> list[RunRecord]:
        # list_runs() is sync boto3 I/O; off the event loop (AI-477) so a
        # caller that schedules this as a background task — src/api/main.py's
        # lifespan — never stalls request handling, including /health, while
        # this listing runs.
        all_runs = await asyncio.to_thread(self._store.list_runs)
        pending = [
            r for r in all_runs if r.state in ("queued", "running") and r.engine != "temporal"
        ]
        # Claimed up front: each waits its turn behind the one before it.
        self._inflight.update(r.id for r in pending)
        logger.info(
            "boot_resume",
            extra={
                "event": "boot_resume",
                "resumed": len(pending),
                "run_ids": ",".join(r.id for r in pending),
            },
        )
        return [await self.execute(record) for record in pending]
