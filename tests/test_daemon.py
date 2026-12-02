from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ceki_sdk._client import Client
from ceki_sdk.daemon import DaemonHTTPHandler, DaemonServer, _health_ok, is_running


def _make_handler(daemon: DaemonServer) -> DaemonHTTPHandler:
    """Construct an HTTP handler wired to *daemon* without a real socket."""
    handler = DaemonHTTPHandler.__new__(DaemonHTTPHandler)
    server = Mock()
    server.daemon_server = daemon
    handler.server = server
    return handler


def _make_browser(session_id: str, client: Mock) -> Mock:
    browser = Mock()
    browser.session_id = session_id
    browser.chat_topic_id = f"topic-{session_id}"
    browser.schedule_id = 1
    browser.close = AsyncMock()
    browser._client = client
    return browser


@pytest.mark.asyncio
async def test_daemon_reuses_shared_client_per_api_key():
    """Renting two sessions with the same key must use ONE shared Client."""
    daemon = DaemonServer()
    handler = _make_handler(daemon)

    shared = AsyncMock()
    shared._closed = False
    shared.rent = AsyncMock(side_effect=[
        _make_browser("s1", shared),
        _make_browser("s2", shared),
    ])

    with patch("ceki_sdk.daemon.connect", AsyncMock(return_value=shared)) as connect_mock:
        r1 = await handler._handle_rent({"api_key": "key", "schedule": 5})
        r2 = await handler._handle_rent({"api_key": "key", "schedule": 6})

    assert r1["session_id"] == "s1"
    assert r2["session_id"] == "s2"

    # One shared client registered, reused across both rents — connect() once.
    assert list(daemon._clients) == ["key"]
    assert daemon._clients["key"] is shared
    connect_mock.assert_awaited_once()

    # Both sessions registered as plain Browsers on the same client.
    assert set(daemon._sessions) == {"s1", "s2"}
    assert daemon._sessions["s1"]._client is shared
    assert daemon._sessions["s2"]._client is shared

    # The session.ended hook is wired so the daemon learns about relay ends.
    assert shared._on_session_ended.__func__ is DaemonServer._on_session_ended
    assert shared._on_session_ended.__self__ is daemon


