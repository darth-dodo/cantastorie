"""The story run worker: ``python -m src.workshop.worker`` (ADR-012, task 3.1).

Runs on Render as ``cantastorie-worker``, from the same image as the web. It
polls TEMPORAL_TASK_QUEUE with the app's client (Pydantic converter and the
AES-GCM codec), and runs StoryRunWorkflow and the step activities. The
activities are synchronous, so they run on a one-thread executor, one at a
time, which keeps memory and provider concurrency as the in-process engine
has them. The worker holds no Clerk keys and registers no publish, unpublish
or manifest function: a run ends at staged.

On a stop (deploy, crash) the process just ends; the server retries the step
that was running after its heartbeat timeout, on the next worker.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING

from temporalio.worker import Worker

from src.config import Settings, get_settings
from src.observability import configure_logging, init_error_monitoring, init_observability
from src.workshop.records import RunStore
from src.workshop.temporal.activities import StoryActivities
from src.workshop.temporal.client import connect
from src.workshop.temporal.sandbox import WORKFLOW_RUNNER
from src.workshop.temporal.workflow import StoryRunWorkflow

if TYPE_CHECKING:
    from temporalio.client import Client

# Named, not __name__: run with -m this module is __main__, outside the src.* loggers.
logger = logging.getLogger("src.workshop.worker")


def build_worker(
    client: Client,
    activities: StoryActivities,
    executor: ThreadPoolExecutor,
    *,
    task_queue: str,
    graceful_shutdown_timeout: timedelta = timedelta(0),
) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[StoryRunWorkflow],
        activities=activities.registered(),
        activity_executor=executor,
        max_concurrent_activities=1,
        workflow_runner=WORKFLOW_RUNNER,
        graceful_shutdown_timeout=graceful_shutdown_timeout,
    )


async def run(settings: Settings) -> None:
    client = await connect(settings)
    activities = StoryActivities(settings, RunStore(settings))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="story-step") as executor:
        worker = build_worker(client, activities, executor, task_queue=settings.temporal_task_queue)
        logger.info(
            "worker_started",
            extra={"event": "worker_started", "task_queue": settings.temporal_task_queue},
        )
        await worker.run()


def _refusal(settings: Settings) -> str | None:
    # PIPELINE_ENGINE=temporal makes Settings require every TEMPORAL_* value.
    if settings.pipeline_engine != "temporal":
        return "the worker needs PIPELINE_ENGINE=temporal and every TEMPORAL_* setting"
    if not settings.pending_bucket:
        return "the worker needs R2 with R2_PENDING_BUCKET: run records and the cache live there"
    return None


def main(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    configure_logging(settings)
    init_observability(settings)
    init_error_monitoring(settings)
    refusal = _refusal(settings)
    if refusal:
        raise SystemExit(f"cantastorie-worker refused to start: {refusal}")
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
