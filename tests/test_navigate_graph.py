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
    """Stand-in for zerodom's InteractionGraph."""

    hidden_fields: list = []

    def to_json(self) -> str:
        return json.dumps({
            "nodes": [
                {"id": "node_01", "type": "a", "role": "link", "label": "Home",
                 "selector": "body > a", "action": "click", "href": "/"},
                {"id": "node_02", "type": "button", "role": "button", "label": "Search",
                 "selector": "body > button", "action": "click", "href": None},
            ],
            "metadata": {"url": "https://example.com/", "parsing_latency_ms": 4},
        })

    def to_compact_text(self) -> str:
        return "PAGE: Example | https://example.com/\n[01] a 'Home'\n[02] button 'Search'"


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
    monkeypatch.setattr(_browser_mod, "_parse_html", lambda *a, **kw: _FakeGraph(), raising=False)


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
    for key in ("nodes", "compact", "url"):
        assert nav[key] == page[key]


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
    )
    assert result == {"ok": True}