@pytest.mark.asyncio
async def test_daemon_rent_failure_does_not_leak_new_client():
    """A failed rent on a fresh client must clean up that client."""
    daemon = DaemonServer()
    handler = _make_handler(daemon)

    shared = AsyncMock()
    shared.rent = AsyncMock(side_effect=RuntimeError("no providers"))

    with patch("ceki_sdk.daemon.connect", AsyncMock(return_value=shared)):
        with pytest.raises(RuntimeError):
            await handler._handle_rent({"api_key": "key", "schedule": 5})

    assert daemon._clients == {}
    assert daemon._sessions == {}
    shared.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_rent_timeout_recreates_poisoned_shared_client():
    """A rent that times out on a half-dead WS must drop the client and retry
    on a fresh connection instead of 504ing forever (ev report: POST /rent 504
    every time once the shared WS stopped routing rent/match)."""
    daemon = DaemonServer()
    handler = _make_handler(daemon)

    poisoned = AsyncMock()
    poisoned._closed = False
    poisoned.rent = AsyncMock(side_effect=TimeoutError("rent timed out"))

    fresh = AsyncMock()
    fresh._closed = False
    fresh.rent = AsyncMock(side_effect=[_make_browser("s1", fresh)])

    connect_mock = AsyncMock(side_effect=[poisoned, fresh])
    with patch("ceki_sdk.daemon.connect", connect_mock):
        r = await handler._handle_rent({"api_key": "key", "schedule": 5})

    assert r["session_id"] == "s1"
    # Poisoned client dropped from cache + disconnected, fresh one registered.
    assert daemon._clients["key"] is fresh
    assert set(daemon._sessions) == {"s1"}
    assert connect_mock.await_count == 2
    poisoned.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_rent_timeout_retry_failure_also_drops_fresh_client():
    """If the retry on the fresh client times out too, that client is dropped
    as well — the daemon is left with no cached client so the NEXT request
    reconnects instead of hitting a half-dead WS again."""
    daemon = DaemonServer()
    handler = _make_handler(daemon)

    poisoned = AsyncMock()
    poisoned._closed = False
    poisoned.rent = AsyncMock(side_effect=TimeoutError("rent timed out"))

    fresh = AsyncMock()
    fresh._closed = False
    fresh.rent = AsyncMock(side_effect=TimeoutError("rent timed out"))

    connect_mock = AsyncMock(side_effect=[poisoned, fresh])
    with patch("ceki_sdk.daemon.connect", connect_mock):
        with pytest.raises(TimeoutError):
            await handler._handle_rent({"api_key": "key", "schedule": 5})

    assert daemon._clients == {}
    assert daemon._sessions == {}
    poisoned.disconnect.assert_awaited_once()
    fresh.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_session_ended_disconnects_only_when_empty():
    """session.ended removes the sid; shared client is closed only after the
    last session is gone."""
    daemon = DaemonServer()
    client_a = AsyncMock()
    client_b = AsyncMock()
    daemon._clients["key-a"] = client_a
    daemon._clients["key-b"] = client_b
    b1 = _make_browser("s1", client_a)
    b2 = _make_browser("s2", client_a)
    daemon._sessions = {"s1": b1, "s2": b2}

    # First session ends → still one live session → no disconnect.
    await daemon._on_session_ended("s1")
    assert daemon._sessions == {"s2": b2}
    assert daemon._clients == {"key-a": client_a, "key-b": client_b}
    client_a.disconnect.assert_not_awaited()
    client_b.disconnect.assert_not_awaited()

    # Last session ends → all shared clients torn down (as a scheduled task).
    await daemon._on_session_ended("s2")
    assert daemon._sessions == {}
    assert daemon._clients == {}
    assert client_a._closed is True
    assert client_b._closed is True
    await asyncio.sleep(0.05)  # let the scheduled disconnect tasks run
    client_a.disconnect.assert_awaited_once()
    client_b.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_stop_disconnects_only_when_last_session():
    """/stop pops the sid and disconnects the shared client only on the last."""
    daemon = DaemonServer()
    handler = _make_handler(daemon)
    shared = AsyncMock()
    daemon._clients["key"] = shared
    b1 = _make_browser("s1", shared)
    b2 = _make_browser("s2", shared)
    daemon._sessions = {"s1": b1, "s2": b2}

    await handler._handle_stop({"session_id": "s1"})
    assert daemon._sessions == {"s2": b2}
    b1.close.assert_awaited_once()
    shared.disconnect.assert_not_awaited()

    await handler._handle_stop({"session_id": "s2"})
    assert daemon._sessions == {}
    b2.close.assert_awaited_once()
    shared.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_shutdown_closes_sessions_and_disconnects_clients():
    """Shutdown closes every browser and disconnects every shared client."""
    daemon = DaemonServer()
    shared = AsyncMock()
    daemon._clients["key"] = shared
    b1 = _make_browser("s1", shared)
    daemon._sessions = {"s1": b1}
    daemon._httpd = None
    daemon._loop = Mock()

    await daemon._shutdown()

    b1.close.assert_awaited_once()
    shared.disconnect.assert_awaited_once()
    assert daemon._sessions == {}
    assert daemon._clients == {}


@pytest.mark.asyncio
async def test_client_dispatch_invokes_session_ended_hook():
    """The shared client fires _on_session_ended when the relay ends a session."""
    client = Client(
        api_key="k",
        relay_url="wss://relay/ws/agent",
        api_url="https://api",
        chat_url="https://chat",
        reconnect=False,
    )
    client._ws = AsyncMock()
    client._ws.send = AsyncMock()

    ended: list[str] = []

    async def hook(session_id: str) -> None:
        ended.append(session_id)

    client._on_session_ended = hook
    await client._dispatch({"type": "session.ended", "session_id": "s9", "reason": "completed"})
    assert ended == ["s9"]


