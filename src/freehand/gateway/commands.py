"""Built-in gateway slash commands handled directly in Python before the LLM."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.assistant import rolling
from freehand.gateway.types import InboundMessage

HELP_TEXT = (
    "Gateway commands (handled directly, no LLM call):\n"
    "- `/help` — show this command list\n"
    "- `/status` — daemon, session, model, memory, epoch, and gateway status\n"
    "- `/stop` — interrupt the active turn in this chat's session\n"
    "- `/model [name]` — show or switch the model for this session\n"
    "- `/new` — start a fresh session (rotates canonical session in DM)\n"
    "- `/veto [--dry-run]` — revert the most recent assistant-home Git snapshot\n"
    "- `/rollover [--keep N]` (alias `/compact`) — archive current epoch and roll transcript safely\n"
    "- `/bind <path|canonical>` — bind a group chat to a directory or the canonical session\n"
    "- `/unbind` — remove the group chat binding"
)


def _format_status(manager: Any, msg: InboundMessage) -> str:
    hub = manager.hub
    controller = manager.peek_controller(msg)
    summary = manager.summary()
    info = assistant_home.assistant_info(hub)
    mem = info.get("memory") or {}
    lines = [
        f"Daemon: {'persistent' if getattr(hub, 'persistent', False) else 'ephemeral'}",
        f"Adapters: {summary['connected']}/{summary['total']} connected",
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
        lines.append(f"Model: `{st.get('model') or '(unset)'}` ({st.get('provider')})")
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
        return HELP_TEXT
    if cmd == "/status":
        return _format_status(manager, msg)
    if cmd == "/veto":
        return _handle_veto(rest)
    if cmd in ("/rollover", "/compact"):
        return _handle_rollover(manager, msg, rest)
    if cmd == "/stop":
        controller = manager.peek_controller(msg)
        if controller is None or not controller.busy:
            return "Nothing is running in this session."
        controller.interrupt()
        return "Stop requested."
    if cmd == "/model":
        controller = manager.resolve_controller(msg, create=msg.is_dm)
        if controller is None:
            return "No session is bound to this chat yet. Send a message or run `/bind canonical` first."
        arg = rest
        if not arg:
            st = controller.state()
            return f"Current model: `{st.get('model') or '(unset)'}` ({st.get('provider')})"
        try:
            controller.configure("model", arg)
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
