"""Lifecycle callbacks wiring assistant home Git snapshots, auto-recall, savoring, and rolling epoch."""
from __future__ import annotations

import dataclasses
import os
import re
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import recall, rolling

DEFAULT_SAVORING_MIN_TURNS = 4
DEFAULT_SAVORING_IDLE_S = 600.0
_LEADING_CHANNEL_TAG_RE = re.compile(r"^\[channel:[^\n\]]+\]\s*")


@dataclasses.dataclass(frozen=True)
class SavoringConfig:
    enabled: bool = True
    min_turns: int = DEFAULT_SAVORING_MIN_TURNS
    idle_s: float = DEFAULT_SAVORING_IDLE_S


class _SavoringState:
    def __init__(self) -> None:
        self.turns = 0
        self.last_turn_ts = 0.0
        self.timer: threading.Timer | None = None
        self.running = False
        self.ctrl_ref: weakref.ReferenceType[Any] | None = None


_SAVORING_LOCK = threading.RLock()
_SAVORING_STATES: dict[str, _SavoringState] = {}


def _home_key(home_root: Path | None = None) -> tuple[Path, str]:
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    return root, str(root.resolve())


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    return default


def _parse_int(raw: Any, default: int, *, minimum: int = 1) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_float(raw: Any, default: float, *, minimum: float = 0.0) -> float:
    if isinstance(raw, bool):
        return default
    try:
        return max(minimum, float(raw))
    except (TypeError, ValueError):
        return default