@pytest.mark.asyncio
async def test_client_dispatch_session_end_alias_invokes_hook():
    """session_end (alias) also reaches the daemon hook."""
    client = Client(
        api_key="k",
        relay_url="wss://relay/ws/agent",
        api_url="https://api",
        chat_url="https://chat",
        reconnect=False,
    )
    client._ws = AsyncMock()
    client._ws.send = AsyncMock()

    ended: list[str] = []

    async def hook(session_id: str) -> None:
        ended.append(session_id)

    client._on_session_ended = hook
    await client._dispatch({"type": "session_end", "session_id": "s10"})
    assert ended == ["s10"]


@pytest.mark.asyncio
async def test_client_dispatch_relay_session_ended_event_id_invokes_hook():
    """The relay's real ``session_ended`` (underscore, id in ``event_id``) must
    reach the daemon hook — otherwise relay-initiated ends (provider death,
    admin stop, backend reaper) leak the session and its shared WS."""
    client = Client(
        api_key="k",
        relay_url="wss://relay/ws/agent",
        api_url="https://api",
        chat_url="https://chat",
        reconnect=False,
    )
    client._ws = AsyncMock()
    client._ws.send = AsyncMock()

    browser = Mock()
    browser.session_id = "s11"
    browser._on_session_ended = AsyncMock()
    client._active_browsers["s11"] = browser

    ended: list[str] = []

    async def hook(session_id: str) -> None:
        ended.append(session_id)

    client._on_session_ended = hook
    await client._dispatch({
        "type": "session_ended",
        "event_id": "s11",
        "reason": "provider_disconnected",
    })
    assert ended == ["s11"]
    browser._on_session_ended.assert_awaited_once()


@pytest.mark.asyncio
async def test_client_dispatch_error_1011_with_event_id_cleans_session():
    """error -1011 (provider death, grace expiry) is a session end: it must
    clean the browser AND notify the daemon hook, not just log an unhandled
    relay error (which previously left the session/WS alive forever)."""
    client = Client(
        api_key="k",
        relay_url="wss://relay/ws/agent",
        api_url="https://api",
        chat_url="https://chat",
        reconnect=False,
    )
    client._ws = AsyncMock()
    client._ws.send = AsyncMock()

    browser = Mock()
    browser.session_id = "s12"
    browser._on_error = AsyncMock()
    browser._on_session_ended = AsyncMock()
    client._active_browsers["s12"] = browser

    ended: list[str] = []

    async def hook(session_id: str) -> None:
        ended.append(session_id)

    client._on_session_ended = hook
    await client._dispatch({
        "type": "error",
        "code": -1011,
        "event_id": "s12",
        "reason": "provider_disconnected",
    })
    assert ended == ["s12"]
    # -1011 is routed through _on_error (preserves the precise terminal
    # reason like heartbeat_timeout) and then the daemon cleanup hook runs.
    browser._on_error.assert_awaited_once()
    browser._on_session_ended.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_client_keeps_exactly_one_ws(mock_relay):
    """After N rents+closes on a shared client the relay sees EXACTLY 1 WS (not N),
    and it drops to 0 once the last session ends.  End-to-end over a real local
    WebSocket: rent() multiplexes over one connection, session.ended feeds the
    daemon hook, and the daemon disconnects the shared client when idle."""
    from ceki_sdk import ConnectOptions, connect

    url = f"ws://127.0.0.1:{mock_relay.port}/ws/agent"
    daemon = DaemonServer()

    with patch.dict(
        "os.environ",
        {"CEKI_FORCE_WS": "1", "CEKI_HUMAN_DISABLE": "1"},
    ):
        client = await connect("test-key", ConnectOptions(relay_url=url))
        client._on_session_ended = daemon._on_session_ended

        async def ack_rent(session_id: str) -> None:
            await asyncio.sleep(0.05)
            ev_id = f"ev-{session_id}"
            await mock_relay.send_to_all(
                {"type": "rent_pending", "event_id": ev_id, "schedule_id": 1}
            )
            await asyncio.sleep(0.02)
            await mock_relay.send_to_all({
                "type": "match",
                "event_id": ev_id,
                "session_id": session_id,
                "schedule_id": 1,
                "chat_topic_id": None,
                "browser_info": {},
            })

        t1 = asyncio.create_task(ack_rent("sess-A"))
        b1 = await client.rent(1)
        await t1
        t2 = asyncio.create_task(ack_rent("sess-B"))
        b2 = await client.rent(2)
        await t2

        # Both sessions multiplex over the SAME shared WebSocket.
        assert len(mock_relay.connections) == 1

        # Mirror what _handle_rent does: register the shared client + sessions.
        daemon._clients = {"test-key": client}
        daemon._sessions = {"sess-A": b1, "sess-B": b2}

        # First session ends → still one live session → WS stays up.
        await mock_relay.send_to_all(
            {"type": "session.ended", "session_id": "sess-A", "reason": "completed"}
        )
        await asyncio.sleep(0.15)
        assert len(mock_relay.connections) == 1
        assert daemon._sessions == {"sess-B": b2}

        # Last session ends via the relay's REAL format (``session_ended`` +
        # ``event_id``, as sent by finishSession on provider death / admin stop)
        # → shared client disconnects → no orphan WS.
        await mock_relay.send_to_all(
            {"type": "session_ended", "event_id": "sess-B", "reason": "completed"}
        )
        for _ in range(50):
            if len(mock_relay.connections) == 0:
                break
            await asyncio.sleep(0.05)
        assert len(mock_relay.connections) == 0
        assert daemon._sessions == {}


