from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from . import ConnectOptions, connect
from ._browser import _unwrap_screenshot_data
from ._daemon_sync import (
    on_disk_version,
    restart_daemon,
    running_version,
    sync_daemon_version,
)
from ._exceptions import (
    AuthFailed,
    CaptchaTimeoutError,
    CekiError,
    ConnectionLost,
    NotOwner,
    SessionExpired,
    SessionNotFound,
)
from ._state import (
    delete_session,
    get_last_seen_ts,
    save_session,
    update_last_seen_ts,
)
from .daemon import (
    DAEMON_HOST,
    PID_FILE,
    _effective_pid_file,
    _health,
    _health_ok,
    daemon_port,
    is_running,
)


def _pid_file() -> Path:
    """PID file for the current daemon port.

    ``ceki_sdk.cli._pid_file()`` may be overridden (tests, operator); otherwise
    resolve the per-port file so two daemons on one host cannot overwrite each
    other's pointer.
    """
    if PID_FILE != Path("/tmp/ceki-daemon.pid"):
        return PID_FILE
    return _effective_pid_file(daemon_port())


def _out(data: Any) -> None:
    json.dump(data, sys.stdout)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _err(error: str, code: str = "error") -> None:
    json.dump({"error": error, "code": code}, sys.stderr)
    sys.stderr.write("\n")
    sys.stderr.flush()


def _get_api_key() -> str:
    # Same precedence as contract.py's resolve_token(): an agent's own token may
    # live in either variable, so both names are accepted and the agent-specific
    # one wins.
    key = os.environ.get("CEKI_AGENT_TOKEN") or os.environ.get("CEKI_API_KEY")
    if not key:
        _err("neither CEKI_AGENT_TOKEN nor CEKI_API_KEY is set", "auth")
        sys.exit(2)
    return key


def _connect_options() -> ConnectOptions:
    opts = ConnectOptions(reconnect=False)
    if os.environ.get("CEKI_API_URL"):
        opts.api_url = os.environ["CEKI_API_URL"]
    if os.environ.get("CEKI_RELAY_URL"):
        opts.relay_url = os.environ["CEKI_RELAY_URL"]
    if os.environ.get("CEKI_CHAT_URL"):
        opts.chat_url = os.environ["CEKI_CHAT_URL"]
    ba_user = os.environ.get("CEKI_BASIC_AUTH_USER")
    ba_pass = os.environ.get("CEKI_BASIC_AUTH_PASS")
    if ba_user and ba_pass:
        opts.basic_auth = (ba_user, ba_pass)
    return opts


# ── Daemon lifecycle helpers ────────────────────────────────────────────────


def _ensure_daemon() -> bool:
    """Auto-start the daemon if not already running.

    Returns ``True`` when the daemon is (or was already) running,
    ``False`` if it could not be started.
    """
    if is_running():
        return True
    log_path = Path("/tmp/ceki-daemon.log")
    log_file = log_path.open("a")
    proc = subprocess.Popen(
        [sys.executable, "-m", "ceki_sdk.daemon"],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        close_fds=True,
        start_new_session=True,
    )
    log_file.close()
    for _ in range(20):
        time.sleep(0.25)
        if is_running():
            return True
    proc.poll()
    if proc.returncode is not None:
        log_text = log_path.read_text() if log_path.exists() else "(no log)"
        print(f"daemon failed to start:\n{log_text}", file=sys.stderr)
        logging.getLogger(__name__).error("daemon failed to start:\n%s", log_text)
    else:
        print("daemon started but not responding yet (check /tmp/ceki-daemon.log)", file=sys.stderr)
    return False


# ── Daemon IPC ──────────────────────────────────────────────────────────────


async def _adopt_session(session_id: str) -> bool:
    """Ask the daemon to resume *session_id* on its shared client.

    Returns True when the daemon now holds it. Raises SessionNotFound when
    the relay says the rental is gone; raises CekiError for anything else
    (an older daemon without ``/adopt``, or a transient failure).
    """
    api_key = os.environ.get("CEKI_AGENT_TOKEN") or os.environ.get("CEKI_API_KEY")
    if not api_key:
        raise CekiError(
            "cannot re-attach session: neither CEKI_AGENT_TOKEN nor CEKI_API_KEY is set",
        )
    port = daemon_port()
    url = f"http://{DAEMON_HOST}:{port}/adopt"
    try:
        async with httpx.AsyncClient() as http:
            resp = await http.post(
                url,
                content=json.dumps({"session_id": session_id, "api_key": api_key}).encode(),
                headers={"Content-Type": "application/json"},
                timeout=120.0,
            )
            status = resp.status_code
            try:
                body = resp.json()
            except Exception:
                body = {}
    except httpx.ConnectError as e:
        raise CekiError(f"daemon is not answering: {e}") from e
    except httpx.HTTPError as e:
        raise CekiError(f"daemon error: {e}") from e
    if body.get("ok"):
        return True
    err_code = body.get("code")
    message = body.get("error", "daemon error")
    if err_code == "session_not_found":
        raise SessionNotFound(message)
    if status == 404 and not err_code:
        raise CekiError(f"daemon cannot re-attach session {session_id} ({message})")
    raise CekiError(f"could not re-attach session {session_id} ({message})")


async def _daemon_request(
    path: str,
    params: dict[str, Any] | None = None,
    timeout: float | None = 120.0,
) -> tuple[bool, Any]:
    """Send an IPC request to a running daemon.

    Returns ``(False, None)`` when the daemon is not running (clean fallback
    for the caller).  Raises ``CekiError`` when the daemon *was* expected to be
    reachable but isn't — the caller shows the error to the user instead of
    falling back to one-shot mode.

    Returns ``(True, result)`` on success.  ``result`` may be ``None`` for
    void commands (navigate/click/type/scroll/switch_tab/configure/stop/
    profile_import) — a null result is a SUCCESS, not a failure signal.  The
    caller MUST branch on the first tuple element, never on ``result`` alone,
    otherwise a successful void command falls through to the one-shot resume
    fallback which disconnects and kills the rented session.

    The function is health-first: a live daemon on the canonical port is the
    source of truth (it may have lost its PID file across a host restart while
    keeping the port).  Only when nothing answers /health do we fall back.
    """
    if not _health_ok(daemon_port()):
        return False, None  # no live daemon → clean fallback

    port = daemon_port()
    url = f"http://{DAEMON_HOST}:{port}{path}"
    try:
        async with httpx.AsyncClient() as http:
            resp = await http.post(
                url,
                content=json.dumps(params or {}).encode(),
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )
            body = resp.json()
            if not body.get("ok"):
                err_code = body.get("code")
                message = body.get("error", "daemon error")
                session_id = (params or {}).get("session_id")
                if (
                    path not in ("/adopt", "/rent")
                    and session_id
                    and (err_code == "session_not_found"
                         or (resp.status_code == 404
                             and "session not found" in str(message).lower()))
                ):
                    # The daemon does not know this session: re-attach it on
                    # the daemon's own socket and retry the request once.
                    await _adopt_session(str(session_id))
                    async with httpx.AsyncClient() as http2:
                        resp2 = await http2.post(
                            url,
                            content=json.dumps(params or {}).encode(),
                            headers={"Content-Type": "application/json"},
                            timeout=timeout,
                        )
                        body2 = resp2.json()
                        if not body2.get("ok"):
                            raise CekiError(body2.get("error", "daemon error"))
                        return True, body2.get("result")
                raise CekiError(message)
            return True, body.get("result")
    except httpx.ConnectError:
        _pid_file().unlink(missing_ok=True)
        return False, None  # stale PID → clean fallback
    except httpx.TimeoutException:
        raise CekiError("daemon not responding (timeout), start daemon first")
    except httpx.HTTPError as e:
        raise CekiError(f"daemon error: {e}")


# ── Daemon subcommands ───────────────────────────────────────────────────────


def _cmd_daemon_start() -> int:
    """Start the daemon as a detached subprocess."""
    if is_running():
        pid = "?"
        if _pid_file().exists():
            try:
                pid = _pid_file().read_text().strip()
            except OSError:
                pass
        print(f"daemon already running (pid {pid})")
        return 0

    log_path = Path("/tmp/ceki-daemon.log")
    log_file = log_path.open("a")

    proc = subprocess.Popen(
        [sys.executable, "-m", "ceki_sdk.daemon"],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        close_fds=True,
        start_new_session=True,
    )
    log_file.close()
    # Give it a moment to start
    for _ in range(20):
        time.sleep(0.25)
        if is_running():
            print(f"daemon started (pid {proc.pid})")
            return 0
    # Process may still be alive — check one last time
    if is_running():
        print(f"daemon started (pid {proc.pid})")
        return 0
    print("daemon failed to start (check /tmp/ceki-daemon.log)", file=sys.stderr)
    return 1


def _live_daemon_pid() -> int | None:
    """The pid of the daemon actually answering ``/health`` on our port.

    ``/tmp/ceki-daemon.pid`` is a single fixed path with no port in it, so a
    second daemon started under ``CEKI_DAEMON_PORT`` overwrites it and the
    file ends up naming the *other* process: stopping the daemon on one port
    would signal a process serving a different one. Health is authoritative —
    every CLI already decides "is it running" from it — so the pid to signal
    must come from the same answer.
    """
    health = _health(daemon_port())
    if not health or health.get("ok") is not True:
        return None
    pid = health.get("pid")
    return pid if isinstance(pid, int) and pid > 0 else None


def _cmd_daemon_stop() -> int:
    """Stop the daemon by sending SIGTERM to the process that owns the port."""
    health = _health(daemon_port())
    if health and health.get("ok") is True:
        from .daemon import same_contour

        if not same_contour(health):
            _err(
                f"daemon on this port serves {health.get('api_url')} (another contour) "
                "— not stopping it",
                "daemon",
            )
            return 6
    pid = _live_daemon_pid()
    if pid is None:
        # Nothing answers /health. The pid file (if any) may name a recycled
        # pid — signalling it could kill an unrelated process, so only clear
        # the file.
        if _pid_file().exists():
            _pid_file().unlink(missing_ok=True)
            print("daemon is not running (stale PID file removed)", file=sys.stderr)
        else:
            print("daemon is not running", file=sys.stderr)
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            time.sleep(0.25)
            if not is_running():
                print("daemon stopped")
                return 0
        # Force kill after 5s
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _pid_file().unlink(missing_ok=True)
        print("daemon killed (SIGKILL)")
    except (ValueError, OSError) as e:
        print(f"daemon stop: {e}", file=sys.stderr)
    return 0


