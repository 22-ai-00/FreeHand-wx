"""Persistent scheduler and event engine backed by stdlib SQLite (WAL mode).

Supports cron, one-shot (--at), heartbeat (--every), authenticated webhooks, and file-watch triggers.
Optional `check_cmd` runs deterministically first so idle ticks skip at zero LLM cost.
"""
from __future__ import annotations

import calendar
import contextlib
import datetime as _dt
import glob
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from freehand import session
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import workers as workers_mod
from freehand.runtime import osutil, providers

VALID_KINDS = ("cron", "once", "heartbeat", "webhook", "file_watch")
VALID_TARGETS = ("worker", "foreground", "notify")
VALID_HANDBACK_MODES = workers_mod.VALID_HANDBACK_MODES
DEFAULT_HANDBACK_MODE = workers_mod.DEFAULT_HANDBACK_MODE
DEFAULT_WATCH_INTERVAL_S = 5.0
DEFAULT_CHECK_TIMEOUT_S = 30.0
MAX_WATCH_FILES = 500
FULL_HASH_LIMIT = 1024 * 1024

_CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
_MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_NAMES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    expr TEXT NOT NULL DEFAULT '',
    interval_s REAL,
    run_at REAL,
    watch_path TEXT NOT NULL DEFAULT '',
    watch_state TEXT NOT NULL DEFAULT '',
    webhook_token TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    check_cmd TEXT NOT NULL DEFAULT '',
    require_output INTEGER NOT NULL DEFAULT 0,
    check_timeout_s REAL NOT NULL DEFAULT 30.0,
    target TEXT NOT NULL DEFAULT 'worker',
    handback TEXT NOT NULL DEFAULT 'always',
    cwd TEXT NOT NULL DEFAULT '',
    model TEXT,
    provider TEXT,
    max_turns INTEGER,
    max_cost_usd REAL,
    notify_platform TEXT NOT NULL DEFAULT '',
    notify_chat_id TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at REAL,
    last_run_at REAL,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0,
    skip_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at);
