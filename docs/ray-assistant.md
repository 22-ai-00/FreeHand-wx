# Ray (文鳐) Persistent Assistant Guide

FreeHand-wx adds a minimalist, local-first persistent assistant layer anchored at `~/.ray-fh`
(overridable via `FREEHAND_ASSISTANT_HOME`), keeping upstream `~/.freehand` and the core runtime untouched.

Install fresh on macOS or Linux with the one-command POSIX `sh` installer (checks `$XDG_BIN_HOME/uv`,
`~/.local/bin/uv`, and `~/.cargo/bin/uv`; auto-installs `uv` via `curl` or `wget` unless `--no-auto-uv`;
uses Python `>=3.11`; falls back to the GitHub tarball when `git` is absent; installs `[all]` + `socksio`;
updates `PATH`; prints Linux SSH/`systemd`/browser checks; and hands off to `freehand setup` on a TTY):

```sh
curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash
# Or with wget (minimal Linux / POSIX sh):
wget -qO- https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | sh
```

Local checkouts also work via `./install.sh` (with `--setup`, `--no-setup`, `--no-auto-uv`,
`--feishu`, `--no-channels`, `--editable`, and `--dry-run`), providing both `freehand-wx` and `freehand`.
Loopback HTTP calls (`127.0.0.1`, `localhost`, `::1`) always bypass proxy environment variables while remote calls
continue respecting host proxy settings (including SOCKS proxies via `socksio`).

## Quick Overview

- **Persistent Daemon & Gateway**: always-on loopback Hub (`127.0.0.1:18790` by default) hosting the canonical
  assistant session (`主生命流 · Ray`), Feishu WebSocket / Telegram / Local messaging adapters, background workers,
  and the proactive scheduler.
- **Portable Memory Home (`~/.ray-fh`)**: `SELF.md`, `USER.md`, `MAP.md`, `topics/`, `MEMORY.md`,
  `AUTOBIOGRAPHY.md`, `journal/`, `skills/` (5 pre-seeded starter skills: `problem-solving`, `browser-control`,
  `desktop-control`, `skill-learning`, `self-config`), and `bin/` — auto-versioned in a local Git repo with 1-turn
  `/veto` rollback. Runtime DBs (`*.sqlite`), tokens, `channels.json`, `providers.json`, `daemon.json`,
  `assistant.json`, and `reflection.json` are excluded via `.gitignore` and defense-in-depth unstaging.
- **Unified Context & Auto-Recall**: startup `<assistant-context>` includes a read-only host capability probe
  (OS/GUI, `cua-driver`, browser/Playwright MCP, host tools) plus `MAP.md`. Each incoming canonical turn runs
  prompt-cache-safe auto-recall over `episodes.sqlite` FTS5 and bidirectional 2-hop `[[topic-slug]]`
  associative recall across `topics/` (with `aliases` for zero-cost query bridging and `supersedes` for
  contradiction suppression), stripping `<recalled-memory>` before persisting new episodes.
- **Background Workers (`workers.sqlite`)**: non-blocking isolated FreeHand sessions with concurrency caps and
  coalesced `[worker-handback]` wakeup.
- **Proactive Scheduler (`schedules.sqlite`) & Budget Guard (`budget.sqlite`)**: cron, one-shot, heartbeat,
  authenticated webhook, and file-watch triggers with zero-cost `check_cmd` pre-filters and a hard daily
  autonomous budget circuit breaker.
- **Ideas (`ideas.sqlite`) & Reflection**: lightweight idea pool and `light` / `daily` / `weekly` reflection
  cycles with idempotent cursors and Git auto-snapshots.

---

## 1. Configure a Provider (Env Vars Only)

For any OpenAI-compatible endpoint (local server, gateway, or hosted provider), set env vars without writing
secrets into tracked files:

```sh
export FREEHAND_PROVIDER=openai-chat
export FREEHAND_API_BASE=https://api.example.com/v1
export FREEHAND_API_KEY=your-api-key-here
export FREEHAND_MODEL=your-model-name
```

