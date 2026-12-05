"""Story run activities: one per pipeline step (ADR-012, design decisions 1 to 6).

Each step activity saves its bead as the record's ``current_step`` first, then
calls the existing step function against the story's content-addressed cache
with the R2 tier on, so a retry on any container is a lookup for every
artifact a finished step produced. Inputs and results are small Pydantic
models: the run reference, the Story text model, cache paths and verdict
summaries. Image and audio bytes never leave the activity; a step that needs
a file another container wrote restores it from the R2 tier by its path.

The activities are synchronous, like the pipeline, and the worker runs them on
a one-thread executor (one generation step at a time, as today). None of them
publishes, unpublishes or writes a manifest: a run ends at ``stage``, in the
private pending bucket, and publishing stays an approve route bound to the
reviewed bytes.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Concatenate, cast

from pydantic import BaseModel
from temporalio import activity
from temporalio.exceptions import ApplicationError

from src.observability import run_context, timed_step
from src.pipeline.cache import ArtifactCache, R2CacheTier
from src.pipeline.generate import prompts_already_staged
from src.pipeline.models import Language, Story
from src.pipeline.prompts import prompt_cache
from src.pipeline.providers import build_model
from src.pipeline.publish import _build_client, stage_story
from src.pipeline.steps.assemble import AssembledStory, assemble_story
from src.pipeline.steps.illustrate import IllustrationSet, illustrate_story
from src.pipeline.steps.image_safety import judge_round, shown_images
from src.pipeline.steps.narrate import narrate_choice_labels, narrate_pages, synthesize_utterances
from src.pipeline.steps.revise import MAX_REVISIONS, gate_failures, reject_story, revise_story
from src.pipeline.steps.safety import safety_gate
from src.pipeline.steps.write import derive_story_id, write_story
from src.workshop.records import ConcurrentModificationError, RunRecord, RunStore
from src.workshop.temporal.retries import as_activity_error

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from datetime import timedelta

    import httpx
    from mypy_boto3_s3 import S3Client
    from pydantic_ai.models import Model

    from src.config import Settings
    from src.pipeline.providers import NarrationClient

# How often a long step tells the server it is alive. The SDK throttles what
# reaches the server to one per 0.8 x the heartbeat timeout (ADR-012 cost).
HEARTBEAT_EVERY_SECONDS = 10.0
# Conditional-write attempts on the run record before a step gives up.
_RECORD_ATTEMPTS = 5


class RunRef(BaseModel):
    """What the workflow carries: the run id and the token that finds its record.

    Both stay inside the encrypted payload; the premise is read from the record.
    """

    run_id: str
    family_token: str
    # How long a provider step may go without a heartbeat before the server
    # retries it on another worker. Input, not a constant, so the worker-stop
    # test can shorten it; old histories decode with the default.
    heartbeat_timeout_seconds: int = 60


class StoryStep(BaseModel):
    run: RunRef
    story: Story


class SafetyCheck(BaseModel):
    run: RunRef
    story: Story
    # Revisions already made; the gate rejects finally at MAX_REVISIONS.
    attempt: int


class GateResult(BaseModel):
    """The named failures for a targeted rewrite; empty when the story passed."""

    failures: list[str]


class ReviseInput(BaseModel):
    run: RunRef
    story: Story
    failures: list[str]


class IllustrateInput(BaseModel):
    run: RunRef
    story: Story
    regenerations: dict[str, int]


class JudgeInput(BaseModel):
    run: RunRef
    story: Story
    illustrations: IllustrationSet
    regenerations: dict[str, int]


class JudgeResult(BaseModel):
    """None when every shown image passed, else the next redraw count per slot."""

    redraws: dict[str, int] | None


class AssembleInput(BaseModel):
    run: RunRef
    story: Story
    illustrations: IllustrationSet


class StageInput(BaseModel):
    run: RunRef
    assembled: AssembledStory


class StagedInput(BaseModel):
    run: RunRef
    story_id: str


class FailInput(BaseModel):
    run: RunRef
    error: str
    failed_step: str | None


@dataclass
class Providers:
    """The provider seams generate_story already takes; None means the real one."""

    write_model: Model | None = None
    safety_model: Model | None = None
    revise_model: Model | None = None
    narration_client: NarrationClient | None = None
    image_transport: httpx.BaseTransport | None = None
    image_safety_model: Model | None = None


def beat_interval(heartbeat_timeout: timedelta | None) -> float:
    """At least three beats per heartbeat timeout, and never slower than the default."""
    if heartbeat_timeout is None:
        return HEARTBEAT_EVERY_SECONDS
    return min(HEARTBEAT_EVERY_SECONDS, heartbeat_timeout.total_seconds() / 3)


@contextlib.contextmanager
def _heartbeating() -> Iterator[None]:
    """Heartbeat while a long step runs, from a thread that shares the activity context.

    The step fans its images and clips out over a thread pool that does not
    carry the activity context, so the beat comes from one ticker instead.
    When the worker dies the beats stop and the server retries the step
    elsewhere after the heartbeat timeout.
    """
    stop = threading.Event()
    context = contextvars.copy_context()

    every = beat_interval(activity.info().heartbeat_timeout)

    def beat() -> None:
        activity.heartbeat()
        while not stop.wait(every):
            activity.heartbeat()

    ticker = threading.Thread(target=context.run, args=(beat,), daemon=True)
    ticker.start()
    try:
        yield
    finally:
        stop.set()
        ticker.join()


def _step[**P, R](
    fn: Callable[Concatenate[StoryActivities, P], R],
) -> Callable[Concatenate[StoryActivities, P], R]:
    """Run an activity body under the run's log context and classify its failure."""

    @functools.wraps(fn)
    def wrapper(self: StoryActivities, *args: P.args, **kwargs: P.kwargs) -> R:
        # Every activity takes one argument: the run, or a model carrying it.
        arg = args[0]
        ref = arg if isinstance(arg, RunRef) else cast("RunRef", getattr(arg, "run"))  # noqa: B009
        try:
            with run_context(ref.run_id):
                return fn(self, *args, **kwargs)
        except Exception as error:
            converted = as_activity_error(error)
            if converted is error:
                raise
            raise converted from error

    return cast("Callable[Concatenate[StoryActivities, P], R]", wrapper)


