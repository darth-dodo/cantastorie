"""Behavior specs for stage and publish (AI-361).

**stage** uploads an assembled story to R2 under pending/staged/{story-id}/
for review; **publish** is the only writer to published/ (docs/architecture.md
"Privacy Architecture"), and it is idempotent — content-hashed names mean a
repeat publish uploads nothing. All S3 traffic is served by moto's in-memory
bucket: zero network.
"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from mypy_boto3_s3 import S3Client

from src.config import Settings
from src.pipeline.content_rules import check_story
from src.pipeline.models import Page, PageAudio, Story, Theme, WordTiming
from src.pipeline.publish import (
    STAGED_PREFIX,
    IncompleteStagedStoryError,
    StagedContentChangedError,
    publish_story,
    stage_story,
    staged_digest,
    unpublish_story,
)
from src.pipeline.steps.assemble import AssembledStory, assemble_story
from src.pipeline.steps.illustrate import IllustrationSet

BUCKET = "cantastorie-published"
PENDING_BUCKET = "cantastorie-pending"
PUBLIC_BASE = "https://cdn.example.test/published"

SENTENCE = "The water sings shh shh."
PAGE_TEXT = " ".join([SENTENCE] * 8)


@pytest.fixture
def s3() -> Iterator[S3Client]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        client.create_bucket(Bucket=PENDING_BUCKET)
        yield client


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        staging_dir=tmp_path / "staging",
        r2_endpoint_url="https://r2.example.test",
        r2_access_key_id="test-access-key",
        r2_secret_access_key="test-secret-key",
        r2_bucket=BUCKET,
        r2_pending_bucket=PENDING_BUCKET,
        r2_public_base=PUBLIC_BASE,
    )


def _assembled(
    tmp_path: Path,
    *,
    story_id: str = "the-sleepy-sea-it-abc12345",
    title: str = "La barchetta",
    theme: Theme = "the_sleepy_sea",
) -> AssembledStory:
    art = tmp_path / f"art-{story_id}"
    art.mkdir(parents=True, exist_ok=True)
    pages: list[Page] = []
    page_images: dict[str, Path] = {}
    for n in range(1, 11):
        pid = f"p{n}"
        audio = art / f"{pid}.mp3"
        audio.write_bytes(f"mp3:{story_id}:{pid}".encode())
        image = art / f"{pid}.png"
        image.write_bytes(f"png:{story_id}:{pid}".encode())
        page_images[pid] = image
        pages.append(
            Page(
                id=pid,
                text=PAGE_TEXT,
                audio=PageAudio(
                    file=str(audio), timings=[WordTiming(word="the", start_s=0.0, end_s=0.1)]
                ),
                next_page=f"p{n + 1}" if n < 10 else None,
            )
        )
    (art / "sheet.png").write_bytes(b"png:sheet")
    (art / "cover.png").write_bytes(b"png:cover")
    illustrations = IllustrationSet(
        character_sheet=art / "sheet.png",
        character_sheet_hash="sheethash",
        page_images=page_images,
        cover=art / "cover.png",
    )
    story = Story(
        id=story_id,
        language="it",
        title=title,
        theme=theme,
        shape="linear",
        pages=pages,
    )
    return assemble_story(story, illustrations)


def _stage_prompts(client: S3Client, language: str = "it") -> None:
    for name in ("shelf_greeting", "story_start", "end_prompt", "audio_retry", "offline"):
        client.put_object(
            Bucket=PENDING_BUCKET,
            Key=f"{STAGED_PREFIX}/prompts/{language}/{name}.0123456789abcdef.mp3",
            Body=f"mp3:{name}".encode(),
            ContentType="audio/mpeg",
        )


def _keys(client: S3Client, prefix: str = "", bucket: str = BUCKET) -> list[str]:
    response = client.list_objects_v2(Bucket=bucket, Prefix=prefix)
    return [item["Key"] for item in response.get("Contents", [])]


def _manifest(client: S3Client, language: str = "it") -> dict[str, Any]:
    key = f"published/{language}/manifest.json"
    loaded: dict[str, Any] = json.loads(client.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    return loaded


def test_stage_uploads_story_json_and_every_asset_to_r2(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)

    prefix = stage_story(assembled, settings, client=s3)

    assert prefix == f"{STAGED_PREFIX}/{assembled.story.id}"
    staged_keys = _keys(s3, prefix=f"{STAGED_PREFIX}/{assembled.story.id}/", bucket=PENDING_BUCKET)
    staged_names = {k.rsplit("/", 1)[-1] for k in staged_keys}
    assert "story.json" in staged_names
    assert staged_names == {"story.json", *assembled.assets.keys()}
    assert len(assembled.assets) == 21  # 10 audio + 10 images + 1 cover


def test_restaging_a_story_removes_stale_objects(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    prefix = stage_story(assembled, settings, client=s3)
    stale_key = f"{prefix}/obsolete.0123456789abcdef.mp3"
    s3.put_object(Bucket=PENDING_BUCKET, Key=stale_key, Body=b"obsolete", ContentType="audio/mpeg")

    stage_story(assembled, settings, client=s3)

    assert stale_key not in _keys(s3, prefix=f"{prefix}/", bucket=PENDING_BUCKET)


def test_staging_writes_only_to_pending_not_published(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    stage_story(_assembled(tmp_path), settings, client=s3)
    _stage_prompts(s3)

    assert _keys(s3, prefix="published/") == []


def test_publish_uploads_the_story_its_assets_and_writes_the_manifest(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    _stage_prompts(s3)

    result = publish_story(assembled.story.id, settings, client=s3)

    story_id = assembled.story.id
    keys = set(_keys(s3))
    assert f"published/stories/{story_id}/story.json" in keys
    assert f"published/stories/{story_id}/{next(iter(assembled.assets))}" in keys
    assert "published/it/manifest.json" in keys
    assert "published/prompts/it/shelf_greeting.0123456789abcdef.mp3" in keys
    assert result.manifest_story_ids == [story_id]

    manifest = _manifest(s3)
    assert manifest["language"] == "it"
    entry = next(s for s in manifest["stories"] if s["id"] == story_id)
    assert entry["title"] == "La barchetta"
    assert entry["story"] == f"{PUBLIC_BASE}/stories/{story_id}/story.json"
    assert entry["wash"] == "wash-barchetta"
    assert set(entry) == {"id", "title", "wash", "story", "cover"}
    assert entry["cover"] == f"{PUBLIC_BASE}/stories/{story_id}/{assembled.story.cover}"
    assert manifest["prompts"] == {
        "greeting": f"{PUBLIC_BASE}/prompts/it/shelf_greeting.0123456789abcdef.mp3",
        "story_start": f"{PUBLIC_BASE}/prompts/it/story_start.0123456789abcdef.mp3",
        "end": f"{PUBLIC_BASE}/prompts/it/end_prompt.0123456789abcdef.mp3",
        "audio_retry": f"{PUBLIC_BASE}/prompts/it/audio_retry.0123456789abcdef.mp3",
        "offline": f"{PUBLIC_BASE}/prompts/it/offline.0123456789abcdef.mp3",
    }


def test_publish_copies_assets_server_side_without_downloading_their_bodies(
    tmp_path: Path, s3: S3Client
) -> None:
    """Publish must not pull every asset body through the process (the approve
    request used to block on ~1 GET + 1 PUT per asset). Assets move pending →
    published via server-side copy, so only story.json and the manifest are read.
    """
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    _stage_prompts(s3)
    story_id = assembled.story.id

    fetched: list[str] = []
    original_get = s3.get_object

    def recording_get_object(**kwargs: Any) -> Any:
        fetched.append(str(kwargs["Key"]))
        return original_get(**kwargs)

    s3.get_object = recording_get_object  # type: ignore[method-assign]

    publish_story(story_id, settings, client=s3)

    # story.json is read (id validation); asset and prompt bodies never are.
    asset_bodies = [
        key
        for key in fetched
        if key.startswith(f"{STAGED_PREFIX}/") and not key.endswith("/story.json")
    ]
    assert asset_bodies == []


def test_published_assets_keep_immutable_cache_control_and_bytes(
    tmp_path: Path, s3: S3Client
) -> None:
    """The server-side copy must still stamp the immutable Cache-Control (via
    MetadataDirective=REPLACE) and preserve the asset bytes exactly."""
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)

    publish_story(assembled.story.id, settings, client=s3)

    name, source = next(iter(assembled.assets.items()))
    published = s3.get_object(Bucket=BUCKET, Key=f"published/stories/{assembled.story.id}/{name}")
    assert published["CacheControl"] == "public, max-age=31536000, immutable"
    assert published["Body"].read() == source.read_bytes()


def test_publish_rejects_a_staged_story_with_a_different_id(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path, story_id="actual-story")
    stage_story(assembled, settings, client=s3)
    staged_story = s3.get_object(
        Bucket=PENDING_BUCKET, Key=f"{STAGED_PREFIX}/actual-story/story.json"
    )["Body"].read()
    s3.put_object(
        Bucket=PENDING_BUCKET,
        Key=f"{STAGED_PREFIX}/requested-story/story.json",
        Body=staged_story,
        ContentType="application/json",
    )

    with pytest.raises(
        ValueError,
        match="Staged story id 'actual-story' does not match requested id 'requested-story'",
    ):
        publish_story("requested-story", settings, client=s3)


def test_publish_refuses_a_staged_story_with_a_missing_asset(tmp_path: Path, s3: S3Client) -> None:
    # A staging cut short: story.json is there, one page's audio never landed.
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    story_id = assembled.story.id
    lost = next(name for name in assembled.assets if name != assembled.story.cover)
    s3.delete_object(Bucket=PENDING_BUCKET, Key=f"{STAGED_PREFIX}/{story_id}/{lost}")

    with pytest.raises(IncompleteStagedStoryError, match=lost):
        publish_story(story_id, settings, client=s3)

    assert not [k for k in _keys(s3) if k.startswith("published/")]


def test_publish_with_the_reviewed_digest_publishes(tmp_path: Path, s3: S3Client) -> None:
    """H1: the digest taken at review matches the untouched staged story, so
    approve publishes it."""
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    reviewed = staged_digest(assembled.story.id, settings, client=s3)

    publish_story(assembled.story.id, settings, client=s3, expected_digest=reviewed)

    assert f"published/stories/{assembled.story.id}/story.json" in _keys(s3)


def test_publish_refuses_a_story_whose_text_changed_after_review(
    tmp_path: Path, s3: S3Client
) -> None:
    """H1: another write landed on the staged key after the parent reviewed
    it. Approve must not publish bytes nobody reviewed — and publishes nothing."""
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    reviewed = staged_digest(assembled.story.id, settings, client=s3)
    changed = assembled.story.model_copy(update={"title": "Un'altra storia"})
    s3.put_object(
        Bucket=PENDING_BUCKET,
        Key=f"{STAGED_PREFIX}/{assembled.story.id}/story.json",
        Body=changed.model_dump_json().encode(),
    )

    with pytest.raises(StagedContentChangedError):
        publish_story(assembled.story.id, settings, client=s3, expected_digest=reviewed)

    assert _keys(s3, "published/") == []


def test_publish_refuses_a_story_whose_asset_was_replaced_after_review(
    tmp_path: Path, s3: S3Client
) -> None:
    """H1: the digest covers every staged asset, not just story.json — a
    swapped picture or sound under the same name is refused too."""
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    reviewed = staged_digest(assembled.story.id, settings, client=s3)
    asset = next(iter(assembled.assets))
    s3.put_object(
        Bucket=PENDING_BUCKET,
        Key=f"{STAGED_PREFIX}/{assembled.story.id}/{asset}",
        Body=b"not the reviewed bytes",
    )

    with pytest.raises(StagedContentChangedError):
        publish_story(assembled.story.id, settings, client=s3, expected_digest=reviewed)

    assert _keys(s3, "published/") == []


def test_publish_sets_cache_control_for_manifests_and_immutable_assets(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)

    publish_story(assembled.story.id, settings, client=s3)

    manifest = s3.get_object(Bucket=BUCKET, Key="published/it/manifest.json")
    story = s3.get_object(Bucket=BUCKET, Key=f"published/stories/{assembled.story.id}/story.json")
    assert manifest["CacheControl"] == "public, max-age=60"
    assert story["CacheControl"] == "public, max-age=31536000, immutable"


def test_publish_retries_a_manifest_conflict_without_losing_the_other_story(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    first = _assembled(tmp_path, story_id="first-story")
    second = _assembled(tmp_path, story_id="second-story")
    stage_story(first, settings, client=s3)
    stage_story(second, settings, client=s3)
    publish_story(first.story.id, settings, client=s3)
    put_object = s3.put_object
    manifest_key = "published/it/manifest.json"
    raced = False

    def publish_competing_manifest(**kwargs: Any) -> dict[str, Any]:
        nonlocal raced
        if kwargs["Key"] == manifest_key and not raced:
            raced = True
            manifest = _manifest(s3)
            manifest["stories"].append({"id": "concurrent-story"})
            put_object(
                Bucket=BUCKET,
                Key=manifest_key,
                Body=json.dumps(manifest).encode(),
                ContentType="application/json",
            )
        return put_object(**kwargs)

    monkeypatch.setattr(s3, "put_object", publish_competing_manifest)

    result = publish_story(second.story.id, settings, client=s3)

    assert sorted(result.manifest_story_ids) == ["concurrent-story", "first-story", "second-story"]


def test_published_manifest_wash_is_theme_mapped_not_story_id(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)

    sea = _assembled(tmp_path, story_id="sea-story", theme="the_sleepy_sea")
    bakery = _assembled(tmp_path, story_id="bakery-story", theme="bakery_morning")
    stage_story(sea, settings, client=s3)
    stage_story(bakery, settings, client=s3)
    _stage_prompts(s3)

    publish_story("sea-story", settings, client=s3)
    publish_story("bakery-story", settings, client=s3)

    manifest = _manifest(s3)
    washes = {entry["id"]: entry["wash"] for entry in manifest["stories"]}
    assert washes["sea-story"] == "wash-barchetta"
    assert washes["bakery-story"] == "wash-panetteria"
    assert washes["sea-story"] != "wash-sea-story"


def test_republishing_an_unchanged_story_uploads_nothing(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    _stage_prompts(s3)

    first = publish_story(assembled.story.id, settings, client=s3)
    second = publish_story(assembled.story.id, settings, client=s3)

    assert first.uploaded
    assert second.uploaded == []
    assert set(second.skipped) == set(first.uploaded)


def test_unpublishing_a_story_removes_its_assets_and_manifest_entry(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    first_id = "story-one"
    second_id = "story-two"
    manifest = {
        "language": "it",
        "prompts": {"greeting": "https://cdn.example.test/published/prompts/it/greeting.mp3"},
        "stories": [{"id": first_id}, {"id": second_id}],
    }
    s3.put_object(
        Bucket=BUCKET,
        Key="published/it/manifest.json",
        Body=json.dumps(manifest).encode(),
        ContentType="application/json",
    )
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{first_id}/story.json", Body=b"story")
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{first_id}/p1.mp3", Body=b"audio")
    s3.put_object(Bucket=BUCKET, Key="published/prompts/it/greeting.mp3", Body=b"prompt")

    unpublish_story(first_id, settings, client=s3)
    unpublish_story(first_id, settings, client=s3)

    assert _keys(s3, prefix=f"published/stories/{first_id}/") == []
    assert [entry["id"] for entry in _manifest(s3)["stories"]] == [second_id]
    assert _keys(s3, prefix="published/prompts/it/")


def test_unpublish_handles_a_manifest_without_a_stories_array(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    story_id = "story-one"
    s3.put_object(
        Bucket=BUCKET,
        Key="published/it/manifest.json",
        Body=json.dumps({"language": "it"}).encode(),
        ContentType="application/json",
    )
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{story_id}/story.json", Body=b"story")

    unpublish_story(story_id, settings, client=s3)

    assert _keys(s3, prefix=f"published/stories/{story_id}/") == []


def test_unpublish_updates_manifest_before_deleting_assets(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    story_id = "story-one"
    manifest = {"language": "it", "stories": [{"id": story_id}]}
    s3.put_object(
        Bucket=BUCKET,
        Key="published/it/manifest.json",
        Body=json.dumps(manifest).encode(),
        ContentType="application/json",
    )
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{story_id}/story.json", Body=b"story")
    events: list[str] = []
    put_object = s3.put_object
    delete_objects = s3.delete_objects

    def record_put_object(**kwargs: Any) -> dict[str, Any]:
        if kwargs["Key"] == "published/it/manifest.json":
            events.append("manifest")
        return put_object(**kwargs)

    def record_delete_objects(**kwargs: Any) -> dict[str, Any]:
        events.append("assets")
        return delete_objects(**kwargs)

    monkeypatch.setattr(s3, "put_object", record_put_object)
    monkeypatch.setattr(s3, "delete_objects", record_delete_objects)

    unpublish_story(story_id, settings, client=s3)

    assert events == ["manifest", "assets"]


def test_unpublish_writes_the_manifest_with_a_short_cache_control(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    story_id = "story-one"
    manifest = {"language": "it", "stories": [{"id": story_id}]}
    s3.put_object(
        Bucket=BUCKET,
        Key="published/it/manifest.json",
        Body=json.dumps(manifest).encode(),
        ContentType="application/json",
    )
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{story_id}/story.json", Body=b"story")

    unpublish_story(story_id, settings, client=s3)

    manifest_obj = s3.get_object(Bucket=BUCKET, Key="published/it/manifest.json")
    assert manifest_obj["CacheControl"] == "public, max-age=60"


def test_unpublish_retries_a_manifest_conflict_without_losing_a_concurrent_publish(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H5: a publish racing an unpublish must not silently lose either change.

    The unpublish write must carry IfMatch, so a concurrent publish that lands
    between its read and its write causes a PreconditionFailed that it retries
    — re-reading the latest manifest (which now includes the concurrent
    publish) before removing only the story it targeted.
    """
    settings = _settings(tmp_path)
    to_remove = "to-remove"
    concurrent = "concurrent-story"
    manifest = {
        "language": "it",
        "prompts": {},
        "stories": [{"id": to_remove}],
    }
    s3.put_object(
        Bucket=BUCKET,
        Key="published/it/manifest.json",
        Body=json.dumps(manifest).encode(),
        ContentType="application/json",
    )
    s3.put_object(Bucket=BUCKET, Key=f"published/stories/{to_remove}/story.json", Body=b"story")

    put_object = s3.put_object
    manifest_key = "published/it/manifest.json"
    raced = False

    def race_a_concurrent_publish(**kwargs: Any) -> dict[str, Any]:
        nonlocal raced
        if kwargs["Key"] == manifest_key and not raced:
            raced = True
            current = _manifest(s3)
            current["stories"].append({"id": concurrent})
            put_object(
                Bucket=BUCKET,
                Key=manifest_key,
                Body=json.dumps(current).encode(),
                ContentType="application/json",
            )
        return put_object(**kwargs)

    monkeypatch.setattr(s3, "put_object", race_a_concurrent_publish)

    unpublish_story(to_remove, settings, client=s3)

    assert sorted(entry["id"] for entry in _manifest(s3)["stories"]) == [concurrent]


