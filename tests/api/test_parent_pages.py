"""/parent page tests (AI-411): sign-in rendering, feature guard, identity dispatch."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.api.auth as auth_module
import src.api.routes.parent as parent_module
from src.api.auth import SESSION_COOKIE
from src.api.routes._templates import TEMPLATES_DIR
from src.api.routes.parent import get_run_manager, get_temporal_runs
from src.api.routes.parent import router as parent_router
from src.config import Settings, get_settings
from src.workshop.manager import RunCapExceeded
from src.workshop.records import StoryRequest, new_run
from tests.api.clerk_jwt import (
    clerk_settings,
    generate_rsa_keypair,
    make_mock_fetch,
    mint_token,
    valid_payload,
)
from tests.workshop.fake_temporal_runs import FakeTemporalRuns

VALID_TOKEN = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def reset_jwks_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module._jwks_state, "keys", None)
    monkeypatch.setattr(auth_module._jwks_state, "fetched_at", 0.0)


def _make_app(settings: Settings) -> FastAPI:
    app = FastAPI()
    app.include_router(parent_router)
    app.dependency_overrides[get_settings] = lambda: settings
    return app


def _signed_in_client(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    role: str | None = None,
    **payload_kwargs: Any,
) -> TestClient:
    private_key = generate_rsa_keypair()
    monkeypatch.setattr(auth_module, "_fetch_jwks", make_mock_fetch(private_key))
    payload = valid_payload(**payload_kwargs)
    # valid_payload does not accept role; inject it here if provided.
    if role is not None:
        payload["role"] = role
    token = mint_token(private_key, payload)
    client = TestClient(_make_app(settings))
    client.cookies.set(SESSION_COOKIE, token)
    return client


def test_anonymous_gets_sign_in_page_with_clerk_script() -> None:
    # issuer set explicitly: the route derives the FAPI host from it (the pk
    # fallback would decode the dummy key's suffix into garbage).
    client = TestClient(_make_app(clerk_settings(clerk_issuer="https://test.clerk.test")))
    response = client.get("/parent")
    assert response.status_code == 200
    assert "clerk.browser.js" in response.text
    assert 'data-clerk-publishable-key="pk_test_xxx"' in response.text
    # FAPI host derived from clerk_issuer
    assert "test.clerk.test/npm/@clerk/clerk-js@6" in response.text
    assert "test.clerk.test/npm/@clerk/ui@1" in response.text
    assert 'data-auth-door="parent"' in response.text


def test_unset_clerk_config_404s_the_page() -> None:
    client = TestClient(_make_app(clerk_settings(jwks_url="")))
    assert client.get("/parent").status_code == 404


def test_signed_in_unprovisioned_gets_onboarding_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issuer set: rendering the sign-in page runs _fapi_host, and the dummy
    # publishable key (pk_test_xxx) is not valid base64 for the pk fallback.
    client = _signed_in_client(
        monkeypatch,
        clerk_settings(clerk_issuer="https://test.clerk.test"),
        include_family_token=False,
        iss="https://test.clerk.test",
    )
    response = client.get("/parent")
    assert response.status_code == 200
    assert "data-parent-onboarding" in response.text  # JS will POST /parent/api/provision


def test_disabled_session_gets_403(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _signed_in_client(
        monkeypatch, clerk_settings(), include_family_token=False, disabled=True
    )
    assert client.get("/parent").status_code == 403


def test_provision_url_is_unchanged_after_prefix_refactor() -> None:
    app = _make_app(clerk_settings())
    assert str(app.url_path_for("provision")) == "/parent/api/provision"


class _FakeManager:
    """Records submit calls; optionally raises RunCapExceeded."""

    def __init__(
        self, raise_cap: RunCapExceeded | None = None, *, engine: Any = "inprocess"
    ) -> None:
        self.engine = engine
        self.submits: list[tuple[str, Any]] = []
        self.executed: list[Any] = []
        self.raise_cap = raise_cap
        self.reap_calls = 0

        class _FakeStore:
            def list_runs(self, *, family_token: str | None = None, state: Any = None) -> list[Any]:
                return []

        self.store = _FakeStore()

    def reap_stale(self, runs: Any = None) -> list[Any]:
        self.reap_calls += 1
        return []

    async def submit(self, family_token: str, request: Any) -> Any:
        if self.raise_cap is not None:
            raise self.raise_cap
        self.submits.append((family_token, request))
        return new_run(family_token, request, engine=self.engine)

    async def execute(self, record: Any) -> Any:
        self.executed.append(record)
        return record


def _parent_client(
    monkeypatch: pytest.MonkeyPatch,
    manager: _FakeManager,
    *,
    family_token: str = VALID_TOKEN,
    runs: FakeTemporalRuns | None = None,
) -> TestClient:
    private_key = generate_rsa_keypair()
    monkeypatch.setattr(auth_module, "_fetch_jwks", make_mock_fetch(private_key))
    # Stub out R2 calls — parent routes call list_family_shelf for tab counts.
    monkeypatch.setattr(parent_module, "list_family_shelf", lambda settings, family_token: [])
    # Issuer set so the cap-hit branch can render being_made.html (_fapi_host would
    # otherwise try to base64-decode the dummy publishable key). The minted
    # token must carry a matching iss so require_parent still verifies.
    issuer = "https://test.clerk.test"
    settings = clerk_settings(clerk_issuer=issuer)
    app = _make_app(settings)
    app.dependency_overrides[get_run_manager] = lambda: manager
    fake_runs = runs or FakeTemporalRuns(settings)
    app.dependency_overrides[get_temporal_runs] = lambda: fake_runs
    token = mint_token(private_key, valid_payload(family_token=family_token, iss=issuer))
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, token)
    return client


def test_story_request_submits_under_session_family_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _FakeManager()
    client = _parent_client(monkeypatch, manager)
    response = client.post(
        "/parent/runs",
        data={"theme": "the_sleepy_sea", "language": "it", "premise": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/parent"
    assert len(manager.submits) == 1
    assert manager.submits[0][0] == VALID_TOKEN  # session token, no form override
    assert len(manager.executed) == 1  # background execution kicked off


def test_form_cannot_override_family_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tenancy rule: a posted family_token field is ignored entirely."""
    manager = _FakeManager()
    client = _parent_client(monkeypatch, manager)
    client.post(
        "/parent/runs",
        data={
            "theme": "the_sleepy_sea",
            "language": "it",
            "family_token": "f" * 32,
        },
        follow_redirects=False,
    )
    assert manager.submits[0][0] == VALID_TOKEN


