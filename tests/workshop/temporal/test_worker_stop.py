"""A worker stopped during illustrate loses its attempt to the heartbeat timeout (task 3.6).

Runs on the local dev server (``WorkflowEnvironment.start_local()``), whose
clock is real, so the server itself expires the heartbeat of an attempt that a
stopped worker dropped. test_resume.py cannot: the time-skipping test server
freezes its clock while an attempt is outstanding.

The first container is the real worker (build_worker) on its own thread and
event loop. Mid-illustrate it is stopped the way a killed process stops: its
loop halts with the step still running, so the attempt neither finishes nor
fails, and its heartbeats stop. Its disk is wiped, and a second worker with
fresh provider fakes starts. The server retries illustrate there after the
run's heartbeat timeout, shortened here to a few seconds; the run completes
with no second text or narration call, and the character sheet is not drawn
again.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from temporalio.testing import WorkflowEnvironment

from src.workshop.records import StoryRequest
from src.workshop.temporal.workflow import start_story_run
from src.workshop.worker import build_worker
from tests.workshop.temporal.fakes import CountingTransport, Fakes, image_handler, prompt_of
from tests.workshop.temporal.harness import Harness, Outcome, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    import httpx
    from mypy_boto3_s3 import S3Client

pytestmark = pytest.mark.temporal

# The sheet, then a page: the second image call is mid-illustrate.
STOP_AT_IMAGE = 2
HEARTBEAT_TIMEOUT_SECONDS = 3


@pytest.fixture(scope="module")
def dev_server(loop: asyncio.AbstractEventLoop) -> Iterator[WorkflowEnvironment]:  # noqa: F811
    environment = loop.run_until_complete(
        WorkflowEnvironment.start_local(download_dest_dir=os.environ.get("TEMPORAL_DEV_SERVER_DIR"))
    )
    yield environment
    loop.run_until_complete(environment.shutdown())


class FirstContainer:
    """The real worker on its own thread and loop, stopped without finishing its step."""

    def __init__(self, bench: Harness, fakes: Fakes) -> None:
        self._bench = bench
        self._fakes = fakes
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        # Stopping the loop leaves the worker suspended mid-run, as a killed process does.
        with contextlib.suppress(RuntimeError):
            self._loop.run_until_complete(self._worker())

    async def _worker(self) -> None:
        client = await self._bench.client()
        # Not closed: its one thread stays blocked in the dropped step.
        executor = ThreadPoolExecutor(max_workers=1)
        activities = self._bench.activities(self._fakes)
        await build_worker(client, activities, executor, task_queue=self._bench.task_queue).run()

    def kill(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        assert not self._thread.is_alive()


async def _stop_during_illustrate(
    bench: Harness, first: Fakes, second: Fakes, reached: threading.Event
) -> Outcome:
    client = await bench.client()
    run = bench.submit(
        StoryRequest(theme="the_sleepy_sea", language="en", premise="Lucy and the moon")
    ).model_copy(update={"heartbeat_timeout_seconds": HEARTBEAT_TIMEOUT_SECONDS})
    container = FirstContainer(bench, first)
    container.start()
    handle = await start_story_run(client, run, task_queue=bench.task_queue)
    assert await asyncio.to_thread(reached.wait, 60)
    container.kill()
    # The container is gone, and its disk with it.
    shutil.rmtree(bench.settings.content_dir)
    with ThreadPoolExecutor(max_workers=1) as executor:
        async with bench.worker(client, second, executor):
            return await asyncio.wait_for(bench.outcome(run, handle), timeout=120)


# The stopped container's heartbeat ticker dies on its halted loop, as it should.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_worker_stopped_during_illustrate_is_retried_after_its_heartbeat_timeout(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    dev_server: WorkflowEnvironment,
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    bench = harness(dev_server, tmp_path, s3)
    # One picture at a time: no other page thread writes while the disk is wiped.
    bench.settings = bench.settings.model_copy(update={"pipeline_media_concurrency": 1})
    reached, never = threading.Event(), threading.Event()
    first_prompts: list[str] = []

    def hang_mid_step(request: httpx.Request) -> httpx.Response:
        first_prompts.append(prompt_of(request))
        if len(first_prompts) == STOP_AT_IMAGE:
            reached.set()
            never.wait()
            raise RuntimeError("the container is gone")
        return image_handler(request)

    first = Fakes(images=CountingTransport(hang_mid_step))
    second = Fakes()
    try:
        outcome = loop.run_until_complete(_stop_during_illustrate(bench, first, second, reached))
    finally:
        never.set()

    assert outcome.failure is None
    assert outcome.record.state == "staged"
    # The dropped attempt never reported; the server timed it out and retried it.
    assert outcome.started_attempts["illustrate"] == [2]
    assert first.text_calls > 0 and first.narration.requests
    assert second.text_calls == 0
    assert second.narration.requests == []
    assert first_prompts[0] not in [prompt_of(r) for r in second.images.requests]
    assert second.images.requests
