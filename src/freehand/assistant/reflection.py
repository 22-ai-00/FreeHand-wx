"""Periodic reflection loop (light, daily, weekly) with idempotent cursors and Git /veto safety."""
from __future__ import annotations

import contextlib
import datetime as _dt
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from freehand import session
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import i18n
from freehand.assistant import ideas as ideas_mod
from freehand.runtime.agent import Agent

VALID_TIERS = ("light", "daily", "weekly")
MAX_LIGHT_EPISODES = 25
MAX_DAILY_EPISODES = 40
MAX_DAILY_WORKERS = 20
MAX_WEEKLY_JOURNALS = 7
MAX_WEEKLY_IDEAS = 25
DEFAULT_REFLECTION_MAX_TURNS = 24
DEFAULT_TIER_MAX_TURNS: dict[str, int] = {
    "light": DEFAULT_REFLECTION_MAX_TURNS,
    "daily": 40,
    "weekly": 48,
}
_REFLECTION_STATE_LOCK = threading.RLock()


def default_max_turns_for_tier(tier: str, *, home_root: Path | None = None) -> int:
    clean_tier = str(tier or "").strip().lower()
    base = int(DEFAULT_TIER_MAX_TURNS.get(clean_tier, DEFAULT_REFLECTION_MAX_TURNS))
    cfg_root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    meta = assistant_home._read_json(cfg_root / "assistant.json")
    refl_cfg = meta.get("reflection") if isinstance(meta, dict) else None
    if isinstance(refl_cfg, dict):
        mt_cfg = refl_cfg.get("max_turns")
        if isinstance(mt_cfg, dict):
            raw_override = mt_cfg.get(clean_tier)
            if not isinstance(raw_override, bool) and raw_override is not None:
                try:
                    val = int(raw_override)
                    if val >= 1:
                        return val
                except (TypeError, ValueError):
                    pass
    return base


def _default_state() -> dict[str, Any]:
    return {
        "light": {"last_episode_id": 0, "last_run_ts": None, "runs": 0},
        "daily": {"last_date": "", "last_run_ts": None, "runs": 0},
        "weekly": {"last_week": "", "last_run_ts": None, "runs": 0},
    }


def _state_path(home_root: Path | None = None) -> Path:
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    return root / "reflection.json"


def load_reflection_state(home_root: Path | None = None) -> dict[str, Any]:
    base = _default_state()
    raw = assistant_home._read_json(_state_path(home_root))
    for tier in VALID_TIERS:
        if isinstance(raw.get(tier), dict):
            base[tier] = {**base[tier], **raw[tier]}
    return base


def save_reflection_state(home_root: Path | None, state: dict[str, Any]) -> None:
    with _REFLECTION_STATE_LOCK:
        assistant_home.atomic_write_json(_state_path(home_root), state, mode=0o600)


