from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def ceki_home() -> Path:
    """Root directory for SDK state (sessions, holders, providers, logs).

    ``CEKI_HOME`` overrides the default ``~/.ceki`` so two contours (prod and
    dev) on one host keep separate state: session ids and provider registries
    come from different databases and would otherwise collide.
    """
    override = (os.environ.get("CEKI_HOME") or "").strip()
    return Path(override) if override else Path.home() / ".ceki"


_STATE_DIR = ceki_home() / "sessions"


def _ensure_dir() -> None:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)


def load_session(sid: str) -> dict[str, Any] | None:
    path = _STATE_DIR / f"{sid}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def save_session(sid: str, data: dict[str, Any]) -> None:
    _ensure_dir()
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    path = _STATE_DIR / f"{sid}.json"
    path.write_text(json.dumps(data))


def delete_session(sid: str) -> None:
    path = _STATE_DIR / f"{sid}.json"
    path.unlink(missing_ok=True)


def get_last_seen_ts(sid: str) -> str | None:
    data = load_session(sid)
    if data is None:
        return None
    return data.get("last_seen_ts")


def update_last_seen_ts(sid: str, ts: str) -> None:
    data = load_session(sid) or {}
    data["last_seen_ts"] = ts
    save_session(sid, data)
