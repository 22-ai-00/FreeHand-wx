"""Pure-stdlib Email (IMAP/SMTP) adapter with threaded replies and zero extra dependencies."""
from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage
from typing import Any, Callable

from freehand.gateway.base import ReconnectLoop
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 32000
logger = logging.getLogger(__name__)


def _decode_text_part(msg: email.message.Message) -> str:
    if msg.is_multipart():
        plain_parts: list[str] = []
        for part in msg.walk():
            disp = str(part.get_content_disposition() or "").lower()
            if disp == "attachment":
                continue
            if part.get_content_type() == "text/plain":
                try:
                    plain_parts.append(str(part.get_content()))
                except Exception:  # noqa: BLE001
                    payload = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    plain_parts.append(payload.decode(charset, errors="replace"))
        return "\n".join(p.strip() for p in plain_parts if p.strip()).strip()
    try:
        return str(msg.get_content()).strip()
    except Exception:  # noqa: BLE001
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace").strip()


def _extract_attachments(msg: email.message.Message) -> list[Attachment]:
    out: list[Attachment] = []
    if not msg.is_multipart():
        return out
    for part in msg.walk():
        disp = str(part.get_content_disposition() or "").lower()
        name = part.get_filename()
        if disp != "attachment" and not name:
            continue
        data = part.get_payload(decode=True) or b""
        mime = str(part.get_content_type() or "application/octet-stream")
        kind = "image" if mime.startswith("image/") else "file"
        out.append(Attachment(kind=kind, name=str(name or "attachment"), mime=mime, data=data, size=len(data)))
    return out


def parse_email_bytes(raw_bytes: bytes, *, own_address: str = "") -> InboundMessage | None:
    """Parse raw RFC822 email bytes into an InboundMessage, skipping own/auto-submitted mail."""
    if not raw_bytes:
        return None
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    sender_name, sender_addr = email.utils.parseaddr(str(msg.get("From") or ""))
    sender_addr = sender_addr.strip().lower()
    if not sender_addr or "@" not in sender_addr:
        return None
    if own_address and sender_addr == own_address.strip().lower():
        return None
    auto_sub = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return None
    precedence = str(msg.get("Precedence") or "").strip().lower()
    if precedence in ("bulk", "junk", "list"):
        return None

    subject = str(msg.get("Subject") or "").strip()
    body = _decode_text_part(msg)
    attachments = _extract_attachments(msg)
    if not body and not subject and not attachments:
        return None
    text = body or subject
    if subject and body and not subject.lower().startswith("re:"):
        text = f"[Subject: {subject}]\n\n{body}"

    message_id = str(msg.get("Message-ID") or "").strip()
    refs = str(msg.get("References") or "").strip()
    in_reply_to = str(msg.get("In-Reply-To") or "").strip() or None
    return InboundMessage(
        platform="email",
        chat_id=sender_addr,
        sender_id=sender_addr,
        is_dm=True,
        text=text.strip(),
        attachments=attachments,
        reply_to=in_reply_to,
        message_id=message_id,
        sender_name=sender_name.strip(),
        raw={
            "subject": subject,
            "message_id": message_id,
            "references": refs,
            "in_reply_to": in_reply_to or "",
        },
    )


