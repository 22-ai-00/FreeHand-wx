"""Feishu / Lark WebSocket long-connection adapter (optional `lark-oapi` dependency).

Zero public IP required. All event parsing helpers are pure Python so they are unit-testable
without installing `lark-oapi`; the SDK is imported lazily only when starting the adapter.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

from freehand import net
from freehand.assistant import i18n
from freehand.gateway.base import ReconnectLoop
from freehand.gateway.chunking import _update_fence, chunk_markdown, detect_table_end, split_table_row
from freehand.gateway.security import resolve_secret
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter
from freehand.runtime import osutil

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 3800
MAX_NATIVE_TABLES = 5
MAX_TABLE_COLUMNS = 50
MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_IMAGES = 12
SECRET_NONCE_MAX = 64
SECRET_NONCE_TTL_S = 15 * 60.0
SECRET_CARD_KINDS = ("provider", "provider_key", "channel", "env")
CHANNEL_SECRET_FIELDS: dict[str, tuple[tuple[str, str, bool, str], ...]] = {
    "telegram": (("bot_token", "Bot Token", True, "输入 Telegram Bot Token"),),
    "discord": (("bot_token", "Bot Token", True, "输入 Discord Bot Token"),),
    "feishu": (
        ("app_id", "App ID", False, "cli_..."),
        ("app_secret", "App Secret", True, "输入 Feishu App Secret"),
    ),
    "slack": (
        ("app_token", "App Token (xapp-)", True, "xapp-..."),
        ("bot_token", "Bot Token (xoxb-)", True, "xoxb-..."),
    ),
    "dingtalk": (
        ("client_id", "Client ID", False, "输入 Client ID"),
        ("client_secret", "Client Secret", True, "输入 Client Secret"),
    ),
    "email": (
        ("imap_host", "IMAP Host", False, "imap.example.com"),
        ("smtp_host", "SMTP Host", False, "smtp.example.com"),
        ("address", "Email Address", False, "bot@example.com"),
        ("password", "Email Password", True, "输入邮箱密码/授权码"),
    ),
}
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_MENTION_RE = re.compile(r"@_user_\d+\s*")
_WS_LOOP_LOCK = threading.Lock()
_MARKDOWN_RE = re.compile(
    r"(```|~~~|`[^`\n]+`|^\s{0,3}#{1,6}\s+|^\s*(?:[-*+]|\d+\.)\s+"
    r"|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?://|!\[[^\]\n]*\]\([^)\n]+\)|^\s*>\s+)",
    re.MULTILINE,
)
_FEISHU_IMG_KEY_RE = re.compile(r"^img_v\d+_[A-Za-z0-9_-]+$")
_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_HR_RE = re.compile(r"^[ ]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_IMAGE_TITLE_RE = re.compile(r'^(.*?)\s+(?:"[^"]*"|\'[^\']*\')$')
_BR_RE = re.compile(r"(?i)<br\s*/?>")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_STRIKE_RE = re.compile(r"(\*\*|__|~~)(.+?)\1")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!_)_([^_\n]+)_(?!_)")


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


def has_markdown_formatting(text: str) -> bool:
    """True when *text* uses Markdown syntax that benefits from Feishu interactive card rendering."""
    if not text:
        return False
    if _MARKDOWN_RE.search(text):
        return True
    lines = text.split("\n")
    fence: tuple[str, int, str] | None = None
    for idx, line in enumerate(lines):
        if fence is None and detect_table_end(lines, idx) is not None:
            return True
        fence = _update_fence(line, fence)
    return False


def _iter_markdown_images(text: str) -> list[tuple[int, int, str, str]]:
    """Return `(start, end, alt, target)` for Markdown images outside inline backtick code spans."""
    results: list[tuple[int, int, str, str]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "`":
            run = 1
            while i + run < n and text[i + run] == "`":
                run += 1
            pos = i + run
            close_at = -1
            while pos < n:
                if text[pos] == "`":
                    c_run = 1
                    while pos + c_run < n and text[pos + c_run] == "`":
                        c_run += 1
                    if c_run == run:
                        close_at = pos
                        break
                    pos += c_run
                else:
                    pos += 1
            i = (close_at + run) if close_at != -1 else (i + run)
            continue
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            alt_start = i + 2
            j = alt_start
            close_bracket = -1
            while j < n and text[j] != "\n":
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "]":
                    close_bracket = j
                    break
                j += 1
            if close_bracket != -1 and close_bracket + 1 < n and text[close_bracket + 1] == "(":
                alt = text[alt_start:close_bracket]
                pos = close_bracket + 2
                while pos < n and text[pos] in (" ", "\t"):
                    pos += 1
                if pos < n and text[pos] == "<":
                    gt = text.find(">", pos + 1)
                    nl = text.find("\n", pos + 1)
                    if gt != -1 and (nl == -1 or gt < nl):
                        target = text[pos + 1 : gt].strip()
                        after = gt + 1
                        while after < n and text[after] in (" ", "\t"):
                            after += 1
                        if after < n and text[after] in ('"', "'"):
                            quote = text[after]
                            q_end = text.find(quote, after + 1)
                            q_nl = text.find("\n", after + 1)
                            if q_end != -1 and (q_nl == -1 or q_end < q_nl):
                                after = q_end + 1
                                while after < n and text[after] in (" ", "\t"):
                                    after += 1
                        if after < n and text[after] == ")":
                            results.append((i, after + 1, alt, target))
                            i = after + 1
                            continue
                else:
                    k = pos
                    depth = 0
                    close_paren = -1
                    while k < n and text[k] != "\n":
                        if text[k] == "(":
                            depth += 1
                        elif text[k] == ")":
                            if depth == 0:
                                close_paren = k
                                break
                            depth -= 1
                        k += 1
                    if close_paren != -1:
                        raw_dest = text[pos:close_paren].strip()
                        title_match = _IMAGE_TITLE_RE.match(raw_dest)
                        target = title_match.group(1).strip() if title_match else raw_dest
                        results.append((i, close_paren + 1, alt, target))
                        i = close_paren + 1
                        continue
        i += 1
    return results


def _strip_markdown_plain(text: str, *, strip_images: bool = False) -> str:
    """Strip common inline Markdown syntax to produce crisp plain text for headers and titles."""
    imgs = _iter_markdown_images(text)
    if imgs:
        parts: list[str] = []
        cursor = 0
        for start, end, alt, _ in imgs:
            parts.append(text[cursor:start])
            if not strip_images:
                parts.append(alt)
            cursor = end
        parts.append(text[cursor:])
        cleaned = "".join(parts)
    else:
        cleaned = text
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _BOLD_STRIKE_RE.sub(r"\2", cleaned)
    cleaned = _ITALIC_STAR_RE.sub(r"\1", cleaned)
    cleaned = _ITALIC_UNDER_RE.sub(r"\1", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _resolve_local_image(target: str, resolve_dirs: Sequence[Path]) -> Path | None:
    """Resolve a local image path safely, enforcing extension, regular-file, and size limits."""
    raw = (target or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "file":
        if parsed.netloc not in ("", "localhost"):
            return None
        path_str = urllib.parse.unquote(parsed.path)
    elif scheme and len(scheme) > 1:
        return None
    else:
        path_str = raw
    if not path_str:
        return None
    try:
        candidate = Path(path_str).expanduser()
        resolved: Path | None = None
        if candidate.is_absolute():
            cand = candidate.resolve()
            if cand.is_file():
                resolved = cand
        else:
            for base_dir in resolve_dirs:
                base = Path(base_dir).expanduser().resolve()
                cand = (base / candidate).resolve()
                if cand.is_relative_to(base) and cand.is_file():
                    resolved = cand
                    break
        if resolved is None:
            return None
        if resolved.suffix.lower() not in _IMAGE_EXTENSIONS:
            return None
        size = resolved.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES:
            return None
        return resolved
    except (OSError, ValueError):
        return None


def _fallback_image_label(alt: str, target: str) -> str:
    """Derive a path-free display label for missing or non-uploadable image targets."""
    clean_alt = (alt or "").strip()
    if clean_alt:
        return clean_alt
    raw = (target or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    path_part = urllib.parse.unquote(parsed.path if parsed.scheme else raw)
    path_part = path_part.split("#", 1)[0].split("?", 1)[0]
    name = path_part.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    if name in ("", ".", ".."):
        return ""
    return name


def _sanitized_image_text(label: str) -> str:
    return f"[图片: {label}]" if label else "[图片]"


def _make_img_element(img_key: str, alt: str, title: str) -> dict[str, Any]:
    elem: dict[str, Any] = {
        "tag": "img",
        "img_key": img_key,
        "alt": {"tag": "plain_text", "content": alt or title or "image"},
        "mode": "fit_horizontal",
        "preview": True,
    }
    if title:
        elem["title"] = {"tag": "plain_text", "content": title}
    return elem


def _format_table_as_bullets(plain_headers: list[str], processed_rows: list[list[str]]) -> list[str]:
    """Convert a parsed table into readable pipe-free Markdown bullet lines."""
    bullets: list[str] = []
    if not processed_rows:
        labels = [f"**{h}**" for h in plain_headers if h]
        if labels:
            bullets.append("- " + " · ".join(labels))
        return bullets
    for row in processed_rows:
        parts: list[str] = []
        for idx, value in enumerate(row):
            cell = value.replace("\n", " / ").strip()
            if not cell:
                continue
            header = plain_headers[idx] if idx < len(plain_headers) else ""
            parts.append(f"**{header}**: {cell}" if header else cell)
        if parts:
            bullets.append("- " + " · ".join(parts))
    return bullets


def build_safe_markdown_card(text: str) -> dict[str, Any]:
    """Build a guaranteed-safe schema 2.0 single-markdown card (tables as bullets, images sanitized)."""
    return build_markdown_card(text, safe_degraded=True)


def build_markdown_card(
    text: str,
    *,
    image_uploader: Callable[[bytes], str | None] | None = None,
    resolve_dirs: Sequence[Path | str] | None = None,
    max_images: int = DEFAULT_MAX_IMAGES,
    safe_degraded: bool = False,
) -> dict[str, Any]:
    """Convert Markdown into a Feishu Card JSON 2.0 payload with native tables, images, headings, and rules."""
    norm_dirs = [Path(d) for d in (resolve_dirs or ())]
    upload_cache: dict[str, str | None] = {}
    emitted_img_keys: set[str] = set()
    max_images_cap = max(0, int(max_images))
    images_emitted = 0
    native_tables = 0
    elements: list[dict[str, Any]] = []
    md_buf: list[str] = []

    def flush_md() -> None:
        if not md_buf:
            return
        body = "\n".join(md_buf).strip("\n")
        md_buf.clear()
        if body.strip():
            elements.append({"tag": "markdown", "content": body})

    def resolve_or_upload(alt: str, target: str, *, allow_upload: bool) -> tuple[str, str | None, str]:
        dest = (target or "").strip()
        if dest.startswith(("http://", "https://")):
            return ("remote_url", None, alt.strip() or "图片")
        if safe_degraded:
            return ("sanitized", None, _fallback_image_label(alt, dest))
        if _FEISHU_IMG_KEY_RE.match(dest):
            return ("img_key", dest, alt.strip() or dest)
        resolved = _resolve_local_image(dest, norm_dirs) if image_uploader is not None else None
        if resolved is not None and image_uploader is not None:
            cache_key = str(resolved)
            if cache_key in upload_cache:
                cached = upload_cache[cache_key]
                if cached:
                    return ("img_key", cached, alt.strip() or resolved.name)
                return ("sanitized", None, _fallback_image_label(alt, dest))
            if allow_upload:
                try:
                    data = resolved.read_bytes()
                    raw_key = image_uploader(data)
                    clean_key = str(raw_key).strip() if raw_key else None
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Feishu local image upload failed: %s", type(exc).__name__)
                    clean_key = None
                upload_cache[cache_key] = clean_key
                if clean_key:
                    return ("img_key", clean_key, alt.strip() or resolved.name)
        return ("sanitized", None, _fallback_image_label(alt, dest))

    def rewrite_inline_images(
        line: str,
        *,
        row_label: str = "",
        queued: list[tuple[str, str, str]] | None = None,
    ) -> str:
        imgs = _iter_markdown_images(line)
        if not imgs:
            return line
        parts: list[str] = []
        cursor = 0
        for start, end, alt, target in imgs:
            parts.append(line[cursor:start])
            pending_count = len(queued) if queued is not None else 0
            can_queue = (images_emitted + pending_count) < max_images_cap
            kind, img_key, label = resolve_or_upload(alt, target, allow_upload=can_queue)
            if kind == "img_key" and img_key:
                parts.append(f"🖼️ {label}" if label else "🖼️")
                if queued is not None and img_key not in emitted_img_keys and can_queue:
                    if row_label and label and row_label != label:
                        title = f"{row_label} · {label}"
                    else:
                        title = row_label or label
                    emitted_img_keys.add(img_key)
                    queued.append((img_key, label, title))
            elif kind == "remote_url":
                parts.append(f"[{label}]({target.strip()})")
            else:
                parts.append(_sanitized_image_text(label))
            cursor = end
        parts.append(line[cursor:])
        return "".join(parts)

    lines = (text or "").split("\n")
    fence: tuple[str, int, str] | None = None
    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        if fence is not None:
            md_buf.append(line)
            fence = _update_fence(line, fence)
            i += 1
            continue
        next_fence = _update_fence(line, None)
        if next_fence is not None:
            md_buf.append(line)
            fence = next_fence
            i += 1
            continue

        table = detect_table_end(lines, i)
        if table is not None:
            header_cells, aligns, end = table
            col_count = len(header_cells)
            plain_headers = [_strip_markdown_plain(h) for h in header_cells]
            use_native = (
                (not safe_degraded)
                and native_tables < MAX_NATIVE_TABLES
                and col_count <= MAX_TABLE_COLUMNS
            )
            queued_table_imgs: list[tuple[str, str, str]] = []
            processed_rows: list[list[str]] = []
            for row_idx in range(i + 2, end):
                raw_cells = split_table_row(lines[row_idx]) or []
                norm_cells = (raw_cells + [""] * col_count)[:col_count]
                row_label = _strip_markdown_plain(norm_cells[0], strip_images=True)
                out_cells: list[str] = []
                for cell in norm_cells:
                    cell_text = _BR_RE.sub("\n", cell)
                    out_cells.append(
                        rewrite_inline_images(cell_text, row_label=row_label, queued=queued_table_imgs)
                    )
                processed_rows.append(out_cells)

            if use_native:
                flush_md()
                elements.append({
                    "tag": "table",
                    "page_size": min(10, max(1, len(processed_rows))),
                    "row_height": "auto",
                    "header_style": {
                        "text_size": "normal",
                        "background_style": "grey",
                        "text_color": "default",
                        "bold": True,
                        "lines": 2,
                    },
                    "columns": [
                        {
                            "name": f"col_{idx}",
                            "display_name": plain_headers[idx] or f"Col {idx + 1}",
                            "data_type": "lark_md",
                            "horizontal_align": aligns[idx],
                            "vertical_align": "top",
                            "width": "auto",
                        }
                        for idx in range(col_count)
                    ],
                    "rows": [
                        {f"col_{idx}": row_vals[idx] for idx in range(col_count)}
                        for row_vals in processed_rows
                    ],
                })
                native_tables += 1
            else:
                md_buf.extend(_format_table_as_bullets(plain_headers, processed_rows))
                if not safe_degraded and queued_table_imgs:
                    flush_md()

            for img_key, alt_text, title in queued_table_imgs:
                elements.append(_make_img_element(img_key, alt_text, title))
                images_emitted += 1
            i = end
            continue

        if not safe_degraded and _HR_RE.match(line):
            flush_md()
            elements.append({"tag": "hr"})
            i += 1
            continue

        if not safe_degraded:
            heading_match = _ATX_HEADING_RE.match(line)
            if heading_match:
                level = len(heading_match.group(1))
                if level <= 4:
                    clean_heading = rewrite_inline_images(heading_match.group(2).strip(), queued=None)
                    if not (
                        clean_heading.startswith("**")
                        and clean_heading.endswith("**")
                        and len(clean_heading) > 4
                    ):
                        clean_heading = f"**{clean_heading}**"
                    flush_md()
                    elements.append({
                        "tag": "markdown",
                        "content": clean_heading,
                        "text_size": f"heading-{level}",
                    })
                    i += 1
                    continue

        imgs = _iter_markdown_images(line)
        if not imgs:
            md_buf.append(line)
            i += 1
            continue

        if (
            not safe_degraded
            and len(imgs) == 1
            and line[: imgs[0][0]].strip() == ""
            and line[imgs[0][1] :].strip() == ""
        ):
            _, _, alt, target = imgs[0]
            kind, img_key, label = resolve_or_upload(alt, target, allow_upload=images_emitted < max_images_cap)
            if kind == "img_key" and img_key:
                if img_key not in emitted_img_keys and images_emitted < max_images_cap:
                    flush_md()
                    emitted_img_keys.add(img_key)
                    elements.append(_make_img_element(img_key, label, label))
                    images_emitted += 1
                else:
                    md_buf.append(f"🖼️ {label}" if label else "🖼️")
            elif kind == "remote_url":
                md_buf.append(f"[{label}]({target.strip()})")
            else:
                md_buf.append(_sanitized_image_text(label))
            i += 1
            continue

        queued_inline: list[tuple[str, str, str]] = []
        md_buf.append(rewrite_inline_images(line, queued=queued_inline))
        if queued_inline:
            flush_md()
            for img_key, alt_text, title in queued_inline:
                elements.append(_make_img_element(img_key, alt_text, title))
                images_emitted += 1
        i += 1

    if safe_degraded:
        content = "\n".join(md_buf).strip("\n") or (text or "")
        elements = [{"tag": "markdown", "content": content}]
    else:
        flush_md()
        if not elements:
            elements = [{"tag": "markdown", "content": text}]

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "body": {"elements": elements},
    }


def normalize_secret_kind(raw: str) -> str:
    """Normalize secret card scope aliases to provider | provider_key | channel | env."""
    key = str(raw or "").strip().lower().replace("-", "_")
    if key == "provider":
        return "provider"
    if key in ("provider_key", "key"):
        return "provider_key"
    if key == "channel":
        return "channel"
    if key in ("env", "secret", "env_var", "secret_env"):
        return "env"
    raise ValueError(
        f"Unsupported secret card kind {raw!r}; expected provider, provider-key, channel, or env."
    )


def _input_element(
    *,
    name: str,
    label: str,
    placeholder: str,
    input_type: str = "text",
    required: bool = False,
    default_value: str = "",
) -> dict[str, Any]:
    elem: dict[str, Any] = {
        "tag": "input",
        "name": name,
        "input_type": input_type,
        "required": bool(required),
        "width": "fill",
        "label": {"tag": "plain_text", "content": label},
        "placeholder": {"tag": "plain_text", "content": placeholder},
    }
    if input_type == "password":
        elem["show_icon"] = True
    elif default_value:
        elem["default_value"] = default_value
    return elem


def _channel_secret_fields(channel: str, *, lang: str) -> tuple[tuple[str, str, bool, str], ...]:
    if lang != "zh":
        en_map: dict[str, tuple[tuple[str, str, bool, str], ...]] = {
            "telegram": (("bot_token", "Bot Token", True, "Enter Telegram Bot Token"),),
            "discord": (("bot_token", "Bot Token", True, "Enter Discord Bot Token"),),
            "feishu": (
                ("app_id", "App ID", False, "cli_..."),
                ("app_secret", "App Secret", True, "Enter Feishu App Secret"),
            ),
            "slack": (
                ("app_token", "App Token (xapp-)", True, "xapp-..."),
                ("bot_token", "Bot Token (xoxb-)", True, "xoxb-..."),
            ),
            "dingtalk": (
                ("client_id", "Client ID", False, "Enter Client ID"),
                ("client_secret", "Client Secret", True, "Enter Client Secret"),
            ),
            "email": (
                ("imap_host", "IMAP Host", False, "imap.example.com"),
                ("smtp_host", "SMTP Host", False, "smtp.example.com"),
                ("address", "Email Address", False, "bot@example.com"),
                ("password", "Email Password", True, "Enter email password or app token"),
            ),
        }
        return en_map[channel]
    return CHANNEL_SECRET_FIELDS[channel]


def build_secret_input_card(
    *,
    nonce: str,
    kind: str,
    target: str = "",
    defaults: dict[str, str] | None = None,
    note: str = "",
    lang: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Build a Feishu Card JSON 2.0 password-masked form for secure credential entry."""
    norm_kind = normalize_secret_kind(kind)
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=eff_lang)
    prefill = {str(k): str(v) for k, v in (defaults or {}).items() if v is not None}
    form_elements: list[dict[str, Any]] = []

    if norm_kind == "provider":
        title = (
            t(f"安全配置模型：{target}", f"Configure Model: {target}")
            if target
            else t("安全配置模型 / Provider", "Configure Model / Provider")
        )
        subtitle = t(
            "密文直写 ~/.ray-fh/providers.json (0600)",
            "Writes encrypted input to ~/.ray-fh/providers.json (0600)",
        )
        form_elements.extend([
            _input_element(
                name="profile_name",
                label=t("Profile 名称", "Profile Name"),
                placeholder=t("例如 deepseek-flash", "e.g. deepseek-flash"),
                required=True,
                default_value=target or prefill.get("profile_name", ""),
            ),
            _input_element(
                name="base_url",
                label=t("API Base URL（更新已有配置可留空）", "API Base URL (optional when updating)"),
                placeholder="https://api.example.com/v1",
                required=False,
                default_value=prefill.get("base_url", ""),
            ),
            _input_element(
                name="model",
                label=t("默认模型名（可选）", "Default Model (optional)"),
                placeholder="deepseek-chat",
                required=False,
                default_value=prefill.get("model", ""),
            ),
            _input_element(
                name="api_key",
                label=t("API Key（密文）", "API Key (masked)"),
                placeholder="sk-...",
                input_type="password",
                required=True,
            ),
            {
                "tag": "select_static",
                "name": "activate",
                "placeholder": {
                    "tag": "plain_text",
                    "content": t("保存后设为当前主模型", "Set as active primary model"),
                },
                "initial_option": "true",
                "options": [
                    {
                        "text": {
                            "tag": "plain_text",
                            "content": t("保存并立即设为当前主模型", "Save and activate as primary"),
                        },
                        "value": "true",
                    },
                    {
                        "text": {
                            "tag": "plain_text",
                            "content": t("仅保存，暂不切换主模型", "Save only, keep current primary"),
                        },
                        "value": "false",
                    },
                ],
                "width": "fill",
            },
        ])
    elif norm_kind == "provider_key":
        title = t(f"更新密钥：{target}", f"Rotate API Key: {target}")
        subtitle = t(
            "仅轮换 API Key，直写 0600 providers.json",
            "Rotate API key directly into 0600 providers.json",
        )
        form_elements.append(
            _input_element(
                name="api_key",
                label=t("新 API Key（密文）", "New API Key (masked)"),
                placeholder="sk-...",
                input_type="password",
                required=True,
            )
        )
    elif norm_kind == "env":
        title = (
            t(f"安全保存环境变量：{target}", f"Save Env Secret: {target}")
            if target
            else t("安全保存环境变量 / 凭据", "Save Env Secret / Credential")
        )
        subtitle = t(
            "密文直写 ~/.ray-fh/secrets.env (0600) 并立即注入运行环境",
            "Writes to ~/.ray-fh/secrets.env (0600) and injects into live env",
        )
        form_elements.extend([
            _input_element(
                name="key_name",
                label=t("环境变量名", "Environment Variable"),
                placeholder="OPENAI_API_KEY / NOTION_TOKEN",
                required=True,
                default_value=target or prefill.get("key_name", ""),
            ),
            _input_element(
                name="secret_value",
                label=t("密钥值（密文）", "Secret Value (masked)"),
                placeholder=t("输入 API Key / Token / 密码", "Enter API key / token / password"),
                input_type="password",
                required=True,
            ),
        ])
    else:
        chan = str(target or "").strip().lower()
        if chan not in CHANNEL_SECRET_FIELDS:
            choices = ", ".join(sorted(CHANNEL_SECRET_FIELDS))
            raise ValueError(f"Unsupported channel {target!r}; expected one of: {choices}.")
        title = t(f"安全配置通道：{chan}", f"Configure Channel: {chan}")
        subtitle = t(
            "密文直写 ~/.ray-fh/channels.json (0600) 并热重载",
            "Writes to ~/.ray-fh/channels.json (0600) and hot-reloads",
        )
        fields = _channel_secret_fields(chan, lang=eff_lang)
        single_secret = sum(1 for _n, _l, is_sec, _p in fields if is_sec) == 1
        for fname, label, is_sec, placeholder in fields:
            form_elements.append(
                _input_element(
                    name=fname,
                    label=label,
                    placeholder=placeholder,
                    input_type="password" if is_sec else "text",
                    required=bool(is_sec and single_secret),
                    default_value="" if is_sec else prefill.get(fname, ""),
                )
            )

    submit_val = {"ray_action": "secret_submit", "nonce": nonce, "kind": norm_kind, "target": target}
    cancel_val = {"ray_action": "secret_cancel", "nonce": nonce, "kind": norm_kind, "target": target}
    form_elements.append({
        "tag": "button",
        "name": "secret_submit_btn",
        "text": {"tag": "plain_text", "content": t("🔒 安全保存", "🔒 Save Securely")},
        "type": "primary",
        "action_type": "form_submit",
        "form_action_type": "submit",
        "value": submit_val,
        "behaviors": [{"type": "callback", "value": submit_val}],
    })

    intro_lines = []
    if note.strip():
        intro_lines.append(note.strip())
    intro_lines.append(t(
        "🔒 密文输入直写本机 `0600` 配置，不进入聊天记录、记忆库与模型上下文；卡片 15 分钟内单次有效。",
        "🔒 Masked input writes directly to local `0600` config and never enters chat, memory, "
        "or model context. Single-use nonce expires in 15 minutes.",
    ))

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": subtitle},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n".join(intro_lines)},
                {"tag": "form", "name": "ray_secret_form", "elements": form_elements},
                {
                    "tag": "button",
                    "name": "secret_cancel_btn",
                    "text": {"tag": "plain_text", "content": t("取消", "Cancel")},
                    "type": "default",
                    "value": cancel_val,
                    "behaviors": [{"type": "callback", "value": cancel_val}],
                },
            ]
        },
    }


