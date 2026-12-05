"""The operator face at /workshop (AI-388, ADR-005, AI-426): start, watch, review, publish.

Server-rendered Jinja2 + HTMX, the settled non-child pattern. Access is a
Clerk session: with Clerk unconfigured every route here answers 404 (the
workshop does not exist); a signed-in operator (Clerk `public_metadata.role ==
"operator"`) works globally, while any other signed-in user sees a "coming
soon" page. Every request resolves a WorkshopScope from the verified JWT, and
store partitioning threads through `scope.store_token`.

Runs execute on the engine their record names (ADR-012): in-process through
the RunManager as FastAPI background tasks (src/workshop/manager.py), or as a
Temporal workflow on the worker (src/workshop/temporal/runs.py). Progress is
read from the run record, plus the working folder's checkpoint dirs for
in-process runs; there is no parallel status store. Publish calls the pipeline's publish
step, which remains the only writer to published/.
"""

from __future__ import annotations

import json as _json
import logging
import re
import shutil
from datetime import UTC, datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Any, Protocol, get_args

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from src.api.auth import verify_clerk_session
from src.api.routes._nav import fapi_host, home_path
from src.api.routes._streaming import stream_object
from src.api.routes._templates import TEMPLATES_DIR, templates  # noqa: F401 — re-exported for tests
from src.config import Settings, get_settings
from src.pipeline.models import PREMISE_MAX_LENGTH, Language, Story, Theme
from src.pipeline.publish import (
    STAGED_PREFIX,
    STORY_FILE,
    PublishedStory,
    _build_client,
    _content_type,
    _publish_root,
    delete_staged_story,
    list_orphan_story_dirs,
    publish_story,
    published_manifests,
    stories_from_manifests,
    unpublish_story,
)
from src.workshop.manager import BEADS, RunManager
from src.workshop.records import (
    InvalidTransition,
    RunRecord,
    RunStore,
    StoryRequest,
    story_request_error_message,
)
from src.workshop.scope import WorkshopScope, resolve_scope
from src.workshop.temporal.runs import TemporalRuns

if TYPE_CHECKING:
    from collections.abc import Mapping

LIVE_STATES = frozenset({"queued", "running"})

router = APIRouter(prefix="/workshop")
logger = logging.getLogger(__name__)

# The failed note for a Temporal run whose workflow could not be started.
START_FAILED_NOTE = "the run could not be handed to the story worker"


class Publisher(Protocol):
    def __call__(self, story_id: str) -> None: ...


@lru_cache
def _default_manager() -> RunManager:
    settings = get_settings()
    return RunManager(RunStore(settings), settings)


def get_run_manager() -> RunManager:
    return _default_manager()


@lru_cache
def _default_temporal_runs() -> TemporalRuns:
    return TemporalRuns(get_settings())


def get_temporal_runs() -> TemporalRuns:
    """One per process (it holds the describe throttle); connects on first use."""
    return _default_temporal_runs()


Runs = Annotated[TemporalRuns, Depends(get_temporal_runs)]


async def begin_run(
    record: RunRecord, manager: RunManager, background: BackgroundTasks, runs: TemporalRuns
) -> None:
    """Run a submitted record on the engine it names (ADR-012 decision 11):
    a background task in this process, or a workflow on the worker."""
    if record.engine != "temporal":
        background.add_task(manager.execute, record)
        return
    try:
        await runs.start(record)
    except Exception:
        # A queued Temporal record is never reaped, so it must not stay queued.
        logger.exception(
            "run_start_failed", extra={"event": "run_start_failed", "run_id": record.id}
        )
        await run_in_threadpool(
            manager.store.save, record.advance("failed", error=START_FAILED_NOTE)
        )


def get_publisher() -> Publisher:
    def publish(story_id: str) -> None:
        publish_story(story_id, get_settings())

    return publish


def _require_workshop(settings: Annotated[Settings, Depends(get_settings)]) -> Settings:
    """404 unless Clerk is configured — the workshop's feature gate."""
    if not settings.clerk_publishable_key.get_secret_value() or not settings.clerk_jwks_url:
        raise HTTPException(status_code=404)
    return settings


WorkshopSettings = Annotated[Settings, Depends(_require_workshop)]
Manager = Annotated[RunManager, Depends(get_run_manager)]