CREATE TABLE IF NOT EXISTS schedule_runs (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    check_exit_code INTEGER,
    check_output TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    budget_run_id TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    turns INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_schedule_runs_sched ON schedule_runs(schedule_id, started_at DESC);
"""


class ScheduleError(ValueError):
    """Raised when a schedule definition or operation is invalid."""


class ScheduleNotFoundError(ScheduleError):
    """Raised when no schedule matches the requested ID or prefix."""


def _parse_cron_value(raw: str, low: int, high: int, names: dict[str, int] | None, *, wrap_dow: bool) -> int:
    token = raw.strip().upper()
    if names and token in names:
        val = names[token]
    else:
        try:
            val = int(token)
        except ValueError:
            raise ScheduleError(f"Invalid cron value {raw!r}.") from None
    if val < low or val > high:
        raise ScheduleError(f"Cron value {raw!r} out of range [{low}, {high}].")
    if wrap_dow and val == 7:
        return 0
    return val


def _parse_cron_field(
    raw: str,
    low: int,
    high: int,
    *,
    names: dict[str, int] | None = None,
    wrap_dow: bool = False,
) -> tuple[frozenset[int], bool]:
    field = raw.strip()
    if not field:
        raise ScheduleError("Empty cron field.")
    if field == "*":
        end = 6 if wrap_dow else high
        return frozenset(range(low, end + 1)), True
    values: set[int] = set()
    for part in field.split(","):
        piece = part.strip()
        if not piece:
            raise ScheduleError(f"Invalid cron field {raw!r}.")
        step = 1
        if "/" in piece:
            base, _, step_str = piece.partition("/")
            if "/" in step_str:
                raise ScheduleError(f"Invalid cron step in {piece!r}.")
            try:
                step = int(step_str)
            except ValueError:
                raise ScheduleError(f"Invalid cron step {step_str!r}.") from None
            if step <= 0:
                raise ScheduleError(f"Cron step must be positive in {piece!r}.")
        else:
            base = piece

        if base == "*":
            start, end = low, (6 if wrap_dow else high)
            for v in range(start, end + 1, step):
                values.add(v)
        elif "-" in base:
            lo_s, _, hi_s = base.partition("-")
            if "-" in hi_s:
                raise ScheduleError(f"Invalid cron range {base!r}.")
            start_raw = _parse_cron_value(lo_s, low, high, names, wrap_dow=False)
            end_raw = _parse_cron_value(hi_s, low, high, names, wrap_dow=False)
            if start_raw > end_raw:
                raise ScheduleError(f"Reversed cron range {base!r}.")
            for v in range(start_raw, end_raw + 1, step):
                values.add(0 if (wrap_dow and v == 7) else v)
        else:
            val = _parse_cron_value(base, low, high, names, wrap_dow=False)
            if "/" in piece:
                max_end = 6 if wrap_dow else high
                start = 0 if (wrap_dow and val == 7) else val
                for v in range(start, max_end + 1, step):
                    values.add(0 if (wrap_dow and v == 7) else v)
            else:
                values.add(0 if (wrap_dow and val == 7) else val)
    if not values:
        raise ScheduleError(f"Cron field {raw!r} matched no values.")
    return frozenset(values), False


class CronExpression:
    """Pure-stdlib 5-field cron expression supporting Vixie day-matching semantics."""

    def __init__(
        self,
        raw: str,
        minutes: frozenset[int],
        hours: frozenset[int],
        doms: frozenset[int],
        months: frozenset[int],
        dows: frozenset[int],
        *,
        dom_wild: bool,
        dow_wild: bool,
    ) -> None:
        self.raw = raw
        self.minutes = minutes
        self.hours = hours
        self.doms = doms
        self.months = months
        self.dows = dows
        self.dom_wild = dom_wild
        self.dow_wild = dow_wild

    @classmethod
    def parse(cls, expr: str) -> CronExpression:
        cleaned = " ".join(str(expr or "").strip().split())
        if not cleaned:
            raise ScheduleError("Cron expression must not be empty.")
        expanded = _CRON_ALIASES.get(cleaned.lower(), cleaned)
        fields = expanded.split()
        if len(fields) != 5:
            raise ScheduleError(
                f"Expected 5 cron fields (minute hour dom month dow) or @alias, got {cleaned!r}."
            )
        minutes, _ = _parse_cron_field(fields[0], 0, 59)
        hours, _ = _parse_cron_field(fields[1], 0, 23)
        doms, dom_wild = _parse_cron_field(fields[2], 1, 31)
        months, _ = _parse_cron_field(fields[3], 1, 12, names=_MONTH_NAMES)
        dows, dow_wild = _parse_cron_field(fields[4], 0, 7, names=_DOW_NAMES, wrap_dow=True)
        return cls(cleaned, minutes, hours, doms, months, dows, dom_wild=dom_wild, dow_wild=dow_wild)

    def _day_matches(self, dt: _dt.datetime) -> bool:
        dom_match = dt.day in self.doms
        cron_dow = (dt.weekday() + 1) % 7
        dow_match = cron_dow in self.dows
        if self.dom_wild and self.dow_wild:
            return True
        if self.dom_wild:
            return dow_match
        if self.dow_wild:
            return dom_match
        # Standard Vixie cron: when both DOM and DOW are restricted, match either one.
        return dom_match or dow_match

    def matches(self, dt: _dt.datetime) -> bool:
        return (
            dt.month in self.months
            and self._day_matches(dt)
            and dt.hour in self.hours
            and dt.minute in self.minutes
        )

    def next_after(self, ts: float, *, tz: _dt.tzinfo | None = None) -> float:
        after_ts = float(ts)
        start_ts = (math.floor(after_ts) // 60 + 1) * 60
        candidate = _dt.datetime.fromtimestamp(start_ts, tz=tz).replace(second=0, microsecond=0)
        horizon_year = candidate.year + 5
        while candidate.year <= horizon_year:
            if candidate.month not in self.months:
                year, month = candidate.year, candidate.month + 1
                if month > 12:
                    year, month = year + 1, 1
                candidate = candidate.replace(year=year, month=month, day=1, hour=0, minute=0, fold=0)
                continue
            if not self._day_matches(candidate):
                last_day = calendar.monthrange(candidate.year, candidate.month)[1]
                if candidate.day < last_day:
                    candidate = candidate.replace(day=candidate.day + 1, hour=0, minute=0, fold=0)
                else:
                    year, month = candidate.year, candidate.month + 1
                    if month > 12:
                        year, month = year + 1, 1
                    candidate = candidate.replace(year=year, month=month, day=1, hour=0, minute=0, fold=0)
                continue
            if candidate.hour not in self.hours:
                if candidate.hour < 23:
                    candidate = candidate.replace(hour=candidate.hour + 1, minute=0, fold=0)
                else:
                    candidate = (candidate + _dt.timedelta(days=1)).replace(hour=0, minute=0, fold=0)
                continue
            if candidate.minute not in self.minutes:
                later = [m for m in sorted(self.minutes) if m > candidate.minute]
                if later:
                    candidate = candidate.replace(minute=later[0], fold=0)
                else:
                    candidate = (candidate + _dt.timedelta(hours=1)).replace(minute=0, fold=0)
                continue
            # Pick the earliest UTC instant strictly after `ts` across DST fall-back fold=0/1.
            best_ts: float | None = None
            for fold in (0, 1):
                cand_ts = candidate.replace(fold=fold).timestamp()
                if cand_ts > after_ts and (best_ts is None or cand_ts < best_ts):
                    best_ts = cand_ts
            if best_ts is not None:
                return best_ts
            candidate = (candidate + _dt.timedelta(minutes=1)).replace(fold=0)
        raise ScheduleError(f"Cron expression {self.raw!r} did not match within 5 years.")


def parse_run_at(raw: str | float | int) -> float:
    """Parse an ISO-8601 datetime string or unix timestamp into epoch seconds."""
    if isinstance(raw, bool):
        raise ScheduleError(f"Invalid timestamp {raw!r}.")
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            raise ScheduleError(f"Invalid timestamp {raw!r}.")
        return val
    text = str(raw or "").strip()
    if not text:
        raise ScheduleError("Timestamp must not be empty.")
    try:
        val = float(text)
        if math.isfinite(val):
            return val
    except ValueError:
        pass
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = _dt.datetime.fromisoformat(iso)
    except ValueError:
        raise ScheduleError(f"Invalid ISO-8601 timestamp {raw!r}.") from None
    return dt.timestamp()


def _file_signature(path: Path) -> str:
    st = path.stat()
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        if st.st_size <= FULL_HASH_LIMIT:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        else:
            hasher.update(fh.read(65536))
            fh.seek(max(0, st.st_size - 65536))
            hasher.update(fh.read(65536))
            hasher.update(f":{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
    return f"{st.st_size}:{st.st_mtime_ns}:{hasher.hexdigest()[:16]}"


def compute_watch_state(watch_path: str) -> tuple[str, dict[str, str]]:
    """Compute a deterministic digest and per-file signature map for a file, dir, or glob."""
    raw = str(watch_path or "").strip()
    if not raw:
        return hashlib.sha256(b"").hexdigest(), {}
    expanded = os.path.expanduser(raw)
    paths: list[Path] = []
    if any(ch in expanded for ch in ("*", "?", "[")):
        for match in sorted(glob.glob(expanded, recursive=True)):
            p = Path(match)
            if p.is_file():
                paths.append(p)
                if len(paths) >= MAX_WATCH_FILES:
                    break
    else:
        target = Path(expanded)
        if target.is_dir():
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d != ".git")
                for name in sorted(files):
                    p = Path(root) / name
                    if p.is_file():
                        paths.append(p)
                        if len(paths) >= MAX_WATCH_FILES:
                            break
                if len(paths) >= MAX_WATCH_FILES:
                    break
        elif target.is_file():
            paths.append(target)

    sig_map: dict[str, str] = {}
    for p in sorted(set(paths), key=lambda x: str(x)):
        try:
            sig_map[str(p)] = _file_signature(p)
        except OSError:
            continue
    digest = hashlib.sha256(json.dumps(sig_map, sort_keys=True).encode("utf-8")).hexdigest()
    return digest, sig_map


def diff_watch_states(prev_map: dict[str, str], cur_map: dict[str, str]) -> list[str]:
    """Return human-readable added/modified/removed file descriptions between watch snapshots."""
    changes: list[str] = []
    for path in sorted(set(prev_map) | set(cur_map)):
        old = prev_map.get(path)
        new = cur_map.get(path)
        if old is None:
            changes.append(f"added: {path}")
        elif new is None:
            changes.append(f"removed: {path}")
        elif old != new:
            changes.append(f"modified: {path}")
    return changes


def _encode_watch_state(digest: str, sig_map: dict[str, str]) -> str:
    return json.dumps({"digest": digest, "files": sig_map}, sort_keys=True)


def _decode_watch_state(raw: str) -> tuple[str, dict[str, str]]:
    if not raw:
        return "", {}
    try:
        data = json.loads(raw)
    except ValueError:
        return "", {}
    if not isinstance(data, dict):
        return "", {}
    files = data.get("files") if isinstance(data.get("files"), dict) else {}
    return str(data.get("digest") or ""), {str(k): str(v) for k, v in files.items()}


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _clip(text: str, limit: int = 1200) -> str:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _resolve_db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    return assistant_home._resolve_home_path() / "schedules.sqlite"


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _validate_schedule_handback(handback: Any, target: str) -> str:
    try:
        mode = workers_mod.normalize_handback_mode(handback)
    except workers_mod.WorkerError as exc:
        raise ScheduleError(str(exc)) from None
    if mode != DEFAULT_HANDBACK_MODE and target != "worker":
        raise ScheduleError("handback mode is only supported for target='worker' schedules.")
    return mode


def _row_to_schedule(row: sqlite3.Row, *, include_secret: bool = False) -> dict[str, Any]:
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except ValueError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    keys = row.keys()
    raw_hb = row["handback"] if "handback" in keys else None
    handback = str(raw_hb or DEFAULT_HANDBACK_MODE)
    out: dict[str, Any] = {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "expr": row["expr"],
        "interval_s": row["interval_s"],
        "run_at": row["run_at"],
        "run_at_iso": _format_ts(row["run_at"]),
        "watch_path": row["watch_path"],
        "has_webhook_token": bool(row["webhook_token"]),
        "prompt": row["prompt"],
        "check_cmd": row["check_cmd"],
        "require_output": bool(row["require_output"]),
        "check_timeout_s": float(row["check_timeout_s"] or DEFAULT_CHECK_TIMEOUT_S),
        "target": row["target"],
        "handback": handback,
        "cwd": row["cwd"],
        "model": row["model"],
        "provider": row["provider"],
        "max_turns": row["max_turns"],
        "max_cost_usd": row["max_cost_usd"],
        "notify_platform": row["notify_platform"],
        "notify_chat_id": row["notify_chat_id"],
        "metadata": metadata,
        "enabled": bool(row["enabled"]),
        "next_run_at": row["next_run_at"],
        "next_run_iso": _format_ts(row["next_run_at"]),
        "last_run_at": row["last_run_at"],
        "last_run_iso": _format_ts(row["last_run_at"]),
        "last_status": row["last_status"],
        "last_error": row["last_error"],
        "run_count": int(row["run_count"] or 0),
        "skip_count": int(row["skip_count"] or 0),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_iso": _format_ts(row["created_at"]),
        "updated_iso": _format_ts(row["updated_at"]),
    }
    if include_secret and row["webhook_token"]:
        out["webhook_token"] = row["webhook_token"]
    return out


def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "schedule_id": row["schedule_id"],
        "trigger_kind": row["trigger_kind"],
        "status": row["status"],
        "check_exit_code": row["check_exit_code"],
        "check_output": row["check_output"],
        "worker_id": row["worker_id"],
        "session_id": row["session_id"],
        "budget_run_id": row["budget_run_id"],
        "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
        "turns": int(row["turns"] or 0),
        "summary": row["summary"],
        "error": row["error"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "started_iso": _format_ts(row["started_at"]),
        "finished_iso": _format_ts(row["finished_at"]),
    }


def _run_check_cmd(
    sched: dict[str, Any],
    *,
    payload: Any = None,
    watch_changes: list[str] | None = None,
) -> tuple[bool, int, str]:
    cmd = str(sched.get("check_cmd") or "").strip()
    if not cmd:
        return True, 0, ""
    assistant_home.ensure_bin_on_path()
    cwd = sched.get("cwd") or str(assistant_home._resolve_home_path())
    if not Path(cwd).is_dir():
        cwd = str(assistant_home._resolve_home_path())
    env = dict(os.environ)
    env["FREEHAND_SCHEDULE_ID"] = str(sched.get("id") or "")
    env["FREEHAND_SCHEDULE_NAME"] = str(sched.get("name") or "")
    if payload is not None:
        env["FREEHAND_WEBHOOK_PAYLOAD"] = (
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        )[:8000]
    if sched.get("watch_path"):
        env["FREEHAND_WATCH_PATH"] = str(sched["watch_path"])
    if watch_changes:
        env["FREEHAND_WATCH_CHANGES"] = "\n".join(watch_changes)[:4000]

    shell = osutil.find_bash()
    if shell is None:
        return False, -1, osutil.NO_BASH
    osutil.bash_env(env)
    timeout_s = max(1.0, float(sched.get("check_timeout_s") or DEFAULT_CHECK_TIMEOUT_S))
    try:
        proc = subprocess.run(
            osutil.bash_argv(shell, cmd, env, login=True),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, -1, f"check_cmd timed out after {timeout_s:g}s"
    except OSError as exc:
        return False, -1, f"check_cmd failed to execute: {exc}"

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, int(proc.returncode), _clip(out or err, 800)
    if sched.get("require_output") and not out:
        return False, 0, ""
    return True, 0, _clip(out, 2000)


def _compose_prompt(
    sched: dict[str, Any],
    *,
    check_output: str = "",
    payload: Any = None,
    watch_changes: list[str] | None = None,
) -> str:
    parts = [str(sched.get("prompt") or "").strip()]
    if check_output:
        parts.append(f"[Pre-filter output]\n{check_output}")
    if watch_changes:
        parts.append("[Watched file changes]\n" + "\n".join(f"- {c}" for c in watch_changes[:40]))
    if payload is not None:
        raw_payload = payload if isinstance(payload, str) else json.dumps(payload, indent=2, ensure_ascii=False)
        if raw_payload.strip():
            parts.append(f"[Webhook payload]\n{_clip(raw_payload, 4000)}")
    return "\n\n".join(p for p in parts if p).strip()


def readonly_summary(db_path: Path | None = None, *, limit: int = 8) -> dict[str, Any]:
    """Strictly read-only schedule summary (never creates schedules.sqlite or leaks webhook tokens)."""
    target = _resolve_db_path(db_path)
    empty: dict[str, Any] = {
        "exists": False,
        "db_path": str(target),
        "total": 0,
        "enabled": 0,
        "paused": 0,
        "recent": [],
    }
    if not target.is_file():
        return empty
    bounded = max(1, min(int(limit), 50))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_cnt
                FROM schedules
                """
            ).fetchone()
            recent_rows = conn.execute(
                "SELECT * FROM schedules ORDER BY enabled DESC, updated_at DESC, rowid DESC LIMIT ?",
                (bounded,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return empty
    total = int(row["total"] or 0) if row else 0
    enabled = int(row["enabled_cnt"] or 0) if row else 0
    return {
        "exists": True,
        "db_path": str(target),
        "total": total,
        "enabled": enabled,
        "paused": max(0, total - enabled),
        "recent": [_row_to_schedule(r, include_secret=False) for r in recent_rows],
    }


def _parse_focus_expand_interval_s(state: dict[str, Any]) -> float:
    env_raw = os.environ.get("FREEHAND_FOCUS_EXPAND_INTERVAL_S", "").strip()
    if env_raw:
        try:
            val = float(env_raw)
            if math.isfinite(val) and val > 0.0:
                return val
        except ValueError:
            pass
    try:
        val = float(state.get("interval_s") or assistant_home.DEFAULT_FOCUS_EXPAND_INTERVAL_S)
        if math.isfinite(val) and val > 0.0:
            return val
    except (TypeError, ValueError):
        pass
    return assistant_home.DEFAULT_FOCUS_EXPAND_INTERVAL_S


_LEADING_CHANNEL_TAG_RE = re.compile(r"^\[channel:[^\n\]]+\]\s*")
_INTERNAL_EPISODE_SOURCE_PREFIXES = ("worker-handback", "schedule:", "reflection:", "secret-card:")
_INTERNAL_USER_TEXT_PREFIXES = ("[worker-handback]", "[secret-card-saved]", "[harness]")
_LEGACY_CLI_BIN_NAME = r"(?i:(?:ray|freehand(?:-wx)?)(?:\.exe)?)"
_LEGACY_CLI_PY_NAME = r"(?i:python(?:w|\d+(?:\.\d+)*t?)?(?:\.exe)?)"
_LEGACY_CLI_UNQUOTED_DIR = r"[A-Za-z0-9_@%+=:,./\\-]+[/\\]"
_LEGACY_CLI_QUOTED_DIR = r"""'(?:[^'`\r\n]|'"'"')*[/\\]"""
_LEGACY_CLI_PREFIX_PAT = (
    rf"(?:(?:{_LEGACY_CLI_UNQUOTED_DIR})?{_LEGACY_CLI_BIN_NAME}"
    rf"|{_LEGACY_CLI_QUOTED_DIR}{_LEGACY_CLI_BIN_NAME}'"
    rf"|(?:{_LEGACY_CLI_UNQUOTED_DIR})?{_LEGACY_CLI_PY_NAME} -m freehand"
    rf"|{_LEGACY_CLI_QUOTED_DIR}{_LEGACY_CLI_PY_NAME}' -m freehand)"
)


def _legacy_idle_explore_prompt_pattern(ideas_pat: str, notify_first_pat: str, notify_second_pat: str) -> str:
    return (
        r"Silently explore and advance the top open idea shown in `\[Pre-filter output\]`\.[ \t]*\n"
        rf"- Update its status/notes via `{ideas_pat} update <id> --status exploring` or `done <id>`\.[ \t]*\n"
        r"- Record genuinely durable insights in `MEMORY\.md` / `topics/` / `MAP\.md` \(`\[\[links\]\]`\)\.[ \t]*\n"
        rf'- ONLY call `{notify_first_pat} "\.\.\."` if you produce a concrete, high-value result worth '
        r"interrupting the owner; for low-urgency notes, queue a single-surface mention with "
        rf'`{notify_second_pat} "\.\.\." --mention` instead\.'
    )


_LEGACY_IDLE_EXPLORE_PROMPT_RE = re.compile(
    _legacy_idle_explore_prompt_pattern(
        rf"(?P<cli>{_LEGACY_CLI_PREFIX_PAT}) ideas",
        r"(?P=cli) notify",
        r"(?P=cli) notify",
    )
)


def _default_idle_explore_prompt(
    *,
    ideas_cli: str | None = None,
    notify_cli: str | None = None,
) -> str:
    ideas_cmd = ideas_cli or assistant_home.ideas_cli_command()
    notify_cmd = notify_cli or assistant_home.notify_cli_command()
    return (
        "Silently run one idle-learning pass using the JSON in `[Pre-filter output]`.\n"
        "- If `mode == \"idea\"` (or omitted): advance the top open idea; update its status/notes via "
        f"`{ideas_cmd} update <id> --status exploring` or `done <id>`, and distill durable insights into "
        "`MEMORY.md` / `topics/` / `MAP.md` (`[[links]]`).\n"
        "- If `mode == \"focus_expand\"`: run concentric learning around `topic_slug` (`topic_title`, "
        "`related_topics`, `recent_signals`). Inner ring: tighten the owner's workflows, scripts, or skills "
        "for this topic. Outer ring: explore 1 adjacent layer of best practices or sharper mental models, "
        "then distill reusable takeaways into `topics/<slug>.md`, `MAP.md`, `MEMORY.md`, `skills/`, or `bin/`.\n"
        f"- Stay quiet by default (`handback='on_error'`). ONLY call `{notify_cmd} \"...\"` for a genuinely "
        "high-value result worth interrupting the owner; for low-urgency notes, queue a single-surface mention "
        f"with `{notify_cmd} \"...\" --mention` instead."
    )


def _is_legacy_idle_explore_prompt(prompt: str) -> bool:
    clean = str(prompt or "").replace("\r\n", "\n").strip()
    if not clean:
        return False
    if _LEGACY_IDLE_EXPLORE_PROMPT_RE.fullmatch(clean) is not None:
        return True
    cur_ideas = re.escape(assistant_home.ideas_cli_command())
    cur_notify = re.escape(assistant_home.notify_cli_command())
    cur_pattern = _legacy_idle_explore_prompt_pattern(cur_ideas, cur_notify, cur_notify)
    return re.fullmatch(cur_pattern, clean) is not None


def _clean_focus_episode_text(text: str) -> str:
    from freehand.assistant import recall

    cleaned = recall.strip_recalled_memory(str(text or ""))
    while True:
        leading = cleaned.lstrip()
        stripped = _LEADING_CHANNEL_TAG_RE.sub("", leading, count=1)
        if stripped == leading:
            break
        cleaned = stripped
    cleaned = recall.strip_recalled_memory(cleaned)
    return " ".join(cleaned.split())


def _recent_episode_snippets(db_path: Path, now: float, *, days: int = 7, limit: int = 20) -> list[dict[str, str]]:
    if not db_path.is_file():
        return []
    cutoff = now - max(1, int(days)) * 86400.0
    target_limit = max(1, int(limit))
    fetch_limit = min(max(target_limit * 4, 40), 200)
    try:
        with contextlib.closing(_open_readonly(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT source, user_text, assistant_text
                FROM episodes
                WHERE timestamp >= ?
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (cutoff, fetch_limit),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    out: list[dict[str, str]] = []
    for row in rows:
        source = str(row["source"] or "").strip()
        if source.startswith(_INTERNAL_EPISODE_SOURCE_PREFIXES):
            continue
        user_txt = _clean_focus_episode_text(str(row["user_text"] or ""))
        if user_txt.startswith(_INTERNAL_USER_TEXT_PREFIXES):
            continue
        asst_txt = " ".join(str(row["assistant_text"] or "").split())
        if not user_txt and not asst_txt:
            continue
        snippet = _clip(f"{user_txt} -> {asst_txt}" if (user_txt and asst_txt) else (user_txt or asst_txt), 180)
        out.append({"user_text": user_txt, "assistant_text": asst_txt, "snippet": snippet})
        if len(out) >= target_limit:
            break
    return out


def _select_focus_expand_payload(root: Path, now: float, focus_state: dict[str, Any]) -> dict[str, Any] | None:
    from freehand.assistant import recall

    topics_map: dict[str, dict[str, Any]] = {}
    topics_dir = root / "topics"
    if topics_dir.is_dir():
        for path in sorted(topics_dir.glob("*.md")):
            if path.name.startswith("."):
                continue
            parsed = recall._parse_topic_file(path)
            if parsed:
                topics_map[parsed["slug"]] = parsed

    # Merge MAP.md links only onto real topics/*.md files so starter placeholders never trigger empty homes.
    if topics_map:
        map_entries = recall._scan_map_entries(root / "MAP.md")
        for slug, m_entry in map_entries.items():
            if slug not in topics_map:
                continue
            superseded_set = set(topics_map[slug]["supersedes"])
            for lk in m_entry["links"]:
                if lk != slug and lk not in superseded_set and lk not in topics_map[slug]["links"]:
                    topics_map[slug]["links"].append(lk)

    superseded_by = recall._build_superseded_by(topics_map) if topics_map else {}
    active_topics = {slug: info for slug, info in topics_map.items() if slug not in superseded_by}
    recent_eps = _recent_episode_snippets(root / "episodes.sqlite", now, days=7, limit=20)
    if not active_topics and not recent_eps:
        return None

    if not active_topics:
        signals = [ep["snippet"] for ep in recent_eps[:3]]
        return {
            "mode": "focus_expand",
            "topic_slug": "recent-focus",
            "topic_title": "Recent Owner Focus",
            "topic_summary": _clip(signals[0], 300),
            "related_topics": [],
            "recent_signals": signals,
        }

    adj: dict[str, set[str]] = {slug: set() for slug in active_topics}
    for slug, info in active_topics.items():
        for lk in info.get("links") or ():
            if lk in active_topics and lk != slug:
                adj[slug].add(lk)
                adj[lk].add(slug)

    studied_map = focus_state.get("topics") or {}
    ranked: list[tuple[float, int, int, str, list[str]]] = []
    for slug, info in active_topics.items():
        needles: list[str] = []
        for raw in (slug, info.get("title") or "", *(info.get("aliases") or ())):
            norm_val = recall._norm(str(raw or "")).strip()
            if len(norm_val) >= 2 and norm_val not in needles:
                needles.append(norm_val)
        matched_snips: list[str] = []
        for ep in recent_eps:
            hay = recall._norm(f"{ep['user_text']}\n{ep['assistant_text']}")
            if any(recall._alias_in_query(n, hay) if n.isascii() else (n in hay) for n in needles):
                matched_snips.append(ep["snippet"])
        studied_ts = float(studied_map.get(slug) or 0.0)
        centrality = len(adj.get(slug, ()))
        ranked.append((studied_ts, -len(matched_snips), -centrality, slug, matched_snips))

    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    _ts, _neg_hits, _neg_deg, top_slug, matched_snips = ranked[0]
    top_info = active_topics[top_slug]
    related = sorted(adj.get(top_slug, ()))[:5]
    signals = matched_snips[:3] if matched_snips else [ep["snippet"] for ep in recent_eps[:3]]
    return {
        "mode": "focus_expand",
        "topic_slug": top_slug,
        "topic_title": str(top_info.get("title") or top_slug),
        "topic_summary": _clip(str(top_info.get("summary") or top_slug), 300),
        "related_topics": related,
        "recent_signals": signals,
    }


def check_idle_explore(home_root: Path | None = None, *, now_ts: float | None = None) -> int:
    """Zero-LLM pre-filter for idle exploration: returns 0 with idea or focus_expand JSON, else 1 quietly."""
    from freehand.assistant import ideas as ideas_mod

    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    now = time.time() if now_ts is None else float(now_ts)
    prefs = assistant_home.get_proactive_prefs(root)
    quiet_until = float(prefs.get("quiet_until") or 0.0)
    if quiet_until > now:
        return 1
    factor = float(prefs.get("nudge_cooldown_factor") or 1.0)
    if factor > 1.0:
        scheds = readonly_list(root / "schedules.sqlite")
        for s in scheds:
            if s.get("name") == "idle-explore" and s.get("last_run_at"):
                if (now - float(s["last_run_at"])) < (1800.0 * factor):
                    return 1
                break
    bud = budget_mod.readonly_status(root / "budget.sqlite", now_ts=now)
    if bud.get("tripped") or bud.get("wind_down"):
        return 1
    open_ideas = ideas_mod.readonly_list(root / "ideas.sqlite", status="open", limit=1)
    if open_ideas:
        top = open_ideas[0]
        payload = {
            "mode": "idea",
            "id": top["id"],
            "priority": top["priority"],
            "title": top["title"],
            "tags": top.get("tags") or [],
            "body": _clip(str(top.get("body") or ""), 500),
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    focus_state = assistant_home.get_focus_learning_state(root)
    interval_s = _parse_focus_expand_interval_s(focus_state) * max(1.0, factor)
    last_run_ts = float(focus_state.get("last_run_ts") or 0.0)
    if last_run_ts > 0.0 and (now - last_run_ts) < interval_s:
        return 1
    focus_payload = _select_focus_expand_payload(root, now, focus_state)
    if focus_payload is None:
        return 1
    print(json.dumps(focus_payload, ensure_ascii=False))
    return 0


def readonly_list(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Strictly read-only schedule list without webhook secrets."""
    target = _resolve_db_path(db_path)
    if not target.is_file():
        return []
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            rows = conn.execute("SELECT * FROM schedules ORDER BY created_at DESC, rowid DESC").fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [_row_to_schedule(r, include_secret=False) for r in rows]


class SchedulerManager:
    """Manages persistent schedules, event triggers, deterministic pre-filters, and budget-guarded execution."""

    def __init__(
        self,
        hub: Any,
        *,
        db_path: Path | None = None,
        budget: budget_mod.BudgetTracker | None = None,
        poll_interval_s: float = 1.0,
    ) -> None:
        self.hub = hub
        self._explicit_db_path = Path(db_path).expanduser() if db_path is not None else None
        self._explicit_budget = budget
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None
        self._in_flight: set[str] = set()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def db_path(self) -> Path:
        return _resolve_db_path(self._explicit_db_path)

    @property
    def budget(self) -> budget_mod.BudgetTracker:
        if self._explicit_budget is not None:
            return self._explicit_budget
        return budget_mod.BudgetTracker(self.db_path.parent / "budget.sqlite")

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
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(schedules)").fetchall()}
            if "handback" not in cols:
                with conn:
                    conn.execute("ALTER TABLE schedules ADD COLUMN handback TEXT NOT NULL DEFAULT 'always'")
                    # One-time upgrade for pre-migration living idle-explore presets whose prompt asks for silent runs.
                    rows = conn.execute(
                        "SELECT id, metadata_json FROM schedules WHERE name = 'idle-explore' AND target = 'worker'"
                    ).fetchall()
                    for row in rows:
                        try:
                            meta = json.loads(row["metadata_json"] or "{}")
                        except ValueError:
                            meta = {}
                        if isinstance(meta, dict) and meta.get("preset") == "living":
                            conn.execute("UPDATE schedules SET handback = 'on_error' WHERE id = ?", (row["id"],))
            self._migrate_legacy_living_presets(conn)
            self._initialized_path = path
        return conn

    @staticmethod
    def _migrate_legacy_living_presets(conn: sqlite3.Connection) -> None:
        """Upgrade untouched pre-v0.2.13 living idle-explore prompts to handle both idea and focus_expand."""
        rows = conn.execute(
            "SELECT id, prompt, metadata_json FROM schedules WHERE name = 'idle-explore' AND target = 'worker'"
        ).fetchall()
        to_upgrade: list[str] = []
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except ValueError:
                meta = {}
            if not (isinstance(meta, dict) and meta.get("preset") == "living"):
                continue
            if _is_legacy_idle_explore_prompt(str(row["prompt"] or "")):
                to_upgrade.append(str(row["id"]))
        if not to_upgrade:
            return
        new_prompt = _default_idle_explore_prompt()
        now = time.time()
        with conn:
            for sid in to_upgrade:
                conn.execute(
                    "UPDATE schedules SET prompt = ?, updated_at = ? WHERE id = ?",
                    (new_prompt, now, sid),
                )

    def _fetch_row_locked(self, conn: sqlite3.Connection, sched_id: str) -> sqlite3.Row:
        needle = str(sched_id or "").strip()
        if not needle:
            raise ScheduleNotFoundError("Schedule ID is required.")
        row = conn.execute("SELECT * FROM schedules WHERE id = ?", (needle,)).fetchone()
        if row is not None:
            return row
        matches = conn.execute("SELECT * FROM schedules WHERE id LIKE ? LIMIT 2", (f"{needle}%",)).fetchall()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ScheduleError(f"Schedule ID prefix {needle!r} is ambiguous.")
        raise ScheduleNotFoundError(f"No schedule matches {needle!r}.")

    def _finalize_reconciled_worker_run(
        self,
        *,
        run_id: str,
        sched_id: str,
        budget_run_id: str,
        started_at: float,
        row_rowid: int,
        worker_rec: dict[str, Any],
    ) -> bool:
        try:
            w_wid = str(worker_rec.get("id") or "")
            w_sid = str(worker_rec.get("session_id") or "")
            w_status = str(worker_rec.get("status") or "failed")
            summary = str(worker_rec.get("result_summary") or "")
            error = str(worker_rec.get("error") or "")
            if w_status == "interrupted" and not error:
                error = "Worker interrupted by daemon restart."
            now = time.time()
            raw_fin = worker_rec.get("finished_at")
            finished_at = float(raw_fin) if raw_fin is not None else now

            cost_usd, cost_known, turns = (0.0, True, 0)
            if w_sid:
                with contextlib.suppress(Exception):
                    sdir = session.sessions_dir() / w_sid
                    if sdir.is_dir():
                        cost_usd, cost_known, turns = budget_mod.session_usage(sdir)

            updated = False
            with self._lock, contextlib.closing(self._connect()) as conn:
                with conn:
                    cur = conn.execute(
                        """
                        UPDATE schedule_runs
                        SET status = ?,
                            worker_id = COALESCE(NULLIF(?, ''), worker_id),
                            session_id = COALESCE(NULLIF(?, ''), session_id),
                            cost_usd = ?,
                            turns = ?,
                            summary = ?,
                            error = ?,
                            finished_at = COALESCE(finished_at, ?)
                        WHERE id = ? AND status = 'running'
                        """,
                        (
                            w_status,
                            w_wid,
                            w_sid,
                            max(0.0, round(cost_usd, 6)),
                            max(0, turns),
                            _clip(summary, 1200),
                            _clip(error, 600),
                            finished_at,
                            run_id,
                        ),
                    )
                    updated = cur.rowcount > 0
                    if updated:
                        newer = conn.execute(
                            """
                            SELECT 1 FROM schedule_runs
                            WHERE schedule_id = ?
                              AND (started_at > ? OR (started_at = ? AND rowid > ?))
                            LIMIT 1
                            """,
                            (sched_id, started_at, started_at, row_rowid),
                        ).fetchone()
                        if newer is None:
                            conn.execute(
                                """
                                UPDATE schedules
                                SET last_run_at = CASE
                                        WHEN last_run_at IS NULL OR last_run_at < ? THEN ?
                                        ELSE last_run_at
                                    END,
                                    last_status = ?,
                                    last_error = ?,
                                    run_count = run_count + 1,
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (finished_at, finished_at, w_status, _clip(error, 600), now, sched_id),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE schedules
                                SET run_count = run_count + 1,
                                    updated_at = ?
                                WHERE id = ?
                                """,
                                (now, sched_id),
                            )

            if updated and budget_run_id:
                with contextlib.suppress(Exception):
                    self.budget.record_outcome(
                        budget_run_id,
                        status=w_status,
                        cost_usd=cost_usd,
                        cost_known=cost_known,
                        turns=turns,
                        worker_id=w_wid,
                        session_id=w_sid,
                        error=error,
                        now_ts=finished_at,
                    )
            return updated
        finally:
            with self._lock:
                self._in_flight.discard(sched_id)

    def reconcile_on_startup(
        self,
        *,
        workers_db_path: Path | None = None,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        """Reconcile stale 'running' rows in schedule_runs left by a prior daemon restart/crash."""
        target = self.db_path
        if not target.is_file():
            return {
                "reconciled": 0,
                "completed": 0,
                "interrupted": 0,
                "failed": 0,
                "skipped_active": 0,
                "hooks_attached": 0,
            }

        worker_rows: dict[str, dict[str, Any]] = {}
        w_db = (
            Path(workers_db_path).expanduser()
            if workers_db_path is not None
            else (target.parent / "workers.sqlite")
        )
        if w_db.is_file():
            with contextlib.suppress(sqlite3.Error, OSError):
                uri = f"{w_db.resolve().as_uri()}?mode=ro"
                with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as wconn:
                    wconn.row_factory = sqlite3.Row
                    for wrow in wconn.execute(
                        "SELECT id, status, session_id, result_summary, error, finished_at FROM workers"
                    ).fetchall():
                        worker_rows[str(wrow["id"])] = dict(wrow)

        now = time.time() if now_ts is None else float(now_ts)
        stats = {
            "reconciled": 0,
            "completed": 0,
            "interrupted": 0,
            "failed": 0,
            "skipped_active": 0,
            "hooks_attached": 0,
        }
        budget_updates: list[tuple[str, str, float, bool, int, str, str, str, float]] = []
        budget_attachments: list[tuple[str, str, str]] = []
        pending_hooks: list[tuple[str, str, str, float, int, str]] = []

        with self._lock, contextlib.closing(self._connect()) as conn:
            stale = conn.execute(
                "SELECT rowid AS _rowid, * FROM schedule_runs "
                "WHERE status = 'running' ORDER BY started_at ASC, rowid ASC"
            ).fetchall()
            if not stale:
                return stats
            with conn:
                for row in stale:
                    run_id = str(row["id"])
                    sched_id = str(row["schedule_id"])
                    wid = str(row["worker_id"] or "")
                    w_sid = str(row["session_id"] or "")
                    budget_run_id = str(row["budget_run_id"] or "")
                    started_at = float(row["started_at"] or now)
                    row_rowid = int(row["_rowid"])

                    wrec = worker_rows.get(wid) if wid else None
                    if wrec is not None and str(wrec.get("status") or "") in ("queued", "running"):
                        stats["skipped_active"] += 1
                        eff_sid = str(wrec.get("session_id") or w_sid)
                        if budget_run_id:
                            budget_attachments.append((budget_run_id, wid, eff_sid))
                        pending_hooks.append((run_id, sched_id, budget_run_id, started_at, row_rowid, wid))
                        continue

                    if wrec is not None and str(wrec.get("status") or "") in (
                        "completed",
                        "failed",
                        "canceled",
                        "interrupted",
                    ):
                        new_status = str(wrec["status"])
                        w_sid = str(wrec.get("session_id") or w_sid)
                        summary = str(wrec.get("result_summary") or "")
                        error = str(wrec.get("error") or "")
                        if new_status == "interrupted" and not error:
                            error = "Worker interrupted by daemon restart."
                        finished_at = float(wrec["finished_at"]) if wrec.get("finished_at") is not None else now
                    else:
                        new_status = "interrupted"
                        summary = str(row["summary"] or "")
                        error = str(row["error"] or "") or "Schedule run interrupted by daemon restart."
                        finished_at = now

                    cost_usd = float(row["cost_usd"] or 0.0)
                    cost_known = True
                    turns = int(row["turns"] or 0)
                    if w_sid:
                        with contextlib.suppress(Exception):
                            sdir = session.sessions_dir() / w_sid
                            if sdir.is_dir():
                                cost_usd, cost_known, turns = budget_mod.session_usage(sdir)

                    conn.execute(
                        """
                        UPDATE schedule_runs
                        SET status = ?,
                            session_id = COALESCE(NULLIF(?, ''), session_id),
                            cost_usd = ?,
                            turns = ?,
                            summary = ?,
                            error = ?,
                            finished_at = COALESCE(finished_at, ?)
                        WHERE id = ? AND status = 'running'
                        """,
                        (
                            new_status,
                            w_sid,
                            max(0.0, round(cost_usd, 6)),
                            max(0, turns),
                            _clip(summary, 1200),
                            _clip(error, 600),
                            finished_at,
                            run_id,
                        ),
                    )
                    newer = conn.execute(
                        """
                        SELECT 1 FROM schedule_runs
                        WHERE schedule_id = ?
                          AND (started_at > ? OR (started_at = ? AND rowid > ?))
                        LIMIT 1
                        """,
                        (sched_id, started_at, started_at, row_rowid),
                    ).fetchone()
                    if newer is None:
                        conn.execute(
                            """
                            UPDATE schedules
                            SET last_run_at = CASE
                                    WHEN last_run_at IS NULL OR last_run_at < ? THEN ?
                                    ELSE last_run_at
                                END,
                                last_status = ?,
                                last_error = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (finished_at, finished_at, new_status, _clip(error, 600), now, sched_id),
                        )
                    if budget_run_id:
                        budget_updates.append(
                            (budget_run_id, new_status, cost_usd, cost_known, turns, wid, w_sid, error, finished_at)
                        )
                    stats["reconciled"] += 1
                    stats[new_status] = stats.get(new_status, 0) + 1

        for b_id, b_st, b_cost, b_known, b_turns, b_wid, b_sid, b_err, b_fin in budget_updates:
            with contextlib.suppress(Exception):
                self.budget.record_outcome(
                    b_id,
                    status=b_st,
                    cost_usd=b_cost,
                    cost_known=b_known,
                    turns=b_turns,
                    worker_id=b_wid,
                    session_id=b_sid,
                    error=b_err,
                    now_ts=b_fin,
                )
        for b_id, b_wid, b_sid in budget_attachments:
            with contextlib.suppress(Exception):
                self.budget.attach_worker(b_id, worker_id=b_wid, session_id=b_sid)
        workers_mgr = getattr(self.hub, "workers", None)
        register_hook = getattr(workers_mgr, "register_finalize_hook", None)
        if callable(register_hook):
            for p_run_id, p_sched_id, p_budget_id, p_started_at, p_rowid, p_wid in pending_hooks:
                def _make_callback(
                    _run_id: str = p_run_id,
                    _sched_id: str = p_sched_id,
                    _budget_id: str = p_budget_id,
                    _started_at: float = p_started_at,
                    _rowid: int = p_rowid,
                ) -> Callable[[dict[str, Any]], None]:
                    def _cb(worker_rec: dict[str, Any]) -> None:
                        self._finalize_reconciled_worker_run(
                            run_id=_run_id,
                            sched_id=_sched_id,
                            budget_run_id=_budget_id,
                            started_at=_started_at,
                            row_rowid=_rowid,
                            worker_rec=worker_rec,
                        )

                    return _cb

                with self._lock:
                    self._in_flight.add(p_sched_id)
                try:
                    registered = bool(register_hook(p_wid, _make_callback()))
                except Exception:  # noqa: BLE001
                    registered = False
                if registered:
                    stats["hooks_attached"] += 1
                else:
                    with self._lock:
                        self._in_flight.discard(p_sched_id)
        return stats

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(target=self._loop, name="freehand-scheduler", daemon=True)
            self._thread = t
            t.start()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_event.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval_s):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                continue

    def add_schedule(
        self,
        *,
        name: str,
        kind: str,
        prompt: str = "",
        expr: str = "",
        interval_s: float | None = None,
        run_at: str | float | int | None = None,
        watch_path: str = "",
        check_cmd: str = "",
        require_output: bool = False,
        check_timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
        target: str = "worker",
        handback: str = DEFAULT_HANDBACK_MODE,
        cwd: str | Path | None = None,
        model: str | None = None,
        provider: str | None = None,
        max_turns: int | None = None,
        max_cost_usd: float | None = None,
        notify_platform: str = "",
        notify_chat_id: str = "",
        metadata: dict[str, Any] | None = None,
        enabled: bool = True,
        webhook_token: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        clean_name = " ".join(str(name or "").split())[:120]
        if not clean_name:
            raise ScheduleError("Schedule name must not be empty.")
        clean_kind = str(kind or "").strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ScheduleError(f"Unsupported schedule kind {kind!r}; expected one of {', '.join(VALID_KINDS)}.")
        clean_target = str(target or "worker").strip().lower()
        if clean_target not in VALID_TARGETS:
            raise ScheduleError(f"Unsupported target {target!r}; expected one of {', '.join(VALID_TARGETS)}.")
        clean_handback = _validate_schedule_handback(handback, clean_target)
        clean_prompt = str(prompt or "").strip()
        meta = dict(metadata) if isinstance(metadata, dict) else {}
        if not clean_prompt and not meta.get("reflection_tier") and not str(check_cmd or "").strip():
            raise ScheduleError("Schedule prompt is required (unless check_cmd or reflection preset is set).")
        if clean_provider := (str(provider).strip() if provider else None):
            if clean_provider not in providers.PROVIDERS:
                raise ScheduleError(f"Unknown provider {clean_provider!r}.")
        clean_model = str(model).strip() if (model is not None and str(model).strip()) else None

        clean_max_turns: int | None = None
        if max_turns is not None:
            if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
                raise ScheduleError("max_turns must be a positive integer.")
            clean_max_turns = max_turns

        clean_max_cost: float | None = None
        if max_cost_usd is not None:
            if isinstance(max_cost_usd, bool):
                raise ScheduleError("max_cost_usd must be a positive number.")
            try:
                cost_val = float(max_cost_usd)
            except (TypeError, ValueError):
                raise ScheduleError("max_cost_usd must be a positive number.") from None
            if not math.isfinite(cost_val) or cost_val <= 0:
                raise ScheduleError("max_cost_usd must be a positive number.")
            clean_max_cost = cost_val

        now = time.time() if now_ts is None else float(now_ts)
        clean_expr = ""
        clean_interval: float | None = None
        clean_run_at: float | None = None
        clean_watch = ""
        watch_state = ""
        token = ""
        next_run_at: float | None = None

        if clean_kind == "cron":
            cron = CronExpression.parse(expr)
            clean_expr = cron.raw
            if enabled:
                next_run_at = cron.next_after(now)
        elif clean_kind == "heartbeat":
            if interval_s is None:
                raise ScheduleError("heartbeat requires interval_s (--every).")
            try:
                iv = float(interval_s)
            except (TypeError, ValueError):
                raise ScheduleError("interval_s must be a positive number.") from None
            if not math.isfinite(iv) or iv <= 0:
                raise ScheduleError("interval_s must be positive.")
            clean_interval = iv
            if enabled:
                next_run_at = now + iv
        elif clean_kind == "once":
            if run_at is None:
                raise ScheduleError("once requires run_at (--at).")
            clean_run_at = parse_run_at(run_at)
            if enabled:
                next_run_at = clean_run_at
        elif clean_kind == "webhook":
            token = str(webhook_token or "").strip() or secrets.token_urlsafe(24)
        elif clean_kind == "file_watch":
            clean_watch = str(watch_path or "").strip()
            if not clean_watch:
                raise ScheduleError("file_watch requires watch_path (--watch).")
            iv = DEFAULT_WATCH_INTERVAL_S if interval_s is None else float(interval_s)
            if not math.isfinite(iv) or iv <= 0:
                raise ScheduleError("file_watch interval_s must be positive.")
            clean_interval = iv
            digest, sig_map = compute_watch_state(clean_watch)
            watch_state = _encode_watch_state(digest, sig_map)
            if enabled:
                next_run_at = now + iv

        resolved_cwd = str(Path(str(cwd)).expanduser().resolve()) if cwd else ""
        if resolved_cwd and not Path(resolved_cwd).is_dir():
            raise ScheduleError(f"Working directory does not exist: {resolved_cwd}")

        sched_id = f"sched-{uuid.uuid4().hex[:8]}"
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO schedules (
                        id, name, kind, expr, interval_s, run_at, watch_path, watch_state, webhook_token,
                        prompt, check_cmd, require_output, check_timeout_s, target, handback, cwd,
                        model, provider, max_turns, max_cost_usd, notify_platform, notify_chat_id,
                        metadata_json, enabled, next_run_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sched_id,
                        clean_name,
                        clean_kind,
                        clean_expr,
                        clean_interval,
                        clean_run_at,
                        clean_watch,
                        watch_state,
                        token,
                        clean_prompt,
                        str(check_cmd or "").strip(),
                        1 if require_output else 0,
                        max(1.0, float(check_timeout_s or DEFAULT_CHECK_TIMEOUT_S)),
                        clean_target,
                        clean_handback,
                        resolved_cwd,
                        clean_model,
                        clean_provider,
                        clean_max_turns,
                        clean_max_cost,
                        str(notify_platform or "").strip(),
                        str(notify_chat_id or "").strip(),
                        json.dumps(meta, ensure_ascii=False),
                        1 if enabled else 0,
                        next_run_at,
                        now,
                        now,
                    ),
                )
            row = self._fetch_row_locked(conn, sched_id)
        return _row_to_schedule(row, include_secret=bool(token))

    def list_schedules(self) -> list[dict[str, Any]]:
        return readonly_list(self.db_path)

    def get_schedule(
        self,
        sched_id: str,
        *,
        runs_limit: int = 10,
        include_secret: bool = False,
    ) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise ScheduleNotFoundError(f"No schedule matches {sched_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, sched_id)
            run_rows = conn.execute(
                "SELECT * FROM schedule_runs WHERE schedule_id = ? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (row["id"], max(1, min(int(runs_limit), 100))),
            ).fetchall()
        rec = _row_to_schedule(row, include_secret=include_secret)
        rec["runs"] = [_row_to_run(r) for r in run_rows]
        return rec

    def set_enabled(self, sched_id: str, enabled: bool, *, now_ts: float | None = None) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise ScheduleNotFoundError(f"No schedule matches {sched_id!r}.")
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, sched_id)
            next_run: float | None = None
            watch_state = row["watch_state"]
            if enabled:
                kind = row["kind"]
                if kind == "cron":
                    next_run = CronExpression.parse(row["expr"]).next_after(now)
                elif kind == "heartbeat":
                    next_run = now + float(row["interval_s"] or 60.0)
                elif kind == "once":
                    next_run = float(row["run_at"]) if row["run_at"] is not None else now
                elif kind == "file_watch":
                    next_run = now + float(row["interval_s"] or DEFAULT_WATCH_INTERVAL_S)
                    if not watch_state:
                        digest, sig_map = compute_watch_state(row["watch_path"])
                        watch_state = _encode_watch_state(digest, sig_map)
            with conn:
                conn.execute(
                    """
                    UPDATE schedules
                    SET enabled = ?, next_run_at = ?, watch_state = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (1 if enabled else 0, next_run, watch_state, now, row["id"]),
                )
            updated = self._fetch_row_locked(conn, row["id"])
        return _row_to_schedule(updated, include_secret=False)

    def set_handback(self, sched_id: str, handback: str, *, now_ts: float | None = None) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise ScheduleNotFoundError(f"No schedule matches {sched_id!r}.")
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, sched_id)
            clean_handback = _validate_schedule_handback(handback, str(row["target"] or "worker"))
            with conn:
                conn.execute(
                    "UPDATE schedules SET handback = ?, updated_at = ? WHERE id = ?",
                    (clean_handback, now, row["id"]),
                )
            updated = self._fetch_row_locked(conn, row["id"])
        return _row_to_schedule(updated, include_secret=False)

    def delete_schedule(self, sched_id: str) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise ScheduleNotFoundError(f"No schedule matches {sched_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            row = self._fetch_row_locked(conn, sched_id)
            with conn:
                conn.execute("DELETE FROM schedule_runs WHERE schedule_id = ?", (row["id"],))
                conn.execute("DELETE FROM schedules WHERE id = ?", (row["id"],))
        return {"deleted": True, "id": row["id"], "name": row["name"]}

    def verify_webhook_token(self, sched_id: str, token: str) -> bool:
        given = str(token or "").strip()
        if not given or not self.db_path.is_file():
            return False
        try:
            with self._lock, contextlib.closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT kind, enabled, webhook_token FROM schedules WHERE id = ?",
                    (str(sched_id or "").strip(),),
                ).fetchone()
        except (sqlite3.Error, OSError):
            return False
        if row is None or row["kind"] != "webhook" or not row["enabled"]:
            return False
        expected = str(row["webhook_token"] or "")
        return bool(expected) and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))

    def install_reflection_presets(self) -> dict[str, Any]:
        """Idempotently create paused-by-default daily and weekly reflection schedules."""
        existing = self.list_schedules()
        by_name = {s["name"]: s for s in existing}
        specs = (
            ("reflection-daily", "0 22 * * *", {"reflection_tier": "daily"},
             "Run daily reflection to summarize episodes and worker outcomes into journal and MEMORY.md."),
            ("reflection-weekly", "0 10 * * 0", {"reflection_tier": "weekly"},
             "Run weekly reflection to consolidate journals, prune stale ideas, and refine MEMORY.md."),
        )
        created: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for name, expr, meta, prompt in specs:
            if name in by_name:
                kept.append(by_name[name])
            else:
                created.append(self.add_schedule(
                    name=name,
                    kind="cron",
                    expr=expr,
                    prompt=prompt,
                    target="worker",
                    metadata=meta,
                    enabled=False,
                ))
        return {"created": created, "existing": kept}

    def install_living_presets(self, *, enable: bool = False) -> dict[str, Any]:
        """Idempotently install idle-explore (30 min heartbeat) and daily-reflection (22:00 cron)."""
        if self.db_path.is_file():
            with self._lock, contextlib.closing(self._connect()):
                pass
        existing = self.list_schedules()
        by_name = {s["name"]: s for s in existing}
        cron_cli = assistant_home.cron_cli_command()
        ideas_cli = assistant_home.ideas_cli_command()
        notify_cli = assistant_home.notify_cli_command()
        explore_prompt = _default_idle_explore_prompt(
            ideas_cli=ideas_cli,
            notify_cli=notify_cli,
        )
        specs = (
            (
                "idle-explore",
                "heartbeat",
                {"interval_s": 1800.0},
                f"{cron_cli} _check-idle-explore",
                True,
                explore_prompt,
                {"preset": "living"},
                "on_error",
            ),
            (
                "daily-reflection",
                "cron",
                {"expr": "0 22 * * *"},
                "",
                False,
                "Run daily reflection to summarize episodes, update MAP.md/topics, and distill lessons.",
                {"reflection_tier": "daily", "preset": "living"},
                DEFAULT_HANDBACK_MODE,
            ),
        )
        created: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        enabled_list: list[dict[str, Any]] = []
        for name, kind, timing, check_cmd, req_out, prompt, meta, hb_mode in specs:
            if name in by_name:
                rec = by_name[name]
                if enable and not rec.get("enabled"):
                    rec = self.set_enabled(rec["id"], True)
                    enabled_list.append(rec)
                kept.append(rec)
            else:
                rec = self.add_schedule(
                    name=name,
                    kind=kind,
                    prompt=prompt,
                    check_cmd=check_cmd,
                    require_output=req_out,
                    target="worker",
                    handback=hb_mode,
                    metadata=meta,
                    enabled=bool(enable),
                    **timing,
                )
                created.append(rec)
                if enable:
                    enabled_list.append(rec)
        return {"created": created, "existing": kept, "enabled": enabled_list}

    def readonly_summary(self, *, limit: int = 8) -> dict[str, Any]:
        return readonly_summary(self.db_path, limit=limit)

    def _notify_text(self, text: str, sched: dict[str, Any]) -> dict[str, Any]:
        gateway = getattr(self.hub, "gateway", None) if self.hub is not None else None
        if gateway is None:
            return {"delivered": False, "platform": "", "chat_id": "", "error": "Gateway is not active."}
        return gateway.notify_owner(
            text,
            platform=str(sched.get("notify_platform") or ""),
            chat_id=str(sched.get("notify_chat_id") or ""),
        )

    def _notify_budget_tripped(self, acq: dict[str, Any], sched: dict[str, Any]) -> None:
        if not acq.get("should_notify"):
            return
        msg = (
            f"Autonomous budget guard tripped: {acq.get('reason')}\n"
            "Background schedules/reflection are paused for today. "
            "Your direct chats and manual workers remain unrestricted."
        )
        res = self._notify_text(msg, sched)
        if res.get("delivered"):
            self.budget.record_notice_target(
                str(acq.get("day") or ""),
                str(res.get("platform") or ""),
                str(res.get("chat_id") or ""),
            )

    def _insert_run(
        self,
        sched_id: str,
        trigger_kind: str,
        status: str,
        *,
        check_exit_code: int | None = None,
        check_output: str = "",
        budget_run_id: str = "",
        summary: str = "",
        error: str = "",
        started_at: float | None = None,
        finished_at: float | None = None,
    ) -> str:
        run_id = f"srun-{uuid.uuid4().hex[:8]}"
        now = time.time() if started_at is None else float(started_at)
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO schedule_runs (
                        id, schedule_id, trigger_kind, status, check_exit_code, check_output,
                        budget_run_id, summary, error, started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        sched_id,
                        trigger_kind,
                        status,
                        check_exit_code,
                        _clip(check_output, 1200),
                        budget_run_id,
                        _clip(summary, 1200),
                        _clip(error, 600),
                        now,
                        finished_at,
                    ),
                )
        return run_id

    def _update_run_and_schedule(
        self,
        run_id: str,
        sched_id: str,
        *,
        status: str,
        worker_id: str = "",
        session_id: str = "",
        cost_usd: float = 0.0,
        turns: int = 0,
        summary: str = "",
        error: str = "",
        increment_run: bool = False,
        increment_skip: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE schedule_runs
                    SET status = ?,
                        worker_id = COALESCE(NULLIF(?, ''), worker_id),
                        session_id = COALESCE(NULLIF(?, ''), session_id),
                        cost_usd = ?,
                        turns = ?,
                        summary = ?,
                        error = ?,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        worker_id,
                        session_id,
                        max(0.0, round(float(cost_usd or 0.0), 6)),
                        max(0, int(turns or 0)),
                        _clip(summary, 1200),
                        _clip(error, 600),
                        now,
                        run_id,
                    ),
                )
                if status == "skipped":
                    # Preserve last_run_at on skips so idle-explore cooldown only measures real executions.
                    conn.execute(
                        """
                        UPDATE schedules
                        SET last_status = ?,
                            last_error = ?,
                            run_count = run_count + ?,
                            skip_count = skip_count + ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            status,
                            _clip(error, 600),
                            1 if increment_run else 0,
                            1 if increment_skip else 0,
                            now,
                            sched_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE schedules
                        SET last_run_at = ?,
                            last_status = ?,
                            last_error = ?,
                            run_count = run_count + ?,
                            skip_count = skip_count + ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            now,
                            status,
                            _clip(error, 600),
                            1 if increment_run else 0,
                            1 if increment_skip else 0,
                            now,
                            sched_id,
                        ),
                    )
            row = conn.execute("SELECT * FROM schedule_runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row)

    def tick(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Check for due schedules and file-watch changes, advancing next_run_at safely."""
        if not self.db_path.is_file():
            return []
        now = time.time() if now_ts is None else float(now_ts)
        due_items: list[tuple[dict[str, Any], list[str] | None]] = []

        with self._lock, contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM schedules
                WHERE enabled = 1
                  AND (
                    (kind IN ('cron', 'once', 'heartbeat') AND next_run_at IS NOT NULL AND next_run_at <= ?)
                    OR (kind = 'file_watch' AND (next_run_at IS NULL OR next_run_at <= ?))
                  )
                ORDER BY COALESCE(next_run_at, 0) ASC, created_at ASC
                """,
                (now, now),
            ).fetchall()
            with conn:
                for row in rows:
                    sid = str(row["id"])
                    if sid in self._in_flight:
                        continue
                    kind = str(row["kind"])
                    if kind == "once":
                        conn.execute(
                            "UPDATE schedules SET enabled = 0, next_run_at = NULL, updated_at = ? WHERE id = ?",
                            (now, sid),
                        )
                        due_items.append((_row_to_schedule(row), None))
                    elif kind == "cron":
                        nxt = CronExpression.parse(row["expr"]).next_after(now)
                        conn.execute(
                            "UPDATE schedules SET next_run_at = ?, updated_at = ? WHERE id = ?",
                            (nxt, now, sid),
                        )
                        due_items.append((_row_to_schedule(row), None))
                    elif kind == "heartbeat":
                        iv = float(row["interval_s"] or 60.0)
                        conn.execute(
                            "UPDATE schedules SET next_run_at = ?, updated_at = ? WHERE id = ?",
                            (now + iv, now, sid),
                        )
                        due_items.append((_row_to_schedule(row), None))
                    elif kind == "file_watch":
                        iv = float(row["interval_s"] or DEFAULT_WATCH_INTERVAL_S)
                        prev_digest, prev_map = _decode_watch_state(row["watch_state"])
                        cur_digest, cur_map = compute_watch_state(row["watch_path"])
                        encoded = _encode_watch_state(cur_digest, cur_map)
                        conn.execute(
                            "UPDATE schedules SET next_run_at = ?, watch_state = ?, updated_at = ? WHERE id = ?",
                            (now + iv, encoded, now, sid),
                        )
                        if cur_digest != prev_digest:
                            changes = diff_watch_states(prev_map, cur_map)
                            due_items.append((_row_to_schedule(row), changes))

        results: list[dict[str, Any]] = []
        for sched, changes in due_items:
            res = self.trigger_schedule(
                sched["id"],
                trigger_kind=sched["kind"],
                watch_changes=changes,
                wait=False,
            )
            results.append(res)
        return results

    def trigger_schedule(
        self,
        sched_id: str,
        *,
        trigger_kind: str = "manual",
        payload: Any = None,
        watch_changes: list[str] | None = None,
        force: bool = False,
        wait: bool = False,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Run deterministic check_cmd gate and dispatch via reflection, notify, worker, or foreground."""
        sched = self.get_schedule(sched_id, runs_limit=1, include_secret=False)
        sid = sched["id"]
        now = time.time()

        # Deterministic zero-LLM-cost pre-filter gate.
        check_exit: int | None = None
        check_output = ""
        if not force and sched.get("check_cmd"):
            passed, check_exit, check_output = _run_check_cmd(
                sched,
                payload=payload,
                watch_changes=watch_changes,
            )
            if not passed:
                run_id = self._insert_run(
                    sid,
                    trigger_kind,
                    "skipped",
                    check_exit_code=check_exit,
                    check_output=check_output,
                    summary="Skipped by check_cmd pre-filter (zero LLM cost).",
                    started_at=now,
                    finished_at=time.time(),
                )
                run_rec = self._update_run_and_schedule(
                    run_id,
                    sid,
                    status="skipped",
                    summary="Skipped by check_cmd pre-filter (zero LLM cost).",
                    increment_skip=True,
                )
                return {"run": run_rec, "schedule": self.get_schedule(sid, runs_limit=5), "skipped": True}

        full_prompt = _compose_prompt(
            sched,
            check_output=check_output,
            payload=payload,
            watch_changes=watch_changes,
        )

        # 1. Reflection preset (handles its own budget tracking cleanly once).
        reflection_tier = (sched.get("metadata") or {}).get("reflection_tier")
        if reflection_tier:
            run_id = self._insert_run(
                sid,
                trigger_kind,
                "running",
                check_exit_code=check_exit,
                check_output=check_output,
                started_at=now,
            )
            done_ev = threading.Event()
            holder: dict[str, Any] = {}

            def run_refl() -> None:
                from freehand.assistant import reflection

                try:
                    with self._lock:
                        self._in_flight.add(sid)
                    res = reflection.run_reflection(
                        str(reflection_tier),
                        home_root=self.db_path.parent,
                        hub=self.hub,
                        model=sched.get("model"),
                        provider=sched.get("provider"),
                        max_turns=sched.get("max_turns"),
                        max_cost_usd=sched.get("max_cost_usd"),
                        force=force,
                    )
                    status = str(res.get("status") or ("completed" if res.get("ok") else "failed"))
                    if status == "done":
                        status = "completed"
                    run_rec = self._update_run_and_schedule(
                        run_id,
                        sid,
                        status=status,
                        session_id=str(res.get("session_id") or ""),
                        cost_usd=float(res.get("cost_usd") or 0.0),
                        turns=int(res.get("turns") or 0),
                        summary=str(res.get("summary") or res.get("reason") or ""),
                        error=str(res.get("error") or ""),
                        increment_run=(status in ("completed", "failed")),
                        increment_skip=(status == "skipped"),
                    )
                    holder["run"] = run_rec
                    holder["reflection"] = res
                except Exception as exc:  # noqa: BLE001
                    holder["run"] = self._update_run_and_schedule(
                        run_id,
                        sid,
                        status="failed",
                        error=str(exc),
                        increment_run=True,
                    )
                finally:
                    with self._lock:
                        self._in_flight.discard(sid)
                    done_ev.set()

            if wait:
                run_refl()
                return {**holder, "schedule": self.get_schedule(sid, runs_limit=5)}
            threading.Thread(target=run_refl, name=f"freehand-sched-refl-{sid}", daemon=True).start()
            return {"run_id": run_id, "status": "running", "schedule": self.get_schedule(sid, runs_limit=5)}

        # 2. Zero-LLM-cost deterministic notification.
        if sched["target"] == "notify":
            message = full_prompt or f"[{sched['name']}] Triggered ({trigger_kind})."
            delivery = self._notify_text(message, sched)
            run_id = self._insert_run(
                sid,
                trigger_kind,
                "completed",
                check_exit_code=check_exit,
                check_output=check_output,
                started_at=now,
                finished_at=time.time(),
            )
            run_rec = self._update_run_and_schedule(
                run_id,
                sid,
                status="completed",
                summary=message if delivery.get("delivered") else (delivery.get("error") or message),
                error="" if delivery.get("delivered") else str(delivery.get("error") or ""),
                increment_run=True,
            )
            return {
                "run": run_rec,
                "delivery": delivery,
                "schedule": self.get_schedule(sid, runs_limit=5),
            }

        # 3. LLM execution targets require passing the daily autonomous budget circuit breaker.
        if self.hub is None:
            raise ScheduleError("Running Hub is required to execute LLM-backed schedules.")

        acq = self.budget.try_acquire(
            kind=sched["kind"],
            source_id=sid,
            title=sched["name"],
            now_ts=now,
        )
        if not acq["allowed"]:
            self._notify_budget_tripped(acq, sched)
            run_id = self._insert_run(
                sid,
                trigger_kind,
                "budget_exceeded",
                check_exit_code=check_exit,
                check_output=check_output,
                budget_run_id=str(acq["run_id"]),
                error=str(acq["reason"]),
                started_at=now,
                finished_at=time.time(),
            )
            run_rec = self._update_run_and_schedule(
                run_id,
                sid,
                status="budget_exceeded",
                error=str(acq["reason"]),
            )
            return {
                "run": run_rec,
                "budget": acq["status"],
                "blocked": True,
                "schedule": self.get_schedule(sid, runs_limit=5),
            }

        budget_run_id = str(acq["run_id"])
        cwd_path = Path(sched["cwd"]) if sched.get("cwd") else assistant_home.workspace_dir()
        overrides: dict[str, Any] = {}
        if sched.get("model"):
            overrides["model"] = sched["model"]
        if sched.get("provider"):
            overrides["provider"] = sched["provider"]
        session_cfg = session.new_config(cwd_path, interactive=True, overrides=overrides or None)
        eff_turns, eff_cost = budget_mod.per_run_limits(
            acq["remaining_cost_usd"],
            acq["remaining_turns"],
            requested_max_turns=sched.get("max_turns"),
            requested_max_cost_usd=sched.get("max_cost_usd"),
            session_cfg=session_cfg,
        )

        gateway = getattr(self.hub, "gateway", None)
        origin_plat = str(sched.get("notify_platform") or "")
        origin_chat = str(sched.get("notify_chat_id") or "")
        if gateway is not None and not (origin_plat and origin_chat):
            resolved = gateway.resolve_owner_dm(origin_plat, origin_chat)
            if resolved is not None:
                origin_plat, origin_chat = resolved

        # 3a. Worker target (default).
        if sched["target"] == "worker":
            run_id = self._insert_run(
                sid,
                trigger_kind,
                "running",
                check_exit_code=check_exit,
                check_output=check_output,
                budget_run_id=budget_run_id,
                started_at=now,
            )
            done_ev = threading.Event()
            holder = {}
            with self._lock:
                self._in_flight.add(sid)

            def on_finalize(worker_rec: dict[str, Any]) -> None:
                try:
                    w_sid = str(worker_rec.get("session_id") or "")
                    cost_usd, cost_known, turns = (0.0, True, 0)
                    if w_sid:
                        cost_usd, cost_known, turns = budget_mod.session_usage(session.sessions_dir() / w_sid)
                    w_status = str(worker_rec.get("status") or "failed")
                    self.budget.record_outcome(
                        budget_run_id,
                        status=w_status,
                        cost_usd=cost_usd,
                        cost_known=cost_known,
                        turns=turns,
                        worker_id=str(worker_rec.get("id") or ""),
                        session_id=w_sid,
                        error=str(worker_rec.get("error") or ""),
                    )
                    run_rec = self._update_run_and_schedule(
                        run_id,
                        sid,
                        status=w_status,
                        worker_id=str(worker_rec.get("id") or ""),
                        session_id=w_sid,
                        cost_usd=cost_usd,
                        turns=turns,
                        summary=str(worker_rec.get("result_summary") or ""),
                        error=str(worker_rec.get("error") or ""),
                        increment_run=True,
                    )
                    holder["run"] = run_rec
                    holder["worker"] = worker_rec
                finally:
                    with self._lock:
                        self._in_flight.discard(sid)
                    done_ev.set()

            try:
                worker = self.hub.workers.spawn(
                    full_prompt or f"Execute scheduled task: {sched['name']}",
                    title=f"[Cron] {sched['name']}",
                    cwd=cwd_path,
                    origin_platform=origin_plat,
                    origin_chat_id=origin_chat,
                    handback=str(sched.get("handback") or DEFAULT_HANDBACK_MODE),
                    model=sched.get("model"),
                    provider=sched.get("provider"),
                    max_turns=eff_turns,
                    max_cost_usd=eff_cost,
                    on_finalize=on_finalize,
                )
            except Exception as exc:  # noqa: BLE001
                self.budget.record_outcome(budget_run_id, status="failed", error=str(exc))
                run_rec = self._update_run_and_schedule(
                    run_id,
                    sid,
                    status="failed",
                    error=str(exc),
                    increment_run=True,
                )
                with self._lock:
                    self._in_flight.discard(sid)
                return {"run": run_rec, "error": str(exc), "schedule": self.get_schedule(sid, runs_limit=5)}

            # Mark focus_expand topic studied right after spawning so subsequent heartbeats rotate cleanly.
            if sched.get("name") == "idle-explore" and check_output:
                with contextlib.suppress(ValueError, OSError):
                    pre_data = json.loads(check_output)
                    if isinstance(pre_data, dict) and pre_data.get("mode") == "focus_expand":
                        focus_slug = str(pre_data.get("topic_slug") or "").strip()
                        if focus_slug:
                            assistant_home.mark_focus_topic_studied(focus_slug, home_root=self.db_path.parent)

            # Backfill worker_id only if the run has not already finalized.
            with self._lock, contextlib.closing(self._connect()) as conn:
                with conn:
                    conn.execute(
                        """
                        UPDATE schedule_runs
                        SET worker_id = ?, session_id = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (str(worker.get("id") or ""), str(worker.get("session_id") or ""), run_id),
                    )
            if budget_run_id:
                with contextlib.suppress(Exception):
                    self.budget.attach_worker(
                        budget_run_id,
                        worker_id=str(worker.get("id") or ""),
                        session_id=str(worker.get("session_id") or ""),
                    )
            if wait:
                done_ev.wait(timeout=max(1.0, float(timeout)))
                if "run" in holder:
                    return {**holder, "schedule": self.get_schedule(sid, runs_limit=5)}
            return {
                "run_id": run_id,
                "worker": worker,
                "status": "running",
                "schedule": self.get_schedule(sid, runs_limit=5),
            }

        # 3b. Foreground target (non-interrupting queue + proactive delivery).
        run_id = self._insert_run(
            sid,
            trigger_kind,
            "running",
            check_exit_code=check_exit,
            check_output=check_output,
            budget_run_id=budget_run_id,
            started_at=now,
        )
        fg_done = threading.Event()
        fg_holder: dict[str, Any] = {}
        with self._lock:
            self._in_flight.add(sid)

        def run_foreground() -> None:
            canonical = None
            inbox: queue.Queue[dict[str, Any]] = queue.Queue()
            attached = False
            source = f"schedule:{sid}:{run_id}"
            try:
                canonical = self.hub.ensure_assistant_session()
                pre_cost, _pre_known, pre_turns = budget_mod.session_usage(canonical.dir)
                with canonical.lock:
                    canonical.listeners.append(inbox.put)
                    attached = True
                canonical.send(
                    full_prompt or f"Execute scheduled task: {sched['name']}",
                    mode="queue",
                    source=source,
                )
                active = False
                step_text = ""
                last_text = ""
                turn_status = ""
                turn_summary = ""
                while True:
                    try:
                        ev = inbox.get(timeout=0.5)
                    except queue.Empty:
                        if not active and not canonical.busy and inbox.empty():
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
                    elif kind == "idle":
                        break

                post_cost, post_known, post_turns = budget_mod.session_usage(canonical.dir)
                delta_cost = max(0.0, round(post_cost - pre_cost, 6))
                delta_turns = max(0, post_turns - pre_turns)
                reply_text = (step_text.strip() or last_text.strip() or turn_summary.strip()).strip()
                ok = turn_status in ("replied", "done")
                final_status = "completed" if ok else "failed"
                err = "" if ok else (turn_summary or f"Foreground schedule stopped: {turn_status or 'interrupted'}")
                self.budget.record_outcome(
                    budget_run_id,
                    status=final_status,
                    cost_usd=delta_cost,
                    cost_known=post_known,
                    turns=delta_turns,
                    session_id=canonical.dir.name,
                    error=err,
                )
                run_rec = self._update_run_and_schedule(
                    run_id,
                    sid,
                    status=final_status,
                    session_id=canonical.dir.name,
                    cost_usd=delta_cost,
                    turns=delta_turns,
                    summary=reply_text,
                    error=err,
                    increment_run=True,
                )
                delivery = None
                if reply_text and gateway is not None:
                    delivery = gateway.notify_owner(
                        reply_text,
                        platform=origin_plat,
                        chat_id=origin_chat,
                        controller=canonical,
                    )
                fg_holder["run"] = run_rec
                fg_holder["delivery"] = delivery
            except Exception as exc:  # noqa: BLE001
                self.budget.record_outcome(budget_run_id, status="failed", error=str(exc))
                fg_holder["run"] = self._update_run_and_schedule(
                    run_id,
                    sid,
                    status="failed",
                    error=str(exc),
                    increment_run=True,
                )
            finally:
                if attached and canonical is not None:
                    with canonical.lock:
                        if inbox.put in canonical.listeners:
                            canonical.listeners.remove(inbox.put)
                with self._lock:
                    self._in_flight.discard(sid)
                fg_done.set()

        if wait:
            run_foreground()
            return {**fg_holder, "schedule": self.get_schedule(sid, runs_limit=5)}
        threading.Thread(target=run_foreground, name=f"freehand-sched-fg-{sid}", daemon=True).start()
        return {"run_id": run_id, "status": "running", "schedule": self.get_schedule(sid, runs_limit=5)}
