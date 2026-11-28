"""revise: targeted rewrite on failure; two failed revisions reject the story.

docs/architecture.md "Why no framework": the loop below is the pipeline's
one bounded retry — a plain `while`, not a graph runtime. docs/product.md
"Safety" enforcement: any fail routes to revise; two fails reject. Failures
come from two gates: content limits as code (content_rules) and the
cross-family safety judge.
"""

import logging
from collections.abc import Sequence
from typing import Literal

from pydantic_ai import Agent
from pydantic_ai.models import Model

from src.config import Settings
from src.observability import timed_step
from src.pipeline.cache import ArtifactCache, run_step
from src.pipeline.content_rules import check_story, length_note
from src.pipeline.models import Language, SafetyReport, Story, Theme
from src.pipeline.providers import build_model
from src.pipeline.steps.safety import safety_gate
from src.pipeline.steps.write import (
    BRANCHING_INSTRUCTIONS,
    WRITE_INSTRUCTIONS,
    BranchingStoryDraft,
    StoryDraft,
    branching_story_from_draft,
    dialect_note,
    story_from_draft,
    write_story,
)

logger = logging.getLogger(__name__)

MAX_REVISIONS = 2

# Bump when the instructions change: prompt text is a cache-key input by proxy.
# 2: the branching reviser gets the branching structure (GitHub #195).
PROMPT_VERSION = 2

_REVISING = """
You are revising an existing story that failed review. Fix ONLY what the
listed failures name; keep everything that already works — same title
unless a failure demands otherwise, same scenes, same tone. Return the
complete corrected story.
"""

REVISE_INSTRUCTIONS = WRITE_INSTRUCTIONS + _REVISING

# A branching story keeps its shared pages, split and two arms, so its reviser
# needs the branching structure, not only the linear "exactly 10 pages" rules.
BRANCHING_REVISE_INSTRUCTIONS = BRANCHING_INSTRUCTIONS + _REVISING


class StoryRejectedError(Exception):
    """Raised when a story still fails its gates after MAX_REVISIONS rewrites."""

    def __init__(self, story: Story, failures: Sequence[str]) -> None:
        self.story = story
        self.failures = list(failures)
        # "content_rules/<rule>" / "safety/<rule>" names only — every failure
        # line is "<name>: <free text>", and only the name is safe to log.
        self.criteria = sorted({failure.split(":", 1)[0] for failure in self.failures})
        super().__init__(
            f"story {story.id} rejected after {MAX_REVISIONS} failed revisions: "
            + "; ".join(self.failures)
        )


def build_revise_agent(model: Model) -> Agent[None, StoryDraft]:
    return Agent(model=model, output_type=StoryDraft, instructions=REVISE_INSTRUCTIONS)


def build_branching_revise_agent(model: Model) -> Agent[None, BranchingStoryDraft]:
    return Agent(
        model=model, output_type=BranchingStoryDraft, instructions=BRANCHING_REVISE_INSTRUCTIONS
    )


def revise_story(
    story: Story,
    failures: Sequence[str],
    settings: Settings,
    cache: ArtifactCache,
    *,
    model: Model | None = None,
) -> Story:
    """One targeted rewrite of a failed story; unchanged inputs, zero API calls."""
    llm = model if model is not None else build_model(settings.write_model, settings)
    inputs: dict[str, object] = {
        "story": story.model_dump(mode="json"),
        "failures": list(failures),
        "model": settings.write_model,
        "prompt_version": PROMPT_VERSION,
    }
    # The notes the prompt sends, only when present, so a language with none
    # keeps its cache key (as write and safety key on the length note).
    if note := length_note(story.language):
        inputs["length_note"] = note
    if note := dialect_note(story.language):
        inputs["dialect_note"] = note

    def produce() -> bytes:
        failure_lines = "\n".join(f"- {failure}" for failure in failures)
        prompt = (
            f"This story failed review:\n{story.model_dump_json()}\n\n"
            f"Failures to fix:\n{failure_lines}"
        )
        if note := length_note(story.language):
            prompt += f"\n\n{note}"
        if note := dialect_note(story.language):
            prompt += f"\n\n{note}"
        if story.shape == "branching":
            branching_draft = build_branching_revise_agent(llm).run_sync(prompt).output
            revised = branching_story_from_draft(
                branching_draft, story_id=story.id, theme=story.theme, language=story.language
            )
        else:
            draft = build_revise_agent(llm).run_sync(prompt).output
            revised = story_from_draft(
                draft, story_id=story.id, theme=story.theme, language=story.language
            )
        return revised.model_dump_json().encode()

    return Story.model_validate_json(run_step(cache, "revise", inputs, produce))


def gate_failures(story: Story, report: SafetyReport) -> list[str]:
    """Everything wrong with this story, named precisely for a targeted rewrite."""
    failures = [
        f"content_rules/{violation.rule}: {violation.detail}" for violation in check_story(story)
    ]
    failures.extend(
        f"safety/{verdict.rule}: {verdict.reason}"
        for verdict in report.verdicts
        if not verdict.passed
    )
    return failures


def author_story(
    theme: Theme,
    language: Language,
    settings: Settings,
    cache: ArtifactCache,
    *,
    shape: Literal["linear", "branching"] = "linear",
    write_model: Model | None = None,
    safety_model: Model | None = None,
    revise_model: Model | None = None,
    premise: str | None = None,
    run_nonce: str | None = None,
) -> tuple[Story, SafetyReport]:
    """write → gate → bounded revise: the one loop the pipeline owns.

    Every candidate — the original and each revision — must clear both the
    content limits (as code) and all eight text safety verdicts. Two failed
    revisions reject the story. The shape selects a linear or branching
    writer; revise infers it from the story it is correcting.
    """
    with timed_step("write", shape=shape):
        story = write_story(
            theme,
            language,
            settings,
            cache,
            model=write_model,
            premise=premise,
            shape=shape,
            run_nonce=run_nonce,
        )
    with timed_step("safety", story_id=story.id, attempt=0):
        report = safety_gate(story, settings, cache, model=safety_model)
    failures = gate_failures(story, report)

    revisions = 0
    while failures and revisions < MAX_REVISIONS:
        revisions += 1
        with timed_step("revise", story_id=story.id, attempt=revisions, failures=len(failures)):
            story = revise_story(story, failures, settings, cache, model=revise_model)
        with timed_step("safety", story_id=story.id, attempt=revisions):
            report = safety_gate(story, settings, cache, model=safety_model)
        failures = gate_failures(story, report)

    if failures:
        raise reject_story(story, failures, revisions)
    return story, report


def reject_story(story: Story, failures: Sequence[str], attempt: int) -> StoryRejectedError:
    """The rejection for a story still failing its gates, logged by criterion name."""
    rejected = StoryRejectedError(story, failures)
    logger.warning(
        "story_safety_rejected",
        extra={
            "event": "story_safety_rejected",
            "story_id": story.id,
            "criteria": ",".join(rejected.criteria),
            "failure_count": len(failures),
            "attempt": attempt,
        },
    )
    return rejected
