"""Content-addressed artifact cache: the filesystem is the checkpoint store.

Every artifact persists to the story working folder the moment it is
produced; a step's cache key is a hash of its inputs, so unchanged inputs
are a pure lookup and cost zero API calls.

An optional R2 tier (ADR-012) mirrors every artifact to the private pending
bucket at ``pending/cache/{story-id}/{step}/{key}{suffix}``. A load checks the
local disk first, then R2, and writes the local copy on an R2 hit, so a step
retried on a new container with an empty disk re-buys nothing. The tier never
touches the public bucket. An R2 lifecycle rule expires ``pending/cache/``.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from mypy_boto3_s3 import S3Client

CACHE_PREFIX = "pending/cache"
_MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


def cache_key(inputs: Mapping[str, object]) -> str:
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class R2CacheTier:
    """The second cache tier: one object per artifact in the pending bucket."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    @staticmethod
    def key(story_id: str, step: str, name: str) -> str:
        return f"{CACHE_PREFIX}/{story_id}/{step}/{name}"

    def get(self, story_id: str, step: str, name: str) -> bytes | None:
        try:
            obj = self._client.get_object(Bucket=self._bucket, Key=self.key(story_id, step, name))
        except ClientError as error:
            if str(error.response.get("Error", {}).get("Code")) in _MISSING_CODES:
                return None
            raise
        return obj["Body"].read()

    def put(self, story_id: str, step: str, name: str, data: bytes) -> None:
        self._client.put_object(Bucket=self._bucket, Key=self.key(story_id, step, name), Body=data)


def _write_atomically(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.urandom(8).hex()}")
    tmp.write_bytes(data)
    tmp.replace(path)  # atomic: a crash never leaves a torn artifact


class ArtifactCache:
    def __init__(self, story_dir: Path, *, remote: R2CacheTier | None = None) -> None:
        self.story_dir = story_dir
        self.remote = remote

    @property
    def story_id(self) -> str:
        return self.story_dir.name

    def _path(self, step: str, key: str, suffix: str) -> Path:
        return self.story_dir / step / f"{key}{suffix}"

    def load(self, step: str, key: str, suffix: str = ".json") -> bytes | None:
        path = self._path(step, key, suffix)
        if path.exists():
            return path.read_bytes()
        if self.remote is None:
            return None
        data = self.remote.get(self.story_id, step, path.name)
        if data is not None:
            _write_atomically(path, data)
        return data

    def store(self, step: str, key: str, data: bytes, suffix: str = ".json") -> Path:
        path = self._path(step, key, suffix)
        _write_atomically(path, data)
        if self.remote is not None:
            self.remote.put(self.story_id, step, path.name, data)
        return path

    def ensure_local(self, path: Path) -> bool:
        """Make a file this cache stored exist on the local disk again.

        ``path`` is ``{story_dir}/{step}/{name}``, as store returned it. True
        when the file is (now) local, False when neither tier holds it.
        """
        if path.exists():
            return True
        relative = path.relative_to(self.story_dir)
        if self.remote is None or len(relative.parts) != 2:
            return False
        step, name = relative.parts
        data = self.remote.get(self.story_id, step, name)
        if data is None:
            return False
        _write_atomically(path, data)
        return True


def run_step(
    cache: ArtifactCache,
    step: str,
    inputs: Mapping[str, object],
    produce: Callable[[], bytes],
    suffix: str = ".json",
) -> bytes:
    key = cache_key(inputs)
    cached = cache.load(step, key, suffix)
    if cached is not None:
        return cached
    data = produce()
    cache.store(step, key, data, suffix)
    return data
