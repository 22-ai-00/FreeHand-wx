"""Read-only zero-new-DB growth scorecard aggregating existing assistant SQLite stores and Git history."""
from __future__ import annotations

import contextlib
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import i18n


def _open_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _list_authored_skills(root: Path) -> list[str]:
    sdir = root / "skills"
    if not sdir.is_dir():
        return []
    return sorted(
        p.name for p in sdir.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "SKILL.md").is_file()
    )


def _list_authored_bins(root: Path) -> list[str]:
    bdir = root / "bin"
    if not bdir.is_dir():
        return []
    return sorted(p.name for p in bdir.iterdir() if p.is_file() and not p.name.startswith("."))


def _git_window_stats(root: Path, since_ts: float) -> dict[str, Any]:
    git_dir = root / ".git"
    if not git_dir.is_dir():
        return {"commits_in_window": 0, "total_commits": 0, "head_short": "", "reflog_vetoes": 0}
    home = assistant_home.AssistantHome(root)
    info = home.git_status_summary()
    commits_in_window = 0
    reflog_vetoes = 0
    try:
        log_proc = subprocess.run(
            ["git", "log", f"--since=@{int(since_ts)}", "--format=%H"],
            cwd=root,
            env=assistant_home._git_env(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if log_proc.returncode == 0:
            commits_in_window = len([ln for ln in log_proc.stdout.splitlines() if ln.strip()])
        ref_proc = subprocess.run(
            ["git", "reflog", "--date=unix", "--format=%gd%x1f%gs%x1f%ct"],
            cwd=root,
            env=assistant_home._git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if ref_proc.returncode == 0:
            gd_ts_re = re.compile(r"@\{(\d+(?:\.\d+)?)\}")
            for line in ref_proc.stdout.splitlines():
                parts = line.split("\x1f", 2)
                if len(parts) < 2:
                    continue
                gd_s, action = parts[0], parts[1]
                ct_s = parts[2] if len(parts) > 2 else ""
                m = gd_ts_re.search(gd_s)
                raw_ts = m.group(1) if m else ct_s
                try:
                    ts_val = float(raw_ts)
                except ValueError:
                    continue
                if ts_val >= since_ts and "reset: moving to head~1" in action.lower():
                    reflog_vetoes += 1
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "commits_in_window": commits_in_window,
        "total_commits": int(info.get("commits") or 0),
        "head_short": str(info.get("head_short") or ""),
        "reflog_vetoes": reflog_vetoes,
    }


def compute_learning_scorecard(
    *,
    days: int = 30,
    home_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute a strictly read-only growth scorecard over existing DBs and Git history."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    window_days = max(1, int(days))
    now = time.time() if now_ts is None else float(now_ts)
    since_ts = now - (window_days * 86400.0)

    skills = _list_authored_skills(root)
    bins = _list_authored_bins(root)
    skill_counts: dict[str, int] = {}
    bin_counts: dict[str, int] = {}
    turns_completed = 0
    estimated_tokens = 0
    user_veto_msgs = 0

    ep_db = root / "episodes.sqlite"
    if ep_db.is_file():
        skill_res = {s: re.compile(rf"(?:skills/){re.escape(s)}(?:/SKILL\.md|\b)") for s in skills}
        bin_res = {b: re.compile(rf"(?:^|[\s/'\"`]){re.escape(b)}(?:$|[\s'\"`;|&)])") for b in bins}
        try:
            with contextlib.closing(_open_ro(ep_db)) as conn:
                rows = conn.execute(
                    """
                    SELECT token_estimate, user_text, tool_summary
                    FROM episodes
                    WHERE timestamp >= ?
                    """,
                    (since_ts,),
                ).fetchall()
                for row in rows:
                    turns_completed += 1
                    estimated_tokens += int(row["token_estimate"] or 0)
                    utext = str(row["user_text"] or "").strip().lower()
                    if utext == "/veto" or utext.startswith("/veto "):
                        user_veto_msgs += 1
                    tsum = str(row["tool_summary"] or "")
                    if tsum:
                        for sname, pat in skill_res.items():
                            hits = len(pat.findall(tsum))
                            if hits:
                                skill_counts[sname] = skill_counts.get(sname, 0) + hits
                        for bname, pat in bin_res.items():
                            hits = len(pat.findall(tsum))
                            if hits:
                                bin_counts[bname] = bin_counts.get(bname, 0) + hits
        except (sqlite3.Error, OSError):
            pass

    wk_total = wk_completed = wk_failed = wk_canceled = 0
    wk_db = root / "workers.sqlite"
    if wk_db.is_file():
        try:
            with contextlib.closing(_open_ro(wk_db)) as conn:
                rows = conn.execute(
                    "SELECT status FROM workers WHERE created_at >= ?",
                    (since_ts,),
                ).fetchall()
                for row in rows:
                    wk_total += 1
                    st = str(row["status"] or "")
                    if st in ("completed", "done"):
                        wk_completed += 1
                    elif st == "canceled":
                        wk_canceled += 1
                    elif st in ("error", "failed", "stopped_max_turns", "stopped_max_cost",
                                "stopped_usage_limit", "stopped_refusal"):
                        wk_failed += 1
        except (sqlite3.Error, OSError):
            pass
    wk_terminal = wk_completed + wk_failed + wk_canceled
    wk_completion_rate = round((wk_completed / wk_terminal) * 100.0, 1) if wk_terminal else 0.0
    wk_failure_rate = round((wk_failed / wk_terminal) * 100.0, 1) if wk_terminal else 0.0

    auto_runs = auto_turns = 0
    auto_cost = 0.0
    bud_db = root / "budget.sqlite"
    if bud_db.is_file():
        try:
            with contextlib.closing(_open_ro(bud_db)) as conn:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS runs, COALESCE(SUM(cost_usd), 0.0) AS cost,
                           COALESCE(SUM(turns), 0) AS turns
                    FROM autonomous_runs
                    WHERE started_at >= ?
                    """,
                    (since_ts,),
                ).fetchone()
                if row is not None:
                    auto_runs = int(row["runs"] or 0)
                    auto_cost = round(float(row["cost"] or 0.0), 4)
                    auto_turns = int(row["turns"] or 0)
        except (sqlite3.Error, OSError):
            pass
    bud_today = budget_mod.readonly_status(bud_db, now_ts=now)
    cost_cap = float(bud_today.get("daily_max_cost_usd") or 0.0)
    turns_cap = int(bud_today.get("daily_max_turns") or 0)
    runs_cap = int(bud_today.get("daily_max_runs") or 0)
    util_pct = round(
        max(
            (float(bud_today.get("cost_usd") or 0.0) / cost_cap * 100.0) if cost_cap > 0 else 0.0,
            (int(bud_today.get("turns") or 0) / turns_cap * 100.0) if turns_cap > 0 else 0.0,
            (int(bud_today.get("runs") or 0) / runs_cap * 100.0) if runs_cap > 0 else 0.0,
        ),
        1,
    )

    ideas_counts = {"open": 0, "exploring": 0, "done": 0, "dismissed": 0}
    ideas_updated = 0
    ideas_db = root / "ideas.sqlite"
    if ideas_db.is_file():
        try:
            with contextlib.closing(_open_ro(ideas_db)) as conn:
                for row in conn.execute("SELECT status, updated_at FROM ideas").fetchall():
                    st = str(row["status"] or "")
                    if st in ideas_counts:
                        ideas_counts[st] += 1
                    if float(row["updated_at"] or 0.0) >= since_ts:
                        ideas_updated += 1
        except (sqlite3.Error, OSError):
            pass

    rsi_counts = {"promoted": 0, "rejected": 0, "rolled_back": 0, "awaiting_confirm": 0, "failed": 0}
    rsi_db = root / "rsi.sqlite"
    if rsi_db.is_file():
        try:
            with contextlib.closing(_open_ro(rsi_db)) as conn:
                rows = conn.execute(
                    "SELECT status FROM experiments WHERE created_at >= ?",
                    (since_ts,),
                ).fetchall()
                for row in rows:
                    st = str(row["status"] or "")
                    if st in rsi_counts:
                        rsi_counts[st] += 1
        except (sqlite3.Error, OSError):
            pass

    git_stats = _git_window_stats(root, since_ts)
    veto_count = max(int(git_stats["reflog_vetoes"]), user_veto_msgs)

    return {
        "window_days": window_days,
        "home": str(root),
        "episodes": {
            "turns_completed": turns_completed,
            "estimated_tokens": estimated_tokens,
            "skills_invocations_total": sum(skill_counts.values()),
            "skills_invocations": dict(sorted(skill_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "bin_invocations_total": sum(bin_counts.values()),
            "bin_invocations": dict(sorted(bin_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        "veto": {
            "veto_count": veto_count,
            "veto_code_count": rsi_counts["rolled_back"],
        },
        "workers": {
            "total": wk_total,
            "completed": wk_completed,
            "failed": wk_failed,
            "canceled": wk_canceled,
            "completion_rate": wk_completion_rate,
            "failure_rate": wk_failure_rate,
        },
        "budget": {
            "autonomous_runs": auto_runs,
            "autonomous_cost_usd": auto_cost,
            "autonomous_turns": auto_turns,
            "today_utilization_pct": util_pct,
        },
        "ideas": {**ideas_counts, "updated_in_window": ideas_updated},
        "rsi": rsi_counts,
        "git": {
            "commits_in_window": git_stats["commits_in_window"],
            "total_commits": git_stats["total_commits"],
            "head_short": git_stats["head_short"],
        },
    }


def format_learning_scorecard(report: dict[str, Any], *, lang: str | None = None) -> str:
    """Format a growth scorecard dict as compact readable Markdown in Chinese or English."""
    home = Path(report["home"]) if lang is None and report.get("home") else None
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home)
    ep = report.get("episodes") or {}
    vt = report.get("veto") or {}
    wk = report.get("workers") or {}
    bd = report.get("budget") or {}
    id_info = report.get("ideas") or {}
    rs = report.get("rsi") or {}
    gt = report.get("git") or {}
    days = report.get("window_days", 30)
    auto_cost = float(bd.get("autonomous_cost_usd") or 0.0)
    if eff_lang == "zh":
        lines = [
            f"成长分报告（近 {days} 天）：",
            f"- 完成对话轮次：{ep.get('turns_completed', 0)}（约 {ep.get('estimated_tokens', 0)} tokens）",
            f"- 撤回记录：`/veto`={vt.get('veto_count', 0)}，`/veto-code`={vt.get('veto_code_count', 0)}",
            f"- 后台 Worker：{wk.get('completed', 0)}/{wk.get('total', 0)} 已完成"
            f"（完成率 {wk.get('completion_rate', 0.0)}%，失败率 {wk.get('failure_rate', 0.0)}%）",
            f"- 自造工具使用：skills={ep.get('skills_invocations_total', 0)}，"
            f"bin={ep.get('bin_invocations_total', 0)}",
            f"- 自主预算：{bd.get('autonomous_runs', 0)} 次，"
            f"${auto_cost:.4f}，{bd.get('autonomous_turns', 0)} 轮"
            f"（今日占用 {bd.get('today_utilization_pct', 0.0)}%）",
            f"- 灵感池：{id_info.get('open', 0)} 待探索，{id_info.get('exploring', 0)} 探索中，"
            f"{id_info.get('done', 0)} 已完成（窗口内更新 {id_info.get('updated_in_window', 0)}）",
            f"- 代码级自进化 (RSI)：{rs.get('promoted', 0)} 已发布，{rs.get('rejected', 0)} 已拒绝，"
            f"{rs.get('rolled_back', 0)} 已回滚，{rs.get('awaiting_confirm', 0)} 待确认",
            f"- Git 快照：窗口内 {gt.get('commits_in_window', 0)} 次（累计 {gt.get('total_commits', 0)} 次）",
        ]
        return "\n".join(lines)
    lines = [
        f"Growth Scorecard (last {days}d):",
        f"- Turns completed: {ep.get('turns_completed', 0)} (~{ep.get('estimated_tokens', 0)} tokens)",
        f"- Vetoes: `/veto`={vt.get('veto_count', 0)}, `/veto-code`={vt.get('veto_code_count', 0)}",
        f"- Workers: {wk.get('completed', 0)}/{wk.get('total', 0)} done "
        f"({wk.get('completion_rate', 0.0)}% completion, {wk.get('failure_rate', 0.0)}% failure)",
        f"- Self-authored tools used: skills={ep.get('skills_invocations_total', 0)}, "
        f"bin={ep.get('bin_invocations_total', 0)}",
        f"- Autonomous budget: {bd.get('autonomous_runs', 0)} runs, "
        f"${auto_cost:.4f}, "
        f"{bd.get('autonomous_turns', 0)} turns (today {bd.get('today_utilization_pct', 0.0)}%)",
        f"- Ideas: {id_info.get('open', 0)} open, {id_info.get('exploring', 0)} exploring, "
        f"{id_info.get('done', 0)} done ({id_info.get('updated_in_window', 0)} updated)",
        f"- RSI: {rs.get('promoted', 0)} promoted, {rs.get('rejected', 0)} rejected, "
        f"{rs.get('rolled_back', 0)} rolled back, {rs.get('awaiting_confirm', 0)} awaiting",
        f"- Git snapshots: {gt.get('commits_in_window', 0)} in window ({gt.get('total_commits', 0)} total)",
    ]
    return "\n".join(lines)


__all__ = ["compute_learning_scorecard", "format_learning_scorecard"]
