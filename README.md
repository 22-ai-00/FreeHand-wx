# FreeHand-wx（文鳐 / Ray）

**An always-on, self-evolving personal assistant and minimalist coding harness built from first principles.**

一个完全独立、7×24 常驻在线、像聪明可靠的人类伙伴一样思考与行动的个人助理——清晰理解目标、遇到阻力先思考“人坐在这台电脑前能不能完成”、天然使用浏览器与桌面、善用与自造工具、拥有像人类一样的单一连贯上下文，并能够自主沉淀、模仿学习、跨主题创新与自我进化。同时完整保留 Web / Electron 桌面工作台与 CLI 多端同步。

> **开源协议**：MIT License。本项目极简的单 `bash` 运行时理念最初源自 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)（核心 `runtime/` 保持纯标准库与 Python 3.9 兼容），在此之上独立演进为完整的常驻个人助理系统。

---

## 第一性原理与核心品质

大多数 Agent 框架给模型套上繁琐的规则、几十个预置工具、审批弹窗和僵硬的工作流。FreeHand-wx 反其道而行——给模型一颗极简外壳、一个长期记忆与工具箱、以及人类式的行事准则：

1. **清晰理解目标**：先想清你真正要达成的结果；目标明确就直接动手，只在真实歧义或高风险不可逆处简短问清一点。
2. **人类可行性优先 & 善用/自造工具**：遇到报错、缺失 API、登录墙或工具缺口时，绝不轻言“做不到”。先问：“聪明的人坐在这台电脑前能做到吗？” 能，就善用 CLI/API/浏览器/桌面 GUI/MCP，或当场在 `~/.ray-fh/bin/` 自造工具解决。
3. **总结、沉淀、模仿学习与创新**：解决难题或观察到你与优秀项目的思路后，主动提炼可复用规律沉淀进 `MEMORY.md`、`MAP.md`、`topics/` 与 `skills/`，跨主题联想出更有创造力的新解法并记入 `ideas.sqlite`，在空闲时静默验证，有真价值再主动汇报。
4. **诚实与证据优先**：绝不凭感觉宣称成功，所有结果以真实命令输出说话；自主变更全部透明留痕，随时 `/veto` 或 `/veto-code` 一键回滚。

---

## 整体架构

```text
  飞书 WS / Telegram / Discord / Slack / 钉钉 Stream / Email / CLI (--attach) / IDE
                                 │
                     ┌───────────▼───────────┐
                     │  常驻 Hub / Daemon     │  127.0.0.1:18790（热重载通道与模型）
                     │  主生命流 · Ray        │  单一连贯人类式上下文
                     └──┬────────┬────────┬──┘
                        │        │        │
        ┌───────────────▼──┐  ┌──▼────────▼────────┐  ┌─────────────────────┐
        │ 便携家目录        │  │ 后台并发 Worker 池   │  │ 主动生命引擎          │
        │ ~/.ray-fh (Git)  │  │ workers.sqlite     │  │ schedules.sqlite    │
        │ SELF / USER      │  │ 插话不取消任务       │  │ budget.sqlite (85%) │
        │ MAP + topics/    │  │ 完成后主动回推原通道  │  │ ideas.sqlite        │
        │ MEMORY / journal │  └────────────────────┘  │ light/daily/weekly  │
        │ skills/ + bin/   │                          │ Level 3 RSI + 看门狗 │
        │ episodes.sqlite  │                          └─────────────────────┘
        └──────────────────┘
```

### 核心能力一览