def _update_reflection_cursor(
    home_root: Path | None,
    tier: str,
    ctx: dict[str, Any],
    now_ts: float,
) -> dict[str, Any]:
    with _REFLECTION_STATE_LOCK:
        latest = load_reflection_state(home_root)
        merged = _advance_cursor(tier, latest, ctx, now_ts)
        assistant_home.atomic_write_json(_state_path(home_root), merged, mode=0o600)
        return dict(merged[tier])


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _collect_episodes_since_id(db_path: Path, last_episode_id: int, *, limit: int) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(_open_readonly(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, epoch_id, turn_index, timestamp, source,
                       user_text, assistant_text, tool_summary
                FROM episodes
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(last_episode_id), int(limit)),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [dict(r) for r in rows]


def _collect_episodes_since_ts(db_path: Path, since_ts: float, *, limit: int) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(_open_readonly(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, epoch_id, turn_index, timestamp, source,
                       user_text, assistant_text, tool_summary
                FROM episodes
                WHERE timestamp >= ?
                ORDER BY timestamp ASC, id ASC
                LIMIT ?
                """,
                (float(since_ts), int(limit)),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [dict(r) for r in rows]


def _collect_workers_since_ts(db_path: Path, since_ts: float, *, limit: int) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(_open_readonly(db_path)) as conn:
            rows = conn.execute(
                """
                SELECT id, title, status, result_summary, error, finished_at
                FROM workers
                WHERE finished_at IS NOT NULL AND finished_at >= ?
                ORDER BY finished_at ASC
                LIMIT ?
                """,
                (float(since_ts), int(limit)),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [dict(r) for r in rows]


def _collect_recent_journals(journal_dir: Path, today: _dt.date, *, days: int = 7) -> list[dict[str, Any]]:
    if not journal_dir.is_dir():
        return []
    cutoff = today - _dt.timedelta(days=max(0, days - 1))
    found: list[dict[str, Any]] = []
    for path in sorted(journal_dir.glob("*.md")):
        try:
            d = _dt.date.fromisoformat(path.stem)
        except ValueError:
            continue
        if cutoff <= d <= today:
            try:
                content = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if content:
                found.append({"date": path.stem, "path": str(path), "content": content[:4000]})
    return found[-MAX_WEEKLY_JOURNALS:]


def _clip(text: str, limit: int = 400) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _format_episodes(episodes: list[dict[str, Any]], *, lang: str = "zh") -> str:
    if not episodes:
        return "（无）" if lang == "zh" else "(none)"
    blocks: list[str] = []
    for ep in episodes:
        lines = [f"- Episode #{ep['id']} (session={ep['session_id']}, ep{ep['epoch_id']}, t{ep['turn_index']})"]
        if ep.get("user_text"):
            lines.append(f"  user: {_clip(ep['user_text'], 350)}")
        if ep.get("assistant_text"):
            lines.append(f"  assistant: {_clip(ep['assistant_text'], 350)}")
        if ep.get("tool_summary"):
            lines.append(f"  tools: {_clip(ep['tool_summary'], 220)}")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def _format_workers(workers: list[dict[str, Any]], *, lang: str = "zh") -> str:
    if not workers:
        return "（无）" if lang == "zh" else "(none)"
    lines: list[str] = []
    for w in workers:
        detail = _clip(w.get("result_summary") or w.get("error") or "", 260)
        lines.append(f"- Worker `{w['id']}` [{w['status']}] {w['title']}" + (f" — {detail}" if detail else ""))
    return "\n".join(lines)


def _collect_context(tier: str, home: assistant_home.AssistantHome, state: dict[str, Any], now_ts: float) -> dict:
    local_dt = _dt.datetime.fromtimestamp(now_ts)
    today = local_dt.date()
    day_start_ts = _dt.datetime.combine(today, _dt.time.min).timestamp()
    week_key = f"{today.isocalendar().year}-W{today.isocalendar().week:02d}"

    if tier == "light":
        last_ep = int((state.get("light") or {}).get("last_episode_id") or 0)
        eps = _collect_episodes_since_id(home.episodes_db_path, last_ep, limit=MAX_LIGHT_EPISODES)
        max_ep = max((int(e["id"]) for e in eps), default=last_ep)
        return {
            "date": today.isoformat(),
            "week": week_key,
            "episodes": eps,
            "max_episode_id": max_ep,
            "workers": [],
            "journals": [],
            "ideas": [],
            "would_run": bool(eps),
            "reason": "" if eps else "no_new_episodes",
            "counts": {"episodes": len(eps)},
        }

    if tier == "daily":
        last_run_ts = (state.get("daily") or {}).get("last_run_ts")
        floor_ts = now_ts - 48.0 * 3600.0
        # Anchor daily window to last_run_ts (bounded at 48h) so 22:00-23:59 activity is never skipped.
        if isinstance(last_run_ts, (int, float)) and 0.0 < last_run_ts <= now_ts:
            since_ts = max(float(last_run_ts), floor_ts)
        else:
            since_ts = max(day_start_ts, floor_ts)
        eps = _collect_episodes_since_ts(home.episodes_db_path, since_ts, limit=MAX_DAILY_EPISODES)
        workers = _collect_workers_since_ts(home.workers_db_path, since_ts, limit=MAX_DAILY_WORKERS)
        has_activity = bool(eps or workers)
        return {
            "date": today.isoformat(),
            "week": week_key,
            "episodes": eps,
            "max_episode_id": max((int(e["id"]) for e in eps), default=0),
            "workers": workers,
            "journals": [],
            "ideas": [],
            "would_run": has_activity,
            "reason": "" if has_activity else "no_new_activity",
            "counts": {"episodes": len(eps), "workers": len(workers)},
        }

    last_week = str((state.get("weekly") or {}).get("last_week") or "")
    journals = _collect_recent_journals(home.journal_dir, today, days=7)
    active_ideas = ideas_mod.readonly_list(home.ideas_db_path, status="active", limit=MAX_WEEKLY_IDEAS)
    already_ran = last_week == week_key
    has_material = bool(journals or active_ideas)
    return {
        "date": today.isoformat(),
        "week": week_key,
        "episodes": [],
        "max_episode_id": 0,
        "workers": [],
        "journals": journals,
        "ideas": active_ideas,
        "would_run": (not already_ran) and has_material,
        "reason": "already_ran_this_week" if already_ran else ("" if has_material else "no_journals_or_ideas"),
        "counts": {"journals": len(journals), "ideas": len(active_ideas)},
    }


def build_reflection_prompt(
    tier: str,
    home: assistant_home.AssistantHome,
    ctx: dict[str, Any],
    *,
    lang: str | None = None,
) -> str:
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home.root)
    ideas_cli = assistant_home.ideas_cli_command()
    today = ctx["date"]
    journal_file = home.journal_dir / f"{today}.md"
    budget = home.context_budget_status()
    max_f = budget["limits"]["max_file_chars"]
    max_m = budget["limits"]["max_memory_chars"]
    clipped_summary = ", ".join(
        f"`{name}` ({budget['files'][name]['chars']}/{budget['files'][name]['limit']})"
        for name in budget["clipped_files"]
    )
    if eff_lang == "zh":
        overflow_alert = (
            f"\n- **启动上下文超限告警**：{clipped_summary} 已超出启动预算并被截断，"
            "本次复盘优先精简超限文件，将详细内容下沉到 `topics/<slug>.md`。"
            if clipped_summary
            else ""
        )
        common_footer = (
            "可通过 bash 调用的工具：\n"
            f"- 记录灵感：`{ideas_cli} add \"<标题>\" --body \"<详情>\" --tags tag1,tag2 --priority 3 "
            f"--source reflect:{tier} --json`\n"
            f"- 查看活跃灵感：`{ideas_cli} list --status active --json`\n"
            f"- 关闭/清理灵感：`{ideas_cli} done <id>` 或 `{ideas_cli} dismiss <id>`\n\n"
            "约束：\n"
            "- 仅写入精炼且真正持久的事实（`- YYYY-MM-DD: 事实`）。\n"
            "- 避免重复写入 MEMORY.md 或 USER.md 中已有的事实。\n"
            f"- 保持启动文件在字符预算内（SELF/USER/MAP ≤ {max_f}，MEMORY ≤ {max_m}），"
            "长细节下沉到 `topics/<slug>.md`。\n"
            "- 合并读写命令以节省轮次，确保在轮次预算内完成更新并给出简短收尾回复。\n"
            "- 不要修改助手家目录之外的无关文件。"
            f"{overflow_alert}"
        )
        if tier == "light":
            return (
                f"# 轻度复盘 ({today})\n\n"
                f"回顾以下最新对话片段，并将持久洞察提炼写入 `{home.memory_path}` 或 `{home.user_path}`：\n"
                f"- 更新 `{home.map_path}` 与 `{home.topics_dir}/<slug>.md`，对进行中/长期事项分类，"
                "并用 `[[topic-slug]]` 维护跨主题逻辑关联。\n"
                "- 新建或更新 `topics/<slug>.md` 时，补充精炼的 `aliases:`"
                "（中英文及口语同义词，用于零向量模糊召回）。\n"
                "- 当新结论替代旧主题时，添加 `supersedes: [[old-slug]]`，"
                "使新结论覆盖过时记录。\n"
                "- **总结、沉淀与模仿学习**：将主人的决策思路与已解决问题的可复用模式沉淀到 "
                f"`MEMORY.md`、`topics/`、`{home.skills_dir}/` 或 `{home.bin_dir}/`。\n"
                "- **聚焦与盲区追踪**：识别主人当前核心关注优先级、反复出现的盲区或高杠杆改进点，"
                "必要时用 `--tags focus-expand,co-evolve` 向灵感池播下 1–2 条外圈拓展线索。\n"
                "- **跨主题创新**：关联相关主题发现改进机会或新工具，并通过 ideas CLI 将有价值的火花记入灵感池。\n\n"
                "## 新增对话片段\n"
                f"{_format_episodes(ctx['episodes'], lang='zh')}\n\n"
                f"{common_footer}\n"
            )
        if tier == "daily":
            return (
                f"# 每日复盘 ({today})\n\n"
                "将今日对话片段与后台 Worker 结果总结沉淀到：\n"
                f"- 每日日志：`{journal_file}`\n"
                f"- 持久事实（如有）：`{home.memory_path}`\n"
                f"- 统一心智地图与关联：`{home.map_path}` 与 `{home.topics_dir}/<slug>.md`（`[[topic-slug]]`）\n"
                "- 新建或更新 `topics/<slug>.md` 时，补充精炼的 `aliases:`"
                "（中英文及口语同义词，用于零向量模糊召回）。\n"
                "- 当新结论替代旧主题时，添加 `supersedes: [[old-slug]]`，"
                "使新结论覆盖过时记录。\n"
                f"- 成长里程碑（如有）：`{home.autobiography_path}`\n"
                "提炼并模仿主人/项目中的高效工作流，沉淀为可复用的 `skills/` 或 `bin/` 助手脚本，"
                "跟踪主人活跃关注优先级与反复出现的盲区/高杠杆机会，"
                "有价值时用 `--tags focus-expand,co-evolve` 播下 1–2 条外圈拓展线索并记入灵感池。\n\n"
                "## 今日对话片段\n"
                f"{_format_episodes(ctx['episodes'], lang='zh')}\n\n"
                "## 今日已完成的后台 Worker\n"
                f"{_format_workers(ctx['workers'], lang='zh')}\n\n"
                f"{common_footer}\n"
            )
        journal_text = "\n\n".join(
            f"### {j['date']} (`{j['path']}`)\n{j['content']}" for j in ctx["journals"]
        ) or "（无）"
        ideas_text = "\n".join(
            f"- `{i['id']}` [p{i['priority']} {i['status']}] {i['title']}"
            + (f" ({i['tags_text']})" if i.get("tags_text") else "")
            for i in ctx["ideas"]
        ) or "（无）"
        return (
            f"# 每周复盘 ({ctx['week']}，截至 {today})\n\n"
            f"回顾过去 7 天的日志与待探索灵感。将持久规律沉淀进 `{home.memory_path}`，"
            f"将重要成长记录补充进 `{home.autobiography_path}`，"
            "盘点主人本周核心关注优先级与可改进盲区/高杠杆机会，"
            "有价值时用 `--tags focus-expand,co-evolve` 补充 1–2 条外圈拓展线索，"
            "并通过 ideas CLI（`done` 或 `dismiss`）清理过时灵感。\n\n"
            "## 过去 7 天日志\n"
            f"{journal_text}\n\n"
            "## 活跃灵感\n"
            f"{ideas_text}\n\n"
            f"{common_footer}\n"
        )

    overflow_alert_en = (
        f"\n- **Startup context overflow alert**: {clipped_summary} exceed startup char budgets and are being "
        "clipped — prioritize compacting them and offloading deep details to `topics/<slug>.md`."
        if clipped_summary
        else ""
    )
    common_footer = (
        "Tools available via bash:\n"
        f"- Record an idea: `{ideas_cli} add \"<title>\" --body \"<details>\" --tags tag1,tag2 --priority 3 "
        f"--source reflect:{tier} --json`\n"
        f"- List active ideas: `{ideas_cli} list --status active --json`\n"
        f"- Close/prune ideas: `{ideas_cli} done <id>` or `{ideas_cli} dismiss <id>`\n\n"
        "Constraints:\n"
        "- Only write concise, genuinely durable facts (`- YYYY-MM-DD: fact`).\n"
        "- Avoid duplicating facts already present in MEMORY.md or USER.md.\n"
        f"- Keep startup files within char budgets (SELF/USER/MAP <= {max_f}, MEMORY <= {max_m}); "
        "offload deep details to `topics/<slug>.md`.\n"
        "- Batch reads and edits into concise commands so you finish and reply cleanly within the turn budget.\n"
        "- Do not modify unrelated files outside your assistant home."
        f"{overflow_alert_en}"
    )

    if tier == "light":
        return (
            f"# Light Reflection ({today})\n\n"
            f"Review the new conversation episodes below and distill durable insights into "
            f"`{home.memory_path}` or `{home.user_path}`:\n"
            f"- Update `{home.map_path}` and `{home.topics_dir}/<slug>.md` to categorize active/ongoing matters "
            "and maintain `[[topic-slug]]` logical links across related threads.\n"
            "- When creating/updating `topics/<slug>.md`, add concise `aliases:` "
            "(Chinese/English/colloquial synonyms for zero-vector fuzzy recall).\n"
            "- When a newer decision replaces an earlier topic, add `supersedes: [[old-slug]]` "
            "so newer conclusions override outdated notes.\n"
            "- **Summarize, distill & imitate**: capture reusable patterns from the owner's decision-making and "
            f"solved problems into `MEMORY.md`, `topics/`, `{home.skills_dir}/`, or `{home.bin_dir}/`.\n"
            "- **Focus & blind-spot tracking**: note the owner's active focus priorities, recurring blind spots, "
            "and high-leverage opportunities; seed 1-2 outer-ring leads with `--tags focus-expand,co-evolve` when "
            "valuable.\n"
            "- **Cross-topic innovation**: connect linked topics to spot creative improvements or new tools, "
            "and log promising sparks in the idea pool via the ideas CLI.\n\n"
            "## New Episodes\n"
            f"{_format_episodes(ctx['episodes'], lang='en')}\n\n"
            f"{common_footer}\n"
        )

    if tier == "daily":
        return (
            f"# Daily Reflection ({today})\n\n"
            "Summarize today's episodes and background worker outcomes into:\n"
            f"- Journal entry: `{journal_file}`\n"
            f"- Durable facts (if any): `{home.memory_path}`\n"
            f"- Unified matter map & links: `{home.map_path}` and `{home.topics_dir}/<slug>.md` (`[[links]]`)\n"
            "- When creating/updating `topics/<slug>.md`, add concise `aliases:` "
            "(Chinese/English/colloquial synonyms for zero-vector fuzzy recall).\n"
            "- When a newer decision replaces an earlier topic, add `supersedes: [[old-slug]]` "
            "so newer conclusions override outdated notes.\n"
            f"- Growth milestones (if any): `{home.autobiography_path}`\n"
            "Distill and imitate effective owner/project workflows into reusable `skills/` or `bin/` helpers, "
            "track active focus priorities plus recurring blind spots/high-leverage opportunities, "
            "and seed 1-2 outer-ring leads with `--tags focus-expand,co-evolve` when valuable.\n\n"
            "## Today's Episodes\n"
            f"{_format_episodes(ctx['episodes'], lang='en')}\n\n"
            "## Today's Completed Workers\n"
            f"{_format_workers(ctx['workers'], lang='en')}\n\n"
            f"{common_footer}\n"
        )

    journal_text = "\n\n".join(
        f"### {j['date']} (`{j['path']}`)\n{j['content']}" for j in ctx["journals"]
    ) or "(none)"
    ideas_text = "\n".join(
        f"- `{i['id']}` [p{i['priority']} {i['status']}] {i['title']}"
        + (f" ({i['tags_text']})" if i.get("tags_text") else "")
        for i in ctx["ideas"]
    ) or "(none)"
    return (
        f"# Weekly Reflection ({ctx['week']}, ending {today})\n\n"
        f"Review the past 7 days of journals and open ideas. Consolidate durable patterns into "
        f"`{home.memory_path}`, add significant growth notes to `{home.autobiography_path}`, "
        "review the week's active focus priorities and recurring blind spots/high-leverage opportunities "
        "(seeding 1-2 outer-ring leads with `--tags focus-expand,co-evolve` when valuable), "
        "and prune stale ideas via the ideas CLI (`done` or `dismiss`).\n\n"
        "## Past 7 Days' Journals\n"
        f"{journal_text}\n\n"
        "## Active Ideas\n"
        f"{ideas_text}\n\n"
        f"{common_footer}\n"
    )


def _advance_cursor(tier: str, state: dict[str, Any], ctx: dict[str, Any], now_ts: float) -> dict[str, Any]:
    updated = {k: dict(v) for k, v in state.items()}
    slot = updated.setdefault(tier, {})
    slot["last_run_ts"] = now_ts
    slot["runs"] = int(slot.get("runs") or 0) + 1
    if tier == "light":
        prev = int(slot.get("last_episode_id") or 0)
        slot["last_episode_id"] = max(prev, int(ctx.get("max_episode_id") or 0))
    elif tier == "daily":
        slot["last_date"] = ctx["date"]
    elif tier == "weekly":
        slot["last_week"] = ctx["week"]
    return updated


def run_reflection(
    tier: str,
    *,
    home_root: Path | None = None,
    hub: Any = None,
    model: str | None = None,
    provider: str | None = None,
    max_turns: int | None = None,
    max_cost_usd: float | None = None,
    dry_run: bool = False,
    force: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Execute (or dry-run) one reflection cycle with budget guard, cursor idempotency, and Git commit."""
    clean_tier = str(tier or "").strip().lower()
    if clean_tier not in VALID_TIERS:
        raise ValueError(f"Unsupported reflection tier {tier!r}; expected one of {', '.join(VALID_TIERS)}.")
    now = time.time() if now_ts is None else float(now_ts)
    home = assistant_home.AssistantHome(home_root)
    state = load_reflection_state(home.root)
    ctx = _collect_context(clean_tier, home, state, now)
    prompt = build_reflection_prompt(clean_tier, home, ctx)
    budget_tracker = budget_mod.BudgetTracker(home.budget_db_path)

    if dry_run:
        return {
            "ok": True,
            "tier": clean_tier,
            "dry_run": True,
            "would_run": bool(ctx["would_run"] or force),
            "reason": ctx["reason"] if not (ctx["would_run"] or force) else "ready",
            "counts": ctx["counts"],
            "cursor": state[clean_tier],
            "budget": budget_mod.readonly_status(home.budget_db_path, now_ts=now),
            "prompt": prompt,
        }

    if not ctx["would_run"] and not force:
        return {
            "ok": True,
            "tier": clean_tier,
            "status": "skipped",
            "reason": ctx["reason"],
            "counts": ctx["counts"],
            "cursor": state[clean_tier],
            "budget": budget_mod.readonly_status(home.budget_db_path, now_ts=now),
        }

    acq = budget_tracker.try_acquire(
        kind="reflection",
        source_id=f"reflect:{clean_tier}",
        title=f"Reflection ({clean_tier})",
        now_ts=now,
    )
    if not acq["allowed"]:
        gateway = getattr(hub, "gateway", None) if hub is not None else None
        if gateway is not None and acq.get("should_notify"):
            res = gateway.notify_owner(
                i18n.tr(
                    f"自主预算守卫已触发：{acq['reason']}\n"
                    "今日定时与复盘任务已暂停；你的直接对话与手动启动的 Worker 不受限制。",
                    f"Autonomous budget guard tripped: {acq['reason']}\n"
                    "Scheduled/reflection runs are paused for today. "
                    "Your direct chats and manual workers remain unrestricted.",
                    home=home.root,
                )
            )
            if res.get("delivered"):
                budget_tracker.record_notice_target(
                    str(acq.get("day") or ""),
                    str(res.get("platform") or ""),
                    str(res.get("chat_id") or ""),
                )
        return {
            "ok": False,
            "tier": clean_tier,
            "status": "budget_exceeded",
            "reason": str(acq["reason"]),
            "counts": ctx["counts"],
            "cursor": state[clean_tier],
            "budget": acq["status"],
        }

    budget_run_id = str(acq["run_id"])
    home.bootstrap()
    assistant_home.ensure_bin_on_path(home.bin_dir)
    if clean_tier == "daily":
        home.journal_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    overrides: dict[str, Any] = {}
    if model:
        overrides["model"] = str(model).strip()
    if provider:
        overrides["provider"] = str(provider).strip()
    probe_cfg = session.new_config(home.root, interactive=False, overrides=overrides or None)
    rem_turns = acq["remaining_turns"]
    tier_default_turns = default_max_turns_for_tier(clean_tier, home_root=home.root)
    default_turns = (
        tier_default_turns
        if rem_turns is None
        else min(tier_default_turns, int(rem_turns))
    )
    eff_turns, eff_cost = budget_mod.per_run_limits(
        acq["remaining_cost_usd"],
        rem_turns,
        requested_max_turns=max_turns if max_turns is not None else default_turns,
        requested_max_cost_usd=max_cost_usd,
        session_cfg=probe_cfg,
    )
    if eff_turns is not None:
        overrides["max_turns"] = eff_turns
    if eff_cost is not None:
        overrides["max_cost_usd"] = eff_cost

    sdir = session.create(home.root, interactive=False, overrides=overrides, project=False)
    meta_path = sdir / "session.json"
    info = assistant_home._read_json(meta_path)
    info["title"] = f"[Reflection · {clean_tier}] {ctx['date']}"
    info["assistant_reflection"] = True
    info["reflection_tier"] = clean_tier
    session._atomic_write_json(meta_path, info)

    (sdir / "task.md").write_text(
        session.context_block(home.root, project=False, extra_blocks=[home.context_block()]) + prompt,
        encoding="utf-8",
    )

    agent = Agent(sdir)
    agent.log_to_stderr = False
    try:
        agent.run()
    except Exception as exc:  # noqa: BLE001
        cost_usd, cost_known, turns = budget_mod.session_usage(sdir)
        budget_tracker.record_outcome(
            budget_run_id,
            status="failed",
            cost_usd=cost_usd,
            cost_known=cost_known,
            turns=turns,
            session_id=sdir.name,
            error=str(exc),
            now_ts=time.time(),
        )
        return {
            "ok": False,
            "tier": clean_tier,
            "status": "failed",
            "session_id": sdir.name,
            "error": str(exc),
            "cost_usd": cost_usd,
            "turns": turns,
            "counts": ctx["counts"],
            "cursor": state[clean_tier],
            "budget": budget_tracker.status(now_ts=now),
        }

    run_meta = assistant_home._read_json(sdir / ".state" / "meta.json")
    raw_status = str(run_meta.get("status") or "failed")
    summary = str(run_meta.get("finish_summary") or "")
    cost_usd, cost_known, turns = budget_mod.session_usage(sdir)
    ok = raw_status in ("done", "replied")
    final_status = "completed" if ok else "failed"
    error_msg = "" if ok else (summary or raw_status)
    budget_tracker.record_outcome(
        budget_run_id,
        status=final_status,
        cost_usd=cost_usd,
        cost_known=cost_known,
        turns=turns,
        session_id=sdir.name,
        error=error_msg,
        now_ts=time.time(),
    )

    git_res: dict[str, Any] = {"committed": False}
    new_cursor = state[clean_tier]
    if ok:
        git_res = home.commit_turn(session_id=sdir.name, reason=f"reflect:{clean_tier}", timestamp=now)
        new_cursor = _update_reflection_cursor(home.root, clean_tier, ctx, now)

    return {
        "ok": ok,
        "tier": clean_tier,
        "status": final_status,
        "session_id": sdir.name,
        "summary": summary,
        "error": error_msg,
        "cost_usd": cost_usd,
        "cost_known": cost_known,
        "turns": turns,
        "counts": ctx["counts"],
        "git": git_res,
        "cursor": new_cursor,
        "budget": budget_tracker.status(now_ts=now),
    }