You can also use standard FreeHand sign-in (`freehand login openai`, `freehand login anthropic`, etc.).

---

## 2. Run the Persistent Daemon

```sh
# Start in background (persistent mode disables idle auto-shutdown)
freehand daemon start

# Check status / stop / restart
freehand daemon status
freehand daemon restart
freehand daemon stop
```

Optional OS auto-start configs (`--install` pre-bootstraps `~/.ray-fh`, writes a clean deterministic `PATH`
free of temp/session/proxy/secret env vars, and immediately loads & starts the service; pass `--no-start` to only
write or remove the unit file):

```sh
# macOS launchd plist (stdout, --install, or --install --no-start)
freehand gateway service-config --platform macos
freehand gateway service-config --platform macos --install

# Linux systemd unit (--scope auto|user|system; default auto)
freehand gateway service-config --platform linux --scope auto
freehand gateway service-config --platform linux --scope auto --install
freehand gateway service-config --platform linux --scope system --install
freehand gateway service-config --platform linux --scope user --uninstall
```

Linux `service-config --install` handles three environments automatically (all with a clean deduplicated `PATH`
containing the tool's `bin_dir`, `$HOME/.local/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`
and zero proxy/secret/ephemeral env vars):

- **Non-root with active `systemd --user`**: auto-fills `XDG_RUNTIME_DIR=/run/user/<uid>` when unset (for SSH
  sessions), writes `~/.config/systemd/user/freehand-gateway.service`, runs `daemon-reload` + `enable --now`,
  and tries `loginctl enable-linger <user>` (printing `sudo loginctl enable-linger $USER` if privileges are needed).
- **`root` or explicit `--scope system`**: writes `/etc/systemd/system/freehand-gateway.service` with
  `WantedBy=multi-user.target` and `Environment=HOME=...` (plus `User=<user>` when rendered for a non-root user),
  and runs `systemctl daemon-reload` + `systemctl enable --now`.
- **Container / WSL / headless Linux without active `systemd` or DBus**: does not crash; prints a clear notice
  and falls back to `freehand daemon start` (persistent background daemon).

Headless Linux / SSH tips:

- Forward the Web IDE port over SSH: `ssh -L 18790:127.0.0.1:18790 user@host`.
- `freehand auth login`, `freehand model`, and `freehand setup` automatically default to `--no-browser` /
  `--device-auth` when neither `DISPLAY` nor `WAYLAND_DISPLAY` is set on Linux.

Combined health check (environment, assistant home, redacted auth, daemon, and gateway):

```sh
freehand doctor
freehand doctor --json
```

---

## 3. Configure Messaging Adapters & Pair the Owner

Set credentials via environment variables (or `*_env` references in `~/.ray-fh/channels.json`):

```sh
# Feishu (WebSocket long connection — included in default `[feishu]` extra / ./install.sh)
# In Feishu Open Platform: enable Bot capability, Event Subscription -> Long Connection (长连接),
# and subscribe to `im.message.receive_v1` (plus `im:message` permissions).
# Outbound Markdown replies render as schema 2.0 interactive cards: GFM pipe tables become native `table`
# elements and valid local images auto-upload to previewable native `img` elements, with safe degraded-card
# fallback before plain text; reaction events are handled quietly; transient progress stubs patch in place.
export FEISHU_APP_ID=...
export FEISHU_APP_SECRET=...
export FEISHU_DOMAIN=feishu   # or lark

# Telegram (pure-stdlib long polling)
export TELEGRAM_BOT_TOKEN=...

# Discord (Gateway WS v10 + stdlib REST; requires `[channels]` / `[all]`)
export DISCORD_BOT_TOKEN=...

# Slack (Socket Mode WS + stdlib Web API; requires `[channels]` / `[all]`)
export SLACK_APP_TOKEN=xapp-...
export SLACK_BOT_TOKEN=xoxb-...

# DingTalk (Stream Mode WS + OpenAPI/sessionWebhook; requires `[channels]` / `[all]`)
export DINGTALK_CLIENT_ID=...
export DINGTALK_CLIENT_SECRET=...

# Email (pure-stdlib IMAP polling + SMTP TLS/SSL threaded replies)
export EMAIL_IMAP_HOST=imap.example.com
export EMAIL_SMTP_HOST=smtp.example.com
export EMAIL_ADDRESS=bot@example.com
export EMAIL_PASSWORD=...
```

