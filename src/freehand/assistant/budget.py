"""Hard daily autonomous budget circuit breaker backed by stdlib SQLite (WAL mode).

Guards all background autonomous loops (cron, heartbeat, webhook, file_watch, reflection) by tracking
daily cost, turns, and run counts in `$FREEHAND_ASSISTANT_HOME/budget.sqlite`. Owner-initiated
foreground chats and manual `freehand worker spawn` calls are never blocked here.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as _dt
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home

DEFAULT_DAILY_MAX_COST_USD = 2.0
DEFAULT_DAILY_MAX_TURNS = 80
DEFAULT_DAILY_MAX_RUNS = 30
WIND_DOWN_RATIO = 0.85

_COUNTED_STATUSES = ("running", "completed", "failed", "canceled")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS autonomous_runs (
    id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cost_known INTEGER NOT NULL DEFAULT 1,
    turns INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_autonomous_runs_day ON autonomous_runs(day, started_at DESC);
CREATE TABLE IF NOT EXISTS daily_notices (
    day TEXT PRIMARY KEY,
    notified_at REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT ''
);
"""


@dataclasses.dataclass(frozen=True)
class BudgetConfig:
    daily_max_cost_usd: float = DEFAULT_DAILY_MAX_COST_USD
    daily_max_turns: int = DEFAULT_DAILY_MAX_TURNS
    daily_max_runs: int = DEFAULT_DAILY_MAX_RUNS


def _parse_nonneg_float(raw: Any, default: float) -> float:
    if isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val < 0.0:
        return default
    return val


def _parse_nonneg_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(0, val)


def _day_key(ts: float | None = None) -> str:
    value = time.time() if ts is None else float(ts)
    return _dt.datetime.fromtimestamp(value).date().isoformat()


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def load_budget_config(home_root: Path | None = None) -> BudgetConfig:
    """Resolve daily autonomous budget limits from assistant.json overridden by env vars."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    raw = data.get("autonomous_budget") if isinstance(data.get("autonomous_budget"), dict) else {}

    cost_limit = _parse_nonneg_float(raw.get("daily_max_cost_usd"), DEFAULT_DAILY_MAX_COST_USD)
    turn_limit = _parse_nonneg_int(raw.get("daily_max_turns"), DEFAULT_DAILY_MAX_TURNS)
    run_limit = _parse_nonneg_int(raw.get("daily_max_runs"), DEFAULT_DAILY_MAX_RUNS)

    env_cost = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD")
    if env_cost is not None and env_cost.strip() != "":
        cost_limit = _parse_nonneg_float(env_cost.strip(), cost_limit)
    env_turns = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS")
    if env_turns is not None and env_turns.strip() != "":
        turn_limit = _parse_nonneg_int(env_turns.strip(), turn_limit)
    env_runs = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS")
    if env_runs is not None and env_runs.strip() != "":
        run_limit = _parse_nonneg_int(env_runs.strip(), run_limit)

    return BudgetConfig(
        daily_max_cost_usd=cost_limit,
        daily_max_turns=turn_limit,
        daily_max_runs=run_limit,
    )


def model_has_known_pricing(cfg: dict[str, Any] | None) -> bool:
    """True when FreeHand's native runtime can compute USD cost for cfg['model']."""
    if not isinstance(cfg, dict):
        return False
    from freehand.runtime.agent import PRICING, base_model, cached_pricing

    model = str(cfg.get("model") or "")
    return bool(cfg.get("pricing_per_token") or PRICING.get(base_model(model)) or cached_pricing(model))


def per_run_limits(
    remaining_cost_usd: float,
    remaining_turns: int,
    *,
    requested_max_turns: int | None = None,
    requested_max_cost_usd: float | None = None,
    session_cfg: dict[str, Any] | None = None,
) -> tuple[int, float | None]:
    """Compute per-run (max_turns, max_cost_usd) safe for both priced and local $0 endpoints."""
    rem_turns = max(1, int(remaining_turns))
    if requested_max_turns is not None:
        eff_turns = max(1, min(int(requested_max_turns), rem_turns))
    else:
        eff_turns = rem_turns

    rem_cost = float(remaining_cost_usd)
    if requested_max_cost_usd is not None:
        req_cost = float(requested_max_cost_usd)
        eff_cost: float | None = round(min(req_cost, rem_cost), 6) if rem_cost > 0 else round(req_cost, 6)
    elif session_cfg is not None and model_has_known_pricing(session_cfg) and rem_cost > 0:
        eff_cost = round(rem_cost, 6)
    else:
        # Leave max_cost_usd unset for unpriced local endpoints so runtime._budget_stop() does not abort turn 1.
        eff_cost = None
    return eff_turns, eff_cost


