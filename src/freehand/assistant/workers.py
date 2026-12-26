"""Persistent background worker pool backed by stdlib SQLite (WAL mode) with coalesced handback.

Foreground consciousness delegates long-running tasks via `freehand worker ...` (UNIX CLI, no custom LLM
tool schemas). Each worker owns an isolated FreeHand session hosted by the Hub's Controller pool so
foreground chat, steering, and `/stop` never block or cancel background work.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import math
import os
import queue
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from freehand import export, session
from freehand.assistant import home as assistant_home
from freehand.runtime import providers

if TYPE_CHECKING:
    from freehand.control import Controller

DEFAULT_MAX_WORKERS = 4
DEFAULT_WORKER_AUTO_COMMIT = True
DEFAULT_HANDBACK_COALESCE_S = 0.25
DEFAULT_HANDBACK_RETRY_S = 0.5
DEFAULT_MAX_REPORT_ATTEMPTS = 3
SUMMARY_MAX_CHARS = 1200

ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("completed", "failed", "canceled", "interrupted")
HANDBACK_STATUSES = ("completed", "failed", "canceled")
ALL_STATUSES = ACTIVE_STATUSES + TERMINAL_STATUSES
VALID_HANDBACK_MODES = ("always", "on_error", "never")
DEFAULT_HANDBACK_MODE = "always"

_PENDING_HANDBACK_WHERE = (
    "reported_at IS NULL "
    "AND report_attempts < ? "
    "AND ("
    "  (COALESCE(handback, 'always') = 'always' AND status IN ('completed', 'failed', 'canceled')) "
    "  OR (handback = 'on_error' AND status = 'failed')"
    ")"
)

_FAILED_TURN_STATUSES = frozenset({
    "error",
    "stopped_max_turns",
    "stopped_max_cost",
    "stopped_usage_limit",
    "stopped_refusal",
})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL,
    pending_input TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    origin_platform TEXT NOT NULL DEFAULT '',
    origin_chat_id TEXT NOT NULL DEFAULT '',
    origin_reply_to TEXT NOT NULL DEFAULT '',
    origin_session_id TEXT NOT NULL DEFAULT '',
    handback TEXT NOT NULL DEFAULT 'always',
    model TEXT,
    provider TEXT,
    max_turns INTEGER,
    max_cost_usd REAL,
    result_summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    reported_at REAL,
    report_attempts INTEGER NOT NULL DEFAULT 0,
    run_generation INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_workers_status_created ON workers(status, created_at);
CREATE INDEX IF NOT EXISTS idx_workers_created ON workers(created_at DESC);
"""


class WorkerError(ValueError):
    """Raised when a worker request is invalid or cannot be performed."""


class WorkerNotFoundError(WorkerError):
    """Raised when no worker matches the requested ID or prefix."""


def _parse_int_min(raw: Any, default: int, *, minimum: int = 1) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    return default


def load_max_workers(home_root: Path | None = None) -> int:
    """Resolve max concurrent workers from FREEHAND_MAX_WORKERS or assistant.json."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    limit = DEFAULT_MAX_WORKERS
    workers_cfg = data.get("workers")
    if isinstance(workers_cfg, dict) and workers_cfg.get("max_concurrent") is not None:
        limit = _parse_int_min(workers_cfg.get("max_concurrent"), limit, minimum=1)
    elif data.get("max_workers") is not None:
        limit = _parse_int_min(data.get("max_workers"), limit, minimum=1)
    env_val = os.environ.get("FREEHAND_MAX_WORKERS")
    if env_val is not None and env_val.strip() != "":
        limit = _parse_int_min(env_val, limit, minimum=1)
    return limit


def load_worker_auto_commit(home_root: Path | None = None) -> bool:
    """Resolve whether completed workers auto-commit managed assistant-home edits.

    Defaults to True. Configured via `assistant.json["workers"]["auto_commit"]`
    (or top-level `assistant.json["worker_auto_commit"]`), overridden by
    `FREEHAND_WORKER_AUTO_COMMIT`.
    """
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    enabled = DEFAULT_WORKER_AUTO_COMMIT
    workers_cfg = data.get("workers")
    if isinstance(workers_cfg, dict) and workers_cfg.get("auto_commit") is not None:
        enabled = _parse_bool(workers_cfg.get("auto_commit"), enabled)
    elif data.get("worker_auto_commit") is not None:
        enabled = _parse_bool(data.get("worker_auto_commit"), enabled)
    env_val = os.environ.get("FREEHAND_WORKER_AUTO_COMMIT")
    if env_val is not None and env_val.strip() != "":
        enabled = _parse_bool(env_val, enabled)
    return enabled


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _clip_summary(text: str, limit: int = SUMMARY_MAX_CHARS) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def normalize_handback_mode(raw: Any, *, default: str = DEFAULT_HANDBACK_MODE) -> str:
    """Validate and canonicalize a worker handback policy (always, on_error, never)."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise WorkerError(
            f"Unsupported handback mode {raw!r}; expected one of {', '.join(VALID_HANDBACK_MODES)}."
        )
    text = str(raw).strip().lower()
    if not text:
        return default
    if text == "on-error":
        text = "on_error"
    if text not in VALID_HANDBACK_MODES:
        raise WorkerError(
            f"Unsupported handback mode {raw!r}; expected one of {', '.join(VALID_HANDBACK_MODES)}."
        )
    return text


def should_handback(handback: str | None, status: str) -> bool:
    """Return True when a worker in `status` should trigger a foreground [worker-handback]."""
    mode = str(handback or DEFAULT_HANDBACK_MODE).strip().lower()
    if mode == "never":
        return False
    if mode == "on_error":
        return status == "failed"
    return status in HANDBACK_STATUSES


