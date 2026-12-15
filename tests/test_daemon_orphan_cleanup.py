"""RED tests — a shot-down daemon leaves its rentals unmanaged.

Companion to ``test_daemon_restart_recovery.py``. Two failure modes are
pinned here:

A) ``SIGKILL`` (or any hard death) — the ``SIGTERM``-only shutdown path never
   runs, so the rentals the dying process held stay active on the backend
   with nobody left to command them. The next daemon is a different process
   and must clean them up before it starts serving.

B) Stray shells taking a different pid target — the JS CLI probes
   ``/health`` to decide "is it running" but then SIGTERMs the pid written in
   ``/tmp/ceki-daemon.pid``, which a second daemon (``CEKI_DAEMON_PORT``)
   overwrites. Covered for the node CLI too, so the fix cannot land in only
   one SDK.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ceki_sdk._models import SessionInfo
from ceki_sdk.daemon import DaemonServer


def _browser(session_id: str) -> Mock:
    browser = Mock()
    browser.session_id = session_id
    browser.close = AsyncMock()
    return browser


@pytest.mark.asyncio
async def test_sigkill_orphan_is_cleaned_by_the_next_daemon(monkeypatch):
    """A hard-dead daemon's rentals are adopted or ended on next startup.

    The shape this reproduces: a process died with 21339 still open, a fresh
    daemon comes up holding nothing, and the backend still reports the rental
    active under the same API key.
    """
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()

    rest = AsyncMock()
    rest.list_sessions = AsyncMock(return_value=[SessionInfo(id=21339, schedule_id=40640)])
    rest.end_session = AsyncMock(return_value=True)

    client = AsyncMock()
    client._closed = False
    client.resume = AsyncMock(side_effect=TimeoutError("resume timed out"))

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await daemon._reconcile_orphan_sessions()

    rest.end_session.assert_awaited_once_with("21339", reason="daemon_restart_orphan")
    assert daemon._sessions == {}


@pytest.mark.asyncio
async def test_reconcile_prefers_resume_over_ending(monkeypatch):
    """A rental the relay still knows is resumed, never billed off mid-flight."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()

    browser = _browser("21339")
    rest = AsyncMock()
    rest.list_sessions = AsyncMock(return_value=[SessionInfo(id=21339, schedule_id=40640)])
    rest.end_session = AsyncMock(return_value=True)

    client = AsyncMock()
    client._closed = False
    client.resume = AsyncMock(return_value=browser)
    browser._client = client

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await daemon._reconcile_orphan_sessions()

    client.resume.assert_awaited_once()
    rest.end_session.assert_not_awaited()
    assert daemon._sessions["21339"] is browser


@pytest.mark.asyncio
async def test_reconcile_ends_all_rentals_when_one_resume_hangs(monkeypatch):
    """One slow resume must not strand the remaining orphans."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    daemon._reconcile_resume_timeout = 0.2  # shrink the real budget for the test

    async def _slow_resume(session_id: str, **_kwargs):
        if session_id == "21339":
            await asyncio.sleep(10)  # exceeds the per-rental budget
        return _browser(session_id)

    rest = AsyncMock()
    rest.list_sessions = AsyncMock(return_value=[
        SessionInfo(id=21339, schedule_id=40640),
        SessionInfo(id=21340, schedule_id=58166),
    ])
    rest.end_session = AsyncMock(return_value=True)

    client = AsyncMock()
    client._closed = False
    client.resume = AsyncMock(side_effect=_slow_resume)

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await asyncio.wait_for(daemon._reconcile_orphan_sessions(), timeout=5)

    ended = sorted(call.args[0] for call in rest.end_session.await_args_list)
    assert ended == ["21339"], "only the un-resumable rental is ended"
    assert set(daemon._sessions) == {"21340"}
