"""Both engines stage the same story (move-pipeline-to-temporal task 2.6).

The same request runs once through generate_story in-process and once through
StoryRunWorkflow, each with its own fresh disk and its own copy of the same
fakes, under the same run id. Both stage byte-identical story.json under the
same story id.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from src.pipeline.generate import generate_story
from src.pipeline.publish import STORY_FILE, delete_staged_story
from src.workshop.records import StoryRequest
from tests.workshop.temporal.fakes import (
    BRANCHING_DRAFT,
    PENDING_BUCKET,
    CountingTransport,
    Fakes,
    OutputModel,
    image_report,
    redrawing_image_handler,
    safety_report,
    settings,
)
from tests.workshop.temporal.harness import env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal


def _fakes(shape: str, revise_and_redraw: bool) -> Fakes:
    fakes = Fakes(write=OutputModel(BRANCHING_DRAFT)) if shape == "branching" else Fakes()
    if revise_and_redraw:
        # The first safety verdict fails once and the first judged image fails once.
        fakes.safety = OutputModel(safety_report(failing=("no_romance",)), safety_report())
        fakes.judge = OutputModel(image_report(failing=("calm",)), image_report())
        fakes.images = CountingTransport(redrawing_image_handler())
    return fakes


@pytest.mark.parametrize(
    ("language", "shape", "revise_and_redraw"),
    [
        ("it", "linear", False),
        ("en", "linear", False),
        ("it", "branching", False),
        # Review F6 on #220: the workflow holds both loops itself.
        ("it", "linear", True),
    ],
)
def test_both_engines_stage_byte_identical_story_json_under_the_same_id(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
    language: str,
    shape: str,
    revise_and_redraw: bool,
) -> None:
    request = StoryRequest(
        theme="the_sleepy_sea",
        language=language,  # type: ignore[arg-type]
        shape=shape,  # type: ignore[arg-type]
        premise="Una volpe trova una chiave dorata",
    )
    run_id = uuid.uuid4().hex

    inprocess_settings = settings(tmp_path / "inprocess")
    if revise_and_redraw:
        # One picture at a time, so the redrawn picture is the same on both engines.
        inprocess_settings = inprocess_settings.model_copy(update={"pipeline_media_concurrency": 1})
    fakes = _fakes(shape, revise_and_redraw)
    inprocess_prefix = generate_story(
        request.theme,
        request.language,
        inprocess_settings,
        shape=request.shape,
        premise=request.premise,
        run_nonce=run_id,
        write_model=fakes.write,
        safety_model=fakes.safety,
        revise_model=fakes.revise,
        narration_client=fakes.narration_client(),
        image_transport=fakes.images.transport(),
        image_safety_model=fakes.judge,
    )
    inprocess_json = s3.get_object(Bucket=PENDING_BUCKET, Key=f"{inprocess_prefix}/{STORY_FILE}")[
        "Body"
    ].read()
    story_id = inprocess_prefix.rsplit("/", 1)[-1]
    delete_staged_story(story_id, inprocess_settings, client=s3)

    bench = harness(env, tmp_path / "temporal", s3)
    bench.settings = bench.settings.model_copy(
        update={"pipeline_media_concurrency": inprocess_settings.pipeline_media_concurrency}
    )
    run = bench.submit(request, run_id=run_id)
    temporal_fakes = _fakes(shape, revise_and_redraw)
    outcome = loop.run_until_complete(bench.run(run, temporal_fakes))

    assert outcome.failure is None
    if revise_and_redraw:
        assert fakes.revise.calls == temporal_fakes.revise.calls == 1
        assert outcome.scheduled.count("revise") == 1
        assert outcome.scheduled.count("illustrate") == 2
        assert len(fakes.images.requests) == len(temporal_fakes.images.requests)
    assert outcome.result == inprocess_prefix
    assert outcome.record.story_id == story_id
    temporal_json = s3.get_object(Bucket=PENDING_BUCKET, Key=f"{outcome.result}/{STORY_FILE}")[
        "Body"
    ].read()
    assert temporal_json == inprocess_json
