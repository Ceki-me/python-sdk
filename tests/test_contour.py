from __future__ import annotations

import http.server
import threading

from ceki_sdk import daemon as dmod
from ceki_sdk._state import ceki_home


def test_ceki_home_defaults_to_dot_ceki(monkeypatch):
    monkeypatch.delenv("CEKI_HOME", raising=False)
    assert ceki_home() == ceki_home.__globals__["Path"].home() / ".ceki"


def test_ceki_home_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CEKI_HOME", str(tmp_path / "dev-home"))
    assert ceki_home() == tmp_path / "dev-home"


def test_pid_file_is_per_port(monkeypatch):
    monkeypatch.delenv("CEKI_DAEMON_PORT", raising=False)
    assert str(dmod.pid_file_for(18777)) == "/tmp/ceki-daemon-18777.pid"
    assert str(dmod.pid_file_for(18778)) == "/tmp/ceki-daemon-18778.pid"
    assert str(dmod.lock_file_for(18778)) == "/tmp/ceki-daemon-18778.lock"


def test_effective_pid_file_uses_port_unless_overridden(monkeypatch):
    monkeypatch.setattr(dmod, "PID_FILE", dmod._LEGACY_PID_FILE)
    monkeypatch.setenv("CEKI_DAEMON_PORT", "18778")
    assert dmod._effective_pid_file() == dmod.pid_file_for(18778)
    # explicit override (tests / operator) wins
    from pathlib import Path

    monkeypatch.setattr(dmod, "PID_FILE", Path("/tmp/custom.pid"))
    assert dmod._effective_pid_file() == Path("/tmp/custom.pid")


def test_same_contour_matches_and_mismatches(monkeypatch):
    monkeypatch.delenv("CEKI_API_URL", raising=False)
    assert dmod.same_contour({"ok": True, "api_url": "https://api.ceki.me"}) is True
    assert dmod.same_contour({"ok": True, "api_url": "https://dev-api.example.test"}) is False
    # pre-field builds: cannot prove a mismatch
    assert dmod.same_contour({"ok": True}) is True