def test_a_fresh_manifest_create_does_not_clobber_a_concurrent_create(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#181: two writers that both find no manifest must not overwrite each other.

    The create carries IfNoneMatch="*", so when a concurrent publish creates
    the manifest between this publish's read and its write, the create fails
    its precondition and retries against the manifest that now exists. The
    retried write is snapshotted like any other.
    """
    settings = _settings(tmp_path)
    stage_story(_assembled(tmp_path, story_id="story-one"), settings, client=s3)
    _stage_prompts(s3)

    put_object = s3.put_object
    manifest_key = "published/it/manifest.json"
    creates: list[dict[str, Any]] = []
    raced = False

    def race_a_concurrent_create(**kwargs: Any) -> dict[str, Any]:
        nonlocal raced
        if kwargs["Key"] == manifest_key:
            creates.append(kwargs)
            if not raced:
                raced = True
                put_object(
                    Bucket=BUCKET,
                    Key=manifest_key,
                    Body=json.dumps(
                        {"language": "it", "prompts": {}, "stories": [{"id": "concurrent"}]}
                    ).encode(),
                    ContentType="application/json",
                )
        return put_object(**kwargs)

    monkeypatch.setattr(s3, "put_object", race_a_concurrent_create)

    result = publish_story("story-one", settings, client=s3)

    assert creates[0]["IfNoneMatch"] == "*"
    assert "IfNoneMatch" not in creates[1]
    assert sorted(entry["id"] for entry in _manifest(s3)["stories"]) == ["concurrent", "story-one"]
    assert sorted(result.manifest_story_ids) == ["concurrent", "story-one"]
    latest = s3.get_object(Bucket=PENDING_BUCKET, Key=f"snapshots/manifests/latest/{manifest_key}")
    assert json.loads(latest["Body"].read()) == _manifest(s3)


def test_a_fresh_manifest_create_retries_a_409_conditional_request_conflict(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#181: R2 can answer a racing IfNoneMatch create with 409
    ConditionalRequestConflict instead of 412; that is a conflict too, so the
    create retries against the manifest that now exists (as records.py does)."""
    settings = _settings(tmp_path)
    stage_story(_assembled(tmp_path, story_id="story-one"), settings, client=s3)
    _stage_prompts(s3)

    put_object = s3.put_object
    manifest_key = "published/it/manifest.json"
    creates: list[dict[str, Any]] = []

    def conflict_on_the_create(**kwargs: Any) -> dict[str, Any]:
        if kwargs["Key"] == manifest_key:
            creates.append(kwargs)
            if len(creates) == 1:
                put_object(
                    Bucket=BUCKET,
                    Key=manifest_key,
                    Body=json.dumps(
                        {"language": "it", "prompts": {}, "stories": [{"id": "concurrent"}]}
                    ).encode(),
                    ContentType="application/json",
                )
                raise ClientError(
                    {
                        "Error": {"Code": "ConditionalRequestConflict", "Message": "conflict"},
                        "ResponseMetadata": {"HTTPStatusCode": 409},
                    },
                    "PutObject",
                )
        return put_object(**kwargs)

    monkeypatch.setattr(s3, "put_object", conflict_on_the_create)

    result = publish_story("story-one", settings, client=s3)

    assert creates[0]["IfNoneMatch"] == "*"
    assert "IfNoneMatch" not in creates[1]
    assert sorted(result.manifest_story_ids) == ["concurrent", "story-one"]


def test_a_fresh_manifest_create_snapshots_what_it_wrote(tmp_path: Path, s3: S3Client) -> None:
    """#181 with #201: the create path, now conditional, still records a snapshot."""
    settings = _settings(tmp_path)
    stage_story(_assembled(tmp_path, story_id="story-one"), settings, client=s3)
    _stage_prompts(s3)

    publish_story("story-one", settings, client=s3)

    manifest_key = "published/it/manifest.json"
    latest = s3.get_object(Bucket=PENDING_BUCKET, Key=f"snapshots/manifests/latest/{manifest_key}")
    assert json.loads(latest["Body"].read()) == _manifest(s3)
    assert _keys(s3, f"snapshots/manifests/history/{manifest_key}/", bucket=PENDING_BUCKET)


def test_publishing_a_second_story_appends_to_the_manifest(tmp_path: Path, s3: S3Client) -> None:
    settings = _settings(tmp_path)
    first = _assembled(tmp_path, story_id="story-one", title="Prima")
    second = _assembled(tmp_path, story_id="story-two", title="Seconda")
    stage_story(first, settings, client=s3)
    stage_story(second, settings, client=s3)
    _stage_prompts(s3)

    publish_story("story-one", settings, client=s3)
    result = publish_story("story-two", settings, client=s3)

    assert sorted(result.manifest_story_ids) == ["story-one", "story-two"]
    titles = {entry["id"]: entry["title"] for entry in _manifest(s3)["stories"]}
    assert titles == {"story-one": "Prima", "story-two": "Seconda"}


def test_republishing_the_same_id_replaces_its_entry_rather_than_duplicating(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    stage_story(_assembled(tmp_path, story_id="story-one", title="Prima"), settings, client=s3)
    publish_story("story-one", settings, client=s3)

    stage_story(
        _assembled(tmp_path, story_id="story-one", title="Prima riveduta"), settings, client=s3
    )
    result = publish_story("story-one", settings, client=s3)

    assert result.manifest_story_ids == ["story-one"]
    assert [entry["title"] for entry in _manifest(s3)["stories"]] == ["Prima riveduta"]


def test_the_published_story_json_conforms_to_the_content_rules(
    tmp_path: Path, s3: S3Client
) -> None:
    settings = _settings(tmp_path)
    assembled = _assembled(tmp_path)
    stage_story(assembled, settings, client=s3)
    publish_story(assembled.story.id, settings, client=s3)

    key = f"published/stories/{assembled.story.id}/story.json"
    published = Story.model_validate(
        json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    )
    assert check_story(published) == []
