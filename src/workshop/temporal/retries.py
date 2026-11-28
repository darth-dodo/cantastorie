"""Which step failures the engine retries (ADR-012, design decision 5).

Two retry layers stack: the provider transport (``src.pipeline.retry``) sends
a request at most three times, and only when the provider never served it;
the activity retry here re-runs a whole step at most three times. Together a
503 storm costs at most 3 x 3 sends.

The activity retry must never resend what the transport refused to resend on
purpose: a provider read timeout or a plain 500 may already be generating
(and billing) an image or clip, and any other 4xx except 429 will not change
on a resend. Gate rejections are outcomes, not faults, and are final.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from src.pipeline.steps.assemble import ContentRulesViolation
from src.pipeline.steps.image_safety import ImageSafetyRejectedError
from src.pipeline.steps.revise import StoryRejectedError

# A provider answer that a resend cannot fix, or that may already be billing.
PROVIDER_REFUSED = "ProviderRefused"
# A provider answer the transport already resent three times: worth a later try.
PROVIDER_UNAVAILABLE = "ProviderUnavailable"
# A read or write timeout: the request reached the provider and may be billing.
PROVIDER_TIMEOUT = "ReadTimeout"

_REJECTIONS: tuple[type[Exception], ...] = (
    StoryRejectedError,
    ImageSafetyRejectedError,
    ContentRulesViolation,
)

NON_RETRYABLE_ERROR_TYPES = (
    *(rejection.__name__ for rejection in _REJECTIONS),
    PROVIDER_TIMEOUT,
    PROVIDER_REFUSED,
)

STEP_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_attempts=3,
    non_retryable_error_types=list(NON_RETRYABLE_ERROR_TYPES),
)


def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def _status(error: BaseException) -> int | None:
    """The HTTP status a provider error carries: httpx, pydantic-ai or the OpenAI SDK."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    status = getattr(error, "status_code", None)
    return status if isinstance(status, int) else None


def is_refusal(status: int) -> bool:
    """A plain 500 or any 4xx except 429: resending would not help, or would bill twice."""
    return status == 500 or (400 <= status < 500 and status != 429)


def as_activity_error(error: Exception) -> Exception:
    """The error an activity raises to Temporal for ``error``.

    Gate rejections and provider refusals become non-retryable
    ``ApplicationError``s whose type names the reason; anything else (connect
    failures, 429 or 502 to 504 after the transport's three sends, R2 errors)
    is returned unchanged and retried by ``STEP_RETRY_POLICY``. The message is
    the original's, which the payload codec encrypts on the way out.
    """
    if isinstance(error, _REJECTIONS):
        return ApplicationError(str(error), type=type(error).__name__, non_retryable=True)
    for cause in _chain(error):
        if isinstance(cause, (httpx.ReadTimeout, httpx.WriteTimeout)):
            return ApplicationError(str(error), type=PROVIDER_TIMEOUT, non_retryable=True)
        status = _status(cause)
        if status is not None:
            if is_refusal(status):
                return ApplicationError(str(error), type=PROVIDER_REFUSED, non_retryable=True)
            return ApplicationError(str(error), type=PROVIDER_UNAVAILABLE)
    return error
