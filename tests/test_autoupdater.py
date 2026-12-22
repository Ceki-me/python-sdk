from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

# Keep tests from writing to the real ~/.ceki/autoupdater-state.json.
os.environ.setdefault(
    "CEKI_AUTOUPDATER_STATE",
    str(Path(tempfile.gettempdir()) / f"ceki-autoupdater-state-test-{os.getpid()}.json"),
)

from ceki_sdk import _autoupdater as au
from ceki_sdk import _provider as prov


def _no_log(*_a, **_k):
    """Keep tests from writing to the real ~/.ceki/autoupdater.log."""
    return None


def _spec(**over):
    base = {
        "name": "provider-40640",
        "token": "tok",
        "schedule": 40640,
        "flavor": "chromium",
        "image": prov.DEFAULT_IMAGE,
        "runImage": prov.DEFAULT_IMAGE,
        "source": "auto",
        "env": {},
        "daemon": True,
        "container": "ceki-provider-provider-40640",
        "createdAt": "2026-12-17T00:00:00Z",
        "currentDigest": "sha256:old",
    }
    base.update(over)
    return base


def test_is_newer():
    assert au.is_newer("2.44.0", "2.43.0") is True
    assert au.is_newer("2.43.1", "2.43.0") is True
    assert au.is_newer("2.43.0", "2.43.0") is False
    assert au.is_newer("2.42.9", "2.43.0") is False
    assert au.is_newer(None, "2.43.0") is False
    assert au.is_newer("garbage", "2.43.0") is False


def test_parse_image_ref():
    assert au.parse_image_ref("iwedmak/provider:latest") == ("hub", "iwedmak/provider", "latest")
    assert au.parse_image_ref("ghcr.io/ceki-me/docker-browser:latest") == (
        "ghcr", "ceki-me/docker-browser", "latest",
    )


def test_provider_update_skips_same_digest():
    spec = _spec(currentDigest="sha256:new")
    with patch.object(prov, "container_running", return_value=False):
        res = au.update_provider_image(spec, digest_fn=lambda _: "sha256:new")
    assert res["action"] == "skip"


def test_provider_update_defers_with_active_sessions():
    spec = _spec()
    with patch.object(prov, "container_running", return_value=True):
        res = au.update_provider_image(
            spec,
            digest_fn=lambda _: "sha256:new",
            active_fn=lambda t, a: 2,
            runner=lambda argv: 0,
        )
    assert res["action"] == "deferred_busy"
    assert spec["currentDigest"] == "sha256:old"
    assert spec["lastAttempt"]["result"] == "deferred_busy"


def test_provider_update_defers_when_sessions_unknown():
    spec = _spec()
    with patch.object(prov, "container_running", return_value=True):
        res = au.update_provider_image(
            spec,
            digest_fn=lambda _: "sha256:new",
            active_fn=lambda t, a: None,
            runner=lambda argv: 0,
        )
    assert res["action"] == "deferred_busy"


def _runner_factory(online):
    calls = []

    def runner(argv):
        calls.append(argv)
        return 0

    return runner, calls


def test_provider_update_rolls_back_and_notifies():
    spec = _spec()
    notified = []
    runner, calls = _runner_factory(False)
    with patch.object(prov, "container_running", return_value=True):
        res = au.update_provider_image(
            spec,
            digest_fn=lambda _: "sha256:new",
            active_fn=lambda t, a: 0,
            online_fn=lambda t, a: False,
            runner=runner,
            wait_sec=0.001,
            sleep=lambda s: None,
            notify=lambda s, info: notified.append(info),
        )
    assert res["action"] == "rolled_back"
    assert spec["currentDigest"] == "sha256:old"
    assert len(notified) == 1
    assert notified[0]["toDigest"] == "sha256:new"
    # recreate + rollback both happened
    runs = [c for c in calls if c[:2] == ["docker", "run"]]
    assert len(runs) == 2


