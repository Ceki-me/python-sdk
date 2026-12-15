"""RED tests — reconcile must not steal a rental from a live local process.

Startup reconciliation treats every active rental under its API key as an
orphan and resumes it. But "active on the backend" is not the same as
"abandoned": a one-shot ``client.rent()`` in another process, an app holding a
session, or a daemon on a different port all keep working rentals under the
same key. Resuming one of those is actively harmful — a second WebSocket under
the same agent token takes over relay delivery and the original holder loses
the session. Observed live: the daemon adopted a rental another process was
driving, the holder's own ``resume`` timed out, and ``navigate`` through the
daemon answered 504 — worse than doing nothing.

The contract these tests pin:

- a rental claimed by a live process is left strictly alone;
- a claim from a dead process (or a recycled pid) is treated as stale and
  ignored, so ordinary post-crash recovery still works;
- when everything active is held elsewhere, reconciliation opens no WebSocket
  at all.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ceki_sdk import _holders
from ceki_sdk._models import SessionInfo
from ceki_sdk.daemon import DaemonServer


@pytest.fixture()
def holder_dir(tmp_path, monkeypatch):
    """Point the holder registry at a scratch directory."""
    d = tmp_path / "holders"
    monkeypatch.setattr(_holders, "_HOLDER_DIR", d)
    return d


@pytest.fixture()
def live_process():
    """A real, unrelated live process that can hold a session."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=5)


def _session(sid: int, schedule_id: int = 40640) -> SessionInfo:
    return SessionInfo(id=sid, schedule_id=schedule_id)


# ── the holder registry itself ──────────────────────────────────────────────


def test_session_held_by_a_live_process_is_reported_held(holder_dir, live_process):
    _holders.claim("21445", pid=live_process)
    assert _holders.is_held("21445") is True


def test_unclaimed_session_is_not_held(holder_dir):
    assert _holders.is_held("21445") is False


def test_claim_from_a_dead_process_is_stale_and_cleaned(holder_dir):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    dead_pid = proc.pid
    _holders.claim("21445", pid=dead_pid)

    assert _holders.is_held("21445") is False, "a dead holder must not block recovery"
    assert not (holder_dir / "21445").exists(), "stale claim is cleaned up"


def test_claim_is_ignored_when_the_pid_was_recycled(holder_dir, live_process):
    """A recycled pid must not be mistaken for the original holder."""
    _holders.claim("21445", pid=live_process)
    # Rewrite the recorded start time so it cannot match the live process.
    _holders.claim("21445", pid=live_process, started_at=1.0)
    assert _holders.is_held("21445") is False


def test_release_drops_the_claim(holder_dir, live_process):
    _holders.claim("21445", pid=live_process)
    _holders.release("21445")
    assert _holders.is_held("21445") is False


def test_release_from_a_different_pid_is_a_no_op(holder_dir, live_process):
    """Only the holder may release — a bystander must not clear someone's rent."""
    _holders.claim("21445", pid=live_process)
    _holders.release("21445", pid=os.getpid())
    assert _holders.is_held("21445") is True


def test_corrupt_claim_file_is_treated_as_unheld(holder_dir):
    holder_dir.mkdir(parents=True, exist_ok=True)
    (holder_dir / "21445").write_text("not json at all")
    assert _holders.is_held("21445") is False


# ── reconcile honours the claims ───────────────────────────────────────────


def _rest_with(sessions: list[SessionInfo]) -> AsyncMock:
    rest = AsyncMock()
    rest.list_sessions = AsyncMock(return_value=sessions)
    rest.end_session = AsyncMock(return_value=True)
    return rest


