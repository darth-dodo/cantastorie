"""Behavior specs for parent approve → private overlay publish (Seam 2).

A family approving a staged story publishes it to their own overlay lane
(published/families/{token}/…), never the shared shelf, and settles the run to
approved. Tenancy is enforced: a family cannot approve another family's run
(404), and the family_token is taken from the session, never the URL/form.

All S3 traffic runs on moto; Clerk sessions are minted locally against a mock
JWKS. Mirrors the Harness in tests/api/test_library_routes.py.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from mypy_boto3_s3 import S3Client

import src.api.routes.parent as parent_module
from src.api import auth as auth_mod
from src.api.auth import SESSION_COOKIE
from src.api.main import create_app
from src.api.routes.parent import get_family_publisher
from src.api.routes.workshop import get_run_manager, get_temporal_runs
from src.config import get_settings
from src.pipeline.publish import staged_digest
from src.workshop.manager import RunManager
from src.workshop.records import RunRecord, RunStore, StoryRequest, new_run
from tests.api.clerk_jwt import (
    clerk_settings,
    generate_rsa_keypair,
    make_mock_fetch,
    mint_token,
    now,
)
from tests.workshop.fake_temporal_runs import FakeTemporalRuns

BUCKET = "cantastorie-published"
PENDING_BUCKET = "cantastorie-pending"

FAMILY = "a" * 32
OTHER_FAMILY = "b" * 32


@pytest.fixture
def s3() -> Iterator[S3Client]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET)
        client.create_bucket(Bucket=PENDING_BUCKET)
        yield client


def _staged_run(store: RunStore, family_token: str, story_id: str | None) -> RunRecord:
    record = new_run(family_token, StoryRequest(theme="first_snow", language="it"))
    record = record.advance("running").advance("staged", story_id=story_id)
    store.save(record)
    return record


class Harness:
    def __init__(self, tmp_path: Path, s3: S3Client) -> None:
        self.key = generate_rsa_keypair()
        auth_mod._fetch_jwks = make_mock_fetch(self.key)  # type: ignore[assignment]
        auth_mod._jwks_state.keys = None
        auth_mod._jwks_state.fetched_at = 0.0
        self.settings = clerk_settings(clerk_issuer="https://test.clerk.test").model_copy(
            update={
                "r2_bucket": BUCKET,
                "r2_pending_bucket": PENDING_BUCKET,
                "content_dir": tmp_path / "content",
            }
        )
        self.store = RunStore(self.settings, client=s3)
        self.manager = RunManager(
            self.store, self.settings, generate=lambda request, s: "pending/staged/stub"
        )
        # Capture (story_id, family_token) pairs instead of touching R2, and
        # the reviewed digest each publish was bound to (H1).
        self.published: list[tuple[str, str | None]] = []
        self.digests: list[str] = []
        app = create_app()
        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_run_manager] = lambda: self.manager
        app.dependency_overrides[get_family_publisher] = lambda: self.publish
        self.runs = FakeTemporalRuns(self.settings)
        app.dependency_overrides[get_temporal_runs] = lambda: self.runs
        self.client = TestClient(app, base_url="https://testserver")

    def publish(self, story_id: str, family_token: str, expected_digest: str) -> None:
        self.published.append((story_id, family_token))
        self.digests.append(expected_digest)

    def sign_in(self, claims: dict[str, Any]) -> None:
        payload = {
            **claims,
            "iat": now(),
            "nbf": now(),
            "exp": now() + 3600,
            "iss": "https://test.clerk.test",
        }
        self.client.cookies.set(SESSION_COOKIE, mint_token(self.key, payload))


PARENT: dict[str, Any] = {"sub": "user_parent", "family_token": FAMILY}


def test_approving_a_staged_story_publishes_to_the_family_overlay(
    tmp_path: Path, s3: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(tmp_path, s3)
    # A reviewed run whose staged story is still in the pending bucket (B2).
    monkeypatch.setattr(parent_module, "_build_client", lambda settings: s3)
    s3.put_object(
        Bucket=PENDING_BUCKET, Key="pending/staged/first_snow-it-fake0001/story.json", Body=b"{}"
    )
    record = _staged_run(harness.store, FAMILY, "first_snow-it-fake0001")
    harness.store.save(
        record.mark_reviewed(staged_digest("first_snow-it-fake0001", harness.settings, client=s3))
    )
    harness.sign_in(PARENT)

    response = harness.client.post(f"/parent/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 303
    assert harness.published == [("first_snow-it-fake0001", FAMILY)]
    reloaded = harness.store.load(FAMILY, record.id)
    assert reloaded is not None
    assert reloaded.state == "approved"


def test_a_family_cannot_approve_another_familys_run(tmp_path: Path, s3: S3Client) -> None:
    harness = Harness(tmp_path, s3)
    other = _staged_run(harness.store, OTHER_FAMILY, "first_snow-it-fake0002")
    harness.sign_in(PARENT)  # session = FAMILY

    response = harness.client.post(f"/parent/runs/{other.id}/approve", follow_redirects=False)

    assert response.status_code == 404
    assert harness.published == []
    reloaded = harness.store.load(OTHER_FAMILY, other.id)
    assert reloaded is not None
    assert reloaded.state == "staged"  # untouched


def test_approving_a_non_staged_run_does_not_publish(tmp_path: Path, s3: S3Client) -> None:
    harness = Harness(tmp_path, s3)
    record = new_run(FAMILY, StoryRequest(theme="first_snow", language="it"))
    harness.store.save(record.advance("running"))  # still running, not staged
    harness.sign_in(PARENT)

    response = harness.client.post(f"/parent/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 400
    assert harness.published == []


def test_approve_requires_a_signed_in_parent(tmp_path: Path, s3: S3Client) -> None:
    harness = Harness(tmp_path, s3)
    record = _staged_run(harness.store, FAMILY, "first_snow-it-fake0003")

    response = harness.client.post(f"/parent/runs/{record.id}/approve", follow_redirects=False)

    assert response.status_code == 401
    assert harness.published == []
