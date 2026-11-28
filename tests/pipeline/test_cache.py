"""Behavior specs for the artifact cache — the two AI-357 acceptance behaviors.

The cache is the substance of the **Plain Python pipeline** decision
(docs/architecture.md): the filesystem working folder is the checkpoint store,
and re-running an unchanged story costs zero API calls.
"""

from collections.abc import Iterator
from pathlib import Path
from threading import Barrier, Thread

import boto3
import pytest
from moto import mock_aws
from mypy_boto3_s3 import S3Client

from src.pipeline.cache import ArtifactCache, R2CacheTier, cache_key, run_step


def test_cache_keys_are_stable_and_independent_of_input_ordering() -> None:
    """Given the same step inputs in two different key orders,
    When cache keys are computed,
    Then the keys match — and change as soon as any input value changes.
    """
    a = cache_key({"text": "shh", "voice": "v1"})
    b = cache_key({"voice": "v1", "text": "shh"})
    assert a == b
    assert a != cache_key({"text": "shh", "voice": "v2"})


def test_rerunning_a_step_with_unchanged_inputs_makes_zero_api_calls(tmp_path: Path) -> None:
    """Given a step artifact already persisted for these inputs,
    When the step runs again with unchanged inputs,
    Then the producer is never invoked — the re-run costs zero API calls.
    """
    cache = ArtifactCache(tmp_path / "story-1")
    calls = 0

    def produce() -> bytes:
        nonlocal calls
        calls += 1
        return b"artifact"

    inputs = {"text": "the water says shh", "model": "m"}
    first = run_step(cache, "narrate", inputs, produce)
    second = run_step(cache, "narrate", inputs, produce)

    assert first == second == b"artifact"
    assert calls == 1  # re-run with unchanged inputs: zero API calls


def test_a_failed_later_step_never_reruns_an_earlier_step(tmp_path: Path) -> None:
    """Given write succeeded and narrate then failed,
    When the whole pipeline is retried,
    Then write is served from disk and never re-produced — a failure at
    narrate never re-buys write (docs/architecture.md checkpoint rationale).
    """
    cache = ArtifactCache(tmp_path / "story-1")
    write_calls = 0

    def write_step() -> bytes:
        nonlocal write_calls
        write_calls += 1
        return b"story text"

    def narrate_step() -> bytes:
        raise RuntimeError("provider down")

    inputs = {"theme": "the_sleepy_sea"}
    run_step(cache, "write", inputs, write_step)
    with pytest.raises(RuntimeError):
        run_step(cache, "narrate", {"text": "story text"}, narrate_step)

    # Retry the whole pipeline: write is served from disk, not re-produced.
    run_step(cache, "write", inputs, write_step)
    assert write_calls == 1


def test_an_artifact_is_persisted_the_moment_it_is_produced(tmp_path: Path) -> None:
    """Given a step that just produced its artifact,
    When the step returns,
    Then the artifact already exists on disk at content/{story-id}/{step}/{key}.json.
    """
    cache = ArtifactCache(tmp_path / "story-1")
    key = cache_key({"x": 1})
    run_step(cache, "write", {"x": 1}, lambda: b"data")
    assert (tmp_path / "story-1" / "write" / f"{key}.json").read_bytes() == b"data"


def test_store_uses_a_unique_temp_path_for_concurrent_writers(tmp_path: Path) -> None:
    cache = ArtifactCache(tmp_path / "story-1")
    path = cache._path("write", "abc", ".json")
    barrier = Barrier(2)
    temp_paths: list[Path] = []
    errors: list[BaseException] = []

    original_replace = Path.replace

    def capture_replace(self: Path, target: Path) -> Path:
        if target == path:
            temp_paths.append(self)
            barrier.wait(timeout=5)
        return original_replace(self, target)

    def worker(data: bytes) -> None:
        try:
            cache.store("write", "abc", data)
        except BaseException as exc:
            errors.append(exc)

    threads = [Thread(target=worker, args=(b"one",)), Thread(target=worker, args=(b"two",))]

    Path.replace = capture_replace
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        Path.replace = original_replace

    assert not errors
    assert len(temp_paths) == 2
    assert temp_paths[0] != temp_paths[1]