def _base_ctx(settings: Settings, **extra: object) -> dict[str, object]:
    """Every gated template needs its door, the FAPI host, and the key."""
    return {
        "door": "workshop",
        "fapi_host": fapi_host(settings),
        "publishable_key": settings.clerk_publishable_key.get_secret_value(),
        **extra,
    }


async def _scope(request: Request, settings: Settings) -> WorkshopScope | None:
    """Resolve the caller's WorkshopScope, or None if unauthenticated.

    Raises 403 (via verify_clerk_session) for a disabled account.
    """
    claims = await verify_clerk_session(request, settings)
    if claims is None:
        return None
    return resolve_scope(claims)


def _sign_in_page(request: Request, settings: Settings, status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "auth/sign_in.html", _base_ctx(settings), status_code=status_code
    )


def _to_login() -> RedirectResponse:
    return RedirectResponse("/workshop", status_code=303)


def _record_or_404(manager: RunManager, scope: WorkshopScope, run_id: str) -> RunRecord:
    record = manager.store.load(scope.store_token, run_id)
    if record is None:
        raise HTTPException(status_code=404)
    return record


def _story_record_or_404(manager: RunManager, story_id: str) -> RunRecord:
    for record in manager.store.list_runs():
        if record.story_id == story_id:
            return record
    raise HTTPException(status_code=404)


def _checkpointed_steps(record: RunRecord, settings: Settings) -> list[str]:
    steps: list[str] = []
    if not settings.content_dir.is_dir():
        return steps
    for story_dir in sorted(settings.content_dir.iterdir()):
        if story_dir.is_dir() and story_dir.name.startswith(
            f"{record.request.theme}-{record.request.language}"
        ):
            steps.extend(sorted(step.name for step in story_dir.iterdir() if step.is_dir()))
    return steps


def progress_steps(record: RunRecord, settings: Settings) -> list[str]:
    """The beads the progress views fill as done.

    A Temporal run's steps happen on the worker, so they are read from its
    record (ADR-012 decision 6): every bead before the one in flight, as the
    folder-based view fills them. In-process runs keep the folder-based beads.
    """
    if record.engine != "temporal":
        return _checkpointed_steps(record, settings)
    if record.current_step in BEADS:
        return list(BEADS[: BEADS.index(record.current_step)])
    return list(record.completed_steps)


def _staged_story_summary(story_id: str | None, settings: Settings) -> dict[str, object] | None:
    """Load id, title, page_count for the run's staged story from the pending
    bucket. None when the run has no story; page_count 0 when it can't be read."""
    if story_id is None:
        return None
    try:
        obj = _build_client(settings).get_object(
            Bucket=settings.pending_bucket, Key=f"{STAGED_PREFIX}/{story_id}/{STORY_FILE}"
        )
        data = _json.loads(obj["Body"].read())
    except Exception:
        return {"id": story_id, "title": story_id, "page_count": 0}
    return {
        "id": story_id,
        "title": data.get("title", story_id),
        "page_count": len(data.get("pages", [])),
    }


def _rel_time(dt: datetime) -> str:
    """Human-readable relative time."""
    now = datetime.now(UTC)
    aware_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
    diff = now - aware_dt
    secs = int(diff.total_seconds())
    if secs < 90:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins} min ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours} h ago"
    if hours < 48:
        return "yesterday"
    return dt.strftime("%b %-d")


async def _dashboard_ctx(
    request: Request, settings: Settings, manager: RunManager, *, form_error: str | None = None
) -> dict[str, object]:
    def read_runs() -> list[RunRecord]:
        # One read of the store: the reaper sweeps the same list (AI-465), then
        # retire zombie runs before the bench renders them (AI-417).
        runs = manager.store.list_runs()
        reaped = {r.id: r for r in manager.reap_stale(runs)}
        return [reaped.get(r.id, r) for r in runs]

    runs = sorted(await run_in_threadpool(read_runs), key=lambda r: r.created_at, reverse=True)
    step_order = ["write", "revise", "safety", "narrate", "illustrate", "assemble"]

    def _fail_step(record: RunRecord) -> str | None:
        if record.state != "failed":
            return None
        if record.failed_step is not None:
            return record.failed_step
        done = set(_checkpointed_steps(record, settings))
        for s in step_order:
            if s not in done:
                return s
        return None

    run_extras = {
        r.id: {
            "fail_step": _fail_step(r),
            "rel_time_str": _rel_time(r.created_at),
        }
        for r in runs
    }
    debug = request.query_params.get("debug") == "1"
    return _base_ctx(
        settings,
        runs=runs,
        run_extras=run_extras,
        themes=get_args(Theme),
        languages=get_args(Language),
        live=LIVE_STATES,
        debug=debug,
        form_error=form_error,
        premise_max_length=PREMISE_MAX_LENGTH,
    )


