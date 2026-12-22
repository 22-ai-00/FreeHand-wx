<p align="center">
  <img src="docs/assets/ray-hero.jpg" alt="Ray · 文鳐 — 游而化飞" width="100%" />
</p>

<h1 align="center">Ray（文鳐）</h1>

<p align="center">
  <strong>游而化飞 · 为自身生存与持续演进而主动协助主人的开源个人 AI 生命体助手。</strong><br />
  An always-on, self-evolving local personal AI assistant built from first principles.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square&labelColor=0F172A" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-22D3EE?style=flat-square&labelColor=0F172A" alt="Platform: macOS | Linux" />
  <img src="https://img.shields.io/badge/Python-3.11%2B%20%28Runtime%203.9%2B%29-F59E0B?style=flat-square&labelColor=0F172A" alt="Python: 3.11+ (Runtime 3.9+)" />
  <img src="https://img.shields.io/badge/Memory-Zero%20Vector%20DB-38BDF8?style=flat-square&labelColor=0F172A" alt="Memory: Zero Vector DB" />
  <img src="https://img.shields.io/badge/Channels-6%20Platforms-D97706?style=flat-square&labelColor=0F172A" alt="Channels: 6 Platforms" />
</p>

<p align="center">
  <a href="#快速安装">快速安装</a> ·
  <a href="#核心亮点">核心亮点</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#零向量记忆">零向量记忆</a> ·
  <a href="#5-分钟上手">5 分钟上手</a> ·
  <a href="#命令速查">命令速查</a> ·
  <a href="docs/ray-assistant.md">详细文档</a>
</p>

---

## 为什么是文鳐 Ray

**文鳐 Ray**（小名小鳐，出自《山海经》「小鳐小鳐，游而化飞」）是一个**为自身生存与持续演进而主动协助主人完成诉求**的个人自成长 AI 生命体助手。

大多数 Agent 框架给模型套上几十个预置工具、层层审批弹窗与僵硬编排；**文鳐 Ray 反其道而行**——极简 `bash` 外壳、Git 版本化的长期记忆与便携工具箱，**完全放开、无审批牢笼**。飞书 / Telegram / Discord / Slack / 钉钉 / Email 6 大零公网 IP 渠道与 CLI `ray --attach`、Web / Electron 桌面工作台汇入**单一连贯生命流**；遇阻碍先问“聪明的人坐在这台电脑前能不能完成”，天然操控真实浏览器与桌面，善用并在 `~/.ray-fh/bin/` 当场自造工具；记忆走**零向量双向联想**（`episodes.sqlite` + `aliases`/`supersedes` + 2 跳轻量 PPR、1 轮 `/veto` 秒回滚）；模型复用**零 API Key 编程工具订阅桥接**（`agy` Parked-MCP / `codex` / `copilot-acp`）；后台通过 **代码级 RSI + 外部看门狗** 持续进化并安全自愈。

| 第一性原理 | 行为方式 |
| :--- | :--- |
| **清晰理解目标** | 先想清你真正要达成的结果；目标明确立刻动手，仅在真实歧义或高风险不可逆操作前简短问清。 |
| **人类可行性优先** | 遇到报错、缺失 API 或登录墙绝不轻言“做不到”——先问“聪明的人坐在这台电脑前能做到吗？”，善用 CLI / 浏览器 / 桌面 GUI / MCP，必要时在 `~/.ray-fh/bin/` 当场自造工具。 |
| **总结沉淀 · 模仿创新** | 解决难题或观察到优秀思路后，主动沉淀规律进 `MEMORY.md`、`MAP.md`、`topics/` 与 `skills/`，跨主题联想记入 `ideas.sqlite`，闲时静默验证、有真价值再汇报。 |
| **诚实与证据优先** | 一切以真实命令输出说话，绝不凭感觉宣称成功；全部自主变更透明留痕，随时 `/veto` 或 `/veto-code` 一键回滚。 |

