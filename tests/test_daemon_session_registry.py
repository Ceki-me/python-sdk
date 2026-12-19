"""The daemon registry must survive a replaced shared client.

All rentals of one API key share the daemon's single relay client. A rent that
timed out used to drop that client AND every session on it — one worker's
failed rent wiped every other worker's live rental out of `_sessions`, and
every command on them answered `session not found`. These tests pin the mirror
of the JS fix: drop leaves sessions in place, a fresh client re-attaches them,
`/adopt` registers a session the daemon never knew, and a session whose client
was replaced is healed before a handler uses it.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ceki_sdk._exceptions import SessionNotFound
from ceki_sdk.daemon import DaemonHTTPHandler, DaemonServer


def _make_handler(daemon: DaemonServer) -> DaemonHTTPHandler:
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


def _make_client(key: str) -> Mock:
    client = AsyncMock()
    client.api_key = key
    client._closed = False
    client._ws = Mock()
    return client


@pytest.mark.asyncio
async def test_drop_client_keeps_the_sessions_other_workers_hold():
    daemon = DaemonServer()
    client = _make_client("key")
    daemon._clients["key"] = client
    live = _make_browser("sess-other", client)
    daemon._sessions["sess-other"] = live

    await daemon._drop_client("key", client)

    assert "key" not in daemon._clients
    assert daemon._sessions == {"sess-other": live}
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_rent_timeout_re_attaches_other_session_on_fresh_client():
    daemon = DaemonServer()
    handler = _make_handler(daemon)

    poisoned = _make_client("key")
    poisoned.rent = AsyncMock(side_effect=TimeoutError("rent timed out"))
    live = _make_browser("sess-other", poisoned)
    daemon._clients["key"] = poisoned
    daemon._sessions["sess-other"] = live

    fresh = _make_client("key")
    reattached = _make_browser("sess-other", fresh)
    fresh.rent = AsyncMock(return_value=_make_browser("sess-new", fresh))
    fresh.resume = AsyncMock(return_value=reattached)

    connect_mock = AsyncMock(side_effect=[fresh])
    with patch("ceki_sdk.daemon.connect", connect_mock):
        res = await handler._handle_rent({"api_key": "key", "schedule": 5})

    assert res["session_id"] == "sess-new"
    # Re-attach runs as a background task after the fresh client opens.
    for _ in range(50):
        if daemon._sessions.get("sess-other") is reattached:
            break
        await asyncio.sleep(0.01)
    # The other worker's session was never dropped and is resumed on the fresh
    # client.
    fresh.resume.assert_awaited_once_with("sess-other")
    assert daemon._sessions["sess-other"] is reattached
    assert daemon._sessions["sess-new"]._client is fresh


@pytest.mark.asyncio
async def test_adopt_resumes_a_session_the_daemon_does_not_know():
    daemon = DaemonServer()
    handler = _make_handler(daemon)
    client = _make_client("key")
    browser = _make_browser("sess-oneshot", client)
    browser.schedule_id = 55
    client.resume = AsyncMock(return_value=browser)
    connect_mock = AsyncMock(return_value=client)

    with patch("ceki_sdk.daemon.connect", connect_mock):
        res = await handler._handle_adopt({"session_id": "sess-oneshot", "api_key": "key"})

    assert res == {"session_id": "sess-oneshot", "adopted": True, "schedule_id": 55}
    assert daemon._sessions["sess-oneshot"] is browser
    client.resume.assert_awaited_once_with("sess-oneshot")

    # A second adopt for a held session does nothing.
    again = await handler._handle_adopt({"session_id": "sess-oneshot", "api_key": "key"})
    assert again["adopted"] is False
    client.resume.assert_awaited_once()


@pytest.mark.asyncio
async def test_adopt_answers_session_not_found_for_a_reaped_rental():
    daemon = DaemonServer()
    handler = _make_handler(daemon)
    client = _make_client("key")
    client.resume = AsyncMock(side_effect=SessionNotFound("session not found: sess-dead"))
    with patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        with pytest.raises(SessionNotFound):
            await handler._handle_adopt({"session_id": "sess-dead", "api_key": "key"})
    assert "sess-dead" not in daemon._sessions


@pytest.mark.asyncio
async def test_session_for_heals_an_entry_whose_client_was_replaced():
    daemon = DaemonServer()

    old = _make_client("key")
    new = _make_client("key")
    daemon._clients["key"] = new
    stale = _make_browser("sess-1", old)
    healed = _make_browser("sess-1", new)
    new.resume = AsyncMock(return_value=healed)
    daemon._sessions["sess-1"] = stale

    with patch("ceki_sdk.daemon.connect", AsyncMock(return_value=new)):
        res = await daemon._session_for("sess-1")

    assert res is healed
    new.resume.assert_awaited_once_with("sess-1")
    assert daemon._sessions["sess-1"] is healed


@pytest.mark.asyncio
async def test_stop_reports_session_not_found_for_unknown_sid():
    daemon = DaemonServer()
    handler = _make_handler(daemon)
    with pytest.raises(SessionNotFound):
        await handler._handle_stop({"session_id": "nope"})


@pytest.mark.asyncio
async def test_late_match_is_adopted_into_the_registry():
    daemon = DaemonServer()
    client = _make_client("key")
    adopted = _make_browser("sess-late", client)
    client.resume = AsyncMock(return_value=adopted)
    with patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await daemon._on_late_match("key", Mock(session_id="sess-late"))
    assert daemon._sessions["sess-late"] is adopted


@pytest.mark.asyncio
async def test_chat_send_image_runs_on_the_held_browser():
    daemon = DaemonServer()
    handler = _make_handler(daemon)
    client = _make_client("key")
    browser = _make_browser("sess-chat", client)
    browser.chat = Mock()
    browser.chat.send = AsyncMock()
    browser.chat.send_image = AsyncMock(return_value={"message_id": "img-1"})
    daemon._sessions["sess-chat"] = browser

    res = await handler._handle_chat_send_image({
        "session_id": "sess-chat", "file_path": "/tmp/a.png", "text": "caption",
    })
    assert res == {"message_id": "img-1"}
    browser.chat.send.assert_awaited_once_with("caption")
    browser.chat.send_image.assert_awaited_once()
    await asyncio.sleep(0)
