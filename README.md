<p align="center">
  <img src="docs/assets/ray-hero.jpg" alt="FreeHand-wx（文鳐 · Ray）— Always-On Personal Assistant Built from First Principles" width="100%" />
</p>

<h1 align="center">FreeHand-wx（文鳐 · Ray）</h1>

<p align="center">
  <strong>An always-on, self-evolving personal assistant and minimalist coding harness built from first principles.</strong><br />
  7×24 常驻本地、像可靠人类伙伴一样思考与行动的开源个人助理，自带 Web / Electron 工作台与 CLI 多端同步。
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

## 为什么是 FreeHand-wx

大多数 Agent 框架给模型套上几十个预置工具、层层审批弹窗与僵硬编排；**FreeHand-wx 反其道而行**——只给模型一颗极简 `bash` 外壳、一套 Git 版本化的长期记忆与工具箱，以及人类式的第一性原理准则：

| 第一性原理 | 行为方式 |
| :--- | :--- |
| **清晰理解目标** | 先想清你真正要达成的结果；目标明确立刻动手，仅在真实歧义或高风险不可逆操作前简短问清。 |
| **人类可行性优先** | 遇到报错、缺失 API 或登录墙绝不轻言“做不到”——先问“聪明的人坐在这台电脑前能做到吗？”，善用 CLI / 浏览器 / 桌面 GUI / MCP，必要时在 `~/.ray-fh/bin/` 当场自造工具。 |
| **总结沉淀 · 模仿创新** | 解决难题或观察到优秀思路后，主动沉淀规律进 `MEMORY.md`、`MAP.md`、`topics/` 与 `skills/`，跨主题联想记入 `ideas.sqlite`，闲时静默验证、有真价值再汇报。 |
| **诚实与证据优先** | 一切以真实命令输出说话，绝不凭感觉宣称成功；全部自主变更透明留痕，随时 `/veto` 或 `/veto-code` 一键回滚。 |

---

## 核心亮点

<p align="center">
  <img src="docs/assets/ray-ecosystem.jpg" alt="FreeHand-wx 核心能力矩阵：飞书 Card 2.0 与 6 大通道、真实浏览器与桌面操控、零 API Key 编程工具订阅、自主技能与安全 RSI" width="100%" />
</p>

| 能力域 | 核心特性 |
| :--- | :--- |
| **飞书 Card 2.0 & 6 大人类通道** | 零公网 IP 接入 **飞书 WS**、**Telegram**（纯标准库）、**Discord WS v10**、**Slack Socket Mode**、**钉钉 Stream**、**Email（IMAP/SMTP）**。飞书出站自动渲染 Schema 2.0 交互卡片：原生 `table` 表格组件、本地图片去重上传换 `img_key` 支持点开大图、标题与分割线排版、脱敏日志与三级降级回退。全渠道 Owner 私聊汇入同一条 **主生命流 · Ray**；支持 `auto\|all` 故障转移广播、无重启热重载、默认拒绝陌生人与硬编码 Owner 配对（LLM 之前鉴权）。 |
| **浏览器 & 桌面操控 + 自主学技能** | 启动时只读探测本机能力（OS / GUI、`cua-driver`、Chrome / Playwright MCP、`uv`/`git`/`gh`/`node`/`brew`）。开箱预置 5 个实战技能（可改、可 `/veto` 回滚）：`problem-solving`、`browser-control`（原生 Playwright MCP 桥接真实浏览器）、`desktop-control`（`cua-driver` 与系统原生工具操控桌面 App）、`skill-learning`（自写技能与 `~/.ray-fh/bin/` 工具）、`self-config`（对话内自助配置模型与通道）。 |
| **零 API Key 编程工具订阅 & Hermes 式交互绑定** | 提供 `freehand auth` / `freehand model` / `freehand setup` 交互式登录、选模型与参数绑定，配置落盘 `~/.ray-fh/providers.json`（`0600`）。原生复用本机编程订阅：**`agy-sub`**（默认持久 **Parked-MCP** 引擎：`agy acp --stdio` + 本地回环 HTTP MCP，支持 `thought_level` 与模型原地热切、`--engine replay` 回退）、**`codex-sub`**、**`copilot-acp`**（`copilot --acp --stdio`）、**`claude-sub`**、**`grok-sub`**、**`cursor-sub`**、**`dsh-sub`**，以及任意 OpenAI / Anthropic 兼容端点与本地 Ollama。 |
| **前台意识 + 后台 Worker + 主动生命 & Level 3 RSI** | 慢任务扔进隔离后台 **Worker 池**，前台插话不取消任务，完成后合并 `[worker-handback]` 唤醒并回推原通道。极简主动生命心跳包含对话后自动闲时回味（Savoring）、每 30 分钟零成本 `check_cmd` 预过滤 `idle-explore` 与每日硬预算熔断（达 **85% `wind_down`** 主动收尾，绝不限制主人前台对话）。代码级 **Level 3 RSI** 在隔离 git worktree 自改并通过门禁与测试验收，由外部看门狗探针重启，失败自动回滚并支持 `/veto-code` 撤回。 |

