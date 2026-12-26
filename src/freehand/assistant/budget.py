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
from freehand.assistant import i18n

DEFAULT_DAILY_MAX_COST_USD = 2.0
DEFAULT_DAILY_MAX_TURNS = 80
DEFAULT_DAILY_MAX_RUNS = 30
WIND_DOWN_RATIO = 0.85
UNLIMITED_TOKENS = frozenset({"unlimited", "none", "off", "inf", "infinity", "∞", "no-limit", "nolimit"})
_UNSET: Any = object()

_COUNTED_STATUSES = ("running", "completed", "failed", "canceled", "interrupted")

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
    daily_max_cost_usd: float | None = DEFAULT_DAILY_MAX_COST_USD
    daily_max_turns: int | None = DEFAULT_DAILY_MAX_TURNS
    daily_max_runs: int | None = DEFAULT_DAILY_MAX_RUNS

    @property
    def is_all_unlimited(self) -> bool:
        return (
            self.daily_max_cost_usd is None
            and self.daily_max_turns is None
            and self.daily_max_runs is None
        )


def parse_budget_float(raw: Any) -> float | None:
    """Parse a cost limit into non-negative float or None (unlimited). Raises ValueError on bad input."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Invalid cost limit: {raw!r}")
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if not cleaned:
            raise ValueError("Cost limit cannot be empty.")
        if cleaned in UNLIMITED_TOKENS:
            return None
        if cleaned.startswith("$"):
            cleaned = cleaned[1:].strip()
            if not cleaned:
                raise ValueError(f"Invalid cost limit: {raw!r}")
        try:
            val = float(cleaned)
        except ValueError:
            raise ValueError(f"Invalid cost limit: {raw!r}") from None
    elif isinstance(raw, (int, float)):
        val = float(raw)
    else:
        raise ValueError(f"Invalid cost limit: {raw!r}")
    if math.isnan(val):
        raise ValueError(f"Invalid cost limit: {raw!r}")
    if math.isinf(val) or val < 0.0:
        return None
    return val


def parse_budget_int(raw: Any) -> int | None:
    """Parse a turn/run limit into non-negative int or None (unlimited). Raises ValueError on bad input."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Invalid integer limit: {raw!r}")
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if not cleaned:
            raise ValueError("Limit cannot be empty.")
        if cleaned in UNLIMITED_TOKENS:
            return None
        try:
            val = int(cleaned)
        except ValueError:
            raise ValueError(f"Invalid integer limit: {raw!r}") from None
        return None if val < 0 else val
    if isinstance(raw, float):
        if math.isnan(raw):
            raise ValueError(f"Invalid integer limit: {raw!r}")
        if math.isinf(raw) or raw < 0.0:
            return None
        if raw.is_integer():
            return int(raw)
        raise ValueError(f"Invalid integer limit: {raw!r}")
    if isinstance(raw, int):
        return None if raw < 0 else raw
    raise ValueError(f"Invalid integer limit: {raw!r}")


def _parse_limit_float(raw: Any, default: float | None) -> float | None:
    try:
        return parse_budget_float(raw)
    except ValueError:
        return default


def _parse_limit_int(raw: Any, default: int | None) -> int | None:
    try:
        return parse_budget_int(raw)
    except ValueError:
        return default


def format_limit_cost(limit: float | None, *, lang: str | None = None) -> str:
    return i18n.tr("无限制", "unlimited", lang=lang) if limit is None else f"${float(limit):.2f}"


def format_limit_int(limit: int | None, *, lang: str | None = None) -> str:
    return i18n.tr("无限制", "unlimited", lang=lang) if limit is None else str(int(limit))


