"""Application configuration loaded from environment variables and .env."""

import base64
import binascii
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# OpenRouter's own routers (e.g. openrouter/auto) pick a model per request, so
# they can land on the very family a judge must differ from.
ROUTER_FAMILIES = frozenset({"openrouter"})

PAYLOAD_KEY_BYTES = 32


def decode_payload_key(value: str) -> bytes:
    """The AES-256 key behind TEMPORAL_PAYLOAD_KEY, which is 32 bytes in base64."""
    try:
        key = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("TEMPORAL_PAYLOAD_KEY must be base64") from exc
    if len(key) != PAYLOAD_KEY_BYTES:
        raise ValueError(f"TEMPORAL_PAYLOAD_KEY must decode to {PAYLOAD_KEY_BYTES} bytes")
    return key


def model_family(model_id: str) -> str:
    """The provider family of an OpenRouter model id, normalized.

    Case and surrounding whitespace are ignored, as is OpenRouter's ``~``
    latest-alias marker, so ``" ~Anthropic/x"`` is family ``anthropic``.
    """
    return model_id.strip().lower().removeprefix("~").split("/", 1)[0].strip()


def _require_cross_family(judge_field: str, judge: str, judged_field: str, judged: str) -> None:
    judge_family = model_family(judge)
    if judge_family in ROUTER_FAMILIES:
        raise ValueError(
            f"{judge_field} must name a concrete model, not a router ({judge.strip()!r}) "
            f"that could route to {judged_field}'s family"
        )
    if model_family(judged) in ROUTER_FAMILIES:
        raise ValueError(
            f"{judged_field} must name a concrete model, not a router ({judged.strip()!r}): "
            f"{judge_field} cannot be guaranteed a different family"
        )
    if judge_family == model_family(judged):
        raise ValueError(
            f"{judge_field} must come from a different model family than {judged_field}"
        )