def session_usage(session_dir: Path) -> tuple[float, bool, int]:
    """Read (cost_usd, cost_known, turns) from a session directory's .state/meta.json."""
    meta_path = session_dir / ".state" / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return 0.0, True, 0
    if not isinstance(meta, dict):
        return 0.0, True, 0
    try:
        cost = max(0.0, float(meta.get("cost_usd") or 0.0))
    except (TypeError, ValueError):
        cost = 0.0
    cost_known = bool(meta.get("cost_known", True))
    try:
        turns = max(int(meta.get("turn") or 0), int(meta.get("model_calls") or 0))
    except (TypeError, ValueError):
        turns = 0
    return round(cost, 6), cost_known, max(0, turns)


def _resolve_db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    return assistant_home._resolve_home_path() / "budget.sqlite"


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _trip_reason(used_cost: float, used_turns: int, used_runs: int, cfg: BudgetConfig) -> tuple[str, str]:
    if used_cost >= cfg.daily_max_cost_usd:
        return (
            "daily_max_cost_usd",
            f"Daily autonomous cost budget reached (${used_cost:.4f} / ${cfg.daily_max_cost_usd:.2f}).",
        )
    if used_turns >= cfg.daily_max_turns:
        return (
            "daily_max_turns",
            f"Daily autonomous turn budget reached ({used_turns} / {cfg.daily_max_turns} turns).",
        )
    if used_runs >= cfg.daily_max_runs:
        return (
            "daily_max_runs",
            f"Daily autonomous run budget reached ({used_runs} / {cfg.daily_max_runs} runs).",
        )
    return "", ""


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "day": row["day"],
        "kind": row["kind"],
        "source_id": row["source_id"],
        "title": row["title"],
        "status": row["status"],
        "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
        "cost_known": bool(row["cost_known"]),
        "turns": int(row["turns"] or 0),
        "worker_id": row["worker_id"],
        "session_id": row["session_id"],
        "error": row["error"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "started_iso": _format_ts(row["started_at"]),
        "finished_iso": _format_ts(row["finished_at"]),
    }


def _wind_down_state(used_cost: float, used_turns: int, used_runs: int, cfg: BudgetConfig) -> tuple[bool, str]:
    if used_cost >= cfg.daily_max_cost_usd or (
        cfg.daily_max_cost_usd > 0 and used_cost + 1e-9 >= cfg.daily_max_cost_usd * WIND_DOWN_RATIO
    ):
        return True, "daily_max_cost_usd"
    if used_turns >= cfg.daily_max_turns or (
        cfg.daily_max_turns > 0 and used_turns >= cfg.daily_max_turns * WIND_DOWN_RATIO
    ):
        return True, "daily_max_turns"
    if used_runs >= cfg.daily_max_runs or (
        cfg.daily_max_runs > 0 and used_runs >= cfg.daily_max_runs * WIND_DOWN_RATIO
    ):
        return True, "daily_max_runs"
    return False, ""


def _build_snapshot(
    *,
    exists: bool,
    target: Path,
    day: str,
    cfg: BudgetConfig,
    used_cost: float,
    used_turns: int,
    used_runs: int,
    blocked_runs: int,
    notified: bool,
    recent: list[dict[str, Any]],
) -> dict[str, Any]:
    tripped_by, reason = _trip_reason(used_cost, used_turns, used_runs, cfg)
    wind_down, wind_down_by = _wind_down_state(used_cost, used_turns, used_runs, cfg)
    if tripped_by:
        wind_down, wind_down_by = True, tripped_by
    return {
        "exists": exists,
        "db_path": str(target),
        "day": day,
        "daily_max_cost_usd": round(cfg.daily_max_cost_usd, 6),
        "daily_max_turns": cfg.daily_max_turns,
        "daily_max_runs": cfg.daily_max_runs,
        "cost_usd": round(used_cost, 6),
        "turns": used_turns,
        "runs": used_runs,
        "blocked_runs": blocked_runs,
        "remaining_cost_usd": max(0.0, round(cfg.daily_max_cost_usd - used_cost, 6)),
        "remaining_turns": max(0, cfg.daily_max_turns - used_turns),
        "remaining_runs": max(0, cfg.daily_max_runs - used_runs),
        "wind_down": bool(wind_down),
        "wind_down_by": wind_down_by,
        "tripped": bool(tripped_by),
        "tripped_by": tripped_by,
        "trip_reason": reason,
        "notice_sent_today": notified,
        "recent": recent,
    }