@pytest.mark.asyncio
async def test_provider_death_cleans_session_and_ws(mock_relay):
    """QA repro: on provider death the relay sends ``session.provider_disconnected``,
    then after grace ``error -1011`` + ``session_ended`` (id in ``event_id``).
    The daemon must drop the dead session and close the shared WS — previously
    ``session_ended`` was silently ignored, leaving a live WS and a zombie entry."""
    from ceki_sdk import ConnectOptions, connect

    url = f"ws://127.0.0.1:{mock_relay.port}/ws/agent"
    daemon = DaemonServer()

    with patch.dict(
        "os.environ",
        {"CEKI_FORCE_WS": "1", "CEKI_HUMAN_DISABLE": "1"},
    ):
        client = await connect("test-key", ConnectOptions(relay_url=url))
        client._on_session_ended = daemon._on_session_ended

        async def ack_rent(session_id: str) -> None:
            await asyncio.sleep(0.05)
            ev_id = f"ev-{session_id}"
            await mock_relay.send_to_all(
                {"type": "rent_pending", "event_id": ev_id, "schedule_id": 1}
            )
            await asyncio.sleep(0.02)
            await mock_relay.send_to_all({
                "type": "match",
                "event_id": ev_id,
                "session_id": session_id,
                "schedule_id": 1,
                "chat_topic_id": None,
                "browser_info": {},
            })

        t = asyncio.create_task(ack_rent("sess-C"))
        browser = await client.rent(1)
        await t

        assert len(mock_relay.connections) == 1
        daemon._clients = {"test-key": client}
        daemon._sessions = {"sess-C": browser}

        # 1) Provider goes down → grace starts. Session stays tracked (provider
        #    may rejoin), the WS stays up.
        await mock_relay.send_to_all({
            "type": "session.provider_disconnected",
            "session_id": "sess-C",
            "retry_within_ms": 60000,
        })
        await asyncio.sleep(0.1)
        assert daemon._sessions == {"sess-C": browser}
        assert len(mock_relay.connections) == 1

        # 2) Grace expires → relay reports the end (exact finishSession payloads).
        await mock_relay.send_to_all({
            "type": "error",
            "code": -1011,
            "event_id": "sess-C",
            "reason": "provider_disconnected",
        })
        await mock_relay.send_to_all({
            "type": "session_ended",
            "event_id": "sess-C",
            "reason": "provider_disconnected",
        })

        # Session dropped + shared client disconnected → no orphan WS.
        for _ in range(50):
            if not daemon._sessions and len(mock_relay.connections) == 0:
                break
            await asyncio.sleep(0.05)
        assert daemon._sessions == {}
        assert len(mock_relay.connections) == 0


