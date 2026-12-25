<p align="center">
  <img src="docs/assets/ray-hero.jpg" alt="Ray · 文鳐 — 游而化飞" width="100%" />
</p>

<h1 align="center">Ray（文鳐）</h1>

<p align="center">
  <strong>游而化飞 · 为自身生存与持续演进而主动协助主人的开源个人 AI 生命体助手（v0.2.6）。</strong><br />
  An always-on, self-evolving local personal AI assistant built from first principles.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-0EA5E9?style=flat-square&labelColor=0F172A" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Version-v0.2.6-10B981?style=flat-square&labelColor=0F172A" alt="Version: v0.2.6" />
  <img src="https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-22D3EE?style=flat-square&labelColor=0F172A" alt="Platform: macOS | Linux | Windows" />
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

大多数 Agent 框架给模型套上几十个预置工具、层层审批弹窗与僵硬编排；**文鳐 Ray 反其道而行**——极简 `bash` 外壳、Git 版本化的长期记忆与便携工具箱，**完全放开、无审批牢笼**。飞书 / Telegram / Discord / Slack / 钉钉 / Email 6 大零公网 IP 渠道与 CLI `ray --attach`、Web / Electron 桌面工作台汇入**单一连贯生命流**；遇阻碍先问“聪明的人坐在这台电脑前能不能完成”，天然操控真实浏览器与桌面，善用并在 `~/.ray-fh/bin/` 当场自造工具；记忆走**零向量双向联想**（`episodes.sqlite` + `aliases`/`supersedes` + 2 跳轻量 PPR、1 轮 `/veto` 秒回滚）；模型复用**零 API Key 编程工具订阅桥接**（`agy` Parked-MCP / `codex` / `claude` / `copilot-acp` / `dsh`）与自定义第三方 API；后台通过 **代码级 RSI + 外部看门狗** 持续进化并安全自愈。

| 第一性原理 | 行为方式 |
| :--- | :--- |
| **清晰理解目标** | 先想清你真正要达成的结果；目标明确立刻动手，仅在真实歧义或高风险不可逆操作前简短问清。 |
| **人类可行性优先** | 遇到报错、缺失 API 或登录墙绝不轻言“做不到”——先问“聪明的人坐在这台电脑前能做到吗？”，善用 CLI / 浏览器 / 桌面 GUI / MCP，必要时在 `~/.ray-fh/bin/` 当场自造工具。 |
| **总结沉淀 · 模仿创新** | 解决难题或观察到优秀思路后，主动沉淀规律进 `MEMORY.md`、`MAP.md`、`topics/` 与 `skills/`，跨主题联想记入 `ideas.sqlite`，闲时静默验证、有真价值再汇报。 |
| **诚实与证据优先** | 一切以真实命令输出说话，绝不凭感觉宣称成功；全部自主变更透明留痕，随时 `/veto` 或 `/veto-code` 一键回滚。 |