- **常驻 Daemon + Hermes 式多平台消息网关（6 大人类通信通道 + 跨通道统一身份）**：
  - 支持 **飞书 WS 长连接**、**Telegram**（纯标准库）、**Discord Gateway WS v10**、**Slack Socket Mode**、
    **钉钉 Stream Mode**、**Email（IMAP/SMTP 纯标准库）** 与本地回环调试；全部零公网 IP。
  - 所有渠道的 Owner 私聊均路由至同一条 **主生命流 · Ray**；`freehand notify --channel auto|all|<platform>`
    支持按最近活跃在线通道优先发送并在断连/失败时**自动故障转移回退**，或 `all` 全通道广播。
  - 支持对话内无重启热重载：`freehand gateway add-channel <platform> ... --reload` / `remove-channel` / `reload`。
  - 默认拒绝陌生人，硬编码 Owner 配对与群聊隔离（在进入 LLM 前完成鉴权）。
- **统一模型与编程工具订阅管理（`~/.ray-fh/providers.json`，`0600`）**：
  - 内置 `openai` / `chatgpt` / `codex` / `copilot` / `anthropic` / `claude` / `grok` / `xai` / `deepseek` /
    `openrouter` / `ollama` / `custom` / `proxy` 预设，并内置**本地编程工具订阅桥接**
    （`agy-sub` / `codex-sub` / `claude-sub` / `grok-sub` / `cursor-sub` / `dsh-sub`）：通过 Hub
    `/api/bridge/v1/*` 回环接口与 `freehand-tool-call` 协议桥接直接复用本机已登录订阅（零 API Key、
    子进程剥离 API Key 环境变量）。
  - `freehand provider detect` 只读探测本机已登录的 OAuth、编程工具 CLI/订阅就绪状态（`codex`、`claude`、
    `agy`、`grok`、`cursor-agent`、`dsh`、`ollama`）、环境变量与本地代理端口（绝不打印原始密钥）。
  - 通过 `--api-key-stdin` 安全录入，支持 `freehand provider test` 实测延迟/订阅就绪、`freehand provider use`
    或网关 `/model <profile>` **热切换当前主会话，无需重启守护进程**。
- **像人类一样的单一统一上下文**：
  - 只有一个主生命流（`主生命流 · Ray`），用 Git 版本化的 **`MAP.md` + `topics/<slug>.md` + `[[topic-slug]]`** 对事项分类并建立逻辑关系（依赖、关联、延续自、启发）。
  - **每轮自动情景召回（prompt-cache 安全）**：无损 SQLite FTS5 中文+英文情景库 `episodes.sqlite` + **1 跳 `[[link]]` 主题联想召回**，仅附加在当前输入消息前，绝不篡改历史前缀，写入情景库前自动剥离 `<recalled-memory>` 防止递归污染。
  - **工具配对安全滚动归档**：长会话自动无损归档至 `episodes.sqlite`，不破坏工具调用配对，`/veto` 一轮回滚 `~/.ray-fh` 变更。
- **天然操控浏览器、桌面与自主学习新技能**：
  - 启动时以只读方式探测本机能力（OS/GUI、`cua-driver`、Chrome/Playwright MCP、`uv`/`git`/`gh`/`node`/`brew`）。
  - 开箱预置 5 个极简实战技能（自动发现、可改、可 `/veto` 回滚）：
    - `problem-solving`：目标对齐 + 人类可行性升级梯 + 证据优先
    - `browser-control`：原生通过 Playwright MCP（可一键自注册并桥接 Chrome）或 CLI/GUI 操控真实浏览器
    - `desktop-control`：有桌面环境时用 `cua-driver` 与原生系统工具操作飞书、Chrome、Finder、系统设置等任意 App
    - `skill-learning`：自主沉淀新技能、编写 `bin/` 工具、安装外部 Skill / CLI / MCP Server
    - `self-config`：通过对话自助配置/测试/热切换模型与订阅，以及新增/热重载通信渠道（秘密仅走 stdin）