class StoryActivities:
    """The activities one worker registers, bound to its settings and providers."""

    def __init__(
        self,
        settings: Settings,
        store: RunStore,
        *,
        s3: S3Client | None = None,
        providers: Providers | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._s3 = s3 if s3 is not None else _build_client(settings)
        self._providers = providers or Providers()

    def registered(self) -> list[Callable[..., Any]]:
        """The bound activities a worker registers, in pipeline order."""
        return [getattr(self, fn.__name__) for fn in STEP_ACTIVITIES]

    # -- record helpers -------------------------------------------------

    def _update(self, run: RunRef, change: Callable[[RunRecord], RunRecord | None]) -> RunRecord:
        """Load, change and conditionally save the record, retrying a lost race."""
        for _ in range(_RECORD_ATTEMPTS):
            record = self._load(run)
            changed = change(record)
            if changed is None or changed is record:
                return record
            try:
                self._store.save(changed)
            except ConcurrentModificationError:
                continue
            return changed
        raise ConcurrentModificationError(f"run record {run.run_id} kept conflicting")

    def _load(self, run: RunRef) -> RunRecord:
        record = self._store.load(run.family_token, run.run_id)
        if record is None:
            raise ApplicationError("the run record is missing", non_retryable=True)
        return record

    def _enter(self, run: RunRef, bead: str) -> RunRecord:
        return self._update(run, lambda record: record.at_step(bead))

    def _cache(self, story_id: str) -> ArtifactCache:
        return ArtifactCache(
            self._settings.content_dir / story_id,
            remote=R2CacheTier(self._s3, self._settings.pending_bucket),
        )

    def _restore(self, cache: ArtifactCache, paths: list[Path]) -> None:
        """Bring back every file a step on another container left in the R2 tier."""
        for path in paths:
            cache.ensure_local(path)

    # -- lifecycle --------------------------------------------------------

    @activity.defn
    @_step
    def mark_running(self, run: RunRef) -> None:
        self._update(run, lambda r: r.advance("running") if r.state == "queued" else None)

    @activity.defn
    @_step
    def mark_staged(self, staged: StagedInput) -> None:
        def stage(record: RunRecord) -> RunRecord | None:
            if record.state == "staged" and record.story_id == staged.story_id:
                return None
            return record.advance("staged", story_id=staged.story_id)

        self._update(staged.run, stage)

    @activity.defn
    @_step
    def mark_failed(self, failure: FailInput) -> None:
        def fail(record: RunRecord) -> RunRecord | None:
            if record.state not in ("queued", "running"):
                return None  # never overwrite a staged or already failed run
            return record.advance("failed", error=failure.error, failed_step=failure.failed_step)

        self._update(failure.run, fail)

    # -- authoring ----------------------------------------------------------

    @activity.defn
    @_step
    def write(self, run: RunRef) -> Story:
        record = self._enter(run, "write")
        request = record.request
        story_id = derive_story_id(
            request.theme,
            request.language,
            self._settings,
            request.premise,
            shape=request.shape,
            run_nonce=run.run_id,
        )
        with _heartbeating(), timed_step("write", shape=request.shape):
            return write_story(
                request.theme,
                request.language,
                self._settings,
                self._cache(story_id),
                model=self._providers.write_model,
                premise=request.premise,
                shape=request.shape,
                run_nonce=run.run_id,
            )

    @activity.defn
    @_step
    def safety(self, check: SafetyCheck) -> GateResult:
        self._enter(check.run, "safety")
        story = check.story
        with _heartbeating(), timed_step("safety", story_id=story.id, attempt=check.attempt):
            report = safety_gate(
                story, self._settings, self._cache(story.id), model=self._providers.safety_model
            )
        failures = gate_failures(story, report)
        if failures and check.attempt >= MAX_REVISIONS:
            raise reject_story(story, failures, check.attempt)
        return GateResult(failures=failures)

    @activity.defn
    @_step
    def revise(self, rewrite: ReviseInput) -> Story:
        self._enter(rewrite.run, "revise")
        story = rewrite.story
        with (
            _heartbeating(),
            timed_step("revise", story_id=story.id, failures=len(rewrite.failures)),
        ):
            return revise_story(
                story,
                rewrite.failures,
                self._settings,
                self._cache(story.id),
                model=self._providers.revise_model,
            )

    # -- media --------------------------------------------------------------

    @activity.defn
    @_step
    def narrate_pages(self, step: StoryStep) -> Story:
        self._enter(step.run, "narrate")
        story = step.story
        with _heartbeating(), timed_step("narrate", story_id=story.id, pages=len(story.pages)):
            pages = narrate_pages(
                story.pages,
                story.language,
                self._settings,
                self._cache(story.id),
                self._providers.narration_client,
            )
        return story.model_copy(update={"pages": pages})

    @activity.defn
    @_step
    def narrate_choice_labels(self, step: StoryStep) -> Story:
        self._enter(step.run, "narrate")
        story = step.story
        cache = self._cache(story.id)
        # The labels' cached clips come back from R2 if this disk is new; the
        # per-option copies beside them are put in the R2 tier for assemble.
        with _heartbeating(), timed_step("narrate_choice_labels", story_id=story.id):
            pages = narrate_choice_labels(
                story.pages,
                story.language,
                self._settings,
                cache,
                client=self._providers.narration_client,
            )
            for page in pages:
                for option in page.choice.options if page.choice is not None else ():
                    if option.audio is not None:
                        copy = Path(option.audio.file)
                        cache.store(copy.parent.name, copy.stem, copy.read_bytes(), copy.suffix)
        return story.model_copy(update={"pages": pages})

    @activity.defn
    @_step
    def illustrate(self, step: IllustrateInput) -> IllustrationSet:
        self._enter(step.run, "illustrate")
        story = step.story
        with _heartbeating(), timed_step("illustrate", story_id=story.id):
            return illustrate_story(
                story,
                self._settings,
                self._cache(story.id),
                transport=self._providers.image_transport,
                regenerations=step.regenerations,
            )

    @activity.defn
    @_step
    def judge_images(self, step: JudgeInput) -> JudgeResult:
        self._enter(step.run, "illustrate")
        story = step.story
        cache = self._cache(story.id)
        shown = shown_images(step.illustrations)
        self._restore(cache, list(shown.values()))
        model = self._providers.image_safety_model
        if model is None:
            model = build_model(self._settings.image_safety_model, self._settings)
        with _heartbeating(), timed_step("image_safety", story_id=story.id, images=len(shown)):
            redraws = judge_round(
                story, step.illustrations, step.regenerations, self._settings, cache, model=model
            )
        return JudgeResult(redraws=redraws)

    @activity.defn
    @_step
    def assemble(self, step: AssembleInput) -> AssembledStory:
        self._enter(step.run, "assemble")
        story = step.story
        cache = self._cache(story.id)
        self._restore(cache, _story_files(story, step.illustrations))
        with timed_step("assemble", story_id=story.id):
            return assemble_story(story, step.illustrations)

    @activity.defn
    @_step
    def narrate_prompts(self, run: RunRef) -> bool:
        """Stage the Italian spoken prompts unless the pending bucket holds them all.

        The bead stays where it is (assemble): the prompts are story-independent
        and their failure is named narrate, as on the in-process engine.
        """
        language: Language = self._load(run).request.language
        if language != "it" or prompts_already_staged(self._s3, self._settings, language):
            return False
        cache = ArtifactCache(
            prompt_cache(self._settings).story_dir,
            remote=R2CacheTier(self._s3, self._settings.pending_bucket),
        )
        with _heartbeating(), timed_step("narrate_prompts"):
            synthesize_utterances(
                self._settings,
                cache,
                out_dir=self._settings.staging_dir,
                language=language,
                client=self._providers.narration_client,
                s3_client=self._s3,
            )
        return True

    @activity.defn
    @_step
    def stage(self, step: StageInput) -> str:
        self._enter(step.run, "assemble")
        assembled = step.assembled
        self._restore(self._cache(assembled.story.id), list(assembled.assets.values()))
        with timed_step("stage", story_id=assembled.story.id):
            return stage_story(assembled, self._settings, client=self._s3)


def _story_files(story: Story, illustrations: IllustrationSet) -> list[Path]:
    """Every local file assemble reads: page and label audio, images, cards, cover."""
    files = [Path(page.audio.file) for page in story.pages if page.audio is not None]
    for page in story.pages:
        for option in page.choice.options if page.choice is not None else ():
            if option.audio is not None:
                files.append(Path(option.audio.file))
    files.extend(illustrations.page_images.values())
    files.extend(illustrations.card_images.values())
    files.append(illustrations.cover)
    return files


# Every activity a story run worker registers, in pipeline order. The review
# gate test checks that none of them reaches a publish or manifest writer.
STEP_ACTIVITIES: list[Callable[..., Any]] = [
    StoryActivities.mark_running,
    StoryActivities.write,
    StoryActivities.safety,
    StoryActivities.revise,
    StoryActivities.narrate_pages,
    StoryActivities.narrate_choice_labels,
    StoryActivities.illustrate,
    StoryActivities.judge_images,
    StoryActivities.assemble,
    StoryActivities.narrate_prompts,
    StoryActivities.stage,
    StoryActivities.mark_staged,
    StoryActivities.mark_failed,
]
