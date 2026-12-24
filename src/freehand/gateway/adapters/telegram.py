"""Telegram Bot HTTP long-polling adapter using Python standard library only."""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import threading
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

from freehand import net
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 4000
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
logger = logging.getLogger(__name__)


def encode_multipart_formdata(
    fields: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
) -> tuple[bytes, str]:
    """Encode multipart/form-data using stdlib only."""
    boundary = f"freehand-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for field_name, (filename, data, content_type) in files.items():
        safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type or 'application/octet-stream'}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def parse_telegram_update(
    update: dict[str, Any],
    *,
    bot_username: str = "",
    require_mention_in_groups: bool = False,
) -> InboundMessage | None:
    """Normalize a Telegram Bot API update dict into an InboundMessage, or None to ignore."""
    if not isinstance(update, dict):
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender = message.get("from")
    if not isinstance(sender, dict) or sender.get("is_bot") is True:
        return None
    chat = message.get("chat")
    if not isinstance(chat, dict):
        return None
    sender_id = str(sender.get("id") or "").strip()
    chat_id = str(chat.get("id") or "").strip()
    if not sender_id or not chat_id:
        return None
    chat_type = str(chat.get("type") or "private").lower()
    is_dm = chat_type == "private"
    text = str(message.get("text") or message.get("caption") or "")
    mentioned_bot = False
    if bot_username and text:
        pattern = re.compile(rf"@{re.escape(bot_username.lstrip('@'))}\b", re.IGNORECASE)
        if pattern.search(text):
            mentioned_bot = True
            if not is_dm:
                text = pattern.sub("", text).strip()
    if not is_dm and require_mention_in_groups and not mentioned_bot:
        return None

    attachments: list[Attachment] = []
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        best = max(
            (p for p in photos if isinstance(p, dict) and p.get("file_id")),
            key=lambda p: int(p.get("file_size") or (int(p.get("width") or 0) * int(p.get("height") or 0))),
            default=None,
        )
        if best is not None:
            fid = str(best["file_id"])
            attachments.append(
                Attachment(kind="image", name=f"photo-{fid[:8]}.jpg", mime="image/jpeg", url=fid,
                           size=int(best.get("file_size") or 0))
            )
    doc = message.get("document")
    if isinstance(doc, dict) and doc.get("file_id"):
        fid = str(doc["file_id"])
        mime = str(doc.get("mime_type") or "")
        kind = "image" if mime.startswith("image/") else "file"
        attachments.append(
            Attachment(kind=kind, name=str(doc.get("file_name") or fid), mime=mime, url=fid,
                       size=int(doc.get("file_size") or 0))
        )

    text = text.strip()
    if not text and not attachments:
        return None
    sender_name = " ".join(
        part for part in (str(sender.get("first_name") or ""), str(sender.get("last_name") or "")) if part
    ).strip() or str(sender.get("username") or "")
    reply = message.get("reply_to_message")
    reply_to = str(reply.get("message_id")) if isinstance(reply, dict) and reply.get("message_id") else None
    return InboundMessage(
        platform="telegram",
        chat_id=chat_id,
        sender_id=sender_id,
        is_dm=is_dm,
        text=text,
        attachments=attachments,
        reply_to=reply_to,
        message_id=str(message.get("message_id") or ""),
        sender_name=sender_name,
        chat_name=str(chat.get("title") or ""),
        mentioned_bot=mentioned_bot,
        timestamp=float(message.get("date") or 0) or 0.0,
        raw=update,
    )