> **上游同步与兼容说明**：本项目早期基于 [microsoft/FreeHand](https://github.com/microsoft/FreeHand) 的极简单 `bash` 运行时理念起步，现已独立演进为 **Ray（[`22-ai-00/ray`](https://github.com/22-ai-00/ray)）**，并同步合并上游 **`0.1.6`（`e8dfbed`）** 基础修复（原生 Windows Preview 运行时、侧栏搜索、安全与稳定性加固）。`src/freehand/runtime/` 与 `src/freehand/prompt.md` 保持 100% 与上游一致（纯标准库且兼容 Python 3.9）；命令行主入口为 **`ray`**，并保留 `freehand` / `freehand-wx` 兼容别名。

---

## 快速安装

原生支持 **macOS、Linux 与 Windows x64（含 WSL2）**；Windows 原生环境运行代理命令需预装 **[Git for Windows](https://git-scm.com/download/win)**（提供 Git Bash，详见 [docs/windows.md](docs/windows.md)）。安装脚本均自动按需安装 `uv`、托管 **Python >= 3.11**、默认安装全部消息通道依赖 `[all]`（`lark-channel-sdk>=1.4.0` + `lark-oapi>=1.10.0` + `segno>=1.6.0` + `websockets` + `socksio`），升级时**完整保留 `~/.ray-fh` 记忆与配置**。飞书通道支持零撤回单卡流式演进与可折叠思考/工具执行面板（新机器人扫码自动预配 CardKit 权限，已有应用可运行 `ray gateway feishu-init --upgrade-scopes` 增量授权）。

**macOS / Linux 一键安装（curl，推荐）**

```bash
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh
```

**macOS / Linux 一键安装（wget）**

```bash
wget -qO- https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh
```

**macOS / Linux 一键升级（保留 `~/.ray-fh`）**

```bash
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --upgrade
```

**Windows 一键安装（PowerShell）**

```powershell
irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1 | iex
```

**Windows 一键升级（PowerShell，保留 `~/.ray-fh`）**

```powershell
& ([scriptblock]::Create((irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Upgrade
```

<details>
<summary>指定版本安装、<code>raw.githubusercontent.com</code> 回退源、本地源码与 Electron 桌面端构建</summary>

**macOS / Linux 安装指定版本（v0.2.6）**

```bash
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --version v0.2.6
```

**macOS / Linux 回退源一键安装（`raw.githubusercontent.com`）**

```bash
curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | sh
```

**Windows 安装指定版本（PowerShell，v0.2.6）**

```powershell
& ([scriptblock]::Create((irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Version v0.2.6
```

**Windows 回退源一键安装（`raw.githubusercontent.com`）**

```powershell
irm https://raw.githubusercontent.com/22-ai-00/ray/main/install.ps1 | iex
```

**使用 `uv tool install` 直接安装**

```bash
uv tool install --force "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git"
```

**本地源码开发（macOS / Linux）**

```bash
./install.sh --editable
```

**本地源码仅安装飞书通道（macOS / Linux）**

```bash
./install.sh --feishu
```

**本地源码跳过可选通道依赖（macOS / Linux）**

```bash
./install.sh --no-channels
```

**本地源码开发（Windows PowerShell）**

```powershell
.\install.ps1 -Editable
```

**Electron 桌面端构建与启动**（需 **Node 22.12** 或更高版本，支持 macOS / Linux / Windows x64 本地运行）：

```bash
cd desktop && npm install && npm start
```

</details>

---

## 核心亮点

<p align="center">
  <img src="docs/assets/ray-ecosystem.jpg" alt="Ray（文鳐）核心能力矩阵：飞书 Card 2.0 与 6 大通道、原生 Windows 支持、真实浏览器与桌面操控、零 API Key 编程工具订阅、自主技能与安全 RSI" width="100%" />
</p>

| 能力域 | 核心特性 |
| :--- | :--- |
| **原生 Windows 支持（v0.2.6）** | 完整 `install.ps1`（纯 ASCII 无 BOM，兼容 PowerShell 5.1+ / 7+ 与 `irm | iex`，自动装 `uv`、双语界面、`-Version`/`-Upgrade`/`-DryRun`/`-NoSetup`）；**免管理员 7×24 自启服务**（Task Scheduler `ONLOGON` 无 `/RL HIGHEST`、失败自动回退 Startup 文件夹，静默 `wscript.exe` `.vbs` 启动器绝不闪黑框）；`GetUserDefaultUILanguage()` 系统语言识别；NTFS 权限 `ntfs_user_profile` 零误报体检；`probe_host_capabilities()` 检测 Windows GUI、Chrome/Edge/Brave、Git Bash / PowerShell 与任务计划；并修补 `install.sh` CJK 变量花括号在 `LANG=C.UTF-8` 下的兼容性。 |
| **飞书 Card 2.0 & 6 大人类通道** | 零公网 IP 接入 **飞书 WS**（支持 **`ray setup` 默认扫码一键创建飞书机器人** / `ray gateway feishu-init`：自动预配全部权限、事件与 `card.action.trigger` 回调，直写 `0600` `channels.json` 并自动配对 Owner，亦保留手动填写 App ID/Secret）、**Telegram**（纯标准库）、**Discord WS v10**、**Slack Socket Mode**、**钉钉 Stream**、**Email（IMAP/SMTP）**。飞书出站自动渲染 Schema 2.0 交互卡片：原生 `table` 表格、本地图片去重上传换 `img_key`、标题分割线、脱敏三级降级，并支持**主动密文录入卡 `/secret`**（支持 `provider` / `provider-key` / `channel` / 通用 `env` 写入 `0600` `~/.ray-fh/secrets.env` 并即时注入运行环境；仅主人单次 nonce、提交即销毁表单、不进聊天记录与记忆库，自然语言触发保存后自动发脱敏 `[secret-card-saved]` 回执续跑原任务）。 |
| **自定义 API、零 Key 订阅 & 自动降级备用链** | 提供 `ray auth` / `ray model` / `ray setup` 交互式登录、选模型与参数绑定，配置落盘 `~/.ray-fh/providers.json`（`0600`）。原生复用本机编程订阅：**`agy-sub`**（默认持久 **Parked-MCP** 引擎：`agy acp --stdio` + 本地回环 HTTP MCP）、**`codex-sub`**、**`copilot-acp`**、**`claude-sub`**、**`grok-sub`**、**`cursor-sub`**、**`dsh-sub`**。支持 **v0.2.4+ `custom` 自定义第三方 API**（填写 Base URL、隐藏输入 API Key 或 `env:VAR_NAME`、协议 `openai-chat` / `openai-responses` / `anthropic` 与 Model Name，自动探测 `/models`）。支持 **有序 `fallbacks` 自动降级与冷却恢复**（默认 `180s`）：主模型故障/限流/断网无感切备用，冷却到期自动探测恢复。 |
| **中文默认 & 中英双语可切换（`/lang`）** | 默认中文提示词、反思模板与 5 个初始技能（`SELF`/`USER`/`MAP`/`MEMORY`/`AUTOBIOGRAPHY` + 5 份 `SKILL.md`），遵循 `RAY_LANG`/`FREEHAND_LANG` > `assistant.json["language"]` > OS 语言（macOS `AppleLanguages`、Windows `GetUserDefaultUILanguage()`、Linux `/etc/locale.conf`）> 默认 `zh`。网关聊天实时输入 **`/lang auto\|zh\|en`** 无重启热切换。 |
| **浏览器 & 桌面操控 + 自主学技能** | 启动时只读探测本机能力（OS / GUI、`cua-driver`、Chrome/Edge/Chromium / Playwright MCP、Shell、`uv`/`git`/`gh`/`node`/`brew`/`winget`）。开箱预置 5 个实战技能（可改、可 `/veto` 回滚）：`problem-solving`、`browser-control`、`desktop-control`、`skill-learning`、`self-config`。 |
| **前台意识 + 后台 Worker + 无限预算 & RSI** | 慢任务扔进隔离后台 **Worker 池**，前台插话不取消任务，完成后合并 `[worker-handback]` 唤醒并回推原通道。每日自主预算守卫支持显式 **无限模式（`/cron budget unlimited`）**，支持 `unlimited` / `none` / `off` / `inf` / `∞` / `-1` 即时生效，`0` 保持立即拦截，绝不限制主人前台对话。代码级 **Level 3 RSI** 在隔离 git worktree 自改并通过门禁验收，由外部看门狗探针重启，失败自动回滚并支持 `/veto-code` 撤回。 |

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

## 5 分钟上手

### 1. 配置模型、自定义第三方 API 或编程工具订阅

```bash
# 交互式一站向导（家目录、模型、通道、主动心跳、常驻服务均可按需跳过）
ray setup

# 查看登录态、绑定本地订阅 / custom 自定义第三方 API（自动探测 /models）并选择模型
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
ray gateway feishu-init
ray gateway feishu-init --brand lark --name Ray
ray gateway feishu-init --app-id cli_xxx

# 其他零公网 IP 渠道支持 CLI 写入并免重启热重载
ray gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
ray gateway reload
```

### 3. 启动 7×24 常驻服务与综合自检

```bash
# 自动识别 macOS launchd / Linux systemd / Windows Task Scheduler（免管理员 + Startup 静默回退）
ray gateway service-config --install

# 显式预览或安装 Windows 静默 VBScript 启动器（无黑框闪屏）
ray gateway service-config --platform windows --install

# 综合体检：检查环境、Git Bash、~/.ray-fh、NTFS/0600 权限、auth（脱敏）、daemon 与 gateway
ray doctor
```

<details>
<summary>Linux 无头服务器 / SSH 与 Windows 原生部署提示</summary>

- **Linux Web IDE 端口转发**：执行 `ssh -L 18790:127.0.0.1:18790 user@host`，即可在本机浏览器打开 `http://127.0.0.1:18790`。
- **Linux systemd 作用域与保活**：非 root 自动写入用户级 service 并尝试启用 `loginctl enable-linger`；无 systemd 的容器 / WSL 自动回退 `ray daemon start`；无 `DISPLAY`/`WAYLAND_DISPLAY` 自动启用 `--no-browser` / `--device-auth`。
- **Windows 免管理员开机自启**：`ray gateway service-config --platform windows --install` 生成 `~/.ray-fh/ray-gateway-launcher.vbs`（`WScript.Shell.Run ..., 0, False` 静默无黑框、自动剥离代理与密钥环境变量），通过无 `/RL HIGHEST` 的 `schtasks /Create /F /SC ONLOGON /TN "RayGateway"` 注册；若受策略限制则自动复制至 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ray-gateway.vbs` 并立刻拉起后台守护进程。

</details>

### 4. 配对 Owner、开启心跳并多端接管

```bash
ray gateway approve <CODE>
ray cron install-living --enable
ray --attach
ray web
```

---

## 命令速查

> 主命令为 **`ray`**；`freehand` 与 `freehand-wx` 均作为等价兼容别名保留。

| 分类 | CLI 命令 | 网关斜杠指令 |
| :--- | :--- | :--- |
| 安装与体检 | `ray setup` · `ray doctor [--json]` · `ray daemon start\|stop\|restart\|status` | `/status`, `/lang [auto\|zh\|en]`, `/display [cot\|clean\|verbose]`, `/help [config]` |
| 认证与模型 | `ray auth status\|login\|logout` · `ray model` · `ray provider detect\|add\|test\|use\|fallback` | `/auth`, `/providers`, `/model [profile\|fallback]` |
| 网关与通道 | `ray gateway feishu-init\|approve\|allow\|bind\|add-channel\|remove-channel\|reload\|secret-card\|service-config` | `/secret`, `/bind`, `/unbind`, `/new`, `/stop` |
| 记忆与回滚 | `ray memory search\|recent\|history\|veto\|rollover` | `/veto`, `/rollover` |
| 后台与通知 | `ray worker spawn\|list\|status\|result\|send\|cancel` · `ray notify "<msg>" --channel auto\|all` | `/workers` |
| 心跳与成长 | `ray cron install-living\|add\|list\|budget [--unlimited\|--set-*\|--reset-defaults]` · `ray ideas\|reflect\|learning\|proactive` | `/cron [budget ...]`, `/learning`, `/quiet` |
| 代码自进化 | `ray rsi run\|list\|promote\|reject\|veto\|status` | `/rsi`, `/veto-code` |
| 便携备份 | `ray home init\|export\|import\|doctor` · `ray teach export\|import` | — |

更多环境变量、Webhook 鉴权、预算上限、RSI 保护路径、Windows 细节、MCP 接入与排障指南，请参阅 **[docs/ray-assistant.md](docs/ray-assistant.md)** 与 **[docs/windows.md](docs/windows.md)**。

---

## 安全说明、致谢与协议

- **安全说明**：Ray（文鳐）是本地无沙箱个人助理，所有命令均以当前系统用户权限执行；处理不可信代码请置于容器或虚拟机中隔离运行。切勿将任何 API Key、Token、渠道凭证或内网地址提交到 Git。
- **开源协议**：基于 **MIT License** 开源，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- **致谢**：本项目极简的单 `bash` 运行时理念与核心运行时源自 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)（`src/freehand/runtime/` 与 `src/freehand/prompt.md` 保持与上游一致且兼容 Python 3.9），现已独立演进为 **Ray（文鳐 · [`22-ai-00/ray`](https://github.com/22-ai-00/ray)）**。
