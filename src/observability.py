"""Observability wiring for the FastAPI app and the authoring pipeline.

LangSmith traces (ADR-007); Sentry reports exceptions (ADR-009); stdlib logging
writes one key=value line per event to stdout, which Render collects (B6, AI-485).

Called once at startup (create_app, CLI generate) to sync the Pydantic settings
into the env vars the LangSmith SDK reads. When tracing is off (the default),
the SDK is inert: wrap_openai passes through, @traceable runs the function
unchanged, TracingMiddleware adds no overhead.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import logging
import os
import re
import sys
import time
import traceback
from typing import TYPE_CHECKING, Any, ParamSpec, TextIO, TypeVar, cast

import langsmith
import sentry_sdk
from langsmith import Client as LangSmithClient
from langsmith import traceable
from langsmith.wrappers import wrap_openai
from openai import DEFAULT_MAX_RETRIES, AsyncOpenAI
from pydantic import BaseModel
from sentry_sdk.integrations.logging import LoggingIntegration

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import httpx

    from src.config import Settings

P = ParamSpec("P")
R = TypeVar("R")

LOG_HANDLER_NAME = "cantastorie-stdout"

# Fixed salt so a family's hash is stable across processes and deploys (a log
# search can follow one family) while never being the token itself.
_FAMILY_HASH_SALT = b"cantastorie-log-family-v1:"

# The canonical family-token mint (secrets.token_hex(16)) wherever it can reach
# a URL: the overlay path segment and a ``family_token`` query/form field.
_TOKEN_IN_URL = re.compile(r"(family_token=|/families/)([0-9a-f]{32})")

_STANDARD_RECORD_KEYS = frozenset(
    set(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "event"}
)

_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}

_current_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cantastorie_run_id", default=None
)

_step_logger = logging.getLogger("src.pipeline.steps")


def family_hash(family_token: str) -> str:
    """The only form of a family token that may appear in a log line."""
    return hashlib.sha256(_FAMILY_HASH_SALT + family_token.encode()).hexdigest()[:12]


def redact_family_tokens(text: str) -> str:
    """Replace every canonical family token in a URL-ish string by its hash."""
    return _TOKEN_IN_URL.sub(lambda m: m.group(1) + family_hash(m.group(2)), text)


def _quote(value: object) -> str:
    text = str(value)
    if text == "" or any(c in text for c in ' "=\n\r\t'):
        return '"' + "".join(_ESCAPES.get(c, c) for c in text) + '"'
    return text


def _exception_chain(exc: BaseException | None) -> list[BaseException]:
    """Oldest first, as Python prints them; guards against cycles."""
    chain: list[BaseException] = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return list(reversed(chain))


class KeyValueFormatter(logging.Formatter):
    """logfmt-style lines: ``ts=… level=… logger=… event=… key=value…``.

    Fields passed via ``extra=`` become ``key=value`` pairs; a traceback follows
    on its own lines so Render's viewer shows it readably under the event.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        event = getattr(record, "event", None) or message
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
        parts = [
            f"ts={stamp}.{int(record.msecs):03d}Z",
            f"level={record.levelname}",
            f"logger={record.name}",
            f"event={_quote(event)}",
        ]
        if message != event:
            parts.append(f"msg={_quote(message)}")
        for key, value in vars(record).items():
            if key not in _STANDARD_RECORD_KEYS and not key.startswith("_"):
                parts.append(f"{key}={_quote(value)}")
        line = " ".join(parts)
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line

    def formatException(self, ei: Any) -> str:
        """Frames and exception type names only — never ``str(exc)``.

        An exception message can quote model output (a pydantic ValidationError
        echoes its input, a judge's reason rides on a rejection), so stdout gets
        where it broke and what kind of error, not what it said. Sentry still
        receives the full exception through capture_exception.
        """
        blocks: list[str] = []
        for index, exc in enumerate(_exception_chain(ei[1])):
            if index:
                blocks.append(
                    "\nThe above exception was the direct cause of the following exception:\n"
                    if exc.__cause__ is not None
                    else "\nDuring handling of the above exception, another exception occurred:\n"
                )
            frames = traceback.format_tb(exc.__traceback__)
            if frames:
                blocks.append("Traceback (most recent call last):\n" + "".join(frames).rstrip())
            kind = type(exc)
            blocks.append(f"{kind.__module__}.{kind.__qualname__}")
        return "\n".join(blocks)


