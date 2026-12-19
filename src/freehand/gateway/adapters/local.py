"""Local loopback messaging adapter for testing and headless local automation without external bots."""
from __future__ import annotations

import base64
import threading
import time
import uuid
from typing import Any, Callable

from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter


class LocalAdapter(PlatformAdapter):
    """In-process adapter exposed over the authenticated Hub API (/api/gateway/local/*)."""

    platform = "local"
    max_message_chars = 4000
    supports_edit = True

    def __init__(self, max_outbox: int = 500) -> None:
        self._lock = threading.RLock()
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._state = "stopped"
        self._seq = 0
        self._max_outbox = max(50, int(max_outbox))
        self._outbox: list[dict[str, Any]] = []
        self._waiters: dict[str, list[threading.Event]] = {}
        self._last_event_at: float | None = None

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        with self._lock:
            self._on_message = on_message
            self._state = "connected"

    def stop(self) -> None:
        with self._lock:
            self._on_message = None
            self._state = "stopped"
            for events in self._waiters.values():
                for ev in events:
                    ev.set()
            self._waiters.clear()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "platform": self.platform,
                "state": self._state,
                "error": None,
                "outbox_size": len(self._outbox),
                "last_event_at": self._last_event_at,
                "reconnects": 0,
            }

    def send(self, message: OutboundMessage) -> str | None:
        chunks = chunk_markdown(message.text, self.max_message_chars) if message.text else [""]
        last_id: str | None = None
        with self._lock:
            for idx, chunk in enumerate(chunks):
                self._seq += 1
                mid = f"local-out-{self._seq}"
                last_id = mid
                entry: dict[str, Any] = {
                    "id": mid,
                    "seq": self._seq,
                    "ts": time.time(),
                    "chat_id": message.chat_id,
                    "text": chunk,
                    "reply_to": message.reply_to if idx == 0 else None,
                    "progress": bool(message.progress),
                    "reaction": message.reaction,
                    "attachments": [
                        {
                            "kind": att.kind,
                            "name": att.name,
                            "mime": att.mime,
                            "size": att.size or (len(att.data) if att.data else 0),
                            "path": att.path,
                        }
                        for att in (message.attachments if idx == len(chunks) - 1 else [])
                    ],
                    "edited": False,
                }
                self._outbox.append(entry)
                if len(self._outbox) > self._max_outbox:
                    del self._outbox[: len(self._outbox) - self._max_outbox]
        return last_id

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        with self._lock:
            for entry in reversed(self._outbox):
                if entry["id"] == message_id and entry["chat_id"] == chat_id:
                    entry["text"] = text[: self.max_message_chars]
                    entry["edited"] = True
                    entry["ts"] = time.time()
                    return True
        return False

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        with self._lock:
            self._seq += 1
            entry = {
                "id": f"local-react-{self._seq}",
                "seq": self._seq,
                "ts": time.time(),
                "chat_id": chat_id,
                "text": "",
                "reply_to": message_id,
                "progress": True,
                "reaction": emoji,
                "attachments": [],
                "edited": False,
            }
            self._outbox.append(entry)
            if len(self._outbox) > self._max_outbox:
                del self._outbox[: len(self._outbox) - self._max_outbox]
        return True

    def notify_done(self, chat_id: str) -> None:
        """Wake any caller waiting on a synchronous local inbound request for *chat_id*."""
        with self._lock:
            events = self._waiters.pop(chat_id, [])
        for ev in events:
            ev.set()

    def outbox(self, chat_id: str | None = None, *, after: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(entry)
                for entry in self._outbox
                if entry["seq"] > after and (chat_id is None or entry["chat_id"] == chat_id)
            ]

    def build_message(self, payload: dict[str, Any]) -> InboundMessage:
        attachments: list[Attachment] = []
        for item in payload.get("attachments") or []:
            if not isinstance(item, dict):
                continue
            raw_b64 = item.get("data")
            data = base64.b64decode(raw_b64) if isinstance(raw_b64, str) and raw_b64 else None
            attachments.append(
                Attachment(
                    kind=str(item.get("kind") or "file"),
                    name=str(item.get("name") or "attachment"),
                    mime=str(item.get("mime") or ""),
                    data=data,
                    path=str(item["path"]) if item.get("path") else None,
                    size=len(data) if data is not None else int(item.get("size") or 0),
                )
            )
        msg_id = str(payload.get("message_id") or f"local-in-{uuid.uuid4().hex[:10]}")
        return InboundMessage(
            platform=self.platform,
            chat_id=str(payload.get("chat_id") or "local-dm"),
            sender_id=str(payload.get("sender_id") or "local-user"),
            is_dm=payload.get("is_dm", True) is not False,
            text=str(payload.get("text") or ""),
            attachments=attachments,
            reply_to=str(payload["reply_to"]) if payload.get("reply_to") else None,
            message_id=msg_id,
            sender_name=str(payload.get("sender_name") or ""),
            chat_name=str(payload.get("chat_name") or ""),
            mentioned_bot=bool(payload.get("mentioned_bot", False)),
            raw=dict(payload),
        )

    def inject(self, payload: dict[str, Any]) -> InboundMessage:
        msg = self.build_message(payload)
        with self._lock:
            callback = self._on_message
            self._last_event_at = time.time()
        if callback is None:
            raise RuntimeError("Local adapter is not started.")
        callback(msg)
        return msg

    def submit(self, payload: dict[str, Any], *, wait: bool = False, timeout: float = 60.0) -> dict[str, Any]:
        """Inject an inbound local message, optionally waiting until its turn finishes or responds."""
        msg = self.build_message(payload)
        with self._lock:
            callback = self._on_message
            before_seq = self._seq
            self._last_event_at = time.time()
            waiter: threading.Event | None = None
            if wait:
                waiter = threading.Event()
                self._waiters.setdefault(msg.chat_id, []).append(waiter)
        if callback is None:
            raise RuntimeError("Local adapter is not started.")
        result = callback(msg)
        waited = False
        if waiter is not None:
            if isinstance(result, dict) and result.get("async"):
                waited = waiter.wait(max(0.1, float(timeout)))
            else:
                waited = True
                with self._lock:
                    bucket = self._waiters.get(msg.chat_id)
                    if bucket and waiter in bucket:
                        bucket.remove(waiter)
                        if not bucket:
                            self._waiters.pop(msg.chat_id, None)
        return {
            "accepted": True,
            "message_id": msg.message_id,
            "chat_id": msg.chat_id,
            "result": result,
            "waited": waited,
            "outbox": self.outbox(msg.chat_id, after=before_seq),
        }