def format_summary(snap: dict[str, Any], *, compact: bool = False, lang: str | None = None) -> str:
    """Render an autonomous budget snapshot cleanly in Chinese or English."""
    home = Path(snap["db_path"]).parent if lang is None and snap.get("db_path") else None
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home)
    if snap.get("tripped"):
        flag = i18n.tr(" [已熔断]", " [TRIPPED]", lang=eff_lang)
    elif snap.get("wind_down"):
        flag = i18n.tr(" [即将达限]", " [WIND-DOWN]", lang=eff_lang)
    elif snap.get("unlimited"):
        flag = i18n.tr(" [无限制]", " [UNLIMITED]", lang=eff_lang)
    else:
        flag = ""
    cost_used = float(snap.get("cost_usd") or 0.0)
    cost_lim = snap.get("daily_max_cost_usd")
    turns_used = snap.get("turns", 0)
    turns_lim = snap.get("daily_max_turns")
    runs_used = snap.get("runs", 0)
    runs_lim = snap.get("daily_max_runs")
    cost_lim_s = format_limit_cost(cost_lim, lang=eff_lang)
    turns_lim_s = format_limit_int(turns_lim, lang=eff_lang)
    runs_lim_s = format_limit_int(runs_lim, lang=eff_lang)
    if compact:
        if eff_lang == "zh":
            return (
                f"${cost_used:.2f}/{cost_lim_s}，"
                f"{turns_used}/{turns_lim_s} 轮，"
                f"{runs_used}/{runs_lim_s} 次{flag}"
            )
        return (
            f"${cost_used:.2f}/{cost_lim_s}, "
            f"{turns_used}/{turns_lim_s} turns, "
            f"{runs_used}/{runs_lim_s} runs{flag}"
        )
    day = snap.get("day") or i18n.tr("今日", "today", lang=eff_lang)
    blocked = snap.get("blocked_runs", 0)
    if eff_lang == "zh":
        return (
            f"每日自主预算（{day}）{flag}：\n"
            f"- 费用：${cost_used:.4f} / {cost_lim_s}\n"
            f"- 轮次：{turns_used} / {turns_lim_s}\n"
            f"- 运行次数：{runs_used} / {runs_lim_s}（已拦截：{blocked}）"
        )
    return (
        f"Autonomous budget ({day}){flag}:\n"
        f"- Cost: ${cost_used:.4f} / {cost_lim_s}\n"
        f"- Turns: {turns_used} / {turns_lim_s}\n"
        f"- Runs: {runs_used} / {runs_lim_s} (blocked: {blocked})"
    )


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

    all_unlimited = raw.get("unlimited") is True
    cost_limit: float | None = None if all_unlimited else DEFAULT_DAILY_MAX_COST_USD
    turn_limit: int | None = None if all_unlimited else DEFAULT_DAILY_MAX_TURNS
    run_limit: int | None = None if all_unlimited else DEFAULT_DAILY_MAX_RUNS

    if "daily_max_cost_usd" in raw:
        cost_limit = _parse_limit_float(raw.get("daily_max_cost_usd"), cost_limit)
    if "daily_max_turns" in raw:
        turn_limit = _parse_limit_int(raw.get("daily_max_turns"), turn_limit)
    if "daily_max_runs" in raw:
        run_limit = _parse_limit_int(raw.get("daily_max_runs"), run_limit)

    env_cost = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD")
    if env_cost is not None and env_cost.strip() != "":
        cost_limit = _parse_limit_float(env_cost.strip(), cost_limit)
    env_turns = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS")
    if env_turns is not None and env_turns.strip() != "":
        turn_limit = _parse_limit_int(env_turns.strip(), turn_limit)
    env_runs = os.environ.get("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS")
    if env_runs is not None and env_runs.strip() != "":
        run_limit = _parse_limit_int(env_runs.strip(), run_limit)

    return BudgetConfig(
        daily_max_cost_usd=cost_limit,
        daily_max_turns=turn_limit,
        daily_max_runs=run_limit,
    )