class RunIdFilter(logging.Filter):
    """Stamp ``run_id`` from the active run context on any record lacking one,
    so every pipeline event — not just step timings — names its run."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "run_id", None) is None:
            run_id = _current_run_id.get()
            if run_id is not None:
                record.run_id = run_id
        return True


class AccessLogRedactor(logging.Filter):
    """Rewrite uvicorn access-log args so a family token in a request path
    (``/published/families/{token}/…``, ``?family_token=…``) logs as its hash."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_family_tokens(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        if isinstance(record.msg, str):
            record.msg = redact_family_tokens(record.msg)
        return True


class _StdoutHandler(logging.StreamHandler[TextIO]):
    """Writes to whatever ``sys.stdout`` is at emit time, not at install time,
    so a swapped stdout (pytest capture, a CLI redirect) never goes stale."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


def configure_logging(settings: Settings) -> None:
    """Install the stdout handler once; calling again replaces it, never stacks.

    The handler sits on the root logger at WARNING so third-party chatter stays
    quiet, while ``src.*`` runs at LOG_LEVEL. uvicorn's own loggers keep their
    handlers (they do not propagate to root); ``uvicorn.access`` gains one
    filter that hashes any family token in a request path.
    """
    root = logging.getLogger()
    for existing in [h for h in root.handlers if h.get_name() == LOG_HANDLER_NAME]:
        root.removeHandler(existing)
    handler = _StdoutHandler()
    handler.set_name(LOG_HANDLER_NAME)
    handler.setFormatter(KeyValueFormatter())
    handler.addFilter(RunIdFilter())
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.WARNING:
        root.setLevel(logging.WARNING)
    logging.getLogger("src").setLevel(settings.log_level.upper())

    access = logging.getLogger("uvicorn.access")
    for stale in [f for f in access.filters if isinstance(f, AccessLogRedactor)]:
        access.removeFilter(stale)
    access.addFilter(AccessLogRedactor())


@contextlib.contextmanager
def run_context(run_id: str) -> Iterator[None]:
    """Tag pipeline step logs with the run they belong to; ``asyncio.to_thread``
    copies the context, so steps running in the generation thread see it."""
    token = _current_run_id.set(run_id)
    try:
        yield
    finally:
        _current_run_id.reset(token)


# The attribute timed_step stamps on an exception raised inside it (#172).
_FAILED_STEP_ATTR = "pipeline_step"


def failed_step(error: BaseException) -> str | None:
    """The innermost timed step an exception was raised inside, if any."""
    step = getattr(error, _FAILED_STEP_ATTR, None)
    return step if isinstance(step, str) else None


@contextlib.contextmanager
def timed_step(step: str, **fields: object) -> Iterator[None]:
    """Log ``step_finished`` with ``duration_ms`` when the step returns. An
    exception raised inside carries the step's name for failed_step()."""
    started = time.perf_counter()
    try:
        yield
    except Exception as error:
        if failed_step(error) is None:
            with contextlib.suppress(AttributeError):
                setattr(error, _FAILED_STEP_ATTR, step)
        raise
    extra: dict[str, object] = {
        "event": "step_finished",
        "step": step,
        "duration_ms": int((time.perf_counter() - started) * 1000),
        **fields,
    }
    _step_logger.info("step_finished", extra=extra)


# Strings longer than this are replaced too: nothing the pipeline traces as
# text (prompts, story pages, verdicts) comes near it, so a string this long is
# encoded binary that slipped past the data-URL check.
_MAX_TRACED_TEXT = 100_000

_MAGIC_TYPES = (
    (b"\x89PNG", "image/png"),
    (b"RIFF", "audio/wav"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"ID3", "audio/mpeg"),
    (b"OggS", "audio/ogg"),
)


def _size(n: int) -> str:
    return f"{n / 1_000_000:.2f} MB" if n >= 100_000 else f"{n / 1000:.1f} KB"


def _bytes_placeholder(data: bytes | bytearray) -> str:
    kind = next((mime for magic, mime in _MAGIC_TYPES if data.startswith(magic)), "bytes")
    if kind == "audio/wav" and data[8:12] == b"WEBP":
        kind = "image/webp"
    return f"<{kind} {_size(len(data))} sha256:{hashlib.sha256(data).hexdigest()[:12]}>"


