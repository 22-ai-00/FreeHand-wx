"""DingTalk Stream Mode WebSocket + OpenAPI/sessionWebhook adapter (no bulky SDK required)."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

from freehand import net
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 3500
DEFAULT_API_BASE = "https://api.dingtalk.com"
BOT_CALLBACK_TOPIC = "/v1.0/im/bot/messages/get"
logger = logging.getLogger(__name__)


def _load_websockets() -> Any:
    import websockets  # type: ignore[import-not-found]
    return websockets


def parse_dingtalk_message(raw_data: dict[str, Any] | str) -> InboundMessage | None:
    """Normalize a DingTalk Stream CALLBACK body into an InboundMessage, or None to ignore."""
    if isinstance(raw_data, str):
        try:
            data = json.loads(raw_data)
        except ValueError:
            return None
    elif isinstance(raw_data, dict):
        data = raw_data
    else:
        return None
    if not isinstance(data, dict):
        return None

    sender_id = str(data.get("senderStaffId") or data.get("senderId") or "").strip()
    if not sender_id:
        return None
    conv_type = str(data.get("conversationType") or "1")
    is_dm = conv_type == "1"
    chat_id = sender_id if is_dm else str(data.get("conversationId") or "").strip()
    if not chat_id:
        return None

    msgtype = str(data.get("msgtype") or "text").lower()
    text = ""
    if msgtype == "text":
        text = str((data.get("text") or {}).get("content") or "")
    elif msgtype == "richtext":
        rich = (data.get("content") or {}).get("richText") or []
        parts = [str(seg.get("text") or "") for seg in rich if isinstance(seg, dict) and seg.get("text")]
        text = " ".join(parts)
    else:
        text = str((data.get("text") or {}).get("content") or "")

    text = text.strip()
    if not text:
        return None
    return InboundMessage(
        platform="dingtalk",
        chat_id=chat_id,
        sender_id=sender_id,
        is_dm=is_dm,
        text=text,
        message_id=str(data.get("msgId") or ""),
        sender_name=str(data.get("senderNick") or ""),
        chat_name=str(data.get("conversationTitle") or ""),
        mentioned_bot=bool(data.get("isInAtList")) or (not is_dm),
        raw=data,
    )


class DingTalkAdapter(PlatformAdapter):
    """Zero-public-IP DingTalk Stream Mode adapter using pure stdlib HTTP + optional websockets."""

    platform = "dingtalk"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = False

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        api_base: str = DEFAULT_API_BASE,
        opener: Any = None,
        ws_factory: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.client_id = resolve_secret(self.config, "client_id", "client_id_env")
        self.client_secret = resolve_secret(self.config, "client_secret", "client_secret_env")
        self.robot_code = str(self.config.get("robot_code") or self.client_id)
        self.api_base = str(self.config.get("api_base") or api_base).rstrip("/")
        self._opener = opener
        self._ws_factory = ws_factory
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._loop: ReconnectLoop | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_conn: Any = None
        self._ws_lock = threading.Lock()
        self._webhooks: dict[str, str] = {}
        self._access_token = ""
        self._token_expires_at = 0.0
        self._static_state = "stopped"
        self._static_error: str | None = None

    def _open(self, req: urllib.request.Request, timeout: float) -> Any:
        if self._opener is not None:
            return self._opener(req, timeout=timeout)
        return net.urlopen(req, timeout=timeout)

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers=hdrs)
        with self._open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8") or "{}"
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}

    def open_stream_endpoint(self) -> str:
        """Negotiate a DingTalk Stream WSS endpoint + ticket."""
        body = {
            "clientId": self.client_id,
            "clientSecret": self.client_secret,
            "subscriptions": [{"type": "CALLBACK", "topic": BOT_CALLBACK_TOPIC}],
            "ua": "freehand-wx/1.0",
        }
        data = self._post_json(f"{self.api_base}/v1.0/gateway/connections/open", body)
        endpoint = str(data.get("endpoint") or "").strip()
        ticket = str(data.get("ticket") or "").strip()
        if not endpoint or not ticket:
            safe_data = {
                k: (
                    "<redacted>"
                    if any(s in str(k).lower() for s in ("ticket", "token", "secret", "password", "key"))
                    else v
                )
                for k, v in data.items()
            }
            raise RuntimeError(f"DingTalk stream negotiation failed: {safe_data}")
        sep = "&" if "?" in endpoint else "?"
        return f"{endpoint}{sep}ticket={urllib.parse.quote(ticket, safe='')}"

    def get_access_token(self) -> str:
        now = time.time()
        if self._access_token and now < self._token_expires_at:
            return self._access_token
        data = self._post_json(
            f"{self.api_base}/v1.0/oauth2/accessToken",
            {"appKey": self.client_id, "appSecret": self.client_secret},
        )
        token = str(data.get("accessToken") or "").strip()
        if not token:
            raise RuntimeError(f"DingTalk accessToken fetch failed: {data}")
        ttl = float(data.get("expireIn") or 7200)
        self._access_token = token
        self._token_expires_at = now + max(60.0, ttl - 120.0)
        return token

    def handle_stream_frame(self, frame: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """Process one DingTalk Stream frame; returns (ack_or_pong_frame, should_disconnect)."""
        if not isinstance(frame, dict):
            return None, False
        ftype = str(frame.get("type") or "").upper()
        headers = frame.get("headers") if isinstance(frame.get("headers"), dict) else {}
        msg_id = str(headers.get("messageId") or "")
        topic = str(headers.get("topic") or "")

        if ftype == "SYSTEM":
            if topic == "ping":
                return {
                    "code": 200,
                    "headers": {"messageId": msg_id, "contentType": "application/json"},
                    "message": "OK",
                    "data": frame.get("data") or "",
                }, False
            if topic == "disconnect":
                return None, True
            return None, False

        if ftype == "CALLBACK":
            raw_data = frame.get("data")
            parsed_data: dict[str, Any] | None = None
            if isinstance(raw_data, str):
                try:
                    parsed_data = json.loads(raw_data)
                except ValueError:
                    parsed_data = None
            elif isinstance(raw_data, dict):
                parsed_data = raw_data
            msg = parse_dingtalk_message(parsed_data or {})
            if msg is not None and isinstance(parsed_data, dict):
                webhook = str(parsed_data.get("sessionWebhook") or "").strip()
                if webhook:
                    with self._ws_lock:
                        self._webhooks[msg.chat_id] = webhook
                if self._loop is not None:
                    self._loop.mark_event()
                if self._on_message is not None:
                    self._on_message(msg)
            return {
                "code": 200,
                "headers": {"messageId": msg_id, "contentType": "application/json"},
                "message": "OK",
                "data": json.dumps({"response": None}),
            }, False
        return None, False

    async def _ws_session(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        wss_url = self.open_stream_endpoint()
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
                    frame = json.loads(raw)
                    ack, should_disconnect = self.handle_stream_frame(frame)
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
        if not self.client_id or not self.client_secret:
            self._static_state = "error"
            self._static_error = "DingTalk adapter requires client_id and client_secret."
            logger.error("ERROR: %s", self._static_error)
            return
        if self._ws_factory is None:
            try:
                _load_websockets()
            except ImportError:
                self._static_state = "error"
                self._static_error = (
                    "DingTalk adapter requires optional `websockets` package "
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
        with self._ws_lock:
            webhook = self._webhooks.get(message.chat_id, "")
        chunks = chunk_markdown(message.text, self.max_message_chars)
        last_id: str | None = None
        for idx, chunk in enumerate(chunks):
            title = (chunk.splitlines()[0].lstrip("# ")[:40] or "Ray")
            if webhook:
                try:
                    self._post_json(
                        webhook,
                        {"msgtype": "markdown", "markdown": {"title": title, "text": chunk}},
                    )
                    last_id = f"dt-wh-{int(time.time() * 1000)}-{idx}"
                    continue
                except Exception:  # noqa: BLE001
                    pass
            token = self.get_access_token()
            is_group = message.chat_id.startswith("cid")
            headers = {"x-acs-dingtalk-access-token": token}
            msg_param = json.dumps({"title": title, "text": chunk}, ensure_ascii=False)
            if is_group:
                res = self._post_json(
                    f"{self.api_base}/v1.0/robot/groupMessages/send",
                    {
                        "robotCode": self.robot_code,
                        "openConversationId": message.chat_id,
                        "msgKey": "sampleMarkdown",
                        "msgParam": msg_param,
                    },
                    headers=headers,
                )
            else:
                res = self._post_json(
                    f"{self.api_base}/v1.0/robot/oToMessages/batchSend",
                    {
                        "robotCode": self.robot_code,
                        "userIds": [message.chat_id],
                        "msgKey": "sampleMarkdown",
                        "msgParam": msg_param,
                    },
                    headers=headers,
                )
            last_id = str(res.get("processQueryKey") or f"dt-api-{int(time.time() * 1000)}-{idx}")
        return last_id