def test_provider_update_gives_up_after_three_attempts():
    spec = _spec()
    runner, _ = _runner_factory(False)
    with patch.object(prov, "container_running", return_value=True):
        for _ in range(au.MAX_ATTEMPTS_PER_DIGEST):
            au.update_provider_image(
                spec,
                digest_fn=lambda _: "sha256:new",
                active_fn=lambda t, a: 0,
                online_fn=lambda t, a: False,
                runner=runner,
                wait_sec=0.001,
                sleep=lambda s: None,
            )
    assert "sha256:new" in spec["failedDigests"]
    res = au.update_provider_image(
        spec,
        digest_fn=lambda _: "sha256:new",
        active_fn=lambda t, a: 0,
        online_fn=lambda t, a: True,
        runner=runner,
        wait_sec=0.001,
        sleep=lambda s: None,
    )
    assert res["action"] == "skip"


def test_notify_only_on_exhausted():
    spec = _spec()
    notified = []
    runner, _ = _runner_factory(False)
    with patch.object(prov, "container_running", return_value=True):
        for i in range(au.MAX_ATTEMPTS_PER_DIGEST):
            au.update_provider_image(
                spec,
                digest_fn=lambda _: "sha256:new",
                active_fn=lambda t, a: 0,
                online_fn=lambda t, a: False,
                runner=runner,
                wait_sec=0.001,
                sleep=lambda s: None,
                notify=lambda s, info: notified.append(info),
                only_on_exhausted=True,
            )
            assert len(notified) == (1 if i == 2 else 0)


def test_tick_updates_sdk_only_when_daemon_idle():
    with patch.object(au, "installed_version", return_value="2.43.0"), \
         patch.object(au, "latest_pypi_version", return_value="2.44.0"), \
         patch.object(au, "daemon_session_count", return_value=2), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install:
        rep = au.tick(skip_providers=True)
    assert install.called is False
    assert rep["sdk"]["ok"] is False
    assert "busy" in rep["sdk"]["detail"]


def test_tick_updates_sdk_when_idle():
    with patch.object(au, "installed_version", return_value="2.43.0"), \
         patch.object(au, "latest_pypi_version", return_value="2.44.0"), \
         patch.object(au, "daemon_session_count", return_value=0), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(
             au, "install_python_package",
             return_value={"ok": True, "envs": ["/x"], "errors": []},
         ) as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True) as restart:
        rep = au.tick(skip_providers=True)
    assert install.called
    assert restart.called
    assert rep["sdk"]["ok"] is True


def test_tick_skips_when_up_to_date():
    with patch.object(au, "installed_version", return_value="2.43.0"), \
         patch.object(au, "latest_pypi_version", return_value="2.43.0"), \
         patch.object(au, "daemon_session_count", return_value=0), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install:
        rep = au.tick(skip_providers=True)
    assert install.called is False
    assert "up to date" in rep["sdk"]["detail"]


def test_build_run_args_daemon_proxy_env():
    spec = _spec(
        daemon=True,
        maxSessions=3,
        daemonPort=17890,
        cdpStart=9223,
        displayStart=151,
        proxy="http://u:p@h:3128",
        proxyBypass=".ceki.me,.example.test",
        envFile="/abs/p.env",
        env={"FOO": "bar"},
    )
    args = prov.build_run_args(spec)
    joined = " ".join(args)
    assert args[:4] == ["run", "-d", "--name", "ceki-provider-provider-40640"]
    assert "CEKI_DAEMON=1" in joined
    assert "CEKI_PROXY_URL=http://u:p@h:3128" in joined
    assert "--env-file /abs/p.env" in joined
    assert "FOO=bar" in joined


# ── autoupdater: force update after long busy ─────────────────────────────

def test_force_updates_busy_daemon_after_window():
    state = au.note_busy({}, "2.45.0", now=1_000_000.0)
    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.0"), \
         patch.object(au, "daemon_session_count", return_value=2), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(
             au, "install_python_package",
             return_value={"ok": True, "envs": ["/x"], "errors": []},
         ) as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True) as restart:
        rep = au.tick(
            skip_providers=True,
            now=lambda: 1_000_000.0 + au.FORCE_UPDATE_AFTER_SEC + 1,
            read_state_fn=lambda: state,
            write_state_fn=lambda s: None,
            force_enabled_fn=lambda: True,
        )
    assert install.called is True
    assert restart.called is True
    assert rep["sdk"]["ok"] is True