def readonly_status(
    db_path: Path | None = None,
    *,
    now_ts: float | None = None,
    recent_limit: int = 10,
    config: BudgetConfig | None = None,
) -> dict[str, Any]:
    """Strictly read-only daily autonomous budget snapshot (never creates budget.sqlite)."""
    target = _resolve_db_path(db_path)
    cfg = config if config is not None else load_budget_config(target.parent)
    day = _day_key(now_ts)
    if not target.is_file():
        return _build_snapshot(
            exists=False,
            target=target,
            day=day,
            cfg=cfg,
            used_cost=0.0,
            used_turns=0,
            used_runs=0,
            blocked_runs=0,
            notified=False,
            recent=[],
        )
    placeholders = ",".join("?" for _ in _COUNTED_STATUSES)
    cap = max(1, min(int(recent_limit), 100))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            agg = conn.execute(
                f"""
                SELECT COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COALESCE(SUM(turns), 0) AS turns,
                       COUNT(*) AS runs
                FROM autonomous_runs
                WHERE day = ? AND status IN ({placeholders})
                """,
                (day, *_COUNTED_STATUSES),
            ).fetchone()
            blocked = conn.execute(
                "SELECT COUNT(*) AS cnt FROM autonomous_runs WHERE day = ? AND status = 'budget_exceeded'",
                (day,),
            ).fetchone()
            notice = conn.execute("SELECT 1 FROM daily_notices WHERE day = ?", (day,)).fetchone()
            rows = conn.execute(
                "SELECT * FROM autonomous_runs WHERE day = ? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (day, cap),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return _build_snapshot(
            exists=False,
            target=target,
            day=day,
            cfg=cfg,
            used_cost=0.0,
            used_turns=0,
            used_runs=0,
            blocked_runs=0,
            notified=False,
            recent=[],
        )
    return _build_snapshot(
        exists=True,
        target=target,
        day=day,
        cfg=cfg,
        used_cost=float(agg["cost_usd"] or 0.0),
        used_turns=int(agg["turns"] or 0),
        used_runs=int(agg["runs"] or 0),
        blocked_runs=int(blocked["cnt"] or 0) if blocked else 0,
        notified=notice is not None,
        recent=[_row_to_dict(r) for r in rows],
    )