def test_cap_hit_renders_friendly_message_with_active_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    running = active.advance("running")
    manager = _FakeManager(
        raise_cap=RunCapExceeded("a story is already being made", active=running)
    )
    client = _parent_client(monkeypatch, manager)
    response = client.post(
        "/parent/runs",
        data={"theme": "the_sleepy_sea", "language": "it"},
    )
    assert response.status_code == 200
    assert "already being made" in response.text
    assert "running" in response.text  # the active run's state is shown


def test_unauthenticated_story_post_returns_401(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _make_app(clerk_settings())
    response = TestClient(app).post(
        "/parent/runs", data={"theme": "the_sleepy_sea", "language": "it"}
    )
    assert response.status_code == 401


def _store_with_runs(manager: _FakeManager, records: list[Any]) -> None:
    class _FakeStore:
        def list_runs(self, *, family_token: str | None = None, state: Any = None) -> list[Any]:
            return [r for r in records if family_token is None or r.family_token == family_token]

        def load(self, family_token: str, run_id: str) -> Any:
            for r in records:
                if r.family_token == family_token and r.id == run_id:
                    return r
            return None

    manager.store = _FakeStore()  # type: ignore[attr-defined]


def test_being_made_lists_only_this_familys_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    other = new_run("f" * 32, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine, other])
    client = _parent_client(monkeypatch, manager)
    response = client.get("/parent")
    assert response.status_code == 200
    assert mine.id in response.text
    assert other.id not in response.text


