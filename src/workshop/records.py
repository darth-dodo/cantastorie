"""Workshop run records (AI-387, ADR-005): the durable trace of a story request.

A run record follows queued → running → staged → approved | rejected, with a
retryable failed off running. Records persist to R2 under
``pending/{family-token}/runs/{run-id}.json`` — Render's disk is ephemeral, so
the bucket, not the container, is the source of durability. The record is
deliberately thin: step-level progress lives in the working folder's
checkpoint files (docs/adr/ADR-005), never duplicated here.

Nothing under ``pending/`` is ever listed in a manifest; the publish step
remains the only writer to ``published/``.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal

import boto3
from botocore.exceptions import ClientError
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, model_validator

from src.pipeline.models import PREMISE_MAX_LENGTH, Language, Theme
from src.pipeline.publish import (
    CLIENT_CONFIG,
    CONFLICT_CODES,
    STAGED_PREFIX,
    child_prefixes,
    parallel_map,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from src.config import Settings

PENDING_PREFIX = "pending"

# 2 since AI-480: one story_id and a reviewed flag. Schema 1 held a list of
# story ids and a list of reviewed ids under these keys; _upgrade_v1 reads them.
SCHEMA_VERSION = 2
V1_STORY_IDS_KEY = "story_ids"
V1_REVIEWED_IDS_KEY = "reviewed_story_ids"

logger = logging.getLogger(__name__)

RunState = Literal["queued", "running", "staged", "approved", "rejected", "failed"]
# Which engine executes a run (ADR-012), chosen at submit and kept for the run.
Engine = Literal["inprocess", "temporal"]

# The whole lifecycle. A service restart is deliberately not a state: an
# interrupted run stays "running" in its record and resume-on-boot re-enters it.
_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    # queued → failed is the reaper's edge (AI-417): a run whose process died
    # before it ever started still needs retiring, not only a mid-generation one.
    "queued": frozenset({"running", "failed"}),
    "running": frozenset({"staged", "failed"}),
    "failed": frozenset({"queued"}),
    "staged": frozenset({"approved", "rejected"}),
    "approved": frozenset(),
    "rejected": frozenset(),
}

# Missing-object error codes across S3 dialects (as in src/pipeline/publish.py).
_MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
# The global daily run counter (H4) lives beside the family folders under
# pending/, in a folder no family token can be (tokens are hex).
USAGE_DIR = "_usage"
# Conditional-write attempts before an increment gives up under contention.
_COUNTER_ATTEMPTS = 5


def _as_legacy_id_list(value: Any, key: str) -> list[str]:
    """A v1 record's `story_ids`/`reviewed_story_ids` must be a list of
    strings (or absent/empty). A string is iterable too — list("abc") would
    silently yield ["a", "b", "c"] and load as story_id "a" — so it's rejected
    alongside non-iterables like an int."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of strings, got {value!r}")
    return value


class InvalidTransition(Exception):
    """The lifecycle does not allow this state change."""


class ConcurrentModificationError(Exception):
    """A stale run record cannot overwrite a newer persisted version."""


class StoryRequest(BaseModel):
    """What a parent (or the operator) asked for: one story, by theme + language.

    Shape defaults to linear so records persisted before branching arrived
    deserialize unchanged. Records saved before AI-480 also carry a `count`;
    pydantic's default extra="ignore" drops it on load, so the next save
    writes it no more.
    """

    theme: Theme
    language: Language
    premise: str | None = Field(default=None, max_length=PREMISE_MAX_LENGTH)
    shape: Literal["linear", "branching"] = "linear"


def story_request_error_message(error: ValidationError) -> str:
    """A short, human sentence for a StoryRequest validation failure — never the
    raw pydantic error, which a plain form POST would otherwise render as
    unstyled JSON in the browser."""
    for err in error.errors():
        if err["loc"] == ("premise",) and err["type"] == "string_too_long":
            return f"That story idea is too long — keep it to {PREMISE_MAX_LENGTH} characters or fewer."
    return "That request wasn't valid — check the fields and try again."


