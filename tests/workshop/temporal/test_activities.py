"""Story run activities (move-pipeline-to-temporal task 2.3), in ActivityEnvironment.

Each step activity calls the existing step function, saves its bead as the
record's ``current_step`` before any provider is reached, and returns
references (the Story text model, cache paths, verdict summaries), never image
or audio bytes. No Temporal server is needed: ActivityEnvironment runs each
activity in-process. Providers are the fakes in fakes.py; R2 is moto.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
import pytest
from moto import mock_aws
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from src.pipeline.models import Story
from src.pipeline.steps.illustrate import IllustrationSet
from src.pipeline.steps.image_safety import IMAGE_SAFETY_MAX_REGENERATIONS
from src.pipeline.steps.revise import MAX_REVISIONS
from src.workshop.records import RunStore, StoryRequest, new_run
from src.workshop.temporal.activities import (
    STEP_ACTIVITIES,
    AssembleInput,
    FailInput,
    IllustrateInput,
    JudgeInput,
    ReviseInput,
    RunRef,
    SafetyCheck,
    StagedInput,
    StageInput,
    StoryActivities,
    StoryStep,
)
from tests.workshop.temporal.fakes import (
    GOOD_DRAFT,
    PENDING_BUCKET,
    PUBLIC_BUCKET,
    CountingTransport,
    Fakes,
    OutputModel,
    a_branching_story,
    image_handler,
    image_report,
    narration_handler,
    safety_report,
    settings,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mypy_boto3_s3 import S3Client

    from src.config import Settings


@pytest.fixture
def s3() -> Iterator[S3Client]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=PUBLIC_BUCKET)
        client.create_bucket(Bucket=PENDING_BUCKET)
        yield client


@dataclass
class Bench:
    settings: Settings
    store: RunStore
    s3: S3Client
    run: RunRef
    seen_steps: list[str | None]

    def activities(self, fakes: Fakes) -> StoryActivities:
        return StoryActivities(self.settings, self.store, s3=self.s3, providers=fakes.providers())

    def record_step(self) -> None:
        record = self.store.load(self.run.family_token, self.run.run_id)
        assert record is not None
        self.seen_steps.append(record.current_step)


@pytest.fixture
def bench(tmp_path: Path, s3: S3Client) -> Bench:
    run_settings = settings(tmp_path)
    store = RunStore(run_settings, client=s3)
    record = new_run(
        "a" * 32,
        StoryRequest(theme="the_sleepy_sea", language="it", premise="Lucia trova una chiave"),
        engine="temporal",
    )
    store.save(record)
    return Bench(run_settings, store, s3, RunRef(run_id=record.id, family_token="a" * 32), [])


def _run(fn: object, *args: object) -> object:
    return ActivityEnvironment().run(fn, *args)  # type: ignore[arg-type]


def _wire(value: object) -> bytes:
    """What the activity's result looks like on the way to Temporal (before the codec)."""
    payloads = pydantic_data_converter.payload_converter.to_payloads([value])
    return b"".join(payload.data for payload in payloads)


def _keys(s3: S3Client, bucket: str, prefix: str = "") -> list[str]:
    response = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    return [obj["Key"] for obj in response.get("Contents", [])]


def _written(bench: Bench) -> Story:
    fakes = Fakes(write=OutputModel(GOOD_DRAFT, on_call=bench.record_step))
    story = _run(bench.activities(fakes).write, bench.run)
    assert isinstance(story, Story)
    return story


def _narrated(bench: Bench, story: Story) -> Story:
    narrated = _run(bench.activities(Fakes()).narrate_pages, StoryStep(run=bench.run, story=story))
    assert isinstance(narrated, Story)
    return narrated


def test_the_step_activities_cover_every_pipeline_step() -> None:
    assert [a.__name__ for a in STEP_ACTIVITIES] == [
        "mark_running",
        "write",
        "safety",
        "revise",
        "narrate_pages",
        "narrate_choice_labels",
        "illustrate",
        "judge_images",
        "assemble",
        "narrate_prompts",
        "stage",
        "mark_staged",
        "mark_failed",
    ]


def test_mark_running_moves_a_queued_record_to_running_once(bench: Bench) -> None:
    acts = bench.activities(Fakes())
    _run(acts.mark_running, bench.run)
    _run(acts.mark_running, bench.run)
    record = bench.store.load(bench.run.family_token, bench.run.run_id)
    assert record is not None and record.state == "running"


def test_write_marks_its_step_first_reads_the_premise_from_the_record_and_returns_text(
    bench: Bench,
) -> None:
    seen_prompts: list[str] = []
    model = OutputModel(GOOD_DRAFT, on_call=bench.record_step)
    original = model.function

    def capture(messages, info):  # type: ignore[no-untyped-def]
        seen_prompts.append(str(messages))
        return original(messages, info)  # type: ignore[misc]

    model.function = capture  # type: ignore[assignment]
    story = _run(bench.activities(Fakes(write=model)).write, bench.run)

    assert isinstance(story, Story)
    assert bench.seen_steps == ["write"]
    assert any("Lucia trova una chiave" in prompt for prompt in seen_prompts)
    cached = _keys(bench.s3, PENDING_BUCKET, f"pending/cache/{story.id}/write/")
    assert len(cached) == 1