# ── Singleton + health-first discovery ──────────────────────────────────────
#
# These cover the incident where a daemon orphaned after a host restart kept
# the port but lost /tmp/ceki-daemon.pid.  Previously every CLI decided "no
# daemon" from the missing PID file and fell to one-shot (new p2p per command
# → 30-90s latency + "ok but not applied").  Now the port is the source of
# truth and the CLI routes to any live daemon — Python or JS.


def test_singleton_lock_only_one_owner(tmp_path, monkeypatch):
    """Two DaemonServer instances cannot both own the singleton lock."""
    from ceki_sdk import daemon as dmod

    monkeypatch.setattr(dmod, "LOCK_FILE", tmp_path / "ceki-daemon.lock")
    s1 = DaemonServer(port=18991)
    s2 = DaemonServer(port=18991)

    fd1 = s1._acquire_singleton()
    try:
        assert fd1 is not None, "first daemon should win the lock"
        fd2 = s2._acquire_singleton()
        assert fd2 is None, "second daemon must NOT win the lock (singleton)"
    finally:
        s1._release_singleton()


def test_is_running_health_first_ignores_missing_pid_file(tmp_path, monkeypatch):
    """A live daemon on the port is 'running' even with NO pid file.

    This is the exact orphan scenario: healthy daemon, /tmp/ceki-daemon.pid
    gone.  is_running() must return True (health-first) so the CLI routes to
    the daemon instead of falling to one-shot.
    """
    from ceki_sdk import daemon as dmod

    # Patch the port to a real HTTP server we stand up that answers /health.
    import http.server
    import threading as _threading

    port = 18992

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):  # silence
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _H)
    t = _threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Force the pid file to be absent — the crux of the bug.
        monkeypatch.setattr(dmod, "PID_FILE", tmp_path / "missing.pid")
        monkeypatch.setenv("CEKI_DAEMON_PORT", str(port))
        assert not dmod.PID_FILE.exists()
        assert is_running() is True, "must detect live daemon w/o pid file"
        assert _health_ok(port) is True
    finally:
        srv.shutdown()


def test_is_running_false_when_no_daemon(tmp_path, monkeypatch):
    """When nothing answers /health, is_running() is False and clears stale pid."""
    from ceki_sdk import daemon as dmod

    stale = tmp_path / "ceki-daemon.pid"
    stale.write_text("999999")  # bogus pid, no daemon behind it
    monkeypatch.setattr(dmod, "PID_FILE", stale)
    monkeypatch.setenv("CEKI_DAEMON_PORT", "18993")  # nothing listens here

    assert is_running() is False
    assert not stale.exists(), "stale pid file should be cleaned up"


def test_cli_daemon_request_routes_to_live_daemon_without_pid_file(tmp_path, monkeypatch):
    """_daemon_request must reach a live daemon even when the pid file is gone.

    Regression for the incident: CLI used PID_FILE.exists() as its fast-path,
    so an orphaned (healthy, pid-file-less) daemon was treated as "not running"
    and every command fell to one-shot.  Now the request is health-first.
    """
    import asyncio

    from ceki_sdk import cli as cli_mod
    from ceki_sdk._exceptions import CekiError

    import http.server
    import threading as _threading

    port = 18994
    hit = {"count": 0}

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self):
            hit["count"] += 1
            # Return an explicit error for an unknown endpoint — proves the
            # request ROUTED to the daemon rather than being refused.
            body = b'{"ok":false,"error":"not found"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # silence
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _H)
    t = _threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(cli_mod, "PID_FILE", tmp_path / "missing.pid")
        monkeypatch.setenv("CEKI_DAEMON_PORT", str(port))

        async def run():
            # Health passes (daemon up), so we POST.  The unknown endpoint
            # yields a structured "not found" error → proves routing to the
            # daemon, NOT the one-shot (False, None) fallback.
            try:
                await cli_mod._daemon_request("/definitely-not-an-endpoint", {})
                raise AssertionError("expected CekiError from daemon routing")
            except CekiError as e:
                assert "not found" in str(e)

        asyncio.run(run())
        assert hit["count"] == 1, "request must have reached the live daemon"
    finally:
        srv.shutdown()