class RunRecord(BaseModel):
    """One story request's durable state. Records are values: advance() returns
    a copy, so a stale in-memory reference never mutates underfoot."""

    schema_version: int = SCHEMA_VERSION
    id: str
    family_token: str
    request: StoryRequest
    state: RunState = "queued"
    # The one story this run staged; None until it stages.
    story_id: str | None = None
    # The parent opened the staged story's review page, which renders every
    # page (B2). Records saved before review tracking load unreviewed.
    reviewed: bool = False
    # staged_digest of the bytes the review page showed (H1). Approve publishes
    # only while the staged story still matches it. A review recorded before
    # digests existed has none, so it does not count until reviewed again.
    reviewed_digest: str | None = None
    error: str | None = None
    # The bead a failed run stopped on (#172); None when the failure fell
    # outside any step, or for records saved before it was kept.
    failed_step: str | None = None
    # The engine the run executes on; records saved before ADR-012 ran in-process.
    engine: Engine = "inprocess"
    # Progress a Temporal run's activities write (ADR-012): the bead in flight
    # and the beads already done, in the order they finished. In-process runs
    # leave them empty and keep the folder-based beads.
    current_step: str | None = None
    completed_steps: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    _etag: str | None = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _upgrade_v1(cls, data: Any) -> Any:
        """Read a schema-1 record (a list of story ids) as schema 2 (one story_id).

        Approved and rejected records are never saved again, so this shim stays
        for good. A v1 run with several stories keeps its first and logs the
        rest: they stay staged in R2, but no record points at them any more.
        """
        if not isinstance(data, dict) or (
            V1_STORY_IDS_KEY not in data and V1_REVIEWED_IDS_KEY not in data
        ):
            return data
        data = dict(data)
        legacy_ids = _as_legacy_id_list(data.pop(V1_STORY_IDS_KEY, None), V1_STORY_IDS_KEY)
        reviewed_ids = _as_legacy_id_list(data.pop(V1_REVIEWED_IDS_KEY, None), V1_REVIEWED_IDS_KEY)
        story_id = legacy_ids[0] if legacy_ids else None
        if len(legacy_ids) > 1:
            logger.warning(
                f"Run record {data.get('id')} held {len(legacy_ids)} stories; "
                f"keeping {story_id}, dropping {legacy_ids[1:]}"
            )
        data.setdefault("story_id", story_id)
        data.setdefault("reviewed", story_id is not None and story_id in reviewed_ids)
        data["schema_version"] = SCHEMA_VERSION
        return data

    def advance(
        self,
        state: RunState,
        *,
        error: str | None = None,
        story_id: str | None = None,
        failed_step: str | None = None,
    ) -> RunRecord:
        if state not in _TRANSITIONS[self.state]:
            raise InvalidTransition(f"{self.state} → {state} is not in the run lifecycle")
        progress: dict[str, object] = {}
        if state == "queued":
            # A retry starts its progress clean.
            progress = {"current_step": None, "completed_steps": []}
        elif state == "staged":
            progress = {"current_step": None, "completed_steps": self._with_current_done()}
        return self.model_copy(
            update={
                **progress,
                "state": state,
                # A retry starts clean; a failure carries its reason.
                "error": error if state == "failed" else None,
                "failed_step": failed_step if state == "failed" else None,
                "story_id": self.story_id if story_id is None else story_id,
                # A freshly staged story has not been seen yet.
                "reviewed": False if state == "staged" else self.reviewed,
                "reviewed_digest": None if state == "staged" else self.reviewed_digest,
                "updated_at": datetime.now(UTC),
            }
        )

    def _with_current_done(self) -> list[str]:
        done = list(self.completed_steps)
        if self.current_step is not None and self.current_step not in done:
            done.append(self.current_step)
        return done

    def at_step(self, step: str) -> RunRecord:
        """Enter a step: the one in flight before it counts as done."""
        if step == self.current_step:
            return self
        return self.model_copy(
            update={
                "current_step": step,
                "completed_steps": self._with_current_done(),
                "updated_at": datetime.now(UTC),
            }
        )

    @property
    def fully_reviewed(self) -> bool:
        """The run's story was opened for review, there is a story, and the
        review is bound to the bytes it showed (H1)."""
        return self.story_id is not None and self.reviewed and self.reviewed_digest is not None

    def mark_reviewed(self, digest: str) -> RunRecord:
        """Record that the review page showed the staged bytes with this digest."""
        if self.reviewed and self.reviewed_digest == digest:
            return self
        return self.model_copy(update={"reviewed": True, "reviewed_digest": digest})


def new_run(family_token: str, request: StoryRequest, *, engine: Engine = "inprocess") -> RunRecord:
    now = datetime.now(UTC)
    return RunRecord(
        id=uuid.uuid4().hex,
        family_token=family_token,
        request=request,
        engine=engine,
        created_at=now,
        updated_at=now,
    )


def _record_key(family_token: str, run_id: str) -> str:
    return f"{PENDING_PREFIX}/{family_token}/runs/{run_id}.json"


def _usage_key(day: date) -> str:
    return f"{PENDING_PREFIX}/{USAGE_DIR}/runs-{day.isoformat()}.json"


def _build_client(settings: Settings) -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url=settings.r2_endpoint_url or None,
        aws_access_key_id=settings.r2_access_key_id.get_secret_value() or None,
        aws_secret_access_key=settings.r2_secret_access_key.get_secret_value() or None,
        region_name="auto",
        config=CLIENT_CONFIG,
    )


