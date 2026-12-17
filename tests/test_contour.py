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
