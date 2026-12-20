"""Feishu / Lark WebSocket long-connection adapter (optional `lark-oapi` dependency).

Zero public IP required. All event parsing helpers are pure Python so they are unit-testable
without installing `lark-oapi`; the SDK is imported lazily only when starting the adapter.
"""
from __future__ import annotations

import asyncio
import inspect
import io
import json
import mimetypes
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from freehand import net
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

MAX_MESSAGE_CHARS = 3800
_MENTION_RE = re.compile(r"@_user_\d+\s*")
_WS_LOOP_LOCK = threading.Lock()
_MARKDOWN_RE = re.compile(
    r"(```|`[^`\n]+`|^\s{0,3}#{1,6}\s+|^\s*(?:[-*+]|\d+\.)\s+|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?://|^\s*>\s+)",
    re.MULTILINE,
)


def transcribe_audio_file(
    path: Path,
    *,
    cmd_template: str | None = None,
    timeout: float = 60.0,
) -> str:
    """Optionally transcribe a local audio file via `FREEHAND_AUDIO_TRANSCRIBE_CMD` (shell=False)."""
    template = os.environ.get("FREEHAND_AUDIO_TRANSCRIBE_CMD", "") if cmd_template is None else cmd_template
    template = str(template or "").strip()
    if not template:
        return ""
    try:
        tokens = shlex.split(template)
    except ValueError:
        return ""
    if not tokens:
        return ""
    path_str = str(path)
    if any("{path}" in tok for tok in tokens):
        argv = [tok.replace("{path}", path_str) for tok in tokens]
    else:
        argv = [*tokens, path_str]
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout)),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def has_markdown_formatting(text: str) -> bool:
    """True when *text* uses Markdown syntax that benefits from Feishu interactive card rendering."""
    return bool(text and _MARKDOWN_RE.search(text))


def build_markdown_card(text: str) -> dict[str, Any]:
    """Build a Feishu schema 2.0 interactive card containing a single markdown element."""
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "body": {"elements": [{"tag": "markdown", "content": text}]},
    }


class FeishuApiError(RuntimeError):
    """Raised when a Feishu Open Platform HTTP or WebSocket negotiation call fails."""

    def __init__(self, msg: str, *, code: int | None = None) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


