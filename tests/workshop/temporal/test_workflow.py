"""StoryRunWorkflow specs (move-pipeline-to-temporal tasks 2.4 and 2.5).

The workflow sequences one activity per step, holds the existing revise and
redraw bounds, calls mark_staged last, and on a non-retryable failure marks
the run failed with the step's bead. Retries are counted in sends: a 503 storm
costs at most 3 transport sends x 3 activity attempts, a read timeout exactly
one. Every run uses the local time-skipping test server and the fakes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest

from src.pipeline.steps.image_safety import IMAGE_SAFETY_MAX_REGENERATIONS
from src.pipeline.steps.revise import MAX_REVISIONS
from src.workshop.records import StoryRequest
from src.workshop.temporal.workflow import workflow_id
from tests.workshop.temporal.fakes import (
    PAGE,
    CountingTransport,
    Fakes,
    OutputModel,
    image_report,
    narration_handler,
    redrawing_image_handler,
    safety_report,
)
from tests.workshop.temporal.harness import Harness, env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

ITALIAN = StoryRequest(theme="the_sleepy_sea", language="it")
ENGLISH = StoryRequest(theme="the_sleepy_sea", language="en")

HAPPY_PATH = [
    "mark_running",
    "write",
    "safety",
    "narrate_pages",
    "narrate_choice_labels",
    "illustrate",
    "judge_images",
    "assemble",
    "narrate_prompts",
    "stage",
    "mark_staged",
]


@pytest.fixture
def bench(env: WorkflowEnvironment, tmp_path: Path, s3: S3Client) -> Harness:  # noqa: F811
    return harness(env, tmp_path, s3)


def _run(loop: asyncio.AbstractEventLoop, bench: Harness, request: StoryRequest, fakes: Fakes):  # type: ignore[no-untyped-def]  # noqa: F811
    run = bench.submit(request)
    return loop.run_until_complete(bench.run(run, fakes))


def test_a_run_executes_every_step_in_order_and_stages_last(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    fakes = Fakes()
    outcome = _run(loop, bench, ITALIAN, fakes)

    assert outcome.failure is None
    assert outcome.scheduled == HAPPY_PATH
    assert outcome.record.state == "staged"
    assert outcome.result == f"pending/staged/{outcome.record.story_id}"
    assert outcome.record.completed_steps == [
        "write",
        "safety",
        "narrate",
        "illustrate",
        "assemble",
    ]
    assert outcome.record.current_step is None
    assert outcome.handle.id == workflow_id(outcome.record.id)


def test_revise_runs_only_when_safety_fails_and_once_when_the_rewrite_passes(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    judge = OutputModel(safety_report(failing=("no_romance",)), safety_report())
    fakes = Fakes(safety=judge)
    outcome = _run(loop, bench, ENGLISH, fakes)

    assert outcome.failure is None
    assert outcome.scheduled[:5] == ["mark_running", "write", "safety", "revise", "safety"]
    assert outcome.scheduled.count("revise") == 1
    assert fakes.revise.calls == 1
    assert judge.calls == 2
    assert "revise" in outcome.record.completed_steps


def test_a_story_still_failing_after_the_revise_bound_fails_the_run_at_safety(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    judge = OutputModel(safety_report(failing=("no_romance",)))
    # Each rewrite differs, so each verdict is a fresh judge call.
    rewrites = [
        {"title": "La barchetta e la luna", "pages": [PAGE.replace("sings", word)] * 10}
        for word in ("hums", "sighs")
    ]
    fakes = Fakes(safety=judge, revise=OutputModel(*rewrites))
    outcome = _run(loop, bench, ENGLISH, fakes)

    assert outcome.failure is not None
    assert outcome.scheduled.count("revise") == MAX_REVISIONS
    # One judge call per verdict, none retried.
    assert judge.calls == MAX_REVISIONS + 1
    assert outcome.started_attempts["safety"] == [1] * (MAX_REVISIONS + 1)
    assert outcome.record.state == "failed"
    assert outcome.record.failed_step == "safety"
    assert outcome.record.error is not None and "rejected" in outcome.record.error
    assert outcome.scheduled[-1] == "mark_failed"
    assert "narrate_pages" not in outcome.scheduled


def test_a_failing_image_is_redrawn_and_then_passes(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    # The first judged image fails once; its redraw and every other image pass.
    judge = OutputModel(image_report(failing=("calm",)), image_report())
    fakes = Fakes(judge=judge, images=CountingTransport(redrawing_image_handler()))
    outcome = _run(loop, bench, ENGLISH, fakes)

    assert outcome.failure is None
    assert outcome.scheduled.count("illustrate") == 2
    assert outcome.scheduled.count("judge_images") == 2
    assert outcome.record.state == "staged"


def test_an_image_still_failing_after_two_redraws_fails_the_run_at_illustrate(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    fakes = Fakes(judge=OutputModel(image_report(failing=("calm",))))
    outcome = _run(loop, bench, ENGLISH, fakes)

    assert outcome.failure is not None
    assert outcome.scheduled.count("illustrate") == IMAGE_SAFETY_MAX_REGENERATIONS + 1
    assert outcome.started_attempts["judge_images"] == [1] * (IMAGE_SAFETY_MAX_REGENERATIONS + 1)
    assert outcome.record.state == "failed"
    assert outcome.record.failed_step == "illustrate"
    assert "assemble" not in outcome.scheduled


def _failing_images(response: httpx.Response | Exception) -> CountingTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(response, Exception):
            raise response
        return response

    return CountingTransport(handler)


def test_a_503_storm_on_illustrate_sends_at_most_nine_requests(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    images = _failing_images(httpx.Response(503))
    outcome = _run(loop, bench, ENGLISH, Fakes(images=images))

    assert len(images.requests) == 9  # 3 transport sends x 3 activity attempts
    assert outcome.started_attempts["illustrate"] == [3]
    assert outcome.record.state == "failed"
    assert outcome.record.failed_step == "illustrate"


def test_a_read_timeout_on_illustrate_is_sent_exactly_once(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    images = _failing_images(httpx.ReadTimeout("read timed out", request=request))
    outcome = _run(loop, bench, ENGLISH, Fakes(images=images))

    assert len(images.requests) == 1
    assert outcome.started_attempts["illustrate"] == [1]
    assert outcome.record.state == "failed"
    assert outcome.record.failed_step == "illustrate"


@pytest.mark.parametrize("status", [500, 400, 402])
def test_a_provider_refusal_on_narrate_fails_the_run_at_narrate_without_a_retry(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
    status: int,
) -> None:
    narration = CountingTransport(lambda _request: httpx.Response(status))
    outcome = _run(loop, bench, ENGLISH, Fakes(narration=narration))

    assert outcome.started_attempts["narrate_pages"] == [1]
    assert outcome.record.state == "failed"
    assert outcome.record.failed_step == "narrate"
    assert outcome.scheduled[-1] == "mark_failed"


def test_a_gateway_error_on_narrate_retries_only_narrate(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    bench: Harness,
) -> None:
    sent = {"count": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        sent["count"] += 1
        # The transport's three sends all see a 502; the activity's retry succeeds.
        return httpx.Response(502) if sent["count"] <= 3 else narration_handler(request)

    # One clip at a time, so the first three sends are all the first page's.
    bench.settings = bench.settings.model_copy(update={"pipeline_media_concurrency": 1})

    outcome = _run(loop, bench, ENGLISH, Fakes(narration=CountingTransport(flaky)))

    assert outcome.failure is None
    assert outcome.record.state == "staged"
    retried = {
        name: attempts for name, attempts in outcome.started_attempts.items() if attempts != [1]
    }
    assert retried == {"narrate_pages": [2]}
