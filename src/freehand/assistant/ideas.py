"""Lightweight idea pool backed by stdlib SQLite (WAL mode) at `$FREEHAND_ASSISTANT_HOME/ideas.sqlite`."""
from __future__ import annotations

import contextlib
import datetime as _dt
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from freehand.assistant import home as assistant_home

VALID_STATUSES = ("open", "exploring", "done", "dismissed")
ACTIVE_STATUSES = ("open", "exploring")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ideas (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'open',
    source TEXT NOT NULL DEFAULT 'manual',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ideas_status_priority ON ideas(status, priority ASC, updated_at DESC);
"""


class IdeaError(ValueError):
    """Raised when an idea operation is invalid."""


class IdeaNotFoundError(IdeaError):
    """Raised when no idea matches the requested ID or prefix."""


def _resolve_db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    return assistant_home._resolve_home_path() / "ideas.sqlite"


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def normalize_tags(tags: str | Iterable[str] | None) -> str:
    """Normalize comma-separated string or iterable of tags into sorted-order-preserving CSV."""
    if tags is None:
        return ""
    raw_items: list[str] = []
    if isinstance(tags, str):
        raw_items = tags.split(",")
    else:
        for item in tags:
            raw_items.extend(str(item).split(","))
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_items:
        tag = item.strip().lower()
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return ",".join(cleaned)


def _validate_priority(priority: Any) -> int:
    if isinstance(priority, bool):
        raise IdeaError("priority must be an integer between 1 and 5.")
    try:
        val = int(priority)
    except (TypeError, ValueError):
        raise IdeaError("priority must be an integer between 1 and 5.") from None
    if not (1 <= val <= 5):
        raise IdeaError("priority must be between 1 (highest) and 5 (lowest).")
    return val


def _validate_status(status: str, *, allow_filter: bool = False) -> str:
    key = str(status or "").strip().lower()
    if allow_filter and key in ("", "all", "active"):
        return key or "all"
    if key in VALID_STATUSES:
        return key
    choices = "all, active, " + ", ".join(VALID_STATUSES) if allow_filter else ", ".join(VALID_STATUSES)
    raise IdeaError(f"Unsupported idea status {status!r}; expected one of: {choices}.")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    tags_text = str(row["tags"] or "")
    tags = [t for t in tags_text.split(",") if t]
    return {
        "id": row["id"],
        "title": row["title"],
        "body": row["body"],
        "tags": tags,
        "tags_text": tags_text,
        "priority": int(row["priority"]),
        "status": row["status"],
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_iso": _format_ts(row["created_at"]),
        "updated_iso": _format_ts(row["updated_at"]),
    }


def _filter_sql(status: str, tag: str) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    norm_status = _validate_status(status, allow_filter=True)
    if norm_status == "active":
        clauses.append("status IN ('open', 'exploring')")
    elif norm_status != "all":
        clauses.append("status = ?")
        params.append(norm_status)
    norm_tag = str(tag or "").strip().lower()
    if norm_tag:
        clauses.append("(',' || tags || ',') LIKE ?")
        params.append(f"%,{norm_tag},%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def readonly_list(
    db_path: Path | None = None,
    *,
    status: str = "all",
    tag: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Strictly read-only idea query (never creates ideas.sqlite)."""
    where, params = _filter_sql(status, tag)
    target = _resolve_db_path(db_path)
    if not target.is_file():
        return []
    bounded = max(1, min(int(limit), 200))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            rows = conn.execute(
                f"SELECT * FROM ideas {where} ORDER BY priority ASC, updated_at DESC, rowid DESC LIMIT ?",
                (*params, bounded),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [_row_to_dict(r) for r in rows]


def readonly_summary(db_path: Path | None = None, *, limit: int = 5) -> dict[str, Any]:
    """Strictly read-only idea pool summary (never creates ideas.sqlite)."""
    target = _resolve_db_path(db_path)
    empty: dict[str, Any] = {
        "exists": False,
        "db_path": str(target),
        "total": 0,
        "open": 0,
        "exploring": 0,
        "done": 0,
        "dismissed": 0,
        "recent": [],
    }
    if not target.is_file():
        return empty
    bounded = max(1, min(int(limit), 50))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            counts_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM ideas GROUP BY status").fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in counts_rows}
            recent_rows = conn.execute(
                """
                SELECT * FROM ideas
                WHERE status IN ('open', 'exploring')
                ORDER BY priority ASC, updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return empty
    total = sum(counts.values())
    return {
        "exists": True,
        "db_path": str(target),
        "total": total,
        "open": counts.get("open", 0),
        "exploring": counts.get("exploring", 0),
        "done": counts.get("done", 0),
        "dismissed": counts.get("dismissed", 0),
        "recent": [_row_to_dict(r) for r in recent_rows],
    }


class IdeaStore:
    """Thread-safe SQLite WAL store for durable sparks, hypotheses, and follow-up ideas."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._explicit_db_path = Path(db_path).expanduser() if db_path is not None else None
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return _resolve_db_path(self._explicit_db_path)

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
            self._initialized_path = path
        return conn

    def _fetch_row_locked(self, conn: sqlite3.Connection, idea_id: str) -> sqlite3.Row:
        needle = str(idea_id or "").strip()
        if not needle:
            raise IdeaNotFoundError("Idea ID is required.")
        row = conn.execute("SELECT * FROM ideas WHERE id = ?", (needle,)).fetchone()
        if row is not None:
            return row
        matches = conn.execute("SELECT * FROM ideas WHERE id LIKE ? LIMIT 2", (f"{needle}%",)).fetchall()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise IdeaError(f"Idea ID prefix {needle!r} is ambiguous.")
        raise IdeaNotFoundError(f"No idea matches {needle!r}.")

    def add(
        self,
        title: str,
        *,
        body: str = "",
        tags: str | Iterable[str] = (),
        priority: int = 3,
        status: str = "open",
        source: str = "manual",
    ) -> dict[str, Any]:
        clean_title = " ".join(str(title or "").split())
        if not clean_title:
            raise IdeaError("Idea title must not be empty.")
        clean_status = _validate_status(status)
        clean_priority = _validate_priority(priority)
        clean_tags = normalize_tags(tags)
        clean_source = str(source or "manual").strip() or "manual"
        idea_id = f"idea-{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO ideas (id, title, body, tags, priority, status, source, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idea_id,
                        clean_title[:200],
                        str(body or "").strip(),
                        clean_tags,
                        clean_priority,
                        clean_status,
                        clean_source[:80],
                        now,
                        now,
                    ),
                )
            row = self._fetch_row_locked(conn, idea_id)
        return _row_to_dict(row)

    def list(self, *, status: str = "all", tag: str = "", limit: int = 50) -> list[dict[str, Any]]:
        return readonly_list(self.db_path, status=status, tag=tag, limit=limit)

    def show(self, idea_id: str) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise IdeaNotFoundError(f"No idea matches {idea_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            return _row_to_dict(self._fetch_row_locked(conn, idea_id))

    def update(
        self,
        idea_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        tags: str | Iterable[str] | None = None,
        priority: int | None = None,
        status: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise IdeaNotFoundError(f"No idea matches {idea_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, idea_id)
            new_title = row["title"] if title is None else " ".join(str(title).split())[:200]
            if not new_title:
                raise IdeaError("Idea title must not be empty.")
            new_body = row["body"] if body is None else str(body).strip()
            new_tags = row["tags"] if tags is None else normalize_tags(tags)
            new_priority = int(row["priority"]) if priority is None else _validate_priority(priority)
            new_status = row["status"] if status is None else _validate_status(status)
            new_source = row["source"] if source is None else (str(source).strip()[:80] or "manual")
            now = time.time()
            with conn:
                conn.execute(
                    """
                    UPDATE ideas
                    SET title = ?, body = ?, tags = ?, priority = ?, status = ?, source = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_title, new_body, new_tags, new_priority, new_status, new_source, now, row["id"]),
                )
            updated = self._fetch_row_locked(conn, row["id"])
        return _row_to_dict(updated)

    def done(self, idea_id: str) -> dict[str, Any]:
        return self.update(idea_id, status="done")

    def dismiss(self, idea_id: str) -> dict[str, Any]:
        return self.update(idea_id, status="dismissed")

    def readonly_summary(self, *, limit: int = 5) -> dict[str, Any]:
        return readonly_summary(self.db_path, limit=limit)
