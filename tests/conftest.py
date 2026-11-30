"""Offline by default: every test runs with outbound HTTP and websocket connects blocked.

Patches the class-specific transport methods, so `httpx.MockTransport` (a different
class) still serves recorded responses. Websocket connects are blocked at both the
modern path (`websockets.asyncio.client.connect`) and the top-level alias.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import websockets
import websockets.asyncio.client

import pumpgrok.engine.monitor
from harness import NetworkBlocked
from pumpgrok.risk.session_kills import session_kill_path

_MESSAGE = "outbound network is blocked in tests; use httpx.MockTransport"


def _blocked_sync(*_args: Any, **_kwargs: Any) -> Any:
    raise NetworkBlocked(_MESSAGE)


async def _blocked_async(*_args: Any, **_kwargs: Any) -> Any:
    raise NetworkBlocked(_MESSAGE)


@pytest.fixture(autouse=True)
def _session_kill_registry_present() -> None:
    """The desk registry is required. Tests do not create or edit an operator file."""
    path = session_kill_path()
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_async)
    monkeypatch.setattr(websockets.asyncio.client, "connect", _blocked_sync)
    monkeypatch.setattr(websockets, "connect", _blocked_sync)
    monkeypatch.setattr(pumpgrok.engine.monitor, "connect", _blocked_sync)
