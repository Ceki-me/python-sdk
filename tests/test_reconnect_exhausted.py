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


class _FakeTransport:
    """Stand-in for WebRTCTransport with a controllable DC outcome."""

    def __init__(self, opens: bool):
        self.opens = opens
        self.closed = False

    async def close(self):
        self.closed = True

    async def wait_dc_open(self):
        if self.opens:
            return
        raise asyncio.TimeoutError

    async def create_offer(self):
        return "v=0 offer"

    def extract_fingerprint(self):
        return "fp"

    @property
    def cmd_dc_open(self):
        return self.opens


@pytest.fixture
def fake_transport(monkeypatch):
    """Replace WebRTCTransport construction so retries are observable."""
    made: list[_FakeTransport] = []

    def _factory(opens: bool):
        def _make(*_a, **_kw):
            t = _FakeTransport(opens)
            made.append(t)
            return t
        return _make

    def _install(opens: bool):
        import ceki_sdk._client as mod
        monkeypatch.setattr(mod, "WebRTCTransport", _factory(opens))

    return made, _install


@pytest.mark.asyncio
async def test_reconnect_retries_until_a_dc_is_really_open(monkeypatch, fake_transport) -> None:
    """A single rebuild attempt is not enough — this is the regression.

    The previous test only asserted the fallback flag was cleared and a task
    started; the broken live run showed a rebuild that timed out at 35s and was
    never retried, leaving the rental on WS for good.
    """
    monkeypatch.delenv("CEKI_FORCE_WS", raising=False)
    monkeypatch.setattr("ceki_sdk._client.P2P_RETRY_COOLDOWN", 0.01)
    made, install = fake_transport

    client = Client(
        api_key="testkey",
        relay_url="ws://127.0.0.1:1",
        api_url="https://api.test/api",
        chat_url="https://chat.test",
        reconnect=False,
    )
    # First attempts fail (cold provider), a later one succeeds.
    attempts = {"n": 0}

    import ceki_sdk._client as mod

    def _flaky(*_a, **_kw):
        attempts["n"] += 1
        t = _FakeTransport(opens=attempts["n"] >= 3)
        made.append(t)
        return t

    monkeypatch.setattr(mod, "WebRTCTransport", _flaky)
    monkeypatch.setattr(mod, "P2P_MAX_RETRIES_PER_SESSION", 5)

    browser = Browser(client=client, match=_make_match("sess-p2p"))
    browser._p2p_fallback = True
    client._active_browsers["sess-p2p"] = browser
    client._ws = object()  # bypass the "not connected" guard on _ws_send
    client._ws_send = lambda *a, **kw: asyncio.sleep(0)

    await client._retry_p2p("sess-p2p", "reconnect")
    for _ in range(20):
        if "sess-p2p" in client._p2p_sessions:
            break
        await asyncio.sleep(0.05)

    # The point of the fix: a channel is really open, not merely attempted.
    assert "sess-p2p" in client._p2p_sessions, "retries never produced an open DC"
    assert attempts["n"] >= 3
    assert browser._p2p_fallback is False


@pytest.mark.asyncio
async def test_retries_stop_at_the_budget(monkeypatch, fake_transport) -> None:
    monkeypatch.delenv("CEKI_FORCE_WS", raising=False)
    monkeypatch.setattr("ceki_sdk._client.P2P_RETRY_COOLDOWN", 0.01)
    monkeypatch.setattr("ceki_sdk._client.P2P_MAX_RETRIES_PER_SESSION", 3)
    made, install = fake_transport
    install(opens=False)  # this provider can never do P2P

    client = Client(
        api_key="testkey",
        relay_url="ws://127.0.0.1:1",
        api_url="https://api.test/api",
        chat_url="https://chat.test",
        reconnect=False,
    )
    browser = Browser(client=client, match=_make_match("sess-nope"))
    client._active_browsers["sess-nope"] = browser
    client._ws = object()
    client._ws_send = lambda *a, **kw: asyncio.sleep(0)

    await client._retry_p2p("sess-nope", "test")
    await asyncio.sleep(0.5)

    assert "sess-nope" in client._p2p_gave_up
    assert "sess-nope" not in client._p2p_sessions
    # Bounded: the provider is not hammered forever.
    assert len(made) <= 3
