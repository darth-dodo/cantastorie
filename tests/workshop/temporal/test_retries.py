"""Retry classification for step activities (move-pipeline-to-temporal task 2.4).

A gate rejection, a provider read timeout, a plain 500 and any 4xx except 429
are final: the activity raises a non-retryable error and the step is never run
again. A 429 or 502 to 504 the transport already resent three times, a connect
failure or an R2 error is retried by the step's policy, at most three attempts.
The send counts through the real workflow are in test_workflow.py.
"""

import httpx
import pytest
from openai import APITimeoutError
from pydantic_ai.exceptions import ModelHTTPError
from temporalio.exceptions import ApplicationError

from src.pipeline.content_rules import ContentViolation
from src.pipeline.steps.assemble import ContentRulesViolation
from src.pipeline.steps.image_safety import ImageSafetyRejectedError
from src.pipeline.steps.revise import StoryRejectedError
from src.workshop.temporal.retries import (
    NON_RETRYABLE_ERROR_TYPES,
    STEP_RETRY_POLICY,
    as_activity_error,
)
from tests.workshop.temporal.fakes import a_story

REQUEST = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")


def _status_error(status: int) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=REQUEST)
    return httpx.HTTPStatusError(f"{status}", request=REQUEST, response=response)


def _final(error: Exception) -> bool:
    converted = as_activity_error(error)
    assert isinstance(converted, ApplicationError)
    return converted.non_retryable and converted.type in NON_RETRYABLE_ERROR_TYPES


@pytest.mark.parametrize(
    "rejection",
    [
        StoryRejectedError(a_story(), ["safety/no_romance: a kiss"]),
        ImageSafetyRejectedError(a_story(), ["cover: calm: busy"], criteria=["calm"]),
        ContentRulesViolation([ContentViolation(rule="page_count", detail="9 pages")]),
    ],
)
def test_gate_rejections_are_final_and_keep_their_type_and_message(rejection: Exception) -> None:
    converted = as_activity_error(rejection)
    assert isinstance(converted, ApplicationError)
    assert converted.non_retryable
    assert converted.type == type(rejection).__name__
    assert converted.message == str(rejection)


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 422, 500])
def test_a_provider_refusal_is_final(status: int) -> None:
    assert _final(_status_error(status))
    assert _final(ModelHTTPError(status_code=status, model_name="m"))


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_a_provider_outage_is_retried(status: int) -> None:
    for error in (_status_error(status), ModelHTTPError(status_code=status, model_name="m")):
        converted = as_activity_error(error)
        assert isinstance(converted, ApplicationError)
        assert not converted.non_retryable
        assert converted.type not in NON_RETRYABLE_ERROR_TYPES


def test_a_read_timeout_is_final_even_wrapped_by_the_openai_sdk() -> None:
    timeout = httpx.ReadTimeout("read timed out", request=REQUEST)
    assert _final(timeout)
    try:
        raise APITimeoutError(request=REQUEST) from timeout
    except APITimeoutError as wrapped:
        assert _final(wrapped)


def test_connect_failures_and_storage_errors_pass_through_to_be_retried() -> None:
    connect = httpx.ConnectError("refused", request=REQUEST)
    assert as_activity_error(connect) is connect
    storage = RuntimeError("R2 said InternalError")
    assert as_activity_error(storage) is storage


def test_the_step_policy_tries_three_times_with_backoff_and_lists_the_final_types() -> None:
    assert STEP_RETRY_POLICY.maximum_attempts == 3
    assert STEP_RETRY_POLICY.initial_interval.total_seconds() == 5
    assert STEP_RETRY_POLICY.backoff_coefficient == 2
    assert set(STEP_RETRY_POLICY.non_retryable_error_types or []) == set(NON_RETRYABLE_ERROR_TYPES)
    assert {
        "StoryRejectedError",
        "ImageSafetyRejectedError",
        "ContentRulesViolation",
        "ReadTimeout",
    } <= set(NON_RETRYABLE_ERROR_TYPES)