def _default_title(prompt: str) -> str:
    first = " ".join((prompt or "").strip().splitlines()[0].split()) if (prompt or "").strip() else "worker"
    return first[:64] + ("…" if len(first) > 64 else "")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    raw_hb = row["handback"] if "handback" in keys else None
    handback = str(raw_hb or DEFAULT_HANDBACK_MODE)
    return {
        "id": row["id"],
        "title": row["title"],
        "prompt": row["prompt"],
        "pending_input": row["pending_input"],
        "cwd": row["cwd"],
        "session_id": row["session_id"],
        "status": row["status"],
        "origin_platform": row["origin_platform"],
        "origin_chat_id": row["origin_chat_id"],
        "origin_reply_to": row["origin_reply_to"],
        "origin_session_id": row["origin_session_id"],
        "handback": handback,
        "model": row["model"],
        "provider": row["provider"],
        "max_turns": row["max_turns"],
        "max_cost_usd": row["max_cost_usd"],
        "result_summary": row["result_summary"],
        "error": row["error"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "reported_at": row["reported_at"],
        "report_attempts": int(row["report_attempts"] or 0),
        "run_generation": int(row["run_generation"] or 1),
        "created_iso": _format_ts(row["created_at"]),
        "started_iso": _format_ts(row["started_at"]),
        "finished_iso": _format_ts(row["finished_at"]),
        "reported_iso": _format_ts(row["reported_at"]),
    }


def _status_clause(status_filter: str) -> tuple[str, list[Any]]:
    key = (status_filter or "all").strip().lower()
    if key in ("", "all"):
        return "", []
    if key == "active":
        return "WHERE status IN ('queued', 'running')", []
    if key == "done":
        return "WHERE status IN ('completed', 'failed', 'canceled', 'interrupted')", []
    if key in ALL_STATUSES:
        return "WHERE status = ?", [key]
    raise WorkerError(f"Unsupported worker status filter {status_filter!r}; expected all, active, done, or a status.")


def _last_assistant_text(session_dir: Path) -> str:
    try:
        entries = list(export.timeline(session_dir))
    except (OSError, ValueError):
        return ""
    for entry in reversed(entries):
        if entry.get("kind") == "assistant":
            text = str(entry.get("text") or "").strip()
            if text:
                return text
    return ""


def _session_tail(session_dir: Path, *, full: bool = False, limit: int = 12) -> tuple[list[dict[str, Any]], str]:
    if not (session_dir / "session.json").is_file():
        return [], ""
    try:
        entries = list(export.timeline(session_dir))
    except (OSError, ValueError):
        return [], ""
    final_text = ""
    for entry in reversed(entries):
        if entry.get("kind") == "assistant":
            txt = str(entry.get("text") or "").strip()
            if txt:
                final_text = txt
                break
    selected = entries if full else entries[-max(1, int(limit)):]
    tail: list[dict[str, Any]] = []
    for entry in selected:
        kind = entry.get("kind")
        if kind == "user":
            text = str(entry.get("text") or "")
            tail.append({"kind": "user", "text": text if full else _clip_summary(text, 400)})
        elif kind == "assistant":
            text = str(entry.get("text") or "")
            tail.append({"kind": "assistant", "text": text if full else _clip_summary(text, 800)})
        elif kind == "bash":
            r = entry.get("result") or {}
            cmd_text = str((entry.get("args") or {}).get("command") or "")
            tail.append({
                "kind": "bash",
                "command": _clip_summary(cmd_text, 240 if not full else 2000),
                "exit_code": r.get("exit_code"),
                "output": _clip_summary(export.bash_output(entry), 600 if not full else 8000),
            })
        elif kind == "turn_end":
            tail.append({
                "kind": "turn_end",
                "status": entry.get("status"),
                "summary": _clip_summary(str(entry.get("summary") or ""), 400),
            })
    return tail, final_text


def _inspect_session_outcome(session_dir: Path) -> tuple[str, str, str]:
    """Infer whether a stale 'running' worker actually finished before restart.

    Returns (status, result_summary, error).
    """
    if not (session_dir / "session.json").is_file():
        return "interrupted", "", "Worker interrupted by daemon restart (session missing)."
    last_turn_end: dict[str, Any] | None = None
    saw_user = False
    saw_assistant_after_user = False
    try:
        for ev in export.journal(session_dir):
            kind = ev.get("kind")
            if kind == "user" and not ev.get("queued"):
                saw_user = True
                saw_assistant_after_user = False
                last_turn_end = None
            elif kind == "assistant" and saw_user:
                if str(ev.get("text") or "").strip():
                    saw_assistant_after_user = True
            elif kind == "turn_end":
                last_turn_end = ev
            elif kind == "interrupt":
                last_turn_end = {"status": "interrupted", "summary": ""}
    except (OSError, ValueError):
        return "interrupted", "", "Worker interrupted by daemon restart before completing."
    if last_turn_end is not None and (saw_user or last_turn_end.get("status")):
        turn_status = str(last_turn_end.get("status") or "")
        turn_summary = str(last_turn_end.get("summary") or "").strip()
        if turn_status in ("replied", "done", "completed"):
            final_text = _last_assistant_text(session_dir) or turn_summary
            return "completed", _clip_summary(final_text), ""
        if turn_status in _FAILED_TURN_STATUSES:
            return "failed", "", _clip_summary(turn_summary or f"Worker stopped: {turn_status}", 600)
        if turn_status == "interrupted":
            return "interrupted", "", "Worker interrupted by daemon restart."
    meta = assistant_home._read_json(session_dir / ".state" / "meta.json")
    meta_status = str(meta.get("status") or "").strip().lower()
    finish_summary = str(meta.get("finish_summary") or "").strip()
    if meta_status in ("replied", "done", "completed"):
        final_text = _last_assistant_text(session_dir) or finish_summary
        return "completed", _clip_summary(final_text), ""
    if meta_status in _FAILED_TURN_STATUSES:
        return "failed", "", _clip_summary(finish_summary or f"Worker stopped: {meta_status}", 600)
    if meta_status == "idle" and saw_user and saw_assistant_after_user:
        final_text = _last_assistant_text(session_dir) or finish_summary
        if final_text:
            return "completed", _clip_summary(final_text), ""
    if meta_status == "interrupted":
        return "interrupted", "", "Worker interrupted by daemon restart."
    return "interrupted", "", "Worker interrupted by daemon restart before completing."


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    return assistant_home._resolve_home_path() / "workers.sqlite"


def _empty_summary(target: Path, max_concurrent: int) -> dict[str, Any]:
    return {
        "exists": False,
        "db_path": str(target),
        "max_concurrent": max_concurrent,
        "total": 0,
        "queued": 0,
        "running": 0,
        "completed": 0,
        "failed": 0,
        "canceled": 0,
        "interrupted": 0,
        "recent": [],
    }


def _compact_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "cwd": row["cwd"],
        "session_id": row["session_id"],
        "origin_platform": row["origin_platform"],
        "origin_chat_id": row["origin_chat_id"],
        "handback": row.get("handback", DEFAULT_HANDBACK_MODE),
        "result_summary": _clip_summary(row["result_summary"], 240),
        "error": _clip_summary(row["error"], 240),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "reported_at": row["reported_at"],
    }


