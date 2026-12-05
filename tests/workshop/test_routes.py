"""Behavior specs for the operator face at /workshop (AI-388, ADR-005, AI-426).

The operator retires the terminal: start a run, watch progress, inspect the
staged story, publish — all in the browser. Access is a Clerk session (the
`__session` cookie holding a verified JWT); with Clerk unconfigured the routes
do not exist. A signed-in non-operator is redirected to /parent. The tests
drive the real RunManager against a moto bucket with an injected generation
seam and mint JWTs locally against a mock JWKS — zero network, no mocking of
the code under test.
"""

import asyncio
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from mypy_boto3_s3 import S3Client

import src.api.routes.workshop as workshop_module
from src.api import auth as auth_mod
from src.api.auth import SESSION_COOKIE
from src.api.main import create_app
from src.api.routes.workshop import (
    TEMPLATES_DIR,
    get_publisher,
    get_run_manager,
    get_temporal_runs,
)
from src.config import Settings, get_settings
from src.observability import timed_step
from src.pipeline.models import Page, PageAudio, Story
from src.pipeline.publish import STAGED_PREFIX
from src.workshop.manager import RunManager
from src.workshop.records import RunRecord, RunStore, StoryRequest, new_run
from src.workshop.temporal.runs import NO_WORKFLOW
from tests.api.clerk_jwt import (
    clerk_settings,
    generate_rsa_keypair,
    make_mock_fetch,
    mint_token,
    now,
)
from tests.api.streaming_body import ChunkOnlyBody, chunk_only_object
from tests.workshop.fake_temporal_runs import FakeTemporalRuns

BUCKET = "cantastorie-published"
PENDING_BUCKET = "cantastorie-pending"

OPERATOR_CLAIMS = {"sub": "user_op", "role": "operator"}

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
    # issuer set explicitly: gated pages run fapi_host, and pk_test_xxx is not
    # valid base64 for the pk fallback.
    s = clerk_settings(clerk_issuer="https://test.clerk.test")
    return s.model_copy(
        update={
            "r2_bucket": BUCKET,
            "r2_pending_bucket": PENDING_BUCKET,
            "content_dir": tmp_path / "content",
        }
    )


def _stage_fake_story(
    settings: Settings,
    s3: S3Client,
    story_id: str = "the-sleepy-sea-it-fake0001",
) -> str:
    """Upload a minimal staged story to R2 the way stage_story would."""
    story = Story(
        id=story_id,
        language="it",
        title="La barchetta",
        theme="the_sleepy_sea",
        shape="linear",
        pages=[Page(id="p1", text=PAGE_TEXT, audio=PageAudio(file="p1.mp3"), image="p1.webp")],
    )
    prefix = f"{STAGED_PREFIX}/{story_id}"
    s3.put_object(
        Bucket=PENDING_BUCKET,
        Key=f"{prefix}/story.json",
        Body=story.model_dump_json().encode(),
        ContentType="application/json",
    )
    s3.put_object(
        Bucket=PENDING_BUCKET, Key=f"{prefix}/p1.mp3", Body=b"mp3:p1", ContentType="audio/mpeg"
    )
    s3.put_object(
        Bucket=PENDING_BUCKET, Key=f"{prefix}/p1.webp", Body=b"webp:p1", ContentType="image/webp"
    )
    return story_id


def _staged_keys(s3: S3Client, story_id: str) -> list[str]:
    response = s3.list_objects_v2(Bucket=PENDING_BUCKET, Prefix=f"{STAGED_PREFIX}/{story_id}/")
    return [item["Key"] for item in response.get("Contents", [])]


class _Harness:
    """One workshop app over a moto bucket, minting Clerk sessions locally."""

    def __init__(
        self,
        tmp_path: Path,
        s3: S3Client,
        *,
        configured: bool = True,
        engine: str = "inprocess",
    ) -> None:
        self.key = generate_rsa_keypair()
        # Route auth.py's JWKS fetch at our local key; reset the module cache.
        auth_mod._fetch_jwks = make_mock_fetch(self.key)  # type: ignore[assignment]
        auth_mod._jwks_state.keys = None
        auth_mod._jwks_state.fetched_at = 0.0

        self.settings = (
            _settings(tmp_path)
            if configured
            else Settings(
                _env_file=None,
                r2_bucket=BUCKET,
                r2_pending_bucket=PENDING_BUCKET,
                content_dir=tmp_path / "content",
            )
        )
        self.settings = self.settings.model_copy(update={"pipeline_engine": engine})
        self.store = RunStore(self.settings, client=s3)
        self.s3 = s3
        self.published: list[str] = []
        self.generated: list[str] = []
        self.runs = FakeTemporalRuns(self.settings)

        def fake_generate(request: StoryRequest, settings: Settings, run_id: str) -> str:
            self.generated.append(run_id)
            story_id = f"{request.theme}-{request.language}-fake0001"
            _stage_fake_story(settings, s3, story_id)
            return f"pending/staged/{story_id}"

        self.manager = RunManager(self.store, self.settings, generate=fake_generate)
        app = create_app()
        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_run_manager] = lambda: self.manager
        app.dependency_overrides[get_publisher] = lambda: self.published.append
        app.dependency_overrides[get_temporal_runs] = lambda: self.runs
        self.client = TestClient(app, base_url="https://testserver")

    def sign_in(self, claims: dict | None = None) -> None:
        payload = {**(claims or OPERATOR_CLAIMS)}
        payload.setdefault("iat", now())
        payload.setdefault("nbf", now())
        payload.setdefault("exp", now() + 3600)
        payload.setdefault("iss", "https://test.clerk.test")
        token = mint_token(self.key, payload)
        self.client.cookies.set(SESSION_COOKIE, token)