def scrub_trace_payload(value: Any) -> Any:
    """A trace-safe copy of a run's inputs or outputs.

    Audio, images and their base64 copies become a short placeholder naming
    their type and size; text, numbers and structure are kept. Installed as
    the LangSmith client's hide_inputs/hide_outputs, so it runs on every
    traced call before the SDK serializes it into its upload queue. Binary
    payloads there once held about 128 MB at the peak of one story run.
    """
    if isinstance(value, (bytes, bytearray)):
        return _bytes_placeholder(value)
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {key: scrub_trace_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_trace_payload(item) for item in value]
    fields = _object_fields(value)
    if fields is None:
        return value
    return {name: scrub_trace_payload(item) for name, item in fields.items()}


def _scrub_text(text: str) -> str:
    if text.startswith("data:") and ";base64," in text[:100]:
        return f"<data:{text[5 : text.index(';')]};base64 {_size(len(text))}>"
    if len(text) > _MAX_TRACED_TEXT:
        return f"<text {len(text)} chars>"
    return text


def _object_fields(value: Any) -> dict[str, Any] | None:
    """A model's or dataclass's fields, read in place (no copy of any bytes)."""
    if isinstance(value, BaseModel):
        return {name: getattr(value, name) for name in type(value).model_fields}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    return None


def build_trace_client(settings: Settings, **client_kwargs: Any) -> LangSmithClient:
    """The one LangSmith client every traced run uses, scrubbing each run's
    inputs and outputs before they are queued for upload."""
    return LangSmithClient(
        api_url=settings.langsmith_endpoint,
        api_key=settings.langsmith_api_key.get_secret_value(),
        hide_inputs=scrub_trace_payload,
        hide_outputs=scrub_trace_payload,
        **client_kwargs,
    )


def init_observability(settings: Settings) -> None:
    if settings.langsmith_tracing and settings.langsmith_api_key.get_secret_value():
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key.get_secret_value()
        os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
        os.environ["LANGSMITH_ENDPOINT"] = settings.langsmith_endpoint
        # Every @traceable run and wrap_openai call goes through this client,
        # so no traced function, present or future, uploads binary payloads.
        langsmith.configure(client=build_trace_client(settings))
    else:
        os.environ.pop("LANGSMITH_TRACING", None)
        os.environ.pop("LANGSMITH_API_KEY", None)


def redact_event(event: Any, _hint: Any = None) -> Any:
    """Sentry before_send: hash family tokens in the request URL and in
    exception messages (botocore quotes the object URL it was fetching)."""
    request = event.get("request") or {}
    for field in ("url", "query_string"):
        if isinstance(request.get(field), str):
            request[field] = redact_family_tokens(request[field])
    for exc in (event.get("exception") or {}).get("values") or []:
        if isinstance(exc.get("value"), str):
            exc["value"] = redact_family_tokens(exc["value"])
    return event


def init_error_monitoring(settings: Settings) -> None:
    dsn = settings.sentry_dsn.get_secret_value()
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.sentry_environment,
        release=settings.sentry_release or None,
        # Errors only — LangSmith is the tracing layer (ADR-007).
        traces_sample_rate=0.0,
        # Parent requests and pipeline prompts can carry a child's name: no
        # PII headers/IPs, no request bodies, no stack-frame locals (ADR-009).
        send_default_pii=False,
        max_request_body_size="never",
        include_local_variables=False,
        before_send=redact_event,
        # Log records become breadcrumbs only, never events: every failure path
        # already calls capture_exception, so the logger.exception beside it
        # must not file a second Sentry event (B6, AI-485).
        integrations=[LoggingIntegration(level=logging.INFO, event_level=None)],
    )


def build_traced_openai_client(
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: httpx.Timeout | None = None,
) -> AsyncOpenAI:
    if timeout is None:
        return wrap_openai(
            AsyncOpenAI(
                base_url=settings.openrouter_base_url,
                api_key=settings.openrouter_api_key.get_secret_value(),
                http_client=http_client,
                max_retries=max_retries,
            )
        )
    return wrap_openai(
        AsyncOpenAI(
            base_url=settings.openrouter_base_url,
            api_key=settings.openrouter_api_key.get_secret_value(),
            http_client=http_client,
            max_retries=max_retries,
            timeout=timeout,
        )
    )


def typed_traceable(name: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        return cast("Callable[P, R]", traceable(name=name)(fn))

    return decorator
