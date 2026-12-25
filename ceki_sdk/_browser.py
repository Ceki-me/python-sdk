from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, Literal, cast

import httpx

from .humanize import Humanizer, HumanProfile

if TYPE_CHECKING:
    from ._client import Client
from . import _holders
from ._captcha import CaptchaResult
from ._captcha_solver import SolvedCaptcha
from ._exceptions import (
    CaptchaTimeoutError,
    CdpUnrecoverable,
    InsufficientFunds,
    ProviderDisconnected,
    RateLimitExceeded,
    SessionEnded,
)
from ._models import Match, ProxyConfig, Snapshot

log = logging.getLogger(__name__)

# Optional dependency: zerodom's deterministic DOM→interaction-graph parser.
# Imported lazily so the rest of the SDK works without it; `page()`/`act()`
# raise a clear error when it is missing.
try:  # pragma: no cover - import guard
    from zerodom.parser import InteractionGraph  # type: ignore[no-redef]
    from zerodom.parser import parse_html as _parse_html
    _ZERODOM_AVAILABLE = True
except Exception:  # pragma: no cover - import guard
    _parse_html = None  # type: ignore[assignment]
    InteractionGraph = None  # type: ignore[assignment,misc]
    _ZERODOM_AVAILABLE = False

mimetypes.init()
for _ext, _mime in {".avif": "image/avif", ".webm": "video/webm", ".woff2": "font/woff2"}.items():
    if not mimetypes.guess_type(f"x{_ext}")[0]:
        mimetypes.add_type(_mime, _ext)

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]
TabOpenedCallback = Callable[[str], Awaitable[None]]
SimpleCallback = Callable[[], Awaitable[None]]
UserEventCallback = Callable[[list[dict[str, Any]]], Awaitable[None]]
CaptureFrameCallback = Callable[[dict[str, Any]], Awaitable[None]]

_ERROR_TERMINAL = {-1011, -1012, -1015, -1018}

# task 4109 — anti-detect branching for Browser.type().
# When both gates pass, a long text-with-selector call routes through the
# real system-clipboard Ctrl+V path (from task 4098) instead of the per-key
# Ceki.typeText path. Perfect per-key rhythm on a long string is a classic
# bot signal; a paste event with inputType=insertFromPaste looks like the
# normal "user pasted from clipboard" behavior. Named constants live here
# (not inside the method) so tests can pin them and future tuning does not
# leave magic numbers in two places.
TYPE_PASTE_MIN_CHARS = 500
TYPE_PASTE_PROBABILITY = 0.625


def _resolve_human(human) -> Humanizer | None:
    if os.environ.get("CEKI_HUMAN_DISABLE", "").lower() in ("1", "true", "yes"):
        return None
    if human is None:
        return None
    if isinstance(human, HumanProfile):
        return Humanizer(human)
    if isinstance(human, dict):
        return Humanizer(HumanProfile.from_dict(human))
    if isinstance(human, (str, Path)):
        s = str(human)
        if s in ("natural", "careful"):
            return Humanizer(HumanProfile.load_preset(s))
        return Humanizer(HumanProfile.load(s))
    raise ValueError(f"Invalid human profile: {human!r}")


def _unwrap_evaluate(resp: dict | None) -> dict:
    """Unwrap a ``Runtime.evaluate`` reply to its ``{value, exceptionDetails}`` body.

    Deployed extension versions differ in what they put on the wire: the plain
    CDP shape (``{"result": {"value": ...}}``) and a P2P DataChannel variant that
    wraps the SW response one level deeper
    (``{"result": {"result": {"value": ...}}}``). Reading only the first form
    silently yields ``None`` on the second — the bug that made a failed
    navigation indistinguishable from a successful one.
    """
    if not isinstance(resp, dict):
        return {}
    first = resp.get("result")
    # No `result` key at all: some extension paths already hand back the body.
    if not isinstance(first, dict):
        return resp
    nested = first.get("result")
    if isinstance(nested, dict):
        return nested
    return first


def _unwrap_screenshot_data(resp: Any) -> str:
    """Extract the base64 screenshot payload from a captureScreenshot response.

    Handles every envelope the deployed extensions put on the wire: the flat
    ``{"data": ...}``, ``{"result": {"data": ...}}`` and the P2P DataChannel
    variant that nests one level deeper (``{"result": {"result": {"data"}}}``).
    Going through :func:`_unwrap_evaluate` keeps this in step with every other
    CDP reader, so a screenshot can never silently degrade to empty bytes.
    """
    if not isinstance(resp, dict):
        return ""
    data = _unwrap_evaluate(resp).get("data")
    return data if isinstance(data, str) else ""