def test_safety_returns_no_failures_for_a_passing_story_with_one_judge_call(bench: Bench) -> None:
    story = _written(bench)
    judge = OutputModel(safety_report(), on_call=bench.record_step)
    result = _run(
        bench.activities(Fakes(safety=judge)).safety,
        SafetyCheck(run=bench.run, story=story, attempt=0),
    )
    assert result.failures == []  # type: ignore[attr-defined]
    assert judge.calls == 1
    assert bench.seen_steps[-1] == "safety"


def test_safety_returns_failures_while_a_revise_is_left(bench: Bench) -> None:
    story = _written(bench)
    judge = OutputModel(safety_report(failing=("no_romance",)))
    result = _run(
        bench.activities(Fakes(safety=judge)).safety,
        SafetyCheck(run=bench.run, story=story, attempt=0),
    )
    assert [f.split(":")[0] for f in result.failures] == ["safety/no_romance"]  # type: ignore[attr-defined]


def test_safety_rejects_finally_once_the_revisions_are_spent(bench: Bench) -> None:
    story = _written(bench)
    judge = OutputModel(safety_report(failing=("no_romance",)))
    with pytest.raises(ApplicationError) as rejected:
        _run(
            bench.activities(Fakes(safety=judge)).safety,
            SafetyCheck(run=bench.run, story=story, attempt=MAX_REVISIONS),
        )
    assert rejected.value.type == "StoryRejectedError"
    assert rejected.value.non_retryable
    assert judge.calls == 1


def test_revise_marks_its_step_and_returns_the_rewritten_story(bench: Bench) -> None:
    story = _written(bench)
    reviser = OutputModel(
        {"title": story.title, "pages": [p.text.replace("sings", "hums") for p in story.pages]},
        on_call=bench.record_step,
    )
    revised = _run(
        bench.activities(Fakes(revise=reviser)).revise,
        ReviseInput(run=bench.run, story=story, failures=["safety/no_romance: a kiss"]),
    )
    assert isinstance(revised, Story)
    assert revised.id == story.id
    assert "hums" in revised.pages[0].text
    assert bench.seen_steps[-1] == "revise"


def test_narrate_pages_returns_cached_paths_never_audio_bytes(bench: Bench) -> None:
    story = _written(bench)
    narration = CountingTransport(narration_handler, before=lambda _r: bench.record_step())
    fakes = Fakes(narration=narration)
    narrated = _run(bench.activities(fakes).narrate_pages, StoryStep(run=bench.run, story=story))

    assert isinstance(narrated, Story)
    assert all(page.audio is not None and Path(page.audio.file).exists() for page in narrated.pages)
    assert bench.seen_steps[-1] == "narrate"
    assert b"wav:" not in _wire(narrated)
    assert _keys(bench.s3, PENDING_BUCKET, f"pending/cache/{story.id}/narrate/")


def test_narrate_choice_labels_puts_the_label_copies_in_the_r2_tier(bench: Bench) -> None:
    story = _narrated(bench, a_branching_story())
    labelled = _run(
        bench.activities(Fakes()).narrate_choice_labels, StoryStep(run=bench.run, story=story)
    )
    assert isinstance(labelled, Story)
    choice = next(page for page in labelled.pages if page.choice is not None)
    names = {Path(option.audio.file).name for option in choice.choice.options if option.audio}  # type: ignore[union-attr]
    cached = {key.rsplit("/", 1)[-1] for key in _keys(bench.s3, PENDING_BUCKET, "pending/cache/")}
    assert names and names <= cached
    assert b"wav:" not in _wire(labelled)


def test_illustrate_heartbeats_and_returns_image_paths_never_image_bytes(bench: Bench) -> None:
    story = _narrated(bench, _written(bench))
    images = CountingTransport(image_handler, before=lambda _r: bench.record_step())
    env = ActivityEnvironment()
    beats: list[object] = []
    env.on_heartbeat = lambda *details: beats.append(details)
    illustrations = env.run(
        bench.activities(Fakes(images=images)).illustrate,
        IllustrateInput(run=bench.run, story=story, regenerations={}),
    )

    assert illustrations.cover.exists()
    assert len(illustrations.page_images) == len(story.pages)
    assert set(bench.seen_steps[-len(images.requests) :]) == {"illustrate"}
    assert beats
    assert b"png:" not in _wire(illustrations)
    # Identical page texts share one image key, so count distinct prompts.
    bought = {request.content for request in images.requests}
    assert len(_keys(bench.s3, PENDING_BUCKET, f"pending/cache/{story.id}/illustrate/")) == len(
        bought
    )