def readonly_summary(
    db_path: Path | None = None,
    *,
    limit: int = 8,
    max_concurrent: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only worker pool summary (never creates workers.sqlite)."""
    target = _resolve_db_path(db_path)
    cap = load_max_workers(target.parent) if max_concurrent is None else max(1, int(max_concurrent))
    empty = _empty_summary(target, cap)
    if not target.is_file():
        return empty
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            counts_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM workers GROUP BY status").fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in counts_rows}
            recent_rows = conn.execute(
                "SELECT * FROM workers ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, min(int(limit), 50)),),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return empty
    total = sum(counts.values())
    return {
        "exists": True,
        "db_path": str(target),
        "max_concurrent": cap,
        "total": total,
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "completed": counts.get("completed", 0),
        "failed": counts.get("failed", 0),
        "canceled": counts.get("canceled", 0),
        "interrupted": counts.get("interrupted", 0),
        "recent": [_compact_row(_row_to_dict(r)) for r in recent_rows],
    }


def readonly_list(
    db_path: Path | None = None,
    *,
    status: str = "all",
    limit: int = 50,
    max_concurrent: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only worker listing (never creates workers.sqlite)."""
    target = _resolve_db_path(db_path)
    cap = load_max_workers(target.parent) if max_concurrent is None else max(1, int(max_concurrent))
    where, params = _status_clause(status)
    if not target.is_file():
        return {"workers": [], "count": 0, "summary": _empty_summary(target, cap)}
    bounded = max(1, min(int(limit), 200))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            rows = conn.execute(
                f"SELECT * FROM workers {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (*params, bounded),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return {"workers": [], "count": 0, "summary": _empty_summary(target, cap)}
    items = [_row_to_dict(r) for r in rows]
    return {"workers": items, "count": len(items), "summary": readonly_summary(target, limit=8, max_concurrent=cap)}


def _enrich_worker(record: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    sid = record.get("session_id") or ""
    if not sid:
        return {**record, "transcript_tail": [], "result_text": record.get("result_summary") or ""}
    sdir = session.sessions_dir() / sid
    tail, final_text = _session_tail(sdir, full=full)
    result_text = final_text if (full and final_text) else (record.get("result_summary") or final_text)
    return {**record, "transcript_tail": tail, "result_text": result_text}


def readonly_get(worker_id: str, db_path: Path | None = None, *, full: bool = False) -> dict[str, Any] | None:
    """Strictly read-only lookup for a worker by exact ID or unique prefix."""
    target = _resolve_db_path(db_path)
    needle = (worker_id or "").strip()
    if not needle or not target.is_file():
        return None
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            row = conn.execute("SELECT * FROM workers WHERE id = ?", (needle,)).fetchone()
            if row is None:
                matches = conn.execute("SELECT * FROM workers WHERE id LIKE ? LIMIT 2", (f"{needle}%",)).fetchall()
                if len(matches) != 1:
                    return None
                row = matches[0]
    except (sqlite3.Error, OSError):
        return None
    return _enrich_worker(_row_to_dict(row), full=full)


class WorkerManager:
    """Manages persistent background workers, FIFO queueing, cold-start recovery, and single-delivery handback."""

    def __init__(
        self,
        hub: Any,
        *,
        db_path: Path | None = None,
        max_concurrent: int | None = None,
        auto_commit: bool | None = None,
        handback_coalesce_s: float = DEFAULT_HANDBACK_COALESCE_S,
        handback_retry_s: float = DEFAULT_HANDBACK_RETRY_S,
        max_report_attempts: int = DEFAULT_MAX_REPORT_ATTEMPTS,
    ) -> None:
        self.hub = hub
        self._explicit_db_path = Path(db_path).expanduser() if db_path is not None else None
        self._explicit_max = max(1, int(max_concurrent)) if max_concurrent is not None else None
        self._explicit_auto_commit = bool(auto_commit) if auto_commit is not None else None
        self.handback_coalesce_s = max(0.0, float(handback_coalesce_s))
        self.handback_retry_s = max(0.05, float(handback_retry_s))
        self.max_report_attempts = max(1, int(max_report_attempts))
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None
        self._cancel_requested: set[str] = set()
        self._active_watchers: set[str] = set()
        self._in_flight_handback_ids: set[str] = set()
        self._finalize_hooks: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._finalizing_events: dict[str, threading.Event] = {}
        self._handback_timer: threading.Timer | None = None
        self._shutting_down = False

    @property
    def db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        return assistant_home._resolve_home_path() / "workers.sqlite"

    @property
    def max_concurrent(self) -> int:
        if self._explicit_max is not None:
            return self._explicit_max
        return load_max_workers(self.db_path.parent)

    @property
    def auto_commit(self) -> bool:
        if self._explicit_auto_commit is not None:
            return self._explicit_auto_commit
        return load_worker_auto_commit(self.db_path.parent)

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if not existed:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        if self._initialized_path != path:
            conn.executescript(_SCHEMA_SQL)
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            if "handback" not in cols:
                with conn:
                    conn.execute("ALTER TABLE workers ADD COLUMN handback TEXT NOT NULL DEFAULT 'always'")
            self._initialized_path = path
        return conn

    def _fetch_row_locked(self, conn: sqlite3.Connection, worker_id: str) -> sqlite3.Row:
        needle = (worker_id or "").strip()
        if not needle:
            raise WorkerNotFoundError("Worker ID is required.")
        row = conn.execute("SELECT * FROM workers WHERE id = ?", (needle,)).fetchone()
        if row is not None:
            return row
        matches = conn.execute("SELECT * FROM workers WHERE id LIKE ? LIMIT 2", (f"{needle}%",)).fetchall()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise WorkerError(f"Worker ID prefix {needle!r} is ambiguous.")
        raise WorkerNotFoundError(f"No worker matches {needle!r}.")

    def has_active(self) -> bool:
        """Return True if any worker is queued or running (never creates workers.sqlite)."""
        target = self.db_path
        if not target.is_file():
            return False
        try:
            with contextlib.closing(_open_readonly(target)) as conn:
                row = conn.execute("SELECT 1 FROM workers WHERE status IN ('queued', 'running') LIMIT 1").fetchone()
                return row is not None
        except (sqlite3.Error, OSError):
            return False

    def readonly_summary(self, *, limit: int = 8) -> dict[str, Any]:
        return readonly_summary(self.db_path, limit=limit, max_concurrent=self.max_concurrent)

    def list_workers(self, *, status: str = "all", limit: int = 50) -> dict[str, Any]:
        return readonly_list(self.db_path, status=status, limit=limit, max_concurrent=self.max_concurrent)

    def get_worker(self, worker_id: str, *, full: bool = False) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise WorkerNotFoundError(f"No worker matches {worker_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, worker_id)
        return _enrich_worker(_row_to_dict(row), full=full)

    def reconcile_on_startup(self) -> dict[str, Any]:
        """Reconcile stale running workers left from a crash/restart, recover handbacks, and drain queued work."""
        target = self.db_path
        if not target.is_file():
            return {"reconciled": 0, "completed": 0, "interrupted": 0, "failed": 0, "queued_started": 0, "handbacks": 0}
        now = time.time()
        stats = {"reconciled": 0, "completed": 0, "interrupted": 0, "failed": 0, "queued_started": 0, "handbacks": 0}
        completed_for_commit: list[dict[str, str]] = []
        with self._lock, contextlib.closing(self._connect()) as conn:
            stale = conn.execute("SELECT * FROM workers WHERE status = 'running'").fetchall()
            with conn:
                for row in stale:
                    sid = str(row["session_id"] or "")
                    if sid:
                        new_status, summary, error = _inspect_session_outcome(session.sessions_dir() / sid)
                    else:
                        new_status, summary, error = (
                            "interrupted",
                            "",
                            "Worker interrupted by daemon restart before session started.",
                        )
                    conn.execute(
                        """
                        UPDATE workers
                        SET status = ?, result_summary = ?, error = ?, finished_at = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (new_status, summary, error, now, row["id"]),
                    )
                    stats["reconciled"] += 1
                    stats[new_status] = stats.get(new_status, 0) + 1
                    if new_status == "completed":
                        completed_for_commit.append({
                            "id": str(row["id"]),
                            "session_id": sid,
                            "title": str(row["title"] or ""),
                        })
            pending_handbacks = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM workers WHERE {_PENDING_HANDBACK_WHERE}",
                (self.max_report_attempts,),
            ).fetchone()
            stats["handbacks"] = int(pending_handbacks["cnt"]) if pending_handbacks else 0
        if completed_for_commit:
            if len(completed_for_commit) == 1:
                rec = completed_for_commit[0]
                self._maybe_auto_commit_home(
                    worker_id=rec["id"],
                    session_id=rec["session_id"],
                    title=rec["title"],
                    reason="worker:reconcile",
                    timestamp=now,
                )
            else:
                ids = ", ".join(r["id"] for r in completed_for_commit[:10])
                if len(completed_for_commit) > 10:
                    ids += f" (+{len(completed_for_commit) - 10})"
                self._maybe_auto_commit_home(
                    reason="worker:reconcile",
                    subject_prefix="workers reconcile",
                    extra_meta={"Workers": ids},
                    timestamp=now,
                )
        if stats["handbacks"] > 0:
            self._schedule_handback(delay=0.0)
        stats["queued_started"] = self._drain_queue()
        return stats

    def spawn(
        self,
        prompt: str,
        *,
        title: str = "",
        cwd: str | Path | None = None,
        origin_platform: str = "",
        origin_chat_id: str = "",
        origin_reply_to: str = "",
        origin_session_id: str = "",
        handback: str = DEFAULT_HANDBACK_MODE,
        model: str | None = None,
        provider: str | None = None,
        max_turns: int | None = None,
        max_cost_usd: float | None = None,
        on_finalize: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Persist a new worker row as queued and start it immediately when a slot is available."""
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise WorkerError("Worker prompt must not be empty.")
        raw_cwd = Path(str(cwd)).expanduser() if cwd else assistant_home.workspace_dir()
        if not raw_cwd.exists():
            raise WorkerError(f"Worker working directory does not exist: {raw_cwd}")
        if not raw_cwd.is_dir():
            raise WorkerError(f"Worker working directory is not a directory: {raw_cwd}")
        resolved_cwd = str(raw_cwd.resolve())

        clean_handback = normalize_handback_mode(handback)

        clean_provider: str | None = None
        if provider is not None and str(provider).strip():
            clean_provider = str(provider).strip()
            if clean_provider not in providers.PROVIDERS:
                raise WorkerError(f"Unknown provider {clean_provider!r}.")

        clean_model = str(model).strip() if (model is not None and str(model).strip()) else None

        clean_max_turns: int | None = None
        if max_turns is not None:
            if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
                raise WorkerError("max_turns must be a positive integer.")
            clean_max_turns = max_turns

        clean_max_cost: float | None = None
        if max_cost_usd is not None:
            if isinstance(max_cost_usd, bool):
                raise WorkerError("max_cost_usd must be a positive number.")
            try:
                val = float(max_cost_usd)
            except (TypeError, ValueError):
                raise WorkerError("max_cost_usd must be a positive number.") from None
            if not math.isfinite(val) or val <= 0:
                raise WorkerError("max_cost_usd must be a positive number.")
            clean_max_cost = val

        wid = f"w-{uuid.uuid4().hex[:8]}"
        clean_title = " ".join(str(title or "").split())[:120] or _default_title(clean_prompt)
        now = time.time()

        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO workers (
                        id, title, prompt, pending_input, cwd, session_id, status,
                        origin_platform, origin_chat_id, origin_reply_to, origin_session_id,
                        handback, model, provider, max_turns, max_cost_usd,
                        created_at, report_attempts, run_generation
                    ) VALUES (?, ?, ?, '', ?, '', 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                    """,
                    (
                        wid,
                        clean_title,
                        clean_prompt,
                        resolved_cwd,
                        str(origin_platform or ""),
                        str(origin_chat_id or ""),
                        str(origin_reply_to or ""),
                        str(origin_session_id or ""),
                        clean_handback,
                        clean_model,
                        clean_provider,
                        clean_max_turns,
                        clean_max_cost,
                        now,
                    ),
                )
            if on_finalize is not None:
                self._finalize_hooks[wid] = on_finalize
        self._drain_queue()
        return self.get_worker(wid)

    def _drain_queue(self) -> int:
        to_launch: list[tuple[dict[str, Any], str]] = []
        cap = self.max_concurrent
        with self._lock:
            if self._shutting_down or not self.db_path.is_file():
                return 0
            with contextlib.closing(self._connect()) as conn:
                running_row = conn.execute("SELECT COUNT(*) AS cnt FROM workers WHERE status = 'running'").fetchone()
                running = int(running_row["cnt"]) if running_row else 0
                slots = cap - running
                if slots <= 0:
                    return 0
                queued_rows = conn.execute(
                    "SELECT * FROM workers WHERE status = 'queued' ORDER BY created_at ASC, rowid ASC LIMIT ?",
                    (slots,),
                ).fetchall()
                if not queued_rows:
                    return 0
                now = time.time()
                with conn:
                    for row in queued_rows:
                        rec = _row_to_dict(row)
                        input_text = (rec["pending_input"] or rec["prompt"]).strip()
                        cur = conn.execute(
                            """
                            UPDATE workers
                            SET status = 'running', started_at = ?, pending_input = ''
                            WHERE id = ? AND status = 'queued'
                            """,
                            (now, rec["id"]),
                        )
                        if cur.rowcount:
                            rec["status"] = "running"
                            rec["started_at"] = now
                            rec["pending_input"] = ""
                            self._cancel_requested.discard(rec["id"])
                            self._active_watchers.add(rec["id"])
                            to_launch.append((rec, input_text))
        for rec, input_text in to_launch:
            self._launch_worker(rec, input_text)
        return len(to_launch)

    def _ensure_worker_session(self, rec: dict[str, Any]) -> str:
        assistant_home.ensure_bin_on_path()
        sid = str(rec.get("session_id") or "")
        if sid and (session.sessions_dir() / sid / "session.json").is_file():
            return sid
        overrides: dict[str, Any] = {}
        if rec.get("model"):
            overrides["model"] = rec["model"]
        if rec.get("provider"):
            overrides["provider"] = rec["provider"]
        if rec.get("max_turns") is not None:
            overrides["max_turns"] = int(rec["max_turns"])
        if rec.get("max_cost_usd") is not None:
            overrides["max_cost_usd"] = float(rec["max_cost_usd"])
        d = session.create(
            Path(rec["cwd"]),
            interactive=True,
            overrides=overrides or None,
            project=True,
            web=True,
        )
        meta_path = d / "session.json"
        meta = assistant_home._read_json(meta_path)
        meta["title"] = f"[Worker {rec['id']}] {rec['title']}"
        meta["assistant_worker"] = True
        meta["worker_id"] = rec["id"]
        session._atomic_write_json(meta_path, meta)
        sid = d.name
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute("UPDATE workers SET session_id = ? WHERE id = ?", (sid, rec["id"]))
        return sid

    def _launch_worker(self, rec: dict[str, Any], input_text: str) -> None:
        wid = rec["id"]
        generation = int(rec["run_generation"])
        try:
            sid = self._ensure_worker_session(rec)
            controller = self.hub.controller(sid)
        except Exception as exc:  # noqa: BLE001
            self._finalize_worker(wid, generation, "failed", "", f"Could not create worker session: {exc}")
            with self._lock:
                self._active_watchers.discard(wid)
            self._drain_queue()
            return

        # Register the listener BEFORE controller.send() so fast turns cannot race past turn_end/idle.
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        with controller.lock:
            controller.listeners.append(inbox.put)

        def remove_listener() -> None:
            with controller.lock:
                if inbox.put in controller.listeners:
                    controller.listeners.remove(inbox.put)

        from freehand.control import ControlError

        try:
            controller.send(input_text, mode="steer", source=f"worker:{wid}")
        except ControlError as exc:
            remove_listener()
            self._finalize_worker(wid, generation, "failed", "", str(exc))
            with self._lock:
                self._active_watchers.discard(wid)
            self._drain_queue()
            return
        except Exception as exc:  # noqa: BLE001
            remove_listener()
            self._finalize_worker(wid, generation, "failed", "", repr(exc))
            with self._lock:
                self._active_watchers.discard(wid)
            self._drain_queue()
            return

        threading.Thread(
            target=self._watch_worker,
            args=(wid, generation, controller, inbox),
            name=f"freehand-worker-{wid}",
            daemon=True,
        ).start()

    def _watch_worker(
        self,
        wid: str,
        generation: int,
        controller: Controller,
        inbox: queue.Queue[dict[str, Any]],
    ) -> None:
        step_text = ""
        last_text = ""
        last_turn_status = ""
        last_turn_summary = ""
        finalized = False
        try:
            while not self._shutting_down:
                try:
                    ev = inbox.get(timeout=0.5)
                except queue.Empty:
                    if not controller.busy and inbox.empty():
                        break
                    continue
                kind = ev.get("type")
                if kind == "model_call":
                    if step_text.strip():
                        last_text = step_text
                    step_text = ""
                elif kind == "text":
                    step_text += str(ev.get("delta") or "")
                elif kind == "turn_end":
                    last_turn_status = str(ev.get("status") or "")
                    last_turn_summary = str(ev.get("summary") or "")
                    if step_text.strip():
                        last_text = step_text
                        step_text = ""
                elif kind == "idle":
                    break
            if self._shutting_down:
                return
            reply_text = (step_text.strip() or last_text.strip() or _last_assistant_text(controller.dir)).strip()
            with self._lock:
                cancel_req = wid in self._cancel_requested
                self._cancel_requested.discard(wid)
            if last_turn_status in ("replied", "done"):
                self._finalize_worker(wid, generation, "completed", _clip_summary(reply_text or last_turn_summary), "")
            elif last_turn_status == "interrupted":
                if cancel_req:
                    self._finalize_worker(wid, generation, "canceled", "", "Canceled by request.")
                else:
                    self._finalize_worker(wid, generation, "interrupted", "", "Worker interrupted.")
            elif last_turn_status:
                self._finalize_worker(
                    wid,
                    generation,
                    "failed",
                    "",
                    _clip_summary(last_turn_summary or f"Worker stopped: {last_turn_status}", 600),
                )
            else:
                outcome, summary, err = _inspect_session_outcome(controller.dir)
                if cancel_req and outcome == "interrupted":
                    outcome, err = "canceled", "Canceled by request."
                self._finalize_worker(wid, generation, outcome, summary, err)
            finalized = True
        finally:
            with controller.lock:
                if inbox.put in controller.listeners:
                    controller.listeners.remove(inbox.put)
            with self._lock:
                self._active_watchers.discard(wid)
            if finalized and not self._shutting_down:
                self._evict_controller(controller)
            if finalized or not self._shutting_down:
                self._drain_queue()

    def _evict_controller(self, controller: Controller) -> None:
        sid = controller.dir.name
        canonical_sid = assistant_home.get_canonical_session_id()
        if (canonical_sid and sid == canonical_sid) or assistant_home.is_canonical_session(controller.dir):
            return
        should_close = False
        hub = self.hub
        controllers = getattr(hub, "controllers", None) if hub is not None else None
        hub_lock = getattr(hub, "lock", None) if hub is not None else None
        if isinstance(controllers, dict):
            lock_ctx = hub_lock if hub_lock is not None else contextlib.nullcontext()
            with lock_ctx:
                cur = controllers.get(sid)
                if cur is controller and not getattr(controller, "busy", False):
                    controllers.pop(sid, None)
                    should_close = True
                elif cur is None and not getattr(controller, "busy", False):
                    should_close = True
        if should_close:
            close_fn = getattr(controller, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
            else:
                controller.closed = True

    def _maybe_auto_commit_home(
        self,
        *,
        worker_id: str = "",
        session_id: str = "",
        title: str = "",
        reason: str = "worker:completed",
        subject_prefix: str = "",
        extra_meta: dict[str, str] | None = None,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Auto-commit managed assistant-home edits after a worker completes cleanly."""
        if self._shutting_down:
            return {"committed": False, "reason": "shutting_down"}
        if not self.auto_commit:
            return {"committed": False, "reason": "disabled"}
        home = assistant_home.AssistantHome(self.db_path.parent)
        # Never auto-bootstrap an uninitialized directory (e.g. standalone test DB dirs).
        if not (home.git_dir.is_dir() and home.self_path.is_file()):
            return {"committed": False, "reason": "uninitialized"}
        prefix = subject_prefix or (f"worker {worker_id}" if worker_id else "worker")
        meta: dict[str, str] = {}
        if worker_id:
            meta["Worker"] = worker_id
        if title:
            meta["Title"] = title
        if extra_meta:
            meta.update(extra_meta)
        try:
            return home.commit_turn(
                session_id=session_id,
                reason=reason,
                timestamp=timestamp,
                subject_prefix=prefix,
                extra_meta=meta or None,
            )
        except Exception:  # noqa: BLE001  (git bookkeeping must never break worker finalization)
            return {"committed": False, "reason": "error"}

    def _finalize_worker(self, wid: str, generation: int, status: str, summary: str, error: str) -> bool:
        now = time.time()
        commit_info: tuple[str, str] | None = None
        fin_ev: threading.Event | None = None
        if status == "completed" and not self._shutting_down:
            with self._lock:
                if wid not in self._finalizing_events:
                    with contextlib.closing(self._connect()) as conn:
                        row = conn.execute(
                            "SELECT status, session_id, title FROM workers WHERE id = ? AND run_generation = ?",
                            (wid, generation),
                        ).fetchone()
                    if row is not None and row["status"] in ACTIVE_STATUSES:
                        fin_ev = threading.Event()
                        self._finalizing_events[wid] = fin_ev
                        commit_info = (str(row["session_id"] or ""), str(row["title"] or ""))
        else:
            # If a completion checkpoint for this worker is already in flight, wait for it to settle.
            while True:
                with self._lock:
                    other_ev = self._finalizing_events.get(wid)
                if other_ev is None or not other_ev.wait(timeout=35.0):
                    break

        hook: Callable[[dict[str, Any]], None] | None = None
        worker_snapshot: dict[str, Any] | None = None
        handback_mode = DEFAULT_HANDBACK_MODE
        updated = False
        try:
            if commit_info is not None:
                c_sid, c_title = commit_info
                self._maybe_auto_commit_home(
                    worker_id=wid,
                    session_id=c_sid,
                    title=c_title,
                    reason="worker:completed",
                    timestamp=now,
                )
            with self._lock, contextlib.closing(self._connect()) as conn:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE workers
                        SET status = ?, result_summary = ?, error = ?, finished_at = ?
                        WHERE id = ? AND run_generation = ? AND status IN ('queued', 'running')
                        """,
                        (status, _clip_summary(summary), _clip_summary(error, 600), now, wid, generation),
                    )
                    updated = cur.rowcount > 0
                if updated:
                    row = conn.execute("SELECT * FROM workers WHERE id = ?", (wid,)).fetchone()
                    if row is not None:
                        worker_snapshot = _row_to_dict(row)
                        if row["handback"]:
                            handback_mode = str(row["handback"])
                    self._cancel_requested.discard(wid)
                    hook = self._finalize_hooks.pop(wid, None)
        finally:
            if fin_ev is not None:
                with self._lock:
                    if self._finalizing_events.get(wid) is fin_ev:
                        self._finalizing_events.pop(wid, None)
                fin_ev.set()

        if updated and hook is not None:
            try:
                hook_payload = _enrich_worker(worker_snapshot) if worker_snapshot is not None else self.get_worker(wid)
                hook(hook_payload)
            except Exception:  # noqa: BLE001
                pass
        if updated and should_handback(handback_mode, status):
            self._schedule_handback()
        return updated

    def register_finalize_hook(
        self,
        worker_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> bool:
        """Attach a finalize callback to an active worker, or run immediately if already terminal."""
        wid = str(worker_id or "").strip()
        if not wid or not self.db_path.is_file():
            return False
        terminal_rec: dict[str, Any] | None = None
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM workers WHERE id = ?", (wid,)).fetchone()
            if row is None:
                return False
            status = str(row["status"] or "")
            if status not in ACTIVE_STATUSES:
                terminal_rec = _row_to_dict(row)
            else:
                prev = self._finalize_hooks.get(wid)
                if prev is None:
                    self._finalize_hooks[wid] = callback
                else:
                    def _chained(
                        rec: dict[str, Any],
                        _first: Callable[[dict[str, Any]], None] = prev,
                        _second: Callable[[dict[str, Any]], None] = callback,
                    ) -> None:
                        try:
                            _first(rec)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            _second(rec)
                        except Exception:  # noqa: BLE001
                            pass

                    self._finalize_hooks[wid] = _chained
                return True
        if terminal_rec is not None:
            try:
                callback(terminal_rec)
            except Exception:  # noqa: BLE001
                pass
            return True
        return False

    def send(self, worker_id: str, message: str) -> dict[str, Any]:
        """Steer a running worker, append to a queued worker, or resume a finished worker on its session."""
        clean_msg = str(message or "").strip()
        if not clean_msg:
            raise WorkerError("Message must not be empty.")
        if not self.db_path.is_file():
            raise WorkerNotFoundError(f"No worker matches {worker_id!r}.")
        lookup_id = worker_id
        while True:
            fin_ev: threading.Event | None = None
            with self._lock, contextlib.closing(self._connect()) as conn:
                row = self._fetch_row_locked(conn, lookup_id)
                rec = _row_to_dict(row)
                wid = rec["id"]
                fin_ev = self._finalizing_events.get(wid)
            if fin_ev is not None:
                if not fin_ev.wait(timeout=35.0):
                    break
                lookup_id = wid
                continue
            break
        status = rec["status"]
        if status == "running" and rec["session_id"]:
            try:
                controller = self.hub.controller(rec["session_id"])
            except Exception:  # noqa: BLE001
                controller = None
            if controller is not None and controller.busy:
                from freehand.control import ControlError

                try:
                    outcome = controller.send(clean_msg, mode="steer", source=f"worker:{wid}")
                    return {"worker": self.get_worker(wid), "delivery": "steered", "result": outcome}
                except ControlError as exc:
                    raise WorkerError(str(exc)) from None

        while True:
            fin_ev = None
            queued_updated = False
            with self._lock, contextlib.closing(self._connect()) as conn:
                fin_ev = self._finalizing_events.get(wid)
                if fin_ev is None:
                    row = self._fetch_row_locked(conn, wid)
                    rec = _row_to_dict(row)
                    if rec["status"] == "queued":
                        with conn:
                            base = rec["pending_input"] or rec["prompt"]
                            updated_text = f"{base}\n\n[Follow-up]\n{clean_msg}"
                            cur = conn.execute(
                                "UPDATE workers SET pending_input = ? WHERE id = ? AND status = 'queued'",
                                (updated_text, wid),
                            )
                        if cur.rowcount:
                            queued_updated = True
                    if not queued_updated:
                        with conn:
                            self._cancel_requested.discard(wid)
                            conn.execute(
                                """
                                UPDATE workers
                                SET status = 'queued',
                                    pending_input = ?,
                                    error = '',
                                    finished_at = NULL,
                                    reported_at = NULL,
                                    report_attempts = 0,
                                    run_generation = run_generation + 1
                                WHERE id = ?
                                """,
                                (clean_msg, wid),
                            )
            if fin_ev is not None:
                if not fin_ev.wait(timeout=35.0):
                    raise WorkerError(f"Timed out waiting for worker {wid} to finish finalizing.")
                continue
            if queued_updated:
                return {"worker": self.get_worker(wid), "delivery": "queued", "result": "queued"}
            break
        self._drain_queue()
        return {"worker": self.get_worker(wid), "delivery": "resumed", "result": "queued"}

    def cancel(self, worker_id: str) -> dict[str, Any]:
        """Cancel a queued or running worker without affecting the canonical foreground session."""
        if not self.db_path.is_file():
            raise WorkerNotFoundError(f"No worker matches {worker_id!r}.")
        lookup_id = worker_id
        while True:
            fin_ev: threading.Event | None = None
            hook: Callable[[dict[str, Any]], None] | None = None
            canceled_queued = False
            schedule = False
            with self._lock, contextlib.closing(self._connect()) as conn:
                row = self._fetch_row_locked(conn, lookup_id)
                rec = _row_to_dict(row)
                wid = rec["id"]
                fin_ev = self._finalizing_events.get(wid)
                if fin_ev is None:
                    if rec["status"] == "queued":
                        with conn:
                            cur = conn.execute(
                                """
                                UPDATE workers
                                SET status = 'canceled', error = 'Canceled before start.', finished_at = ?
                                WHERE id = ? AND status = 'queued'
                                """,
                                (time.time(), wid),
                            )
                        if cur.rowcount > 0:
                            hook = self._finalize_hooks.pop(wid, None)
                            schedule = should_handback(rec.get("handback"), "canceled")
                            canceled_queued = True
                    elif rec["status"] == "running":
                        self._cancel_requested.add(wid)
            if fin_ev is not None:
                if not fin_ev.wait(timeout=35.0):
                    break
                lookup_id = wid
                continue
            break
        if canceled_queued:
            worker_rec = self.get_worker(wid)
            if hook is not None:
                try:
                    hook(worker_rec)
                except Exception:  # noqa: BLE001
                    pass
            if schedule:
                self._schedule_handback()
            return {"worker": worker_rec, "canceled": True, "already_terminal": False}

        if rec["status"] != "running":
            return {"worker": rec, "canceled": False, "already_terminal": True}

        sid = rec.get("session_id") or ""
        controller = self.hub.controllers.get(sid) if sid else None
        if controller is None and sid:
            try:
                controller = self.hub.controller(sid)
            except Exception:  # noqa: BLE001
                controller = None
        if controller is not None and controller.busy:
            controller.interrupt()
        else:
            did_cancel = self._finalize_worker(wid, int(rec["run_generation"]), "canceled", "", "Canceled by request.")
            self._drain_queue()
            if not did_cancel:
                cur = self.get_worker(wid)
                return {"worker": cur, "canceled": False, "already_terminal": cur["status"] not in ACTIVE_STATUSES}
        return {"worker": self.get_worker(wid), "canceled": True, "already_terminal": False}

    def _schedule_handback(self, delay: float | None = None) -> None:
        wait_s = self.handback_coalesce_s if delay is None else max(0.0, float(delay))
        with self._lock:
            if self._shutting_down:
                return
            if self._handback_timer is not None and self._handback_timer.is_alive():
                return
            timer = threading.Timer(wait_s, self._dispatch_handbacks)
            timer.name = "freehand-worker-handback-timer"
            timer.daemon = True
            self._handback_timer = timer
            timer.start()

    def _dispatch_handbacks(self) -> None:
        batches: dict[tuple[str, str], list[dict[str, Any]]] = {}
        with self._lock:
            self._handback_timer = None
            if self._shutting_down or not self.db_path.is_file():
                return
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(
                    f"""
                    SELECT * FROM workers
                    WHERE {_PENDING_HANDBACK_WHERE}
                    ORDER BY finished_at ASC, created_at ASC
                    """,
                    (self.max_report_attempts,),
                ).fetchall()
            for row in rows:
                rec = _row_to_dict(row)
                if rec["id"] in self._in_flight_handback_ids:
                    continue
                self._in_flight_handback_ids.add(rec["id"])
                key = (rec["origin_platform"], rec["origin_chat_id"])
                batches.setdefault(key, []).append(rec)
        for origin_key, batch in batches.items():
            threading.Thread(
                target=self._deliver_handback_batch,
                args=(origin_key, batch),
                name="freehand-worker-handback",
                daemon=True,
            ).start()

    def _format_handback_prompt(self, origin_key: tuple[str, str], rows: list[dict[str, Any]]) -> str:
        cli_cmd = assistant_home.worker_cli_command()
        platform, chat_id = origin_key
        header = (
            f"[worker-handback] {len(rows)} background worker(s) finished. "
            "Synthesize a concise, factual completion update for the owner."
        )
        if platform and chat_id:
            header += f" (Origin channel: {platform}:{chat_id}; your reply will be delivered there automatically.)"
        blocks = [header]
        for rec in rows:
            lines = [
                f"- Worker `{rec['id']}` · **{rec['title']}** · status=`{rec['status']}`",
                f"  cwd: `{rec['cwd']}`",
            ]
            if rec.get("session_id"):
                lines.append(f"  session_id: `{rec['session_id']}`")
            if rec.get("result_summary"):
                lines.append(f"  summary: {rec['result_summary']}")
            if rec.get("error"):
                lines.append(f"  error: {rec['error']}")
            lines.append(f"  inspect: `{cli_cmd} result {rec['id']} --full`")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _fallback_handback_text(self, rows: list[dict[str, Any]]) -> str:
        lines = []
        for rec in rows:
            detail = rec.get("result_summary") or rec.get("error") or rec["status"]
            lines.append(f"Worker `{rec['id']}` ({rec['title']}) {rec['status']}: {detail}")
        return "\n".join(lines)

    def _mark_handback_reported(self, rows: list[dict[str, Any]]) -> None:
        now = time.time()
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                for rec in rows:
                    conn.execute(
                        """
                        UPDATE workers
                        SET reported_at = ?, report_attempts = report_attempts + 1
                        WHERE id = ? AND reported_at IS NULL AND run_generation = ?
                        """,
                        (now, rec["id"], int(rec["run_generation"])),
                    )

    def _bump_report_attempts(self, rows: list[dict[str, Any]]) -> bool:
        retry_needed = False
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                for rec in rows:
                    conn.execute(
                        """
                        UPDATE workers
                        SET report_attempts = report_attempts + 1
                        WHERE id = ? AND reported_at IS NULL AND run_generation = ?
                        """,
                        (rec["id"], int(rec["run_generation"])),
                    )
                    chk = conn.execute(
                        "SELECT report_attempts, reported_at FROM workers WHERE id = ?",
                        (rec["id"],),
                    ).fetchone()
                    if chk and chk["reported_at"] is None and int(chk["report_attempts"]) < self.max_report_attempts:
                        retry_needed = True
        return retry_needed

    def _deliver_handback_batch(self, origin_key: tuple[str, str], rows: list[dict[str, Any]]) -> None:
        from freehand.control import ControlError

        batch_ids = [r["id"] for r in rows]
        platform, chat_id = origin_key
        reply_to = next((r["origin_reply_to"] for r in reversed(rows) if r.get("origin_reply_to")), None)
        retry_needed = False
        canonical: Controller | None = None
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        source = f"worker-handback:{uuid.uuid4().hex[:10]}"
        prompt = self._format_handback_prompt(origin_key, rows)
        listener_attached = False
        try:
            canonical = self.hub.ensure_assistant_session()
            with canonical.lock:
                canonical.listeners.append(inbox.put)
                listener_attached = True
            canonical.send(prompt, mode="queue", source=source)

            active = False
            step_text = ""
            last_text = ""
            turn_status = ""
            turn_summary = ""
            evicted = False

            while not self._shutting_down:
                try:
                    ev = inbox.get(timeout=0.5)
                except queue.Empty:
                    if not active and not canonical.busy and inbox.empty():
                        evicted = True
                        break
                    continue
                kind = ev.get("type")
                if kind == "user" and ev.get("source") == source:
                    active = True
                    step_text = ""
                    last_text = ""
                elif active and kind == "model_call":
                    if step_text.strip():
                        last_text = step_text
                    step_text = ""
                elif active and kind == "text":
                    step_text += str(ev.get("delta") or "")
                elif kind == "turn_end" and (ev.get("source") == source or active):
                    turn_status = str(ev.get("status") or "")
                    turn_summary = str(ev.get("summary") or "")
                    if step_text.strip():
                        last_text = step_text
                        step_text = ""
                    break
                elif kind == "idle" and not active:
                    # A foreground /stop cleared deferred queue before this handback turn ran.
                    evicted = True
                    break
                elif kind == "idle" and active:
                    break

            if self._shutting_down:
                return
            if evicted or turn_status not in ("replied", "done"):
                retry_needed = self._bump_report_attempts(rows)
                return

            self._mark_handback_reported(rows)
            reply_text = (step_text.strip() or last_text.strip() or turn_summary.strip()
                          or self._fallback_handback_text(rows))
            gateway = getattr(self.hub, "gateway", None)
            if platform and chat_id and gateway is not None:
                gateway.deliver_proactive(
                    platform,
                    chat_id,
                    reply_text,
                    reply_to=reply_to,
                    controller=canonical,
                )
        except (ControlError, Exception):  # noqa: BLE001
            if not self._shutting_down:
                retry_needed = self._bump_report_attempts(rows)
        finally:
            if listener_attached and canonical is not None:
                with canonical.lock:
                    if inbox.put in canonical.listeners:
                        canonical.listeners.remove(inbox.put)
            with self._lock:
                for wid in batch_ids:
                    self._in_flight_handback_ids.discard(wid)
            if retry_needed and not self._shutting_down:
                self._schedule_handback(delay=self.handback_retry_s)

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            timer = self._handback_timer
            self._handback_timer = None
        if timer is not None:
            timer.cancel()
