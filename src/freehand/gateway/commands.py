"""Built-in gateway slash commands handled directly in Python before the LLM."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.assistant import i18n
from freehand.assistant import rolling
from freehand.gateway.types import InboundMessage

HELP_TEXT_ZH = (
    "Ray（文鳐）网关指令（Python 直接处理，不消耗模型额度）：\n"
    "提示：大多数配置也可以直接用自然语言告诉 Ray，例如“切到 agy”、“把自主预算设为无限制”、"
    "“给我发张卡片填密钥”或“把界面切到英文”。查看详细配置指南请发送 `/help config`。\n"
    "\n"
    "**对话与控制**\n"
    "- `/help` — 显示本指令列表（`/help config` 查看配置速查）\n"
    "- `/status` — 查看守护进程、会话、模型、预算、记忆、纪元与网关状态\n"
    "- `/lang [auto|zh|en]` — 查看或切换显示语言（默认 `auto` 跟随系统，立即生效）\n"
    "- `/display [cot|clean|verbose]` — 查看或切换卡片显示模式（默认 `cot` 独立折叠思考卡 + 纯净回复）\n"
    "- `/stop` — 中断当前会话正在运行的回复\n"
    "- `/new` — 开启新会话（私聊中轮换主生命流会话）\n"
    "- `/bind <path|canonical>` / `/unbind` — 绑定或解绑群聊\n"
    "\n"
    "**模型与备用降级**\n"
    "- `/model [profile|profile:model|name]` — 查看或切换模型/配置（并清除冷却状态）\n"
    "- `/model fallback [set <p1> [p2 ...]|clear]` — 查看或配置自动降级备用模型链\n"
    "- `/providers` — 列出已配置的模型/订阅配置（脱敏）与备用链\n"
    "- `/auth [provider]` — 查看本机订阅 CLI 与 API Key 登录状态（脱敏）\n"
    "\n"
    "**安全密钥录入**\n"
    "- `/secret [provider [name]|key <name>|channel <name>|env [VAR]]` — "
    "在飞书弹出密文录入卡（直写 `0600` 配置，不入聊天与记忆）\n"
    "\n"
    "**自主预算与定时**\n"
    "- `/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget ...]` — 定时任务与自主预算\n"
    "- `/quiet [hours|off]` — 开启或加宽静默冷却（`off` 恢复默认提醒）\n"
    "\n"
    "**记忆、任务与自进化**\n"
    "- `/veto [--dry-run]` — 回滚最近一次 `~/.ray-fh` Git 快照改动\n"
    "- `/rollover [--keep N]`（别名 `/compact`）— 归档当前纪元并滚动对话记录\n"
    "- `/workers [status <id>|cancel <id>]` — 查看、检查或取消后台 Worker\n"
    "- `/learning [days]` — 只读成长分报告（基于现有数据库与 Git 历史）\n"
    "- `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` — 代码级自进化 (RSI)\n"
    "- `/veto-code [--dry-run]` — 回滚最近一次已发布的 RSI 代码提交并安全重启"
)

HELP_TEXT_EN = (
    "Ray Gateway commands (handled directly in Python, zero LLM cost):\n"
    "Tip: Most settings can also be changed in natural language (for example, \"switch to agy\", "
    "\"set autonomous budget to unlimited\", \"send me a card for my API key\", or \"switch language to Chinese\"). "
    "Send `/help config` for the configuration cheat sheet.\n"
    "\n"
    "**Conversation & Control**\n"
    "- `/help` — show this command list (`/help config` for config cheat sheet)\n"
    "- `/status` — daemon, session, model, budget, memory, epoch, and gateway status\n"
    "- `/lang [auto|zh|en]` — show or switch UI language (default `auto` follows OS, live update)\n"
    "- `/display [cot|clean|verbose]` — show or switch card display mode "
    "(default `cot` separate folded CoT + pure reply)\n"
    "- `/stop` — interrupt the active turn in this chat's session\n"
    "- `/new` — start a fresh session (rotates canonical session in DM)\n"
    "- `/bind <path|canonical>` / `/unbind` — bind or unbind a group chat\n"
    "\n"
    "**Models & Automatic Fallback**\n"
    "- `/model [profile|profile:model|name]` — show or switch model/profile (clears cooldown)\n"
    "- `/model fallback [set <p1> [p2 ...]|clear]` — inspect or manage automatic fallback chain\n"
    "- `/providers` — list configured provider profiles (redacted) and fallback chain\n"
    "- `/auth [provider]` — show redacted subscription CLI and API-key auth status\n"
    "\n"
    "**Secure Secret Entry**\n"
    "- `/secret [provider [name]|key <name>|channel <name>|env [VAR]]` — "
    "send a Feishu password-masked secret card (`0600`, never enters chat or memory)\n"
    "\n"
    "**Autonomous Budget & Schedules**\n"
    "- `/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget ...]` — schedules & budget\n"
    "- `/quiet [hours|off]` — pause/widen proactive nudges (`off` clears quiet mode)\n"
    "\n"
    "**Memory, Workers & Self-Evolution**\n"
    "- `/veto [--dry-run]` — revert the most recent assistant-home Git snapshot\n"
    "- `/rollover [--keep N]` (alias `/compact`) — archive current epoch and roll transcript\n"
    "- `/workers [status <id>|cancel <id>]` — list, inspect, or cancel background workers\n"
    "- `/learning [days]` — read-only growth scorecard over existing DBs and Git history\n"
    "- `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` — code-level RSI\n"
    "- `/veto-code [--dry-run]` — revert the latest promoted RSI code commit and restart cleanly"
)

HELP_CONFIG_TEXT_ZH = (
    "Ray（文鳐）配置速查（`/help config`）：\n"
    "你可以直接使用以下斜杠指令，也可以直接用自然语言让 Ray 帮你配置。\n"
    "\n"
    "1. **模型与自动降级（Model & Fallback）**\n"
    "   - 自然语言：“切到 agy”、“把 codex 和 deepseek 设为备用模型”、“清空备用模型”\n"
    "   - 指令：`/model [profile|profile:model]` · `/model fallback` · "
    "`/model fallback set <p1> [p2 ...]` · `/model fallback clear`\n"
    "   - 参数：`providers.json` 的 `fallbacks`（顺序数组）、`fallback_cooldown_seconds`（默认 `180`）\n"
    "\n"
    "2. **自主预算与无限模式（Autonomous Budget & Unlimited）**\n"
    "   - 自然语言：“把自主预算设为无限制”、“把每日后台轮次改到 200，费用不限”、“恢复默认预算”\n"
    "   - 指令：`/cron budget` · `/cron budget unlimited` · `/cron budget default` · "
    "`/cron budget set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]`\n"
    "   - 参数：`unlimited|none|off|inf|∞|null|-1` 均表示无限制；`0` 表示立即拦截；"
    "CLI：`ray cron budget --unlimited|--reset-defaults|--set-turns|--set-runs|--set-cost`\n"
    "\n"
    "3. **飞书密文录入卡（Feishu Secret Card）**\n"
    "   - 自然语言：“给我发张卡片填 deepseek 的 API Key”、“轮换 openai 密钥”、“重新填飞书/telegram 凭据”、"
    "“保存 NOTION_TOKEN”\n"
    "   - 指令：`/secret` · `/secret provider [name]` · `/secret key <name>` · `/secret channel <name>` · "
    "`/secret env [VAR_NAME]`（别名 `secret`，直写 `0600` `~/.ray-fh/secrets.env` 并即时注入运行环境）\n"
    "   - 安全：仅主人可操作，单次随机 nonce（15 分钟过期），直写 `0600` 配置，不入聊天/记忆/上下文；"
    "Ray 主动触发的卡片保存后自动发送脱敏 `[secret-card-saved]` 回执续跑任务（手动 `/secret` 默认静默）\n"
    "\n"
    "4. **显示语言与系统自动检测（Language）**\n"
    "   - 自然语言：“把帮助切到英文”、“恢复跟随系统语言”\n"
    "   - 指令：`/lang [auto|zh|en]`（立即生效，无需重启）\n"
    "   - 优先级：`RAY_LANG` / `FREEHAND_LANG` > `assistant.json[\"language\"]` > "
    "非泛型 POSIX 环境变量 > macOS `AppleLanguages` / Linux `/etc/locale.conf` > `en`\n"
    "\n"
    "5. **卡片显示模式（Display Mode）**\n"
    "   - 指令：`/display [cot|clean|verbose]`（立即生效，无需重启）\n"
    "   - 参数：`assistant.json[\"display_mode\"]`，默认 `cot`（独立一条默认折叠的思考过程卡片 + "
    "独立一条纯净最终回复消息）；`clean`（单卡模式，结束后原地替换为纯净正文，不留思考过程）；"
    "`verbose`（单卡模式，结束后在回复卡片顶部保留折叠思考面板与脚注）\n"
    "\n"
    "6. **静默模式（Quiet Mode）**\n"
    "   - 自然语言：“别打扰我 12 小时”、“恢复主动提醒”\n"
    "   - 指令：`/quiet [hours|off]`（CLI：`ray proactive quiet <hours>`）\n"
    "\n"
    "7. **定时任务与主动生命（Cron & Living Loop）**\n"
    "   - 自然语言：“每天早上 9 点帮我检查一次仓库状态”、“暂停这个定时任务”\n"
    "   - 指令：`/cron [list|run <id>|pause <id>|resume <id>|del <id>]` · "
    "CLI：`ray cron install-living --enable`\n"
    "\n"
    "8. **代码级自进化（RSI）**\n"
    "   - 自然语言：“启动一个 RSI 实验优化某个模块”、“回滚上次代码改动”\n"
    "   - 指令：`/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` · `/veto-code`\n"
    "   - 参数：`FREEHAND_RSI_MODE=auto|confirm`（默认 `auto`）\n"
    "\n"
    "9. **记忆召回与闲时回味（Recall & Savoring）**\n"
    "   - 自然语言：“现在归档当前对话纪元”、“撤销上一轮记忆改动”、“看看最近 30 天成长分”\n"
    "   - 指令：`/rollover [--keep N]` · `/veto [--dry-run]` · `/learning [days]`\n"
    "   - 参数：`assistant.json[\"savoring\"]`（`enabled`, `min_turns`=4, `idle_s`=600）"
)

HELP_CONFIG_TEXT_EN = (
    "Ray Configuration Cheat Sheet (`/help config`):\n"
    "Use the slash commands below directly, or ask Ray in natural language.\n"
    "\n"
    "1. **Model & Fallback**\n"
    "   - Natural language: \"switch to agy\", \"set codex and deepseek as fallbacks\", \"clear fallbacks\"\n"
    "   - Commands: `/model [profile|profile:model]` · `/model fallback` · "
    "`/model fallback set <p1> [p2 ...]` · `/model fallback clear`\n"
    "   - Settings: `providers.json` `fallbacks` (ordered list), `fallback_cooldown_seconds` (default `180`)\n"
    "\n"
    "2. **Autonomous Budget & Unlimited**\n"
    "   - Natural language: \"set autonomous budget to unlimited\", \"set daily turns to 200 and cost unlimited\"\n"
    "   - Commands: `/cron budget` · `/cron budget unlimited` · `/cron budget default` · "
    "`/cron budget set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]`\n"
    "   - Values: `unlimited|none|off|inf|∞|null|-1` disable a cap; `0` blocks immediately; "
    "CLI: `ray cron budget --unlimited|--reset-defaults|--set-turns|--set-runs|--set-cost`\n"
    "\n"
    "3. **Feishu Secret Card**\n"
    "   - Natural language: \"send me a card for deepseek's API key\", \"rotate openai key\", "
    "\"save NOTION_TOKEN\"\n"
    "   - Commands: `/secret` · `/secret provider [name]` · `/secret key <name>` · `/secret channel <name>` · "
    "`/secret env [VAR_NAME]` (alias `secret`, writes `0600` `~/.ray-fh/secrets.env` and injects into live env)\n"
    "   - Security: owner-only, single-use nonce (15 min TTL), direct `0600` write, never enters chat/memory; "
    "Ray-initiated cards emit a redacted `[secret-card-saved]` wakeup (manual `/secret` stays quiet)\n"
    "\n"
    "4. **Interface Language**\n"
    "   - Natural language: \"switch help to Chinese\", \"follow system language\"\n"
    "   - Commands: `/lang [auto|zh|en]` (applies immediately without restart)\n"
    "   - Priority: `RAY_LANG` / `FREEHAND_LANG` > `assistant.json[\"language\"]` > "
    "non-generic POSIX env > macOS `AppleLanguages` / Linux `/etc/locale.conf` > `en`\n"
    "\n"
    "5. **Card Display Mode**\n"
    "   - Commands: `/display [cot|clean|verbose]` (applies immediately without restart)\n"
    "   - Setting: `assistant.json[\"display_mode\"]`, default `cot` (separate collapsed-by-default CoT card + "
    "separate pure final reply message); `clean` (single-card mode, replaces in place with pure final reply only); "
    "`verbose` (single-card mode, keeps collapsed process panel and footer)\n"
    "\n"
    "6. **Quiet Mode**\n"
    "   - Natural language: \"don't disturb me for 12 hours\", \"resume proactive nudges\"\n"
    "   - Commands: `/quiet [hours|off]` (CLI: `ray proactive quiet <hours>`)\n"
    "\n"
    "7. **Cron & Living Loop**\n"
    "   - Natural language: \"check repo status every morning at 9\", \"pause this schedule\"\n"
    "   - Commands: `/cron [list|run <id>|pause <id>|resume <id>|del <id>]` · "
    "CLI: `ray cron install-living --enable`\n"
    "\n"
    "8. **Code-Level RSI**\n"
    "   - Natural language: \"start an RSI experiment\", \"rollback the last code change\"\n"
    "   - Commands: `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]` · `/veto-code`\n"
    "   - Setting: `FREEHAND_RSI_MODE=auto|confirm` (default `auto`)\n"
    "\n"
    "9. **Recall & Savoring**\n"
    "   - Natural language: \"roll over this epoch\", \"undo the last memory edit\", \"show my 30-day scorecard\"\n"
    "   - Commands: `/rollover [--keep N]` · `/veto [--dry-run]` · `/learning [days]`\n"
    "   - Setting: `assistant.json[\"savoring\"]` (`enabled`, `min_turns`=4, `idle_s`=600)"
)

HELP_TEXT = HELP_TEXT_EN
HELP_CONFIG_TEXT = HELP_CONFIG_TEXT_EN


def render_help(*, lang: str | None = None, home: Path | str | Any | None = None) -> str:
    return i18n.tr(HELP_TEXT_ZH, HELP_TEXT_EN, lang=lang, home=home)


def render_help_config(*, lang: str | None = None, home: Path | str | Any | None = None) -> str:
    return i18n.tr(HELP_CONFIG_TEXT_ZH, HELP_CONFIG_TEXT_EN, lang=lang, home=home)


def _handle_lang(rest: str) -> str:
    arg = rest.strip()
    if not arg:
        eff = i18n.resolve_language()
        pref = i18n.get_language_preference()
        override = i18n.active_env_override()
        eff_label = i18n.tr("中文 (zh)", "English (en)", lang=eff)
        lines = [
            i18n.tr(f"当前语言：{eff_label}", f"Current language: {eff_label}", lang=eff),
            i18n.tr(f"偏好设置：`{pref}`（默认 `auto` 跟随系统）",
                    f"Preference: `{pref}` (default `auto` follows OS)", lang=eff),
        ]
        if override is not None:
            env_name, env_val = override
            lines.append(
                i18n.tr(
                    f"环境变量覆盖：`{env_name}={env_val}`（优先级高于配置文件）",
                    f"Environment override: `{env_name}={env_val}` (takes precedence over config)",
                    lang=eff,
                )
            )
        lines.append(i18n.tr("用法：`/lang [auto|zh|en]`", "Usage: `/lang [auto|zh|en]`", lang=eff))
        return "\n".join(lines)
    try:
        pref = i18n.set_language_preference(None, arg)
    except ValueError:
        return i18n.tr(
            "用法：`/lang [auto|zh|en]`（`auto` 跟随系统语言，立即生效）",
            "Usage: `/lang [auto|zh|en]` (`auto` follows OS language; applies immediately)",
        )
    eff = i18n.resolve_language()
    eff_label = i18n.tr("中文 (zh)", "English (en)", lang=eff)
    override = i18n.active_env_override()
    msg = i18n.tr(
        f"语言偏好已设为 `{pref}`（立即生效，无需重启；当前显示：{eff_label}）。",
        f"Language preference set to `{pref}` (applies immediately without restart; active: {eff_label}).",
        lang=eff,
    )
    if override is not None:
        env_name, env_val = override
        msg += "\n" + i18n.tr(
            f"注意：当前环境变量 `{env_name}={env_val}` 优先级更高，移除后将使用 `{pref}`。",
            f"Note: `{env_name}={env_val}` currently overrides the config file; unset it to use `{pref}`.",
            lang=eff,
        )
    return msg


def _handle_display(rest: str) -> str:
    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    arg = rest.strip().lower()
    desc_map = {
        "cot": t(
            "独立一条默认折叠的思考过程卡片 + 独立一条纯净最终回复消息",
            "separate collapsed-by-default CoT card + separate pure final reply message",
        ),
        "clean": t(
            "单卡模式，结束后原地替换为纯净正文（不留思考过程）",
            "single-card mode, replaces in place with pure final reply only",
        ),
        "verbose": t(
            "单卡模式，结束后在回复卡片顶部保留折叠思考面板与脚注",
            "single-card mode, keeps collapsed process panel and footer",
        ),
    }
    if not arg:
        cur = assistant_home.get_display_mode()
        desc = desc_map.get(cur, desc_map["cot"])
        return "\n".join([
            t(f"当前卡片显示模式：`{cur}`（{desc}）", f"Current display mode: `{cur}` ({desc})"),
            t(
                "可选模式：`cot`（默认：独立折叠思考卡 + 纯净回复）、`clean`（单卡纯净正文）、"
                "`verbose`（单卡含折叠面板与脚注）",
                "Modes: `cot` (default: separate folded CoT + pure reply), `clean` (single-card pure reply), "
                "`verbose` (single-card with panel and footer)",
            ),
            t("用法：`/display [cot|clean|verbose]`（立即生效，无需重启）",
              "Usage: `/display [cot|clean|verbose]` (applies immediately without restart)"),
        ])
    try:
        mode = assistant_home.set_display_mode(arg)
    except ValueError:
        return t(
            "用法：`/display [cot|clean|verbose]`（`cot` 默认：独立折叠思考卡 + 纯净回复，"
            "`clean` 单卡纯净正文，`verbose` 单卡含折叠面板与脚注）",
            "Usage: `/display [cot|clean|verbose]` (`cot` default: separate folded CoT + pure reply, "
            "`clean` single-card pure reply, `verbose` single-card with panel and footer)",
        )
    if mode == "cot":
        return t(
            "卡片显示模式已设为 `cot`（立即生效，默认：独立一条默认折叠的思考过程卡片 + 独立一条纯净最终回复消息）。",
            "Display mode set to `cot` (applies immediately; separate folded CoT card + separate pure final reply).",
        )
    if mode == "clean":
        return t(
            "卡片显示模式已设为 `clean`（立即生效，单卡模式，结束后原地替换为纯净正文，不留思考过程）。",
            "Display mode set to `clean` (applies immediately; single-card mode replaces in place with pure reply).",
        )
    return t(
        "卡片显示模式已设为 `verbose`（立即生效，单卡模式，结束后在回复卡片顶部保留折叠思考面板与脚注）。",
        "Display mode set to `verbose` (applies immediately; single-card mode keeps collapsed panel and footer).",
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
    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    persistent = bool(getattr(hub, "persistent", False))
    day_label = bud.get("day") or t("今日", "today")
    lines = [
        t(f"守护进程：{'常驻' if persistent else '临时'}",
          f"Daemon: {'persistent' if persistent else 'ephemeral'}"),
        t(f"通道连接：{summary['connected']}/{summary['total']} 在线",
          f"Adapters: {summary['connected']}/{summary['total']} connected"),
        t(
            f"后台 Worker：{wk.get('running', 0)} 运行中，{wk.get('queued', 0)} 排队中"
            f"（上限 {wk.get('max_concurrent', 4)}，共 {wk.get('total', 0)}）",
            f"Workers: {wk.get('running', 0)} running, {wk.get('queued', 0)} queued "
            f"(max {wk.get('max_concurrent', 4)}, {wk.get('total', 0)} total)",
        ),
        t(f"定时任务：{sch.get('enabled', 0)} 启用，{sch.get('paused', 0)} 暂停",
          f"Schedules: {sch.get('enabled', 0)} enabled, {sch.get('paused', 0)} paused"),
        t(f"自主预算（{day_label}）：{budget_mod.format_summary(bud, compact=True, lang=lang)}",
          f"Autonomous budget ({day_label}): {budget_mod.format_summary(bud, compact=True, lang=lang)}"),
        t(f"灵感池：{ideas.get('open', 0)} 待探索，{ideas.get('exploring', 0)} 探索中",
          f"Ideas: {ideas.get('open', 0)} open, {ideas.get('exploring', 0)} exploring"),
        t(
            f"RSI（{rsi_info.get('mode', 'auto')}）：{rsi_info.get('promoted', 0)} 已发布，"
            f"{rsi_info.get('awaiting_confirm', 0)} 待确认，{rsi_info.get('rolled_back', 0)} 已回滚",
            f"RSI ({rsi_info.get('mode', 'auto')}): {rsi_info.get('promoted', 0)} promoted, "
            f"{rsi_info.get('awaiting_confirm', 0)} awaiting, {rsi_info.get('rolled_back', 0)} rolled back",
        ),
        t(f"纪元：{mem.get('epoch_id', 1)}（已滚动 {mem.get('rollovers', 0)} 次）",
          f"Epoch: {mem.get('epoch_id', 1)} (rollovers: {mem.get('rollovers', 0)})"),
        t(f"记忆库：{mem.get('episodes', 0)} 条，覆盖 {mem.get('sessions', 0)} 个会话",
          f"Memory: {mem.get('episodes', 0)} episodes across {mem.get('sessions', 0)} session(s)"),
    ]
    git_head = mem.get("git_head") or ""
    if mem.get("git_initialized"):
        head_label = f" @ {git_head}" if git_head else ""
        lines.append(t(f"快照：{mem.get('git_commits', 0)} 次提交{head_label}",
                       f"Snapshots: {mem.get('git_commits', 0)} commit(s){head_label}"))
    else:
        lines.append(t("快照：未初始化", "Snapshots: not initialized"))
    if controller is None:
        binding = manager.store.get_binding(msg.platform, msg.chat_id) if not msg.is_dm else None
        if not msg.is_dm and not binding:
            lines.append(t("会话：未绑定群聊（使用 `/bind canonical` 或 `/bind <path>`）",
                           "Session: unbound group (use `/bind canonical` or `/bind <path>`)"))
        else:
            lines.append(t("会话：尚未创建", "Session: not yet started"))
    else:
        st = controller.state()
        title = st.get("title") or t("未命名", "untitled")
        lines.append(t(f"会话：`{st['id']}`（{title}）", f"Session: `{st['id']}` ({title})"))
        lines.append(t(f"状态：{'运行中' if st.get('busy') else '空闲'}",
                       f"Status: {'busy' if st.get('busy') else 'idle'}"))
        active_prof = prov_info.get("active") or ""
        prof_tag = f" [profile={active_prof}]" if active_prof else ""
        model_label = st.get("model") or t("（未设置）", "(unset)")
        lines.append(t(f"模型：`{model_label}`（{st.get('provider')}）{prof_tag}",
                       f"Model: `{model_label}` ({st.get('provider')}){prof_tag}"))
        lines.append(t(f"工作目录：`{st.get('cwd')}`", f"Working dir: `{st.get('cwd')}`"))
    return "\n".join(lines)


def _handle_veto(rest: str) -> str:
    tokens = rest.split()
    dry_run = "--dry-run" in tokens or "dry-run" in tokens
    res = assistant_home.AssistantHome().veto_last_turn(dry_run=dry_run)
    if not res.get("ok"):
        return str(res.get("error") or i18n.tr("回滚失败。", "Veto failed."))
    files = ", ".join(res.get("files") or []) or i18n.tr("（无文件差异）", "(no file diff)")
    if dry_run:
        return i18n.tr(
            f"将回滚提交 `{res['reverted_short']}`（{res['reverted_subject']}）→ `{res['target_short']}`。\n"
            f"文件：{files}",
            f"Would revert commit `{res['reverted_short']}` ({res['reverted_subject']}) "
            f"→ `{res['target_short']}`.\nFiles: {files}",
        )
    return i18n.tr(
        f"已回滚提交 `{res['reverted_short']}`（{res['reverted_subject']}）→ `{res['target_short']}`。\n"
        f"文件：{files}",
        f"Reverted commit `{res['reverted_short']}` ({res['reverted_subject']}) "
        f"→ `{res['target_short']}`.\nFiles: {files}",
    )


def _handle_rollover(manager: Any, msg: InboundMessage, rest: str) -> str:
    controller = manager.resolve_controller(msg, create=False)
    if controller is None:
        return i18n.tr("当前没有可归档的活跃会话。", "No active session to roll over yet.")
    keep_turns: int | None = None
    tokens = rest.split()
    for i, tok in enumerate(tokens):
        if tok == "--keep" and i + 1 < len(tokens):
            try:
                keep_turns = max(0, int(tokens[i + 1]))
            except ValueError:
                return i18n.tr("用法：`/rollover [--keep N]`", "Usage: `/rollover [--keep N]`")
        elif tok.startswith("--keep="):
            try:
                keep_turns = max(0, int(tok.split("=", 1)[1]))
            except ValueError:
                return i18n.tr("用法：`/rollover [--keep N]`", "Usage: `/rollover [--keep N]`")
    res = rolling.rollover_controller(controller, force=True, reason="manual", keep_turns=keep_turns)
    if not res.get("rolled"):
        detail = res.get("error") or res.get("reason") or "skipped"
        return i18n.tr(f"已跳过滚动：{detail}", f"Rollover skipped: {detail}")
    return i18n.tr(
        f"已滚动纪元 {res['previous_epoch']} → 纪元 {res['epoch_id']}"
        f"（归档 {res['rolled_turns']} 轮，原样保留 {res['kept_turns']} 轮）。\n"
        f"快照：`{res['snapshot']}`",
        f"Rolled Epoch {res['previous_epoch']} → Epoch {res['epoch_id']} "
        f"({res['rolled_turns']} archived, {res['kept_turns']} kept verbatim).\n"
        f"Snapshot: `{res['snapshot']}`",
    )


def _handle_workers(manager: Any, rest: str) -> str:
    from freehand.assistant import workers as workers_mod

    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    wm = getattr(manager.hub, "workers", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub in ("status", "show"):
        if len(tokens) < 2:
            return t("用法：`/workers status <id>`", "Usage: `/workers status <id>`")
        wid = tokens[1]
        try:
            rec = wm.get_worker(wid) if wm is not None else workers_mod.readonly_get(wid)
        except workers_mod.WorkerError as exc:
            return str(exc)
        if rec is None:
            return t(f"未找到匹配的 Worker：`{wid}`。", f"No worker matches `{wid}`.")
        lines = [
            f"Worker `{rec['id']}` — **{rec['title']}**",
            t(f"状态：`{rec['status']}`", f"Status: `{rec['status']}`"),
            t(f"工作目录：`{rec['cwd']}`", f"Working dir: `{rec['cwd']}`"),
        ]
        if rec.get("session_id"):
            lines.append(t(f"会话：`{rec['session_id']}`", f"Session: `{rec['session_id']}`"))
        if rec.get("result_summary"):
            lines.append(t(f"摘要：{rec['result_summary']}", f"Summary: {rec['result_summary']}"))
        if rec.get("error"):
            lines.append(t(f"错误：{rec['error']}", f"Error: {rec['error']}"))
        if rec.get("reported_iso"):
            lines.append(t(f"汇报时间：{rec['reported_iso']}", f"Reported: {rec['reported_iso']}"))
        return "\n".join(lines)

    if sub == "cancel":
        if len(tokens) < 2:
            return t("用法：`/workers cancel <id>`", "Usage: `/workers cancel <id>`")
        if wm is None:
            return t("Worker 管理器未启用。", "Worker manager is not active.")
        wid = tokens[1]
        try:
            res = wm.cancel(wid)
        except workers_mod.WorkerError as exc:
            return str(exc)
        rec = res["worker"]
        if res.get("already_terminal"):
            return t(
                f"Worker `{rec['id']}` 已处于 `{rec['status']}` 状态。",
                f"Worker `{rec['id']}` is already `{rec['status']}`.",
            )
        return t(
            f"已请求取消 Worker `{rec['id']}`（状态：`{rec['status']}`）。",
            f"Cancel requested for worker `{rec['id']}` (status: `{rec['status']}`).",
        )

    status_filter = "all"
    if sub == "list" and len(tokens) >= 2:
        status_filter = tokens[1].lower()
    elif sub in ("all", "active", "done"):
        status_filter = sub
    elif tokens:
        return t(
            "用法：`/workers [list [all|active|done]|status <id>|cancel <id>]`",
            "Usage: `/workers [list [all|active|done]|status <id>|cancel <id>]`",
        )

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
    header = t(
        f"后台 Worker（{summary.get('running', 0)} 运行中，{summary.get('queued', 0)} 排队中，"
        f"上限 {summary.get('max_concurrent', 4)}，共 {summary.get('total', 0)}）：",
        f"Workers ({summary.get('running', 0)} running, {summary.get('queued', 0)} queued, "
        f"max {summary.get('max_concurrent', 4)}, {summary.get('total', 0)} total):",
    )
    if not items:
        return f"{header}\n" + t("（无）", "(none)")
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

    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    sm = getattr(manager.hub, "scheduler", None)
    bt = getattr(manager.hub, "budget", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub == "budget":
        b_args = tokens[1:]
        if not b_args:
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return budget_mod.format_summary(bud, lang=lang)
        b_sub = b_args[0].lower()
        if b_sub in ("unlimited", "off", "none"):
            budget_mod.update_budget_config(unlimited=True)
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return (
                t("自主预算已设为无限制。\n", "Autonomous budget set to unlimited.\n")
                + budget_mod.format_summary(bud, lang=lang)
            )
        if b_sub in ("default", "reset", "defaults"):
            budget_mod.update_budget_config(reset_defaults=True)
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return (
                t("自主预算已恢复默认值。\n", "Autonomous budget reset to defaults.\n")
                + budget_mod.format_summary(bud, lang=lang)
            )
        if b_sub == "set":
            kwargs: dict[str, Any] = {}
            for pair in b_args[1:]:
                if "=" not in pair:
                    return t(
                        "用法：`/cron budget set [turns=<N|unlimited>] "
                        "[runs=<N|unlimited>] [cost=<X|unlimited>]`",
                        "Usage: `/cron budget set [turns=<N|unlimited>] "
                        "[runs=<N|unlimited>] [cost=<X|unlimited>]`",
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
                    return t(
                        f"未知预算字段 `{key}`，请使用 `turns`、`runs` 或 `cost`。",
                        f"Unknown budget field `{key}`. Use `turns`, `runs`, or `cost`.",
                    )
            if not kwargs:
                return t(
                    "用法：`/cron budget set [turns=<N|unlimited>] "
                    "[runs=<N|unlimited>] [cost=<X|unlimited>]`",
                    "Usage: `/cron budget set [turns=<N|unlimited>] "
                    "[runs=<N|unlimited>] [cost=<X|unlimited>]`",
                )
            try:
                budget_mod.update_budget_config(**kwargs)
            except ValueError as exc:
                return t(f"预算参数无效：{exc}", f"Invalid budget value: {exc}")
            bud = bt.status() if bt is not None else budget_mod.readonly_status()
            return (
                t("自主预算已更新。\n", "Autonomous budget updated.\n")
                + budget_mod.format_summary(bud, lang=lang)
            )
        return t(
            "用法：`/cron budget [unlimited|default|reset|"
            "set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]]`",
            "Usage: `/cron budget [unlimited|default|reset|"
            "set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]]`",
        )

    if sub == "run":
        if len(tokens) < 2:
            return t("用法：`/cron run <id>`", "Usage: `/cron run <id>`")
        if sm is None:
            return t("调度器未启用。", "Scheduler is not active.")
        try:
            res = sm.trigger_schedule(tokens[1], trigger_kind="manual", wait=False)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        if res.get("skipped"):
            return t(
                f"任务 `{res['schedule']['id']}` 已被 `check_cmd` 跳过（零 LLM 开销）。",
                f"Schedule `{res['schedule']['id']}` skipped by `check_cmd` (zero LLM cost).",
            )
        if res.get("blocked"):
            return t(
                f"任务 `{res['schedule']['id']}` 已被自主预算守卫拦截。",
                f"Schedule `{res['schedule']['id']}` blocked by autonomous budget guard.",
            )
        return t(
            f"已触发任务 `{res['schedule']['id']}`（{res.get('status') or 'completed'}）。",
            f"Triggered schedule `{res['schedule']['id']}` ({res.get('status') or 'completed'}).",
        )

    if sub in ("pause", "disable"):
        if len(tokens) < 2:
            return t("用法：`/cron pause <id>`", "Usage: `/cron pause <id>`")
        if sm is None:
            return t("调度器未启用。", "Scheduler is not active.")
        try:
            rec = sm.set_enabled(tokens[1], False)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return t(
            f"已暂停任务 `{rec['id']}`（{rec['name']}）。",
            f"Paused schedule `{rec['id']}` ({rec['name']}).",
        )

    if sub in ("resume", "enable"):
        if len(tokens) < 2:
            return t("用法：`/cron resume <id>`", "Usage: `/cron resume <id>`")
        if sm is None:
            return t("调度器未启用。", "Scheduler is not active.")
        try:
            rec = sm.set_enabled(tokens[1], True)
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return t(
            f"已恢复任务 `{rec['id']}`（{rec['name']}）。",
            f"Resumed schedule `{rec['id']}` ({rec['name']}).",
        )

    if sub in ("del", "delete", "rm"):
        if len(tokens) < 2:
            return t("用法：`/cron del <id>`", "Usage: `/cron del <id>`")
        if sm is None:
            return t("调度器未启用。", "Scheduler is not active.")
        try:
            res = sm.delete_schedule(tokens[1])
        except sched_mod.ScheduleError as exc:
            return str(exc)
        return t(
            f"已删除任务 `{res['id']}`（{res['name']}）。",
            f"Deleted schedule `{res['id']}` ({res['name']}).",
        )

    if sub != "list":
        return t(
            "用法：`/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget]`",
            "Usage: `/cron [list|run <id>|pause <id>|resume <id>|del <id>|budget]`",
        )

    items = sm.list_schedules() if sm is not None else sched_mod.readonly_list()
    bud = bt.status() if bt is not None else budget_mod.readonly_status()
    header = t(
        f"定时任务（{sum(1 for s in items if s['enabled'])} 启用，"
        f"{sum(1 for s in items if not s['enabled'])} 暂停）· "
        f"预算：{budget_mod.format_summary(bud, compact=True, lang=lang)}",
        f"Schedules ({sum(1 for s in items if s['enabled'])} enabled, "
        f"{sum(1 for s in items if not s['enabled'])} paused) · "
        f"Budget: {budget_mod.format_summary(bud, compact=True, lang=lang)}",
    )
    if not items:
        return f"{header}\n" + t("（无）", "(none)")
    lines = [header]
    for s in items[:15]:
        state = "on" if s["enabled"] else "paused"
        spec = (
            s["expr"]
            or (f"every {s['interval_s']:g}s" if s.get("interval_s") else s.get("watch_path") or s["kind"])
        )
        last = f" last={s['last_status']}" if s.get("last_status") else ""
        lines.append(f"- `{s['id']}` [{s['kind']}:{state}] {s['name']} ({spec}, target={s['target']}{last})")
    return "\n".join(lines)


def _handle_veto_code(manager: Any, rest: str) -> str:
    from freehand.assistant import rsi as rsi_mod

    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    rm = getattr(manager.hub, "rsi", None)
    if rm is None:
        return t("RSI 管理器未启用。", "RSI manager is not active.")
    tokens = rest.split()
    dry_run = "--dry-run" in tokens or "dry-run" in tokens
    try:
        res = rm.veto_last_code_change(dry_run=dry_run, detach=not dry_run)
    except rsi_mod.RsiError as exc:
        return str(exc)
    if not res.get("ok"):
        return str(res.get("error") or t("代码回滚失败。", "veto-code failed."))
    rev = str(res.get("reverted_commit") or "")[:8]
    rb = str(res.get("rollback_commit") or "")[:8]
    if dry_run:
        return t(
            f"将回滚 RSI `{res.get('exp_id')}`（`{rev}` → `{rb}`）。",
            f"Would revert RSI `{res.get('exp_id')}` (`{rev}` → `{rb}`).",
        )
    return t(
        f"正在通过外部 Watchdog 回滚 RSI `{res.get('exp_id')}`（`{rev}` → `{rb}`）。",
        f"Rolling back RSI `{res.get('exp_id')}` (`{rev}` → `{rb}`) via external Watchdog.",
    )


def _handle_rsi(manager: Any, rest: str) -> str:
    from freehand.assistant import rsi as rsi_mod

    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    rm = getattr(manager.hub, "rsi", None)
    tokens = rest.split()
    sub = tokens[0].lower() if tokens else "list"

    if sub == "veto":
        return _handle_veto_code(manager, " ".join(tokens[1:]))

    if sub == "status":
        st = rm.status() if rm is not None else rsi_mod.readonly_summary()
        return t(
            f"RSI 模式：`{st.get('mode', 'auto')}`\n"
            f"实验：{st.get('promoted', 0)} 已发布，{st.get('awaiting_confirm', 0)} 待确认，"
            f"{st.get('running', 0)} 运行中，{st.get('rolled_back', 0)} 已回滚，"
            f"{st.get('rejected', 0)} 已拒绝",
            f"RSI mode: `{st.get('mode', 'auto')}`\n"
            f"Experiments: {st.get('promoted', 0)} promoted, {st.get('awaiting_confirm', 0)} awaiting, "
            f"{st.get('running', 0)} active, {st.get('rolled_back', 0)} rolled back, "
            f"{st.get('rejected', 0)} rejected",
        )

    if sub == "run":
        hypothesis = rest[len(tokens[0]):].strip()
        if not hypothesis:
            return t("用法：`/rsi run <hypothesis>`", "Usage: `/rsi run <hypothesis>`")
        if rm is None:
            return t("RSI 管理器未启用。", "RSI manager is not active.")
        try:
            res = rm.run_experiment(hypothesis, source="owner:gateway", wait=False)
        except rsi_mod.RsiError as exc:
            return str(exc)
        exp = res["experiment"]
        return t(
            f"已启动 RSI 实验 `{exp['id']}`（mode=`{exp['mode']}`，base=`{exp['base_commit'][:8]}`）。\n"
            "正在隔离 git worktree 中执行，验证完成后将自动汇报结果。",
            f"Started RSI experiment `{exp['id']}` (mode=`{exp['mode']}`, base=`{exp['base_commit'][:8]}`).\n"
            "Working in isolated git worktree; results and verification will be reported automatically.",
        )

    if sub == "promote":
        if len(tokens) < 2:
            return t("用法：`/rsi promote <id>`", "Usage: `/rsi promote <id>`")
        if rm is None:
            return t("RSI 管理器未启用。", "RSI manager is not active.")
        try:
            res = rm.promote_experiment(tokens[1], detach=True)
        except rsi_mod.RsiError as exc:
            return str(exc)
        return t(
            f"正在通过外部 Watchdog 发布 RSI `{res.get('exp_id', tokens[1])}`。",
            f"Promoting RSI `{res.get('exp_id', tokens[1])}` via external Watchdog.",
        )

    if sub == "reject":
        if len(tokens) < 2:
            return t("用法：`/rsi reject <id>`", "Usage: `/rsi reject <id>`")
        if rm is None:
            return t("RSI 管理器未启用。", "RSI manager is not active.")
        try:
            res = rm.reject_experiment(tokens[1], reason="Rejected via gateway.")
        except rsi_mod.RsiError as exc:
            return str(exc)
        return t(
            f"已拒绝 RSI `{res['experiment']['id']}` 并清理 worktree。",
            f"Rejected RSI `{res['experiment']['id']}` and cleaned up worktree.",
        )

    if sub != "list":
        return t(
            "用法：`/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]`",
            "Usage: `/rsi [list|status|run <hypothesis>|promote <id>|reject <id>|veto]`",
        )

    items = rm.list_experiments(limit=10) if rm is not None else rsi_mod.readonly_list(limit=10)
    st = rm.readonly_summary(limit=5) if rm is not None else rsi_mod.readonly_summary(limit=5)
    header = t(
        f"RSI（{st.get('mode', 'auto')}）：{st.get('promoted', 0)} 已发布，"
        f"{st.get('awaiting_confirm', 0)} 待确认，{st.get('rolled_back', 0)} 已回滚",
        f"RSI ({st.get('mode', 'auto')}): {st.get('promoted', 0)} promoted, "
        f"{st.get('awaiting_confirm', 0)} awaiting, {st.get('rolled_back', 0)} rolled back",
    )
    if not items:
        return f"{header}\n" + t("（无）", "(none)")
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
            return render_help_config()
        return render_help()
    if cmd in ("/lang", "/language"):
        return _handle_lang(rest)
    if cmd == "/display":
        return _handle_display(rest)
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
    lang = i18n.resolve_language()
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    if cmd == "/learning":
        from freehand.assistant import learning as learning_mod
        tok = rest.split()[0] if rest.split() else "30"
        days = int(tok) if tok.isdigit() and int(tok) > 0 else 30
        return learning_mod.format_learning_scorecard(
            learning_mod.compute_learning_scorecard(days=days), lang=lang
        )
    if cmd == "/quiet":
        arg = rest.strip().lower()
        if arg in ("off", "clear", "0", "resume"):
            res = assistant_home.set_quiet_mode(0.0)
            return t(
                f"已关闭静默模式（冷却系数重置为 {res['nudge_cooldown_factor']:g}x）。",
                f"Quiet mode cleared (cooldown factor reset to {res['nudge_cooldown_factor']:g}x).",
            )
        hours = 24.0
        if arg:
            try:
                hours = float(arg)
            except ValueError:
                return t("用法：`/quiet [hours|off]`", "Usage: `/quiet [hours|off]`")
        res = assistant_home.set_quiet_mode(hours=hours)
        return t(
            f"已开启静默模式，持续至 {res['quiet_until_iso']}（主动提醒冷却系数：{res['nudge_cooldown_factor']:g}x）。",
            f"Quiet mode enabled until {res['quiet_until_iso']} "
            f"(proactive cooldown factor: {res['nudge_cooldown_factor']:g}x).",
        )
    if cmd == "/stop":
        controller = manager.peek_controller(msg)
        if controller is None or not controller.busy:
            return t("当前会话没有正在运行的任务。", "Nothing is running in this session.")
        controller.interrupt()
        return t("已请求停止。", "Stop requested.")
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
            return t(
                "尚未配置任何模型配置。可使用 `ray provider add <name> ...` 添加。",
                "No provider profiles configured yet. Add one with `ray provider add <name> ...`.",
            )
        active_name = summary.get("active") or t("无", "none")
        lines = [t(f"模型配置列表（当前：`{active_name}`）：", f"Provider profiles (active: `{active_name}`):")]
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
            model_val = p.get("model") or t("（未设置）", "(unset)")
            lines.append(
                f"- `{p['name']}`{mark} [{p.get('protocol')}] model=`{model_val}`"
                f"{extra_txt} ({key_state})"
            )
        fbs = summary.get("fallbacks") or []
        if fbs:
            cd = float(summary.get("fallback_cooldown_seconds") or 0.0)
            chain = " → ".join(f"`{n}`" for n in fbs)
            lines.append(t(f"备用降级链：{chain}（冷却={cd:g}s）", f"Fallbacks: {chain} (cooldown={cd:g}s)"))
        return "\n".join(lines)
    if cmd == "/secret":
        if not msg.is_dm:
            return t(
                "出于安全考虑，请私聊机器人使用 `/secret` 录入凭据（群聊已禁用）。",
                "For security, run `/secret` in a direct message with the bot (disabled in group chats).",
            )
        if msg.platform != "feishu":
            return t(
                "交互式密文录入卡片目前仅支持飞书。\n"
                "在当前通道请使用 CLI 安全配置：\n"
                "- `ray auth login <provider>`\n"
                "- `printf '%s' \"$KEY\" | ray provider add <name> ... --api-key-stdin --use`\n"
                "- `printf '%s' \"$SECRET\" | ray gateway add-channel <platform> --secret-stdin <key> --reload`",
                "Interactive password-masked secret cards are supported on Feishu only.\n"
                "Here, configure secrets safely via CLI:\n"
                "- `ray auth login <provider>`\n"
                "- `printf '%s' \"$KEY\" | ray provider add <name> ... --api-key-stdin --use`\n"
                "- `printf '%s' \"$SECRET\" | ray gateway add-channel <platform> --secret-stdin <key> --reload`",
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
                return t(
                    "用法：`/secret channel <feishu|telegram|discord|slack|dingtalk|email>`",
                    "Usage: `/secret channel <feishu|telegram|discord|slack|dingtalk|email>`",
                )
            kind, target = "channel", tokens[1].lower()
        elif tokens[0].lower() in ("env", "secret"):
            kind, target = "env", (tokens[1] if len(tokens) >= 2 else "")
        else:
            return t(
                "用法：`/secret [provider [name]|key <name>|channel <name>|env [VAR_NAME]]`",
                "Usage: `/secret [provider [name]|key <name>|channel <name>|env [VAR_NAME]]`",
            )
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
            return t(f"发送密文录入卡失败：{exc}", f"Could not send secret card: {exc}")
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
                chain = " → ".join(f"`{n}`" for n in cfg["fallbacks"]) or t("（无）", "(none)")
                active_p = cfg["active"] or t("无", "none")
                cd = cfg["fallback_cooldown_seconds"]
                lines = [
                    t(f"主配置：`{active_p}`", f"Primary profile: `{active_p}`"),
                    t(f"备用降级链：{chain}（冷却={cd:g}s）", f"Fallback chain: {chain} (cooldown={cd:g}s)"),
                ]
                if fb_state is not None:
                    fs = fb_state.status()
                    if fs.get("degraded"):
                        fb_act = fs["active_fallback"] or t("无", "none")
                        lines.append(t(
                            f"降级中：当前备用 `{fb_act}`"
                            f"（{fs['cooldown_remaining_s']:g}s 后探测恢复主模型；原因：{fs['last_reason']}）",
                            f"Degraded: active fallback `{fb_act}` "
                            f"(retry primary in {fs['cooldown_remaining_s']:g}s; reason: {fs['last_reason']})",
                        ))
                return "\n".join(lines)
            if fb_sub == "clear":
                store.clear_fallbacks()
                if fb_state is not None:
                    fb_state.clear()
                return t("已清空备用模型降级链。", "Fallback model chain cleared.")
            if fb_sub == "set":
                names = tokens[2:]
                if not names:
                    return t(
                        "用法：`/model fallback set <p1> [p2 ...]`",
                        "Usage: `/model fallback set <p1> [p2 ...]`",
                    )
                try:
                    res = store.set_fallbacks(names)
                except asst_providers.ProviderError as exc:
                    return t(f"无法设置备用模型链：{exc}", f"Could not set fallbacks: {exc}")
                chain = " → ".join(f"`{n}`" for n in res["fallbacks"])
                cd = res["fallback_cooldown_seconds"]
                return t(
                    f"备用降级链已更新：{chain}（冷却={cd:g}s）。",
                    f"Fallback chain updated: {chain} (cooldown={cd:g}s).",
                )
            return t(
                "用法：`/model fallback [set <p1> [p2 ...]|clear]`",
                "Usage: `/model fallback [set <p1> [p2 ...]|clear]`",
            )
        controller = manager.resolve_controller(msg, create=msg.is_dm)
        if controller is None:
            return t(
                "当前会话尚未绑定。请先发送一条消息或执行 `/bind canonical`。",
                "No session is bound to this chat yet. Send a message or run `/bind canonical` first.",
            )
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
            model_val = st.get("model") or t("（未设置）", "(unset)")
            lines = [t(f"当前模型：`{model_val}`（{st.get('provider')}）{extra_txt}",
                       f"Current model: `{model_val}` ({st.get('provider')}){extra_txt}")]
            if active:
                lines.append(t(f"主配置：`{active}`", f"Primary profile: `{active}`"))
            fbs = summary.get("fallbacks") or []
            if fbs:
                cd = float(summary.get("fallback_cooldown_seconds") or 0.0)
                chain = " → ".join(f"`{n}`" for n in fbs)
                lines.append(t(f"备用降级链：{chain}（冷却={cd:g}s）", f"Fallbacks: {chain} (cooldown={cd:g}s)"))
            if fb_state is not None:
                fs = fb_state.status()
                if fs.get("degraded"):
                    fb_act = fs["active_fallback"] or t("无", "none")
                    lines.append(t(
                        f"降级中：当前备用 `{fb_act}`"
                        f"（{fs['cooldown_remaining_s']:g}s 后探测恢复主模型；原因：{fs['last_reason']}）",
                        f"Degraded: active fallback `{fb_act}` "
                        f"(retry primary in {fs['cooldown_remaining_s']:g}s; reason: {fs['last_reason']})",
                    ))
            return "\n".join(lines)
        prof_part, sep, model_part = arg.partition(":")
        candidate_prof = prof_part.strip().lower()
        known_profiles = {p["name"] for p in store.list_profiles()}
        if candidate_prof in known_profiles:
            try:
                chosen_model = model_part.strip() or None if sep else None
                hub_url = str(getattr(manager.hub, "url", "") or "").rstrip("/")
                hub_token = str(
                    getattr(manager.hub, "bridge_token", "") or getattr(manager.hub, "token", "") or ""
                )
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
                return t(f"无法切换模型配置：{exc}", f"Could not switch provider profile: {exc}")
            suffix = t("（将在当前轮结束后生效）", " (will apply after the current turn finishes)") if (
                res.get("deferred")
            ) else ""
            extras = []
            if prof.get("effort"):
                extras.append(f"effort={prof['effort']}")
            if prof.get("engine"):
                extras.append(f"engine={prof['engine']}")
            extra_txt = f", {', '.join(extras)}" if extras else ""
            model_val = prof.get("model") or t("（未设置）", "(unset)")
            return t(
                f"已切换至配置 `{prof['name']}`"
                f"（`{prof.get('protocol')}`，model=`{model_val}`{extra_txt}）{suffix}。",
                f"Switched to profile `{prof['name']}` "
                f"(`{prof.get('protocol')}`, model=`{model_val}`{extra_txt}){suffix}.",
            )
        try:
            controller.configure("model", arg)
            if fb_state is not None:
                fb_state.clear()
        except Exception as exc:  # noqa: BLE001
            return t(f"无法切换模型：{exc}", f"Could not switch model: {exc}")
        suffix = t("（将在当前轮结束后生效）", " (will apply after the current turn finishes)") if (
            controller.busy
        ) else ""
        return t(f"模型已设为 `{arg}`{suffix}。", f"Model set to `{arg}`{suffix}.")
    if cmd == "/new":
        if msg.is_dm:
            c = manager.hub.ensure_assistant_session(reset=True)
            return t(f"已开启新的主生命流会话 `{c.dir.name}`。", f"Started fresh canonical session `{c.dir.name}`.")
        binding = manager.store.get_binding(msg.platform, msg.chat_id)
        if binding is None:
            return t(
                "当前群聊尚未绑定。请先使用 `/bind canonical` 或 `/bind <path>`。",
                "This group chat is not bound. Use `/bind canonical` or `/bind <path>` first.",
            )
        if binding.get("mode") == "canonical":
            c = manager.hub.ensure_assistant_session(reset=True)
            return t(f"已开启新的主生命流会话 `{c.dir.name}`。", f"Started fresh canonical session `{c.dir.name}`.")
        folder = Path(binding["path"])
        c = manager.create_bound_session(folder)
        manager.store.update_binding_session(msg.platform, msg.chat_id, c.dir.name)
        return t(
            f"已为 `{folder}` 开启新会话 `{c.dir.name}`。",
            f"Started fresh session `{c.dir.name}` for `{folder}`.",
        )
    if cmd == "/bind":
        if msg.is_dm:
            if len(parts) < 3:
                return t(
                    "主人私聊始终路由至主生命流会话。绑定群聊请用：`/bind <chat_id> <path|canonical>`。",
                    "Owner DMs always route to the canonical assistant session. "
                    "For a group: `/bind <chat_id> <path|canonical>`.",
                )
            target_chat, target = parts[1], text.split(None, 2)[2].strip()
        else:
            if len(parts) < 2:
                return t("用法：`/bind <path|canonical>`", "Usage: `/bind <path|canonical>`")
            target_chat, target = msg.chat_id, rest
        try:
            if target.lower() == "canonical":
                rec = manager.store.bind_chat(msg.platform, target_chat, "canonical")
                return t(
                    f"已将 `{msg.platform}:{target_chat}` 绑定至主生命流会话。",
                    f"Bound `{msg.platform}:{target_chat}` to canonical assistant session.",
                )
            rec = manager.store.bind_chat(msg.platform, target_chat, "project", path=target)
            return t(
                f"已将 `{msg.platform}:{target_chat}` 绑定至 `{rec['path']}`。",
                f"Bound `{msg.platform}:{target_chat}` to `{rec['path']}`.",
            )
        except ValueError as exc:
            return t(f"绑定失败：{exc}", f"Bind failed: {exc}")
    if cmd == "/unbind":
        if msg.is_dm:
            target_chat = parts[1] if len(parts) >= 2 else ""
            if not target_chat:
                return t(
                    "主人私聊始终路由至主生命流会话。解绑群聊请用：`/unbind <chat_id>`。",
                    "Owner DMs always route to the canonical assistant session. Use `/unbind <chat_id>` for a group.",
                )
        else:
            target_chat = msg.chat_id
        ok = manager.store.unbind_chat(msg.platform, target_chat)
        if ok:
            return t(f"已解绑 `{msg.platform}:{target_chat}`。", f"Unbound `{msg.platform}:{target_chat}`.")
        return t(f"未找到 `{msg.platform}:{target_chat}` 的绑定记录。",
                 f"No binding found for `{msg.platform}:{target_chat}`.")
    return None
