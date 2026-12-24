"""ceki-daemon — persistent renter-process for browser.ceki.me.

Maintains persistent WebSocket sessions to the relay, exposing them via a
local HTTP/JSON IPC server. CLI commands route through the daemon when it is
running, avoiding the one-shot disconnect → ``no_session`` cycle.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import ConnectOptions, _holders, connect
from ._browser import _unwrap_screenshot_data
from ._client import Client
from ._config import default_api_url
from ._exceptions import CaptchaTimeoutError, ConnectionLost, SessionNotFound

#: Version of the SDK this process loaded. Read from the package metadata (not
#: a literal) so it always matches what ``ceki --version`` reports; the whole
#: point of publishing it on /health is comparing the daemon's *loaded* build
#: against the one on disk after an upgrade.
try:  # pragma: no cover - trivial env-dependent
    from importlib.metadata import version as _pkg_version

    SDK_VERSION = _pkg_version("ceki-sdk")
except Exception:  # pragma: no cover - source tree without metadata
    try:
        from . import __version__ as SDK_VERSION  # type: ignore[assignment]
    except Exception:
        SDK_VERSION = "unknown"

log = logging.getLogger(__name__)

DAEMON_HOST = "127.0.0.1"
PID_FILE = Path("/tmp/ceki-daemon.pid")
LOCK_FILE = Path("/tmp/ceki-daemon.lock")


def pid_file_for(port: int) -> Path:
    """Per-port PID file (the legacy single path is kept as a compat pointer).

    Like the JS daemon: a second daemon started under ``CEKI_DAEMON_PORT``
    would overwrite the one fixed file and ``daemon stop`` would signal the
    wrong process.
    """
    return Path(f"/tmp/ceki-daemon-{port}.pid")


def lock_file_for(port: int) -> Path:
    return Path(f"/tmp/ceki-daemon-{port}.lock")


_LEGACY_PID_FILE = Path("/tmp/ceki-daemon.pid")
_LEGACY_LOCK_FILE = Path("/tmp/ceki-daemon.lock")


def _effective_pid_file(port: int | None = None) -> Path:
    """The PID file this daemon/CLI should use.

    A monkeypatched module ``PID_FILE`` (tests, or an operator override) wins;
    otherwise the per-port path keeps two daemons from overwriting each other.
    """
    if PID_FILE != _LEGACY_PID_FILE:
        return PID_FILE
    return pid_file_for(port if port is not None else daemon_port())


def _effective_lock_file(port: int | None = None) -> Path:
    if LOCK_FILE != _LEGACY_LOCK_FILE:
        return LOCK_FILE
    return lock_file_for(port if port is not None else daemon_port())

# Ports probed (in order) when the daemon auto-picks a free port.  The first
# (18777) is the canonical singleton port shared across Python *and* JS SDKs —
# if something already answers /health there, no second daemon is started at
# all (health-first discovery).  The rest are fallbacks for the rare case where
# 18777 is taken by a non-ceki process that happens to respond like us.
_FALLBACK_PORTS = (18777, 18778, 18779, 18780)


def daemon_port() -> int:
    return int(os.environ.get("CEKI_DAEMON_PORT", "18777"))


def _health(port: int, timeout: float = 2.0) -> dict | None:
    """The daemon's ``/health`` body, or ``None`` when nothing answers.

    ``version`` and ``sessions`` are present on daemons from v2.41.0 on; older
    builds answer ``{ok, pid}`` only, which callers must treat as "unknown
    build, cannot prove it is idle".
    """
    try:
        import urllib.request as _ureq

        req = _ureq.Request(f"http://{DAEMON_HOST}:{port}/health")
        with _ureq.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def same_contour(health: dict | None) -> bool:
    """Whether a daemon answers for the same contour (same API base URL).

    Prod and dev run their daemons on the same host. A daemon rents through
    the URL it was started with, not the caller's — routing a dev CLI at a
    prod daemon silently sends the rent to prod. Returns True for daemons
    that do not report ``api_url`` (pre-field builds): cannot prove a
    mismatch.
    """
    got = (health or {}).get("api_url")
    if not got:
        return True
    want = (_connect_options().api_url or default_api_url()).rstrip("/")
    have = str(got).strip().rstrip("/")
    if have == want:
        return True
    global _contour_warned
    if not _contour_warned:
        _contour_warned = True
        print(
            f"daemon on this port serves {have} (contour mismatch: this CLI is "
            f"configured for {want}) — ignoring it",
            file=sys.stderr,
        )
    return False


_contour_warned = False


def _health_ok(port: int, timeout: float = 2.0) -> bool:
    """True when a live daemon answers /health on *port* for this contour.

    This is the *source of truth* for "is the daemon running" — NOT the PID
    file, which is lossy across host/docker restarts (the daemon orphans with
    PPID 1 and keeps the port, while the PID file disappears).  A healthy
    daemon on the port means every CLI — Python or JS — just talks to it.

    A daemon of another contour (different ``api_url`` in /health) is treated
    as not-ours — see :func:`same_contour`.
    """
    data = _health(port, timeout=timeout)
    return data is not None and data.get("ok") is True and same_contour(data)


def _rest_client(api_key: str) -> Client:
    """An unconnected :class:`Client` usable for REST-only calls.

    ``list_sessions`` / ``end_session`` are plain httpx; they need the API URL
    and the key, not a WebSocket. Startup reconciliation uses this so it can
    ask the backend what is active *before* deciding to open a socket — a
    second WS under the same agent token takes over relay delivery and kills
    the CDP of the current holder, so it must not be opened speculatively.
    """
    return Client(
        api_key=api_key,
        relay_url="",
        api_url=_connect_options().api_url or default_api_url(),
        chat_url="",
        reconnect=False,
    )


def _connect_options() -> ConnectOptions:
    opts = ConnectOptions(reconnect=True)
    if os.environ.get("CEKI_API_URL"):
        opts.api_url = os.environ["CEKI_API_URL"]
    if os.environ.get("CEKI_RELAY_URL"):
        opts.relay_url = os.environ["CEKI_RELAY_URL"]
    if os.environ.get("CEKI_CHAT_URL"):
        opts.chat_url = os.environ["CEKI_CHAT_URL"]
    ba_user = os.environ.get("CEKI_BASIC_AUTH_USER")
    ba_pass = os.environ.get("CEKI_BASIC_AUTH_PASS")
    if ba_user and ba_pass:
        opts.basic_auth = (ba_user, ba_pass)
    return opts


def is_running() -> bool:
    """Check if the singleton daemon is running (health-first).

    Health on the canonical port is authoritative; the PID file is only a
    hint for the *active* owner and is ignored when it goes stale.  A live
    daemon on the port — Python or JS — means "already running", and every
    CLI (Python or JS) should just use it instead of starting its own.
    """
    port = daemon_port()
    if _health_ok(port):
        return True
    # Something answers /health but it is a daemon of another contour — it is
    # alive and its pid file is not stale: never delete another contour's file.
    raw = _health(port)
    if raw is not None and raw.get("ok") is True:
        return False
    # No live daemon on the canonical port.  Remove any stale PID file so a
    # fresh daemon can take ownership cleanly.
    _effective_pid_file().unlink(missing_ok=True)
    return False


# ──────────────────────────────────────────────────────────────────────────────
# HTTP handler  (runs in a thread, bridges to the asyncio event-loop)
# ──────────────────────────────────────────────────────────────────────────────


class DaemonHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler for daemon IPC requests.

    Each POST endpoint maps to a private ``_handle_*`` coroutine.  The handler
    calls ``self.server.daemon_server.run_async(coro)`` to execute the coroutine on the
    daemon's asyncio event-loop (running in the main thread) and returns the
    JSON result to the caller.
    """

    server: DaemonServer  # type: ignore[assignment]

    # Silence per-request log lines (class-wide stderr redirect handled
    # via log_message override below).
    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("HTTP %s", fmt % args)

    # ── helpers ────────────────────────────────────────────────────────

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── HTTP methods ───────────────────────────────────────────────────

    def do_GET(self) -> None:
        if self.path == "/health":
            # ``version`` / ``sessions`` let a freshly upgraded CLI notice it is
            # driving a daemon built from older sources, and decide whether a
            # restart is safe (never with live rentals).
            ds = getattr(self.server, "daemon_server", None)
            sessions = len(getattr(ds, "_sessions", {}) or {}) if ds else 0
            self._send_json(200, {
                "ok": True,
                "pid": os.getpid(),
                "version": SDK_VERSION,
                "sessions": sessions,
                # Which SDK owns this daemon. Both SDKs expose the same port and
                # the same /health shape, so a caller about to restart it must
                # know which language the replacement has to be written in —
                # otherwise python restarts a JS daemon as a python one (or the
                # reverse) and changes the implementation under the operator.
                "runtime": "python",
                # The contour this daemon serves (its resolved API base URL).
                "api_url": _connect_options().api_url or default_api_url(),
            })
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            params: dict[str, Any] = json.loads(raw)
        except json.JSONDecodeError as e:
            self._send_json(400, {"ok": False, "error": f"invalid JSON: {e}"})
            return

        path = self.path.rstrip("/")
        handler_name = _ENDPOINTS.get(path)
        if handler_name is None:
            self._send_json(404, {"ok": False, "error": f"unknown endpoint: {path}"})
            return

        handler = getattr(self, handler_name)
        coro = handler(params)
        try:
            result = self.server.daemon_server.run_async(coro)
            self._send_json(200, {"ok": True, "result": result})
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except SessionNotFound as e:
            # `code` lets the CLI tell "this daemon has no such session" from
            # "this daemon build does not know the route" — both are HTTP 404.
            self._send_json(404, {"ok": False, "error": str(e), "code": "session_not_found"})
        except asyncio.TimeoutError:
            self._send_json(504, {"ok": False, "error": "timeout"})
        except Exception as e:
            log.error("handler error on %s: %s", path, e, exc_info=True)
            self._send_json(500, {"ok": False, "error": str(e)})

    # ── Endpoint handlers ──────────────────────────────────────────────

    async def _handle_rent(self, params: dict) -> dict:
        """``POST /rent`` — rent a new browser session."""
        api_key = (
            params.get("api_key")
            or os.environ.get("CEKI_AGENT_TOKEN")
            or os.environ.get("CEKI_API_KEY")
        )
        if not api_key:
            raise ValueError("neither CEKI_AGENT_TOKEN nor CEKI_API_KEY is set")
        schedule = params.get("schedule")
        subscription_id = params.get("subscription_id")
        if not schedule and not subscription_id:
            raise ValueError("schedule (int) or subscription_id (int) required")
        slot = params.get("slot")
        mode = params.get("mode", "incognito")
        vault_arg = params.get("vault")
        fp_data: bool | dict = True
        fp_from = params.get("fingerprint_from")
        if fp_from:
            with open(fp_from) as f:
                profile = json.load(f)
            fp_data = profile.get("fingerprint") or True

        # Reuse ONE shared Client per api_key — all sessions multiplex over a
        # single WebSocket.  Old per-rent clients were never closed, leaking a
        # live WS per rent and confusing relay cdp_response routing.
        daemon = self.server.daemon_server

        client = await daemon._client_for(api_key)
        try:
            browser = await client.rent(
                schedule, mode=mode, fingerprint=fp_data, vault=vault_arg,
                subscription_id=subscription_id, slot=slot,
            )
        except (TimeoutError, ConnectionLost) as exc:
            # The shared WS is half-dead: the relay stopped routing rent/match
            # without a close frame, so the TCP socket stays ESTABLISHED,
            # recv() never raises and pongs keep coming — neither the reader
            # nor the heartbeat notices.  Every rent through it hangs 90s and
            # 504s forever until the daemon restarts.  Drop the poisoned client
            # and retry ONCE on a fresh connection. The client's OTHER sessions
            # are not discarded: `_client_for` re-attaches them on the
            # replacement socket, so one worker's rent timeout does not knock
            # every other worker's live rental out of the registry.
            log.warning(
                "rent failed for %s (%s) — recreating shared client",
                api_key, type(exc).__name__,
            )
            await daemon._drop_client(api_key, client)
            client = await daemon._client_for(api_key)
            try:
                browser = await client.rent(
                    schedule, mode=mode, fingerprint=fp_data, vault=vault_arg,
                    subscription_id=subscription_id, slot=slot,
                )
            except Exception:
                await daemon._drop_client(api_key, client)
                raise
        except Exception:
            if not daemon._client_has_sessions(client):
                if daemon._clients.get(api_key) is client:
                    daemon._clients.pop(api_key, None)
                try:
                    await client.disconnect()
                except Exception:
                    pass
            raise
        daemon._sessions[browser.session_id] = browser
        return {
            "session_id": browser.session_id,
            "chat_topic_id": browser.chat_topic_id,
            "schedule_id": browser.schedule_id,
            "subscription_id": subscription_id,
            "slot": slot,
            "vault_session_id": getattr(browser, "_vault_session_id", None),
        }

    async def _handle_navigate(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        human = params.get("human")  # None → use default, False → raw
        return await browser.navigate(
            params["url"],
            human=human,
            content=params.get("content", True) is not False,
            viewport_only=bool(params.get("viewport_only", False)),
            solve_challenge=bool(params.get("solve_challenge", False)),
        )

    async def _handle_click(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        human = params.get("human")
        await browser.click(int(params["x"]), int(params["y"]), human=human)

    async def _handle_type(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        human = params.get("human")
        await browser.type(
            params["text"],
            selector=params.get("selector"),
            human=human,
        )

    async def _handle_scroll(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        human = params.get("human")
        await browser.scroll(
            params.get("x", 0),
            params.get("y", 0),
            delta_x=params.get("dx", 0),
            delta_y=params.get("dy", -300),
            human=human,
        )

    async def _handle_switch_tab(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        await browser.switch_tab()

    async def _handle_configure(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        kwargs: dict[str, Any] = {}
        if params.get("masking_mode") is not None:
            kwargs["masking_mode"] = params["masking_mode"]
        if params.get("fingerprint") is not None:
            kwargs["fingerprint"] = params["fingerprint"]
        await browser.configure(**kwargs)

    async def _handle_screenshot(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        full = params.get("full", False)
        fmt = params.get("format", "png")
        if fmt not in ("png", "jpeg"):
            raise ValueError(f"unsupported screenshot format: {fmt!r}")
        resp = await browser.screenshot(
            format="base64", full_page=full, cdp_format=fmt,
        )
        data = _unwrap_screenshot_data(resp) if isinstance(resp, dict) else resp
        return {"data": data}

    async def _handle_snapshot(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        snap = await browser.snapshot()
        chat_list = [
            {"from": m.sender_id, "text": m.text, "ts": m.created_at}
            for m in snap.chat
        ]
        return {
            "screenshot": snap.screenshot or "",
            "chat": chat_list,
            "ts": snap.ts.isoformat(),
        }

    async def _handle_page(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        url = params.get("url")
        viewport_only = bool(params.get("viewport_only", False))
        return await browser.page(url=url, viewport_only=viewport_only)

    async def _handle_action(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        node = params.get("node")
        if not node:
            raise ValueError("node required")
        value = params.get("value")
        return await browser.act(node, value)

    async def _handle_stop(self, params: dict) -> None:
        session_id = params.get("session_id", "")
        browser = self.server.daemon_server._sessions.get(session_id)
        if browser is None:
            raise SessionNotFound(f"session not found: {session_id}")
        self.server.daemon_server._sessions.pop(session_id, None)
        try:
            await browser.close()
        finally:
            # Shared client is disconnected only when the LAST session ends.
            await self.server.daemon_server._maybe_disconnect_clients()

    async def _handle_chat_send(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        result = await browser.chat.send(params["text"])
        return {"message_id": result.get("message_id")}

    async def _handle_chat_next(self, params: dict) -> dict | None:
        browser = await self._resolve_browser(params)
        timeout = params.get("timeout", 60)
        since = params.get("since") or browser._last_seen_ts
        msgs = await browser.chat.history(since=since)
        # The chat service ignores `since` and returns the newest `limit`
        # messages ASC, so a message already seen comes back on every call.
        # Filter client-side against `since` and take the newest of what is
        # left (the last item — the list is oldest-first).
        unread = [
            m for m in msgs
            if not m.deleted_at and (not since or m.created_at > since)
        ]
        if unread:
            m = unread[-1]
            browser._last_seen_ts = m.created_at
            return {"from": m.sender_id, "text": m.text, "ts": m.created_at}
        got = asyncio.Event()
        result: dict = {}

        async def on_msg(msg):
            if result:
                return
            if msg.deleted_at or (since and msg.created_at <= since):
                return
            result["from"] = msg.sender_id
            result["text"] = msg.text
            result["ts"] = msg.created_at
            got.set()

        browser.chat.on_message(on_msg)
        try:
            await asyncio.wait_for(got.wait(), timeout=timeout)
            browser._last_seen_ts = result["ts"]
            return result
        except asyncio.TimeoutError:
            return None
        finally:
            # Drop the listener; otherwise every `chat next` leaves one behind.
            browser.chat.off_message(on_msg)

    async def _handle_chat_history(self, params: dict) -> list[dict]:
        browser = await self._resolve_browser(params)
        since = params.get("since")
        limit = params.get("limit", 50)
        msgs = await browser.chat.history(since=since, limit=limit)
        return [
            {"from": m.sender_id, "text": m.text, "ts": m.created_at}
            for m in msgs
        ]

    async def _handle_cdp(self, params: dict) -> Any:
        browser = await self._resolve_browser(params)
        method = params["method"]
        cdp_params = params.get("params", {})
        return await browser.send({"method": method, "params": cdp_params})

    async def _handle_profile_export(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        domains = None
        if params.get("domains"):
            domains = [d.strip() for d in params["domains"].split(",")]
        include_session = not params.get("no_session_storage", False)
        profile = await browser.profile.export(
            domains=domains,
            include_session_storage=include_session,
        )
        return profile

    async def _handle_profile_import(self, params: dict) -> None:
        browser = await self._resolve_browser(params)
        profile = params.get("profile")
        if not profile:
            raise ValueError("profile data required")
        await browser.profile.import_(profile)

    async def _handle_upload(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        selector = params.get("selector", "")
        if not selector:
            raise ValueError("selector required")
        file_path = params.get("file_path", "")
        if not file_path:
            raise ValueError("file_path required")
        filename = params.get("filename")
        mime_type = params.get("mime_type")
        result = await browser.upload(
            selector,
            file_path,
            filename=filename,
            mime_type=mime_type,
        )
        return result

    async def _handle_request_captcha(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        auto = not params.get("manual", False)
        try:
            result = await browser.request_captcha(
                acceptance_timeout=params.get("acceptance", 60),
                completion_timeout=params.get("completion", 120),
                auto_accept=auto,
            )
        except CaptchaTimeoutError as e:
            # Same shape the one-shot CLI path outputs on a timeout.
            return {
                "solved": False,
                "cancel_reason": f"timeout:{e.phase}",
                "child_event_id": None,
                "correction_id": None,
            }
        return result.to_dict()

    # ── session resolution ─────────────────────────────────────────────

    async def _resolve_browser(self, params: dict):
        """Look up a stored Browser by session_id."""
        session_id = params.get("session_id", "")
        if not session_id:
            raise ValueError("session_id required")
        return await self.server.daemon_server._session_for(session_id)

    async def _handle_adopt(self, params: dict) -> dict:
        """Take a session the daemon does not hold back under its wing.

        The rental already exists on the relay (it was rented one-shot while
        the daemon was not running, or its registry entry was lost); ``resume``
        on the daemon's shared socket makes it commandable again and puts it
        back into ``_sessions``, so the caller's next request succeeds.
        """
        session_id = params.get("session_id", "")
        if not session_id:
            raise ValueError("session_id required")
        daemon = self.server.daemon_server
        if session_id in daemon._sessions:
            browser = await daemon._session_for(session_id)
            return {"session_id": session_id, "adopted": False, "schedule_id": browser.schedule_id}
        api_key = (
            params.get("api_key")
            or os.environ.get("CEKI_AGENT_TOKEN")
            or os.environ.get("CEKI_API_KEY")
        )
        if not api_key:
            raise ValueError("api_key required")
        browser = await daemon._resume_once(session_id, api_key)
        return {"session_id": session_id, "adopted": True, "schedule_id": browser.schedule_id}

    async def _handle_chat_send_image(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        file_path = params.get("file_path", "")
        if not file_path:
            raise ValueError("file_path required")
        text = params.get("text")
        if text:
            await browser.chat.send(text)
        result = await browser.chat.send_image(Path(file_path))
        return {"message_id": result.get("message_id")}

    async def _handle_wait(self, params: dict) -> dict:
        session_id = params.get("session_id", "")
        browser = await self._resolve_browser(params)
        reason = await browser.wait_until_ended()
        self.server.daemon_server._sessions.pop(session_id, None)
        await self.server.daemon_server._maybe_disconnect_clients()
        return {"ended": True, "reason": reason}

    async def _handle_vault_apply(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        vault_id = params.get("vault_id")
        if vault_id is None:
            raise ValueError("vault_id required")
        await browser.vault.restore(int(vault_id))
        return {"ok": True, "session_id": browser.session_id, "vault_session_id": int(vault_id)}

    async def _handle_vault_save(self, params: dict) -> dict:
        browser = await self._resolve_browser(params)
        vid = await browser.vault.save(
            label=params.get("label"),
            include_session_storage=params.get("include_session_storage", True) is not False,
            overwrite=bool(params.get("overwrite", False)),
            meta=params.get("meta") if isinstance(params.get("meta"), dict) else None,
            vault_id=(
                int(params["vault_id"])
                if params.get("vault_id") is not None else None
            ),
        )
        return {"ok": True, "id": vid, "session_id": browser.session_id}


_ENDPOINTS: dict[str, str] = {
    "/rent": "_handle_rent",
    "/adopt": "_handle_adopt",
    "/navigate": "_handle_navigate",
    "/click": "_handle_click",
    "/type": "_handle_type",
    "/scroll": "_handle_scroll",
    "/switch-tab": "_handle_switch_tab",
    "/configure": "_handle_configure",
    "/screenshot": "_handle_screenshot",
    "/snapshot": "_handle_snapshot",
    "/page": "_handle_page",
    "/action": "_handle_action",
    "/stop": "_handle_stop",
    "/chat/send": "_handle_chat_send",
    "/chat/send-image": "_handle_chat_send_image",
    "/chat/next": "_handle_chat_next",
    "/chat/history": "_handle_chat_history",
    "/cdp": "_handle_cdp",
    "/profile/export": "_handle_profile_export",
    "/profile/import": "_handle_profile_import",
    "/upload": "_handle_upload",
    "/request-captcha": "_handle_request_captcha",
    "/wait": "_handle_wait",
    "/vault/apply": "_handle_vault_apply",
    "/vault/save": "_handle_vault_save",
}


# ──────────────────────────────────────────────────────────────────────────────
# Daemon server  (asyncio event-loop in main thread, HTTP in daemon thread)
# ──────────────────────────────────────────────────────────────────────────────


class DaemonServer:
    """HTTP/JSON IPC server maintaining persistent browser sessions.

    Architecture
    ------------
    - Main thread runs an **asyncio** event-loop that owns all WS connections
      and ``Browser`` objects.
    - A daemon thread runs a ``ThreadingHTTPServer`` that accepts IPC requests.
    - The HTTP handler calls :meth:`run_async` to schedule a coroutine on the
      event-loop and waits for its result — bridging sync → async boundaries.
    - Sessions are stored in memory as ``{session_id: Browser}``.
    - Clients are shared per ``api_key`` in ``{api_key: Client}`` — all sessions
      of one key multiplex over a single WebSocket, so there is never more than
      one live connection per key.
    - ``SIGTERM`` / ``SIGINT`` triggers a graceful shutdown: all sessions are
      closed, shared clients are disconnected, the PID file is removed, and the
      event-loop stops.
    """

    def __init__(self, host: str = DAEMON_HOST, port: int | None = None) -> None:
        self.host = host
        self.port = port or daemon_port()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sessions: dict[str, Any] = {}
        self._clients: dict[str, Any] = {}
        # Session ids whose re-attach (resume) is in flight.
        self._reattaching: dict[str, asyncio.Future[Any]] = {}
        # Single-flight per API key for opening the shared client.
        self._connecting: dict[str, asyncio.Future[Any]] = {}
        self._lock_fd: int | None = None
        self._lock_file = _effective_lock_file(self.port)
        # Per-rental budget when re-claiming a rental left by a dead daemon.
        # ``Client.resume`` has its own 10s WS wait; the margin here covers the
        # reconnect + P2P setup that follows it. Overridable so tests need not
        # sit through it.
        self._reconcile_resume_timeout: float = 15.0

    # ── singleton ownership ─────────────────────────────────────────────

    def _acquire_singleton(self) -> int | None:
        """Take the flock so only one daemon process owns the server role.

        Returns the open fd on success, or ``None`` when another process
        already holds the lock (it is the active daemon).  The lock is held
        for the lifetime of the process and released on ``_release_singleton``
        / exit via ``close_fds``.
        """
        import fcntl

        fd = os.open(str(self._lock_file), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        os.truncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        return fd

    def _release_singleton(self) -> None:
        if self._lock_fd is not None:
            import fcntl

            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(self._lock_fd)
            self._lock_fd = None
            self._lock_file.unlink(missing_ok=True)

    def _pick_free_port(self) -> int:
        """Find the next free port in the fallback list (used when the
        canonical port is held by a non-ceki process)."""
        for port in _FALLBACK_PORTS:
            if port == self.port:
                continue
            if not _health_ok(port, timeout=0.3):
                return port
        raise RuntimeError("no free daemon port available")

    # ── public API ─────────────────────────────────────────────────────

    def run_async(self, coro: Any, timeout: float = 300.0) -> Any:
        """Schedule *coro* on the event-loop from a sync thread and wait."""
        if self._loop is None or not self._loop.is_running():
            raise RuntimeError("daemon event-loop is not running")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except asyncio.TimeoutError:
            fut.cancel()
            raise

    def start(self) -> None:
        """Start the daemon (blocking — runs until shutdown)."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        # Register signal handlers (main thread only)
        for sig in (signal.SIGTERM, signal.SIGINT):
            self._loop.add_signal_handler(
                sig, lambda: self._loop.create_task(self._shutdown()),
            )

        # Singleton ownership + free-port pick, held atomically so two agents
        # racing to start (Python vs JS, or two Python) cannot both claim the
        # server role.  If another daemon already owns the lock/port we stop
        # instead of fighting for it — the CLI will just use that daemon.
        self._lock_fd = self._acquire_singleton()
        if self._lock_fd is None:
            log.warning("singleton daemon already active elsewhere — not starting")
            raise RuntimeError("daemon already active (health ok on 127.0.0.1)")

        # Bind the HTTP server (auto-pick a free port if 18777 is taken by a
        # non-ceki process that responded like us).
        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), DaemonHTTPHandler)
        except OSError as exc:
            if getattr(exc, "errno", None) == errno.EADDRINUSE and not os.environ.get(
                "CEKI_DAEMON_PORT"
            ):
                self.port = self._pick_free_port()
                self._httpd = ThreadingHTTPServer((self.host, self.port), DaemonHTTPHandler)
            else:
                self._release_singleton()
                raise
        self._httpd.daemon_server = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True, name="http-server",
        )
        self._thread.start()

        # PID file (per port)
        _effective_pid_file(self.port).write_text(str(os.getpid()))
        log.info(
            "daemon started — %s:%d (pid %d)",
            self.host, self.port, os.getpid(),
        )

        # A previous daemon may have died without closing its rentals (SIGKILL,
        # OOM, host restart). Its sessions were only ever held in memory, so
        # they are invisible to this process while the backend still counts
        # them active. Reconcile before serving: adopt what the relay still
        # knows, end what it does not.
        self._schedule_startup_reconcile(self._loop)

        try:
            self._loop.run_forever()
        finally:
            self._cleanup()

    def _schedule_startup_reconcile(
        self, loop: asyncio.AbstractEventLoop | None = None,
    ) -> asyncio.Task | None:
        """Kick orphan-session reconciliation off the startup path.

        Runs as a task, not inline: the HTTP server must answer ``/health``
        immediately (every CLI probes it before deciding to start its own
        daemon), and reconciliation talks to the network.
        """
        loop = loop or self._loop
        if loop is None:
            return None
        return loop.create_task(self._reconcile_orphan_sessions())

    async def _reconcile_orphan_sessions(self) -> None:
        """Adopt or end rentals left active by a dead daemon.

        ``_sessions`` lives only in this process, so a restart makes every
        rental from a previous incarnation unreachable: ``ceki page <sid>``
        answers ``session not found`` while the backend keeps billing and the
        provider keeps the browser slot busy. Startup reconciliation walks the
        backend's active list for the daemon's own API key and, per rental:

        - ``resume`` when the relay still holds it — the rental is already
          paid for, so a working session is strictly better than a closed one;
        - ``POST /api/sessions/:id/end`` when resume fails — otherwise the row
          never closes and the browser stays blocked.

        The active list is read over plain HTTPS *before* any WebSocket is
        opened. That ordering matters: a second connection under the same
        agent token takes over relay delivery and kills the CDP of whoever
        held it, so a daemon with nothing to recover must not open one. In the
        normal case (restart with no orphans) this method touches no socket at
        all.

        Best-effort by design: a backend or relay hiccup must never keep the
        daemon from starting, so every failure is logged and swallowed.
        """
        api_key = os.environ.get("CEKI_AGENT_TOKEN") or os.environ.get("CEKI_API_KEY")
        if not api_key:
            # Legitimate: the daemon can start without a key and receive one
            # with the first rent. Nothing to reconcile against.
            return

        # REST-only probe: ``list_sessions`` / ``end_session`` are httpx calls
        # and never touch ``_ws``, so this client stays unconnected.
        rest = _rest_client(api_key)
        try:
            sessions = await rest.list_sessions(active=True, limit=100)
        except Exception as exc:
            log.warning("startup reconcile: cannot read active sessions: %s", exc)
            return

        unheld = [
            info for info in sessions
            if str(info.id) not in self._sessions
        ]
        if not unheld:
            return

        # "Active on the backend" is not "abandoned": a one-shot rent in
        # another process, an app, or a daemon on a different port all hold
        # working rentals under the same key. Resuming one of those steals it —
        # a second WS under the same agent token takes over relay delivery and
        # the original holder loses the session. Only genuinely unclaimed
        # rentals are ours.
        orphans = [
            info for info in unheld
            if not _holders.is_held(str(info.id))
        ]
        held_elsewhere = len(unheld) - len(orphans)
        if held_elsewhere:
            log.info(
                "startup reconcile: leaving %d rental(s) held by other processes alone",
                held_elsewhere,
            )
        if not orphans:
            return

        log.warning(
            "startup reconcile: %d rental(s) left active by a previous daemon — %s",
            len(orphans), ", ".join(str(i.id) for i in orphans),
        )

        # Only now, with something to re-claim, is a relay socket justified.
        client = self._clients.get(api_key)
        owns_client = client is None
        try:
            if client is None or getattr(client, "_closed", False):
                client = await connect(api_key, _connect_options())
                client._on_session_ended = self._on_session_ended
            if owns_client:
                self._clients[api_key] = client
        except Exception as exc:
            # No socket → no resume is possible; end the rentals over REST so
            # they stop billing and free the browser.
            log.warning(
                "startup reconcile: relay unavailable (%s) — ending %d rental(s)",
                exc, len(orphans),
            )
            for info in orphans:
                await rest.end_session(str(info.id), reason="daemon_restart_orphan")
            return

        for info in orphans:
            session_id = str(info.id)
            if session_id in self._sessions:
                continue
            try:
                browser = await asyncio.wait_for(
                    client.resume(session_id), timeout=self._reconcile_resume_timeout,
                )
            except Exception as exc:
                log.warning(
                    "startup reconcile: cannot resume %s (%s) — ending the rental",
                    session_id, exc,
                )
                await rest.end_session(session_id, reason="daemon_restart_orphan")
                continue
            self._sessions[session_id] = browser
            log.info("startup reconcile: adopted rental %s", session_id)

        # A client that ended up holding nothing is not worth the socket.
        if not self._sessions:
            self._clients.pop(api_key, None)
            try:
                await client.disconnect()
            except Exception:
                pass

    # ── lifecycle ──────────────────────────────────────────────────────

    async def _shutdown(self) -> None:
        log.info("shutting down (closing %d session(s))", len(self._sessions))
        # Close all sessions
        for session_id, browser in list(self._sessions.items()):
            try:
                await browser.close()
            except Exception as exc:
                log.debug("close session %s: %s", session_id, exc, exc_info=True)
        self._sessions.clear()
        # Disconnect all shared clients
        for api_key, client in list(self._clients.items()):
            try:
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()
        # Stop HTTP server (blocking call offloaded to thread pool)
        if self._httpd:
            await asyncio.to_thread(self._httpd.shutdown)
        self._loop.stop()

    def _client_has_sessions(self, client: Any) -> bool:
        """True if any live session belongs to *client* (via its Browser)."""
        return any(browser._client is client for browser in self._sessions.values())

    async def _disconnect_client(self, client: Any) -> None:
        try:
            await client.disconnect()
        except Exception as exc:
            log.debug("disconnect shared client: %s", exc, exc_info=True)

    async def _drop_client(self, api_key: str, client: Any) -> None:
        """Remove a poisoned shared client from the cache.

        Called when a rent times out on a client whose WebSocket went half-dead
        (relay stopped routing without a close frame).  That WS can no longer
        carry rent/match messages, so the cached client must not be reused for
        new rents.

        It does NOT take the sessions with it.  All rentals of one API key
        share this client, so a single failed rent used to wipe every other
        worker's live rental out of the registry — the sessions stayed alive
        and billing on the relay, and every command on them answered
        ``session not found``.  Sessions are re-attached on the replacement
        client by :meth:`_client_for` (via :meth:`_reattach_sessions`).
        """
        if self._clients.get(api_key) is client:
            self._clients.pop(api_key, None)
        await self._disconnect_client(client)

    async def _client_for(self, api_key: str) -> Any:
        """A connected shared client for *api_key*, reused across rents."""
        cached = self._clients.get(api_key)
        ws = getattr(cached, "_ws", None) if cached is not None else None
        if cached is not None and not cached._closed and ws is not None:
            return cached
        # Two parallel /rent on a cold daemon: the second caller must await
        # the socket the first is opening instead of opening a rival one
        # (the relay routes to the newest socket; the loser goes deaf).
        inflight = self._connecting.get(api_key)
        if inflight is not None:
            return await inflight

        async def _open() -> Any:
            again = self._clients.get(api_key)
            ws2 = getattr(again, "_ws", None) if again is not None else None
            if again is not None and not again._closed and ws2 is not None:
                return again
            if again is not None:
                self._clients.pop(api_key, None)
                # The old client is done either way: its reconnect (if any)
                # would resume the sessions on a rival socket and take
                # delivery back from the replacement below.
                try:
                    await again.disconnect()
                except Exception:
                    pass
            client = await connect(api_key, _connect_options())
            client._on_session_ended = self._on_session_ended
            client._on_late_match = lambda m, _k=api_key: self._on_late_match(_k, m)
            self._clients[api_key] = client
            # The key's sessions were on the old socket; the relay will not
            # route to them until resumed on this one. Not awaited: a rent
            # must not wait behind other sessions' resumes.
            asyncio.create_task(self._reattach_sessions(api_key, client))
            return client

        task = asyncio.ensure_future(_open())
        self._connecting[api_key] = task
        try:
            return await task
        finally:
            if self._connecting.get(api_key) is task:
                self._connecting.pop(api_key, None)

    async def _reattach_sessions(self, api_key: str, new_client: Any) -> None:
        """Re-register every session this daemon holds onto *new_client*."""
        orphans = [
            (sid, browser) for sid, browser in list(self._sessions.items())
            if getattr(browser, "_client", None) is not new_client
            and getattr(getattr(browser, "_client", None), "api_key", None) == api_key
        ]
        if not orphans:
            return
        log.warning("re-attaching %d session(s) to a fresh client", len(orphans))
        for sid, _ in orphans:
            if self._sessions.get(sid) is not None and self._sessions[sid]._client is new_client:
                continue
            try:
                browser = await self._resume_once(sid, api_key)
                self._sessions[sid] = browser
                log.info("re-attached session %s", sid)
            except SessionNotFound:
                self._sessions.pop(sid, None)
            except Exception as exc:
                log.warning("could not re-attach session %s: %s", sid, exc)

    async def _resume_once(self, session_id: str, api_key: str) -> Any:
        """Resume *session_id* on the key's current client, one at a time."""
        inflight = self._reattaching.get(session_id)
        if inflight is not None:
            return await inflight
        existing = self._sessions.get(session_id)
        cached = self._clients.get(api_key)
        if (existing is not None and cached is not None
                and getattr(existing, "_client", None) is cached):
            return existing

        async def _do() -> Any:
            client = await self._client_for(api_key)
            browser = await client.resume(session_id)
            self._sessions[session_id] = browser
            return browser

        task = asyncio.ensure_future(_do())
        self._reattaching[session_id] = task
        try:
            return await task
        finally:
            if self._reattaching.get(session_id) is task:
                self._reattaching.pop(session_id, None)

    async def _session_for(self, session_id: str) -> Any:
        """The registry entry for a session, healed onto the key's current client."""
        browser = self._sessions.get(session_id)
        if browser is None:
            raise SessionNotFound(f"session not found: {session_id}")
        api_key = getattr(getattr(browser, "_client", None), "api_key", None)
        if not api_key:
            return browser
        cached = self._clients.get(api_key)
        if cached is not None and browser._client is cached:
            return browser
        if getattr(browser, "_client", None) is not None and self._clients.get(api_key) is None:
            # Client is mid-reconnect (or the key has no client yet); the
            # browser's own client may recover it.
            return browser
        await self._resume_once(session_id, api_key)
        return self._sessions.get(session_id, browser)

    async def _on_late_match(self, api_key: str, match: Any) -> None:
        """A match that arrived after the rent() call gave up on it."""
        sid = str(match.session_id)
        if not sid or sid in self._sessions:
            return
        try:
            await self._resume_once(sid, api_key)
            log.warning("registered late-matched session %s", sid)
        except Exception as exc:
            log.warning("could not register late-matched session %s: %s", sid, exc)

    async def _maybe_disconnect_clients(self) -> None:
        """Disconnect shared clients once the last session for them is gone.

        Called from the HTTP handler (not the client's own reader task), so
        awaiting ``client.disconnect()`` here is safe.
        """
        if self._sessions:
            return
        clients = list(self._clients.items())
        self._clients.clear()
        for _, client in clients:
            await self._disconnect_client(client)

    async def _on_session_ended(self, session_id: str) -> None:
        """Daemon-side cleanup when a rented session ends on the relay.

        Invoked by the shared :class:`Client` on ``session.ended``/``session_end``
        (see ``_client.py``).  Removes the session from ``_sessions`` and, when
        the last session is gone, closes the shared client's WebSocket so the
        relay never accumulates orphan connections.

        This runs inside the client's own reader task, so disconnecting the
        client must be deferred to a separate task — ``disconnect()`` cancels
        the reader task, which would otherwise cancel this very coroutine and
        skip the actual WS/P2P teardown.
        """
        self._sessions.pop(session_id, None)
        # The rental is over — drop our claim so the next daemon's
        # reconciliation may recover it instead of skipping it as held.
        _holders.release(session_id)
        if self._sessions:
            return
        clients = list(self._clients.items())
        self._clients.clear()
        for _, client in clients:
            # Stop the reader loop synchronously; teardown happens in a task.
            client._closed = True
            asyncio.create_task(self._disconnect_client(client))

    def _cleanup(self) -> None:
        self._release_singleton()
        _effective_pid_file(self.port).unlink(missing_ok=True)
        log.info("daemon stopped")


# ── entry point ──────────────────────────────────────────────────────────────


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    server = DaemonServer()
    try:
        server.start()
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
