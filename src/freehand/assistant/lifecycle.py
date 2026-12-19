"""Lifecycle callbacks wiring assistant home Git snapshots, episodic memory, and rolling epoch."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.assistant import rolling


def prepare_first_context(session_dir: Path) -> list[str]:
    """Return [<assistant-context>...] once at session start for the canonical session only."""
    if not assistant_home.is_canonical_session(session_dir):
        return []
    home = assistant_home.AssistantHome()
    home.bootstrap()
    assistant_home.ensure_bin_on_path(home.bin_dir)
    return [home.context_block()]


def before_turn(controller: Any, *, now_ts: float | None = None) -> dict[str, Any] | None:
    """Trigger cross-day or threshold rolling epoch before a canonical turn starts (non-fatal)."""
    if not assistant_home.is_canonical_session(controller.dir):
        return None
    assistant_home.ensure_bin_on_path()
    if getattr(controller, "fresh", False) or not getattr(controller.agent, "items", None):
        return None
    try:
        ep_state = rolling.load_epoch_state(controller.dir)
        due, reason = rolling.should_rollover(controller.agent.items, ep_state, now_ts=now_ts)
        if not due:
            return None
        return rolling.rollover_controller(
            controller,
            force=False,
            reason=reason,
            now_ts=now_ts,
            allow_busy=True,
        )
    except Exception:  # noqa: BLE001  (memory/epoch bookkeeping must never abort a user turn)
        return None


def after_turn(
    controller: Any,
    *,
    status: str,
    summary: str = "",
    source: str = "",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Persist completed episode, auto-commit assistant home edits, and roll epoch when due."""
    is_canonical = assistant_home.is_canonical_session(controller.dir)
    is_gateway = source.startswith("gateway:") or assistant_home.is_gateway_session(controller.dir)
    if not (is_canonical or is_gateway):
        return {}
    if status not in ("replied", "done"):
        return {}

    result: dict[str, Any] = {}
    ep_source = source or ("canonical" if is_canonical else "gateway")
    turn_index: int | None = None

    try:
        ep = rolling.record_completed_turn(
            controller.dir,
            items=list(controller.agent.items),
            source=ep_source,
            timestamp=now_ts,
            fallback_assistant=summary,
        )
        if ep is not None:
            result["episode"] = ep
            turn_index = int(ep["turn_index"])
    except Exception:  # noqa: BLE001
        pass

    if is_canonical:
        try:
            commit_res = assistant_home.AssistantHome().commit_turn(
                session_id=controller.dir.name,
                turn_index=turn_index,
                reason="turn",
                timestamp=now_ts,
            )
            result["git"] = commit_res
        except Exception:  # noqa: BLE001
            pass

        try:
            ep_state = rolling.load_epoch_state(controller.dir)
            due, reason = rolling.should_rollover(controller.agent.items, ep_state, now_ts=now_ts)
            if due:
                if hasattr(controller, "emit") and hasattr(controller, "lock") and hasattr(controller, "mine"):
                    roll_res = rolling.rollover_controller(
                        controller,
                        force=False,
                        reason=reason,
                        now_ts=now_ts,
                        allow_busy=True,
                    )
                else:
                    roll_res = rolling.rollover_session(
                        controller.dir,
                        force=False,
                        reason=reason,
                        now_ts=now_ts,
                    )
                    if roll_res.get("rolled"):
                        new_items = roll_res.pop("items")
                        controller.agent.items = new_items
                        controller.agent.transcript_sha = roll_res["transcript_sha"]
                        controller.agent.saved_len = len(new_items)
                        controller.agent.saved_bytes = roll_res["transcript_bytes"]
                        controller.agent.edited_pending = True
                        controller.agent.meta["transcript_sha"] = roll_res["transcript_sha"]
                        controller.agent.meta["transcript_edit_pending"] = True
                        controller.agent.request_ends = []
                        controller.agent.context_est = None
                        controller.fresh = False
                result["rollover"] = roll_res
        except Exception:  # noqa: BLE001
            pass

    return result