def update_budget_config(
    *,
    unlimited: bool | None = None,
    reset_defaults: bool = False,
    daily_max_cost_usd: Any = _UNSET,
    daily_max_turns: Any = _UNSET,
    daily_max_runs: Any = _UNSET,
    home_root: Path | None = None,
) -> BudgetConfig:
    """Atomically update assistant.json['autonomous_budget'] preserving all other keys."""
    has_axis = (
        daily_max_cost_usd is not _UNSET
        or daily_max_turns is not _UNSET
        or daily_max_runs is not _UNSET
    )
    parsed_cost = _UNSET if daily_max_cost_usd is _UNSET else parse_budget_float(daily_max_cost_usd)
    parsed_turns = _UNSET if daily_max_turns is _UNSET else parse_budget_int(daily_max_turns)
    parsed_runs = _UNSET if daily_max_runs is _UNSET else parse_budget_int(daily_max_runs)

    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    target = root / "assistant.json"
    with assistant_home._LOCK:
        data = assistant_home._read_json(target)
        if reset_defaults:
            new_cfg: dict[str, Any] = {
                "unlimited": False,
                "daily_max_cost_usd": DEFAULT_DAILY_MAX_COST_USD,
                "daily_max_turns": DEFAULT_DAILY_MAX_TURNS,
                "daily_max_runs": DEFAULT_DAILY_MAX_RUNS,
            }
        elif unlimited is True and not has_axis:
            new_cfg = {
                "unlimited": True,
                "daily_max_cost_usd": None,
                "daily_max_turns": None,
                "daily_max_runs": None,
            }
        else:
            raw = data.get("autonomous_budget") if isinstance(data.get("autonomous_budget"), dict) else {}
            base_unlim = (unlimited is True) or (unlimited is None and raw.get("unlimited") is True)
            cost_val: float | None = None if base_unlim else DEFAULT_DAILY_MAX_COST_USD
            turn_val: int | None = None if base_unlim else DEFAULT_DAILY_MAX_TURNS
            run_val: int | None = None if base_unlim else DEFAULT_DAILY_MAX_RUNS
            if "daily_max_cost_usd" in raw:
                cost_val = _parse_limit_float(raw.get("daily_max_cost_usd"), cost_val)
            if "daily_max_turns" in raw:
                turn_val = _parse_limit_int(raw.get("daily_max_turns"), turn_val)
            if "daily_max_runs" in raw:
                run_val = _parse_limit_int(raw.get("daily_max_runs"), run_val)
            if parsed_cost is not _UNSET:
                cost_val = parsed_cost
            if parsed_turns is not _UNSET:
                turn_val = parsed_turns
            if parsed_runs is not _UNSET:
                run_val = parsed_runs
            new_cfg = {
                "unlimited": cost_val is None and turn_val is None and run_val is None,
                "daily_max_cost_usd": cost_val,
                "daily_max_turns": turn_val,
                "daily_max_runs": run_val,
            }
        data["autonomous_budget"] = new_cfg
        data["updated"] = time.time()
        assistant_home.atomic_write_json(target, data, mode=0o600)
    return load_budget_config(root)


def model_has_known_pricing(cfg: dict[str, Any] | None) -> bool:
    """True when FreeHand's native runtime can compute USD cost for cfg['model']."""
    if not isinstance(cfg, dict):
        return False
    from freehand.runtime.agent import PRICING, base_model, cached_pricing

    model = str(cfg.get("model") or "")
    return bool(cfg.get("pricing_per_token") or PRICING.get(base_model(model)) or cached_pricing(model))


def per_run_limits(
    remaining_cost_usd: float | None,
    remaining_turns: int | None,
    *,
    requested_max_turns: int | None = None,
    requested_max_cost_usd: float | None = None,
    session_cfg: dict[str, Any] | None = None,
) -> tuple[int | None, float | None]:
    """Compute per-run (max_turns, max_cost_usd) safe for priced, unpriced, and unlimited endpoints."""
    if remaining_turns is None:
        eff_turns: int | None = max(1, int(requested_max_turns)) if requested_max_turns is not None else None
    else:
        rem_turns = max(1, int(remaining_turns))
        eff_turns = max(1, min(int(requested_max_turns), rem_turns)) if requested_max_turns is not None else rem_turns

    if remaining_cost_usd is None:
        eff_cost: float | None = (
            round(float(requested_max_cost_usd), 6) if requested_max_cost_usd is not None else None
        )
    else:
        rem_cost = float(remaining_cost_usd)
        if requested_max_cost_usd is not None:
            req_cost = float(requested_max_cost_usd)
            eff_cost = round(min(req_cost, rem_cost), 6) if rem_cost > 0 else round(req_cost, 6)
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