def test_health_ok_ignores_a_foreign_contour_daemon(monkeypatch):
    monkeypatch.delenv("CEKI_API_URL", raising=False)  # prod CLI

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = (
                b'{"ok":true,"pid":1,"version":"2.44.0","sessions":0,'
                b'"runtime":"python","api_url":"https://dev-api.example.test"}'
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        assert dmod._health_ok(port) is False
    finally:
        srv.shutdown()


def test_unit_name_is_per_ceki_home(monkeypatch, tmp_path):
    from ceki_sdk import _autoupdater as au

    monkeypatch.delenv("CEKI_HOME", raising=False)
    assert au.unit_name_for(tmp_path / "home" / ".ceki") == au.UNIT_NAME or (
        au.unit_name_for() == au.UNIT_NAME
    )
    dev_name = au.unit_name_for(tmp_path / "dev-home")
    assert dev_name != au.UNIT_NAME
    assert dev_name.startswith("ceki-autoupdater-")
    assert au.unit_name_for(tmp_path / "dev-home") == dev_name


def test_autoupdater_updates_only_its_own_interpreter(monkeypatch):
    from pathlib import Path

    from ceki_sdk import _autoupdater as au

    calls: list[list[str]] = []

    class _R:
        returncode = 0
        stderr = ""

    def fake_run(cmd, **_k):
        calls.append(cmd)
        return _R()

    monkeypatch.setattr(au.subprocess, "run", fake_run)
    res = au.install_python_package("2.44.0")
    assert res["ok"] is True
    assert len(calls) == 1
    assert calls[0][0] == str(Path(au.sys.executable))


# ── QA findings: same_contour in sync/restart, daemon stop, status, unit env ──


def test_sync_daemon_version_refuses_foreign_contour(monkeypatch):
    from ceki_sdk import _daemon_sync as ds

    monkeypatch.delenv("CEKI_API_URL", raising=False)
    called = []
    res = ds.sync_daemon_version(
        quiet=True,
        probe=lambda: {
            "ok": True, "pid": 1, "version": "0.0.1-old", "sessions": 0,
            "runtime": "python", "api_url": "https://dev-api.example.test",
        },
        restart=lambda: called.append(1) or True,
    )
    assert res is False
    assert called == []


def test_restart_daemon_refuses_foreign_contour(monkeypatch):
    from ceki_sdk import _daemon_sync as ds

    monkeypatch.delenv("CEKI_API_URL", raising=False)
    monkeypatch.setattr(ds, "_health_now", lambda *_a, **_k: {
        "ok": True, "pid": 123, "api_url": "https://dev-api.example.test",
    })
    killed = []
    monkeypatch.setattr(ds.os, "kill", lambda *a, **k: killed.append(a))
    assert ds.restart_daemon() is False
    assert killed == []


def test_daemon_stop_refuses_foreign_contour(monkeypatch, capsys):
    from ceki_sdk import cli as cli_mod

    monkeypatch.delenv("CEKI_API_URL", raising=False)
    monkeypatch.setattr(cli_mod, "_health", lambda *a, **k: {
        "ok": True, "pid": 555, "api_url": "https://dev-api.example.test",
    })
    killed = []
    monkeypatch.setattr(cli_mod.os, "kill", lambda pid, sig: killed.append(pid))
    rc = cli_mod._cmd_daemon_stop()
    assert rc == 6
    assert killed == []
    out = capsys.readouterr()
    assert "another contour" in (out.err + out.out)


def test_unit_content_carries_contour_env(monkeypatch, tmp_path):
    from ceki_sdk import _autoupdater as au

    monkeypatch.setenv("CEKI_HOME", str(tmp_path / "dev-home"))
    monkeypatch.setenv("CEKI_DAEMON_PORT", "18778")
    monkeypatch.setenv("CEKI_API_URL", "https://dev-api.example.test")
    monkeypatch.setenv("CEKI_RELAY_URL", "wss://dev-relay.example.test/ws/agent")
    content = au.unit_content("/usr/bin/python3", 900)
    assert "Environment=CEKI_HOME=" in content
    assert "Environment=CEKI_DAEMON_PORT=18778" in content
    assert "Environment=CEKI_API_URL=https://dev-api.example.test" in content
    assert "Environment=CEKI_RELAY_URL=wss://dev-relay.example.test/ws/agent" in content


def test_restart_sdk_daemon_uses_own_interpreter(monkeypatch):
    from ceki_sdk import _autoupdater as au

    calls: list[list[str]] = []

    class _R:
        returncode = 0

    def fake_run(cmd, **_k):
        calls.append(cmd)
        return _R()

    monkeypatch.setattr(au.subprocess, "run", fake_run)
    assert au.restart_sdk_daemon() is True
    assert calls[0][:3] == [au.sys.executable, "-m", "ceki_sdk.cli"]
    assert "daemon" in calls[0] and "restart" in calls[0]


def test_is_running_does_not_unlink_a_live_foreign_contour_pid_file(monkeypatch, tmp_path):
    """Regression: a foreign-contour daemon that answers /health is alive —
    its pid file must not be treated as stale and deleted."""
    import http.server
    import threading as _threading

    monkeypatch.delenv("CEKI_API_URL", raising=False)  # prod CLI
    monkeypatch.setenv("CEKI_DAEMON_PORT", "18899")
    pid_file = dmod.pid_file_for(18899)
    pid_file.write_text("424242")
    try:
        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = (
                    b'{"ok":true,"pid":424242,"version":"2.44.0","sessions":0,'
                    b'"runtime":"python","api_url":"https://dev-api.example.test"}'
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 18899), _H)
        t = _threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            monkeypatch.setattr(dmod, "PID_FILE", dmod._LEGACY_PID_FILE)
            assert dmod.is_running() is False
            assert pid_file.exists(), "foreign contour daemon is alive — its pid file must stay"
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        pid_file.unlink(missing_ok=True)


def test_is_running_still_cleans_stale_pid_file_when_nothing_answers(monkeypatch):
    monkeypatch.setenv("CEKI_DAEMON_PORT", "18898")
    pid_file = dmod.pid_file_for(18898)
    pid_file.write_text("999999")
    try:
        monkeypatch.setattr(dmod, "PID_FILE", dmod._LEGACY_PID_FILE)
        assert dmod.is_running() is False
        assert not pid_file.exists(), "stale pid file with nothing answering is still cleaned"
    finally:
        pid_file.unlink(missing_ok=True)