> **多端工作台无缝同步**：内置浏览器 **Web IDE**（`freehand web`）、**Electron 桌面端**与终端 **`freehand --attach`**，随时接管同一条 **主生命流 · Ray**，断开不影响后台 7×24 运行。

---

## 系统架构

<p align="center">
  <img src="docs/assets/ray-architecture.jpg" alt="FreeHand-wx 三层系统架构：多通道与工作台入口 → 常驻 Hub 主生命流 → 便携家目录、并发 Worker 池与主动生命引擎" width="100%" />
</p>

- **多端入口层**：飞书 WS / Telegram / Discord / Slack / 钉钉 / Email、`freehand --attach` 终端与 Web / Electron 桌面工作台，统一接入同一身份且无需公网 IP。
- **常驻 Hub 中枢（`127.0.0.1:18790`）**：承载单一连贯的 **主生命流 · Ray**，提供网关热重载、模型与订阅桥接（Parked-MCP / ACP / 兼容端点）及跨端实时同步。
- **状态与执行底层**：Git 版本化便携家目录 `~/.ray-fh`（`SELF`/`USER`/`MAP`/`topics/`/`episodes.sqlite`）、隔离并发 **Worker 池**（`workers.sqlite`）与 **主动生命 + RSI 引擎**（`schedules.sqlite`/`budget.sqlite`/`ideas.sqlite`/外部看门狗）。

---

## 零向量记忆

<p align="center">
  <img src="docs/assets/ray-memory-graph.jpg" alt="FreeHand-wx 零向量联想记忆：无损 FTS5 情景库、aliases 别名桥接与 supersedes 抑制、双向 2 跳轻量 PPR 激活扩散与 Prompt-Cache 安全召回" width="100%" />
</p>

- **无损情景库 + 滚动归档**：全部历史对话无损写入 `episodes.sqlite`（SQLite FTS5，中文 bigram + 英文词项索引），长会话按工具调用配对安全滚动归档，入库前自动剥离 `<recalled-memory>` 防止递归污染。
- **`aliases` 别名桥接 + `supersedes` 覆盖抑制**：`topics/*.md` 轻量头部（YAML / 简写头）由 `light` / `daily` 反思自动维护；零重叠字的口语问法命中别名后 **0ms 桥接扩展 FTS5** 召回原始对话，新决策压低旧主题避免历史结论打架。
- **双向 2 跳轻量 PPR 激活扩散**：纯标准库内存稀疏图（正向 `1.0` / 反向 `0.65` / 8 轮阻尼迭代、`< 5ms` 本地执行、单轮总预算 `1200` 字），仅附加在当前用户输入前绝不破坏 Prompt Cache，全部记忆变更纳入 Git 快照随时 `/veto` 一轮回滚。

---

## 快速安装

支持平台：**macOS 与 Linux**（CLI 与 Web 工作台同样支持 WSL2；Native Windows: coming soon）。

```bash
# macOS / Linux 全新一键安装（curl，推荐）
curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash

# 或使用 wget（无需预装 curl，兼容最小化 Linux 与严格 POSIX sh / dash）
wget -qO- https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | sh
```

安装脚本严格兼容 POSIX `sh`/`dash`：自动按需安装 `uv` 并托管 **Python >= 3.11**，无 `git` 时自动回退 GitHub tarball，默认安装全部通道依赖 `[all]`（`lark-oapi` + `websockets`）、纯 Python SOCKS 支持（**`socksio`**）与本地回环代理自动绕过（loopback proxy bypass），并在交互终端中直接引导进入 `freehand setup`。

<details>
<summary>可选安装参数、<code>uv tool install</code> 与本地源码 / Electron 桌面端构建</summary>

```bash
# 本地仓库运行时的常用 install.sh 参数
./install.sh                  # 默认安装全部通道依赖 ([all]: lark-oapi + websockets)
./install.sh --feishu         # 仅安装飞书 WS ([feishu])
./install.sh --no-channels    # 仅核心 + Telegram / Email（纯标准库）
./install.sh --editable       # 本地源码可编辑安装
./install.sh --setup          # 安装后直接进入 freehand setup
./install.sh --no-setup       # 跳过交互向导（适合自动化 / CI）
./install.sh --no-auto-uv     # 不自动安装 uv（缺失时直接报错退出）
./install.sh --dry-run        # 仅预览解析后的安装命令

# 或直接使用 uv tool install
uv tool install --force "freehand-ai[all] @ git+https://github.com/22-ai-00/FreeHand-wx.git"
```

**本地源码开发 & Electron 桌面端**（桌面端需 **Node 22.12** 或更高版本）：

```bash
git clone https://github.com/22-ai-00/FreeHand-wx.git && cd FreeHand-wx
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
freehand setup

# 或直接查看登录态、绑定本地订阅并选择模型 / 推理档位 / 引擎
freehand auth status
freehand auth login agy
freehand model

# 添加任意 OpenAI / Anthropic 兼容端点（密钥仅走 stdin，不落命令行历史）
printf '%s' "$API_KEY" | freehand provider add my-proxy --protocol openai-chat \
  --base-url https://api.example.com/v1 --model your-model --api-key-stdin --use
```