def _trip_reason(
    used_cost: float,
    used_turns: int,
    used_runs: int,
    cfg: BudgetConfig,
    *,
    home: Path | None = None,
) -> tuple[str, str]:
    if cfg.daily_max_cost_usd is not None and used_cost >= cfg.daily_max_cost_usd:
        return (
            "daily_max_cost_usd",
            i18n.tr(
                f"已达每日自主费用上限（${used_cost:.4f} / ${cfg.daily_max_cost_usd:.2f}）。",
                f"Daily autonomous cost budget reached (${used_cost:.4f} / ${cfg.daily_max_cost_usd:.2f}).",
                home=home,
            ),
        )
    if cfg.daily_max_turns is not None and used_turns >= cfg.daily_max_turns:
        return (
            "daily_max_turns",
            i18n.tr(
                f"已达每日自主轮次上限（{used_turns} / {cfg.daily_max_turns} 轮）。",
                f"Daily autonomous turn budget reached ({used_turns} / {cfg.daily_max_turns} turns).",
                home=home,
            ),
        )
    if cfg.daily_max_runs is not None and used_runs >= cfg.daily_max_runs:
        return (
            "daily_max_runs",
            i18n.tr(
                f"已达每日自主运行次数上限（{used_runs} / {cfg.daily_max_runs} 次）。",
                f"Daily autonomous run budget reached ({used_runs} / {cfg.daily_max_runs} runs).",
                home=home,
            ),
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
    if cfg.daily_max_cost_usd is not None and (
        used_cost >= cfg.daily_max_cost_usd
        or (cfg.daily_max_cost_usd > 0 and used_cost + 1e-9 >= cfg.daily_max_cost_usd * WIND_DOWN_RATIO)
    ):
        return True, "daily_max_cost_usd"
    if cfg.daily_max_turns is not None and (
        used_turns >= cfg.daily_max_turns
        or (cfg.daily_max_turns > 0 and used_turns >= cfg.daily_max_turns * WIND_DOWN_RATIO)
    ):
        return True, "daily_max_turns"
    if cfg.daily_max_runs is not None and (
        used_runs >= cfg.daily_max_runs
        or (cfg.daily_max_runs > 0 and used_runs >= cfg.daily_max_runs * WIND_DOWN_RATIO)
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
    tripped_by, reason = _trip_reason(used_cost, used_turns, used_runs, cfg, home=target.parent)
    wind_down, wind_down_by = _wind_down_state(used_cost, used_turns, used_runs, cfg)
    if tripped_by:
        wind_down, wind_down_by = True, tripped_by
    return {
        "exists": exists,
        "db_path": str(target),
        "day": day,
        "unlimited": cfg.is_all_unlimited,
        "daily_max_cost_usd": None if cfg.daily_max_cost_usd is None else round(cfg.daily_max_cost_usd, 6),
        "daily_max_turns": cfg.daily_max_turns,
        "daily_max_runs": cfg.daily_max_runs,
        "cost_usd": round(used_cost, 6),
        "turns": used_turns,
        "runs": used_runs,
        "blocked_runs": blocked_runs,
        "remaining_cost_usd": (
            None if cfg.daily_max_cost_usd is None else max(0.0, round(cfg.daily_max_cost_usd - used_cost, 6))
        ),
        "remaining_turns": None if cfg.daily_max_turns is None else max(0, cfg.daily_max_turns - used_turns),
        "remaining_runs": None if cfg.daily_max_runs is None else max(0, cfg.daily_max_runs - used_runs),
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
                tripped_by, reason = _trip_reason(used_cost, used_turns, used_runs, cfg, home=self.db_path.parent)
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

        remaining_cost: float | None = (
            None if cfg.daily_max_cost_usd is None else max(0.0, round(cfg.daily_max_cost_usd - used_cost, 6))
        )
        remaining_turns: int | None = (
            None if cfg.daily_max_turns is None else max(1, cfg.daily_max_turns - used_turns)
        )
        remaining_runs: int | None = (
            None if cfg.daily_max_runs is None else max(0, cfg.daily_max_runs - (used_runs + 1))
        )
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

    def attach_worker(self, run_id: str, *, worker_id: str = "", session_id: str = "") -> bool:
        """Persist worker_id/session_id onto an active 'running' autonomous run before reconciliation."""
        clean_run = str(run_id or "").strip()
        clean_wid = str(worker_id or "").strip()
        clean_sid = str(session_id or "").strip()
        if not clean_run or (not clean_wid and not clean_sid) or not self.db_path.is_file():
            return False
        with self._lock, contextlib.closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE autonomous_runs
                    SET worker_id = COALESCE(NULLIF(?, ''), worker_id),
                        session_id = COALESCE(NULLIF(?, ''), session_id)
                    WHERE id = ? AND status = 'running'
                    """,
                    (clean_wid, clean_sid, clean_run),
                )
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def reconcile_on_startup(
        self,
        *,
        workers_db_path: Path | None = None,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        """Reconcile stale 'running' rows in autonomous_runs left behind by a prior daemon crash/restart."""
        target = self.db_path
        if not target.is_file():
            return {"reconciled": 0, "skipped_active": 0}
        active_workers: set[str] = set()
        w_db = (
            Path(workers_db_path).expanduser()
            if workers_db_path is not None
            else (target.parent / "workers.sqlite")
        )
        if w_db.is_file():
            with contextlib.suppress(sqlite3.Error, OSError):
                with contextlib.closing(_open_readonly(w_db)) as wconn:
                    for wrow in wconn.execute(
                        "SELECT id FROM workers WHERE status IN ('queued', 'running')"
                    ).fetchall():
                        active_workers.add(str(wrow["id"]))

        now = time.time() if now_ts is None else float(now_ts)
        reconciled = 0
        skipped_active = 0
        with self._lock, contextlib.closing(self._connect()) as conn:
            stale = conn.execute(
                "SELECT id, worker_id, session_id, cost_usd, cost_known, turns "
                "FROM autonomous_runs WHERE status = 'running'"
            ).fetchall()
            if not stale:
                return {"reconciled": 0, "skipped_active": 0}
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row in stale:
                    wid = str(row["worker_id"] or "")
                    if wid and wid in active_workers:
                        skipped_active += 1
                        continue
                    sid = str(row["session_id"] or "")
                    cost_usd = float(row["cost_usd"] or 0.0)
                    cost_known = bool(row["cost_known"])
                    turns = int(row["turns"] or 0)
                    if sid:
                        with contextlib.suppress(Exception):
                            from freehand import session as _session
                            sdir = _session.sessions_dir() / sid
                            if sdir.is_dir():
                                cost_usd, cost_known, turns = session_usage(sdir)
                    conn.execute(
                        """
                        UPDATE autonomous_runs
                        SET status = 'interrupted',
                            cost_usd = ?,
                            cost_known = ?,
                            turns = ?,
                            error = CASE WHEN error = '' THEN 'Run interrupted by daemon restart.' ELSE error END,
                            finished_at = COALESCE(finished_at, ?)
                        WHERE id = ? AND status = 'running'
                        """,
                        (
                            max(0.0, round(cost_usd, 6)),
                            1 if cost_known else 0,
                            max(0, turns),
                            now,
                            row["id"],
                        ),
                    )
                    reconciled += 1
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
        return {"reconciled": reconciled, "skipped_active": skipped_active}

    def status(self, now_ts: float | None = None, *, recent_limit: int = 10) -> dict[str, Any]:
        return readonly_status(self.db_path, now_ts=now_ts, recent_limit=recent_limit, config=self.config)