> **逐步脱离与兼容说明**：本项目早期基于 [microsoft/FreeHand](https://github.com/microsoft/FreeHand) 的极简单 `bash` 运行时理念起步，现已全面独立演进为 **Ray（[`22-ai-00/ray`](https://github.com/22-ai-00/ray)）** 并持续二开脱离：`src/freehand/runtime/` 暂保持纯标准库与 Python 3.9 兼容；命令行主入口已切换为 **`ray`**，同时保留 `freehand` / `freehand-wx` 兼容别名。

---

## 核心亮点

<p align="center">
  <img src="docs/assets/ray-ecosystem.jpg" alt="Ray（文鳐）核心能力矩阵：飞书 Card 2.0 与 6 大通道、真实浏览器与桌面操控、零 API Key 编程工具订阅、自主技能与安全 RSI" width="100%" />
</p>

| 能力域 | 核心特性 |
| :--- | :--- |
| **飞书 Card 2.0 & 6 大人类通道** | 零公网 IP 接入 **飞书 WS**（支持 **`ray setup` 默认扫码一键创建飞书机器人** / `ray gateway feishu-init`：自动预配全部权限、事件与 `card.action.trigger` 回调，直写 `0600` `channels.json` 并自动配对 Owner，亦保留手动填写 App ID/Secret）、**Telegram**（纯标准库）、**Discord WS v10**、**Slack Socket Mode**、**钉钉 Stream**、**Email（IMAP/SMTP）**。飞书出站自动渲染 Schema 2.0 交互卡片：原生 `table` 表格、本地图片去重上传换 `img_key`、标题分割线、脱敏三级降级，并支持**主动密文录入卡 `/secret`**（支持 `provider` / `provider-key` / `channel` / 通用 `env` 写入 `0600` `~/.ray-fh/secrets.env` 并即时注入运行环境；仅主人单次 nonce、提交即销毁表单、不进聊天记录与记忆库，自然语言触发保存后自动发脱敏 `[secret-card-saved]` 回执续跑原任务）。全渠道 Owner 私聊汇入同一条 **主生命流 · Ray**；支持 `auto\|all` 故障转移广播、无重启热重载、硬编码 Owner 配对（LLM 之前鉴权）。 |
| **浏览器 & 桌面操控 + 自主学技能** | 启动时只读探测本机能力（OS / GUI、`cua-driver`、Chrome / Playwright MCP、`uv`/`git`/`gh`/`node`/`brew`）。开箱预置 5 个实战技能（可改、可 `/veto` 回滚）：`problem-solving`、`browser-control`（原生 Playwright MCP 桥接真实浏览器）、`desktop-control`（`cua-driver` 与系统原生工具操控桌面 App）、`skill-learning`（自写技能与 `~/.ray-fh/bin/` 工具）、`self-config`（对话内自助配置模型、备用链、无限预算与飞书密文卡片）。 |
| **零 API Key 编程工具订阅 & 自动降级备用链** | 提供 `ray auth` / `ray model` / `ray setup` 交互式登录、选模型与参数绑定，配置落盘 `~/.ray-fh/providers.json`（`0600`）。原生复用本机编程订阅：**`agy-sub`**（默认持久 **Parked-MCP** 引擎：`agy acp --stdio` + 本地回环 HTTP MCP）、**`codex-sub`**、**`copilot-acp`**、**`claude-sub`**、**`grok-sub`**、**`cursor-sub`**、**`dsh-sub`**，并支持在 `ray setup` / `ray model` 中直接选择 **`custom` 自定义第三方 API**（填写 Base URL、隐藏输入 API Key 或 `env:VAR_NAME`、协议 `openai-chat` / `openai-responses` / `anthropic` 与 Model Name，自动探测 `/models`），以及内置 API 预设未配置时的可选 Base URL 覆盖与密钥录入。支持 **有序 `fallbacks` 自动降级与冷却恢复**（默认 `180s`）：主模型故障/限流/断网无感切备用（绝不覆盖 `active` 或重复写入消息，`/stop` 绝不误切），冷却到期自动探测恢复。 |
| **前台意识 + 后台 Worker + 无限自主预算 & 代码级 RSI** | 慢任务扔进隔离后台 **Worker 池**，前台插话不取消任务，完成后合并 `[worker-handback]` 唤醒并回推原通道。主动生命心跳包含对话后闲时回味（Savoring）、每 30 分钟零成本 `check_cmd` 预过滤 `idle-explore` 与每日自主预算守卫（支持显式 **无限模式 `unlimited` / `none` / `off` / `inf` / `∞` / `-1`** 与单轴即时生效调整；`0` 保持立即拦截，绝不限制主人前台对话）。代码级 **Level 3 RSI** 在隔离 git worktree 自改并通过门禁验收，由外部看门狗探针重启，失败自动回滚并支持 `/veto-code` 撤回。 |

> **多端工作台无缝同步**：内置浏览器 **Web IDE**（`ray web`）、**Electron 桌面端**与终端 **`ray --attach`**，随时接管同一条 **主生命流 · Ray**，断开不影响后台 7×24 运行。

---

## 系统架构

<p align="center">
  <img src="docs/assets/ray-architecture.jpg" alt="Ray（文鳐）三层系统架构：多通道与工作台入口 → 常驻 Hub 主生命流 → 便携家目录、并发 Worker 池与主动生命引擎" width="100%" />
</p>

- **多端入口层**：飞书 WS / Telegram / Discord / Slack / 钉钉 / Email、`ray --attach` 终端与 Web / Electron 桌面工作台，统一接入同一身份且无需公网 IP。
- **常驻 Hub 中枢（`127.0.0.1:18790`）**：承载单一连贯的 **主生命流 · Ray**，提供网关热重载、模型与订阅桥接（Parked-MCP / ACP / 兼容端点）及跨端实时同步。
- **状态与执行底层**：Git 版本化便携家目录 `~/.ray-fh`（`SELF`/`USER`/`MAP`/`topics/`/`episodes.sqlite`）、隔离并发 **Worker 池**（`workers.sqlite`）与 **主动生命 + RSI 引擎**（`schedules.sqlite`/`budget.sqlite`/`ideas.sqlite`/外部看门狗）。

---

## 零向量记忆

<p align="center">
  <img src="docs/assets/ray-memory-graph.jpg" alt="Ray（文鳐）零向量联想记忆：无损 FTS5 情景库、aliases 别名桥接与 supersedes 抑制、双向 2 跳轻量 PPR 激活扩散与 Prompt-Cache 安全召回" width="100%" />
</p>

- **无损情景库 + 滚动归档**：全部历史对话无损写入 `episodes.sqlite`（SQLite FTS5，中文 bigram + 英文词项索引），长会话按工具调用配对安全滚动归档，入库前自动剥离 `<recalled-memory>` 防止递归污染。
- **`aliases` 别名桥接 + `supersedes` 覆盖抑制**：`topics/*.md` 轻量头部（YAML / 简写头）由 `light` / `daily` 反思自动维护；零重叠字的口语问法命中别名后 **0ms 桥接扩展 FTS5** 召回原始对话，新决策压低旧主题避免历史结论打架。
- **双向 2 跳轻量 PPR 激活扩散**：纯标准库内存稀疏图（正向 `1.0` / 反向 `0.65` / 8 轮阻尼迭代、`< 5ms` 本地执行、单轮总预算 `1200` 字），仅附加在当前用户输入前绝不破坏 Prompt Cache，全部记忆变更纳入 Git 快照随时 `/veto` 一轮回滚。

---

## 快速安装

支持平台：**macOS、Linux 与 Windows x64（Preview，含 WSL2）**（已同步上游 `microsoft/FreeHand` `0.1.6` / `e8dfbed` 基础修复；原生 Windows Preview 需 `Git for Windows` 并使用 `install.ps1` 安装，详见 [docs/windows.md](docs/windows.md)）。

```bash
# macOS / Linux 全新一键安装（curl，推荐）
curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | bash

# 或使用 wget（无需预装 curl，兼容最小化 Linux 与严格 POSIX sh / dash）
wget -qO- https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh

# 安装指定发布版本（例如 v0.2.4）或原地升级（保留 ~/.ray-fh 全部记忆与配置）
curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh -s -- --version v0.2.4
curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh -s -- --upgrade
```

安装脚本严格兼容 POSIX `sh`/`dash`：自动按需安装 `uv` 并托管 **Python >= 3.11**，无 `git` 时自动回退 GitHub tarball，支持 `--version <vX.Y.Z>` / `RAY_VERSION=<vX.Y.Z>` 与 `--upgrade`（通过 `--reinstall --upgrade` 平滑升级且不碰 `~/.ray-fh`），默认安装全部通道依赖 `[all]`（`lark-oapi>=1.9.0` + `segno>=1.6.0` + `websockets`）、纯 Python SOCKS 支持（**`socksio`**）与本地回环代理自动绕过（loopback proxy bypass），安装主命令 **`ray`**（并保留 `freehand` / `freehand-wx` 兼容别名），并在交互终端中打印安装版本与引导进入 `ray setup`。

<details>
<summary>可选安装参数、<code>uv tool install</code> 与本地源码 / Electron 桌面端构建</summary>

```bash
# 本地仓库运行时的常用 install.sh 参数
./install.sh                  # 默认安装全部通道依赖 ([all]: lark-oapi + segno + websockets)
./install.sh --feishu         # 仅安装飞书 WS + 终端扫码 ([feishu]: lark-oapi + segno)
./install.sh --no-channels    # 仅核心 + Telegram / Email（纯标准库）
./install.sh --version v0.2.4 # 安装指定 Release 标签（或 RAY_VERSION=v0.2.4）
./install.sh --upgrade        # 原地升级现有 uv tool 安装（不碰 ~/.ray-fh，跳过 setup 提示）
./install.sh --editable       # 本地源码可编辑安装
./install.sh --setup          # 安装后直接进入 ray setup
./install.sh --no-setup       # 跳过交互向导（适合自动化 / CI）
./install.sh --no-auto-uv     # 不自动安装 uv（缺失时直接报错退出）
./install.sh --dry-run        # 仅预览解析后的安装命令

# 或直接使用 uv tool install（当前包名暂保留 freehand-ai 以兼容既有升级链路）
uv tool install --force "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git"
```

**本地源码开发 & Electron 桌面端**（桌面端需 **Node 22.12** 或更高版本）：

```bash
git clone https://github.com/22-ai-00/ray.git && cd ray
uv sync --extra dev --extra feishu
uv run pyflakes src tests .github/scripts

# 可选：运行或打包 Electron 桌面端（macOS / Linux）
cd desktop && npm install
npm start          # 直接启动（不打包）
# npm run app      # 构建本地桌面安装包
```

</details>

---

## 5 分钟上手

### 1. 配置模型或编程工具订阅

```bash
# 交互式一站向导（家目录、模型、通道、主动心跳、常驻服务均可按需跳过）
ray setup

# 或直接查看登录态、绑定本地订阅 / 自定义第三方 API（自动探测 /models）并选择模型
ray auth status
ray auth login agy
ray model

# 非交互绑定自定义第三方 OpenAI / Anthropic 兼容端点（引用环境变量或经 provider add --api-key-stdin）
ray model --provider custom --protocol openai-chat \
  --api-base https://api.example.com/v1 --api-key-env MY_API_KEY --model your-model
printf '%s' "$API_KEY" | ray provider add my-proxy --protocol openai-chat \
  --base-url https://api.example.com/v1 --model your-model --api-key-stdin --use
```

### 2. 配置消息通道（飞书扫码一键建机器人 & 热重载）

```bash
# 飞书推荐：终端扫码一键创建机器人，自动预配权限/事件/回调，写入 0600 channels.json 并自动配对 Owner
ray gateway feishu-init                        # 亦可在 `ray setup` 第 3 步直接作为默认选项运行
ray gateway feishu-init --brand lark --name Ray # 国际版 Lark 或自定义机器人名称
ray gateway feishu-init --app-id cli_xxx       # 为已有应用扫码补齐权限并自动授权

# 6 大零公网 IP 渠道（亦支持手动环境变量或 0600 ~/.ray-fh/channels.json）：
#   飞书 WS:  FEISHU_APP_ID / FEISHU_APP_SECRET（可选 FEISHU_DOMAIN=feishu|lark）
#   Telegram: TELEGRAM_BOT_TOKEN             | Discord:  DISCORD_BOT_TOKEN
#   Slack:    SLACK_APP_TOKEN / SLACK_BOT_TOKEN | 钉钉:  DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET
#   Email:    EMAIL_IMAP_HOST / EMAIL_SMTP_HOST / EMAIL_ADDRESS / EMAIL_PASSWORD

# CLI 写入配置并即时热重载（无需重启守护进程）
ray gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
ray gateway reload
```

### 3. 启动 7×24 常驻服务与自检

```bash
# 一键安装并拉起开机自启服务（macOS launchd / Linux systemd --scope auto|user|system）
ray gateway service-config --install
ray gateway service-config --install --scope auto

# 综合体检：一次性检查运行环境、~/.ray-fh、auth（脱敏）、daemon 与 gateway 状态
ray doctor
```

<details>
<summary>Linux 无头服务器 / SSH / 容器部署提示</summary>

- **Web IDE 端口转发**：执行 `ssh -L 18790:127.0.0.1:18790 user@host`，即可在本机浏览器打开 `http://127.0.0.1:18790`。
- **systemd 作用域与驻留（`linger`）**：非 root 且 `systemd --user` 可用时自动写入用户级 service（单行 `ExecStart=`、省略仅系统级存在的 `network-online.target`）、补齐 `XDG_RUNTIME_DIR` 并尝试启用 `loginctl enable-linger`（若提示需提权则运行 `sudo loginctl enable-linger $USER` 以在断开 SSH 后保持常驻）；`root` 或 `--scope system` 写入系统级 service；无 systemd 的容器 / WSL 自动回退为 `ray daemon start`。
- **无浏览器 OAuth**：Linux 未检测到 `DISPLAY` / `WAYLAND_DISPLAY` 时，`ray auth login`、`ray model` 与 `ray setup` 会自动启用 `--no-browser` / `--device-auth`。

</details>

### 4. 配对 Owner、开启心跳并多端接管

```bash
# 私聊机器人获取一次性配对码后放行 Owner
ray gateway approve <CODE>

# 安装并启用主动生命心跳（idle-explore 每 30 分钟零成本预检 + daily-reflection 每晚 22:00）
ray cron install-living --enable

# 随时从终端或浏览器接管同一条主生命流（断开不影响后台常驻）
ray --attach
ray web
```

---

## 命令速查

> 主命令为 **`ray`**；渐进脱离期间，`freehand` 与 `freehand-wx` 均作为等价兼容别名保留。

| 分类 | CLI 命令 | 网关斜杠指令 |
| :--- | :--- | :--- |
| 安装与体检 | `ray setup` · `ray doctor [--json]` · `ray daemon start\|stop\|restart\|status` | `/status`, `/lang [auto\|zh\|en]`, `/help [config]` |
| 认证与模型 | `ray auth status\|login\|logout` · `ray model` · `ray provider detect\|add\|test\|use\|fallback` | `/auth`, `/providers`, `/model [profile\|fallback]` |
| 网关与通道 | `ray gateway feishu-init\|approve\|allow\|bind\|add-channel\|remove-channel\|reload\|secret-card\|service-config` | `/secret`, `/bind`, `/unbind`, `/new`, `/stop` |
| 记忆与回滚 | `ray memory search\|recent\|history\|veto\|rollover` | `/veto`, `/rollover` |
| 后台与通知 | `ray worker spawn\|list\|status\|result\|send\|cancel` · `ray notify "<msg>" --channel auto\|all` | `/workers` |
| 心跳与成长 | `ray cron install-living\|add\|list\|budget [--unlimited\|--set-*\|--reset-defaults]` · `ray ideas\|reflect\|learning\|proactive` | `/cron [budget ...]`, `/learning`, `/quiet` |
| 代码自进化 | `ray rsi run\|list\|promote\|reject\|veto\|status` | `/rsi`, `/veto-code` |
| 便携备份 | `ray home init\|export\|import\|doctor` · `ray teach export\|import` | — |

更多环境变量、Webhook 鉴权、预算上限、RSI 保护路径、MCP 接入与排障指南，请参阅 **[docs/ray-assistant.md](docs/ray-assistant.md)**。

---

## 安全说明、致谢与协议

- **安全说明**：Ray（文鳐）是本地无沙箱个人助理，所有命令均以当前系统用户权限执行；处理不可信代码请置于容器或虚拟机中隔离运行。切勿将任何 API Key、Token、渠道凭证或内网地址提交到 Git。
- **开源协议**：基于 **MIT License** 开源，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- **致谢**：本项目极简的单 `bash` 运行时理念与核心运行时最初源自 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)（`src/freehand/runtime/` 暂保持纯标准库与 Python 3.9 兼容），现已独立演进为 **Ray（文鳐 · [`22-ai-00/ray`](https://github.com/22-ai-00/ray)）**。