class BudgetTracker:
    """Thread-safe daily autonomous budget guard enforcing cost, turn, and run caps."""

    def __init__(self, db_path: Path | None = None, *, config: BudgetConfig | None = None) -> None:
        self._explicit_db_path = Path(db_path).expanduser() if db_path is not None else None
        self._explicit_config = config
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return _resolve_db_path(self._explicit_db_path)

    @property
    def config(self) -> BudgetConfig:
        if self._explicit_config is not None:
            return self._explicit_config
        return load_budget_config(self.db_path.parent)

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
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

    def _read_day_totals(self, conn: sqlite3.Connection, day: str) -> tuple[float, int, int, int, bool]:
        placeholders = ",".join("?" for _ in _COUNTED_STATUSES)
        agg = conn.execute(
            f"""
            SELECT COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                   COALESCE(SUM(turns), 0) AS turns,
                   COUNT(*) AS runs
            FROM autonomous_runs
            WHERE day = ? AND status IN ({placeholders})
            """,
            (day, *_COUNTED_STATUSES),
        ).fetchone()
        blocked = conn.execute(
            "SELECT COUNT(*) AS cnt FROM autonomous_runs WHERE day = ? AND status = 'budget_exceeded'",
            (day,),
        ).fetchone()
        notice = conn.execute("SELECT 1 FROM daily_notices WHERE day = ?", (day,)).fetchone()
        return (
            float(agg["cost_usd"] or 0.0),
            int(agg["turns"] or 0),
            int(agg["runs"] or 0),
            int(blocked["cnt"] or 0) if blocked else 0,
            notice is not None,
        )

    def try_acquire(
        self,
        *,
        kind: str,
        source_id: str = "",
        title: str = "",
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve one autonomous run slot or trip with deduplicated daily notice."""
        now = time.time() if now_ts is None else float(now_ts)
        day = _day_key(now)
        cfg = self.config
        run_id = f"bud-{uuid.uuid4().hex[:10]}"

        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                used_cost, used_turns, used_runs, blocked_runs, notified = self._read_day_totals(conn, day)
                tripped_by, reason = _trip_reason(used_cost, used_turns, used_runs, cfg)
                if tripped_by:
                    conn.execute(
                        """
                        INSERT INTO autonomous_runs (
                            id, day, kind, source_id, title, status,
                            cost_usd, cost_known, turns, error, started_at, finished_at
                        ) VALUES (?, ?, ?, ?, ?, 'budget_exceeded', 0.0, 1, 0, ?, ?, ?)
                        """,
                        (run_id, day, str(kind or "autonomous"), str(source_id or ""), str(title or ""),
                         reason, now, now),
                    )
                    should_notify = False
                    if not notified:
                        conn.execute(
                            """
                            INSERT INTO daily_notices (day, notified_at, reason, platform, chat_id)
                            VALUES (?, ?, ?, '', '')
                            """,
                            (day, now, reason),
                        )
                        should_notify = True
                        notified = True
                    conn.execute("COMMIT")
                    snap = _build_snapshot(
                        exists=True,
                        target=self.db_path,
                        day=day,
                        cfg=cfg,
                        used_cost=used_cost,
                        used_turns=used_turns,
                        used_runs=used_runs,
                        blocked_runs=blocked_runs + 1,
                        notified=notified,
                        recent=[],
                    )
                    return {
                        "allowed": False,
                        "run_id": run_id,
                        "day": day,
                        "reason": reason,
                        "tripped_by": tripped_by,
                        "should_notify": should_notify,
                        "status": snap,
                    }

                conn.execute(
                    """
                    INSERT INTO autonomous_runs (
                        id, day, kind, source_id, title, status,
                        cost_usd, cost_known, turns, started_at
                    ) VALUES (?, ?, ?, ?, ?, 'running', 0.0, 1, 0, ?)
                    """,
                    (run_id, day, str(kind or "autonomous"), str(source_id or ""), str(title or ""), now),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

        remaining_cost = max(0.0, round(cfg.daily_max_cost_usd - used_cost, 6))
        remaining_turns = max(1, cfg.daily_max_turns - used_turns)
        remaining_runs = max(0, cfg.daily_max_runs - (used_runs + 1))
        snap = _build_snapshot(
            exists=True,
            target=self.db_path,
            day=day,
            cfg=cfg,
            used_cost=used_cost,
            used_turns=used_turns,
            used_runs=used_runs + 1,
            blocked_runs=blocked_runs,
            notified=notified,
            recent=[],
        )
        return {
            "allowed": True,
            "run_id": run_id,
            "day": day,
            "remaining_cost_usd": remaining_cost,
            "remaining_turns": remaining_turns,
            "remaining_runs": remaining_runs,
            "status": snap,
        }

    def record_outcome(
        self,
        run_id: str,
        *,
        status: str,
        cost_usd: float = 0.0,
        cost_known: bool = True,
        turns: int = 0,
        worker_id: str = "",
        session_id: str = "",
        error: str = "",
        now_ts: float | None = None,
    ) -> None:
        if not run_id:
            return
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE autonomous_runs
                    SET status = ?,
                        cost_usd = ?,
                        cost_known = ?,
                        turns = ?,
                        worker_id = COALESCE(NULLIF(?, ''), worker_id),
                        session_id = COALESCE(NULLIF(?, ''), session_id),
                        error = ?,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(status or "completed"),
                        max(0.0, round(float(cost_usd or 0.0), 6)),
                        1 if cost_known else 0,
                        max(0, int(turns or 0)),
                        str(worker_id or ""),
                        str(session_id or ""),
                        str(error or "")[:600],
                        now,
                        str(run_id),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def record_notice_target(self, day: str, platform: str, chat_id: str) -> None:
        if not day:
            return
        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE daily_notices SET platform = ?, chat_id = ? WHERE day = ?",
                    (str(platform or ""), str(chat_id or ""), str(day)),
                )
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def status(self, now_ts: float | None = None, *, recent_limit: int = 10) -> dict[str, Any]:
        return readonly_status(self.db_path, now_ts=now_ts, recent_limit=recent_limit, config=self.config)
