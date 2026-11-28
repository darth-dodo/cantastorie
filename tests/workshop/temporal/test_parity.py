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
    Fakes,
    OutputModel,
    settings,
)
from tests.workshop.temporal.harness import env, harness, loop, s3  # noqa: F401

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal


def _fakes(shape: str) -> Fakes:
    return Fakes(write=OutputModel(BRANCHING_DRAFT)) if shape == "branching" else Fakes()


@pytest.mark.parametrize(
    ("language", "shape"), [("it", "linear"), ("en", "linear"), ("it", "branching")]
)
def test_both_engines_stage_byte_identical_story_json_under_the_same_id(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
    language: str,
    shape: str,
) -> None:
    request = StoryRequest(
        theme="the_sleepy_sea",
        language=language,  # type: ignore[arg-type]
        shape=shape,  # type: ignore[arg-type]
        premise="Una volpe trova una chiave dorata",
    )
    run_id = uuid.uuid4().hex

    inprocess_settings = settings(tmp_path / "inprocess")
    fakes = _fakes(shape)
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
    run = bench.submit(request, run_id=run_id)
    outcome = loop.run_until_complete(bench.run(run, _fakes(shape)))

    assert outcome.failure is None
    assert outcome.result == inprocess_prefix
    assert outcome.record.story_id == story_id
    temporal_json = s3.get_object(Bucket=PENDING_BUCKET, Key=f"{outcome.result}/{STORY_FILE}")[
        "Body"
    ].read()
    assert temporal_json == inprocess_json
