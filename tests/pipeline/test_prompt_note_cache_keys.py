"""Every prompt note a step sends is part of its cache key (review F5 on #220).

The R2 tier keeps a run's artifacts across deploys, so a step whose prompt
changed but whose key did not would hand a re-queued run a stale answer.
Revise sends the length note and the dialect note; write sends the dialect
note too. A changed note must miss the cache and reach the model again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.pipeline.cache import cache_key
from src.pipeline.steps import revise, write
from src.pipeline.steps.revise import revise_story
from src.pipeline.steps.write import story_from_draft, write_story
from tests.pipeline.test_authoring_steps import DraftModel, _cache, _settings, good_draft

if TYPE_CHECKING:
    from pathlib import Path

    from src.pipeline.models import Story

FAILURES = ["safety/no_romance: a kiss"]


def _story() -> Story:
    return story_from_draft(good_draft(), story_id="s-1", theme="the_sleepy_sea", language="en")


@pytest.mark.parametrize("note", ["length_note", "dialect_note"])
def test_a_changed_note_misses_the_revise_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, note: str
) -> None:
    cache, settings = _cache(tmp_path), _settings()
    model = DraftModel(good_draft("hum"))
    story = _story()

    revise_story(story, FAILURES, settings, cache, model=model)
    revise_story(story, FAILURES, settings, cache, model=model)
    assert model.calls == 1

    monkeypatch.setattr(revise, note, lambda _language: "A new note for this language.")
    revise_story(story, FAILURES, settings, cache, model=model)
    assert model.calls == 2


def test_a_changed_dialect_note_misses_the_write_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, settings = _cache(tmp_path), _settings()
    model = DraftModel(good_draft())

    write_story("the_sleepy_sea", "en", settings, cache, model=model)
    write_story("the_sleepy_sea", "en", settings, cache, model=model)
    assert model.calls == 1

    monkeypatch.setattr(write, "dialect_note", lambda _language: "Write in a new variety.")
    write_story("the_sleepy_sea", "en", settings, cache, model=model)
    assert model.calls == 2


def test_a_language_without_notes_keeps_its_revise_cache_key(tmp_path: Path) -> None:
    """No note, no new key input: existing English revise caches still hit."""
    cache, settings = _cache(tmp_path), _settings()
    story = _story()
    revise_story(story, FAILURES, settings, cache, model=DraftModel(good_draft("hum")))
    legacy = cache_key(
        {
            "story": story.model_dump(mode="json"),
            "failures": FAILURES,
            "model": settings.write_model,
            "prompt_version": revise.PROMPT_VERSION,
        }
    )
    assert [path.name for path in (cache.story_dir / "revise").iterdir()] == [f"{legacy}.json"]