def _format_ws_error(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    raw = str(exc).strip() or type(exc).__name__
    detail = f"{type(exc).__name__} (code={code}): {raw}" if code is not None else f"{type(exc).__name__}: {raw}"
    low = raw.lower()
    if any(k in low for k in ("long connection", "长连接", "event", "subscription", "subscribe", "ws", "callback")):
        return (
            f"{detail} — enable Event Subscription -> Long Connection (长连接) "
            "and subscribe to `im.message.receive_v1` in Feishu Open Platform."
        )
    if code in (10003, 10014, 10200, 1000040350, 1000040351) or "app_secret" in low or "invalid app" in low:
        return f"{detail} — check FEISHU_APP_ID / FEISHU_APP_SECRET and app activation status."
    return detail


def extract_post_content(raw_json: dict[str, Any]) -> tuple[str, list[Attachment]]:
    """Flatten a Feishu `post` rich-text payload into plain Markdown plus image/file attachments."""
    body = raw_json
    for locale in ("zh_cn", "en_us", "ja_jp"):
        candidate = raw_json.get(locale)
        if isinstance(candidate, dict):
            body = candidate
            break
    lines: list[str] = []
    attachments: list[Attachment] = []
    title = str(body.get("title") or "").strip()
    if title:
        lines.append(f"# {title}")
    content = body.get("content")
    if not isinstance(content, list):
        return "\n".join(lines).strip(), attachments
    for paragraph in content:
        if not isinstance(paragraph, list):
            continue
        parts: list[str] = []
        for node in paragraph:
            if not isinstance(node, dict):
                continue
            tag = str(node.get("tag") or "")
            if tag in ("text", "md"):
                parts.append(str(node.get("text") or ""))
            elif tag == "a":
                label = str(node.get("text") or node.get("href") or "")
                href = str(node.get("href") or "")
                parts.append(f"[{label}]({href})" if href else label)
            elif tag == "at":
                user_name = str(node.get("user_name") or node.get("user_id") or "")
                if user_name:
                    parts.append(f"@{user_name}")
            elif tag == "code_block":
                lang = str(node.get("language") or "")
                code = str(node.get("text") or "")
                parts.append(f"\n```{lang}\n{code}\n```\n")
            elif tag == "img":
                image_key = str(node.get("image_key") or "")
                if image_key:
                    attachments.append(Attachment(kind="image", name=f"{image_key}.png", mime="image/png",
                                                  url=image_key))
            elif tag in ("media", "file"):
                file_key = str(node.get("file_key") or "")
                file_name = str(node.get("file_name") or file_key or "attachment")
                if file_key:
                    attachments.append(Attachment(kind="file", name=file_name, url=file_key))
        line = "".join(parts).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip(), attachments


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def parse_feishu_event(
    event: dict[str, Any],
    *,
    max_age_s: float = 300.0,
    now: float | None = None,
    require_mention_in_groups: bool = True,
    bot_open_id: str = "",
) -> InboundMessage | None:
    """Normalize a Feishu `im.message.receive_v1` event payload into an InboundMessage, or None to ignore."""
    if not isinstance(event, dict):
        return None
    inner = event.get("event") if isinstance(event.get("event"), dict) else event
    sender = inner.get("sender") if isinstance(inner.get("sender"), dict) else {}
    message = inner.get("message") if isinstance(inner.get("message"), dict) else {}
    if not message:
        return None
    # Ignore messages sent by apps/bots to prevent self-reply loops.
    if str(sender.get("sender_type") or "").lower() == "app":
        return None
    sender_ids = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    sender_id = str(sender_ids.get("open_id") or sender_ids.get("user_id") or sender_ids.get("union_id") or "").strip()
    chat_id = str(message.get("chat_id") or "").strip()
    message_id = str(message.get("message_id") or "").strip()
    if not sender_id or not chat_id:
        return None

    # Drop stale replayed events emitted during long-connection reconnects.
    raw_create = message.get("create_time")
    ts = time.time() if now is None else float(now)
    if raw_create is not None:
        try:
            created_ms = float(raw_create)
            created_s = created_ms / 1000.0 if created_ms > 1e11 else created_ms
        except (TypeError, ValueError):
            created_s = ts
        if max_age_s > 0 and (ts - created_s) > max_age_s:
            return None
    else:
        created_s = ts

    chat_type = str(message.get("chat_type") or "p2p").lower()
    is_dm = chat_type == "p2p"
    mentions = message.get("mentions") if isinstance(message.get("mentions"), list) else []
    mentioned_bot = False
    if mentions:
        if bot_open_id:
            mentioned_bot = any(
                isinstance(m, dict) and isinstance(m.get("id"), dict) and m["id"].get("open_id") == bot_open_id
                for m in mentions
            )
        else:
            mentioned_bot = True
    if not is_dm and require_mention_in_groups and not mentioned_bot:
        return None

    msg_type = str(message.get("message_type") or "text").lower()
    payload = _as_dict(message.get("content"))
    text = ""
    attachments: list[Attachment] = []
    if msg_type == "text":
        text = str(payload.get("text") or "")
    elif msg_type == "post":
        text, attachments = extract_post_content(payload)
    elif msg_type == "image":
        key = str(payload.get("image_key") or "")
        if key:
            attachments.append(Attachment(kind="image", name=f"{key}.png", mime="image/png", url=key))
    elif msg_type == "audio":
        key = str(payload.get("file_key") or "")
        name = str(payload.get("file_name") or (f"{key}.opus" if key else "audio.opus"))
        if key:
            attachments.append(Attachment(kind="audio", name=name, mime="audio/opus", url=key))
    elif msg_type == "media":
        key = str(payload.get("file_key") or "")
        name = str(payload.get("file_name") or (f"{key}.mp4" if key else "media.mp4"))
        if key:
            attachments.append(Attachment(kind="file", name=name, mime="video/mp4", url=key))
    elif msg_type == "file":
        key = str(payload.get("file_key") or "")
        name = str(payload.get("file_name") or key or "file")
        if key:
            attachments.append(Attachment(kind="file", name=name, url=key))
    else:
        text = f"[{msg_type} message]"

    if not is_dm and mentioned_bot:
        text = _MENTION_RE.sub("", text).strip()
    else:
        text = text.strip()
    if not text and not attachments:
        return None

    reply_to = str(message.get("parent_id") or message.get("root_id") or "").strip() or None
    return InboundMessage(
        platform="feishu",
        chat_id=chat_id,
        sender_id=sender_id,
        is_dm=is_dm,
        text=text,
        attachments=attachments,
        reply_to=reply_to,
        message_id=message_id,
        mentioned_bot=mentioned_bot,
        timestamp=created_s,
        raw=inner,
    )


def _emoji_type(emoji: str) -> str:
    mapping = {
        "THINKING": "THINKING",
        "OK": "OK",
        "DONE": "DONE",
        "EYES": "OnIt",
        "ERROR": "CrossMark",
    }
    return mapping.get(emoji.upper(), emoji)


class FeishuAdapter(PlatformAdapter):
    """Feishu / Lark WS long-connection adapter using the optional official `lark-oapi` SDK."""

    platform = "feishu"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = True

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        client: Any = None,
        lark_module: Any = None,
        opener: Any = None,
    ) -> None:
        self.config = dict(config or {})
        self.app_id = resolve_secret(self.config, "app_id", "app_id_env")
        self.app_secret = resolve_secret(self.config, "app_secret", "app_secret_env")
        self.domain = str(self.config.get("domain") or "feishu").lower()
        self.require_mention_in_groups = self.config.get("require_mention_in_groups", True) is not False
        self.max_age_s = float(self.config.get("max_age_s", 300.0))
        self.bot_open_id = str(self.config.get("bot_open_id") or "")
        self._client = client
        self._lark = lark_module
        self._opener = opener or net.urlopen
        self._tenant_token: str = ""
        self._tenant_token_expires_at: float = 0.0
        self._bot_info: dict[str, Any] = {}
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._loop: ReconnectLoop | None = None
        self._static_state = "stopped"
        self._static_error: str | None = None
        self._progress_ids: dict[str, list[str]] = {}
        self._deleted_ids: list[str] = []
        self._lock = threading.Lock()

    def _base_url(self) -> str:
        if self._lark is not None:
            return self._domain_url(self._lark).rstrip("/")
        if self.domain == "lark":
            return "https://open.larksuite.com"
        return "https://open.feishu.cn"

    def _http_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        bearer: str = "",
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        url = f"{self._base_url()}{path}"
        headers: dict[str, str] = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            code: int | None = None
            msg = raw_err[:240] or str(exc)
            try:
                parsed_err = json.loads(raw_err)
                if isinstance(parsed_err, dict):
                    code = parsed_err.get("code")
                    msg = str(parsed_err.get("msg") or msg)
            except ValueError:
                pass
            raise FeishuApiError(f"Feishu HTTP {exc.code}: {msg}", code=code) from None
        except (OSError, urllib.error.URLError) as exc:
            raise FeishuApiError(f"Feishu request failed: {exc}") from None
        try:
            parsed = json.loads((raw or b"{}").decode("utf-8"))
        except ValueError as exc:
            raise FeishuApiError(f"Feishu returned invalid JSON: {exc}") from None
        if not isinstance(parsed, dict):
            raise FeishuApiError("Feishu returned unexpected non-object JSON response.")
        code_val = parsed.get("code")
        if code_val not in (None, 0):
            raise FeishuApiError(str(parsed.get("msg") or f"code={code_val}"), code=int(code_val))
        return parsed

    def get_tenant_access_token(self, *, force_refresh: bool = False) -> str:
        """Fetch and cache the app's tenant_access_token via pure stdlib HTTP."""
        if not self.app_id or not self.app_secret:
            raise FeishuApiError("Feishu adapter requires app_id and app_secret.")
        now = time.time()
        with self._lock:
            if not force_refresh and self._tenant_token and now < self._tenant_token_expires_at:
                return self._tenant_token
        data = self._http_json(
            "POST",
            "/open-apis/auth/v3/tenant_access_token/internal",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        token = str(data.get("tenant_access_token") or "").strip()
        if not token:
            raise FeishuApiError("Feishu token response omitted tenant_access_token.")
        try:
            expire_s = float(data.get("expire") or 7200.0)
        except (TypeError, ValueError):
            expire_s = 7200.0
        ttl = max(60.0, expire_s - 60.0)
        with self._lock:
            self._tenant_token = token
            self._tenant_token_expires_at = time.time() + ttl
        return token

    def fetch_bot_info(self) -> dict[str, Any]:
        """Fetch bot identity from GET /open-apis/bot/v3/info and populate bot_open_id when unset."""
        token = self.get_tenant_access_token()
        data = self._http_json("GET", "/open-apis/bot/v3/info", bearer=token)
        bot = data.get("bot") if isinstance(data.get("bot"), dict) else {}
        with self._lock:
            self._bot_info = dict(bot)
            open_id = str(bot.get("open_id") or "").strip()
            if open_id and not self.bot_open_id:
                self.bot_open_id = open_id
        return dict(bot)

    def _load_lark(self) -> Any:
        if self._lark is not None:
            return self._lark
        import lark_oapi as lark  # type: ignore[import-not-found]
        return lark

    def _domain_url(self, lark: Any) -> str:
        if self.domain == "lark":
            return getattr(lark, "LARK_DOMAIN", "https://open.larksuite.com")
        return getattr(lark, "FEISHU_DOMAIN", "https://open.feishu.cn")

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        lark = self._load_lark()
        self._client = (
            lark.Client.builder()
            .app_id(self.app_id)
            .app_secret(self.app_secret)
            .domain(self._domain_url(lark))
            .build()
        )
        return self._client

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        self._on_message = on_message
        if not self.app_id or not self.app_secret:
            with self._lock:
                self._static_state = "error"
                self._static_error = "Feishu adapter requires app_id and app_secret."
            return
        try:
            self._load_lark()
        except ImportError:
            with self._lock:
                self._static_state = "error"
                self._static_error = (
                    "Feishu adapter requires optional package 'lark-oapi' (uv pip install lark-oapi)."
                )
            return
        self._loop = ReconnectLoop(self.platform, self._run_ws)
        self._loop.start()

    def stop(self) -> None:
        if self._loop is not None:
            self._loop.stop()
        with self._lock:
            self._static_state = "stopped"

    def status(self) -> dict[str, Any]:
        if self._loop is not None:
            st = self._loop.status()
        else:
            with self._lock:
                st = {
                    "platform": self.platform,
                    "state": self._static_state,
                    "error": self._static_error,
                    "started_at": None,
                    "last_event_at": None,
                    "reconnects": 0,
                }
        with self._lock:
            bot_name = str(self._bot_info.get("app_name") or "").strip()
            bot_open_id = self.bot_open_id
        if bot_name:
            st["bot_name"] = bot_name
        if bot_open_id:
            st["bot_open_id"] = bot_open_id
        return st

    def _download_resource(self, message_id: str, attachment: Attachment) -> None:
        if not attachment.url or not message_id:
            return
        rtype = "image" if attachment.kind == "image" else "file"
        if self._client is not None:
            try:
                lark = self._load_lark()
                req = (
                    lark.api.im.v1.GetMessageResourceRequest.builder()
                    .message_id(message_id)
                    .file_key(attachment.url)
                    .type(rtype)
                    .build()
                )
                resp = self._client.im.v1.message_resource.get(req)
                if resp.success() and resp.file is not None:
                    data = resp.file.read()
                    if isinstance(data, bytes):
                        attachment.data = data
                        attachment.size = len(data)
                        return
            except Exception:  # noqa: BLE001
                pass
        if not (self.app_id and self.app_secret):
            return
        try:
            token = self.get_tenant_access_token()
            url = f"{self._base_url()}/open-apis/im/v1/messages/{message_id}/resources/{attachment.url}?type={rtype}"
            http_req = urllib.request.Request(url, method="GET", headers={"Authorization": f"Bearer {token}"})
            with self._opener(http_req, timeout=20.0) as resp:
                data = resp.read()
                ctype = ""
                hdrs = getattr(resp, "headers", None)
                if hdrs is not None and hasattr(hdrs, "get"):
                    ctype = str(hdrs.get("Content-Type") or "").split(";")[0].strip()
            if isinstance(data, bytes) and data:
                attachment.data = data
                attachment.size = len(data)
                if ctype:
                    attachment.mime = ctype
                    if "." not in attachment.name:
                        ext = mimetypes.guess_extension(ctype) or ""
                        if ext:
                            attachment.name = f"{attachment.name}{ext}"
        except Exception:  # noqa: BLE001
            pass

    def _handle_raw_event(self, raw_data: Any) -> None:
        if self._on_message is None:
            return
        try:
            lark = self._load_lark()
            if isinstance(raw_data, dict):
                payload = raw_data
            else:
                payload = json.loads(lark.JSON.marshal(raw_data))
        except Exception:  # noqa: BLE001
            return
        msg = parse_feishu_event(
            payload,
            max_age_s=self.max_age_s,
            require_mention_in_groups=self.require_mention_in_groups,
            bot_open_id=self.bot_open_id,
        )
        if msg is None:
            return
        for att in msg.attachments:
            if att.data is None and att.url:
                self._download_resource(msg.message_id, att)
        if self._loop is not None:
            self._loop.mark_event()
        self._on_message(msg)

    def _run_ws(self, stop_event: threading.Event, set_state: Callable[[str], None]) -> None:
        lark = self._load_lark()
        self._ensure_client()
        if not self.bot_open_id or not self._bot_info:
            try:
                self.fetch_bot_info()
            except FeishuApiError:
                pass
        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._handle_raw_event)
        )
        # Register lightweight no-op handlers so reaction events stop logging processor-not-found errors.
        if hasattr(builder, "register_p2_im_message_reaction_created_v1"):
            builder = builder.register_p2_im_message_reaction_created_v1(lambda _data: None)
        if hasattr(builder, "register_p2_im_message_reaction_deleted_v1"):
            builder = builder.register_p2_im_message_reaction_deleted_v1(lambda _data: None)
        handler = builder.build()
        ws_mod = getattr(getattr(lark, "ws", None), "client", None)
        ws_probe = lark.ws.Client
        if not (hasattr(ws_probe, "_connect") and inspect.iscoroutinefunction(ws_probe._connect)):
            ws_client = ws_probe(
                self.app_id,
                self.app_secret,
                event_handler=handler,
                domain=self._domain_url(lark),
                auto_reconnect=False,
            )
            set_state("connected")
            ws_client.start()
            return

        run_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(run_loop)
        ws_client = ws_probe(
            self.app_id,
            self.app_secret,
            event_handler=handler,
            domain=self._domain_url(lark),
            auto_reconnect=False,
        )
        prev_loop = None

        async def _drive() -> None:
            ping_task: asyncio.Task[Any] | None = None
            try:
                try:
                    await ws_client._connect()
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(_format_ws_error(exc)) from None
                if stop_event.is_set():
                    return
                set_state("connected")
                if hasattr(ws_client, "_ping_loop"):
                    ping_task = run_loop.create_task(ws_client._ping_loop())
                while not stop_event.is_set():
                    if getattr(ws_client, "_conn", None) is None:
                        raise ConnectionError("Feishu WebSocket connection closed.")
                    await asyncio.sleep(0.1)
            finally:
                if ping_task is not None:
                    ping_task.cancel()
                if hasattr(ws_client, "_disconnect"):
                    try:
                        await ws_client._disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                current = asyncio.current_task(loop=run_loop)
                pending = [t for t in asyncio.all_tasks(loop=run_loop) if t is not current and not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        # Hold for the full loop lifetime because lark_oapi's receive loop references module-global `ws_mod.loop`.
        with _WS_LOOP_LOCK:
            if ws_mod is not None and hasattr(ws_mod, "loop"):
                prev_loop = ws_mod.loop
                ws_mod.loop = run_loop
            try:
                run_loop.run_until_complete(_drive())
            finally:
                if ws_mod is not None and hasattr(ws_mod, "loop") and prev_loop is not None:
                    ws_mod.loop = prev_loop
                asyncio.set_event_loop(None)
                run_loop.close()

    def _upload_image(self, lark: Any, client: Any, data: bytes) -> str | None:
        req = (
            lark.api.im.v1.CreateImageRequest.builder()
            .request_body(
                lark.api.im.v1.CreateImageRequestBody.builder()
                .image_type("message")
                .image(io.BytesIO(data))
                .build()
            )
            .build()
        )
        resp = client.im.v1.image.create(req)
        if resp.success() and resp.data is not None:
            return str(resp.data.image_key)
        return None

    def _upload_file(self, lark: Any, client: Any, name: str, data: bytes) -> str | None:
        req = (
            lark.api.im.v1.CreateFileRequest.builder()
            .request_body(
                lark.api.im.v1.CreateFileRequestBody.builder()
                .file_type("stream")
                .file_name(name)
                .file(io.BytesIO(data))
                .build()
            )
            .build()
        )
        resp = client.im.v1.file.create(req)
        if resp.success() and resp.data is not None:
            return str(resp.data.file_key)
        return None

    def _deliver_raw(self, chat_id: str, msg_type: str, content: dict[str, Any], reply_to: str | None) -> str | None:
        lark = self._load_lark()
        client = self._ensure_client()
        encoded = json.dumps(content, ensure_ascii=False)
        if reply_to:
            req = (
                lark.api.im.v1.ReplyMessageRequest.builder()
                .message_id(reply_to)
                .request_body(
                    lark.api.im.v1.ReplyMessageRequestBody.builder()
                    .msg_type(msg_type)
                    .content(encoded)
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.reply(req)
        else:
            req = (
                lark.api.im.v1.CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    lark.api.im.v1.CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type(msg_type)
                    .content(encoded)
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.create(req)
        if resp.success() and getattr(resp, "data", None) is not None:
            return str(getattr(resp.data, "message_id", "") or "") or None
        return None

    def _record_progress_id(self, chat_id: str, message_id: str) -> None:
        if not chat_id or not message_id:
            return
        with self._lock:
            bucket = self._progress_ids.setdefault(chat_id, [])
            if message_id not in bucket:
                bucket.append(message_id)

    def _pop_progress_ids(self, chat_id: str) -> list[str]:
        with self._lock:
            return self._progress_ids.pop(chat_id, [])

    def _remove_progress_id(self, chat_id: str, message_id: str) -> None:
        with self._lock:
            bucket = self._progress_ids.get(chat_id)
            if bucket and message_id in bucket:
                bucket.remove(message_id)
                if not bucket:
                    self._progress_ids.pop(chat_id, None)

    def _deliver_text_chunk(self, chat_id: str, chunk: str, reply_to: str | None, *, prefer_card: bool) -> str | None:
        if prefer_card:
            try:
                mid = self._deliver_raw(chat_id, "interactive", build_markdown_card(chunk), reply_to)
                if mid:
                    return mid
            except Exception:  # noqa: BLE001
                pass
        return self._deliver_raw(chat_id, "text", {"text": chunk}, reply_to)

    def send(self, message: OutboundMessage) -> str | None:
        lark = self._load_lark()
        client = self._ensure_client()
        last_id: str | None = None
        if message.text:
            for idx, chunk in enumerate(chunk_markdown(message.text, self.max_message_chars)):
                prefer_card = bool(message.progress or has_markdown_formatting(chunk))
                mid = self._deliver_text_chunk(
                    message.chat_id,
                    chunk,
                    message.reply_to if idx == 0 else None,
                    prefer_card=prefer_card,
                )
                if mid:
                    last_id = mid
                    if message.progress:
                        self._record_progress_id(message.chat_id, mid)
        for att in message.attachments:
            if not att.data:
                continue
            if att.kind == "image":
                key = self._upload_image(lark, client, att.data)
                if key:
                    last_id = self._deliver_raw(message.chat_id, "image", {"image_key": key}, None) or last_id
            else:
                key = self._upload_file(lark, client, att.name, att.data)
                if key:
                    last_id = self._deliver_raw(message.chat_id, "file", {"file_key": key}, None) or last_id
        if not message.progress:
            for pid in self._pop_progress_ids(message.chat_id):
                self.delete(message.chat_id, pid)
        return last_id

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        """Update an in-flight Feishu interactive progress card in place via PATCH."""
        if not message_id:
            return False
        encoded = json.dumps(build_markdown_card(text), ensure_ascii=False)
        try:
            lark = self._load_lark()
            client = self._ensure_client()
            im_v1 = getattr(getattr(lark, "api", None), "im", None)
            v1_mod = getattr(im_v1, "v1", None) if im_v1 is not None else None
            msg_svc = getattr(getattr(getattr(client, "im", None), "v1", None), "message", None)
            if (
                v1_mod is not None
                and hasattr(v1_mod, "PatchMessageRequest")
                and hasattr(v1_mod, "PatchMessageRequestBody")
                and msg_svc is not None
                and hasattr(msg_svc, "patch")
            ):
                req = (
                    v1_mod.PatchMessageRequest.builder()
                    .message_id(message_id)
                    .request_body(v1_mod.PatchMessageRequestBody.builder().content(encoded).build())
                    .build()
                )
                resp = msg_svc.patch(req)
                return bool(resp.success())
            if self.app_id and self.app_secret:
                token = self.get_tenant_access_token()
                self._http_json(
                    "PATCH",
                    f"/open-apis/im/v1/messages/{message_id}",
                    body={"content": encoded},
                    bearer=token,
                )
                return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def delete(self, chat_id: str, message_id: str) -> bool:
        """Withdraw/delete a transient Feishu progress message, ignoring missing-scope failures."""
        if not message_id:
            return False
        self._remove_progress_id(chat_id, message_id)
        with self._lock:
            if message_id in self._deleted_ids:
                return False
            self._deleted_ids.append(message_id)
            if len(self._deleted_ids) > 200:
                del self._deleted_ids[: len(self._deleted_ids) - 200]
        try:
            lark = self._load_lark()
            client = self._ensure_client()
            im_v1 = getattr(getattr(lark, "api", None), "im", None)
            v1_mod = getattr(im_v1, "v1", None) if im_v1 is not None else None
            msg_svc = getattr(getattr(getattr(client, "im", None), "v1", None), "message", None)
            if (
                v1_mod is not None
                and hasattr(v1_mod, "DeleteMessageRequest")
                and msg_svc is not None
                and hasattr(msg_svc, "delete")
            ):
                req = v1_mod.DeleteMessageRequest.builder().message_id(message_id).build()
                resp = msg_svc.delete(req)
                return bool(resp.success())
            if self.app_id and self.app_secret:
                token = self.get_tenant_access_token()
                self._http_json(
                    "DELETE",
                    f"/open-apis/im/v1/messages/{message_id}",
                    bearer=token,
                )
                return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        if not message_id:
            return False
        try:
            lark = self._load_lark()
            client = self._ensure_client()
            req = (
                lark.api.im.v1.CreateMessageReactionRequest.builder()
                .message_id(message_id)
                .request_body(
                    lark.api.im.v1.CreateMessageReactionRequestBody.builder()
                    .reaction_type(
                        lark.api.im.v1.Emoji.builder().emoji_type(_emoji_type(emoji)).build()
                    )
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message_reaction.create(req)
            return bool(resp.success())
        except Exception:  # noqa: BLE001
            return False