class Browser:
    def __init__(self, client: "Client", match: Match, *, human="natural") -> None:
        self._client = client
        self._match = match
        self._cdp_counter = 0
        self._pending_cdp: dict[int, asyncio.Future[Any]] = {}
        self._event_callbacks: list[EventCallback] = []
        self._tab_opened_callbacks: list[TabOpenedCallback] = []
        self._provider_disconnected_callbacks: list[SimpleCallback] = []
        self._provider_reconnected_callbacks: list[SimpleCallback] = []
        self._user_event_callbacks: list[UserEventCallback] = []
        self._capture_frame_callbacks: list[CaptureFrameCallback] = []
        self._download_callbacks: list[Callable[[dict[str, Any]], Awaitable[None]]] = []
        self._ended = asyncio.Event()
        self._ended_reason: str | None = None

        from ._chat import BrowserChat
        from ._profile import BrowserProfile
        from ._vault import BrowserVault

        self.chat = BrowserChat(self)
        self.profile = BrowserProfile(self)
        self.vault = BrowserVault(self)

        # Bound vault session id — set when the browser was rented with
        # vault=<id> or restored from one (BrowserVault.restore). BrowserVault.save
        # PUTs onto this id on overwrite=True.
        self._vault_session_id: int | None = None

        env_profile = os.environ.get("CEKI_HUMAN_PROFILE")
        env_path = os.environ.get("CEKI_HUMAN_PROFILE_PATH")
        if human == "natural" and env_profile:
            human = env_profile
        elif human == "natural" and env_path:
            human = env_path
        self._humanizer = _resolve_human(human)
        self._last_pointer: tuple[int, int] | None = None
        self._last_seen_ts: str | None = None

        # P2P seamless fallback — once DC fails, stay on WS for this session
        self._p2p_fallback: bool = False

    @property
    def session_id(self) -> str:
        return self._match.session_id

    @property
    def browser_id(self) -> int:
        return self._match.schedule_id

    @property
    def schedule_id(self) -> int:
        return self._match.schedule_id

    @property
    def chat_topic_id(self) -> str | None:
        return self._match.chat_topic_id

    @property
    def browser_info(self) -> dict[str, Any]:
        return self._match.browser_info

    @property
    def provider_user_id(self) -> int | None:
        return self._match.provider_user_id

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def send(self, cdp: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        if self._ended.is_set():
            raise SessionEnded(self._ended_reason or "ended")
        cdp_id = self._cdp_counter
        self._cdp_counter += 1
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        p2p = self._client.p2p_for(self.session_id)
        using_dc = p2p is not None
        # Tag the future so _on_cdp_response knows which transport
        # the response is expected on. When sent via DC, the WS relay
        # echoes a cdp_response that arrives first but has empty result
        # for large payloads (screenshot). Skip the WS echo and wait
        # for the DC response with full data.
        fut._cdp_transport = 'dc' if using_dc else 'ws'  # type: ignore[attr-defined]
        self._pending_cdp[cdp_id] = fut
        try:
            if using_dc and not self._p2p_fallback:
                # P2P path (preferred): wait for DC readiness then send CDP over DC.
                # The wait prevents a startup race where CDP goes over WS before the
                # DataChannel opens, congesting WS and starving the heartbeat ping.
                #
                # TimeoutError (DC still negotiating): WS for this one command, next
                # retries P2P — _p2p_fallback NOT set, so first CDP after DC opens
                # goes via P2P automatically.
                #
                # ConnectionError/OSError (DC broken): permanent WS fallback via
                # _p2p_fallback to avoid 30s wait on every subsequent command.
                try:
                    # Short grace for the DC to open (ice gathering can take a
                    # second), then hard-fall back to WS for this session.
                    await asyncio.wait_for(p2p.wait_dc_open(), timeout=3.0)
                    await p2p.send_cdp({
                        "session_id": self.session_id,
                        "id": cdp_id,
                        "method": cdp["method"],
                        "params": cdp.get("params", {}),
                    })
                except asyncio.TimeoutError:
                    # DC never opened (relay/extension never completed the
                    # signaling). Fall back to WS for good on THIS browser —
                    # otherwise every subsequent send() re-pays the 30s
                    # wait_dc_open() stall (test .send(timeout=5) would
                    # always time out).
                    log.warning(
                        "cdp: P2P DC not ready within 30s — permanent WS fallback for this session",
                    )
                    self._p2p_fallback = True
                    fut._cdp_transport = 'ws'  # type: ignore[attr-defined]
                    log.debug(
                        "cdp: WS fallback sending cmd %d session=%s method=%s",
                        cdp_id, self.session_id, cdp["method"],
                    )
                    await self._client._ws_send(
                        {
                            "type": "cdp",
                            "session_id": self.session_id,
                            "id": cdp_id,
                            "method": cdp["method"],
                            "params": cdp.get("params", {}),
                        }
                    )
                except (ConnectionError, OSError, Exception) as exc:
                    log.warning(
                        "cdp: P2P DC send failed for cmd %d: %s — fallback to WS",
                        cdp_id, exc,
                    )
                    self._p2p_fallback = True
                    fut._cdp_transport = 'ws'  # type: ignore[attr-defined]
                    await self._client._ws_send(
                        {
                            "type": "cdp",
                            "session_id": self.session_id,
                            "id": cdp_id,
                            "method": cdp["method"],
                            "params": cdp.get("params", {}),
                        }
                    )
            else:
                # WS path (fallback — used before P2P connects, when forced off,
                # or after a DC failure for this session)
                fut._cdp_transport = 'ws'  # type: ignore[attr-defined]
                await self._client._ws_send(
                    {
                        "type": "cdp",
                        "session_id": self.session_id,
                        "id": cdp_id,
                        "method": cdp["method"],
                        "params": cdp.get("params", {}),
                    }
                )
            t0 = time.monotonic()
            result = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
            log.debug("cdp: cmd %d resolved in %.1fs", cdp_id, time.monotonic() - t0)
            return result
        finally:
            popped = self._pending_cdp.pop(cdp_id, None)
            if popped is not None and not popped.done():
                log.debug("cdp: cmd %d future still pending when popped from _pending_cdp!", cdp_id)

    def on_event(self, callback: EventCallback) -> None:
        self._event_callbacks.append(callback)

    def on_tab_opened(self, callback: TabOpenedCallback) -> None:
        self._tab_opened_callbacks.append(callback)

    def on_provider_disconnected(self, callback: SimpleCallback) -> None:
        self._provider_disconnected_callbacks.append(callback)

    def on_provider_reconnected(self, callback: SimpleCallback) -> None:
        self._provider_reconnected_callbacks.append(callback)

    def on_user_event(self, callback: UserEventCallback) -> None:
        self._user_event_callbacks.append(callback)

    def on_capture_frame(self, callback: CaptureFrameCallback) -> None:
        """Register a callback that receives screencast video frames.

        Frames arrive on the P2P ``ceki-capture`` data channel — the extension
        intercepts ``Page.startScreencast`` and streams frames there via its
        capture bridge instead of emitting CDP ``Page.screencastFrame`` events.
        Each callback is invoked with the raw capture frame dict::

            {"type": "video-frame", "data": "<base64 jpeg>",
             "width": ..., "height": ..., "timestamp": ...}

        Frames that exceed the chunk threshold arrive as ``capture-chunk``
        fragments and are reassembled transparently before delivery.
        """
        self._capture_frame_callbacks.append(callback)

    async def start_screencast(self, **params: Any) -> dict[str, Any]:
        """Start streaming video frames to :meth:`on_capture_frame` callbacks.

        Sends ``Page.startScreencast`` (intercepted by the extension and served
        by its capture bridge). Supported params mirror CDP::

            maxWidth, maxHeight, quality, everyNthFrame, maxFrameRate

        Frames arrive asynchronously on the capture data channel and are
        delivered to every registered callback.
        """
        return await self.send({"method": "Page.startScreencast", "params": params})

    async def stop_screencast(self) -> dict[str, Any]:
        """Stop the screencast stream (sends ``Page.stopScreencast``)."""
        return await self.send({"method": "Page.stopScreencast"})

    def on_download(self, callback: EventCallback) -> None:
        """Register a callback for download events (download-meta / download-chunk)."""
        self._download_callbacks.append(callback)

    async def switch_tab(self) -> None:
        await self._client._ws_send({"type": "switch_tab", "session_id": self.session_id})

    async def configure(
        self,
        *,
        masking_mode: str | None = None,
        proxy: ProxyConfig | dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        payload: dict[str, Any] = {"type": "session.configure", "session_id": self.session_id}
        if masking_mode is not None:
            payload["masking_mode"] = masking_mode
        # Route the rental through an outbound proxy (applied by the extension
        # via chrome.proxy.settings, scoped to the incognito window). Set it
        # BEFORE the first navigation — see ProxyConfig docs. None leaves the
        # current route untouched (matches the JS SDK contract).
        if proxy is not None:
            payload["proxy"] = proxy.model_dump() if isinstance(proxy, ProxyConfig) else proxy
        payload.update(kwargs)
        await self._client._ws_send(payload)

    async def close(self, *, timeout: float = 10.0) -> None:
        if self._ended.is_set():
            return
        try:
            await self._client._ws_send(
                {"type": "session.end", "session_id": self.session_id, "reason": "user_stop"}
            )
            await asyncio.wait_for(self._ended.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            for fut in self._pending_cdp.values():
                if not fut.done():
                    fut.cancel()
            self._pending_cdp.clear()
            self._ended.set()
            self._ended_reason = "user_stop"
        finally:
            self._client._active_browsers.pop(self.session_id, None)
            _holders.release(self.session_id)

    async def release(self, *, timeout: float = 10.0) -> None:
        """Alias for :meth:`close` — завершить аренду браузера."""
        await self.close(timeout=timeout)

    async def wait_until_ended(self) -> str:
        await self._ended.wait()
        return self._ended_reason or "unknown"

    # ──────────────────────────────────────────────────────────────────────────
    # High-level browser actions (with optional human-like timing)
    # ──────────────────────────────────────────────────────────────────────────

    def _humanize_for_call(self, human: bool | None) -> "Humanizer | None":
        # task 427 — per-call kill-switch. human=False bypasses humanizer
        # (timings) AND tells the extension to skip mouse-jitter via the
        # `_ceki_raw` param marker (see cdp.ts in ceki-browser-extension).
        # human=None → use session default (env / constructor). human=True
        # forces humanizer even if global env disabled it (corner case;
        # respects None humanizer if no profile).
        if human is False:
            return None
        return self._humanizer

    async def navigate(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        human: bool | None = None,
        content: bool = True,
        viewport_only: bool = False,
        solve_challenge: bool = False,
    ) -> dict:
        """Navigate the active tab, then return the page body as a zerodom graph.

        ``Page.navigate`` only *starts* a navigation, so the raw HTML read right
        after it is either the previous document or a half-built one. Waiting for
        the new document and handing it to the same parser :meth:`page` uses
        means a caller gets the page's actionable content in one call — no
        second round trip, and no raw ``<html>/<head>`` boilerplate in the
        result. Shape is identical to :meth:`page`: ``nodes`` + ``compact``,
        plus ``url``/``frameId`` from the navigation itself.

        ``ok`` reports whether the navigation actually landed: ``Page.navigate``
        can fail with ``errorText`` (``net::ERR_NAME_NOT_RESOLVED``) while still
        resolving, and a failed navigation leaves the tab on
        ``chrome-error://chromewebdata/``. Both are checked, so ``ok: False``
        always means the requested page did not load. ``url`` is the document's
        real ``location.href`` after redirects, not the URL that was asked for —
        a ``http://wikipedia.org/`` request lands on
        ``https://www.wikipedia.org/``, and downstream parsing depends on
        knowing which one the graph describes.

        Args:
            url: Target URL.
            timeout: CDP timeout in seconds.
            human: Per-call humanization switch (``None`` = session default).
            content: Parse the loaded page into the graph (default). ``False``
                returns only the navigation result and skips the parse — handy
                when several navigations run in a row.
            viewport_only: Drop graph nodes outside the viewport.
            solve_challenge: Opt in to Cloudflare interstitial handling
                (default ``False``). When on, the page is classified after
                load; a challenge is clicked through and re-checked before the
                graph is parsed and the result carries ``challenge_solved:
                True``. Hard refusals raise :class:`CloudflareChallengeError`.
                With the default off, no extra CDP commands are sent.

        Returns:
            ``{"ok": True, "url": ..., "frameId": ..., "nodes": [...],
            "compact": "...", "hidden_fields": [...]}``. If zerodom is missing
            the navigation still succeeds and the result carries a ``warning``
            instead of ``nodes``/``compact``.

        Note:
            Keys from the raw ``Page.navigate`` reply (``frameId``,
            ``errorText``) keep their CDP spelling, as before — this method used
            to return that reply verbatim.
        """
        h = self._humanize_for_call(human)
        if h:
            await h.before("navigate")
        result = await self.send(
            {"method": "Page.navigate", "params": {"url": url}}, timeout=timeout,
        )
        if h:
            await h.after("navigate")

        # The P2P DataChannel path nests the SW reply one level deeper here too.
        result = _unwrap_evaluate(result if isinstance(result, dict) else {})
        nav: dict[str, Any] = {
            "ok": not result.get("errorText"),
            "frameId": result.get("frameId"),
        }
        if result.get("errorText"):
            nav["errorText"] = result["errorText"]

        # content=False buys the old cheap round trip — no load wait, no parse.
        if not content:
            nav["url"] = result.get("url") or url
            return nav

        # The tab's real location, after redirects. Chrome leaves it on
        # chrome-error://chromewebdata/ when the navigation failed.
        await self._wait_for_load()
        landed_url = await _current_location(self, timeout=timeout)
        is_error_page = landed_url.startswith("chrome-error://")
        if is_error_page:
            nav["ok"] = False

        nav["url"] = landed_url or result.get("url") or url
        if is_error_page:
            return nav

        # Opt-in Cloudflare handling: nothing below runs unless explicitly
        # asked, so the default path makes zero extra CDP calls.
        if solve_challenge:
            if await self._resolve_challenge(timeout):
                nav["challenge_solved"] = True

        try:
            graph = await self._graph_payload(
                url=nav["url"], viewport_only=viewport_only, timeout=timeout,
            )
            # nav must win: it carries the live location.href, while the graph's
            # url is whatever was passed in for the parse header.
            return {**graph, **nav}
        except Exception as exc:
            # The page did load — a missing optional dependency or a page that
            # blanks its body must never turn a successful navigation into an error.
            return {**nav, "warning": str(exc)}

    async def _resolve_challenge(self, timeout: float) -> bool:
        """Classify the loaded page and, when it is a Cloudflare challenge,
        click through it and re-check.

        ``blocked`` and ``unknown`` pages raise
        :class:`CloudflareChallengeError` with the matching ``kind``. Returns
        True when a challenge was solved, False when the page was already ok.
        """
        from ._challenge import _now, classify_page
        from ._challenge import solve_challenge as solve_page
        from ._exceptions import CloudflareChallengeError

        classified = await classify_page(self, timeout=min(timeout, 15.0))
        if classified["state"] == "blocked":
            raise CloudflareChallengeError(classified.get("kind") or "ip")
        if classified["state"] == "unknown":
            raise CloudflareChallengeError("unknown")
        if classified["state"] == "ok":
            return False

        # The caller's timeout doubles as the solve budget: a small one must
        # bound the click-through, not be stretched out.
        deadline = _now() + timeout
        solved = await solve_page(self, deadline)
        if not solved:
            raise CloudflareChallengeError("unknown", "cloudflare challenge not solved")
        # The challenge resolves into a fresh document; wait for it to settle
        # before parsing, otherwise the DOM is still the challenge shell.
        await self._wait_for_load()

        # solve_challenge reports success as soon as the page stops looking
        # like a challenge — a challenge that reloads into *another* challenge
        # passes that check. Re-classify so an interstitial is never returned
        # as content.
        classified = await classify_page(self, timeout=min(timeout, 15.0))
        if classified["state"] == "blocked":
            raise CloudflareChallengeError(
                classified.get("kind") or "ip",
                "blocked by Cloudflare after solving",
            )
        if classified["state"] == "unknown":
            raise CloudflareChallengeError("unknown", "page state unreadable after solving")
        if classified["state"] == "challenge":
            raise CloudflareChallengeError(
                "unknown", "cloudflare challenge still present after solving",
            )
        return True

    async def solve_challenge(self, *, timeout: float = 25.0) -> dict:
        """Try to clear a Cloudflare interstitial on the current page, without
        navigating.

        Returns ``{"solved": True}`` once the page reads back clean;
        ``blocked`` refusals come back as
        ``{"solved": False, "kind": "ip"|"geo"|"verification"}`` instead of
        raising, so a caller can inspect the refusal. ``timeout`` is the total
        click-through budget in seconds (default 25).
        """
        from ._challenge import _now, classify_page
        from ._challenge import solve_challenge as solve_page

        classified = await classify_page(self, timeout=min(timeout, 15.0))
        if classified["state"] == "blocked":
            return {"solved": False, "kind": classified.get("kind") or "ip"}
        if classified["state"] == "unknown":
            return {"solved": False, "kind": "unknown"}
        if classified["state"] == "ok":
            return {"solved": True}

        deadline = _now() + timeout
        solved = await solve_page(self, deadline)
        if not solved:
            return {"solved": False, "kind": "unknown"}
        after = await classify_page(self, timeout=min(timeout, 15.0))
        if after["state"] == "ok":
            return {"solved": True}
        return {"solved": False, "kind": after.get("kind") or "unknown"}

    async def _wait_for_load(self, *, max_wait: float = 15.0) -> None:
        """Wait for the document started by ``Page.navigate`` to finish loading.

        ``Page.navigate`` returns as soon as Chrome accepts the navigation, and a
        read at that moment can still see the *previous* document as
        ``complete``. So a ``complete`` reading only counts once we have either
        observed a non-complete state (the new document started) or seen it three
        polls in a row (~450 ms of stability) — which covers both slow and
        instant loads. Pages that never fire ``load`` (long-poll, SPA with a
        hanging request) just hit the cap; the graph is best-effort either way.

        The poll interval backs off from 150 ms to 500 ms: every poll is one
        relay CDP command, and a flat 150 ms over the full 15 s would spend ~100
        of the 500-per-minute command budget on a page that may never finish
        loading.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait
        saw_loading = False
        stable_complete = 0
        interval = 0.15
        while loop.time() < deadline:
            await asyncio.sleep(interval)
            interval = min(interval * 1.4, 0.5)
            try:
                value = await self._evaluate_value(
                    "(function(){return {rs:document.readyState};})()", timeout=5.0,
                )
            except Exception:
                # Execution context destroyed mid-navigation — the new document
                # is on its way, which is exactly the "loading" signal we want.
                saw_loading = True
                continue
            if not isinstance(value, dict) or value.get("rs") != "complete":
                saw_loading = True
                stable_complete = 0
                continue
            if saw_loading:
                return
            stable_complete += 1
            if stable_complete >= 3:
                return

    async def _evaluate_value(self, expression: str, *, timeout: float = 30.0) -> Any:
        """``Runtime.evaluate`` → the JS value (no CDP envelope), for small probes."""
        resp = await self.send(
            {
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True},
            },
            timeout=timeout,
        )
        return _unwrap_evaluate(resp).get("value")

    async def _graph_payload(
        self,
        *,
        url: str | None = None,
        viewport_only: bool = False,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Live page → zerodom graph payload (``nodes``, ``compact``, url).

        Shared by :meth:`page` and :meth:`navigate` so both return the exact same
        shape. Raises if zerodom is missing or the page has no HTML.
        """
        if not _ZERODOM_AVAILABLE:  # pragma: no cover - env dependent
            raise RuntimeError(
                "page() requires the optional dependency `zerodom`: "
                "pip install zerodom"
            )
        html = await self._outer_html(timeout=timeout)
        graph = _parse_html(html, url=url or "about:blank", viewport_only=viewport_only)
        compact = graph.to_compact_text()

        # Full node list + metadata come from to_json() in zerodom 0.1.5
        # (ref_map() is just {id: selector}). Parse defensively so a schema
        # drift in zerodom can't break the whole method.
        nodes: list[dict[str, Any]] = []
        meta: dict[str, Any] = {}
        try:
            import json as _json

            payload = _json.loads(graph.to_json())
            meta = (payload.get("metadata") or {}) if isinstance(payload, dict) else {}
            raw_nodes = payload.get("nodes") or []
            for n in raw_nodes:
                if isinstance(n, dict) and n.get("id"):
                    nodes.append(
                        {
                            "id": n["id"],
                            "type": n.get("type"),
                            "role": n.get("role"),
                            "label": n.get("label"),
                            "selector": n.get("selector"),
                            "action": n.get("action"),
                            "href": n.get("href"),
                        }
                    )
        except Exception:  # pragma: no cover - defensive
            nodes = []

        try:
            import tiktoken

            tokens = len(tiktoken.get_encoding("cl100k_base").encode(compact))
        except Exception:  # pragma: no cover - tiktoken optional
            tokens = None

        return {
            "ok": True,
            "nodes": nodes,
            "compact": compact,
            "tokens": tokens,
            "hidden_fields": getattr(graph, "hidden_fields", []),
            "url": meta.get("url") or url or "about:blank",
            "parsing_latency_ms": meta.get("parsing_latency_ms"),
        }

    async def click(self, x: int | float, y: int | float, *, human: bool | None = None) -> None:
        h = self._humanize_for_call(human)
        if h:
            await h.before("click")
        raw_flag = {"_ceki_raw": True} if h is None else {}
        await self.send({"method": "Input.dispatchMouseEvent", "params": {
            "type": "mousePressed", "x": int(x), "y": int(y), "button": "left", "clickCount": 1,
            **raw_flag,
        }})
        await self.send({"method": "Input.dispatchMouseEvent", "params": {
            "type": "mouseReleased", "x": int(x), "y": int(y), "button": "left", "clickCount": 1,
        }})
        self._last_pointer = (int(x), int(y))
        if h:
            await h.after("click")

    async def _send_keystroke(self, char: str) -> None:
        from .humanize.keymap import keymap_for_char
        mapping = keymap_for_char(char)
        if mapping is None:
            await self.send({"method": "Input.insertText", "params": {"text": char}})
            log.warning("Non-ASCII char %r: falling back to Input.insertText", char)
            return
        code, key, vk, needs_shift = mapping
        if needs_shift:
            await self.send({"method": "Input.dispatchKeyEvent", "params": {
                "type": "keyDown", "key": "Shift", "code": "ShiftLeft",
                "windowsVirtualKeyCode": 16, "nativeVirtualKeyCode": 16,
            }})
        await self.send({"method": "Input.dispatchKeyEvent", "params": {
            "type": "keyDown", "key": key, "code": code,
            "text": char, "unmodifiedText": char.lower() if needs_shift else char,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
            **({"modifiers": 8} if needs_shift else {}),
        }})
        await self.send({"method": "Input.dispatchKeyEvent", "params": {
            "type": "keyUp", "key": key, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
            **({"modifiers": 8} if needs_shift else {}),
        }})
        if needs_shift:
            await self.send({"method": "Input.dispatchKeyEvent", "params": {
                "type": "keyUp", "key": "Shift", "code": "ShiftLeft",
                "windowsVirtualKeyCode": 16, "nativeVirtualKeyCode": 16,
            }})

    async def type(
        self,
        text: str,
        *,
        selector: str | None = None,
        human: bool | None = None,
    ) -> None:
        # task 413 — typing humanizer moved into the extension. The SDK
        # now sends ONE Ceki.typeText command instead of N per-char
        # dispatchKeyEvent calls, so long inputs no longer burn through
        # the 500 cmd / 60s relay cap and inter-key delays land without
        # WS jitter. The extension owns keymap + profile timings.
        #
        # task 425 BUG-1 — optional `selector` is forwarded to the extension
        # which focuses the matching element via chrome.scripting.executeScript
        # across all frames. The previous SDK-side Runtime.evaluate hit
        # "ReferenceError: document is not defined" on signup.live.com et al.
        # because Chrome routed the bare CDP eval to the page's service-worker
        # execution context where `document` is undefined. chrome.scripting
        # always lands in a page frame.
        #
        # task 4109 — anti-detect branching. For LONG text delivered into a
        # KNOWN selector, roll the dice against TYPE_PASTE_PROBABILITY and (if
        # the gate opens) route through the real-clipboard Ctrl+V path from
        # task 4098 instead of Ceki.typeText. Reasons this branch is gated on
        # both `selector` and length:
        #   - no selector => we don't know where to focus for the OS paste,
        #     so the per-char path (which types into current focus) is the
        #     only sane fallback;
        #   - short text has no rhythm-signature problem to begin with, and
        #     paste-events on short strings look weirder than per-key ones.
        # Humanizer pre-click / after-hooks still run — the selector focus
        # inside _hotkey_paste_into replaces the extension's focus step for
        # this branch.
        if (
            selector is not None
            and len(text) > TYPE_PASTE_MIN_CHARS
            and random.random() < TYPE_PASTE_PROBABILITY
        ):
            h_pre = self._humanize_for_call(human)
            if h_pre:
                await h_pre.before("type")
            await self._hotkey_paste_into(selector, text)
            if h_pre:
                await h_pre.after("type")
            return

        h = self._humanize_for_call(human)
        if h:
            if self._last_pointer is not None and selector is None:
                await self.click(*self._last_pointer)
            elif selector is None:
                log.debug(
                    "type() called with humanizer but no last_pointer;"
                    " input may not land on the intended element"
                )
            await h.before("type")

        human_name: str | None = None
        if h and h.profile:
            name = h.profile.name
            human_name = name if name in ("natural", "careful") else "natural"

        params: dict[str, Any] = {"text": text, "human": human_name}
        if selector is not None:
            params["selector"] = selector

        await self.send({"method": "Ceki.typeText", "params": params})

        if h:
            await h.after("type")

    async def scroll(
        self, x: int = 0, y: int = 0, *, delta_x: int = 0, delta_y: int = -300,
        human: bool | None = None,
    ) -> None:
        h = self._humanize_for_call(human)
        if h:
            await h.before("scroll")
        await self.send({"method": "Input.dispatchMouseEvent", "params": {
            "type": "mouseWheel", "x": x, "y": y, "deltaX": delta_x, "deltaY": delta_y,
        }})
        self._last_pointer = (int(x), int(y))
        if h:
            await h.after("scroll")

    async def screenshot(
        self,
        *,
        format: Literal["base64", "png"] = "base64",
        full_page: bool = False,
        timeout: float = 120.0,
        cdp_format: Literal["png", "jpeg"] = "png",
        quality: int | None = None,
    ) -> dict | bytes:
        """Take a screenshot.

        Args:
            format: ``"base64"`` (default) returns CDP-shape dict, ``"png"`` returns raw
                image bytes (whatever the CDP format produced — see ``cdp_format``).
            full_page: If True, capture the entire scrollable page, not just the viewport.
            timeout: CDP timeout in seconds (default 120 — heavy pages like
                signup.live.com routinely take 60+ seconds to capture, task 425).
            cdp_format: image encoding requested from Chrome via
                ``Page.captureScreenshot`` — ``"png"`` (default) or ``"jpeg"``.
                CDP defaults to png when the param is absent, which is why a
                ``--format jpeg`` CLI call used to write a PNG file.
            quality: JPEG quality 0..100 (only meaningful for ``cdp_format="jpeg"``).
        """
        if format not in ("base64", "png"):
            raise ValueError(f"Unsupported format: {format!r}. Use 'base64' or 'png'.")
        if cdp_format not in ("png", "jpeg"):
            raise ValueError(
                f"Unsupported cdp_format: {cdp_format!r}. Use 'png' or 'jpeg'.",
            )
        if self._humanizer:
            await self._humanizer.before("screenshot")

        # task 425 BUG-3 — `optimizeForSpeed: true` skips the JPEG quality
        # tuning Chrome would otherwise run when the page is still painting
        # (signup.live.com lazy-loads frames for ~minutes). Combined with
        # the bumped timeout this turns 60s timeouts into sub-second captures.
        params: dict[str, Any] = {"optimizeForSpeed": True, "format": cdp_format}
        if cdp_format == "jpeg" and quality is not None:
            params["quality"] = int(quality)
        if full_page:
            metrics = await self.send({"method": "Page.getLayoutMetrics"}, timeout=timeout)
            content = metrics.get("contentSize", {})
            width = int(content.get("width", 0))
            height = int(content.get("height", 0))
            MAX_HEIGHT = 16384
            if height > MAX_HEIGHT:
                log.warning("full_page screenshot height=%d clamped to %d", height, MAX_HEIGHT)
                height = MAX_HEIGHT
            params["captureBeyondViewport"] = True
            params["clip"] = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}

        resp = await self.send(
            {"method": "Page.captureScreenshot", "params": params}, timeout=timeout,
        )
        if self._humanizer:
            await self._humanizer.after("screenshot")
        if format == "base64":
            return {"data": _unwrap_screenshot_data(resp)}
        import base64 as _b64
        data = _unwrap_screenshot_data(resp)
        return _b64.b64decode(data) if data else b""

    async def snapshot(self, *, timeout: float = 120.0) -> Snapshot:
        from datetime import datetime, timezone
        # task 425 BUG-3 — same `optimizeForSpeed` + bumped timeout as
        # screenshot(); heavy pages would otherwise hit the 60s default.
        resp = await self.send(
            {"method": "Page.captureScreenshot", "params": {"optimizeForSpeed": True}},
            timeout=timeout,
        )
        screenshot_b64 = _unwrap_screenshot_data(resp)
        all_msgs = await self.chat.history(since=self._last_seen_ts)
        if self._last_seen_ts and all_msgs:
            all_msgs = [m for m in all_msgs if m.created_at > self._last_seen_ts]
        if all_msgs:
            self._last_seen_ts = all_msgs[-1].created_at
        return Snapshot(screenshot=screenshot_b64, chat=all_msgs, ts=datetime.now(timezone.utc))

    async def _outer_html(self, *, timeout: float = 30.0) -> str:
        """Return the live page's ``document.documentElement.outerHTML``.

        Runs as a bare ``Runtime.evaluate`` (no ``Runtime.enable``), same as
        the rest of the SDK — we never raise the CDP Runtime domain, so bot
        vendors fingerprinting the evaluate pattern stay none the wiser.
        """
        resp = await self.send(
            {
                "method": "Runtime.evaluate",
                "params": {
                    "expression": "document.documentElement.outerHTML",
                    "returnByValue": True,
                },
            },
            timeout=timeout,
        )
        value = _unwrap_evaluate(resp).get("value")
        if not isinstance(value, str) or not value:
            raise RuntimeError("page: Runtime.evaluate returned no outerHTML")
        return value

    async def page(
        self,
        *,
        url: str | None = None,
        viewport_only: bool = False,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Return a token-lean interaction graph of the current page.

        Uses zerodom's deterministic DOM parser: the raw ``outerHTML`` is
        reduced to an ordered list of interactive nodes (``[01] a 'Home'``),
        each of which maps 1:1 to a CSS selector usable with :meth:`act`.
        Roughly 60-90% fewer tokens than the raw HTML (measure with ``tokens``
        in the result).

        Args:
            url: Override the page URL in the graph header (auto-detected
                from ``location.href`` when omitted).
            viewport_only: Drop nodes outside the viewport when the browser
                side stamped positions (zerodom serializer flag).
            timeout: CDP timeout in seconds.

        Returns:
            ``{"ok": True, "nodes": [...], "compact": "...", "tokens": N,
            "hidden_fields": [...], "url": "..."}``

        Raises:
            RuntimeError: If zerodom is not installed or the page has no HTML.
        """
        return await self._graph_payload(
            url=url, viewport_only=viewport_only, timeout=timeout,
        )

    async def act(
        self,
        node: str,
        value: str | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Execute an action on an interaction-graph node.

        ``node`` is the ``[NN]`` handle from :meth:`page` (e.g. ``"45"`` or
        ``"click[45]"``) or a node id (``"node_45"``). The node's CSS selector
        is resolved from the freshly parsed graph, then dispatched over CDP —
        a click, a fill, or an arbitrary JS evaluate. Returns the diff of the
        graph before/after, so the agent sees exactly what changed.

        Args:
            node: ``"45"``, ``"click[45]"``, ``"fill[45]"`` or ``"node_45"``.
            value: For ``fill`` — the text to put in the field.
            timeout: CDP timeout in seconds.

        Returns:
            ``{"ok": True, "diff": "…", "nodes": N, "url": "…"}``

        Raises:
            RuntimeError: If zerodom is missing, the node is unknown, or the
                action failed.
        """
        if not _ZERODOM_AVAILABLE:  # pragma: no cover - env dependent
            raise RuntimeError(
                "act() requires the optional dependency `zerodom`: "
                "pip install zerodom"
            )

        # Parse the action + node handle:
        #   "click[45]" | "fill[45]" | "fill[45]:text" | "45" | "node_45"
        action: str | None = None
        node_value = value
        if "[" in node:
            action, _, rest = node.partition("[")
            # rest is "45]" | "45]:text" — split the trailing ']' first.
            handle, sep, inline_value = rest.partition("]")
            handle = handle.strip() or rest
            if sep and inline_value:
                if node_value is None:
                    node_value = inline_value[1:] if inline_value.startswith(":") else inline_value
            nodes_handle = handle
        else:
            nodes_handle = node

        html = await self._outer_html(timeout=timeout)
        graph = _parse_html(html, url="about:blank")
        raw_nodes = _graph_nodes(graph)

        idx_num = None
        if nodes_handle.startswith("node_"):
            idx_num = nodes_handle
        else:
            digits = "".join(ch for ch in nodes_handle if ch.isdigit())
            if digits:
                idx_num = f"node_{int(digits):02d}"

        target = next(
            (n for n in raw_nodes if isinstance(n, dict) and n.get("id") == idx_num),
            None,
        )
        if target is None:
            raise RuntimeError(f"act: unknown node {node!r} (no such node on page)")

        selector = target.get("selector")
        node_action = action or target.get("action") or "click"
        if not selector:
            raise RuntimeError(f"act: node {node!r} has no CSS selector")

        js_expr: str | None = None
        skip_eval = False
        if node_action == "fill":
            if node_value is None:
                raise RuntimeError(
                    f"act: fill[..] for node {node!r} requires a value"
                    ' (fill[N]:"text" or --value)'
                )
            # Humanized fill: route through the extension's Ceki.typeText
            # (real keydown/keypress/keyup with per-key human timing, and the
            # long-text clipboard-paste branch for big inputs) instead of a
            # bare el.value set — so `action fill[N]` carries the same
            # anti-bot disguise as `ceki type`. The selector from the graph
            # focuses the target element inside the extension.
            try:
                await self.type(node_value, selector=selector, human=True)
                skip_eval = True
            except Exception as exc:  # pragma: no cover - fallback to value set
                log.warning("act: type() failed, falling back to value set: %s", exc)
                js_expr = _fill_value_expr(selector, node_value)
        elif node_action in ("click", "js", "eval"):
            if node_action == "click":
                js_expr = (
                    "(function(){var el=document.querySelector(%s);"
                    "if(!el)return {ok:false,error:'no element'};"
                    "el.scrollIntoView({block:'center'});"
                    "el.click();"
                    "return {ok:true};})()"
                ) % json.dumps(selector)
            else:
                js_expr = value or ""
        else:
            raise RuntimeError(f"act: unsupported action {node_action!r}")

        if not skip_eval and js_expr is not None:
            resp = await self.send(
                {
                    "method": "Runtime.evaluate",
                    "params": {"expression": js_expr, "returnByValue": True},
                },
                timeout=timeout,
            )
            body = _unwrap_evaluate(resp)
            exc = body.get("exceptionDetails") or (resp.get("exceptionDetails") or {})
            exc = (exc or {}).get("exception")
            if exc:
                raise RuntimeError(f"act: JS error on {node!r}: {exc}")
            result = body.get("value")
            if isinstance(result, dict) and result.get("ok") is False:
                raise RuntimeError(f"act: could not act on {node!r}: {result.get('error')}")

        # Diff: re-render the graph and compare node labels.
        # Click may have started a navigation — the first re-read can hit a
        # transient empty document. Retry with a short settle pause; the diff
        # itself is best-effort and must never fail the action.
        new_html = ""
        for _attempt in range(3):
            if _attempt:
                await asyncio.sleep(0.25)
            try:
                new_html = await self._outer_html(timeout=timeout)
                if new_html:
                    break
            except Exception:  # pragma: no cover - retry on transient nav
                continue
        diff = ""
        if new_html:
            try:
                new_graph = _parse_html(new_html, url="about:blank")
                new_compact = new_graph.to_compact_text()
                diff = _diff_compact(graph.to_compact_text(), new_compact)
            except Exception:  # pragma: no cover - diff is best-effort
                diff = ""
        return {
            "ok": True,
            "diff": diff,
            "nodes": len(raw_nodes),
            "url": await _current_location(self, timeout),
        }

    @staticmethod
    def _detect_mime(filename: str) -> str:
        guessed, _ = mimetypes.guess_type(filename)
        return guessed or "application/octet-stream"

    async def upload(
        self,
        selector: str,
        source: str | Path | bytes,
        *,
        filename: str | None = None,
        mime_type: str | None = None,
    ) -> dict:
        """Upload a file to an ``<input type="file">`` element.

        Args:
            selector: CSS selector for the file input element.
            source: File path (str/Path) or raw bytes.
            filename: Override the filename (default: basename of path or ``upload.bin``).
            mime_type: Override MIME type (default: auto-detect from extension).

        Returns:
            ``{"ok": True, "filename": "...", "size": N}`` on success.

        Raises:
            ValueError: If selector matches no element or element is not a file input.
        """
        if isinstance(source, (str, Path)):
            path = Path(source)
            if not path.is_file():
                raise ValueError(f"file not found: {path}")
            data = path.read_bytes()
            if filename is None:
                filename = path.name
        elif isinstance(source, bytes):
            data = source
            if filename is None:
                filename = "upload.bin"
        else:
            raise TypeError(f"source must be str, Path, or bytes, got {type(source).__name__}")

        if mime_type is None:
            mime_type = self._detect_mime(filename)

        log.info("upload: file=%s mime=%s size=%d", filename, mime_type, len(data))

        b64_data = base64.b64encode(data).decode("ascii")

        js_selector = json.dumps(selector)
        js_filename = json.dumps(filename)
        js_mimetype = json.dumps(mime_type)

        js_expr = (
            "(function() {"
            f"var input = document.querySelector({js_selector});"
            "if (!input) return JSON.stringify({error: 'no input matched'});"
            "if (input.type !== 'file')"
            " return JSON.stringify({error: 'element is not a file input'});"
            f"var b64 = '{b64_data}';"
            "var bin = atob(b64);"
            "var bytes = new Uint8Array(bin.length);"
            "for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);"
            f"var file = new File([bytes], {js_filename}, {{type: {js_mimetype}}});"
            "var dt = new DataTransfer();"
            "dt.items.add(file);"
            "input.files = dt.files;"
            "input.dispatchEvent(new Event('change', {bubbles: true}));"
            f"return JSON.stringify({{ok: true, filename: {js_filename}, size: bytes.length}});"
            "})()"
        )

        resp = await self.send(
            {"method": "Runtime.evaluate", "params": {"expression": js_expr, "returnByValue": True}}
        )

        value = resp.get("result", {}).get("value", "")
        if isinstance(value, str):
            parsed = json.loads(value)
        else:
            parsed = value

        if "error" in parsed:
            raise ValueError(parsed["error"])

        try:
            esc_params = {
                "key": "Escape",
                "code": "Escape",
                "windowsVirtualKeyCode": 27,
                "nativeVirtualKeyCode": 27,
            }
            await self.send({
                "method": "Input.dispatchKeyEvent",
                "params": {"type": "keyDown", **esc_params},
            })
            await self.send({
                "method": "Input.dispatchKeyEvent",
                "params": {"type": "keyUp", **esc_params},
            })
        except Exception:
            pass

        return parsed

    async def _dispatch_hotkey(self, key: str, code: str) -> None:
        """Dispatch a Ctrl+<key> hotkey as ``keyDown``+``keyUp`` via CDP.

        ``modifiers=2`` is Chromium's bitmask for Control. We fire both
        ``keyDown`` and ``keyUp`` because the browser's clipboard shortcuts
        only trigger on a full press cycle. Used by :meth:`copy` (Ctrl+C)
        and :meth:`paste` (Ctrl+C on the seed textarea, then Ctrl+V on the
        target).
        """
        vk = ord(key.upper())
        params = {
            "modifiers": 2,
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
        }
        await self.send({
            "method": "Input.dispatchKeyEvent",
            "params": {"type": "keyDown", **params},
        })
        await self.send({
            "method": "Input.dispatchKeyEvent",
            "params": {"type": "keyUp", **params},
        })

    async def copy(self) -> str:
        """Copy the current window selection into the OS clipboard, return it.

        Reads the current selection text via ``Runtime.evaluate``
        (``window.getSelection().toString()``) so the caller still gets it as a
        return value, then dispatches a synthetic ``Ctrl+C`` via
        ``Input.dispatchKeyEvent`` — that is the step that actually flips the OS
        clipboard. Verified against real headed Chromium in contract task 4098.

        The reason we read the selection before Ctrl+C rather than reading it
        back from the clipboard: the main-mode CDP allowlist forbids
        ``navigator.clipboard``, and ``document.execCommand('paste')`` is dead
        in modern Chromium, so there's no read-back path from JS. Reading the
        selection directly is cheap and gives an exact return value.

        Returns:
            The selection text (``""`` when nothing is selected). The OS
            clipboard is flipped as a side effect regardless of the return.
        """
        result = await self.send({
            "method": "Runtime.evaluate",
            "params": {
                "expression": "window.getSelection().toString()",
                "returnByValue": True,
            },
        })
        selection = _unwrap_evaluate(result).get("value") or ""
        await self._dispatch_hotkey("c", "KeyC")
        return selection

    async def _hotkey_paste_into(self, selector: str, text: str) -> None:
        """Real system-clipboard paste of ``text`` into ``selector``.

        Shared 6-CDP-call sequence (from task 4098):

          1. Runtime.evaluate — build offscreen ``<textarea>``, set value, focus+select
          2. Input.dispatchKeyEvent keyDown ``c`` (Ctrl+C — flips OS clipboard)
          3. Input.dispatchKeyEvent keyUp   ``c``
          4. Runtime.evaluate — remove temp element, focus target selector
          5. Input.dispatchKeyEvent keyDown ``v`` (Ctrl+V — fires paste event)
          6. Input.dispatchKeyEvent keyUp   ``v``

        Both ``selector`` and ``text`` are JSON-escaped when interpolated —
        quotes, backticks, backslashes, newlines, and unicode are safe.

        Called by :meth:`paste` (public API) and :meth:`type` (task 4109
        anti-detect branch for long text). Extracting this keeps the two
        callers wire-identical and avoids the copy() logging noise inside a
        type() call.
        """
        text_lit = json.dumps(text)
        seed_expr = (
            "(function(){"
            "var __ceki_tmp__=document.createElement('textarea');"
            "__ceki_tmp__.id='__ceki_paste_tmp__';"
            "__ceki_tmp__.style.cssText='position:fixed;left:-9999px;top:0;opacity:0';"
            f"__ceki_tmp__.value={text_lit};"
            "document.body.appendChild(__ceki_tmp__);"
            "__ceki_tmp__.focus();__ceki_tmp__.select();"
            "})()"
        )
        await self.send({
            "method": "Runtime.evaluate",
            "params": {"expression": seed_expr},
        })
        await self._dispatch_hotkey("c", "KeyC")

        selector_lit = json.dumps(selector)
        cleanup_focus_expr = (
            "(function(){"
            "var t=document.getElementById('__ceki_paste_tmp__');"
            "if(t)t.remove();"
            f"var el=document.querySelector({selector_lit});"
            "el.focus();"
            "})()"
        )
        await self.send({
            "method": "Runtime.evaluate",
            "params": {"expression": cleanup_focus_expr},
        })
        await self._dispatch_hotkey("v", "KeyV")

    async def paste(self, selector: str, text: str) -> None:
        """Put ``text`` into the OS clipboard, focus ``selector``, Ctrl+V it in.

        Real system-clipboard paste: a temporary offscreen ``<textarea>`` is
        created and selected, then a synthetic ``Ctrl+C`` flips the OS
        clipboard to ``text``. The temp element is removed, the target element
        is focused, and a synthetic ``Ctrl+V`` fires — which dispatches a real
        ``ClipboardEvent`` (``paste`` handler + ``input`` event with
        ``inputType='insertFromPaste'``). Verified against real headed
        Chromium in contract task 4098.

        Both ``selector`` and ``text`` are JSON-escaped when interpolated into
        the ``Runtime.evaluate`` expression — quotes, backticks, backslashes,
        newlines, and unicode are safe.

        Args:
            selector: CSS selector for the target input / textarea /
                contentEditable / any focusable element.
            text: Arbitrary string to paste. Empty string is allowed; it
                seeds an empty clipboard and Ctrl+V still fires the
                ``paste`` event.

        Raises:
            The underlying ``Runtime.evaluate`` will surface a JS TypeError if
            ``querySelector`` returns ``null`` — the send() call will reject
            with a CDP error rather than silently swallowing it.
        """
        await self._hotkey_paste_into(selector, text)

    def set_human(self, profile) -> "HumanProfile | None":
        prev = self._humanizer.profile if self._humanizer else None
        self._humanizer = _resolve_human(profile)
        return prev

    # ──────────────────────────────────────────────────────────────────────────
    # Human action / captcha
    # ──────────────────────────────────────────────────────────────────────────

    def _api_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Authorization": f"Bearer {self._client.api_key}"}
        if self._client._basic_auth:
            creds = base64.b64encode(
                f"{self._client._basic_auth[0]}:{self._client._basic_auth[1]}".encode()
            ).decode()
            headers["X-Basic-Auth"] = f"Basic {creds}"
        return headers

    async def request_captcha(
        self,
        acceptance_timeout: float = 60,
        completion_timeout: float = 120,
        auto_accept: bool = True,
    ) -> CaptchaResult:
        if acceptance_timeout < 30:
            raise ValueError("acceptance_timeout must be >= 30 seconds")
        if completion_timeout < 30:
            raise ValueError("completion_timeout must be >= 30 seconds")

        acceptance_timeout = min(acceptance_timeout, 300)
        completion_timeout = min(completion_timeout, 600)

        child_event_id = await self._create_captcha_event(acceptance_timeout, completion_timeout)

        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.chat._action_queues[child_event_id] = queue

        accepted = False
        completion_deadline = datetime.now(timezone.utc) + timedelta(seconds=completion_timeout)

        try:
            deadline_accept = asyncio.get_event_loop().time() + acceptance_timeout
            while True:
                remaining = deadline_accept - asyncio.get_event_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                action = await asyncio.wait_for(queue.get(), timeout=remaining)
                kind = action.get("kind", "")
                data: dict[str, Any] = action.get("data") or {}

                if kind == "human_action_accepted":
                    accepted = True
                    break
                if kind == "human_action_completed":
                    return await self._finish_captcha(
                        child_event_id, data, auto_accept, solved=True,
                    )
                if kind in (
                    "human_action_failed",
                    "human_action_declined",
                    "human_action_withdrew",
                ):
                    return CaptchaResult(
                        solved=False,
                        child_event_id=child_event_id,
                        cancel_reason=kind.replace("human_action_", ""),
                        browser=self,
                    )

            remaining_completion = (
                completion_deadline - datetime.now(timezone.utc)
            ).total_seconds()
            while True:
                if remaining_completion <= 0:
                    raise asyncio.TimeoutError()
                action = await asyncio.wait_for(
                    queue.get(), timeout=remaining_completion,
                )
                kind = action.get("kind", "")
                data = action.get("data") or {}

                if kind == "human_action_completed":
                    return await self._finish_captcha(
                        child_event_id, data, auto_accept, solved=True,
                    )
                if kind in ("human_action_failed", "human_action_withdrew"):
                    return CaptchaResult(
                        solved=False,
                        child_event_id=child_event_id,
                        cancel_reason=kind.replace("human_action_", ""),
                        browser=self,
                    )
                remaining_completion = (
                    completion_deadline - datetime.now(timezone.utc)
                ).total_seconds()

        except asyncio.TimeoutError:
            phase = "completion" if accepted else "acceptance"
            await self._expire_captcha_event(child_event_id)
            raise CaptchaTimeoutError(phase) from None
        finally:
            self.chat._action_queues.pop(child_event_id, None)

    async def _finish_captcha(
        self,
        child_event_id: int,
        data: dict[str, Any],
        auto_accept: bool,
        *,
        solved: bool,
    ) -> CaptchaResult:
        result = CaptchaResult(
            solved=solved,
            child_event_id=child_event_id,
            proof_message_id=data.get("proof_message_id"),
            correction_id=data.get("correction_id"),
            browser=self,
        )
        if auto_accept and solved and result.correction_id:
            await asyncio.sleep(2)
            await result.accept_work()
        return result

    async def _create_captcha_event(
        self, acceptance_timeout: float, completion_timeout: float,
    ) -> int:
        body = {
            "acceptance_deadline_at": int(acceptance_timeout),
            "completion_deadline_at": int(completion_timeout),
        }
        async with httpx.AsyncClient() as http:
            resp = await http.post(
                f"{self._client.api_url}/api/agent/sessions/{self._match.event_id}/captcha-request",
                headers={**self._api_headers(), "Content-Type": "application/json"},
                json=body,
            )
            resp.raise_for_status()
        result = resp.json()
        event_id = result.get("id")
        if not event_id:
            raise RuntimeError("captcha request did not return an id")
        return int(event_id)

    async def _expire_captcha_event(self, child_event_id: int) -> None:
        try:
            async with httpx.AsyncClient() as http:
                await http.patch(
                    f"{self._client.api_url}/api/agent/kal/event/{child_event_id}",
                    headers={**self._api_headers(), "Content-Type": "application/json"},
                    json={"status_id": 777},
                )
        except Exception as exc:
            log.warning("expire captcha event %d failed: %s", child_event_id, exc)

    # ──────────────────────────────────────────────────────────────────────────
    # Automated captcha solving (opt-in, agent-side API key)
    # ──────────────────────────────────────────────────────────────────────────

    async def solve_captcha(
        self,
        *,
        website_url: str | None = None,
        timeout: float = 180.0,
        poll_interval: float = 5.0,
    ) -> "SolvedCaptcha":
        """Automatically solve an hCaptcha / reCAPTCHA widget on the current page.

        Opt-in: requires ``CEKI_2CAPTCHA_API_KEY`` (or the legacy
        ``TWOCAPTCHA_API_KEY``) in the agent environment. When the key is
        absent this raises :class:`CaptchaError` — use the human
        :meth:`request_captcha` flow instead.

        Flow:
          1. Detect a captcha widget on the page (``Runtime.evaluate``).
          2. Create a ``HCaptchaTaskProxyless`` / ``RecaptchaV3TaskProxyless``
             task at 2captcha with the widget's site key.
          3. Poll until the solver returns a token.
          4. Inject the token back into the widget and submit the form.

        ``website_url`` overrides the page URL sent to the solver (some sites
        bind the token to a canonical URL); defaults to the current page's
        ``location.href`` read via CDP.

        Returns :class:`SolvedCaptcha` — never raises for a solve that merely
        times out, but a hard API error (bad key, empty balance) raises
        :class:`CaptchaError`.
        """
        from ._captcha_solver import CaptchaSolver, detect_captcha, inject_solution

        solver = CaptchaSolver(
            poll_timeout=timeout,
            poll_interval=poll_interval,
        )  # raises CaptchaError if no key in env

        detected = await detect_captcha(self)
        if not detected.get("found"):
            return SolvedCaptcha(
                solved=False,
                task_type="",
                error=f"no captcha widget detected: {detected.get('error', '')}",
            )

        task_type = (
            "HCaptchaTaskProxyless"
            if detected.get("type") == "hcaptcha"
            else "RecaptchaV3TaskProxyless"
        )

        if not website_url:
            loc = await self.send({
                "method": "Runtime.evaluate",
                "params": {
                    "expression": "location.href",
                    "returnByValue": True,
                },
            })
            website_url = loc.get("result", {}).get("value") or ""

        extra: dict[str, Any] = {}
        if detected.get("isInvisible"):
            # Invisible hCaptcha: the solver must know, otherwise it waits for
            # a checkbox the site never shows and times out.
            extra["isInvisible"] = True

        result = await solver.solve(
            task_type=task_type,
            website_url=website_url,
            website_key=detected.get("key", ""),
            extra=extra or None,
        )
        if not result.solved:
            return result

        inject = await inject_solution(self, task_type, result.token)
        if not inject.get("injected") and not inject.get("hasResponse"):
            log.warning(
                "solve_captcha: token injected but widget did not confirm: %s",
                inject,
            )
        return result

    # ──────────────────────────────────────────────────────────────────────────
    # Internal dispatch (called from Client._reader_loop)
    # ──────────────────────────────────────────────────────────────────────────

    async def _on_cdp_response(self, msg: dict[str, Any]) -> None:
        cmd_id = msg.get("id")
        log.debug("_on_cdp_response: id=%s pending_keys=%s", cmd_id, list(self._pending_cdp.keys()))
        if cmd_id is not None and cmd_id in self._pending_cdp:
            fut = self._pending_cdp[cmd_id]
            if not fut.done():
                # When a command was sent via DC (ceki-cmd data channel),
                # the relay also echoes a WS cdp_response that races ahead
                # but has empty result for large payloads (screenshot).
                # Skip the WS echo and wait for the DC response.
                transport = getattr(fut, '_cdp_transport', 'ws')
                is_from_ws = msg.get("type") == "cdp_response" or "session_id" in msg
                log.debug(
                    "_on_cdp_response: transport=%s is_from_ws=%s skip=%s",
                    transport, is_from_ws, transport == 'dc' and is_from_ws,
                )
                if transport == 'dc' and is_from_ws:
                    log.debug("cdp: skip WS echo for DC-sent command id=%s", cmd_id)
                    return
                self._pending_cdp.pop(cmd_id)
                # Two error envelopes exist: the relay WS echo says
                # ``{ok: false, error}``, while the extension's P2P DataChannel
                # reply is ``{type: 'cdp-response', id, error}`` with NO ``ok``
                # field. Reading only ``ok`` treated a DC failure (blocked
                # method, no_session, cdp_unrecoverable) as success and
                # resolved ``{}`` — a silent wrong answer that depended on
                # which transport carried the command.
                err = msg.get("error")
                if msg.get("ok", True) and not err:
                    log.debug("_on_cdp_response: resolving future with OK")
                    fut.set_result(msg.get("result", {}))
                else:
                    log.debug("_on_cdp_response: resolving future with error %s", err)
                    fut.set_exception(Exception(f"CDP error {err}"))
        else:
            log.debug(
                "_on_cdp_response: id=%s NOT in pending (keys=%s) or None",
                cmd_id, list(self._pending_cdp.keys()),
            )

    async def _on_cdp_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        params = msg.get("params", {})

        # task 10135 — surface Browser.downloadWillBegin / Browser.downloadProgress
        # to consumers via on_download(). Also forward synthetic Ceki.downloadMeta /
        # Ceki.downloadChunk (body-transfer chunks sent by extension).
        download_methods = {
            "Browser.downloadWillBegin",
            "Browser.downloadProgress",
            "Ceki.downloadMeta",
            "Ceki.downloadChunk",
        }
        if method in download_methods:
            for cb in self._download_callbacks:
                result = cb(params)
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)

        for cb in self._event_callbacks:
            asyncio.create_task(cast(Coroutine, cb(method, params)))

    async def _on_capture_data(self, msg: dict[str, Any]) -> None:
        """Dispatch a capture-DC message to :meth:`on_capture_frame` callbacks.

        Only ``video-frame`` messages are forwarded — ``video-stopped`` and
        screenshot messages that also travel on the capture DC are not frames
        and are ignored by the screencast API.
        """
        if msg.get("type") != "video-frame":
            return
        for cb in self._capture_frame_callbacks:
            asyncio.create_task(cast(Coroutine, cb(msg)))

    async def _on_tab_opened(self, msg: dict[str, Any]) -> None:
        url = msg.get("url", "")
        for cb in self._tab_opened_callbacks:
            asyncio.create_task(cast(Coroutine, cb(url)))

    async def _on_session_ended(self, msg: dict[str, Any]) -> None:
        if self._ended.is_set():
            # A terminal error (e.g. -1011 heartbeat_timeout) already ended the
            # session with a precise reason. A later bare session_ended without
            # an explicit reason must not clobber it with a generic "completed".
            if msg.get("reason"):
                self._ended_reason = msg["reason"]
        else:
            self._ended_reason = msg.get("reason", "completed")
        reason = self._ended_reason
        if reason == "provider_disconnected":
            exc: Exception = ProviderDisconnected()
        else:
            exc = SessionEnded(reason)
        for fut in self._pending_cdp.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending_cdp.clear()
        self._ended.set()
        self._client._active_browsers.pop(self.session_id, None)
        _holders.release(self.session_id)

    async def _on_provider_disconnected(self, msg: dict[str, Any]) -> None:
        for cb in self._provider_disconnected_callbacks:
            asyncio.create_task(cast(Coroutine, cb()))

    async def _on_provider_reconnected(self, msg: dict[str, Any]) -> None:
        for cb in self._provider_reconnected_callbacks:
            asyncio.create_task(cast(Coroutine, cb()))

    async def _on_user_events(self, msg: dict[str, Any]) -> None:
        events: list[dict[str, Any]] = msg.get("events", [])
        for cb in self._user_event_callbacks:
            asyncio.create_task(cast(Coroutine, cb(events)))

    async def _on_error(self, msg: dict[str, Any]) -> None:
        code = msg.get("code", 0)
        cmd_id = msg.get("id")

        if code == -1013:
            exc: Exception = RateLimitExceeded(retry_after=float(msg.get("retry_after", 1.0)))
            if cmd_id is not None and cmd_id in self._pending_cdp:
                fut = self._pending_cdp.pop(cmd_id)
                if not fut.done():
                    fut.set_exception(exc)
            return

        if code == -1050:
            last_err = msg.get("last_error", msg.get("message", "cdp_error"))
            exc = CdpUnrecoverable(last_error=str(last_err))
            if cmd_id is not None and cmd_id in self._pending_cdp:
                fut = self._pending_cdp.pop(cmd_id)
                if not fut.done():
                    fut.set_exception(exc)
            return

        if code == -1011:
            reason = "heartbeat_timeout"
        elif code == -1012:
            reason = "insufficient_funds"
        elif code == -1015:
            reason = "provider_declined"
        elif code == -1018:
            reason = "killed"
        else:
            reason = msg.get("reason") or msg.get("message") or f"error_{code}"

        self._ended_reason = reason
        terminal_exc: Exception
        if code == -1012:
            terminal_exc = InsufficientFunds()
        else:
            terminal_exc = SessionEnded(reason)

        for fut in self._pending_cdp.values():
            if not fut.done():
                fut.set_exception(terminal_exc)
        self._pending_cdp.clear()
        self._ended.set()
        self._client._active_browsers.pop(self.session_id, None)
        _holders.release(self.session_id)


def _graph_nodes(graph: "InteractionGraph") -> list[dict[str, Any]]:
    """Extract the ordered node list from a zerodom graph.

    In zerodom 0.1.5 the full node list (id/type/label/selector/action) lives
    in ``to_json()`` — ``ref_map()`` only returns ``{id: selector}``. Parsed
    defensively so a schema drift degrades to an empty list, not a crash.
    """
    import json as _json

    try:
        payload = _json.loads(graph.to_json())
        if isinstance(payload, dict):
            return payload.get("nodes") or []
    except Exception:  # pragma: no cover - defensive
        return []
    return []


def _fill_value_expr(selector: str, value: str) -> str:
    """JS to set a field value directly (fallback for `act` fill).

    Assigns ``el.value`` directly (native setter throws "Illegal invocation"
    in modern Chromium) and dispatches input/change so React/Vue hear it.
    """
    return (
        "(function(){"
        "var el=document.querySelector(%s);"
        "if(!el)return {ok:false,error:'no element'};"
        "el.focus();"
        "el.value=%s;"
        "el.dispatchEvent(new Event('input',{bubbles:true}));"
        "el.dispatchEvent(new Event('change',{bubbles:true}));"
        "return {ok:true,value:el.value};})()"
    ) % (json.dumps(selector), json.dumps(value))


def _diff_compact(before: str, after: str) -> str:
    """Best-effort line diff of two compact graph texts.

    Produces a compact ``+``/``-``/``~`` summary of what changed, mirroring
    zerodom's own action-diff philosophy: tell the agent what moved, not the
    whole page again. Pure string diff — no DOM needed.
    """
    import difflib

    b_lines = [line for line in before.splitlines() if line.strip()]
    a_lines = [line for line in after.splitlines() if line.strip()]
    diff = list(
        difflib.unified_diff(
            b_lines, a_lines, lineterm="", fromfile="before", tofile="after"
        )
    )
    # Drop the header lines; keep only +/-/~ hunks.
    body = [d for d in diff if d[:1] in ("+", "-", "~", "@")]
    if not body:
        return ""
    return "\n".join(body)


async def _current_location(browser: "Browser", timeout: float = 30.0) -> str:
    """Return ``location.href`` for the given browser session."""
    try:
        resp = await browser.send(
            {
                "method": "Runtime.evaluate",
                "params": {
                    "expression": "location.href",
                    "returnByValue": True,
                },
            },
            timeout=timeout,
        )
        value = _unwrap_evaluate(resp).get("value")
        return value if isinstance(value, str) else ""
    except Exception:  # pragma: no cover - best-effort
        return ""