- **前台意识 + 后台持久并发 Worker 池**：慢任务异步扔进隔离 Worker，前台立刻回复不阻塞，完成后自动合并 `[worker-handback]` 唤醒并回推原聊天通道。
- **极简主动生命心跳**：
  - **对话后自动回味（Savoring）**：积累若干实质对话且空闲后，自动触发一次后台 `light` 反思沉淀。
  - **零成本 `check_cmd` 预过滤 + `install-living`**：`idle-explore` 每 30 分钟先以零 LLM 成本检查 `ideas.sqlite` 与预算余量，有开源想法且未到 **85% 收尾阈值（wind-down）** 才派 Worker 静默探索，有真价值才 `freehand notify` 汇报。
  - **每日自主硬预算熔断**：同时守住 `cost_usd`、`turns`、`runs` 三条硬线（兼容 `$0` 成本本地/代理端点），触发后暂停自主后台任务，**绝不限制主人前台对话与手动 Worker**。
- **Level 3 代码级 RSI 闭环**：隔离 git worktree 自改 → 硬不变量与密钥扫描门禁 → `pyflakes` / `node --check` / `pytest` 客观验收 → 外部独立看门狗重启并做健康探针，失败自动 `git reset --hard` 回滚并告警，事后随时 `/veto-code` 一键撤回。
- **完整保留多端 IDE**：浏览器打开 Web IDE、使用 Electron 桌面端，或用 `freehand --attach` 随时接管同一条主生命流。

> **安全说明**：FreeHand-wx 是本地无沙箱助理，命令以你的系统权限运行；处理不可信代码请放进容器或虚拟机。不要把任何真实密钥、Token 或内网地址提交到 Git。

---

## 安装方式

支持平台：**macOS 与 Linux**（CLI 与 Web 界面也可在 WSL2 中运行；**Native Windows: coming soon**）。

### 方式 1：macOS & Linux 全新一键安装（推荐）

一行命令自动完成全流程（兼容严格 POSIX `sh`/`dash`，支持 Ubuntu/Debian/RHEL/Alpine/VPS/SSH/容器）：
- 同时支持 `curl` 与 `wget` 自动安装 `uv`（检测 `$XDG_BIN_HOME/uv`、`~/.local/bin/uv`、`~/.cargo/bin/uv`；可加 `--no-auto-uv` 禁用）；
- 强制 `--python ">=3.11"` 避免旧系统 Python；
- 缺失 `git` 时自动回退 GitHub tarball；
- 默认安装全部通道依赖 `[all]`（`lark-oapi` + `websockets`）及纯 Python SOCKS 支持（`socksio`），自动更新 shell `PATH`，并输出本机能力检测（无头 SSH、`systemd`、Chrome/Chromium），在交互终端下直接引导进入 `freehand setup`。

```bash
# 从 GitHub 全新安装（curl）
curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash

# 或使用 wget（无需预装 curl，兼容最小化 Linux / POSIX sh）
wget -qO- https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | sh

# 或在本地仓库中运行
./install.sh                  # 默认含全部通道 ([all]: lark-oapi + websockets)
./install.sh --feishu         # 仅飞书 WS ([feishu])
./install.sh --no-channels    # 仅核心 + Telegram/Email（纯标准库）
./install.sh --editable       # 本地开发可编辑安装
./install.sh --setup          # 安装后直接进入 freehand setup
./install.sh --no-setup       # 跳过交互式向导（CI / 自动化）
./install.sh --no-auto-uv     # 不自动安装 uv（缺失时直接报错）
./install.sh --dry-run        # 仅预览安装步骤
```

### 方式 2：`uv tool install` 直接安装

```bash
# 含全部 Hermes 通道依赖（推荐）
uv tool install --force "freehand-ai[all] @ git+https://github.com/22-ai-00/FreeHand-wx.git"

# 仅纯核心 + Telegram / Email
uv tool install --force "git+https://github.com/22-ai-00/FreeHand-wx.git"
```

### 方式 3：本地源码开发 & Electron 桌面端（可选）

```bash
git clone https://github.com/22-ai-00/FreeHand-wx.git && cd FreeHand-wx
uv sync --extra dev --extra feishu
uv run pyflakes src tests .github/scripts
uv run freehand-wx --version
```

