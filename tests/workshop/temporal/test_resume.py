"""A restart never re-buys a finished step (move-pipeline-to-temporal task 2.7).

The illustrate step dies mid-step, as on a deploy or crash: its attempt is
lost after the character sheet is drawn. Before the retry runs, the local disk
is wiped and the worker's provider fakes are replaced by fresh ones, so the
retry sees what a new container sees: only Temporal's history and the R2 tier.
The run completes; the fresh text and narration fakes see no call at all, and
the sheet is not drawn again.

Why the stop is modelled this way: the time-skipping test server freezes its
clock while an activity is outstanding, so it never expires the heartbeat of
an attempt a stopped worker dropped (checked: a dropped attempt stayed started
for 280 s). A real worker redeploy during illustrate is rehearsed in task 5.1.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest

from src.workshop.records import StoryRequest
from src.workshop.temporal.workflow import start_story_run
from tests.workshop.temporal.fakes import CountingTransport, Fakes, image_handler, prompt_of
from tests.workshop.temporal.harness import Harness, Outcome, env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    import httpx
    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

# The sheet, then a page: the second image call is mid-illustrate.
STOP_AT_IMAGE = 2


async def _die_during_illustrate(
    bench: Harness, first: Fakes, second: Fakes, reached: threading.Event, release: threading.Event
) -> Outcome:
    client = await bench.client()
    run = bench.submit(
        StoryRequest(theme="the_sleepy_sea", language="en", premise="Lucy and the moon")
    )
    activities = bench.activities(first)
    with ThreadPoolExecutor(max_workers=1) as executor:
        async with bench.worker(client, first, executor, activities=activities):
            handle = await start_story_run(client, run, task_queue=bench.task_queue)
            assert await asyncio.to_thread(reached.wait, 60)
            # The container is gone: its disk and its provider clients with it.
            shutil.rmtree(bench.settings.content_dir)
            activities._providers = second.providers()
            release.set()
            return await bench.outcome(run, handle)


def test_a_step_lost_during_illustrate_resumes_on_an_empty_disk_without_rebuying(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    bench = harness(env, tmp_path, s3)
    # One picture at a time: no other page thread writes while the disk is wiped.
    bench.settings = bench.settings.model_copy(update={"pipeline_media_concurrency": 1})
    reached, release = threading.Event(), threading.Event()
    first_prompts: list[str] = []

    def die_mid_step(request: httpx.Request) -> httpx.Response:
        first_prompts.append(prompt_of(request))
        if len(first_prompts) == STOP_AT_IMAGE:
            reached.set()
            release.wait(60)
            raise RuntimeError("the worker container stopped")
        return image_handler(request)

    first = Fakes(images=CountingTransport(die_mid_step))
    second = Fakes()
    outcome = loop.run_until_complete(
        _die_during_illustrate(bench, first, second, reached, release)
    )

    assert outcome.failure is None
    assert outcome.record.state == "staged"
    assert outcome.started_attempts["illustrate"] == [2]
    # The first container bought the text and narration; the second bought none.
    assert first.text_calls > 0 and first.narration.requests
    assert second.text_calls == 0
    assert second.narration.requests == []
    # The character sheet the first container finished is not drawn again.
    assert first_prompts[0] not in [prompt_of(r) for r in second.images.requests]
    assert second.images.requests  # the unfinished pictures were drawn by the retry
