from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx
import websockets
import websockets.exceptions

from . import _holders
from ._browser import Browser
from ._exceptions import (
    AuthFailed,
    CdpUnrecoverable,
    CekiError,
    ConnectionLost,
    InsufficientFunds,
    NotOwner,
    RateLimitExceeded,
    SessionEnded,
    SessionExpired,
    SessionNotFound,
)
from ._models import BrowserOption, Match
from ._webrtc import WebRTCTransport

if TYPE_CHECKING:
    from ._models import MyBrowsers, SessionInfo

log = logging.getLogger(__name__)

BACKOFF_STEPS = [1, 2, 4, 8, 16, 32, 60]
MAX_RECONNECT_ATTEMPTS = 10

# Re-arming P2P for a live session. A data channel can die mid-rent (provider
# restart, ICE renegotiation) and a single rebuild attempt is not enough: a cold
# provider often needs longer than the 35s DC budget, after which the session
# used to be stuck on the WS path for the rest of its life — slow, and the path
# that breaks whenever a second socket appears. Bounded per session so a
# provider that cannot do P2P at all is not hammered for hours.
P2P_MAX_RETRIES_PER_SESSION = 5
P2P_RETRY_COOLDOWN = 20.0
P2P_RECHECK_INTERVAL = 60.0
HEARTBEAT_INTERVAL = 30.0
HEARTBEAT_TIMEOUT = 90.0


class _PendingRent:
    """One in-flight ``rent()`` call.

    A list of these (oldest first) replaces the event-id-keyed dict plus FIFO
    queue: two rents for the same schedule (the idempotent resume makes that a
    normal case on a shared daemon client) must not overwrite each other, and
    ``rent_pending`` frames arriving out of order must not cross two callers'
    event ids.
    """

    __slots__ = ("schedule_id", "event_id", "future")

    def __init__(self, schedule_id: int | None, future: asyncio.Future[Match]) -> None:
        self.schedule_id = schedule_id
        self.event_id: str | None = None
        self.future = future


def _match_pending_rent(
    pendings: list[_PendingRent], event_id: str, schedule_id: int | None,
) -> int:
    """Index of the pending rent a relay message belongs to, or -1.

    An ``event_id`` bound to a *different* schedule means the ``rent_pending``
    frames arrived out of order and the binding is crossed: trust
    ``schedule_id`` over it. Otherwise event id is authoritative, then schedule
    (oldest pending first: two workers renting one schedule get the same
    session from the idempotent resume).
    """
    by_event = next(
        (i for i, p in enumerate(pendings) if event_id and p.event_id == event_id), -1,
    )
    if by_event >= 0 and (not schedule_id or pendings[by_event].schedule_id == schedule_id):
        return by_event
    if schedule_id:
        by_sched = next(
            (i for i, p in enumerate(pendings) if p.schedule_id == schedule_id), -1,
        )
        if by_sched >= 0:
            return by_sched
    return by_event