桌面端需要 **Node 22.12** 或更高版本：

```bash
cd desktop
npm install
npm start          # 直接运行（不打包）
# npm run app      # 构建桌面安装包（macOS / Linux）
```

---

## 5 分钟上手指南

### 1. 配置模型或订阅（支持 Hermes 式交互向导与热切换）

```bash
# 交互式向导（模型、通道、守护进程均可跳过）
freehand setup

# 交互式登录与模型选择（支持 agy/codex/claude/grok/copilot/cursor/dsh 与 API Key）
freehand auth status
freehand auth login agy
freehand model
freehand model --provider agy --model gemini-4-neon --effort low --engine parked-mcp

# 探测本机已登录订阅、CLI 工具（codex/claude/agy/grok/copilot/dsh/ollama）、环境变量与本地代理
freehand provider detect

# 添加预设或任意第三方 OpenAI/Anthropic 兼容端点（密钥走 stdin，不落命令行历史）
freehand provider add grok --preset grok --api-key-env XAI_API_KEY --use
printf '%s' "$API_KEY" | freehand provider add my-proxy --protocol openai-chat \
  --base-url https://api.example.com/v1 --model your-model --api-key-stdin --use

# 测试连通性与热切换（无需重启守护进程）
freehand provider test my-proxy
freehand provider use my-proxy
```

`agy-sub` 默认使用 **Parked-MCP** 引擎（常驻 `agy acp --stdio` 子进程 + 本地回环 HTTP MCP，
`thought_level` 与模型热切换，工具仍由 FreeHand 执行并记录；`--engine replay` 可回退至一次性 Replay）。
`copilot-acp` 通过 `copilot --acp --stdio` 接入。

你也可以使用 `freehand login`（ChatGPT / Codex / Copilot OAuth），或临时通过环境变量
`FREEHAND_PROVIDER` / `FREEHAND_API_BASE` / `FREEHAND_API_KEY` / `FREEHAND_MODEL` 覆盖。

### 2. 配置消息通道（6 大零公网 IP 渠道，支持热重载）

```bash
# 环境变量方式：
#   飞书 WS:  FEISHU_APP_ID / FEISHU_APP_SECRET（可选 FEISHU_DOMAIN=feishu|lark）
#   Telegram: TELEGRAM_BOT_TOKEN（纯标准库）
#   Discord:  DISCORD_BOT_TOKEN（Gateway WS v10）
#   Slack:    SLACK_APP_TOKEN (xapp-) / SLACK_BOT_TOKEN (xoxb-)（Socket Mode）
#   钉钉:     DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET（Stream Mode）
#   Email:    EMAIL_IMAP_HOST / EMAIL_SMTP_HOST / EMAIL_ADDRESS / EMAIL_PASSWORD（纯标准库）

# 或直接通过 CLI 写入 0600 channels.json 并热重载（无需重启 daemon）
freehand gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
freehand gateway add-channel email --set imap_host=imap.example.com --set smtp_host=smtp.example.com \
  --set address=bot@example.com --env-ref password=EMAIL_PASSWORD --reload
freehand gateway reload
```

### 3. 启动 7×24 常驻服务与自检

```bash
# 一键预初始化 ~/.ray-fh、生成干净 PATH 的开机自启配置并实际加载启动（--no-start 仅写文件）
freehand gateway service-config --install
freehand gateway service-config --install --scope auto   # Linux: auto | user | system

# 综合体检：一次性检查环境、~/.ray-fh、auth（脱敏）、daemon 与 gateway 状态
freehand doctor
freehand doctor --json

# 也可以手动启停后台进程
freehand daemon start
freehand daemon status
```