class RunStore:
    """Run records in R2 under pending/ — save, load, list. No lifecycle
    knowledge here; RunRecord.advance() owns the transitions."""

    def __init__(self, settings: Settings, *, client: S3Client | None = None) -> None:
        self._client = client or _build_client(settings)
        # Pending content never belongs in the public published bucket;
        # production points R2_PENDING_BUCKET at a private one (setup.md).
        self._bucket = settings.pending_bucket

    def save(self, record: RunRecord) -> None:
        body = record.model_dump_json(indent=2).encode("utf-8")
        if record._etag is None:
            response = self._client.put_object(
                Bucket=self._bucket,
                Key=_record_key(record.family_token, record.id),
                Body=body,
                ContentType="application/json",
            )
        else:
            try:
                response = self._client.put_object(
                    Bucket=self._bucket,
                    Key=_record_key(record.family_token, record.id),
                    Body=body,
                    ContentType="application/json",
                    IfMatch=record._etag,
                )
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code")) == "PreconditionFailed":
                    raise ConcurrentModificationError from error
                raise
        record._etag = response.get("ETag")

    def load(self, family_token: str, run_id: str) -> RunRecord | None:
        try:
            obj = self._client.get_object(
                Bucket=self._bucket, Key=_record_key(family_token, run_id)
            )
        except ClientError as error:
            if str(error.response.get("Error", {}).get("Code")) in _MISSING_CODES:
                return None
            raise
        record = RunRecord.model_validate(json.loads(obj["Body"].read()))
        record._etag = obj.get("ETag")
        return record

    def daily_run_count(self, day: date) -> int:
        """Runs submitted on this UTC day across every family (H4)."""
        return self._read_usage(day)[0]

    def increment_daily_runs(self, day: date) -> int:
        """Count one more run for this UTC day and return the new total.

        A conditional write (IfNoneMatch for the day's first run, IfMatch after),
        so two concurrent submits each get their own total rather than one
        overwriting the other. A lost race re-reads and tries again.
        """
        key = _usage_key(day)
        for _ in range(_COUNTER_ATTEMPTS):
            count, etag = self._read_usage(day)
            body = json.dumps({"date": day.isoformat(), "runs": count + 1}).encode("utf-8")
            try:
                if etag is None:
                    self._client.put_object(
                        Bucket=self._bucket,
                        Key=key,
                        Body=body,
                        ContentType="application/json",
                        IfNoneMatch="*",
                    )
                else:
                    self._client.put_object(
                        Bucket=self._bucket,
                        Key=key,
                        Body=body,
                        ContentType="application/json",
                        IfMatch=etag,
                    )
            except ClientError as error:
                if str(error.response.get("Error", {}).get("Code")) in CONFLICT_CODES:
                    continue
                raise
            return count + 1
        raise ConcurrentModificationError(f"daily run counter for {day} kept conflicting")

    def _read_usage(self, day: date) -> tuple[int, str | None]:
        try:
            obj = self._client.get_object(Bucket=self._bucket, Key=_usage_key(day))
        except ClientError as error:
            if str(error.response.get("Error", {}).get("Code")) in _MISSING_CODES:
                return 0, None
            raise
        return int(json.loads(obj["Body"].read())["runs"]), obj.get("ETag")

    def delete(self, family_token: str, run_id: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=_record_key(family_token, run_id))

    def list_runs(
        self,
        *,
        family_token: str | None = None,
        state: RunState | None = None,
    ) -> list[RunRecord]:
        # Only runs/ folders hold records. Listing each owner's runs/ directly
        # skips the staged artifacts (every page's audio and image) that share
        # pending/ — the operator's all-families read used to page through them.
        if family_token:
            owners = [family_token]
        else:
            staged_dir = STAGED_PREFIX.removeprefix(f"{PENDING_PREFIX}/")
            owners = [
                name
                for name in child_prefixes(self._client, self._bucket, f"{PENDING_PREFIX}/")
                if name not in (staged_dir, USAGE_DIR)
            ]
        keys = sorted(
            key for owner_keys in parallel_map(self._run_keys, owners) for key in owner_keys
        )
        # One round trip of wall time for all the records, not one per run.
        loaded = parallel_map(self._load_key, keys)
        return [r for r in loaded if r is not None and (state is None or r.state == state)]

    def _run_keys(self, owner: str) -> list[str]:
        prefix = f"{PENDING_PREFIX}/{owner}/runs/"
        return [
            obj["Key"]
            for page in self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=prefix
            )
            for obj in page.get("Contents", [])
            if obj["Key"].endswith(".json")
        ]

    def _load_key(self, key: str) -> RunRecord | None:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        try:
            record = RunRecord.model_validate(json.loads(response["Body"].read()))
        except (json.JSONDecodeError, ValidationError) as error:
            logger.warning(f"Skipping malformed run record at {key}: {error}")
            return None
        record._etag = response.get("ETag")
        return record