class Client:
    def __init__(
        self,
        api_key: str,
        relay_url: str,
        api_url: str,
        chat_url: str,
        reconnect: bool = True,
        basic_auth: tuple[str, str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.relay_url = relay_url
        self.api_url = api_url
        self.chat_url = chat_url
        self.reconnect = reconnect
        self._basic_auth = basic_auth
        self._ws: websockets.WebSocketClientProtocol | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        # In-flight rents, oldest first (see _PendingRent).
        self._pending_rents: list[_PendingRent] = []
        self._pending_resumes: dict[str, asyncio.Future[dict]] = {}
        self._pending_attach: dict[int, asyncio.Future[Match]] = {}
        self._active_browsers: dict[str, Browser] = {}
        self._backoff_attempt = 0
        self._last_pong = 0.0
        self._closed = False
        self._stashed_first_frame: str | None = None

        # Optional hook invoked on ``session.ended``/``session_end``.  The
        # daemon uses it to drop the session from its registry and close the
        # shared WebSocket once the last session for a client is gone.
        self._on_session_ended: Callable[[str], Awaitable[None]] | None = None
        # Optional hook invoked on a ``match`` that no rent() call is waiting
        # for (the relay answered after the 90s rent timeout). The session is
        # live and billing; a long-lived holder (the daemon) uses this to
        # register it instead of leaving it unowned.
        self._on_late_match: Callable[[Match], Awaitable[None]] | None = None

        # Vault HTTP surface (see ceki_sdk/_vault.py)
        from ._vault import ClientVault
        self.vault = ClientVault(self)

        # CloudBrowser subscription HTTP surface (see ceki_sdk/_subscription.py)
        from ._subscription import ClientSubscription
        self.subscription = ClientSubscription(self)

        # P2P WebRTC transports, ONE PER SESSION (primary; WS = fallback).
        #
        # A rental is per session, so its data channel is too: one client can
        # hold several rentals (three browsers, or two slots of one browser plus
        # another), each with its own provider peer. A single transport meant
        # only the first rent got P2P and every later one stayed on the slower
        # WS path.
        self._p2p_sessions: dict[str, WebRTCTransport] = {}
        # Last transport handed to a session (public accessor below).
        self._p2p_last: dict[str, WebRTCTransport] = {}
        # Retry bookkeeping: attempts spent per session, and sessions we stopped
        # retrying for (a provider that cannot do P2P at all).
        self._p2p_attempts: dict[str, int] = {}
        self._p2p_gave_up: set[str] = set()
        self._p2p_init_lock = asyncio.Lock()
        self._p2p_enabled: bool = (
            os.environ.get("CEKI_FORCE_WS", "").lower() not in ("1", "true", "yes")
        )
        # ICE servers discovered from webrtc.answer (set by relay)
        self._p2p_ice_servers: list[dict[str, Any]] | None = None
        # Signaled when P2P transport is created (self._p2p is set)
        self._p2p_ready = asyncio.Event()

    def p2p_for(self, session_id: str) -> WebRTCTransport | None:
        """Transport this session should use right now.

        The live one while its channel is open, else the last attempt for that
        session so ``Browser.send`` can see it is cold and fall back to WS.
        """
        live = self._p2p_sessions.get(session_id)
        if live is not None:
            return live
        return self._p2p_last.get(session_id)

    def _drop_p2p(self, session_id: str, close: bool = True) -> None:
        transport = self._p2p_sessions.pop(session_id, None)
        if transport is not None and close:
            # close() is a coroutine — calling it without awaiting leaks a
            # "coroutine was never awaited" warning and never tears anything
            # down.
            asyncio.create_task(self._close_transport(transport))

    async def _close_transport(self, transport: WebRTCTransport) -> None:
        try:
            await transport.close()
        except Exception:
            pass

    def _ws_extra_headers(self) -> dict[str, str]:
        if not self._basic_auth:
            return {}
        import base64
        creds = base64.b64encode(
            f"{self._basic_auth[0]}:{self._basic_auth[1]}".encode()
        ).decode()
        return {"Authorization": f"Basic {creds}"}

    async def _connect(self) -> None:
        subprotocols = [f"bearer.{self.api_key}"]
        extra_headers = self._ws_extra_headers()
        try:
            self._ws = await websockets.connect(
                self.relay_url,
                subprotocols=subprotocols,  # type: ignore[arg-type]
                extra_headers=extra_headers,
                open_timeout=20,
            )
        except websockets.exceptions.InvalidStatusCode as exc:
            if exc.status_code in (401, 403):
                raise AuthFailed(f"handshake rejected: {exc.status_code}") from exc
            if exc.status_code == 429:
                retry_after = 0
                try:
                    retry_after = int(exc.response_headers.get('Retry-After', 0))
                except (AttributeError, ValueError, TypeError):
                    pass
                raise RateLimitExceeded(retry_after) from exc
            raise
        # Probe for immediate close (4401/4403 post-handshake auth rejection)
        try:
            first = await asyncio.wait_for(self._ws.recv(), timeout=1.0)
            self._stashed_first_frame = first if isinstance(first, str) else first.decode()
        except asyncio.TimeoutError:
            self._stashed_first_frame = None
        except websockets.exceptions.ConnectionClosedError as exc:
            if exc.rcvd and exc.rcvd.code in (4401, 4403):
                reason = exc.rcvd.reason or 'auth_failed'
                raise AuthFailed(
                    f"ws closed with code {exc.rcvd.code}: {reason}"
                ) from exc
            raise

        self._last_pong = time.monotonic()
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        self._reader_task = asyncio.create_task(self._reader_loop(), name="reader")
        log.info("connected to relay %s", self.relay_url)

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    async def search(
        self, filters: dict[str, Any] | None = None, limit: int = 20
    ) -> list[BrowserOption]:
        url = f"{self.api_url}/api/browsers/search"
        params: dict[str, Any] = {"limit": limit, **(filters or {})}
        async with httpx.AsyncClient() as http:
            resp = await http.get(
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                params=params,
            )
            resp.raise_for_status()
        data = resp.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        return [BrowserOption.model_validate(x) for x in items]

    async def list_sessions(
        self, *, active: bool = True, limit: int = 50,
    ) -> list["SessionInfo"]:
        from ._models import SessionInfo
        url = f"{self.api_url}/api/agent/sessions"
        headers: dict[str, str] = {"Authorization": f"Bearer {self.api_key}"}
        if self._basic_auth:
            import base64
            raw = f"{self._basic_auth[0]}:{self._basic_auth[1]}"
            creds = base64.b64encode(raw.encode()).decode()
            headers["X-Basic-Auth"] = f"Basic {creds}"
        async with httpx.AsyncClient() as http:
            resp = await http.get(
                url, headers=headers,
                params={"active": "1" if active else "0", "limit": limit},
            )
            resp.raise_for_status()
        data = resp.json()
        items = data.get("data", data) if isinstance(data, dict) else data
        return [SessionInfo.model_validate(x) for x in items]

    async def my_browsers(self) -> "MyBrowsers":
        """List the agent's pre-arranged rent contracts AND the owner's
        CloudBrowser subscriptions.

        ``/api/agent/browsers`` returns ``{data: [BrowserOption...],
        subscriptions: [SubscriptionInfo...]}``. The subscriptions are the
        agent's owner's paid browser-group subscriptions (type 3) — renting
        via ``subscription_id`` gives a free browser ($0/min) from the group.
        """
        from ._models import MyBrowsers
        url = f"{self.api_url}/api/agent/browsers"
        headers: dict[str, str] = {"Authorization": f"Bearer {self.api_key}"}
        if self._basic_auth:
            import base64
            raw = f"{self._basic_auth[0]}:{self._basic_auth[1]}"
            creds = base64.b64encode(raw.encode()).decode()
            headers["X-Basic-Auth"] = f"Basic {creds}"
        async with httpx.AsyncClient() as http:
            resp = await http.get(url, headers=headers)
            resp.raise_for_status()
        data = resp.json()
        body = data if isinstance(data, dict) else {}
        # The backend returns browsers under ``data``; MyBrowsers.browsers maps it.
        return MyBrowsers.model_validate({"browsers": body.get("data", []), **body})

    async def rent(
        self,
        schedule_id: int | None = None,
        *,
        mode: str = "incognito",
        human="natural",
        masking_mode: bool = True,
        fingerprint: bool | dict | None = True,
        pacing_profile: str | None = None,
        vault: int | dict[str, Any] | None = None,
        subscription_id: int | None = None,
        slot: int | None = None,
    ) -> Browser:
        if schedule_id is None and subscription_id is None:
            raise ValueError("rent requires schedule_id or subscription_id")
        if mode not in ("incognito", "main"):
            raise ValueError(f"mode must be 'incognito' or 'main', got {mode!r}")
        if slot is not None and not (1 <= slot <= 64):
            raise ValueError(f"slot must be in 1..64, got {slot!r}")

        # CloudBrowser subscription rent: the backend resolves the currently
        # free browser of the subscription's group and prices it at $0/min
        # (the owner already paid the monthly fee). The relay's rent schema
        # still requires browser_id, so resolve the free browser via the
        # same REST call the frontend uses, then rent that browser WITH the
        # subscription_id (the relay forwards both to POST /api/sessions,
        # which re-uses the resolved Pending session and tags rent_price=0).
        if subscription_id is not None:
            schedule_id = await self._resolve_subscription_browser(subscription_id)
            mode = "incognito"  # subscription browsers have no main profile

        fut: asyncio.Future[Match] = asyncio.get_event_loop().create_future()
        # Register the pending BEFORE sending: the relay may answer while the
        # send is still unwinding, and a message that finds no pending is lost
        # (the caller would then wait out the full 90s). Each caller gets its
        # own entry — two rents of one schedule must not overwrite each other.
        pending = _PendingRent(
            int(schedule_id) if schedule_id is not None else None, fut,
        )
        self._pending_rents.append(pending)
        msg: dict = {"type": "rent", "browser_id": schedule_id}
        if mode != "incognito":
            msg["mode"] = mode
        if pacing_profile is not None:
            msg["pacing_profile"] = pacing_profile
        if subscription_id is not None:
            msg["subscription_id"] = subscription_id
        if slot is not None:
            msg["slot"] = slot
        try:
            await self._ws_send(msg)
        except Exception:
            if pending in self._pending_rents:
                self._pending_rents.remove(pending)
            raise
        try:
            match = await asyncio.wait_for(fut, timeout=90)
        except asyncio.TimeoutError:
            if pending in self._pending_rents:
                self._pending_rents.remove(pending)
            raise TimeoutError("rent timed out waiting for match")

        # Wait for THIS session's P2P transport to initialize before returning
        # the Browser, so its first command does not race _init_p2p(). Scoped to
        # the session: a sibling rental's readiness must not be reported as ours,
        # and its absence must not stall this rent.
        if self._p2p_enabled:
            deadline = asyncio.get_event_loop().time() + 15
            while asyncio.get_event_loop().time() < deadline:
                if match.session_id in self._p2p_sessions:
                    break
                await asyncio.sleep(0.1)
            else:
                if self._p2p_sessions:
                    log.warning("P2P transport not ready within 15s, CDP will use WS path")

        browser = Browser(client=self, match=match, human=human)
        self._active_browsers[match.session_id] = browser
        # This process now commands the rental — publish that so a daemon
        # starting alongside does not resume it out from under us.
        _holders.claim(match.session_id)
        with_restored = False
        # Vault profile restore — do it first so the rent() fingerprint branch
        # below can't clobber a profile-supplied fingerprint. Profile cookies/
        # storage go through session.configure(profile=...) (Vault 3+ extension).
        if vault is not None:
            await browser.vault.restore(vault)
            with_restored = True
        if not masking_mode:
            await browser.configure(masking_mode=False)
        if with_restored:
            return browser
        if isinstance(fingerprint, dict):
            await browser.configure(fingerprint=fingerprint)
        elif fingerprint is False or fingerprint is None:
            await browser.configure(fingerprint=False)
        return browser

    async def resume(self, session_id: str, *, human="natural") -> Browser:
        fut: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
        self._pending_resumes[session_id] = fut
        await self._ws_send({"type": "resume", "session_id": session_id})
        try:
            resp = await asyncio.wait_for(fut, timeout=10)
        except asyncio.TimeoutError:
            self._pending_resumes.pop(session_id, None)
            raise TimeoutError("resume timed out")
        match = Match.model_validate(resp)
        browser = Browser(client=self, match=match, human=human)
        self._active_browsers[match.session_id] = browser
        _holders.claim(match.session_id)
        return browser

    async def join(
        self,
        schedule_id: int,
        *,
        human="natural",
        masking_mode: bool = True,
        fingerprint: bool | dict | None = True,
    ) -> Browser:
        """Join an ACTIVE user session (agent-attach / human-help).

        Sends an ``attach`` request and waits for ``attach_ok``.
        If P2P is enabled, initialises WebRTC when receiving ``webrtc.offer``
        from the extension (host-initiated P2P).

        Returns a :class:`Browser` wrapper for the attached session.
        """
        fut: asyncio.Future[Match] = asyncio.get_event_loop().create_future()
        self._pending_attach[schedule_id] = fut
        await self._ws_send({"type": "attach", "schedule_id": schedule_id})
        try:
            match = await asyncio.wait_for(fut, timeout=90)
        except asyncio.TimeoutError:
            self._pending_attach.pop(schedule_id, None)
            raise TimeoutError("join timed out waiting for attach_ok")
        browser = Browser(client=self, match=match, human=human)
        self._active_browsers[match.session_id] = browser
        _holders.claim(match.session_id)
        if not masking_mode:
            await browser.configure(masking_mode=False)
        if isinstance(fingerprint, dict):
            await browser.configure(fingerprint=fingerprint)
        elif fingerprint is False or fingerprint is None:
            await browser.configure(fingerprint=False)
        return browser

    def _resume_p2p_after_reconnect(self) -> None:
        """Re-arm P2P for every held session after a reconnect.

        The DataChannel belonged to the signaling exchange of the socket that
        died, so every transport is dropped and rebuilt. Retrying is bounded
        per session (``P2P_MAX_RETRIES_PER_SESSION``) — see ``_retry_p2p``.
        """
        if not self._p2p_enabled or not self._active_browsers:
            return
        for transport in list(self._p2p_sessions.values()):
            asyncio.create_task(self._close_transport(transport))
        self._p2p_sessions.clear()
        self._p2p_attempts.clear()
        self._p2p_gave_up.clear()
        self._p2p_last.clear()
        for session_id in list(self._active_browsers.keys()):
            browser = self._active_browsers.get(session_id)
            if browser is not None:
                browser._p2p_fallback = False
            # A reconnect is a fresh start: give every session its full budget.
            self._p2p_gave_up.discard(session_id)
            asyncio.create_task(
                self._retry_p2p(session_id, "reconnect"),
                name=f"p2p_retry_{session_id[:8]}",
            )

    async def _retry_p2p(self, session_id: str, reason: str) -> None:
        """Try to bring this session's P2P channel back, within its budget.

        A single attempt is not enough: a cold provider often overruns the 35s
        DC budget, and the session would then stay on the WS path for the rest
        of the rental. Attempts are spaced by ``P2P_RETRY_COOLDOWN`` and capped
        per session, so a provider that cannot do P2P is not hammered.
        """
        if not self._p2p_enabled or self._closed:
            return
        if session_id not in self._active_browsers:
            return
        if session_id in self._p2p_gave_up:
            return
        if session_id in self._p2p_sessions:
            return  # already has a live channel

        attempts = self._p2p_attempts.get(session_id, 0) + 1
        if attempts > P2P_MAX_RETRIES_PER_SESSION:
            self._p2p_gave_up.add(session_id)
            log.warning(
                "p2p: giving up on session %s after %d attempts (%s) — staying on WS",
                session_id, attempts - 1, reason,
            )
            return
        self._p2p_attempts[session_id] = attempts

        browser = self._active_browsers.get(session_id)
        if browser is not None:
            browser._p2p_fallback = False
        self._p2p_last.pop(session_id, None)
        log.warning(
            "p2p: retry %d/%d for session %s (%s)",
            attempts, P2P_MAX_RETRIES_PER_SESSION, session_id, reason,
        )
        self._p2p_ready.clear()
        await self._init_p2p(session_id)

        # _init_p2p gives up after its own DC budget; schedule the next round
        # while the session is still on WS.
        if session_id not in self._p2p_sessions and session_id not in self._p2p_gave_up:
            await asyncio.sleep(P2P_RETRY_COOLDOWN)
            await self._retry_p2p(session_id, "retry-cooldown")

    async def _abandon_sessions(self, reason: str) -> None:
        """End every held rental because it can no longer be commanded.

        Closing normally goes through the relay; here the relay socket is the
        thing that died, so the backend ``POST /api/sessions/:id/end`` (plain
        HTTPS) is used — the rental stops billing even when the socket never
        comes back.
        """
        session_ids = list(self._active_browsers.keys())
        if not session_ids:
            return
        log.warning("giving up on %d session(s) — %s", len(session_ids), reason)

        for session_id in session_ids:
            browser = self._active_browsers.pop(session_id, None)
            if browser is not None:
                # Stop local consumers first: no further command is issued on a
                # session we cannot reach.
                browser._ended_reason = reason
                browser._ended.set()
            self._drop_p2p(session_id)
            self._p2p_attempts.pop(session_id, None)
            self._p2p_gave_up.discard(session_id)
            await self.end_session(session_id, reason=reason)

    async def end_session(self, session_id: str, *, reason: str = "orphan") -> bool:
        """Close a rental through the backend REST route, not the relay.

        Used when the relay socket is gone (or never carried this session in
        the current process) and the rental would otherwise keep the backend
        row open: it bills the host and holds the browser slot until
        ``max_sessions`` or a manual admin end. Plain HTTPS reaches the API
        whether or not the WebSocket ever comes back.

        Returns ``True`` when the API accepted the end.
        """
        import httpx

        url = f"{self.api_url}/api/sessions/{session_id}/end"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient() as http:
                resp = await http.post(url, headers=headers, json={"reason": reason})
                if resp.status_code >= 400:
                    log.warning(
                        "session %s end returned %s", session_id, resp.status_code,
                    )
                    return False
                return True
        except Exception as exc:
            log.warning("session %s end failed: %s", session_id, exc)
            return False

    async def _resume_all_browsers(self) -> None:
        """Re-claim every held session on the current socket.

        Called right after a reconnect. Failures are logged, never raised: a
        session that cannot be reclaimed is gone anyway, and the caller must not
        lose the connection over it.
        """
        for session_id in list(self._active_browsers.keys()):
            fut: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
            self._pending_resumes[session_id] = fut
            try:
                await self._ws_send({"type": "resume", "session_id": session_id})
                await asyncio.wait_for(fut, timeout=15)
                log.info("resumed session %s after reconnect", session_id)
            except Exception as exc:
                self._pending_resumes.pop(session_id, None)
                log.warning("resume after reconnect failed for %s: %s", session_id, exc)

    async def close(self) -> None:
        self._closed = True
        # Close every P2P transport
        for transport in list(self._p2p_sessions.values()):
            try:
                await transport.close()
            except Exception:
                pass
        self._p2p_sessions.clear()
        self._p2p_attempts.clear()
        self._p2p_gave_up.clear()
        for browser in list(self._active_browsers.values()):
            await browser.close()
        self._reject_pending(ConnectionLost("Client closed"))
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        if self._ws:
            await self._ws.close()
        self._ws = None

    async def disconnect(self) -> None:
        """Close the WS without ending active sessions (for resume-pattern)."""
        self._closed = True
        # Close every P2P transport
        for transport in list(self._p2p_sessions.values()):
            try:
                await transport.close()
            except Exception:
                pass
        self._p2p_sessions.clear()
        self._p2p_attempts.clear()
        self._p2p_gave_up.clear()
        self._active_browsers.clear()
        # Reject what is in flight instead of leaving callers hanging forever:
        # a rent/resume/attach waiting on this socket will never be answered
        # now. Callers that want to retry (the daemon's _handle_rent) see
        # ConnectionLost and start a fresh client.
        self._reject_pending(ConnectionLost("Client disconnected"))
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        if self._ws:
            await self._ws.close()
        self._ws = None

    def _reject_pending(self, exc: Exception) -> None:
        """Fail every in-flight rent/resume/attach and clear their pending lists."""
        for pending in list(self._pending_rents):
            if not pending.future.done():
                pending.future.set_exception(exc)
        self._pending_rents.clear()
        for fut in list(self._pending_resumes.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_resumes.clear()
        for fut in list(self._pending_attach.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_attach.clear()

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    async def _resolve_subscription_browser(self, subscription_id: int) -> int:
        """Resolve the currently free browser of a CloudBrowser subscription.

        Mirrors the frontend flow: ``POST /api/sessions {subscription_id}``
        picks a free browser from the subscription's group (backend decides),
        creates a Pending session and returns ``schedule_id``. That schedule is
        then rented over the relay with ``subscription_id`` forwarded, so the
        backend re-uses the Pending session and tags it ``rent_price=0``.

        Raises ``CekiError`` with the backend message on failure (403
        subscription_not_allowed, 409 busy/parallel-limit, …).
        """
        url = f"{self.api_url}/api/sessions"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self._basic_auth:
            import base64
            raw = f"{self._basic_auth[0]}:{self._basic_auth[1]}"
            creds = base64.b64encode(raw.encode()).decode()
            headers["X-Basic-Auth"] = f"Basic {creds}"
        async with httpx.AsyncClient() as http:
            resp = await http.post(
                url, headers=headers,
                json={"subscription_id": int(subscription_id), "mode": "incognito"},
            )
        if resp.status_code not in (200, 201):
            msg = resp.text[:400]
            try:
                body = resp.json()
                if isinstance(body, dict) and body.get("message"):
                    msg = body["message"]
            except Exception:
                pass
            raise CekiError(f"subscription rent failed ({resp.status_code}): {msg}")
        body = resp.json()
        schedule_id = body.get("schedule_id") if isinstance(body, dict) else None
        if not schedule_id:
            raise CekiError(f"subscription rent: backend returned no schedule_id: {body!r}")
        return int(schedule_id)

    async def _ws_send(self, msg: dict[str, Any]) -> None:
        if self._ws is None:
            raise ConnectionLost("no websocket connection")
        await self._ws.send(json.dumps(msg))

    async def _heartbeat_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            if self._closed:
                break
            try:
                await self._ws_send({"type": "ping"})
            except Exception:
                break
            if time.monotonic() - self._last_pong > HEARTBEAT_TIMEOUT:
                log.warning("heartbeat timeout, forcing reconnect")
                if self._ws:
                    await self._ws.close()
                break

    async def _reader_loop(self) -> None:
        if self._stashed_first_frame is not None:
            try:
                msg: dict[str, Any] = json.loads(self._stashed_first_frame)
                self._stashed_first_frame = None
                await self._dispatch(msg)
            except Exception as exc:
                log.error("error dispatching stashed frame: %s", exc)
        while not self._closed:
            try:
                assert self._ws is not None
                raw = await self._ws.recv()
                msg = json.loads(raw)
                await self._dispatch(msg)
            except websockets.exceptions.ConnectionClosedError as exc:
                if exc.rcvd and exc.rcvd.code in (4401, 4403):
                    # Server rejected auth post-handshake
                    self._closed = True
                    reason = exc.rcvd.reason
                    err = AuthFailed(
                        f"ws closed with code {exc.rcvd.code}: {reason}"
                    )
                    for pending in list(self._pending_rents):
                        if not pending.future.done():
                            pending.future.set_exception(err)
                    self._pending_rents.clear()
                    return
                if not self._closed and self.reconnect:
                    asyncio.create_task(self._reconnect_loop())
                else:
                    self._fail_pending(ConnectionLost("connection closed"))
                break
            except (
                websockets.exceptions.ConnectionClosed,
                websockets.exceptions.ConnectionClosedOK,
            ):
                if not self._closed and self.reconnect:
                    asyncio.create_task(self._reconnect_loop())
                else:
                    self._fail_pending(ConnectionLost("connection closed"))
                break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.error("reader error: %s", exc)

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "pong":
            self._last_pong = time.monotonic()
            return
        if mtype == "rent_pending":
            server_event_id = msg.get("event_id")
            schedule_id = msg.get("schedule_id")
            if self._pending_rents and server_event_id:
                # The relay binds the event to a rent: schedule_id (when sent)
                # says WHICH rent, so an out-of-order rent_pending cannot cross
                # two callers' event ids. Without it the oldest unbound pending
                # takes the event — the legacy shape.
                target: _PendingRent | None = None
                if schedule_id is not None:
                    try:
                        sched = int(schedule_id)
                    except (TypeError, ValueError):
                        sched = None
                    if sched is not None:
                        target = next(
                            (p for p in self._pending_rents
                             if p.schedule_id == sched and not p.event_id),
                            None,
                        )
                if target is None:
                    target = next((p for p in self._pending_rents if not p.event_id), None)
                if target is not None:
                    target.event_id = str(server_event_id)
            return
        if mtype == "rent.error":
            code = msg.get("code", "")
            message = msg.get("message", "rent failed")
            eid = msg.get("event_id")
            server_event_id = str(eid) if eid is not None else None
            raw_sched = msg.get("schedule_id")
            schedule_id_err: int | None = None
            if raw_sched is not None:
                try:
                    schedule_id_err = int(raw_sched)
                except (TypeError, ValueError):
                    schedule_id_err = None
            from ._exceptions import ProviderOffline
            if code == "provider_offline":
                exc_to_raise: Exception = ProviderOffline(message)
            else:
                exc_to_raise = CekiError(message)
            # Same attribution as match: event_id, then schedule, then the
            # oldest pending (an early refund sometimes omits the event id).
            idx = _match_pending_rent(
                self._pending_rents, server_event_id or "", schedule_id_err,
            )
            if idx < 0 and self._pending_rents:
                idx = 0
            if idx >= 0:
                pending = self._pending_rents.pop(idx)
                if not pending.future.done():
                    pending.future.set_exception(exc_to_raise)
            return
        if mtype == "match":
            if msg.get("requires_ack"):
                session_id = msg.get("session_id", "")
                try:
                    await self._ws_send({"type": "match_ack", "session_id": session_id})
                except Exception:
                    pass
            server_event_id = str(msg.get("event_id", ""))
            raw_sched = msg.get("schedule_id")
            schedule_id_match: int | None = None
            if raw_sched is not None:
                try:
                    schedule_id_match = int(raw_sched)
                except (TypeError, ValueError):
                    schedule_id_match = None
            idx = _match_pending_rent(self._pending_rents, server_event_id, schedule_id_match)
            matched = False
            if idx >= 0:
                pending = self._pending_rents.pop(idx)
                if not pending.future.done():
                    pending.future.set_result(Match.model_validate(msg))
                    matched = True

            # Initiate P2P WebRTC after successful match
            session_id = msg.get("session_id", "")
            if not matched and session_id and session_id not in self._active_browsers:
                # No rent() call is waiting for this match: it arrived after
                # the caller gave up (90s rent timeout). Hand it to the
                # late-match hook so a billing rental is not left unowned.
                handler = self._on_late_match
                if handler is not None:
                    try:
                        async def _run_late(h=handler, m=msg):
                            try:
                                await h(Match.model_validate(m))
                            except Exception as exc:
                                log.error("late match hook failed: %s", exc)
                        asyncio.create_task(_run_late())
                    except Exception as exc:
                        log.error("late match hook failed: %s", exc)
            if self._p2p_enabled and session_id:
                asyncio.create_task(
                    self._init_p2p(session_id),
                    name=f"p2p_init_{session_id[:8]}",
                )
            return
        if mtype == "attach_ok":
            schedule_id = msg.get("schedule_id")
            if schedule_id is not None:
                schedule_id = int(schedule_id)
                fut = self._pending_attach.pop(schedule_id, None)
                if fut and not fut.done():
                    fut.set_result(Match.model_validate(msg))
            return
        if mtype == "webrtc.offer":
            session_id = msg.get("session_id", "")
            ice_servers = msg.get("ice_servers")
            if ice_servers:
                self._p2p_ice_servers = ice_servers
            if self._p2p_enabled and session_id:
                asyncio.create_task(
                    self._init_p2p_from_offer(session_id, msg),
                    name=f"p2p_offer_{session_id[:8]}",
                )
            return
        if mtype == "webrtc.ice_candidate":
            ice_session = msg.get("session_id", "")
            ice_transport = self.p2p_for(ice_session) if ice_session else None
            if ice_transport is not None:
                asyncio.create_task(
                    ice_transport.add_ice_candidate(msg),
                    name="p2p_ice_candidate",
                )
            return
        if mtype == "webrtc.answer":
            session_id = msg.get("session_id", "")
            sdp = msg.get("sdp", "")
            answer_transport = self.p2p_for(session_id) if session_id else None
            if answer_transport is not None and sdp:
                try:
                    await answer_transport.set_remote_description(sdp, type="answer")
                    log.info("p2p: remote description set for session %s", session_id[:8])
                except Exception as exc:
                    log.warning("p2p: set_remote_description failed: %s", exc)
            return
        if mtype == "resume_ok":
            sid = msg.get("session_id", "")
            fut = self._pending_resumes.pop(sid, None)
            if fut and not fut.done():
                fut.set_result(msg)
            return
        if mtype == "resume_failed":
            sid = msg.get("session_id", "")
            reason = msg.get("reason", "unknown")
            fut = self._pending_resumes.pop(sid, None)
            exc: Exception
            if reason == "not_owner":
                exc = NotOwner(f"session {sid}: not owner")
            elif reason == "expired":
                exc = SessionExpired(f"session {sid}: expired")
            else:
                exc = SessionNotFound(f"session {sid}: {reason}")
            if fut and not fut.done():
                fut.set_exception(exc)
            return
        if mtype == "cdp_response":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            log.debug(
                "WS cdp_response: sid=%s browser=%s active=%s msg_id=%s ok=%s",
                session_id,
                bool(browser),
                list(self._active_browsers.keys()),
                msg.get("id"),
                msg.get("ok"),
            )
            if browser:
                await browser._on_cdp_response(msg)
            return
        if mtype == "cdp_event":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_cdp_event(msg)
            return
        if mtype == "tab_opened":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_tab_opened(msg)
            return
        if mtype in ("session.ended", "session_end", "session_ended"):
            # The relay's session-end message is ``session_ended`` with the id in
            # ``event_id`` (older aliases used ``session_id``).  Accept every form
            # so relay-initiated ends (provider death, admin stop, backend reaper)
            # are never dropped — otherwise the daemon would keep the session and
            # its shared WS alive forever.
            sid = msg.get("session_id") or msg.get("event_id")
            session_id = str(sid) if sid else ""
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_session_ended(msg)
            # Notify the daemon so it can drop the session from its registry and
            # close the shared WS once the last session for this client is gone.
            hook = self._on_session_ended
            if hook is not None:
                try:
                    await hook(session_id)
                except Exception as exc:
                    log.error("session.ended hook failed: %s", exc)
            return
        if mtype == "session.provider_disconnected":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_provider_disconnected(msg)
            return
        if mtype == "session.provider_reconnected":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_provider_reconnected(msg)
            return
        if mtype == "user_events":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser._on_user_events(msg)
            return
        if mtype == "chat.message":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser.chat._on_message(msg.get("payload", msg))
            return
        if mtype == "chat.read":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser.chat._on_read(msg.get("payload", msg))
            return
        if mtype == "chat.send_ack":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                await browser.chat._on_send_ack(msg)
            return
        if mtype == "chat.error":
            session_id = msg.get("session_id", "")
            browser = self._active_browsers.get(session_id)
            if browser:
                asyncio.create_task(browser.chat._on_send_error(msg))
            return
        if mtype == "error":
            sid = msg.get("session_id") or msg.get("event_id")
            session_id = str(sid) if sid else ""
            browser = self._active_browsers.get(session_id) if session_id else None
            if browser is not None and msg.get("code", 0) in (-1011, -1018):
                # Relay reports a session end as ``error -1011/-1018`` (provider
                # death, grace expiry, admin kill). Route through
                # ``_on_error`` first so the terminal reason (e.g.
                # ``heartbeat_timeout`` for -1011) is preserved — calling
                # ``_on_session_ended`` directly would clobber it with a
                # generic ``completed`` when the message has no ``reason``
                # field. Then clean up exactly like ``session_ended`` so the
                # daemon never keeps a dead session.
                await browser._on_error(msg)
                hook = self._on_session_ended
                if hook is not None:
                    try:
                        await hook(session_id)
                    except Exception as exc:
                        log.error("session.ended hook failed: %s", exc)
                return
            if browser is not None:
                await browser._on_error(msg)
            else:
                self._handle_error(msg)
            return

    def _handle_error(self, msg: dict[str, Any]) -> None:
        code = msg.get("code", 0)
        server_event_id = msg.get("event_id")
        msg_text = msg.get("reason") or msg.get("message")
        if code == -1013:
            exc: Exception = RateLimitExceeded(retry_after=float(msg.get("retry_after", 1.0)))
        elif code == -1012:
            exc = InsufficientFunds()
        elif code in (-1011, -1018):
            exc = SessionEnded(reason=msg_text or "ended")
        elif code == -1015:
            from ._exceptions import ProviderOffline
            exc = ProviderOffline(msg_text or "no_providers")
        elif code == -1050:
            exc = CdpUnrecoverable(last_error=msg_text or "cdp_error")
        else:
            exc = CekiError(f"relay error {code}: {msg_text}")

        raw_sched = msg.get("schedule_id")
        schedule_id: int | None = None
        if raw_sched is not None:
            try:
                schedule_id = int(raw_sched)
            except (TypeError, ValueError):
                schedule_id = None
        idx = _match_pending_rent(self._pending_rents, str(server_event_id or ""), schedule_id)
        if idx < 0 and self._pending_rents:
            # Early error before rent_pending (e.g. -1014 rent failed, -1013
            # rate limit): the oldest pending is the best guess.
            idx = 0
        if idx >= 0:
            pending = self._pending_rents.pop(idx)
            if not pending.future.done():
                pending.future.set_exception(exc)
                return

        log.error("unhandled relay error: %s", msg)

    def _fail_pending(self, exc: Exception) -> None:
        self._reject_pending(exc)

    async def _reconnect_loop(self) -> None:
        for attempt in range(MAX_RECONNECT_ATTEMPTS):
            delay = BACKOFF_STEPS[min(attempt, len(BACKOFF_STEPS) - 1)]
            log.info("reconnect attempt %d in %ds", attempt + 1, delay)
            await asyncio.sleep(delay)
            try:
                self._ws = await websockets.connect(
                    self.relay_url,
                    subprotocols=[f"bearer.{self.api_key}"],  # type: ignore[arg-type,list-item]
                    extra_headers=self._ws_extra_headers(),
                    open_timeout=20,
                )
                self._last_pong = time.monotonic()
                self._heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(), name="heartbeat"
                )
                self._reader_task = asyncio.create_task(self._reader_loop(), name="reader")
                log.info("reconnected successfully")
                # Reclaim every session this client still holds. A fresh socket
                # is a NEW connection on the relay: the old one was reaped from
                # the renter registry on close, so without a resume the session
                # stays ACTIVE with nobody able to receive its cdp_responses —
                # commands keep going out, answers go nowhere, every call times
                # out although the provider is healthy. Resuming restores the
                # address before the grace timer expires.
                await self._resume_all_browsers()
                # The P2P transport died with the socket (its DataChannel was
                # bound to the old signaling exchange). Rebuild it per session
                # and re-arm the WS fallback, or every rental stays degraded on
                # the WS path for the rest of its life.
                self._resume_p2p_after_reconnect()
                return
            except Exception as exc:
                log.warning("reconnect attempt %d failed: %s", attempt + 1, exc)

        log.error("max reconnect attempts reached")
        # No socket means no signaling, hence no P2P handshake either: nothing
        # can command these rentals any more. They bill by the minute, so end
        # them over the backend HTTP API instead of leaving them running until
        # somebody notices.
        await self._abandon_sessions("reconnect_exhausted")
        self._fail_pending(ConnectionLost("max reconnect attempts reached"))

    # ──────────────────────────────────────────────────────────────────────────
    # P2P WebRTC transport
    # ──────────────────────────────────────────────────────────────────────────

    async def _init_p2p(self, session_id: str) -> None:
        """Initialize P2P WebRTC transport after a successful match.

        Creates a ``WebRTCTransport``, wires ICE candidate callback to send
        via WS signaling, creates an offer, and sends ``webrtc.offer``.

        Mirrors the front flow in ``useWebRTCP2P.js createAndSendOffer``.
        """
        async with self._p2p_init_lock:
            # Per session: another rental's live channel must not cancel this one.
            if session_id in self._p2p_sessions:
                existing = self._p2p_sessions[session_id]
                if existing.cmd_dc_open or existing.is_connected:
                    return  # genuinely live for this session
                self._p2p_sessions.pop(session_id, None)
                try:
                    await existing.close()
                except Exception:
                    pass

            # Merge discovered ICE servers with constructor defaults/environment
            ice_servers = self._p2p_ice_servers or [
                {"urls": "stun:stun.l.google.com:19302"}
            ]

            transport = WebRTCTransport(
                ice_servers=ice_servers,
                ice_transport_policy=os.environ.get("CEKI_ICE_TRANSPORT_POLICY"),
            )

            # Wire ICE candidate callback → WS signaling
            async def _on_ice(candidate: dict[str, Any]) -> None:
                payload = {
                    "type": "webrtc.ice_candidate",
                    "session_id": session_id,
                    "candidate": candidate.get("candidate", ""),
                    "sdp_mid": candidate.get("sdp_mid"),
                    "sdp_mline_index": candidate.get("sdp_mline_index", 0),
                    "fingerprint": transport.extract_fingerprint() or "",
                }
                try:
                    await self._ws_send(payload)
                except Exception as exc:
                    log.warning("p2p: failed to send ICE candidate: %s", exc)

            transport.on_ice_candidate = _on_ice

            # Wire CDP message callback → route to active browser
            async def _on_cdp(msg: dict[str, Any]) -> None:
                cmd_id = msg.get("id")
                method = msg.get("method", "")
                session_id_dc = msg.get("session_id", session_id)
                browser = self._active_browsers.get(session_id_dc)
                if browser:
                    if cmd_id is not None:
                        await browser._on_cdp_response(msg)
                    elif method:
                        await browser._on_cdp_event(msg)

            transport.on_cdp_message = _on_cdp

            # Wire capture-data callback → route capture frames to the active
            # browser. video-frame messages arrive on the ceki-capture DC (the
            # extension intercepts Page.startScreencast and streams frames via
            # capture-bridge) rather than as CDP screencastFrame events.
            async def _on_capture(msg: dict[str, Any]) -> None:
                browser = self._active_browsers.get(session_id)
                if browser:
                    await browser._on_capture_data(msg)

            transport.on_capture_data = _on_capture

            # Wire connection state callback for lifecycle monitoring
            async def _on_conn_state(state: str) -> None:
                log.info("p2p: connection state -> %s", state)
                if self._closed:
                    return
                if state == "failed":
                    log.warning("p2p: WebRTC connection failed — will use WS fallback")
                    if self._p2p_sessions.get(session_id) is transport:
                        self._p2p_sessions.pop(session_id, None)
                    try:
                        await transport.close()
                    except Exception:
                        pass
                    # The channel died mid-rent: retry it (bounded) instead of
                    # living on the WS path for the rest of the rental.
                    asyncio.create_task(
                        self._retry_p2p(session_id, "dc-failed"),
                        name=f"p2p_retry_{session_id[:8]}",
                    )

            transport.on_connection_state = _on_conn_state

            # Wire data channel state callback for lifecycle monitoring
            async def _on_dc_state(state: str) -> None:
                log.info("p2p: ceki-cmd DC state -> %s", state)

            transport.on_data_channel_state = _on_dc_state

            self._p2p_last[session_id] = transport
            self._p2p_sessions[session_id] = transport

        try:
            offer_sdp = await transport.create_offer()
            fingerprint = transport.extract_fingerprint() or ""

            log.info(
                "p2p: sending webrtc.offer session_id=%s sdp_len=%d fingerprint=%s",
                session_id[:8],
                len(offer_sdp),
                fingerprint[:16] if fingerprint else "none",
            )

            await self._ws_send({
                "type": "webrtc.offer",
                "session_id": session_id,
                "sdp": offer_sdp,
                "fingerprint": fingerprint,
            })
        except Exception as exc:
            log.error("p2p: failed to create/send offer: %s", exc)
            self._drop_p2p(session_id)
            return

        # Wait for DC to open after offer is sent (DC was created inside create_offer).
        # Signal _p2p_ready only when DC is actually usable — rent() waits on this
        # and Browser.send() skips the 30s wait_dc_open() timeout for the first CDP.
        try:
            await asyncio.wait_for(transport.wait_dc_open(), timeout=35.0)
            self._p2p_ready.set()
            self._p2p_attempts.pop(session_id, None)
        except asyncio.TimeoutError:
            log.warning("p2p: DC not open within 35s — P2P disabled, WS fallback")
            if self._p2p_sessions.get(session_id) is transport:
                self._p2p_sessions.pop(session_id, None)
            await transport.close()

    async def _init_p2p_from_offer(
        self, session_id: str, msg: dict[str, Any],
    ) -> None:
        """Initialize P2P from an incoming webrtc.offer (host-initiated).

        Used in the agent-attach flow where the extension (host) creates the
        offer and sends it via the relay. This method creates a
        ``WebRTCTransport``, sets the remote description from the offer,
        creates an answer, and sends the answer back.
        """
        async with self._p2p_init_lock:
            # Per session: a handshake for another rental must not swallow this.
            if session_id in self._p2p_sessions:
                return  # already initialized

            ice_servers = self._p2p_ice_servers or msg.get("ice_servers") or [
                {"urls": "stun:stun.l.google.com:19302"},
            ]

            transport = WebRTCTransport(
                ice_servers=ice_servers,
                ice_transport_policy=os.environ.get("CEKI_ICE_TRANSPORT_POLICY"),
            )

            # Wire ICE candidate callback → WS signaling
            async def _on_ice(candidate: dict[str, Any]) -> None:
                payload = {
                    "type": "webrtc.ice_candidate",
                    "session_id": session_id,
                    "candidate": candidate.get("candidate", ""),
                    "sdp_mid": candidate.get("sdp_mid"),
                    "sdp_mline_index": candidate.get("sdp_mline_index", 0),
                    "fingerprint": transport.extract_fingerprint() or "",
                }
                try:
                    await self._ws_send(payload)
                except Exception as exc:
                    log.warning("p2p: failed to send ICE candidate: %s", exc)

            transport.on_ice_candidate = _on_ice

            # Wire CDP message callback → route to active browser
            async def _on_cdp(msg_inner: dict[str, Any]) -> None:
                cmd_id = msg_inner.get("id")
                method = msg_inner.get("method", "")
                browser = self._active_browsers.get(session_id)
                if browser:
                    if cmd_id is not None:
                        await browser._on_cdp_response(msg_inner)
                    elif method:
                        await browser._on_cdp_event(msg_inner)

            transport.on_cdp_message = _on_cdp

            # Wire capture-data callback → route capture frames to the active
            # browser (same as _init_p2p — video-frame arrives on ceki-capture DC).
            async def _on_capture(msg_inner: dict[str, Any]) -> None:
                browser = self._active_browsers.get(session_id)
                if browser:
                    await browser._on_capture_data(msg_inner)

            transport.on_capture_data = _on_capture

            # Wire connection state callback
            async def _on_conn_state(state: str) -> None:
                log.info("p2p: connection state -> %s", state)
                if self._closed:
                    return
                if state == "failed":
                    log.warning("p2p: WebRTC connection failed — will use WS fallback")
                    if self._p2p_sessions.get(session_id) is transport:
                        self._p2p_sessions.pop(session_id, None)
                    try:
                        await transport.close()
                    except Exception:
                        pass
                    # The channel died mid-rent: retry it (bounded) instead of
                    # living on the WS path for the rest of the rental.
                    asyncio.create_task(
                        self._retry_p2p(session_id, "dc-failed"),
                        name=f"p2p_retry_{session_id[:8]}",
                    )

            transport.on_connection_state = _on_conn_state

            async def _on_dc_state(state: str) -> None:
                log.info("p2p: ceki-cmd DC state -> %s", state)

            transport.on_data_channel_state = _on_dc_state

            self._p2p_last[session_id] = transport
            self._p2p_sessions[session_id] = transport

        try:
            sdp = msg.get("sdp", "")
            answer_sdp = await transport.create_answer(sdp)
            fingerprint = transport.extract_fingerprint() or ""

            log.info(
                "p2p: sending webrtc.answer session_id=%s sdp_len=%d fingerprint=%s",
                session_id[:8],
                len(answer_sdp),
                fingerprint[:16] if fingerprint else "none",
            )

            await self._ws_send({
                "type": "webrtc.answer",
                "session_id": session_id,
                "sdp": answer_sdp,
                "fingerprint": fingerprint,
            })
        except Exception as exc:
            log.error("p2p: failed to handle incoming offer: %s", exc)
            self._drop_p2p(session_id)
            return

        # Wait for DC to open after answer was sent (DC was created inside create_answer).
        try:
            await asyncio.wait_for(transport.wait_dc_open(), timeout=35.0)
            self._p2p_ready.set()
            self._p2p_attempts.pop(session_id, None)
        except asyncio.TimeoutError:
            log.warning("p2p: DC not open within 35s — P2P disabled, WS fallback")
            if self._p2p_sessions.get(session_id) is transport:
                self._p2p_sessions.pop(session_id, None)
            await transport.close()

    async def _signal_shutdown(self, sig) -> None:
        """Cleanup on SIGINT/SIGTERM — close all browsers + disconnect."""
        log.warning(
            "received signal %s, shutting down",
            sig.name if hasattr(sig, 'name') else sig,
        )
        await self.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