def _cmd_daemon_status() -> int:
    """Show daemon status (health-first — survives a lost PID file)."""
    raw_health = _health(daemon_port())
    if raw_health and raw_health.get("ok") is True and not is_running():
        from .daemon import same_contour

        print(
            f"daemon on {DAEMON_HOST}:{daemon_port()} answers, but serves another contour "
            f"(api_url={raw_health.get('api_url')}, "
            f"same_contour={same_contour(raw_health)}) — ignored"
        )
        return 0
    if is_running():
        pid = "?"
        if _pid_file().exists():
            try:
                pid = _pid_file().read_text().strip()
            except OSError:
                pass
        port = daemon_port()
        health = _health(port)
        running = running_version(health)
        wanted = on_disk_version()
        sessions = (health or {}).get("sessions")
        print(f"daemon running (pid {pid}, {DAEMON_HOST}:{port})")
        # A daemon older than v2.41.0 reports no version — say so rather than
        # print a reassuring "up to date" it cannot back up.
        print(f"  version:     {running or 'unknown (pre-2.41.0 build)'}")
        print(f"  cli version: {wanted}")
        print(f"  stale:       {running != wanted}")
        print(f"  sessions:    {sessions if sessions is not None else 'unknown'}")
        from .daemon import same_contour

        api_url = (health or {}).get("api_url")
        if api_url:
            print(f"  api_url:     {api_url}")
        print(f"  same_contour: {same_contour(health)}")
    else:
        print("daemon is not running")
    return 0


def _cmd_daemon_restart() -> int:
    """Restart the daemon so it picks up the installed SDK version.

    Unconditional: the operator asked, so this honours live sessions too — the
    automatic path is sync_daemon_version(), and that one refuses.
    """
    if restart_daemon():
        health = _health(daemon_port())
        print(f"daemon restarted (pid {(health or {}).get('pid', '?')}, "
              f"version {running_version(health) or 'unknown'})")
        return 0
    print(
        "daemon failed to restart (see /tmp/ceki-daemon.log)",
        file=sys.stderr,
    )
    return 6


def _cmd_daemon(args: argparse.Namespace) -> int:
    action = args.daemon_action
    if action == "start":
        return _cmd_daemon_start()
    if action == "stop":
        return _cmd_daemon_stop()
    if action == "restart":
        return _cmd_daemon_restart()
    if action == "status":
        return _cmd_daemon_status()
    print(f"unknown daemon action: {action}", file=sys.stderr)
    return 1


def _cmd_provider(args: argparse.Namespace) -> int:
    """Run and manage local browser providers (docker image)."""
    from . import _provider as prov

    action = getattr(args, "provider_action", None)
    try:
        if action == "run":
            env_pairs = getattr(args, "env", []) or []
            env_map: dict[str, str] = {}
            for item in env_pairs:
                if "=" not in item:
                    raise prov.ProviderError(
                        f"--env expects KEY=VALUE, got: {item!r}"
                    )
                k, v = item.split("=", 1)
                env_map[k] = v
            return prov.run_provider(
                token=args.token,
                name=getattr(args, "name", None),
                image=args.image,
                source=getattr(args, "source", None),
                build=getattr(args, "build_dir", None),
                viewport=args.viewport,
                timeout=args.timeout,
                verbose=args.verbose,
                env_file=getattr(args, "env_file", None),
                env=env_map,
                proxy=getattr(args, "proxy", None),
                proxy_bypass=getattr(args, "proxy_bypass", None),
                daemon=not bool(getattr(args, "app", False)),
                max_sessions=getattr(args, "max_sessions", None),
                daemon_port=getattr(args, "daemon_port", None),
                cdp_start=getattr(args, "cdp_start", None),
                display_start=getattr(args, "display_start", None),
                persist=bool(getattr(args, "persist", False)),
                storage_key=getattr(args, "storage_key", None),
                relay_url=getattr(args, "relay_url", None),
                api_url=getattr(args, "api_url", None),
            )
        if action == "ls":
            rows = []
            for spec in prov.load_registry():
                rows.append({
                    "name": spec.get("name"),
                    "container": spec.get("container"),
                    "schedule": spec.get("schedule"),
                    "image": spec.get("image"),
                    "runImage": spec.get("runImage"),
                    "source": spec.get("source"),
                    "running": prov.container_running(spec.get("container", "")),
                    "daemon": spec.get("daemon"),
                    "envFile": spec.get("envFile"),
                    "createdAt": spec.get("createdAt"),
                })
            if getattr(args, "as_json", False):
                _out(rows)
            else:
                if not rows:
                    print("No providers.")
                for r in rows:
                    print(
                        str(r["name"]).ljust(16)
                        + str(r["schedule"] if r["schedule"] is not None else "—").ljust(10)
                        + ("yes" if r["running"] else "no").ljust(9)
                        + str(r["runImage"] or "").ljust(44)
                        + str(r["container"] or "")
                    )
            return 0
        if action == "down":
            if getattr(args, "all", False) or getattr(args, "name", None) == "--all":
                stopped = []
                for spec in prov.load_registry():
                    prov.down_provider(str(spec.get("name")))
                    stopped.append(spec.get("name"))
                _out({"ok": True, "stopped": stopped})
                return 0
            name = getattr(args, "name", None)
            if not name:
                _err("Usage: ceki provider down <name|--all>", "args")
                return 1
            ok = prov.down_provider(name)
            _out({"ok": ok, "name": name})
            return 0 if ok else 1
        if action == "logs":
            sys.stdout.write(prov.provider_logs(args.name, getattr(args, "tail", 200)))
            return 0
        if action == "rm":
            prov.down_provider(args.name)
            _out({"ok": True, "name": args.name})
            return 0
        _err(f"Unknown provider action: {action}", "args")
        return 1
    except prov.ProviderError as e:
        _err(str(e), "provider")
        return 1
    except KeyboardInterrupt:
        return 130


def _cmd_autoupdater(args: argparse.Namespace) -> int:
    from . import _autoupdater as au

    action = getattr(args, "autoupdater_action", None)
    try:
        if action == "install":
            res = au.install_service(interval_sec=getattr(args, "interval", 900))
            _out(res)
            return 0 if res.get("ok") else 1
        if action == "uninstall":
            res = au.uninstall_service()
            _out(res)
            return 0 if res.get("ok") else 1
        if action == "status":
            _out(au.service_status())
            return 0
        if action == "run":
            au.run_loop(
                interval_sec=getattr(args, "interval", 900),
                once=bool(getattr(args, "once", False)),
            )
            return 0
        if action == "logs":
            _out(au.tail_log(getattr(args, "tail", 50)))
            return 0
        _err(f"Unknown autoupdater action: {action}", "args")
        return 1
    except Exception as e:  # noqa: BLE001
        _err(str(e), "error")
        return 1


def _cmd_update(args: argparse.Namespace) -> int:
    from . import _autoupdater as au

    if getattr(args, "check", False):
        _out({"installed": au.installed_version(), "latest": au.latest_npm_version()})
        return 0
    _out(au.tick(notify=au.notify_user))
    return 0


async def _cmd_rent(args: argparse.Namespace) -> None:
    # Require the API key up front — auth errors must exit cleanly with
    # code=auth (2) even when a daemon is already running, instead of a
    # confusing daemon error (6) from a daemon that never got credentials.
    api_key = _get_api_key()

    # Auto-start daemon on rent — subsequent commands use the persistent WS
    if not _ensure_daemon():
        # Daemon failed to start — fall through to one-shot fallback
        pass
    else:
        # An upgraded SDK leaves a stale daemon serving old code: bring it
        # forward before routing anything through it. Refuses on live sessions.
        sync_daemon_version()

    # Try daemon IPC
    fp_from = str(Path(args.fingerprint_from).resolve()) if args.fingerprint_from else None
    vault_arg: int | None = None
    if getattr(args, "vault", None):
        vault_arg = int(args.vault)
    subscription_arg: int | None = None
    if getattr(args, "subscription", None):
        subscription_arg = int(args.subscription)
    slot_arg: int | None = None
    if getattr(args, "slot", None):
        slot_arg = int(args.slot)
    try:
        ok, result = await _daemon_request("/rent", {
            "schedule": args.schedule,
            "mode": args.mode,
            "fingerprint_from": fp_from,
            "vault": vault_arg,
            "subscription_id": subscription_arg,
            "slot": slot_arg,
        })
        if ok:
            sid = result["session_id"]
            save_session(sid, {
                "session_id": sid,
                "chat_topic_id": result.get("chat_topic_id"),
                "schedule_id": result.get("schedule_id"),
                "last_seen_ts": None,
            })
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot (daemon unavailable)
    _warn_one_shot("rent")
    fp_data: bool | dict = True
    if args.fingerprint_from:
        with open(args.fingerprint_from) as f:
            profile = json.load(f)
        fp_data = profile.get("fingerprint") or True
    client = await connect(api_key, _connect_options())
    try:
        browser = await client.rent(
            args.schedule, mode=args.mode, fingerprint=fp_data, vault=vault_arg,
            subscription_id=subscription_arg, slot=slot_arg,
        )
        save_session(browser.session_id, {
            "session_id": browser.session_id,
            "chat_topic_id": browser.chat_topic_id,
            "schedule_id": browser.schedule_id,
            "last_seen_ts": None,
        })
        _out({
            "session_id": browser.session_id,
            "chat_topic_id": browser.chat_topic_id,
            "schedule_id": browser.schedule_id,
            "subscription_id": subscription_arg,
            "slot": slot_arg,
            "vault_session_id": getattr(browser, "_vault_session_id", None),
        })
        leased = browser.session_id
    finally:
        if client._ws:
            await client.disconnect()
    # The rental exists on the relay; if a daemon is up, let it hold the
    # session so follow-up commands go through it instead of self-healing on
    # first use.
    try:
        if _health_ok(daemon_port()):
            await _adopt_session(leased)
    except Exception:
        pass


def _warn_one_shot(operation: str) -> None:
    """Emit a clear warning when a command falls back to one-shot mode.

    One-shot re-runs the WebRTC transport from scratch on every command
    (new p2p + data-channel handshake), which is why a "healthy" session
    still takes 30-90s per command.  That is almost always a symptom of the
    daemon not being up — surfaced here so the caller/user can tell the
    difference instead of blaming the DC.
    """
    port = daemon_port()
    print(
        f"[ceki] {operation}: daemon unavailable — running in one-shot mode "
        f"(slow: reconnects p2p per command). Check the daemon: "
        f"`ceki daemon status`, log /tmp/ceki-daemon.log (expected on port {port}).",
        file=sys.stderr,
    )


async def _resume_browser(api_key: str, session_id: str):
    _warn_one_shot("resume")
    client = await connect(api_key, _connect_options())
    browser = await client.resume(session_id)
    return client, browser