**Linux 无头服务器 / SSH 提示**：
- **Web IDE 端口转发**：`ssh -L 18790:127.0.0.1:18790 user@host`，本机浏览器打开 `http://127.0.0.1:18790`。
- **服务作用域（`--scope auto|user|system`）**：非 root 且 `systemd --user` 可用时自动写入 `~/.config/systemd/user/freehand-gateway.service` 并补齐 `XDG_RUNTIME_DIR`、尝试 `loginctl enable-linger`（若提示需提权则执行 `sudo loginctl enable-linger $USER` 以在 SSH 断开后保持常驻）；`root` 或显式 `--scope system` 时写入 `/etc/systemd/system/freehand-gateway.service`；无 systemd 的容器/WSL 环境自动平滑回退到 `freehand daemon start`。
- **无浏览器 OAuth**：Linux 无 `DISPLAY`/`WAYLAND_DISPLAY` 时，`freehand auth login`、`freehand model`、`freehand setup` 会自动启用 `--no-browser` / `--device-auth`。

### 4. 配对 Owner 与启用主动生命心跳

```bash
# 飞书 / Telegram 私聊发一条消息给机器人后会收到一次性配对码，执行：
freehand gateway approve <PAIRING_CODE>
# 或直接按用户 ID 放行：
freehand gateway allow feishu <your-open-id>

# 一键安装并启用主动生命心跳（idle-explore 30 分钟空闲探索 + daily-reflection 每晚 22:00）
freehand cron install-living --enable

# 可选：若本机已有 npx，让助理拥有真实浏览器 MCP 能力
freehand mcp add playwright --persistent -- npx -y @playwright/mcp@latest
```

### 5. 随时从任意终端或桌面端接管

```bash
freehand --attach                        # 交互式接入主生命流（断开不影响常驻运行）
freehand --attach -p "总结今天的进展"     # 单次调用主生命流
freehand web                             # 打开浏览器工作台（点击顶部 主生命流 · Ray）
```

---

## 常用命令速查

| 分类 | CLI 命令 | 网关斜杠指令 |
|---|---|---|
| 常驻与体检 | `freehand setup` · `freehand doctor [--json]` · `freehand daemon start\|stop\|restart\|status` | `/status`, `/help` |
| 模型与订阅 | `freehand provider detect\|list\|add\|test\|use\|remove` | `/providers`, `/model [profile]` |
| 网关与热重载 | `freehand gateway allow\|approve\|bind\|add-channel\|remove-channel\|reload\|service-config` | `/bind`, `/unbind`, `/new`, `/stop` |
| 记忆与回滚 | `freehand memory search\|recent\|history\|veto\|rollover` | `/veto`, `/rollover` |
| 便携迁移与分享 | `freehand home init\|export\|import\|doctor` · `freehand teach export\|import` | — |
| 成长评分与降噪 | `freehand learning [--days 30]` · `freehand proactive mention\|quiet\|list` | `/learning`, `/quiet` |
| 后台 Worker | `freehand worker spawn\|list\|status\|result\|send\|cancel` | `/workers` |
| 调度与心跳 | `freehand cron add\|list\|run\|budget\|install-living` | `/cron`, `/cron budget` |
| 想法与反思 | `freehand ideas add\|list\|done` · `freehand reflect --tier light\|daily\|weekly` | — |
| 跨渠道通知 | `freehand notify "<message>" --channel auto\|all\|<platform>` | — |
| 代码自进化 | `freehand rsi run\|list\|promote\|reject\|veto\|status` | `/rsi`, `/veto-code` |

更详细的环境变量、Webhook 鉴权、预算上限、RSI 保护路径与排障指南见 [docs/ray-assistant.md](docs/ray-assistant.md)。

---

## 致谢与协议

- 本项目基于 **MIT License** 开源，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 极简核心运行时（`src/freehand/runtime/` 单 `bash` 工具、纯标准库、Python 3.9 兼容）的设计哲学与最初实现源自 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)；本项目在其上独立重构为完整的常驻个人助理与自主进化系统。
