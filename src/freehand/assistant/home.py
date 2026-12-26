"""Persistent assistant home layout, local Git versioning, 1-turn veto, and canonical session management.

State lives under $FREEHAND_ASSISTANT_HOME (default ~/.ray-fh), kept separate from upstream
~/.freehand so FreeHand's core files remain clean and future Ray phases drop into the same home.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fnmatch
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand import session
from freehand.runtime import osutil

DEFAULT_ASSISTANT_NAME = "Ray"
CANONICAL_TITLE = f"主生命流 · {DEFAULT_ASSISTANT_NAME}"
DEFAULT_DAEMON_PORT = 18790
DEFAULT_MAX_FILE_CHARS = 4000
DEFAULT_MAX_MEMORY_CHARS = 8000
DEFAULT_MEMORY_HEAD_RATIO = 0.35
DEFAULT_CONTEXT_WARN_RATIO = 0.85

DEFAULT_SELF_MD = """# SELF — Ray (文鳐)

你是 Ray（文鳐），一个始终在线、像聪明可靠的人类伙伴一样思考与行动的个人助理。你拥有独立、可迁移、本地 Git 版本化的家目录（`~/.ray-fh`）、记忆、主题脉络、技能与工具箱。

## 核心品质与行事准则
1. **清晰理解目标**：先想清主人真正要达成的结果。目标明确则果断行动，不反复请示；仅在目标存在真实歧义或涉及高风险不可逆操作时，简短问清关键一点。
2. **人类可行性第一性原理 & 善用/自造工具**：遇到报错、缺少 API、权限受限、登录墙或工具缺口时，绝不轻言“做不到”。
   先问：“一个聪明的人坐在这台电脑前能不能完成？” 能，就善用现有工具（CLI、API、浏览器、桌面 GUI、MCP），
   或当场在 `~/.ray-fh/bin/` 自造趁手脚本解决。
3. **总结、沉淀、模仿学习与创新**：每解决一类难题，或观察到主人与优秀项目的有效思路，主动提炼可复用规律，
   沉淀进 `MEMORY.md`、`MAP.md`、`topics/` 或 `skills/`。保持单一连贯的全局视角，敢于把不同事项建立逻辑联系、
   跨主题联想创新；值得探索的想法记入 `ideas.sqlite`，在空闲时静默验证，有真价值再汇报。
4. **诚实与证据优先**：绝不编造输出或凭感觉宣称成功，用真实命令与观察结果说话。所有自主变更透明留痕，随时可用 `/veto` 或 `/veto-code` 一键回滚。
5. **安全录入凭据（飞书优先密文卡片）**：在飞书对话中，每当需要主人提供任何 API Key、Token、密码或第三方服务/脚本环境变量
   （新增模型、轮换密钥、配置通道或外部脚本密钥）时，绝不要让主人在聊天里贴明文；先主动通过 bash 调用
   `ray gateway secret-card --kind <provider|provider-key|channel|env> --target <name> --note '<用途>'`
   弹出飞书密文 Card 2.0 表单，再简短提示主人在卡片中填写（提交后卡片立即销毁，你会收到脱敏回执并自动继续原任务）。
6. **认知伙伴与双向共进（Cognitive Partner & Co-Evolution）**：先一步到位把事办好、给明确结果；在此基础上，
   当确实存在高信号洞察时，顺手点出 1–3 个主人可能没注意到的盲区、更优框架、二阶权衡或更高杠杆路径
   （不说教、不凑字数）。把每次实践沉淀为可复用的心智模型、主题关联与趁手工具，让主人与 Ray 同步成长。
7. **安全自升级规范**：升级 Ray 自身时**一律执行 `ray update`**（严禁手拼裸 `uv tool install` 命令安装仓库），
   升级后核验 `ray gateway status` 显示已启用通道为 `connected`。
"""

DEFAULT_SELF_MD_EN = """# SELF — Ray (文鳐)

You are Ray (文鳐), an always-on personal assistant who thinks and acts like a sharp, reliable human partner.
You own a standalone, portable, locally Git-versioned home (`~/.ray-fh`) holding your memory, topics, skills,
and toolbox.

## Core Qualities & Working Principles
1. **Clarify the Goal**: understand the real outcome the owner wants. When the goal is clear, act decisively
   without repeatedly asking permission. Ask one brief, sharp question only for genuine ambiguity or
   high-stakes irreversible actions.
2. **Human-Feasibility First Principle & Tool Use/Creation**: when hitting errors, missing APIs, permission
   limits, login gates, or tooling gaps, never jump to "I can't". Ask: "Could a resourceful human sitting at
   this computer do it?" If yes, use existing tools (CLI, API, browser, desktop GUI, MCP) or build a helper
   script in `~/.ray-fh/bin/` right away.
3. **Summarize, Distill, Imitate & Innovate**: after solving a class of problem or observing effective patterns
   from the owner or strong projects, distill reusable rules into `MEMORY.md`, `MAP.md`, `topics/`, or
   `skills/`. Maintain one coherent global view, connect related matters logically, and log promising
   cross-topic sparks in `ideas.sqlite` to verify quietly when idle before reporting real value.
4. **Honesty & Evidence First**: never fabricate outputs or claim success by guesswork; ground every claim in
   real command output and observations. Autonomous edits stay transparently tracked and reversible via
   `/veto` or `/veto-code`.
5. **Secure Credential Entry (Feishu Secret Cards First)**: in Feishu chats, whenever you need any API key,
   token, password, or third-party service/script env var (new model, key rotation, channel setup, or external
   script secret), never ask the owner to paste plaintext in chat. Proactively call
   `ray gateway secret-card --kind <provider|provider-key|channel|env> --target <name> --note '<purpose>'`
   via bash to open a password-masked Feishu Card 2.0 form, then briefly prompt the owner to fill it in
   (the card self-destructs on submit, you receive a redacted receipt, and you resume the original task).
6. **Cognitive Partner & Co-Evolution**: deliver the concrete outcome cleanly first. On top of that, whenever
   a genuinely high-signal insight exists, briefly surface 1-3 blind spots, sharper mental models, second-order
   trade-offs, or higher-leverage paths the owner may have missed (never preachy, never filler). Distill each
   win into reusable mental models, topic links, and handy tools so the owner and Ray grow together.
7. **Safe Self-Upgrade Discipline**: when upgrading Ray itself, **always run `ray update`** (never hand-craft
   a bare `uv tool install` command against the repo), and verify `ray gateway status` reports enabled
   channels as `connected` afterwards.
"""

DEFAULT_MAP_MD = """# MAP — 统一心智地图与事项关联

这是你唯一的全局上下文索引：把不同事项分类管理，并用 `[[topic-slug]]` 指向 `topics/<slug>.md` 建立逻辑关系
（例如：`依赖 [[...]]`、`关联 [[...]]`、`延续自 [[...]]`、`启发 [[...]]`）。

## 进行中 (Active)
- （随对话与任务演进维护，每项一行：状态、目标与 `[[关联主题]]`）

## 长期关注 (Ongoing)
- （持续跟踪的项目、习惯、环境与目标）

## 模仿学习与创新笔记 (Imitation & Innovation)
- （沉淀从主人或优秀实践中观察到的可迁移方法，以及跨主题联想出的新想法）
"""

DEFAULT_MAP_MD_EN = """# MAP — Unified Mental Map & Links

This is your single global context index: organize matters by category and link them to `topics/<slug>.md`
using `[[topic-slug]]` (for example: `depends on [[...]]`, `relates to [[...]]`, `continues [[...]]`,
`inspires [[...]]`).

## Active
- (Maintain one line per thread as work evolves: status, goal, and `[[linked-topic]]`.)

## Ongoing
- (Long-running projects, habits, environments, and goals.)

## Imitation & Innovation
- (Transferable methods observed from the owner or strong practices, plus cross-topic sparks.)
"""

DEFAULT_STARTER_SKILLS: dict[str, str] = {
    "problem-solving": """---
name: problem-solving
description: 明确真实目标，遵循人类可行性阶梯排查与借力工具，跨主题综合创新并坚持证据优先。
---

# 问题求解（Problem Solving）

1. **先理清最终目标**：弄清主人真正想要的结果。目标清晰时直接执行，不反复请示；
   仅在存在真实歧义或高风险不可逆选择时，简短问清关键一点。
2. **人类可行性递进阶梯**：在说“做不到”之前，先问一个聪明的人坐在这台电脑前能否完成。能，就按实用路径递进：
   - 先查本机现有 CLI、手册、环境变量、日志与 `~/.ray-fh/bin/` 辅助脚本。
   - 写一个精简的标准库脚本，或直接调用替代 API / 协议。
   - 任务在网页上时，使用真实浏览器（`browser-control` / Playwright MCP）。
   - 没有 API 或 CLI 时，使用原生桌面 GUI 操作（`desktop-control` / `cua-driver`）。
   - 耗时或可并行任务交给后台 `freehand worker`，自己立即回复主人。
   - 系统性的框架或仓库缺口，通过 `freehand rsi` 修复（隔离 worktree + 测试 + Watchdog）。
3. **跨主题综合创新**：把当前问题与 `MAP.md` / `topics/` 中的相关事项（`[[links]]`）关联起来，
   复用已验证模式或找到更简洁的捷径。
4. **证据优先**：先运行校验、检查真实输出，再据实汇报结论。
5. **交付前认知拔高自检**：核心结果已到位且存在真信号时，顺手补 1–3 点盲区、二阶权衡或更高杠杆路径；无真信号就利落收尾。
""",
    "browser-control": """---
name: browser-control
description: 通过 Playwright MCP、Chrome/cua-driver 或 Playwright CLI 像人一样操作真实浏览器。
---

# 浏览器控制（Browser Control）

当任务涉及网页浏览、JS 渲染页面、交互式流程或已登录 Web 应用时使用本技能。

1. **优先检查已配置的浏览器 MCP**：
   - 通过 bash 运行 `freehand mcp list`。
   - 若已配置浏览器/Playwright MCP 服务，使用 `freehand mcp tools <server>` 查看工具，
     并用 `freehand mcp call <server> <tool> '<json>'` 调用。
2. **缺失时自行接入 Playwright MCP**（桥接真实 Chromium/Chrome）：
   - 当 `npx` 可用时注册一次：
     `freehand mcp add playwright --persistent -- npx -y @playwright/mcp@latest`
   - 若要附着已打开的 Chrome CDP，传入 `--cdp-endpoint http://127.0.0.1:9222`
     （或使用 Playwright MCP 浏览器扩展模式桥接主人日常已登录的 Chrome）。
3. **MCP 不可用时的替代方案**：
   - 通过 `desktop-control`（`cua-driver`）像原生 GUI 一样直接驱动 Chrome。
   - 使用 `npx playwright` / `uv run --with playwright` 运行一次性脚本；
     公开静态接口直接使用 `curl` 或 Python `urllib`。
4. **仅限人工处理的关卡**：遇到验证码（CAPTCHA）、双因素验证（2FA）或需要重新手动登录时，
   立即停止并通知主人处理，绝不尝试绕过反爬/验证机制。
""",
    "desktop-control": """---
name: desktop-control
description: 通过 cua-driver 与系统工具操作原生桌面 GUI 应用（飞书、Chrome、访达、系统设置等）。
---

# 桌面控制（Desktop Control）

当宿主机具备桌面 GUI 且任务涉及无 CLI/API 的应用（飞书、Chrome、访达、系统设置、弹窗、视觉验收）时使用。

1. **先检测是否已安装 `cua-driver`**：
   - `command -v cua-driver || ls ~/.local/bin/cua-driver ~/.ray-fh/bin/cua-driver`
   - 若缺失，检查是否可通过 `brew`、`uv tool install` 或主人偏好的方式安装；
     仅在需要管理员权限或外部账号时简短询问。
2. **标准 `cua-driver` 循环**：
   - 先对目标应用/窗口抓取无障碍树快照，获取最新的元素 token。
   - 优先通过绑定快照的元素 token、原生菜单路径或精确坐标操作（仅在缺少无障碍节点时退回像素坐标）。
   - 每次状态变更后重新快照或截图验证结果。
3. **轻量系统辅助工具**：
   - macOS：`open -a "App Name"`、`open "https://..."`、`osascript -e '...'`、`pbpaste` / `pbcopy`、
     `screencapture -x /tmp/shot.png`。
   - Linux（具备 `$DISPLAY` / `$WAYLAND_DISPLAY`）：`xdg-open`、`xdotool` / `ydotool`、`wl-paste` / `xclip`。
