"""Local registry of which process is currently commanding a rental.

A rental is a backend row plus an object in the process that holds its
WebSocket. "Active on the backend" is not the same as "abandoned": a one-shot
``client.rent()`` in another process, an app, or a daemon on a different port
all keep working rentals under the same API key.

Startup reconciliation in the daemon needs to tell those apart. Resuming a
rental somebody else is driving is actively harmful — a second WebSocket under
the same agent token takes over relay delivery and the original holder loses
the session, so the daemon ends up owning a rental it cannot command.

This module is that distinction, kept deliberately small:

- :func:`claim` writes ``$HOME/.ceki/holders/<session_id>`` with this process's
  pid, its start time, and a timestamp;
- :func:`is_held` answers "is a *different, live* process driving this right
  now?". A dead pid, a pid whose start time no longer matches (recycled), an
  unreadable file, or a claim older than the stale window all answer ``False``
  so ordinary crash recovery still works;
- :func:`release` drops the claim, but only for the pid that owns it.

Best-effort throughout: this is a coordination hint, never a lock. Every
failure degrades to "not held", which is exactly today's behaviour.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ._state import ceki_home

_HOLDER_DIR = ceki_home() / "holders"

#: A claim older than this cannot be trusted: without a heartbeat it may
#: describe a process that died and whose filesystem entry survived (containers
#: with a frozen clock, a copied home directory, an unclean shutdown). Recovery
#: matters more than protecting a rental nobody has touched in hours.
STALE_AFTER_SECONDS = 12 * 3600


def _path(session_id: str) -> Path:
    return _HOLDER_DIR / str(session_id)


def _proc_start_time(pid: int) -> float | None:
    """The kernel's start time for *pid* (Linux ``/proc``), or ``None``.

    Pids are recycled. Pairing the pid with its start time turns "same pid
    number" into "same process", so a claim cannot be inherited by whatever
    happens to get that pid next.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # Field 22 (starttime), 1-indexed; the comm field may contain spaces and
    # is parenthesised, so split after the closing paren.
    try:
        after_comm = stat.rsplit(")", 1)[1].split()
        return float(after_comm[19])
    except (IndexError, ValueError):
        return None


def claim(session_id: str, *, pid: int | None = None, started_at: float | None = None) -> None:
    """Record that *pid* (default: this process) is driving *session_id*."""
    pid = pid if pid is not None else os.getpid()
    if started_at is None:
        started_at = _proc_start_time(pid)
    payload: dict[str, Any] = {
        "pid": pid,
        "started_at": started_at,
        "claimed_at": time.time(),
    }
    try:
        _HOLDER_DIR.mkdir(parents=True, exist_ok=True)
        _path(session_id).write_text(json.dumps(payload))
    except OSError:
        # A hint that cannot be written must never break a rent.
        pass


def _read(session_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_path(session_id).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _alive(pid: Any, started_at: Any) -> bool:
    """True when *pid* is a live process and, if recorded, still the same one."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but owned by another user — alive, just not ours to signal.
        pass
    except OSError:
        return False
    if started_at is not None:
        actual = _proc_start_time(pid)
        if actual is not None and abs(actual - float(started_at)) > 0.001:
            return False  # pid was recycled by a different process
    return True


def is_held(session_id: str, *, exclude_pid: int | None = None) -> bool:
    """True when another live process is driving *session_id* right now."""
    data = _read(session_id)
    if data is None:
        return False

    pid = data.get("pid")
    if exclude_pid is not None and pid == exclude_pid:
        return False

    claimed_at = data.get("claimed_at")
    if isinstance(claimed_at, (int, float)) and time.time() - claimed_at > STALE_AFTER_SECONDS:
        return False

    if _alive(pid, data.get("started_at")):
        return True

    # Dead, recycled, or too old — the claim is noise. Clear it so it cannot
    # mislead a later pass, then let the caller recover the rental.
    release(session_id)
    return False


def release(session_id: str, *, pid: int | None = None) -> None:
    """Drop the claim. With *pid*, only if that process owns it."""
    if pid is not None:
        data = _read(session_id)
        if data is None or data.get("pid") != pid:
            return
    try:
        _path(session_id).unlink(missing_ok=True)
    except OSError:
        pass
