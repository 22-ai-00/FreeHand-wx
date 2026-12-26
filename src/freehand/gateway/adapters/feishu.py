"""Feishu / Lark adapter built on the official `lark-channel-sdk` package.

Zero public IP required. Card JSON 2.0 builders live in `freehand.gateway.feishu_card`,
and pure parsing helpers remain testable offline without network access.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import mimetypes
import os
import re
import secrets
import stat
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

from freehand.assistant import home as assistant_home
from freehand.assistant import i18n
from freehand.assistant import providers as asst_providers
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.feishu_card import (
    CHANNEL_SECRET_FIELDS,
    DEFAULT_MAX_IMAGES,
    MAX_IMAGE_BYTES,
    MAX_MESSAGE_CHARS,
    MAX_NATIVE_TABLES,
    MAX_TABLE_COLUMNS,
    PROCESS_ELEMENT_ID,
    STATUS_ELEMENT_ID,
    STREAM_ELEMENT_ID,
    build_collapsible_process_panel,
    build_cot_card_spec,
    build_cot_timeline_markdown,
    build_final_turn_card,
    build_live_patch_card,
    build_live_process_markdown,
    build_live_progress_markdown,
    build_live_turn_card_spec,
    build_markdown_card as _card_build_markdown_card,
    build_safe_markdown_card as _card_build_safe_markdown_card,
    build_secret_input_card,
    build_secret_result_card,
    build_streaming_card_spec,
    clean_card_summary,
    collect_local_image_paths,
    format_cot_card_title,
    format_elapsed,
    format_live_status_markdown,
    format_turn_footer,
    has_markdown_formatting,
    normalize_secret_kind,
    protect_markdown_urls,
)
from freehand.gateway.security import _SECRET_KEYS, resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter
from freehand.runtime import osutil

logger = logging.getLogger(__name__)

SECRET_NONCE_MAX = 64
SECRET_NONCE_TTL_S = 15 * 60.0
SECRET_CARD_KINDS = ("provider", "provider_key", "channel", "env")
_MENTION_RE = re.compile(r"@_user_\d+\s*")
_FEISHU_MENTION_ID_RE = re.compile(r"^(?:ou_|on_)[A-Za-z0-9_-]+$")
_FEISHU_AT_TAG_RE = re.compile(r'<at\s+[^>]*\buser_id\s*=\s*["\']([^"\']+)["\'][^>]*>.*?</at>', re.DOTALL | re.IGNORECASE)
_FEISHU_AT_NAME_UNSAFE_RE = re.compile(r'[<>"\r\n]+')
_REACTION_CACHE_MAX = 512
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CARDKIT_PERMISSION_CODES = frozenset({99991672, 99991679, 99991680, 99991681, 230003, 230010})
_CARDKIT_SCHEMA_CODES = frozenset({230001, 200610})


def _parse_id_set(raw: Any) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        return frozenset(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(str(x).strip() for x in raw if str(x or "").strip())
    return frozenset()


def _mention_open_id(mention: Any) -> str:
    if isinstance(mention, dict):
        mid = mention.get("id")
        if isinstance(mid, dict) and mid.get("open_id"):
            return str(mid.get("open_id") or "").strip()
        return str(mention.get("open_id") or "").strip()
    direct = getattr(mention, "open_id", None)
    if direct:
        return str(direct).strip()
    mid = getattr(mention, "id", None)
    if isinstance(mid, dict):
        return str(mid.get("open_id") or "").strip()
    return str(getattr(mid, "open_id", "") or "").strip()


_CARDKIT_AUTH_URL_RE = re.compile(r"https://open\.(?:feishu\.cn|larksuite\.com)/app/[^\s\"'<>)\]}]+")
_CARDKIT_SCOPES_QUERY = "cardkit:card:write,cardkit:card"
_CARDKIT_PERMISSION_TOKENS = (
    "99991672",
    "99991679",
    "99991680",
    "99991681",
    "permission",
    "scope",
    "cardkit",
    "access denied",
    "forbidden",
)
_CUSTOM_CARD_SENSITIVE_KEY_RE = re.compile(
    r"(?:secret|token|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"authorization|auth[_-]?header|credential|cookie|passphrase|bearer|trade[_-]?pin|"
    r"(?:^|[^a-z0-9])pin(?:$|[^a-z0-9])|signing[_-]?key|session[_-]?id)"
)
# Keep PEM regex without re.MULTILINE so `$` matches only end-of-string for truncated keys.
_CUSTOM_CARD_EXTRA_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(://)[^/\s@]+:[^/\s@]*@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)(?<![A-Za-z0-9])(bearer\s+)\S{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{12,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED]"),
)


def _is_sensitive_card_key(key_lower: str) -> bool:
    return any(s in key_lower for s in _SECRET_KEYS) or bool(
        _CUSTOM_CARD_SENSITIVE_KEY_RE.search(key_lower)
    )


def _is_empty_secret_value(val: Any) -> bool:
    if val is None or val == "":
        return True
    return isinstance(val, (dict, list, tuple)) and len(val) == 0


def _scrub_custom_card_text(text: str) -> str:
    """Scrub credential-shaped substrings while preserving normal prose and newlines."""
    cleaned = text
    for pat, repl in _CUSTOM_CARD_EXTRA_REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    for pat, repl in asst_providers._REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _redact_custom_card_payload(obj: Any) -> Any:
    """Recursively redact sensitive keys and credential-shaped strings without mutating inputs."""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if _is_sensitive_card_key(kl):
                if kl.endswith("_env"):
                    if isinstance(v, str):
                        scrubbed = _scrub_custom_card_text(v)
                        out[k] = "[REDACTED]" if scrubbed != v else v
                    else:
                        out[k] = _redact_custom_card_payload(v)
                elif _is_empty_secret_value(v):
                    out[k] = _redact_custom_card_payload(v)
                else:
                    out[k] = "[REDACTED]"
            else:
                out[k] = _redact_custom_card_payload(v)
        return out
    if isinstance(obj, list):
        return [_redact_custom_card_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_custom_card_payload(item) for item in obj)
    if isinstance(obj, str):
        return _scrub_custom_card_text(obj)
    return obj


def _open_private_file(path: Path, flags: int, mode_str: str):
    """Open a regular file on POSIX without following symlinks and enforce 0600 permissions."""
    open_flags = flags | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, open_flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("custom card action log target is not a regular file")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(path, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, mode_str, encoding="utf-8")


def is_valid_feishu_mention_id(user_id: str | None) -> bool:
    """Return True when `user_id` is a valid Feishu `<at user_id="...">` target.

    Accepts `ou_...` (open_id), `on_...` (union_id), and the `"all"` sentinel;
    rejects app IDs (`cli_...`), markup, whitespace, and empty values.
    """
    uid = str(user_id or "").strip()
    if not uid:
        return False
    if uid == "all":
        return True
    return bool(_FEISHU_MENTION_ID_RE.match(uid))


def sanitize_feishu_at_name(name: str | None) -> str:
    """Strip markup/quote characters from a Feishu `<at>` display name.

    Feishu renders plain-text `<at>` tag bodies literally without HTML-unescaping,
    so stripping `<`, `>`, `"`, and newlines prevents tag injection without
    leaking HTML entities into the rendered message.
    """
    return _FEISHU_AT_NAME_UNSAFE_RE.sub("", str(name or "")).strip()


def parse_feishu_mention_spec(spec: Any) -> tuple[str, str]:
    """Normalize a mention entry into `(user_id, display_name)`.

    Accepted forms:
      - `"ou_xxx"` or `"ou_xxx:Display Name"` or `"all"` or `"all:Everyone"`
      - `("ou_xxx", "Display Name")`
      - `{"open_id": "ou_xxx", "name": "Display Name"}` (also `user_id`/`id`, `display_name`)
    """
    uid = ""
    name = ""
    if isinstance(spec, dict):
        uid = str(spec.get("open_id") or spec.get("user_id") or spec.get("id") or "").strip()
        name = str(spec.get("name") or spec.get("display_name") or "").strip()
    elif isinstance(spec, (tuple, list)) and len(spec) == 2:
        uid = str(spec[0] or "").strip()
        name = str(spec[1] or "").strip()
    elif isinstance(spec, str):
        raw = spec.strip()
        if ":" in raw:
            left, right = raw.split(":", 1)
            uid = left.strip()
            name = right.strip()
        else:
            uid = raw
    else:
        raise ValueError(f"Unsupported Feishu mention specification: {type(spec).__name__}")

    if not is_valid_feishu_mention_id(uid):
        raise ValueError(
            f"Invalid Feishu mention user_id {uid!r}: expected 'ou_...', 'on_...', or 'all'."
        )
    safe_name = sanitize_feishu_at_name(name) or ("All" if uid == "all" else uid)
    return uid, safe_name


def format_feishu_at_tag(user_id: str, display_name: str = "") -> str:
    """Format a safe Feishu standard-text `<at user_id="...">Name</at>` tag."""
    uid = str(user_id or "").strip()
    if not is_valid_feishu_mention_id(uid):
        raise ValueError(
            f"Invalid Feishu mention user_id {uid!r}: expected 'ou_...', 'on_...', or 'all'."
        )
    safe_name = sanitize_feishu_at_name(display_name) or ("All" if uid == "all" else uid)
    return f'<at user_id="{uid}">{safe_name}</at>'


def _normalize_mention_specs(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        out: list[Any] = []
        for item in raw:
            if isinstance(item, str):
                out.extend(part.strip() for part in item.split(",") if part.strip())
            elif item is not None:
                out.append(item)
        return out
    raise ValueError(f"Unsupported Feishu mentions container: {type(raw).__name__}")


def build_feishu_mention_text(
    text: str,
    mentions: Any = (),
    *,
    self_open_ids: Sequence[str] = (),
    allow_self_mention: bool = False,
) -> tuple[str, list[dict[str, str]]]:
    """Validate mentions, enforce self-mention loop guards, and prepend missing `<at>` tags.

    Existing inline `<at user_id="...">...</at>` tags in `text` are preserved and
    also checked against `self_open_ids` when `allow_self_mention` is False.
    """
    body = str(text or "")
    blocked_self = {str(oid).strip() for oid in self_open_ids if str(oid or "").strip()}

    existing_ids: list[str] = []
    seen_existing: set[str] = set()
    for uid in _FEISHU_AT_TAG_RE.findall(body):
        clean_uid = uid.strip()
        if not allow_self_mention and clean_uid in blocked_self:
            raise ValueError(
                f"Refused Feishu self-mention for bot open_id {clean_uid!r} in message text "
                "to prevent mention loops (pass allow_self_mention=True to override)."
            )
        if clean_uid and clean_uid not in seen_existing:
            seen_existing.add(clean_uid)
            existing_ids.append(clean_uid)

    resolved: list[dict[str, str]] = [
        {"open_id": uid, "name": uid} for uid in existing_ids
    ]
    seen_all = set(seen_existing)
    prefix_tags: list[str] = []
    prepended: set[str] = set()

    for spec in _normalize_mention_specs(mentions):
        uid, display_name = parse_feishu_mention_spec(spec)
        if not allow_self_mention and uid in blocked_self:
            raise ValueError(
                f"Refused Feishu self-mention for bot open_id {uid!r} "
                "to prevent mention loops (pass allow_self_mention=True to override)."
            )
        if uid not in seen_all:
            seen_all.add(uid)
            resolved.append({"open_id": uid, "name": display_name})
        if uid not in seen_existing and uid not in prepended:
            prefix_tags.append(format_feishu_at_tag(uid, display_name))
            prepended.add(uid)

    if prefix_tags:
        prefix = " ".join(prefix_tags)
        full_text = f"{prefix} {body}" if body else prefix
    else:
        full_text = body
    return full_text, resolved


def build_safe_markdown_card(text: str) -> dict[str, Any]:
    """Build a safe schema 2.0 single-markdown card honoring module-level MAX_IMAGE_BYTES."""
    return _card_build_safe_markdown_card(text, max_image_bytes=MAX_IMAGE_BYTES)


def build_markdown_card(
    text: str,
    *,
    image_uploader: Callable[[bytes], str | None] | None = None,
    resolve_dirs: Sequence[Path | str] | None = None,
    max_images: int = DEFAULT_MAX_IMAGES,
    safe_degraded: bool = False,
) -> dict[str, Any]:
    """Convert Markdown into a Feishu Card JSON 2.0 payload honoring module-level MAX_IMAGE_BYTES."""
    return _card_build_markdown_card(
        text,
        image_uploader=image_uploader,
        resolve_dirs=resolve_dirs,
        max_images=max_images,
        safe_degraded=safe_degraded,
        max_image_bytes=MAX_IMAGE_BYTES,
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
        tokens = osutil.split_command(template)
    except ValueError:
        return ""
    if not tokens:
        return ""
    path_str = str(path)
    if any("{path}" in tok for tok in tokens):
        argv = [tok.replace("{path}", path_str) for tok in tokens]
    else:
        argv = [*tokens, path_str]
    argv = osutil.resolve_command(argv)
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


class FeishuApiError(RuntimeError):
    """Raised when a Feishu Open Platform call fails."""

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


def _is_cardkit_permission_error(exc: BaseException) -> bool:
    """Detect missing Feishu CardKit permissions/scopes from SDK errors or raw codes."""
    code = getattr(exc, "code", None)
    code_val = str(getattr(code, "value", code) or "").lower()
    if code_val == "permission_denied":
        return True
    raw_code = getattr(exc, "raw_code", None)
    ctx = getattr(exc, "context", None)
    for candidate in (code, raw_code, ctx.get("code") if isinstance(ctx, dict) else None):
        try:
            if candidate is not None and int(candidate) in _CARDKIT_PERMISSION_CODES:
                return True
        except (TypeError, ValueError):
            pass
    msg = str(exc).lower()
    return any(tok in msg for tok in _CARDKIT_PERMISSION_TOKENS)


def _is_cardkit_schema_error(exc: BaseException) -> bool:
    """Detect Feishu CardKit schema/validation rejections (e.g. unsupported streaming element)."""
    raw_code = getattr(exc, "raw_code", None)
    code = getattr(exc, "code", None)
    ctx = getattr(exc, "context", None)
    for candidate in (code, raw_code, ctx.get("code") if isinstance(ctx, dict) else None):
        try:
            if candidate is not None and int(candidate) in _CARDKIT_SCHEMA_CODES:
                return True
        except (TypeError, ValueError):
            pass
    msg = str(exc).lower()
    return any(tok in msg for tok in ("230001", "200610", "invalid message content", "card schema"))


def _resolve_cardkit_auth_url(exc: BaseException, *, app_id: str, domain: str) -> str:
    """Extract Feishu's console auth URL from *exc* or synthesize the direct CardKit scope-grant URL."""
    match = _CARDKIT_AUTH_URL_RE.search(str(exc or ""))
    if match:
        return match.group(0).rstrip(".,;:")
    clean_app = str(app_id or "").strip()
    if not clean_app:
        return ""
    host = "open.larksuite.com" if str(domain or "").lower() == "lark" else "open.feishu.cn"
    return f"https://{host}/app/{clean_app}/auth?q={_CARDKIT_SCOPES_QUERY}&op_from=openapi&token_type=tenant"