def _illustrated(bench: Bench) -> tuple[Story, IllustrationSet]:
    story = _narrated(bench, _written(bench))
    illustrations = _run(
        bench.activities(Fakes()).illustrate,
        IllustrateInput(run=bench.run, story=story, regenerations={}),
    )
    assert isinstance(illustrations, IllustrationSet)
    return story, illustrations


def test_judge_images_passes_calm_pictures(bench: Bench) -> None:
    story, illustrations = _illustrated(bench)
    judge = OutputModel(image_report(), on_call=bench.record_step)
    calm = _run(
        bench.activities(Fakes(judge=judge)).judge_images,
        JudgeInput(run=bench.run, story=story, illustrations=illustrations, regenerations={}),
    )
    assert calm.redraws is None  # type: ignore[attr-defined]
    assert judge.calls >= 1
    assert set(bench.seen_steps[-judge.calls :]) == {"illustrate"}


def test_judge_images_asks_for_redraws_then_rejects_past_the_bound(bench: Bench) -> None:
    story, illustrations = _illustrated(bench)
    busy = OutputModel(image_report(failing=("calm",)))
    again = _run(
        bench.activities(Fakes(judge=busy)).judge_images,
        JudgeInput(run=bench.run, story=story, illustrations=illustrations, regenerations={}),
    )
    redraws = again.redraws  # type: ignore[attr-defined]
    assert redraws is not None and set(redraws.values()) == {1}

    with pytest.raises(ApplicationError) as rejected:
        _run(
            bench.activities(Fakes(judge=busy)).judge_images,
            JudgeInput(
                run=bench.run,
                story=story,
                illustrations=illustrations,
                regenerations=dict.fromkeys(redraws, IMAGE_SAFETY_MAX_REGENERATIONS),
            ),
        )
    assert rejected.value.type == "ImageSafetyRejectedError"
    assert rejected.value.non_retryable


def test_assemble_and_stage_restore_their_inputs_from_r2_on_an_empty_disk(
    bench: Bench,
) -> None:
    story = _narrated(bench, _written(bench))
    acts = bench.activities(Fakes())
    illustrations = _run(
        acts.illustrate, IllustrateInput(run=bench.run, story=story, regenerations={})
    )
    shutil.rmtree(bench.settings.content_dir)

    assembled = _run(
        acts.assemble, AssembleInput(run=bench.run, story=story, illustrations=illustrations)
    )
    assert b"png:" not in _wire(assembled) and b"wav:" not in _wire(assembled)
    shutil.rmtree(bench.settings.content_dir)

    prefix = _run(acts.stage, StageInput(run=bench.run, assembled=assembled))  # type: ignore[arg-type]
    assert prefix == f"pending/staged/{story.id}"
    assert f"pending/staged/{story.id}/story.json" in _keys(bench.s3, PENDING_BUCKET)
    assert _keys(bench.s3, PUBLIC_BUCKET) == []
    record = bench.store.load(bench.run.family_token, bench.run.run_id)
    assert record is not None and record.current_step == "assemble"


def test_narrate_prompts_stages_the_italian_prompts_once(bench: Bench) -> None:
    narration = CountingTransport(narration_handler)
    acts = bench.activities(Fakes(narration=narration))
    assert _run(acts.narrate_prompts, bench.run) is True
    bought = len(narration.requests)
    assert bought > 0
    assert _run(acts.narrate_prompts, bench.run) is False
    assert len(narration.requests) == bought
    assert _keys(bench.s3, PENDING_BUCKET, "pending/staged/prompts/it/")


def test_mark_staged_and_mark_failed_close_the_record(bench: Bench) -> None:
    acts = bench.activities(Fakes())
    _run(acts.mark_running, bench.run)
    _run(acts.mark_failed, FailInput(run=bench.run, error="boom", failed_step="narrate"))
    failed = bench.store.load(bench.run.family_token, bench.run.run_id)
    assert failed is not None
    assert (failed.state, failed.error, failed.failed_step) == ("failed", "boom", "narrate")

    bench.store.save(failed.advance("queued"))
    _run(acts.mark_running, bench.run)
    _run(acts.mark_staged, StagedInput(run=bench.run, story_id="story-1"))
    _run(acts.mark_staged, StagedInput(run=bench.run, story_id="story-1"))
    staged = bench.store.load(bench.run.family_token, bench.run.run_id)
    assert staged is not None
    assert (staged.state, staged.story_id, staged.reviewed) == ("staged", "story-1", False)
    # A late failure never overwrites a staged run.
    _run(acts.mark_failed, FailInput(run=bench.run, error="late", failed_step="assemble"))
    still = bench.store.load(bench.run.family_token, bench.run.run_id)
    assert still is not None and still.state == "staged"
