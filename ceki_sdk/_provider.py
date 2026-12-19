"""Provider mode: rent out this machine's browser through Ceki.

A thin wrapper around the official provider image. The provider itself — real
Chromium + the Ceki extension + token handshake + online poll + liveness —
lives in the public repo ``Ceki-me/docker-browser``. The SDK does NOT
reimplement the provider; it pulls an image and runs it, so the launcher stays a
single source of truth in docker-browser.  The image is pulled from Docker Hub
(``iwedmak/provider:latest``) first and, if that pull fails, from the GHCR
build (``ghcr.io/ceki-me/docker-browser:latest``) that docker-browser CI
publishes on every GitHub Release.

Instances are always detached and recorded in ``~/.ceki/providers.json``:
the absolute env-file path, extra ``--env`` overrides, proxy and daemon flags
are kept so the autoupdater can recreate the container with the same settings.

The provider runs in **daemon mode** (CEKI_DAEMON=1) by default: one
long-lived provider-WS and a dedicated browser per incoming rent. Pass
``--app`` to run the classic single-browser app launcher instead
(CEKI_DAEMON=0). ``--daemon`` is still accepted as a no-op for backwards
compatibility.

CLI entry:
    ceki provider run --token TOKEN [--name N] [--image IMAGE]
                      [--source auto|hub|ghcr|build] [--build-dir DIR]
                      [--env-file PATH] [--env K=V]...
                      [--proxy URL] [--proxy-bypass EXTRA]
                      [--app] [--max-sessions N] [--daemon-port N]
                      [--cdp-start N] [--display-start N] [--persist]
                      [--storage-key K] [--viewport WxH]
                      [--relay-url URL] [--api-url URL] [--verbose]
    ceki provider ls [--json]
    ceki provider down <name|--all>
    ceki provider logs <name> [--tail N]
    ceki provider rm <name>

Environment variables:
    CEKI_PROVIDER_TOKEN       extension token for this browser (required)
    CEKI_PROVIDER_IMAGE       image tag (default ``iwedmak/provider:latest``)
    CEKI_PROVIDER_SOURCE      auto | hub | ghcr | build (default auto)
    CEKI_PROVIDER_VIEWPORT    browser viewport WxH (default 1920x1080)
    CEKI_PROVIDER_LOG_LEVEL   container log verbosity (default INFO)
    CEKI_PROVIDER_SCHEDULE_ID schedule id (optional; derived by the image)
    TZ                        timezone passed into the container
    DISPLAY                   X display (the container starts Xvfb if unset)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_IMAGE = "iwedmak/provider:latest"

# GHCR copy of the same launcher, published by docker-browser CI on every
# GitHub Release. Used when the Docker Hub tag is not (yet) available.
FALLBACK_IMAGE = "ghcr.io/ceki-me/docker-browser:latest"

# Public docker-browser envs forwarded from the caller's environment.
_PUBLIC_ENVS = ("CEKI_PROVIDER_VIEWPORT", "CEKI_PROVIDER_LOG_LEVEL", "TZ", "DISPLAY")

# Default command the image runs (kept for --timeout-compatible invocations).
_APP_CMD = ("python", "-m", "ceki_browser_provider.app")

PROVIDER_SOURCES = ("auto", "hub", "ghcr", "build")


class ProviderError(Exception):
    """Raised when the provider cannot be deployed or brought online."""


def registry_path() -> Path:
    from ._state import ceki_home

    return ceki_home() / "providers.json"


def load_registry() -> list[dict[str, Any]]:
    path = registry_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except Exception:
        return []
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        return [d for d in data["providers"] if isinstance(d, dict)]
    return []


def save_registry(entries: list[dict[str, Any]]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": entries}, indent=2))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def container_name_for(name: str) -> str:
    return f"ceki-provider-{name}"


def default_name_for(schedule: int | None) -> str:
    return f"provider-{schedule}" if schedule else "provider"


def resolve_token(token: str | None = None) -> str:
    """Resolve the provider token from arg or environment."""
    value = (token or os.environ.get("CEKI_PROVIDER_TOKEN") or "").strip()
    if not value:
        raise ProviderError(
            "Provider token is required: set CEKI_PROVIDER_TOKEN or pass --token"
        )
    return value


def resolve_image(explicit: str | None = None) -> str:
    """Resolve the image tag from arg, env or the default."""
    return (explicit or os.environ.get("CEKI_PROVIDER_IMAGE") or DEFAULT_IMAGE).strip()


def resolve_source(explicit: str | None = None) -> str:
    src = (explicit or os.environ.get("CEKI_PROVIDER_SOURCE") or "auto").strip()
    if src not in PROVIDER_SOURCES:
        raise ProviderError(
            f"invalid --source: {src} (expected auto|hub|ghcr|build)"
        )
    return src


def resolve_env_file(env_file: str | None) -> str | None:
    if not env_file:
        return None
    path = Path(env_file).expanduser().resolve()
    if not path.is_file():
        raise ProviderError(f"env file not found: {path}")
    return str(path)


def image_candidates(image: str, source: str) -> list[str]:
    if source == "auto":
        out = [image]
        if image == DEFAULT_IMAGE:
            out.append(FALLBACK_IMAGE)
        return out
    if source == "ghcr":
        return [FALLBACK_IMAGE if image == DEFAULT_IMAGE else image]
    return [image]


def _docker() -> str:
    binary = shutil.which("docker")
    if binary is None:
        raise ProviderError(
            "Docker is required to run a provider. Install Docker, or build the "
            "provider manually from https://github.com/Ceki-me/docker-browser"
        )
    return binary


def _env_map(token: str, viewport: str | None = None, verbose: bool = False) -> dict[str, str]:
    """Build the container env: token + public env pass-through + explicit args."""
    env = {"CEKI_PROVIDER_TOKEN": token}
    for name in _PUBLIC_ENVS:
        if os.environ.get(name):
            env[name] = os.environ[name]
    if viewport:
        env["CEKI_PROVIDER_VIEWPORT"] = viewport
    if verbose:
        env["CEKI_PROVIDER_LOG_LEVEL"] = "DEBUG"
    return env


def build_run_args(spec: dict[str, Any]) -> list[str]:
    """Build the ``docker run -d`` argv for a registry entry."""
    args: list[str] = [
        "run", "-d", "--name", spec["container"], "--restart", "unless-stopped",
    ]
    env: dict[str, str] = {}

    def put(key: str, value: Any) -> None:
        env[key] = str(value)

    put("CEKI_PROVIDER_TOKEN", spec["token"])
    # Daemon mode is the default; app mode is the opt-out. Always write the
    # flag explicitly: -e beats --env-file, so an env file carrying
    # CEKI_DAEMON=1 cannot override a deliberate --app run.
    daemon_mode = bool(spec.get("daemon", True))
    put("CEKI_DAEMON", "1" if daemon_mode else "0")
    if daemon_mode:
        for key, field in (
            ("CEKI_DAEMON_MAX_SESSIONS", "maxSessions"),
            ("CEKI_DAEMON_PORT", "daemonPort"),
            ("CEKI_DAEMON_CDP_START", "cdpStart"),
            ("CEKI_DAEMON_DISPLAY_START", "displayStart"),
            ("CEKI_DAEMON_STORAGE_KEY", "storageKey"),
        ):
            if spec.get(field) is not None:
                put(key, spec[field])
        if spec.get("persist"):
            put("CEKI_DAEMON_PERSIST", "1")
    if spec.get("proxy"):
        put("CEKI_PROXY_URL", spec["proxy"])
    if spec.get("proxyBypass"):
        put("CEKI_PROXY_BYPASS_EXTRA", spec["proxyBypass"])
    if spec.get("viewport"):
        put("CEKI_PROVIDER_VIEWPORT", spec["viewport"])
    if spec.get("schedule") is not None:
        put("CEKI_PROVIDER_SCHEDULE_ID", spec["schedule"])
    if spec.get("flavor") == "pseudo-yandex":
        put("CEKI_PROVIDER_BROWSER", "pseudo-yandex")
    if spec.get("relayUrl"):
        put("CEKI_WS_URL", spec["relayUrl"])
    if spec.get("apiUrl"):
        put("CEKI_API_URL", spec["apiUrl"])
    if spec.get("verbose"):
        put("CEKI_PROVIDER_LOG_LEVEL", "DEBUG")
    for key, value in (spec.get("env") or {}).items():
        put(key, value)

    for key, value in env.items():
        args += ["-e", f"{key}={value}"]
    if spec.get("envFile"):
        args += ["--env-file", spec["envFile"]]
    args.append(spec["runImage"])
    return args


def _run_cmd(
    docker: str,
    image: str,
    env: dict[str, str],
    timeout: int | None = None,
) -> list[str]:
    """Build the legacy foreground ``docker run`` argv (``--timeout`` mode)."""
    cmd = [docker, "run", "--rm"]
    for name, value in env.items():
        cmd += ["-e", f"{name}={value}"]
    cmd.append(image)
    if timeout:
        # docker run args replace the image CMD — keep the image's default
        # entry command and append --timeout so the container self-stops.
        cmd.extend([*_APP_CMD, f"--timeout={timeout}"])
    return cmd


def _build_image(build_dir: str, image: str | None = None) -> None:
    """Build the provider image from a local docker-browser checkout."""
    build_sh = os.path.join(build_dir, "build.sh")
    if not os.path.isfile(build_sh):
        raise ProviderError(
            f"{build_sh} not found — pass the docker-browser repo directory "
            "(https://github.com/Ceki-me/docker-browser)"
        )
    print(f"[ceki-provider] building image from {build_dir} (./build.sh) ...")
    env = dict(os.environ)
    if image:
        env["CEKI_IMAGE"] = image
    if subprocess.call([build_sh], cwd=build_dir, env=env) != 0:
        raise ProviderError("docker-browser build.sh failed")


def _pull_image(docker: str, image: str) -> bool:
    """Pull ``image`` if not present locally; True if it is runnable now."""
    if (
        subprocess.run([docker, "image", "inspect", image], capture_output=True)
        .returncode
        == 0
    ):
        return True
    print(f"[ceki-provider] pulling {image} ...")
    return subprocess.run([docker, "pull", image]).returncode == 0


def _pull_or_fallback(docker: str, image: str, source: str = "auto") -> str:
    """Return the first image tag that is runnable, trying the GHCR fallback.

    An explicit tag (``--image`` / ``$CEKI_PROVIDER_IMAGE``) is used as-is and
    never swapped; only the default Docker Hub tag gets the GHCR fallback,
    since the Hub image may not be published yet.
    """
    candidates = image_candidates(image, source)
    for candidate in candidates:
        if _pull_image(docker, candidate):
            return candidate
    raise ProviderError(
        "failed to pull "
        + " and ".join(f"'{candidate}'" for candidate in candidates)
        + " — check the image name and network access"
    )


def docker_digest(docker: str, image: str) -> str | None:
    """``RepoDigest`` of a local image, or None."""
    try:
        r = subprocess.run(
            [docker, "image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
            capture_output=True, text=True,
        )
    except Exception:
        return None
    out = getattr(r, "stdout", "")
    if not isinstance(out, str):
        return None
    out = out.strip()
    if "@" in out:
        return out.split("@", 1)[1]
    return None


def _unique_registry(list_: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in list_ if e.get("name") != spec.get("name")] + [spec]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_provider(
    *,
    token: str | None = None,
    image: str | None = None,
    build: str | None = None,
    viewport: str | None = None,
    timeout: int | None = None,
    verbose: bool = False,
    name: str | None = None,
    source: str | None = None,
    env_file: str | None = None,
    env: dict[str, str] | None = None,
    proxy: str | None = None,
    proxy_bypass: str | None = None,
    daemon: bool = True,
    max_sessions: int | None = None,
    daemon_port: int | None = None,
    cdp_start: int | None = None,
    display_start: int | None = None,
    persist: bool = False,
    storage_key: str | None = None,
    relay_url: str | None = None,
    api_url: str | None = None,
) -> int:
    """Pull and start the provider container in detached mode.

    Daemon mode (``daemon=True``, the default) runs the multi-session
    provider daemon; ``daemon=False`` (CLI ``--app``) runs the classic
    single-browser app launcher.

    Returns 0 when the container was started (and recorded in the registry).
    """
    token_value = resolve_token(token)
    image_value = resolve_image(image)
    source_value = resolve_source(source)
    docker = _docker()

    # Legacy path: `--timeout` runs the app-mode container in the foreground
    # (the daemon takes no --timeout argument; it stays an app-mode path).
    if timeout:
        if build:
            _build_image(build, image_value)
        run_image = _pull_or_fallback(docker, image_value, source_value)
        env_map = _env_map(token_value, viewport=viewport, verbose=verbose)
        cmd = _run_cmd(docker, run_image, env_map, timeout=timeout)
        print(
            f"[ceki-provider] starting {run_image} — browser online until stopped "
            "(Ctrl-C / docker stop)"
        )
        try:
            code = subprocess.call(cmd)
        except KeyboardInterrupt:
            return 130
        return 0 if code in (0, 130) else code

    resolved_env_file = resolve_env_file(env_file)
    extra_env = dict(env or {})
    if viewport:
        extra_env.setdefault("CEKI_PROVIDER_VIEWPORT", viewport)
    if verbose:
        extra_env.setdefault("CEKI_PROVIDER_LOG_LEVEL", "DEBUG")

    if source_value == "build":
        if not build:
            raise ProviderError("--source build requires --build-dir DIR")
        _build_image(build, image_value)
        run_image = image_value
    else:
        run_image = _pull_or_fallback(docker, image_value, source_value)

    schedule_raw = extra_env.get("CEKI_PROVIDER_SCHEDULE_ID") or os.environ.get(
        "CEKI_PROVIDER_SCHEDULE_ID"
    )
    schedule: int | None = None
    if schedule_raw:
        try:
            schedule = int(str(schedule_raw))
        except ValueError:
            schedule = None
    if schedule is None and "CEKI_PROVIDER_SCHEDULE_ID" in extra_env:
        try:
            schedule = int(str(extra_env["CEKI_PROVIDER_SCHEDULE_ID"]))
        except ValueError:
            schedule = None
    provider_name = name or default_name_for(schedule)

    spec: dict[str, Any] = {
        "name": provider_name,
        "token": token_value,
        "schedule": schedule,
        "flavor": "pseudo-yandex"
        if extra_env.get("CEKI_PROVIDER_BROWSER") == "pseudo-yandex"
        else "chromium",
        "image": image_value,
        "runImage": run_image,
        "source": source_value,
        "envFile": resolved_env_file,
        "env": extra_env,
        "proxy": proxy,
        "proxyBypass": proxy_bypass,
        "daemon": bool(daemon),
        "maxSessions": max_sessions,
        "daemonPort": daemon_port,
        "cdpStart": cdp_start,
        "displayStart": display_start,
        "persist": bool(persist),
        "storageKey": storage_key,
        "viewport": viewport,
        "relayUrl": relay_url,
        "apiUrl": api_url,
        "verbose": bool(verbose),
        "container": container_name_for(provider_name),
        "createdAt": _now_iso(),
        "currentDigest": docker_digest(docker, run_image),
    }

    subprocess.run([docker, "rm", "-f", spec["container"]], capture_output=True)
    code = subprocess.call([docker, *build_run_args(spec)])
    if code != 0:
        raise ProviderError(f"docker run failed (exit {code})")

    save_registry(_unique_registry(load_registry(), spec))
    return 0


def down_provider(name: str) -> bool:
    """Stop/remove a provider container and forget it in the registry."""
    docker = _docker()
    entries = load_registry()
    spec = next((e for e in entries if e.get("name") == name or e.get("container") == name), None)
    container = (spec or {}).get("container") or (
        name if name.startswith("ceki-provider-") else container_name_for(name)
    )
    r = subprocess.run([docker, "rm", "-f", container], capture_output=True)
    if spec is not None:
        save_registry([e for e in entries if e is not spec])
    return r.returncode == 0


def container_running(container: str) -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    r = subprocess.run(
        [docker, "inspect", "-f", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0 and r.stdout.strip() == "true"


def provider_logs(name: str, tail: int = 200) -> str:
    docker = _docker()
    entries = load_registry()
    spec = next((e for e in entries if e.get("name") == name or e.get("container") == name), None)
    container = (spec or {}).get("container") or (
        name if name.startswith("ceki-provider-") else container_name_for(name)
    )
    r = subprocess.run(
        [docker, "logs", "--tail", str(tail), container],
        capture_output=True,
        text=True,
    )
    return f"{r.stdout}{r.stderr}"
