"""A story run stops at the review gate (move-pipeline-to-temporal task 2.8).

A completed workflow leaves the record staged and unreviewed, and nothing in
the public bucket. The worker registers no publish, unpublish or manifest
writer, and, because a helper defined elsewhere could still reach one (the
limit of test_review_gate_boundary.py), every S3 call the run makes is
recorded: not one of them touches the public bucket.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from src.pipeline import publish, snapshots
from src.workshop.records import StoryRequest
from src.workshop.temporal.activities import StoryActivities
from tests.workshop.temporal.fakes import PUBLIC_BUCKET, Fakes, settings
from tests.workshop.temporal.harness import env, harness, loop, s3  # noqa: F401
from tests.workshop.temporal.test_review_gate_boundary import FORBIDDEN

if TYPE_CHECKING:
    import asyncio
    from pathlib import Path

    from mypy_boto3_s3 import S3Client
    from temporalio.testing import WorkflowEnvironment

pytestmark = pytest.mark.temporal


def _writers() -> set[object]:
    names = FORBIDDEN | {"publish_prompts", "write_manifest"}
    return {
        getattr(module, name)
        for module in (publish, snapshots)
        for name in names
        if hasattr(module, name)
    }


def test_the_worker_registers_no_publish_unpublish_or_manifest_writer(
    tmp_path: Path,
    s3: S3Client,  # noqa: F811
) -> None:
    registered = StoryActivities(settings(tmp_path), store=None, s3=s3).registered()  # type: ignore[arg-type]
    names = {fn.__name__ for fn in registered}
    assert names.isdisjoint(FORBIDDEN)
    assert not any("publish" in name or "manifest" in name for name in names)
    functions = {getattr(fn, "__func__", fn) for fn in registered}
    assert functions.isdisjoint(_writers())


def test_a_completed_run_is_staged_unreviewed_and_the_public_bucket_untouched(
    loop: asyncio.AbstractEventLoop,  # noqa: F811
    env: WorkflowEnvironment,  # noqa: F811
    s3: S3Client,  # noqa: F811
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, Any]] = []

    def record_call(params: dict[str, Any], model: Any, **_kwargs: Any) -> None:
        calls.append((model.name, params.get("Bucket")))

    s3.meta.events.register("before-parameter-build.s3.*", record_call)
    bench = harness(env, tmp_path, s3)
    run = bench.submit(StoryRequest(theme="the_sleepy_sea", language="it"))
    outcome = loop.run_until_complete(bench.run(run, Fakes()))
    s3.meta.events.unregister("before-parameter-build.s3.*", record_call)

    assert outcome.failure is None
    record = outcome.record
    assert record.state == "staged"
    assert record.reviewed is False
    assert record.reviewed_digest is None
    assert not record.fully_reviewed
    assert s3.list_objects_v2(Bucket=PUBLIC_BUCKET).get("KeyCount") == 0
    assert calls, "the hook saw the run's S3 traffic"
    assert {bucket for _op, bucket in calls} == {bench.settings.pending_bucket}
    writes = {op for op, _bucket in calls if op in {"PutObject", "CopyObject", "DeleteObject"}}
    assert writes  # staging and the record did write, to the pending bucket only