def test_being_made_page_seeds_the_session_family_token_for_same_device_overlay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Being made page emits the family token so a same-device child player adopts
    it (IndexedDB) and merges the family overlay. The token is the SESSION token,
    never a form value — same tenancy boundary as everything else here."""
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)

    response = client.get("/parent")

    assert response.status_code == 200
    assert f'<meta name="family-token" content="{VALID_TOKEN}"' in response.text
    assert "/static/js/family-adopt.js" in response.text


def test_cross_tenant_progress_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE tenancy test: family A cannot view family B's run — by URL guessing either."""
    others = new_run("f" * 32, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [others])
    client = _parent_client(monkeypatch, manager)  # session = VALID_TOKEN (family A)
    assert client.get(f"/parent/runs/{others.id}/progress").status_code == 404


def test_progress_poll_reaps_stale_runs_so_a_family_can_self_heal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M9: only an operator's dashboard poll used to call reap_stale(); a
    family stuck behind a stranded run had no self-service path. The parent
    progress poll must reap too."""
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)
    client.get(f"/parent/runs/{mine.id}/progress")
    assert manager.reap_calls == 1


def test_own_progress_fragment_polls_parent_url(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)
    response = client.get(f"/parent/runs/{mine.id}/progress")
    assert response.status_code == 200
    assert f"/parent/runs/{mine.id}/progress" in response.text  # hx-get, not /workshop
    assert "/workshop" not in response.text  # no operator URLs leak to parents
    assert "Delete run" not in response.text  # operator controls hidden


def test_progress_fragment_keeps_the_run_title_and_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The polled swap must not erase which story is which (AI-460 follow-up)."""
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)
    response = client.get(f"/parent/runs/{mine.id}/progress")
    assert "the sleepy sea" in response.text
    assert "Italiano" in response.text


def test_failed_run_shows_rested_not_the_pipeline_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parents see a calm 'rested' chip; the raw pipeline error is operator-only."""
    run = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    run = run.advance("running").advance("failed", error="Traceback: ElevenLabs 429")
    manager = _FakeManager()
    _store_with_runs(manager, [run])
    client = _parent_client(monkeypatch, manager)
    response = client.get(f"/parent/runs/{run.id}/progress")
    assert response.status_code == 200
    assert "rested" in response.text
    assert "ElevenLabs" not in response.text


def test_failed_run_row_rests_at_the_step_that_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#172: the parent row names the recorded step, not "write"."""
    run = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    run = run.advance("running").advance("failed", error="boom", failed_step="illustrate")
    manager = _FakeManager()
    _store_with_runs(manager, [run])
    client = _parent_client(monkeypatch, manager)
    response = client.get(f"/parent/runs/{run.id}/progress")
    assert "rested at illustrate" in response.text
    assert "rested at write" not in response.text


def test_workshop_progress_fragment_is_unchanged_for_operator() -> None:
    """The parametrization must not alter the workshop's rendering defaults."""
    from src.api.routes import workshop as workshop_module  # noqa: PLC0415

    # smoke: the workshop progress route still renders with /workshop URLs.
    # Covered fully by the existing tests/workshop/test_routes.py suite —
    # this test just pins the default base_url in the template.
    source = (workshop_module.TEMPLATES_DIR / "workshop" / "_progress.html").read_text()
    assert 'base_url | default("/workshop/runs")' in source.replace("'", '"')


