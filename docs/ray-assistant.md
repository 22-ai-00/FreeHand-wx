# Ray（文鳐）Persistent Assistant Guide

**Ray（文鳐）** (`22-ai-00/ray`) is an always-on, self-evolving local personal AI assistant anchored at
`~/.ray-fh` (overridable via `FREEHAND_ASSISTANT_HOME`), gradually decoupling from
[microsoft/FreeHand](https://github.com/microsoft/FreeHand) while keeping `~/.freehand` and the stdlib
`src/freehand/runtime/` core untouched. The primary CLI command is **`ray`**; `freehand` and `freehand-wx`
remain compatibility aliases during gradual decoupling.

Install fresh on macOS or Linux with the one-command POSIX `sh` installer (checks `$XDG_BIN_HOME/uv`,
`~/.local/bin/uv`, and `~/.cargo/bin/uv`; auto-installs `uv` via `curl` or `wget` unless `--no-auto-uv`;
uses Python `>=3.11`; falls back to the GitHub tarball when `git` is absent; installs `[all]` + `socksio`;
updates `PATH`; prints Linux SSH/`systemd`/browser checks; and hands off to `ray setup` on a TTY):

```sh
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh
```

```sh
wget -qO- https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh
```

Pin a release version or upgrade cleanly (preserves `~/.ray-fh`):

```sh
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --version v0.2.6
```

```sh
curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --upgrade
```

Install or upgrade natively on Windows (PowerShell 5.1+ / 7+, pure ASCII without BOM for `irm | iex` and local
runs, requires Git for Windows for agent commands, auto-installs `uv` unless `-NoAutoUv`, bilingual `zh`/`en`
defaulting to `zh` unless Windows UI culture starts with `en`, preserves `~/.ray-fh` on `-Upgrade`):

```powershell
irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1 | iex
```

```powershell
& ([scriptblock]::Create((irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Upgrade
```

```powershell
& ([scriptblock]::Create((irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Version v0.2.6 -Upgrade -NoSetup
```

Supported `install.ps1` parameters: `-All` (default), `-Feishu`, `-NoChannels`/`-NoFeishu`, `-Editable`,
`-GitHub`, `-Version <vX.Y.Z>`, `-Upgrade`, `-Setup`, `-NoSetup`, `-NoAutoUv`, `-FromBackup <path>`, `-DryRun`,
`-Help`/`-h` (also honors `$env:RAY_VERSION`, `$env:FREEHAND_INSTALL_SPEC`, `$env:RAY_LANG`, `$env:FREEHAND_LANG`).
Local checkouts also work via `./install.sh` (macOS/Linux) or `.\install.ps1` (Windows).
Note (`v0.2.6`): all `$var` references adjacent to CJK punctuation in `install.sh` are braced (`${var}`) so
macOS `/bin/sh` under `LANG=C.UTF-8` never triggers `unbound variable`.

Local checkouts also work via `./install.sh` (with `--version <vX.Y.Z>`, `--upgrade`, `--setup`, `--no-setup`,
`--no-auto-uv`, `--feishu`, `--no-channels`, `--editable`, and `--dry-run`; `RAY_VERSION=<vX.Y.Z>` is also
supported), installing `ray` as the primary command alongside compatibility aliases `freehand` and `freehand-wx`
and printing the exact installed `ray --version`.
Loopback HTTP calls (`127.0.0.1`, `localhost`, `::1`, `*.localhost`) always bypass proxy environment variables,
and `v0.2.7` adds pure-stdlib CIDR-aware `NO_PROXY` / `no_proxy` matching (IPv4/IPv6 CIDR ranges, exact IPs,
port-qualified entries such as `10.20.30.40:8317` or `[fd00::/8]:8317`, `*`, and domain suffixes) across runtime
HTTP/WebSocket requests and non-runtime HTTP helpers, while remote non-bypassed calls continue respecting host
proxy settings (including SOCKS proxies via `socksio`).

### Human-Like Continuous Listening, Busy 3-Way Triage & Concentric Idle Learning (`v0.2.13`)

- **Idle short-burst coalescing**: on remote IM platforms (`feishu`, `telegram`, `slack`, `discord`, `dingtalk`),
  rapid consecutive short text bubbles from the same sender are merged with `\n` (keeping the latest `message_id`)
  into one turn. Attachments, messages `>= 200` chars, slash commands, busy turns, and `local`/`email` bypass
  debounce immediately. Configure via `assistant.json["gateway"]["debounce_s"]` or `FREEHAND_GATEWAY_DEBOUNCE_S`
  (default `1.2`s for running production gateways; `0` disables coalescing).
- **Busy 3-way human triage**: when a text message arrives while a non-retrying turn is already active
  (`>= 4.0`s elapsed or `>= 1` tool run), a zero-tool, low-effort side-channel classifier
  (`src/freehand/gateway/triage.py`, using `engine="replay"` on subscription bridges to stay isolated from
  Parked-MCP) routes it without blocking the WS loop:
  - `steer`: folds into the running turn, appends a live CoT note (`💬 已听取补充：...` / `💬 Noted update: ...`),
    and sends a warm localized ack after `>= 8.0`s (throttled).
  - `quick_reply`: answers immediately using Ray's knowledge plus read-only recall without interrupting the active
    turn, clears its `THINKING` reaction, writes `episodes.sqlite` (`epoch_id=0`), and queues a compact side note
    appended only after the active turn finishes (preserving prompt cache).
  - `defer`: queues an independent follow-up turn (`mode="queue"`) with a warm localized ack.
  - Errors/timeouts fail safe to `steer`; disable via `assistant.json["gateway"]["busy_triage"] = false` or
    `FREEHAND_GATEWAY_BUSY_TRIAGE=0`.
- **Cognitive partner ethos**: `SELF.md` (principle #6) and the `problem-solving` starter skill (step #5)
  instruct Ray to deliver the concrete outcome first and, only when high-signal insight exists, briefly surface
  1–3 blind spots, second-order trade-offs, or higher-leverage paths without filler.
- **Concentric idle learning (`focus_expand`)**: when `ideas.sqlite` has no `open` ideas,
  `check_idle_explore` enters Tier 2 (`mode="focus_expand"`), rotating least-recently-studied active
  non-superseded `topics/*.md` (or recent 7-day episode themes) on a cooldown controlled by
  `FREEHAND_FOCUS_EXPAND_INTERVAL_S` or `assistant.json["focus_learning"]["interval_s"]` (default `14400`s,
  widened by `nudge_cooldown_factor`). Reflections also track active focus priorities/blind spots and seed
  outer-ring leads tagged `focus-expand,co-evolve`.

### Separate Collapsed CoT Card & Pure Final Reply (`v0.2.11`)

- **Default `"cot"` two-message UX**: `assistant.json["display_mode"]` now defaults to `"cot"` (existing
  explicitly persisted `"clean"` or `"verbose"` values continue to be honored). When a turn emits reasoning,
  tool calls, retries, or waits `>= 1.5s` before producing text, Ray creates Message 1 as a compact,
  single-row, collapsed-by-default Feishu Card 2.0 CoT card (`思考中 >  ⏹` / `Thinking >  ⏹`) with an
  interleaved chronological timeline (`reasoning` -> intermediate notes -> grouped tool calls with exit code,
  elapsed duration, and sanitized output summary -> retries), NO `status_md` row outside the panel, and an
  owner-gated icon-only `⏹` Stop button.
- **Zero-recall in-place CoT finalization + separate pure final reply**: on `turn_end`, Message 1 finishes
  streaming and updates in place (zero recalls) to drop the `⏹` Stop button while remaining collapsed as
  `已思考（N 次工具 · Xs）>` / `Thought (N tools · Xs)>`. Message 2 is then sent separately (`reply_to` the
  user message) containing ONLY the pure final reply (native tables, uploaded images, bare underscore URL
  protection, zero CoT/buttons/footer). Aborted turns with no partial answer finalize Message 1 as `已停止`
  without sending a redundant second message.
- **Fast direct replies stay single-message**: when a turn produces text directly with zero reasoning, zero
  tool calls, and zero retries, no empty CoT card is created — only the pure answer message is sent.
- **Live display mode toggle (`/display [cot|clean|verbose]`)**: switch immediately without restart across
  `cot` (default, separate folded CoT card + separate pure final reply), `clean` (single-card mode, replaces
  in place with pure final reply only), and `verbose` (single-card mode, keeps collapsed process panel and
  footer).

### macOS launchd-Aware Daemon Restart (`v0.2.15`)

- **`ray daemon restart` / `ray gateway restart`**: detects macOS `launchd`-managed LaunchAgents in
  `~/Library/LaunchAgents` (default `com.freehand.gateway` or `--label <label>`) via plist parsing plus
  `launchctl print` (falling back to `launchctl list`), enforcing `FREEHAND_HOME` / `FREEHAND_ASSISTANT_HOME`
  ownership checks so another home's agent is never matched.
- **Self-restart detach & self-heal**: outside the launchd job's process tree, stops any stale unmanaged daemon
  first, bootstraps unloaded plists, runs `launchctl kickstart -k` (with `bootout` + `bootstrap` + `kickstart`
  fallback), and waits for `/api/ping`. Inside the job's own ancestor PPID chain, spawns a detached helper
  supporting `--delay` and `--wait-idle` (using `python3`/`python` on frozen CLI builds).

### `agy-sub` 160KB UTF-8 Prompt Budget & 4-Section Isolation (`v0.2.16`)

- **Strict 160KB UTF-8 byte budget (`FREEHAND_AGY_PROMPT_MAX_BYTES`)**: both Parked-MCP (`_render_parked_messages`)
  and `agy-sub` Replay fallback (`render_bridge_prompt`, plus explicit `max_bytes` calls) enforce a strict
  `<= 160_000` UTF-8 byte cap (overridable via `FREEHAND_AGY_PROMPT_MAX_BYTES`) with UTF-8 boundary-safe
  head/tail/middle clipping so large transcripts never silently truncate the latest user turn.
- **4-section semantic isolation & protected bootstrap**: prompts are isolated into the untouched bridge/MCP
  directive, `<SYSTEM_INSTRUCTIONS>` (protecting leading `<context><assistant-context>` bootstrap blocks),
  `<HISTORICAL_CONTEXT>`, `<ACTIVE_REQUEST>` (pinned to the latest real non-note user turn), and
  `<ACTIVE_REQUEST_PROGRESS>`, with lossless-first multi-stage compression that compresses old tool outputs
  first and avoids orphan tool results when dropping oldest historical turns.
- **Session lifecycle hardening**: `AgyACPSession` resets on stale active prompts/queues, applies model and
  effort before advancing `synced_hashes`, skips empty assistant hashes, and drops sessions on early SSE
  disconnect or empty `done` replies.

### Feishu Peer-Bot @Mention Allowlist & Loop Guard (`v0.2.25`)

- **Opt-in peer-bot `@mention` allowlist in Feishu groups (PR #17)**: configure
  `adapters.feishu.peer_bot_open_ids` (e.g. `["ou_peer_bot_example"]`, optional `bot_open_id` /
  `self_open_ids`; disabled by default when unset) to admit explicit group-chat `@mention` turns from
  trusted peer bots while keeping bot DMs, unmentioned group chatter, unlisted bots, and self IDs denied.
- **Fail-closed identity & mention verification (PR #17)**: both `parse_feishu_event` and the
  `lark-channel-sdk` WebSocket path (`FeishuAdapter._on_sdk_message`) require a known self identity
  (`bot_open_id` / `self_open_ids`, dynamically stripping any runtime-resolved self `open_id` from
  `peer_bot_open_ids`) and an explicit mention matching `self_ids` before admitting bot senders.
- **Owner-action isolation & provenance framing (PR #17)**: peer bots are blocked from slash commands,
  owner-only card actions (`stop_turn` / secret-input cards), quiet-mode phrases, and idle burst
  coalescing; admitted turns carry `[Peer bot @mention | <who>]` provenance across prompt framing, busy
  triage, side-exchange records, and steered card notes, with busy fallback and untriaged busy turns
  routing safely to `defer`/`queue`.
- **Per-chat anti-loop guard (PR #17)**: `GatewayManager` enforces a 3-turn / 10-minute per-chat
  peer-bot limit (reset only by authorized human messages) alongside `lark-channel-sdk`'s
  `BotLoopGuardConfig` when available.

### Reflection Turn Budgets, Startup Run Reconciliation & FTS Stats (`v0.2.24`)

- **Higher reflection tier turn budgets (PR #16)**: raised `DEFAULT_TIER_MAX_TURNS` defaults (`light`: `24`,
  `daily`: `40`, `weekly`: `48`), added `assistant.json["reflection"]["max_turns"]` per-tier overrides, and
  added concise batching guidance to reflection prompts so reflections finish cleanly inside their budget.
- **Startup reconciliation for orphaned schedule and budget runs (PR #16)**: `server.make_server()` now runs
  `workers.reconcile_on_startup()` -> `scheduler.reconcile_on_startup()` -> `budget.reconcile_on_startup()`.
  Interrupted runs keep their spent usage counted in daily budget totals and update `schedules` metadata when
  latest; newly spawned and startup-resumed queued scheduled workers immediately attach `worker_id`/`session_id`
  to `autonomous_runs` via `BudgetTracker.attach_worker()`, and `WorkerManager.register_finalize_hook()`
  attaches durable completion callbacks (chaining safely and running immediately if already terminal) so resumed
  queued scheduled workers finalize both schedule metadata and daily budget totals cleanly.
- **Read-only `episodes_fts` row count (PR #16)**: `episodes.readonly_stats()` / `ray memory stats` now reports
  `fts_rows` cleanly from read-only SQLite connections.

### Startup Context Head+Tail Clipping & Feishu Quote/Forward Hardening (`v0.2.23`)

- **`MEMORY.md` head+tail clipping & startup budget telemetry (PR #14)**: preserves both the stable top
  section and the newest trailing entries when `MEMORY.md` exceeds its startup character budget instead of
  hard-truncating the tail, and emits startup context budget overflow telemetry across assistant home,
  reflection, and CLI surfaces.
- **Feishu quoted replies, `merge_forward` expansion & noise hardening (PR #15)**: resolves quoted replies
  from SDK `reply` refs and nested raw `parent_id`/`root_id` with multiline preservation, expands quoted
  `merge_forward` bundles via `fetch_message` while keeping single non-`merge_forward` fallbacks unbundled,
  flattens Feishu `post` locale containers (`zh_cn`/`en_us`/`ja_jp`) and Card 2.0 (`header`/`body`) payloads,
  guards empty non-attachment events from synthesizing bogus `[Quoted]: ...` turns, and strips Card 2.0
  upgrade-fallback noise.

### Built-In Channel Dependencies & Post-Update Channel Health (`v0.2.21`)

- **Default channel dependencies**: starting in `v0.2.21`, `lark-channel-sdk>=1.4.0`, `lark-oapi>=1.10.0`,
  `segno>=1.6.0`, and `websockets>=13` are declared directly in `[project].dependencies` so bare installs
  never drop Feishu or gateway channel support. Optional aliases `[feishu]`, `[channels]`, and `[all]`
  remain intact for backward compatibility with existing scripts and `install.sh` / `install.ps1`.
- **Recommended self-upgrade workflow**: always upgrade Ray using **`ray update`** (never hand-craft a bare
  `uv tool install` command against the repo), and confirm `ray gateway status` reports enabled channels as
  `connected`. `ray update` now self-heals missing `extras` back to `[all]` when `channels.json` enables an
  external adapter, verifies enabled gateway channels reach `connected` via loopback `/api/gateway/status`
  after systemd restarts (failing non-zero if any adapter enters `error`, without printing tokens), and
  gateway adapters emit explicit `ERROR` logs on startup, init, or connection failures.

### Upstream FreeHand Sync (`c735295`) (`v0.2.20`)

- **Interactive `request_user_input` questions (upstream `#971`)**: synced asynchronous and blocking
  user-question support across Web, Desktop, and terminal interfaces while preserving Ray's `Controller`
  fallback/bridge parameters and side-note flushing in `_finish_work()`, and explicitly disabling
  `request_user_input` for headless `assistant_worker` sessions in `Hub.controller()` so background workers
  cannot block waiting for Web UI replies.
- **Additional folders in file completion (upstream `#968`)**: synced project-specific extra reference folders
  in terminal and Web file pickers (`file_search_location` alongside `_bridge_info` in `server.py`).
- **Runtime, session, and UI reliability fixes (upstream `#237`, `#400`, `#938`, `#943`, `#946`, `#955`, `#967`, `#974`)**:
  preserved reasoning prefixes when appending transcript images mid-turn, preserved OpenAI Responses message
  `phase` across transcript replays, applied selected model context windows on session resume without
  clobbering defaults, gracefully skipped unreadable optional instruction settings on first message, sped up
  dense terminal search highlighting, fixed cross-column Markdown table text selection, updated `openai-chat`
  provider `--model` examples, and stabilized the first snapshot server test.

### Agy-Sub Multi-Turn Keepalive, Feishu CoT Tail-Window & Reflection Tier Budgets (`v0.2.19`)

- **Unbounded multi-turn `agy-sub` sessions with per-step activity keepalive**: removed the cumulative 180s
  wall-clock timeout on Parked-MCP outer `session/prompt` RPCs so long multi-turn tool loops no longer reset
  every 180s; added rate-limited stdout `heartbeat` keepalives with a bounded hard deadline, silent-stall
  `CLI_TIMEOUT` cleanup, thread-safe `_rpc` / `_prompt_active` / `_last_heartbeat_at` handling, active-prompt
  `reap_idle` protection, and graceful `BrokenPipeError`/`ConnectionResetError`/`OSError` handling in
  `_ParkedMCPHandler`.
- **Feishu CoT tail-window rendering & PATCH cache guard**: switched `build_cot_timeline_markdown` from
  head-keep truncation to tail-window rendering (keeping the latest reasoning/tool blocks with a leading
  omission notice, reserving space for `retry_notes`, and clipping raw UTF-8 text before
  `protect_markdown_urls` for byte-budget and idempotency guarantees), and guarded `FeishuAdapter` CoT/Live
  PATCH `elems_cache` updates on `SendResult.success` so failed updates never freeze future card refreshes.
- **Reflection tier default `max_turns` & surfaced run errors (PR #11)**: added tier-specific defaults
  (`light`: `12`, `daily`: `24`, `weekly`: `32`) via `DEFAULT_TIER_MAX_TURNS` / `default_max_turns_for_tier`
  while preserving explicit overrides and daily budget clamping, and included `"error"` in `run_reflection()`
  results so `scheduler.py` records `last_error` on non-success runs such as `stopped_max_turns`.

### Systemd-Safe Self-Update (`v0.2.18`)

- **Isolated transient-unit atomic updates**: on Linux, `ray update` detects all active/activating/reloading
  managed systemd services across `user` and `system` scopes (including `freehand-gateway.service`,
  `freehand-daemon.service`, running daemon cgroup units, and units matching `FREEHAND_HOME` /
  `FREEHAND_ASSISTANT_HOME`, checking `EnvironmentFiles` and refusing direct fallback when unreadable), and runs
  `[sleep] -> stop -> upgrade -> unconditional start recovery -> bounded is-active health check` inside a
  `systemd-run [--user] --collect --unit=freehand-update-...` unit using pure POSIX `/bin/sh`.
- **Extras preservation & safe environment**: parses `uv-receipt.toml` via `tomllib` (with a Python 3.10
  fallback) to preserve installed `extras` across local directory/editable, Git URL (deduplicating `git+`
  prefixes), and PyPI installs. Uses resolved absolute binaries, strips the tool venv `bin/` directory from
  `PATH`, preserves non-secret `UV_*`/`PIPX_*`/`PIP_CACHE_DIR`/`XDG_*` directory overrides (excluding
  `UV_FIND_LINKS`, index URLs, credentials, and proxies), drops system-scope upgrade privileges to the actual
  installed package owner when non-root, and adds `--delay` (default `3.0`s inside the service cgroup, `0.0`s
  outside) and `--no-wait`.

### Opt-In Custom Feishu Card Action Sink (`v0.2.17`)

- **Owner-only JSONL action sink (`FREEHAND_FEISHU_CARD_ACTION_LOG`)**: when configured, owner-verified custom
  Feishu Card 2.0 `card.action.trigger` callbacks (excluding built-in `stop_turn`, `secret_submit`, and
  `secret_cancel` actions) append structured pending records to the configured JSONL path with advisory
  file locking.
- **Automatic credential redaction & POSIX `0600` protection**: recursively redacts sensitive keys and scrubs
  credential-shaped substrings across `value`, `form_value`, and returned toast text before persistence, logs
  only exception class names on failure, creates missing parent directories as `0700`, and opens both lock and
  inbox files on POSIX with `O_NOFOLLOW`, regular-file validation, and `0600` permissions.

### Systemd-Aware Daemon Restart & Same-Cgroup Protection (`v0.2.10`)

- **`ray daemon restart` / `ray gateway restart`**: detects Linux `systemd`-managed daemons (both `user` and
  `system` scopes, including custom unit labels) via `/proc/<pid>/cgroup` and verified `systemctl show`
  metadata; when stopped, scans the scope's unit directory for small regular `.service` files declaring an
  explicit matching `FREEHAND_HOME` / `FREEHAND_ASSISTANT_HOME` (or pass `--label <unit>`).
- **Same-cgroup protection (`KillMode=control-group`)**: outside the service cgroup, delegates to
  `systemctl [--user] restart <unit>` and waits for `/api/ping` with a new PID; inside the service's own
  cgroup, detaches via `systemd-run [--user] --collect` with configurable `--delay` (default `1.0`s) and
  optional `--wait-idle` (using system `python3`/`python` in frozen CLI builds, or failing clearly instead of
  silently skipping `--wait-idle`). Non-default discovered units require explicit matching `FREEHAND_HOME` /
  `FREEHAND_ASSISTANT_HOME` so unrelated services (such as `sshd.service`) are never matched.

### Compact Live Execution Card, Stop Button, `Typing` Reaction & Clean Final Reply (`v0.2.9`)

- **Official `Typing` reaction lifecycle**: `PlatformAdapter.thinking_emoji` defaults to `"THINKING"` and is
  overridden to `"Typing"` on `FeishuAdapter`. Initial and queued inbound messages trigger
  `add_typing_reaction` (falling back to `add_reaction(message_id, "Typing")`), and all tracked reactions are
  cleared via `remove_typing_reaction` (with `remove_reaction` / `remove_reaction_by_emoji` fallbacks) as soon
  as `turn_end` completes, aborts, or errors.
- **Compact live execution card (`执行中 ∨` + Stop button + tool count)**: in-flight Feishu turns render a
  minimal borderless collapsed `collapsible_panel` (`执行中 ∨` / `Running ∨`) paired inline with an interactive
  Stop button (`ray_action: "stop_turn"`), a subtle grey status line (`💭 思考中…` -> `🛠 已调用 N 次工具` or
  concise retry hint), and the streaming `stream_md` body — all passing through `protect_markdown_urls`.
  CardKit v1 streams diff-only element updates (`process_md`, `status_md`, `stream_md`). Permission errors
  (`99991672`–`99991681`) keep the PATCH fallback; schema errors (`230001` / `200610`) gracefully fall back to
  single-element `build_streaming_card_spec` so turns never break.
- **Owner-gated Stop button callback**: `card.action.trigger` handles `stop_turn` before secret-card nonce
  checks, rejects non-owners with a warning log and zero abort/card change, and calls `interrupt()` on the
  active session for authorized owners (already-finished turns no-op safely). Password-masked secret cards
  remain unchanged.
- **Pure `"clean"` final reply by default + `/display [clean|verbose]`**: `assistant.json["display_mode"]`
  defaults to `"clean"`. On `turn_end`, the same card updates in place (zero recalls) into ONLY the final
  answer with native Card 2.0 tables, local images, code blocks, and bare underscore URL protection — removing
  the `执行中 ∨` panel, Stop button, tool count, and bottom footer. Switch live via `/display verbose` to keep
  the collapsed process panel and footer on completion, or `/display clean` to restore pure replies.

### Official `lark-channel-sdk`, Zero-Recall Single-Card Streaming & Auto CardKit Scopes (`v0.2.8`)

- **Official `lark-channel-sdk>=1.4.0` integration**: `FeishuAdapter` runs on Feishu's official `FeishuChannel`
  SDK (`policy="open"` so Ray's hardcoded owner/pairing gate remains authoritative; `text_batch.delay_ms=0` and
  `chat_queue.enabled=False` so `/stop` is never debounced or blocked). `lark-oapi>=1.10.0` stays in `[feishu]`
  and `[all]` exclusively for official QR-code bot creation (`feishu_setup.py`).
- **Zero-recall single-card streaming & collapsible process panel**: turns evolve ONE Feishu Card JSON 2.0
  message in place with **zero message recalls/deletes**. When enabled, CardKit v1 streams typewriter updates via
  `update_card_element_content`; on completion `finish_streaming_card` + `update_card` finalize the same card
  with a collapsed `collapsible_panel` (`expanded: false`) containing thinking summary, tool steps, and retries,
  plus native Card 2.0 tables, uploaded local images, and a subtle grey notation footer.
- **Automatic CardKit fallback & scope-grant hint**: if `cardkit:card:write` / `cardkit:card` are not enabled
  (e.g. error codes `99991672` / `99991679` / `99991680` / `99991681`), `FeishuAdapter` automatically falls back
  to zero-recall in-place `PATCH` updates, exposes `cardkit_auth_url`, and `ray doctor` prints both the direct
  console grant URL and `ray gateway feishu-init --upgrade-scopes`.

### Resilience, Failover Caps & Daemon Env Hygiene (`v0.2.7`)

- **Bounded failover & gateway retries**: when a model failover chain has another candidate, Ray caps the
  non-final candidate's connection retries (`unbounded_connection_retries=False`, `stream_max_retries<=2`, and
  wait budget `FREEHAND_FAILOVER_RETRY_BUDGET_S`, default `25.0`s, min `1.0`s) so `BrokenPipeError`/connection
  errors fail over promptly without duplicating user messages. For sole/final gateway turns (`gateway:*`), Ray
  caps waits via `FREEHAND_GATEWAY_RETRY_BUDGET_S` or `assistant.json["gateway_retry_budget_s"]` (default
  `90.0`s, `stream_max_retries<=4`; set `unlimited`, `none`, or `0` to explicitly opt out).
- **Gateway retry & queued feedback**: `_DeliveryStream` emits redacted, throttled bilingual retry and
  transport-fallback progress stubs (edited in place and deleted on `turn_end`), always delivers error text on
  failed turns, and `GatewayManager` reacts with `THINKING` on queued messages plus sends a throttled `/stop`
  notice when the active turn is retrying or has been running for `>= 20`s.
- **Standalone daemon env hygiene**: `ray daemon start` / `restart` strips `HTTP_PROXY`, `HTTPS_PROXY`,
  `ALL_PROXY` (and lowercase variants) by default to match service managers, and sanitizes `PATH` while keeping
  `~/.local/bin`, `~/.npm-global/bin`, and `~/.ray-fh/bin`. Set `FREEHAND_DAEMON_KEEP_PROXY=1` to opt into
  preserving host proxy environment variables for the standalone daemon.

## Quick Overview

- **Persistent Daemon & Gateway**: always-on loopback Hub (`127.0.0.1:18790` by default) hosting the canonical
  assistant session (`主生命流 · Ray`), Feishu WebSocket / Telegram / Local messaging adapters, background workers,
  and the proactive scheduler.
- **Portable Memory Home (`~/.ray-fh`)**: `SELF.md`, `USER.md`, `MAP.md`, `topics/`, `MEMORY.md`,
  `AUTOBIOGRAPHY.md`, `journal/`, `skills/` (5 pre-seeded starter skills: `problem-solving`, `browser-control`,
  `desktop-control`, `skill-learning`, `self-config`), and `bin/` — auto-versioned in a local Git repo with 1-turn
  `/veto` rollback. Runtime DBs (`*.sqlite`), tokens, `secrets.env`, `channels.json`, `providers.json`, `daemon.json`,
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

You can also use standard sign-in (`ray login openai`, `ray login anthropic`, etc.).

---

## 2. Run the Persistent Daemon

```sh
# Start in background (persistent mode disables idle auto-shutdown)
ray daemon start

# Check status / stop / restart (Linux systemd & macOS launchd-aware options: --wait-idle, --delay, --label)
ray daemon status
ray daemon restart
ray gateway restart --wait-idle 30 --delay 1.0 --label custom-ray
ray daemon stop
```

Optional OS auto-start configs (`--install` pre-bootstraps `~/.ray-fh`, writes a clean deterministic `PATH`
free of temp/session/proxy/secret env vars, and immediately loads & starts the service; pass `--no-start` to only
write or remove the unit file):

```sh
# macOS launchd plist (stdout, --install, or --install --no-start)
ray gateway service-config --platform macos
ray gateway service-config --platform macos --install

# Linux systemd unit (--scope auto|user|system; default auto)
ray gateway service-config --platform linux --scope auto
ray gateway service-config --platform linux --scope auto --install
ray gateway service-config --platform linux --scope system --install
ray gateway service-config --platform linux --scope user --uninstall

# Windows admin-free Task Scheduler + silent VBScript launcher (Startup fallback)
ray gateway service-config --platform windows
ray gateway service-config --platform windows --install
ray gateway service-config --platform windows --uninstall
```

Windows `service-config --install` (`v0.2.6`):

- Pre-bootstraps `~/.ray-fh` and writes a silent VBScript launcher (`~/.ray-fh/ray-gateway-launcher.vbs`) using
  `WScript.Shell.Run ..., 0, False` so Windows never flashes a black console window on logon; sets
  `FREEHAND_HOME`, `FREEHAND_ASSISTANT_HOME`, `PYTHONUTF8=1`, and a sanitized Windows `PATH`, stripping all proxy
  and secret environment variables.
- Registers an **admin-free** logon task (`schtasks /Create /F /SC ONLOGON /TN "RayGateway" /TR "wscript.exe \"<vbs>\""`,
  with NO `/RL HIGHEST` so zero UAC prompt is required).
- If Task Scheduler is unavailable or restricted, copies the silent `.vbs` to
  `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ray-gateway.vbs`.
- Starts the persistent background daemon immediately via `daemon.ensure(..., persistent=True, start_gateway=True)`.
- On Windows, `ray doctor` and `ray home doctor` report NTFS-protected config files cleanly as
  `ntfs_user_profile` (zero false-positive `secure_0600=False` warnings), and `probe_host_capabilities()`
  detects Windows GUI, Task Scheduler / Startup, Chrome/Edge/Brave, Git Bash, PowerShell, and `winget`.

Linux `service-config --install` handles three environments automatically (all with a clean deduplicated `PATH`
containing the tool's `bin_dir`, `$HOME/.local/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`
and zero proxy/secret/ephemeral env vars):

- **Non-root with active `systemd --user`**: auto-fills `XDG_RUNTIME_DIR=/run/user/<uid>` when unset (for SSH
  sessions), writes `~/.config/systemd/user/freehand-gateway.service` with a single-line `ExecStart=` (escaping
  newlines and `%` specifiers in `ExecStart=` and `Environment=`) and without system-only `network-online.target`,
  runs `daemon-reload` + `enable --now`, and tries `loginctl enable-linger <user>` (printing
  `sudo loginctl enable-linger $USER` if privileges are needed).
- **`root` or explicit `--scope system`**: writes `/etc/systemd/system/freehand-gateway.service` with
  `WantedBy=multi-user.target` and `Environment=HOME=...` (plus `User=<user>` when rendered for a non-root user),
  and runs `systemctl daemon-reload` + `systemctl enable --now`.
- **Container / WSL / headless Linux without active `systemd` or DBus**: does not crash; prints a clear notice
  and falls back to `ray daemon start` (persistent background daemon).

Headless Linux / SSH tips:

- Forward the Web IDE port over SSH: `ssh -L 18790:127.0.0.1:18790 user@host`.
- `ray auth login`, `ray model`, and `ray setup` automatically default to `--no-browser` /
  `--device-auth` when neither `DISPLAY` nor `WAYLAND_DISPLAY` is set on Linux.

Combined health check (environment, assistant home, redacted auth, daemon, and gateway):

```sh
ray doctor
ray doctor --json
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

### Feishu Official QR-Code One-Click Bot Creation (`v0.2.3`, upgraded in `v0.2.8`)

Ray integrates Feishu's official QR registration flow (`lark_oapi.scene.registration.register_app`, shipped in
`lark-oapi>=1.10.0`) with compact Unicode half-block terminal QR rendering (`segno>=1.6.0`, with automatic URL-only
fallback when `segno` is absent):

```sh
# Recommended: scan a terminal QR code with mobile Feishu/Lark to create & authorize a bot
ray gateway feishu-init
ray gateway feishu-init --brand lark --name Ray --desc "Personal AI assistant"
ray gateway feishu-init --upgrade-scopes   # incrementally add CardKit & callback scopes to existing app
ray gateway feishu-init --app-id cli_xxx   # upgrade/authorize a specific existing app via QR
ray gateway feishu-init --no-qr --json     # URL only; strictly redacted JSON on stdout
```

What it configures automatically via `DEFAULT_RAY_FEISHU_ADDONS` (`preset=True`; also the default option when
picking `feishu` in `ray setup`):

- **Scopes**: `im:message`, `im:message.p2p_msg:readonly`, `im:message.group_at_msg:readonly`,
  `im:message:send_as_bot`, `im:message:update`, `im:resource`, `im:chat:readonly`,
  `contact:user.basic_profile:readonly`, **`cardkit:card:write`**, **`cardkit:card`**.
- **Events**: `im.message.receive_v1`, `im.message.reaction.created_v1`, `im.message.reaction.deleted_v1`.
- **Callbacks**: `card.action.trigger` (required for `/secret` masked Card 2.0 forms).
- **Auto domain switch & Owner pairing**: switches automatically between `feishu` and `lark` if an international
  tenant scans, persists `app_id` / `app_secret` (plus `domain: "lark"` when switched) atomically to `0600`
  `~/.ray-fh/channels.json`, adds `user_info.open_id` directly to the Feishu owner allowlist (no 6-digit pairing
  code required), and triggers a non-fatal live `/api/gateway/reload`. Raw `app_secret` is never printed or
  returned in `--json`. Manual App ID / App Secret entry remains available in `ray setup channels` and as a
  prompted fallback if QR registration fails or is cancelled.

Configure channels non-interactively and hot-reload without restarting the daemon:

```sh
ray gateway add-channel discord --env-ref bot_token=DISCORD_BOT_TOKEN --reload
ray gateway remove-channel discord --reload
ray gateway reload
```

Cross-channel proactive notifications support automatic failover (`auto`, default), broadcast (`all`), or a
specific platform:

```sh
ray notify "Build finished" --channel auto
ray notify "Important alert" --channel all
ray notify "Detailed report" --channel email --subject "Daily Digest"
# Feishu bot-to-bot @mention: forces standard text delivery (reliable peer webhook trigger)
# with a fail-closed self-mention loop guard and optional topic-thread reply
ray notify "Please verify this checkpoint." --platform feishu --reply-to om_xxx --in-thread --at ou_peer:PeerBot
```

---

## 3b. Unified Model Providers & Coding-Tool Subscriptions (`~/.ray-fh/providers.json`)

Manage named provider profiles (mode `0600`, gitignored, redacted in CLI/API output) and hot-switch the active
canonical session without restarting the daemon. Explicit `FREEHAND_*` env vars always take precedence over
`providers.json`:

```sh
# Read-only discovery of local OAuth, coding-tool CLIs (codex/claude/agy/dsh/ollama), env vars & proxies
ray provider detect --json

# Add a preset or custom endpoint (pass literal secrets via stdin only)
ray provider add grok --preset grok --api-key-env XAI_API_KEY --use
printf '%s' "$API_KEY" | ray provider add custom-gw --protocol openai-chat \
  --base-url https://api.example.com/v1 --model your-model --api-key-stdin --use

# Test connectivity, list redacted profiles, hot-switch, or remove
ray provider test custom-gw --json
ray provider list --json
ray provider use grok
ray provider remove custom-gw

# Ordered automatic fallback chain (cooldown default 180s; never overwrites providers.json["active"])
ray provider fallback
ray provider fallback set local-agy local-codex --cooldown 180
ray provider fallback clear
```

In gateway chats, use `/auth`, `/providers`, `/model [profile|profile:model|model]`, `/model fallback`,
`/model fallback set <p1> [p2 ...]`, `/model fallback clear`,
`/secret [provider [name]|key <name>|channel <name>|env [VAR_NAME]]`, `/lang [auto|zh|en]`,
`/display [cot|clean|verbose]`, and `/help config`.

### Interface Language Auto-Detection (`v0.2.2`)

Ray automatically matches the operating system language (`zh` or `en`) across `/help`, `/help config`,
gateway command responses, budget/learning summaries, Feishu secret cards, failover/recovery notices,
`ray --help`, and `install.sh` — while keeping all JSON/API keys and CLI flags strictly English.

Resolution priority:

1. `RAY_LANG` (or `FREEHAND_LANG` when `RAY_LANG` is unset/empty): `zh`, `en`, or `auto`.
2. `~/.ray-fh/assistant.json["language"]`: `"auto"` (default), `"zh"`, or `"en"`.
3. Non-generic POSIX environment variables (`LC_ALL`, `LC_MESSAGES`, `LANG`, `LANGUAGE`), skipping
   empty or generic values (`C`, `POSIX`, `C.UTF-8`, `UTF-8`).
4. OS locale fallback: macOS `~/Library/Preferences/.GlobalPreferences.plist` (`AppleLanguages`, with
   cached `defaults read -g AppleLanguages` fallback for `launchd` daemons and `C.UTF-8` shells), Windows
   `ctypes.windll.kernel32.GetUserDefaultUILanguage()` mapped via `locale.windows_locale` (`en*` -> `"en"`,
   `zh*` or unknown -> `"zh"`), or Linux `/etc/locale.conf` / `/etc/default/locale` and `locale.getlocale()`.
5. Final fallback: `"zh"` (`v0.2.5`–`v0.2.6` Chinese-default prompts, templates, and starter skills).

Switch live in any gateway chat without restarting using `/lang auto`, `/lang zh`, or `/lang en`.

### Feishu Password-Masked Secret Cards (`v0.2.1`)

Instead of pasting plaintext API keys, tokens, passwords, or script credentials into chat, Ray proactively
triggers a Feishu Card JSON 2.0 interactive form with `input_type: "password"`, owner-only callback gate
(runs before nonce consumption), capped single-use random nonce (max 64, 15 min TTL), direct `0600` persistence
to `providers.json`, `channels.json`, or `secrets.env`, and immediate form destruction upon save or cancel.
Invalid `env` variable names or empty secrets return an error toast without burning the nonce:

```sh
ray gateway secret-card --kind provider --target deepseek-flash --note "Add DeepSeek API key"
ray gateway secret-card --kind provider-key --target deepseek-flash
ray gateway secret-card --kind channel --target telegram
ray gateway secret-card --kind env --target NOTION_TOKEN --note "Notion API integration token"
ray gateway secret-card --kind env --target MY_SCRIPT_KEY --no-wakeup
```

The `env` scope (alias `secret`) saves atomically to `0600` `~/.ray-fh/secrets.env` (checked by `ray doctor`
under `config_perms`) and immediately injects `os.environ[KEY_NAME]` in the live daemon. On daemon startup,
`AssistantHome.load_secrets_env()` loads `~/.ray-fh/secrets.env` without clobbering explicitly set env vars.

In Feishu chats, send `/secret`, `/secret provider [name]`, `/secret key <name>`, `/secret channel <name>`,
or `/secret env [VAR_NAME]` (alias `/secret secret [VAR_NAME]`). Cards triggered via `POST
/api/gateway/secret-card` or `ray gateway secret-card` default to `notify_on_save=true`: after returning the
Feishu callback immediately, Ray queues a strictly redacted `[secret-card-saved]` continuation wakeup (only
`kind`, `target`, masked preview, and storage hint — zero plaintext) into the canonical session and delivers
the reply proactively to Feishu. Pass `--no-wakeup` (CLI) or `"notify_on_save": false` (API) to opt out;
manual `/secret` commands default to `notify_on_save=false`. Loopback Hub endpoint: `POST
/api/gateway/secret-card` (defaults to the paired Feishu owner DM when `chat_id` is omitted).

### Interactive Binding (`ray auth`, `ray model`, `ray setup`)

Hermes-style interactive setup commands write `0600` `~/.ray-fh/providers.json` (and `channels.json`),
redact emails and tokens from status/JSON/gateway output, and hot-switch the running Hub daemon when online:

```sh
ray auth status --json
ray auth login agy [--no-browser] [--model gemini-4-neon --effort low --engine parked-mcp]
ray auth logout agy
ray model [--refresh|--list]
ray model --provider agy --model gemini-4-neon --effort low --engine parked-mcp
ray model --provider custom --protocol openai-chat --api-base https://api.example.com/v1 \
  --api-key-env MY_API_KEY --model your-model [--profile custom]
ray setup [--from-backup ~/ray-backup.tar.gz] [model|channels|daemon]
```

**Custom Third-Party API & Smart Defaults (`v0.2.4`)**:

- `ray setup` and `ray model` include a first-class **`custom`** option supporting `openai-chat` (default),
  `openai-responses`, and `anthropic` protocols. Enter the **Base URL**, hidden **API Key** (blank for keyless
  local endpoints, or `env:VAR_NAME` to store an env reference), **Model Name** (best-effort `GET <base>/models`
  probe with loopback proxy bypass and manual fallback), and optional **Profile Name** (defaults to `custom` or a
  sanitized host/port slug when `custom` already exists).
- When an unconfigured built-in `api_key` preset (`openai`, `anthropic`, `deepseek`, `openrouter`, `xai`) is
  selected interactively, Ray prompts for an optional custom **Base URL** override and hidden **API Key**
  (or `env:VAR_NAME`), persisting both atomically in `0600` `~/.ray-fh/providers.json`.
- When no provider profile is active yet and `agy-sub` is not ready, the interactive picker automatically
  defaults to the first ready provider (or `custom` if none are ready) while preserving any active profile.
- Non-interactive `ray model` accepts `--protocol`, `--api-base` (alias `--base-url`), and `--api-key-env`
  alongside `--provider`, `--model`, and `--profile`. Raw API keys are never echoed, logged, or returned in
  `--json`.

Full `ray setup` bootstraps `~/.ray-fh` (or restores `--from-backup` and shows the missing credentials
checklist), binds a model with optional live connectivity test, configures an optional `0600` channel, enables
proactive living presets (default Y), and installs/starts the 7×24 service with a pairing hint when needed.
On headless Linux (no `DISPLAY` or `WAYLAND_DISPLAY`), `ray auth login`, `ray model`, and
`ray setup` automatically default to `--no-browser` (`agy login --no-browser` / `codex login --device-auth`).

Friendly aliases map directly to presets: `agy`/`antigravity`/`antigravity-acp` -> `agy-sub`,
`codex`/`openai-codex` -> `codex-sub`, `claude`/`claude-code` -> `claude-sub`, `grok` -> `grok-sub`,
`cursor` -> `cursor-sub`, `dsh` -> `dsh-sub`, and `copilot` -> `copilot-acp`.

### Local Coding-Tool Subscription Bridge (`/api/bridge/v1/*`)

Presets `agy-sub` (default **Parked-MCP** persistent `agy acp --stdio` session + pure-stdlib loopback
HTTP MCP server exposing Ray's `bash` tool; `engine="replay"` opt-in/fallback), `codex-sub`
(ChatGPT subscription via `codex exec`), `claude-sub`, `grok-sub`, `cursor-sub`, `dsh-sub`, and
`copilot-acp` (`copilot --acp --stdio` Replay; honors `FREEHAND_COPILOT_ACP_COMMAND`,
`HERMES_COPILOT_ACP_COMMAND`, and `COPILOT_CLI_PATH`) let Ray reuse already-authenticated local CLIs
with zero API keys. API-key env vars are stripped from child CLI processes while preserving host proxy
settings and adding `NO_PROXY`/`no_proxy` for `127.0.0.1,localhost`.

```sh
ray provider add local-agy --preset agy-sub --model gemini-4-neon --effort low --engine parked-mcp --use
ray provider test local-agy --json
ray provider add local-codex --preset codex-sub --use
ray provider test local-codex --json
```

Inbound Feishu `audio` / `image` / `file` attachments save cleanly with local file paths attached to the
inbound prompt. Set `FREEHAND_AUDIO_TRANSCRIBE_CMD` (e.g. a local Whisper command supporting `{path}`) to
auto-transcribe inbound audio.

Security is default-deny in Python before any LLM call:

- Unknown DM senders receive a short-lived one-time pairing code (`ray gateway approve <CODE>`).
- Non-owner messages in group chats are silently ignored.
- Owner DMs route to the canonical assistant session and update the primary DM target for `ray notify`.
- Group chats must be explicitly bound:

```sh
# Allow directly or approve a pairing request
ray gateway allow local owner-1
ray gateway approve ABCD-1234

# Bind a group chat to the canonical session or a project directory
ray gateway bind feishu oc_xxx canonical
ray gateway bind telegram -10012345 /path/to/repo

# Test via local loopback adapter without external bots
ray gateway send "Hello Ray" --sender-id owner-1
```

---

## 4. Attach via Desktop IDE or CLI

- **Web / Desktop IDE**: click `主生命流 · Ray` in the header bar to open the canonical session, or click the
  Gateway badge to inspect Adapters, Memory & Epoch, Background Workers, Autonomous Budget, Schedules, and Ideas.
- **Terminal CLI**:

```sh
# Interactive attach (detaching keeps the daemon and session running)
ray --attach

# One-shot prompt against the live canonical session
ray --attach -p "Summarize today's changes"
```

---

## 5. Memory, Versioning & `/veto`

```sh
ray memory stats --json
ray memory search "deployment note" --limit 5
ray memory recent --limit 10
ray memory show 12
ray memory history --limit 10
ray memory veto --dry-run
ray memory veto
ray memory rollover --keep 4 --force
```

In gateway chats, send `/veto`, `/veto --dry-run`, `/rollover`, or `/status`.

---

## 6. Background Workers

```sh
ray worker spawn "Run full lint and summarize failures" --title "Lint audit" --cwd /path/to/repo
ray worker list --status active
ray worker status <id>
ray worker result <id> --full
ray worker send <id> "Focus on src/freehand/"
ray worker cancel <id>
```

Adjust concurrency with `FREEHAND_MAX_WORKERS` (default `4`). In gateway chats, use `/workers`.

---

## 7. Proactive Scheduler, Pre-Filters & Notifications

All trigger kinds run inside the persistent daemon:

```sh
# Recurring 5-field cron with zero-cost deterministic pre-filter
ray cron add --name "ci-watch" --cron "*/15 * * * *" \
  --check-cmd 'test -f /tmp/alert.flag' \
  --prompt "Inspect /tmp/alert.flag and summarize next steps" \
  --target worker

# Periodic heartbeat sending a deterministic notification (zero LLM cost)
ray cron add --name "ping" --every 3600 \
  --check-cmd 'uptime' --require-output \
  --prompt "Hourly host status" --target notify

# One-shot reminder (auto-disables after firing)
ray cron add --name "release-note" --at "2026-12-20T09:00:00+08:00" \
  --prompt "Draft release checklist" --target foreground

# Authenticated webhook (returns a per-webhook token once at creation)
ray cron add --name "deploy-hook" --webhook \
  --prompt "Summarize incoming deployment event" --target worker

# File/directory/glob watcher (triggers only on content/size/mtime changes)
ray cron add --name "inbox-watch" --watch ~/notes/inbox \
  --prompt "Triage newly added notes" --target worker

# Manage schedules
ray cron list
ray cron show <id>
ray cron run <id> [--force] [--wait]
ray cron disable <id>
ray cron enable <id>
ray cron delete <id>
ray cron budget

# Send a direct proactive notification to the owner's paired DM
ray notify "Build finished cleanly."
ray notify "Custom target" --platform local --chat dm-1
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
`~/.ray-fh/budget.sqlite`. Owner foreground chats and manual `ray worker spawn` calls are **never** blocked.

Configure via env vars (or `assistant.json["autonomous_budget"]`):

```sh
export FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD=2.0   # default 2.0
export FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS=80     # default 80 (protects $0 local endpoints)
export FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS=30      # default 30 (protects $0 local endpoints)
```

When a cap trips, new autonomous LLM runs are recorded as `budget_exceeded` and at most one deduplicated daily
notice is sent to the owner DM. At `>= 85%` of any cap (`wind_down=true`), speculative idle exploration and
automatic light savoring pause while leaving headroom for remaining scheduled runs.

### Unlimited Autonomous Budget (`v0.2.0`)

Use explicit unlimited mode per axis or via top-level `"unlimited": true` in
`~/.ray-fh/assistant.json["autonomous_budget"]`. Accepted unlimited tokens across config, env vars, CLI, and
slash commands: `unlimited`, `none`, `off`, `inf`, `∞`, JSON `null`, and negative values (e.g. `-1`). `0`
preserves immediate blocking. Changes write atomically and take effect immediately without restarting the
daemon:

```sh
ray cron budget
ray cron budget --unlimited
ray cron budget --set-turns 200 --set-runs unlimited --set-cost unlimited
ray cron budget --reset-defaults
```

In gateway chats, use `/cron budget`, `/cron budget unlimited`, `/cron budget default` (alias `reset`), and
`/cron budget set [turns=<N|unlimited>] [runs=<N|unlimited>] [cost=<X|unlimited>]`.

---

## 9. Ideas Pool & Periodic Reflection

```sh
# Manage ideas (~/.ray-fh/ideas.sqlite)
ray ideas add "Automate weekly release digest" --tags release,ops --priority 2
ray ideas list --status active
ray ideas show <id>
ray ideas update <id> --status exploring --priority 1
ray ideas done <id>
ray ideas dismiss <id>

# Run or preview reflection tiers (light / daily / weekly)
ray reflect --tier light --dry-run
ray reflect --tier light
ray reflect --tier daily
ray reflect --tier weekly

# Install paused-by-default daily (22:00) & weekly (Sun 10:00) reflection cron presets
ray cron install-reflection

# Install turnkey living presets: idle-explore (30 min heartbeat w/ zero-cost check_cmd) + daily-reflection
ray cron install-living
ray cron install-living --enable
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
  `MEMORY.md`, `AUTOBIOGRAPHY.md`, `journal/`, `skills/`, `bin/`). Run `/veto` or `ray memory veto` to
  undo the latest commit cleanly.

---

## 11. Level 3 Code-Level RSI (`ray rsi`, Watchdog & `/veto-code`)

Ray（文鳐）includes a minimalist, stdlib-only Level 3 code-level self-improvement loop anchored at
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
ray rsi run "Add compact summary formatting helper with unit test" --wait
ray rsi run "Optimize parser" --mode confirm --eval-cmd "pytest -q tests/test_parser.py"
ray rsi list
ray rsi show <id>
ray rsi verify <id>
ray rsi promote <id>
ray rsi reject <id> --reason "Not needed"
ray rsi status
ray rsi veto --dry-run
ray rsi veto
```

In gateway chats, use `/rsi`, `/rsi run <hypothesis>`, `/rsi promote <id>`, `/rsi reject <id>`, `/rsi veto`,
or `/veto-code`.

---

## 12. Portable Home, Provenance Sharing, Growth Scorecard & Quiet Mode

Zero new SQLite databases — every command below reuses the existing stores and `assistant.json`:

```sh
# Initialize, export, import, or health-check assistant home (hot SQLite VACUUM INTO backups, zero secrets)
ray home init --json
ray home export ~/ray-backup.tar.gz --json
ray home import ~/ray-backup.tar.gz --home ~/.ray-fh-restored --json
ray home doctor --json

# 2-step fresh-machine migration:
#   1. Old machine: ray home export ~/ray-backup.tar.gz
#   2. New machine: curl -fsSL https://raw.githubusercontent.com/22-ai-00/ray/main/install.sh | bash -s -- --from-backup ~/ray-backup.tar.gz
#      (or: ray setup --from-backup ~/ray-backup.tar.gz)

# Combined environment + home + auth + daemon + gateway health report (redacted)
ray doctor --json

# Export/import skills and topics with provenance checksums & conflict guards (/veto reverts cleanly)
ray teach export ~/my-skills.tar.gz --skills self-config --topics my-topic --json
ray teach import ~/my-skills.tar.gz --json          # dry-run validation
ray teach import ~/my-skills.tar.gz --apply --json  # apply + Git snapshot

# Read-only growth scorecard (also `/learning [days]` and GET /api/assistant/learning)
ray learning --days 30 --json

# Queue a single-surface '顺口提' note or pause/widen proactive nudges (also `/quiet [hours|off]`)
ray proactive mention "Follow up on the weekly digest format"
ray notify "Low-urgency note" --mention
ray proactive quiet 24
```