Configure channels non-interactively and hot-reload without restarting the daemon:

```sh
freehand gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
freehand gateway remove-channel discord --reload
freehand gateway reload
```

Cross-channel proactive notifications support automatic failover (`auto`, default), broadcast (`all`), or a
specific platform:

```sh
freehand notify "Build finished" --channel auto
freehand notify "Important alert" --channel all
freehand notify "Detailed report" --channel email --subject "Daily Digest"
```

---

## 3b. Unified Model Providers & Coding-Tool Subscriptions (`~/.ray-fh/providers.json`)

Manage named provider profiles (mode `0600`, gitignored, redacted in CLI/API output) and hot-switch the active
canonical session without restarting the daemon. Explicit `FREEHAND_*` env vars always take precedence over
`providers.json`:

```sh
# Read-only discovery of local OAuth, coding-tool CLIs (codex/claude/agy/dsh/ollama), env vars & proxies
freehand provider detect --json

# Add a preset or custom endpoint (pass literal secrets via stdin only)
freehand provider add grok --preset grok --api-key-env XAI_API_KEY --use
printf '%s' "$API_KEY" | freehand provider add custom-gw --protocol openai-chat \
  --base-url https://api.example.com/v1 --model your-model --api-key-stdin --use

# Test connectivity, list redacted profiles, hot-switch, or remove
freehand provider test custom-gw --json
freehand provider list --json
freehand provider use grok
freehand provider remove custom-gw
```

In gateway chats, use `/auth`, `/providers`, and `/model [profile|profile:model|model]`.

### Interactive Binding (`freehand auth`, `freehand model`, `freehand setup`)

Hermes-style interactive setup commands write `0600` `~/.ray-fh/providers.json` (and `channels.json`),
redact emails and tokens from status/JSON/gateway output, and hot-switch the running Hub daemon when online:

```sh
freehand auth status --json
freehand auth login agy [--no-browser] [--model gemini-4-neon --effort low --engine parked-mcp]
freehand auth logout agy
freehand model [--refresh|--list]
freehand model --provider agy --model gemini-4-neon --effort low --engine parked-mcp
freehand setup [--from-backup ~/ray-backup.tar.gz] [model|channels|daemon]
```

Full `freehand setup` bootstraps `~/.ray-fh` (or restores `--from-backup` and shows the missing credentials
checklist), binds a model with optional live connectivity test, configures an optional `0600` channel, enables
proactive living presets (default Y), and installs/starts the 7×24 service with a pairing hint when needed.
On headless Linux (no `DISPLAY` or `WAYLAND_DISPLAY`), `freehand auth login`, `freehand model`, and
`freehand setup` automatically default to `--no-browser` (`agy login --no-browser` / `codex login --device-auth`).

Friendly aliases map directly to presets: `agy`/`antigravity`/`antigravity-acp` -> `agy-sub`,
`codex`/`openai-codex` -> `codex-sub`, `claude`/`claude-code` -> `claude-sub`, `grok` -> `grok-sub`,
`cursor` -> `cursor-sub`, `dsh` -> `dsh-sub`, and `copilot` -> `copilot-acp`.

### Local Coding-Tool Subscription Bridge (`/api/bridge/v1/*`)

