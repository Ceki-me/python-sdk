"""CLI side of the daemon IPC and the no-second-socket rule.

- REST-only commands (search / sessions / my-browsers) must not open a relay
  WebSocket: a second WS under the same agent token takes over relay delivery
  and silences every rental the daemon holds.
- A session-scoped daemon request that answers `session not found` is healed
  once via `/adopt` on the daemon's own socket, then retried.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import threading

import pytest

from ceki_sdk import cli as cli_mod
from ceki_sdk._exceptions import CekiError, SessionNotFound


class _StandIn:
    """Tiny HTTP daemon stand-in recording calls."""

    def __init__(self, handler):
        self.calls: list[tuple[str, dict]] = []
        self._handler = handler

        outer = self

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self._reply(*outer._handler("GET", self.path, {}))

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw or b"{}")
                outer.calls.append((self.path, body))
                self._reply(*outer._handler("POST", self.path, body))

            def _reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.srv.shutdown()


SESSION_MISS = (404, {"ok": False, "error": "session not found: X", "code": "session_not_found"})


@pytest.mark.asyncio
async def test_daemon_request_adopts_unknown_session_then_retries(monkeypatch):
    state = {"known": False}

    def handler(method, path, body):
        if method == "GET" and path == "/health":
            return 200, {"ok": True}
        if path == "/adopt":
            state["known"] = True
            return 200, {"ok": True, "result": {"session_id": body["session_id"], "adopted": True}}
        if path == "/stop":
            return (200, {"ok": True, "result": None}) if state["known"] else SESSION_MISS
        return 404, {"ok": False, "error": "not found"}

    d = _StandIn(handler)
    try:
        monkeypatch.setenv("CEKI_DAEMON_PORT", str(d.port))
        monkeypatch.setenv("CEKI_AGENT_TOKEN", "ag_test")
        ok, result = await cli_mod._daemon_request("/stop", {"session_id": "s1"})
        assert ok is True and result is None
        paths = [p for p, _ in d.calls]
        assert paths == ["/stop", "/adopt", "/stop"]
        adopt_body = [b for p, b in d.calls if p == "/adopt"][0]
        assert adopt_body == {"session_id": "s1", "api_key": "ag_test"}
    finally:
        d.close()


@pytest.mark.asyncio
async def test_daemon_request_raises_session_not_found_when_relay_reaped_it(monkeypatch):
    def handler(method, path, body):
        if method == "GET" and path == "/health":
            return 200, {"ok": True}
        return SESSION_MISS

    d = _StandIn(handler)
    try:
        monkeypatch.setenv("CEKI_DAEMON_PORT", str(d.port))
        monkeypatch.setenv("CEKI_AGENT_TOKEN", "ag_test")
        with pytest.raises(SessionNotFound):
            await cli_mod._daemon_request("/stop", {"session_id": "s-gone"})
        paths = [p for p, _ in d.calls]
        assert paths == ["/stop", "/adopt"]
    finally:
        d.close()


@pytest.mark.asyncio
async def test_daemon_request_degrades_for_an_older_daemon(monkeypatch):
    def handler(method, path, body):
        if method == "GET" and path == "/health":
            return 200, {"ok": True}
        if path == "/adopt":
            return 404, {"ok": False, "error": "not found"}  # no code → old build
        return SESSION_MISS

    d = _StandIn(handler)
    try:
        monkeypatch.setenv("CEKI_DAEMON_PORT", str(d.port))
        monkeypatch.setenv("CEKI_AGENT_TOKEN", "ag_test")
        with pytest.raises(CekiError) as exc:
            await cli_mod._daemon_request("/stop", {"session_id": "s1"})
        assert not isinstance(exc.value, SessionNotFound)
        assert "cannot re-attach" in str(exc.value)
    finally:
        d.close()


@pytest.mark.asyncio
async def test_rest_commands_do_not_open_a_relay_socket(monkeypatch):
    calls: list[tuple] = []

    async def fake_connect(*a, **kw):
        calls.append(("connect", a, kw))
        raise AssertionError("REST-only command must not call connect()")

    class FakeClient:
        def __init__(self, *a, **kw):
            self._ws = None

        async def search(self, *a, **kw):
            return []

        async def list_sessions(self, *a, **kw):
            return []

        async def my_browsers(self):
            class R:
                browsers: list = []
                subscriptions: list = []

            return R()

    monkeypatch.setattr(cli_mod, "connect", fake_connect)
    monkeypatch.setattr(cli_mod, "_vault_http_client", lambda: FakeClient())
    monkeypatch.setenv("CEKI_API_KEY", "k")

    args = cli_mod.build_parser().parse_args(["search"])
    await cli_mod._cmd_search(args)
    args = cli_mod.build_parser().parse_args(["sessions"])
    await cli_mod._cmd_sessions(args)
    args = cli_mod.build_parser().parse_args(["my-browsers"])
    await cli_mod._cmd_my_browsers(args)

    assert calls == []
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cli_screenshot_sends_format_to_daemon(monkeypatch, tmp_path):
    seen: list[tuple[str, dict]] = []

    async def fake_daemon_request(path, params=None, timeout=120.0):
        seen.append((path, params or {}))
        return True, {"data": "QUJD"}  # base64 "ABC"

    monkeypatch.setattr(cli_mod, "_daemon_request", fake_daemon_request)
    out_path = tmp_path / "shot.jpg"
    args = cli_mod.build_parser().parse_args(
        ["screenshot", "sess-1", "-o", str(out_path), "--format", "jpeg"],
    )
    await cli_mod._cmd_screenshot(args)

    assert seen == [("/screenshot", {"session_id": "sess-1", "full": False, "format": "jpeg"})]
    assert out_path.read_bytes() == b"ABC"


def test_cli_screenshot_one_shot_uses_jpeg_cdp_format(monkeypatch, tmp_path):
    import asyncio as _asyncio

    calls: list[dict] = []

    class _Browser:
        async def screenshot(self, **kw):
            calls.append(kw)
            return b"\xff\xd8\xff\xe0JFIF"

    class _Client:
        _ws = None

    async def fake_resume(api_key, sid):
        return _Client(), _Browser()

    monkeypatch.setattr(cli_mod, "_resume_browser", fake_resume)
    monkeypatch.setenv("CEKI_API_KEY", "k")
    # No live daemon on this port: the command must take the one-shot path.
    monkeypatch.setenv("CEKI_DAEMON_PORT", "1")
    out_path = tmp_path / "shot.jpg"
    args = cli_mod.build_parser().parse_args(
        ["screenshot", "sess-1", "-o", str(out_path), "--format", "jpeg"],
    )
    _asyncio.run(cli_mod._cmd_screenshot(args))

    assert calls == [{"format": "png", "full_page": False, "cdp_format": "jpeg"}]
    assert out_path.read_bytes().startswith(b"\xff\xd8")
