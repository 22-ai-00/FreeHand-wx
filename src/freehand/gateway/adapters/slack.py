"""Slack Socket Mode WebSocket + pure-stdlib Web API adapter."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import urllib.request
from typing import Any, Callable

from freehand import net
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 3800
DEFAULT_API_BASE = "https://slack.com/api"
_IGNORED_SUBTYPES = frozenset({"bot_message", "message_changed", "message_deleted", "channel_join", "channel_leave"})
logger = logging.getLogger(__name__)


def _load_websockets() -> Any:
    import websockets  # type: ignore[import-not-found]
    return websockets


def parse_slack_event(
    payload: dict[str, Any],
    *,
    bot_user_id: str = "",
    require_mention_in_groups: bool = False,
) -> InboundMessage | None:
    """Normalize a Slack Socket Mode events_api envelope or event dict into InboundMessage."""
    if not isinstance(payload, dict):
        return None
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    if not isinstance(event, dict):
        return None
    etype = str(event.get("type") or "")
    if etype not in ("message", "app_mention"):
        return None
    if event.get("bot_id") or str(event.get("subtype") or "") in _IGNORED_SUBTYPES:
        return None
    sender_id = str(event.get("user") or "").strip()
    if not sender_id or (bot_user_id and sender_id == bot_user_id):
        return None
    chat_id = str(event.get("channel") or "").strip()
    if not chat_id:
        return None
    channel_type = str(event.get("channel_type") or "").lower()
    is_dm = channel_type == "im" or chat_id.startswith("D")
    text = str(event.get("text") or "")
    mentioned_bot = etype == "app_mention"
    if bot_user_id and text:
        mention_re = re.compile(rf"<@{re.escape(bot_user_id)}>")
        if mention_re.search(text):
            mentioned_bot = True
            if not is_dm:
                text = mention_re.sub("", text).strip()
    if not is_dm and require_mention_in_groups and not mentioned_bot:
        return None

    attachments: list[Attachment] = []
    for raw_file in event.get("files") or []:
        if not isinstance(raw_file, dict):
            continue
        mime = str(raw_file.get("mimetype") or "")
        kind = "image" if mime.startswith("image/") else "file"
        attachments.append(
            Attachment(
                kind=kind,
                name=str(raw_file.get("name") or raw_file.get("id") or "file"),
                mime=mime,
                url=str(raw_file.get("url_private_download") or raw_file.get("url_private") or "") or None,
                size=int(raw_file.get("size") or 0),
            )
        )

    text = text.strip()
    if not text and not attachments:
        return None
    msg_ts = str(event.get("ts") or "")
    thread_ts = str(event.get("thread_ts") or "") or None
    return InboundMessage(
        platform="slack",
        chat_id=chat_id,
        sender_id=sender_id,
        is_dm=is_dm,
        text=text,
        attachments=attachments,
        reply_to=thread_ts or (msg_ts if not is_dm and msg_ts else None),
        message_id=msg_ts,
        mentioned_bot=mentioned_bot,
        raw=event,
    )


def _slack_emoji(emoji: str) -> str:
    val = (emoji or "").strip().upper()
    if val in ("THINKING", "EYES"):
        return "hourglass_flowing_sand"
    if val in ("OK", "DONE", "CHECK"):
        return "white_check_mark"
    return emoji.strip().strip(":") or "eyes"


class SlackAdapter(PlatformAdapter):
    """Zero-public-IP Slack Socket Mode WebSocket + stdlib Web API adapter."""

    platform = "slack"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = True

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        api_base: str = DEFAULT_API_BASE,
        opener: Any = None,
        ws_factory: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.app_token = resolve_secret(self.config, "app_token", "app_token_env")
        self.bot_token = resolve_secret(self.config, "bot_token", "bot_token_env")
        self.api_base = str(self.config.get("api_base") or api_base).rstrip("/")
        self.require_mention_in_groups = bool(self.config.get("require_mention_in_groups", False))
        self.bot_user_id = str(self.config.get("bot_user_id") or "")
        self._opener = opener
        self._ws_factory = ws_factory
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._loop: ReconnectLoop | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_conn: Any = None
        self._ws_lock = threading.Lock()
        self._static_state = "stopped"
        self._static_error: str | None = None

    def _open(self, req: urllib.request.Request, timeout: float) -> Any:
        if self._opener is not None:
            return self._opener(req, timeout=timeout)
        return net.urlopen(req, timeout=timeout)

    def _api_call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        use_app_token: bool = False,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        token = self.app_token if use_app_token else self.bot_token
        url = f"{self.api_base}/{method.lstrip('/')}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        with self._open(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8") or "{}")
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            raise RuntimeError(f"Slack API {method} failed: {(parsed or {}).get('error') or parsed}")
        return parsed

    def open_socket_url(self) -> str:
        """Request a temporary Socket Mode WSS URL via apps.connections.open."""
        data = self._api_call("apps.connections.open", {}, use_app_token=True)
        url = str(data.get("url") or "").strip()
        if not url:
            raise RuntimeError("Slack apps.connections.open returned no url.")
        return url

    def _discover_bot_user(self) -> None:
        if self.bot_user_id:
            return
        try:
            data = self._api_call("auth.test", {})
            if data.get("user_id"):
                self.bot_user_id = str(data["user_id"])
        except Exception:  # noqa: BLE001
            pass

    def handle_envelope(self, envelope: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """Handle one Socket Mode envelope; returns (ack_payload, should_disconnect)."""
        if not isinstance(envelope, dict):
            return None, False
        env_id = envelope.get("envelope_id")
        ack = {"envelope_id": env_id} if env_id else None
        etype = str(envelope.get("type") or "")
        if etype == "disconnect":
            return ack, True
        if etype == "events_api" and isinstance(envelope.get("payload"), dict):
            msg = parse_slack_event(
                envelope["payload"],
                bot_user_id=self.bot_user_id,
                require_mention_in_groups=self.require_mention_in_groups,
            )
            if msg is not None:
                if self._loop is not None:
                    self._loop.mark_event()
                if self._on_message is not None:
                    self._on_message(msg)
        return ack, False

    async def _ws_session(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        self._discover_bot_user()
        wss_url = self.open_socket_url()
        if self._ws_factory is not None:
            conn_ctx = self._ws_factory(wss_url)
        else:
            ws_mod = _load_websockets()
            conn_ctx = ws_mod.connect(wss_url, open_timeout=15.0, close_timeout=2.0)

        async with conn_ctx as ws:
            with self._ws_lock:
                self._ws_conn = ws
            set_state("connected")
            try:
                while not stop_event.is_set():
                    raw = await ws.recv()
                    if not raw:
                        break
                    envelope = json.loads(raw)
                    ack, should_disconnect = self.handle_envelope(envelope)
                    if ack is not None:
                        await ws.send(json.dumps(ack))
                    if should_disconnect:
                        break
            finally:
                with self._ws_lock:
                    if self._ws_conn is ws:
                        self._ws_conn = None

    def _run_ws(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        run_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(run_loop)
        with self._ws_lock:
            self._ws_loop = run_loop
        try:
            run_loop.run_until_complete(self._ws_session(stop_event, set_state))
        finally:
            pending = asyncio.all_tasks(run_loop)
            for task in pending:
                task.cancel()
            if pending:
                run_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            run_loop.close()
            with self._ws_lock:
                if self._ws_loop is run_loop:
                    self._ws_loop = None

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        self._on_message = on_message
        if not self.app_token or not self.bot_token:
            self._static_state = "error"
            self._static_error = "Slack adapter requires both app_token (xapp-) and bot_token (xoxb-)."
            logger.error("ERROR: %s", self._static_error)
            return
        if self._ws_factory is None:
            try:
                _load_websockets()
            except ImportError:
                self._static_state = "error"
                self._static_error = (
                    "Slack adapter requires optional `websockets` package "
                    "(install with `freehand-ai[channels]`)."
                )
                logger.error("ERROR: %s", self._static_error)
                return
        self._loop = ReconnectLoop(self.platform, self._run_ws)
        self._loop.start()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.stop_event.set()
            with self._ws_lock:
                ws_loop = self._ws_loop
                ws_conn = self._ws_conn
            if ws_loop is not None and ws_conn is not None and not ws_loop.is_closed():
                try:
                    asyncio.run_coroutine_threadsafe(ws_conn.close(), ws_loop)
                except RuntimeError:
                    pass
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
        if not message.text:
            return None
        last_ts: str | None = None
        for idx, chunk in enumerate(chunk_markdown(message.text, self.max_message_chars)):
            payload: dict[str, Any] = {"channel": message.chat_id, "text": chunk}
            if message.reply_to and idx == 0:
                payload["thread_ts"] = str(message.reply_to)
            elif message.reply_to:
                payload["thread_ts"] = str(message.reply_to)
            res = self._api_call("chat.postMessage", payload)
            if res.get("ts"):
                last_ts = str(res["ts"])
        return last_ts

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        if not message_id:
            return False
        try:
            self._api_call("chat.update", {
                "channel": chat_id,
                "ts": str(message_id),
                "text": text[: self.max_message_chars],
            })
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, chat_id: str, message_id: str) -> bool:
        if not message_id:
            return False
        try:
            self._api_call("chat.delete", {"channel": chat_id, "ts": str(message_id)})
            return True
        except Exception:  # noqa: BLE001
            return False

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        if not message_id:
            return False
        try:
            self._api_call("reactions.add", {
                "channel": chat_id,
                "timestamp": str(message_id),
                "name": _slack_emoji(emoji),
            })
            return True
        except Exception:  # noqa: BLE001
            return False