def load_savoring_config(home_root: Path | None = None) -> SavoringConfig:
    """Resolve idle light savoring settings from assistant.json['savoring'] overridden by env vars."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    raw = data.get("savoring")
    enabled = True
    min_turns = DEFAULT_SAVORING_MIN_TURNS
    idle_s = DEFAULT_SAVORING_IDLE_S
    if isinstance(raw, bool):
        enabled = raw
    elif isinstance(raw, dict):
        enabled = _parse_bool(raw.get("enabled"), enabled)
        min_turns = _parse_int(raw.get("min_turns"), min_turns, minimum=1)
        idle_s = _parse_float(raw.get("idle_s"), idle_s, minimum=0.0)
    if "FREEHAND_SAVORING_ENABLED" in os.environ:
        enabled = _parse_bool(os.environ.get("FREEHAND_SAVORING_ENABLED"), enabled)
    if os.environ.get("FREEHAND_SAVORING_MIN_TURNS"):
        min_turns = _parse_int(os.environ.get("FREEHAND_SAVORING_MIN_TURNS"), min_turns, minimum=1)
    if os.environ.get("FREEHAND_SAVORING_IDLE_S"):
        idle_s = _parse_float(os.environ.get("FREEHAND_SAVORING_IDLE_S"), idle_s, minimum=0.0)
    return SavoringConfig(enabled=enabled, min_turns=min_turns, idle_s=idle_s)


def reset_savoring_state(home_root: Path | None = None) -> None:
    """Cancel any armed savoring timer and clear in-memory turn counters (useful in tests/shutdown)."""
    with _SAVORING_LOCK:
        if home_root is None:
            states = list(_SAVORING_STATES.values())
            _SAVORING_STATES.clear()
        else:
            _, key = _home_key(home_root)
            st = _SAVORING_STATES.pop(key, None)
            states = [st] if st is not None else []
        for st in states:
            if st.timer is not None:
                st.timer.cancel()
                st.timer = None


def _cancel_savoring_timer(home_root: Path | None = None, *, touch_ts: float | None = None) -> None:
    _, key = _home_key(home_root)
    with _SAVORING_LOCK:
        st = _SAVORING_STATES.get(key)
        if st is None:
            return
        if st.timer is not None:
            st.timer.cancel()
            st.timer = None
        if touch_ts is not None:
            st.last_turn_ts = float(touch_ts)


def _savoring_timer_cb(home_root: Path) -> None:
    maybe_trigger_savoring(home_root=home_root, sync=True)


def _record_savoring_turn(controller: Any, *, source: str, now_ts: float, episode: dict[str, Any] | None) -> None:
    if episode is None:
        return
    if source.startswith(("schedule:", "worker-handback", "secret-card:")):
        return
    root, key = _home_key()
    cfg = load_savoring_config(root)
    with _SAVORING_LOCK:
        st = _SAVORING_STATES.setdefault(key, _SavoringState())
        if st.timer is not None:
            st.timer.cancel()
            st.timer = None
        st.turns += 1
        st.last_turn_ts = float(now_ts)
        try:
            st.ctrl_ref = weakref.ref(controller)
        except TypeError:
            st.ctrl_ref = None
        if cfg.enabled and st.turns >= cfg.min_turns and not st.running:
            timer = threading.Timer(max(0.01, cfg.idle_s), _savoring_timer_cb, args=(root,))
            timer.daemon = True
            st.timer = timer
            timer.start()


def maybe_trigger_savoring(
    controller: Any = None,
    *,
    home_root: Path | None = None,
    now_ts: float | None = None,
    sync: bool = False,
) -> dict[str, Any]:
    """Run one background light reflection if enough substantive turns accumulated and session is idle."""
    root, key = _home_key(home_root)
    cfg = load_savoring_config(root)
    if not cfg.enabled:
        return {"triggered": False, "reason": "disabled"}
    now = time.time() if now_ts is None else float(now_ts)

    with _SAVORING_LOCK:
        st = _SAVORING_STATES.get(key)
        if st is None or st.turns < cfg.min_turns:
            return {"triggered": False, "reason": "below_min_turns"}
        if st.running:
            return {"triggered": False, "reason": "already_running"}
        if now - st.last_turn_ts < cfg.idle_s:
            return {"triggered": False, "reason": "not_idle"}
        ctrl = controller if controller is not None else (st.ctrl_ref() if st.ctrl_ref is not None else None)
        if ctrl is not None and (
            getattr(ctrl, "busy", False)
            or getattr(ctrl, "elsewhere", False)
            or getattr(ctrl, "closed", False)
        ):
            return {"triggered": False, "reason": "controller_busy"}
        bud = budget_mod.readonly_status(root / "budget.sqlite", now_ts=now)
        if bud.get("tripped") or bud.get("wind_down"):
            return {"triggered": False, "reason": "budget_wind_down"}
        if st.timer is not None:
            st.timer.cancel()
            st.timer = None
        st.turns = 0
        st.running = True

    def _run() -> dict[str, Any]:
        from freehand.assistant import reflection

        try:
            res = reflection.run_reflection("light", home_root=root, now_ts=now)
            return {"triggered": True, "result": res}
        except Exception as exc:  # noqa: BLE001
            return {"triggered": False, "reason": "error", "error": str(exc)}
        finally:
            with _SAVORING_LOCK:
                cur = _SAVORING_STATES.get(key)
                if cur is not None:
                    cur.running = False

    if sync:
        return _run()
    threading.Thread(target=_run, name="freehand-savor", daemon=True).start()
    return {"triggered": True, "async": True}


def prepare_first_context(session_dir: Path) -> list[str]:
    """Return [<assistant-context>...] once at session start for the canonical session only."""
    if not assistant_home.is_canonical_session(session_dir):
        return []
    home = assistant_home.AssistantHome()
    home.bootstrap()
    assistant_home.ensure_bin_on_path(home.bin_dir)
    return [home.context_block()]


def prepare_turn_recall(controller: Any, text: str, *, source: str = "") -> str:
    """Return compact <recalled-memory> for the current canonical incoming turn only (never throws)."""
    if not assistant_home.is_canonical_session(controller.dir):
        return ""
    if source.startswith(("schedule:", "worker-handback", "secret-card:")):
        return ""
    stripped = _LEADING_CHANNEL_TAG_RE.sub("", (text or "").lstrip())
    if not stripped or stripped.startswith(("[worker-handback]", "[secret-card-saved]", "[harness]", "/")):
        return ""
    try:
        items = getattr(controller.agent, "items", None) or []
        active_turns = len(rolling.split_turns(items)[0])
        return recall.build_recall_context(
            stripped,
            session_id=controller.dir.name,
            active_turns=active_turns,
            consume_mention=True,
        )
    except Exception:  # noqa: BLE001  (recall must never break a user turn)
        return ""


def before_turn(controller: Any, *, now_ts: float | None = None) -> dict[str, Any] | None:
    """Cancel pending savoring timer and trigger cross-day/threshold rolling epoch (non-fatal)."""
    if not assistant_home.is_canonical_session(controller.dir):
        return None
    _cancel_savoring_timer(touch_ts=time.time() if now_ts is None else float(now_ts))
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
    """Persist completed episode, auto-commit assistant home edits, arm savoring, and roll epoch when due."""
    is_canonical = assistant_home.is_canonical_session(controller.dir)
    is_gateway = source.startswith("gateway:") or assistant_home.is_gateway_session(controller.dir)
    if not (is_canonical or is_gateway):
        return {}
    if status not in ("replied", "done"):
        return {}

    result: dict[str, Any] = {}
    ep_source = source or ("canonical" if is_canonical else "gateway")
    turn_index: int | None = None
    ep: dict[str, Any] | None = None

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

        try:
            _record_savoring_turn(
                controller,
                source=ep_source,
                now_ts=time.time() if now_ts is None else float(now_ts),
                episode=ep,
            )
        except Exception:  # noqa: BLE001
            pass

    return result
