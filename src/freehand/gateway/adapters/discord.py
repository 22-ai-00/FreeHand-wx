"""Discord Gateway WebSocket v10 + pure-stdlib REST adapter."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from freehand import net
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 2000
DEFAULT_API_BASE = "https://discord.com/api/v10"
DEFAULT_GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
# GUILDS (1) | GUILD_MESSAGES (512) | DIRECT_MESSAGES (4096) | MESSAGE_CONTENT (32768)
DEFAULT_INTENTS = 37377
logger = logging.getLogger(__name__)


def _load_websockets() -> Any:
    import websockets  # type: ignore[import-not-found]
    return websockets


def parse_discord_message(
    data: dict[str, Any],
    *,
    bot_user_id: str = "",
    require_mention_in_groups: bool = False,
) -> InboundMessage | None:
    """Normalize a Discord MESSAGE_CREATE payload into an InboundMessage, or None to ignore."""
    if not isinstance(data, dict):
        return None
    author = data.get("author")
    if not isinstance(author, dict) or author.get("bot") is True:
        return None
    sender_id = str(author.get("id") or "").strip()
    if not sender_id or (bot_user_id and sender_id == bot_user_id):
        return None
    chat_id = str(data.get("channel_id") or "").strip()
    if not chat_id:
        return None
    is_dm = data.get("guild_id") is None
    text = str(data.get("content") or "")
    mentioned_bot = False
    if bot_user_id:
        mentions = data.get("mentions") or []
        if any(isinstance(m, dict) and str(m.get("id") or "") == bot_user_id for m in mentions):
            mentioned_bot = True
        mention_re = re.compile(rf"<@!?{re.escape(bot_user_id)}>")
        if mention_re.search(text):
            mentioned_bot = True
            if not is_dm:
                text = mention_re.sub("", text).strip()
    if not is_dm and require_mention_in_groups and not mentioned_bot:
        return None

    attachments: list[Attachment] = []
    for raw_att in data.get("attachments") or []:
        if not isinstance(raw_att, dict):
            continue
        mime = str(raw_att.get("content_type") or "")
        kind = "image" if mime.startswith("image/") else "file"
        attachments.append(
            Attachment(
                kind=kind,
                name=str(raw_att.get("filename") or raw_att.get("id") or "file"),
                mime=mime,
                url=str(raw_att.get("url") or "") or None,
                size=int(raw_att.get("size") or 0),
            )
        )

    text = text.strip()
    if not text and not attachments:
        return None
    ref = data.get("message_reference")
    reply_to = str(ref.get("message_id")) if isinstance(ref, dict) and ref.get("message_id") else None
    sender_name = str(author.get("global_name") or author.get("username") or "")
    return InboundMessage(
        platform="discord",
        chat_id=chat_id,
        sender_id=sender_id,
        is_dm=is_dm,
        text=text,
        attachments=attachments,
        reply_to=reply_to,
        message_id=str(data.get("id") or ""),
        sender_name=sender_name,
        mentioned_bot=mentioned_bot,
        raw=data,
    )


def _normalize_emoji(emoji: str) -> str:
    val = (emoji or "").strip().upper()
    if val in ("THINKING", "EYES"):
        return "⏳"
    if val in ("OK", "DONE", "CHECK"):
        return "✅"
    return emoji.strip() or "👀"


class DiscordAdapter(PlatformAdapter):
    """Zero-public-IP Discord Gateway WebSocket v10 + stdlib REST adapter."""

    platform = "discord"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = True

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        api_base: str = DEFAULT_API_BASE,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        opener: Any = None,
        ws_factory: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.token = resolve_secret(self.config, "bot_token", "bot_token_env")
        self.api_base = str(self.config.get("api_base") or api_base).rstrip("/")
        self.gateway_url = str(self.config.get("gateway_url") or gateway_url)
        self.intents = int(self.config.get("intents") or DEFAULT_INTENTS)
        self.require_mention_in_groups = bool(self.config.get("require_mention_in_groups", False))
        self.bot_user_id = str(self.config.get("bot_user_id") or "")
        self._opener = opener
        self._ws_factory = ws_factory
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._loop: ReconnectLoop | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_conn: Any = None
        self._ws_lock = threading.Lock()
        self._seq: int | None = None
        self._static_state = "stopped"
        self._static_error: str | None = None

    def _open(self, req: urllib.request.Request, timeout: float) -> Any:
        if self._opener is not None:
            return self._opener(req, timeout=timeout)
        return net.urlopen(req, timeout=timeout)

    def _api_call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 20.0,
    ) -> Any:
        url = f"{self.api_base}/{path.lstrip('/')}"
        headers = {
            "Authorization": f"Bot {self.token}",
            "User-Agent": "FreeHand-wx (https://github.com/22-ai-00/FreeHand-wx, 1.0)",
        }
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        with self._open(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8") or "{}")

    def handle_gateway_frame(
        self,
        frame: dict[str, Any],
        set_state: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Process one Gateway WS JSON frame; returns control frames to send back."""
        if not isinstance(frame, dict):
            return []
        seq = frame.get("s")
        if isinstance(seq, int):
            self._seq = seq
        op = frame.get("op")
        data = frame.get("d")
        if op == 10:  # HELLO -> IDENTIFY
            return [{
                "op": 2,
                "d": {
                    "token": self.token,
                    "intents": self.intents,
                    "properties": {"os": "linux", "browser": "freehand-wx", "device": "freehand-wx"},
                },
            }]
        if op == 1:  # Heartbeat request
            return [{"op": 1, "d": self._seq}]
        if op == 0:  # DISPATCH
            evt = str(frame.get("t") or "")
            if evt == "READY" and isinstance(data, dict):
                user = data.get("user") or {}
                if isinstance(user, dict) and user.get("id"):
                    self.bot_user_id = str(user["id"])
                if set_state is not None:
                    set_state("connected")
            elif evt == "MESSAGE_CREATE" and isinstance(data, dict):
                msg = parse_discord_message(
                    data,
                    bot_user_id=self.bot_user_id,
                    require_mention_in_groups=self.require_mention_in_groups,
                )
                if msg is not None:
                    if self._loop is not None:
                        self._loop.mark_event()
                    if self._on_message is not None:
                        self._on_message(msg)
        return []

    async def _ws_session(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        if self._ws_factory is not None:
            conn_ctx = self._ws_factory(self.gateway_url)
        else:
            ws_mod = _load_websockets()
            conn_ctx = ws_mod.connect(self.gateway_url, open_timeout=15.0, close_timeout=2.0)

        hb_task: asyncio.Task[None] | None = None
        async with conn_ctx as ws:
            with self._ws_lock:
                self._ws_conn = ws

            async def _heartbeat(interval_s: float) -> None:
                while not stop_event.is_set():
                    await asyncio.sleep(interval_s)
                    if stop_event.is_set():
                        break
                    await ws.send(json.dumps({"op": 1, "d": self._seq}))

            try:
                while not stop_event.is_set():
                    raw = await ws.recv()
                    if not raw:
                        break
                    frame = json.loads(raw)
                    op = frame.get("op")
                    if op == 10 and isinstance(frame.get("d"), dict):
                        interval_ms = float(frame["d"].get("heartbeat_interval") or 41250.0)
                        if hb_task is not None:
                            hb_task.cancel()
                        hb_task = asyncio.create_task(_heartbeat(max(0.05, interval_ms / 1000.0)))
                    if op in (7, 9):  # RECONNECT / INVALID_SESSION
                        break
                    for reply in self.handle_gateway_frame(frame, set_state=set_state):
                        await ws.send(json.dumps(reply))
            finally:
                if hb_task is not None:
                    hb_task.cancel()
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
        if not self.token:
            self._static_state = "error"
            self._static_error = "Discord adapter requires bot_token."
            logger.error("ERROR: %s", self._static_error)
            return
        if self._ws_factory is None:
            try:
                _load_websockets()
            except ImportError:
                self._static_state = "error"
                self._static_error = (
                    "Discord adapter requires optional `websockets` package "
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

    def trigger_typing(self, chat_id: str) -> None:
        try:
            self._api_call("POST", f"channels/{urllib.parse.quote(chat_id, safe='')}/typing", {})
        except Exception:  # noqa: BLE001
            pass

    def send(self, message: OutboundMessage) -> str | None:
        if not message.text:
            return None
        if message.progress:
            self.trigger_typing(message.chat_id)
        last_id: str | None = None
        path = f"channels/{urllib.parse.quote(message.chat_id, safe='')}/messages"
        for idx, chunk in enumerate(chunk_markdown(message.text, self.max_message_chars)):
            payload: dict[str, Any] = {"content": chunk}
            if idx == 0 and message.reply_to:
                payload["message_reference"] = {"message_id": str(message.reply_to)}
            res = self._api_call("POST", path, payload)
            if isinstance(res, dict) and res.get("id"):
                last_id = str(res["id"])
        return last_id

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        if not message_id:
            return False
        path = (
            f"channels/{urllib.parse.quote(chat_id, safe='')}/messages/"
            f"{urllib.parse.quote(message_id, safe='')}"
        )
        try:
            self._api_call("PATCH", path, {"content": text[: self.max_message_chars]})
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, chat_id: str, message_id: str) -> bool:
        if not message_id:
            return False
        path = (
            f"channels/{urllib.parse.quote(chat_id, safe='')}/messages/"
            f"{urllib.parse.quote(message_id, safe='')}"
        )
        try:
            self._api_call("DELETE", path)
            return True
        except Exception:  # noqa: BLE001
            return False

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        if not message_id:
            return False
        encoded = urllib.parse.quote(_normalize_emoji(emoji), safe="")
        path = (
            f"channels/{urllib.parse.quote(chat_id, safe='')}/messages/"
            f"{urllib.parse.quote(message_id, safe='')}/reactions/{encoded}/@me"
        )
        try:
            self._api_call("PUT", path)
            return True
        except Exception:  # noqa: BLE001
            return False