### 2. 配置消息通道（支持热重载）

```bash
# 6 大零公网 IP 渠道（支持环境变量或 0600 ~/.ray-fh/channels.json）：
#   飞书 WS:  FEISHU_APP_ID / FEISHU_APP_SECRET（可选 FEISHU_DOMAIN=feishu|lark）
#   Telegram: TELEGRAM_BOT_TOKEN             | Discord:  DISCORD_BOT_TOKEN
#   Slack:    SLACK_APP_TOKEN / SLACK_BOT_TOKEN | 钉钉:  DINGTALK_CLIENT_ID / DINGTALK_CLIENT_SECRET
#   Email:    EMAIL_IMAP_HOST / EMAIL_SMTP_HOST / EMAIL_ADDRESS / EMAIL_PASSWORD

# CLI 写入配置并即时热重载（无需重启守护进程）
freehand gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
freehand gateway reload
```

### 3. 启动 7×24 常驻服务与自检

```bash
# 一键安装并拉起开机自启服务（macOS launchd / Linux systemd --scope auto|user|system）
freehand gateway service-config --install
freehand gateway service-config --install --scope auto

# 综合体检：一次性检查运行环境、~/.ray-fh、auth（脱敏）、daemon 与 gateway 状态
freehand doctor
```

<details>
<summary>Linux 无头服务器 / SSH / 容器部署提示</summary>

- **Web IDE 端口转发**：执行 `ssh -L 18790:127.0.0.1:18790 user@host`，即可在本机浏览器打开 `http://127.0.0.1:18790`。
- **systemd 作用域与驻留（`linger`）**：非 root 且 `systemd --user` 可用时自动写入用户级 service、补齐 `XDG_RUNTIME_DIR` 并尝试启用 `loginctl enable-linger`（若提示需提权则运行 `sudo loginctl enable-linger $USER` 以在断开 SSH 后保持常驻）；`root` 或 `--scope system` 写入系统级 service；无 systemd 的容器 / WSL 自动回退为 `freehand daemon start`。
- **无浏览器 OAuth**：Linux 未检测到 `DISPLAY` / `WAYLAND_DISPLAY` 时，`freehand auth login`、`freehand model` 与 `freehand setup` 会自动启用 `--no-browser` / `--device-auth`。

</details>

### 4. 配对 Owner、开启心跳并多端接管

```bash
# 私聊机器人获取一次性配对码后放行 Owner
freehand gateway approve <CODE>

# 安装并启用主动生命心跳（idle-explore 每 30 分钟零成本预检 + daily-reflection 每晚 22:00）
freehand cron install-living --enable

# 随时从终端或浏览器接管同一条主生命流（断开不影响后台常驻）
freehand --attach
freehand web
```

---

## 命令速查

| 分类 | CLI 命令 | 网关斜杠指令 |
| :--- | :--- | :--- |
| 安装与体检 | `freehand setup` · `freehand doctor [--json]` · `freehand daemon start\|stop\|restart\|status` | `/status`, `/help` |
| 认证与模型 | `freehand auth status\|login\|logout` · `freehand model` · `freehand provider detect\|add\|test\|use` | `/auth`, `/providers`, `/model [profile]` |
| 网关与通道 | `freehand gateway approve\|allow\|bind\|add-channel\|remove-channel\|reload\|service-config` | `/bind`, `/unbind`, `/new`, `/stop` |
| 记忆与回滚 | `freehand memory search\|recent\|history\|veto\|rollover` | `/veto`, `/rollover` |
| 后台与通知 | `freehand worker spawn\|list\|status\|result\|send\|cancel` · `freehand notify "<msg>" --channel auto\|all` | `/workers` |
| 心跳与成长 | `freehand cron install-living\|add\|list\|budget` · `freehand ideas\|reflect\|learning\|proactive` | `/cron`, `/learning`, `/quiet` |
| 代码自进化 | `freehand rsi run\|list\|promote\|reject\|veto\|status` | `/rsi`, `/veto-code` |
| 便携备份 | `freehand home init\|export\|import\|doctor` · `freehand teach export\|import` | — |

更多环境变量、Webhook 鉴权、预算上限、RSI 保护路径、MCP 接入与排障指南，请参阅 **[docs/ray-assistant.md](docs/ray-assistant.md)**。

---

## 安全说明、致谢与协议

- **安全说明**：FreeHand-wx 是本地无沙箱个人助理，所有命令均以当前系统用户权限执行；处理不可信代码请置于容器或虚拟机中隔离运行。切勿将任何 API Key、Token、渠道凭证或内网地址提交到 Git。
- **开源协议**：基于 **MIT License** 开源，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- **致谢**：本项目极简的单 `bash` 运行时理念与核心运行时最初源自 [microsoft/FreeHand](https://github.com/microsoft/FreeHand)（`src/freehand/runtime/` 保持纯标准库与 Python 3.9 兼容），在此之上独立演进为完整的 7×24 常驻个人助理与自主进化系统。
