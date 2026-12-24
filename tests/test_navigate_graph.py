"""Tests for `navigate()` returning the loaded page as a zerodom graph.

Two layers:
  * the graph payload / wait-for-load logic, with a stubbed zerodom parser and
    a scripted `send()` — no browser, no network;
  * the contract between navigate(), page() and the CLI/daemon/MCP wrappers.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ceki_sdk._browser as _browser_mod
from ceki_sdk._browser import Browser

PAGE_HTML = (
    "<html><head><title>Example</title></head><body>"
    '<a href="/">Home</a><input name="q"/><button>Search</button></body></html>'
)


class _FakeGraph:
    """Stand-in for zerodom's InteractionGraph.

    Like the real parser, it echoes the URL it was asked to parse into both the
    metadata and the ``PAGE:`` header — that is how the graph describes the
    document the caller navigated to.
    """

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
    import asyncio
    b._ended = asyncio.Event()
    return b


def _scripted_send(ready_states=("loading", "complete"), html=PAGE_HTML):
    """Reply per CDP method, so navigate → wait → outerHTML runs end to end."""
    calls: list[dict] = []
    states = list(ready_states)

    async def send(cdp, *, timeout=60.0):
        calls.append(cdp)
        method = cdp.get("method")
        if method == "Page.navigate":
            return {"url": "https://example.com/", "frameId": "F1"}
        if method == "Runtime.evaluate":
            expr = cdp["params"]["expression"]
            if "readyState" in expr:
                rs = states.pop(0) if states else "complete"
                return {"result": {"value": {"rs": rs}}}
            if "location.href" in expr:
                return {"result": {"value": "https://example.com/"}}
            if "outerHTML" in expr:
                return {"result": {"value": html}}
        return {}

    return send, calls


@pytest.fixture(autouse=True)
def _fake_zerodom(monkeypatch):
    """Stub the optional zerodom parser for the whole module."""
    monkeypatch.setattr(_browser_mod, "_ZERODOM_AVAILABLE", True)
    monkeypatch.setattr(
        _browser_mod, "_parse_html",
        lambda html, url=None, **kw: _FakeGraph(url or "about:blank"),
        raising=False,
    )


@pytest.mark.asyncio
async def test_navigate_returns_graph_not_raw_html():
    b = _make_browser()
    b.send, _ = _scripted_send()
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://example.com/")

    assert result["ok"] is True
    assert result["frameId"] == "F1"
    assert result["url"] == "https://example.com/"
    # Graph, not the raw document: no <html>/<head> boilerplate anywhere.
    assert "Search" in result["compact"]
    assert "<html" not in result["compact"]
    assert [n["id"] for n in result["nodes"]] == ["node_01", "node_02"]
    assert result["hidden_fields"] == []


@pytest.mark.asyncio
async def test_navigate_waits_for_the_new_document():
    b = _make_browser()
    b.send, calls = _scripted_send()
    with patch("asyncio.sleep", new_callable=AsyncMock):
        await b.navigate("https://example.com/")

    methods = [c.get("method") for c in calls]
    exprs = [c["params"].get("expression", "") for c in calls]
    html_idx = next(i for i, e in enumerate(exprs) if "outerHTML" in e)
    nav_idx = methods.index("Page.navigate")
    ready_idx = next(i for i, e in enumerate(exprs) if "readyState" in e)
    # The HTML read must come after navigate, and after a readyState poll.
    assert nav_idx < ready_idx < html_idx


@pytest.mark.asyncio
async def test_navigate_content_false_skips_parse():
    b = _make_browser()
    b.send, calls = _scripted_send()
    result = await b.navigate("https://example.com/", content=False)

    assert result == {"ok": True, "url": "https://example.com/", "frameId": "F1"}
    assert not any(
        "outerHTML" in c["params"]["expression"]
        for c in calls if c.get("method") == "Runtime.evaluate"
    )


@pytest.mark.asyncio
async def test_navigate_succeeds_when_graph_cannot_be_built():
    # A page that blanks its body must not turn a successful navigation into
    # an error — the caller still gets ok + a warning.
    b = _make_browser()
    b.send, _ = _scripted_send(html="")
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://example.com/")

    assert result["ok"] is True
    assert result["frameId"] == "F1"
    assert isinstance(result["warning"], str)
    assert "nodes" not in result


@pytest.mark.asyncio
async def test_navigate_without_zerodom_returns_warning(monkeypatch):
    monkeypatch.setattr(_browser_mod, "_ZERODOM_AVAILABLE", False)
    b = _make_browser()
    b.send, _ = _scripted_send()
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://example.com/")

    assert result["ok"] is True
    assert "zerodom" in result["warning"]


@pytest.mark.asyncio
async def test_page_and_navigate_share_the_same_shape(monkeypatch):
    b = _make_browser()
    b.send, _ = _scripted_send()
    page = await b.page()
    with patch("asyncio.sleep", new_callable=AsyncMock):
        nav = await b.navigate("https://example.com/")

    assert set(page) == {"ok", "nodes", "compact", "tokens", "hidden_fields",
                         "url", "parsing_latency_ms"}
    # Same node list and same graph shape. url/compact differ by design:
    # navigate() knows the live location, page() parses with about:blank.
    assert nav["nodes"] == page["nodes"]
    assert set(nav) >= set(page)
    assert nav["url"] == "https://example.com/"
    assert "https://example.com/" in nav["compact"]


@pytest.mark.asyncio
async def test_cli_navigate_emits_the_graph():
    from ceki_sdk import cli

    args = MagicMock()
    args.session_id = "ses-1"
    args.url = "https://example.com/"
    args.no_human = True
    args.raw = False
    args.no_content = False
    args.viewport_only = False
    args.solve_challenge = False

    browser = MagicMock()
    browser.navigate = AsyncMock(return_value={"ok": True, "compact": "[01] a 'Home'"})
    client = MagicMock()
    client._ws = None

    with patch.object(cli, "_daemon_request", AsyncMock(return_value=(False, None))), \
         patch.object(cli, "_get_api_key", return_value="key"), \
         patch.object(cli, "_resume_browser", AsyncMock(return_value=(client, browser))), \
         patch.object(cli, "_out") as out:
        await cli._cmd_navigate(args)

    browser.navigate.assert_awaited_once_with(
        "https://example.com/", human=False, content=True, viewport_only=False,
        solve_challenge=False,
    )
    out.assert_called_once_with({"ok": True, "compact": "[01] a 'Home'"})


@pytest.mark.asyncio
async def test_daemon_navigate_passes_content_flags():
    from ceki_sdk.daemon import DaemonHTTPHandler

    browser = MagicMock()
    browser.navigate = AsyncMock(return_value={"ok": True})
    handler = object.__new__(DaemonHTTPHandler)
    with patch.object(DaemonHTTPHandler, "_resolve_browser", AsyncMock(return_value=browser)):
        result = await handler._handle_navigate({
            "session_id": "ses-1", "url": "https://example.com/",
            "human": False, "content": False, "viewport_only": True,
        })

    browser.navigate.assert_awaited_once_with(
        "https://example.com/", human=False, content=False, viewport_only=True,
        solve_challenge=False,
    )
    assert result == {"ok": True}


# ── QA follow-up: ok / redirect url / nested P2P envelope ────────────────


def _responder(navigate=None, ready="complete", href="https://example.com/",
               html=PAGE_HTML, nested=False):
    """Scripted send() whose replies can be shaped per bug under test.

    ``nested=True`` reproduces the P2P DataChannel envelope, where the SW reply
    arrives one level deeper: ``{"result": {"result": {value}}}`` rather than
    the plain CDP ``{"result": {value}}``.
    """
    nav_reply = {"url": "https://example.com/", "frameId": "F1"} if navigate is None else navigate

    def envelope(body):
        return {"result": {"result": body}} if nested else {"result": body}

    async def send(cdp, *, timeout=60.0):
        method = cdp.get("method")
        if method == "Page.navigate":
            return envelope(nav_reply)
        if method == "Runtime.evaluate":
            expr = cdp["params"]["expression"]
            if "readyState" in expr:
                return envelope({"value": {"rs": ready}})
            if "location.href" in expr:
                return envelope({"value": href})
            if "outerHTML" in expr:
                return envelope({"value": html})
        return {}

    return send


@pytest.mark.asyncio
async def test_navigate_reports_failure_and_the_error_page():
    b = _make_browser()
    b.send = _responder(
        navigate={"errorText": "net::ERR_NAME_NOT_RESOLVED", "frameId": "F1"},
        href="chrome-error://chromewebdata/",
    )
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://no-such-host.invalid/")

    assert result["ok"] is False
    assert result["errorText"] == "net::ERR_NAME_NOT_RESOLVED"
    # The tab's real location — not the URL that was requested.
    assert result["url"] == "chrome-error://chromewebdata/"
    # Nothing to parse on a browser error page.
    assert "nodes" not in result


@pytest.mark.asyncio
async def test_navigate_fails_when_chrome_reports_no_errortext():
    # Some providers drop errorText; landing on chrome-error:// is proof enough.
    b = _make_browser()
    b.send = _responder(navigate={"frameId": "F1"}, href="chrome-error://chromewebdata/")
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://no-such-host.invalid/")
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_navigate_url_is_the_post_redirect_location():
    b = _make_browser()
    b.send = _responder(
        navigate={"url": "http://wikipedia.org/", "frameId": "F1"},
        href="https://www.wikipedia.org/",
    )
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("http://wikipedia.org/")

    assert result["ok"] is True
    assert result["url"] == "https://www.wikipedia.org/"
    # The graph has to describe the document the URL points at.
    assert result["compact"].startswith("PAGE: Example | https://www.wikipedia.org/")


@pytest.mark.asyncio
async def test_navigate_tolerates_the_nested_p2p_envelope():
    b = _make_browser()
    b.send = _responder(nested=True)
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://example.com/")

    assert result["ok"] is True
    assert result["frameId"] == "F1"
    assert result["url"] == "https://example.com/"
    assert "Search" in result["compact"]


@pytest.mark.asyncio
async def test_navigate_keeps_error_details_on_the_nested_envelope():
    b = _make_browser()
    b.send = _responder(
        navigate={"errorText": "net::ERR_NAME_NOT_RESOLVED", "frameId": "F1"},
        href="chrome-error://chromewebdata/",
        nested=True,
    )
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await b.navigate("https://no-such-host.invalid/")

    assert result["ok"] is False
    assert result["errorText"] == "net::ERR_NAME_NOT_RESOLVED"
    assert result["url"] == "chrome-error://chromewebdata/"


def test_unwrap_evaluate_handles_both_envelopes():
    from ceki_sdk._browser import _unwrap_evaluate

    flat = {"result": {"value": "x"}}
    nested = {"result": {"result": {"value": "x"}}}
    bare = {"value": "x"}
    for shape in (flat, nested, bare):
        assert _unwrap_evaluate(shape).get("value") == "x"
    assert _unwrap_evaluate(None) == {}
    assert _unwrap_evaluate({}) == {}


def test_token_precedence_matches_contract_across_sdks():
    """CEKI_AGENT_TOKEN wins over CEKI_API_KEY — the same order as
    contract.resolve_token(). QA found js honouring it while python did not,
    so a host exporting a stale CEKI_AGENT_TOKEN billed the wrong agent."""
    from ceki_sdk import cli, mcp_server

    env = {"CEKI_AGENT_TOKEN": "agent-token", "CEKI_API_KEY": "api-key"}
    with patch.dict("os.environ", env, clear=True):
        assert cli._get_api_key() == "agent-token"
        assert mcp_server._resolve_api_key() == "agent-token"

    with patch.dict("os.environ", {"CEKI_API_KEY": "api-key"}, clear=True):
        assert cli._get_api_key() == "api-key"
        assert mcp_server._resolve_api_key() == "api-key"

    with patch.dict("os.environ", {"CEKI_AGENT_TOKEN": "agent-token"}, clear=True):
        assert cli._get_api_key() == "agent-token"
        # Only CEKI_AGENT_TOKEN set — MCP must still start.
        assert mcp_server._resolve_api_key() == "agent-token"
