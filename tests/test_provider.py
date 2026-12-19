from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from ceki_sdk._provider import (
    DEFAULT_IMAGE,
    ProviderError,
    _env_map,
    _run_cmd,
    build_run_args,
    resolve_image,
    resolve_token,
    run_provider,
)


def _clean_provider_env(monkeypatch):
    for key in (
        "CEKI_PROVIDER_TOKEN",
        "PROVIDER_TOKEN",
        "CEKI_PROVIDER_IMAGE",
        "CEKI_PROVIDER_VIEWPORT",
        "CEKI_PROVIDER_LOG_LEVEL",
        "TZ",
        "DISPLAY",
        "CEKI_API_URL",
        "CEKI_WS_URL",
    ):
        monkeypatch.delenv(key, raising=False)


# ── token resolution ────────────────────────────────────────────────────────


def test_resolve_token_from_arg(monkeypatch):
    _clean_provider_env(monkeypatch)
    assert resolve_token("tok-1") == "tok-1"


def test_resolve_token_from_env(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "env-tok")
    assert resolve_token(None) == "env-tok"
    assert resolve_token("") == "env-tok"


def test_resolve_token_required(monkeypatch):
    _clean_provider_env(monkeypatch)
    with pytest.raises(ProviderError):
        resolve_token(None)
    with pytest.raises(ProviderError):
        resolve_token("   ")


# ── image resolution ────────────────────────────────────────────────────────


def test_resolve_image_default(monkeypatch):
    _clean_provider_env(monkeypatch)
    assert resolve_image(None) == DEFAULT_IMAGE


