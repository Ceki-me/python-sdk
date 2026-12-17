"""RED tests — a daemon restart leaves live rentals orphaned.

A rental is a backend row plus an object in the daemon's memory. ``_sessions``
is an in-memory dict, so a restarted process comes up blind: ``ceki page <sid>``
answers ``session not found`` while the backend still lists the rental as
active and the provider keeps the browser slot busy. Nothing ever closes them
— they sit until the schedule's ``max_sessions`` cap or a manual admin end.

Two independent defects are covered here:

A) startup reconciliation — a daemon that comes up with a known API key must
   look at ``GET /api/agent/sessions?active=1`` for that key and either adopt
   each rental (``resume``, so the session becomes controllable again) or end
   it (``POST /api/sessions/:id/end``, so it stops billing and frees the
   browser). Today it does neither.

B) stop targeting — ``/tmp/ceki-daemon.pid`` is a single fixed path with no
   port in it, so two daemons (18777 + a ``CEKI_DAEMON_PORT`` one) overwrite
   each other's pid. ``daemon stop`` then SIGTERMs whatever the file names
   instead of the process actually answering ``/health`` on the port it just
   probed — the daemon serving requests keeps running, rentals and all.
"""

from __future__ import annotations

import asyncio
import signal

import pytest

from ceki_sdk import cli
from ceki_sdk._models import SessionInfo
from ceki_sdk.daemon import DaemonServer


def _session_info(sid: int, schedule_id: int = 40640) -> SessionInfo:
    return SessionInfo(id=sid, schedule_id=schedule_id)


def _mock_client(*, sessions: list[SessionInfo], resume_side_effect=None) -> tuple:
    """Build the REST probe client, the relay client, and the connect mock.

    Reconciliation reads the active list over REST first and only opens a WS
    when it has something to re-claim, so the two are separate objects.
    """
    from unittest.mock import AsyncMock, Mock

    rest = AsyncMock()
    rest.list_sessions = AsyncMock(return_value=sessions)
    rest.end_session = AsyncMock(return_value=True)

    client = AsyncMock()
    client._closed = False

    if resume_side_effect is not None:
        client.resume = AsyncMock(side_effect=resume_side_effect)
    else:
        browsers = {}
        for info in sessions:
            browser = Mock()
            browser.session_id = str(info.id)
            browser.schedule_id = info.schedule_id
            browser._client = client
            browsers[str(info.id)] = browser

        async def _resume(session_id: str, **_kwargs):
            return browsers[session_id]

        client.resume = AsyncMock(side_effect=_resume)

    return rest, client, AsyncMock(return_value=client)


# ── A) startup reconciliation ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_startup_adopts_live_rentals_held_by_its_own_api_key(monkeypatch):
    """A rental still active on the backend is resumed into ``_sessions``.

    Adopting is the preferred outcome: the rental is already paid for and the
    browser is up, so the operator keeps a working session instead of losing
    one to a daemon restart.
    """
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    rest, client, connect_mock = _mock_client(sessions=[_session_info(21339)])

    from unittest.mock import patch

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    connect_mock.assert_awaited_once()
    assert daemon._clients["key"] is client
    assert set(daemon._sessions) == {"21339"}
    assert daemon._sessions["21339"]._client is client
    rest.end_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_ends_live_rentals_that_cannot_be_resumed(monkeypatch):
    """An un-resumable rental must be ended via the API, not silently dropped.

    ``resume`` fails when the relay no longer holds the session (provider gone,
    grace expired). Leaving the backend row open is what bills the host and
    blocks the browser slot, so the daemon has to close it explicitly.
    """
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    rest, client, connect_mock = _mock_client(
        sessions=[_session_info(21339), _session_info(21340, 58166)],
        resume_side_effect=TimeoutError("resume timed out"),
    )

    from unittest.mock import patch

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    assert daemon._sessions == {}
    ended = sorted(call.args[0] for call in rest.end_session.await_args_list)
    assert ended == ["21339", "21340"]
    # A client that holds nothing must not be left cached with a live socket.
    assert daemon._clients == {}
    client.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_reconcile_opens_no_websocket_when_nothing_is_orphaned(monkeypatch):
    """A clean start must touch REST only.

    Opening a second WS under the same agent token takes over relay delivery
    and kills the CDP of whoever was connected — so a daemon coming up with
    nothing to recover has no business connecting at all.
    """
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    rest, _client, connect_mock = _mock_client(sessions=[])

    from unittest.mock import patch

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    connect_mock.assert_not_awaited()
    assert daemon._clients == {}
    assert daemon._sessions == {}