@router.get("", response_class=HTMLResponse)
async def dashboard(request: Request, settings: WorkshopSettings, manager: Manager) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _sign_in_page(request, settings)
    if not scope.is_operator:
        # No dead-end: a signed-in parent belongs in the parent area.
        return RedirectResponse(home_path(scope.is_operator), status_code=303)

    ctx = await _dashboard_ctx(request, settings, manager)
    return templates.TemplateResponse(request, "workshop/dashboard.html", ctx)


@router.get("/library", response_class=HTMLResponse)
async def library(request: Request, settings: WorkshopSettings) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        return RedirectResponse(home_path(scope.is_operator), status_code=303)

    def read_library() -> tuple[list[PublishedStory], list[str]]:
        # Read every manifest once; the stories and the orphan check share it.
        manifests = published_manifests(settings)
        return (
            stories_from_manifests(manifests),
            list_orphan_story_dirs(settings, manifests=manifests),
        )

    published, orphans = await run_in_threadpool(read_library)
    stories = sorted(published, key=lambda s: (s.language, s.title))
    return templates.TemplateResponse(
        request,
        "workshop/library.html",
        _base_ctx(settings, stories=stories, orphans=orphans),
    )


def _listed(settings: Settings, story_id: str) -> list[PublishedStory]:
    """Every manifest row (any lane) that lists story_id."""
    return [
        story
        for story in stories_from_manifests(published_manifests(settings))
        if story.id == story_id
    ]


def _story_lanes(settings: Settings, story_id: str) -> list[str | None]:
    """The lanes (None = shared shelf, else a family token) whose manifests list story_id."""
    return sorted(
        {story.family_token for story in _listed(settings, story_id)}, key=lambda lane: lane or ""
    )


_ASSET_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