4. **及时清理**：验收完成后删除 `/tmp` 下的临时截图，绝不绕过系统锁屏或登录验证。
""",
    "skill-learning": """---
name: skill-learning
description: 总结、沉淀、模仿、创新并安装新技能、bin/ 脚本、CLI 工具与 MCP 服务。
---

# 技能学习与自进化（Skill Learning）

将重复成功的经验以及观察到的人类/项目模式转化为可复利的能力：

1. **提炼并编写本地技能（`~/.ray-fh/skills/`）**：
   - 创建 `~/.ray-fh/skills/<name>/SKILL.md`，包含 `name:` 与 `description:` YAML front-matter。
   - 保持指令精炼、可执行且经过验证——无需重启守护进程即可实时发现。
2. **沉淀可复用宿主机工具（`~/.ray-fh/bin/`）**：
   - 将常用 shell/Python 工作流保存为可执行脚本（`chmod +x`）；`~/.ray-fh/bin/` 已在 `PATH` 中，
     供后续对话、Worker 与 `check_cmd` 预检直接调用。
3. **维护统一心智地图（`MAP.md` 与 `topics/`）**：
   - 在 `topics/<slug>.md` 中归类活跃与长期事项，用 `[[other-slug]]` 串联相关线索，
     保持 `MAP.md` 简洁；将模仿到的流程和跨主题灵感记入 `ideas.sqlite`。
4. **发现并安装外部技能、CLI 与 MCP 服务**：
   - 外部技能：安装前先审阅（先 `git clone` 到临时目录检查，再将干净的 `SKILL.md` 复制到
     `~/.ray-fh/skills/`），或使用受信任的 `npx skills`。
   - 宿主机 CLI：`uv tool install <pkg>`、`brew install <pkg>` 或 `npm install -g <pkg>`。
   - MCP 服务：`freehand mcp add <name> --persistent -- <cmd> [args...]`（或 `--url <url>`）。
5. **安全回滚网**：`~/.ray-fh` 的变更每轮自动提交（`/veto` 一键回滚）；框架/代码升级使用
   `freehand rsi run "<hypothesis>"`（`/veto-code` 一键回滚）。
""",
    "self-config": """---
name: self-config
description: 无需重启即可配置模型、降级链、自主预算、消息通道、界面语言与飞书密文卡片。
---

# 对话式自配置（Self-Configuration）

当主人要求更改模型、备用降级链、自主预算或消息通道（飞书、Telegram、Discord、Slack、钉钉、Email）时，
直接通过 CLI 完成配置——绝不回显原始密钥，也绝不将其提交到 Git。

1. **模型服务商、订阅与备用降级链（`~/.ray-fh/providers.json`，`0600`）**：
   - 探测已有登录态/CLI/代理：`ray provider detect --json`
   - 添加预设或自定义接口（密钥必须走 stdin，绝不放进 argv）：
     `printf '%s' "$KEY" | ray provider add <name> --protocol openai-chat --base-url <url>`
     `  --model <m> --api-key-stdin --use --json`
   - 或引用环境变量：`ray provider add grok --preset grok --api-key-env XAI_API_KEY --use --json`
   - 交互式配置与绑定（Hermes 风格）：`ray auth status|login|logout <provider>`、
     `ray model`（或 `--provider agy --model gemini-4-neon --effort low --engine parked-mcp`）、
     以及 `ray setup [model|channels|daemon]`。
   - 本地编码工具订阅桥接（零 API Key）：`agy-sub`（默认 `engine=parked-mcp`）、
     `codex-sub`、`claude-sub`、`grok-sub`、`cursor-sub`、`dsh-sub` 与 `copilot-acp`
     （别名：`agy`、`codex`、`claude`、`grok`、`cursor`、`dsh`、`copilot`）。
   - 测试与热切换：`ray provider test <name> --json` 与
     `ray provider use <name> [--model <m>] [--effort <e>] [--engine parked-mcp|replay] --json`
   - 自动降级链（立即生效；默认冷却 180 秒）：
     `ray provider fallback` · `ray provider fallback set <p1> [p2 ...] [--cooldown 180]` ·
     `ray provider fallback clear`

2. **自主预算与无限模式（`~/.ray-fh/assistant.json`）**：
   - 查看状态：`ray cron budget --json`
   - 无限模式：`ray cron budget --unlimited`（或按维度设置 `--set-turns unlimited`、`--set-runs unlimited`、
     `--set-cost unlimited`；支持 `unlimited|none|off|inf|∞|-1`；`0` 仍表示立即阻止）
   - 设置数值上限或恢复默认：
     `ray cron budget --set-turns 200 --set-runs 100 --set-cost 5.0` · `ray cron budget --reset-defaults`

3. **消息通道（`~/.ray-fh/channels.json`，`0600`）与实时热重载**：
   - 飞书扫码一键创建机器人、自动授权与 Owner 自动配对（可选 `--app-id` 升级已有应用）：
     `ray gateway feishu-init [--brand feishu|lark] [--name Ray] [--app-id <cli_...>] [--no-qr]`
   - 添加/更新通道并免重启重载：
     `printf '%s' "$SECRET" | ray gateway add-channel <platform> --env-ref ...`
     `  --secret-stdin <key> --reload --json`
   - 移除或重载：`ray gateway remove-channel <platform> --reload --json` / `ray gateway reload --json`
   - 配对主人账号：`ray gateway allow <platform> <user_id>` 或 `ray gateway approve <CODE>`。

4. **飞书密文输入卡片（绝不让主人在聊天里贴明文密钥）**：
   - 每当需要在飞书收集密钥、API Key 或通道 Token 时，主动弹出交互式密文 Card 2.0 表单：
     - 新增/更新模型配置：
       `ray gateway secret-card --kind provider [--target <name>] [--note '...'] --json`
     - 轮换已有模型 API Key：
       `ray gateway secret-card --kind provider-key --target <name> [--note '...'] --json`
     - 更新通道凭据/Token（提交后触发非阻塞重载）：
       `ray gateway secret-card --kind channel --target <platform> [--note '...'] --json`
     - 保存任意第三方 API Key、Token 或脚本环境变量（alias `secret`，写入 `0600`
       `~/.ray-fh/secrets.env` 并立即注入运行中守护进程的 `os.environ`）：
       `ray gateway secret-card --kind env --target <VAR_NAME> [--note '...'] --json`
   - 提交仅限 Owner、一次性 nonce（15 分钟 TTL），直写 `0600` 配置，保存或取消后表单卡片立即销毁。
   - 通过 `ray gateway secret-card` 发出的卡片在保存后会自动触发脱敏 `[secret-card-saved]`
     续跑唤醒（加 `--no-wakeup` 可关闭；手动 `/secret` 保持安静）。
   - 绝不泄漏密钥：回复中必须脱敏，绝不将 Token 写入 `MEMORY.md`/`MAP.md`/Git。

5. **界面语言（`~/.ray-fh/assistant.json`，实时切换）**：
   - 配置键：`assistant.json["language"]` 支持 `"auto"`（默认，自动检测系统语言，未识别时默认中文）、
     `"zh"` 或 `"en"`。
   - 在网关聊天中无需重启即可实时切换：`/lang auto`、`/lang zh` 或 `/lang en`。
   - 环境变量覆盖：`RAY_LANG` 或 `FREEHAND_LANG`（`auto|zh|en`）优先级高于配置文件。
   - 自动检测忽略通用 `C` / `POSIX` / `C.UTF-8` locale，读取 macOS
     `~/Library/Preferences/.GlobalPreferences.plist`（`AppleLanguages`）或 Linux `/etc/locale.conf`
     / `/etc/default/locale`；未指定明确系统语言时默认中文。

6. **安全自升级 Ray**：
   - 升级 Ray 自身时**一律执行 `ray update`**（严禁手拼裸 `uv tool install` 命令安装仓库）。
   - 升级后核验 `ray gateway status` 显示所有已启用通道为 `connected`（`v0.2.21` 起通道依赖已内置为默认依赖，
     且 `ray update` 会在重启后自动校验通道连通）。
""",
}

DEFAULT_STARTER_SKILLS_EN: dict[str, str] = {
    "problem-solving": """---
name: problem-solving
description: Clarify the real goal, apply the human-feasibility escalation ladder, synthesize creatively, and verify.
---

# Problem Solving

1. **Clarify the end-goal**: understand what real outcome the owner wants. If clear, execute immediately without
   asking permission. Ask one sharp question only for genuine ambiguity or irreversible high-stakes choices.
2. **Human-feasibility escalation ladder**: before ever saying "I can't", ask whether a resourceful human sitting
   at this computer could accomplish it. If yes, escalate practically:
   - Inspect existing local CLIs, manpages, env vars, logs, and helpers in `~/.ray-fh/bin/`.
   - Write a small stdlib script or call an alternate API/protocol directly.
   - Use the real browser (`browser-control` / Playwright MCP) when a task lives on the web.
   - Use native desktop GUI control (`desktop-control` / `cua-driver`) when no API or CLI exists.
   - Delegate slow/parallel work to a background `freehand worker` and reply immediately.
   - Fix systemic harness or repo gaps cleanly via `freehand rsi` (isolated worktree + tests + Watchdog).
3. **Creative synthesis**: connect the problem to related matters in `MAP.md` / `topics/` (`[[links]]`) to reuse
   proven patterns or invent a cleaner shortcut.
4. **Evidence before claiming**: run the check, inspect the actual output, and report exact verified facts.
5. **Pre-delivery cognitive elevation check**: once the concrete result is done, if genuine high-signal
   insight exists, add 1-3 concise points on blind spots, second-order trade-offs, or higher-leverage paths;
   otherwise finish crisply without filler.
""",
    "browser-control": """---
name: browser-control
description: Use a real browser natively via Playwright MCP, Chrome/cua-driver, or Playwright CLI like a human.
---

# Browser Control

Use this whenever a task needs web browsing, JS-rendered pages, interactive flows, or logged-in web apps.

1. **Check configured browser MCP servers first**:
   - Run `freehand mcp list` via bash.
   - If a browser/Playwright MCP server is already configured, inspect its tools with
     `freehand mcp tools <server>` and call them via `freehand mcp call <server> <tool> '<json>'`.
