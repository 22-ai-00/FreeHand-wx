"""Lossless episodic memory backed by stdlib SQLite FTS5 with CJK + English tokenization."""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from freehand import export

_CJK_RANGES = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af"
_TOKEN_RUN_RE = re.compile(rf"([{_CJK_RANGES}]+|[^\W_{_CJK_RANGES}]+)", re.UNICODE)
_CJK_ONLY_RE = re.compile(rf"^[{_CJK_RANGES}]+$", re.UNICODE)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def tokenize_for_fts(text: str) -> str:
    """Emit lowercased ASCII/Latin/numeric tokens plus CJK unigrams and overlapping bigrams."""
    norm = _normalize(text)
    if not norm:
        return ""
    tokens: list[str] = []
    for match in _TOKEN_RUN_RE.finditer(norm):
        run = match.group(0)
        if _CJK_ONLY_RE.match(run):
            length = len(run)
            for i in range(length):
                tokens.append(run[i])
            for i in range(length - 1):
                tokens.append(run[i:i + 2])
        else:
            tokens.append(run)
    return " ".join(tokens)


def query_tokens_for_fts(query: str) -> list[str]:
    """Tokenize a search query into deduplicated FTS5 search terms preserving order."""
    norm = _normalize(query)
    if not norm:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for match in _TOKEN_RUN_RE.finditer(norm):
        run = match.group(0)
        if _CJK_ONLY_RE.match(run):
            pieces = [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        else:
            pieces = [run]
        for piece in pieces:
            if piece and piece not in seen:
                seen.add(piece)
                out.append(piece)
    return out


def build_fts_match(query: str) -> str:
    """Quote every pre-tokenized term so punctuation or FTS5 keywords never cause syntax errors."""
    tokens = query_tokens_for_fts(query)
    if not tokens:
        return ""
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _clip_window(text: str, pos: int, span: int, max_chars: int) -> str:
    clean = " ".join((text or "").split())
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    if pos < 0:
        return clean[:max_chars - 1].rstrip() + "…"
    half = max(0, (max_chars - span) // 2)
    start = max(0, pos - half)
    end = min(len(clean), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return prefix + clean[start:end].strip() + suffix


def make_snippet(
    user_text: str,
    assistant_text: str,
    tool_summary: str,
    query: str,
    max_chars: int = 240,
) -> str:
    """Extract a readable snippet around the first match in original untokenized episode text."""
    fields = (
        ("user", " ".join((user_text or "").split())),
        ("assistant", " ".join((assistant_text or "").split())),
        ("tool", " ".join((tool_summary or "").split())),
    )
    needles: list[str] = []
    raw_q = " ".join((query or "").split())
    if raw_q:
        needles.append(raw_q.lower())
    for run in _TOKEN_RUN_RE.findall(_normalize(query)):
        if run and run not in needles:
            needles.append(run)
    for tok in query_tokens_for_fts(query):
        if tok not in needles:
            needles.append(tok)

    for needle in needles:
        for _label, content in fields:
            if not content:
                continue
            low = _normalize(content)
            idx = low.find(needle)
            if idx >= 0:
                return _clip_window(content, idx, len(needle), max_chars)

    for _label, content in fields:
        if content:
            return _clip_window(content, 0, 0, max_chars)
    return ""


def estimate_tokens(value: Any) -> int:
    """Pure-Python token estimator matching runtime compaction.estimate."""
    def chars(v: Any) -> int:
        if isinstance(v, str):
            return len(v)
        if isinstance(v, list):
            return sum(chars(x) for x in v)
        if isinstance(v, dict):
            if v.get("type") in ("image", "input_image", "image_url"):
                return 4800
            return sum(
                chars(x) for k, x in v.items()
                if k not in ("id", "signature", "encrypted_content", "thought_signature")
            )
        return 0

    return (chars(value) + 3) // 4


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
            val = block.get("text")
            if isinstance(val, str):
                parts.append(val)
    return "".join(parts)


def _format_tool_call(name: str, raw_args: Any) -> str:
    label = name or "tool"
    args: Any = raw_args
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except ValueError:
            args = raw_args
    if isinstance(args, dict):
        cmd = args.get("command")
        if isinstance(cmd, str) and cmd.strip():
            first = " ".join(cmd.strip().splitlines())
            return f"call {label}: {first[:300]}"
        compact = json.dumps(args, ensure_ascii=False)
        return f"call {label}: {compact[:300]}"
    if isinstance(args, str) and args.strip():
        return f"call {label}: {args.strip()[:300]}"
    return f"call {label}"


def _format_tool_result(output: Any) -> str:
    text = output if isinstance(output, str) else _content_text(output)
    clean = " ".join(text.strip().split())
    if not clean:
        return "result: (empty)"
    if len(clean) > 400:
        clean = clean[:399].rstrip() + "…"
    return f"result: {clean}"


def extract_turn_fields(items: list[dict[str, Any]], *, fallback_assistant: str = "") -> dict[str, Any]:
    """Extract readable user, assistant, and tool summary fields across all 3 provider transcript formats."""
    user_parts: list[str] = []
    assistant_parts: list[str] = []
    tool_parts: list[str] = []

    for item in items:
        if not isinstance(item, dict):
            continue
        typ = item.get("type")
        role = item.get("role")
        if typ == "reasoning":
            continue
        if typ == "function_call":
            tool_parts.append(_format_tool_call(str(item.get("name") or ""), item.get("arguments") or ""))
            continue
        if typ == "function_call_output":
            tool_parts.append(_format_tool_result(item.get("output") or ""))
            continue
        if role == "tool":
            tool_parts.append(_format_tool_result(item.get("content") or ""))
            continue
        if role == "user":
            content = item.get("content")
            if isinstance(content, list):
                text_blocks: list[str] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_result":
                        tool_parts.append(_format_tool_result(block.get("content") or ""))
                    elif btype in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
                        text_blocks.append(block["text"])
                raw_text = "".join(text_blocks)
            else:
                raw_text = content if isinstance(content, str) else ""
            cleaned = export.user_text(raw_text)
            if cleaned.startswith("<recalled-memory>") and "</recalled-memory>" in cleaned:
                cleaned = cleaned.split("</recalled-memory>", 1)[1].strip()
            if cleaned and not cleaned.startswith("[harness]"):
                user_parts.append(cleaned)
            continue
        if role == "assistant":
            content = item.get("content")
            if isinstance(content, list):
                text_blocks = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        tool_parts.append(_format_tool_call(str(block.get("name") or ""), block.get("input") or {}))
                    elif btype in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
                        text_blocks.append(block["text"])
                msg_text = "".join(text_blocks).strip()
            else:
                msg_text = content.strip() if isinstance(content, str) else ""
            if msg_text:
                assistant_parts.append(msg_text)
            for tc in item.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    tool_parts.append(_format_tool_call(str(fn.get("name") or ""), fn.get("arguments") or ""))

    assistant_text = "\n\n".join(assistant_parts).strip()
    if not assistant_text and fallback_assistant.strip():
        assistant_text = fallback_assistant.strip()
    return {
        "user_text": "\n\n".join(user_parts).strip(),
        "assistant_text": assistant_text,
        "tool_summary": "\n".join(tool_parts).strip(),
        "token_estimate": estimate_tokens(items),
    }


def parse_since(since: str | float | int | None) -> float | None:
    """Parse YYYY-MM-DD, ISO-8601 datetime, or unix timestamp into epoch seconds."""
    if since is None or since == "":
        return None
    if isinstance(since, (int, float)):
        return float(since)
    raw = str(since).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        dt = _dt.datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc)
        return dt.timestamp()
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    dt = _dt.datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


def _format_ts(ts: float) -> str:
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    epoch_id INTEGER NOT NULL DEFAULT 1,
    turn_index INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'canonical',
    user_text TEXT NOT NULL DEFAULT '',
    assistant_text TEXT NOT NULL DEFAULT '',
    tool_summary TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '[]',
    token_estimate INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id, epoch_id, turn_index)
);
CREATE INDEX IF NOT EXISTS idx_episodes_timestamp ON episodes(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodes(session_id, epoch_id, turn_index);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    user_tokens,
    assistant_tokens,
    tool_tokens,
    tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS trg_episodes_ad AFTER DELETE ON episodes BEGIN
    DELETE FROM episodes_fts WHERE rowid = old.id;
END;
"""


class EpisodeStore:
    """Thread-safe SQLite FTS5 store for lossless episodic turns."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            from freehand.assistant import home as assistant_home
            self.db_path = assistant_home.episodes_db_path()
        else:
            self.db_path = Path(db_path).expanduser()
        self._lock = threading.RLock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = self.db_path.exists()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if not existed:
            with contextlib.suppress(OSError):
                os.chmod(self.db_path, 0o600)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if not self._initialized:
            conn.executescript(_SCHEMA_SQL)
            self._initialized = True

    def record_episode(
        self,
        *,
        session_id: str,
        epoch_id: int = 1,
        turn_index: int,
        items: list[dict[str, Any]] | None = None,
        user_text: str | None = None,
        assistant_text: str | None = None,
        tool_summary: str | None = None,
        raw_json: str | None = None,
        token_estimate: int | None = None,
        source: str = "canonical",
        timestamp: float | None = None,
        preserve_existing_meta: bool = False,
    ) -> dict[str, Any]:
        """Idempotently upsert a completed turn into episodes and episodes_fts atomically."""
        turn_items = list(items) if items is not None else []
        extracted = extract_turn_fields(turn_items) if items is not None else {
            "user_text": "",
            "assistant_text": "",
            "tool_summary": "",
            "token_estimate": 0,
        }
        final_user = extracted["user_text"] if user_text is None else str(user_text)
        final_assistant = extracted["assistant_text"] if assistant_text is None else str(assistant_text)
        final_tool = extracted["tool_summary"] if tool_summary is None else str(tool_summary)
        final_raw = raw_json if raw_json is not None else json.dumps(turn_items, ensure_ascii=False)
        final_tokens = (
            int(token_estimate)
            if token_estimate is not None
            else int(extracted["token_estimate"] or estimate_tokens(final_user + final_assistant + final_tool))
        )
        ts = time.time() if timestamp is None else float(timestamp)
        user_tok = tokenize_for_fts(final_user)
        asst_tok = tokenize_for_fts(final_assistant)
        tool_tok = tokenize_for_fts(final_tool)

        keep_meta = int(bool(preserve_existing_meta))
        with self._lock, contextlib.closing(self._connect()) as conn:
            self._ensure_schema(conn)
            with conn:
                conn.execute(
                    """
                    INSERT INTO episodes (
                        session_id, epoch_id, turn_index, timestamp, source,
                        user_text, assistant_text, tool_summary, raw_json, token_estimate
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, epoch_id, turn_index) DO UPDATE SET
                        timestamp = CASE WHEN ? THEN episodes.timestamp ELSE excluded.timestamp END,
                        source = CASE WHEN ? THEN episodes.source ELSE excluded.source END,
                        user_text = excluded.user_text,
                        assistant_text = excluded.assistant_text,
                        tool_summary = excluded.tool_summary,
                        raw_json = excluded.raw_json,
                        token_estimate = excluded.token_estimate
                    """,
                    (
                        str(session_id),
                        int(epoch_id),
                        int(turn_index),
                        ts,
                        str(source or "canonical"),
                        final_user,
                        final_assistant,
                        final_tool,
                        final_raw,
                        final_tokens,
                        keep_meta,
                        keep_meta,
                    ),
                )
                row = conn.execute(
                    "SELECT id FROM episodes WHERE session_id = ? AND epoch_id = ? AND turn_index = ?",
                    (str(session_id), int(epoch_id), int(turn_index)),
                ).fetchone()
                ep_id = int(row["id"])
                conn.execute("DELETE FROM episodes_fts WHERE rowid = ?", (ep_id,))
                conn.execute(
                    "INSERT INTO episodes_fts (rowid, user_tokens, assistant_tokens, tool_tokens) VALUES (?, ?, ?, ?)",
                    (ep_id, user_tok, asst_tok, tool_tok),
                )
        return {
            "id": ep_id,
            "session_id": str(session_id),
            "epoch_id": int(epoch_id),
            "turn_index": int(turn_index),
            "timestamp": ts,
            "source": str(source or "canonical"),
            "token_estimate": final_tokens,
        }

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        since: str | float | int | None = None,
        session_id: str | None = None,
        match_any: bool = False,
        query_tokens: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Full-text BM25 search across CJK and English episodes with readable snippets."""
        if query_tokens is not None:
            cleaned_tokens = [str(t).strip() for t in query_tokens if str(t).strip()]
            joiner = " OR " if match_any else " AND "
            match_expr = joiner.join('"' + t.replace('"', '""') + '"' for t in cleaned_tokens)
        else:
            match_expr = build_fts_match(query)
        if not match_expr:
            return []
        since_ts = parse_since(since)
        cap = max(1, min(int(limit), 200))

        clauses = ["episodes_fts MATCH ?"]
        params: list[Any] = [match_expr]
        if since_ts is not None:
            clauses.append("e.timestamp >= ?")
            params.append(since_ts)
        if session_id:
            clauses.append("(e.session_id = ? OR e.session_id LIKE ?)")
            params.extend([str(session_id), f"{session_id}%"])
        where = " AND ".join(clauses)
        params.append(cap)

        sql = (
            "SELECT e.id, e.session_id, e.epoch_id, e.turn_index, e.timestamp, e.source, "
            "e.user_text, e.assistant_text, e.tool_summary, e.token_estimate, "
            "bm25(episodes_fts, 2.0, 1.5, 1.0) AS score "
            "FROM episodes_fts "
            "JOIN episodes e ON e.id = episodes_fts.rowid "
            f"WHERE {where} "
            "ORDER BY score ASC, e.timestamp DESC "
            "LIMIT ?"
        )
        with self._lock, contextlib.closing(self._connect()) as conn:
            self._ensure_schema(conn)
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append({
                "id": int(r["id"]),
                "session_id": r["session_id"],
                "epoch_id": int(r["epoch_id"]),
                "turn_index": int(r["turn_index"]),
                "timestamp": float(r["timestamp"]),
                "iso_time": _format_ts(float(r["timestamp"])),
                "source": r["source"],
                "token_estimate": int(r["token_estimate"]),
                "score": round(float(r["score"]), 4),
                "snippet": make_snippet(r["user_text"], r["assistant_text"], r["tool_summary"], query),
                "user_text": r["user_text"],
                "assistant_text": r["assistant_text"],
                "tool_summary": r["tool_summary"],
            })
        return out

    def recent(self, *, limit: int = 10, session_id: str | None = None) -> list[dict[str, Any]]:
        cap = max(1, min(int(limit), 200))
        clauses = []
        params: list[Any] = []
        if session_id:
            clauses.append("(session_id = ? OR session_id LIKE ?)")
            params.extend([str(session_id), f"{session_id}%"])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(cap)
        sql = (
            "SELECT id, session_id, epoch_id, turn_index, timestamp, source, "
            "user_text, assistant_text, tool_summary, token_estimate "
            f"FROM episodes {where} ORDER BY timestamp DESC, id DESC LIMIT ?"
        )
        with self._lock, contextlib.closing(self._connect()) as conn:
            self._ensure_schema(conn)
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": int(r["id"]),
                "session_id": r["session_id"],
                "epoch_id": int(r["epoch_id"]),
                "turn_index": int(r["turn_index"]),
                "timestamp": float(r["timestamp"]),
                "iso_time": _format_ts(float(r["timestamp"])),
                "source": r["source"],
                "token_estimate": int(r["token_estimate"]),
                "snippet": make_snippet(r["user_text"], r["assistant_text"], r["tool_summary"], ""),
                "user_text": r["user_text"],
                "assistant_text": r["assistant_text"],
                "tool_summary": r["tool_summary"],
            }
            for r in rows
        ]

    def show(self, episode_id: int) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(self._connect()) as conn:
            self._ensure_schema(conn)
            r = conn.execute("SELECT * FROM episodes WHERE id = ?", (int(episode_id),)).fetchone()
        if r is None:
            return None
        try:
            raw_items = json.loads(r["raw_json"] or "[]")
        except ValueError:
            raw_items = []
        return {
            "id": int(r["id"]),
            "session_id": r["session_id"],
            "epoch_id": int(r["epoch_id"]),
            "turn_index": int(r["turn_index"]),
            "timestamp": float(r["timestamp"]),
            "iso_time": _format_ts(float(r["timestamp"])),
            "source": r["source"],
            "user_text": r["user_text"],
            "assistant_text": r["assistant_text"],
            "tool_summary": r["tool_summary"],
            "token_estimate": int(r["token_estimate"]),
            "raw_json": r["raw_json"],
            "raw_items": raw_items,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock, contextlib.closing(self._connect()) as conn:
            self._ensure_schema(conn)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COUNT(DISTINCT session_id) AS sessions, "
                "COALESCE(SUM(token_estimate), 0) AS tokens, "
                "MIN(timestamp) AS oldest, MAX(timestamp) AS newest FROM episodes"
            ).fetchone()
            fts_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM episodes_fts").fetchone()
        size = self.db_path.stat().st_size if self.db_path.is_file() else 0
        return {
            "exists": True,
            "db_path": str(self.db_path),
            "db_bytes": size,
            "episodes": int(row["cnt"]),
            "fts_rows": int(fts_cnt["cnt"]),
            "sessions": int(row["sessions"]),
            "token_estimate": int(row["tokens"]),
            "oldest_ts": float(row["oldest"]) if row["oldest"] is not None else None,
            "newest_ts": float(row["newest"]) if row["newest"] is not None else None,
            "oldest_iso": _format_ts(float(row["oldest"])) if row["oldest"] is not None else "",
            "newest_iso": _format_ts(float(row["newest"])) if row["newest"] is not None else "",
        }


def readonly_stats(db_path: Path | None = None) -> dict[str, Any]:
    """Read-only stats helper that never creates the SQLite file when missing."""
    if db_path is None:
        from freehand.assistant import home as assistant_home
        target = assistant_home._resolve_home_path() / "episodes.sqlite"
    else:
        target = Path(db_path).expanduser()
    empty = {
        "exists": False,
        "db_path": str(target),
        "db_bytes": 0,
        "episodes": 0,
        "fts_rows": 0,
        "sessions": 0,
        "token_estimate": 0,
        "oldest_ts": None,
        "newest_ts": None,
        "oldest_iso": "",
        "newest_iso": "",
    }
    if not target.is_file():
        return empty
    try:
        uri = f"{target.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COUNT(DISTINCT session_id) AS sessions, "
                "COALESCE(SUM(token_estimate), 0) AS tokens, "
                "MIN(timestamp) AS oldest, MAX(timestamp) AS newest FROM episodes"
            ).fetchone()
            fts_rows = 0
            try:
                fts_row = conn.execute("SELECT COUNT(*) AS cnt FROM episodes_fts").fetchone()
                if fts_row is not None:
                    fts_rows = int(fts_row["cnt"])
            except sqlite3.Error:
                fts_rows = 0
        return {
            **empty,
            "exists": True,
            "db_bytes": target.stat().st_size,
            "episodes": int(row["cnt"]),
            "fts_rows": fts_rows,
            "sessions": int(row["sessions"]),
            "token_estimate": int(row["tokens"]),
            "oldest_ts": float(row["oldest"]) if row["oldest"] is not None else None,
            "newest_ts": float(row["newest"]) if row["newest"] is not None else None,
            "oldest_iso": _format_ts(float(row["oldest"])) if row["oldest"] is not None else "",
            "newest_iso": _format_ts(float(row["newest"])) if row["newest"] is not None else "",
        }
    except (sqlite3.Error, OSError):
        return empty