def build_secret_result_card(title: str, lines: Sequence[str], *, template: str = "green") -> dict[str, Any]:
    """Build a form-free Card JSON 2.0 replacement payload so submitted inputs are destroyed."""
    body_text = "\n".join(str(ln) for ln in lines if str(ln).strip())
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "body": {
            "elements": [{"tag": "markdown", "content": body_text}],
        },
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
        owner_checker: Callable[[str], bool] | None = None,
        provider_store: Any = None,
        channel_store: Any = None,
        on_provider_activate: Callable[[str], Any] | None = None,
        on_channel_reload: Callable[[], Any] | None = None,
        on_secret_saved: Callable[[dict[str, Any]], Any] | None = None,
        home_root: Path | None = None,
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
        self._owner_checker = owner_checker
        self._provider_store = provider_store
        self._channel_store = channel_store
        self._on_provider_activate = on_provider_activate
        self._on_channel_reload = on_channel_reload
        self._on_secret_saved = on_secret_saved
        self._home_root = Path(home_root).expanduser() if home_root is not None else None
        self._secret_nonces: dict[str, dict[str, Any]] = {}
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

    def bind_secret_context(
        self,
        *,
        owner_checker: Callable[[str], bool] | None = None,
        provider_store: Any = None,
        channel_store: Any = None,
        on_provider_activate: Callable[[str], Any] | None = None,
        on_channel_reload: Callable[[], Any] | None = None,
        on_secret_saved: Callable[[dict[str, Any]], Any] | None = None,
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
            from freehand.assistant import home as assistant_home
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

        # Owner-only gate MUST run before inspecting or consuming any nonce.
        if not self._is_authorized_owner(operator_id):
            return {
                "toast": {
                    "type": "error",
                    "content": t("仅已配对的主人可操作此安全录入卡片",
                                 "Only a paired owner may submit this secret card."),
                }
            }

        value = action.get("value") if isinstance(action.get("value"), dict) else {}
        ray_action = str(value.get("ray_action") or "").strip()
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
            from freehand.assistant import home as assistant_home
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
        from freehand.assistant import home as assistant_home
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
                    api_key_env=str(prev.get("api_key_env") or ""),
                    auth=str(prev.get("auth") or ""),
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
            eff_proto = str(prev_raw.get("protocol") or "openai-chat")
            eff_base = base_url or str(prev_raw.get("api_base") or "")
            eff_model = model or str(prev_raw.get("model") or "")
            saved = pstore.add_profile(
                prof_name,
                preset=str(prev_raw.get("preset") or ""),
                protocol=eff_proto,
                api_base=eff_base,
                model=eff_model,
                models=list(prev_raw.get("models") or []) or None,
                api_key=api_key,
                api_key_env=str(prev_raw.get("api_key_env") or ""),
                auth=str(prev_raw.get("auth") or "api_key"),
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

    def _on_card_action(self, raw_data: Any) -> Any:
        try:
            if isinstance(raw_data, dict):
                payload = raw_data
            else:
                lark = self._load_lark()
                payload = json.loads(lark.JSON.marshal(raw_data))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu card action parse failed: %s", type(exc).__name__)
            resp_dict: dict[str, Any] = {
                "toast": {
                    "type": "error",
                    "content": i18n.tr("卡片回调解析失败", "Failed to parse card callback.", home=self._home_root),
                }
            }
        else:
            resp_dict = self.handle_card_action_dict(payload)
        try:
            from lark_oapi.event.callback.model.p2_card_action_trigger import (  # type: ignore[import-not-found]
                P2CardActionTriggerResponse,
            )
            return P2CardActionTriggerResponse(resp_dict)
        except ImportError:
            return resp_dict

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
        if hasattr(builder, "register_p2_card_action_trigger"):
            builder = builder.register_p2_card_action_trigger(self._on_card_action)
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
        logger.warning(
            "Feishu image.create failed: code=%s msg=%s",
            getattr(resp, "code", None),
            getattr(resp, "msg", None),
        )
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
        action = "message.reply" if reply_to else "message.create"
        logger.warning(
            "Feishu %s failed (msg_type=%s): code=%s msg=%s",
            action,
            msg_type,
            getattr(resp, "code", None),
            getattr(resp, "msg", None),
        )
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

    def _default_resolve_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        configured = self.config.get("resolve_dirs")
        if isinstance(configured, (list, tuple)):
            for entry in configured:
                if entry:
                    dirs.append(Path(str(entry)))
        try:
            from freehand.assistant.home import AssistantHome

            ah = AssistantHome()
            for candidate in (ah.workspace_dir, ah.root):
                if candidate not in dirs:
                    dirs.append(candidate)
        except Exception:  # noqa: BLE001
            pass
        return dirs

    def _deliver_text_chunk(
        self,
        chat_id: str,
        chunk: str,
        reply_to: str | None,
        *,
        prefer_card: bool,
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
                mid = self._deliver_raw(chat_id, "interactive", card, reply_to)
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
                mid = self._deliver_raw(chat_id, "interactive", safe_card, reply_to)
                if mid:
                    return mid
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu safe card fallback failed: %s", type(exc).__name__)
        return self._deliver_raw(chat_id, "text", {"text": chunk}, reply_to)

    def send(self, message: OutboundMessage) -> str | None:
        lark = self._load_lark()
        client = self._ensure_client()
        upload_cache: dict[bytes, str | None] = {}
        delivered_image_keys: set[str] = set()

        def _upload_cached(data: bytes) -> str | None:
            digest = hashlib.sha256(data).digest()
            if digest in upload_cache:
                return upload_cache[digest]
            try:
                key = self._upload_image(lark, client, data)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Feishu image upload failed: %s", type(exc).__name__)
                key = None
            upload_cache[digest] = key
            return key

        resolve_dirs = self._default_resolve_dirs()
        last_id: str | None = None
        if message.text:
            for idx, chunk in enumerate(chunk_markdown(message.text, self.max_message_chars)):
                prefer_card = bool(message.progress or has_markdown_formatting(chunk))
                mid = self._deliver_text_chunk(
                    message.chat_id,
                    chunk,
                    message.reply_to if idx == 0 else None,
                    prefer_card=prefer_card,
                    image_uploader=_upload_cached,
                    resolve_dirs=resolve_dirs,
                    delivered_image_keys=delivered_image_keys,
                )
                if mid:
                    last_id = mid
                    if message.progress:
                        self._record_progress_id(message.chat_id, mid)
        for att in message.attachments:
            if not att.data:
                continue
            if att.kind == "image":
                digest = hashlib.sha256(att.data).digest()
                if digest in upload_cache and upload_cache[digest] in delivered_image_keys:
                    continue
                key = _upload_cached(att.data)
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
