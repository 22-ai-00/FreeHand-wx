"""Persistent assistant home layout, daemon identity, and canonical session management.

State lives under $FREEHAND_ASSISTANT_HOME (default ~/.ray-fh), kept separate from upstream
~/.freehand so FreeHand's core files remain clean and future Ray phases drop into the same home.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand import session

DEFAULT_ASSISTANT_NAME = "Ray"
CANONICAL_TITLE = f"主生命流 · {DEFAULT_ASSISTANT_NAME}"
DEFAULT_DAEMON_PORT = 18790

_LOCK = threading.RLock()
_PRIVATE_HOMES: set[str] = set()


def assistant_home() -> Path:
    """Resolve and create the assistant home directory (0700)."""
    raw = os.environ.get("FREEHAND_ASSISTANT_HOME")
    path = Path(raw).expanduser() if raw else (Path.home() / ".ray-fh")
    key = str(path)
    if key not in _PRIVATE_HOMES:
        _PRIVATE_HOMES.add(key)
        with contextlib.suppress(OSError):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            if hasattr(os, "getuid") and path.stat().st_mode & 0o077 and path.stat().st_uid == os.getuid():
                path.chmod(0o700)
    return path


def daemon_config_path() -> Path:
    return assistant_home() / "daemon.json"


def channels_config_path() -> Path:
    return assistant_home() / "channels.json"


def state_path() -> Path:
    return assistant_home() / "assistant.json"


def workspace_dir() -> Path:
    path = assistant_home() / "workspace"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def attachments_dir() -> Path:
    path = assistant_home() / "attachments"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def logs_dir() -> Path:
    path = assistant_home() / "logs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    """Atomically write JSON with restrictive permissions so secrets/tokens are never half-written or world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, mode)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def load_daemon_config() -> dict[str, Any]:
    return _read_json(daemon_config_path())


def ensure_daemon_config(*, port: int | None = None) -> dict[str, Any]:
    """Return persisted host, port, and auth token for the persistent daemon.

    When port == 0, an ephemeral port is returned for this invocation without overwriting a saved fixed port.
    """
    with _LOCK:
        path = daemon_config_path()
        data = _read_json(path)
        changed = False
        if not isinstance(data.get("host"), str) or not data["host"]:
            data["host"] = "127.0.0.1"
            changed = True
        saved_port = data.get("port")
        if not isinstance(saved_port, int) or not (1 <= saved_port <= 65535):
            data["port"] = DEFAULT_DAEMON_PORT
            changed = True
        if port is not None and port > 0 and data.get("port") != int(port):
            data["port"] = int(port)
            changed = True
        if not isinstance(data.get("token"), str) or len(data["token"]) < 16:
            data["token"] = secrets.token_urlsafe(24)
            changed = True
        if changed or not path.exists():
            data["updated"] = time.time()
            atomic_write_json(path, data, mode=0o600)
        effective = dict(data)
        if port == 0:
            effective["port"] = 0
        return effective


def get_canonical_session_id() -> str | None:
    """Return the persisted canonical assistant session ID if it still exists on disk."""
    data = _read_json(state_path())
    sid = data.get("canonical_session_id")
    if not isinstance(sid, str) or not sid or "/" in sid or sid in (".", ".."):
        return None
    if not (session.sessions_dir() / sid / "session.json").is_file():
        return None
    return sid


def ensure_canonical_session(*, overrides: dict[str, Any] | None = None, reset: bool = False) -> Path:
    """Return (or create) the single canonical persistent assistant session directory."""
    with _LOCK:
        if not reset:
            sid = get_canonical_session_id()
            if sid is not None:
                return session.sessions_dir() / sid
        workspace = workspace_dir()
        d = session.create(workspace, interactive=True, overrides=overrides, project=False, web=True)
        meta_path = d / "session.json"
        info = _read_json(meta_path)
        info["title"] = CANONICAL_TITLE
        info["assistant_canonical"] = True
        session._atomic_write_json(meta_path, info)
        atomic_write_json(
            state_path(),
            {
                "canonical_session_id": d.name,
                "name": DEFAULT_ASSISTANT_NAME,
                "workspace": str(workspace),
                "updated": time.time(),
            },
            mode=0o600,
        )
        return d


def rotate_canonical_session(*, overrides: dict[str, Any] | None = None) -> Path:
    """Start a fresh canonical session (used by /new in owner DMs)."""
    return ensure_canonical_session(overrides=overrides, reset=True)


def assistant_info(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of the canonical assistant and gateway state for /api/state and /api/assistant."""
    sid = get_canonical_session_id()
    busy = False
    if hub is not None and sid is not None:
        controller = hub.controllers.get(sid)
        if controller is not None:
            busy = bool(controller.busy or controller.elsewhere)
    gateway = getattr(hub, "gateway", None) if hub is not None else None
    gw_summary = gateway.summary() if gateway is not None else None
    return {
        "name": DEFAULT_ASSISTANT_NAME,
        "label": CANONICAL_TITLE,
        "home": str(assistant_home()),
        "session_id": sid,
        "busy": busy,
        "persistent": bool(getattr(hub, "persistent", False)) if hub is not None else False,
        "gateway_active": bool(gw_summary is not None),
        "gateway": gw_summary,
    }