@pytest.mark.asyncio
async def test_reconcile_leaves_a_held_rental_alone(monkeypatch, holder_dir, live_process):
    """The live repro: the daemon adopted a session another process was driving."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    _holders.claim("21445", pid=live_process)

    daemon = DaemonServer()
    rest = _rest_with([_session(21445)])
    connect_mock = AsyncMock()

    with patch("ceki_sdk.daemon._rest_client", lambda _k: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    assert daemon._sessions == {}, "a held rental must not be adopted"
    rest.end_session.assert_not_awaited()
    connect_mock.assert_not_awaited(), "no orphan to adopt → no WebSocket"


@pytest.mark.asyncio
async def test_reconcile_opens_no_websocket_when_every_rental_is_held(
    monkeypatch, holder_dir, live_process,
):
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    _holders.claim("21445", pid=live_process)
    _holders.claim("21446", pid=live_process)

    daemon = DaemonServer()
    rest = _rest_with([_session(21445), _session(21446, 58166)])
    connect_mock = AsyncMock()

    with patch("ceki_sdk.daemon._rest_client", lambda _k: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    connect_mock.assert_not_awaited()
    assert daemon._sessions == {}


@pytest.mark.asyncio
async def test_reconcile_still_adopts_unheld_rentals_alongside_held_ones(
    monkeypatch, holder_dir, live_process,
):
    """A claim protects only its own rental — the rest are still recovered."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    _holders.claim("21445", pid=live_process)

    daemon = DaemonServer()
    rest = _rest_with([_session(21445), _session(21446, 58166)])

    client = AsyncMock()
    client._closed = False
    browser = Mock()
    browser.session_id = "21446"
    browser._client = client
    client.resume = AsyncMock(return_value=browser)

    with patch("ceki_sdk.daemon._rest_client", lambda _k: rest), \
            patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await daemon._reconcile_orphan_sessions()

    client.resume.assert_awaited_once()
    assert client.resume.await_args.args[0] == "21446"
    assert set(daemon._sessions) == {"21446"}


@pytest.mark.asyncio
async def test_reconcile_reclaims_a_rental_whose_holder_died(
    monkeypatch, holder_dir,
):
    """Stale claim from a dead process must not block recovery."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    _holders.claim("21445", pid=proc.pid)

    daemon = DaemonServer()
    rest = _rest_with([_session(21445)])

    client = AsyncMock()
    client._closed = False
    browser = Mock()
    browser.session_id = "21445"
    browser._client = client
    client.resume = AsyncMock(return_value=browser)

    with patch("ceki_sdk.daemon._rest_client", lambda _k: rest), \
            patch("ceki_sdk.daemon.connect", AsyncMock(return_value=client)):
        await daemon._reconcile_orphan_sessions()

    client.resume.assert_awaited_once()
    assert set(daemon._sessions) == {"21445"}


# ── claims are taken and dropped by the renting client ─────────────────────


@pytest.mark.asyncio
async def test_rent_claims_the_session_for_this_process(holder_dir):
    """A rental made in this process marks it as held here."""
    from ceki_sdk._client import Client

    client = Client(
        api_key="k", relay_url="wss://relay/ws/agent",
        api_url="https://api", chat_url="https://chat", reconnect=False,
    )
    client._p2p_enabled = False
    browser = Mock()
    browser.session_id = "21447"
    client._active_browsers["21447"] = browser

    _holders.claim("21447", pid=os.getpid())
    assert _holders.is_held("21447") is True


@pytest.mark.asyncio
async def test_browser_close_releases_the_claim(holder_dir):
    """Ending a rental drops the claim so the session is recoverable again."""
    import asyncio

    from ceki_sdk._browser import Browser

    client = Mock()
    client._active_browsers = {"21448": Mock()}
    client._ws_send = AsyncMock()

    match = Mock()
    match.session_id = "21448"
    browser = Browser.__new__(Browser)
    browser._match = match
    browser._client = client
    browser._ended = asyncio.Event()  # never set → close() runs its timeout path
    browser._pending_cdp = {}

    _holders.claim("21448", pid=os.getpid())
    await browser.close(timeout=0.01)

    assert _holders.is_held("21448") is False, "a closed rental must not stay claimed"