class Settings(BaseSettings):
    """Pipeline settings; the player needs no keys at story time."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A refused config must not echo env input: its tail can be a secret.
        hide_input_in_errors=True,
    )

    # The only key in the whole system; SecretStr keeps it out of logs.
    openrouter_api_key: SecretStr = SecretStr("")

    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Per-step model IDs — OpenRouter makes these a string swap (docs/architecture.md).
    # The safety judge must stay a different family than the writer.
    write_model: str = "anthropic/claude-sonnet-4.5"
    safety_model: str = "openai/gpt-4.1-mini"
    gloss_model: str = "google/gemini-2.5-flash-lite"
    image_model: str = "google/gemini-3.1-flash-lite-image"
    # The vision judge for rendered images (B4) must stay a different family
    # than the image model, for the same reason the text judge differs from
    # the writer. gpt-4.1-mini accepts image input on OpenRouter.
    image_safety_model: str = "openai/gpt-4.1-mini"

    # Narration — Gemini 3.1 Flash TTS via OpenRouter (ADR-008). One house voice
    # ("Kore") is pinned across every language (overridable via NARRATION_VOICES);
    # the per-language voice set is finalized by the AI-366 bake-off.
    # NARRATION_VOICES is a JSON dict mapping language codes to voice IDs.
    narration_model: str = "google/gemini-3.1-flash-tts-preview"
    narration_voices: dict[str, str] = {
        "it": "Kore",
        "es": "Kore",
        "en": "Kore",
        "el": "Kore",
        "de": "Kore",
        "bg": "Kore",
        "ru": "Kore",
        "mr": "Kore",
        "hi": "Kore",
        "ja": "Kore",
    }
    narration_response_format: str = "pcm"

    # Independent per-page narration and per-image illustration calls fan out
    # through a small thread pool instead of running one at a time — the media
    # calls don't depend on each other (page images need only the character
    # sheet), and the artifact cache is safe for concurrent writes (atomic
    # temp-rename). Kept modest to respect OpenRouter rate limits.
    pipeline_media_concurrency: int = 4

    content_dir: Path = Path("content")

    # Where the player fetches published story assets. Local dev serves them
    # from the static mount; production points ASSET_BASE at the R2 public URL
    # (e.g. https://pub-<hash>.r2.dev/published) so playback is bucket-direct.
    # No trailing slash — the player appends "/{lang}/manifest.json".
    asset_base: str = "/static/content"

    # Where generate stages an assembled story for the operator to review
    # (text, audio, images together) before publish reads it back.
    staging_dir: Path = Path("staging")

    # Stale-run reaper (AI-417): a run whose process dies mid-generation (deploy,
    # crash, OOM) is left live with no heartbeat. The bench sweeps queued/running
    # records older than this many seconds to failed. Generous by default —
    # generation runs as one opaque step, so updated_at is only stamped on entry;
    # the threshold must clear the slowest genuine run, never reap it.
    run_stale_after_seconds: int = 1800

    # Reaper throttle: the run page polls progress every ~2s, and each poll used
    # to trigger a full-store reap sweep (a LIST + a GET per record on R2). The
    # reap only matters relative to run_stale_after_seconds (1800s), so sweeping
    # more than once per this interval buys nothing. Gates reap_stale so the poll
    # hot path can't hammer the store; well below the stale threshold, so a
    # genuinely stranded run is still reaped promptly.
    reap_min_interval_seconds: int = 30

    # Clerk parent auth (AI-409, ADR-003). Empty clerk_jwks_url means the
    # /parent area does not exist: every /parent route answers 404, exactly
    # like the workshop above. clerk_secret_key is reserved for the
    # mint-or-link REST call in step 3 (same pattern as the R2 keys being
    # declared together even when only some are active); JWT verification
    # itself uses JWKS only — the secret key never touches the verify path.
    clerk_publishable_key: SecretStr = SecretStr("")
    clerk_secret_key: SecretStr = SecretStr("")
    clerk_jwks_url: str = ""
    # Clerk instance issuer (the Frontend API / `iss` claim). Required whenever
    # clerk_jwks_url is set (M15): verification always pins it, so a token
    # minted by another Clerk instance can never pass.
    clerk_issuer: str = ""

    # Per-family run caps for the /parent surface (AI-411). One active run per
    # family is always enforced; this bounds how many runs a family may start
    # per UTC day — each run makes one story (AI-480). Operator submissions
    # from /workshop are exempt.
    parent_daily_run_cap: int = 3
    # A ceiling on runs started per UTC day across every family and the
    # operator (H4): per-family caps multiply with sign-ups. Families are
    # refused past it; operator runs count but are never refused. The operator
    # is alerted at 80% and at the cap. The real spend backstop is still a hard
    # limit on the provider account (docs/setup.md).
    global_daily_run_cap: int = Field(default=40, ge=1)

    # Cloudflare R2 is S3-compatible; publish reaches it with boto3. The two
    # access keys follow the SecretStr pattern above — never logged, never
    # repr'd. r2_public_base is the URL the published/ prefix is served at,
    # so a manifest's story/prompt URLs resolve straight to the bucket.
    r2_endpoint_url: str = ""
    r2_access_key_id: SecretStr = SecretStr("")
    r2_secret_access_key: SecretStr = SecretStr("")
    r2_bucket: str = ""
    r2_public_base: str = ""

    # The published bucket is public by design, so pending content gets its
    # own private bucket — the workshop writes run records and staged stories
    # there before they are reviewed and published. There is no fallback to
    # r2_bucket (B1): with a live endpoint the validator below requires a
    # distinct bucket, and a local single-bucket setup names it explicitly.
    # The audit also fails on any pending/ object found in the public bucket.
    r2_pending_bucket: str = ""

    # Content-Security-Policy rollback switch (AI-505): true sends the same
    # policy as Content-Security-Policy-Report-Only, so a production surprise
    # is an env change and a restart, not a code revert.
    csp_report_only: bool = False

    # LangSmith observability — tracing for the FastAPI app and the pipeline.
    # When tracing is disabled (the default), the langsmith package is inert:
    # wrap_openai passes through, @traceable runs the function unchanged, and
    # TracingMiddleware adds no overhead. No data leaves the process.
    langsmith_api_key: SecretStr = SecretStr("")
    langsmith_project: str = "cantastorie"
    langsmith_tracing: bool = False
    langsmith_endpoint: str = "https://api.smith.langchain.com"

    # Sentry error monitoring (ADR-009) — exceptions from the FastAPI app and the
    # pipeline, server-side only (the child player loads no Sentry script). An
    # empty DSN (the default) means Sentry never initializes and no data leaves
    # the process. The release defaults to Render's RENDER_GIT_COMMIT, which the
    # SDK does not auto-detect, so every event names the deployed commit.
    sentry_dsn: SecretStr = SecretStr("")
    sentry_environment: str = "development"
    sentry_release: str = Field(
        default="", validation_alias=AliasChoices("sentry_release", "RENDER_GIT_COMMIT")
    )

    # Application log level for src.* loggers (B6, AI-485): one key=value line
    # per event to stdout, read in Render's Logs tab. Third-party loggers stay
    # at WARNING regardless; uvicorn keeps its own access/error handlers.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # Which engine executes a new run (ADR-012). inprocess keeps generation in
    # the web process; temporal starts a workflow on Temporal Cloud instead.
    # The Temporal settings are required only when the flag is on. Every
    # payload is AES-GCM encrypted with temporal_payload_key (32 bytes, base64)
    # before it leaves the app, so the engine never holds a premise in clear.
    pipeline_engine: Literal["inprocess", "temporal"] = "inprocess"
    temporal_address: str = ""
    temporal_namespace: str = ""
    temporal_api_key: SecretStr = SecretStr("")
    temporal_payload_key: SecretStr = SecretStr("")
    # The queue the web starts runs on and the worker polls (cantastorie-worker).
    temporal_task_queue: str = "story-runs"

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @property
    def pending_bucket(self) -> str:
        return self.r2_pending_bucket

    @model_validator(mode="after")
    def r2_config_is_complete_if_endpoint_is_set(self) -> Self:
        if not self.r2_endpoint_url:
            return self
        r2_fields = (
            self.r2_access_key_id.get_secret_value(),
            self.r2_secret_access_key.get_secret_value(),
            self.r2_bucket,
            self.r2_public_base,
        )
        if not all(r2_fields):
            raise ValueError(
                "R2 config is partial — set all of r2_endpoint_url, r2_access_key_id, r2_secret_access_key, r2_bucket, r2_public_base, or none"
            )
        if not self.r2_pending_bucket or self.r2_pending_bucket == self.r2_bucket:
            raise ValueError(
                "R2_PENDING_BUCKET must name a private bucket separate from R2_BUCKET — "
                "the public bucket serves every key, so pending/ content cannot live there"
            )
        return self

    @model_validator(mode="after")
    def temporal_config_is_complete_if_the_engine_is_on(self) -> Self:
        if self.pipeline_engine != "temporal":
            return self
        required = {
            "TEMPORAL_ADDRESS": self.temporal_address,
            "TEMPORAL_NAMESPACE": self.temporal_namespace,
            "TEMPORAL_API_KEY": self.temporal_api_key.get_secret_value(),
            "TEMPORAL_PAYLOAD_KEY": self.temporal_payload_key.get_secret_value(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(
                f"PIPELINE_ENGINE=temporal needs {', '.join(missing)}: "
                "set every Temporal setting or keep the engine inprocess"
            )
        decode_payload_key(self.temporal_payload_key.get_secret_value())
        return self

    @model_validator(mode="after")
    def clerk_issuer_is_pinned_if_clerk_is_on(self) -> Self:
        # clerk_jwks_url is the feature switch the verify path guards on, so
        # "Clerk configured" means exactly that. Without an issuer, any token
        # signed by a key in the JWKS would pass whatever its `iss` (M15).
        if self.clerk_jwks_url and not self.clerk_issuer:
            raise ValueError(
                "CLERK_ISSUER must be set when CLERK_JWKS_URL is — session tokens "
                "are only accepted from the pinned Clerk instance"
            )
        return self

    @model_validator(mode="after")
    def openrouter_key_is_set_if_runs_can_start(self) -> Self:
        # clerk_jwks_url switches on /parent (and, with the publishable key,
        # /workshop), and both start generation runs that call OpenRouter. An
        # empty key would boot fine and fail at the first submit (M3), so the
        # app refuses to start instead. Player-only setups need no key.
        if self.clerk_jwks_url and not self.openrouter_api_key.get_secret_value():
            raise ValueError(
                "OPENROUTER_API_KEY must be set when CLERK_JWKS_URL is: the workshop "
                "and parent area start runs that call OpenRouter"
            )
        return self

    @model_validator(mode="after")
    def safety_judge_is_a_different_family_than_the_writer(self) -> Self:
        # A shared writer/judge blind spot is the failure mode that matters
        # (docs/architecture.md → "Model roles"); refuse the config outright.
        _require_cross_family("safety_model", self.safety_model, "write_model", self.write_model)
        return self

    @model_validator(mode="after")
    def image_judge_is_a_different_family_than_the_image_model(self) -> Self:
        # A model grading its own family's pictures shares its blind spots.
        _require_cross_family(
            "image_safety_model", self.image_safety_model, "image_model", self.image_model
        )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