class TelegramAdapter(PlatformAdapter):
    """Pure-stdlib Telegram Bot long-polling adapter."""

    platform = "telegram"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = True

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        api_base: str = "https://api.telegram.org",
        opener: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.token = resolve_secret(self.config, "bot_token", "bot_token_env")
        self.bot_username = str(self.config.get("bot_username") or "")
        self.require_mention_in_groups = bool(self.config.get("require_mention_in_groups", False))
        self.poll_timeout_s = int(self.config.get("poll_timeout_s", 25))
        self.api_base = api_base.rstrip("/")
        self._opener = opener
        self._offset = 0
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._on_poll_ready: Callable[[], None] | None = None
        self._loop: ReconnectLoop | None = None
        self._static_state = "stopped"
        self._static_error: str | None = None

    def _open(self, req: urllib.request.Request, timeout: float) -> Any:
        if self._opener is not None:
            return self._opener(req, timeout=timeout)
        return net.urlopen(req, timeout=timeout)

    def _api_call(self, method: str, payload: dict[str, Any] | None = None, *, timeout: float = 35.0) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self._open(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8") or "{}")
        if not parsed.get("ok"):
            raise RuntimeError(f"Telegram API {method} failed: {parsed.get('description') or parsed}")
        return parsed.get("result")

    def _upload(
        self,
        method: str,
        field_name: str,
        fields: dict[str, str],
        filename: str,
        data: bytes,
        mime: str,
    ) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        body, content_type = encode_multipart_formdata(fields, {field_name: (filename, data, mime)})
        req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": content_type})
        with self._open(req, timeout=60.0) as resp:
            parsed = json.loads(resp.read().decode("utf-8") or "{}")
        if not parsed.get("ok"):
            raise RuntimeError(f"Telegram API {method} failed: {parsed.get('description') or parsed}")
        return parsed.get("result")

    def _download_file(self, attachment: Attachment) -> None:
        if not attachment.url:
            return
        try:
            info = self._api_call("getFile", {"file_id": attachment.url}, timeout=20.0)
            file_path = str((info or {}).get("file_path") or "")
            if not file_path:
                return
            url = f"{self.api_base}/file/bot{self.token}/{file_path.lstrip('/')}"
            req = urllib.request.Request(url, method="GET")
            with self._open(req, timeout=30.0) as resp:
                data = resp.read(MAX_DOWNLOAD_BYTES + 1)
            if len(data) <= MAX_DOWNLOAD_BYTES:
                attachment.data = data
                attachment.size = len(data)
        except Exception:  # noqa: BLE001
            pass

    def poll_once(self, *, timeout: int | None = None) -> int:
        """Fetch one batch of updates and dispatch them. Returns number of updates processed."""
        wait_s = self.poll_timeout_s if timeout is None else int(timeout)
        updates = self._api_call(
            "getUpdates",
            {"offset": self._offset, "timeout": wait_s, "allowed_updates": ["message"]},
            timeout=max(5.0, float(wait_s) + 10.0),
        )
        if self._on_poll_ready is not None:
            self._on_poll_ready()
        if not isinstance(updates, list):
            return 0
        processed = 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid = int(upd.get("update_id") or 0)
            if uid >= self._offset:
                self._offset = uid + 1
            msg = parse_telegram_update(
                upd,
                bot_username=self.bot_username,
                require_mention_in_groups=self.require_mention_in_groups,
            )
            if msg is None:
                continue
            for att in msg.attachments:
                if att.data is None and att.url:
                    self._download_file(att)
            if self._loop is not None:
                self._loop.mark_event()
            if self._on_message is not None:
                self._on_message(msg)
            processed += 1
        return processed

    def _run_poll(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        connected = False

        def _mark_connected() -> None:
            nonlocal connected
            if not connected:
                set_state("connected")
                connected = True

        self._on_poll_ready = _mark_connected
        try:
            while not stop_event.is_set():
                try:
                    self.poll_once(timeout=None if connected else 0)
                except urllib.error.HTTPError as exc:
                    if exc.code == 429:
                        retry_after = 3.0
                        try:
                            body = json.loads(exc.read().decode("utf-8") or "{}")
                            retry_after = float((body.get("parameters") or {}).get("retry_after") or retry_after)
                        except (ValueError, OSError, TypeError):
                            pass
                        stop_event.wait(max(1.0, min(60.0, retry_after)))
                        continue
                    raise
                _mark_connected()
        finally:
            self._on_poll_ready = None

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        self._on_message = on_message
        if not self.token:
            self._static_state = "error"
            self._static_error = "Telegram adapter requires bot_token."
            logger.error("ERROR: %s", self._static_error)
            return
        self._loop = ReconnectLoop(self.platform, self._run_poll)
        self._loop.start()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.stop()
        self._static_state = "stopped"

    def status(self) -> dict[str, Any]:
        if self._loop is not None:
            return self._loop.status()
        return {
            "platform": self.platform,
            "state": self._static_state,
            "error": self._static_error,
            "started_at": None,
            "last_event_at": None,
            "reconnects": 0,
        }

    def send(self, message: OutboundMessage) -> str | None:
        last_id: str | None = None
        if message.text:
            for idx, chunk in enumerate(chunk_markdown(message.text, self.max_message_chars)):
                payload: dict[str, Any] = {"chat_id": message.chat_id, "text": chunk}
                if idx == 0 and message.reply_to and message.reply_to.isdigit():
                    payload["reply_to_message_id"] = int(message.reply_to)
                result = self._api_call("sendMessage", payload)
                if isinstance(result, dict) and result.get("message_id") is not None:
                    last_id = str(result["message_id"])
        for att in message.attachments:
            if not att.data:
                continue
            mime = att.mime or mimetypes.guess_type(att.name)[0] or "application/octet-stream"
            if att.kind == "image" or mime.startswith("image/"):
                res = self._upload("sendPhoto", "photo", {"chat_id": message.chat_id}, att.name, att.data, mime)
            else:
                res = self._upload("sendDocument", "document", {"chat_id": message.chat_id}, att.name, att.data, mime)
            if isinstance(res, dict) and res.get("message_id") is not None:
                last_id = str(res["message_id"])
        return last_id

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        if not message_id or not message_id.isdigit():
            return False
        try:
            self._api_call(
                "editMessageText",
                {"chat_id": chat_id, "message_id": int(message_id), "text": text[: self.max_message_chars]},
            )
            return True
        except Exception:  # noqa: BLE001
            return False
