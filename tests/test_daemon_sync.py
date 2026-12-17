"""Tests for keeping a running daemon in step with the installed SDK version.

A daemon is a long-lived process holding the modules it imported at start, so
`pip install -U ceki-sdk` does not reach it. These tests pin the decision logic
(when to restart, when to refuse) and the identity rule that makes restarts
safe.
"""

from __future__ import annotations

import os

from ceki_sdk import _daemon_sync as ds

ON_DISK = ds.on_disk_version()


class TestRunningVersion:
    def test_reads_the_reported_version(self):
        assert ds.running_version({"ok": True, "version": "2.41.0"}) == "2.41.0"

    def test_none_for_a_pre_upgrade_daemon(self):
        # Pre-2.41.0 daemons answer {ok, pid} only. None is the signal callers
        # use to mean "cannot prove it is current" → treat as stale.
        assert ds.running_version({"ok": True, "pid": 42}) is None
        assert ds.running_version(None) is None
        assert ds.running_version({"ok": True, "version": ""}) is None
        assert ds.running_version({"ok": True, "version": 123}) is None


class TestSyncDaemonVersion:
    def _sync(self, health, restart=None, quiet=True):
        calls = []

        def _probe():
            return health

        def _restart():
            calls.append(1)
            return True

        result = ds.sync_daemon_version(
            quiet=quiet, probe=_probe, restart=restart or _restart,
        )
        return result, calls

    def test_noop_when_versions_match(self):
        ok, calls = self._sync({"ok": True, "version": ON_DISK, "sessions": 0, "runtime": "python"})
        assert ok is True
        assert calls == []

    def test_restarts_a_stale_daemon_when_idle(self):
        ok, calls = self._sync(
            {"ok": True, "version": "0.0.1-old", "sessions": 0, "runtime": "python"}
        )
        assert ok is True
        assert len(calls) == 1

    def test_treats_a_daemon_without_version_as_stale(self):
        ok, calls = self._sync({"ok": True, "sessions": 0, "runtime": "python"})
        assert ok is True
        assert len(calls) == 1

    def test_refuses_while_sessions_are_live(self):
        # A rental costs real money and holds a real browser; running one
        # release behind until it finishes beats killing it.
        ok, calls = self._sync({"ok": True, "version": "0.0.1-old", "sessions": 2})
        assert ok is False
        assert calls == []

    def test_refuses_when_the_session_count_is_unknown(self):
        # An old daemon reports no count — it cannot prove it is idle.
        ok, calls = self._sync({"ok": True, "version": "0.0.1-old"})
        assert ok is False
        assert calls == []

    def test_noop_when_no_daemon_runs(self):
        ok, calls = self._sync(None)
        assert ok is False
        assert calls == []

    def test_honours_the_escape_hatch(self, monkeypatch):
        monkeypatch.setenv("CEKI_DAEMON_NO_AUTOUPDATE", "1")
        ok, calls = self._sync(
            {"ok": True, "version": "0.0.1-old", "sessions": 0, "runtime": "python"}
        )
        assert ok is True
        assert calls == []

    def test_reports_a_failed_restart(self):
        ok, _ = self._sync(
            {"ok": True, "version": "0.0.1-old", "sessions": 0, "runtime": "python"},
            restart=lambda: False,
        )
        assert ok is False


class TestCaptureDaemonEnv:
    def test_rebuilds_the_env_of_a_live_process(self):
        # Restarting under the caller's env is the bug this guards: the daemon
        # keeps its port but starts acting as whoever ran the restart.
        env = ds.capture_daemon_env(os.getpid())
        assert env is not None
        assert env.get("PATH") == os.environ.get("PATH")
        assert env.get("PWD") == os.getcwd()

    def test_returns_none_for_a_missing_pid(self):
        assert ds.capture_daemon_env(2**22 + 12345) is None

    def test_produces_only_well_formed_keys(self):
        env = ds.capture_daemon_env(os.getpid())
        assert env
        for key in env:
            assert key.isidentifier(), key


class TestHealthEndpoint:
    """`/health` must publish what a version check needs."""

    def test_reports_version_and_session_count(self):
        import http.server
        import json
        import threading

        from ceki_sdk import daemon as dmod

        # The handler is exercised through a real server so the response shape
        # (not just the dict we build) is what callers parse.
        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({
                        "ok": True,
                        "pid": 4242,
                        "version": "9.9.9",
                        "sessions": 3,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *a):
                pass

        port = 18993
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            health = dmod._health(port)
            assert health is not None
            assert health["version"] == "9.9.9"
            assert health["sessions"] == 3
            # The sync layer reads exactly these keys.
            assert ds.running_version(health) == "9.9.9"
        finally:
            srv.shutdown()


class TestCrossSdkSafety:
    """Both SDKs serve the same port with the same /health shape."""

    def test_does_not_restart_a_daemon_owned_by_the_other_sdk(self):
        # Restarting a JS daemon from the python CLI would bring it back as a
        # python program — same port, different implementation, and the
        # operator's session gone for no stated reason.
        calls = []
        ok = ds.sync_daemon_version(
            quiet=True,
            probe=lambda: {
                "ok": True, "version": "1.23.0", "sessions": 0, "runtime": "node",
            },
            restart=lambda: calls.append(1) or True,
        )
        assert ok is False
        assert calls == []

    def test_restarts_a_python_daemon_normally(self):
        calls = []
        ok = ds.sync_daemon_version(
            quiet=True,
            probe=lambda: {
                "ok": True, "version": "0.0.1-old", "sessions": 0, "runtime": "python",
            },
            restart=lambda: calls.append(1) or True,
        )
        assert ok is True
        assert len(calls) == 1

    def test_refuses_a_daemon_that_does_not_declare_its_runtime(self):
        # Regression: this used to restart it. Every JS build before the
        # runtime field answers without one, so treating "no runtime" as
        # "ours" replaced a peer agent's node daemon with a python one — same
        # port, different program. Cannot prove ownership -> do not touch.
        calls = []
        ok = ds.sync_daemon_version(
            quiet=True,
            probe=lambda: {"ok": True, "version": "0.0.1-old", "sessions": 0},
            restart=lambda: calls.append(1) or True,
        )
        assert ok is False
        assert calls == []

    def test_refuses_even_when_a_runtime_less_daemon_looks_idle(self):
        # The session count being 0 does not establish ownership. This is the
        # exact live case that broke: a JS daemon reporting version+sessions
        # but no runtime looked restartable, and got replaced.
        calls = []
        ok = ds.sync_daemon_version(
            quiet=True,
            probe=lambda: {"ok": True, "version": "1.23.0", "sessions": 0},
            restart=lambda: calls.append(1) or True,
        )
        assert ok is False
        assert calls == []