Presets `agy-sub` (default **Parked-MCP** persistent `agy acp --stdio` session + pure-stdlib loopback
HTTP MCP server exposing FreeHand's `bash` tool; `engine="replay"` opt-in/fallback), `codex-sub`
(ChatGPT subscription via `codex exec`), `claude-sub`, `grok-sub`, `cursor-sub`, `dsh-sub`, and
`copilot-acp` (`copilot --acp --stdio` Replay; honors `FREEHAND_COPILOT_ACP_COMMAND`,
`HERMES_COPILOT_ACP_COMMAND`, and `COPILOT_CLI_PATH`) let FreeHand reuse already-authenticated local CLIs
with zero API keys. API-key env vars are stripped from child CLI processes while preserving host proxy
settings and adding `NO_PROXY`/`no_proxy` for `127.0.0.1,localhost`.

```sh
freehand provider add local-agy --preset agy-sub --model gemini-4-neon --effort low --engine parked-mcp --use
freehand provider test local-agy --json
freehand provider add local-codex --preset codex-sub --use
freehand provider test local-codex --json
```

Inbound Feishu `audio` / `image` / `file` attachments save cleanly with local file paths attached to the
inbound prompt. Set `FREEHAND_AUDIO_TRANSCRIBE_CMD` (e.g. a local Whisper command supporting `{path}`) to
auto-transcribe inbound audio.

Security is default-deny in Python before any LLM call:

- Unknown DM senders receive a short-lived one-time pairing code (`freehand gateway approve <CODE>`).
- Non-owner messages in group chats are silently ignored.
- Owner DMs route to the canonical assistant session and update the primary DM target for `freehand notify`.
- Group chats must be explicitly bound:

```sh
# Allow directly or approve a pairing request
freehand gateway allow local owner-1
freehand gateway approve ABCD-1234

# Bind a group chat to the canonical session or a project directory
freehand gateway bind feishu oc_xxx canonical
freehand gateway bind telegram -10012345 /path/to/repo

# Test via local loopback adapter without external bots
freehand gateway send "Hello Ray" --sender-id owner-1
```

---

## 4. Attach via Desktop IDE or CLI

- **Web / Desktop IDE**: click `主生命流 · Ray` in the header bar to open the canonical session, or click the
  Gateway badge to inspect Adapters, Memory & Epoch, Background Workers, Autonomous Budget, Schedules, and Ideas.
- **Terminal CLI**:

```sh
# Interactive attach (detaching keeps the daemon and session running)
freehand --attach

# One-shot prompt against the live canonical session
freehand --attach -p "Summarize today's changes"
```

---

## 5. Memory, Versioning & `/veto`

```sh
freehand memory stats --json
freehand memory search "deployment note" --limit 5
freehand memory recent --limit 10
freehand memory show 12
freehand memory history --limit 10
freehand memory veto --dry-run
freehand memory veto
freehand memory rollover --keep 4 --force
```

In gateway chats, send `/veto`, `/veto --dry-run`, `/rollover`, or `/status`.

---

## 6. Background Workers

```sh
freehand worker spawn "Run full lint and summarize failures" --title "Lint audit" --cwd /path/to/repo
freehand worker list --status active
freehand worker status <id>
freehand worker result <id> --full
freehand worker send <id> "Focus on src/freehand/"
freehand worker cancel <id>
```

Adjust concurrency with `FREEHAND_MAX_WORKERS` (default `4`). In gateway chats, use `/workers`.

---

## 7. Proactive Scheduler, Pre-Filters & Notifications

All trigger kinds run inside the persistent daemon:

```sh
# Recurring 5-field cron with zero-cost deterministic pre-filter
freehand cron add --name "ci-watch" --cron "*/15 * * * *" \
  --check-cmd 'test -f /tmp/alert.flag' \
  --prompt "Inspect /tmp/alert.flag and summarize next steps" \
  --target worker

# Periodic heartbeat sending a deterministic notification (zero LLM cost)
freehand cron add --name "ping" --every 3600 \
  --check-cmd 'uptime' --require-output \
  --prompt "Hourly host status" --target notify

# One-shot reminder (auto-disables after firing)
freehand cron add --name "release-note" --at "2026-12-20T09:00:00+08:00" \
  --prompt "Draft release checklist" --target foreground

# Authenticated webhook (returns a per-webhook token once at creation)
freehand cron add --name "deploy-hook" --webhook \
  --prompt "Summarize incoming deployment event" --target worker

# File/directory/glob watcher (triggers only on content/size/mtime changes)
freehand cron add --name "inbox-watch" --watch ~/notes/inbox \
  --prompt "Triage newly added notes" --target worker

# Manage schedules
freehand cron list
freehand cron show <id>
freehand cron run <id> [--force] [--wait]
freehand cron disable <id>
freehand cron enable <id>
freehand cron delete <id>
freehand cron budget

# Send a direct proactive notification to the owner's paired DM
freehand notify "Build finished cleanly."
freehand notify "Custom target" --platform local --chat dm-1
```

Trigger a webhook with its per-webhook token (or the Hub Bearer token):

```sh
curl -X POST http://127.0.0.1:18790/api/assistant/webhooks/<sched-id> \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Token: <webhook-token>" \
  -d '{"event": "build_complete"}'
```

In gateway chats, use `/cron`, `/cron run <id>`, `/cron pause <id>`, `/cron resume <id>`, `/cron del <id>`,
and `/cron budget`.

---

## 8. Daily Autonomous Budget Circuit Breaker

All autonomous background runs (`cron`, `heartbeat`, `webhook`, `file_watch`, `reflection`) are guarded by
`~/.ray-fh/budget.sqlite`. Owner foreground chats and manual `freehand worker spawn` calls are **never** blocked.

Configure via env vars (or `assistant.json["autonomous_budget"]`):

```sh
export FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD=2.0   # default 2.0
export FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS=80     # default 80 (protects $0 local endpoints)
export FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS=30      # default 30 (protects $0 local endpoints)
```

When a cap trips, new autonomous LLM runs are recorded as `budget_exceeded` and at most one deduplicated daily
notice is sent to the owner DM. At `>= 85%` of any cap (`wind_down=true`), speculative idle exploration and
automatic light savoring pause while leaving headroom for remaining scheduled runs.

---

## 9. Ideas Pool & Periodic Reflection

```sh
# Manage ideas (~/.ray-fh/ideas.sqlite)
freehand ideas add "Automate weekly release digest" --tags release,ops --priority 2
freehand ideas list --status active
freehand ideas show <id>
freehand ideas update <id> --status exploring --priority 1
freehand ideas done <id>
freehand ideas dismiss <id>

# Run or preview reflection tiers (light / daily / weekly)
freehand reflect --tier light --dry-run
freehand reflect --tier light
freehand reflect --tier daily
freehand reflect --tier weekly

# Install paused-by-default daily (22:00) & weekly (Sun 10:00) reflection cron presets
freehand cron install-reflection

# Install turnkey living presets: idle-explore (30 min heartbeat w/ zero-cost check_cmd) + daily-reflection
freehand cron install-living
freehand cron install-living --enable
```

Reflection updates `MEMORY.md`, `USER.md`, `MAP.md`, `topics/<slug>.md`, `AUTOBIOGRAPHY.md`, and
`journal/YYYY-MM-DD.md`, advances its cursor in `~/.ray-fh/reflection.json` only on success, and auto-commits
to `~/.ray-fh` Git so `/veto` reverts any unwanted edit in one step. After substantive canonical turns
(default `min_turns=4`, `idle_s=600`, configurable via `assistant.json["savoring"]` or
`FREEHAND_SAVORING_*` env vars), an automatic idle `light` savoring pass runs when budget is not in `wind_down`.

---

## 10. Self-Evolution (`skills/` & `bin/`)

- **Executable helpers**: drop scripts into `~/.ray-fh/bin/` (`chmod +x`). The directory is automatically
  prepended to `PATH` for the canonical session, workers, reflection runs, and `check_cmd` pre-filters.
- **Live skills**: create `~/.ray-fh/skills/<name>/SKILL.md` with `name:` and `description:` front-matter.
  Skills are live-discovered immediately in new sessions and `/api/commands` without restarting the daemon.
- **Instant rollback**: every turn and reflection commits tracked edits under `~/.ray-fh` (`SELF.md`, `USER.md`,
  `MEMORY.md`, `AUTOBIOGRAPHY.md`, `journal/`, `skills/`, `bin/`). Run `/veto` or `freehand memory veto` to
  undo the latest commit cleanly.

---

## 11. Level 3 Code-Level RSI (`freehand rsi`, Watchdog & `/veto-code`)

FreeHand-wx includes a minimalist, stdlib-only Level 3 code-level self-improvement loop anchored at
`~/.ray-fh/rsi.sqlite` (ledger), `~/.ray-fh/rsi-state.json`, and `~/.ray-fh/rsi-worktrees/` (all gitignored):

- **Default `auto` mode**: maximum autonomy with zero approval popups (`FREEHAND_RSI_MODE=confirm` or
  `assistant.json["rsi"]["mode"] = "confirm"` opts into manual promotion approval).
- **Hard invariants before promotion**: edits happen in an isolated git worktree on branch `rsi/<exp_id>`,
  cannot touch protected files (`src/freehand/runtime/`, `src/freehand/prompt.md`, `gateway/security.py`,
  `assistant/budget.py`, `assistant/rsi.py`, `assistant/watchdog.py`, `pyproject.toml`, `uv.lock`,
  `CHANGELOG.md`) unless `--allow-protected` is explicitly passed, and pass a secret-leak diff scanner plus
  `py_compile`, imports, `pyflakes`, `node --check`, targeted `pytest`, and optional `--eval-cmd`.
- **External Watchdog (`python -m freehand.assistant.watchdog`)**: merges the verified candidate onto the live
  branch, restarts the daemon outside the daemon process, and probes `/api/health` + `/api/gateway/status`.
  If startup or the health probe fails, Watchdog automatically executes `git reset --hard <rollback_commit>`,
  restarts on the stable commit, marks the experiment `rolled_back`, and alerts the owner.

```sh
freehand rsi run "Add compact summary formatting helper with unit test" --wait
freehand rsi run "Optimize parser" --mode confirm --eval-cmd "pytest -q tests/test_parser.py"
freehand rsi list
freehand rsi show <id>
freehand rsi verify <id>
freehand rsi promote <id>
freehand rsi reject <id> --reason "Not needed"
freehand rsi status
freehand rsi veto --dry-run
freehand rsi veto
```

In gateway chats, use `/rsi`, `/rsi run <hypothesis>`, `/rsi promote <id>`, `/rsi reject <id>`, `/rsi veto`,
or `/veto-code`.

---

## 12. Portable Home, Provenance Sharing, Growth Scorecard & Quiet Mode

Zero new SQLite databases — every command below reuses the existing stores and `assistant.json`:

```sh
# Initialize, export, import, or health-check assistant home (hot SQLite VACUUM INTO backups, zero secrets)
freehand home init --json
freehand home export ~/ray-backup.tar.gz --json
freehand home import ~/ray-backup.tar.gz --home ~/.ray-fh-restored --json
freehand home doctor --json

# 2-step fresh-machine migration:
#   1. Old machine: freehand home export ~/ray-backup.tar.gz
#   2. New machine: curl -fsSL https://raw.githubusercontent.com/22-ai-00/FreeHand-wx/main/install.sh | bash -s -- --from-backup ~/ray-backup.tar.gz
#      (or: freehand setup --from-backup ~/ray-backup.tar.gz)

# Combined environment + home + auth + daemon + gateway health report (redacted)
freehand doctor --json

# Export/import skills and topics with provenance checksums & conflict guards (/veto reverts cleanly)
freehand teach export ~/my-skills.tar.gz --skills self-config --topics my-topic --json
freehand teach import ~/my-skills.tar.gz --json          # dry-run validation
freehand teach import ~/my-skills.tar.gz --apply --json  # apply + Git snapshot

# Read-only growth scorecard (also `/learning [days]` and GET /api/assistant/learning)
freehand learning --days 30 --json

# Queue a single-surface '顺口提' note or pause/widen proactive nudges (also `/quiet [hours|off]`)
freehand proactive mention "Follow up on the weekly digest format"
freehand notify "Low-urgency note" --mention
freehand proactive quiet 24
```