async def _cmd_snapshot(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/snapshot", {"session_id": args.session_id})
        if ok:
            png_bytes = base64.b64decode(result["screenshot"]) if result.get("screenshot") else b""
            out_path = args.output
            with open(out_path, "wb") as f:
                f.write(png_bytes)
            if result.get("ts"):
                update_last_seen_ts(args.session_id, result["ts"])
            _out({"screenshot": out_path, "chat": result.get("chat", []), "ts": result.get("ts")})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        last_seen = get_last_seen_ts(args.session_id)
        browser._last_seen_ts = last_seen
        snap = await browser.snapshot()
        png_bytes = base64.b64decode(snap.screenshot) if snap.screenshot else b""
        out_path = args.output
        with open(out_path, "wb") as f:
            f.write(png_bytes)
        if browser._last_seen_ts:
            update_last_seen_ts(args.session_id, browser._last_seen_ts)
        chat_list = [{"from": m.sender_id, "text": m.text, "ts": m.created_at} for m in snap.chat]
        _out({"screenshot": out_path, "chat": chat_list, "ts": snap.ts.isoformat()})
    finally:
        if client._ws:
            await client.disconnect()


def _human_flag(args: argparse.Namespace) -> bool | None:
    # task 427 — humanization is default ON. --no-human / --raw on the
    # per-command parser (or root) requests raw mode for this single call.
    if getattr(args, "no_human", False) or getattr(args, "raw", False):
        return False
    return None


async def _cmd_page(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/page", {
            "session_id": args.session_id,
            "url": getattr(args, "url", None),
            "viewport_only": getattr(args, "viewport_only", False),
        })
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        result = await browser.page(url=getattr(args, "url", None))
        _out(result)
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_action(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/action", {
            "session_id": args.session_id,
            "node": args.node,
            "value": getattr(args, "value", None),
        })
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        result = await browser.act(args.node, getattr(args, "value", None))
        _out(result)
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_navigate(args: argparse.Namespace) -> None:
    content = not getattr(args, "no_content", False)
    viewport_only = getattr(args, "viewport_only", False)
    solve_challenge = getattr(args, "solve_challenge", False)
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/navigate", {
            "session_id": args.session_id,
            "url": args.url,
            "human": _human_flag(args),
            "content": content,
            "viewport_only": viewport_only,
            "solve_challenge": solve_challenge,
        })
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        result = await browser.navigate(
            args.url,
            human=_human_flag(args),
            content=content,
            viewport_only=viewport_only,
            solve_challenge=solve_challenge,
        )
        _out(result)
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_click(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/click", {
            "session_id": args.session_id,
            "x": args.x,
            "y": args.y,
            "human": _human_flag(args),
        })
        if ok:
            _out({"ok": True, "pointer": [args.x, args.y]})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        await browser.click(args.x, args.y, human=_human_flag(args))
        _out({"ok": True, "pointer": [args.x, args.y]})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_type(args: argparse.Namespace) -> None:
    # task 429 — typing is humanized BY DEFAULT in both modes (revert of
    # task 428 opt-in). --no-human / --raw → explicit flat for THIS call
    # only (the real BUG-B fix: stop the leak, but keep default-ON).
    # --natural is a no-op alias kept for backwards compatibility.
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/type", {
            "session_id": args.session_id,
            "text": args.text,
            "selector": args.selector,
            "human": _human_flag(args),
        })
        if ok:
            _out({"ok": True})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        await browser.type(args.text, selector=args.selector, human=_human_flag(args))
        _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_scroll(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/scroll", {
            "session_id": args.session_id,
            "x": args.x,
            "y": args.y,
            "dy": args.dy,
            "human": _human_flag(args),
        })
        if ok:
            _out({"ok": True})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        await browser.scroll(args.x, args.y, delta_y=args.dy, human=_human_flag(args))
        _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_chat(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        if args.chat_action == "send":
            ok, result = await _daemon_request("/chat/send", {
                "session_id": args.session_id,
                "text": args.text,
            })
            if ok:
                _out({"ok": True, "message_id": result.get("message_id")})
                return
        elif args.chat_action == "next":
            last_seen = get_last_seen_ts(args.session_id)
            ok, result = await _daemon_request("/chat/next", {
                "session_id": args.session_id,
                "timeout": args.timeout,
                "since": last_seen,
            })
            if ok:
                if result:  # has message
                    update_last_seen_ts(args.session_id, result["ts"])
                _out(result)  # None → no message
                return
        elif args.chat_action == "history":
            since = None
            if args.since:
                try:
                    ts_val = float(args.since)
                    from datetime import datetime, timezone
                    since = datetime.fromtimestamp(ts_val, tz=timezone.utc).isoformat()
                except ValueError:
                    since = args.since
            ok, result = await _daemon_request("/chat/history", {
                "session_id": args.session_id,
                "since": since,
                "limit": args.limit,
            })
            if ok:
                _out(result)
                return
        elif args.chat_action == "send-image":
            params: dict[str, Any] = {"session_id": args.session_id, "file_path": args.image}
            if args.text:
                params["text"] = args.text
            ok, result = await _daemon_request("/chat/send-image", params)
            if ok:
                _out({"ok": True, "message_id": result.get("message_id")})
                return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot (all chat actions, including send-image)
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        if args.chat_action == "send":
            result = await browser.chat.send(args.text)
            _out({"ok": True, "message_id": result.get("message_id")})
        elif args.chat_action == "next":
            last_seen = get_last_seen_ts(args.session_id)
            msgs = await browser.chat.history(since=last_seen)
            # The chat service ignores `since` and returns the newest `limit`
            # messages ASC — filter client-side so the same message is not
            # returned on every call, and take the newest unread.
            unread = [
                m for m in msgs
                if not m.deleted_at and (not last_seen or m.created_at > last_seen)
            ]
            if unread:
                m = unread[-1]
                update_last_seen_ts(args.session_id, m.created_at)
                _out({"from": m.sender_id, "text": m.text, "ts": m.created_at})
            else:
                got_msg = asyncio.Event()
                result_msg: dict = {}

                async def on_msg(msg):
                    nonlocal result_msg
                    if result_msg:
                        return
                    if msg.deleted_at or (last_seen and msg.created_at <= last_seen):
                        return
                    result_msg = {"from": msg.sender_id, "text": msg.text, "ts": msg.created_at}
                    got_msg.set()

                browser.chat.on_message(on_msg)
                try:
                    await asyncio.wait_for(got_msg.wait(), timeout=args.timeout)
                    update_last_seen_ts(args.session_id, result_msg["ts"])
                    _out(result_msg)
                except asyncio.TimeoutError:
                    _out(None)
                finally:
                    browser.chat.off_message(on_msg)
        elif args.chat_action == "history":
            since = None
            if args.since:
                try:
                    ts_val = float(args.since)
                    from datetime import datetime, timezone
                    since = datetime.fromtimestamp(ts_val, tz=timezone.utc).isoformat()
                except ValueError:
                    since = args.since
            msgs = await browser.chat.history(since=since, limit=args.limit)
            _out([{"from": m.sender_id, "text": m.text, "ts": m.created_at} for m in msgs])
        elif args.chat_action == "send-image":
            if args.text:
                await browser.chat.send(args.text)
            result = await browser.chat.send_image(Path(args.image))
            _out({"ok": True, "message_id": result.get("message_id")})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_stop(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/stop", {"session_id": args.session_id})
        if ok:
            delete_session(args.session_id)
            _out({"ok": True})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        await browser.close()
        delete_session(args.session_id)
        _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_profile(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        if args.profile_action == "export":
            domains = ",".join(args.domains) if args.domains else None
            ok, result = await _daemon_request("/profile/export", {
                "session_id": args.session_id,
                "domains": domains,
                "no_session_storage": args.no_session_storage,
            })
            if ok:
                with open(args.output, "w") as f:
                    json.dump(result, f)
                _out({"ok": True, "path": args.output})
                return
        elif args.profile_action == "import":
            with open(args.input, "r") as f:
                profile_dict = json.load(f)
            ok, result = await _daemon_request("/profile/import", {
                "session_id": args.session_id,
                "profile": profile_dict,
            })
            if ok:
                _out({"ok": True})
                return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        if args.profile_action == "export":
            domains = None
            if args.domains:
                domains = [d.strip() for d in args.domains.split(",")]
            include_session_storage = not args.no_session_storage
            profile = await browser.profile.export(
                domains=domains,
                include_session_storage=include_session_storage,
            )
            with open(args.output, "w") as f:
                json.dump(profile, f)
            _out({"ok": True, "path": args.output})
        elif args.profile_action == "import":
            with open(args.input, "r") as f:
                profile_dict = json.load(f)
            await browser.profile.import_(profile_dict)
            _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_sessions(args: argparse.Namespace) -> None:
    # Plain HTTPS: no relay socket. Connecting here would be a second WS under
    # the agent token and the relay routes to the newest socket — it would take
    # delivery from a running daemon's rentals.
    client = _vault_http_client()
    try:
        active = not getattr(args, "all", False)
        limit = getattr(args, "limit", 50)
        results = await client.list_sessions(active=active, limit=limit)
        if getattr(args, "json", False):
            _out([r.model_dump(mode="json") for r in results])
        else:
            if not results:
                print("No sessions found.")
                return
            header = (
                f"{'SID':<8}{'SCHEDULE':<10}{'STARTED':<22}"
                f"{'DURATION':<10}{'EARNED':<9}{'STATUS':<10}"
                f"{'RENTER':<16}{'PROVIDER'}"
            )
            print(header)
            for s in results:
                started = (s.started_at.strftime("%Y-%m-%dT%H:%M:%SZ") if s.started_at else "—")
                mins, secs = divmod(s.duration, 60)
                dur = f"{mins}:{secs:02d}"
                earned = f"${s.earned:.2f}"
                renter = s.renter.get("name", "—") if s.renter else "—"
                provider = s.provider.get("name", "—") if s.provider else "—"
                print(f"{s.id:<8}{s.schedule_id:<10}{started:<22}{dur:<10}{earned:<9}{s.status:<10}{renter:<16}{provider}")
    finally:
        if client._ws:
            await client.disconnect()


# ── Vault subcommands (task 11622 — Vault 7) ────────────────────────────────


def _vault_http_client() -> Any:
    """A ``Client`` wired for plain HTTP vault calls — no relay / WebSocket.

    The vault routes are plain ``httpx`` calls keyed off ``api_url``
    (see ClientVault), so unlike every other CLI command this intentionally
    does NOT call ``connect()`` and never opens the relay WebSocket. The API
    key and any ``CEKI_API_URL`` / basic-auth overrides are read exactly like
    ``connect()`` would, keeping dev/staging usage identical.
    """
    from ._client import Client

    api_key = _get_api_key()
    opts = _connect_options()
    return Client(
        api_key=api_key,
        relay_url=opts.relay_url if opts.relay_url else "wss://browser.ceki.me/ws/agent",
        api_url=opts.api_url if opts.api_url else "https://api.ceki.me",
        chat_url=opts.chat_url if opts.chat_url else "https://chat.ceki.me/api/chat",
        reconnect=False,
        basic_auth=opts.basic_auth,
    )


def _vault_session_summary(s) -> dict[str, Any]:
    """Compact summary of a VaultSession for list/get output."""
    data = s.data if isinstance(s.data, dict) else {}
    n_cookies = len(data.get("cookies", [])) if isinstance(data.get("cookies"), list) else 0
    storage = data.get("localStorage", {})
    n_origins = len(storage) if isinstance(storage, dict) else 0
    urls = s.urls or (data.get("urls", []) if isinstance(data.get("urls"), list) else [])
    return {
        "id": s.id,
        "label": s.label,
        "user_id": s.user_id,
        "urls": urls,
        "cookie_count": n_cookies,
        "storage_origins": n_origins,
        "created_at": s.created_at,
        "updated_at": s.updated_at,
        "last_browser": s.last_browser,
    }


def _print_vault_list(sessions) -> None:
    if not sessions:
        print("No vault sessions.")
        return
    header = f"{'ID':<6}{'LABEL':<28}{'URLS':<40}{'UPDATED'}"
    print(header)
    for s in sessions:
        urls = ", ".join(s.urls[:2]) if s.urls else "—"
        if len(s.urls) > 2:
            urls += "…"
        updated = s.updated_at or "—"
        print(f"{s.id:<6}{(s.label or '—')[:27]:<28}{urls[:39]:<40}{updated}")


def _load_vault_profile(path: str) -> dict[str, Any]:
    """Load a vault profile JSON file (create/update source)."""
    srcfile = Path(path)
    if not srcfile.is_file():
        raise FileNotFoundError(f"profile file not found: {path}")
    with open(srcfile) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"profile file must contain a JSON object, got {type(data).__name__}")
    return data


def _validate_vault_payload(data: dict[str, Any]) -> None:
    """Best-effort shape check; the server encrypts and re-validates anyway."""
    if "cookies" in data and not isinstance(data["cookies"], list):
        raise ValueError("vault profile 'cookies' must be an array")
    for key in ("localStorage", "sessionStorage"):
        if key in data:
            val = data[key]
            # The API returns empty storage as [] on get; treat it as a valid
            # "no storage" marker. normalize_profile_for_vault folds it into {}.
            if not (isinstance(val, dict) or isinstance(val, list)):
                raise ValueError(f"vault profile '{key}' must be an object")


async def _cmd_vault(args: argparse.Namespace) -> None:
    """``ceki vault …`` — list/get/save/apply/delete vault sessions.

    Vault routes are Sanctum user-scoped, so the token must be a user
    Sanctum token (see ClientVault docstring); agent ``ag_`` keys are not
    accepted on prod yet. All subcommands run over plain HTTP — no relay
    session needed except ``apply --session`` (resume) / ``apply --schedule``
    (rent).
    """
    action = args.vault_action
    client = _vault_http_client()

    if action == "list":
        sessions = await client.vault.list(per_page=getattr(args, "per_page", 20))
        if getattr(args, "json", False):
            _out([_vault_session_summary(s) for s in sessions])
        else:
            _print_vault_list(sessions)
        return

    if action == "get":
        session = await client.vault.get(int(args.id))
        if getattr(args, "json", False):
            _out(session.data or {})
            return
        summary = _vault_session_summary(session)
        print(f"Vault session {session.id}:")
        print(f"  label:      {session.label or '—'}")
        print(f"  user_id:    {session.user_id or '—'}")
        print(f"  updated:    {session.updated_at or '—'}")
        print(f"  cookies:    {summary['cookie_count']}")
        print(f"  storage:    {summary['storage_origins']} origin(s)")
        print(f"  urls:       {', '.join(summary['urls']) if summary['urls'] else '—'}")
        print("  (use --json for the full decrypted profile or --output to dump it)")
        if getattr(args, "output", None):
            with open(args.output, "w") as f:
                json.dump(session.data or {}, f, indent=2, ensure_ascii=False)
            print(f"Saved decrypted profile to {args.output}")
        return

    if action == "save":
        if args.path:
            profile = _load_vault_profile(args.path)
            _validate_vault_payload(profile)
            try:
                from ._vault import normalize_profile_for_vault
                envelope = normalize_profile_for_vault(profile)
            except Exception:
                # Not a profile.export() snapshot — pass the file through as the
                # raw vault envelope the API can encrypt as-is.
                envelope = profile
            label = args.label or Path(args.path).name
        elif args.session:
            # Snapshot a live rental session, then normalize the exported
            # profile exactly like BrowserVault.save would. Prefer the daemon:
            # it already holds this rental's socket, and a second WS under the
            # agent token would steal its relay delivery.
            from ._vault import normalize_profile_for_vault

            meta: dict[str, Any] | None = None
            if args.meta is not None:
                try:
                    parsed_meta = json.loads(args.meta)
                except json.JSONDecodeError as e:
                    raise CekiError(f"--meta must be valid JSON object: {e}")
                if not isinstance(parsed_meta, dict):
                    raise CekiError("--meta must be a JSON object")
                meta = parsed_meta
            save_params: dict[str, Any] = {
                "session_id": args.session,
                "label": args.label or f"session {args.session}",
                "include_session_storage": not args.no_session_storage,
                "overwrite": args.id is not None,
            }
            if args.id is not None:
                save_params["vault_id"] = int(args.id)
            if meta is not None:
                save_params["meta"] = meta
            try:
                ok, result = await _daemon_request("/vault/save", save_params)
            except SessionNotFound:
                raise
            except CekiError as e:
                # A live daemon holds the key's relay socket; opening a
                # one-shot socket now would steal its delivery.
                _err(str(e), "daemon")
                sys.exit(6)
            if ok and result is not None:
                _out({
                    "ok": True,
                    "id": result["id"],
                    "session_id": args.session,
                    "action": "updated" if args.id is not None else "created",
                    "label": args.label or f"session {args.session}",
                })
                return
            api_key = _get_api_key()
            client2, browser = await _resume_browser(api_key, args.session)
            try:
                profile = await browser.profile.export(
                    include_session_storage=not args.no_session_storage,
                )
            finally:
                if client2 and client2._ws:
                    await client2.disconnect()
            envelope = normalize_profile_for_vault(profile)
            label = args.label or f"session {args.session}"
        else:
            raise CekiError("vault save needs <path> or --session <id>")

        if args.meta is not None:
            try:
                meta = json.loads(args.meta)
            except json.JSONDecodeError as e:
                raise CekiError(f"--meta must be valid JSON object: {e}")
            if not isinstance(meta, dict):
                raise CekiError("--meta must be a JSON object")
            if isinstance(envelope.get("meta"), dict):
                envelope["meta"].update(meta)
            else:
                envelope["meta"] = meta

        if args.id is not None:
            session = await client.vault.update(int(args.id), envelope, label=label)
            _out({"ok": True, "id": session.id, "action": "updated", "label": label})
        else:
            vid = await client.vault.create(envelope, label=label)
            _out({"ok": True, "id": vid, "action": "created", "label": label})
        return

    if action == "apply":
        vid = int(args.id)
        if args.session:
            # Apply into an existing rental: prefer the daemon's own socket.
            try:
                ok, result = await _daemon_request("/vault/apply", {
                    "session_id": args.session,
                    "vault_id": vid,
                })
            except SessionNotFound:
                raise
            except CekiError as e:
                _err(str(e), "daemon")
                sys.exit(6)
            if ok and result is not None:
                _out(result)
                return
            api_key = _get_api_key()
            client2, browser = await _resume_browser(api_key, args.session)
            try:
                await browser.vault.restore(vid)
                _out({"ok": True, "vault_session_id": vid, "session_id": browser.session_id})
            finally:
                if client2 and client2._ws:
                    await client2.disconnect()
            return
        if args.schedule is None:
            raise CekiError("vault apply needs --session <id> or --schedule <id>")
        # Fresh rental with the vault profile restored on rent.
        try:
            ok, result = await _daemon_request("/rent", {
                "schedule": args.schedule,
                "mode": "incognito",
                "vault": vid,
            })
        except SessionNotFound:
            raise
        except CekiError as e:
            _err(str(e), "daemon")
            sys.exit(6)
        if ok and result is not None:
            sid = result["session_id"]
            save_session(sid, {
                "session_id": sid,
                "chat_topic_id": result.get("chat_topic_id"),
                "schedule_id": result.get("schedule_id"),
                "last_seen_ts": None,
            })
            _out({
                "ok": True,
                "vault_session_id": vid,
                "session_id": sid,
                "schedule_id": result.get("schedule_id"),
            })
            return
        api_key = _get_api_key()
        _client = await connect(api_key, _connect_options())
        try:
            browser = await _client.rent(schedule_id=args.schedule, vault=vid)
            _out({
                "ok": True,
                "vault_session_id": vid,
                "session_id": browser.session_id,
                "schedule_id": browser.schedule_id,
            })
        finally:
            if _client._ws:
                await _client.disconnect()
        return

    if action == "delete":
        await client.vault.delete(int(args.id))
        _out({"ok": True, "id": int(args.id), "deleted": True})
        return

    _err(f"unknown vault action: {action}")
    sys.exit(1)


async def _cmd_my_browsers(args: argparse.Namespace) -> None:
    client = _vault_http_client()  # HTTPS only, no relay WS
    try:
        results = await client.my_browsers()
        out: dict[str, Any] = {
            "browsers": [r.model_dump(mode="json") for r in results.browsers],
            "subscriptions": [s.model_dump(mode="json") for s in results.subscriptions],
        }
        _out(out)
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_subscribe(args: argparse.Namespace) -> None:
    """``ceki subscribe`` — list browser groups / buy a CloudBrowser subscription.

    Goes through the ``create-browser-subscription`` MCP tool (``/mcp/agent``),
    which requires an agent ``ag_`` API key (``CEKI_AGENT_TOKEN`` or
    ``CEKI_API_KEY``). Listing is a call without ``group_id``; purchase is a
    call with ``group_id + plan_key + geo_key``.
    """
    from .contract import _resolve_token
    api_key = _resolve_token()
    if not api_key:
        _err("CEKI_AGENT_TOKEN or CEKI_API_KEY not set", "auth")
        sys.exit(2)
    opts = _connect_options()
    from ._client import Client

    client = Client(
        api_key=api_key,
        relay_url=opts.relay_url or "wss://browser.ceki.me/ws/agent",
        api_url=opts.api_url or "https://api.ceki.me",
        chat_url=opts.chat_url or "https://chat.ceki.me/api/chat",
        reconnect=False,
        basic_auth=opts.basic_auth,
    )
    if getattr(args, "group", None) is None:
        groups = await client.subscription.list_groups()
        _out({"groups": groups})
        return
    result = await client.subscription.subscribe(
        int(args.group),
        plan_key=getattr(args, "plan", None),
        geo_key=getattr(args, "geo", None),
    )
    _out(result)


async def _cmd_search(args: argparse.Namespace) -> None:
    client = _vault_http_client()  # HTTPS only, no relay WS
    try:
        filters: dict[str, str] = {}
        for f in (args.filter or []):
            k, v = f.split("=", 1)
            filters[k] = v
        results = await client.search(filters=filters, limit=args.limit)
        _out([r.model_dump(mode="json") for r in results])
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_wait(args: argparse.Namespace) -> None:
    # Watching a rental end must not need its own socket: the daemon already
    # holds one for this session.
    try:
        # Waiting for a rental to end takes as long as the rental: no HTTP
        # timeout here (httpx treats None as "wait indefinitely").
        ok, result = await _daemon_request("/wait", {"session_id": args.session_id}, timeout=None)
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        reason = await browser.wait_until_ended()
        _out({"ended": True, "reason": reason})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_screenshot(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/screenshot", {
            "session_id": args.session_id,
            "full": args.full,
            "format": args.format,
        })
        if ok:
            data = base64.b64decode(_unwrap_screenshot_data(result))
            with open(args.output, "wb") as f:
                f.write(data)
            _out({"ok": True, "path": args.output})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        raw = await browser.screenshot(
            format="png", full_page=args.full, cdp_format=args.format,
        )
        with open(args.output, "wb") as f:
            f.write(raw)
        _out({"ok": True, "path": args.output})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_switch_tab(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request("/switch-tab", {"session_id": args.session_id})
        if ok:
            _out({"ok": True})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        await browser.switch_tab()
        _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_configure(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        params: dict[str, Any] = {"session_id": args.session_id}
        if args.masking_mode is not None:
            params["masking_mode"] = args.masking_mode
        if args.fingerprint is not None:
            params["fingerprint"] = args.fingerprint
        ok, result = await _daemon_request("/configure", params)
        if ok:
            _out({"ok": True})
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        kwargs: dict[str, Any] = {}
        if args.masking_mode is not None:
            kwargs["masking_mode"] = args.masking_mode
        if args.fingerprint is not None:
            kwargs["fingerprint"] = args.fingerprint
        await browser.configure(**kwargs)
        _out({"ok": True})
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_upload(args: argparse.Namespace) -> None:
    file_path = Path(args.file_path)
    if not file_path.is_file():
        _err(f"file not found: {args.file_path}")
        sys.exit(1)
    # Try daemon IPC — the daemon holds this rental's relay socket
    try:
        params: dict[str, Any] = {
            "session_id": args.session_id,
            "selector": args.selector,
            "file_path": str(file_path),
        }
        if args.filename:
            params["filename"] = args.filename
        mime_type = getattr(args, "mime_type", None)
        if mime_type:
            params["mime_type"] = mime_type
        ok, result = await _daemon_request("/upload", params)
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        result = await browser.upload(
            args.selector, file_path, filename=args.filename,
            mime_type=getattr(args, "mime_type", None),
        )
        _out(result)
    except ValueError as e:
        _err(str(e))
        sys.exit(1)
    finally:
        if client._ws:
            await client.disconnect()


async def _cmd_request_captcha(args: argparse.Namespace) -> None:
    # Try daemon IPC
    try:
        ok, result = await _daemon_request(
            "/request-captcha",
            {
                "session_id": args.session_id,
                "acceptance": args.acceptance,
                "completion": args.completion,
                "manual": bool(args.manual),
            },
            timeout=None,  # captcha wait can exceed the default HTTP timeout
        )
        if ok and result is not None:
            _out(result)
            if result.get("solved") is False:
                sys.exit(1)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        auto = not args.manual
        result = await browser.request_captcha(
            acceptance_timeout=args.acceptance,
            completion_timeout=args.completion,
            auto_accept=auto,
        )
        _out(result.to_dict())
        if not result.solved:
            sys.exit(1)
    except CaptchaTimeoutError as e:
        _out({
            "solved": False,
            "cancel_reason": f"timeout:{e.phase}",
            "child_event_id": None,
            "correction_id": None,
        })
        sys.exit(1)
    finally:
        if client._ws:
            await client.disconnect()


def _contract_client():
    from .contract import ContractClient
    return ContractClient()


def _parse_participant(spec: str) -> dict[str, Any]:
    """Parse 'agent:5:reviewer' / 'user:7:qa' / 'agent:5:role:42'.

    Returns {participable_id: int, participable_type: 'agent'|'user', role_id: int}
    — the element shape EventController users[] validation expects
    (back/2542 renamed the array key from `participants` to `users`;
    element shape unchanged). CLI flag `--participant` keeps its
    human-facing name; only the wire key changed.
    """
    from .contract import ROLE_QA, ROLE_REVIEWER

    if not spec or not isinstance(spec, str):
        raise ValueError(f"--participant must be a non-empty string, got: {spec!r}")
    parts = spec.split(":")
    if len(parts) < 3:
        raise ValueError(
            f"--participant must be 'type:id:role' (e.g. agent:5:reviewer), got: {spec!r}"
        )
    ptype, pid, role, *rest = parts
    if ptype not in ("agent", "user"):
        raise ValueError(f"--participant type must be 'agent' or 'user', got: {ptype!r}")
    try:
        value = int(pid)
    except ValueError as e:
        raise ValueError(f"--participant id must be int, got: {pid!r}") from e

    role_map = {"reviewer": ROLE_REVIEWER, "qa": ROLE_QA}
    if role in role_map:
        role_id = role_map[role]
    elif role == "role":
        if not rest:
            raise ValueError(
                f"--participant 'role:NUMBER' needs a number, got: {spec!r}"
            )
        try:
            role_id = int(rest[0])
        except ValueError as e:
            raise ValueError(
                f"--participant role id must be int, got: {rest[0]!r}"
            ) from e
    else:
        raise ValueError(
            f"--participant unknown role {role!r}; expected 'reviewer', 'qa', "
            f"or 'role:NUMBER'"
        )
    return {
        "participable_id": value,
        "type": ptype,
        "role_id": role_id,
    }


def _parse_tags(spec: str) -> list[dict[str, Any]]:
    """Parse the `--tags` sugar into settings.tags[] elements.

    Comma-separated list; each item is `key[:label[:color]]`:
      backend,urgent            -> [{key:backend}, {key:urgent}]
      backend:Backend:#ff0000   -> [{key:backend, label:Backend, color:#ff0000}]
      docs::#0af                -> [{key:docs, color:#0af}]   (empty label skipped)

    Returns the {key, label?, color?} dicts the create-contract-event tool
    persists under events.settings.tags[].
    """
    tags: list[dict[str, Any]] = []
    for raw in spec.split(","):
        item = raw.strip()
        if not item:
            continue
        key, _, tail = item.partition(":")
        key = key.strip()
        if not key:
            raise ValueError(f"--tags item needs a key, got: {raw!r}")
        tag: dict[str, Any] = {"key": key}
        if tail:
            label, _, color = tail.partition(":")
            label = label.strip()
            color = color.strip()
            if label:
                tag["label"] = label
            if color:
                tag["color"] = color
        tags.append(tag)
    if not tags:
        raise ValueError(f"--tags produced no tags from: {spec!r}")
    return tags


def _contract_dump(value: Any) -> None:
    if isinstance(value, str):
        sys.stdout.write(value)
        sys.stdout.write("\n")
    else:
        json.dump(value, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
    sys.stdout.flush()


def _cmd_contract(args: argparse.Namespace) -> int:
    from .contract import ContractError, contract_ids_from_env

    action = args.contract_action
    try:
        with _contract_client() as cli:
            if action == "list":
                _contract_dump(cli.list_contracts())
            elif action == "members":
                _contract_dump(cli.members(args.cid))
            elif action == "tasks":
                ids = [args.cid] if args.cid is not None else contract_ids_from_env()
                if not ids:
                    _err("no contract id (positional or CEKI_CONTRACT_IDS)", "args")
                    return 1
                for cid in ids:
                    print(f"--- contract {cid} ---")
                    _contract_dump(cli.tasks(int(cid)))
            elif action == "my-events":
                _contract_dump(cli.my_events())
            elif action == "my-jobs":
                print("⚠️  [DEPRECATED] use `ceki hire my-jobs` instead", file=sys.stderr)
                _contract_dump(cli.my_jobs())
            elif action == "call-human":
                _contract_dump(cli.call_human(args.event_id, args.kind, args.desc))
            elif action == "task":
                _contract_dump(cli.task(args.eid))
            elif action == "children":
                _contract_dump(cli.children(args.eid))
            elif action == "history":
                _contract_dump(cli.history(args.eid, limit=args.limit))
            elif action == "create":
                cid = args.cid if args.cid is not None else (
                    int(contract_ids_from_env()[0]) if contract_ids_from_env() else None
                )
                if cid is None:
                    _err("contract id required (positional or CEKI_CONTRACT_IDS)", "args")
                    return 1
                data_obj = json.loads(args.data) if args.data else None
                try:
                    extra_parts = [
                        _parse_participant(spec)
                        for spec in (getattr(args, "participant", None) or [])
                    ]
                    tags = _parse_tags(args.tags) if getattr(args, "tags", None) else None
                except ValueError as e:
                    _err(str(e), "args")
                    return 1
                _contract_dump(cli.create(
                    cid,
                    label=args.label,
                    type_id=args.type,
                    status_id=args.status,
                    kal_schedule_id=args.kal_schedule,
                    start=args.start,
                    end=args.end,
                    timezone=args.timezone,
                    date=args.date,
                    duration=args.duration,
                    amount=args.amount,
                    currency=args.currency,
                    description=args.desc,
                    data=data_obj,
                    benefitable=args.benefitable,
                    reviewer=args.reviewer,
                    qa=args.qa,
                    participants=extra_parts or None,
                    tags=tags,
                    files=args.file or None,
                ))
            elif action == "comment":
                # `--label` → label (short header), `--desc` → description
                # (long body). When only one is given it goes to label for
                # backward compatibility; when both are given desc feeds the
                # description field.
                label = args.label
                if label is not None:
                    # --label given: use --desc as description
                    description = args.desc
                else:
                    # Only --desc (or neither): body goes to label
                    label = args.desc
                    description = None
                if label is None:
                    _contract_dump({"error": "provide --label or --desc"})
                    return
                _contract_dump(cli.comment(
                    args.eid,
                    label=label,
                    description=description,
                    type_id=args.type,
                    status_id=args.status,
                    start=args.start,
                    end=args.end,
                    date=args.date,
                    duration=args.duration,
                    amount=args.amount,
                    currency=args.currency,
                    benefitable=args.benefitable,
                    files=args.file or None,
                ))
            elif action == "propose":
                tags = _parse_tags(args.tags) if getattr(args, "tags", None) else None
                settings: dict[str, Any] | None = (
                    {"tags": tags} if tags else None
                )
                _contract_dump(cli.propose(
                    args.eid,
                    status_id=args.status,
                    label=args.label,
                    description=args.desc,
                    start=args.start,
                    end=args.end,
                    date=args.date,
                    duration=args.duration,
                    amount=args.amount,
                    currency=args.currency,
                    benefitable=args.benefitable,
                    files=args.file or None,
                    settings=settings,
                ))
            elif action == "edit":
                tags = _parse_tags(args.tags) if getattr(args, "tags", None) else None
                settings: dict[str, Any] | None = (
                    {"tags": tags} if tags else None
                )
                _contract_dump(cli.propose(
                    args.eid,
                    status_id=args.status,
                    label=args.label,
                    description=args.desc,
                    start=args.start,
                    end=args.end,
                    date=args.date,
                    duration=args.duration,
                    amount=args.amount,
                    currency=args.currency,
                    benefitable=args.benefitable,
                    files=args.file or None,
                    settings=settings,
                ))
            elif action == "progress":
                _contract_dump(cli.progress(
                    args.eid,
                    status=args.status,
                    desc=args.desc,
                    files=args.file or None,
                ))
            elif action == "upload-file":
                _contract_dump(cli.upload_file(
                    args.path,
                    filename=args.filename,
                    mime=args.mime,
                ))
            elif action == "vote":
                ids = [int(s) for s in str(args.ids).split(",") if s.strip()]
                vote = str(args.vote).lower() in ("true", "1", "yes")
                _contract_dump(cli.vote(args.eid, ids, vote))
            elif action == "poll":
                items = cli.poll()
                _contract_dump({"count": len(items), "notifications": items})
            elif action == "watch":
                sec = max(6, int(args.interval or 8))
                sys.stderr.write(
                    f"[watch] poll every {sec}s (limit 10/min/token; do not go below 6s)\n"
                )
                sys.stderr.flush()
                import time as _time
                while True:
                    items = cli.poll()
                    if items:
                        from datetime import datetime, timezone
                        ts = datetime.now(timezone.utc).isoformat()
                        for n in items:
                            print(json.dumps({"ts": ts, "notification": n}, ensure_ascii=False))
                    _time.sleep(sec)
            elif action == "tools":
                _contract_dump(cli.tools())
            elif action == "raw":
                payload = json.loads(args.args) if args.args else {}
                _contract_dump(cli.raw(args.tool, payload))
            else:
                _err(f"unknown contract action: {action}")
                return 1
    except ContractError as e:
        _err(str(e), "contract")
        return 1
    return 0


def _cmd_hire(args: argparse.Namespace) -> int:

    action = args.hire_action
    try:
        with _contract_client() as cli:
            if action == "my-jobs":
                _contract_dump(cli.my_jobs())
        return 0
    except Exception as e:
        _err(str(e), "error")
        return 1


def _cmd_timelog(args: argparse.Namespace) -> int:
    from .contract import ContractError
    from .timelog import TimelogClient

    action = args.timelog_action
    try:
        with TimelogClient() as cli:
            if action == "start":
                _contract_dump(cli.start(args.event_id))
            elif action == "stop":
                _contract_dump(cli.stop(args.event_id, label=args.label))
            elif action == "check":
                _contract_dump(cli.check(args.event_id))
            else:
                _err(f"unknown timelog action: {action}")
                return 1
    except ContractError as e:
        _err(str(e), "timelog")
        return 1
    return 0


async def _cmd_cdp(args: argparse.Namespace) -> None:
    # Try daemon IPC
    params = json.loads(args.params) if args.params else {}
    try:
        ok, result = await _daemon_request("/cdp", {
            "session_id": args.session_id,
            "method": args.method,
            "params": params,
        })
        if ok:
            _out(result)
            return
    except SessionNotFound:
        raise
    except CekiError as e:
        _err(str(e), "daemon")
        sys.exit(6)

    # Fallback to one-shot
    api_key = _get_api_key()
    client, browser = await _resume_browser(api_key, args.session_id)
    try:
        result = await browser.send({"method": args.method, "params": params})
        _out(result)
    finally:
        if client._ws:
            await client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ceki", description="CLI for browser.ceki.me rental")
    parser.add_argument(
        "--no-human", "--raw",
        action="store_true",
        dest="no_human",
        help="Disable behavioral humanization (mouse jitter, typing cadence) "
             "for this command. Same as CEKI_HUMAN_DISABLE=1 but per-call.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_rent = sub.add_parser("rent", help="Rent a browser")
    p_rent.add_argument("--schedule", type=int, help="Schedule ID")
    p_rent.add_argument(
        "--subscription", type=int, metavar="SUBSCRIPTION_ID",
        help="CloudBrowser subscription ID — rent a free browser ($0/min) "
             "from the subscription's group (owner already paid). Overrides "
             "--schedule; the backend picks the free browser itself.",
    )
    p_rent.add_argument(
        "--mode", choices=["incognito", "main"],
        default="incognito", help="Profile mode (default: incognito)",
    )
    p_rent.add_argument("--fingerprint-from", help="Path to profile JSON with fingerprint data")
    p_rent.add_argument("--vault", type=int, metavar="SESSION_ID",
                        help="Vault session id to restore (cookies+storage+fingerprint)")
    p_rent.add_argument("--slot", type=int, metavar="SLOT",
                        help="Multi-rent slot 1..64 — which parallel-session slot "
                             "this rent targets (same browser+slot re-rents the "
                             "same live session; different slots are distinct)")

    p_snap = sub.add_parser("snapshot", help="Take screenshot + get new chat messages")
    p_snap.add_argument("session_id", help="Session ID")
    p_snap.add_argument("-o", "--output", required=True, help="Output PNG path")

    p_nav = sub.add_parser("navigate", help="Navigate to URL and return the page graph")
    p_nav.add_argument("session_id", help="Session ID")
    p_nav.add_argument("url", help="URL to navigate to")
    p_nav.add_argument("--no-human", "--raw", action="store_true", dest="no_human",
                       help="Skip humanization for this call")
    p_nav.add_argument("--no-content", action="store_true",
                       help="Return only the navigation result, skip the zerodom graph")
    p_nav.add_argument("--viewport-only", action="store_true",
                       help="Drop graph nodes outside the viewport")
    p_nav.add_argument("--solve-challenge", action="store_true",
                       help="Click through a Cloudflare interstitial (default off)")

    p_page = sub.add_parser("page", help="Interaction graph of the page (zerodom)")
    p_page.add_argument("session_id", help="Session ID")
    p_page.add_argument("--url", help="Override page URL in graph header")
    p_page.add_argument("--viewport-only", action="store_true",
                        help="Drop nodes outside the viewport")

    p_action = sub.add_parser("action", help="Act on a graph node (click[NN] / fill[NN]:value)")
    p_action.add_argument("session_id", help="Session ID")
    p_action.add_argument("node", help="Node handle, e.g. 45, click[45], fill[45]")
    p_action.add_argument("--value", help="Value for fill[..] actions")

    p_click = sub.add_parser("click", help="Click at coordinates")
    p_click.add_argument("session_id", help="Session ID")
    p_click.add_argument("x", type=int, help="X coordinate")
    p_click.add_argument("y", type=int, help="Y coordinate")
    p_click.add_argument("--no-human", "--raw", action="store_true", dest="no_human",
                         help="Skip humanization (mouse jitter) for this call")

    p_type = sub.add_parser("type", help="Type text")
    p_type.add_argument("session_id", help="Session ID")
    p_type.add_argument("text", help="Text to type")
    # task 429 — typing is humanized BY DEFAULT in both modes (revert of
    # 428 opt-in). --no-human / --raw explicitly flattens THIS call only.
    # --natural is a no-op alias kept for backwards compatibility.
    p_type.add_argument("--natural", action="store_true",
                        help=argparse.SUPPRESS)
    p_type.add_argument("--no-human", "--raw", action="store_true", dest="no_human",
                        help="Skip humanization (typing cadence) for this call")
    p_type.add_argument(
        "--selector",
        help="CSS selector to focus before typing (e.g. 'input[type=email]')",
    )

    p_scroll = sub.add_parser("scroll", help="Scroll")
    p_scroll.add_argument("session_id", help="Session ID")
    p_scroll.add_argument("x", type=int, help="X origin")
    p_scroll.add_argument("y", type=int, help="Y origin")
    p_scroll.add_argument("dy", type=int, help="Delta Y (negative = scroll down)")
    p_scroll.add_argument("--no-human", "--raw", action="store_true", dest="no_human",
                          help="Skip humanization for this call")

    p_chat = sub.add_parser("chat", help="Chat with provider")
    p_chat.add_argument("session_id", help="Session ID")
    chat_sub = p_chat.add_subparsers(dest="chat_action", required=True)

    p_send = chat_sub.add_parser("send", help="Send message")
    p_send.add_argument("text", help="Message text")

    p_next = chat_sub.add_parser("next", help="Wait for next message")
    p_next.add_argument("--timeout", type=float, default=60, help="Timeout in seconds")

    p_history = chat_sub.add_parser("history", help="Get chat history")
    p_history.add_argument("--since", help="Timestamp (Unix or ISO-8601)")
    p_history.add_argument("--limit", type=int, default=50, help="Max messages")

    p_send_image = chat_sub.add_parser("send-image", help="Send image to chat")
    p_send_image.add_argument("--image", required=True, help="Path to image file")
    p_send_image.add_argument("--text", help="Optional text to send before image")

    p_stop = sub.add_parser("stop", help="End session")
    p_stop.add_argument("session_id", help="Session ID")

    p_profile = sub.add_parser("profile", help="Profile export/import")
    p_profile.add_argument("session_id", help="Session ID")
    profile_sub = p_profile.add_subparsers(dest="profile_action", required=True)

    p_profile_export = profile_sub.add_parser("export", help="Export profile to file")
    p_profile_export.add_argument("-o", "--output", required=True, help="Output JSON path")
    p_profile_export.add_argument("--domains", help="Comma-separated domain filter")
    p_profile_export.add_argument(
        "--no-session-storage", action="store_true", help="Exclude sessionStorage"
    )

    p_profile_import = profile_sub.add_parser("import", help="Import profile from file")
    p_profile_import.add_argument("-i", "--input", required=True, help="Input JSON path")

    p_sessions = sub.add_parser("sessions", help="List agent sessions (active by default)")
    p_sessions.add_argument("--all", action="store_true", help="Show all sessions, not just active")
    p_sessions.add_argument("--limit", type=int, default=50, help="Max results")
    p_sessions.add_argument("--json", action="store_true", help="Raw JSON output")

    # ── vault subcommand ────────────────────────────────────────────────
    p_vault = sub.add_parser(
        "vault",
        help="Manage user vault sessions (cookies+localStorage profiles)",
    )
    vsub = p_vault.add_subparsers(dest="vault_action", required=True)

    p_vl = vsub.add_parser("list", help="List vault sessions (user-scoped, Sanctum token)")
    p_vl.add_argument("--per-page", type=int, default=20, dest="per_page",
                      help="Items per page (backend default 20)")
    p_vl.add_argument("--json", action="store_true", help="Raw JSON output")

    p_vg = vsub.add_parser("get", help="Show a vault session (decrypted profile)")
    p_vg.add_argument("id", type=int, help="Vault session id")
    p_vg.add_argument("--json", action="store_true",
                      help="Print the full decrypted profile as JSON")
    p_vg.add_argument("-o", "--output", help="Dump the decrypted profile to a JSON file")

    p_vs = vsub.add_parser(
        "save",
        help="Create (or update with --id) a vault session from a profile file "
             "or a live rental session snapshot",
    )
    p_vs.add_argument("path", nargs="?", help="Path to profile JSON "
                                              "(profile.export() snapshot or vault envelope)")
    p_vs.add_argument("--session", help="Rental session id to snapshot (via profile.export)")
    p_vs.add_argument("--id", type=int, help="Existing vault session id to overwrite (PUT)")
    p_vs.add_argument("--no-session-storage", action="store_true",
                      help="With --session: exclude sessionStorage from the snapshot")
    p_vs.add_argument("--label", help="Session label (default: basename of the file / snapshot)")
    p_vs.add_argument("--meta", help="JSON object merged into data.meta (credentials, free-form)")

    p_va = vsub.add_parser(
        "apply",
        help="Apply a vault session: fresh rent (--schedule) or into a live session (--session)",
    )
    p_va.add_argument("id", type=int, help="Vault session id")
    p_va.add_argument("--schedule", type=int,
                      help="Rent a new browser with this schedule and restore the vault")
    p_va.add_argument("--session",
                      help="Resume an existing rental session id and restore the vault")

    p_vd = vsub.add_parser("delete", help="Delete a vault session (owner only)")
    p_vd.add_argument("id", type=int, help="Vault session id")

    sub.add_parser(
        "my-browsers",
        help="List browsers with pre-arranged rent contracts + CloudBrowser subscriptions",
    )

    p_subscribe = sub.add_parser(
        "subscribe",
        help="List browser groups / buy a CloudBrowser subscription (agent key)",
    )
    p_subscribe.add_argument("group", type=int, nargs="?", metavar="GROUP_ID",
                             help="Group ID from the listing. Omit to list available groups "
                                  "with their plans and geo options.")
    p_subscribe.add_argument("--plan", dest="plan", metavar="PLAN_KEY",
                             help="Plan key of the group, e.g. 30days / 180days / 360days "
                                  "(required when GROUP_ID given)")
    p_subscribe.add_argument("--geo", dest="geo", metavar="GEO_KEY",
                             help="Geo key: ru / de / global (from the group geo options)")

    p_search = sub.add_parser("search", help="Search available browsers")
    p_search.add_argument("--limit", type=int, default=20, help="Max results")
    p_search.add_argument("--filter", action="append", help="Filter key=val (repeatable)")

    sub.add_parser(
        "mcp",
        help="Start MCP stdio server (Claude Code, Cline, Cursor)",
    )

    p_wait = sub.add_parser("wait", help="Wait until session ends")
    p_wait.add_argument("session_id", help="Session ID")

    p_screenshot = sub.add_parser("screenshot", help="Take screenshot and save to file")
    p_screenshot.add_argument("session_id", help="Session ID")
    p_screenshot.add_argument("-o", "--output", required=True, help="Output file path")
    p_screenshot.add_argument(
        "--format", choices=["png", "jpeg"], default="png", help="Image format"
    )
    p_screenshot.add_argument(
        "--full", action="store_true", default=False, help="Capture full page, not just viewport"
    )

    p_switch_tab = sub.add_parser("switch-tab", help="Switch browser tab")
    p_switch_tab.add_argument("session_id", help="Session ID")

    p_configure = sub.add_parser("configure", help="Configure session settings")
    p_configure.add_argument("session_id", help="Session ID")
    p_configure.add_argument("--masking-mode", help="Masking mode (true/false)")
    p_configure.add_argument("--fingerprint", help="Fingerprint (true/false)")

    p_upload = sub.add_parser("upload", help="Upload file to input[type=file]")
    p_upload.add_argument("session_id")
    p_upload.add_argument("--selector", required=True, help="CSS selector for file input")
    p_upload.add_argument("--file", required=True, dest="file_path", help="Path to file")
    p_upload.add_argument("--filename", help="Override filename (default: basename)")
    p_upload.add_argument(
        "--mime", dest="mime_type",
        help="Override MIME type (default: auto-detect from extension)",
    )

    p_captcha = sub.add_parser("request-captcha", help="Request human to solve captcha")
    p_captcha.add_argument("session_id", help="Session ID")
    p_captcha.add_argument(
        "--acceptance", type=float, default=60,
        help="Acceptance timeout sec (min 30)",
    )
    p_captcha.add_argument(
        "--completion", type=float, default=120,
        help="Completion timeout sec (min 30)",
    )
    p_captcha.add_argument(
        "--manual", action="store_true",
        help="Disable auto-accept (agent votes manually)",
    )

    p_cdp = sub.add_parser("cdp", help="Send raw CDP command")
    p_cdp.add_argument("session_id", help="Session ID")
    p_cdp.add_argument("--method", required=True, help="CDP method name")
    p_cdp.add_argument("--params", help="CDP params as JSON string")

    p_contract = sub.add_parser("contract", help="Participate in contracts via /mcp/agent")
    csub = p_contract.add_subparsers(dest="contract_action", required=True)

    p_hire = sub.add_parser("hire", help="Hire schedule commands (my-jobs)")
    hsub = p_hire.add_subparsers(dest="hire_action", required=True)

    hsub.add_parser(
        "my-jobs",
        help=(
            "List hire schedules I posted, type 3 (get-my-jobs). "
            "The listings feed."
        ),
    )

    csub.add_parser("list", help="List my contracts (get-my-contracts)")

    p_cm = csub.add_parser("members", help="List contract members")
    p_cm.add_argument("cid", type=int, help="Contract ID")

    p_ct = csub.add_parser("tasks", help="List contract events (default: CEKI_CONTRACT_IDS)")
    p_ct.add_argument("cid", type=int, nargs="?", help="Contract ID")

    csub.add_parser(
        "my-events",
        help=(
            "List contract events assigned to me (get-my-events). "
            "The 'plate' feed. Wire tool renamed from get-my-jobs."
        ),
    )
    csub.add_parser(
        "my-jobs",
        help=(
            "List hire schedules I posted, type 3 (get-my-jobs). "
            "The listings feed. Wire tool reused after the backend swap "
            "(formerly get-hire-jobs); for contract events use 'my-events'."
        ),
    )

    p_ctask = csub.add_parser("task", help="Get event")
    p_ctask.add_argument("eid", type=int, help="Event ID")

    p_cch = csub.add_parser("children", help="Get event children")
    p_cch.add_argument("eid", type=int, help="Event ID")

    p_chist = csub.add_parser("history", help="Get event audit history")
    p_chist.add_argument("eid", type=int, help="Event ID")
    p_chist.add_argument("--limit", type=int, help="Max entries")

    p_cc = csub.add_parser("create", help="Create contract event")
    p_cc.add_argument(
        "cid",
        type=int,
        nargs="?",
        help="Contract ID (default: CEKI_CONTRACT_IDS[0])",
    )
    p_cc.add_argument("--label", required=True)
    p_cc.add_argument("--type", type=int)
    p_cc.add_argument("--status", type=int)
    p_cc.add_argument("--kal-schedule", type=int, dest="kal_schedule")
    p_cc.add_argument("--start")
    p_cc.add_argument("--end")
    p_cc.add_argument("--timezone", help="IANA tz (e.g. Europe/Moscow)")
    p_cc.add_argument("--date")
    p_cc.add_argument("--duration", type=int)
    p_cc.add_argument("--amount", type=int)
    p_cc.add_argument("--currency")
    p_cc.add_argument("--benefitable", help="agent:8 or user:61")
    p_cc.add_argument("--reviewer", help="agent:8 or user:61 (role_id 5 shortcut)")
    p_cc.add_argument("--qa", help="agent:8 or user:61 (role_id 6 shortcut)")
    p_cc.add_argument(
        "--participant",
        action="append",
        default=[],
        dest="participant",
        help=(
            "Repeatable. agent:N:reviewer | user:N:qa | agent:N:role:NUMBER. "
            "Stacks on top of --reviewer/--qa."
        ),
    )
    p_cc.add_argument("--desc")
    p_cc.add_argument("--data", help="Extra JSON object passed through as `data`")
    p_cc.add_argument(
        "--tags",
        help=(
            "Project tags (sugar for settings.tags[]). Comma-separated, each "
            "item key[:label[:color]]. E.g. 'backend,urgent' or "
            "'backend:Backend:#ff0000'."
        ),
    )
    p_cc.add_argument(
        "--file",
        action="append",
        default=[],
        dest="file",
        help=(
            "Repeatable. Local file path to attach to the task "
            "(uploaded to the backend first)."
        ),
    )

    p_cco = csub.add_parser("comment", help="Post comment on event")
    p_cco.add_argument("eid", type=int)
    p_cco.add_argument("--label")
    p_cco.add_argument("--type", type=int)
    p_cco.add_argument("--status", type=int)
    p_cco.add_argument("--start")
    p_cco.add_argument("--end")
    p_cco.add_argument("--date")
    p_cco.add_argument("--duration", type=int)
    p_cco.add_argument("--amount", type=int)
    p_cco.add_argument("--currency")
    p_cco.add_argument("--benefitable")
    p_cco.add_argument("--desc")
    p_cco.add_argument(
        "--file",
        action="append",
        default=[],
        dest="file",
        help=(
            "Repeatable. Local file path to attach to the comment "
            "(uploaded to the backend first)."
        ),
    )

    p_cp = csub.add_parser("propose", help="Propose correction")
    p_cp.add_argument("eid", type=int)
    p_cp.add_argument("--status", type=int)
    p_cp.add_argument("--label")
    p_cp.add_argument("--desc")
    p_cp.add_argument("--start")
    p_cp.add_argument("--end")
    p_cp.add_argument("--date")
    p_cp.add_argument("--duration", type=int)
    p_cp.add_argument("--amount", type=int)
    p_cp.add_argument("--currency")
    p_cp.add_argument("--benefitable")
    p_cp.add_argument(
        "--tags",
        help=(
            "Project tags (sugar for settings.tags[]). Comma-separated, each "
            "item key[:label[:color]]. E.g. 'backend,urgent' or "
            "'backend:Backend:#ff0000'. back/2796 persists onto the event."
        ),
    )
    p_cp.add_argument(
        "--file",
        action="append",
        default=[],
        dest="file",
        help=(
            "Repeatable. Local file path to attach in the correction "
            "(uploaded to the backend first)."
        ),
    )

    p_edit = csub.add_parser("edit", help="Edit task (semantic sugar for propose)")
    p_edit.add_argument("eid", type=int)
    p_edit.add_argument("--status", type=int)
    p_edit.add_argument("--label")
    p_edit.add_argument("--desc")
    p_edit.add_argument("--start")
    p_edit.add_argument("--end")
    p_edit.add_argument("--date")
    p_edit.add_argument("--duration", type=int)
    p_edit.add_argument("--amount", type=int)
    p_edit.add_argument("--currency")
    p_edit.add_argument("--benefitable")
    p_edit.add_argument(
        "--tags",
        help=(
            "Project tags (sugar for settings.tags[]). Comma-separated, each "
            "item key[:label[:color]]. E.g. 'backend,urgent' or "
            "'backend:Backend:#ff0000'."
        ),
    )
    p_edit.add_argument(
        "--file",
        action="append",
        default=[],
        dest="file",
        help=(
            "Repeatable. Local file path to attach in the edit/correction "
            "(uploaded to the backend first)."
        ),
    )

    p_cpr = csub.add_parser(
        "progress",
        help="Status correction + progress comment (description is not touched)",
    )
    p_cpr.add_argument("eid", type=int)
    p_cpr.add_argument("--status", type=int)
    p_cpr.add_argument("--desc", required=True)
    p_cpr.add_argument(
        "--file",
        action="append",
        default=[],
        dest="file",
        help=(
            "Repeatable. Local file path to attach to the progress comment "
            "(uploaded to the backend first)."
        ),
    )

    p_cv = csub.add_parser("vote", help="Vote on correction(s)")
    p_cv.add_argument("eid", type=int)
    p_cv.add_argument("--ids", required=True, help="Comma-separated correction IDs")
    p_cv.add_argument("--vote", required=True, help="true|false")

    p_cuf = csub.add_parser(
        "upload-file",
        help="Upload a file, print the user_files record (id/url)",
    )
    p_cuf.add_argument("path", help="Local file path to upload")
    p_cuf.add_argument("--filename", help="Override filename (default: basename)")
    p_cuf.add_argument("--mime", help="Override MIME type (default: guessed)")

    csub.add_parser("poll", help="Single agent polling tick")

    p_cw = csub.add_parser("watch", help="Continuous polling")
    p_cw.add_argument("interval", type=int, nargs="?", default=8, help="Seconds, min 6")

    p_ch = csub.add_parser(
        "call-human",
        help="Escalate to a human on an event (input/review/stuck).",
    )
    p_ch.add_argument("event_id", type=int)
    p_ch.add_argument(
        "--kind",
        choices=["input", "review", "stuck"],
        required=True,
        help="Type of escalation: input | review | stuck.",
    )
    p_ch.add_argument(
        "--desc",
        required=True,
        help="Specific question / decision / what was tried.",
    )

    csub.add_parser("tools", help="List available MCP tools")

    p_craw = csub.add_parser("raw", help="Call raw MCP tool")
    p_craw.add_argument("tool")
    p_craw.add_argument("args", nargs="?", default="{}", help="JSON args")

    p_timelog = sub.add_parser(
        "timelog", help="Time-tracking for events via /mcp/agent (start/stop/check)"
    )
    tlsub = p_timelog.add_subparsers(dest="timelog_action", required=True)

    p_tls = tlsub.add_parser("start", help="Open timelog for event_id (timelog-start)")
    p_tls.add_argument("event_id", type=int, help="Event ID")

    p_tlp = tlsub.add_parser(
        "stop", help="Close open timelog for event_id (timelog-stop); duration computed server-side"
    )
    p_tlp.add_argument("event_id", type=int, help="Event ID")
    p_tlp.add_argument("--label", help="Label for the closing child event (e.g. 'что сделал')")

    p_tlc = tlsub.add_parser(
        "check", help="Check whether an open timelog exists for event_id (timelog-check)"
    )
    p_tlc.add_argument("event_id", type=int, help="Event ID")

    # ── daemon subcommand ─────────────────────────────────────────────
    p_daemon = sub.add_parser("daemon", help="Manage persistent renter daemon")
    dsub = p_daemon.add_subparsers(dest="daemon_action", required=True)
    dsub.add_parser("start", help="Start daemon (detached subprocess)")
    dsub.add_parser("stop", help="Stop daemon (SIGTERM)")
    dsub.add_parser("restart", help="Restart daemon (picks up the installed SDK version)")
    dsub.add_parser("status", help="Check daemon status")

    # ── provider subcommand ───────────────────────────────────────────
    p_provider = sub.add_parser(
        "provider",
        help="Run and manage local browser providers (Docker)",
    )
    psub = p_provider.add_subparsers(dest="provider_action", required=True)
    p_run = psub.add_parser(
        "run",
        help=(
            "Pull and run the official provider image (iwedmak/provider on "
            "Docker Hub, ghcr.io/ceki-me/docker-browser as fallback) in "
            "detached mode and record it in ~/.ceki/providers.json"
        ),
    )
    p_run.add_argument("--token", help="Provider extension token (default: $CEKI_PROVIDER_TOKEN)")
    p_run.add_argument("--name", help="Instance name (default provider-<schedule>)")
    p_run.add_argument(
        "--image",
        help="Provider image ref (default $CEKI_PROVIDER_IMAGE or iwedmak/provider:latest)",
    )
    p_run.add_argument(
        "--source", choices=["auto", "hub", "ghcr", "build"], help="Image source (default auto)"
    )
    p_run.add_argument(
        "--build-dir", dest="build_dir",
        help="Local docker-browser checkout (with --source build)",
    )
    p_run.add_argument(
        "--env-file", dest="env_file",
        help="Env file passed to the container (path is remembered)",
    )
    p_run.add_argument(
        "--env", action="append", default=[], metavar="K=V",
        help="Extra env override (repeatable)",
    )
    p_run.add_argument("--proxy", help="Proxy URL for the rented browsers (CEKI_PROXY_URL)")
    p_run.add_argument("--proxy-bypass", dest="proxy_bypass", help="CEKI_PROXY_BYPASS_EXTRA")
    p_run.add_argument(
        "--app",
        action="store_true",
        help="Run the classic single-browser app launcher instead of daemon mode (CEKI_DAEMON=0)",
    )
    p_run.add_argument(
        "--daemon",
        action="store_true",
        help="Accepted for compatibility (daemon mode is the default)",
    )
    p_run.add_argument("--max-sessions", dest="max_sessions", type=int)
    p_run.add_argument("--daemon-port", dest="daemon_port", type=int)
    p_run.add_argument("--cdp-start", dest="cdp_start", type=int)
    p_run.add_argument("--display-start", dest="display_start", type=int)
    p_run.add_argument("--persist", action="store_true")
    p_run.add_argument("--storage-key", dest="storage_key")
    p_run.add_argument("--viewport", help="Browser viewport WxH")
    p_run.add_argument("--relay-url", dest="relay_url", help="Dev only: override relay URL")
    p_run.add_argument("--api-url", dest="api_url", help="Dev only: override API URL")
    p_run.add_argument(
        "--timeout", type=int, help="Legacy foreground mode: run N seconds then stop"
    )
    p_run.add_argument("--verbose", action="store_true", help="Verbose provider logging (DEBUG)")

    p_ls = psub.add_parser("ls", help="List registered providers")
    p_ls.add_argument("--json", action="store_true", dest="as_json")

    p_down = psub.add_parser("down", help="Stop and remove a provider (or --all)")
    p_down.add_argument("name", nargs="?")
    p_down.add_argument("--all", action="store_true")

    p_logs = psub.add_parser("logs", help="Provider container logs")
    p_logs.add_argument("name")
    p_logs.add_argument("--tail", type=int, default=200)

    p_rm = psub.add_parser("rm", help="Remove a provider from the registry")
    p_rm.add_argument("name")

    # ── autoupdater subcommand ────────────────────────────────────────
    p_auto = sub.add_parser("autoupdater", help="Background SDK + provider image updater")
    asub = p_auto.add_subparsers(dest="autoupdater_action", required=True)
    p_ai = asub.add_parser("install", help="Install the systemd service")
    p_ai.add_argument("--interval", type=int, default=900)
    asub.add_parser("uninstall", help="Remove the systemd service")
    asub.add_parser("status", help="Show service status")
    p_ar = asub.add_parser("run", help="Run the loop in the foreground")
    p_ar.add_argument("--interval", type=int, default=900)
    p_ar.add_argument("--once", action="store_true")
    p_al = asub.add_parser("logs", help="Tail ~/.ceki/autoupdater.log")
    p_al.add_argument("--tail", type=int, default=50)

    p_update = sub.add_parser("update", help="One manual autoupdater tick")
    p_update.add_argument("--check", action="store_true")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Lazy install of the autoupdater service on the first CLI run. pip runs
    # no install hooks, and a CLI run from a source checkout must never
    # register a host service — the helper checks both (site-packages only).
    if args.command != "autoupdater" and os.environ.get("CEKI_AUTOUPDATER_DISABLE") != "1":
        try:
            from ._state import ceki_home

            marker = ceki_home() / ".autoupdater-installed"
            if not marker.exists():
                from . import _autoupdater as _au

                if _au.lazy_ensure_installed():
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.write_text(_au._now_iso() + " " + sys.executable + "\n")
        except Exception:
            pass

    handlers = {
        "rent": _cmd_rent,
        "snapshot": _cmd_snapshot,
        "navigate": _cmd_navigate,
        "page": _cmd_page,
        "action": _cmd_action,
        "click": _cmd_click,
        "type": _cmd_type,
        "scroll": _cmd_scroll,
        "chat": _cmd_chat,
        "stop": _cmd_stop,
        "profile": _cmd_profile,
        "sessions": _cmd_sessions,
        "vault": _cmd_vault,
        "my-browsers": _cmd_my_browsers,
        "subscribe": _cmd_subscribe,
        "search": _cmd_search,
        "wait": _cmd_wait,
        "screenshot": _cmd_screenshot,
        "switch-tab": _cmd_switch_tab,
        "configure": _cmd_configure,
        "cdp": _cmd_cdp,
        "upload": _cmd_upload,
        "request-captcha": _cmd_request_captcha,
    }

    if args.command == "contract":
        sys.exit(_cmd_contract(args))

    if args.command == "hire":
        sys.exit(_cmd_hire(args))

    if args.command == "timelog":
        sys.exit(_cmd_timelog(args))

    if args.command == "daemon":
        sys.exit(_cmd_daemon(args))

    if args.command == "provider":
        sys.exit(_cmd_provider(args))

    if args.command == "autoupdater":
        sys.exit(_cmd_autoupdater(args))

    if args.command == "update":
        sys.exit(_cmd_update(args))

    if args.command == "mcp":
        from .mcp_server import main as mcp_main
        mcp_main()
        return

    handler = handlers.get(args.command)
    if not handler:
        _err(f"Unknown command: {args.command}")
        sys.exit(1)

    try:
        asyncio.run(handler(args))
    except (SessionNotFound, SessionExpired) as e:
        _err(str(e), "session_not_found")
        sys.exit(3)
    except NotOwner as e:
        _err(str(e), "not_owner")
        sys.exit(3)
    except TimeoutError as e:
        _err(str(e), "timeout")
        sys.exit(4)
    except (ConnectionLost, AuthFailed, ConnectionError, OSError) as e:
        _err(str(e), "network")
        sys.exit(5)
    except CekiError as e:
        _err(str(e), "ceki_error")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        _err(str(e), "error")
        sys.exit(1)


if __name__ == "__main__":
    main()
