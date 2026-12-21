"""Built-in gateway slash commands handled directly in Python before the LLM."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.assistant import rolling
from freehand.gateway.types import InboundMessage

HELP_TEXT = (
    "Ray Gateway commands (handled directly in Python, no LLM call):\n"
    "\n"
    "**会话与状态**\n"
    "- `/help` — show this grouped command list (`/help config` for config cheat sheet)\n"
    "- `/status` — daemon, session, model, budget, memory, epoch, and gateway status\n"
    "- `/stop` — interrupt the active turn in this chat's session\n"
    "- `/new` — start a fresh session (rotates canonical session in DM)\n"
    "- `/bind <path|canonical>` / `/unbind` — bind or unbind a group chat\n"
    "\n"
    "**模型、备用链与安全录入**\n"
    "- `/model [profile|profile:model|name]` — show or switch model/profile (clears cooldown)\n"
    "- `/model fallback [set <p1> [p2 ...]|clear]` — inspect or manage automatic fallback chain\n"
    "- `/providers` — list configured provider profiles (redacted) and fallback chain\n"
    "- `/auth [provider]` — show redacted subscription CLI and API-key auth status\n"
    "- `/secret [provider [name]|key <name>|channel <name>|env [VAR]]` — Feishu password-masked secret card\n"
    "\n"
    "**记忆、回滚与后台**\n"
    "- `/veto [--dry-run]` — revert the most recent assistant-home Git snapshot\n"
    "- `/rollover [--keep N]` (alias `/compact`) — archive current epoch and roll transcript\n"
    "- `/workers [status <id>|cancel <id>]` — list, inspect, or cancel background workers\n"
    "\n"
    "**主动生命与自进化**\n"
    "- `/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget ...]` — schedules & budget\n"
    "- `/quiet [hours|off]` — pause/widen proactive nudges (`off` clears quiet mode)\n"
    "- `/learning [days]` — read-only growth scorecard over existing DBs and Git history\n"
    "- `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` — code-level RSI\n"
    "- `/veto-code [--dry-run]` — revert the latest promoted RSI code commit and restart cleanly"
)

HELP_CONFIG_TEXT = (
    "Ray Configuration Cheat Sheet (`/help config`):\n"
    "You can use slash commands below directly, or ask Ray in natural language.\n"
    "\n"
    "1. **模型与自动降级 (Model & Fallback)**\n"
    "   - 自然语言：“切到 agy”、“把 codex 和 deepseek 设为备用模型”、“清空备用模型”\n"
    "   - 指令：`/model [profile|profile:model]` · `/model fallback` · "
    "`/model fallback set <p1> [p2 ...]` · `/model fallback clear`\n"
    "   - 参数：`providers.json` 的 `fallbacks`（顺序数组）、`fallback_cooldown_seconds`（默认 `180`）\n"
    "\n"
    "2. **自主预算与无限模式 (Autonomous Budget & Unlimited)**\n"
    "   - 自然语言：“把自主预算设为无限制”、“把每日后台轮次改到 200，费用不限”、“恢复默认预算”\n"
    "   - 指令：`/cron budget` · `/cron budget unlimited` · `/cron budget default` · "
    "`/cron budget set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]`\n"
    "   - 参数：`unlimited|none|off|inf|∞|null|-1` 均表示无限制；`0` 表示立即拦截；"
    "CLI：`ray cron budget --unlimited|--reset-defaults|--set-turns|--set-runs|--set-cost`\n"
    "\n"
    "3. **飞书密文录入卡 (Feishu Secret Card)**\n"
    "   - 自然语言：“给我发张卡片填 deepseek 的 API Key”、“轮换 openai 密钥”、“重新填飞书/telegram 凭据”、"
    "“保存 NOTION_TOKEN”\n"
    "   - 指令：`/secret` · `/secret provider [name]` · `/secret key <name>` · `/secret channel <name>` · "
    "`/secret env [VAR_NAME]`（别名 `secret`，直写 `0600` `~/.ray-fh/secrets.env` 并即时注入运行环境）\n"
    "   - 安全：仅主人可操作，单次随机 nonce（15 分钟过期），直写 `0600` 配置，不入聊天/记忆/上下文；"
    "Ray 主动触发的卡片保存后自动发送脱敏 `[secret-card-saved]` 回执续跑任务（手动 `/secret` 默认静默）\n"
    "\n"
    "4. **静默模式 (Quiet Mode)**\n"
    "   - 自然语言：“别打扰我 12 小时”、“恢复主动提醒”\n"
    "   - 指令：`/quiet [hours|off]`（CLI：`ray proactive quiet <hours>`）\n"
    "\n"
    "5. **定时任务与主动生命 (Cron & Living Loop)**\n"
    "   - 自然语言：“每天早上 9 点帮我检查一次仓库状态”、“暂停这个定时任务”\n"
    "   - 指令：`/cron [list|run <id>|pause <id>|resume <id>|del <id>]` · "
    "CLI：`ray cron install-living --enable`\n"
    "\n"
    "6. **代码级自进化 (RSI)**\n"
    "   - 自然语言：“启动一个 RSI 实验优化某个模块”、“回滚上次代码改动”\n"
    "   - 指令：`/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` · `/veto-code`\n"
    "   - 参数：`FREEHAND_RSI_MODE=auto|confirm`（默认 `auto`）\n"
    "\n"
    "7. **记忆召回与闲时回味 (Recall & Savoring)**\n"
    "   - 自然语言：“现在归档当前对话纪元”、“撤销上一轮记忆改动”、“看看最近 30 天成长分”\n"
    "   - 指令：`/rollover [--keep N]` · `/veto [--dry-run]` · `/learning [days]`\n"
    "   - 参数：`assistant.json[\"savoring\"]`（`enabled`, `min_turns`=4, `idle_s`=600）"
)


def _format_status(manager: Any, msg: InboundMessage) -> str:
    from freehand.assistant import budget as budget_mod

    hub = manager.hub
    controller = manager.peek_controller(msg)
    summary = manager.summary()
    info = assistant_home.assistant_info(hub)
    mem = info.get("memory") or {}
    wk = info.get("workers") or {}
    sch = info.get("schedules") or {}
    bud = info.get("budget") or {}
    ideas = info.get("ideas") or {}
    rsi_info = info.get("rsi") or {}
    prov_info = info.get("providers") or {}
    lines = [
        f"Daemon: {'persistent' if getattr(hub, 'persistent', False) else 'ephemeral'}",
        f"Adapters: {summary['connected']}/{summary['total']} connected",
        f"Workers: {wk.get('running', 0)} running, {wk.get('queued', 0)} queued "
        f"(max {wk.get('max_concurrent', 4)}, {wk.get('total', 0)} total)",
        f"Schedules: {sch.get('enabled', 0)} enabled, {sch.get('paused', 0)} paused",
        f"Autonomous budget ({bud.get('day', 'today')}): {budget_mod.format_summary(bud, compact=True)}",
        f"Ideas: {ideas.get('open', 0)} open, {ideas.get('exploring', 0)} exploring",
        f"RSI ({rsi_info.get('mode', 'auto')}): {rsi_info.get('promoted', 0)} promoted, "
        f"{rsi_info.get('awaiting_confirm', 0)} awaiting, {rsi_info.get('rolled_back', 0)} rolled back",
        f"Epoch: {mem.get('epoch_id', 1)} (rollovers: {mem.get('rollovers', 0)})",
        f"Memory: {mem.get('episodes', 0)} episodes across {mem.get('sessions', 0)} session(s)",
    ]
    git_head = mem.get("git_head") or ""
    if mem.get("git_initialized"):
        head_label = f" @ {git_head}" if git_head else ""
        lines.append(f"Snapshots: {mem.get('git_commits', 0)} commit(s){head_label}")
    else:
        lines.append("Snapshots: not initialized")
    if controller is None:
        binding = manager.store.get_binding(msg.platform, msg.chat_id) if not msg.is_dm else None
        if not msg.is_dm and not binding:
            lines.append("Session: unbound group (use `/bind canonical` or `/bind <path>`)")
        else:
            lines.append("Session: not yet started")
    else:
        st = controller.state()
        lines.append(f"Session: `{st['id']}` ({st.get('title') or 'untitled'})")
        lines.append(f"Status: {'busy' if st.get('busy') else 'idle'}")
        active_prof = prov_info.get("active") or ""
        prof_tag = f" [profile={active_prof}]" if active_prof else ""
        lines.append(f"Model: `{st.get('model') or '(unset)'}` ({st.get('provider')}){prof_tag}")
        lines.append(f"Working dir: `{st.get('cwd')}`")
    return "\n".join(lines)


def _handle_veto(rest: str) -> str:
    tokens = rest.split()
    dry_run = "--dry-run" in tokens or "dry-run" in tokens
    res = assistant_home.AssistantHome().veto_last_turn(dry_run=dry_run)
    if not res.get("ok"):
        return str(res.get("error") or "Veto failed.")
    files = ", ".join(res.get("files") or []) or "(no file diff)"
    verb = "Would revert" if dry_run else "Reverted"
    return (
        f"{verb} commit `{res['reverted_short']}` ({res['reverted_subject']}) "
        f"→ `{res['target_short']}`.\nFiles: {files}"
    )


def _handle_rollover(manager: Any, msg: InboundMessage, rest: str) -> str:
    controller = manager.resolve_controller(msg, create=False)
    if controller is None:
        return "No active session to roll over yet."
    keep_turns: int | None = None
    tokens = rest.split()
    for i, tok in enumerate(tokens):
        if tok == "--keep" and i + 1 < len(tokens):
            try:
                keep_turns = max(0, int(tokens[i + 1]))
            except ValueError:
                return "Usage: `/rollover [--keep N]`"
        elif tok.startswith("--keep="):
            try:
                keep_turns = max(0, int(tok.split("=", 1)[1]))
            except ValueError:
                return "Usage: `/rollover [--keep N]`"
    res = rolling.rollover_controller(controller, force=True, reason="manual", keep_turns=keep_turns)
    if not res.get("rolled"):
        detail = res.get("error") or res.get("reason") or "skipped"
        return f"Rollover skipped: {detail}"
    return (
        f"Rolled Epoch {res['previous_epoch']} → Epoch {res['epoch_id']} "
        f"({res['rolled_turns']} archived, {res['kept_turns']} kept verbatim).\n"
        f"Snapshot: `{res['snapshot']}`"
    )


def _handle_workers(manager: Any, rest: str) -> str:
    from freehand.assistant import workers as workers_mod

    wm = getattr(manager.hub, "workers", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub in ("status", "show"):
        if len(tokens) < 2:
            return "Usage: `/workers status <id>`"
        wid = tokens[1]
        try:
            rec = wm.get_worker(wid) if wm is not None else workers_mod.readonly_get(wid)
        except workers_mod.WorkerError as exc:
            return str(exc)
        if rec is None:
            return f"No worker matches `{wid}`."
        lines = [
            f"Worker `{rec['id']}` — **{rec['title']}**",
            f"Status: `{rec['status']}`",
            f"Working dir: `{rec['cwd']}`",
        ]
        if rec.get("session_id"):
            lines.append(f"Session: `{rec['session_id']}`")
        if rec.get("result_summary"):
            lines.append(f"Summary: {rec['result_summary']}")
        if rec.get("error"):
            lines.append(f"Error: {rec['error']}")
        if rec.get("reported_iso"):
            lines.append(f"Reported: {rec['reported_iso']}")
        return "\n".join(lines)

    if sub == "cancel":
        if len(tokens) < 2:
            return "Usage: `/workers cancel <id>`"
        if wm is None:
            return "Worker manager is not active."
        wid = tokens[1]
        try:
            res = wm.cancel(wid)
        except workers_mod.WorkerError as exc:
            return str(exc)
        rec = res["worker"]
        if res.get("already_terminal"):
            return f"Worker `{rec['id']}` is already `{rec['status']}`."
        return f"Cancel requested for worker `{rec['id']}` (status: `{rec['status']}`)."

    status_filter = "all"
    if sub == "list" and len(tokens) >= 2:
        status_filter = tokens[1].lower()
    elif sub in ("all", "active", "done"):
        status_filter = sub
    elif tokens:
        return "Usage: `/workers [list [all|active|done]|status <id>|cancel <id>]`"

    try:
        data = (
            wm.list_workers(status=status_filter, limit=15)
            if wm is not None
            else workers_mod.readonly_list(status=status_filter, limit=15)
        )
    except workers_mod.WorkerError as exc:
        return str(exc)
    items = data.get("workers") or []
    summary = data.get("summary") or {}
    header = (
        f"Workers ({summary.get('running', 0)} running, {summary.get('queued', 0)} queued, "
        f"max {summary.get('max_concurrent', 4)}, {summary.get('total', 0)} total):"
    )
    if not items:
        return f"{header}\n(none)"
    lines = [header]
    for rec in items:
        detail = rec.get("result_summary") or rec.get("error") or ""
        if detail:
            detail = " ".join(detail.splitlines())[:100]
            detail = f" — {detail}"
        lines.append(f"- `{rec['id']}` [{rec['status']}] {rec['title']}{detail}")
    return "\n".join(lines)


def _handle_cron(manager: Any, rest: str) -> str:
    from freehand.assistant import budget as budget_mod
    from freehand.assistant import scheduler as sched_mod

    sm = getattr(manager.hub, "scheduler", None)
    bt = getattr(manager.hub, "budget", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub == "budget":
        b_args = tokens[1:]
        if not b_args:
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return budget_mod.format_summary(bud)
        b_sub = b_args[0].lower()
        if b_sub in ("unlimited", "off", "none"):
            budget_mod.update_budget_config(unlimited=True)
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return "Autonomous budget set to unlimited.\n" + budget_mod.format_summary(bud)
        if b_sub in ("default", "reset", "defaults"):
            budget_mod.update_budget_config(reset_defaults=True)
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return "Autonomous budget reset to defaults.\n" + budget_mod.format_summary(bud)
        if b_sub == "set":
            kwargs: dict[str, Any] = {}
            for pair in b_args[1:]:
                if "=" not in pair:
                    return (
                        "Usage: `/cron budget set [turns=<N|unlimited>] "
                        "[runs=<N|unlimited>] [cost=<X|unlimited>]`"
                    )
                key, _, val = pair.partition("=")
                k_low = key.strip().lower()
                if k_low in ("turns", "daily_max_turns"):
                    kwargs["daily_max_turns"] = val.strip()
                elif k_low in ("runs", "daily_max_runs"):
                    kwargs["daily_max_runs"] = val.strip()
                elif k_low in ("cost", "cost_usd", "daily_max_cost_usd"):
                    kwargs["daily_max_cost_usd"] = val.strip()
                else:
                    return f"Unknown budget field `{key}`. Use `turns`, `runs`, or `cost`."
            if not kwargs:
                return (
                    "Usage: `/cron budget set [turns=<N|unlimited>] "
                    "[runs=<N|unlimited>] [cost=<X|unlimited>]`"
                )
            try:
                budget_mod.update_budget_config(**kwargs)
            except ValueError as exc:
                return f"Invalid budget value: {exc}"
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return "Autonomous budget updated.\n" + budget_mod.format_summary(bud)
        return (
            "Usage: `/cron budget [unlimited|default|reset|"
            "set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]]`"
        )

    if sub == "run":
        if len(tokens) < 2:
            return "Usage: `/cron run <id>`"
        if sm is None:
            return "Scheduler is not active."
        try:
            res = sm.trigger_schedule(tokens[1], trigger_kind="manual", wait=False)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        if res.get("skipped"):
            return f"Schedule `{res['schedule']['id']}` skipped by `check_cmd` (zero LLM cost)."
        if res.get("blocked"):
            return f"Schedule `{res['schedule']['id']}` blocked by autonomous budget guard."
        return f"Triggered schedule `{res['schedule']['id']}` ({res.get('status') or 'completed'})."

    if sub in ("pause", "disable"):
        if len(tokens) < 2:
            return "Usage: `/cron pause <id>`"
        if sm is None:
            return "Scheduler is not active."
        try:
            rec = sm.set_enabled(tokens[1], False)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return f"Paused schedule `{rec['id']}` ({rec['name']})."

    if sub in ("resume", "enable"):
        if len(tokens) < 2:
            return "Usage: `/cron resume <id>`"
        if sm is None:
            return "Scheduler is not active."
        try:
            rec = sm.set_enabled(tokens[1], True)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return f"Resumed schedule `{rec['id']}` ({rec['name']})."

    if sub in ("del", "delete", "rm"):
        if len(tokens) < 2:
            return "Usage: `/cron del <id>`"
        if sm is None:
            return "Scheduler is not active."
        try:
            res = sm.delete_schedule(tokens[1])
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return f"Deleted schedule `{res['id']}` ({res['name']})."

    if sub != "list":
        return "Usage: `/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget]`"

    items = sm.list_schedules() if sm is not None else sched_mod.readonly_list()
    bud = bt.status() if bt is not None else budget_mod.readonly_status()
    header = (
        f"Schedules ({sum(1 for s in items if s['enabled'])} enabled, "
        f"{sum(1 for s in items if not s['enabled'])} paused) · "
        f"Budget: {budget_mod.format_summary(bud, compact=True)}"
    )
    if not items:
        return f"{header}\n(none)"
    lines = [header]
    for s in items[:15]:
        state = "on" if s["enabled"] else "paused"
        spec = s["expr"] or (f"every {s['interval_s']:g}s" if s.get("interval_s") else s.get("watch_path") or s["kind"])
        last = f" last={s['last_status']}" if s.get("last_status") else ""
        lines.append(f"- `{s['id']}` [{s['kind']}:{state}] {s['name']} ({spec}, target={s['target']}{last})")
    return "\n".join(lines)


def _handle_veto_code(manager: Any, rest: str) -> str:
    from freehand.assistant import rsi as rsi_mod

    rm = getattr(manager.hub, "rsi", None)
    if rm is None:
        return "RSI manager is not active."
    tokens = rest.split()
    dry_run = "--dry-run" in tokens or "dry-run" in tokens
    try:
        res = rm.veto_last_code_change(dry_run=dry_run, detach=not dry_run)
    except rsi_mod.RsiError as exc:
        return str(exc)
    if not res.get("ok"):
        return str(res.get("error") or "veto-code failed.")
    rev = str(res.get("reverted_commit") or "")[:8]
    rb = str(res.get("rollback_commit") or "")[:8]
    if dry_run:
        return f"Would revert RSI `{res.get('exp_id')}` (`{rev}` → `{rb}`)."
    return f"Rolling back RSI `{res.get('exp_id')}` (`{rev}` → `{rb}`) via external Watchdog."


def _handle_rsi(manager: Any, rest: str) -> str:
    from freehand.assistant import rsi as rsi_mod

    rm = getattr(manager.hub, "rsi", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub == "veto":
        return _handle_veto_code(manager, " ".join(tokens[1:]))

    if sub == "status":
        st = rm.status() if rm is not None else rsi_mod.readonly_summary()
        return (
            f"RSI mode: `{st.get('mode', 'auto')}`\n"
            f"Experiments: {st.get('promoted', 0)} promoted, {st.get('awaiting_confirm', 0)} awaiting, "
            f"{st.get('running', 0)} active, {st.get('rolled_back', 0)} rolled back, "
            f"{st.get('rejected', 0)} rejected"
        )

    if sub == "run":
        hypothesis = rest[len(tokens[0]):].strip()
        if not hypothesis:
            return "Usage: `/rsi run <hypothesis>`"
        if rm is None:
            return "RSI manager is not active."
        try:
            res = rm.run_experiment(hypothesis, source="owner:gateway", wait=False)
        except rsi_mod.RsiError as exc:
            return str(exc)
        exp = res["experiment"]
        return (
            f"Started RSI experiment `{exp['id']}` (mode=`{exp['mode']}`, base=`{exp['base_commit'][:8]}`).\n"
            "Working in isolated git worktree; results and verification will be reported automatically."
        )

    if sub == "promote":
        if len(tokens) < 2:
            return "Usage: `/rsi promote <id>`"
        if rm is None:
            return "RSI manager is not active."
        try:
            res = rm.promote_experiment(tokens[1], detach=True)
        except rsi_mod.RsiError as exc:
            return str(exc)
        return f"Promoting RSI `{res.get('exp_id', tokens[1])}` via external Watchdog."

    if sub == "reject":
        if len(tokens) < 2:
            return "Usage: `/rsi reject <id>`"
        if rm is None:
            return "RSI manager is not active."
        try:
            res = rm.reject_experiment(tokens[1], reason="Rejected via gateway.")
        except rsi_mod.RsiError as exc:
            return str(exc)
        return f"Rejected RSI `{res['experiment']['id']}` and cleaned up worktree."

    if sub != "list":
        return "Usage: `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]`"

    items = rm.list_experiments(limit=10) if rm is not None else rsi_mod.readonly_list(limit=10)
    st = rm.readonly_summary(limit=5) if rm is not None else rsi_mod.readonly_summary(limit=5)
    header = (
        f"RSI ({st.get('mode', 'auto')}): {st.get('promoted', 0)} promoted, "
        f"{st.get('awaiting_confirm', 0)} awaiting, {st.get('rolled_back', 0)} rolled back"
    )
    if not items:
        return f"{header}\n(none)"
    lines = [header]
    for e in items:
        lines.append(f"- `{e['id']}` [{e['status']}] {e['hypothesis'][:80]}")
    return "\n".join(lines)


def handle_command(manager: Any, msg: InboundMessage) -> str | None:
    """Handle a leading slash command in Python. Return reply text, or None to route to the LLM."""
    text = (msg.text or "").strip()
    if not text.startswith("/"):
        return None
    parts = text.split(None, 2)
    cmd = parts[0].lower()
    # Strip Telegram-style @botname suffix from commands like /status@mybot.
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]
    rest = text[len(parts[0]):].strip()
    if cmd == "/help":
        if rest.strip().lower() in ("config", "cfg", "配置"):
            return HELP_CONFIG_TEXT
        return HELP_TEXT
    if cmd == "/status":
        return _format_status(manager, msg)
    if cmd == "/veto":
        return _handle_veto(rest)
    if cmd in ("/rollover", "/compact"):
        return _handle_rollover(manager, msg, rest)
    if cmd == "/workers":
        return _handle_workers(manager, rest)
    if cmd == "/cron":
        return _handle_cron(manager, rest)
    if cmd == "/rsi":
        return _handle_rsi(manager, rest)
    if cmd == "/veto-code":
        return _handle_veto_code(manager, rest)
    if cmd == "/learning":
        from freehand.assistant import learning as learning_mod
        tok = rest.split()[0] if rest.split() else "30"
        days = int(tok) if tok.isdigit() and int(tok) > 0 else 30
        return learning_mod.format_learning_scorecard(learning_mod.compute_learning_scorecard(days=days))
    if cmd == "/quiet":
        arg = rest.strip().lower()
        if arg in ("off", "clear", "0", "resume"):
            res = assistant_home.set_quiet_mode(0.0)
            return f"Quiet mode cleared (cooldown factor reset to {res['nudge_cooldown_factor']:g}x)."
        hours = 24.0
        if arg:
            try:
                hours = float(arg)
            except ValueError:
                return "Usage: `/quiet [hours|off]`"
        res = assistant_home.set_quiet_mode(hours=hours)
        return (
            f"Quiet mode enabled until {res['quiet_until_iso']} "
            f"(proactive cooldown factor: {res['nudge_cooldown_factor']:g}x)."
        )
    if cmd == "/stop":
        controller = manager.peek_controller(msg)
        if controller is None or not controller.busy:
            return "Nothing is running in this session."
        controller.interrupt()
        return "Stop requested."
    if cmd == "/auth":
        from freehand.assistant import auth_wizard
        target = rest.split()[0] if rest.split() else None
        status_data = auth_wizard.get_auth_status(target)
        return auth_wizard.format_auth_status(status_data, markdown=True)
    if cmd == "/providers":
        from freehand.assistant import providers as asst_providers
        store = getattr(manager.hub, "providers", None)
        summary = store.readonly_summary() if store is not None else asst_providers.readonly_summary()
        items = summary.get("profiles") or []
        if not items:
            return "No provider profiles configured yet. Add one with `ray provider add <name> ...`."
        lines = [f"Provider profiles (active: `{summary.get('active') or 'none'}`):"]
        for p in items:
            mark = " *" if p.get("active") else ""
            key_state = p.get("api_key_masked") or (
                f"env:{p['api_key_env']}" if p.get("api_key_env") else p.get("auth")
            )
            extras: list[str] = []
            if p.get("effort"):
                extras.append(f"effort={p['effort']}")
            if p.get("engine"):
                extras.append(f"engine={p['engine']}")
            if p.get("fallback_order"):
                extras.append(f"fb#{p['fallback_order']}")
            extra_txt = f" [{', '.join(extras)}]" if extras else ""
            lines.append(
                f"- `{p['name']}`{mark} [{p.get('protocol')}] model=`{p.get('model') or '(unset)'}`"
                f"{extra_txt} ({key_state})"
            )
        fbs = summary.get("fallbacks") or []
        if fbs:
            cd = float(summary.get("fallback_cooldown_seconds") or 0.0)
            lines.append(f"Fallbacks: {' → '.join(f'`{n}`' for n in fbs)} (cooldown={cd:g}s)")
        return "\n".join(lines)
    if cmd == "/secret":
        if msg.platform != "feishu":
            return (
                "Interactive password-masked secret cards are supported on Feishu only.\n"
                "Here, configure secrets safely via CLI:\n"
                "- `ray auth login <provider>`\n"
                "- `printf '%s' \"$KEY\" | ray provider add <name> ... --api-key-stdin --use`\n"
                "- `printf '%s' \"$SECRET\" | ray gateway add-channel <platform> --secret-stdin <key> --reload`"
            )
        tokens = rest.split()
        if not tokens:
            kind, target = "provider", ""
        elif tokens[0].lower() == "provider":
            kind, target = "provider", (tokens[1] if len(tokens) >= 2 else "")
        elif tokens[0].lower() in ("key", "provider-key", "provider_key"):
            kind, target = "provider_key", (tokens[1] if len(tokens) >= 2 else "")
        elif tokens[0].lower() == "channel":
            if len(tokens) < 2:
                return "Usage: `/secret channel <feishu|telegram|discord|slack|dingtalk|email>`"
            kind, target = "channel", tokens[1].lower()
        elif tokens[0].lower() in ("env", "secret"):
            kind, target = "env", (tokens[1] if len(tokens) >= 2 else "")
        else:
            return "Usage: `/secret [provider [name]|key <name>|channel <name>|env [VAR_NAME]]`"
        try:
            manager.send_secret_card(
                kind=kind,
                target=target,
                chat_id=msg.chat_id,
                owner_open_id=msg.sender_id,
                reply_to=msg.message_id or None,
                notify_on_save=False,
            )
        except Exception as exc:  # noqa: BLE001
            return f"Could not send secret card: {exc}"
        return ""
    if cmd == "/model":
        from freehand.assistant import providers as asst_providers
        store = getattr(manager.hub, "providers", None) or asst_providers.ProviderStore()
        fb_state = getattr(manager.hub, "fallback_state", None)
        tokens = rest.split()
        if tokens and tokens[0].lower() == "fallback":
            fb_sub = tokens[1].lower() if len(tokens) >= 2 else "list"
            if fb_sub in ("list", "show", "status"):
                cfg = store.get_fallback_config()
                chain = " → ".join(f"`{n}`" for n in cfg["fallbacks"]) or "(none)"
                lines = [
                    f"Primary profile: `{cfg['active'] or 'none'}`",
                    f"Fallback chain: {chain} (cooldown={cfg['fallback_cooldown_seconds']:g}s)",
                ]
                if fb_state is not None:
                    fs = fb_state.status()
                    if fs.get("degraded"):
                        lines.append(
                            f"Degraded: active fallback `{fs['active_fallback'] or 'none'}` "
                            f"(retry primary in {fs['cooldown_remaining_s']:g}s; reason: {fs['last_reason']})"
                        )
                return "\n".join(lines)
            if fb_sub == "clear":
                store.clear_fallbacks()
                if fb_state is not None:
                    fb_state.clear()
                return "Fallback model chain cleared."
            if fb_sub == "set":
                names = tokens[2:]
                if not names:
                    return "Usage: `/model fallback set <p1> [p2 ...]`"
                try:
                    res = store.set_fallbacks(names)
                except asst_providers.ProviderError as exc:
                    return f"Could not set fallbacks: {exc}"
                chain = " → ".join(f"`{n}`" for n in res["fallbacks"])
                return f"Fallback chain updated: {chain} (cooldown={res['fallback_cooldown_seconds']:g}s)."
            return "Usage: `/model fallback [set <p1> [p2 ...]|clear]`"
        controller = manager.resolve_controller(msg, create=msg.is_dm)
        if controller is None:
            return "No session is bound to this chat yet. Send a message or run `/bind canonical` first."
        arg = rest
        if not arg:
            st = controller.state()
            summary = store.readonly_summary()
            active = str(summary.get("active") or "")
            extras: list[str] = []
            if active:
                for p in summary.get("profiles") or []:
                    if p.get("name") == active:
                        if p.get("effort"):
                            extras.append(f"effort={p['effort']}")
                        if p.get("engine"):
                            extras.append(f"engine={p['engine']}")
                        break
            extra_txt = f" [{', '.join(extras)}]" if extras else ""
            lines = [f"Current model: `{st.get('model') or '(unset)'}` ({st.get('provider')}){extra_txt}"]
            if active:
                lines.append(f"Primary profile: `{active}`")
            fbs = summary.get("fallbacks") or []
            if fbs:
                cd = float(summary.get("fallback_cooldown_seconds") or 0.0)
                lines.append(f"Fallbacks: {' → '.join(f'`{n}`' for n in fbs)} (cooldown={cd:g}s)")
            if fb_state is not None:
                fs = fb_state.status()
                if fs.get("degraded"):
                    lines.append(
                        f"Degraded: active fallback `{fs['active_fallback'] or 'none'}` "
                        f"(retry primary in {fs['cooldown_remaining_s']:g}s; reason: {fs['last_reason']})"
                    )
            return "\n".join(lines)
        prof_part, sep, model_part = arg.partition(":")
        candidate_prof = prof_part.strip().lower()
        known_profiles = {p["name"] for p in store.list_profiles()}
        if candidate_prof in known_profiles:
            try:
                chosen_model = model_part.strip() or None if sep else None
                hub_url = str(getattr(manager.hub, "url", "") or "").rstrip("/")
                hub_token = str(getattr(manager.hub, "token", "") or "")
                prof, overrides = store.use_profile(
                    candidate_prof,
                    model=chosen_model,
                    bridge_url=f"{hub_url}/api/bridge/v1" if hub_url else "",
                    bridge_token=hub_token if hub_url else "",
                )
                if fb_state is not None:
                    fb_state.clear()
                res = controller.apply_provider_profile(overrides)
            except Exception as exc:  # noqa: BLE001
                return f"Could not switch provider profile: {exc}"
            suffix = " (will apply after the current turn finishes)" if res.get("deferred") else ""
            extras = []
            if prof.get("effort"):
                extras.append(f"effort={prof['effort']}")
            if prof.get("engine"):
                extras.append(f"engine={prof['engine']}")
            extra_txt = f", {', '.join(extras)}" if extras else ""
            return (
                f"Switched to profile `{prof['name']}` "
                f"(`{prof.get('protocol')}`, model=`{prof.get('model') or '(unset)'}`{extra_txt}){suffix}."
            )
        try:
            controller.configure("model", arg)
            if fb_state is not None:
                fb_state.clear()
        except Exception as exc:  # noqa: BLE001
            return f"Could not switch model: {exc}"
        suffix = " (will apply after the current turn finishes)" if controller.busy else ""
        return f"Model set to `{arg}`{suffix}."
    if cmd == "/new":
        if msg.is_dm:
            c = manager.hub.ensure_assistant_session(reset=True)
            return f"Started fresh canonical session `{c.dir.name}`."
        binding = manager.store.get_binding(msg.platform, msg.chat_id)
        if binding is None:
            return "This group chat is not bound. Use `/bind canonical` or `/bind <path>` first."
        if binding.get("mode") == "canonical":
            c = manager.hub.ensure_assistant_session(reset=True)
            return f"Started fresh canonical session `{c.dir.name}`."
        folder = Path(binding["path"])
        c = manager.create_bound_session(folder)
        manager.store.update_binding_session(msg.platform, msg.chat_id, c.dir.name)
        return f"Started fresh session `{c.dir.name}` for `{folder}`."
    if cmd == "/bind":
        if msg.is_dm:
            if len(parts) < 3:
                return ("Owner DMs always route to the canonical assistant session. "
                        "For a group: `/bind <chat_id> <path|canonical>`.")
            target_chat, target = parts[1], text.split(None, 2)[2].strip()
        else:
            if len(parts) < 2:
                return "Usage: `/bind <path|canonical>`"
            target_chat, target = msg.chat_id, rest
        try:
            if target.lower() == "canonical":
                rec = manager.store.bind_chat(msg.platform, target_chat, "canonical")
                return f"Bound `{msg.platform}:{target_chat}` to canonical assistant session."
            rec = manager.store.bind_chat(msg.platform, target_chat, "project", path=target)
            return f"Bound `{msg.platform}:{target_chat}` to `{rec['path']}`."
        except ValueError as exc:
            return f"Bind failed: {exc}"
    if cmd == "/unbind":
        if msg.is_dm:
            target_chat = parts[1] if len(parts) >= 2 else ""
            if not target_chat:
                return "Owner DMs always route to the canonical assistant session. Use `/unbind <chat_id>` for a group."
        else:
            target_chat = msg.chat_id
        ok = manager.store.unbind_chat(msg.platform, target_chat)
        if ok:
            return f"Unbound `{msg.platform}:{target_chat}`."
        return f"No binding found for `{msg.platform}:{target_chat}`."
    return None
