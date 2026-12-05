"""TLS follows the address: Temporal Cloud always, a local dev server never (task 3.4)."""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import SecretStr

from src.workshop.temporal import client as client_module
from tests.workshop.temporal.fakes import settings

if TYPE_CHECKING:
    from pathlib import Path


def _tls_for(address: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
    seen: dict[str, Any] = {}

    async def connect(target: str, **options: Any) -> None:
        seen.update(options, target=target)

    monkeypatch.setattr(client_module.Client, "connect", connect)
    configured = settings(tmp_path).model_copy(
        update={
            "temporal_address": address,
            "temporal_namespace": "default",
            "temporal_api_key": SecretStr("key"),
            "temporal_payload_key": SecretStr(base64.b64encode(b"k" * 32).decode()),
        }
    )
    asyncio.run(client_module.connect(configured, **kwargs))
    return seen["tls"]


@pytest.mark.parametrize("address", ["localhost:7233", "127.0.0.1:7233"])
def test_a_local_dev_server_is_reached_without_tls(
    address: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _tls_for(address, tmp_path, monkeypatch) is False


def test_temporal_cloud_keeps_the_sdk_default_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = "cantastorie.abc12.tmprl.cloud:7233"
    assert _tls_for(address, tmp_path, monkeypatch) is None


def test_an_explicit_tls_choice_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _tls_for("localhost:7233", tmp_path, monkeypatch, tls=True) is True
