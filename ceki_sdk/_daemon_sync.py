"""Keep a running daemon in step with the SDK version installed on disk.

A daemon is a long-lived process holding the modules it imported at start, so
``pip install -U ceki-sdk`` does not affect it.  Without this, the freshly
installed CLI drives a daemon built from older sources: ``navigate`` returns
the old shape instead of the page graph, and any route that gained a return
value answers ``None``.  Nothing fails loudly — the daemon simply runs last
week's code, sometimes for days.

Lives in its own module so it can be unit-tested without importing the CLI
entry point.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .daemon import DAEMON_HOST, _effective_pid_file, _health, daemon_port, same_contour

log = logging.getLogger(__name__)

#: How long to wait for a clean shutdown before escalating to SIGKILL, and for
#: the replacement to answer /health.
SHUTDOWN_WAIT = 5.0
STARTUP_WAIT = 5.0


def on_disk_version() -> str:
    """Version of the SDK that is *on disk* right now — what a restart loads."""
    try:
        from importlib.metadata import version

        return version("ceki-sdk")
    except Exception:  # pragma: no cover - source tree without metadata
        try:
            from . import __version__

            return str(__version__)
        except Exception:
            return "unknown"


def running_version(health: dict | None) -> str | None:
    """Version the daemon reported, or ``None`` for a pre-2.41.0 build."""
    value = (health or {}).get("version")
    return value if isinstance(value, str) and value else None


def capture_daemon_env(pid: int) -> dict[str, str] | None:
    """Reconstruct the environment a running daemon was started with.

    This is why a restart cannot simply re-run ``ceki daemon start`` in the
    caller's shell: the daemon's identity — its agent token, rent schedules,
    filters — lives in its environment, and the caller is a different agent
    with a different token.  Inheriting the caller's env silently re-homes the
    daemon onto another account: it keeps answering on the same port while
    billing (and acting as) the wrong agent.

    Returns ``None`` when the environment cannot be read (another user's
    process, /proc unavailable, non-Linux) — callers must then leave the
    daemon alone rather than restart it under the wrong identity.
    """
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None

    env: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry or b"=" not in entry:
            continue
        key_b, _, value_b = entry.partition(b"=")
        try:
            key = key_b.decode()
            value = value_b.decode(errors="surrogateescape")
        except Exception:  # pragma: no cover - undecodable entry
            continue
        if not key.isidentifier():
            continue
        env[key] = value
    if not env.get("PATH"):
        return None  # unreadable or incomplete — do not risk it

    # cwd: the directory the daemon resolved its config against.
    try:
        env["PWD"] = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        env.pop("PWD", None)
    return env


def _health_now(port: int | None = None) -> dict | None:
    return _health(port if port is not None else daemon_port())


def restart_daemon(*, port: int | None = None) -> bool:
    """Stop the daemon (if any) and start the on-disk build.

    Returns ``True`` when a daemon answers afterwards on the installed version
    (or on a build that does not report one yet).
    """
    target_port = port if port is not None else daemon_port()
    health = _health_now(target_port)
    # Never restart a daemon of another contour: it serves a different API
    # (prod vs dev) and its replacement would come up under our env.
    if health and health.get("ok") is True and not same_contour(health):
        log.error(
            "daemon on this port serves another contour (api_url mismatch) — not restarting it"
        )
        return False
    pid = (health or {}).get("pid")
    if not isinstance(pid, int):
        pid = None

    # Read the old daemon's identity BEFORE signalling it.  Reading it after
    # the kill finds nothing: the process is gone and /proc/<pid>/environ with
    # it, so the replacement would come up under the caller's environment.
    inherited = capture_daemon_env(pid) if pid else None
    if pid and inherited is None:
        log.error(
            "cannot read the running daemon's environment — refusing to restart "
            "it under this shell's identity (that would switch it to the wrong "
            "agent account)"
        )
        return False

    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.time() + SHUTDOWN_WAIT
        while time.time() < deadline:
            if _health_now(target_port) is None:
                break
            time.sleep(0.1)
        # Graceful shutdown hangs when WS connections never close (seen on a
        # days-old daemon with dangling sockets), so bound the wait and escalate.
        if _health_now(target_port) is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.2)

    _effective_pid_file(target_port).unlink(missing_ok=True)

    env = inherited if inherited is not None else dict(os.environ)
    cwd = env.get("PWD") or None
    if cwd and not os.path.isdir(cwd):
        cwd = None
    log_path = Path("/tmp/ceki-daemon.log")
    with log_path.open("a") as log_file:
        subprocess.Popen(
            [sys.executable, "-m", "ceki_sdk.daemon"],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
            env=env,
            cwd=cwd,
        )

    deadline = time.time() + STARTUP_WAIT
    while time.time() < deadline:
        data = _health_now(target_port)
        if data and data.get("ok") is True:
            reported = running_version(data)
            return reported is None or reported == on_disk_version()
        time.sleep(0.2)
    return False


def sync_daemon_version(
    *,
    quiet: bool = False,
    probe: Callable[[], dict | None] | None = None,
    restart: Callable[[], bool] | None = None,
) -> bool:
    """Restart a daemon whose loaded SDK version differs from the on-disk one.

    Browsers held by the daemon end their sessions on restart, so an in-flight
    rental is never killed silently: if the daemon holds sessions (or cannot
    prove it holds none) the caller gets a warning and keeps the stale daemon.

    Returns ``True`` when the daemon is (now) on the on-disk version.
    """
    # Escape hatch for callers that manage the daemon themselves.
    if os.environ.get("CEKI_DAEMON_NO_AUTOUPDATE") == "1":
        return True

    check = probe or (lambda: _health_now())
    do_restart = restart or restart_daemon

    health = check()
    if not health or health.get("ok") is not True:
        return False  # not running — nothing to sync

    # A daemon of another contour on this port is not ours to sync.
    if not same_contour(health):
        return False

    # Both SDKs serve the same port with the same /health shape. Restarting a
    # daemon written in the other language would swap the implementation under
    # the operator's feet — same port, different program, and the way back is
    # the other SDK. Leave it to its owner.
    #
    # A missing `runtime` is NOT "ours by default": daemons predating this
    # field (including every JS build before it was added) answer without it,
    # and guessing wrong here restarts a node daemon as a python one. Cannot
    # prove ownership → do not touch it; `ceki daemon restart` still works when
    # an operator means it explicitly.
    runtime = health.get("runtime")
    if runtime != "python":
        if not quiet:
            who = runtime if isinstance(runtime, str) and runtime else "another SDK"
            print(
                f"daemon is running {running_version(health) or 'an unknown build'} "
                f"from {who} — not restarting it from the python CLI. "
                "Run `ceki daemon restart` if you mean it.",
                file=sys.stderr,
            )
        return False

    running = running_version(health)
    wanted = on_disk_version()
    if running is not None and running == wanted:
        return True

    # A daemon that reports no session count cannot prove it is idle, and
    # restarting would end somebody's rental.  Refuse before touching anything.
    sessions = health.get("sessions")
    if not isinstance(sessions, int) or sessions > 0:
        if not quiet:
            print(
                f"daemon is running {running or 'an older build'} but {wanted} "
                "is installed, and it holds live sessions — not restarting. "
                "Run `ceki daemon restart` when they finish.",
                file=sys.stderr,
            )
        return False

    if not quiet:
        print(
            f"daemon is running {running or 'an older build'} but {wanted} is "
            "installed — restarting it",
            file=sys.stderr,
        )

    restarted = do_restart()
    if not restarted and not quiet:
        print("daemon restart failed; continuing on the running build", file=sys.stderr)
    return restarted