def test_force_waits_when_window_not_reached():
    state = {**au.note_busy({}, "2.45.0", now=1_000_000.0)}
    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.0"), \
         patch.object(au, "daemon_session_count", return_value=2), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True):
        rep = au.tick(
            skip_providers=True,
            now=lambda: 1_000_000.0 + au.FORCE_UPDATE_AFTER_SEC - 1,
            read_state_fn=lambda: state,
            write_state_fn=lambda s: None,
            force_enabled_fn=lambda: True,
        )
    assert install.called is False
    assert "busy" in rep["sdk"]["detail"]


def test_force_disabled_by_env_flag():
    state = {"busySince": "2000-01-01T00:00:00Z", "busyVersion": "2.45.0"}
    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.0"), \
         patch.object(au, "daemon_session_count", return_value=2), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True):
        rep = au.tick(
            skip_providers=True,
            now=lambda: 5_000_000_000.0,
            read_state_fn=lambda: state,
            write_state_fn=lambda s: None,
            force_enabled_fn=lambda: False,
        )
    assert install.called is False
    assert "busy" in rep["sdk"]["detail"]


def test_busy_since_persisted_and_reused():
    writes: list[dict] = []

    def save(state):
        writes.append(state)

    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.0"), \
         patch.object(au, "daemon_session_count", return_value=1), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True):
        au.tick(
            skip_providers=True,
            now=lambda: 1000.0,
            read_state_fn=lambda: writes[-1] if writes else {},
            write_state_fn=save,
            force_enabled_fn=lambda: True,
        )
        first = writes[-1]["busySince"]
        au.tick(
            skip_providers=True,
            now=lambda: 2000.0,
            read_state_fn=lambda: writes[-1] if writes else {},
            write_state_fn=save,
            force_enabled_fn=lambda: True,
        )
    assert install.called is False
    assert len(writes) == 1
    assert writes[0]["busySince"] == first
    assert writes[0]["busyVersion"] == "2.45.0"


def test_busy_window_resets_for_new_version():
    state = {"busySince": "2000-01-01T00:00:00Z", "busyVersion": "2.45.0"}
    written: list[dict] = []
    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.1"), \
         patch.object(au, "daemon_session_count", return_value=1), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(au, "install_python_package") as install, \
         patch.object(au, "restart_sdk_daemon", return_value=True):
        au.tick(
            skip_providers=True,
            now=lambda: 5_000_000_000.0,
            read_state_fn=lambda: state,
            write_state_fn=written.append,
            force_enabled_fn=lambda: True,
        )
    assert install.called is False
    assert written and written[0]["busyVersion"] == "2.45.1"


def test_busy_state_cleared_after_update():
    state = {"busySince": "2000-01-01T00:00:00Z", "busyVersion": "2.45.0"}
    written: list[dict] = []
    with patch.object(au, "installed_version", return_value="2.44.2"), \
         patch.object(au, "latest_pypi_version", return_value="2.45.0"), \
         patch.object(au, "daemon_session_count", return_value=0), \
         patch.object(au, "log_line", side_effect=_no_log), \
         patch.object(
             au, "install_python_package",
             return_value={"ok": True, "envs": ["/x"], "errors": []},
         ), \
         patch.object(au, "restart_sdk_daemon", return_value=True):
        au.tick(
            skip_providers=True,
            read_state_fn=lambda: state,
            write_state_fn=written.append,
            force_enabled_fn=lambda: True,
        )
    assert written == [{}]


def test_force_update_enabled_defaults_and_env():
    assert au.force_update_enabled({}) is True
    assert au.force_update_enabled({au.FORCE_UPDATE_ENV: "1"}) is False
    assert au.force_update_enabled({au.FORCE_UPDATE_ENV: ""}) is True


def test_note_busy_and_busy_age_helpers():
    first = au.note_busy({}, "2.45.0", now=1000.0)
    assert first == {"busySince": "1970-01-01T00:16:40Z", "busyVersion": "2.45.0"}
    assert au.note_busy(first, "2.45.0", now=9000.0) == first
    assert au.busy_age_sec(first, 1060.0) == 60.0