@pytest.mark.asyncio
async def test_startup_reconcile_is_a_noop_without_an_api_key(monkeypatch):
    """No token in the environment → nothing to reconcile, and no crash.

    The daemon can legitimately start without one (a rent supplies its own
    key); reconciliation must stay out of the way in that case.
    """
    monkeypatch.delenv("CEKI_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("CEKI_API_KEY", raising=False)
    daemon = DaemonServer()

    from unittest.mock import AsyncMock as _AsyncMock
    from unittest.mock import patch

    connect_mock = _AsyncMock()
    with patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    connect_mock.assert_not_awaited()
    assert daemon._sessions == {}
    assert daemon._clients == {}


@pytest.mark.asyncio
async def test_startup_reconcile_survives_an_unreachable_api(monkeypatch):
    """A backend hiccup must not take the daemon down on startup."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    rest, _client, connect_mock = _mock_client(sessions=[])
    from unittest.mock import AsyncMock as _AsyncMock

    rest.list_sessions = _AsyncMock(side_effect=RuntimeError("502 bad gateway"))

    from unittest.mock import patch

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()  # must not raise

    connect_mock.assert_not_awaited()
    assert daemon._sessions == {}


@pytest.mark.asyncio
async def test_startup_reconcile_skips_sessions_already_held(monkeypatch):
    """Re-running reconciliation is harmless — held rentals are not resumed twice."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    rest, client, connect_mock = _mock_client(sessions=[_session_info(21339)])
    existing = object()
    daemon._sessions["21339"] = existing
    daemon._clients["key"] = client

    from unittest.mock import patch

    with patch("ceki_sdk.daemon._rest_client", lambda _key: rest), \
            patch("ceki_sdk.daemon.connect", connect_mock):
        await daemon._reconcile_orphan_sessions()

    assert daemon._sessions["21339"] is existing
    connect_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_startup_runs_reconciliation_as_a_task(monkeypatch):
    """``start()`` must actually kick reconciliation off, not just define it."""
    monkeypatch.setenv("CEKI_AGENT_TOKEN", "key")
    daemon = DaemonServer()
    called = asyncio.Event()

    async def _fake_reconcile() -> None:
        called.set()

    monkeypatch.setattr(daemon, "_reconcile_orphan_sessions", _fake_reconcile)

    loop = asyncio.get_running_loop()
    task = daemon._schedule_startup_reconcile(loop)

    assert task is not None
    await asyncio.wait_for(called.wait(), timeout=1)


# ── B) stop targets the live daemon, not a stale pid file ───────────────────


def test_daemon_stop_kills_the_pid_answering_health(tmp_path, monkeypatch):
    """Two daemons share ``/tmp/ceki-daemon.pid``; the file may name the other one.

    Live evidence: the file held 382267 (the ``CEKI_DAEMON_PORT=19999`` daemon)
    while 380357 served :18777. Killing the file's pid stops a daemon nobody
    was talking to and leaves the real one — with its rentals — running.
    """
    pid_file = tmp_path / "ceki-daemon.pid"
    pid_file.write_text("382267")

    monkeypatch.setattr(cli, "PID_FILE", pid_file)
    monkeypatch.setattr(cli, "_health", lambda *a, **k: {"ok": True, "pid": 380357})
    monkeypatch.setattr(cli, "is_running", lambda *a, **k: False)

    killed: list[int] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))

    cli._cmd_daemon_stop()

    assert killed == [380357], "must SIGTERM the daemon that answered /health"


def test_daemon_stop_still_works_when_the_file_is_correct(tmp_path, monkeypatch):
    """The common case — file and health agree — keeps killing that pid."""
    pid_file = tmp_path / "ceki-daemon.pid"
    pid_file.write_text("380357")

    monkeypatch.setattr(cli, "PID_FILE", pid_file)
    monkeypatch.setattr(cli, "_health", lambda *a, **k: {"ok": True, "pid": 380357})
    monkeypatch.setattr(cli, "is_running", lambda *a, **k: False)

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    cli._cmd_daemon_stop()

    assert killed == [(380357, signal.SIGTERM)]


def test_daemon_stop_does_not_kill_a_pid_that_is_not_a_ceki_daemon(tmp_path, monkeypatch):
    """A leftover file naming a recycled pid must never SIGTERM an innocent process."""
    pid_file = tmp_path / "ceki-daemon.pid"
    pid_file.write_text("999999")  # recycled / unrelated process

    monkeypatch.setattr(cli, "PID_FILE", pid_file)
    monkeypatch.setattr(cli, "_health", lambda *a, **k: None)  # nothing answering
    monkeypatch.setattr(cli, "is_running", lambda *a, **k: False)

    killed: list[int] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))

    cli._cmd_daemon_stop()

    assert killed == []
    assert not pid_file.exists(), "stale pid file should be cleaned up"
