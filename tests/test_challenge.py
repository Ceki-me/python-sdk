"""Tests for the optional Cloudflare-interstitial handling in navigate().

Three layers:
  * ``looks_like_challenge`` — the pure HTML detector (9 cases);
  * classify / solve / navigate with a scripted ``send()`` — no browser;
  * CLI / daemon / MCP wiring.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ceki_sdk._browser as _browser_mod
from ceki_sdk._browser import Browser
from ceki_sdk._challenge import CHALLENGE_CLICK_POINTS, looks_like_challenge
from ceki_sdk._exceptions import CloudflareChallengeError

PAGE_HTML = (
    "<html><head><title>Example</title></head><body>"
    '<a href="/">Home</a><input name="q"/><button>Search</button></body></html>'
)

CLASSIFY_MARKER = "does not provide services in your region"
# Second marker from the classifier's serialized-document branch, so the test
# can tell "which expression this is" by a distinctive literal.
WIDGET_MARKER = "/cdn-cgi/challenge-platform/"


def _is_classify(cdp: dict) -> bool:
    if cdp.get("method") != "Runtime.evaluate":
        return False
    expr = cdp.get("params", {}).get("expression", "")
    return CLASSIFY_MARKER in expr and WIDGET_MARKER in expr


# ── looks_like_challenge: the 9 HTML cases ───────────────────────────────


@pytest.mark.parametrize(
    "html, expected",
    [
        pytest.param(
            '<!DOCTYPE html><html><head><title>Just a moment...</title>\n'
            '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>\n'
            '</head><body><div id="cf-chl-widget-abc123"></div>\n'
            "<p>Humans only</p></body></html>",
            True,
            id="real-interstitial",
        ),
        pytest.param(
            '<html><head><title>Attention Required!</title></head>\n'
            '<body><iframe src="https://challenges.cloudflare.com/turnstile/v0/api.js"></iframe>'
            "</body></html>",
            True,
            id="turnstile-iframe",
        ),
        pytest.param(
            '<html><head><title>Just a moment...</title>\n'
            '<script src="/cdn-cgi/challenge-platform/x"></script></head>\n'
            "<body>Performing security verification</body></html>",
            True,
            id="security-verification-copy",
        ),
        pytest.param(
            "<html><head><title>Example Domain</title></head>\n"
            "<body><h1>Example Domain</h1><p>This domain is for use in examples.</p></body></html>",
            False,
            id="normal-page",
        ),
        pytest.param(
            "<html><head><title>How Cloudflare works</title></head>\n"
            "<body><p>Just a moment of your time — here is how challenges work.</p></body></html>",
            False,
            id="mentions-cloudflare",
        ),
        pytest.param(
            '<html><head><title>Docs</title>\n'
            '<script src="/cdn-cgi/challenge-platform/loader.js"></script></head>\n'
            "<body><h1>Real documentation content</h1></body></html>",
            False,
            id="marker-without-copy",
        ),
        pytest.param(
            "<html><head><title>Support</title></head>\n"
            '<body><p>If you see "Just a moment..." you are being verified.</p></body></html>',
            False,
            id="copy-without-marker",
        ),
        pytest.param(
            '<html><head><title>Real</title></head><body>' + "x" * 25_000 + "\n"
            '<div id="cf-chl-widget-abc"></div>Just a moment...</body></html>',
            False,
            id="marker-past-20kb",
        ),
        pytest.param("", False, id="empty-string"),
    ],
)
def test_looks_like_challenge(html: str, expected: bool):
    assert looks_like_challenge(html) is expected


# ── Scripted CDP helpers ─────────────────────────────────────────────────


class _FakeGraph:
    hidden_fields: list = []

    def __init__(self, url: str = "https://example.com/") -> None:
        self._url = url

    def to_json(self) -> str:
        return json.dumps({
            "nodes": [
                {"id": "node_01", "type": "a", "role": "link", "label": "Home",
                 "selector": "body > a", "action": "click", "href": "/"},
                {"id": "node_02", "type": "button", "role": "button", "label": "Search",
                 "selector": "body > button", "action": "click", "href": None},
            ],
            "metadata": {"url": self._url, "parsing_latency_ms": 4},
        })

    def to_compact_text(self) -> str:
        return f"PAGE: Example | {self._url}\n[01] a 'Home'\n[02] button 'Search'"


@pytest.fixture(autouse=True)
def _fake_zerodom(monkeypatch):
    monkeypatch.setattr(_browser_mod, "_ZERODOM_AVAILABLE", True)
    monkeypatch.setattr(
        _browser_mod, "_parse_html",
        lambda html, url=None, **kw: _FakeGraph(url or "about:blank"),
        raising=False,
    )


def _make_browser(human=None) -> Browser:
    client = MagicMock()
    client._ws_send = AsyncMock()
    match = MagicMock()
    match.session_id = "test-session"
    match.schedule_id = 1
    match.browser_info = {}
    match.provider_user_id = None
    match.chat_topic_id = None
    b = Browser(client, match, human=human)
    b._ended = asyncio.Event()
    return b


class _Scenario:
    """Scripted CDP backend: navigate → classify → clicks → graph read.

    ``classifications`` are the classifier answers, consumed in order (the
    last one repeats). ``sticky`` keeps the classifier on the final answer no
    matter how many clicks happen (a challenge that never clears).
    """

    def __init__(
        self,
        classifications: list[str | None],
        *,
        html: str = PAGE_HTML,
        sticky: bool = False,
    ) -> None:
        self.classifications = list(classifications)
        self.html = html
        self.sticky = sticky
        self.calls: list[dict] = []
        self.classify_calls = 0
        self.clicks = 0

    async def send(self, cdp, *, timeout=60.0):
        self.calls.append(cdp)
        method = cdp.get("method")
        if method == "Page.navigate":
            return {"url": "https://example.com/", "frameId": "F1"}
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 800}}
        if method == "Input.dispatchMouseEvent":
            if cdp.get("params", {}).get("type") == "mousePressed":
                self.clicks += 1
            return {}
        if method == "Runtime.evaluate":
            if _is_classify(cdp):
                self.classify_calls += 1
                if self.sticky:
                    value = self.classifications[-1]
                else:
                    idx = min(self.classify_calls - 1, len(self.classifications) - 1)
                    value = self.classifications[idx]
                return {"result": {"value": value}}
            expr = cdp.get("params", {}).get("expression", "")
            if "readyState" in expr:
                return {"result": {"value": {"rs": "complete"}}}
            if "location.href" in expr:
                return {"result": {"value": "https://example.com/"}}
            if expr == "document.documentElement.outerHTML":
                return {"result": {"value": self.html}}
        return {}


def _run(coro):
    """Run a coroutine with sleeps stubbed out but a clock that advances by the
    sleep duration, so the solve budget behaves like it does in real time."""
    clock = [1000.0]

    async def fake_sleep(seconds=0, *args, **kwargs):
        clock[0] += float(seconds)

    async def _go():
        with patch("asyncio.sleep", new=fake_sleep), \
             patch("ceki_sdk._challenge._now", new=lambda: clock[0]):
            return await coro
    return asyncio.run(_go())


# ── navigate() cloudflare handling ───────────────────────────────────────


def test_default_navigate_sends_no_classification_or_clicks():
    b = _make_browser()
    scn = _Scenario(["ok"])
    b.send = scn.send
    result = _run(b.navigate("https://example.com/"))

    assert result["ok"] is True
    assert scn.classify_calls == 0
    assert scn.clicks == 0
    methods = [c.get("method") for c in scn.calls]
    assert "Page.getLayoutMetrics" not in methods
    assert "Input.dispatchMouseEvent" not in methods


def test_solve_challenge_clicks_through_and_returns_graph():
    # classify #1 challenge; solve loop #2 ok; post-solve #3 ok
    b = _make_browser()
    scn = _Scenario(["challenge", "ok", "ok"])
    b.send = scn.send
    result = _run(b.navigate("https://example.com/", solve_challenge=True))

    assert result["ok"] is True
    assert result["challenge_solved"] is True
    assert "Search" in result["compact"]
    assert scn.clicks == 1
    presses = [
        c for c in scn.calls
        if c.get("method") == "Input.dispatchMouseEvent"
        and c["params"].get("type") == "mousePressed"
    ]
    assert presses[0]["params"]["x"] == 640      # 0.5 * 1280
    assert presses[0]["params"]["y"] == 336      # 0.42 * 800
    assert CHALLENGE_CLICK_POINTS[0] == (0.5, 0.42)


def test_solve_challenge_retries_across_the_click_grid():
    # classify #1 challenge; #2 challenge (after click 1); #3 ok (after click 2);
    # post-solve #4 ok
    b = _make_browser()
    scn = _Scenario(["challenge", "challenge", "ok", "ok"])
    b.send = scn.send
    result = _run(b.navigate("https://example.com/", solve_challenge=True))

    assert result["challenge_solved"] is True
    assert scn.clicks == 2


@pytest.mark.parametrize(
    "answer, kind",
    [
        ("blocked-ip", "ip"),
        ("blocked-geo", "geo"),
        ("blocked-verification", "verification"),
    ],
)
def test_blocked_pages_throw_without_clicking(answer: str, kind: str):
    b = _make_browser()
    scn = _Scenario([answer])
    b.send = scn.send
    with pytest.raises(CloudflareChallengeError) as exc:
        _run(b.navigate("https://example.com/", solve_challenge=True))

    assert exc.value.kind == kind
    assert scn.clicks == 0


def test_unreadable_page_is_unknown_never_ok():
    b = _make_browser()
    scn = _Scenario([None])  # non-string classifier answer
    b.send = scn.send
    with pytest.raises(CloudflareChallengeError) as exc:
        _run(b.navigate("https://example.com/", solve_challenge=True))
    assert exc.value.kind == "unknown"


def test_small_timeout_bounds_the_click_through():
    # With a 6 s budget only one click fits: the next iteration would start a
    # click it cannot finish waiting for (3.5 s) plus the 4 s guard.
    b = _make_browser()
    scn = _Scenario(["challenge"], sticky=True)
    b.send = scn.send
    with pytest.raises(CloudflareChallengeError):
        _run(b.navigate("https://example.com/", timeout=6.0, solve_challenge=True))
    assert scn.clicks == 1


def test_challenge_that_never_clears_throws():
    b = _make_browser()
    scn = _Scenario(["challenge"], sticky=True)
    b.send = scn.send
    with pytest.raises(CloudflareChallengeError):
        _run(b.navigate("https://example.com/", solve_challenge=True))

    assert 0 < scn.clicks <= len(CHALLENGE_CLICK_POINTS)


# ── solve_challenge() standalone ─────────────────────────────────────────


def test_standalone_solve_returns_solved_when_page_is_ok():
    b = _make_browser()
    scn = _Scenario(["ok"])
    b.send = scn.send
    assert _run(b.solve_challenge()) == {"solved": True}


def test_standalone_solve_returns_kind_for_blocked_without_clicking():
    b = _make_browser()
    scn = _Scenario(["blocked-ip"])
    b.send = scn.send
    assert _run(b.solve_challenge()) == {"solved": False, "kind": "ip"}
    assert scn.clicks == 0


def test_standalone_solve_clicks_through():
    b = _make_browser()
    scn = _Scenario(["challenge", "ok"])
    b.send = scn.send
    assert _run(b.solve_challenge()) == {"solved": True}
    assert scn.clicks == 1


def test_standalone_solve_respects_timeout_budget():
    # With a ~6 s budget only one click fits: the next iteration would start
    # a click it cannot finish waiting for (3.5 s) plus the 4 s guard.
    b = _make_browser()
    scn = _Scenario(["challenge"], sticky=True)
    b.send = scn.send
    result = _run(b.solve_challenge(timeout=6.0))
    assert result["solved"] is False
    assert scn.clicks == 1


# ── CLI / daemon / MCP wiring ────────────────────────────────────────────


def test_cli_navigate_forwards_solve_challenge():
    from ceki_sdk import cli

    args = MagicMock()
    args.session_id = "ses-1"
    args.url = "https://example.com/"
    args.no_human = True
    args.raw = False
    args.no_content = False
    args.viewport_only = False
    args.solve_challenge = True

    browser = MagicMock()
    browser.navigate = AsyncMock(return_value={"ok": True})
    client = MagicMock()
    client._ws = None

    with patch.object(cli, "_daemon_request", AsyncMock(return_value=(False, None))), \
         patch.object(cli, "_get_api_key", return_value="key"), \
         patch.object(cli, "_resume_browser", AsyncMock(return_value=(client, browser))), \
         patch.object(cli, "_out"):
        asyncio.run(cli._cmd_navigate(args))

    browser.navigate.assert_awaited_once_with(
        "https://example.com/",
        human=False,
        content=True,
        viewport_only=False,
        solve_challenge=True,
    )


def test_cli_navigate_daemon_request_carries_solve_challenge():
    from ceki_sdk import cli

    args = MagicMock()
    args.session_id = "ses-1"
    args.url = "https://example.com/"
    args.no_human = True
    args.raw = False
    args.no_content = False
    args.viewport_only = False
    args.solve_challenge = True

    req = AsyncMock(return_value=(True, {"ok": True}))
    with patch.object(cli, "_daemon_request", req), patch.object(cli, "_out"):
        asyncio.run(cli._cmd_navigate(args))

    path, payload = req.await_args.args
    assert path == "/navigate"
    assert payload["solve_challenge"] is True


def test_daemon_navigate_forwards_solve_challenge():
    from ceki_sdk.daemon import DaemonHTTPHandler

    browser = MagicMock()
    browser.navigate = AsyncMock(return_value={"ok": True})
    handler = object.__new__(DaemonHTTPHandler)
    with patch.object(DaemonHTTPHandler, "_resolve_browser", AsyncMock(return_value=browser)):
        asyncio.run(handler._handle_navigate({
            "session_id": "ses-1", "url": "https://example.com/",
            "solve_challenge": True,
        }))

    browser.navigate.assert_awaited_once_with(
        "https://example.com/", human=None, content=True,
        viewport_only=False, solve_challenge=True,
    )


def test_cli_navigate_parser_accepts_solve_challenge():
    from ceki_sdk.cli import build_parser

    args = build_parser().parse_args(
        ["navigate", "ses-1", "https://example.com/", "--solve-challenge"],
    )
    assert args.solve_challenge is True

    default = build_parser().parse_args(["navigate", "ses-1", "https://example.com/"])
    assert default.solve_challenge is False
