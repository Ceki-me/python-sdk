"""ceki-autoupdater — in-SDK background updater (Python twin of the JS one).

Every tick (default 15 min), independently:

1. SDK package: compare the installed ``ceki-sdk`` version with PyPI; when
   newer and the SDK daemon holds no live sessions — ``pip install -U`` it
   into every python environment that has ``ceki-sdk`` installed (as far as
   they can be found), then restart the daemon. Failures retry next tick,
   silently.
2. Docker provider images from ``~/.ceki/providers.json``: compare the tag's
   remote digest with the running container's; skip digests that already
   failed 3 times until the tag moves; defer while the provider has active
   rentals (backend ``/api/browser/sessions``, status 50/200) or they can't
   be verified; pull, recreate with the stored env file and flags, wait up
   to 300 s for running+online (``/api/browser/me``), roll back on failure
   and report to ``POST /api/user/notification`` (best-effort, never fatal).
   Stopped providers are not restarted.

Installed lazily on the first CLI run — pip runs no install hooks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import _provider as prov

DEFAULT_INTERVAL_SEC = 900
UPDATE_WAIT_SEC = 300
MAX_ATTEMPTS_PER_DIGEST = 3
#: Force the SDK update after the daemon has been busy this long (seconds).
FORCE_UPDATE_AFTER_SEC = 6 * 60 * 60  # 6 h
#: Env kill-switch: any non-empty value disables the force path.
FORCE_UPDATE_ENV = "CEKI_AUTOUPDATER_NO_FORCE"
UNIT_NAME = "ceki-autoupdater.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME


def unit_name_for(home: Path | None = None) -> str:
    """Systemd unit for the current contour.

    Prod (``~/.ceki``) keeps the base name; any other ``CEKI_HOME`` gets its
    own unit (``ceki-autoupdater-<hash>.service``) so a dev autoupdater never
    fights the prod one over the same unit or the same SDK package.
    """
    from ._state import ceki_home

    h = (home or ceki_home())
    if h.resolve() == (Path.home() / ".ceki").resolve():
        return UNIT_NAME
    hv = 0
    for ch in str(h):
        hv = (hv * 31 + ord(ch)) & 0xFFFFFFFF
    return f"ceki-autoupdater-{hv:08x}.service"


def unit_path_for(home: Path | None = None) -> Path:
    return Path("/etc/systemd/system") / unit_name_for(home)
DEFAULT_API_URL = "https://api.ceki.me"
NPM_REGISTRY = "https://registry.npmjs.org/@ceki/sdk/latest"
PYPI_REGISTRY = "https://pypi.org/pypi/ceki-sdk/json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── force-update state ────────────────────────────────────────────────────
#
# ``busySince`` — ISO timestamp of the first tick that saw a pending SDK
# update blocked by live daemon sessions. Cleared once the update is applied
# or the daemon is idle. Persisted so the 6 h window survives updater restarts.

def state_path() -> Path:
    override = (os.environ.get("CEKI_AUTOUPDATER_STATE") or "").strip()
    if override:
        return Path(override)
    from ._state import ceki_home

    return ceki_home() / "autoupdater-state.json"


def read_state() -> dict[str, Any]:
    try:
        raw = json.loads(state_path().read_text())
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def write_state(state: dict[str, Any]) -> None:
    try:
        p = state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state))
    except Exception:
        pass


def force_update_enabled(env: dict[str, str] | None = None) -> bool:
    """Team-wide default: force after FORCE_UPDATE_AFTER_SEC; env flag opts out."""
    src = os.environ if env is None else env
    v = src.get(FORCE_UPDATE_ENV)
    return v is None or not str(v).strip()


def note_busy(prev: dict[str, Any], version: str, now: float | None = None) -> dict[str, Any]:
    """Record a busy tick. Resets when the candidate version changes."""
    if prev.get("busyVersion") == version and prev.get("busySince"):
        return prev
    ts = time.time() if now is None else now
    return {
        "busySince": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "busyVersion": version,
    }


def busy_age_sec(state: dict[str, Any], now: float | None = None) -> float:
    raw = state.get("busySince")
    if not raw:
        return 0.0
    try:
        parsed = datetime.strptime(str(raw), "%Y-%m-%dT%H:%M:%SZ")
        t = parsed.replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0
    ts = time.time() if now is None else now
    return max(0.0, ts - t)


def log_line(msg: str) -> None:
    try:
        from ._state import ceki_home

        d = ceki_home()
        d.mkdir(parents=True, exist_ok=True)
        with (d / "autoupdater.log").open("a") as f:
            f.write(f"{_now_iso()} {msg}\n")
    except Exception:
        pass


def installed_version() -> str:
    try:
        from . import __version__
        return str(__version__)
    except Exception:
        return "unknown"


def _fetch_json(url: str, timeout: float = 15.0) -> Any | None:
    try:
        import httpx

        r = httpx.get(url, headers={"Accept": "application/json"}, timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def latest_npm_version() -> str | None:
    data = _fetch_json(NPM_REGISTRY)
    if isinstance(data, dict):
        v = data.get("version")
        return str(v) if v else None
    return None


def latest_pypi_version() -> str | None:
    data = _fetch_json(PYPI_REGISTRY)
    if isinstance(data, dict):
        v = (data.get("info") or {}).get("version")
        return str(v) if v else None
    return None


def is_newer(latest: str | None, current: str) -> bool:
    if not latest or latest in ("unknown", current):
        return False
    try:
        a = [int(x) for x in latest.split("-")[0].split(".")]
        b = [int(x) for x in current.split("-")[0].split(".")]
    except ValueError:
        return False
    for i in range(3):
        av = a[i] if i < len(a) else 0
        bv = b[i] if i < len(b) else 0
        if av > bv:
            return True
        if av < bv:
            return False
    return False


def daemon_session_count() -> int | None:
    try:
        import httpx

        from .daemon import same_contour

        port = int(os.environ.get("CEKI_DAEMON_PORT", "18777"))
        r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=5.0)
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("ok") is not True:
            return None
        # A daemon of another contour is not ours to count or disturb.
        if not same_contour(data):
            return None
        sessions = data.get("sessions")
        return int(sessions) if isinstance(sessions, int) else None
    except Exception:
        return None


def install_python_package(version: str, pythons: list[Path] | None = None) -> dict[str, Any]:
    """``pip install -U ceki-sdk==version`` into this SDK's own interpreter.

    Only the environment the autoupdater runs in — one contour, one env. Other
    venvs on the host are left alone (a dev venv must not be upgraded by the
    prod service and vice versa).
    """
    envs = pythons if pythons is not None else [Path(sys.executable)]
    errors: list[str] = []
    ok_envs: list[str] = []
    for py in envs:
        try:
            r = subprocess.run(
                [str(py), "-m", "pip", "install", "-q", "--upgrade",
                 f"ceki-sdk=={version}", "--index-url", "https://pypi.org/simple",
                 "--timeout", "30"],
                capture_output=True, text=True, timeout=300,
            )
            if r.returncode == 0:
                ok_envs.append(str(py))
            else:
                tail = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "pip failed"
                errors.append(f"{py}: {tail}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{py}: {e}")
    return {
        "ok": bool(ok_envs) and (not errors or not envs),
        "envs": ok_envs,
        "errors": errors,
    }


def restart_sdk_daemon() -> bool:
    """Restart the daemon with THIS interpreter and module — never the `ceki`
    on PATH (in a dev contour that is the prod install, and `daemon restart`
    would hit the prod daemon)."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "ceki_sdk.cli", "daemon", "restart"],
            capture_output=True, timeout=30,
        )
        return r.returncode == 0
    except Exception:
        return False