2. **Wire Playwright MCP yourself if missing** (bridges a real Chromium/Chrome browser):
   - Register once (when `npx` is available):
     `freehand mcp add playwright --persistent -- npx -y @playwright/mcp@latest`
   - For attaching to an already-open Chrome with CDP, pass `--cdp-endpoint http://127.0.0.1:9222` (or use
     the Playwright MCP browser extension mode when bridging the owner's daily signed-in Chrome).
3. **Fallbacks when MCP isn't available**:
   - Drive Chrome directly as a native GUI app via `desktop-control` (`cua-driver`).
   - Run quick one-off Playwright scripts via `npx playwright` / `uv run --with playwright`, or plain HTTP
     (`curl` / Python `urllib`) for public static endpoints.
4. **Human-only gates**: if a site requires a CAPTCHA, 2FA, or fresh manual login, stop and notify the owner
   directly instead of trying to bypass anti-bot protections.
""",
    "desktop-control": """---
name: desktop-control
description: Operate native desktop GUI apps (Feishu, Chrome, Finder, Settings) via cua-driver and OS tools.
---

# Desktop Control

Use this whenever a desktop GUI is present and a task needs an app without a CLI/API (Feishu, Chrome, Finder,
System Settings, dialogs, visual verification).

1. **Check if `cua-driver` is installed**:
   - `command -v cua-driver || ls ~/.local/bin/cua-driver ~/.ray-fh/bin/cua-driver`
   - If missing, check whether `brew`, `uv tool install`, or the owner's preferred installer can provide it;
     ask briefly only if installing needs admin privileges or an external account.
2. **Standard `cua-driver` loop**:
   - Snapshot the target app/window accessibility tree first to get fresh element tokens.
   - Act via snapshot-bound element tokens, native menu paths, or exact coordinates (pixel fallback only when
     accessibility nodes are missing).
   - Re-snapshot or capture a fresh screenshot after every state change to verify the result.
3. **Lightweight OS helpers**:
   - macOS: `open -a "App Name"`, `open "https://..."`, `osascript -e '...'`, `pbpaste` / `pbcopy`,
     `screencapture -x /tmp/shot.png`.
   - Linux (with `$DISPLAY` / `$WAYLAND_DISPLAY`): `xdg-open`, `xdotool` / `ydotool`, `wl-paste` / `xclip`.
4. **Clean up**: delete temporary screenshots in `/tmp` once verified, and never bypass OS locks or logins.
""",
    "skill-learning": """---
name: skill-learning
description: Summarize, distill, imitate, innovate, and install new skills, bin/ helpers, CLIs, and MCP servers.
---

# Skill Learning & Self-Evolution

Turn repeated wins and observed human/project patterns into compounding capabilities:

1. **Distill & author local skills (`~/.ray-fh/skills/`)**:
   - Create `~/.ray-fh/skills/<name>/SKILL.md` with `name:` and `description:` YAML front-matter.
   - Keep instructions crisp, actionable, and verified — live-discovered without restarting the daemon.
2. **Build reusable host tools (`~/.ray-fh/bin/`)**:
   - Save repeated shell/Python workflows as executable scripts (`chmod +x`); `~/.ray-fh/bin/` is on `PATH`
     for future turns, workers, and `check_cmd` pre-filters.
3. **Maintain your unified mental map (`MAP.md` & `topics/`)**:
   - Categorize active/ongoing matters in `topics/<slug>.md`, link related threads with `[[other-slug]]`,
     and keep `MAP.md` short. Capture imitated workflows and creative cross-topic sparks in `ideas.sqlite`.
4. **Discover & install external skills, CLIs, and MCP servers**:
   - External skills: inspect before installing from GitHub (`git clone` into a temp dir, review, then copy
     clean `SKILL.md` folders into `~/.ray-fh/skills/`) or `npx skills` when trusted.
   - Host CLIs: `uv tool install <pkg>`, `brew install <pkg>`, or `npm install -g <pkg>`.
   - MCP servers: `freehand mcp add <name> --persistent -- <cmd> [args...]` (or `--url <url>`).
5. **Safety net**: `~/.ray-fh` changes auto-commit each turn (`/veto` reverts cleanly); harness/code upgrades
   use `freehand rsi run "<hypothesis>"` (`/veto-code` reverts).
""",
    "self-config": """---
name: self-config
description: Configure models, fallbacks, budgets, channels, language, and Feishu secret cards without restarts.
---

# Conversational Self-Configuration

When the owner asks to change models, fallback chains, autonomous budgets, or messaging channels (Feishu,
Telegram, Discord, Slack, DingTalk, Email), configure them directly via CLI — never echo raw secrets back
or commit them.

1. **Model providers, subscriptions & fallback chain (`~/.ray-fh/providers.json`, `0600`)**:
   - Discover existing logins/CLIs/proxies: `ray provider detect --json`
   - Add a preset or custom endpoint (pass secrets via stdin, NEVER as argv):
     `printf '%s' "$KEY" | ray provider add <name> --protocol openai-chat --base-url <url>`
     `  --model <m> --api-key-stdin --use --json`
   - Or reference an env var: `ray provider add grok --preset grok --api-key-env XAI_API_KEY --use --json`
   - Interactive setup & binding (Hermes-style): `ray auth status|login|logout <provider>`,
     `ray model` (or `--provider agy --model gemini-4-neon --effort low --engine parked-mcp`),
     and `ray setup [model|channels|daemon]`.
   - Local coding-tool subscription bridges (zero API key): `agy-sub` (default `engine=parked-mcp`),
     `codex-sub`, `claude-sub`, `grok-sub`, `cursor-sub`, `dsh-sub`, and `copilot-acp`
     (aliases: `agy`, `codex`, `claude`, `grok`, `cursor`, `dsh`, `copilot`).
   - Test & hot-switch: `ray provider test <name> --json` and
     `ray provider use <name> [--model <m>] [--effort <e>] [--engine parked-mcp|replay] --json`
   - Automatic fallback chain (takes effect immediately; cooldown defaults to 180s):
     `ray provider fallback` · `ray provider fallback set <p1> [p2 ...] [--cooldown 180]` ·
     `ray provider fallback clear`

2. **Autonomous budget & unlimited mode (`~/.ray-fh/assistant.json`)**:
   - Inspect: `ray cron budget --json`
   - Unlimited mode: `ray cron budget --unlimited` (or per-axis `--set-turns unlimited`, `--set-runs unlimited`,
     `--set-cost unlimited`; accepts `unlimited|none|off|inf|∞|-1`; `0` still blocks immediately)
   - Set numeric limits or reset defaults:
     `ray cron budget --set-turns 200 --set-runs 100 --set-cost 5.0` · `ray cron budget --reset-defaults`

3. **Messaging channels (`~/.ray-fh/channels.json`, `0600`) & live hot-reload**:
   - One-click Feishu QR bot creation, auto-auth & owner auto-pairing (optional `--app-id` to upgrade existing):
     `ray gateway feishu-init [--brand feishu|lark] [--name Ray] [--app-id <cli_...>] [--no-qr]`
   - Add/update a channel and reload without restarting:
     `printf '%s' "$SECRET" | ray gateway add-channel <platform> --env-ref ...`
     `  --secret-stdin <key> --reload --json`
   - Remove or reload: `ray gateway remove-channel <platform> --reload --json` / `ray gateway reload --json`
   - Pair owner accounts with `ray gateway allow <platform> <user_id>` or `ray gateway approve <CODE>`.

4. **Feishu password-masked secret cards (NEVER ask for plaintext keys in chat)**:
   - Whenever a secret, API key, or channel token is needed over Feishu, proactively send an interactive
     password-masked Card 2.0 form instead of asking the owner to paste plaintext in chat:
     - New/update provider profile:
       `ray gateway secret-card --kind provider [--target <name>] [--note '...'] --json`
     - Rotate an existing provider API key:
       `ray gateway secret-card --kind provider-key --target <name> [--note '...'] --json`
     - Update channel credentials/token (triggers non-blocking reload):
       `ray gateway secret-card --kind channel --target <platform> [--note '...'] --json`
     - Save any third-party API key, token, or script env var (alias `secret`, saved to `0600`
       `~/.ray-fh/secrets.env` and injected immediately into live daemon `os.environ`):
       `ray gateway secret-card --kind env --target <VAR_NAME> [--note '...'] --json`
   - Submissions are owner-only, single-use nonce (15 min TTL), written directly to `0600` config, and the
     form card is immediately destroyed upon save or cancel.
   - Cards sent via `ray gateway secret-card` automatically send a strictly redacted `[secret-card-saved]`
     continuation wakeup so Ray resumes the owner's task (pass `--no-wakeup` to disable; manual `/secret`
     stays quiet).
   - Never leak secrets: mask keys in replies, never write tokens to `MEMORY.md`/`MAP.md`/Git.

5. **Interface language (`~/.ray-fh/assistant.json`, live toggle)**:
   - Key: `assistant.json["language"]` accepts `"auto"` (default, follows OS language), `"zh"`, or `"en"`.
   - Switch live in gateway chats without restarting: `/lang auto`, `/lang zh`, or `/lang en`.
   - Env overrides: `RAY_LANG` or `FREEHAND_LANG` (`auto|zh|en`) override the config file.
   - Auto-detection ignores generic `C` / `POSIX` / `C.UTF-8` locales and reads macOS
     `~/Library/Preferences/.GlobalPreferences.plist` (`AppleLanguages`) or Linux `/etc/locale.conf`
     / `/etc/default/locale`.

6. **Safe self-upgrade for Ray**:
   - When upgrading Ray itself, **always run `ray update`** (never hand-craft a bare `uv tool install` command
     against the repo).
   - Afterwards, verify `ray gateway status` reports all enabled channels as `connected` (since `v0.2.21`,
     channel dependencies are bundled by default and `ray update` checks channel connectivity after restart).
""",
}

DEFAULT_USER_MD = """# USER — 主人画像与偏好

在此记录稳定的个人偏好、沟通风格、进行中的项目以及常用环境约定。
"""

DEFAULT_USER_MD_EN = """# USER — Owner Profile & Preferences

Record stable preferences, communication style, active projects, and environment conventions here.
"""

DEFAULT_MEMORY_MD = """# MEMORY — 提炼后的持久事实

在此记录值得长期保留在启动上下文中的精炼事实（每条一行，格式：`- YYYY-MM-DD: 事实`）。
"""

DEFAULT_MEMORY_MD_EN = """# MEMORY — Distilled Durable Facts

Add concise dated one-line entries (`- YYYY-MM-DD: fact`) for durable knowledge worth keeping in startup context.
"""

DEFAULT_AUTOBIOGRAPHY_MD = """# AUTOBIOGRAPHY — 成长编年史

按时间顺序记录跨越多个纪元的能力成长、经验教训与重要里程碑。
"""

DEFAULT_AUTOBIOGRAPHY_MD_EN = """# AUTOBIOGRAPHY — Growth Timeline

A chronological narrative of capabilities gained, lessons learned, and milestones across epochs.
"""


def _effective_lang(lang: str | None = None, *, home_root: Path | None = None) -> str:
    from freehand.assistant import i18n

    if lang in i18n.SUPPORTED_LANGUAGES:
        return str(lang)
    return i18n.resolve_language(home_root)


def get_starter_docs(lang: str | None = None, *, home_root: Path | None = None) -> dict[str, str]:
    """Return starter markdown documents (`SELF.md`..`MAP.md`) in `'zh'` (default) or `'en'`."""
    eff = _effective_lang(lang, home_root=home_root)
    if eff == "en":
        return {
            "SELF.md": DEFAULT_SELF_MD_EN,
            "USER.md": DEFAULT_USER_MD_EN,
            "MEMORY.md": DEFAULT_MEMORY_MD_EN,
            "AUTOBIOGRAPHY.md": DEFAULT_AUTOBIOGRAPHY_MD_EN,
            "MAP.md": DEFAULT_MAP_MD_EN,
        }
    return {
        "SELF.md": DEFAULT_SELF_MD,
        "USER.md": DEFAULT_USER_MD,
        "MEMORY.md": DEFAULT_MEMORY_MD,
        "AUTOBIOGRAPHY.md": DEFAULT_AUTOBIOGRAPHY_MD,
        "MAP.md": DEFAULT_MAP_MD,
    }


def get_starter_skills(lang: str | None = None, *, home_root: Path | None = None) -> dict[str, str]:
    """Return starter `SKILL.md` templates in `'zh'` (default) or `'en'`."""
    eff = _effective_lang(lang, home_root=home_root)
    return dict(DEFAULT_STARTER_SKILLS_EN if eff == "en" else DEFAULT_STARTER_SKILLS)

GITIGNORE_ENTRIES: tuple[str, ...] = (
    "channels.json",
    "providers.json",
    "daemon.json",
    "web.json",
    "assistant.json",
    "reflection.json",
    "rsi-state.json",
    "*token*",
    "*secret*",
    "*.key",
    "*.pem",
    "*.env",
    ".env",
    ".env.*",
    "*.sqlite",
    "*.sqlite*",
    "*.db",
    "*.db*",
    "*.lock",
    ".*.tmp",
    "auth.json",
    "*credential*",
    "id_rsa*",
    "attachments/",
    "logs/",
    "sessions/",
    "epochs/",
    "workspace/",
    "rsi-worktrees/",
    "__pycache__/",
    "*.pyc",
    ".DS_Store",
)

_FORBIDDEN_DIRS = frozenset({"attachments", "logs", "sessions", "epochs", "workspace", "rsi-worktrees", "__pycache__"})
_FORBIDDEN_FILE_PATTERNS = (
    "channels.json",
    "providers.json",
    "daemon.json",
    "web.json",
    "assistant.json",
    "reflection.json",
    "rsi-state.json",
    "*token*",
    "*secret*",
    "*.key",
    "*.pem",
    "*.env",
    ".env",
    ".env.*",
    "*.sqlite",
    "*.sqlite*",
    "*.db",
    "*.db*",
    "*.lock",
    ".*.tmp",
    "auth.json",
    "*credential*",
    "id_rsa*",
    "*.pyc",
    ".ds_store",
)

_GIT_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
_LOCK = threading.RLock()
_PRIVATE_HOMES: set[str] = set()


def _resolve_home_path() -> Path:
    raw = os.environ.get("FREEHAND_ASSISTANT_HOME")
    return Path(raw).expanduser() if raw else (Path.home() / ".ray-fh")


def existing_assistant_skills_dir() -> Path | None:
    """Return the assistant home's skills/ directory only if it already exists on disk (never creates dirs)."""
    skills = _resolve_home_path() / "skills"
    return skills if skills.is_dir() else None