def _extract_result_code_msg(res: Any) -> tuple[Any, str]:
    err = getattr(res, "error", None)
    raw = getattr(res, "raw", None)
    code = getattr(err, "raw_code", None)
    if code is None and isinstance(raw, dict):
        code = raw.get("code")
    msg = str(getattr(err, "hint", "") or "")
    if not msg and isinstance(raw, dict):
        msg = str(raw.get("msg") or "")
    if not msg and err is not None:
        msg = str(getattr(err, "code", "") or "")
    return code, msg


def _sanitize_download_name(name: str, fallback: str = "attachment") -> str:
    base = Path(str(name or fallback)).name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    return cleaned[:100] or fallback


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
    allow_peer_bot_mentions: bool = False,
    peer_bot_open_ids: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> InboundMessage | None:
    """Normalize a Feishu `im.message.receive_v1` event payload into an InboundMessage, or None to ignore."""
    if not isinstance(event, dict):
        return None
    inner = event.get("event") if isinstance(event.get("event"), dict) else event
    sender = inner.get("sender") if isinstance(inner.get("sender"), dict) else {}
    message = inner.get("message") if isinstance(inner.get("message"), dict) else {}
    if not message:
        return None
    sender_type = str(sender.get("sender_type") or "").lower()
    is_bot = sender_type in ("app", "bot")
    peer_ids = (
        frozenset(str(x).strip() for x in peer_bot_open_ids if str(x or "").strip())
        if allow_peer_bot_mentions
        else frozenset()
    )
    if is_bot and not peer_ids:
        return None
    sender_ids = sender.get("sender_id") if isinstance(sender.get("sender_id"), dict) else {}
    sender_id = str(sender_ids.get("open_id") or sender_ids.get("user_id") or sender_ids.get("union_id") or "").strip()
    chat_id = str(message.get("chat_id") or "").strip()
    message_id = str(message.get("message_id") or "").strip()
    if not sender_id or not chat_id:
        return None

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
    bot_oid = str(bot_open_id or "").strip()
    mentions = message.get("mentions") if isinstance(message.get("mentions"), list) else []
    mentioned_bot = False
    if mentions:
        if bot_oid:
            mentioned_bot = any(
                isinstance(m, dict) and isinstance(m.get("id"), dict) and m["id"].get("open_id") == bot_oid
                for m in mentions
            )
        elif not is_bot:
            mentioned_bot = True
    if is_bot:
        if is_dm or not bot_oid or not mentioned_bot:
            return None
        sender_oid = str(sender_ids.get("open_id") or "").strip()
        if not sender_oid or sender_oid == bot_oid or sender_oid not in peer_ids:
            return None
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
        is_bot=is_bot,
        timestamp=created_s,
        raw=inner,
    )


def _emoji_type(emoji: str) -> str:
    mapping = {
        "TYPING": "Typing",
        "THINKING": "THINKING",
        "OK": "OK",
        "DONE": "DONE",
        "EYES": "OnIt",
        "ERROR": "CrossMark",
    }
    return mapping.get(emoji.upper(), emoji)


def _build_media_source(data: bytes, sdk: Any = None) -> Any:
    media_cls = getattr(sdk, "MediaSource", None) if sdk is not None else None
    if media_cls is None:
        from lark_channel import MediaSource as media_cls  # type: ignore[import-not-found]
    return media_cls(kind="buffer", buffer=data)


def _resource_default_name(res_type: str, file_key: str) -> str:
    if res_type == "image":
        return f"{file_key}.png"
    if res_type == "audio":
        return f"{file_key}.opus"
    if res_type == "video":
        return f"{file_key}.mp4"
    return file_key or "attachment"


def _resource_default_mime(res_type: str, name: str) -> str:
    guessed, _ = mimetypes.guess_type(name)
    if guessed:
        return guessed
    return {
        "image": "image/png",
        "audio": "audio/opus",
        "video": "video/mp4",
    }.get(res_type, "")



_FEISHU_CARD_UPGRADE_NOISE = (
    "请升级至最新版本客户端，以查看内容",
    "Please upgrade to the latest version to view the content",
)


def _extract_reply_to_id(sdk_msg: Any, raw_map: dict[str, Any]) -> str | None:
    """Extract parent/root message_id from lark_channel InboundMessage or raw event."""
    reply_obj = getattr(sdk_msg, "reply", None)
    candidates: list[Any] = [
        getattr(reply_obj, "message_id", None) if reply_obj is not None else None,
        getattr(sdk_msg, "reply_to_message_id", None),
        raw_map.get("parent_id"),
        raw_map.get("root_id"),
    ]
    nested_msg = raw_map.get("message")
    if isinstance(nested_msg, dict):
        candidates.append(nested_msg.get("parent_id"))
        candidates.append(nested_msg.get("root_id"))
    nested_evt = raw_map.get("event")
    if isinstance(nested_evt, dict):
        evt_msg = nested_evt.get("message")
        if isinstance(evt_msg, dict):
            candidates.append(evt_msg.get("parent_id"))
            candidates.append(evt_msg.get("root_id"))
    for val in candidates:
        s = str(val or "").strip()
        if s:
            return s
    return None


def _strip_card_upgrade_noise(text: str) -> str:
    """Remove Feishu Card 2.0 fallback noise when real content is already present."""
    if not text:
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip() not in _FEISHU_CARD_UPGRADE_NOISE]
    cleaned = "\n".join(lines).strip()
    return cleaned if cleaned else text.strip()


def _clean_feishu_quoted_text(text: str, *, max_chars: int = 2000) -> str:
    """Normalize quoted/forwarded text while preserving multiline structure."""
    if not text:
        return ""
    cleaned = _strip_card_upgrade_noise(text.replace("\r\n", "\n").replace("\r", "\n"))
    lines: list[str] = []
    blank_run = 0
    for raw_line in cleaned.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and lines:
                lines.append("")
        else:
            blank_run = 0
            lines.append(line)
    result = "\n".join(lines).strip()
    if len(result) > max_chars:
        result = result[: max_chars - 1].rstrip() + "…"
    return result


def _flatten_feishu_body_json(obj: Any) -> str:
    if isinstance(obj, dict):
        parts: list[str] = []
        # Feishu `post` wraps title/content inside a locale key; pick the first non-empty locale.
        for locale in ("zh_cn", "en_us", "ja_jp"):
            val = obj.get(locale)
            if isinstance(val, dict):
                nested = _flatten_feishu_body_json(val)
                if nested:
                    parts.append(nested)
                    break
        for key in ("header", "title", "subtitle", "text", "content", "summary", "body"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
            elif isinstance(val, (dict, list)):
                nested = _flatten_feishu_body_json(val)
                if nested:
                    parts.append(nested)
        for key in ("elements", "blocks", "items", "messages"):
            val = obj.get(key)
            if isinstance(val, list):
                for item in val:
                    nested = _flatten_feishu_body_json(item)
                    if nested:
                        parts.append(nested)
        return "\n".join(parts)
    if isinstance(obj, list):
        parts = [_flatten_feishu_body_json(x) for x in obj]
        return "\n".join(x for x in parts if x)
    return str(obj).strip() if obj else ""


def _extract_merge_forward_items(raw_resp: Any, *, force_forwarded: bool = False) -> str:
    """Extract text from a raw im.v1.message.get response (merge_forward or single fallback)."""
    if not isinstance(raw_resp, dict):
        return ""
    data = raw_resp.get("data") if isinstance(raw_resp.get("data"), dict) else raw_resp
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return ""
    first_type = (
        str(items[0].get("msg_type") or items[0].get("message_type") or "").lower()
        if isinstance(items[0], dict)
        else ""
    )
    is_forwarded = force_forwarded or len(items) > 1 or first_type == "merge_forward"
    sub_items = items[1:] if is_forwarded and len(items) > 1 else items
    extracted: list[str] = []
    for item in sub_items:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("msg_type") or item.get("message_type") or "").lower()
        body = item.get("body") if isinstance(item.get("body"), dict) else {}
        raw_content = body.get("content") if body.get("content") is not None else item.get("content")
        parsed: Any = raw_content
        if isinstance(raw_content, str):
            try:
                parsed = json.loads(raw_content)
            except ValueError:
                parsed = raw_content
        text = _strip_card_upgrade_noise(_flatten_feishu_body_json(parsed))
        if not text and mtype:
            text = f"[{mtype}]"
        if text and text != "Merged and Forwarded Message":
            extracted.append(text)
    if not extracted:
        return ""
    if not is_forwarded:
        return extracted[0]
    rendered = [f"- {t}" for t in extracted]
    return "<forwarded_messages>\n" + "\n".join(rendered) + "\n</forwarded_messages>"


