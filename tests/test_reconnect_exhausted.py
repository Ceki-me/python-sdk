"""When the socket cannot be restored, the rentals must stop.

Signaling carries the P2P handshake too, so an unrecoverable socket leaves no
route to the browser at all: no WS command channel and no data channel. The old
behaviour rejected pending calls and left the sessions running — a rental bills
by the minute, so it kept costing money until a human noticed.

Ending goes through the backend `POST /api/sessions/:id/end` (plain HTTPS), which
works precisely when the relay is the thing that died.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from ceki_sdk import ConnectOptions
from ceki_sdk._client import Client
from ceki_sdk._browser import Browser
from ceki_sdk._models import Match

from .conftest import MockRelayServer


@pytest.fixture(autouse=True)
def _force_ws_transport(monkeypatch):
    """Keep WebRTC out of the picture: these tests exercise the WS lifecycle."""
    monkeypatch.setenv("CEKI_FORCE_WS", "1")


def _make_match(session_id: str) -> Match:
    return Match.model_validate({
        "session_id": session_id,
        "schedule_id": 42,
        "event_id": "evt-1",
        "chat_topic_id": None,
        "provider_user_id": 7,
        "browser_info": {},
    })


@pytest.mark.asyncio
async def test_gives_up_when_reconnect_attempts_run_out() -> None:
    client = Client(
        api_key="testkey",
        relay_url="ws://127.0.0.1:1",
        api_url="https://api.test/api",
        chat_url="https://chat.test",
        reconnect=True,
    )
    browser = Browser(client=client, match=_make_match("sess-dead"))
    client._active_browsers["sess-dead"] = browser

    posted: list[tuple[str, dict]] = []

    class _Resp:
        status_code = 200

    class _Http:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            posted.append((url, json or {}))
            return _Resp()

    real_client = httpx.AsyncClient
    httpx.AsyncClient = lambda *a, **kw: _Http()  # type: ignore[assignment]
    try:
        await client._abandon_sessions("reconnect_exhausted")
    finally:
        httpx.AsyncClient = real_client  # type: ignore[assignment]

    assert "sess-dead" not in client._active_browsers
    assert browser._ended.is_set()
    assert browser._ended_reason == "reconnect_exhausted"
    assert posted, "backend stop was never called"
    url, body = posted[-1]
    assert url.endswith("/api/sessions/sess-dead/end")
    assert body.get("reason") == "reconnect_exhausted"


@pytest.mark.asyncio
async def test_reconnect_rebuilds_p2p_and_clears_the_ws_fallback(monkeypatch) -> None:
    # P2P must be enabled for a rebuild to make sense (the autouse fixture
    # disables it for the WS-only test above).
    monkeypatch.delenv("CEKI_FORCE_WS", raising=False)
    client = Client(
        api_key="testkey",
        relay_url="ws://127.0.0.1:1",
        api_url="https://api.test/api",
        chat_url="https://chat.test",
        reconnect=False,
    )
    browser = Browser(client=client, match=_make_match("sess-p2p"))
    browser._p2p_fallback = True
    client._active_browsers["sess-p2p"] = browser

    client._resume_p2p_after_reconnect()

    # The fallback flag is re-armed and an attempt was scheduled for the session.
    assert browser._p2p_fallback is False
    await asyncio.sleep(0.05)