# The R2 tier (move-pipeline-to-temporal task 2.1): a retried activity on a new
# container finds every artifact a finished step produced in the private
# pending bucket, so it never re-buys one.

PUBLIC_BUCKET = "cantastorie-published"
PENDING_BUCKET = "cantastorie-pending"


@pytest.fixture
def s3() -> Iterator[S3Client]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=PUBLIC_BUCKET)
        client.create_bucket(Bucket=PENDING_BUCKET)
        yield client


def _tiered(root: Path, s3: S3Client) -> ArtifactCache:
    return ArtifactCache(root / "story-1", remote=R2CacheTier(s3, PENDING_BUCKET))


def _keys(s3: S3Client, bucket: str) -> list[str]:
    return [obj["Key"] for obj in s3.list_objects_v2(Bucket=bucket).get("Contents", [])]


def test_a_store_with_the_r2_tier_writes_local_and_the_pending_bucket(
    tmp_path: Path, s3: S3Client
) -> None:
    cache = _tiered(tmp_path, s3)

    path = cache.store("illustrate", "abc", b"png-bytes", ".png")

    assert path.read_bytes() == b"png-bytes"
    assert _keys(s3, PENDING_BUCKET) == ["pending/cache/story-1/illustrate/abc.png"]
    body = s3.get_object(Bucket=PENDING_BUCKET, Key="pending/cache/story-1/illustrate/abc.png")
    assert body["Body"].read() == b"png-bytes"
    assert _keys(s3, PUBLIC_BUCKET) == []


def test_a_load_with_an_empty_local_folder_returns_the_r2_bytes_and_writes_local(
    tmp_path: Path, s3: S3Client
) -> None:
    _tiered(tmp_path / "first-container", s3).store("narrate", "k1", b"wav", ".wav")
    fresh = _tiered(tmp_path / "second-container", s3)

    assert fresh.load("narrate", "k1", ".wav") == b"wav"
    assert (tmp_path / "second-container" / "story-1" / "narrate" / "k1.wav").read_bytes() == b"wav"


def test_run_step_on_an_empty_disk_makes_no_provider_call_when_r2_holds_the_artifact(
    tmp_path: Path, s3: S3Client
) -> None:
    calls: list[str] = []

    def produce() -> bytes:
        calls.append("provider")
        return b"story"

    run_step(_tiered(tmp_path / "a", s3), "write", {"theme": "sea"}, produce)
    again = run_step(_tiered(tmp_path / "b", s3), "write", {"theme": "sea"}, produce)

    assert again == b"story"
    assert calls == ["provider"]
    assert _keys(s3, PUBLIC_BUCKET) == []


def test_a_miss_in_both_tiers_returns_none(tmp_path: Path, s3: S3Client) -> None:
    assert _tiered(tmp_path, s3).load("write", "missing") is None


def test_ensure_local_restores_a_stored_file_from_r2_by_its_local_path(
    tmp_path: Path, s3: S3Client
) -> None:
    path = _tiered(tmp_path / "a", s3).store("narrate", "p1.opt0", b"label", ".wav")
    fresh = _tiered(tmp_path / "b", s3)
    restored = fresh.story_dir / path.relative_to(tmp_path / "a" / "story-1")

    assert fresh.ensure_local(restored) is True
    assert restored.read_bytes() == b"label"
    assert fresh.ensure_local(fresh.story_dir / "narrate" / "never-stored.wav") is False


def test_without_the_tier_the_cache_stays_local_only(tmp_path: Path, s3: S3Client) -> None:
    cache = ArtifactCache(tmp_path / "story-1")
    cache.store("write", "abc", b"data")
    assert _keys(s3, PENDING_BUCKET) == []
    assert cache.ensure_local(cache.story_dir / "write" / "abc.json") is True