class EmailAdapter(PlatformAdapter):
    """Pure-stdlib IMAP polling + SMTP TLS/SSL threaded email adapter."""

    platform = "email"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = False

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        imap_factory: Any = None,
        smtp_factory: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.imap_host = resolve_secret(self.config, "imap_host", "imap_host_env")
        self.imap_port = int(self.config.get("imap_port") or 993)
        self.smtp_host = resolve_secret(self.config, "smtp_host", "smtp_host_env")
        self.smtp_port = int(self.config.get("smtp_port") or 465)
        self.address = resolve_secret(self.config, "address", "address_env").lower()
        self.password = resolve_secret(self.config, "password", "password_env")
        self.folder = str(self.config.get("folder") or "INBOX")
        self.poll_interval_s = max(1.0, float(self.config.get("poll_interval_s") or 30.0))
        self.use_starttls = bool(self.config.get("use_starttls", self.smtp_port == 587))
        self._imap_factory = imap_factory
        self._smtp_factory = smtp_factory
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._on_poll_ready: Callable[[], None] | None = None
        self._loop: ReconnectLoop | None = None
        self._threads: dict[str, dict[str, str]] = {}
        self._lock = threading.Lock()
        self._static_state = "stopped"
        self._static_error: str | None = None

    def _connect_imap(self) -> Any:
        if self._imap_factory is not None:
            return self._imap_factory(self.imap_host, self.imap_port)
        return imaplib.IMAP4_SSL(
            self.imap_host,
            self.imap_port,
            ssl_context=ssl.create_default_context(),
            timeout=30,
        )

    def _connect_smtp(self) -> Any:
        if self._smtp_factory is not None:
            return self._smtp_factory(self.smtp_host, self.smtp_port)
        ctx = ssl.create_default_context()
        if self.use_starttls:
            client = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
            client.starttls(context=ctx)
            return client
        return smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=30, context=ctx)

    def poll_once(self) -> int:
        """Fetch UNSEEN messages from IMAP and dispatch parsed InboundMessages."""
        client = self._connect_imap()
        processed = 0
        try:
            client.login(self.address, self.password)
            client.select(self.folder)
            status, data = client.search(None, "UNSEEN")
            if self._on_poll_ready is not None:
                self._on_poll_ready()
            if status != "OK" or not data or not data[0]:
                return 0
            for uid in data[0].split():
                f_status, parts = client.fetch(uid, "(RFC822)")
                if f_status != "OK" or not parts:
                    continue
                raw_bytes = b""
                for item in parts:
                    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                        raw_bytes = bytes(item[1])
                        break
                parsed = parse_email_bytes(raw_bytes, own_address=self.address)
                if parsed is None:
                    continue
                if parsed.raw:
                    with self._lock:
                        self._threads[parsed.chat_id] = {
                            "subject": str(parsed.raw.get("subject") or ""),
                            "message_id": str(parsed.raw.get("message_id") or ""),
                            "references": str(parsed.raw.get("references") or ""),
                        }
                if self._loop is not None:
                    self._loop.mark_event()
                if self._on_message is not None:
                    self._on_message(parsed)
                processed += 1
        finally:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass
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
                self.poll_once()
                _mark_connected()
                stop_event.wait(self.poll_interval_s)
        finally:
            self._on_poll_ready = None

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        self._on_message = on_message
        if not (self.imap_host and self.smtp_host and self.address and self.password):
            self._static_state = "error"
            self._static_error = "Email adapter requires imap_host, smtp_host, address, and password."
            logger.error("ERROR: %s", self._static_error)
            return
        self._loop = ReconnectLoop(self.platform, self._run_poll)
        self._loop.start()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.stop(timeout=2.0)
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
        target = (message.chat_id or "").strip().lower()
        if not target or "@" not in target or not message.text:
            return None
        with self._lock:
            thread = dict(self._threads.get(target) or {})
        meta_subject = str((message.metadata or {}).get("subject") or "").strip()
        if meta_subject:
            subject = meta_subject
        elif thread.get("subject"):
            prev = thread["subject"]
            subject = prev if prev.lower().startswith("re:") else f"Re: {prev}"
        else:
            subject = "Ray Assistant Notification"

        email_msg = EmailMessage()
        email_msg["From"] = self.address
        email_msg["To"] = target
        email_msg["Subject"] = subject
        msg_id = email.utils.make_msgid(domain="freehand.local")
        email_msg["Message-ID"] = msg_id
        parent_id = message.reply_to or thread.get("message_id") or ""
        if parent_id:
            email_msg["In-Reply-To"] = parent_id
            prev_refs = thread.get("references") or ""
            refs = f"{prev_refs} {parent_id}".strip() if parent_id not in prev_refs else prev_refs
            email_msg["References"] = refs
        email_msg.set_content(message.text)

        client = self._connect_smtp()
        try:
            client.login(self.address, self.password)
            client.send_message(email_msg)
        finally:
            try:
                client.quit()
            except Exception:  # noqa: BLE001
                pass
        return msg_id