def test_operator_is_redirected_from_parent_to_workshop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _signed_in_client(monkeypatch, clerk_settings(), role="operator")
    resp = client.get("/parent", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/workshop"


def test_clerk_loads_nowhere_in_the_child_player() -> None:
    """Settled (ADR-003): the child player never loads Clerk.

    Both admin surfaces are Clerk-gated — the parent area (/parent, AI-411) and
    the operator workshop (/workshop, AI-426) — so Clerk assets legitimately live
    in their template dirs and in workshop.js. The invariant that still holds,
    and that this guards, is that NO Clerk script, hostname, or cookie logic ever
    reaches a child-player path. Scans every template outside
    src/templates/parent|workshop|auth and every static JS file except the two
    admin modules (workshop.js, auth.js), which only admin templates load.
    """
    import re  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    root = Path(__file__).resolve().parent.parent.parent / "src"
    pattern = re.compile(r"clerk", re.IGNORECASE)
    admin_template_dirs = ("templates/auth", "templates/parent", "templates/workshop")
    offenders: list[str] = []
    for path in (root / "templates").rglob("*.html"):
        norm = str(path).replace("\\", "/")
        if any(admin_dir in norm for admin_dir in admin_template_dirs):
            continue
        if pattern.search(path.read_text()):
            offenders.append(str(path))
    admin_js = ("workshop.js", "auth.js")
    for path in (root / "static" / "js").rglob("*.js"):
        if path.name in admin_js:  # the operator/parent surfaces' own admin JS
            continue
        if pattern.search(path.read_text()):
            offenders.append(str(path))
    assert offenders == [], f"Clerk reference reached a child-player path: {offenders}"


# ── One story per run (AI-480): /parent/runs replaces the retired routes ──────


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/parent/packs"),
        ("get", "/parent/packs/abc/progress"),
        ("post", "/parent/packs/abc/approve"),
        ("post", "/parent/packs/abc/reject"),
    ],
)
def test_the_old_pack_routes_are_gone(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    client = _parent_client(monkeypatch, _FakeManager())
    response = getattr(client, method)(path, follow_redirects=False)
    assert response.status_code in (404, 405)


def test_a_story_request_submits_one_story_request(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    client = _parent_client(monkeypatch, manager)
    client.post(
        "/parent/runs",
        data={"theme": "the_sleepy_sea", "language": "it", "premise": "a lost mitten"},
        follow_redirects=False,
    )
    [(_, request)] = manager.submits
    assert request == StoryRequest(theme="the_sleepy_sea", language="it", premise="a lost mitten")


def test_being_made_rows_poll_the_runs_progress_url(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)

    page = client.get("/parent").text

    assert f'hx-get="/parent/runs/{mine.id}/progress"' in page
    assert 'aria-current="page">Being made' in page


def test_the_parent_pages_never_say_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = new_run(VALID_TOKEN, StoryRequest(theme="the_sleepy_sea", language="it"))
    manager = _FakeManager()
    _store_with_runs(manager, [mine])
    client = _parent_client(monkeypatch, manager)

    for path in (
        "/parent",
        "/parent/make",
        "/parent/stories",
        f"/parent/runs/{mine.id}/progress",
    ):
        text = client.get(path).text.lower()
        assert re.search(r"\bpacks?\b", text) is None, path


def test_the_being_made_template_replaces_packs() -> None:
    parent_templates = Path(TEMPLATES_DIR) / "parent"
    assert (parent_templates / "being_made.html").is_file()
    assert not (parent_templates / "packs.html").exists()
    header = (parent_templates / "_header.html").read_text()
    assert '("being_made", "/parent", "Being made"' in header


def test_published_at_maps_approved_story_ids_and_skips_runs_without_one() -> None:
    request = StoryRequest(theme="the_sleepy_sea", language="it")
    approved = new_run(VALID_TOKEN, request).advance("running").advance("staged", story_id="s1")
    approved = approved.advance("approved")
    empty = new_run(VALID_TOKEN, request).advance("running").advance("staged").advance("approved")
    staged = new_run(VALID_TOKEN, request).advance("running").advance("staged", story_id="s2")

    published = parent_module._published_at([approved, empty, staged])

    assert published == {"s1": approved.updated_at}


def test_with_the_flag_on_a_parent_request_starts_a_workflow_not_a_background_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _FakeManager(engine="temporal")
    runs = FakeTemporalRuns(clerk_settings())
    client = _parent_client(monkeypatch, manager, runs=runs)

    response = client.post(
        "/parent/runs", data={"theme": "the_sleepy_sea", "language": "it"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert len(manager.submits) == 1
    assert manager.executed == []  # nothing runs in the web process
    assert len(runs.started) == 1