@router.get("/stories/{story_id}/cover")
async def private_story_cover(
    request: Request, settings: WorkshopSettings, story_id: str
) -> Response:
    """A family's private cover, for the operator library.

    Its bucket URL carries the family token, so the page loads it here and the
    family is found server-side (AI-497, M5). Shared-shelf covers keep their
    public URL and never come through this route.
    """
    scope = await _scope(request, settings)
    if scope is None or not scope.is_operator:
        raise HTTPException(status_code=404)

    def open_cover() -> tuple[Mapping[str, Any], str] | None:
        rows = [story for story in _listed(settings, story_id) if story.family_token]
        if len(rows) != 1 or not rows[0].cover:
            return None
        name = rows[0].cover.rsplit("/", 1)[-1]
        if not _ASSET_NAME.fullmatch(name) or ".." in name:
            return None
        key = f"{_publish_root(rows[0].family_token)}/stories/{story_id}/{name}"
        try:
            return _build_client(settings).get_object(Bucket=settings.r2_bucket, Key=key), name
        except Exception:
            return None

    opened = await run_in_threadpool(open_cover)
    if opened is None:
        raise HTTPException(status_code=404)
    obj, name = opened
    return stream_object(
        obj,
        media_type=_content_type(name),
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/stories/{story_id}/delete")
async def delete_published_story(
    request: Request,
    settings: WorkshopSettings,
    story_id: str,
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    # Moderation: the operator deletes a shared-shelf story or reaches into a
    # family's private overlay. The page posts only the story id; the family is
    # looked up here from the manifests, so no token ever reaches the page or
    # the request (AI-497, M5). A posted family_token field is ignored.
    lanes = await run_in_threadpool(_story_lanes, settings, story_id)
    if len(lanes) > 1:
        raise HTTPException(status_code=409, detail="story id is listed in more than one lane")
    # Listed nowhere: the shared-shelf lane, as before (asset cleanup only).
    await run_in_threadpool(
        unpublish_story, story_id, settings, family_token=lanes[0] if lanes else None
    )
    if request.headers.get("HX-Request"):
        return HTMLResponse("")
    return RedirectResponse("/workshop/library", status_code=303)


@router.post("/runs")
async def start_run(
    request: Request,
    settings: WorkshopSettings,
    manager: Manager,
    background: BackgroundTasks,
    runs: Runs,
    theme: Annotated[str, Form()],
    language: Annotated[str, Form()],
    premise: Annotated[str, Form()] = "",
    shape: Annotated[str, Form()] = "linear",
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    if shape not in ("linear", "branching"):
        raise HTTPException(status_code=400, detail=f"Unknown shape {shape!r}")
    try:
        story_request = StoryRequest(
            theme=theme,  # type: ignore[arg-type]
            language=language,  # type: ignore[arg-type]
            premise=premise or None,
            shape=shape,  # type: ignore[arg-type]
        )
    except ValidationError as error:
        ctx = await _dashboard_ctx(
            request, settings, manager, form_error=story_request_error_message(error)
        )
        return templates.TemplateResponse(request, "workshop/dashboard.html", ctx, status_code=422)
    record = await manager.submit(scope.store_token, story_request)
    await begin_run(record, manager, background, runs)
    return RedirectResponse(f"/workshop/runs/{record.id}", status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_page(
    request: Request, settings: WorkshopSettings, manager: Manager, run_id: str
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _sign_in_page(request, settings)
    if not scope.is_operator:
        return RedirectResponse(home_path(scope.is_operator), status_code=303)
    record = _record_or_404(manager, scope, run_id)
    staged_story = _staged_story_summary(record.story_id, settings)
    return templates.TemplateResponse(
        request,
        "workshop/run.html",
        _base_ctx(
            settings,
            record=record,
            steps=progress_steps(record, settings),
            live=LIVE_STATES,
            staged_story=staged_story,
            rel_time=_rel_time,
        ),
    )


@router.get("/runs/{run_id}/progress", response_class=HTMLResponse)
async def run_progress(
    request: Request, settings: WorkshopSettings, manager: Manager, runs: Runs, run_id: str
) -> HTMLResponse:
    scope = await _scope(request, settings)
    if scope is None or not scope.is_operator:
        raise HTTPException(status_code=404)

    def read_progress() -> tuple[RunRecord, dict[str, object] | None]:
        # Polled every 2 s: all of this stays off the event loop (AI-465).
        manager.reap_stale()  # a stale run's own poll heals it, so it stops polling (AI-417)
        record = _record_or_404(manager, scope, run_id)
        return record, _staged_story_summary(record.story_id, settings)

    record, staged_story = await run_in_threadpool(read_progress)
    # A Temporal run whose workflow closed without updating it heals here.
    record = await runs.reconcile(manager.store, record)
    return templates.TemplateResponse(
        request,
        "workshop/_progress.html",
        _base_ctx(
            settings,
            record=record,
            steps=progress_steps(record, settings),
            live=LIVE_STATES,
            staged_story=staged_story,
        ),
    )


@router.post("/runs/{run_id}/approve")
async def approve_run(
    request: Request,
    settings: WorkshopSettings,
    manager: Manager,
    publisher: Annotated[Publisher, Depends(get_publisher)],
    run_id: str,
) -> RedirectResponse:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    record = _record_or_404(manager, scope, run_id)
    if record.state != "staged":
        raise HTTPException(
            status_code=400,
            detail=f"Run is in {record.state} state, must be staged to approve",
        )
    if record.story_id is None:
        raise HTTPException(status_code=409, detail="The run has no staged story to publish")
    await run_in_threadpool(publisher, record.story_id)
    manager.store.save(record.advance("approved"))
    return _to_login()


@router.post("/runs/{run_id}/reject")
async def reject_run(
    request: Request, settings: WorkshopSettings, manager: Manager, run_id: str
) -> RedirectResponse:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    record = _record_or_404(manager, scope, run_id)
    try:
        manager.store.save(record.advance("rejected"))
    except InvalidTransition:
        raise HTTPException(status_code=400) from None
    return _to_login()


@router.post("/runs/{run_id}/again")
async def run_again(
    request: Request,
    settings: WorkshopSettings,
    manager: Manager,
    background: BackgroundTasks,
    runs: Runs,
    run_id: str,
) -> RedirectResponse:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    record = _record_or_404(manager, scope, run_id)
    new_record = await manager.submit(scope.store_token, record.request)
    await begin_run(new_record, manager, background, runs)
    return RedirectResponse(f"/workshop/runs/{new_record.id}", status_code=303)


@router.post("/runs/{run_id}/delete")
async def delete_run(
    request: Request, settings: WorkshopSettings, manager: Manager, run_id: str
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    record = _record_or_404(manager, scope, run_id)
    if record.state in LIVE_STATES:
        raise HTTPException(status_code=400)
    story_id = record.story_id
    if story_id is not None:
        # Identical requests share a story id via the content-addressed cache:
        # leave the story's artifacts (and its shelf entry) to any other run
        # that still points at it.
        sharing = [
            other
            for other in manager.store.list_runs()
            if other.id != record.id and other.story_id == story_id
        ]
        if not sharing:
            delete_staged_story(story_id, settings)
            shutil.rmtree(settings.content_dir / story_id, ignore_errors=True)
        if record.state == "approved" and not any(other.state == "approved" for other in sharing):
            await run_in_threadpool(unpublish_story, story_id, settings)
    manager.store.delete(scope.store_token, run_id)
    if request.headers.get("HX-Request"):
        return HTMLResponse("")
    return _to_login()


@router.post("/staged/{story_id}/delete")
async def delete_staged_story_route(
    request: Request, settings: WorkshopSettings, manager: Manager, story_id: str
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _to_login()
    if not scope.is_operator:
        raise HTTPException(status_code=403)
    record = _story_record_or_404(manager, story_id)
    if record.state in LIVE_STATES:
        raise HTTPException(status_code=400)
    if record.state not in {"staged", "failed", "rejected", "approved"}:
        raise HTTPException(status_code=400)
    if record.state == "approved":
        await run_in_threadpool(unpublish_story, story_id, settings)
    delete_staged_story(story_id, settings)
    shutil.rmtree(settings.content_dir / story_id, ignore_errors=True)
    updated = record.model_copy(update={"story_id": None})
    manager.store.save(updated)
    if request.headers.get("HX-Request"):
        return HTMLResponse("")
    return _to_login()


@router.get("/staged/{story_id}", response_class=HTMLResponse)
async def staged_story(
    request: Request, settings: WorkshopSettings, manager: Manager, story_id: str
) -> Response:
    scope = await _scope(request, settings)
    if scope is None:
        return _sign_in_page(request, settings)
    if not scope.is_operator:
        return RedirectResponse(home_path(scope.is_operator), status_code=303)
    client = _build_client(settings)
    bucket = settings.pending_bucket
    try:
        obj = client.get_object(Bucket=bucket, Key=f"{STAGED_PREFIX}/{story_id}/{STORY_FILE}")
    except Exception:
        raise HTTPException(status_code=404) from None
    story = Story.model_validate_json(obj["Body"].read())
    # Load run: prefer ?run= param, fall back to finding by story_id
    record = None
    run_id = request.query_params.get("run")
    if run_id:
        record = manager.store.load(scope.store_token, run_id)
    if record is None:
        for candidate in manager.store.list_runs():
            if candidate.story_id == story_id:
                record = candidate
                break
    return templates.TemplateResponse(
        request,
        "workshop/story.html",
        _base_ctx(
            settings,
            story=story,
            record=record,
            live=LIVE_STATES,
            rel_time=_rel_time,
        ),
    )


@router.get("/staged/{story_id}/assets/{name}")
async def staged_asset(
    request: Request, settings: WorkshopSettings, story_id: str, name: str
) -> Response:
    scope = await _scope(request, settings)
    if scope is None or not scope.is_operator:
        raise HTTPException(status_code=404)
    if "/" in name or ".." in name:
        raise HTTPException(status_code=404)

    def open_asset() -> Mapping[str, Any] | None:
        try:
            obj = _build_client(settings).get_object(
                Bucket=settings.pending_bucket, Key=f"{STAGED_PREFIX}/{story_id}/{name}"
            )
        except Exception:
            return None
        return obj

    # Opened in a thread, streamed in chunks: the review page requests every
    # image and narration at once, and none of them is held in memory whole.
    obj = await run_in_threadpool(open_asset)
    if obj is None:
        raise HTTPException(status_code=404)
    return stream_object(
        obj,
        media_type=_content_type(name),
        # Content-hashed names never change bytes: cache privately (AI-465).
        headers={"Cache-Control": "private, max-age=86400, immutable"},
    )