def test_resolve_image_from_env(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_IMAGE", "ceki/provider:test")
    assert resolve_image(None) == "ceki/provider:test"


def test_resolve_image_from_arg(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_IMAGE", "ceki/provider:env")
    assert resolve_image("ceki/provider:arg") == "ceki/provider:arg"


# ── container env map ───────────────────────────────────────────────────────


def test_env_map_token(monkeypatch):
    _clean_provider_env(monkeypatch)
    assert _env_map("tok") == {"CEKI_PROVIDER_TOKEN": "tok"}


def test_env_map_public_pass_through(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("TZ", "Europe/Moscow")
    monkeypatch.setenv("DISPLAY", ":1")
    env = _env_map("tok")
    assert env["TZ"] == "Europe/Moscow"
    assert env["DISPLAY"] == ":1"


def test_env_map_internal_not_forwarded(monkeypatch):
    """Internal docker-browser envs must NOT leak into the public SDK contract."""
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_API_URL", "https://api.internal.example")
    monkeypatch.setenv("CEKI_WS_URL", "wss://ws.internal.example")
    env = _env_map("tok")
    assert "CEKI_API_URL" not in env
    assert "CEKI_WS_URL" not in env


def test_env_map_viewport(monkeypatch):
    _clean_provider_env(monkeypatch)
    env = _env_map("tok", viewport="1280x720")
    assert env["CEKI_PROVIDER_VIEWPORT"] == "1280x720"


def test_env_map_verbose(monkeypatch):
    _clean_provider_env(monkeypatch)
    env = _env_map("tok", verbose=True)
    assert env["CEKI_PROVIDER_LOG_LEVEL"] == "DEBUG"


# ── docker run command ──────────────────────────────────────────────────────


def test_run_cmd_basic():
    cmd = _run_cmd("/usr/bin/docker", DEFAULT_IMAGE, {"CEKI_PROVIDER_TOKEN": "tok"})
    assert cmd == [
        "/usr/bin/docker", "run", "--rm",
        "-e", "CEKI_PROVIDER_TOKEN=tok",
        DEFAULT_IMAGE,
    ]


def test_run_cmd_timeout_appends_app_command():
    cmd = _run_cmd(
        "docker",
        DEFAULT_IMAGE,
        {"CEKI_PROVIDER_TOKEN": "tok"},
        timeout=600,
    )
    assert cmd[-4:] == [
        "python", "-m", "ceki_browser_provider.app", "--timeout=600",
    ]


# ── run_provider orchestration ─────────────────────────────────────────────


def test_docker_missing_raises(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "tok")
    with patch("ceki_sdk._provider.shutil.which", return_value=None):
        with pytest.raises(ProviderError):
            run_provider()


def test_run_provider_token_required(monkeypatch):
    _clean_provider_env(monkeypatch)
    with pytest.raises(ProviderError):
        run_provider()


def test_run_provider_inspects_pulls_and_runs(monkeypatch, tmp_path):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "tok")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    docker_bin = "/usr/bin/docker"
    runs: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == [docker_bin, "image", "inspect"]:
            return Mock(returncode=1, stdout="")  # not present → pull next
        if cmd[:2] == [docker_bin, "pull"]:
            return Mock(returncode=0, stdout="")
        if cmd[:2] == [docker_bin, "rm"]:
            return Mock(returncode=0, stdout="")
        raise AssertionError(f"unexpected run: {cmd}")

    def fake_call(cmd, **kwargs):
        runs.append(cmd)
        return 0

    with patch("ceki_sdk._provider.shutil.which", return_value=docker_bin), \
         patch("ceki_sdk._provider.subprocess.run", side_effect=fake_run), \
         patch("ceki_sdk._provider.subprocess.call", side_effect=fake_call):
        code = run_provider()

    assert code == 0
    assert len(runs) == 1
    argv = runs[0]
    assert argv[:4] == [docker_bin, "run", "-d", "--name"]
    assert "CEKI_PROVIDER_TOKEN=tok" in argv
    assert argv[-1] == DEFAULT_IMAGE
    # the instance is recorded for the autoupdater
    import json as _json
    reg = _json.loads((tmp_path / ".ceki" / "providers.json").read_text())
    assert reg["providers"][0]["image"] == DEFAULT_IMAGE


def test_run_provider_pull_failure(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "tok")
    docker_bin = "/usr/bin/docker"

    def fake_run(cmd, **kwargs):
        if cmd[:3] == [docker_bin, "image", "inspect"]:
            return Mock(returncode=1)
        if cmd[:2] == [docker_bin, "pull"]:
            return Mock(returncode=1)
        raise AssertionError(f"unexpected run: {cmd}")

    with patch("ceki_sdk._provider.shutil.which", return_value=docker_bin), \
         patch("ceki_sdk._provider.subprocess.run", side_effect=fake_run):
        with pytest.raises(ProviderError):
            run_provider()


def test_run_provider_keyboard_interrupt(monkeypatch):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "tok")

    def fake_call(cmd, **kwargs):
        raise KeyboardInterrupt()

    with patch("ceki_sdk._provider.shutil.which", return_value="/usr/bin/docker"), \
         patch("ceki_sdk._provider.subprocess.run", return_value=Mock(returncode=0)), \
         patch("ceki_sdk._provider.subprocess.call", side_effect=fake_call):
        code = run_provider(timeout=60)
    assert code == 130


# ── daemon mode is the default, --app opts out ─────────────────────────────


def _spec(**over):
    base = {
        "name": "provider-40640",
        "token": "tok",
        "schedule": 40640,
        "runImage": DEFAULT_IMAGE,
        "container": "ceki-provider-provider-40640",
    }
    base.update(over)
    return base


def test_build_run_args_defaults_to_daemon_when_flag_missing():
    args = build_run_args(_spec())
    assert "CEKI_DAEMON=1" in args


def test_build_run_args_app_mode_writes_daemon_zero():
    args = build_run_args(_spec(daemon=False, maxSessions=3, daemonPort=17890))
    assert "CEKI_DAEMON=0" in args
    # daemon knobs are not forwarded in app mode
    assert not any(a.startswith("CEKI_DAEMON_MAX_SESSIONS") for a in args)
    assert not any(a.startswith("CEKI_DAEMON_PORT") for a in args)


def test_run_provider_defaults_to_daemon(monkeypatch, tmp_path):
    _clean_provider_env(monkeypatch)
    monkeypatch.setenv("CEKI_PROVIDER_TOKEN", "tok")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    docker_bin = "/usr/bin/docker"
    runs: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] == [docker_bin, "image", "inspect"]:
            return Mock(returncode=0, stdout="")  # already present
        if cmd[:2] == [docker_bin, "rm"]:
            return Mock(returncode=0, stdout="")
        raise AssertionError(f"unexpected run: {cmd}")

    def fake_call(cmd, **kwargs):
        runs.append(cmd)
        return 0

    with patch("ceki_sdk._provider.shutil.which", return_value=docker_bin), \
         patch("ceki_sdk._provider.subprocess.run", side_effect=fake_run), \
         patch("ceki_sdk._provider.subprocess.call", side_effect=fake_call):
        assert run_provider() == 0

    assert "CEKI_DAEMON=1" in runs[0]
    import json as _json
    reg = _json.loads((tmp_path / ".ceki" / "providers.json").read_text())
    assert reg["providers"][0]["daemon"] is True


def test_cli_provider_run_defaults_to_daemon():
    from ceki_sdk.cli import build_parser

    args = build_parser().parse_args(["provider", "run"])
    assert args.app is False
    assert args.daemon is False


def test_cli_provider_app_flag():
    from ceki_sdk.cli import build_parser

    args = build_parser().parse_args(["provider", "run", "--app"])
    assert args.app is True


def test_cli_provider_run_passes_daemon_by_default_and_app_opts_out():
    from ceki_sdk import cli as cli_mod

    captured: list[dict] = []

    def fake_run_provider(**kwargs):
        captured.append(kwargs)
        return 0

    with patch("ceki_sdk._provider.run_provider", side_effect=fake_run_provider):
        for argv in (["provider", "run"], ["provider", "run", "--app"]):
            args = cli_mod.build_parser().parse_args(argv)
            cli_mod._cmd_provider(args)

    assert captured[0]["daemon"] is True
    assert captured[1]["daemon"] is False