class FeishuAdapter(PlatformAdapter):
    """Feishu / Lark WS long-connection adapter backed by official `lark-channel-sdk`."""

    platform = "feishu"
    max_message_chars = MAX_MESSAGE_CHARS
    supports_edit = True
    supports_live_turn_card = True
    thinking_emoji: str = "Typing"

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        channel: Any = None,
        channel_factory: Callable[..., Any] | None = None,
        sdk_module: Any = None,
        owner_checker: Callable[[str], bool] | None = None,
        provider_store: Any = None,
        channel_store: Any = None,
        on_provider_activate: Callable[[str], Any] | None = None,
        on_channel_reload: Callable[[], Any] | None = None,
        on_secret_saved: Callable[[dict[str, Any]], Any] | None = None,
        on_stop_turn: Callable[..., Any] | None = None,
        home_root: Path | None = None,
    ) -> None:
        self.config = dict(config or {})
        self.app_id = resolve_secret(self.config, "app_id", "app_id_env")
        self.app_secret = resolve_secret(self.config, "app_secret", "app_secret_env")
        self.domain = str(self.config.get("domain") or "feishu").lower()
        self.require_mention_in_groups = self.config.get("require_mention_in_groups", True) is not False
        self.max_age_s = float(self.config.get("max_age_s", 300.0))
        self.bot_open_id = str(self.config.get("bot_open_id") or "").strip()
        self.self_open_ids: frozenset[str] = _parse_id_set(self.config.get("self_open_ids"))
        self.peer_bot_open_ids = _parse_id_set(self.config.get("peer_bot_open_ids"))
        self_guard = {self.bot_open_id} | self.self_open_ids
        self_guard.discard("")
        if self.peer_bot_open_ids and self_guard:
            self.peer_bot_open_ids = frozenset(x for x in self.peer_bot_open_ids if x not in self_guard)
        self._injected_channel = channel
        self._channel = channel
        self._channel_factory = channel_factory
        self._sdk = sdk_module
        self._owner_checker = owner_checker
        self._provider_store = provider_store
        self._channel_store = channel_store
        self._on_provider_activate = on_provider_activate
        self._on_channel_reload = on_channel_reload
        self._on_secret_saved = on_secret_saved
        self._on_stop_turn = on_stop_turn
        self._home_root = Path(home_root).expanduser() if home_root is not None else None
        self._secret_nonces: dict[str, dict[str, Any]] = {}
        self._bot_info: dict[str, Any] = {}
        self._on_message: Callable[[InboundMessage], Any] | None = None
        self._unsubs: list[Callable[[], Any]] = []
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._start_future: Any = None
        self._stop_event = threading.Event()
        self._state = "stopped"
        self._error: str | None = None
        self._started_at: float | None = None
        self._last_event_at: float | None = None
        self._reconnects = 0
        self._reaction_ids: dict[tuple[str, str], str] = {}
        self._cardkit_available: bool | None = None
        self._cardkit_structured_supported: bool | None = None
        self._cardkit_schema_fallback_logged = False
        self._cardkit_auth_url: str = ""
        self._cardkit_fallback_logged = False
        self._lock = threading.RLock()

    @property
    def cardkit_mode(self) -> str:
        """Report CardKit streaming availability for health/doctor diagnostics."""
        with self._lock:
            if self._cardkit_available is True:
                return "cardkit"
            if self._cardkit_available is False:
                return "patch_fallback"
            return "unknown"

    def _load_sdk(self) -> Any:
        if self._sdk is not None:
            return self._sdk
        import lark_channel  # type: ignore[import-not-found]
        return lark_channel

    def _domain_url(self, sdk: Any = None) -> str:
        if self.domain == "lark":
            return str(getattr(sdk, "LARK_DOMAIN", "https://open.larksuite.com"))
        return str(getattr(sdk, "FEISHU_DOMAIN", "https://open.feishu.cn"))

    def _build_channel_kwargs(self, sdk: Any) -> dict[str, Any]:
        stale_ms = max(60_000, int(self.max_age_s * 1000)) if self.max_age_s > 0 else 30 * 60 * 1000
        # GatewayManager owns pairing/owner/group gating across all platforms, and slash commands
        # like /stop must never be debounced or queued behind an active turn.
        guard_cls = getattr(sdk, "BotLoopGuardConfig", None)
        loop_guard = (
            guard_cls(
                enabled=True,
                max_bot_mentions=3,
                window_ms=10 * 60 * 1000,
                scope="chat",
                on_trip="reject",
            )
            if guard_cls is not None
            else None
        )
        policy_kwargs: dict[str, Any] = {
            "dm_policy": "open",
            "group_policy": "open",
            "require_mention": False,
        }
        if loop_guard is not None:
            policy_kwargs["bot_loop_guard"] = loop_guard
        return {
            "app_id": self.app_id,
            "app_secret": self.app_secret,
            "domain": self._domain_url(sdk),
            "policy": sdk.PolicyConfig(**policy_kwargs),
            "safety": sdk.SafetyConfig(
                text_batch=sdk.TextBatchConfig(delay_ms=0),
                chat_queue=sdk.ChatQueueConfig(enabled=False, merge_while_busy=False),
                stale_message_window_ms=stale_ms,
            ),
            "inbound": sdk.InboundConfig(
                expand_merge_forward=True,
                fetch_interactive_card=True,
                reaction_notifications="off",
                drop_self_sent=True,
                include_raw=True,
            ),
        }

    def _ensure_channel(self) -> Any:
        with self._lock:
            if self._channel is not None:
                return self._channel
        if self._channel_factory is not None:
            sdk = self._sdk
            if sdk is None:
                try:
                    sdk = self._load_sdk()
                except ImportError:
                    sdk = None
            kwargs = self._build_channel_kwargs(sdk) if sdk is not None else {
                "app_id": self.app_id,
                "app_secret": self.app_secret,
                "domain": self._domain_url(None),
            }
            ch = self._channel_factory(**kwargs)
        else:
            sdk = self._load_sdk()
            ch = sdk.FeishuChannel(**self._build_channel_kwargs(sdk))
        with self._lock:
            if self._channel is None:
                self._channel = ch
            return self._channel

    def _ensure_async_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            loop = self._async_loop
            thread = self._loop_thread
            if loop is not None and not loop.is_closed() and thread is not None and thread.is_alive():
                return loop
            ready = threading.Event()
            created: list[asyncio.AbstractEventLoop] = []

            def _runner() -> None:
                ev_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(ev_loop)
                created.append(ev_loop)
                ready.set()
                try:
                    ev_loop.run_forever()
                finally:
                    try:
                        pending = [t for t in asyncio.all_tasks(ev_loop) if not t.done()]
                        for task in pending:
                            task.cancel()
                        if pending:
                            ev_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    except Exception:  # noqa: BLE001
                        pass
                    asyncio.set_event_loop(None)
                    ev_loop.close()

            new_thread = threading.Thread(target=_runner, name="freehand-feishu-loop", daemon=True)
            new_thread.start()
            ready.wait(timeout=2.0)
            if not created:
                raise RuntimeError("Failed to start Feishu asyncio loop thread.")
            self._async_loop = created[0]
            self._loop_thread = new_thread
            return created[0]

    def run_async(self, coro: Any, *, timeout: float = 30.0) -> Any:
        """Execute a coroutine on the adapter's background asyncio loop thread."""
        loop = self._ensure_async_loop()
        if threading.current_thread() is self._loop_thread:
            raise RuntimeError("run_async cannot be called from the Feishu asyncio loop thread.")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _register_channel_events(self, channel: Any) -> None:
        self._clear_unsubs()
        on_fn = getattr(channel, "on", None)
        if not callable(on_fn):
            return
        events_cls = getattr(self._sdk, "Events", None) if self._sdk is not None else None
        if events_cls is None:
            try:
                events_cls = getattr(self._load_sdk(), "Events", None)
            except ImportError:
                events_cls = None
        ev_msg = getattr(events_cls, "MESSAGE", "message")
        ev_card = getattr(events_cls, "CARD_ACTION", "cardAction")
        ev_reconn = getattr(events_cls, "RECONNECTING", "reconnecting")
        ev_reconned = getattr(events_cls, "RECONNECTED", "reconnected")
        ev_err = getattr(events_cls, "ERROR", "error")
        for ev_name, handler in (
            (ev_msg, self._on_sdk_message),
            (ev_card, self._on_sdk_card_action),
            (ev_reconn, self._on_sdk_reconnecting),
            (ev_reconned, self._on_sdk_reconnected),
            (ev_err, self._on_sdk_error),
        ):
            try:
                unsub = on_fn(ev_name, handler)
                if callable(unsub):
                    self._unsubs.append(unsub)
            except Exception as exc:  # noqa: BLE001
                logger.warning("FeishuChannel.on(%r) failed: %s", ev_name, type(exc).__name__)

    def _clear_unsubs(self) -> None:
        with self._lock:
            unsubs = list(self._unsubs)
            self._unsubs.clear()
        for unsub in unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass

    def _on_sdk_reconnecting(self, *_args: Any) -> None:
        with self._lock:
            if self._stop_event.is_set():
                return
            self._state = "reconnecting"
            self._reconnects += 1

    def _on_sdk_reconnected(self, *_args: Any) -> None:
        with self._lock:
            if self._stop_event.is_set():
                return
            self._state = "connected"
            self._error = None

    def _on_sdk_error(self, err: Any = None) -> None:
        if err is None:
            return
        with self._lock:
            if self._stop_event.is_set():
                return
            if isinstance(err, Exception):
                err_msg = _format_ws_error(err)
            else:
                err_msg = str(err)[:240]
            self._error = err_msg
        logger.error("ERROR: Feishu SDK error: %s", asst_providers.redact_error_text(err_msg))

    def _sync_bot_identity_obj(self, identity: Any) -> None:
        if identity is None:
            return
        open_id = str(getattr(identity, "open_id", "") or "").strip()
        name = str(getattr(identity, "name", "") or "").strip()
        with self._lock:
            if open_id:
                self.bot_open_id = open_id
                self._bot_info["open_id"] = open_id
                if open_id in self.peer_bot_open_ids:
                    self.peer_bot_open_ids = frozenset(x for x in self.peer_bot_open_ids if x != open_id)
            if name:
                self._bot_info["app_name"] = name

    async def _connect_channel_loop(self, channel: Any) -> None:
        delay = 0.5
        attempt = 0
        while not self._stop_event.is_set():
            try:
                if hasattr(channel, "connect_until_ready"):
                    await channel.connect_until_ready(timeout=20.0)
                elif hasattr(channel, "start_background"):
                    await channel.start_background(timeout=20.0)
                elif hasattr(channel, "connect"):
                    await channel.connect()
                if self._stop_event.is_set():
                    return
                ident_attr = getattr(channel, "bot_identity", None)
                identity = ident_attr() if callable(ident_attr) else ident_attr
                if identity is None and hasattr(channel, "resolve_bot_identity"):
                    try:
                        identity = await channel.resolve_bot_identity()
                    except Exception:  # noqa: BLE001
                        identity = None
                self._sync_bot_identity_obj(identity)
                with self._lock:
                    if self._stop_event.is_set():
                        return
                    self._state = "connected"
                    self._error = None
                return
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                if self._stop_event.is_set():
                    return
                attempt += 1
                err_msg = _format_ws_error(exc)
                with self._lock:
                    self._state = "reconnecting"
                    self._error = err_msg
                    self._reconnects += 1
                logger.error(
                    "ERROR: Feishu connection failed (attempt %d): %s",
                    attempt,
                    asst_providers.redact_error_text(err_msg),
                )
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2.0)

    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        self._on_message = on_message
        if self._injected_channel is None and self._channel_factory is None:
            if not self.app_id or not self.app_secret:
                err_msg = "Feishu adapter requires app_id and app_secret."
                with self._lock:
                    self._state = "error"
                    self._error = err_msg
                logger.error("ERROR: %s", err_msg)
                return
            try:
                self._load_sdk()
            except ImportError:
                err_msg = (
                    "Feishu adapter requires optional package 'lark-channel-sdk' "
                    "(uv pip install lark-channel-sdk)."
                )
                with self._lock:
                    self._state = "error"
                    self._error = err_msg
                logger.error("ERROR: %s", err_msg)
                return
        with self._lock:
            self._stop_event.clear()
            self._state = "starting"
            self._error = None
            self._started_at = time.time()
        try:
            channel = self._ensure_channel()
        except Exception as exc:  # noqa: BLE001
            err_msg = _format_ws_error(exc)
            with self._lock:
                self._state = "error"
                self._error = err_msg
            logger.error(
                "ERROR: Feishu adapter initialization failed: %s",
                asst_providers.redact_error_text(err_msg),
            )
            return
        self._register_channel_events(channel)
        loop = self._ensure_async_loop()
        with self._lock:
            self._state = "connecting"
            self._start_future = asyncio.run_coroutine_threadsafe(self._connect_channel_loop(channel), loop)

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            start_fut = self._start_future
            self._start_future = None
            channel = self._channel
            loop = self._async_loop
            thread = self._loop_thread
        if start_fut is not None:
            try:
                start_fut.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._clear_unsubs()
        if channel is not None and loop is not None and not loop.is_closed() and loop.is_running():
            async def _teardown() -> None:
                try:
                    if hasattr(channel, "stop_background"):
                        await asyncio.wait_for(channel.stop_background(), timeout=0.6)
                    elif hasattr(channel, "disconnect"):
                        await asyncio.wait_for(channel.disconnect(), timeout=0.6)
                    elif hasattr(channel, "stop"):
                        await asyncio.wait_for(
                            asyncio.get_running_loop().run_in_executor(None, channel.stop),
                            timeout=0.5,
                        )
                except Exception:  # noqa: BLE001
                    pass
                current = asyncio.current_task()
                pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.wait(pending, timeout=0.15)

            if threading.current_thread() is not thread:
                try:
                    fut = asyncio.run_coroutine_threadsafe(_teardown(), loop)
                    fut.result(timeout=0.85)
                except Exception:  # noqa: BLE001
                    pass
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.35)
        with self._lock:
            self._async_loop = None
            self._loop_thread = None
            self._channel = self._injected_channel
            self._state = "stopped"

    def status(self) -> dict[str, Any]:
        with self._lock:
            st: dict[str, Any] = {
                "platform": self.platform,
                "state": self._state,
                "error": self._error,
                "started_at": self._started_at,
                "last_event_at": self._last_event_at,
                "reconnects": self._reconnects,
                "cardkit_mode": self.cardkit_mode,
            }
            channel = self._channel
            bot_name = str(self._bot_info.get("app_name") or "").strip()
            bot_open_id = self.bot_open_id
            cardkit_auth_url = self._cardkit_auth_url if self._cardkit_available is False else ""
        if channel is not None and hasattr(channel, "connection_snapshot"):
            try:
                snap = channel.connection_snapshot()
                snap_state = str(getattr(snap, "state", "") or "").lower()
                snap_ready = bool(getattr(snap, "ready", False))
                if st["state"] != "stopped":
                    if snap_ready or snap_state == "connected":
                        st["state"] = "connected"
                    elif snap_state in ("reconnecting", "connecting", "error"):
                        st["state"] = snap_state
                snap_reconn = int(getattr(snap, "reconnect_attempts", 0) or 0)
                if snap_reconn > st["reconnects"]:
                    st["reconnects"] = snap_reconn
                snap_err = getattr(snap, "last_error", None)
                if snap_err and not st["error"]:
                    st["error"] = str(snap_err)
            except Exception:  # noqa: BLE001
                pass
        if bot_name:
            st["bot_name"] = bot_name
        if bot_open_id:
            st["bot_open_id"] = bot_open_id
        if cardkit_auth_url:
            st["cardkit_auth_url"] = cardkit_auth_url
        return st

    def _inbox_dir(self) -> Path:
        root = self._home_root if self._home_root is not None else assistant_home.assistant_home()
        inbox = root / "inbox"
        inbox.mkdir(parents=True, exist_ok=True, mode=0o700)
        return inbox

    async def _download_sdk_resource(self, message_id: str, res: Any) -> Attachment | None:
        file_key = str(getattr(res, "file_key", "") or "").strip()
        if not file_key:
            return None
        res_type = str(getattr(res, "type", "file") or "file").lower()
        kind = res_type if res_type in ("image", "audio", "video") else "file"
        raw_name = str(getattr(res, "file_name", "") or "").strip()
        safe_name = _sanitize_download_name(raw_name or _resource_default_name(res_type, file_key), file_key)
        mime = _resource_default_mime(res_type, safe_name)
        att = Attachment(kind=kind, name=safe_name, mime=mime, url=file_key)
        channel = self._channel
        if channel is None:
            return att
        dl_type = "image" if res_type == "image" else "file"
        inbox = self._inbox_dir()
        try:
            if hasattr(channel, "download_resource_to_file"):
                dl_path = await channel.download_resource_to_file(
                    file_key,
                    resource_type=dl_type,
                    message_id=message_id or None,
                    dest_dir=inbox,
                    file_name=safe_name,
                )
                p = Path(dl_path)
                if p.is_file():
                    data = p.read_bytes()
                    att.path = str(p)
                    att.data = data
                    att.size = len(data)
                    att.mime = _resource_default_mime(res_type, p.name)
                    return att
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu resource download_to_file failed: %s", type(exc).__name__)
        try:
            if hasattr(channel, "download_resource"):
                data = await channel.download_resource(file_key, dl_type, message_id=message_id or None)
                if isinstance(data, (bytes, bytearray)) and data:
                    blob = bytes(data)
                    att.data = blob
                    att.size = len(blob)
                    target = inbox / safe_name
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(blob)
                    att.path = str(target)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu resource download failed: %s", type(exc).__name__)
        return att

    async def _resolve_quoted_text(self, channel: Any, reply_to: str) -> str:
        """Fetch and normalize quoted message content, expanding merge_forward when needed."""
        q_text = ""
        is_merge_forward = False
        fetch_q = getattr(channel, "fetch_quoted_context", None)
        if callable(fetch_q):
            try:
                quoted = await asyncio.wait_for(fetch_q(reply_to), timeout=5.0)
                if quoted is not None:
                    q_text = str(getattr(quoted, "text", "") or "").strip()
                    ctype = str(getattr(quoted, "content_type", "") or "").lower()
                    if ctype == "merge_forward" or q_text == "Merged and Forwarded Message":
                        is_merge_forward = True
            except Exception:  # noqa: BLE001
                logger.debug("Feishu fetch_quoted_context failed for %s", reply_to, exc_info=True)

        if is_merge_forward or not q_text:
            fetch_msg = getattr(channel, "fetch_message", None)
            if callable(fetch_msg):
                try:
                    raw_resp = await asyncio.wait_for(fetch_msg(reply_to), timeout=5.0)
                    expanded = _extract_merge_forward_items(raw_resp, force_forwarded=is_merge_forward)
                    if expanded:
                        q_text = expanded
                except Exception:  # noqa: BLE001
                    logger.debug("Feishu fetch_message fallback failed for %s", reply_to, exc_info=True)

        return _clean_feishu_quoted_text(q_text)

    async def _on_sdk_message(self, sdk_msg: Any) -> None:
        if self._on_message is None or sdk_msg is None:
            return
        sender = getattr(sdk_msg, "sender", None)
        sender_type = str(
            getattr(sdk_msg, "sender_type", None)
            or getattr(sender, "sender_type", None)
            or ""
        ).lower()
        sender_is_bot = bool(getattr(sender, "is_bot", False)) or sender_type in ("app", "bot")
        if sender_is_bot and not self.peer_bot_open_ids:
            return
        conv = getattr(sdk_msg, "conversation", None)
        chat_id = str(getattr(sdk_msg, "chat_id", None) or getattr(conv, "chat_id", "") or "").strip()
        sender_id = str(
            getattr(sdk_msg, "sender_id", None)
            or getattr(sender, "open_id", None)
            or getattr(sender, "user_id", None)
            or getattr(sender, "union_id", None)
            or ""
        ).strip()
        message_id = str(getattr(sdk_msg, "message_id", None) or getattr(sdk_msg, "id", "") or "").strip()
        if not chat_id or not sender_id:
            return

        chat_type = str(getattr(sdk_msg, "chat_type", None) or getattr(conv, "chat_type", "p2p") or "p2p").lower()
        is_dm = chat_type in ("p2p", "private")

        if sender_is_bot and not self.bot_open_id and self._channel is not None:
            ident_attr = getattr(self._channel, "bot_identity", None)
            self._sync_bot_identity_obj(ident_attr() if callable(ident_attr) else ident_attr)
        mentions = list(getattr(sdk_msg, "mentions", None) or ())
        self_ids = self._effective_self_open_ids()
        if sender_is_bot:
            # Fail closed for peer bots: require known self identity and explicit mention matching self_ids.
            mentioned_bot = bool(self_ids and mentions and any(_mention_open_id(m) in self_ids for m in mentions))
            sender_oid = str(getattr(sdk_msg, "sender_id", None) or getattr(sender, "open_id", None) or "").strip()
            if is_dm or not self_ids or not mentioned_bot:
                return
            if not sender_oid or sender_oid in self_ids:
                return
            if sender_oid not in self.peer_bot_open_ids:
                return
            sender_id = sender_oid
        else:
            mentioned_bot = bool(getattr(sdk_msg, "mentioned_bot", False))
            if not mentioned_bot and mentions:
                if self_ids:
                    mentioned_bot = any(_mention_open_id(m) in self_ids for m in mentions)
                elif any(bool(getattr(m, "is_bot", False)) for m in mentions):
                    mentioned_bot = False
        if not is_dm and self.require_mention_in_groups and not mentioned_bot:
            return

        raw_body = getattr(sdk_msg, "body_text", None)
        raw_content = getattr(sdk_msg, "content_text", None)
        text = str(raw_body if raw_body not in (None, "") else (raw_content or ""))
        if not is_dm and mentioned_bot:
            text = _MENTION_RE.sub("", text).strip()
        else:
            text = text.strip()

        if text:
            text = _strip_card_upgrade_noise(text)

        raw_dict = getattr(sdk_msg, "raw", None)
        raw_map = raw_dict if isinstance(raw_dict, dict) else {}
        reply_to = _extract_reply_to_id(sdk_msg, raw_map)
        raw_resources = list(getattr(sdk_msg, "resources", None) or ())

        channel = self._channel
        if reply_to and (text or raw_resources) and not text.startswith("/") and channel is not None:
            q_text = await self._resolve_quoted_text(channel, reply_to)
            if q_text:
                if "\n" in q_text:
                    prefix = f"[Quoted]:\n{q_text}"
                else:
                    prefix = f"[Quoted]: {q_text}"
                text = f"{prefix}\n\n{text}" if text else prefix

        attachments: list[Attachment] = []
        for res in raw_resources:
            att = await self._download_sdk_resource(message_id, res)
            if att is not None:
                attachments.append(att)

        if not text and not attachments:
            return

        raw_ts = getattr(sdk_msg, "create_time", None)
        try:
            ts_val = float(raw_ts) if raw_ts else time.time()
            created_s = ts_val / 1000.0 if ts_val > 1e11 else ts_val
        except (TypeError, ValueError):
            created_s = time.time()

        sender_name = str(getattr(sdk_msg, "sender_name", None) or getattr(sender, "display_name", "") or "")
        msg = InboundMessage(
            platform="feishu",
            chat_id=chat_id,
            sender_id=sender_id,
            is_dm=is_dm,
            text=text,
            attachments=attachments,
            reply_to=reply_to,
            message_id=message_id,
            sender_name=sender_name,
            mentioned_bot=mentioned_bot,
            is_bot=sender_is_bot,
            timestamp=created_s,
            raw=raw_map,
        )
        with self._lock:
            self._last_event_at = time.time()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._on_message, msg)

    async def _on_sdk_card_action(self, event: Any) -> dict[str, Any]:
        """Bridge SDK CardActionEvent into owner-gated secret handler and immediately destroy form."""
        raw_map = getattr(event, "raw", None)
        raw_inner = raw_map.get("event") if isinstance(raw_map, dict) and isinstance(raw_map.get("event"), dict) else {}
        raw_action = raw_inner.get("action") if isinstance(raw_inner.get("action"), dict) else {}
        raw_ctx = raw_inner.get("context") if isinstance(raw_inner.get("context"), dict) else {}
        raw_op = raw_inner.get("operator") if isinstance(raw_inner.get("operator"), dict) else {}

        operator = getattr(event, "operator", None)
        action = getattr(event, "action", None)
        op_id = str(getattr(operator, "open_id", None) or raw_op.get("open_id") or "").strip()
        chat_id = str(getattr(event, "chat_id", None) or raw_ctx.get("open_chat_id") or "").strip()
        message_id = str(getattr(event, "message_id", None) or raw_ctx.get("open_message_id") or "").strip()
        value = getattr(action, "value", None)
        if isinstance(value, str) and value.strip():
            value = _as_dict(value)
        if not isinstance(value, dict):
            raw_v = raw_action.get("value")
            value = _as_dict(raw_v) if isinstance(raw_v, str) else (raw_v if isinstance(raw_v, dict) else {})
        form_value = getattr(action, "form_value", None)
        if not isinstance(form_value, dict):
            form_value = raw_action.get("form_value") if isinstance(raw_action.get("form_value"), dict) else {}

        event_dict = {
            "operator": {"open_id": op_id},
            "context": {"open_chat_id": chat_id, "open_message_id": message_id},
            "action": {"value": value, "form_value": form_value},
        }
        resp = self.handle_card_action_dict(event_dict)
        card_wrap = resp.get("card") if isinstance(resp, dict) else None
        card_data = card_wrap.get("data") if isinstance(card_wrap, dict) else None
        channel = self._channel
        if isinstance(card_data, dict) and message_id and channel is not None and hasattr(channel, "update_card"):
            try:
                await channel.update_card(message_id, card_data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu card action replacement update failed: %s", type(exc).__name__)
        return resp

    def bind_secret_context(
        self,
        *,
        owner_checker: Callable[[str], bool] | None = None,
        provider_store: Any = None,
        channel_store: Any = None,
        on_provider_activate: Callable[[str], Any] | None = None,
        on_channel_reload: Callable[[], Any] | None = None,
        on_secret_saved: Callable[[dict[str, Any]], Any] | None = None,
        on_stop_turn: Callable[..., Any] | None = None,
        home_root: Path | None = None,
    ) -> None:
        """Attach owner-gate, secret stores, and hot-reload callbacks for card actions."""
        if owner_checker is not None and self._owner_checker is None:
            self._owner_checker = owner_checker
        if provider_store is not None and self._provider_store is None:
            self._provider_store = provider_store
        if channel_store is not None and self._channel_store is None:
            self._channel_store = channel_store
        if on_provider_activate is not None and self._on_provider_activate is None:
            self._on_provider_activate = on_provider_activate
        if on_channel_reload is not None and self._on_channel_reload is None:
            self._on_channel_reload = on_channel_reload
        if on_secret_saved is not None and self._on_secret_saved is None:
            self._on_secret_saved = on_secret_saved
        if on_stop_turn is not None and self._on_stop_turn is None:
            self._on_stop_turn = on_stop_turn
        if home_root is not None and self._home_root is None:
            self._home_root = Path(home_root).expanduser()

    def _prune_secret_nonces_locked(self, now: float) -> None:
        expired = [k for k, v in self._secret_nonces.items() if float(v.get("expires_at") or 0.0) <= now]
        for k in expired:
            self._secret_nonces.pop(k, None)

    def _is_authorized_owner(self, open_id: str) -> bool:
        clean = str(open_id or "").strip()
        if not clean:
            return False
        if self._owner_checker is not None:
            return bool(self._owner_checker(clean))
        if self._channel_store is not None:
            return bool(self._channel_store.is_owner("feishu", clean))
        return False

    def _prefill_defaults(self, kind: str, target: str) -> dict[str, str]:
        defaults: dict[str, str] = {}
        if kind == "provider" and target and self._provider_store is not None:
            try:
                prof = self._provider_store.get_profile(target, include_secret=False)
                defaults["profile_name"] = str(prof.get("name") or target)
                defaults["base_url"] = str(prof.get("api_base") or "")
                defaults["model"] = str(prof.get("model") or "")
            except Exception:  # noqa: BLE001
                defaults["profile_name"] = target
        elif kind == "channel" and target and self._channel_store is not None:
            cfg = self._channel_store.adapter_config(target)
            for fname, _label, is_sec, _ph in CHANNEL_SECRET_FIELDS.get(target, ()):
                if not is_sec and cfg.get(fname):
                    defaults[fname] = str(cfg[fname])
        return defaults

    def send_secret_card(
        self,
        *,
        chat_id: str,
        owner_open_id: str = "",
        kind: str = "provider",
        target: str = "",
        note: str = "",
        reply_to: str | None = None,
        ttl_s: float = SECRET_NONCE_TTL_S,
        now: float | None = None,
        notify_on_save: bool = False,
    ) -> dict[str, Any]:
        """Register a single-use nonce and send a password-masked Card JSON 2.0 form."""
        norm_kind = normalize_secret_kind(kind)
        clean_chat = str(chat_id or "").strip()
        if not clean_chat:
            raise ValueError("Feishu secret card requires a target chat_id.")
        clean_target = str(target or "").strip()
        if norm_kind == "provider_key":
            if self._provider_store is None:
                from freehand.assistant.providers import ProviderStore
                pstore = ProviderStore()
            else:
                pstore = self._provider_store
            if not clean_target:
                clean_target = str(pstore.readonly_summary().get("active") or "").strip()
            if not clean_target:
                raise ValueError("Specify a provider profile name for provider-key secret card.")
            pstore.get_profile(clean_target, include_secret=False)
        elif norm_kind == "channel":
            clean_target = clean_target.lower()
            if clean_target not in CHANNEL_SECRET_FIELDS:
                choices = ", ".join(sorted(CHANNEL_SECRET_FIELDS))
                raise ValueError(f"Unsupported channel {target!r}; expected one of: {choices}.")
        elif norm_kind == "env":
            if clean_target and not assistant_home.is_valid_env_name(clean_target):
                raise ValueError(
                    f"Invalid environment variable name {clean_target!r}; "
                    "expected ^[A-Za-z_][A-Za-z0-9_]{0,127}$."
                )

        ts = time.time() if now is None else float(now)
        nonce = secrets.token_urlsafe(24)
        defaults = self._prefill_defaults(norm_kind, clean_target)
        card = build_secret_input_card(
            nonce=nonce,
            kind=norm_kind,
            target=clean_target,
            defaults=defaults,
            note=note,
            home=self._home_root,
        )
        with self._lock:
            self._prune_secret_nonces_locked(ts)
            while len(self._secret_nonces) >= SECRET_NONCE_MAX:
                oldest = min(self._secret_nonces.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0))[0]
                self._secret_nonces.pop(oldest, None)
            self._secret_nonces[nonce] = {
                "owner_open_id": str(owner_open_id or "").strip(),
                "chat_id": clean_chat,
                "kind": norm_kind,
                "target": clean_target,
                "notify_on_save": bool(notify_on_save),
                "created_at": ts,
                "expires_at": ts + max(1.0, float(ttl_s)),
            }
        mid = self._deliver_raw(clean_chat, "interactive", card, reply_to)
        if not mid:
            with self._lock:
                self._secret_nonces.pop(nonce, None)
            raise FeishuApiError("Failed to deliver Feishu secret-input card.")
        return {
            "ok": True,
            "platform": "feishu",
            "chat_id": clean_chat,
            "kind": norm_kind,
            "target": clean_target,
            "message_id": mid,
            "expires_in_s": int(max(1.0, float(ttl_s))),
            "notify_on_save": bool(notify_on_save),
        }

    def _trigger_bg(self, fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        threading.Thread(
            target=self._run_bg_safe,
            args=(fn, args),
            name="freehand-feishu-secret-hook",
            daemon=True,
        ).start()

    @staticmethod
    def _run_bg_safe(fn: Callable[..., Any], args: tuple[Any, ...]) -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu secret card post-save hook failed: %s", type(exc).__name__)

    def _dispatch_custom_card_action(
        self,
        *,
        action_log: str,
        ray_action: str,
        value: dict[str, Any],
        form_value: Any,
        operator_id: str,
        chat_id: str,
        message_id: str,
        now: float | None,
        t: Callable[[str, str], str],
    ) -> dict[str, Any]:
        """Append an owner-verified custom card action event to a configured JSONL sink."""
        inbox_path = Path(action_log).expanduser()
        lock_path = inbox_path.with_suffix(inbox_path.suffix + ".lock")
        redacted_value = _redact_custom_card_payload(dict(value))
        redacted_form_value = (
            _redact_custom_card_payload(dict(form_value)) if isinstance(form_value, dict) else {}
        )
        record = {
            "ts": time.time() if now is None else float(now),
            "status": "pending",
            "action": ray_action,
            "value": redacted_value,
            "form_value": redacted_form_value,
            "operator_id": operator_id,
            "chat_id": chat_id,
            "message_id": message_id,
        }
        try:
            inbox_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            line = json.dumps(record, ensure_ascii=False) + "\n"
            if os.name != "nt":
                try:
                    import fcntl  # POSIX advisory lock
                except ImportError:
                    fcntl = None  # type: ignore[assignment]
                if fcntl is not None:
                    with _open_private_file(lock_path, os.O_RDWR | os.O_CREAT, "a+") as lf:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                        try:
                            with _open_private_file(
                                inbox_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a"
                            ) as fh:
                                fh.write(line)
                        finally:
                            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                else:
                    with self._lock:
                        with _open_private_file(
                            inbox_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a"
                        ) as fh:
                            fh.write(line)
            else:
                with self._lock:
                    with open(inbox_path, "a", encoding="utf-8") as fh:
                        fh.write(line)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu custom card action sink failed: %s", type(exc).__name__)
            return {
                "toast": {
                    "type": "error",
                    "content": t("卡片操作记录失败，请稍后重试", "Failed to record card action."),
                }
            }
        toast_type = str(redacted_value.get("toast_type") or "info").strip().lower()
        if toast_type not in ("info", "success", "warning", "error"):
            toast_type = "info"
        toast_text = str(redacted_value.get("toast") or "").strip() or t(
            "已收到卡片操作，正在处理…", "Card action received, processing…"
        )
        return {"toast": {"type": toast_type, "content": toast_text}}

    def handle_card_action_dict(self, event_dict: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Handle Feishu card.action.trigger payload with owner-only gate and zero secret logging."""
        lang = i18n.resolve_language(self._home_root)
        t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
        inner = event_dict.get("event") if isinstance(event_dict.get("event"), dict) else event_dict
        operator = inner.get("operator") if isinstance(inner.get("operator"), dict) else {}
        context = inner.get("context") if isinstance(inner.get("context"), dict) else {}
        action = inner.get("action") if isinstance(inner.get("action"), dict) else {}
        operator_id = str(operator.get("open_id") or "").strip()
        open_chat_id = str(context.get("open_chat_id") or "").strip()
        open_message_id = str(context.get("open_message_id") or "").strip()

        raw_val = action.get("value")
        if isinstance(raw_val, str) and raw_val.strip():
            raw_val = _as_dict(raw_val)
        value = raw_val if isinstance(raw_val, dict) else {}
        ray_action = str(value.get("ray_action") or "").strip()

        # Route interactive Stop button callbacks before secret-card nonce handling.
        if ray_action == "stop_turn":
            stop_chat = open_chat_id or str(value.get("chat_id") or "").strip()
            turn_token = str(value.get("turn_token") or "").strip()
            if not self._is_authorized_owner(operator_id):
                logger.warning("Feishu stop_turn rejected: unauthorized operator")
                return {
                    "toast": {
                        "type": "error",
                        "content": t(
                            "仅已配对的主人可停止当前任务",
                            "Only a paired owner may stop the active turn.",
                        ),
                    }
                }
            if self._on_stop_turn is None:
                return {"toast": {"type": "info", "content": t("当前任务已结束", "Turn already finished.")}}
            try:
                sig = inspect.signature(self._on_stop_turn)
                accepts_token = "turn_token" in sig.parameters or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_token = False
            stop_kwargs: dict[str, Any] = {
                "platform": "feishu",
                "chat_id": stop_chat,
                "sender_id": operator_id,
                "message_id": open_message_id,
            }
            if accepts_token:
                stop_kwargs["turn_token"] = turn_token
            result = self._on_stop_turn(**stop_kwargs)
            if isinstance(result, dict) and result.get("authorized") is False:
                logger.warning("Feishu stop_turn rejected: unauthorized operator")
                return {
                    "toast": {
                        "type": "error",
                        "content": t(
                            "仅已配对的主人可停止当前任务",
                            "Only a paired owner may stop the active turn.",
                        ),
                    }
                }
            stopped = bool(result.get("stopped")) if isinstance(result, dict) else bool(result)
            if stopped:
                return {"toast": {"type": "info", "content": t("正在停止当前任务…", "Stopping current turn…")}}
            return {"toast": {"type": "info", "content": t("当前任务已结束", "Turn already finished.")}}

        # Owner-only gate MUST run before inspecting or consuming any nonce.
        if not self._is_authorized_owner(operator_id):
            return {
                "toast": {
                    "type": "error",
                    "content": t("仅已配对的主人可操作此安全录入卡片",
                                 "Only a paired owner may submit this secret card."),
                }
            }

        # Generic custom card action sink (owner-only, opt-in via env var).
        if ray_action and ray_action not in ("secret_submit", "secret_cancel"):
            action_log = os.environ.get("FREEHAND_FEISHU_CARD_ACTION_LOG", "").strip()
            if action_log:
                return self._dispatch_custom_card_action(
                    action_log=action_log,
                    ray_action=ray_action,
                    value=value,
                    form_value=action.get("form_value"),
                    operator_id=operator_id,
                    chat_id=open_chat_id,
                    message_id=open_message_id,
                    now=now,
                    t=t,
                )

        nonce = str(value.get("nonce") or "").strip()
        if ray_action not in ("secret_submit", "secret_cancel") or not nonce:
            return {"toast": {"type": "error", "content": t("无效的安全卡片操作", "Invalid secret card action.")}}

        ts = time.time() if now is None else float(now)
        with self._lock:
            self._prune_secret_nonces_locked(ts)
            entry = self._secret_nonces.get(nonce)
            if entry is None:
                return {
                    "toast": {
                        "type": "error",
                        "content": t("卡片已过期或已使用，请重新发送 /secret",
                                     "Card expired or already used. Send /secret again."),
                    }
                }
            bound_owner = str(entry.get("owner_open_id") or "").strip()
            bound_chat = str(entry.get("chat_id") or "").strip()
            if bound_owner and operator_id != bound_owner:
                return {
                    "toast": {
                        "type": "error",
                        "content": t("仅卡片发起人可提交此安全录入卡片",
                                     "Only the owner who requested this card may submit it."),
                    }
                }
            if open_chat_id and bound_chat and open_chat_id != bound_chat:
                return {
                    "toast": {
                        "type": "error",
                        "content": t("卡片会话不匹配，操作已拒绝", "Chat mismatch; action rejected."),
                    }
                }
            if ray_action == "secret_cancel":
                self._secret_nonces.pop(nonce, None)
                cancel_msg = t("已取消本次安全录入", "Secret entry canceled.")
                return {
                    "toast": {"type": "info", "content": cancel_msg},
                    "card": {
                        "type": "raw",
                        "data": build_secret_result_card(
                            t("已取消安全录入", "Secret Entry Canceled"),
                            [cancel_msg],
                            template="grey",
                        ),
                    },
                }
            kind = str(entry.get("kind") or "")
            target = str(entry.get("target") or "")

        form_raw = action.get("form_value")
        form = form_raw if isinstance(form_raw, dict) else {}
        if kind == "provider":
            prof_name = str(form.get("profile_name") or target).strip().lower()
            api_key = str(form.get("api_key") or "").strip()
            if not prof_name:
                return {"toast": {"type": "warning", "content": t("请填写 Profile 名称", "Enter a profile name.")}}
            if not api_key:
                return {"toast": {"type": "warning", "content": t("请填写 API Key", "Enter an API key.")}}
        elif kind == "provider_key":
            api_key = str(form.get("api_key") or "").strip()
            if not api_key:
                return {"toast": {"type": "warning", "content": t("请填写新的 API Key", "Enter the new API key.")}}
        elif kind == "channel":
            fields = CHANNEL_SECRET_FIELDS.get(target, ())
            has_any = any(str(form.get(fname) or "").strip() for fname, _lbl, _is_sec, _ph in fields)
            has_secret = any(str(form.get(fname) or "").strip() for fname, _lbl, is_sec, _ph in fields if is_sec)
            if not has_any or not has_secret:
                return {
                    "toast": {
                        "type": "warning",
                        "content": t("请至少填写一项密钥/Token", "Enter at least one secret or token."),
                    }
                }
        elif kind == "env":
            key_name = str(form.get("key_name") or target).strip()
            secret_value = str(form.get("secret_value") or "").strip()
            if not key_name:
                return {
                    "toast": {
                        "type": "warning",
                        "content": t("请填写环境变量名", "Enter an environment variable name."),
                    }
                }
            if not assistant_home.is_valid_env_name(key_name):
                return {
                    "toast": {
                        "type": "error",
                        "content": t(
                            "环境变量名格式无效（仅支持字母/数字/下划线，且不能以数字开头）",
                            "Invalid env var name (letters, digits, underscores; cannot start with a digit).",
                        ),
                    }
                }
            if not secret_value:
                return {"toast": {"type": "warning", "content": t("请填写密钥值", "Enter a secret value.")}}
        else:
            return {"toast": {"type": "error", "content": t("不支持的录入类型", "Unsupported secret card kind.")}}

        with self._lock:
            self._prune_secret_nonces_locked(ts)
            consumed = self._secret_nonces.pop(nonce, None)
            if consumed is None:
                return {
                    "toast": {
                        "type": "error",
                        "content": t("卡片已过期或已使用，请重新发送 /secret",
                                     "Card expired or already used. Send /secret again."),
                    }
                }

        notify_on_save = bool(consumed.get("notify_on_save"))
        bound_chat = str(consumed.get("chat_id") or open_chat_id or "")
        try:
            saved_info = self._persist_secret_submission(kind, target, form, lang=lang)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu secret card save failed: kind=%s err=%s", kind, type(exc).__name__)
            return {
                "toast": {
                    "type": "error",
                    "content": t(f"保存失败 ({type(exc).__name__})", f"Save failed ({type(exc).__name__})"),
                },
                "card": {
                    "type": "raw",
                    "data": build_secret_result_card(
                        t("安全保存失败", "Secure Save Failed"),
                        [t(
                            "未能写入本机配置，请检查输入格式后重新发送 `/secret`。",
                            "Could not write local config. Check the input format and send `/secret` again.",
                        )],
                        template="red",
                    ),
                },
            }

        post_hook = saved_info.get("post_hook")
        post_args = tuple(saved_info.get("post_args") or ())
        receipt = {
            "kind": str(saved_info["kind"]),
            "target": str(saved_info["target"]),
            "masked": str(saved_info["masked"]),
            "storage_hint": str(saved_info["storage_hint"]),
            "chat_id": bound_chat,
            "platform": "feishu",
        }
        if post_hook is not None or (notify_on_save and self._on_secret_saved is not None):
            def _run_after_save() -> None:
                if post_hook is not None:
                    post_hook(*post_args)
                if notify_on_save and self._on_secret_saved is not None:
                    self._on_secret_saved(receipt)

            self._trigger_bg(_run_after_save)

        card = build_secret_result_card(
            t("安全保存成功", "Saved Securely"),
            saved_info["card_lines"],
            template="green",
        )
        return {
            "toast": {
                "type": "success",
                "content": t(f"已安全保存 {saved_info['target']}", f"Saved {saved_info['target']} securely"),
            },
            "card": {"type": "raw", "data": card},
        }

    def _persist_secret_submission(
        self,
        kind: str,
        target: str,
        form: dict[str, Any],
        *,
        lang: str | None = None,
    ) -> dict[str, Any]:
        from freehand.assistant import providers as asst_providers
        from freehand.gateway.security import ChannelStore

        eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(self._home_root)
        t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=eff_lang)

        if kind in ("provider", "provider_key"):
            pstore = self._provider_store or asst_providers.ProviderStore()
            if kind == "provider_key":
                api_key = str(form.get("api_key") or "").strip()
                prev = pstore.get_profile(target, include_secret=True)
                saved = pstore.add_profile(
                    prev["name"],
                    preset=str(prev.get("preset") or ""),
                    protocol=str(prev.get("protocol") or ""),
                    api_base=str(prev.get("api_base") or ""),
                    model=str(prev.get("model") or ""),
                    models=list(prev.get("models") or []),
                    api_key=api_key,
                    api_key_env="" if api_key else str(prev.get("api_key_env") or ""),
                    auth="api_key" if api_key else str(prev.get("auth") or ""),
                    effort=str(prev.get("effort") or ""),
                    engine=str(prev.get("engine") or ""),
                    activate=bool(prev.get("active")),
                )
                masked = str(saved.get("api_key_masked") or asst_providers.mask_secret(api_key))
                return {
                    "kind": "provider_key",
                    "target": saved["name"],
                    "masked": masked,
                    "storage_hint": "rotated in 0600 ~/.ray-fh/providers.json; never print raw value",
                    "card_lines": [
                        t(f"✅ 已安全保存：{saved['name']} ({masked})",
                          f"✅ Saved securely: {saved['name']} ({masked})"),
                        t("密钥未进入聊天记录与记忆库",
                          "Secret never entered chat history or memory."),
                    ],
                    "post_hook": self._on_provider_activate if saved.get("active") else None,
                    "post_args": (saved["name"],) if saved.get("active") else (),
                }

            prof_name = str(form.get("profile_name") or target).strip().lower()
            api_key = str(form.get("api_key") or "").strip()
            base_url = str(form.get("base_url") or "").strip()
            model = str(form.get("model") or "").strip()
            activate_raw = str(form.get("activate") if form.get("activate") is not None else "true").strip().lower()
            activate = activate_raw not in ("false", "0", "no", "off")
            prev_raw: dict[str, Any] = {}
            try:
                prev_raw = pstore.get_profile(prof_name, include_secret=True)
            except Exception:  # noqa: BLE001
                prev_raw = {}
            inferred_preset = str(prev_raw.get("preset") or "")
            if not inferred_preset and prof_name in asst_providers.PROVIDER_PRESETS:
                cand_preset = asst_providers.PROVIDER_PRESETS[prof_name]
                if cand_preset.get("auth") != "subscription_bridge":
                    inferred_preset = prof_name
            eff_proto = str(prev_raw.get("protocol") or ("" if inferred_preset else "openai-chat"))
            eff_base = base_url or str(prev_raw.get("api_base") or "")
            eff_model = model or str(prev_raw.get("model") or "")
            saved = pstore.add_profile(
                prof_name,
                preset=inferred_preset,
                protocol=eff_proto,
                api_base=eff_base,
                model=eff_model,
                models=list(prev_raw.get("models") or []) or None,
                api_key=api_key,
                api_key_env="" if api_key else str(prev_raw.get("api_key_env") or ""),
                auth="api_key" if api_key else str(prev_raw.get("auth") or "api_key"),
                effort=str(prev_raw.get("effort") or ""),
                engine=str(prev_raw.get("engine") or ""),
                activate=activate,
            )
            masked = str(saved.get("api_key_masked") or asst_providers.mask_secret(api_key))
            act_hint = " and activated" if activate else ""
            return {
                "kind": "provider",
                "target": saved["name"],
                "masked": masked,
                "storage_hint": f"saved to 0600 ~/.ray-fh/providers.json{act_hint}; never print raw value",
                "card_lines": [
                    t(f"✅ 已安全保存：{saved['name']} ({masked})",
                      f"✅ Saved securely: {saved['name']} ({masked})"),
                    t("密钥未进入聊天记录与记忆库",
                      "Secret never entered chat history or memory."),
                ],
                "post_hook": self._on_provider_activate if activate else None,
                "post_args": (saved["name"],) if activate else (),
            }

        if kind == "env":
            key_name = str(form.get("key_name") or target).strip()
            secret_value = str(form.get("secret_value") or "").strip()
            assistant_home.AssistantHome(self._home_root).set_secret_env(
                key_name,
                secret_value,
                inject_env=True,
            )
            masked = asst_providers.mask_secret(secret_value)
            return {
                "kind": "env",
                "target": key_name,
                "masked": masked,
                "storage_hint": (
                    "saved to 0600 ~/.ray-fh/secrets.env and loaded into live env; never print raw value"
                ),
                "card_lines": [
                    t(f"✅ 已安全保存环境变量：{key_name} ({masked})",
                      f"✅ Saved env secret: {key_name} ({masked})"),
                    t(
                        "已写入 0600 ~/.ray-fh/secrets.env 并注入当前运行环境，密钥未进入聊天记录与记忆库",
                        "Written to 0600 ~/.ray-fh/secrets.env and injected into live env; "
                        "secret never entered chat history or memory.",
                    ),
                ],
                "post_hook": None,
                "post_args": (),
            }

        cstore = self._channel_store or ChannelStore()
        cfg = cstore.adapter_config(target)
        cfg["enabled"] = True
        masked_parts: list[str] = []
        for fname, _label, is_sec, _ph in CHANNEL_SECRET_FIELDS[target]:
            val = str(form.get(fname) or "").strip()
            if not val:
                continue
            cfg[fname] = val
            # Clear stale env indirection so the newly saved literal secret is not shadowed.
            cfg.pop(f"{fname}_env", None)
            if is_sec:
                masked_parts.append(f"{fname}={asst_providers.mask_secret(val)}")
        cstore.set_adapter_config(target, cfg)
        masked = ", ".join(masked_parts) or "****"
        return {
            "kind": "channel",
            "target": target,
            "masked": masked,
            "storage_hint": "saved to 0600 ~/.ray-fh/channels.json and reloading gateway; never print raw value",
            "card_lines": [
                t(f"✅ 已安全保存：{target} ({masked})",
                  f"✅ Saved securely: {target} ({masked})"),
                t("密钥未进入聊天记录与记忆库",
                  "Secret never entered chat history or memory."),
            ],
            "post_hook": self._on_channel_reload,
            "post_args": (),
        }

    async def _async_upload_image(self, data: bytes, file_name: str = "image.png") -> str | None:
        channel = self._ensure_channel()
        if hasattr(channel, "upload_media"):
            try:
                source = _build_media_source(data, self._sdk)
                key = await channel.upload_media(source, kind="image", file_name=file_name)
                return str(key).strip() if key else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu image upload failed: %s", type(exc).__name__)
                return None
        return None

    async def _async_upload_file(self, name: str, data: bytes) -> str | None:
        channel = self._ensure_channel()
        if hasattr(channel, "upload_media"):
            try:
                source = _build_media_source(data, self._sdk)
                key = await channel.upload_media(source, kind="file", file_name=name or "attachment")
                return str(key).strip() if key else None
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu file upload failed: %s", type(exc).__name__)
                return None
        return None

    def _effective_self_open_ids(self) -> frozenset[str]:
        with self._lock:
            ids = set(self.self_open_ids)
            if self.bot_open_id:
                ids.add(self.bot_open_id)
            info_oid = str(self._bot_info.get("open_id") or "").strip()
            if info_oid:
                ids.add(info_oid)
            return frozenset(ids)

    def _prepare_outbound_text(self, message: OutboundMessage) -> tuple[str, bool, bool | None]:
        meta = message.metadata if isinstance(message.metadata, dict) else {}
        msg_type_override = str(meta.get("msg_type") or "").strip().lower()
        as_text = bool(meta.get("as_text")) or msg_type_override == "text"
        raw_mentions = meta.get("mentions")
        has_mentions = bool(_normalize_mention_specs(raw_mentions))
        force_text = bool(as_text or has_mentions)
        allow_self = bool(meta.get("allow_self_mention"))
        raw_in_thread = meta.get("reply_in_thread")
        reply_in_thread: bool | None = bool(raw_in_thread) if raw_in_thread is not None else None
        effective_text = message.text or ""
        if force_text and (effective_text or has_mentions):
            effective_text, _ = build_feishu_mention_text(
                effective_text,
                raw_mentions,
                self_open_ids=self._effective_self_open_ids(),
                allow_self_mention=allow_self,
            )
        return effective_text, force_text, reply_in_thread

    def validate_outbound(self, message: OutboundMessage) -> None:
        """Pre-validate opt-in text/@mention options (fail-closed before sending any chunk)."""
        self._prepare_outbound_text(message)

    async def _async_deliver_raw(
        self,
        chat_id: str,
        msg_type: str,
        content: dict[str, Any],
        reply_to: str | None,
        *,
        reply_in_thread: bool | None = None,
    ) -> str | None:
        channel = self._ensure_channel()
        if msg_type == "interactive":
            payload: dict[str, Any] = {"card": content}
        elif msg_type == "text":
            payload = {"text": str(content.get("text") or "")}
        elif msg_type == "image":
            payload = {"image": {"source": str(content.get("image_key") or "")}}
        elif msg_type == "file":
            payload = {"file": {"source": str(content.get("file_key") or "")}}
        else:
            payload = {"text": json.dumps(content, ensure_ascii=False)}
        if reply_to:
            opts: dict[str, Any] = {"reply_to": reply_to}
            if reply_in_thread is not None:
                opts["reply_in_thread"] = bool(reply_in_thread)
            if not chat_id:
                opts["reply_target_gone"] = "fail"
        else:
            recv_type = "open_id" if str(chat_id or "").strip().startswith("ou_") else "chat_id"
            opts = {"receive_id_type": recv_type}
        res = await channel.send(chat_id, payload, opts)
        if getattr(res, "success", False):
            mid = str(getattr(res, "message_id", "") or "").strip()
            return mid or None
        action = "message.reply" if reply_to else "message.create"
        code, msg = _extract_result_code_msg(res)
        logger.warning("Feishu %s failed (msg_type=%s): code=%s msg=%s", action, msg_type, code, msg)
        return None

    def _deliver_raw(
        self,
        chat_id: str,
        msg_type: str,
        content: dict[str, Any],
        reply_to: str | None,
        *,
        reply_in_thread: bool | None = None,
    ) -> str | None:
        return self.run_async(
            self._async_deliver_raw(
                chat_id,
                msg_type,
                content,
                reply_to,
                reply_in_thread=reply_in_thread,
            )
        )

    def _call_deliver_raw(
        self,
        chat_id: str,
        msg_type: str,
        content: dict[str, Any],
        reply_to: str | None,
        *,
        reply_in_thread: bool | None = None,
    ) -> str | None:
        # Keep the 4-positional-argument call shape when reply_in_thread is unset
        # so legacy monkeypatches in tests remain compatible.
        if reply_in_thread is None:
            return self._deliver_raw(chat_id, msg_type, content, reply_to)
        return self._deliver_raw(chat_id, msg_type, content, reply_to, reply_in_thread=reply_in_thread)

    def _default_resolve_dirs(self) -> list[Path]:
        import tempfile
        from freehand import session

        dirs: list[Path] = []
        configured = self.config.get("resolve_dirs")
        if isinstance(configured, (list, tuple)):
            for entry in configured:
                if entry:
                    dirs.append(Path(str(entry)))
        try:
            ah = assistant_home.AssistantHome(self._home_root)
            for candidate in (ah.workspace_dir, ah.root):
                if candidate not in dirs:
                    dirs.append(candidate)
        except Exception:  # noqa: BLE001
            pass
        try:
            sdir = session.sessions_dir()
            if sdir not in dirs:
                dirs.append(sdir)
        except Exception:  # noqa: BLE001
            pass
        for tmp_cand in (Path(tempfile.gettempdir()), Path("/tmp")):
            if tmp_cand.exists() and tmp_cand not in dirs:
                dirs.append(tmp_cand)
        return dirs

    def _deliver_text_chunk(
        self,
        chat_id: str,
        chunk: str,
        reply_to: str | None,
        *,
        prefer_card: bool,
        reply_in_thread: bool | None = None,
        image_uploader: Callable[[bytes], str | None] | None = None,
        resolve_dirs: Sequence[Path | str] | None = None,
        delivered_image_keys: set[str] | None = None,
    ) -> str | None:
        if prefer_card:
            try:
                card = build_markdown_card(
                    chunk,
                    image_uploader=image_uploader,
                    resolve_dirs=resolve_dirs,
                )
                mid = self._call_deliver_raw(
                    chat_id, "interactive", card, reply_to, reply_in_thread=reply_in_thread
                )
                if mid:
                    if delivered_image_keys is not None:
                        for elem in card.get("body", {}).get("elements", []):
                            if elem.get("tag") == "img" and elem.get("img_key"):
                                delivered_image_keys.add(str(elem["img_key"]))
                    return mid
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu rich card delivery failed: %s", type(exc).__name__)
            try:
                safe_card = build_safe_markdown_card(chunk)
                mid = self._call_deliver_raw(
                    chat_id, "interactive", safe_card, reply_to, reply_in_thread=reply_in_thread
                )
                if mid:
                    return mid
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu safe card fallback failed: %s", type(exc).__name__)
        return self._call_deliver_raw(
            chat_id, "text", {"text": chunk}, reply_to, reply_in_thread=reply_in_thread
        )

    def send(self, message: OutboundMessage) -> str | None:
        effective_text, force_text, reply_in_thread = self._prepare_outbound_text(message)
        upload_cache: dict[bytes, str | None] = {}
        delivered_image_keys: set[str] = set()

        def _upload_cached(data: bytes) -> str | None:
            digest = hashlib.sha256(data).digest()
            if digest in upload_cache:
                return upload_cache[digest]
            try:
                key = self.run_async(self._async_upload_image(data))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu image upload failed: %s", type(exc).__name__)
                key = None
            upload_cache[digest] = key
            return key

        resolve_dirs = self._default_resolve_dirs()
        last_id: str | None = None
        if effective_text:
            for idx, chunk in enumerate(chunk_markdown(effective_text, self.max_message_chars)):
                prefer_card = False if force_text else bool(message.progress or has_markdown_formatting(chunk))
                chunk_reply_to = (
                    message.reply_to
                    if (message.reply_to and (idx == 0 or reply_in_thread is True))
                    else None
                )
                chunk_in_thread = reply_in_thread if chunk_reply_to else None
                mid = self._deliver_text_chunk(
                    message.chat_id,
                    chunk,
                    chunk_reply_to,
                    prefer_card=prefer_card,
                    reply_in_thread=chunk_in_thread,
                    image_uploader=_upload_cached,
                    resolve_dirs=resolve_dirs,
                    delivered_image_keys=delivered_image_keys,
                )
                if mid:
                    last_id = mid
        att_reply_to = message.reply_to if (message.reply_to and reply_in_thread is True) else None
        att_in_thread = True if att_reply_to else None
        for att in message.attachments:
            if not att.data:
                continue
            if att.kind == "image":
                digest = hashlib.sha256(att.data).digest()
                if digest in upload_cache and upload_cache[digest] in delivered_image_keys:
                    continue
                key = _upload_cached(att.data)
                if key:
                    last_id = (
                        self._call_deliver_raw(
                            message.chat_id,
                            "image",
                            {"image_key": key},
                            att_reply_to,
                            reply_in_thread=att_in_thread,
                        )
                        or last_id
                    )
            else:
                try:
                    key = self.run_async(self._async_upload_file(att.name, att.data))
                except Exception:  # noqa: BLE001
                    key = None
                if key:
                    last_id = (
                        self._call_deliver_raw(
                            message.chat_id,
                            "file",
                            {"file_key": key},
                            att_reply_to,
                            reply_in_thread=att_in_thread,
                        )
                        or last_id
                    )
        return last_id

    def _mark_cardkit_fallback(self, exc: BaseException) -> None:
        auth_url = _resolve_cardkit_auth_url(exc, app_id=self.app_id, domain=self.domain)
        with self._lock:
            self._cardkit_available = False
            if auth_url:
                self._cardkit_auth_url = auth_url
            should_log = not self._cardkit_fallback_logged
            self._cardkit_fallback_logged = True
        if should_log:
            url_hint = f" Grant URL: {auth_url}." if auth_url else ""
            logger.warning(
                "CardKit scopes cardkit:card:write / cardkit:card not enabled; "
                "falling back to in-place PATCH zero-recall cards (%s). "
                "Upgrade via `ray gateway feishu-init --upgrade-scopes`.%s",
                type(exc).__name__,
                url_hint,
            )

    async def create_turn_card(
        self,
        chat_id: str,
        initial_text: str = "",
        *,
        reply_to: str = "",
        summary: str = "",
        status_md: str = "",
        process_md: str = "",
        answer_md: str | None = None,
        stop_value: dict[str, Any] | None = None,
        lang: str = "",
        card_style: str = "cot",
    ) -> dict[str, Any] | None:
        """Create a streaming CoT or live execution card via CardKit v1 with clean fallbacks."""
        channel = self._ensure_channel()
        eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(self._home_root)
        style = str(card_style or "cot").strip().lower()
        eff_stop = dict(stop_value) if isinstance(stop_value, dict) and stop_value else None

        with self._lock:
            try_cardkit = self._cardkit_available is not False
            try_structured = self._cardkit_structured_supported is not False

        if style == "cot":
            cot_title = format_cot_card_title(status="running", lang=eff_lang)
            eff_process = process_md or initial_text or build_cot_timeline_markdown((), lang=eff_lang)
            eff_summary = summary or cot_title
            if (
                try_cardkit
                and hasattr(channel, "create_card_instance")
                and hasattr(channel, "send_card_by_reference")
            ):
                if try_structured:
                    try:
                        spec = build_cot_card_spec(
                            title=cot_title,
                            process_md=eff_process,
                            streaming=True,
                            stop_value=eff_stop,
                            summary=eff_summary,
                            lang=eff_lang,
                        )
                        panel = spec["body"]["elements"][0]["columns"][0]["elements"][0]
                        cached_proc = str(panel["elements"][0]["content"])
                        card_id = await channel.create_card_instance(spec)
                        res = await channel.send_card_by_reference(
                            chat_id,
                            card_id,
                            receive_id_type="open_id" if str(chat_id or "").strip().startswith("ou_") else "chat_id",
                            reply_to=reply_to or None,
                        )
                        mid = str(getattr(res, "message_id", "") or "").strip()
                        if getattr(res, "success", False) and mid:
                            with self._lock:
                                self._cardkit_available = True
                                self._cardkit_structured_supported = True
                            return {
                                "mode": "cardkit",
                                "card_style": "cot",
                                "structured": True,
                                "card_id": str(card_id),
                                "message_id": mid,
                                "sequence": 0,
                                "chat_id": chat_id,
                                "stop_value": eff_stop,
                                "title": cot_title,
                                "lang": eff_lang,
                                "_elements": {PROCESS_ELEMENT_ID: cached_proc},
                            }
                        code, msg = _extract_result_code_msg(res)
                        err = FeishuApiError(msg or "send_card_by_reference failed", code=code)
                        if _is_cardkit_permission_error(err):
                            self._mark_cardkit_fallback(err)
                            try_cardkit = False
                        elif _is_cardkit_schema_error(err):
                            with self._lock:
                                self._cardkit_structured_supported = False
                                should_log = not self._cardkit_schema_fallback_logged
                                self._cardkit_schema_fallback_logged = True
                            if should_log:
                                logger.warning(
                                    "CardKit rejected CoT card; falling back to single-element stream: %s",
                                    err,
                                )
                            try_structured = False
                        else:
                            logger.warning("CardKit send_card_by_reference failed; falling back to PATCH: %s", err)
                            try_cardkit = False
                    except Exception as exc:  # noqa: BLE001
                        if _is_cardkit_permission_error(exc):
                            self._mark_cardkit_fallback(exc)
                            try_cardkit = False
                        elif _is_cardkit_schema_error(exc):
                            with self._lock:
                                self._cardkit_structured_supported = False
                                should_log = not self._cardkit_schema_fallback_logged
                                self._cardkit_schema_fallback_logged = True
                            if should_log:
                                logger.warning(
                                    "CardKit rejected CoT card; falling back to single-element stream: %s",
                                    exc,
                                )
                            try_structured = False
                        else:
                            logger.warning("CardKit create_card_instance failed; falling back to PATCH: %s", exc)
                            try_cardkit = False

                if try_cardkit and not try_structured:
                    try:
                        simple_spec = build_streaming_card_spec(eff_process, summary=eff_summary)
                        card_id = await channel.create_card_instance(simple_spec)
                        res = await channel.send_card_by_reference(
                            chat_id,
                            card_id,
                            receive_id_type="open_id" if str(chat_id or "").strip().startswith("ou_") else "chat_id",
                            reply_to=reply_to or None,
                        )
                        mid = str(getattr(res, "message_id", "") or "").strip()
                        if getattr(res, "success", False) and mid:
                            with self._lock:
                                self._cardkit_available = True
                            return {
                                "mode": "cardkit",
                                "card_style": "cot",
                                "structured": False,
                                "card_id": str(card_id),
                                "message_id": mid,
                                "sequence": 0,
                                "chat_id": chat_id,
                                "stop_value": eff_stop,
                                "title": cot_title,
                                "lang": eff_lang,
                                "_elements": {STREAM_ELEMENT_ID: simple_spec["body"]["elements"][0]["content"]},
                            }
                        code, msg = _extract_result_code_msg(res)
                        err = FeishuApiError(msg or "send_card_by_reference failed", code=code)
                        if _is_cardkit_permission_error(err):
                            self._mark_cardkit_fallback(err)
                        else:
                            logger.warning("CardKit send_card_by_reference failed; falling back to PATCH: %s", err)
                    except Exception as exc:  # noqa: BLE001
                        if _is_cardkit_permission_error(exc):
                            self._mark_cardkit_fallback(exc)
                        else:
                            logger.warning("CardKit create_card_instance failed; falling back to PATCH: %s", exc)

            cot_patch = build_cot_card_spec(
                title=cot_title,
                process_md=eff_process,
                streaming=False,
                stop_value=eff_stop,
                summary=eff_summary,
                lang=eff_lang,
            )
            panel_patch = cot_patch["body"]["elements"][0]["columns"][0]["elements"][0]
            cached_patch = str(panel_patch["elements"][0]["content"])
            mid = await self._async_deliver_raw(chat_id, "interactive", cot_patch, reply_to or None)
            if mid:
                return {
                    "mode": "patch",
                    "card_style": "cot",
                    "structured": True,
                    "card_id": None,
                    "message_id": mid,
                    "sequence": 0,
                    "chat_id": chat_id,
                    "stop_value": eff_stop,
                    "title": cot_title,
                    "lang": eff_lang,
                    "_elements": {PROCESS_ELEMENT_ID: cached_patch},
                }
            patch_card = build_live_patch_card(eff_process, summary=eff_summary)
            mid = await self._async_deliver_raw(chat_id, "interactive", patch_card, reply_to or None)
            if not mid:
                return None
            return {
                "mode": "patch",
                "card_style": "cot",
                "structured": False,
                "card_id": None,
                "message_id": mid,
                "sequence": 0,
                "chat_id": chat_id,
                "stop_value": eff_stop,
                "title": cot_title,
                "lang": eff_lang,
                "_elements": {STREAM_ELEMENT_ID: patch_card["body"]["elements"][0]["content"]},
            }

        eff_status = status_md or format_live_status_markdown(tool_count=0, lang=eff_lang)
        eff_process = process_md or build_live_process_markdown(lang=eff_lang)
        eff_answer = initial_text if answer_md is None else answer_md
        protected_ans = protect_markdown_urls(eff_answer) if str(eff_answer or "").strip() else "\u200b"
        base_elements = {
            STATUS_ELEMENT_ID: protect_markdown_urls(eff_status),
            PROCESS_ELEMENT_ID: protect_markdown_urls(eff_process),
            STREAM_ELEMENT_ID: protected_ans,
        }
        if (
            try_cardkit
            and hasattr(channel, "create_card_instance")
            and hasattr(channel, "send_card_by_reference")
        ):
            if try_structured:
                try:
                    spec = build_live_turn_card_spec(
                        streaming=True,
                        status_text=eff_status,
                        process_md=eff_process,
                        answer_md=eff_answer,
                        stop_value=eff_stop,
                        summary=summary,
                        lang=eff_lang,
                    )
                    card_id = await channel.create_card_instance(spec)
                    res = await channel.send_card_by_reference(
                        chat_id,
                        card_id,
                        receive_id_type="open_id" if str(chat_id or "").strip().startswith("ou_") else "chat_id",
                        reply_to=reply_to or None,
                    )
                    mid = str(getattr(res, "message_id", "") or "").strip()
                    if getattr(res, "success", False) and mid:
                        with self._lock:
                            self._cardkit_available = True
                            self._cardkit_structured_supported = True
                        return {
                            "mode": "cardkit",
                            "card_style": "live",
                            "structured": True,
                            "card_id": str(card_id),
                            "message_id": mid,
                            "sequence": 0,
                            "chat_id": chat_id,
                            "stop_value": eff_stop,
                            "lang": eff_lang,
                            "_elements": dict(base_elements),
                        }
                    code, msg = _extract_result_code_msg(res)
                    err = FeishuApiError(msg or "send_card_by_reference failed", code=code)
                    if _is_cardkit_permission_error(err):
                        self._mark_cardkit_fallback(err)
                        try_cardkit = False
                    elif _is_cardkit_schema_error(err):
                        with self._lock:
                            self._cardkit_structured_supported = False
                            should_log = not self._cardkit_schema_fallback_logged
                            self._cardkit_schema_fallback_logged = True
                        if should_log:
                            logger.warning(
                                "CardKit rejected structured live card; falling back to single-element stream: %s",
                                err,
                            )
                        try_structured = False
                    else:
                        logger.warning("CardKit send_card_by_reference failed; falling back to PATCH: %s", err)
                        try_cardkit = False
                except Exception as exc:  # noqa: BLE001
                    if _is_cardkit_permission_error(exc):
                        self._mark_cardkit_fallback(exc)
                        try_cardkit = False
                    elif _is_cardkit_schema_error(exc):
                        with self._lock:
                            self._cardkit_structured_supported = False
                            should_log = not self._cardkit_schema_fallback_logged
                            self._cardkit_schema_fallback_logged = True
                        if should_log:
                            logger.warning(
                                "CardKit rejected structured live card; falling back to single-element stream: %s",
                                exc,
                            )
                        try_structured = False
                    else:
                        logger.warning("CardKit create_card_instance failed; falling back to PATCH: %s", exc)
                        try_cardkit = False

            if try_cardkit and not try_structured:
                try:
                    simple_spec = build_streaming_card_spec(initial_text or eff_answer or eff_status, summary=summary)
                    card_id = await channel.create_card_instance(simple_spec)
                    res = await channel.send_card_by_reference(
                        chat_id,
                        card_id,
                        receive_id_type="open_id" if str(chat_id or "").strip().startswith("ou_") else "chat_id",
                        reply_to=reply_to or None,
                    )
                    mid = str(getattr(res, "message_id", "") or "").strip()
                    if getattr(res, "success", False) and mid:
                        with self._lock:
                            self._cardkit_available = True
                        return {
                            "mode": "cardkit",
                            "card_style": "live",
                            "structured": False,
                            "card_id": str(card_id),
                            "message_id": mid,
                            "sequence": 0,
                            "chat_id": chat_id,
                            "stop_value": eff_stop,
                            "lang": eff_lang,
                            "_elements": {STREAM_ELEMENT_ID: simple_spec["body"]["elements"][0]["content"]},
                        }
                    code, msg = _extract_result_code_msg(res)
                    err = FeishuApiError(msg or "send_card_by_reference failed", code=code)
                    if _is_cardkit_permission_error(err):
                        self._mark_cardkit_fallback(err)
                    else:
                        logger.warning("CardKit send_card_by_reference failed; falling back to PATCH: %s", err)
                except Exception as exc:  # noqa: BLE001
                    if _is_cardkit_permission_error(exc):
                        self._mark_cardkit_fallback(exc)
                    else:
                        logger.warning("CardKit create_card_instance failed; falling back to PATCH: %s", exc)

        structured_patch = build_live_turn_card_spec(
            streaming=False,
            status_text=eff_status,
            process_md=eff_process,
            answer_md=eff_answer,
            stop_value=eff_stop,
            summary=summary,
            lang=eff_lang,
        )
        mid = await self._async_deliver_raw(chat_id, "interactive", structured_patch, reply_to or None)
        if mid:
            return {
                "mode": "patch",
                "card_style": "live",
                "structured": True,
                "card_id": None,
                "message_id": mid,
                "sequence": 0,
                "chat_id": chat_id,
                "stop_value": eff_stop,
                "lang": eff_lang,
                "_elements": dict(base_elements),
            }
        patch_card = build_live_patch_card(initial_text or eff_answer, summary=summary)
        mid = await self._async_deliver_raw(chat_id, "interactive", patch_card, reply_to or None)
        if not mid:
            return None
        return {
            "mode": "patch",
            "card_style": "live",
            "structured": False,
            "card_id": None,
            "message_id": mid,
            "sequence": 0,
            "chat_id": chat_id,
            "stop_value": eff_stop,
            "lang": eff_lang,
            "_elements": {STREAM_ELEMENT_ID: patch_card["body"]["elements"][0]["content"]},
        }

    async def update_turn_card(
        self,
        handle: dict[str, Any],
        live_markdown: str = "",
        *,
        status_md: str | None = None,
        process_md: str | None = None,
        answer_md: str | None = None,
        card_style: str | None = None,
    ) -> None:
        """Stream live markdown (or CoT process_md / structured elements) into the existing turn card."""
        if not isinstance(handle, dict):
            return
        channel = self._ensure_channel()
        message_id = str(handle.get("message_id") or "").strip()
        is_structured = bool(handle.get("structured"))
        eff_lang = str(handle.get("lang") or "") or i18n.resolve_language(self._home_root)
        eff_style = str(card_style or handle.get("card_style") or "live").strip().lower()
        elems_cache = handle.setdefault("_elements", {})

        if eff_style == "cot":
            raw_process = process_md if process_md is not None else live_markdown
            protected = protect_markdown_urls(str(raw_process))
            target_eid = PROCESS_ELEMENT_ID if is_structured else STREAM_ELEMENT_ID
            if handle.get("mode") == "cardkit" and handle.get("card_id"):
                if elems_cache.get(target_eid) == protected:
                    return
                try:
                    seq = int(handle.get("sequence") or 0) + 1
                    handle["sequence"] = seq
                    await channel.update_card_element_content(
                        str(handle["card_id"]),
                        target_eid,
                        protected,
                        seq,
                    )
                    elems_cache[target_eid] = protected
                    return
                except Exception as exc:  # noqa: BLE001
                    if _is_cardkit_permission_error(exc):
                        self._mark_cardkit_fallback(exc)
                    else:
                        logger.warning("CardKit CoT element update failed; switching card to PATCH: %s", exc)
                    handle["mode"] = "patch"

            if message_id and hasattr(channel, "update_card"):
                if elems_cache.get(target_eid) == protected:
                    return
                try:
                    if is_structured:
                        cot_title = str(handle.get("title") or "") or format_cot_card_title(
                            status="running", lang=eff_lang
                        )
                        card = build_cot_card_spec(
                            title=cot_title,
                            process_md=protected,
                            streaming=False,
                            stop_value=handle.get("stop_value"),
                            lang=eff_lang,
                        )
                    else:
                        card = build_live_patch_card(protected)
                    res = await channel.update_card(message_id, card)
                    if res is None or getattr(res, "success", True):
                        elems_cache[target_eid] = protected
                    else:
                        code, msg = _extract_result_code_msg(res)
                        logger.warning("Feishu CoT PATCH update_card failed: code=%s msg=%s", code, msg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Feishu CoT PATCH card update failed: %s", type(exc).__name__)
            return

        legacy_only = status_md is None and process_md is None and answer_md is None

        updates: list[tuple[str, str]] = []
        if is_structured:
            if legacy_only:
                protected_ans = protect_markdown_urls(live_markdown) if str(live_markdown or "").strip() else "\u200b"
                updates.append((STREAM_ELEMENT_ID, protected_ans))
            else:
                if status_md is not None:
                    updates.append((STATUS_ELEMENT_ID, protect_markdown_urls(status_md)))
                if process_md is not None:
                    updates.append((PROCESS_ELEMENT_ID, protect_markdown_urls(process_md)))
                if answer_md is not None:
                    protected_ans = protect_markdown_urls(answer_md) if str(answer_md or "").strip() else "\u200b"
                    updates.append((STREAM_ELEMENT_ID, protected_ans))
        else:
            updates.append((STREAM_ELEMENT_ID, protect_markdown_urls(live_markdown)))

        if handle.get("mode") == "cardkit" and handle.get("card_id"):
            changed = [(eid, val) for eid, val in updates if elems_cache.get(eid) != val]
            if not changed:
                return
            try:
                for eid, val in changed:
                    seq = int(handle.get("sequence") or 0) + 1
                    handle["sequence"] = seq
                    await channel.update_card_element_content(
                        str(handle["card_id"]),
                        eid,
                        val,
                        seq,
                    )
                    elems_cache[eid] = val
                return
            except Exception as exc:  # noqa: BLE001
                if _is_cardkit_permission_error(exc):
                    self._mark_cardkit_fallback(exc)
                else:
                    logger.warning("CardKit element update failed; switching card to PATCH: %s", exc)
                handle["mode"] = "patch"

        if message_id and hasattr(channel, "update_card"):
            changed = [(eid, val) for eid, val in updates if elems_cache.get(eid) != val]
            if not changed:
                return
            try:
                candidate = dict(elems_cache)
                for eid, val in changed:
                    candidate[eid] = val
                if is_structured:
                    cur_status = candidate.get(STATUS_ELEMENT_ID) or format_live_status_markdown(
                        tool_count=0, lang=eff_lang
                    )
                    cur_process = candidate.get(PROCESS_ELEMENT_ID) or build_live_process_markdown(lang=eff_lang)
                    cur_answer = candidate.get(STREAM_ELEMENT_ID, "")
                    if cur_answer == "\u200b":
                        cur_answer = ""
                    card = build_live_turn_card_spec(
                        streaming=False,
                        status_text=cur_status,
                        process_md=cur_process,
                        answer_md=cur_answer,
                        stop_value=handle.get("stop_value"),
                        lang=eff_lang,
                    )
                else:
                    card = build_live_patch_card(live_markdown)
                res = await channel.update_card(message_id, card)
                if res is None or getattr(res, "success", True):
                    for eid, val in changed:
                        elems_cache[eid] = val
                else:
                    code, msg = _extract_result_code_msg(res)
                    logger.warning("Feishu live PATCH update_card failed: code=%s msg=%s", code, msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu live PATCH card update failed: %s", type(exc).__name__)

    async def _async_send_card_with_fallback(
        self,
        chat_id: str,
        rich_card: dict[str, Any],
        safe_card: dict[str, Any],
        plain_chunk: str,
        reply_to: str | None,
    ) -> str | None:
        try:
            mid = await self._async_deliver_raw(chat_id, "interactive", rich_card, reply_to)
            if mid:
                return mid
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu rich card delivery failed: %s", type(exc).__name__)
        try:
            mid = await self._async_deliver_raw(chat_id, "interactive", safe_card, reply_to)
            if mid:
                return mid
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu safe card fallback failed: %s", type(exc).__name__)
        return await self._async_deliver_raw(chat_id, "text", {"text": plain_chunk}, reply_to)

    async def finalize_cot_card(
        self,
        handle: dict[str, Any] | None,
        *,
        title: str,
        process_md: str,
        lang: str = "zh",
    ) -> None:
        """Finalize the separate collapsed CoT card in place (removes Stop button, zero recalls)."""
        if not isinstance(handle, dict):
            return
        channel = self._ensure_channel()
        eff_lang = (
            lang
            if lang in i18n.SUPPORTED_LANGUAGES
            else (str(handle.get("lang") or "") or i18n.resolve_language(self._home_root))
        )
        if handle.get("mode") == "cardkit" and handle.get("card_id"):
            seq = int(handle.get("sequence") or 0) + 1
            handle["sequence"] = seq
            if hasattr(channel, "finish_streaming_card"):
                try:
                    await channel.finish_streaming_card(str(handle["card_id"]), seq)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("CardKit finish_streaming_card skipped: %s", type(exc).__name__)

        final_cot_card = build_cot_card_spec(
            title=title,
            process_md=process_md,
            streaming=False,
            stop_value=None,
            summary=title,
            lang=eff_lang,
        )
        message_id = str(handle.get("message_id") or "").strip()
        if message_id and hasattr(channel, "update_card"):
            try:
                res = await channel.update_card(message_id, final_cot_card)
                if res is not None and not getattr(res, "success", True):
                    code, msg = _extract_result_code_msg(res)
                    logger.warning("Feishu CoT final update_card failed: code=%s msg=%s", code, msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu CoT final update_card raised: %s", type(exc).__name__)
        handle["stop_value"] = None
        handle["title"] = title

    async def finalize_turn_card(
        self,
        handle: dict[str, Any] | None,
        *,
        answer_md: str,
        process_panel: dict[str, Any] | None = None,
        footer_text: str = "",
        chat_id: str = "",
        reply_to: str = "",
        attachments: Sequence[Attachment] = (),
    ) -> list[str]:
        """Finalize the exact same turn card in place with ZERO recalls/deletes."""
        channel = self._ensure_channel()
        target_chat = str(chat_id or (handle.get("chat_id") if isinstance(handle, dict) else "") or "").strip()
        if isinstance(handle, dict) and handle.get("mode") == "cardkit" and handle.get("card_id"):
            seq = int(handle.get("sequence") or 0) + 1
            handle["sequence"] = seq
            if hasattr(channel, "finish_streaming_card"):
                try:
                    await channel.finish_streaming_card(str(handle["card_id"]), seq)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("CardKit finish_streaming_card skipped: %s", type(exc).__name__)

        resolve_dirs = self._default_resolve_dirs()
        upload_cache: dict[bytes, str | None] = {}
        for img_path in collect_local_image_paths(
            answer_md,
            resolve_dirs=resolve_dirs,
            max_images=DEFAULT_MAX_IMAGES,
            max_image_bytes=MAX_IMAGE_BYTES,
        ):
            try:
                blob = img_path.read_bytes()
            except OSError:
                continue
            digest = hashlib.sha256(blob).digest()
            if digest not in upload_cache:
                upload_cache[digest] = await self._async_upload_image(blob, file_name=img_path.name)

        def _cached_lookup(data: bytes) -> str | None:
            return upload_cache.get(hashlib.sha256(data).digest())

        cards, chunks = build_final_turn_card(
            answer_md,
            process_panel=process_panel,
            footer_text=footer_text,
            upload_image=_cached_lookup,
            resolve_dirs=resolve_dirs,
            max_chunk_chars=self.max_message_chars,
            max_image_bytes=MAX_IMAGE_BYTES,
        )
        safe_cards, _ = build_final_turn_card(
            answer_md,
            process_panel=process_panel,
            footer_text=footer_text,
            safe_degraded=True,
            max_chunk_chars=self.max_message_chars,
            max_image_bytes=MAX_IMAGE_BYTES,
        )

        embedded_keys: set[str] = set()
        for card in cards:
            for elem in card.get("body", {}).get("elements", []):
                if elem.get("tag") == "img" and elem.get("img_key"):
                    embedded_keys.add(str(elem["img_key"]))

        delivered_ids: list[str] = []
        handle_mid = str(handle.get("message_id") or "").strip() if isinstance(handle, dict) else ""
        if handle_mid and hasattr(channel, "update_card"):
            updated = False
            for candidate in (cards[0], safe_cards[0]):
                try:
                    res = await channel.update_card(handle_mid, candidate)
                    if getattr(res, "success", False):
                        delivered_ids.append(handle_mid)
                        updated = True
                        break
                    code, msg = _extract_result_code_msg(res)
                    logger.warning("Feishu final update_card failed: code=%s msg=%s", code, msg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Feishu final update_card raised: %s", type(exc).__name__)
            if not updated and target_chat:
                fb_id = await self._async_deliver_raw(target_chat, "text", {"text": chunks[0]}, None)
                if fb_id:
                    delivered_ids.append(fb_id)
        elif target_chat:
            first_id = await self._async_send_card_with_fallback(
                target_chat,
                cards[0],
                safe_cards[0],
                chunks[0],
                reply_to or None,
            )
            if first_id:
                delivered_ids.append(first_id)

        if target_chat:
            for idx in range(1, len(cards)):
                safe_i = safe_cards[idx] if idx < len(safe_cards) else build_safe_markdown_card(chunks[idx])
                extra_id = await self._async_send_card_with_fallback(
                    target_chat,
                    cards[idx],
                    safe_i,
                    chunks[idx],
                    None,
                )
                if extra_id:
                    delivered_ids.append(extra_id)
            for att in attachments:
                if not att.data:
                    continue
                if att.kind == "image":
                    digest = hashlib.sha256(att.data).digest()
                    if digest in upload_cache and upload_cache[digest] in embedded_keys:
                        continue
                    key = upload_cache.get(digest)
                    if key is None:
                        key = await self._async_upload_image(att.data, file_name=att.name)
                        upload_cache[digest] = key
                    if key:
                        mid = await self._async_deliver_raw(target_chat, "image", {"image_key": key}, None)
                        if mid:
                            delivered_ids.append(mid)
                else:
                    key = await self._async_upload_file(att.name, att.data)
                    if key:
                        mid = await self._async_deliver_raw(target_chat, "file", {"file_key": key}, None)
                        if mid:
                            delivered_ids.append(mid)
        return delivered_ids

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        """Update an in-flight Feishu interactive card in place via official SDK update_card."""
        if not message_id:
            return False
        card = build_markdown_card(text)
        try:
            channel = self._ensure_channel()
            res = self.run_async(channel.update_card(message_id, card))
            return bool(getattr(res, "success", False))
        except Exception:  # noqa: BLE001
            return False

    def _cache_reaction_id(self, message_id: str, emoji_name: str, rid: str) -> None:
        clean_rid = str(rid or "").strip()
        if not clean_rid:
            return
        with self._lock:
            while len(self._reaction_ids) >= _REACTION_CACHE_MAX:
                oldest = next(iter(self._reaction_ids))
                self._reaction_ids.pop(oldest, None)
            self._reaction_ids[(message_id, emoji_name)] = clean_rid

    def last_reaction_id(self, message_id: str, emoji: str = "") -> str:
        """Return cached reaction_id for (message_id, emoji) when available."""
        if not message_id:
            return ""
        emoji_name = _emoji_type(emoji) if emoji else ""
        with self._lock:
            if emoji_name:
                return self._reaction_ids.get((message_id, emoji_name), "")
            for (mid, _em), rid in self._reaction_ids.items():
                if mid == message_id:
                    return rid
        return ""

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        if not message_id:
            return False
        emoji_name = _emoji_type(emoji)
        try:
            channel = self._ensure_channel()
            if emoji_name == "Typing":
                add_typing = getattr(channel, "add_typing_reaction", None)
                if callable(add_typing):
                    try:
                        rid = self.run_async(add_typing(message_id))
                        if isinstance(rid, str) and rid.strip():
                            self._cache_reaction_id(message_id, "Typing", rid)
                            return True
                        return False
                    except (AttributeError, NotImplementedError):
                        pass
            res = self.run_async(channel.add_reaction(message_id, emoji_name))
            ok = bool(getattr(res, "success", False))
            if ok:
                raw = getattr(res, "raw", None)
                data = raw.get("data") if isinstance(raw, dict) else None
                rid = str(data.get("reaction_id") or "").strip() if isinstance(data, dict) else ""
                if rid:
                    self._cache_reaction_id(message_id, emoji_name, rid)
            return ok
        except Exception:  # noqa: BLE001
            return False

    def unreact(self, chat_id: str, message_id: str, emoji: str = "THINKING", reaction_id: str = "") -> bool:
        if not message_id:
            return False
        try:
            emoji_name = _emoji_type(emoji) if emoji else ""
            rid = str(reaction_id or "").strip()
            with self._lock:
                if rid:
                    if emoji_name:
                        self._reaction_ids.pop((message_id, emoji_name), None)
                    else:
                        for key, val in list(self._reaction_ids.items()):
                            if key[0] == message_id and val == rid:
                                self._reaction_ids.pop(key, None)
                                break
                elif emoji_name:
                    rid = self._reaction_ids.pop((message_id, emoji_name), "")
                else:
                    for key in list(self._reaction_ids):
                        if key[0] == message_id:
                            rid = self._reaction_ids.pop(key)
                            break
            channel = self._ensure_channel()
            if emoji_name == "Typing":
                rm_typing = getattr(channel, "remove_typing_reaction", None)
                if rid and callable(rm_typing):
                    return bool(self.run_async(rm_typing(message_id, rid)))
                rm_react = getattr(channel, "remove_reaction", None)
                if rid and callable(rm_react):
                    res = self.run_async(rm_react(message_id, rid))
                    return bool(getattr(res, "success", False))
                rm_by_emoji = getattr(channel, "remove_reaction_by_emoji", None)
                if callable(rm_by_emoji):
                    res = self.run_async(rm_by_emoji(message_id, "Typing"))
                    return bool(getattr(res, "success", False))
                return False
            rm_react = getattr(channel, "remove_reaction", None)
            if rid and callable(rm_react):
                res = self.run_async(rm_react(message_id, rid))
                return bool(getattr(res, "success", False))
            rm_by_emoji = getattr(channel, "remove_reaction_by_emoji", None)
            if emoji_name and callable(rm_by_emoji):
                res = self.run_async(rm_by_emoji(message_id, emoji_name))
                return bool(getattr(res, "success", False))
            return False
        except Exception:  # noqa: BLE001
            return False


__all__ = [
    "CHANNEL_SECRET_FIELDS",
    "DEFAULT_MAX_IMAGES",
    "FeishuAdapter",
    "FeishuApiError",
    "MAX_IMAGE_BYTES",
    "MAX_MESSAGE_CHARS",
    "MAX_NATIVE_TABLES",
    "MAX_TABLE_COLUMNS",
    "PROCESS_ELEMENT_ID",
    "SECRET_CARD_KINDS",
    "SECRET_NONCE_MAX",
    "SECRET_NONCE_TTL_S",
    "STATUS_ELEMENT_ID",
    "STREAM_ELEMENT_ID",
    "build_collapsible_process_panel",
    "build_cot_card_spec",
    "build_cot_timeline_markdown",
    "build_final_turn_card",
    "build_live_patch_card",
    "build_live_process_markdown",
    "build_live_progress_markdown",
    "build_live_turn_card_spec",
    "build_markdown_card",
    "build_safe_markdown_card",
    "build_secret_input_card",
    "build_secret_result_card",
    "build_streaming_card_spec",
    "clean_card_summary",
    "collect_local_image_paths",
    "extract_post_content",
    "format_cot_card_title",
    "format_elapsed",
    "format_live_status_markdown",
    "format_turn_footer",
    "has_markdown_formatting",
    "normalize_secret_kind",
    "parse_feishu_event",
    "protect_markdown_urls",
    "transcribe_audio_file",
]
