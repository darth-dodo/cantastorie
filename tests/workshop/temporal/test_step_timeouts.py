"""A step never times out on Temporal while its provider may still be billing (review F1).

Temporal retries a StartToClose timeout whatever the retry policy says, so a
step whose timeout fires while a provider request is still in flight would be
sent again and could bill twice. Each provider step's start-to-close timeout
is therefore at least the workflow's execution timeout (a StartToClose can
never be followed by a retry, because the workflow ends first) and above the
worst case of the clients it wraps, with a margin. A dead worker is found by
the heartbeat timeout instead, and every provider step heartbeats.

The timeouts are read from a real run's history, and the client timeouts from
the real clients, so changing either side cannot silently undercut the other.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from pydantic import SecretStr
from temporalio.api.enums.v1 import EventType

from src.config import Settings
from src.pipeline.providers import NARRATION_TIMEOUT, TEXT_TIMEOUT, NarrationClient, build_model
from src.pipeline.retry import MAX_ATTEMPTS, MAX_RETRY_AFTER_SECONDS
from src.pipeline.steps.illustrate import IMAGE_TIMEOUT, ImageClient
from src.workshop.records import StoryRequest
from src.workshop.temporal.activities import HEARTBEAT_EVERY_SECONDS, beat_interval
from src.workshop.temporal.workflow import WORKFLOW_EXECUTION_TIMEOUT
from tests.workshop.temporal.fakes import Fakes, OutputModel, safety_report
from tests.workshop.temporal.harness import env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    import httpx
    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal

# One answer plus pydantic-ai's default single output retry.
TEXT_REQUESTS_PER_STEP = 2
MARGIN = timedelta(minutes=5)

TEXT_STEPS = {"write", "safety", "revise", "judge_images"}
NARRATION_STEPS = {"narrate_pages", "narrate_choice_labels", "narrate_prompts"}
IMAGE_STEPS = {"illustrate"}
PROVIDER_STEPS = TEXT_STEPS | NARRATION_STEPS | IMAGE_STEPS


def _worst_request(timeout: httpx.Timeout) -> timedelta:
    """One request through the retry transport: every send waits the full read
    timeout and the longest Retry-After between sends."""
    assert timeout.read is not None
    return timedelta(
        seconds=MAX_ATTEMPTS * timeout.read + (MAX_ATTEMPTS - 1) * MAX_RETRY_AFTER_SECONDS
    )


def _settings() -> Settings:
    return Settings(_env_file=None, openrouter_api_key=SecretStr("sk-or-test"))


def test_the_clients_use_the_timeouts_the_steps_are_sized_for() -> None:
    model = build_model("openai/gpt-test", _settings())
    assert model.client.timeout == TEXT_TIMEOUT
    assert NarrationClient(_settings())._client.timeout == NARRATION_TIMEOUT
    images = ImageClient(_settings())
    assert images._client.timeout == IMAGE_TIMEOUT
    images.close()


def test_every_provider_step_outlasts_its_clients_and_heartbeats(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="it"))
    # A gate that fails once, so revise is scheduled too.
    fakes = Fakes(safety=OutputModel(safety_report(failing=("no_romance",)), safety_report()))
    outcome = loop.run_until_complete(bench.run(run, fakes))
    assert outcome.failure is None
    history = loop.run_until_complete(outcome.handle.fetch_history())

    scheduled = {
        event.activity_task_scheduled_event_attributes.activity_type.name: (
            event.activity_task_scheduled_event_attributes
        )
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    }
    assert set(scheduled) >= PROVIDER_STEPS

    worst = {
        **dict.fromkeys(TEXT_STEPS, TEXT_REQUESTS_PER_STEP * _worst_request(TEXT_TIMEOUT)),
        **dict.fromkeys(NARRATION_STEPS, _worst_request(NARRATION_TIMEOUT)),
        **dict.fromkeys(IMAGE_STEPS, _worst_request(IMAGE_TIMEOUT)),
    }
    for name in PROVIDER_STEPS:
        attributes = scheduled[name]
        start_to_close = attributes.start_to_close_timeout.ToTimedelta()
        heartbeat = attributes.heartbeat_timeout.ToTimedelta()
        assert start_to_close >= WORKFLOW_EXECUTION_TIMEOUT, name
        assert start_to_close >= worst[name] + MARGIN, name
        assert timedelta(0) < heartbeat, name
        assert heartbeat >= timedelta(seconds=3 * HEARTBEAT_EVERY_SECONDS), name


def test_the_heartbeat_timeout_defaults_to_a_minute_and_comes_from_the_run_input(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="en"))
    assert run.heartbeat_timeout_seconds == 60
    # The worker-stop test shortens it so a dropped attempt is retried in seconds.
    run = run.model_copy(update={"heartbeat_timeout_seconds": 6})
    outcome = loop.run_until_complete(bench.run(run, Fakes()))
    assert outcome.failure is None
    history = loop.run_until_complete(outcome.handle.fetch_history())
    beats = {
        event.activity_task_scheduled_event_attributes.activity_type.name: (
            event.activity_task_scheduled_event_attributes.heartbeat_timeout.ToTimedelta()
        )
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    }
    assert {"write", "safety", "illustrate"} <= beats.keys()
    for name in PROVIDER_STEPS & beats.keys():
        assert beats[name] == timedelta(seconds=6), name


@pytest.mark.parametrize(
    ("timeout", "every"),
    [
        (None, HEARTBEAT_EVERY_SECONDS),
        (timedelta(seconds=60), HEARTBEAT_EVERY_SECONDS),
        (timedelta(seconds=6), 2.0),
    ],
)
def test_a_step_beats_at_least_three_times_per_heartbeat_timeout(
    timeout: timedelta | None, every: float
) -> None:
    assert beat_interval(timeout) == every