def test_workshop_does_not_exist_without_clerk_configured(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3, configured=False)

    assert harness.client.get("/workshop").status_code == 404


def test_unauthenticated_workshop_shows_the_sign_in_page(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.store.save(new_run("operator", StoryRequest(theme="first_snow", language="it")))

    page = harness.client.get("/workshop")

    assert page.status_code == 200
    assert 'id="clerk-sign-in"' in page.text
    assert 'data-auth-door="workshop"' in page.text
    assert "test.clerk.test/npm/@clerk/ui@1" in page.text
    assert "test.clerk.test/npm/@clerk/clerk-js@6" in page.text
    assert "jsdelivr" not in page.text
    assert "workshop/login" not in page.text  # no secret form anymore
    assert "first_snow" not in page.text


def test_operator_session_sees_the_dashboard(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    page = harness.client.get("/workshop")

    assert page.status_code == 200
    assert 'id="clerk-sign-in"' not in page.text  # not the sign-in page
    assert 'action="/workshop/runs"' in page.text


def test_signed_in_non_operator_is_redirected_to_parent(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in({"sub": "user_parent", "family_token": "fam_1"})
    resp = harness.client.get("/workshop", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/parent"


def test_the_coming_soon_template_is_gone(tmp_path: Path, s3: S3Client) -> None:
    assert not (TEMPLATES_DIR / "workshop" / "coming_soon.html").exists()


def test_an_expired_session_falls_back_to_the_sign_in_page(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in({"sub": "user_op", "role": "operator", "exp": now() - 10})

    page = harness.client.get("/workshop")

    assert page.status_code == 200
    assert 'id="clerk-sign-in"' in page.text


def test_every_workshop_page_loads_clerk_js(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    page = harness.client.get("/workshop")

    assert "npm/@clerk/clerk-js@6" in page.text
    assert "npm/@clerk/ui@1" in page.text
    assert 'data-clerk-publishable-key="pk_test_xxx"' in page.text


def test_starting_a_run_requires_the_session(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)

    response = harness.client.post(
        "/workshop/runs",
        data={"theme": "first_snow", "language": "it"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    assert harness.store.list_runs() == []


def test_starting_a_run_executes_it_in_the_background_to_staged(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={"theme": "the_sleepy_sea", "language": "it"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert record.state == "staged"
    assert record.story_id == "the_sleepy_sea-it-fake0001"
    assert response.headers["location"] == f"/workshop/runs/{record.id}"


def test_a_posted_count_is_ignored_and_one_run_makes_one_story(
    tmp_path: Path, s3: S3Client
) -> None:
    """AI-480: a stale form (or a hand-made POST) still sending count=3 starts
    one run for one story; the count never reaches the record."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={"theme": "the_sleepy_sea", "language": "it", "count": "3"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert "count" not in record.request.model_dump()


def test_starting_a_branching_run_threads_the_shape_to_the_manager(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={"theme": "the_sleepy_sea", "language": "it", "shape": "branching"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert record.request.shape == "branching"


def test_starting_a_run_defaults_to_a_linear_shape(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    harness.client.post(
        "/workshop/runs",
        data={"theme": "the_sleepy_sea", "language": "it"},
        follow_redirects=False,
    )

    [record] = harness.store.list_runs()
    assert record.request.shape == "linear"


def test_starting_a_run_with_an_unknown_shape_is_rejected(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={"theme": "the_sleepy_sea", "language": "it", "shape": "zigzag"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert harness.store.list_runs() == []


def test_starting_a_run_with_a_too_long_premise_is_rejected(tmp_path: Path, s3: S3Client) -> None:
    """AI-470: a direct POST past the form's maxlength still hits the bound
    and gets a plain-language message, not a raw JSON error dump."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={
            "theme": "the_sleepy_sea",
            "language": "it",
            "premise": "x" * 301,
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert harness.store.list_runs() == []
    assert "too long" in response.text
    assert '"loc"' not in response.text


def test_starting_a_run_with_a_premise_at_the_bound_is_accepted(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs",
        data={
            "theme": "the_sleepy_sea",
            "language": "it",
            "premise": "x" * 300,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert record.request.premise == "x" * 300


def test_the_progress_fragment_reports_the_run_state(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    harness.store.save(record.advance("running"))

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert fragment.status_code == 200
    assert 'data-state="running"' in fragment.text
    assert "hx-get" in fragment.text  # still polling while the run is live


def _aged_running(theme: str = "first_snow") -> RunRecord:
    """A running record whose backing process died two hours ago (AI-417)."""
    return (
        new_run("operator", StoryRequest(theme=theme, language="it"))
        .advance("running")
        .model_copy(update={"updated_at": datetime.now(UTC) - timedelta(hours=2)})
    )


def test_the_bench_reaps_a_stale_running_run_on_render(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    zombie = _aged_running()
    harness.store.save(zombie)
    harness.sign_in()

    harness.client.get("/workshop")

    reloaded = harness.store.load("operator", zombie.id)
    assert reloaded is not None
    assert reloaded.state == "failed"
    assert "interrupted" in (reloaded.error or "")


def test_a_stale_runs_progress_poll_self_heals_and_stops_polling(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    zombie = _aged_running()
    harness.store.save(zombie)

    fragment = harness.client.get(f"/workshop/runs/{zombie.id}/progress")

    assert fragment.status_code == 200
    assert 'data-state="failed"' in fragment.text  # reaped, not still "running"
    assert "hx-get" not in fragment.text  # a reaped run no longer polls forever


def _rest_bead(html: str) -> list[str]:
    return re.findall(r'ws-bead-label ws-bead-label--rest">(\w+)<', html)


def test_a_run_that_failed_at_narrate_rests_at_narrate(tmp_path: Path, s3: S3Client) -> None:
    """#172: a mid-pipeline failure leaves no checkpoint dirs, so the beads
    used to read "write". The record's failed step names where it stopped."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    def fail_at_narrate(request: StoryRequest, settings: Settings, run_id: str) -> str:
        with timed_step("narrate"):
            raise RuntimeError("Client error '400 Bad Request' for url audio/speech")
        return "unreachable"

    harness.manager = RunManager(harness.store, harness.settings, generate=fail_at_narrate)
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    harness.store.save(record)
    asyncio.run(harness.manager.execute(record))

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert "The run rested at narrate" in fragment.text
    assert _rest_bead(fragment.text) == ["narrate"]
    assert "400 Bad Request" in fragment.text  # the note and the headline agree
    bench = harness.client.get("/workshop")
    assert "stopped at narrate" in bench.text


def test_a_failed_run_with_no_recorded_step_falls_back_to_checkpoints(
    tmp_path: Path, s3: S3Client
) -> None:
    """A reaped run (or a record from before #172) has no failed step."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    harness.store.save(record.advance("running").advance("failed", error="interrupted"))
    for step in ("write", "safety"):
        (harness.settings.content_dir / "first_snow-it-abc" / step).mkdir(parents=True)

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert "The run rested at narrate" in fragment.text
    assert _rest_bead(fragment.text) == ["narrate"]


def test_a_settled_run_stops_polling_and_links_its_stories(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert "hx-get" not in fragment.text
    assert f"/workshop/staged/{story_id}" in fragment.text


def test_the_staged_story_page_shows_text_audio_and_images(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)

    page = harness.client.get(f"/workshop/staged/{story_id}")

    assert page.status_code == 200
    assert SENTENCE in page.text
    assert f"/workshop/staged/{story_id}/assets/p1.mp3" in page.text
    assert f"/workshop/staged/{story_id}/assets/p1.webp" in page.text


def test_the_staged_story_page_shows_delete_when_the_run_is_settled(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    page = harness.client.get(f"/workshop/staged/{story_id}")

    # The armed two-tap control posts a plain form (303 back after delete).
    assert f'action="/workshop/staged/{story_id}/delete"' in page.text
    assert "data-delete-btn" in page.text
    assert "Delete this story" in page.text


def test_the_staged_story_page_shows_remove_from_shelf_when_approved(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    approved = record.advance("running").advance("staged", story_id=story_id).advance("approved")
    harness.store.save(approved)

    page = harness.client.get(f"/workshop/staged/{story_id}?run={record.id}")

    assert f'action="/workshop/staged/{story_id}/delete"' in page.text
    assert "data-delete-btn" in page.text
    assert "Remove from shelf" in page.text


def test_staged_assets_are_served_and_traversal_is_blocked(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)

    assert harness.client.get(f"/workshop/staged/{story_id}/assets/p1.mp3").content == b"mp3:p1"
    # `{name}` matches a single path segment. A literal ".." gets collapsed by
    # the HTTP client before the request is even sent, so the router 404s on a
    # route that no longer matches `/assets/{name}` and the guard at
    # workshop.py's `if "/" in name or ".." in name` is never reached — the
    # earlier form of this test proved nothing (confirmed by that line showing
    # up in coverage's missing-lines list). A raw "%2F" would also stop the
    # segment from matching (Starlette decodes it before routing, splitting
    # the path further), so only the dots are percent-encoded: the client
    # leaves "%2e%2e" alone, Starlette decodes it to ".." inside `name`, and
    # the guard itself has to reject it.
    escape = harness.client.get(f"/workshop/staged/{story_id}/assets/%2e%2e")
    assert escape.status_code == 404


def test_staged_assets_stream_in_chunks_instead_of_reading_them_whole(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator review page fires one request per image and narration at
    once; each body is iterated in chunks and closed, never buffered whole."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    wav = bytes(range(256)) * 1024  # 256 KB: several 64 KB chunks
    s3.put_object(Bucket=PENDING_BUCKET, Key=f"{STAGED_PREFIX}/{story_id}/p1.wav", Body=wav)
    bodies: list[ChunkOnlyBody] = []

    class _ChunkOnlyClient:
        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            data = s3.get_object(**kwargs)["Body"].read()
            obj = chunk_only_object(data)
            bodies.append(obj["Body"])
            return obj

    monkeypatch.setattr(workshop_module, "_build_client", lambda settings: _ChunkOnlyClient())

    r = harness.client.get(f"/workshop/staged/{story_id}/assets/p1.wav")

    assert r.status_code == 200
    assert r.content == wav
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["content-length"] == str(len(wav))
    assert r.headers["cache-control"] == "private, max-age=86400, immutable"
    assert [body.was_closed for body in bodies] == [True]


def test_a_missing_staged_asset_is_404(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    assert harness.client.get(f"/workshop/staged/{story_id}/assets/p9.wav").status_code == 404


NON_OPERATOR_CLAIMS = {"sub": "user_fam", "family_token": "fam_1"}

# The six routes flagged in docs/audits/release-readiness.md H8: coverage
# showed their `if not scope.is_operator` guard never exercised by a
# non-operator. `needs_form` routes require Form() fields FastAPI resolves
# before the handler body runs, so the guard is reached only if they're sent.
GUARDED_WORKSHOP_ROUTES = [
    ("start_run", "/workshop/runs", True),
    ("approve_run", "/workshop/runs/{run_id}/approve", False),
    ("reject_run", "/workshop/runs/{run_id}/reject", False),
    ("run_again", "/workshop/runs/{run_id}/again", False),
    ("delete_run", "/workshop/runs/{run_id}/delete", False),
    ("delete_staged_story", "/workshop/staged/{story_id}/delete", False),
]


def _run_snapshot(store: RunStore) -> list[tuple[str, str, tuple[str, ...]]]:
    """A comparable fingerprint of every run's id/state/story_id, regardless
    of owner — enough to prove a route did or didn't mutate anything."""
    return sorted((r.id, r.state, r.story_id) for r in store.list_runs())


@pytest.mark.parametrize(
    "path_template,needs_form",
    [(path, needs_form) for _, path, needs_form in GUARDED_WORKSHOP_ROUTES],
    ids=[name for name, _, _ in GUARDED_WORKSHOP_ROUTES],
)
def test_non_operator_is_denied_with_no_side_effects(
    tmp_path: Path, s3: S3Client, path_template: str, needs_form: bool
) -> None:
    harness = _Harness(tmp_path, s3)
    story_id = _stage_fake_story(harness.settings, s3)
    # The run belongs to the SAME family as the caller: this proves the 403
    # comes from the `is_operator` guard, not merely from family-partitioned
    # storage denying access to someone else's run.
    family_token = NON_OPERATOR_CLAIMS["family_token"]
    record = new_run(family_token, StoryRequest(theme="the_sleepy_sea", language="it"))
    staged = record.advance("running").advance("staged", story_id=story_id)
    harness.store.save(staged)
    harness.sign_in(NON_OPERATOR_CLAIMS)

    path = path_template.format(run_id=staged.id, story_id=story_id)
    before_runs = _run_snapshot(harness.store)
    before_staged_keys = _staged_keys(s3, story_id)
    before_published = list(harness.published)

    data = {"theme": "the_sleepy_sea", "language": "it"} if needs_form else None
    response = harness.client.post(path, data=data, follow_redirects=False)

    assert response.status_code == 403
    assert _run_snapshot(harness.store) == before_runs  # no run submitted/approved/rejected/deleted
    assert _staged_keys(s3, story_id) == before_staged_keys  # nothing deleted
    assert harness.published == before_published  # nothing approved/published


def test_approving_a_staged_run_publishes_its_story_and_settles_the_record(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    response = harness.client.post(f"/workshop/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 303
    assert harness.published == [story_id]
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "approved"


def test_approving_a_staged_run_with_no_story_is_409(tmp_path: Path, s3: S3Client) -> None:
    """AI-480: a run whose one story was deleted has nothing to publish — the
    approve is refused instead of settling an empty run as approved."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    staged = record.advance("running").advance("staged")
    harness.store.save(staged)

    response = harness.client.post(f"/workshop/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 409
    assert harness.published == []
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "staged"


def test_approving_a_non_staged_run_is_rejected_without_publishing(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    failed = record.advance("running").advance("failed", story_id=story_id)
    harness.store.save(failed)

    response = harness.client.post(f"/workshop/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 400
    assert response.json() == {"detail": "Run is in failed state, must be staged to approve"}
    assert harness.published == []
    assert harness.store.load("operator", record.id) == failed


def test_deleting_a_run_requires_the_session(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    harness.store.save(record)

    response = harness.client.post(f"/workshop/runs/{record.id}/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    assert harness.store.load("operator", record.id) is not None


def test_deleting_a_staged_story_removes_its_artifacts_and_updates_its_run(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    content_dir = harness.settings.content_dir / story_id
    content_dir.mkdir(parents=True)
    (content_dir / "checkpoint.json").write_text("checkpoint")
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    staged = record.advance("running").advance("staged", story_id=story_id)
    harness.store.save(staged)

    response = harness.client.post(
        f"/workshop/staged/{story_id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""
    assert _staged_keys(s3, story_id) == []
    assert not content_dir.exists()
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.story_id is None


def test_deleting_a_staged_story_keeps_the_run_record_when_it_is_the_last_story(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    staged = record.advance("running").advance("staged", story_id=story_id)
    harness.store.save(staged)

    response = harness.client.post(f"/workshop/staged/{story_id}/delete", follow_redirects=False)

    assert response.status_code == 303
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.story_id is None


@pytest.mark.parametrize("state", ["queued", "running"])
def test_deleting_a_story_from_a_protected_run_is_rejected(
    tmp_path: Path, s3: S3Client, state: str
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    if state == "queued":
        protected = record.model_copy(update={"story_id": story_id})
    elif state == "running":
        protected = record.advance("running", story_id=story_id)
    else:
        protected = (
            record.advance("running").advance("staged", story_id=story_id).advance("approved")
        )
    harness.store.save(protected)

    response = harness.client.post(f"/workshop/staged/{story_id}/delete", follow_redirects=False)

    assert response.status_code == 400
    assert _staged_keys(s3, story_id)
    assert harness.store.load("operator", record.id) == protected


def test_deleting_an_approved_story_unpublishes_cleans_artifacts_and_updates_run(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    content_dir = harness.settings.content_dir / story_id
    content_dir.mkdir(parents=True)
    (content_dir / "checkpoint.json").write_text("checkpoint")
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    approved = record.advance("running").advance("staged", story_id=story_id).advance("approved")
    harness.store.save(approved)
    unpublished: list[str] = []
    monkeypatch.setattr(
        "src.api.routes.workshop.unpublish_story",
        lambda story_id, settings: unpublished.append(story_id),
    )

    response = harness.client.post(
        f"/workshop/staged/{story_id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""
    assert unpublished == [story_id]
    assert _staged_keys(s3, story_id) == []
    assert not content_dir.exists()
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "approved"
    assert reloaded.story_id is None


def test_deleting_a_rejected_story_cleans_artifacts_without_unpublish(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    content_dir = harness.settings.content_dir / story_id
    content_dir.mkdir(parents=True)
    (content_dir / "checkpoint.json").write_text("checkpoint")
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    rejected = record.advance("running").advance("staged", story_id=story_id).advance("rejected")
    harness.store.save(rejected)
    unpublished: list[str] = []
    monkeypatch.setattr(
        "src.api.routes.workshop.unpublish_story",
        lambda story_id, settings: unpublished.append(story_id),
    )

    response = harness.client.post(
        f"/workshop/staged/{story_id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""
    assert unpublished == []
    assert _staged_keys(s3, story_id) == []
    assert not content_dir.exists()
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.story_id is None


def test_deleting_an_unknown_staged_story_returns_not_found(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post("/workshop/staged/no-such-story/delete", follow_redirects=False)

    assert response.status_code == 404


def test_deleting_a_failed_story_redirects_for_non_htmx_requests(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    failed = record.advance("running").advance("failed", story_id=story_id)
    harness.store.save(failed)

    response = harness.client.post(f"/workshop/staged/{story_id}/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.story_id is None


def test_deleting_an_unknown_run_returns_not_found(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post("/workshop/runs/no-such-run/delete", follow_redirects=False)

    assert response.status_code == 404


def test_deleting_a_live_run_is_rejected(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it")).advance("running")
    harness.store.save(record)

    response = harness.client.post(f"/workshop/runs/{record.id}/delete", follow_redirects=False)

    assert response.status_code == 400
    assert harness.store.load("operator", record.id) == record


def test_deleting_an_approved_run_cleans_its_artifacts_and_unpublishes(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    content_dir = harness.settings.content_dir / story_id
    content_dir.mkdir(parents=True)
    (content_dir / "checkpoint.json").write_text("checkpoint")
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    approved = record.advance("running").advance("staged", story_id=story_id).advance("approved")
    harness.store.save(approved)
    unpublished: list[str] = []
    monkeypatch.setattr(
        "src.api.routes.workshop.unpublish_story",
        lambda story_id, settings: unpublished.append(story_id),
    )

    response = harness.client.post(
        f"/workshop/runs/{record.id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""
    assert unpublished == [story_id]
    assert _staged_keys(s3, story_id) == []
    assert not content_dir.exists()
    assert harness.store.load("operator", record.id) is None


def test_approved_run_progress_links_its_published_stories(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    approved = record.advance("running").advance("staged", story_id=story_id).advance("approved")
    harness.store.save(approved)

    progress = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert f'href="/workshop/staged/{story_id}?run={record.id}"' in progress.text
    assert 'data-testid="review-link"' in progress.text


def test_deleting_a_run_does_not_remove_shared_story_artifacts(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    content_dir = harness.settings.content_dir / story_id
    content_dir.mkdir(parents=True)
    (content_dir / "checkpoint.json").write_text("checkpoint")
    request = StoryRequest(theme="the_sleepy_sea", language="it")
    deleted = (
        new_run("operator", request)
        .advance("running")
        .advance("staged", story_id=story_id)
        .advance("approved")
    )
    shared = (
        new_run("operator", request)
        .advance("running")
        .advance("staged", story_id=story_id)
        .advance("approved")
    )
    harness.store.save(deleted)
    harness.store.save(shared)
    unpublished: list[str] = []
    monkeypatch.setattr(
        "src.api.routes.workshop.unpublish_story",
        lambda story_id, settings: unpublished.append(story_id),
    )

    response = harness.client.post(
        f"/workshop/runs/{deleted.id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""
    assert unpublished == []
    assert _staged_keys(s3, story_id)
    assert content_dir.is_dir()
    assert harness.store.load("operator", deleted.id) is None
    assert harness.store.load("operator", shared.id) == shared


def test_settled_runs_show_armed_delete_controls_on_dashboard_and_progress(
    tmp_path: Path, s3: S3Client
) -> None:
    """Deletion is a two-tap armed control (data-delete-btn, no browser
    hx-confirm dialog): inline HTMX removal on the bench, a plain form
    post (303 back to the bench) on the run page."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    settled = record.advance("running").advance("staged")
    harness.store.save(settled)

    dashboard = harness.client.get("/workshop")
    progress = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert f'hx-post="/workshop/runs/{record.id}/delete"' in dashboard.text
    assert "data-delete-btn" in dashboard.text
    assert 'hx-target="closest [data-run-card]"' in dashboard.text
    assert 'hx-swap="outerHTML"' in dashboard.text
    assert "hx-confirm" not in dashboard.text

    assert f'action="/workshop/runs/{record.id}/delete"' in progress.text
    assert "data-delete-btn" in progress.text
    assert "hx-confirm" not in progress.text


def test_live_runs_hide_the_delete_control_from_progress(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it")).advance("running")
    harness.store.save(record)

    progress = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert f'hx-post="/workshop/runs/{record.id}/delete"' not in progress.text


def test_live_runs_hide_the_delete_control_on_dashboard(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it")).advance("running")
    harness.store.save(record)

    dashboard = harness.client.get("/workshop")

    assert f'hx-post="/workshop/runs/{record.id}/delete"' not in dashboard.text


def test_delete_route_returns_empty_for_htmx_requests(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = (
        new_run("operator", StoryRequest(theme="first_snow", language="it"))
        .advance("running")
        .advance("staged")
    )
    harness.store.save(record)

    response = harness.client.post(
        f"/workshop/runs/{record.id}/delete",
        headers={"HX-Request": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.text == ""


def test_delete_route_redirects_for_non_htmx_requests(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = (
        new_run("operator", StoryRequest(theme="first_snow", language="it"))
        .advance("running")
        .advance("staged")
    )
    harness.store.save(record)

    response = harness.client.post(f"/workshop/runs/{record.id}/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"


# ---------------------------------------------------------------------------
# reject route
# ---------------------------------------------------------------------------


def test_rejecting_a_staged_run_settles_it_to_rejected(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    staged = record.advance("running").advance("staged")
    harness.store.save(staged)

    response = harness.client.post(f"/workshop/runs/{record.id}/reject", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "rejected"


def test_rejecting_a_non_staged_run_returns_400(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it")).advance("running")
    harness.store.save(record)

    response = harness.client.post(f"/workshop/runs/{record.id}/reject", follow_redirects=False)

    assert response.status_code == 400
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "running"


def test_reject_route_requires_the_session(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    staged = record.advance("running").advance("staged")
    harness.store.save(staged)

    response = harness.client.post(f"/workshop/runs/{record.id}/reject", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "staged"  # unchanged


def test_reject_route_returns_404_for_unknown_run(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post("/workshop/runs/no-such-run/reject", follow_redirects=False)

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# again route
# ---------------------------------------------------------------------------


def test_run_again_creates_a_new_run_with_the_same_request_and_executes_it(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    request = StoryRequest(theme="the_sleepy_sea", language="it")
    record = new_run("operator", request)
    failed = record.advance("running").advance("failed")
    harness.store.save(failed)

    response = harness.client.post(f"/workshop/runs/{record.id}/again", follow_redirects=False)

    assert response.status_code == 303
    all_runs = harness.store.list_runs()
    assert len(all_runs) == 2  # original + new
    new_records = [r for r in all_runs if r.id != record.id]
    assert len(new_records) == 1
    new_record = new_records[0]
    assert new_record.request == request
    assert new_record.state == "staged"  # TestClient runs background tasks to completion
    assert response.headers["location"] == f"/workshop/runs/{new_record.id}"


def test_run_again_works_on_any_settled_state(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    approved = record.advance("running").advance("staged", story_id=story_id).advance("approved")
    harness.store.save(approved)

    response = harness.client.post(f"/workshop/runs/{record.id}/again", follow_redirects=False)

    assert response.status_code == 303
    new_run_id = response.headers["location"].split("/")[-1]
    new_record = harness.store.load("operator", new_run_id)
    assert new_record is not None
    assert new_record.state == "staged"


def test_again_route_requires_the_session(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    failed = record.advance("running").advance("failed")
    harness.store.save(failed)

    response = harness.client.post(f"/workshop/runs/{record.id}/again", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/workshop"
    assert len(harness.store.list_runs()) == 1  # no new run created


def test_again_route_returns_404_for_unknown_run(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    response = harness.client.post("/workshop/runs/no-such-run/again", follow_redirects=False)

    assert response.status_code == 404


def test_run_page_includes_staged_story_review_links_with_page_count(
    tmp_path: Path, s3: S3Client
) -> None:
    """The run page progress fragment shows 'Review N pages' for staged stories."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)  # has 1 page
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    page = harness.client.get(f"/workshop/runs/{record.id}")
    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    # Both the full run page (which includes the fragment) and the polled
    # fragment must show "Review N pages" linking the staged story.
    for text in (page.text, fragment.text):
        assert "Review 1 page" in text
        assert f"/workshop/staged/{story_id}" in text


def test_story_page_shows_approve_reject_only_when_run_is_staged(
    tmp_path: Path, s3: S3Client
) -> None:
    """Approve+reject forms only visible when run is staged (not approved/rejected)."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    # Staged: footer forms should be present
    page = harness.client.get(f"/workshop/staged/{story_id}?run={record.id}")
    assert f'action="/workshop/runs/{record.id}/approve"' in page.text
    assert f'action="/workshop/runs/{record.id}/reject"' in page.text

    # After approval: footer gone
    harness.client.post(f"/workshop/runs/{record.id}/approve", follow_redirects=False)
    page_after = harness.client.get(f"/workshop/staged/{story_id}?run={record.id}")
    assert f'action="/workshop/runs/{record.id}/approve"' not in page_after.text


def test_dashboard_hides_delete_for_live_runs_via_data_testid(tmp_path: Path, s3: S3Client) -> None:
    """Live (queued/running) runs must not have the delete button in the dashboard."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"))
    running = record.advance("running")
    harness.store.save(running)

    page = harness.client.get("/workshop")

    # The delete button hx-post must not appear for the live run
    assert f'hx-post="/workshop/runs/{record.id}/delete"' not in page.text
    # The run card itself should be visible
    assert (
        record.id[:8] in page.text
        or "first_snow" in page.text.lower()
        or "first snow" in page.text.lower()
    )


def test_run_page_context_includes_staged_story_summaries(tmp_path: Path, s3: S3Client) -> None:
    """Run page context must carry staged_stories with id, title, page_count."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)  # title="La barchetta", 1 page
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    page = harness.client.get(f"/workshop/runs/{record.id}")

    assert "La barchetta" in page.text or "Review" in page.text  # title or review button shown
    assert page.status_code == 200


# ── One story per run (AI-480) ─────────────────────────────────────────────


def test_the_generate_form_has_no_story_count(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()

    page = harness.client.get("/workshop").text

    assert 'name="count"' not in page
    assert "data-stepper" not in page
    assert "ws-stepper" not in page


def test_the_stepper_is_gone_from_the_workshop_assets() -> None:
    static = Path(TEMPLATES_DIR).parent / "static"
    script = (static / "js" / "workshop.js").read_text()
    styles = (static / "css" / "workshop.css").read_text()

    assert "stepper" not in script.lower()
    assert "ws-stepper" not in styles


def test_run_meta_lines_carry_no_story_count(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    dashboard = harness.client.get("/workshop").text
    run_page = harness.client.get(f"/workshop/runs/{record.id}").text

    metas = re.findall(r'class="ws-run-(?:head-)?meta">([^<]*)<', dashboard + run_page)
    assert len(metas) == 2
    for meta in metas:
        assert "stor" not in meta, meta


def test_a_staged_run_card_links_straight_to_its_story(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    page = harness.client.get("/workshop").text

    assert f'href="/workshop/staged/{story_id}?run={record.id}"' in page


def test_the_run_page_shows_one_review_link_for_its_one_story(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    story_id = _stage_fake_story(harness.settings, s3)
    record = new_run("operator", StoryRequest(theme="the_sleepy_sea", language="it"))
    harness.store.save(record.advance("running").advance("staged", story_id=story_id))

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress").text

    assert fragment.count('data-testid="review-link"') == 1


def test_no_stale_clerk_artifacts_survive() -> None:
    """Phase 2 killed clerk-js@5, jsdelivr, the meta-tag key, and the old
    mount id; nothing anywhere under src/ may bring them back."""
    stale = re.compile(
        r"clerk-js@5|cdn\.jsdelivr\.net/npm/@clerk|clerk-publishable-key\" *content=|"
        r'id="clerk-signin"',
    )
    offenders = [
        str(p)
        for p in Path("src").rglob("*")
        if p.suffix in {".html", ".js", ".py"} and stale.search(p.read_text())
    ]
    assert offenders == []


# AI-503: the operator bench offers a theme AND an optional premise, plus a shape.


def test_dashboard_offers_premise_alongside_a_real_theme(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    page = harness.client.get("/workshop").text
    assert 'value="custom"' not in page  # no pseudo-theme that fails validation
    assert 'name="premise"' in page
    premise_tag = page[page.index('name="premise"') - 200 : page.index('name="premise"') + 200]
    assert "disabled" not in premise_tag
    assert "data-custom-premise" not in page
    assert 'name="shape"' in page


@pytest.mark.parametrize("shape", ["linear", "branching"])
def test_an_operator_run_carries_theme_premise_and_shape(
    tmp_path: Path, s3: S3Client, shape: str
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    response = harness.client.post(
        "/workshop/runs",
        data={
            "theme": "the_sleepy_sea",
            "language": "it",
            "premise": "a small boat wants to see the moon",
            "shape": shape,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    [run] = harness.store.list_runs()
    assert run.request.theme == "the_sleepy_sea"
    assert run.request.premise == "a small boat wants to see the moon"
    assert run.request.shape == shape


# ---------------------------------------------------------------------------
# The Temporal engine (ADR-012, move-pipeline-to-temporal task group 4)
# ---------------------------------------------------------------------------


def test_with_the_flag_on_a_run_starts_its_workflow_and_runs_nothing_here(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3, engine="temporal")
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs", data={"theme": "the_sleepy_sea", "language": "it"}, follow_redirects=False
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert record.engine == "temporal"
    assert record.state == "queued"  # the worker moves it on, not this process
    assert harness.runs.started == [record.id]
    assert harness.generated == []
    assert response.headers["location"] == f"/workshop/runs/{record.id}"


def test_with_the_flag_on_running_a_failed_run_again_starts_a_workflow(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3, engine="temporal")
    harness.sign_in()
    failed = new_run("operator", StoryRequest(theme="first_snow", language="it"), engine="temporal")
    harness.store.save(failed.advance("running").advance("failed", failed_step="narrate"))

    response = harness.client.post(f"/workshop/runs/{failed.id}/again", follow_redirects=False)

    assert response.status_code == 303
    [again] = [r for r in harness.store.list_runs() if r.id != failed.id]
    assert again.engine == "temporal"
    assert harness.runs.started == [again.id]
    assert harness.generated == []


def test_a_start_the_server_refuses_as_already_started_is_success(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3, engine="temporal")
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"), engine="temporal")
    harness.store.save(record)

    asyncio.run(harness.runs.start(record))
    asyncio.run(harness.runs.start(record))  # a second web instance

    assert harness.runs.started == [record.id]


def test_a_workflow_that_cannot_start_leaves_the_run_failed_not_queued(
    tmp_path: Path, s3: S3Client
) -> None:
    """A queued Temporal record is never reaped, so a start that failed must
    not leave one blocking the family's one-run-at-a-time cap."""
    harness = _Harness(tmp_path, s3, engine="temporal")
    harness.runs.start_error = RuntimeError("Temporal unreachable")
    harness.sign_in()

    response = harness.client.post(
        "/workshop/runs", data={"theme": "the_sleepy_sea", "language": "it"}, follow_redirects=False
    )

    assert response.status_code == 303
    [record] = harness.store.list_runs()
    assert record.state == "failed"
    assert record.engine == "temporal"
    assert harness.generated == []


def test_turning_the_flag_off_leaves_a_live_temporal_run_on_the_worker(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3, engine="inprocess")
    harness.sign_in()
    on_worker = new_run(
        "operator", StoryRequest(theme="first_snow", language="it"), engine="temporal"
    ).advance("running")
    harness.store.save(on_worker)

    harness.client.post(
        "/workshop/runs", data={"theme": "the_sleepy_sea", "language": "it"}, follow_redirects=False
    )
    harness.client.get(f"/workshop/runs/{on_worker.id}/progress")

    [new] = [r for r in harness.store.list_runs() if r.id != on_worker.id]
    assert new.engine == "inprocess"
    assert new.state == "staged"  # ran here, as before
    assert harness.generated == [new.id]  # the live Temporal run was not run here
    assert harness.runs.started == []
    reloaded = harness.store.load("operator", on_worker.id)
    assert reloaded is not None
    assert reloaded.state == "running"


def _temporal_run(*steps: str) -> RunRecord:
    """A running Temporal record whose activities have entered these beads."""
    record = new_run(
        "operator", StoryRequest(theme="first_snow", language="it"), engine="temporal"
    ).advance("running")
    for step in steps:
        record = record.at_step(step)
    return record


def _bead_states(html: str) -> dict[str, str]:
    return {
        label: state
        for state, label in re.findall(r'ws-bead-label ws-bead-label--(\w+)">(\w+)<', html)
    }


def test_a_temporal_run_in_narrate_shows_write_and_safety_done_and_narrate_current(
    tmp_path: Path, s3: S3Client
) -> None:
    """The beads come from the record, not the web container's disk: a folder
    left there for a later step is ignored."""
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write", "safety", "narrate")
    harness.store.save(record)
    (harness.settings.content_dir / "first_snow-it-abc" / "illustrate").mkdir(parents=True)

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    beads = _bead_states(fragment.text)
    assert beads["write"] == "done"
    assert beads["safety"] == "done"
    assert beads["narrate"] == "current"
    assert beads["illustrate"] == "future"
    assert "Narrating the pages" in fragment.text
    page = harness.client.get(f"/workshop/runs/{record.id}")
    assert _bead_states(page.text)["narrate"] == "current"


def test_a_temporal_run_in_revise_shows_revise_current(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write", "safety", "revise")
    harness.store.save(record)

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert _bead_states(fragment.text)["revise"] == "current"
    assert "Softening for bedtime" in fragment.text


def test_a_failed_temporal_run_names_the_step_it_failed_in(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write", "safety", "narrate").advance(
        "failed", error="narrate gave up", failed_step="narrate"
    )
    harness.store.save(record)

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert "The run rested at narrate" in fragment.text
    assert _rest_bead(fragment.text) == ["narrate"]


def test_a_queued_temporal_run_with_no_worker_shows_it_waiting(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it"), engine="temporal")
    harness.store.save(record)

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert "In the queue" in fragment.text
    assert "hx-get" in fragment.text  # still waiting for a worker
    assert harness.runs.described == [record.id]
    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "queued"


@pytest.mark.parametrize("closed", ["failed", "timed out", "terminated", "cancelled"])
def test_a_closed_workflow_marks_its_running_record_failed_on_the_next_read(
    tmp_path: Path, s3: S3Client, closed: str
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write", "safety", "narrate", "illustrate")
    harness.store.save(record)
    harness.runs.closed[record.id] = closed

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    reloaded = harness.store.load("operator", record.id)
    assert reloaded is not None
    assert reloaded.state == "failed"
    assert reloaded.failed_step == "illustrate"
    assert closed in (reloaded.error or "")
    assert "The run rested at illustrate" in fragment.text
    assert "hx-get" not in fragment.text


def test_a_queued_run_with_no_workflow_is_marked_failed_once_past_the_grace(
    tmp_path: Path, s3: S3Client
) -> None:
    # The web died after saving the record and before starting its workflow:
    # left queued, it would hold the family's one active run forever.
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    old = new_run("operator", StoryRequest(theme="first_snow", language="it"), engine="temporal")
    old = old.model_copy(update={"updated_at": datetime.now(UTC) - timedelta(minutes=5)})
    fresh = new_run("operator", StoryRequest(theme="first_snow", language="it"), engine="temporal")
    for record in (old, fresh):
        harness.store.save(record)
        harness.runs.closed[record.id] = NO_WORKFLOW

    harness.client.get(f"/workshop/runs/{old.id}/progress")
    harness.client.get(f"/workshop/runs/{fresh.id}/progress")

    reloaded_old = harness.store.load("operator", old.id)
    reloaded_fresh = harness.store.load("operator", fresh.id)
    assert reloaded_old is not None and reloaded_old.state == "failed"
    assert "no workflow" in (reloaded_old.error or "")
    # Within the grace its start may still be on its way: left queued.
    assert reloaded_fresh is not None and reloaded_fresh.state == "queued"


def test_the_workflow_is_described_at_most_once_per_reap_interval(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write")
    harness.store.save(record)

    for _ in range(3):
        harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert harness.runs.described == [record.id]


def test_an_unreachable_temporal_does_not_break_the_progress_poll(
    tmp_path: Path, s3: S3Client
) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = _temporal_run("write")
    harness.store.save(record)
    harness.runs.describe_error = RuntimeError("Temporal unreachable")

    fragment = harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert fragment.status_code == 200
    assert 'data-state="running"' in fragment.text


def test_an_in_process_run_is_never_described(tmp_path: Path, s3: S3Client) -> None:
    harness = _Harness(tmp_path, s3)
    harness.sign_in()
    record = new_run("operator", StoryRequest(theme="first_snow", language="it")).advance("running")
    harness.store.save(record)

    harness.client.get(f"/workshop/runs/{record.id}/progress")

    assert harness.runs.described == []