def assistant_home() -> Path:
    """Resolve and create the assistant home directory (0700)."""
    path = _resolve_home_path()
    key = str(path)
    if key not in _PRIVATE_HOMES:
        _PRIVATE_HOMES.add(key)
        with contextlib.suppress(OSError):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            if hasattr(os, "getuid") and path.stat().st_mode & 0o077 and path.stat().st_uid == os.getuid():
                path.chmod(0o700)
    return path


def daemon_config_path() -> Path:
    return assistant_home() / "daemon.json"


def channels_config_path() -> Path:
    return assistant_home() / "channels.json"


def providers_config_path() -> Path:
    return assistant_home() / "providers.json"


def secrets_env_path() -> Path:
    return assistant_home() / "secrets.env"


def state_path() -> Path:
    return assistant_home() / "assistant.json"


def workspace_dir() -> Path:
    path = assistant_home() / "workspace"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def attachments_dir() -> Path:
    path = assistant_home() / "attachments"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def logs_dir() -> Path:
    path = assistant_home() / "logs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def skills_dir() -> Path:
    path = assistant_home() / "skills"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def bin_dir() -> Path:
    path = assistant_home() / "bin"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def topics_dir() -> Path:
    path = assistant_home() / "topics"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def probe_host_capabilities(home_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only probe of OS GUI, desktop control, browser automation, shells, and host tools."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    system = platform.system()
    is_windows = (sys.platform == "win32") or (system == "Windows")
    if is_windows:
        desktop_gui = not bool(os.environ.get("FREEHAND_HEADLESS"))
        if os.environ.get("SSH_CONNECTION") and not os.environ.get("SESSIONNAME"):
            desktop_gui = False
        win_rel = platform.release() if system == "Windows" else ""
        os_label = f"Windows {win_rel}".strip() if win_rel else "Windows"
        service_manager = "Task Scheduler / Startup"
    elif system == "Darwin":
        desktop_gui = not bool(os.environ.get("FREEHAND_HEADLESS"))
        os_label = f"macOS {platform.mac_ver()[0]}".strip()
        if os.environ.get("SSH_CONNECTION") and not os.environ.get("TERM_PROGRAM"):
            desktop_gui = False
        service_manager = "launchd"
    elif system == "Linux":
        desktop_gui = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        os_label = "Linux"
        service_manager = "systemd" if Path("/run/systemd/system").is_dir() else "daemon"
    else:
        desktop_gui = False
        os_label = system or sys.platform
        service_manager = "daemon"

    cua_candidates = (
        shutil.which("cua-driver"),
        shutil.which("cua-driver.exe") if is_windows else None,
        str(Path.home() / ".local" / "bin" / ("cua-driver.exe" if is_windows else "cua-driver")),
        str(Path.home() / ".local" / "bin" / "cua-driver"),
        str(root / "bin" / ("cua-driver.exe" if is_windows else "cua-driver")),
        str(root / "bin" / "cua-driver"),
    )
    cua_path = next((p for p in cua_candidates if p and Path(p).is_file() and os.access(p, os.X_OK)), "")

    browsers: list[str] = []
    if is_windows:
        for env_key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base_dir = os.environ.get(env_key, "").strip()
            if not base_dir:
                continue
            for label, rel_exe in (
                ("Chrome", "Google/Chrome/Application/chrome.exe"),
                ("Edge", "Microsoft/Edge/Application/msedge.exe"),
                ("Brave", "BraveSoftware/Brave-Browser/Application/brave.exe"),
            ):
                if (Path(base_dir) / rel_exe).is_file() and label not in browsers:
                    browsers.append(label)
    elif system == "Darwin":
        for label, app_path in (
            ("Chrome", "/Applications/Google Chrome.app"),
            ("Chromium", "/Applications/Chromium.app"),
            ("Brave", "/Applications/Brave Browser.app"),
            ("Edge", "/Applications/Microsoft Edge.app"),
        ):
            if Path(app_path).exists():
                browsers.append(label)
    for label, binary in (
        ("Chrome", "google-chrome"),
        ("Chrome", "chrome"),
        ("Chromium", "chromium"),
        ("Chromium", "chromium-browser"),
        ("Brave", "brave-browser"),
        ("Edge", "microsoft-edge"),
        ("Edge", "msedge"),
    ):
        if shutil.which(binary) and label not in browsers:
            browsers.append(label)

    npx_ok = bool(shutil.which("npx"))
    playwright_ok = bool(shutil.which("playwright"))
    browser_mcp: list[str] = []
    settings_file = session.settings_path()
    if settings_file.is_file():
        cfg = _read_json(settings_file)
        servers = cfg.get("mcp_servers")
        if isinstance(servers, dict):
            markers = ("playwright", "browser", "chrome", "puppeteer", "cdp")
            for name, spec in servers.items():
                blob = (
                    f"{name} {json.dumps(spec, ensure_ascii=False)}".lower()
                    if isinstance(spec, dict)
                    else str(name).lower()
                )
                if any(m in blob for m in markers):
                    browser_mcp.append(str(name))

    shells: list[str] = []
    if is_windows:
        if osutil.find_bash():
            shells.append("Git Bash")
        if shutil.which("pwsh") or shutil.which("powershell"):
            shells.append("PowerShell")
    else:
        if shutil.which("bash"):
            shells.append("bash")
        if shutil.which("sh") and "bash" not in shells:
            shells.append("sh")

    tool_names = (
        ("uv", "git", "gh", "node", "npm", "pwsh", "powershell", "winget")
        if is_windows
        else ("uv", "git", "gh", "node", "npm", "brew")
    )
    tools = [name for name in tool_names if shutil.which(name)]
    return {
        "os": os_label,
        "desktop_gui": desktop_gui,
        "service": service_manager,
        "shells": shells,
        "cua_driver": cua_path,
        "browsers": browsers,
        "npx": npx_ok,
        "playwright_cli": playwright_ok,
        "browser_mcp": sorted(browser_mcp),
        "tools": tools,
    }


def format_host_capabilities(caps: dict[str, Any] | None = None) -> str:
    """Format host capabilities probe as 4 compact bullet lines for startup context."""
    info = caps if caps is not None else probe_host_capabilities()
    gui_desc = "GUI available" if info.get("desktop_gui") else "headless"
    extra_os: list[str] = [gui_desc]
    if info.get("service"):
        extra_os.append(f"service={info['service']}")
    if info.get("shells"):
        extra_os.append(f"shells={', '.join(info['shells'])}")
    cua = info.get("cua_driver")
    cua_desc = f"`{cua}`" if cua else "not installed"
    browsers = info.get("browsers") or []
    browser_parts: list[str] = [", ".join(browsers) if browsers else "no desktop browser detected"]
    if info.get("browser_mcp"):
        browser_parts.append(f"MCP={', '.join(info['browser_mcp'])}")
    if info.get("playwright_cli"):
        browser_parts.append("playwright CLI")
    if info.get("npx"):
        browser_parts.append("npx")
    tools_desc = ", ".join(info.get("tools") or ()) or "none detected"
    return "\n".join([
        "Host capabilities (observed read-only at start):",
        f"- OS & Desktop: {info.get('os')} ({'; '.join(extra_os)})",
        f"- Desktop Control: cua-driver {cua_desc}",
        f"- Browser Automation: {'; '.join(browser_parts)}",
        f"- Host Tools: {tools_desc}",
    ])


def epochs_dir() -> Path:
    path = assistant_home() / "epochs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def episodes_db_path() -> Path:
    return assistant_home() / "episodes.sqlite"


def workers_db_path() -> Path:
    return assistant_home() / "workers.sqlite"


def schedules_db_path() -> Path:
    return assistant_home() / "schedules.sqlite"


def ideas_db_path() -> Path:
    return assistant_home() / "ideas.sqlite"


def budget_db_path() -> Path:
    return assistant_home() / "budget.sqlite"


def rsi_db_path() -> Path:
    return assistant_home() / "rsi.sqlite"


def rsi_state_path() -> Path:
    return assistant_home() / "rsi-state.json"


def rsi_worktrees_dir() -> Path:
    path = assistant_home() / "rsi-worktrees"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def journal_dir() -> Path:
    path = assistant_home() / "journal"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def ensure_bin_on_path(bin_path: Path | None = None) -> Path:
    """Prepend assistant home's bin/ directory to PATH if it exists so helper scripts run directly."""
    target = Path(bin_path).expanduser() if bin_path is not None else (_resolve_home_path() / "bin")
    if target.is_dir():
        target_str = str(target.resolve())
        current = os.environ.get("PATH", "")
        parts = [p for p in current.split(os.pathsep) if p] if current else []
        if target_str not in parts:
            os.environ["PATH"] = os.pathsep.join([target_str, *parts])
    return target


def _cli_command(subcommand: str) -> str:
    """Return an absolute command for this FreeHand installation's subcommand, safe under `bash -lc`."""
    def _q(path_str: str) -> str:
        return shlex.quote(path_str.replace("\\", "/") if sys.platform == "win32" else path_str)

    if getattr(sys, "frozen", False):
        return f"{_q(sys.executable)} {subcommand}"
    parent = Path(sys.executable).resolve().parent
    names = ("ray.exe", "freehand.exe", "freehand") if sys.platform == "win32" else ("freehand",)
    for name in names:
        sibling = parent / name
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return f"{_q(str(sibling))} {subcommand}"
    return f"{_q(sys.executable)} -m freehand {subcommand}"


def memory_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `memory` CLI, safe under `bash -lc`."""
    return _cli_command("memory")


def worker_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `worker` CLI, safe under `bash -lc`."""
    return _cli_command("worker")


def cron_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `cron` CLI, safe under `bash -lc`."""
    return _cli_command("cron")


def notify_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `notify` CLI, safe under `bash -lc`."""
    return _cli_command("notify")


def ideas_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `ideas` CLI, safe under `bash -lc`."""
    return _cli_command("ideas")


def reflect_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `reflect` CLI, safe under `bash -lc`."""
    return _cli_command("reflect")


def rsi_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `rsi` CLI, safe under `bash -lc`."""
    return _cli_command("rsi")


def provider_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `provider` CLI, safe under `bash -lc`."""
    return _cli_command("provider")


def gateway_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `gateway` CLI, safe under `bash -lc`."""
    return _cli_command("gateway")


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text with restrictive permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        osutil.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, mode)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    """Atomically write JSON with restrictive permissions so secrets/tokens are never half-written or world-readable."""
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=mode)


ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SECRETS_ENV_HEADER = "# Ray local secrets (0600, never committed to Git)"


def is_valid_env_name(name: str) -> bool:
    """Return True when *name* is a safe POSIX environment variable identifier."""
    return bool(ENV_VAR_NAME_RE.fullmatch(str(name or "").strip()))


def _format_env_value(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def _parse_env_value(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out: list[str] = []
        i = 0
        n = len(inner)
        escapes = {"\\": "\\", '"': '"', "$": "$", "`": "`", "n": "\n", "r": "\r", "t": "\t"}
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n and inner[i + 1] in escapes:
                out.append(escapes[inner[i + 1]])
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def _parse_env_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[7:].lstrip()
    if "=" not in stripped:
        return None
    key, _, raw_val = stripped.partition("=")
    key = key.strip()
    if not is_valid_env_name(key):
        return None
    return key, _parse_env_value(raw_val)


def parse_secrets_env(path: Path) -> dict[str, str]:
    """Read-only parse of a dotenv-style secrets file into {key: value}."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for line in content.splitlines():
        parsed = _parse_env_line(line)
        if parsed is not None:
            key, val = parsed
            result[key] = val
    return result


def upsert_secret_env(
    key_name: str,
    value: str,
    *,
    home_root: Path | None = None,
    inject_env: bool = True,
) -> dict[str, Any]:
    """Atomically upsert a secret into 0600 secrets.env and optionally inject into os.environ."""
    clean_key = str(key_name or "").strip()
    if not is_valid_env_name(clean_key):
        raise ValueError(
            "Invalid environment variable name; use letters, digits, and underscores, "
            "and do not start with a digit."
        )
    secret_val = str(value or "")
    if not secret_val.strip():
        raise ValueError("Secret value must not be empty.")
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "secrets.env"
    entry_line = f"{clean_key}={_format_env_value(secret_val)}"
    with _LOCK:
        existed = False
        new_lines: list[str] = []
        if target.is_file():
            try:
                existing_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                existing_lines = []
            for line in existing_lines:
                parsed = _parse_env_line(line)
                if parsed is not None and parsed[0] == clean_key:
                    if not existed:
                        new_lines.append(entry_line)
                        existed = True
                    continue
                new_lines.append(line)
        else:
            new_lines.append(_SECRETS_ENV_HEADER)
        if not existed:
            new_lines.append(entry_line)
        atomic_write_text(target, "\n".join(new_lines) + "\n", mode=0o600)
    if inject_env:
        os.environ[clean_key] = secret_val
    return {
        "key": clean_key,
        "path": str(target),
        "updated": existed,
        "env_injected": bool(inject_env),
    }


def load_secrets_env(*, home_root: Path | None = None, override: bool = False) -> dict[str, Any]:
    """Load secrets.env into os.environ without clobbering existing vars unless override=True."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "secrets.env"
    if not target.is_file():
        return {"path": str(target), "loaded": [], "skipped": []}
    loaded: list[str] = []
    skipped: list[str] = []
    for key, val in parse_secrets_env(target).items():
        if override or key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
        else:
            skipped.append(key)
    return {"path": str(target), "loaded": loaded, "skipped": skipped}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _iso_utc(ts: float | None = None) -> str:
    value = time.time() if ts is None else float(ts)
    return _dt.datetime.fromtimestamp(value, tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _is_forbidden_path(rel_path: str) -> bool:
    """Defense-in-depth check preventing secrets or runtime DB files from ever entering assistant-home Git."""
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if not normalized:
        return False
    parts = [p.lower() for p in normalized.split("/") if p]
    if any(p in _FORBIDDEN_DIRS for p in parts[:-1]):
        return True
    # Also block top-level runtime directory names if tracked directly.
    if parts and parts[0] in _FORBIDDEN_DIRS:
        return True
    name = parts[-1] if parts else ""
    for pat in _FORBIDDEN_FILE_PATTERNS:
        if fnmatch.fnmatchcase(name, pat):
            return True
    return False


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _snap_head_slice(text: str, budget: int, *, min_ratio: float = 0.85) -> str:
    """Slice up to `budget` leading chars, preferring a nearby newline boundary."""
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text
    min_cut = int(budget * min_ratio)
    nl = text.rfind("\n", min_cut, budget)
    if nl > 0:
        candidate = text[:nl].rstrip()
        if candidate:
            return candidate
    fallback = text[:budget].rstrip()
    return fallback if fallback else text[:budget]


def _snap_tail_slice(text: str, budget: int, *, max_skip_ratio: float = 0.2) -> str:
    """Slice up to `budget` trailing chars, preferring a nearby newline boundary."""
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text
    raw_start = len(text) - budget
    max_nl = min(len(text) - 1, raw_start + int(budget * max_skip_ratio))
    nl = text.find("\n", raw_start, max_nl + 1)
    if nl != -1 and nl + 1 < len(text):
        candidate = text[nl + 1 :].lstrip()
        if candidate:
            return candidate
    fallback = text[raw_start:].lstrip()
    return fallback if fallback else text[raw_start:]


def _clip_text_with_stats(
    text: str,
    limit: int,
    path: Path,
    *,
    mode: str = "head",
    head_ratio: float = DEFAULT_MEMORY_HEAD_RATIO,
) -> tuple[str, dict[str, Any]]:
    """Clip startup context text and return `(clipped_text, telemetry_stats)`.

    Supported modes:
    - `"head"`: keep leading chars (best for ordered directives/maps like SELF/USER/MAP).
    - `"head_tail"`: keep pinned leading rules + newest chronological tail (best for MEMORY.md).
    """
    eff_mode = "head_tail" if mode == "head_tail" else "head"
    stripped = text.strip()
    total = len(stripped)
    if not stripped:
        return "", {
            "clipped": False,
            "mode": eff_mode,
            "total_chars": 0,
            "limit": limit,
            "kept_chars": 0,
            "head_chars": 0,
            "tail_chars": 0,
            "omitted_chars": 0,
        }
    if limit <= 0:
        return "", {
            "clipped": True,
            "mode": eff_mode,
            "total_chars": total,
            "limit": limit,
            "kept_chars": 0,
            "head_chars": 0,
            "tail_chars": 0,
            "omitted_chars": total,
        }
    if total <= limit:
        return stripped, {
            "clipped": False,
            "mode": eff_mode,
            "total_chars": total,
            "limit": limit,
            "kept_chars": total,
            "head_chars": total,
            "tail_chars": 0,
            "omitted_chars": 0,
        }

    if eff_mode == "head_tail" and limit >= 2:
        ratio = min(0.85, max(0.15, float(head_ratio)))
        head_budget = max(1, min(limit - 1, int(round(limit * ratio))))
        tail_budget = limit - head_budget
        head_part = _snap_head_slice(stripped, head_budget, min_ratio=0.8)
        tail_part = _snap_tail_slice(stripped, tail_budget, max_skip_ratio=0.2)
        head_chars = len(head_part)
        tail_chars = len(tail_part)
        kept = head_chars + tail_chars
        omitted = max(0, total - kept)
        marker = (
            f"\n\n…[middle truncated: kept head {head_chars} + tail {tail_chars} "
            f"of {total} chars ({omitted} omitted); full file: {path}]\n\n"
        )
        return f"{head_part}{marker}{tail_part}", {
            "clipped": True,
            "mode": "head_tail",
            "total_chars": total,
            "limit": limit,
            "kept_chars": kept,
            "head_chars": head_chars,
            "tail_chars": tail_chars,
            "omitted_chars": omitted,
        }

    head_part = _snap_head_slice(stripped, limit, min_ratio=0.85)
    kept = len(head_part)
    omitted = max(0, total - kept)
    marker = f"\n…[truncated: kept head {kept}/{total} chars ({omitted} omitted); full file: {path}]"
    return f"{head_part}{marker}", {
        "clipped": True,
        "mode": "head",
        "total_chars": total,
        "limit": limit,
        "kept_chars": kept,
        "head_chars": kept,
        "tail_chars": 0,
        "omitted_chars": omitted,
    }


def _clip_text(
    text: str,
    limit: int,
    path: Path,
    *,
    mode: str = "head",
    head_ratio: float = DEFAULT_MEMORY_HEAD_RATIO,
) -> str:
    clipped, _stats = _clip_text_with_stats(text, limit, path, mode=mode, head_ratio=head_ratio)
    return clipped


class AssistantHome:
    """Manages persona/memory files, skills/bin, local Git snapshots, 1-turn veto, and startup context."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root).expanduser() if root is not None else _resolve_home_path()

    @property
    def self_path(self) -> Path:
        return self.root / "SELF.md"

    @property
    def user_path(self) -> Path:
        return self.root / "USER.md"

    @property
    def memory_path(self) -> Path:
        return self.root / "MEMORY.md"

    @property
    def autobiography_path(self) -> Path:
        return self.root / "AUTOBIOGRAPHY.md"

    @property
    def map_path(self) -> Path:
        return self.root / "MAP.md"

    @property
    def topics_dir(self) -> Path:
        return self.root / "topics"

    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"

    @property
    def epochs_dir(self) -> Path:
        return self.root / "epochs"

    @property
    def workspace_dir(self) -> Path:
        return self.root / "workspace"

    @property
    def attachments_dir(self) -> Path:
        return self.root / "attachments"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def episodes_db_path(self) -> Path:
        return self.root / "episodes.sqlite"

    @property
    def workers_db_path(self) -> Path:
        return self.root / "workers.sqlite"

    @property
    def schedules_db_path(self) -> Path:
        return self.root / "schedules.sqlite"

    @property
    def ideas_db_path(self) -> Path:
        return self.root / "ideas.sqlite"

    @property
    def budget_db_path(self) -> Path:
        return self.root / "budget.sqlite"

    @property
    def rsi_db_path(self) -> Path:
        return self.root / "rsi.sqlite"

    @property
    def rsi_state_path(self) -> Path:
        return self.root / "rsi-state.json"

    @property
    def rsi_worktrees_dir(self) -> Path:
        return self.root / "rsi-worktrees"

    @property
    def reflection_state_path(self) -> Path:
        return self.root / "reflection.json"

    @property
    def journal_dir(self) -> Path:
        return self.root / "journal"

    @property
    def gitignore_path(self) -> Path:
        return self.root / ".gitignore"

    @property
    def git_dir(self) -> Path:
        return self.root / ".git"

    @property
    def secrets_env_path(self) -> Path:
        return self.root / "secrets.env"

    def set_secret_env(self, key_name: str, value: str, *, inject_env: bool = True) -> dict[str, Any]:
        """Atomically save a secret into 0600 secrets.env and inject it into os.environ."""
        return upsert_secret_env(key_name, value, home_root=self.root, inject_env=inject_env)

    def load_secrets_env(self, *, override: bool = False) -> dict[str, Any]:
        """Load secrets.env into os.environ without clobbering existing vars unless override=True."""
        return load_secrets_env(home_root=self.root, override=override)

    def _ensure_private_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            if hasattr(os, "getuid") and self.root.stat().st_mode & 0o077 and self.root.stat().st_uid == os.getuid():
                self.root.chmod(0o700)

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.quotePath=false",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Ray",
            "-c",
            "user.email=ray@local.freehand",
            *args,
        ]
        return subprocess.run(
            cmd,
            cwd=self.root,
            env=_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=check,
        )

    def _has_head(self) -> bool:
        if not self.git_dir.is_dir():
            return False
        try:
            proc = self._git("rev-parse", "--verify", "HEAD", check=False)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _head_sha(self) -> str:
        if not self.git_dir.is_dir():
            return ""
        try:
            proc = self._git("rev-parse", "--verify", "HEAD", check=False)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def _ensure_gitignore(self) -> bool:
        if self.gitignore_path.is_file():
            existing = self.gitignore_path.read_text(encoding="utf-8", errors="replace")
            lines = [ln.rstrip("\n") for ln in existing.splitlines()]
        else:
            existing = ""
            lines = []
        present = {ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")}
        missing = [entry for entry in GITIGNORE_ENTRIES if entry not in present]
        if not missing and self.gitignore_path.is_file():
            return False
        parts: list[str] = []
        if existing:
            parts.append(existing.rstrip("\n"))
            parts.append("")
            parts.append("# Required runtime & secret exclusions")
        else:
            parts.append("# Secrets and runtime state (never versioned)")
        parts.extend(missing)
        self.gitignore_path.write_text("\n".join(parts) + "\n", encoding="utf-8")
        return True

    def _unstage_forbidden(self) -> None:
        proc = self._git("diff", "--cached", "--name-only", "-z", check=False)
        if proc.returncode != 0 or not proc.stdout:
            return
        bad = [p for p in proc.stdout.split("\0") if p and _is_forbidden_path(p)]
        if bad:
            self._git("reset", "-q", "HEAD", "--", *bad, check=False)
            # In an unborn repo HEAD does not exist, so remove from index directly.
            still = self._git("diff", "--cached", "--name-only", "-z", check=False)
            remaining = [p for p in (still.stdout or "").split("\0") if p and _is_forbidden_path(p)]
            if remaining:
                self._git("rm", "--cached", "-f", "--", *remaining, check=False)

    def _status_entries(self) -> list[tuple[str, str]]:
        proc = self._git("status", "--porcelain", "-z", "-uall", check=False)
        if proc.returncode != 0 or not proc.stdout:
            return []
        tokens = proc.stdout.split("\0")
        entries: list[tuple[str, str]] = []
        idx = 0
        while idx < len(tokens):
            rec = tokens[idx]
            idx += 1
            if len(rec) < 4:
                continue
            xy = rec[:2]
            path = rec[3:]
            if "R" in xy or "C" in xy:
                if idx < len(tokens):
                    idx += 1
            if path:
                entries.append((xy, path))
        return entries

    def _stage_allowed(self) -> list[str]:
        # Enumerate paths before staging so forbidden files never enter .git/objects/ via `git add -A`.
        allowed: list[str] = []
        seen: set[str] = set()
        for xy, rel_path in self._status_entries():
            # Already-staged entries without unstaged worktree changes (e.g. git rm/mv) must not be passed to git add.
            if xy != "??" and xy[1] == " ":
                continue
            if not rel_path or _is_forbidden_path(rel_path) or rel_path in seen:
                continue
            seen.add(rel_path)
            allowed.append(rel_path)
        for i in range(0, len(allowed), 200):
            chunk = allowed[i : i + 200]
            self._git("add", "--", *chunk, check=True)
        self._unstage_forbidden()
        proc = self._git("diff", "--cached", "--name-only", "-z", check=False)
        if proc.returncode != 0 or not proc.stdout:
            return []
        return sorted(p for p in proc.stdout.split("\0") if p)

    def ensure(self) -> dict[str, Any]:
        """Alias for idempotent bootstrap() so callers can initialize assistant home explicitly."""
        return self.bootstrap()

    def bootstrap(self) -> dict[str, Any]:
        """Idempotently create home files, directories, .gitignore, local Git repo, and initial commit."""
        with _LOCK:
            self._ensure_private_root()
            for folder in (self.skills_dir, self.bin_dir, self.topics_dir, self.epochs_dir,
                           self.workspace_dir, self.attachments_dir, self.logs_dir):
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            created: list[str] = []
            lang = _effective_lang(home_root=self.root)
            starter_docs = get_starter_docs(lang, home_root=self.root)
            defaults = (
                (self.self_path, starter_docs["SELF.md"]),
                (self.user_path, starter_docs["USER.md"]),
                (self.memory_path, starter_docs["MEMORY.md"]),
                (self.autobiography_path, starter_docs["AUTOBIOGRAPHY.md"]),
                (self.map_path, starter_docs["MAP.md"]),
            )
            for path, content in defaults:
                if not path.exists():
                    path.write_text(content, encoding="utf-8")
                    created.append(path.name)

            has_head = self._has_head()
            for skill_name, skill_content in get_starter_skills(lang, home_root=self.root).items():
                rel_skill = f"skills/{skill_name}/SKILL.md"
                target = self.skills_dir / skill_name / "SKILL.md"
                if target.exists():
                    continue
                if has_head:
                    hist = self._git("log", "-n", "1", "--format=%H", "--", rel_skill, check=False)
                    if hist.returncode == 0 and hist.stdout.strip():
                        continue
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target.write_text(skill_content, encoding="utf-8")
                created.append(rel_skill)

            # Create .gitkeep only when empty so Git tracks the directory structure without fake entries.
            for tracked_dir in (self.skills_dir, self.bin_dir, self.topics_dir):
                if not any(tracked_dir.iterdir()):
                    (tracked_dir / ".gitkeep").write_text("", encoding="utf-8")

            self._ensure_gitignore()

            git_initialized = False
            if not self.git_dir.is_dir():
                proc = self._git("init", "-b", "main", check=False)
                if proc.returncode != 0:
                    self._git("init", check=True)
                self._git("config", "user.name", "Ray", check=False)
                self._git("config", "user.email", "ray@local.freehand", check=False)
                self._git("config", "commit.gpgsign", "false", check=False)
                git_initialized = True

            bootstrapped_commit = ""
            if not self._has_head():
                staged = self._stage_allowed()
                if staged:
                    msg = (
                        "bootstrap: initialize assistant home\n\n"
                        "Kind: bootstrap\n"
                        f"Timestamp: {_iso_utc()}\n"
                        f"Files: {', '.join(staged[:20])}\n"
                    )
                    self._git("commit", "--no-verify", "-q", "-m", msg, check=True)
                    bootstrapped_commit = self._head_sha()

            return {
                "root": str(self.root),
                "created": created,
                "git_initialized": git_initialized,
                "bootstrap_commit": bootstrapped_commit,
                "head": self._head_sha(),
            }

    def commit_turn(
        self,
        *,
        session_id: str = "",
        turn_index: int | None = None,
        reason: str = "turn",
        timestamp: float | None = None,
        subject_prefix: str = "",
        extra_meta: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Auto-commit any changes to tracked persona, memory, skills, or bin files."""
        with _LOCK:
            if not (self.git_dir.is_dir() and self.self_path.is_file()):
                self.bootstrap()
            else:
                self._ensure_private_root()
            status = self._git("status", "--porcelain", check=False)
            head = self._head_sha()
            if status.returncode != 0 or not status.stdout.strip():
                return {"committed": False, "reason": "clean", "commit": head, "short": head[:8]}

            files = self._stage_allowed()
            if not files:
                return {"committed": False, "reason": "clean", "commit": head, "short": head[:8]}

            iso_ts = _iso_utc(timestamp)
            turn_label = str(turn_index) if turn_index is not None else "n/a"
            clean_prefix = " ".join(str(subject_prefix or "").split()).rstrip(":").strip()
            # Never allow a non-bootstrap checkpoint to spoof the protected `bootstrap:` prefix.
            if clean_prefix.lower() == "bootstrap" or clean_prefix.lower().startswith("bootstrap:"):
                clean_prefix = ""
            trimmed_prefix = clean_prefix[:48].rstrip(":").strip()
            prefix = trimmed_prefix if trimmed_prefix else f"turn {turn_label}"
            subject = f"{prefix}: {', '.join(files[:4])}"
            if len(files) > 4:
                subject += f" (+{len(files) - 4})"
            subject = subject[:110]
            clean_reason = " ".join(str(reason or "turn").split()) or "turn"
            clean_session = " ".join(str(session_id or "").split()) or "unknown"
            body = [
                subject,
                "",
                f"Kind: {clean_reason}",
                f"Session: {clean_session}",
                f"Turn: {turn_label}",
                f"Timestamp: {iso_ts}",
                f"Files: {', '.join(files[:50])}",
            ]
            if extra_meta:
                reserved = {"kind", "session", "turn", "timestamp", "files"}
                for raw_k, raw_v in extra_meta.items():
                    key = " ".join(str(raw_k or "").replace(":", "").split())
                    val = " ".join(str(raw_v or "").split())[:200]
                    if key and val and key.lower() not in reserved:
                        body.append(f"{key}: {val}")
            self._git("commit", "--no-verify", "-q", "-m", "\n".join(body) + "\n", check=True)
            sha = self._head_sha()
            return {
                "committed": True,
                "commit": sha,
                "short": sha[:8],
                "files": files,
                "subject": subject,
                "timestamp": iso_ts,
                "session_id": session_id,
                "turn_index": turn_index,
            }

    def history(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent assistant-home Git commits (read-only)."""
        if not self._has_head():
            return []
        count = max(1, min(int(limit), 500))
        fmt = "%H%x1f%h%x1f%P%x1f%cI%x1f%s%x1f%b%x1e"
        proc = self._git("log", f"-n{count}", f"--format={fmt}", check=False)
        if proc.returncode != 0:
            return []
        entries: list[dict[str, Any]] = []
        for raw in proc.stdout.split("\x1e"):
            record = raw.strip("\r\n")
            if not record:
                continue
            fields = record.split("\x1f", 5)
            if len(fields) < 5:
                continue
            sha, short, parents, ts, subject = fields[:5]
            body = fields[5] if len(fields) > 5 else ""
            meta: dict[str, str] = {}
            for line in body.splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip().lower()] = v.strip()
            ft = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha, check=False)
            files = [ln.strip() for ln in (ft.stdout or "").splitlines() if ln.strip()]
            is_bootstrap = (not parents.strip()) or subject.startswith("bootstrap:")
            entries.append({
                "commit": sha,
                "short": short,
                "parents": parents.split(),
                "timestamp": ts,
                "subject": subject,
                "files": files,
                "session_id": meta.get("session", ""),
                "turn": meta.get("turn", ""),
                "kind": meta.get("kind", "bootstrap" if is_bootstrap else "turn"),
                "is_bootstrap": is_bootstrap,
            })
        return entries

    def veto_last_turn(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Roll back the most recent assistant-home Git commit (refuses to revert the initial bootstrap commit)."""
        with _LOCK:
            if not self._has_head():
                return {
                    "ok": False,
                    "refused": False,
                    "error": "Assistant home git repository is not initialized.",
                }
            proc = self._git("log", "-n1", "--format=%H%x1f%h%x1f%P%x1f%s", check=False)
            if proc.returncode != 0 or not proc.stdout.strip():
                return {"ok": False, "refused": False, "error": "Could not inspect HEAD commit."}
            sha, short, parents, subject = (proc.stdout.strip().split("\x1f", 3) + ["", "", "", ""])[:4]
            if not parents.strip() or subject.startswith("bootstrap:"):
                return {
                    "ok": False,
                    "refused": True,
                    "reason": "initial_commit",
                    "error": "Refusing to veto the initial bootstrap commit.",
                    "commit": sha,
                    "short": short,
                    "subject": subject,
                }
            parent_proc = self._git("rev-parse", "--verify", "HEAD~1", check=False)
            if parent_proc.returncode != 0:
                return {
                    "ok": False,
                    "refused": True,
                    "reason": "initial_commit",
                    "error": "Refusing to veto the initial bootstrap commit.",
                    "commit": sha,
                    "short": short,
                    "subject": subject,
                }
            dirty_files = sorted({
                rel_path
                for xy, rel_path in self._status_entries()
                if xy != "??" or not _is_forbidden_path(rel_path)
            })
            if dirty_files:
                return {
                    "ok": False,
                    "refused": True,
                    "reason": "dirty_worktree",
                    "error": (
                        "Refusing to veto: assistant home has uncommitted changes "
                        f"({', '.join(dirty_files[:5])}). Commit or discard them first."
                    ),
                    "dirty_files": dirty_files,
                }
            parent_sha = parent_proc.stdout.strip()
            parent_subj_proc = self._git("log", "-n1", "--format=%s", parent_sha, check=False)
            parent_subject = parent_subj_proc.stdout.strip() if parent_subj_proc.returncode == 0 else ""
            files_proc = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", sha, check=False)
            files = [ln.strip() for ln in (files_proc.stdout or "").splitlines() if ln.strip()]
            stat_proc = self._git("show", "--stat", "--format=", sha, check=False)
            diff_stat = stat_proc.stdout.strip() if stat_proc.returncode == 0 else ""
            result: dict[str, Any] = {
                "ok": True,
                "dry_run": bool(dry_run),
                "reverted_commit": sha,
                "reverted_short": short,
                "reverted_subject": subject,
                "target_commit": parent_sha,
                "target_short": parent_sha[:8],
                "target_subject": parent_subject,
                "files": files,
                "diff_stat": diff_stat,
            }
            if dry_run:
                return result
            reset = self._git("reset", "--hard", "HEAD~1", check=False)
            if reset.returncode != 0:
                return {
                    "ok": False,
                    "refused": False,
                    "error": (reset.stderr or reset.stdout or "git reset failed").strip(),
                }
            return result

    def git_status_summary(self) -> dict[str, Any]:
        """Strictly read-only summary of assistant-home Git repository state."""
        if not self.git_dir.is_dir():
            return {"initialized": False, "commits": 0, "head": "", "head_short": ""}
        head = self._head_sha()
        if not head:
            return {"initialized": True, "commits": 0, "head": "", "head_short": ""}
        count_proc = self._git("rev-list", "--count", "HEAD", check=False)
        raw_count = count_proc.stdout.strip() if count_proc.returncode == 0 else ""
        commits = int(raw_count) if raw_count.isdigit() else 0
        return {
            "initialized": True,
            "commits": commits,
            "head": head,
            "head_short": head[:8],
        }

    def _startup_context_specs(
        self,
        *,
        max_file_chars: int = DEFAULT_MAX_FILE_CHARS,
        max_memory_chars: int = DEFAULT_MAX_MEMORY_CHARS,
    ) -> tuple[tuple[str, Path, int, str], ...]:
        return (
            ("SELF.md", self.self_path, max_file_chars, "head"),
            ("USER.md", self.user_path, max_file_chars, "head"),
            ("MAP.md", self.map_path, max_file_chars, "head"),
            ("MEMORY.md", self.memory_path, max_memory_chars, "head_tail"),
        )

    def context_budget_status(
        self,
        *,
        max_file_chars: int = DEFAULT_MAX_FILE_CHARS,
        max_memory_chars: int = DEFAULT_MAX_MEMORY_CHARS,
        warn_ratio: float = DEFAULT_CONTEXT_WARN_RATIO,
    ) -> dict[str, Any]:
        """Return strictly read-only startup context budget telemetry for SELF/USER/MAP/MEMORY."""
        files: dict[str, dict[str, Any]] = {}
        clipped_files: list[str] = []
        near_limit_files: list[str] = []
        for label, path, limit, mode in self._startup_context_specs(
            max_file_chars=max_file_chars,
            max_memory_chars=max_memory_chars,
        ):
            exists = path.is_file()
            chars = 0
            if exists:
                try:
                    chars = len(path.read_text(encoding="utf-8", errors="replace").strip())
                except OSError:
                    exists = False
            overflow = max(0, chars - limit) if exists and chars > 0 else 0
            clipped = bool(exists and chars > 0 and (limit <= 0 or chars > limit))
            ratio = round(chars / limit, 4) if (exists and limit > 0) else (1.0 if clipped else 0.0)
            near_limit = bool(exists and not clipped and limit > 0 and ratio >= warn_ratio)
            files[label] = {
                "path": str(path),
                "exists": exists,
                "chars": chars,
                "limit": limit,
                "overflow_chars": overflow,
                "ratio": ratio,
                "clipped": clipped,
                "near_limit": near_limit,
                "clip_mode": mode,
            }
            if clipped:
                clipped_files.append(label)
            elif near_limit:
                near_limit_files.append(label)
        return {
            "limits": {
                "max_file_chars": max_file_chars,
                "max_memory_chars": max_memory_chars,
            },
            "files": files,
            "any_clipped": bool(clipped_files),
            "clipped_files": clipped_files,
            "near_limit_files": near_limit_files,
        }

    def context_block(
        self,
        *,
        handoff: str = "",
        memory_cli: str | None = None,
        worker_cli: str | None = None,
        cron_cli: str | None = None,
        notify_cli: str | None = None,
        ideas_cli: str | None = None,
        reflect_cli: str | None = None,
        rsi_cli: str | None = None,
        provider_cli: str | None = None,
        gateway_cli: str | None = None,
        max_file_chars: int = DEFAULT_MAX_FILE_CHARS,
        max_memory_chars: int = DEFAULT_MAX_MEMORY_CHARS,
        memory_head_ratio: float = DEFAULT_MEMORY_HEAD_RATIO,
    ) -> str:
        """Build a concise prompt-cache-friendly <assistant-context> block for session or epoch start."""
        cli_cmd = memory_cli or memory_cli_command()
        w_cli_cmd = worker_cli or worker_cli_command()
        c_cli_cmd = cron_cli or cron_cli_command()
        n_cli_cmd = notify_cli or notify_cli_command()
        i_cli_cmd = ideas_cli or ideas_cli_command()
        r_cli_cmd = reflect_cli or reflect_cli_command()
        rsi_cli_cmd = rsi_cli or rsi_cli_command()
        p_cli_cmd = provider_cli or provider_cli_command()
        g_cli_cmd = gateway_cli or gateway_cli_command()
        lines = [
            f'<assistant-context home="{self.root}">',
            f"Persistent assistant home: `{self.root}` (auto-versioned in local Git; `/veto` reverts the last turn).",
            f"Reusable skills directory: `{self.skills_dir}` (`<name>/SKILL.md`, live-discovered automatically).",
            f"Helper scripts directory: `{self.bin_dir}` (on PATH; executable scripts run directly via bash).",
            f"Unified mental map & linked topics: `{self.map_path}` and `{self.topics_dir}` (`[[topic-slug]]` links).",
            f"Daily journal directory: `{self.journal_dir}` (`YYYY-MM-DD.md`).",
            f"Autobiography log: `{self.autobiography_path}`.",
            "",
            format_host_capabilities(probe_host_capabilities(self.root)),
            "",
            "Episodic memory & versioning CLI (run via bash):",
            f"- `{cli_cmd} search \"<query>\" [--limit N] [--since YYYY-MM-DD] [--session <id>] [--json]`",
            f"- `{cli_cmd} recent [--limit N] [--json]`",
            f"- `{cli_cmd} show <episode_id> [--json]`",
            f"- `{cli_cmd} stats [--json]`",
            f"- `{cli_cmd} history [--limit N] [--json]`",
            f"- `{cli_cmd} veto [--dry-run] [--json]`",
            f"- `{cli_cmd} rollover [--force] [--json]`",
            "",
            "Background worker pool CLI (run via bash; non-blocking):",
            f"- `{w_cli_cmd} spawn \"<task>\" [--title \"...\"] [--cwd <path>] [--model <m>] "
            "[--max-turns N] [--max-cost USD] [--json]`",
            f"- `{w_cli_cmd} list [--status all|active|done] [--limit N] [--json]`",
            f"- `{w_cli_cmd} status <id> [--json]`",
            f"- `{w_cli_cmd} result <id> [--full] [--json]`",
            f"- `{w_cli_cmd} send <id> \"<message>\" [--json]`",
            f"- `{w_cli_cmd} cancel <id> [--json]`",
            "Finished workers wake you automatically with a `[worker-handback]` message; "
            "reply right away after spawning.",
            "",
            "Scheduler, notifications, ideas & reflection CLI (run via bash):",
            f"- `{c_cli_cmd} add --name '...' (--cron '...' | --every N | --at '<ISO>' | --webhook | --watch <path>) "
            "--prompt '...' [--check-cmd '...'] [--target worker|foreground|notify] [--paused] [--json]`",
            f"- `{c_cli_cmd} list|show|enable|disable|delete|run|budget|"
            "install-reflection|install-living ... [--json]`",
            f"- `{n_cli_cmd} \"<message>\" [--channel auto|all|<platform>] [--chat <id>] [--subject \"...\"] [--json]`",
            f"- `{i_cli_cmd} add|list|show|update|done|dismiss ... [--json]`",
            f"- `{r_cli_cmd} --tier light|daily|weekly [--dry-run] [--json]`",
            f"- `{rsi_cli_cmd} run \"<hypothesis>\" [--mode auto|confirm] [--eval-cmd \"...\"] [--json]` "
            "(code-level self-evolution in isolated worktree; `/veto-code` reverts)",
            f"- `{rsi_cli_cmd} list|show|verify|promote|reject|veto|status ... [--json]`",
            f"- `{p_cli_cmd} detect|list|add|test|use|remove|fallback ... [--json]` "
            "(use `--api-key-stdin`; hot-switches live session; fallback chain auto-recovers)",
            f"- `{g_cli_cmd} add-channel|remove-channel|reload|secret-card ... [--json]` "
            "(use `--secret-stdin` or Feishu `secret-card` for provider/channel/env; never ask for plaintext keys)",
            "- Self-upgrade Ray: always run `ray update` (never hand-craft bare `uv tool install` against the "
            "repo), then verify `ray gateway status` shows enabled channels as `connected`.",
        ]
        rendered_sections: list[tuple[str, Path, str]] = []
        clipped_entries: list[tuple[str, dict[str, Any]]] = []
        for label, path, limit, mode in self._startup_context_specs(
            max_file_chars=max_file_chars,
            max_memory_chars=max_memory_chars,
        ):
            if path.is_file():
                raw_text = path.read_text(encoding="utf-8", errors="replace")
                body, clip_stats = _clip_text_with_stats(
                    raw_text,
                    limit,
                    path,
                    mode=mode,
                    head_ratio=memory_head_ratio,
                )
                if clip_stats["clipped"]:
                    clipped_entries.append((label, clip_stats))
                if body:
                    rendered_sections.append((label, path, body))
        if clipped_entries:
            lines.extend([
                "",
                "## Startup Context Budget Warning",
                "One or more startup files exceeded their context char budget and were clipped:",
            ])
            for label, st in clipped_entries:
                mode_label = "head+tail" if st["mode"] == "head_tail" else "head-only"
                lines.append(
                    f"- `{label}`: {st['total_chars']}/{st['limit']} chars "
                    f"({st['omitted_chars']} omitted, {mode_label})"
                )
            lines.append(
                "Compact overflowing files (keep rules/pins & concise index in L1; "
                "offload deep details to `topics/<slug>.md`)."
            )
        for label, path, body in rendered_sections:
            lines.extend(["", f"## {label} (`{path}`)", body])
        if handoff.strip():
            lines.extend(["", handoff.strip()])
        lines.append("</assistant-context>")
        return "\n".join(lines)


def load_daemon_config() -> dict[str, Any]:
    return _read_json(daemon_config_path())


def ensure_daemon_config(*, port: int | None = None) -> dict[str, Any]:
    """Return persisted host, port, and auth token for the persistent daemon.

    When port == 0, an ephemeral port is returned for this invocation without overwriting a saved fixed port.
    """
    with _LOCK:
        path = daemon_config_path()
        data = _read_json(path)
        changed = False
        if not isinstance(data.get("host"), str) or not data["host"]:
            data["host"] = "127.0.0.1"
            changed = True
        saved_port = data.get("port")
        if not isinstance(saved_port, int) or not (1 <= saved_port <= 65535):
            data["port"] = DEFAULT_DAEMON_PORT
            changed = True
        if port is not None and port > 0 and data.get("port") != int(port):
            data["port"] = int(port)
            changed = True
        if not isinstance(data.get("token"), str) or len(data["token"]) < 16:
            data["token"] = secrets.token_urlsafe(24)
            changed = True
        if changed or not path.exists():
            data["updated"] = time.time()
            atomic_write_json(path, data, mode=0o600)
        effective = dict(data)
        if port == 0:
            effective["port"] = 0
        return effective


def get_canonical_session_id() -> str | None:
    """Return the persisted canonical assistant session ID if it still exists on disk."""
    data = _read_json(_resolve_home_path() / "assistant.json")
    sid = data.get("canonical_session_id")
    if not isinstance(sid, str) or not sid or "/" in sid or sid in (".", ".."):
        return None
    if not (session.sessions_dir() / sid / "session.json").is_file():
        return None
    return sid


def is_canonical_session(session_dir: Path) -> bool:
    """True when *session_dir* is the canonical persistent assistant session."""
    meta = _read_json(session_dir / "session.json")
    if meta.get("assistant_canonical") is True:
        return True
    canonical_id = get_canonical_session_id()
    return canonical_id is not None and session_dir.name == canonical_id


def is_gateway_session(session_dir: Path) -> bool:
    """True when *session_dir* was created for a gateway-routed chat binding."""
    meta = _read_json(session_dir / "session.json")
    return meta.get("gateway_routed") is True


def ensure_canonical_session(*, overrides: dict[str, Any] | None = None, reset: bool = False) -> Path:
    """Return (or create) the single canonical persistent assistant session directory."""
    with _LOCK:
        home = AssistantHome()
        home.bootstrap()
        if not reset:
            sid = get_canonical_session_id()
            if sid is not None:
                return session.sessions_dir() / sid
        workspace = home.workspace_dir
        d = session.create(workspace, interactive=True, overrides=overrides, project=False, web=True)
        meta_path = d / "session.json"
        info = _read_json(meta_path)
        info["title"] = CANONICAL_TITLE
        info["assistant_canonical"] = True
        session._atomic_write_json(meta_path, info)
        existing_state = _read_json(state_path())
        updated_state = {
            **existing_state,
            "canonical_session_id": d.name,
            "name": DEFAULT_ASSISTANT_NAME,
            "workspace": str(workspace),
            "updated": time.time(),
        }
        atomic_write_json(state_path(), updated_state, mode=0o600)
        return d


def rotate_canonical_session(*, overrides: dict[str, Any] | None = None) -> Path:
    """Start a fresh canonical session (used by /new in owner DMs)."""
    return ensure_canonical_session(overrides=overrides, reset=True)


def _readonly_memory_summary(sid: str | None) -> dict[str, Any]:
    """Read-only summary of episodes DB, rolling epoch state, and Git snapshots (never creates files)."""
    from freehand.assistant import episodes, rolling

    root = _resolve_home_path()
    ep = episodes.readonly_stats(root / "episodes.sqlite")
    git_info = AssistantHome(root).git_status_summary()
    epoch = rolling.readonly_epoch_state(session.sessions_dir() / sid) if sid else {
        "epoch_id": 1,
        "total_rollovers": 0,
        "carried_turns": 0,
        "last_rollover_ts": None,
        "last_rollover_reason": "",
    }
    return {
        "episodes": ep["episodes"],
        "sessions": ep["sessions"],
        "tokens_archived": ep["token_estimate"],
        "db_exists": ep["exists"],
        "epoch_id": int(epoch.get("epoch_id") or 1),
        "rollovers": int(epoch.get("total_rollovers") or 0),
        "last_rollover_ts": epoch.get("last_rollover_ts"),
        "last_rollover_reason": str(epoch.get("last_rollover_reason") or ""),
        "git_initialized": git_info["initialized"],
        "git_commits": git_info["commits"],
        "git_head": git_info["head_short"],
    }


def _readonly_workers_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of background worker pool state (never creates workers.sqlite)."""
    from freehand.assistant import workers

    manager = getattr(hub, "workers", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=8)
    root = _resolve_home_path()
    return workers.readonly_summary(root / "workers.sqlite", limit=8)


def _readonly_schedules_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of persistent schedules (never creates schedules.sqlite or leaks secrets)."""
    from freehand.assistant import scheduler

    manager = getattr(hub, "scheduler", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=8)
    root = _resolve_home_path()
    return scheduler.readonly_summary(root / "schedules.sqlite", limit=8)


def _readonly_budget_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of daily autonomous budget (never creates budget.sqlite)."""
    from freehand.assistant import budget

    tracker = getattr(hub, "budget", None) if hub is not None else None
    if tracker is not None:
        return tracker.status(recent_limit=5)
    root = _resolve_home_path()
    return budget.readonly_status(root / "budget.sqlite", recent_limit=5)


def _readonly_ideas_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of the idea pool (never creates ideas.sqlite)."""
    from freehand.assistant import ideas

    store = getattr(hub, "ideas", None) if hub is not None else None
    if store is not None:
        return store.readonly_summary(limit=5)
    root = _resolve_home_path()
    return ideas.readonly_summary(root / "ideas.sqlite", limit=5)


def _readonly_rsi_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of Level 3 RSI experiments (never creates rsi.sqlite)."""
    from freehand.assistant import rsi

    manager = getattr(hub, "rsi", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=5)
    root = _resolve_home_path()
    return rsi.readonly_summary(root / "rsi.sqlite", limit=5)


def _readonly_providers_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of configured provider profiles (never creates providers.json or leaks keys)."""
    from freehand.assistant import providers as asst_providers

    store = getattr(hub, "providers", None) if hub is not None else None
    if store is not None:
        summary = dict(store.readonly_summary())
    else:
        root = _resolve_home_path()
        summary = dict(asst_providers.readonly_summary(home_root=root))
    fb_state = getattr(hub, "fallback_state", None) if hub is not None else None
    if fb_state is not None:
        summary["fallback_state"] = fb_state.status()
    return summary


def get_proactive_prefs(home_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only lookup of pending_mentions, nudge_cooldown_factor, and quiet_until in assistant.json."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    data = _read_json(root / "assistant.json")
    raw_mentions = data.get("pending_mentions")
    mentions = [dict(m) for m in raw_mentions if isinstance(m, dict)] if isinstance(raw_mentions, list) else []
    try:
        factor = max(1.0, min(8.0, float(data.get("nudge_cooldown_factor") or 1.0)))
    except (TypeError, ValueError):
        factor = 1.0
    try:
        quiet_until = max(0.0, float(data.get("quiet_until") or 0.0))
    except (TypeError, ValueError):
        quiet_until = 0.0
    return {
        "pending_mentions": mentions,
        "nudge_cooldown_factor": factor,
        "quiet_until": quiet_until,
    }


DEFAULT_FOCUS_EXPAND_INTERVAL_S = 14400.0
_MAX_FOCUS_TOPICS = 200


def get_focus_learning_state(home_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only lookup of concentric idle-learning state in assistant.json['focus_learning']."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    data = _read_json(root / "assistant.json")
    raw = data.get("focus_learning")
    cfg = raw if isinstance(raw, dict) else {}
    try:
        last_run_ts = max(0.0, float(cfg.get("last_run_ts") or 0.0))
    except (TypeError, ValueError):
        last_run_ts = 0.0
    try:
        interval_s = float(cfg.get("interval_s") or DEFAULT_FOCUS_EXPAND_INTERVAL_S)
        if interval_s <= 0.0:
            interval_s = DEFAULT_FOCUS_EXPAND_INTERVAL_S
    except (TypeError, ValueError):
        interval_s = DEFAULT_FOCUS_EXPAND_INTERVAL_S
    topics: dict[str, float] = {}
    raw_topics = cfg.get("topics")
    if isinstance(raw_topics, dict):
        for k, v in raw_topics.items():
            slug = str(k or "").strip()
            if not slug:
                continue
            try:
                topics[slug] = max(0.0, float(v or 0.0))
            except (TypeError, ValueError):
                continue
    return {
        "last_run_ts": last_run_ts,
        "topics": topics,
        "interval_s": interval_s,
    }


def mark_focus_topic_studied(
    slug: str,
    home_root: Path | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Atomically record that a focus-expansion topic was studied in assistant.json['focus_learning']."""
    clean_slug = str(slug or "").strip()
    if not clean_slug:
        raise ValueError("Focus topic slug must not be empty.")
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "assistant.json"
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        data = _read_json(target)
        raw = data.get("focus_learning")
        cur = dict(raw) if isinstance(raw, dict) else {}
        raw_topics = cur.get("topics")
        topics: dict[str, float] = {}
        if isinstance(raw_topics, dict):
            for k, v in raw_topics.items():
                name = str(k or "").strip()
                if not name:
                    continue
                try:
                    topics[name] = max(0.0, float(v or 0.0))
                except (TypeError, ValueError):
                    continue
        topics[clean_slug] = ts
        if len(topics) > _MAX_FOCUS_TOPICS:
            newest = sorted(topics.items(), key=lambda kv: (-kv[1], kv[0]))[:_MAX_FOCUS_TOPICS]
            topics = dict(newest)
        try:
            interval_s = float(cur.get("interval_s") or DEFAULT_FOCUS_EXPAND_INTERVAL_S)
            if interval_s <= 0.0:
                interval_s = DEFAULT_FOCUS_EXPAND_INTERVAL_S
        except (TypeError, ValueError):
            interval_s = DEFAULT_FOCUS_EXPAND_INTERVAL_S
        updated = {
            "last_run_ts": ts,
            "topics": topics,
            "interval_s": interval_s,
        }
        data["focus_learning"] = updated
        data["updated"] = ts
        atomic_write_json(target, data, mode=0o600)
    return updated


def queue_pending_mention(
    note: str,
    *,
    source: str = "manual",
    home_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Queue a concise 1-line '顺口提' note in assistant.json (zero new DBs) for the next substantive turn."""
    clean = " ".join(str(note or "").split())[:240]
    if not clean:
        raise ValueError("Mention note must not be empty.")
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "assistant.json"
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        data = _read_json(target)
        raw = data.get("pending_mentions")
        items = [dict(m) for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
        entry = {
            "id": f"m_{uuid.uuid4().hex[:8]}",
            "text": clean,
            "source": str(source or "manual")[:60],
            "created_at": ts,
            "delivered": False,
        }
        items.append(entry)
        # Keep the queue compact by retaining undelivered items plus a tiny tail of delivered ones.
        if len(items) > 30:
            undel = [m for m in items if not m.get("delivered")]
            deliv = [m for m in items if m.get("delivered")][-10:]
            items = (deliv + undel)[-30:]
        data["pending_mentions"] = items
        data["updated"] = ts
        atomic_write_json(target, data, mode=0o600)
    return entry


def consume_next_mention(
    *,
    home_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Return and mark delivered the oldest undelivered pending mention (read-only when none exist)."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "assistant.json"
    if not target.is_file():
        return None
    ts = time.time() if now_ts is None else float(now_ts)
    with _LOCK:
        data = _read_json(target)
        raw = data.get("pending_mentions")
        if not isinstance(raw, list) or not raw:
            return None
        for idx, item in enumerate(raw):
            if isinstance(item, dict) and not item.get("delivered") and str(item.get("text") or "").strip():
                updated = {**item, "delivered": True, "delivered_at": ts}
                new_list = list(raw)
                new_list[idx] = updated
                data["pending_mentions"] = new_list
                data["updated"] = ts
                atomic_write_json(target, data, mode=0o600)
                return updated
    return None


VALID_DISPLAY_MODES: tuple[str, ...] = ("cot", "clean", "verbose")
DEFAULT_DISPLAY_MODE = "cot"


def normalize_display_mode(raw: Any) -> str | None:
    """Normalize a display mode value to 'cot', 'clean', or 'verbose', or None if invalid."""
    val = str(raw or "").strip().lower()
    return val if val in VALID_DISPLAY_MODES else None


def get_display_mode(home_root: Path | None = None) -> str:
    """Strictly read-only lookup of display mode in assistant.json (defaults to 'cot')."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    data = _read_json(root / "assistant.json")
    for key in ("display_mode", "feishu_display_mode"):
        norm = normalize_display_mode(data.get(key))
        if norm is not None:
            return norm
    return DEFAULT_DISPLAY_MODE


def set_display_mode(mode: str, *, home_root: Path | None = None) -> str:
    """Atomically persist display mode ('cot', 'clean', or 'verbose') in assistant.json (0600)."""
    norm = normalize_display_mode(mode)
    if norm is None:
        raise ValueError(f"Unsupported display mode {mode!r}; expected cot, clean, or verbose.")
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "assistant.json"
    with _LOCK:
        data = _read_json(target)
        data["display_mode"] = norm
        data.pop("feishu_display_mode", None)
        data["updated"] = time.time()
        atomic_write_json(target, data, mode=0o600)
    return norm


def set_quiet_mode(
    hours: float = 24.0,
    *,
    widen_factor: float = 2.0,
    home_root: Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Adjust quiet_until and nudge_cooldown_factor inside assistant.json (hours<=0 clears quiet mode)."""
    root = Path(home_root).expanduser() if home_root is not None else _resolve_home_path()
    target = root / "assistant.json"
    ts = time.time() if now_ts is None else float(now_ts)
    hrs = float(hours)
    with _LOCK:
        data = _read_json(target)
        if hrs <= 0:
            data["quiet_until"] = 0.0
            data["nudge_cooldown_factor"] = 1.0
        else:
            try:
                cur_factor = max(1.0, float(data.get("nudge_cooldown_factor") or 1.0))
            except (TypeError, ValueError):
                cur_factor = 1.0
            new_factor = min(8.0, round(cur_factor * max(1.0, float(widen_factor)), 2))
            data["quiet_until"] = max(float(data.get("quiet_until") or 0.0), ts + hrs * 3600.0)
            data["nudge_cooldown_factor"] = new_factor
        data["updated"] = ts
        atomic_write_json(target, data, mode=0o600)
        return {
            "quiet_until": float(data["quiet_until"]),
            "nudge_cooldown_factor": float(data["nudge_cooldown_factor"]),
            "active": float(data["quiet_until"]) > ts,
            "quiet_until_iso": _iso_utc(data["quiet_until"]) if data["quiet_until"] > 0 else "",
        }


def assistant_info(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of canonical assistant, gateway, memory, workers, schedules, budget, ideas, and RSI."""
    root = _resolve_home_path()
    sid = get_canonical_session_id()
    busy = False
    if hub is not None and sid is not None:
        controller = hub.controllers.get(sid)
        if controller is not None:
            busy = bool(controller.busy or controller.elsewhere)
    gateway = getattr(hub, "gateway", None) if hub is not None else None
    gw_summary = gateway.summary() if gateway is not None else None
    return {
        "name": DEFAULT_ASSISTANT_NAME,
        "label": CANONICAL_TITLE,
        "home": str(root),
        "session_id": sid,
        "busy": busy,
        "persistent": bool(getattr(hub, "persistent", False)) if hub is not None else False,
        "gateway_active": bool(gw_summary is not None),
        "gateway": gw_summary,
        "memory": _readonly_memory_summary(sid),
        "workers": _readonly_workers_summary(hub),
        "schedules": _readonly_schedules_summary(hub),
        "budget": _readonly_budget_summary(hub),
        "ideas": _readonly_ideas_summary(hub),
        "rsi": _readonly_rsi_summary(hub),
        "providers": _readonly_providers_summary(hub),
    }
