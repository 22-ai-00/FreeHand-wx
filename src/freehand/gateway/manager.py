"""GatewayManager: Hub-and-spoke router linking platform adapters to FreeHand Controllers."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import queue
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from freehand import session
from freehand.assistant import home as assistant_home
from freehand.assistant import i18n
from freehand.assistant import providers as asst_providers
from freehand.assistant import recall
from freehand.control import IMAGES_MAX, ControlError, Controller
from freehand.gateway import commands, triage
from freehand.gateway.adapters.dingtalk import DingTalkAdapter
from freehand.gateway.adapters.discord import DiscordAdapter
from freehand.gateway.adapters.email import EmailAdapter
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.adapters.slack import SlackAdapter
from freehand.gateway.adapters.telegram import TelegramAdapter
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.dedup import DedupCache
from freehand.gateway.feishu_card import (
    build_collapsible_process_panel,
    build_cot_timeline_markdown,
    build_live_process_markdown,
    build_live_progress_markdown,
    format_cot_card_title,
    format_live_status_markdown,
    format_turn_footer,
    sanitize_process_text,
)
from freehand.gateway.security import ChannelStore, resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

logger = logging.getLogger(__name__)

_EXTERNAL_PLATFORMS = ("feishu", "telegram", "discord", "slack", "dingtalk", "email")
KNOWN_PLATFORMS = ("local", *_EXTERNAL_PLATFORMS)

_IMAGE_REF_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_QUIET_PHRASE_RE = re.compile(
    r"(?i)(别打扰|少推送|不要推送|太频繁|别老发|少发点|quiet down|stop nudging|fewer notifications)"
)
PROGRESS_INTERVAL_S = 3.0
LIVE_CARDKIT_INTERVAL_S = 0.3
LIVE_PATCH_INTERVAL_S = 0.8
LIVE_INITIAL_DELAY_S = 1.5
_RETRY_NOTICE_MIN_INTERVAL_S = 15.0
_QUEUED_NOTICE_BUSY_S = 20.0
_QUEUED_NOTICE_INTERVAL_S = 15.0
_DEBOUNCE_PLATFORMS = frozenset({"feishu", "telegram", "slack", "discord", "dingtalk"})
_DEFAULT_DEBOUNCE_S = 1.2
_DEBOUNCE_MAX_TEXT_LEN = 200
_TRIAGE_MIN_BUSY_S = 4.0
_TRIAGE_STEER_ACK_MIN_S = 8.0
_GENERIC_URL_CREDS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+:[^/@\s]+@")
_PROACTIVE_SOURCES = ("worker-handback:", "schedule:", "reflection:", "secret-card:")
FEISHU_INBOUND_TAG = "[channel: feishu | secret-card: ray gateway secret-card]"


def _sanitize_retry_reason(raw: Any, *, limit: int = 100) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = _GENERIC_URL_CREDS_RE.sub(r"\1<redacted>@", text)
    return asst_providers.redact_error_text(cleaned, limit=limit)


def _resolve_failover_notice(ev: dict[str, Any]) -> str:
    info = ev.get("failover_info")
    if isinstance(info, dict):
        kind = str(info.get("kind") or "")
        primary = str(info.get("primary") or "")
        fallback = str(info.get("fallback") or "")
        if kind == "recovered" and primary:
            return i18n.format_recovery_notice(primary)
        if kind == "failover" and primary and fallback:
            return i18n.format_failover_notice(primary, fallback)
    return str(ev.get("failover_notice") or "").strip()


def _sanitize_filename(name: str) -> str:
    base = Path(name or "attachment").name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    return cleaned[:100] or "attachment"


def _extract_controller_images(controller: Controller | None, text: str) -> list[Attachment]:
    if controller is None:
        return []
    found: list[Attachment] = []
    seen: set[str] = set()
    for match in _IMAGE_REF_RE.finditer(text or ""):
        raw_path = match.group(2).strip()
        if raw_path.startswith(("http://", "https://", "data:")) or raw_path in seen:
            continue
        seen.add(raw_path)
        try:
            data, mime = controller.image_file(raw_path)
            found.append(
                Attachment(kind="image", name=Path(raw_path).name or "image.png", mime=mime, data=data,
                           size=len(data))
            )
        except Exception:  # noqa: BLE001
            continue
        if len(found) >= 4:
            break
    return found


def _call_adapter_maybe_async(adapter: PlatformAdapter, fn: Any, *args: Any, **kwargs: Any) -> Any:
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        runner = getattr(adapter, "run_async", None)
        if callable(runner):
            return runner(result)
        return asyncio.run(result)
    return result


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _finalize_accepts_attachments(fn: Any) -> bool:
    return _accepts_kwarg(fn, "attachments")


def _extract_step_summary(ev: dict[str, Any]) -> str:
    args = ev.get("args")
    if not isinstance(args, dict):
        return ""
    raw = str(args.get("description") or args.get("command") or "").strip()
    if not raw:
        return ""
    return sanitize_process_text(raw.splitlines()[0], limit=100)


def _extract_tool_output_summary(raw_output: Any, *, limit: int = 160) -> str:
    text = str(raw_output or "")
    if not text:
        return ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and (
            line.startswith("[exit ") or line.startswith("[timeout") or line.startswith("[signal")
        ):
            continue
        cleaned = sanitize_process_text(line, limit=limit)
        if cleaned:
            return cleaned
    return ""


class _DeliveryStream:
    """Consumes one Controller's event stream on a background thread without blocking emit()."""

    def __init__(
        self,
        manager: GatewayManager,
        key: tuple[str, str, str],
        controller: Controller,
        adapter: PlatformAdapter,
        chat_id: str,
        reply_to: str | None,
        progress_interval_s: float = PROGRESS_INTERVAL_S,
    ) -> None:
        self.manager = manager
        self.key = key
        self.controller = controller
        self.adapter = adapter
        self.chat_id = chat_id
        self.reply_to = reply_to
        self.progress_interval_s = progress_interval_s
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.started_at: float = time.monotonic()
        self._retrying: bool = False
        self._last_retry_notice_at: float = 0.0
        self._last_queued_notice_at: float = 0.0
        self._notice_lock = threading.Lock()
        self._thinking_emoji: str = str(getattr(adapter, "thinking_emoji", "THINKING") or "THINKING")
        self._thinking_reactions: list[tuple[str, str]] = []
        self._active_turn_token: str = uuid.uuid4().hex[:12]
        self._progress_id: str | None = None
        self._progress_ids: list[str] = []
        self._closed = False

    @property
    def active_turn_token(self) -> str:
        with self._notice_lock:
            return self._active_turn_token

    @property
    def is_retrying(self) -> bool:
        return self._retrying

    def track_thinking_reaction(self, message_id: str, reaction_id: str = "") -> None:
        clean_mid = str(message_id or "").strip()
        if not clean_mid:
            return
        clean_rid = str(reaction_id or "").strip()
        with self._notice_lock:
            for idx, (mid, rid) in enumerate(self._thinking_reactions):
                if mid == clean_mid:
                    if clean_rid and not rid:
                        self._thinking_reactions[idx] = (clean_mid, clean_rid)
                    return
            self._thinking_reactions.append((clean_mid, clean_rid))

    def _react_thinking(self, message_id: str) -> None:
        clean_mid = str(message_id or "").strip()
        if not clean_mid:
            return
        with self._notice_lock:
            if any(mid == clean_mid for mid, _rid in self._thinking_reactions):
                return
        try:
            ok = self.adapter.react(self.chat_id, clean_mid, self._thinking_emoji)
            if ok:
                rid_fn = getattr(self.adapter, "last_reaction_id", None)
                rid = str(rid_fn(clean_mid, self._thinking_emoji) or "") if callable(rid_fn) else ""
                self.track_thinking_reaction(clean_mid, rid)
        except Exception:  # noqa: BLE001
            pass

    def _clear_thinking_reactions(self) -> None:
        with self._notice_lock:
            pending = list(self._thinking_reactions)
            self._thinking_reactions.clear()
        for mid, rid in pending:
            try:
                self.adapter.unreact(self.chat_id, mid, self._thinking_emoji, rid)
            except Exception:  # noqa: BLE001
                pass

    def claim_queued_notice(self, now: float | None = None, *, interval_s: float = _QUEUED_NOTICE_INTERVAL_S) -> bool:
        ts = time.monotonic() if now is None else float(now)
        with self._notice_lock:
            if self._last_queued_notice_at == 0.0 or (ts - self._last_queued_notice_at) >= interval_s:
                self._last_queued_notice_at = ts
                return True
            return False

    def _update_progress(self, progress_text: str) -> None:
        if self.adapter.supports_edit and self._progress_id:
            try:
                if not self.adapter.edit(self.chat_id, self._progress_id, progress_text):
                    self._progress_id = self._safe_send(
                        OutboundMessage(chat_id=self.chat_id, text=progress_text, progress=True)
                    )
                    if self._progress_id and self._progress_id not in self._progress_ids:
                        self._progress_ids.append(self._progress_id)
            except Exception:  # noqa: BLE001
                pass
        else:
            self._progress_id = self._safe_send(
                OutboundMessage(chat_id=self.chat_id, text=progress_text, progress=True)
            )
            if self._progress_id and self._progress_id not in self._progress_ids:
                self._progress_ids.append(self._progress_id)

    def _clear_progress(self) -> None:
        for pid in self._progress_ids:
            try:
                self.adapter.delete(self.chat_id, pid)
            except Exception:  # noqa: BLE001
                pass
        self._progress_ids.clear()
        self._progress_id = None

    def start(self) -> None:
        with self.controller.lock:
            self.controller.listeners.append(self.inbox.put)
        self.thread = threading.Thread(
            target=self._run,
            name=f"freehand-gw-deliver-{self.adapter.platform}",
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        self._closed = True
        with self.controller.lock:
            if self.inbox.put in self.controller.listeners:
                self.controller.listeners.remove(self.inbox.put)
        self.inbox.put(None)

    def _safe_send(self, msg: OutboundMessage) -> str | None:
        try:
            return self.adapter.send(msg)
        except Exception:  # noqa: BLE001
            return None

    def _extract_images(self, text: str) -> list[Attachment]:
        return _extract_controller_images(self.controller, text)

    def _run(self) -> None:
        live_card = bool(getattr(self.adapter, "supports_live_turn_card", False))
        step_text = ""
        last_text = ""
        last_progress_at = 0.0
        reacted_thinking = False
        in_handback = False
        foreign_turn = False
        turn_card_handle: dict[str, Any] | None = None
        turn_card_create_failed = False
        tool_steps: list[dict[str, Any]] = []
        timeline_blocks: list[dict[str, Any]] = []
        last_captured_note = ""
        has_produced_text = False
        turn_display_mode: str | None = None
        reasoning_chunks: list[str] = []
        reasoning_chars = 0
        retry_notes: list[str] = []
        active_retry_text = ""
        live_phase = "thinking"
        last_live_update_at = 0.0
        live_dirty = False
        model_call_seen_at = 0.0

        def _is_foreign_origin(ev: dict[str, Any]) -> bool:
            origin = ev.get("origin")
            if not isinstance(origin, dict):
                return False
            plat = str(origin.get("platform") or "").strip()
            cid = str(origin.get("chat_id") or "").strip()
            if not plat and not cid:
                return False
            if plat and plat != self.adapter.platform:
                return True
            if cid and cid != self.chat_id:
                return True
            return False

        if getattr(self.controller, "busy", False):
            active_orig_fn = getattr(self.controller, "active_origin", None)
            if callable(active_orig_fn):
                cur_orig = active_orig_fn()
                if isinstance(cur_orig, dict) and _is_foreign_origin({"origin": cur_orig}):
                    foreign_turn = True

        def _turn_mode() -> str:
            nonlocal turn_display_mode
            if turn_display_mode is None:
                turn_display_mode = assistant_home.get_display_mode()
            return turn_display_mode

        def _append_timeline_step(step_dict: dict[str, Any]) -> None:
            if timeline_blocks and timeline_blocks[-1].get("kind") == "tool_group":
                timeline_blocks[-1]["steps"].append(step_dict)
            else:
                timeline_blocks.append({"kind": "tool_group", "steps": [step_dict]})

        def _reset_turn_state() -> None:
            nonlocal step_text, last_text, last_progress_at, reacted_thinking
            nonlocal turn_card_handle, turn_card_create_failed, reasoning_chars
            nonlocal last_captured_note, has_produced_text, turn_display_mode
            nonlocal active_retry_text, live_phase, last_live_update_at, live_dirty, model_call_seen_at
            step_text = ""
            last_text = ""
            last_progress_at = 0.0
            reacted_thinking = False
            turn_card_handle = None
            turn_card_create_failed = False
            tool_steps.clear()
            timeline_blocks.clear()
            last_captured_note = ""
            has_produced_text = False
            turn_display_mode = None
            reasoning_chunks.clear()
            reasoning_chars = 0
            retry_notes.clear()
            active_retry_text = ""
            live_phase = "thinking"
            last_live_update_at = 0.0
            live_dirty = False
            model_call_seen_at = 0.0
            self._last_retry_notice_at = 0.0
            with self._notice_lock:
                self._last_queued_notice_at = 0.0
                self._active_turn_token = uuid.uuid4().hex[:12]
            self.started_at = time.monotonic()

        def _render_live_md(now_ts: float) -> str:
            return build_live_progress_markdown(
                phase=live_phase,
                tool_steps=tool_steps,
                reasoning_text="".join(reasoning_chunks),
                answer_text=step_text,
                retry_text=active_retry_text,
                elapsed_s=max(0.0, now_ts - self.started_at),
                lang=i18n.resolve_language(),
            )

        def _flush_live_card(*, force: bool = False) -> None:
            nonlocal turn_card_handle, turn_card_create_failed, last_live_update_at, live_dirty
            if not live_card or in_handback:
                return
            now_ts = time.monotonic()
            eff_lang = i18n.resolve_language()
            mode = _turn_mode()
            is_cot = mode == "cot"
            stop_value = {
                "ray_action": "stop_turn",
                "chat_id": self.chat_id,
                "turn_token": self.active_turn_token,
            }
            if is_cot:
                process_md = build_cot_timeline_markdown(
                    timeline_blocks,
                    retry_notes=retry_notes,
                    lang=eff_lang,
                )
                status_md = ""
                initial_md = process_md
            else:
                running_tool = next(
                    (str(st.get("name") or "") for st in reversed(tool_steps) if st.get("status") == "running"),
                    "",
                )
                status_md = format_live_status_markdown(
                    tool_count=len(tool_steps),
                    running_tool=running_tool,
                    retry_text=active_retry_text,
                    lang=eff_lang,
                )
                process_md = build_live_process_markdown(
                    tool_steps=tool_steps,
                    reasoning_text="".join(reasoning_chunks),
                    retry_notes=retry_notes,
                    lang=eff_lang,
                )
                initial_md = _render_live_md(now_ts)
            if turn_card_handle is None:
                if turn_card_create_failed:
                    return
                create_kwargs: dict[str, Any] = {
                    "reply_to": self.reply_to or "",
                    "summary": (
                        format_cot_card_title(status="running", lang=eff_lang)
                        if is_cot
                        else (step_text or status_md)
                    ),
                }
                if _accepts_kwarg(self.adapter.create_turn_card, "card_style"):
                    create_kwargs["card_style"] = "cot" if is_cot else "live"
                if not is_cot and _accepts_kwarg(self.adapter.create_turn_card, "status_md"):
                    create_kwargs["status_md"] = status_md
                if _accepts_kwarg(self.adapter.create_turn_card, "process_md"):
                    create_kwargs["process_md"] = process_md
                if not is_cot and _accepts_kwarg(self.adapter.create_turn_card, "answer_md"):
                    create_kwargs["answer_md"] = step_text
                if _accepts_kwarg(self.adapter.create_turn_card, "stop_value"):
                    create_kwargs["stop_value"] = stop_value
                if _accepts_kwarg(self.adapter.create_turn_card, "lang"):
                    create_kwargs["lang"] = eff_lang
                try:
                    handle = _call_adapter_maybe_async(
                        self.adapter,
                        self.adapter.create_turn_card,
                        self.chat_id,
                        initial_md,
                        **create_kwargs,
                    )
                except Exception:  # noqa: BLE001
                    handle = None
                if isinstance(handle, dict) and handle.get("message_id"):
                    turn_card_handle = handle
                    last_live_update_at = now_ts
                    live_dirty = False
                else:
                    turn_card_create_failed = True
                return
            if not live_dirty and not force:
                return
            interval = (
                LIVE_CARDKIT_INTERVAL_S
                if turn_card_handle.get("mode") == "cardkit"
                else LIVE_PATCH_INTERVAL_S
            )
            if not force and (now_ts - last_live_update_at) < interval:
                return
            upd_kwargs: dict[str, Any] = {}
            if is_cot:
                if _accepts_kwarg(self.adapter.update_turn_card, "process_md"):
                    upd_kwargs["process_md"] = process_md
                upd_live_md = process_md
            else:
                if _accepts_kwarg(self.adapter.update_turn_card, "status_md"):
                    upd_kwargs["status_md"] = status_md
                if _accepts_kwarg(self.adapter.update_turn_card, "process_md"):
                    upd_kwargs["process_md"] = process_md
                if _accepts_kwarg(self.adapter.update_turn_card, "answer_md"):
                    upd_kwargs["answer_md"] = step_text
                upd_live_md = _render_live_md(now_ts)
            try:
                _call_adapter_maybe_async(
                    self.adapter,
                    self.adapter.update_turn_card,
                    turn_card_handle,
                    upd_live_md,
                    **upd_kwargs,
                )
            except Exception:  # noqa: BLE001
                pass
            last_live_update_at = now_ts
            live_dirty = False

        try:
            while not self._closed:
                wait_s = 0.25 if live_card else 1.0
                try:
                    ev = self.inbox.get(timeout=wait_s)
                except queue.Empty:
                    if live_card and not in_handback and not foreign_turn:
                        now_idle = time.monotonic()
                        if turn_card_handle is not None and live_dirty:
                            _flush_live_card()
                        elif (
                            turn_card_handle is None
                            and not turn_card_create_failed
                            and model_call_seen_at > 0.0
                            and (now_idle - model_call_seen_at) >= LIVE_INITIAL_DELAY_S
                            and (_turn_mode() != "cot" or not has_produced_text)
                        ):
                            _flush_live_card(force=True)
                    if not self.controller.busy and self.inbox.empty():
                        break
                    continue
                if ev is None:
                    break
                kind = ev.get("type")
                ev_source = str(ev.get("source") or "")
                is_foreign = _is_foreign_origin(ev)
                if kind == "user":
                    if is_foreign:
                        if not ev.get("queued"):
                            foreign_turn = True
                        continue
                    if ev_source.startswith(_PROACTIVE_SOURCES):
                        foreign_turn = False
                        in_handback = True
                        self._progress_id = None
                        self._progress_ids.clear()
                        _reset_turn_state()
                    elif not ev.get("queued"):
                        foreign_turn = False
                        in_handback = False
                        self.started_at = time.monotonic()
                        self._retrying = False
                        self._last_retry_notice_at = 0.0
                        if live_card:
                            _reset_turn_state()
                elif kind == "steered_note":
                    if is_foreign or foreign_turn or in_handback or not live_card:
                        continue
                    raw_note = str(ev.get("text") or "").strip()
                    if raw_note:
                        note_txt = sanitize_process_text(triage.format_steered_note(raw_note), limit=240)
                        if note_txt:
                            timeline_blocks.append({"kind": "note", "text": note_txt})
                            live_dirty = True
                            if _turn_mode() == "cot" or turn_card_handle is not None:
                                _flush_live_card(force=True)
                elif kind == "model_call":
                    if is_foreign or foreign_turn or in_handback:
                        continue
                    if step_text.strip():
                        last_text = step_text
                    step_text = ""
                    last_captured_note = ""
                    if live_card:
                        live_phase = "thinking"
                        if model_call_seen_at == 0.0:
                            model_call_seen_at = time.monotonic()
                    if not reacted_thinking and self.reply_to:
                        reacted_thinking = True
                        self._react_thinking(self.reply_to)
                elif kind in ("reasoning", "thinking", "thinking_delta", "thought"):
                    if is_foreign or foreign_turn or in_handback or not live_card:
                        continue
                    self._retrying = False
                    active_retry_text = ""
                    delta = str(ev.get("delta") if ev.get("delta") is not None else (ev.get("text") or ""))
                    if delta:
                        reasoning_chunks.append(delta)
                        reasoning_chars += len(delta)
                        while reasoning_chars > 4000 and len(reasoning_chunks) > 1:
                            reasoning_chars -= len(reasoning_chunks.pop(0))
                        if timeline_blocks and timeline_blocks[-1].get("kind") == "reasoning":
                            cur_txt = str(timeline_blocks[-1].get("text") or "")
                            if len(cur_txt) < 16000:
                                timeline_blocks[-1]["text"] = (cur_txt + delta)[:16000]
                        else:
                            timeline_blocks.append({"kind": "reasoning", "text": delta[:16000]})
                        live_phase = "thinking"
                        live_dirty = True
                        _flush_live_card(force=(turn_card_handle is None))
                elif kind in ("text", "text_delta"):
                    if is_foreign or foreign_turn:
                        continue
                    self._retrying = False
                    if not in_handback:
                        delta = str(ev.get("delta") if ev.get("delta") is not None else (ev.get("text") or ""))
                        step_text += delta
                        if delta:
                            has_produced_text = True
                        if live_card and delta and _turn_mode() != "cot":
                            active_retry_text = ""
                            live_phase = "writing"
                            live_dirty = True
                            _flush_live_card(force=(turn_card_handle is None))
                elif kind == "retry":
                    if is_foreign or foreign_turn or in_handback:
                        continue
                    self._retrying = True
                    try:
                        attempt = max(1, int(ev.get("attempt") or 1))
                    except (TypeError, ValueError):
                        attempt = 1
                    waiting_for_net = bool(ev.get("waiting_for_network"))
                    raw_delay = ev.get("delay_s")
                    if raw_delay is None:
                        raw_delay = ev.get("wait_s")
                    try:
                        delay_s = float(raw_delay or 0.0)
                    except (TypeError, ValueError):
                        delay_s = 0.0
                    clean_reason = _sanitize_retry_reason(
                        ev.get("reason") or ev.get("error") or ev.get("detail") or "",
                        limit=100,
                    )
                    should_show = attempt >= 2 or waiting_for_net or delay_s >= 4.0
                    now = time.monotonic()
                    retry_interval = max(self.progress_interval_s, _RETRY_NOTICE_MIN_INTERVAL_S)
                    if should_show and (
                        self._last_retry_notice_at == 0.0 or now - self._last_retry_notice_at >= retry_interval
                    ):
                        self._last_retry_notice_at = now
                        last_progress_at = now
                        reason_zh = f"：{clean_reason}" if clean_reason else ""
                        reason_en = f": {clean_reason}" if clean_reason else ""
                        if live_card:
                            progress_text = i18n.tr(
                                f"⏳ 模型连接重试中（第 {attempt} 次{reason_zh}），可点击停止或发 /stop",
                                f"⏳ Retrying model connection (attempt {attempt}{reason_en}); click Stop or send /stop",
                            )
                            active_retry_text = progress_text
                            if len(retry_notes) < 10:
                                retry_notes.append(progress_text)
                            live_phase = "retrying"
                            live_dirty = True
                            _flush_live_card(force=True)
                        else:
                            progress_text = i18n.tr(
                                f"⏳ 模型连接重试中（第 {attempt} 次{reason_zh}），如需取消可发送 /stop。",
                                f"⏳ Retrying model connection (attempt {attempt}{reason_en}). Send /stop to cancel.",
                            )
                            self._update_progress(progress_text)
                elif kind == "transport_fallback":
                    if is_foreign or foreign_turn or in_handback:
                        continue
                    now = time.monotonic()
                    fb_interval = max(self.progress_interval_s, _RETRY_NOTICE_MIN_INTERVAL_S)
                    if self._last_retry_notice_at == 0.0 or now - self._last_retry_notice_at >= fb_interval:
                        self._last_retry_notice_at = now
                        last_progress_at = now
                        fb_text = i18n.tr(
                            "⏳ 连接方式已自动切换，继续尝试中…",
                            "⏳ Switching transport and retrying…",
                        )
                        if live_card:
                            active_retry_text = fb_text
                            if len(retry_notes) < 10:
                                retry_notes.append(fb_text)
                            live_phase = "retrying"
                            live_dirty = True
                            _flush_live_card(force=True)
                        else:
                            self._update_progress(fb_text)
                elif kind == "retry_end":
                    if is_foreign or foreign_turn:
                        continue
                    self._retrying = False
                    if live_card:
                        active_retry_text = ""
                        live_dirty = True
                elif kind in ("tool_start", "tool_end"):
                    if is_foreign or foreign_turn:
                        continue
                    if kind == "tool_start":
                        self._retrying = False
                    if in_handback:
                        continue
                    now = time.monotonic()
                    name = str(ev.get("name") or "tool")
                    if live_card:
                        active_retry_text = ""
                        if kind == "tool_start":
                            if step_text.strip():
                                note_txt = sanitize_process_text(step_text, limit=400)
                                if note_txt and note_txt != last_captured_note:
                                    timeline_blocks.append({"kind": "note", "text": note_txt})
                                    last_captured_note = note_txt
                            step_entry: dict[str, Any] = {
                                "name": name,
                                "summary": _extract_step_summary(ev),
                                "status": "running",
                                "_started_at": now,
                            }
                            tool_steps.append(step_entry)
                            _append_timeline_step(step_entry)
                            live_phase = "tool"
                            live_dirty = True
                            _flush_live_card(force=(turn_card_handle is None or len(tool_steps) == 1))
                        else:
                            ok_flag = ev.get("ok", True) is not False
                            raw_exit = ev.get("status")
                            if raw_exit is None or raw_exit == "":
                                raw_exit = ev.get("exit_code")
                            out_summary = _extract_tool_output_summary(
                                ev.get("output") if ev.get("output") is not None else ev.get("result")
                            )
                            target_step = None
                            for st in reversed(tool_steps):
                                if st.get("status") == "running" and st.get("name") == name:
                                    target_step = st
                                    break
                            if target_step is None:
                                for st in reversed(tool_steps):
                                    if st.get("status") == "running":
                                        target_step = st
                                        break
                            if target_step is not None:
                                started_ts = float(target_step.pop("_started_at", now))
                                target_step["status"] = "done" if ok_flag else "error"
                                target_step["elapsed_ms"] = max(0, int((now - started_ts) * 1000))
                                if raw_exit is not None:
                                    target_step["exit_status"] = raw_exit
                                if out_summary:
                                    target_step["output_summary"] = out_summary
                            else:
                                new_step: dict[str, Any] = {
                                    "name": name,
                                    "summary": "",
                                    "status": "done" if ok_flag else "error",
                                }
                                if raw_exit is not None:
                                    new_step["exit_status"] = raw_exit
                                if out_summary:
                                    new_step["output_summary"] = out_summary
                                tool_steps.append(new_step)
                                _append_timeline_step(new_step)
                            live_phase = "thinking"
                            live_dirty = True
                            _flush_live_card()
                    elif now - last_progress_at >= self.progress_interval_s:
                        last_progress_at = now
                        label = (
                            i18n.tr("正在运行", "Running")
                            if kind == "tool_start"
                            else i18n.tr("已完成", "Finished")
                        )
                        progress_text = f"{label} `{name}`…"
                        if kind == "tool_start" and isinstance(ev.get("args"), dict):
                            desc = str(ev["args"].get("description") or ev["args"].get("command") or "").strip()
                            if desc:
                                progress_text = f"{label} `{name}`: {desc.splitlines()[0][:100]}"
                        self._update_progress(progress_text)
                elif kind == "turn_end":
                    if is_foreign or foreign_turn:
                        foreign_turn = False
                        continue
                    self._retrying = False
                    if in_handback or ev_source.startswith(_PROACTIVE_SOURCES):
                        # Proactive sources deliver their own replies to avoid duplicate messages.
                        in_handback = False
                        self._progress_id = None
                        self._progress_ids.clear()
                        _reset_turn_state()
                        continue
                    final = step_text.strip() or last_text.strip()
                    status = str(ev.get("status") or "")
                    summary = str(ev.get("summary") or "").strip()
                    if status in ("interrupted", "aborted", "stopped", "cancelled"):
                        if final:
                            stopped_tag = i18n.tr("[已停止]", "[Stopped]")
                            body = f"{final}\n\n{stopped_tag}"
                        elif live_card:
                            body = i18n.tr("已停止。", "Stopped.")
                        else:
                            body = i18n.tr("[已停止]", "[Stopped]")
                    elif status == "error":
                        body = (
                            i18n.tr(f"错误：{summary}", f"Error: {summary}")
                            if summary
                            else (final or i18n.tr("本轮执行失败。", "Turn failed."))
                        )
                    else:
                        body = final or summary or i18n.tr("（已完成）", "(done)")
                    notice = _resolve_failover_notice(ev)
                    if notice and status in ("replied", "done"):
                        body = f"{notice}\n\n{body}" if body else notice
                    attachments = self._extract_images(body)
                    if live_card:
                        end_now = time.monotonic()
                        for st in tool_steps:
                            if st.get("status") == "running":
                                started_ts = float(st.pop("_started_at", end_now))
                                st["status"] = "error" if status == "error" else "done"
                                st["elapsed_ms"] = max(0, int((end_now - started_ts) * 1000))
                        raw_elapsed = ev.get("elapsed_s")
                        try:
                            elapsed_s = float(raw_elapsed) if raw_elapsed else max(0.0, end_now - self.started_at)
                        except (TypeError, ValueError):
                            elapsed_s = max(0.0, end_now - self.started_at)
                        eff_lang = i18n.resolve_language()
                        display_mode = _turn_mode()
                        if display_mode == "cot":
                            if turn_card_handle is not None:
                                cot_timeline_md = build_cot_timeline_markdown(
                                    timeline_blocks,
                                    retry_notes=retry_notes,
                                    lang=eff_lang,
                                )
                                cot_title = format_cot_card_title(
                                    status=status,
                                    tool_count=len(tool_steps),
                                    elapsed_s=elapsed_s,
                                    lang=eff_lang,
                                )
                                try:
                                    _call_adapter_maybe_async(
                                        self.adapter,
                                        self.adapter.finalize_cot_card,
                                        turn_card_handle,
                                        title=cot_title,
                                        process_md=cot_timeline_md,
                                        lang=eff_lang,
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                            is_aborted = status in ("interrupted", "aborted", "stopped", "cancelled")
                            if not (is_aborted and not final and turn_card_handle is not None):
                                self._safe_send(
                                    OutboundMessage(
                                        chat_id=self.chat_id,
                                        text=body,
                                        attachments=attachments,
                                        reply_to=self.reply_to,
                                    )
                                )
                            self._clear_thinking_reactions()
                        else:
                            if display_mode == "verbose":
                                reasoning_full = "".join(reasoning_chunks).strip()
                                panel = (
                                    build_collapsible_process_panel(
                                        tool_steps,
                                        reasoning_text=reasoning_full,
                                        elapsed_s=elapsed_s,
                                        lang=eff_lang,
                                        retries=retry_notes,
                                    )
                                    if (tool_steps or reasoning_full or retry_notes)
                                    else None
                                )
                                cfg = getattr(getattr(self.controller, "agent", None), "cfg", None)
                                model_name = str(cfg.get("model") or "").strip() if isinstance(cfg, dict) else ""
                                footer_text = format_turn_footer(
                                    status=status,
                                    elapsed_s=elapsed_s,
                                    model=model_name,
                                    lang=eff_lang,
                                )
                            else:
                                panel = None
                                footer_text = ""
                            fin_kwargs: dict[str, Any] = {
                                "answer_md": body,
                                "process_panel": panel,
                                "footer_text": footer_text,
                                "chat_id": self.chat_id,
                                "reply_to": self.reply_to or "",
                            }
                            if _finalize_accepts_attachments(self.adapter.finalize_turn_card):
                                fin_kwargs["attachments"] = attachments
                            try:
                                _call_adapter_maybe_async(
                                    self.adapter,
                                    self.adapter.finalize_turn_card,
                                    turn_card_handle,
                                    **fin_kwargs,
                                )
                            except Exception:  # noqa: BLE001
                                self._safe_send(
                                    OutboundMessage(
                                        chat_id=self.chat_id,
                                        text=body,
                                        attachments=attachments,
                                        reply_to=self.reply_to,
                                    )
                                )
                            self._clear_thinking_reactions()
                    else:
                        self._safe_send(
                            OutboundMessage(
                                chat_id=self.chat_id,
                                text=body,
                                attachments=attachments,
                                reply_to=self.reply_to,
                            )
                        )
                        self._clear_progress()
                        self._clear_thinking_reactions()
                    if self.reply_to and status in ("replied", "done"):
                        try:
                            self.adapter.react(self.chat_id, self.reply_to, "OK")
                        except Exception:  # noqa: BLE001
                            pass
                    if isinstance(self.adapter, LocalAdapter):
                        self.adapter.notify_done(self.chat_id)
                    _reset_turn_state()
                elif kind == "idle":
                    self._retrying = False
                    if self.controller.busy or not self.inbox.empty():
                        continue
                    break
        finally:
            self._retrying = False
            self._clear_thinking_reactions()
            with self.controller.lock:
                if self.inbox.put in self.controller.listeners:
                    self.controller.listeners.remove(self.inbox.put)
            self.manager._drop_delivery(self.key, self)
            if isinstance(self.adapter, LocalAdapter):
                self.adapter.notify_done(self.chat_id)


class GatewayManager:
    """Connects configured PlatformAdapters to the Hub's live Controllers with hardcoded owner gating."""

    def __init__(
        self,
        hub: Any,
        *,
        store: ChannelStore | None = None,
        dedup: DedupCache | None = None,
        adapters: dict[str, PlatformAdapter] | None = None,
        progress_interval_s: float = PROGRESS_INTERVAL_S,
        debounce_s: float | None = None,
        busy_triage: bool | None = None,
        triage_fn: Callable[..., dict[str, str] | None] | None = None,
    ) -> None:
        self.hub = hub
        self.store = store or ChannelStore()
        self.dedup = dedup or DedupCache()
        self.progress_interval_s = progress_interval_s
        self._explicit_debounce_s = debounce_s
        self._explicit_busy_triage = busy_triage
        self._triage_fn = triage_fn
        self.adapters: dict[str, PlatformAdapter] = dict(adapters) if adapters is not None else {}
        self._explicit_adapters = adapters is not None
        self._lock = threading.RLock()
        self._burst_lock = threading.RLock()
        self._burst_pending: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._burst_gen = 0
        self._deliveries: dict[tuple[str, str, str], _DeliveryStream] = {}
        self._managed_specs: dict[str, str] = {}
        self._peer_bot_turns: dict[str, list[float]] = {}
        self.started = False
        self._closed = False

    @property
    def _running(self) -> bool:
        return self.started

    @staticmethod
    def _read_gateway_prefs() -> dict[str, Any]:
        try:
            data = assistant_home._read_json(assistant_home._resolve_home_path() / "assistant.json")
        except Exception:  # noqa: BLE001
            return {}
        gw = data.get("gateway")
        return gw if isinstance(gw, dict) else {}

    def _resolve_debounce_s(self, platform: str) -> float:
        if platform not in _DEBOUNCE_PLATFORMS:
            return 0.0
        if self._explicit_debounce_s is not None:
            try:
                val = float(self._explicit_debounce_s)
                return max(0.0, val) if math.isfinite(val) else 0.0
            except (TypeError, ValueError):
                return 0.0
        env_raw = os.environ.get("FREEHAND_GATEWAY_DEBOUNCE_S")
        if env_raw is not None and env_raw.strip():
            try:
                val = float(env_raw.strip())
                if math.isfinite(val):
                    return max(0.0, val)
            except ValueError:
                pass
        prefs = self._read_gateway_prefs()
        if "debounce_s" in prefs and prefs["debounce_s"] is not None:
            try:
                val = float(prefs["debounce_s"])
                if math.isfinite(val):
                    return max(0.0, val)
            except (TypeError, ValueError):
                pass
        return _DEFAULT_DEBOUNCE_S if (self._running and not self._explicit_adapters) else 0.0

    def _resolve_busy_triage(self) -> bool:
        if self._explicit_busy_triage is not None:
            return bool(self._explicit_busy_triage)
        env_raw = os.environ.get("FREEHAND_GATEWAY_BUSY_TRIAGE")
        if env_raw is not None and env_raw.strip():
            low = env_raw.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
        prefs = self._read_gateway_prefs()
        if isinstance(prefs.get("busy_triage"), bool):
            return prefs["busy_triage"]
        if isinstance(prefs.get("busy_triage"), str):
            low = prefs["busy_triage"].strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
        return True

    def _cancel_burst(self, burst_key: tuple[str, str, str]) -> dict[str, Any] | None:
        with self._burst_lock:
            entry = self._burst_pending.pop(burst_key, None)
            if entry is not None:
                timer = entry.get("timer")
                if timer is not None:
                    timer.cancel()
            return entry

    def _effective_adapter_specs(self) -> dict[str, tuple[dict[str, Any], str]]:
        """Return {platform: (effective_config, sha256_fingerprint)} for enabled channels."""
        specs: dict[str, tuple[dict[str, Any], str]] = {}

        def _register(plat: str, cfg: dict[str, Any], secret_vals: tuple[str, ...]) -> None:
            raw = json.dumps({"cfg": cfg, "secrets": list(secret_vals)}, sort_keys=True, ensure_ascii=False)
            specs[plat] = (cfg, hashlib.sha256(raw.encode("utf-8")).hexdigest())

        local_cfg = self.store.adapter_config("local")
        if local_cfg.get("enabled", True) is not False:
            _register("local", local_cfg or {"enabled": True}, ())

        feishu_cfg = self.store.adapter_config("feishu")
        if not feishu_cfg and os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET"):
            feishu_cfg = {
                "enabled": True,
                "app_id_env": "FEISHU_APP_ID",
                "app_secret_env": "FEISHU_APP_SECRET",
                "domain": os.environ.get("FEISHU_DOMAIN") or "feishu",
            }
        fs_id = resolve_secret(feishu_cfg, "app_id", "app_id_env")
        fs_sec = resolve_secret(feishu_cfg, "app_secret", "app_secret_env")
        if feishu_cfg.get("enabled") is True or (feishu_cfg.get("enabled") is not False and fs_id and fs_sec):
            _register("feishu", feishu_cfg, (fs_id, fs_sec))

        tg_cfg = self.store.adapter_config("telegram")
        if not tg_cfg and os.environ.get("TELEGRAM_BOT_TOKEN"):
            tg_cfg = {"enabled": True, "bot_token_env": "TELEGRAM_BOT_TOKEN"}
        tg_tok = resolve_secret(tg_cfg, "bot_token", "bot_token_env")
        if tg_cfg.get("enabled") is True or (tg_cfg.get("enabled") is not False and tg_tok):
            _register("telegram", tg_cfg, (tg_tok,))

        dc_cfg = self.store.adapter_config("discord")
        if not dc_cfg and os.environ.get("DISCORD_BOT_TOKEN"):
            dc_cfg = {"enabled": True, "bot_token_env": "DISCORD_BOT_TOKEN"}
        dc_tok = resolve_secret(dc_cfg, "bot_token", "bot_token_env")
        if dc_cfg.get("enabled") is True or (dc_cfg.get("enabled") is not False and dc_tok):
            _register("discord", dc_cfg, (dc_tok,))

        sl_cfg = self.store.adapter_config("slack")
        if not sl_cfg and os.environ.get("SLACK_APP_TOKEN") and os.environ.get("SLACK_BOT_TOKEN"):
            sl_cfg = {
                "enabled": True,
                "app_token_env": "SLACK_APP_TOKEN",
                "bot_token_env": "SLACK_BOT_TOKEN",
            }
        sl_app = resolve_secret(sl_cfg, "app_token", "app_token_env")
        sl_bot = resolve_secret(sl_cfg, "bot_token", "bot_token_env")
        if sl_cfg.get("enabled") is True or (sl_cfg.get("enabled") is not False and sl_app and sl_bot):
            _register("slack", sl_cfg, (sl_app, sl_bot))

        dt_cfg = self.store.adapter_config("dingtalk")
        if not dt_cfg and os.environ.get("DINGTALK_CLIENT_ID") and os.environ.get("DINGTALK_CLIENT_SECRET"):
            dt_cfg = {
                "enabled": True,
                "client_id_env": "DINGTALK_CLIENT_ID",
                "client_secret_env": "DINGTALK_CLIENT_SECRET",
            }
        dt_id = resolve_secret(dt_cfg, "client_id", "client_id_env")
        dt_sec = resolve_secret(dt_cfg, "client_secret", "client_secret_env")
        if dt_cfg.get("enabled") is True or (dt_cfg.get("enabled") is not False and dt_id and dt_sec):
            _register("dingtalk", dt_cfg, (dt_id, dt_sec))

        em_cfg = self.store.adapter_config("email")
        if not em_cfg and (
            os.environ.get("EMAIL_IMAP_HOST")
            and os.environ.get("EMAIL_SMTP_HOST")
            and os.environ.get("EMAIL_ADDRESS")
            and os.environ.get("EMAIL_PASSWORD")
        ):
            em_cfg = {
                "enabled": True,
                "imap_host_env": "EMAIL_IMAP_HOST",
                "smtp_host_env": "EMAIL_SMTP_HOST",
                "address_env": "EMAIL_ADDRESS",
                "password_env": "EMAIL_PASSWORD",
            }
        em_imap = resolve_secret(em_cfg, "imap_host", "imap_host_env")
        em_smtp = resolve_secret(em_cfg, "smtp_host", "smtp_host_env")
        em_addr = resolve_secret(em_cfg, "address", "address_env")
        em_pwd = resolve_secret(em_cfg, "password", "password_env")
        if em_cfg.get("enabled") is True or (
            em_cfg.get("enabled") is not False and em_imap and em_smtp and em_addr and em_pwd
        ):
            _register("email", em_cfg, (em_imap, em_smtp, em_addr, em_pwd))
        return specs

    @staticmethod
    def _construct_adapter(platform: str, cfg: dict[str, Any]) -> PlatformAdapter:
        if platform == "local":
            return LocalAdapter()
        if platform == "feishu":
            return FeishuAdapter(cfg)
        if platform == "telegram":
            return TelegramAdapter(cfg)
        if platform == "discord":
            return DiscordAdapter(cfg)
        if platform == "slack":
            return SlackAdapter(cfg)
        if platform == "dingtalk":
            return DingTalkAdapter(cfg)
        if platform == "email":
            return EmailAdapter(cfg)
        raise ValueError(f"Unsupported channel platform: {platform!r}")

    def _bg_apply_active_provider(self, name: str) -> None:
        hub = self.hub
        store = getattr(hub, "providers", None)
        if store is None:
            return
        try:
            bridge_url = f"{hub.url}/api/bridge/v1" if getattr(hub, "url", "") else ""
            bridge_token = str(getattr(hub, "bridge_token", "") or getattr(hub, "token", "") or "") if (
                bridge_url
            ) else ""
            overrides = store.profile_overrides_by_name(
                name,
                bridge_url=bridge_url,
                bridge_token=bridge_token,
            )
            fb_state = getattr(hub, "fallback_state", None)
            if fb_state is not None:
                fb_state.clear()
            sid = assistant_home.get_canonical_session_id()
            ctrl = hub.controllers.get(sid) if sid else None
            if ctrl is not None:
                ctrl.apply_provider_profile(overrides)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _peer_bot_prefix(msg: InboundMessage) -> str:
        if not getattr(msg, "is_bot", False):
            return ""
        who = msg.sender_name or msg.sender_id or "peer-bot"
        return f"[Peer bot @mention | {who}]"

    @staticmethod
    def _frame_inbound_text(msg: InboundMessage, text: str) -> str:
        """Tag Feishu turns lightweightly without mutating the stable system prompt."""
        bot_prefix = GatewayManager._peer_bot_prefix(msg)
        if msg.platform == "feishu":
            prefix = f"{FEISHU_INBOUND_TAG}\n{bot_prefix}" if bot_prefix else FEISHU_INBOUND_TAG
            return f"{prefix}\n{text}" if text else prefix
        if bot_prefix:
            return f"{bot_prefix}\n{text}" if text else bot_prefix
        return text

    @staticmethod
    def _format_secret_saved_prompt(receipt: dict[str, Any]) -> str:
        kind = str(receipt.get("kind") or "env")
        target = str(receipt.get("target") or "")
        masked = str(receipt.get("masked") or "****")
        storage_hint = str(receipt.get("storage_hint") or "saved securely; never print raw value")
        return (
            f"[secret-card-saved] kind={kind} target={target} masked={masked} "
            f"({storage_hint}). Continue the owner's previous request now and reply concisely."
        )

    def _on_secret_card_saved(self, receipt: dict[str, Any]) -> None:
        """Enqueue a strictly redacted continuation wakeup into the canonical session."""
        from freehand.control import ControlError

        if self._closed:
            return
        platform = str(receipt.get("platform") or "feishu")
        chat_id = str(receipt.get("chat_id") or "")
        prompt = self._format_secret_saved_prompt(receipt)
        source = f"secret-card:{uuid.uuid4().hex[:10]}"
        canonical: Controller | None = None
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        listener_attached = False
        try:
            canonical = self.hub.ensure_assistant_session()
            with canonical.lock:
                canonical.listeners.append(inbox.put)
                listener_attached = True
            canonical.send(
                prompt,
                mode="queue",
                source=source,
                origin={"platform": platform, "chat_id": chat_id, "reply_to": ""},
            )
            active = False
            step_text = ""
            last_text = ""
            turn_status = ""
            turn_summary = ""
            failover_notice = ""
            while not self._closed and not getattr(canonical, "closed", False):
                try:
                    ev = inbox.get(timeout=0.5)
                except queue.Empty:
                    if not active and not canonical.busy and inbox.empty():
                        break
                    continue
                kind = ev.get("type")
                if kind == "user" and ev.get("source") == source:
                    active = True
                    step_text = ""
                    last_text = ""
                elif active and kind == "model_call":
                    if step_text.strip():
                        last_text = step_text
                    step_text = ""
                elif active and kind == "text":
                    step_text += str(ev.get("delta") or "")
                elif kind == "turn_end" and (ev.get("source") == source or active):
                    turn_status = str(ev.get("status") or "")
                    turn_summary = str(ev.get("summary") or "")
                    failover_notice = _resolve_failover_notice(ev)
                    if step_text.strip():
                        last_text = step_text
                        step_text = ""
                    break
                elif kind == "idle" and not active:
                    break
                elif kind == "idle" and active:
                    break

            if self._closed or turn_status not in ("replied", "done"):
                return
            reply_text = (step_text.strip() or last_text.strip() or turn_summary.strip())
            if failover_notice:
                reply_text = f"{failover_notice}\n\n{reply_text}" if reply_text else failover_notice
            if platform and chat_id and reply_text:
                self.deliver_proactive(platform, chat_id, reply_text, controller=canonical)
        except (ControlError, Exception):  # noqa: BLE001
            pass
        finally:
            if listener_attached and canonical is not None:
                with canonical.lock:
                    if inbox.put in canonical.listeners:
                        canonical.listeners.remove(inbox.put)

    def handle_stop_turn_action(
        self,
        *,
        platform: str,
        chat_id: str,
        sender_id: str,
        message_id: str = "",
        turn_token: str = "",
    ) -> dict[str, Any]:
        """Owner-gated interactive Stop button handler mirroring /stop."""
        clean_plat = str(platform or "feishu").strip()
        clean_chat = str(chat_id or "").strip()
        clean_sender = str(sender_id or "").strip()
        if not self.store.is_owner(clean_plat, clean_sender):
            logger.warning("Gateway stop_turn rejected for unauthorized sender on %s", clean_plat)
            return {"ok": False, "authorized": False, "stopped": False, "reason": "unauthorized"}

        controller: Controller | None = None
        matched_stream = False
        with self._lock:
            for (_sid, s_plat, s_chat), stream in self._deliveries.items():
                if s_plat == clean_plat and (not clean_chat or s_chat == clean_chat):
                    matched_stream = True
                    if turn_token and stream.active_turn_token != turn_token:
                        return {
                            "ok": True,
                            "authorized": True,
                            "stopped": False,
                            "reason": "already_finished",
                        }
                    controller = stream.controller
                    break
        if controller is None and not matched_stream:
            binding = self.store.get_binding(clean_plat, clean_chat) if clean_chat else None
            if binding and binding.get("mode") == "project":
                sid = binding.get("session_id")
                if isinstance(sid, str) and sid in self.hub.controllers:
                    controller = self.hub.controllers[sid]
            else:
                sid = assistant_home.get_canonical_session_id()
                if sid:
                    controller = self.hub.controllers.get(sid)
        if controller is None or not getattr(controller, "busy", False):
            return {"ok": True, "authorized": True, "stopped": False, "reason": "not_running"}
        stop_fn = getattr(controller, "interrupt", None) or getattr(controller, "abort", None)
        if not callable(stop_fn):
            return {"ok": False, "authorized": True, "stopped": False, "reason": "unsupported"}
        stop_fn()
        return {"ok": True, "authorized": True, "stopped": True}

    def _bind_adapter_hooks(self, platform: str, adapter: PlatformAdapter) -> None:
        if platform == "feishu" and hasattr(adapter, "bind_secret_context"):
            adapter.bind_secret_context(
                owner_checker=lambda uid: self.store.is_owner("feishu", uid),
                provider_store=getattr(self.hub, "providers", None),
                channel_store=self.store,
                on_provider_activate=self._bg_apply_active_provider,
                on_channel_reload=self.reload,
                on_secret_saved=self._on_secret_card_saved,
                on_stop_turn=self.handle_stop_turn_action,
            )

    def _build_default_adapters(self) -> dict[str, PlatformAdapter]:
        specs = self._effective_adapter_specs()
        built: dict[str, PlatformAdapter] = {}
        self._managed_specs = {}
        for plat, (cfg, fp) in specs.items():
            adapter = self._construct_adapter(plat, cfg)
            self._bind_adapter_hooks(plat, adapter)
            built[plat] = adapter
            self._managed_specs[plat] = fp
        return built

    def send_secret_card(
        self,
        *,
        kind: str = "provider",
        target: str = "",
        chat_id: str = "",
        owner_open_id: str = "",
        note: str = "",
        reply_to: str | None = None,
        notify_on_save: bool = True,
    ) -> dict[str, Any]:
        """Deliver a Feishu password-masked secret-input card to the paired owner DM."""
        adapter = self.adapters.get("feishu")
        if adapter is None or not hasattr(adapter, "send_secret_card"):
            raise ValueError("Feishu adapter is not active; configure Feishu first or use `ray auth` / CLI stdin.")
        self._bind_adapter_hooks("feishu", adapter)
        resolved_chat = str(chat_id or "").strip()
        resolved_owner = str(owner_open_id or "").strip()
        if not resolved_chat:
            dm_rec = self.store.owner_dms().get("feishu") or {}
            resolved_chat = str(dm_rec.get("chat_id") or "").strip()
            if not resolved_owner:
                resolved_owner = str(dm_rec.get("user_id") or "").strip()
        if not resolved_owner:
            owners = (self.store.redacted_status().get("owners") or {}).get("feishu") or []
            if owners:
                resolved_owner = str(owners[0]).strip()
        if not resolved_chat:
            target_pair = self.resolve_owner_dm("feishu", "")
            if target_pair is not None:
                resolved_chat = target_pair[1]
        if not resolved_chat:
            raise ValueError("No paired Feishu owner DM found. Send a DM to the Feishu bot first or pass chat_id.")
        return adapter.send_secret_card(
            chat_id=resolved_chat,
            owner_open_id=resolved_owner,
            kind=kind,
            target=target,
            note=note,
            reply_to=reply_to,
            notify_on_save=notify_on_save,
        )

    def reload(self) -> dict[str, Any]:
        """Hot-reload channel adapters from channels.json/env without interrupting active sessions."""
        specs = self._effective_adapter_specs()
        to_stop: list[tuple[str, PlatformAdapter]] = []
        to_start: list[tuple[str, PlatformAdapter]] = []
        added: list[str] = []
        reloaded: list[str] = []
        removed: list[str] = []
        unchanged: list[str] = []

        with self._lock:
            existing = dict(self.adapters)
            for plat, old_adapter in existing.items():
                if self._explicit_adapters and plat not in self._managed_specs and plat not in specs:
                    unchanged.append(plat)
                    continue
                if self._explicit_adapters and plat not in self._managed_specs and plat in specs:
                    if not self.store.adapter_config(plat):
                        unchanged.append(plat)
                        continue
                if plat not in specs:
                    to_stop.append((plat, old_adapter))
                    self.adapters.pop(plat, None)
                    self._managed_specs.pop(plat, None)
                    removed.append(plat)
                    continue
                cfg, fp = specs[plat]
                if self._managed_specs.get(plat) == fp:
                    unchanged.append(plat)
                    continue
                new_adapter = self._construct_adapter(plat, cfg)
                self._bind_adapter_hooks(plat, new_adapter)
                to_stop.append((plat, old_adapter))
                self.adapters[plat] = new_adapter
                self._managed_specs[plat] = fp
                to_start.append((plat, new_adapter))
                reloaded.append(plat)

            for plat, (cfg, fp) in specs.items():
                if plat in self.adapters:
                    continue
                new_adapter = self._construct_adapter(plat, cfg)
                self._bind_adapter_hooks(plat, new_adapter)
                self.adapters[plat] = new_adapter
                self._managed_specs[plat] = fp
                to_start.append((plat, new_adapter))
                added.append(plat)

        for _plat, adapter in to_stop:
            try:
                adapter.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.started:
            for plat, adapter in to_start:
                self._start_adapter(plat, adapter)
        return {
            "ok": True,
            "added": sorted(added),
            "reloaded": sorted(reloaded),
            "removed": sorted(removed),
            "unchanged": sorted(unchanged),
            "summary": self.summary(),
        }

    def _start_adapter(self, plat: str, adapter: PlatformAdapter) -> None:
        try:
            adapter.start(self.handle_inbound)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "ERROR: Gateway adapter %s failed to start: %s",
                plat,
                asst_providers.redact_error_text(f"{type(exc).__name__}: {exc}"),
            )
            return
        try:
            st = adapter.status()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "ERROR: Gateway adapter %s status probe failed on startup: %s",
                plat,
                asst_providers.redact_error_text(f"{type(exc).__name__}: {exc}"),
            )
            return
        if isinstance(st, dict) and st.get("state") == "error":
            logger.error(
                "ERROR: Gateway adapter %s entered error state on startup: %s",
                plat,
                asst_providers.redact_error_text(str(st.get("error") or "unknown error")),
            )

    def start(self) -> None:
        with self._lock:
            if self.started:
                return
            self._closed = False
            if not self._explicit_adapters and not self.adapters:
                self.adapters = self._build_default_adapters()
            self.started = True
            items = list(self.adapters.items())
        for plat, adapter in items:
            self._bind_adapter_hooks(plat, adapter)
            self._start_adapter(plat, adapter)

    def stop(self) -> None:
        with self._lock:
            self.started = False
            self._closed = True
            adapters = list(self.adapters.values())
            deliveries = list(self._deliveries.values())
            self._deliveries.clear()
        with self._burst_lock:
            pending = list(self._burst_pending.values())
            self._burst_pending.clear()
        for entry in pending:
            timer = entry.get("timer")
            if timer is not None:
                timer.cancel()
        for stream in deliveries:
            stream.stop()
        for adapter in adapters:
            try:
                adapter.stop()
            except Exception:  # noqa: BLE001
                pass

    def _drop_delivery(self, key: tuple[str, str, str], stream: _DeliveryStream) -> None:
        with self._lock:
            if self._deliveries.get(key) is stream:
                self._deliveries.pop(key, None)

    def _send_reply(self, adapter: PlatformAdapter | None, msg: InboundMessage, text: str) -> None:
        if adapter is None or not text:
            return
        for idx, chunk in enumerate(chunk_markdown(text, adapter.max_message_chars)):
            try:
                adapter.send(
                    OutboundMessage(
                        chat_id=msg.chat_id,
                        text=chunk,
                        reply_to=msg.message_id if idx == 0 and msg.message_id else None,
                    )
                )
            except Exception:  # noqa: BLE001
                pass

    def peek_controller(self, msg: InboundMessage) -> Controller | None:
        if msg.is_dm:
            sid = assistant_home.get_canonical_session_id()
            return self.hub.controllers.get(sid) if sid else None
        binding = self.store.get_binding(msg.platform, msg.chat_id)
        if not binding:
            return None
        if binding.get("mode") == "canonical":
            sid = assistant_home.get_canonical_session_id()
            return self.hub.controllers.get(sid) if sid else None
        sid = binding.get("session_id")
        if isinstance(sid, str) and sid in self.hub.controllers:
            return self.hub.controllers[sid]
        return None

    def create_bound_session(self, folder: Path) -> Controller:
        """Create a project-bound session for a chat binding, respecting trust without prompting."""
        d = session.create(folder, interactive=True, project=True, web=True)
        meta_path = d / "session.json"
        meta = assistant_home._read_json(meta_path)
        meta["gateway_routed"] = True
        session._atomic_write_json(meta_path, meta)
        return self.hub.controller(d.name)

    def resolve_controller(self, msg: InboundMessage, *, create: bool = True) -> Controller | None:
        if msg.is_dm:
            if not create:
                sid = assistant_home.get_canonical_session_id()
                return self.hub.controller(sid) if sid else None
            return self.hub.ensure_assistant_session()
        binding = self.store.get_binding(msg.platform, msg.chat_id)
        if binding is None:
            return None
        if binding.get("mode") == "canonical":
            if not create:
                sid = assistant_home.get_canonical_session_id()
                return self.hub.controller(sid) if sid else None
            return self.hub.ensure_assistant_session()
        sid = binding.get("session_id")
        if isinstance(sid, str) and (session.sessions_dir() / sid / "session.json").is_file():
            return self.hub.controller(sid)
        if not create:
            return None
        folder = Path(str(binding["path"]))
        controller = self.create_bound_session(folder)
        self.store.update_binding_session(msg.platform, msg.chat_id, controller.dir.name)
        return controller

    @staticmethod
    def _save_attachment_bytes(target_dir: Path, name: str, data: bytes) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        filename = f"{int(time.time())}-{uuid.uuid4().hex[:6]}-{_sanitize_filename(name)}"
        target = target_dir / filename
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return target

    def _prepare_attachments(
        self,
        attachments: list[Attachment],
        *,
        session_dir: Path | None = None,
    ) -> tuple[list[tuple[str, bytes]], list[str]]:
        from freehand.gateway.adapters import feishu as feishu_mod

        images: list[tuple[str, bytes]] = []
        notes: list[str] = []
        for att in attachments:
            if not att.data:
                if att.path:
                    notes.append(f"[Attached file: {att.path}]")
                continue
            mime_low = att.mime.lower()
            is_image = att.kind == "image" or mime_low.startswith("image/")
            is_audio = att.kind == "audio" or mime_low.startswith("audio/")
            if is_image and len(images) < IMAGES_MAX:
                safe_name = _sanitize_filename(att.name)
                images.append((safe_name, att.data))
                if session_dir is not None:
                    saved = self._save_attachment_bytes(session_dir / "attachments", safe_name, att.data)
                    notes.append(f"[Attached image saved to: {saved}]")
                continue
            if is_audio:
                target_dir = (session_dir / "attachments") if session_dir is not None else (
                    assistant_home.attachments_dir()
                )
                target = self._save_attachment_bytes(target_dir, att.name, att.data)
                transcript = feishu_mod.transcribe_audio_file(target)
                if transcript:
                    notes.append(f"[Audio attachment saved to: {target}]\n[Audio transcript]: {transcript}")
                else:
                    notes.append(f"[Audio attachment saved to: {target} — inspect or transcribe via bash]")
                continue
            target = self._save_attachment_bytes(assistant_home.attachments_dir(), att.name, att.data)
            notes.append(f"[Attached file saved to: {target}]")
        return images, notes

    def handle_inbound(self, msg: InboundMessage) -> dict[str, Any]:
        adapter = self.adapters.get(msg.platform)
        if msg.message_id and self.dedup.seen(f"{msg.platform}:{msg.message_id}"):
            return {"status": "duplicate", "async": False}

        decision = self.store.authorize(msg)
        if not decision.allowed:
            if decision.reply_text:
                self._send_reply(adapter, msg, decision.reply_text)
            return {
                "status": "denied",
                "reason": decision.reason,
                "pairing_code": decision.challenge_code,
                "async": False,
            }

        if getattr(msg, "is_bot", False):
            # Peer-bot @mentions are only allowed to trigger normal turns, never slash commands.
            if str(msg.text or "").lstrip().startswith("/"):
                return {"status": "ignored", "reason": "peer_bot_command_ignored", "async": False}
            guard_key = f"{msg.platform}:{msg.chat_id}"
            now_mono = time.monotonic()
            window_s = 10 * 60.0
            max_turns = 3
            with self._lock:
                recent = [t for t in self._peer_bot_turns.get(guard_key, []) if now_mono - t < window_s]
                if len(recent) >= max_turns:
                    self._peer_bot_turns[guard_key] = recent
                    return {"status": "ignored", "reason": "peer_bot_loop_guard", "async": False}
                recent.append(now_mono)
                self._peer_bot_turns[guard_key] = recent
        elif msg.chat_id:
            # A human message resets any peer-bot ping-pong counter for that chat.
            guard_key = f"{msg.platform}:{msg.chat_id}"
            with self._lock:
                self._peer_bot_turns.pop(guard_key, None)

        if msg.is_dm:
            try:
                self.store.record_owner_dm(msg.platform, msg.chat_id, user_id=msg.sender_id)
            except OSError:
                pass

        cmd_reply = commands.handle_command(self, msg)
        if cmd_reply is not None:
            self._cancel_burst((msg.platform, msg.chat_id, msg.sender_id))
            self._send_reply(adapter, msg, cmd_reply)
            return {"status": "command", "reply": cmd_reply, "async": False}

        try:
            controller = self.resolve_controller(msg, create=True)
        except ControlError as exc:
            self._send_reply(adapter, msg, i18n.tr(f"无法打开会话：{exc}", f"Could not open session: {exc}"))
            return {"status": "error", "error": str(exc), "async": False}
        except Exception as exc:  # noqa: BLE001
            self._send_reply(adapter, msg, i18n.tr(f"无法打开会话：{exc}", f"Could not open session: {exc}"))
            return {"status": "error", "error": str(exc), "async": False}

        if controller is None:
            hint = i18n.tr(
                "当前群聊尚未绑定。请先使用 `/bind canonical` 或 `/bind <path>` 绑定。",
                "This group chat is not bound yet. Bind it with `/bind canonical` or `/bind <path>`.",
            )
            self._send_reply(adapter, msg, hint)
            return {"status": "unbound", "async": False}

        images, file_notes = self._prepare_attachments(msg.attachments, session_dir=controller.dir)
        raw_text = msg.text.strip()
        is_peer_bot = bool(getattr(msg, "is_bot", False))
        if not is_peer_bot and raw_text and _QUIET_PHRASE_RE.search(raw_text):
            try:
                assistant_home.set_quiet_mode(hours=12.0, widen_factor=1.5)
            except OSError:
                pass
        text = raw_text
        if file_notes:
            text = (text + "\n\n" if text else "") + "\n".join(file_notes)
        if not text and not images:
            return {"status": "empty", "async": False}

        burst_key = (msg.platform, msg.chat_id, msg.sender_id)
        eff_debounce = self._resolve_debounce_s(msg.platform)
        can_coalesce = (
            eff_debounce > 0.0
            and not is_peer_bot
            and not images
            and not file_notes
            and len(raw_text) < _DEBOUNCE_MAX_TEXT_LEN
            and not bool(getattr(controller, "busy", False))
            and not self._closed
        )
        if can_coalesce:
            with self._burst_lock:
                if self._closed:
                    can_coalesce = False
                else:
                    entry = self._burst_pending.get(burst_key)
                    if entry is not None:
                        old_timer = entry.get("timer")
                        if old_timer is not None:
                            old_timer.cancel()
                        entry["texts"].append(raw_text)
                        entry["latest_msg"] = msg
                        entry["controller"] = controller
                        entry["adapter"] = adapter
                    else:
                        entry = {
                            "texts": [raw_text],
                            "latest_msg": msg,
                            "controller": controller,
                            "adapter": adapter,
                            "timer": None,
                            "gen": 0,
                        }
                        self._burst_pending[burst_key] = entry
                    self._burst_gen += 1
                    gen = self._burst_gen
                    entry["gen"] = gen
                    timer = threading.Timer(eff_debounce, self._flush_burst, args=(burst_key, gen))
                    timer.daemon = True
                    entry["timer"] = timer
                    timer.start()
                    return {"status": "coalescing", "session_id": controller.dir.name, "async": True}

        prev = None if is_peer_bot else self._cancel_burst(burst_key)
        if prev and prev.get("texts"):
            prefix = "\n".join(prev["texts"])
            raw_text = f"{prefix}\n{raw_text}" if raw_text else prefix
            text = f"{prefix}\n\n{text}" if file_notes else raw_text

        return self._dispatch_inbound(
            controller,
            adapter,
            msg,
            text,
            raw_text=raw_text,
            images=images,
            file_notes=file_notes,
        )

    def _flush_burst(self, burst_key: tuple[str, str, str], expected_gen: int) -> None:
        with self._burst_lock:
            if self._closed:
                return
            entry = self._burst_pending.get(burst_key)
            if entry is None or entry.get("gen") != expected_gen:
                return
            self._burst_pending.pop(burst_key, None)
        merged_text = "\n".join(entry["texts"])
        self._dispatch_inbound(
            entry["controller"],
            entry["adapter"],
            entry["latest_msg"],
            merged_text,
            raw_text=merged_text,
            images=[],
            file_notes=[],
        )

    def _ensure_delivery_stream(
        self,
        key: tuple[str, str, str],
        controller: Controller,
        adapter: PlatformAdapter,
        chat_id: str,
        reply_to: str | None,
        *,
        force_new: bool = False,
    ) -> tuple[_DeliveryStream, bool]:
        created = False
        with self._lock:
            existing = self._deliveries.get(key)
            alive = (
                existing is not None
                and not existing._closed
                and (existing.thread is None or existing.thread.is_alive())
            )
            if force_new or not alive:
                stream = _DeliveryStream(
                    self,
                    key,
                    controller,
                    adapter,
                    chat_id,
                    reply_to,
                    progress_interval_s=self.progress_interval_s,
                )
                self._deliveries[key] = stream
                created = True
            else:
                stream = existing  # type: ignore[assignment]
        if created:
            stream.start()
        return stream, created

    def _add_thinking_reaction(
        self,
        adapter: PlatformAdapter | None,
        chat_id: str,
        message_id: str,
    ) -> tuple[bool, str, str]:
        if adapter is None or not message_id:
            return False, "THINKING", ""
        thinking_emoji = str(getattr(adapter, "thinking_emoji", "THINKING") or "THINKING")
        try:
            ok = bool(adapter.react(chat_id, message_id, thinking_emoji))
            if ok:
                rid_fn = getattr(adapter, "last_reaction_id", None)
                rid = str(rid_fn(message_id, thinking_emoji) or "") if callable(rid_fn) else ""
                return True, thinking_emoji, rid
        except Exception:  # noqa: BLE001
            pass
        return False, thinking_emoji, ""

    def _remove_thinking_reaction(
        self,
        adapter: PlatformAdapter | None,
        chat_id: str,
        message_id: str,
        thinking_emoji: str,
        reaction_id: str,
    ) -> None:
        if adapter is None or not message_id:
            return
        try:
            adapter.unreact(chat_id, message_id, thinking_emoji, reaction_id)
        except Exception:  # noqa: BLE001
            pass

    def _run_busy_triage(
        self,
        controller: Controller,
        adapter: PlatformAdapter | None,
        msg: InboundMessage,
        raw_text: str,
        *,
        key: tuple[str, str, str],
        snap_turn_text: str,
        snap_tool_count: int,
        snap_recent_steps: list[str],
        reacted_ok: bool,
        thinking_emoji: str,
        thinking_rid: str,
    ) -> None:
        recalled_ctx = ""
        try:
            recalled_ctx = recall.build_recall_context(
                raw_text,
                session_id=controller.dir.name,
                max_items=2,
                max_chars=600,
                consume_mention=False,
            )
        except Exception:  # noqa: BLE001
            recalled_ctx = ""

        is_peer_bot = bool(getattr(msg, "is_bot", False))
        bot_prefix = self._peer_bot_prefix(msg)
        triage_text = f"{bot_prefix}\n{raw_text}" if (bot_prefix and raw_text) else (bot_prefix or raw_text)
        fn = self._triage_fn or triage.classify_and_maybe_reply
        try:
            decision = fn(
                controller,
                triage_text,
                active_turn_text=snap_turn_text,
                active_tool_count=snap_tool_count,
                active_recent_steps=snap_recent_steps,
                recalled_context=recalled_ctx,
            )
        except Exception:  # noqa: BLE001
            decision = None

        route = "defer" if is_peer_bot else "steer"
        ack_text = ""
        reply_text = ""
        if isinstance(decision, dict):
            cand_route = str(decision.get("route") or "").strip().lower()
            cand_ack = decision.get("ack").strip() if isinstance(decision.get("ack"), str) else ""
            cand_reply = decision.get("reply").strip() if isinstance(decision.get("reply"), str) else ""
            if cand_route == "quick_reply" and cand_reply:
                route, reply_text = "quick_reply", cand_reply
            elif cand_route == "defer":
                route, ack_text = "defer", cand_ack
            elif cand_route == "steer":
                route, ack_text = "steer", cand_ack

        if self._closed:
            if reacted_ok:
                self._remove_thinking_reaction(adapter, msg.chat_id, msg.message_id, thinking_emoji, thinking_rid)
            return

        if route == "quick_reply":
            self._send_reply(adapter, msg, reply_text)
            if reacted_ok:
                self._remove_thinking_reaction(adapter, msg.chat_id, msg.message_id, thinking_emoji, thinking_rid)
            rec_fn = getattr(controller, "record_side_exchange", None)
            if callable(rec_fn):
                try:
                    rec_fn(triage_text, reply_text, source=f"gateway:{msg.platform}")
                except Exception:  # noqa: BLE001
                    pass
            return

        still_busy = bool(getattr(controller, "busy", False))
        stream: _DeliveryStream | None = None
        created = False
        if adapter is not None:
            stream, created = self._ensure_delivery_stream(
                key,
                controller,
                adapter,
                msg.chat_id,
                msg.message_id or None,
                force_new=(not still_busy),
            )

        send_mode = "queue" if (route == "defer" and still_busy) else "steer"
        try:
            expanded = self.hub.expand(controller, raw_text)
            framed = self._frame_inbound_text(msg, expanded)
            outcome = controller.send(
                framed,
                images=[],
                mode=send_mode,
                source=f"gateway:{msg.platform}",
                origin={
                    "platform": msg.platform,
                    "chat_id": msg.chat_id,
                    "reply_to": msg.message_id or "",
                },
            )
        except ControlError as exc:
            if created and stream is not None:
                stream.stop()
                self._drop_delivery(key, stream)
            if reacted_ok:
                self._remove_thinking_reaction(adapter, msg.chat_id, msg.message_id, thinking_emoji, thinking_rid)
            self._send_reply(adapter, msg, i18n.tr(f"已拒绝：{exc}", f"Refused: {exc}"))
            return

        if outcome == "started":
            if adapter is not None and not created:
                with self._lock:
                    cur = self._deliveries.get(key)
                    alive = cur is not None and not cur._closed and (cur.thread is None or cur.thread.is_alive())
                if not alive:
                    stream, created = self._ensure_delivery_stream(
                        key,
                        controller,
                        adapter,
                        msg.chat_id,
                        msg.message_id or None,
                        force_new=True,
                    )
            if reacted_ok and stream is not None and msg.message_id:
                stream.track_thinking_reaction(msg.message_id, thinking_rid)
            return

        if outcome == "queued" and adapter is not None:
            if reacted_ok and stream is not None and msg.message_id:
                stream.track_thinking_reaction(msg.message_id, thinking_rid)
            if route == "defer":
                self._send_reply(adapter, msg, ack_text or triage.default_defer_ack(raw_text))
                return
            if stream is not None:
                stream.inbox.put({"type": "steered_note", "text": triage_text})
                now_ack = time.monotonic()
                asked_at = float(getattr(controller, "asked_at", 0.0) or 0.0)
                elapsed = max(
                    now_ack - stream.started_at,
                    (time.time() - asked_at) if asked_at > 0 else 0.0,
                )
                if elapsed >= _TRIAGE_STEER_ACK_MIN_S and stream.claim_queued_notice(
                    now_ack, interval_s=_QUEUED_NOTICE_INTERVAL_S
                ):
                    self._send_reply(adapter, msg, ack_text or triage.default_steer_ack(raw_text))

    def _dispatch_inbound(
        self,
        controller: Controller,
        adapter: PlatformAdapter | None,
        msg: InboundMessage,
        text: str,
        *,
        raw_text: str,
        images: list[tuple[str, bytes]],
        file_notes: list[str],
    ) -> dict[str, Any]:
        key = (controller.dir.name, msg.platform, msg.chat_id)
        with self._lock:
            existing_stream = self._deliveries.get(key)
        is_busy = bool(getattr(controller, "busy", False))
        retrying = bool(
            (existing_stream is not None and existing_stream.is_retrying)
            or getattr(controller, "retry", None)
        )
        now = time.monotonic()
        asked_at = float(getattr(controller, "asked_at", 0.0) or 0.0)
        running_for = max(
            (now - existing_stream.started_at) if existing_stream is not None else 0.0,
            (time.time() - asked_at) if asked_at > 0 else 0.0,
        )
        ctrl_lock = getattr(controller, "lock", None)
        if ctrl_lock is not None:
            with ctrl_lock:
                snap_turn_text = str(getattr(controller, "active_turn_text", "") or "")
                snap_tool_count = int(getattr(controller, "active_tool_count", 0) or 0)
                snap_recent_steps = list(getattr(controller, "active_recent_steps", None) or ())
        else:
            snap_turn_text = str(getattr(controller, "active_turn_text", "") or "")
            snap_tool_count = int(getattr(controller, "active_tool_count", 0) or 0)
            snap_recent_steps = list(getattr(controller, "active_recent_steps", None) or ())

        has_triage_backend = (getattr(controller, "agent", None) is not None or self._triage_fn is not None)
        should_triage = (
            is_busy
            and self._resolve_busy_triage()
            and not retrying
            and not images
            and not file_notes
            and bool(raw_text)
            and has_triage_backend
            and (running_for >= _TRIAGE_MIN_BUSY_S or snap_tool_count >= 1)
        )
        if should_triage:
            reacted_ok, thinking_emoji, thinking_rid = self._add_thinking_reaction(
                adapter, msg.chat_id, msg.message_id
            )
            t = threading.Thread(
                target=self._run_busy_triage,
                args=(controller, adapter, msg, raw_text),
                kwargs={
                    "key": key,
                    "snap_turn_text": snap_turn_text,
                    "snap_tool_count": snap_tool_count,
                    "snap_recent_steps": snap_recent_steps,
                    "reacted_ok": reacted_ok,
                    "thinking_emoji": thinking_emoji,
                    "thinking_rid": thinking_rid,
                },
                name="ray-triage",
                daemon=True,
            )
            t.start()
            return {"status": "triaging", "session_id": controller.dir.name, "async": True}

        created_stream: _DeliveryStream | None = None
        active_stream: _DeliveryStream | None = None
        if adapter is not None:
            active_stream, created = self._ensure_delivery_stream(
                key,
                controller,
                adapter,
                msg.chat_id,
                msg.message_id or None,
            )
            created_stream = active_stream if created else None

        try:
            expanded = self.hub.expand(controller, text)
            send_mode = "queue" if (is_busy and getattr(msg, "is_bot", False)) else "steer"
            outcome = controller.send(
                self._frame_inbound_text(msg, expanded),
                images=images,
                mode=send_mode,
                source=f"gateway:{msg.platform}",
                origin={
                    "platform": msg.platform,
                    "chat_id": msg.chat_id,
                    "reply_to": msg.message_id or "",
                },
            )
        except ControlError as exc:
            if created_stream is not None:
                created_stream.stop()
                self._drop_delivery(key, created_stream)
            self._send_reply(adapter, msg, i18n.tr(f"已拒绝：{exc}", f"Refused: {exc}"))
            return {"status": "error", "error": str(exc), "async": False}

        if outcome == "queued" and adapter is not None:
            if msg.message_id:
                ok, _emoji, rid = self._add_thinking_reaction(adapter, msg.chat_id, msg.message_id)
                if ok and active_stream is not None:
                    active_stream.track_thinking_reaction(msg.message_id, rid)
            retrying = bool(
                (active_stream is not None and active_stream.is_retrying)
                or getattr(controller, "retry", None)
            )
            now = time.monotonic()
            asked_at = float(getattr(controller, "asked_at", 0.0) or 0.0)
            running_for = max(
                (now - active_stream.started_at) if active_stream is not None else 0.0,
                (time.time() - asked_at) if asked_at > 0 else 0.0,
            )
            if (
                (retrying or running_for >= _QUEUED_NOTICE_BUSY_S)
                and active_stream is not None
                and active_stream.claim_queued_notice(now, interval_s=_QUEUED_NOTICE_INTERVAL_S)
            ):
                prefer_zh = triage._prefer_zh(raw_text)
                if retrying:
                    q_notice = (
                        "⏳ 上一条消息正在重试模型连接，已将这条加入队列；如需立刻中断请发送 /stop。"
                        if prefer_zh
                        else "⏳ The previous turn is retrying the model connection; "
                        "this message is queued. Send /stop to cancel."
                    )
                else:
                    q_notice = (
                        "⏳ 上一条消息仍在处理中，已将这条加入队列；如需中断请发送 /stop。"
                        if prefer_zh
                        else "⏳ The previous turn is still running; this message is queued. Send /stop to cancel."
                    )
                self._send_reply(adapter, msg, q_notice)

        return {
            "status": outcome,
            "session_id": controller.dir.name,
            "async": True,
        }

    def _owner_dm_candidates(self) -> list[tuple[str, str, bool]]:
        """Return deduplicated paired (platform, chat_id, is_connected) sorted most-recently-active first."""
        owner_dms = self.store.owner_dms()
        owners = self.store.redacted_status().get("owners") or {}
        ordered: list[tuple[str, str]] = []
        seen_plats: set[str] = set()

        def _push(plat: str, cid: str) -> None:
            if not plat or not cid or plat in seen_plats or plat not in self.adapters:
                return
            seen_plats.add(plat)
            ordered.append((plat, cid))

        primary = self.store.primary_owner_dm()
        if primary:
            _push(str(primary["platform"]), str(primary["chat_id"]))
        ranked = sorted(
            owner_dms.items(),
            key=lambda kv: float(kv[1].get("last_active_at") or kv[1].get("updated_at") or 0.0),
            reverse=True,
        )
        for dm_plat, rec in ranked:
            if rec.get("chat_id"):
                _push(str(dm_plat), str(rec["chat_id"]))
        for ext_plat in _EXTERNAL_PLATFORMS:
            ids = owners.get(ext_plat)
            if isinstance(ids, list) and ids:
                _push(ext_plat, str(ids[0]))
        for other_plat, ids in owners.items():
            if other_plat != "local" and isinstance(ids, list) and ids:
                _push(str(other_plat), str(ids[0]))
        local_ids = owners.get("local")
        if isinstance(local_ids, list) and local_ids:
            _push("local", "local-dm")

        connected: list[tuple[str, str, bool]] = []
        fallback: list[tuple[str, str, bool]] = []
        for plat, cid in ordered:
            adapter = self.adapters.get(plat)
            state = str((adapter.status() if adapter is not None else {}).get("state") or "")
            if state == "connected":
                connected.append((plat, cid, True))
            else:
                fallback.append((plat, cid, False))
        return connected + fallback

    def resolve_owner_dm(self, platform: str = "", chat_id: str = "") -> tuple[str, str] | None:
        """Resolve the target (platform, chat_id) for proactive owner notifications."""
        plat = str(platform or "").strip()
        cid = str(chat_id or "").strip()
        if plat and plat not in ("auto", "all") and cid:
            return (plat, cid) if plat in self.adapters else None
        owner_dms = self.store.owner_dms()
        owners = self.store.redacted_status().get("owners") or {}
        if plat and plat not in ("auto", "all"):
            if plat not in self.adapters:
                return None
            rec = owner_dms.get(plat)
            if rec and rec.get("chat_id"):
                return (plat, str(rec["chat_id"]))
            ids = owners.get(plat)
            if isinstance(ids, list) and ids:
                return (plat, "local-dm" if plat == "local" else str(ids[0]))
            return None
        candidates = self._owner_dm_candidates()
        if not candidates:
            return None
        return (candidates[0][0], candidates[0][1])

    def notify_owner(
        self,
        text: str,
        *,
        platform: str = "",
        channel: str = "",
        chat_id: str = "",
        subject: str = "",
        reply_to: str = "",
        reply_in_thread: bool | None = None,
        as_text: bool = False,
        mentions: Any = (),
        allow_self_mention: bool = False,
        controller: Controller | None = None,
    ) -> dict[str, Any]:
        """Deliver a proactive message using auto-fallback, broadcast ('all'), or an explicit channel."""
        body = str(text or "").strip()
        if not body:
            return {
                "delivered": False,
                "platform": platform,
                "chat_id": chat_id,
                "error": "Message is empty.",
                "error_code": "invalid_request",
            }
        mode = str(channel or platform or "auto").strip().lower()
        explicit_chat = str(chat_id or "").strip()
        explicit_reply_to = str(reply_to or "").strip()
        if reply_in_thread is not None and not explicit_reply_to:
            return {
                "delivered": False,
                "channel": mode,
                "platform": platform,
                "chat_id": explicit_chat,
                "error": "reply_in_thread requires reply_to.",
                "error_code": "invalid_request",
            }
        has_mentions = bool(mentions)
        if mode == "all" and (explicit_reply_to or has_mentions):
            return {
                "delivered": False,
                "channel": "all",
                "platform": "",
                "chat_id": "",
                "error": "reply_to and mentions require a single target platform and cannot be combined with channel='all'.",
                "error_code": "invalid_request",
            }
        if mode == "auto" and explicit_reply_to:
            return {
                "delivered": False,
                "channel": "auto",
                "platform": "",
                "chat_id": "",
                "error": "reply_to requires an explicit platform (e.g. --platform feishu).",
                "error_code": "invalid_request",
            }
        if mode == "auto" and has_mentions and explicit_chat:
            return {
                "delivered": False,
                "channel": "auto",
                "platform": "",
                "chat_id": explicit_chat,
                "error": "mentions require an explicit platform (e.g. --platform feishu) when chat_id is set.",
                "error_code": "invalid_request",
            }

        delivery_kwargs: dict[str, Any] = {
            "reply_to": explicit_reply_to or None,
            "reply_in_thread": reply_in_thread,
            "as_text": bool(as_text),
            "mentions": mentions,
            "allow_self_mention": bool(allow_self_mention),
            "subject": subject,
            "controller": controller,
        }

        if mode == "all":
            candidates = self._owner_dm_candidates()
            targets = [c for c in candidates if c[2]] or candidates
            if not targets:
                return {
                    "delivered": False,
                    "channel": "all",
                    "results": [],
                    "error": "No paired owner DM available. Send a DM first or pair an owner account.",
                }
            results: list[dict[str, Any]] = []
            first_ok: tuple[str, str] | None = None
            for t_plat, t_chat, _conn in targets:
                try:
                    ok = self.deliver_proactive(t_plat, t_chat, body, **delivery_kwargs)
                except ValueError as exc:
                    return {
                        "delivered": False,
                        "channel": "all",
                        "platform": t_plat,
                        "chat_id": t_chat,
                        "error": str(exc),
                        "error_code": "invalid_request",
                    }
                results.append({"platform": t_plat, "chat_id": t_chat, "delivered": ok})
                if ok and first_ok is None:
                    first_ok = (t_plat, t_chat)
            return {
                "delivered": first_ok is not None,
                "channel": "all",
                "platform": first_ok[0] if first_ok else "",
                "chat_id": first_ok[1] if first_ok else "",
                "results": results,
            }

        if mode == "auto" and not explicit_chat:
            candidates = self._owner_dm_candidates()
            if has_mentions:
                candidates = [c for c in candidates if c[0] == "feishu"]
                if not candidates:
                    return {
                        "delivered": False,
                        "channel": "auto",
                        "platform": "",
                        "chat_id": "",
                        "attempts": [],
                        "error": "mentions require a paired Feishu owner DM or explicit --platform feishu.",
                        "error_code": "invalid_request",
                    }
            if not candidates:
                return {
                    "delivered": False,
                    "channel": "auto",
                    "platform": "",
                    "chat_id": "",
                    "attempts": [],
                    "error": "No paired owner DM available. Send a DM first or pass --platform and --chat.",
                }
            attempts: list[dict[str, Any]] = []
            for t_plat, t_chat, is_conn in candidates:
                try:
                    ok = self.deliver_proactive(t_plat, t_chat, body, **delivery_kwargs)
                except ValueError as exc:
                    return {
                        "delivered": False,
                        "channel": "auto",
                        "platform": t_plat,
                        "chat_id": t_chat,
                        "error": str(exc),
                        "error_code": "invalid_request",
                    }
                attempts.append({"platform": t_plat, "chat_id": t_chat, "connected": is_conn, "delivered": ok})
                if ok:
                    return {
                        "delivered": True,
                        "channel": "auto",
                        "platform": t_plat,
                        "chat_id": t_chat,
                        "fallback_used": len(attempts) > 1,
                        "attempts": attempts,
                    }
            return {
                "delivered": False,
                "channel": "auto",
                "platform": "",
                "chat_id": "",
                "attempts": attempts,
                "error": "Failed to deliver across all paired channels.",
            }

        target_req = "" if mode == "auto" else mode
        if target_req and explicit_reply_to and not explicit_chat:
            target = (target_req, "") if target_req in self.adapters else None
        else:
            target = self.resolve_owner_dm(target_req, explicit_chat)
        if target is None:
            return {
                "delivered": False,
                "channel": mode,
                "platform": target_req,
                "chat_id": explicit_chat,
                "error": "No paired owner DM available. Send a DM first or pass --platform and --chat.",
            }
        target_plat, target_chat = target
        try:
            ok = self.deliver_proactive(target_plat, target_chat, body, **delivery_kwargs)
        except ValueError as exc:
            return {
                "delivered": False,
                "channel": target_plat,
                "platform": target_plat,
                "chat_id": target_chat,
                "reply_to": explicit_reply_to,
                "error": str(exc),
                "error_code": "invalid_request",
            }
        res: dict[str, Any] = {
            "delivered": ok,
            "channel": target_plat,
            "platform": target_plat,
            "chat_id": target_chat,
        }
        if explicit_reply_to:
            res["reply_to"] = explicit_reply_to
        if reply_in_thread is not None:
            res["reply_in_thread"] = bool(reply_in_thread)
        return res

    def deliver_proactive(
        self,
        platform: str,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        reply_in_thread: bool | None = None,
        as_text: bool = False,
        mentions: Any = (),
        allow_self_mention: bool = False,
        subject: str = "",
        controller: Controller | None = None,
    ) -> bool:
        """Send a proactive message (such as a background worker handback) to an origin gateway chat."""
        adapter = self.adapters.get(platform)
        body = (text or "").strip()
        if adapter is None or (not chat_id and not reply_to) or not body:
            return False
        attachments = _extract_controller_images(controller, text)
        base_meta: dict[str, Any] = {}
        if as_text or mentions:
            base_meta["msg_type"] = "text"
        if reply_in_thread is not None:
            base_meta["reply_in_thread"] = bool(reply_in_thread)
        if allow_self_mention:
            base_meta["allow_self_mention"] = True
        first_meta = dict(base_meta)
        if subject:
            first_meta["subject"] = subject
        if mentions:
            first_meta["mentions"] = list(mentions) if isinstance(mentions, (list, tuple, set)) else mentions

        validator = getattr(adapter, "validate_outbound", None)
        if callable(validator):
            validator(
                OutboundMessage(
                    chat_id=chat_id,
                    text=body,
                    reply_to=reply_to,
                    metadata=dict(first_meta),
                )
            )

        chunks = chunk_markdown(body, adapter.max_message_chars)
        sent = False
        for idx, chunk in enumerate(chunks):
            chunk_reply_to = reply_to if (reply_to and (idx == 0 or reply_in_thread is True)) else None
            chunk_meta = dict(first_meta if idx == 0 else base_meta)
            if not chunk_reply_to:
                chunk_meta.pop("reply_in_thread", None)
            try:
                res = adapter.send(
                    OutboundMessage(
                        chat_id=chat_id,
                        text=chunk,
                        attachments=attachments if idx == len(chunks) - 1 else [],
                        reply_to=chunk_reply_to,
                        metadata=chunk_meta,
                    )
                )
                if res is not None:
                    sent = True
            except ValueError:
                raise
            except Exception:  # noqa: BLE001
                continue
        if isinstance(adapter, LocalAdapter) and sent:
            adapter.notify_done(chat_id)
        return sent

    def local_adapter(self) -> LocalAdapter | None:
        adapter = self.adapters.get("local")
        return adapter if isinstance(adapter, LocalAdapter) else None

    def summary(self) -> dict[str, Any]:
        statuses = [adapter.status() for adapter in self.adapters.values()]
        connected = sum(1 for st in statuses if st.get("state") == "connected")
        return {
            "started": self.started,
            "connected": connected,
            "total": len(statuses),
            "adapters": statuses,
        }

    def status(self) -> dict[str, Any]:
        store_info = self.store.redacted_status()
        summary = self.summary()
        return {
            "enabled": self.started,
            "assistant": assistant_home.assistant_info(self.hub),
            "summary": summary,
            "adapters": summary["adapters"],
            **store_info,
        }