# ── provider image updates ────────────────────────────────────────────────


def parse_image_ref(ref: str) -> tuple[str, str, str]:
    if ref.startswith("ghcr.io/"):
        rest = ref[len("ghcr.io/"):]
        i = rest.rfind(":")
        return ("ghcr", rest[:i], rest[i + 1:])
    without_registry = ref
    if "/" in ref and "." in ref.split("/")[0]:
        without_registry = ref.split("/", 1)[1]
    i = without_registry.rfind(":")
    return ("hub", without_registry[:i], without_registry[i + 1:])


def remote_digest(image: str) -> str | None:
    registry, name, tag = parse_image_ref(image)
    if registry == "ghcr":
        tok = _fetch_json(f"https://ghcr.io/token?scope=repository:{name}:pull&service=ghcr.io")
        token = (tok or {}).get("token") if isinstance(tok, dict) else None
        if not token:
            return None
        try:
            import httpx

            r = httpx.get(
                f"https://ghcr.io/v2/{name}/manifests/{tag}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": ", ".join((
                        "application/vnd.oci.image.index.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    )),
                },
                timeout=15.0,
            )
            if r.status_code != 200:
                return None
            return r.headers.get("docker-content-digest")
        except Exception:
            return None
    data = _fetch_json(f"https://hub.docker.com/v2/repositories/{name}/tags/{tag}")
    if isinstance(data, dict):
        d = data.get("digest")
        return str(d) if d else None
    return None


def _active_sessions(token: str, api_url: str) -> int | None:
    try:
        import httpx

        r = httpx.get(
            f"{api_url}/api/browser/sessions",
            params={"per_page": 100},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15.0,
        )
        if r.status_code != 200:
            return None
        rows = r.json().get("data") or []
        return sum(1 for row in rows if row.get("status") in ("active", "in_progress"))
    except Exception:
        return None


def _is_online(token: str, api_url: str) -> bool:
    try:
        import httpx

        r = httpx.get(
            f"{api_url}/api/browser/me",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=15.0,
        )
        if r.status_code != 200:
            return False
        return r.json().get("online") is True
    except Exception:
        return False


def wait_healthy(spec: dict[str, Any], wait_sec: float = UPDATE_WAIT_SEC,
                 sleep: Callable[[float], None] | None = None) -> bool:
    sleep = sleep or time.sleep
    api_url = spec.get("apiUrl") or DEFAULT_API_URL
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        if prov.container_running(spec["container"]) and _is_online(spec["token"], api_url):
            return True
        sleep(5)
    return False


def update_provider_image(
    spec: dict[str, Any],
    *,
    runner: Callable[[list[str]], int] | None = None,
    notify: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    wait_sec: float = UPDATE_WAIT_SEC,
    sleep: Callable[[float], None] | None = None,
    digest_fn: Callable[[str], str | None] | None = None,
    online_fn: Callable[[str, str], bool] | None = None,
    active_fn: Callable[[str, str], int | None] | None = None,
    only_on_exhausted: bool = False,
) -> dict[str, Any]:
    """One provider's image update attempt. Mutates ``spec`` in place."""
    run = runner or (lambda argv: subprocess.call(argv))
    digest = digest_fn or remote_digest
    online = online_fn or _is_online
    active_fn_ = active_fn or _active_sessions
    api_url = spec.get("apiUrl") or DEFAULT_API_URL

    remote = digest(spec["image"])
    if not remote:
        return {"action": "skip", "detail": "remote digest unavailable"}
    if remote == spec.get("currentDigest"):
        return {"action": "skip", "detail": "up to date"}
    failed = list(spec.get("failedDigests") or [])
    if remote in failed:
        detail = f"digest {remote[:19]} already failed {MAX_ATTEMPTS_PER_DIGEST}x"
        return {"action": "skip", "detail": detail}

    if prov.container_running(spec["container"]):
        active = active_fn_(spec["token"], api_url)
        if active is None:
            spec["lastAttempt"] = {
                "targetDigest": remote, "startedAt": _now_iso(),
                "result": "deferred_busy", "error": "sessions API unavailable",
            }
            return {"action": "deferred_busy", "detail": "cannot verify active sessions"}
        if active > 0:
            spec["lastAttempt"] = {
                "targetDigest": remote, "startedAt": _now_iso(),
                "result": "deferred_busy", "error": f"{active} active session(s)",
            }
            return {"action": "deferred_busy", "detail": f"{active} active session(s)"}

    attempts = dict(spec.get("attempts") or {})
    attempt = int(attempts.get(remote, 0)) + 1
    attempts[remote] = attempt
    spec["attempts"] = attempts

    started_iso = _now_iso()
    started = time.time()
    prev_run_image = spec.get("runImage")
    prev_digest = spec.get("currentDigest")

    if run(["docker", "pull", spec["image"]]) != 0:
        spec.setdefault("failedDigests", []).append(remote)
        spec["lastAttempt"] = {
            "targetDigest": remote, "startedAt": started_iso,
            "result": "failed", "error": "docker pull failed",
        }
        if notify and (not only_on_exhausted or attempt >= MAX_ATTEMPTS_PER_DIGEST):
            notify(spec, {
                "fromDigest": prev_digest or "", "toDigest": remote,
                "attempt": attempt, "error": "docker pull failed",
                "startedAt": started_iso, "failedAfterS": 0,
            })
        return {"action": "failed", "detail": "docker pull failed"}

    run(["docker", "rm", "-f", spec["container"]])
    code = run(["docker", *prov.build_run_args(spec)])
    healthy = code == 0 and _wait_healthy_with(spec, online, wait_sec, sleep)
    failed_after = int(round(time.time() - started))

    if healthy:
        spec["prevImage"] = prev_run_image
        spec["currentDigest"] = remote
        spec["lastAttempt"] = {"targetDigest": remote, "startedAt": started_iso, "result": "ok"}
        attempts.pop(remote, None)
        return {"action": "updated"}

    err_text = "docker run failed" if code != 0 else f"not healthy within {wait_sec}s"

    run(["docker", "rm", "-f", spec["container"]])
    rollback = dict(spec)
    rollback["runImage"] = prev_run_image
    run(["docker", *prov.build_run_args(rollback)])

    spec["lastAttempt"] = {
        "targetDigest": remote, "startedAt": started_iso,
        "result": "rolled_back", "error": err_text,
    }
    if attempt >= MAX_ATTEMPTS_PER_DIGEST:
        spec.setdefault("failedDigests", []).append(remote)

    if notify and (not only_on_exhausted or attempt >= MAX_ATTEMPTS_PER_DIGEST):
        notify(spec, {
            "fromDigest": prev_digest or "", "toDigest": remote,
            "attempt": attempt, "error": err_text,
            "startedAt": started_iso, "failedAfterS": failed_after,
        })
    return {"action": "rolled_back", "detail": err_text}


def _wait_healthy_with(spec: dict[str, Any], online: Callable[[str, str], bool],
                       wait_sec: float, sleep: Callable[[float], None] | None) -> bool:
    sleep = sleep or time.sleep
    api_url = spec.get("apiUrl") or DEFAULT_API_URL
    deadline = time.time() + wait_sec
    while time.time() < deadline:
        if prov.container_running(spec["container"]) and online(spec["token"], api_url):
            return True
        sleep(5)
    return False


def notify_user(spec: dict[str, Any], info: dict[str, Any]) -> None:
    """Best-effort POST /api/user/notification — never raises."""
    api_url = spec.get("apiUrl") or DEFAULT_API_URL
    body = {
        "type": "provider_update_failed",
        "schedule_id": spec.get("schedule"),
        "title": "Автообновление браузера не удалось",
        "message": (
            f"provider {spec['name']}: {spec['image']} → {str(info['toDigest'])[:19]} "
            f"не поднялся за {info['failedAfterS']}s, откат"
        ),
        "occurred_at": _now_iso(),
        "data": {
            "provider": spec["name"],
            "container": spec["container"],
            "image": spec["image"],
            "prev_image": f"{spec['image']}@{info['fromDigest']}",
            "from_digest": info["fromDigest"],
            "to_digest": info["toDigest"],
            "attempt": info["attempt"],
            "attempts_for_digest": MAX_ATTEMPTS_PER_DIGEST,
            "rolled_back": True,
            "started_at": info["startedAt"],
            "failed_after_s": info["failedAfterS"],
            "error": info["error"],
        },
    }
    try:
        import httpx

        r = httpx.post(
            f"{api_url}/api/user/notification",
            headers={
                "Authorization": f"Bearer {spec['token']}",
                "Idempotency-Key": (
                    f"{spec['name']}-provider_update_failed-"
                    f"{info['toDigest']}-{info['attempt']}"
                ),
            },
            json=body,
            timeout=15.0,
        )
        if r.status_code >= 400:
            log_line(f"notify: HTTP {r.status_code} for {spec['name']} (ignored)")
    except Exception as e:  # noqa: BLE001
        log_line(f"notify: failed for {spec['name']}: {e} (ignored)")


def tick(
    *,
    skip_sdk: bool = False,
    skip_providers: bool = False,
    notify: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    now: Callable[[], float] | None = None,
    read_state_fn: Callable[[], dict[str, Any]] | None = None,
    write_state_fn: Callable[[dict[str, Any]], None] | None = None,
    force_enabled_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {"sdk": None, "providers": []}

    if not skip_sdk:
        try:
            current = installed_version()
            latest = latest_pypi_version()
            load_state = read_state_fn or read_state
            save_state = write_state_fn or write_state
            if is_newer(latest, current):
                sessions = daemon_session_count()
                clock = now or time.time
                force_on = (force_enabled_fn or force_update_enabled)()
                state = load_state()
                force = (
                    state.get("busyVersion") == latest
                    and busy_age_sec(state, clock()) >= FORCE_UPDATE_AFTER_SEC
                )
                if sessions is None or sessions == 0 or (force and force_on):
                    if force and sessions is not None and sessions > 0:
                        age_min = int(busy_age_sec(state, clock()) // 60)
                        log_line(
                            f"sdk force update {current} -> {latest}: "
                            f"daemon busy for {age_min} min with {sessions} sessions"
                        )
                    res = install_python_package(str(latest))
                    if res["ok"]:
                        restart_sdk_daemon()
                        save_state({})
                        report["sdk"] = {"ok": True, "detail": f"{current} -> {latest}"}
                        log_line(f"sdk updated {current} -> {latest}")
                    else:
                        detail = f"install failed: {res['errors']} (retry next tick)"
                        report["sdk"] = {"ok": False, "detail": detail}
                        log_line(f"sdk update failed: {res['errors']}")
                else:
                    nxt = note_busy(state, str(latest), clock())
                    if nxt.get("busySince") != state.get("busySince"):
                        save_state(nxt)
                    age_min = int(busy_age_sec(nxt, clock()) // 60)
                    detail = f"daemon busy ({sessions} sessions) — retry next tick"
                    if age_min > 0:
                        detail += f" [blocked {age_min} min]"
                    report["sdk"] = {"ok": False, "detail": detail}
            else:
                if load_state().get("busySince") is not None:
                    save_state({})
                report["sdk"] = {"ok": True, "detail": f"up to date ({current})"}
        except Exception as e:  # noqa: BLE001
            report["sdk"] = {"ok": False, "detail": f"sdk update error: {e}"}
            log_line(f"sdk update error: {e}")

    if not skip_providers:
        entries = prov.load_registry()
        for spec in entries:
            try:
                res = update_provider_image(spec, notify=notify)
                report["providers"].append({"name": spec.get("name"), **res})
                if res.get("action") not in ("skip", None):
                    name, action, detail = (
                        spec.get("name"), res.get("action"), res.get("detail"),
                    )
                    log_line(f"provider {name}: {action} — {detail}")
            except Exception as e:  # noqa: BLE001
                report["providers"].append(
                    {"name": spec.get("name"), "action": "error", "detail": str(e)}
                )
                log_line(f"provider {spec.get('name')}: error — {e}")
        prov.save_registry(entries)

    return report


# ── install / uninstall ───────────────────────────────────────────────────


def systemd_available() -> bool:
    return Path("/run/systemd/system").exists()


def unit_env_lines(env: dict[str, str] | None = None) -> list[str]:
    """Contour env for the unit: CEKI_HOME + port + API/relay URLs (when set)."""
    from ._state import ceki_home

    src = env if env is not None else dict(os.environ)
    lines = [
        "Environment=CEKI_AUTOUPDATER=1",
        f"Environment=CEKI_HOME={ceki_home()}",
        f"Environment=CEKI_DAEMON_PORT={src.get('CEKI_DAEMON_PORT') or '18777'}",
    ]
    for key in ("CEKI_API_URL", "CEKI_RELAY_URL", "CEKI_CHAT_URL"):
        v = (src.get(key) or "").strip()
        if v:
            lines.append(f"Environment={key}={v}")
    return lines


def unit_content(python: str, interval_sec: int) -> str:
    env_lines = "\n".join(unit_env_lines())
    return (
        "[Unit]\n"
        "Description=ceki SDK + provider image autoupdater\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={python} -m ceki_sdk.cli autoupdater run --interval {interval_sec}\n"
        "Restart=always\n"
        "RestartSec=30\n"
        f"{env_lines}\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def install_service(*, interval_sec: int = DEFAULT_INTERVAL_SEC) -> dict[str, Any]:
    if not systemd_available():
        return {
            "ok": False,
            "detail": "systemd not available — run `ceki autoupdater run` under your supervisor",
        }
    unit_path = unit_path_for()
    unit_name = unit_name_for()
    try:
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit_content(sys.executable, interval_sec))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": f"cannot write {unit_path}: {e}"}
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    r = subprocess.run(["systemctl", "enable", "--now", unit_name], capture_output=True)
    if r.returncode != 0:
        return {"ok": False, "detail": f"systemctl enable: {r.stderr.decode().strip()}"}
    return {"ok": True, "detail": f"installed {unit_name}"}


def uninstall_service() -> dict[str, Any]:
    unit_path = unit_path_for()
    unit_name = unit_name_for()
    if systemd_available():
        subprocess.run(["systemctl", "disable", "--now", unit_name], capture_output=True)
    try:
        unit_path.unlink(missing_ok=True)
    except Exception:
        pass
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    return {"ok": True, "detail": f"removed {unit_name}"}


def is_installed_package() -> bool:
    """True when ceki_sdk is imported from site-packages, not a checkout."""
    try:
        import ceki_sdk as pkg

        path = str(getattr(pkg, "__file__", "") or "")
    except Exception:
        return False
    return ("site-packages" in path) or ("dist-packages" in path)


def lazy_ensure_installed() -> bool:
    """First CLI run: install the unit if it is not there yet (idempotent).

    Only for an installed package — a CLI run from a git checkout must never
    register a host service pointing at that checkout.
    """
    if not systemd_available() or not is_installed_package():
        return False
    if unit_path_for().exists():
        return True
    return bool(install_service().get("ok"))


def service_status() -> dict[str, Any]:
    active = "systemd unavailable"
    if systemd_available():
        r = subprocess.run(
            ["systemctl", "is-active", unit_name_for()], capture_output=True, text=True
        )
        active = (r.stdout or "").strip() or "unknown"
    return {"unit": str(unit_path_for()), "active": active, "version": installed_version()}


def tail_log(tail: int = 50) -> str:
    from ._state import ceki_home

    p = ceki_home() / "autoupdater.log"
    if not p.exists():
        return ""
    lines = p.read_text(errors="replace").splitlines()
    return "\n".join(lines[-tail:])


def run_loop(*, interval_sec: int = DEFAULT_INTERVAL_SEC, once: bool = False,
             notify: Callable[[dict[str, Any], dict[str, Any]], None] | None = None) -> None:
    while True:
        rep = tick(notify=notify)
        log_line(f"tick: sdk={rep.get('sdk')} providers={json.dumps(rep.get('providers'))}")
        if once:
            return
        time.sleep(interval_sec)
