"""Provider fakes for the story run activities and workflow (task group 2).

Every provider seam the pipeline already injects is faked here, and every fake
counts its calls, so a test can prove a step bought nothing twice. Text models
are pydantic-ai FunctionModels, narration and images are httpx MockTransports
behind the real clients (and so behind the real retry transport). R2 is moto.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import SecretStr
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from src.config import Settings
from src.pipeline.content_rules import ARM_PAGES, PAGE_COUNT
from src.pipeline.models import IMAGE_SAFETY_CRITERIA, SAFETY_RULES, Story
from src.pipeline.providers import NarrationClient
from src.pipeline.retry import RetryTransport
from src.pipeline.steps.write import (
    BranchingStoryDraft,
    StoryDraft,
    branching_story_from_draft,
    story_from_draft,
)
from src.workshop.temporal.activities import Providers

if TYPE_CHECKING:
    from pathlib import Path

PUBLIC_BUCKET = "cantastorie-published"
PENDING_BUCKET = "cantastorie-pending"

PAGE = " ".join(["The water sings shh shh."] * 8)
GOOD_DRAFT: dict[str, Any] = {"title": "La barchetta e la luna", "pages": [PAGE] * 10}
REVISED_DRAFT: dict[str, Any] = {
    "title": "La barchetta e la luna",
    "pages": [PAGE.replace("sings", "hums")] * 10,
}
# 30 words a page keeps every heard path inside the word band, as in
# tests/pipeline/test_generate_branching.py.
_BRANCH_PAGE = " ".join(["dorme."] * 30)
BRANCHING_DRAFT: dict[str, Any] = {
    "title": "La lanterna e la barchetta",
    "shared_pages": [_BRANCH_PAGE] * (PAGE_COUNT - ARM_PAGES),
    "option_labels": ["la lanterna", "la barchetta"],
    "arm_a": [_BRANCH_PAGE] * ARM_PAGES,
    "arm_b": [_BRANCH_PAGE] * ARM_PAGES,
}


def a_story() -> Story:
    return story_from_draft(
        StoryDraft.model_validate(GOOD_DRAFT),
        story_id="la-barchetta-e-la-luna-0000",
        theme="the_sleepy_sea",
        language="it",
    )


def a_branching_story() -> Story:
    return branching_story_from_draft(
        BranchingStoryDraft.model_validate(BRANCHING_DRAFT),
        story_id="la-lanterna-e-la-barchetta-0000",
        theme="the_sleepy_sea",
        language="it",
    )


def settings(root: Path) -> Settings:
    return Settings(
        _env_file=None,
        openrouter_api_key=SecretStr("sk-or-test"),
        content_dir=root / "content",
        staging_dir=root / "staging",
        r2_bucket=PUBLIC_BUCKET,
        r2_pending_bucket=PENDING_BUCKET,
    )


def safety_report(failing: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "verdicts": [
            {
                "rule": rule,
                "passed": rule not in failing,
                "reason": "too much" if rule in failing else "ok",
            }
            for rule in SAFETY_RULES
        ]
    }


def image_report(failing: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "verdicts": [
            {"criterion": c, "passed": c not in failing, "reason": "busy" if c in failing else "ok"}
            for c in IMAGE_SAFETY_CRITERIA
        ]
    }


class OutputModel(FunctionModel):
    """Returns queued structured outputs (the last one repeats) and counts calls.

    ``on_call`` runs before each answer, so a test can look at the run record
    at the moment the provider is reached.
    """

    def __init__(
        self,
        *outputs: dict[str, Any] | Callable[[str], dict[str, Any]],
        on_call: Callable[[], None] | None = None,
    ) -> None:
        self.calls = 0
        queue = list(outputs)

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            if on_call is not None:
                on_call()
            output = queue.pop(0) if len(queue) > 1 else queue[0]
            args = output(str(messages)) if callable(output) else output
            return ModelResponse(
                parts=[ToolCallPart(tool_name=info.output_tools[0].name, args=args)]
            )

        super().__init__(respond)


Handler = Callable[[httpx.Request], httpx.Response]


def _no_sleep(_seconds: float) -> None:
    return None


@dataclass
class CountingTransport:
    """An httpx MockTransport that records every request it sees.

    Wrapped in the real RetryTransport with its backoff sleep switched off, so
    the transport's three sends happen as in production, only instantly.
    """

    handler: Handler
    requests: list[httpx.Request] = field(default_factory=list)
    before: Callable[[httpx.Request], None] | None = None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.before is not None:
            self.before(request)
        return self.handler(request)

    def transport(self) -> RetryTransport:
        return RetryTransport(httpx.MockTransport(self._handle), sleep=_no_sleep)


def png_for(prompt: str) -> bytes:
    return b"png:" + hashlib.sha256(prompt.encode()).digest()


def image_response(png: bytes) -> httpx.Response:
    data_url = "data:image/png;base64," + base64.b64encode(png).decode()
    return httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"role": "assistant", "images": [{"image_url": {"url": data_url}}]}}
            ]
        },
    )


def prompt_of(request: httpx.Request) -> str:
    return str(json.loads(request.content)["messages"][0]["content"][0]["text"])


def image_handler(request: httpx.Request) -> httpx.Response:
    """The same prompt always draws the same picture, so both engines match."""
    return image_response(png_for(prompt_of(request)))


def redrawing_image_handler() -> Handler:
    """Each send of a prompt draws a new picture, as a redraw does for real."""
    sends: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = prompt_of(request)
        sends[prompt] = sends.get(prompt, 0) + 1
        return image_response(png_for(f"{prompt}#{sends[prompt]}"))

    return handler


def narration_handler(request: httpx.Request) -> httpx.Response:
    text = json.loads(request.content)["input"]
    return httpx.Response(
        200, content=f"wav:{text}".encode(), headers={"Content-Type": "audio/wav"}
    )


@dataclass
class Fakes:
    """One set of provider fakes, shared by both engines in a parity test."""

    write: OutputModel = field(default_factory=lambda: OutputModel(GOOD_DRAFT))
    safety: OutputModel = field(default_factory=lambda: OutputModel(safety_report()))
    revise: OutputModel = field(default_factory=lambda: OutputModel(REVISED_DRAFT))
    judge: OutputModel = field(default_factory=lambda: OutputModel(image_report()))
    narration: CountingTransport = field(
        default_factory=lambda: CountingTransport(narration_handler)
    )
    images: CountingTransport = field(default_factory=lambda: CountingTransport(image_handler))

    def narration_client(self) -> NarrationClient:
        client_settings = Settings(_env_file=None, openrouter_api_key=SecretStr("sk-or-test"))
        return NarrationClient(client_settings, transport=self.narration.transport())

    def providers(self) -> Providers:
        return Providers(
            write_model=self.write,
            safety_model=self.safety,
            revise_model=self.revise,
            narration_client=self.narration_client(),
            image_transport=self.images.transport(),
            image_safety_model=self.judge,
        )

    @property
    def text_calls(self) -> int:
        return self.write.calls + self.safety.calls + self.revise.calls
