"""Feishu Card JSON 2.0 builders for rich replies, secret forms, streaming, and process panels."""
from __future__ import annotations

import json
import logging
import re
import tempfile
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

from freehand import session
from freehand.assistant import home as assistant_home
from freehand.assistant import i18n
from freehand.assistant import providers as asst_providers
from freehand.gateway.chunking import _update_fence, chunk_markdown, detect_table_end, split_table_row

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 3800
MAX_NATIVE_TABLES = 5
MAX_TABLE_COLUMNS = 50
MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_IMAGES = 12
PROCESS_ELEMENT_ID = "process_md"
STATUS_ELEMENT_ID = "status_md"
STREAM_ELEMENT_ID = "stream_md"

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
_BOLD_STRIKE_RE = re.compile(r"(\*\*|~~)(.+?)\1")
_BOLD_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])__(.+?)__(?![A-Za-z0-9_])")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<![A-Za-z0-9_])_([^_\n]+)_(?![A-Za-z0-9_])")
_PLAIN_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_GENERIC_URL_CREDS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+:[^/@\s]+@")
_FENCE_BLOCK_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_HEADING_PREFIX_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+", re.MULTILINE)
_FONT_TAG_RE = re.compile(r"</?font(?:\s+[^>]*)?>", re.IGNORECASE)
_REF_LINK_DEF_RE = re.compile(r"^[ ]{0,3}\[[^\]]+\]:[ \t]*<?https?://", re.IGNORECASE)
_URL_STOP_CHARS = frozenset('<>"\'`，。；：！？、（）【】《》「」『』“”‘’…—')
_URL_TRAILING_PUNCT = frozenset(".,;:!?*~")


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


def _match_markdown_link_span(text: str, start: int) -> int:
    """Return end index after a `[label](dest)` or `![alt](dest)` span starting at *start*, or -1."""
    n = len(text)
    if start >= n:
        return -1
    if text[start] == "!":
        if start + 1 >= n or text[start + 1] != "[":
            return -1
        j = start + 2
    elif text[start] == "[":
        j = start + 1
    else:
        return -1

    bracket_depth = 0
    close_bracket = -1
    while j < n and text[j] != "\n":
        ch = text[j]
        if ch == "\\" and j + 1 < n:
            j += 2
            continue
        if ch == "`":
            run = 1
            while j + run < n and text[j + run] == "`":
                run += 1
            pos = j + run
            close_bt = -1
            while pos < n and text[pos] != "\n":
                if text[pos] == "`":
                    c_run = 1
                    while pos + c_run < n and text[pos + c_run] == "`":
                        c_run += 1
                    if c_run == run:
                        close_bt = pos
                        break
                    pos += c_run
                else:
                    pos += 1
            j = (close_bt + run) if close_bt != -1 else (j + run)
            continue
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            if bracket_depth == 0:
                close_bracket = j
                break
            bracket_depth -= 1
        j += 1

    if close_bracket == -1 or close_bracket + 1 >= n or text[close_bracket + 1] != "(":
        return -1

    pos = close_bracket + 2
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    if pos < n and text[pos] == "<":
        gt = text.find(">", pos + 1)
        nl = text.find("\n", pos + 1)
        if gt == -1 or (nl != -1 and gt > nl):
            return -1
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
        return (after + 1) if (after < n and text[after] == ")") else -1

    k = pos
    paren_depth = 0
    while k < n and text[k] != "\n":
        ch = text[k]
        if ch == "\\" and k + 1 < n:
            k += 2
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth == 0:
                return k + 1
            paren_depth -= 1
        k += 1
    return -1


def _protect_bare_urls_line(line: str) -> str:
    """Wrap bare http(s) URLs containing underscores as `[url](url)` for Feishu Markdown cards.

    Feishu's card Markdown parser can misinterpret underscores inside bare URLs (e.g. OAuth
    `?flow_id=...&user_code=...`) as italic emphasis delimiters, stripping characters and breaking
    the link. Code spans, existing Markdown links/images, autolinks, HTML tags, and reference link
    definitions are preserved verbatim.
    """
    if not line or "_" not in line:
        return line
    lower = line.lower()
    if "http://" not in lower and "https://" not in lower:
        return line
    if _REF_LINK_DEF_RE.match(line):
        return line

    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        # 1. Inline backtick code spans: copy verbatim.
        if ch == "`":
            run = 1
            while i + run < n and line[i + run] == "`":
                run += 1
            pos = i + run
            close_at = -1
            while pos < n:
                if line[pos] == "`":
                    c_run = 1
                    while pos + c_run < n and line[pos + c_run] == "`":
                        c_run += 1
                    if c_run == run:
                        close_at = pos
                        break
                    pos += c_run
                else:
                    pos += 1
            end = (close_at + run) if close_at != -1 else (i + run)
            out.append(line[i:end])
            i = end
            continue

        # 2. Existing Markdown links and images: copy verbatim.
        if ch == "[" or (ch == "!" and i + 1 < n and line[i + 1] == "["):
            span_end = _match_markdown_link_span(line, i)
            if span_end != -1:
                out.append(line[i:span_end])
                i = span_end
                continue

        # 3. Angle-bracketed autolinks (<https://...>) and HTML tags (<a href="...">): copy verbatim.
        if ch == "<":
            if lower.startswith("https://", i + 1) or lower.startswith("http://", i + 1):
                gt = i + 1
                while gt < n and line[gt] != ">" and not line[gt].isspace():
                    gt += 1
                if gt < n and line[gt] == ">":
                    out.append(line[i : gt + 1])
                    i = gt + 1
                    continue
            elif i + 1 < n and ((line[i + 1].isascii() and line[i + 1].isalpha()) or line[i + 1] == "/"):
                gt = i + 1
                quote = ""
                while gt < n and line[gt] != "\n":
                    c = line[gt]
                    if quote:
                        if c == quote:
                            quote = ""
                    elif c in ('"', "'"):
                        quote = c
                    elif c == ">":
                        break
                    gt += 1
                if gt < n and line[gt] == ">":
                    out.append(line[i : gt + 1])
                    i = gt + 1
                    continue

        # 4. Bare http(s) URLs.
        scheme_len = 0
        if lower.startswith("https://", i):
            scheme_len = 8
        elif lower.startswith("http://", i):
            scheme_len = 7

        if scheme_len:
            prev = line[i - 1] if i > 0 else ""
            if not prev or not ((prev.isascii() and (prev.isalnum() or prev == "_")) or prev == "+"):
                j = i + scheme_len
                while j < n and not line[j].isspace() and ord(line[j]) >= 0x20 and line[j] not in _URL_STOP_CHARS:
                    j += 1
                end = j
                while end > i + scheme_len:
                    tail = line[end - 1]
                    if tail in _URL_TRAILING_PUNCT:
                        end -= 1
                    elif tail == ")" and line[i:end].count(")") > line[i:end].count("("):
                        end -= 1
                    elif tail == "]" and line[i:end].count("]") > line[i:end].count("["):
                        end -= 1
                    elif tail == "}" and line[i:end].count("}") > line[i:end].count("{"):
                        end -= 1
                    else:
                        break
                url = line[i:end]
                if len(url) > scheme_len and "_" in url:
                    label = url.replace("[", "\\[").replace("]", "\\]")
                    dest = url.replace("(", "%28").replace(")", "%29")
                    out.append(f"[{label}]({dest})")
                else:
                    out.append(url)
                i = end
                continue

        out.append(ch)
        i += 1
    return "".join(out)


def protect_markdown_urls(text: str) -> str:
    """Protect bare underscore URLs across multi-line Markdown while leaving fenced code blocks intact."""
    if not text or "_" not in text:
        return text
    lower = text.lower()
    if "http://" not in lower and "https://" not in lower:
        return text
    lines = text.split("\n")
    out: list[str] = []
    fence: tuple[str, int, str] | None = None
    for line in lines:
        if fence is not None:
            out.append(line)
            fence = _update_fence(line, fence)
            continue
        next_fence = _update_fence(line, None)
        if next_fence is not None:
            out.append(line)
            fence = next_fence
            continue
        out.append(_protect_bare_urls_line(line))
    return "\n".join(out)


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
    if "_" in cleaned:
        parts_out: list[str] = []
        cursor = 0
        for m in _PLAIN_URL_RE.finditer(cleaned):
            seg = cleaned[cursor : m.start()]
            seg = _BOLD_UNDER_RE.sub(r"\1", seg)
            seg = _ITALIC_UNDER_RE.sub(r"\1", seg)
            parts_out.append(seg)
            parts_out.append(m.group(0))
            cursor = m.end()
        tail = cleaned[cursor:]
        tail = _BOLD_UNDER_RE.sub(r"\1", tail)
        tail = _ITALIC_UNDER_RE.sub(r"\1", tail)
        parts_out.append(tail)
        cleaned = "".join(parts_out)
    return re.sub(r"\s+", " ", cleaned).strip()


def _has_valid_image_magic(path: Path) -> bool:
    """Verify the file header matches PNG, JPEG, GIF, WEBP, or BMP magic bytes."""
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    if head.startswith(b"BM"):
        return True
    return False


def _default_allowed_image_roots() -> list[Path]:
    candidates: list[Path] = [Path(tempfile.gettempdir())]
    tmp_posix = Path("/tmp")
    if tmp_posix.exists():
        candidates.append(tmp_posix)
    try:
        candidates.append(assistant_home._resolve_home_path())
    except Exception:  # noqa: BLE001
        pass
    try:
        candidates.append(session.sessions_dir())
    except Exception:  # noqa: BLE001
        pass
    out: list[Path] = []
    seen: set[Path] = set()
    for base in candidates:
        try:
            resolved = base.expanduser().resolve()
        except (OSError, ValueError):
            continue
        if resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


def _resolve_local_image(
    target: str,
    resolve_dirs: Sequence[Path],
    *,
    max_bytes: int | None = None,
) -> Path | None:
    """Resolve a local image path safely, enforcing root boundary, extension, size, and magic bytes."""
    raw = (target or "").strip()
    if not raw or not resolve_dirs:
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
    byte_limit = MAX_IMAGE_BYTES if max_bytes is None else int(max_bytes)
    try:
        allowed_roots = [Path(base_dir).expanduser().resolve() for base_dir in resolve_dirs]
        candidate = Path(path_str).expanduser()
        resolved: Path | None = None
        if candidate.is_absolute():
            cand = candidate.resolve()
            if cand.is_file() and any(cand.is_relative_to(root) for root in allowed_roots):
                resolved = cand
        else:
            for root in allowed_roots:
                cand = (root / candidate).resolve()
                if cand.is_relative_to(root) and cand.is_file():
                    resolved = cand
                    break
        if resolved is None:
            return None
        if resolved.suffix.lower() not in _IMAGE_EXTENSIONS:
            return None
        size = resolved.stat().st_size
        if size <= 0 or size > byte_limit:
            return None
        if not _has_valid_image_magic(resolved):
            return None
        return resolved
    except (OSError, ValueError):
        return None


def collect_local_image_paths(
    text: str,
    resolve_dirs: Sequence[Path | str] | None = None,
    *,
    max_images: int = DEFAULT_MAX_IMAGES,
    max_image_bytes: int | None = None,
) -> list[Path]:
    """Collect deduplicated local image paths referenced outside code fences/spans."""
    norm_dirs = _default_allowed_image_roots() if resolve_dirs is None else [Path(d) for d in resolve_dirs]
    cap = max(0, int(max_images))
    if cap == 0 or not text:
        return []
    found: list[Path] = []
    seen: set[str] = set()
    fence: tuple[str, int, str] | None = None
    for line in text.split("\n"):
        if fence is not None:
            fence = _update_fence(line, fence)
            continue
        next_fence = _update_fence(line, None)
        if next_fence is not None:
            fence = next_fence
            continue
        for _s, _e, _alt, target in _iter_markdown_images(line):
            dest = (target or "").strip()
            if dest.startswith(("http://", "https://")) or _FEISHU_IMG_KEY_RE.match(dest):
                continue
            resolved = _resolve_local_image(dest, norm_dirs, max_bytes=max_image_bytes)
            if resolved is None:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            found.append(resolved)
            if len(found) >= cap:
                return found
    return found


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


def build_safe_markdown_card(text: str, *, max_image_bytes: int | None = None) -> dict[str, Any]:
    """Build a guaranteed-safe schema 2.0 single-markdown card (tables as bullets, images sanitized)."""
    return build_markdown_card(text, safe_degraded=True, max_image_bytes=max_image_bytes)


def build_markdown_card(
    text: str,
    *,
    image_uploader: Callable[[bytes], str | None] | None = None,
    resolve_dirs: Sequence[Path | str] | None = None,
    max_images: int = DEFAULT_MAX_IMAGES,
    safe_degraded: bool = False,
    max_image_bytes: int | None = None,
) -> dict[str, Any]:
    """Convert Markdown into a Feishu Card JSON 2.0 payload with native tables, images, headings, and rules."""
    norm_dirs = _default_allowed_image_roots() if resolve_dirs is None else [Path(d) for d in resolve_dirs]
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
        resolved = (
            _resolve_local_image(dest, norm_dirs, max_bytes=max_image_bytes)
            if image_uploader is not None
            else None
        )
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
                    rewritten_cell = rewrite_inline_images(
                        cell_text, row_label=row_label, queued=queued_table_imgs
                    )
                    out_cells.append(protect_markdown_urls(rewritten_cell))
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
                    clean_heading = _protect_bare_urls_line(
                        rewrite_inline_images(heading_match.group(2).strip(), queued=None)
                    )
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
            md_buf.append(_protect_bare_urls_line(line))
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
        md_buf.append(_protect_bare_urls_line(rewrite_inline_images(line, queued=queued_inline)))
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
    body_text = protect_markdown_urls("\n".join(str(ln) for ln in lines if str(ln).strip()))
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


def clean_card_summary(text: str, *, limit: int = 120) -> str:
    """Produce a crisp plain-text summary preview for Card 2.0 config.summary.content."""
    raw = _FENCE_BLOCK_RE.sub(" ", str(text or ""))
    raw = _FONT_TAG_RE.sub("", raw)
    raw = _HEADING_PREFIX_RE.sub("", raw)
    cleaned = _strip_markdown_plain(raw, strip_images=True)
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def sanitize_process_text(text: str, *, limit: int = 120) -> str:
    """Collapse whitespace and redact URL creds, bearer tokens, and keys from process trace text."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    cleaned = _GENERIC_URL_CREDS_RE.sub(r"\1<redacted>@", raw)
    return asst_providers.redact_error_text(cleaned, limit=limit)


def format_elapsed(elapsed_s: float) -> str:
    """Format duration compactly (`4.2s`, `1m05s`), or `""` when non-positive."""
    val = float(elapsed_s or 0.0)
    if val <= 0.0:
        return ""
    if val < 60.0:
        return f"{val:.1f}s"
    mins = int(val // 60)
    secs = int(val % 60)
    return f"{mins}m{secs:02d}s"


def format_turn_footer(
    *,
    status: str = "replied",
    elapsed_s: float = 0.0,
    model: str = "",
    lang: str = "zh",
) -> str:
    """Format the concise grey notation footer for a finalized turn card."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    st = str(status or "replied").strip().lower()
    if st in ("replied", "done", "ok"):
        label = i18n.tr("已完成", "Completed", lang=eff_lang)
    elif st in ("interrupted", "aborted", "stopped", "cancelled"):
        label = i18n.tr("已停止", "Stopped", lang=eff_lang)
    elif st in ("refused", "stopped_refusal"):
        label = i18n.tr("已拒绝", "Refused", lang=eff_lang)
    else:
        label = i18n.tr("出错", "Error", lang=eff_lang)

    parts = [label]
    dur = format_elapsed(elapsed_s)
    if dur:
        parts.append(i18n.tr(f"耗时 {dur}", dur, lang=eff_lang))
    clean_model = sanitize_process_text(model, limit=48)
    if clean_model:
        parts.append(clean_model)
    return " · ".join(parts)


def format_live_status_markdown(
    *,
    tool_count: int = 0,
    running_tool: str = "",
    retry_text: str = "",
    lang: str = "zh",
) -> str:
    """Format the compact grey status line inside the live execution card."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    clean_retry = str(retry_text or "").strip()
    if clean_retry:
        return f"<font color='grey'>{clean_retry}</font>"
    count = int(tool_count or 0)
    if count > 0:
        clean_tool = sanitize_process_text(running_tool, limit=32) if running_tool else ""
        if eff_lang == "zh":
            if clean_tool:
                return f"<font color='grey'>🛠 已调用 {count} 次工具 · 正在执行 {clean_tool}</font>"
            return f"<font color='grey'>🛠 已调用 {count} 次工具</font>"
        noun = "tool" if count == 1 else "tools"
        if clean_tool:
            return f"<font color='grey'>🛠 {count} {noun} called · running {clean_tool}</font>"
        return f"<font color='grey'>🛠 {count} {noun} called</font>"
    return i18n.tr(
        "<font color='grey'>💭 思考中…</font>",
        "<font color='grey'>💭 Thinking…</font>",
        lang=eff_lang,
    )


def build_live_process_markdown(
    *,
    tool_steps: Sequence[dict[str, Any]] = (),
    reasoning_text: str = "",
    retry_notes: Sequence[str] = (),
    lang: str = "zh",
    max_bytes: int = 8000,
) -> str:
    """Format the collapsible process trace inside the live execution card."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    sections: list[str] = []
    clean_reason = sanitize_process_text(reasoning_text, limit=1200)
    if clean_reason:
        label = i18n.tr("**思考摘要**", "**Reasoning**", lang=eff_lang)
        sections.append(f"{label}\n{clean_reason}")
    steps = [s for s in tool_steps if isinstance(s, dict)]
    if steps:
        lines: list[str] = []
        offset = 0
        if len(steps) > 20:
            offset = len(steps) - 20
            lines.append(
                i18n.tr(f"… 前略 {offset} 步", f"… +{offset} earlier steps", lang=eff_lang)
            )
            steps = steps[-20:]
        for idx, st in enumerate(steps, start=offset + 1):
            lines.append(f"{idx}. {_format_step_line(st)}")
        sections.append("\n".join(lines))
    norm_retries = [sanitize_process_text(r, limit=140) for r in retry_notes if str(r or "").strip()]
    if norm_retries:
        retry_label = i18n.tr("**重试记录**", "**Retries**", lang=eff_lang)
        sections.append(retry_label + "\n" + "\n".join(f"- {r}" for r in norm_retries))
    body = "\n\n".join(sections).strip()
    if not body:
        body = i18n.tr("💭 正在分析与准备执行…", "💭 Analyzing and preparing…", lang=eff_lang)
    return _truncate_utf8(protect_markdown_urls(body), max(256, int(max_bytes)))


def build_live_turn_card_spec(
    *,
    streaming: bool = True,
    status_text: str = "",
    process_md: str = "",
    answer_md: str = "",
    stop_value: dict[str, Any] | None = None,
    summary: str = "",
    lang: str = "zh",
) -> dict[str, Any]:
    """Build the compact live execution Card JSON 2.0 (执行中 ∨ + Stop button + status + answer)."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    default_process = i18n.tr("💭 正在分析与准备执行…", "💭 Analyzing and preparing…", lang=eff_lang)
    protected_process_md = protect_markdown_urls(process_md or default_process)
    raw_status = status_text or format_live_status_markdown(tool_count=0, lang=eff_lang)
    protected_status_md = protect_markdown_urls(raw_status)
    raw_answer = str(answer_md or "")
    protected_answer_md = protect_markdown_urls(raw_answer) if raw_answer.strip() else "\u200b"

    columns: list[dict[str, Any]] = [
        {
            "tag": "column",
            "width": "auto",
            "vertical_align": "center",
            "elements": [
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {
                            "tag": "plain_text",
                            "content": i18n.tr("执行中", "Running", lang=eff_lang),
                        },
                        "vertical_align": "center",
                        "padding": "2px 0px 2px 0px",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "down-small-ccm_outlined",
                            "size": "16px 16px",
                        },
                        "icon_position": "follow_text",
                        "icon_expanded_angle": -180,
                    },
                    "elements": [
                        {
                            "tag": "markdown",
                            "element_id": PROCESS_ELEMENT_ID,
                            "content": protected_process_md,
                            "text_size": "notation",
                        }
                    ],
                }
            ],
        }
    ]
    if isinstance(stop_value, dict) and stop_value:
        payload = dict(stop_value)
        columns.append({
            "tag": "column",
            "width": "auto",
            "vertical_align": "center",
            "elements": [
                {
                    "tag": "button",
                    "name": "ray_stop_turn_btn",
                    "type": "text",
                    "size": "tiny",
                    "icon": {
                        "tag": "standard_icon",
                        "token": "stop-circle_outlined",
                    },
                    "text": {
                        "tag": "plain_text",
                        "content": i18n.tr("停止", "Stop", lang=eff_lang),
                    },
                    "value": payload,
                    "behaviors": [{"type": "callback", "value": dict(payload)}],
                }
            ],
        })

    summary_source = summary or (raw_answer if raw_answer.strip() else raw_status)
    cfg: dict[str, Any] = {
        "update_multi": True,
        "wide_screen_mode": True,
        "summary": {"content": clean_card_summary(summary_source)},
    }
    if streaming:
        cfg["streaming_mode"] = True

    return {
        "schema": "2.0",
        "config": cfg,
        "body": {
            "elements": [
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "8px",
                    "horizontal_align": "left",
                    "columns": columns,
                },
                {
                    "tag": "markdown",
                    "element_id": STATUS_ELEMENT_ID,
                    "content": protected_status_md,
                    "text_size": "notation",
                },
                {
                    "tag": "markdown",
                    "element_id": STREAM_ELEMENT_ID,
                    "content": protected_answer_md,
                },
            ]
        },
    }


_EXIT_INT_RE = re.compile(r"^-?\d+$")
_EXIT_WORD_RE = re.compile(r"\bexit\s+(-?\d+)\b", re.IGNORECASE)
_DURATION_ONLY_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s)$|^\d+m\d{2}s$")
_PARA_SPLIT_RE = re.compile(r"\n\s*\n+")


def format_cot_card_title(
    *,
    status: str,
    tool_count: int = 0,
    elapsed_s: float = 0.0,
    lang: str = "zh",
) -> str:
    """Format the collapsible CoT card header title across running, done, stopped, and error states."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    st = str(status or "").strip().lower()
    if st in ("running", "thinking", "in_progress", "streaming", ""):
        return i18n.tr("思考中", "Thinking", lang=eff_lang)
    if st in ("interrupted", "aborted", "stopped", "cancelled"):
        return i18n.tr("已停止", "Stopped", lang=eff_lang)
    if st in ("error", "failed"):
        return i18n.tr("执行出错", "Error", lang=eff_lang)
    if st in ("refused", "stopped_refusal"):
        return i18n.tr("已拒绝", "Refused", lang=eff_lang)

    count = max(0, int(tool_count or 0))
    parts: list[str] = []
    if count > 0:
        if eff_lang == "zh":
            parts.append(f"{count} 次工具")
        else:
            noun = "tool" if count == 1 else "tools"
            parts.append(f"{count} {noun}")
    dur = format_elapsed(elapsed_s)
    if dur:
        parts.append(dur)
    if parts:
        detail = " · ".join(parts)
        if eff_lang == "zh":
            return f"已思考（{detail}）"
        return f"Thought ({detail})"
    return i18n.tr("已思考", "Thought", lang=eff_lang)


def _sanitize_cot_block_text(text: Any, *, limit: int = 4000) -> str:
    """Redact credentials while keeping paragraph breaks readable inside the CoT timeline."""
    raw = str(text or "").strip()
    if not raw or limit <= 0:
        return ""
    paragraphs = [p for p in _PARA_SPLIT_RE.split(raw) if p.strip()]
    out: list[str] = []
    used = 0
    for para in paragraphs:
        sep_cost = 2 if out else 0
        remaining = limit - used - sep_cost
        if remaining <= 0:
            break
        cleaned = sanitize_process_text(para, limit=remaining)
        if not cleaned:
            continue
        out.append(cleaned)
        used += sep_cost + len(cleaned)
    return "\n\n".join(out)


def _format_cot_tool_step(step: dict[str, Any], *, lang: str = "zh") -> str:
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    st = str(step.get("status") or "running").strip().lower()
    icon = _step_icon(st)
    raw_name = str(step.get("name") or "tool")
    name = sanitize_process_text(raw_name, limit=32) or "tool"
    summary = sanitize_process_text(step.get("summary") or "", limit=120)

    meta_parts: list[str] = []
    raw_exit = step.get("exit_status")
    if raw_exit is None or raw_exit == "":
        raw_exit = step.get("exit_code")
    if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
        meta_parts.append(i18n.tr(f"退出码 {raw_exit}", f"exit {raw_exit}", lang=eff_lang))
    else:
        exit_str = str(raw_exit or "").strip()
        exit_match = _EXIT_WORD_RE.search(exit_str) if exit_str else None
        if exit_str and _EXIT_INT_RE.fullmatch(exit_str):
            meta_parts.append(i18n.tr(f"退出码 {exit_str}", f"exit {exit_str}", lang=eff_lang))
        elif exit_match:
            code = exit_match.group(1)
            meta_parts.append(i18n.tr(f"退出码 {code}", f"exit {code}", lang=eff_lang))
        elif st == "running":
            meta_parts.append(i18n.tr("执行中", "running", lang=eff_lang))
        elif st in ("done", "ok"):
            if raw_name.strip().lower() == "bash":
                meta_parts.append(i18n.tr("退出码 0", "exit 0", lang=eff_lang))
            elif exit_str and not _DURATION_ONLY_RE.fullmatch(exit_str):
                meta_parts.append(sanitize_process_text(exit_str, limit=40))
            else:
                meta_parts.append(i18n.tr("完成", "ok", lang=eff_lang))
        else:
            if exit_str and not _DURATION_ONLY_RE.fullmatch(exit_str):
                meta_parts.append(sanitize_process_text(exit_str, limit=40))
            else:
                meta_parts.append(i18n.tr("出错", "error", lang=eff_lang))

    elapsed_ms = step.get("elapsed_ms")
    if elapsed_ms is not None:
        try:
            ms_val = float(elapsed_ms)
            if ms_val >= 0:
                meta_parts.append(f"{ms_val / 1000.0:.1f}s" if ms_val >= 1000.0 else f"{int(ms_val)}ms")
        except (TypeError, ValueError):
            pass

    line = f"- {icon} `{name}` {summary}" if summary else f"- {icon} `{name}`"
    if meta_parts:
        line += f" ({' · '.join(meta_parts)})"
    out_summary = sanitize_process_text(step.get("output_summary") or "", limit=160)
    if out_summary:
        line += f" — {out_summary}"
    return line


def _cot_omitted_banner(omitted: int, *, lang: str = "zh") -> str:
    return i18n.tr(
        f"… 已省略较早的 {omitted} 段记录",
        f"… {omitted} earlier blocks omitted",
        lang=lang,
    )


def _clip_utf8_line_protected(raw_text: str, max_bytes: int) -> str:
    """Clip a raw line before protecting bare underscore URLs so output stays within max_bytes and idempotent."""
    limit = max(0, int(max_bytes))
    if limit == 0:
        return ""
    protected_full = protect_markdown_urls(raw_text)
    if len(protected_full.encode("utf-8")) <= limit:
        return protected_full
    ellipsis = "…"
    ellipsis_bytes = len(ellipsis.encode("utf-8"))
    encoded = raw_text.encode("utf-8")
    if limit <= ellipsis_bytes:
        return encoded[:limit].decode("utf-8", errors="ignore")
    max_head = min(limit - ellipsis_bytes, max(0, len(encoded) - 1))

    def _render(head_bytes: int) -> str:
        clipped = encoded[:head_bytes].decode("utf-8", errors="ignore").rstrip()
        return protect_markdown_urls(clipped + ellipsis)

    cand = _render(max_head)
    if len(cand.encode("utf-8")) <= limit:
        return cand
    lo, hi = 0, max_head - 1
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        trial = _render(mid)
        if len(trial.encode("utf-8")) <= limit:
            best = trial
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _clip_cot_tool_group(
    header: str,
    total_steps: int,
    raw_step_lines: Sequence[str],
    protected_step_lines: Sequence[str],
    max_bytes: int,
    *,
    raw_fallback_text: str,
    lang: str = "zh",
) -> str:
    """Keep tool group header, omission count, and as many trailing step lines as fit."""
    limit = max(0, int(max_bytes))
    if not protected_step_lines or limit == 0:
        return _truncate_utf8_tail_protected(raw_fallback_text, limit, lang=lang)
    header_bytes = len(header.encode("utf-8"))
    kept_rev: list[str] = []
    used_steps_bytes = 0
    for idx in range(len(protected_step_lines) - 1, -1, -1):
        line = protected_step_lines[idx]
        line_bytes = len(line.encode("utf-8"))
        omitted_steps = total_steps - (len(kept_rev) + 1)
        omit_line = (
            i18n.tr(f"… 前略 {omitted_steps} 步", f"… +{omitted_steps} earlier steps", lang=lang)
            if omitted_steps > 0
            else ""
        )
        prefix_bytes = header_bytes + (1 + len(omit_line.encode("utf-8")) if omit_line else 0)
        cand_steps_bytes = used_steps_bytes + line_bytes + (1 if kept_rev else 0)
        if prefix_bytes + 1 + cand_steps_bytes <= limit:
            kept_rev.append(line)
            used_steps_bytes = cand_steps_bytes
        else:
            break

    if kept_rev:
        kept_steps = list(reversed(kept_rev))
        omitted_steps = total_steps - len(kept_steps)
        out_lines = [header]
        if omitted_steps > 0:
            out_lines.append(
                i18n.tr(f"… 前略 {omitted_steps} 步", f"… +{omitted_steps} earlier steps", lang=lang)
            )
        out_lines.extend(kept_steps)
        return "\n".join(out_lines)

    omitted_steps = total_steps - 1
    prefix_lines = [header]
    if omitted_steps > 0:
        prefix_lines.append(
            i18n.tr(f"… 前略 {omitted_steps} 步", f"… +{omitted_steps} earlier steps", lang=lang)
        )
    prefix_text = "\n".join(prefix_lines) + "\n"
    line_budget = limit - len(prefix_text.encode("utf-8"))
    if line_budget >= 16:
        return prefix_text + _clip_utf8_line_protected(raw_step_lines[-1], line_budget)
    return _truncate_utf8_tail_protected(raw_fallback_text, limit, lang=lang)


def build_cot_timeline_markdown(
    timeline_blocks: Sequence[dict[str, Any]],
    *,
    retry_notes: Sequence[str] = (),
    lang: str = "zh",
    max_bytes: int = 12000,
) -> str:
    """Render interleaved chronological reasoning, intermediate notes, tool groups, and retries."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    timeline_entries: list[tuple[str, str, tuple[str, int, list[str], list[str]] | None]] = []
    for block in timeline_blocks:
        if not isinstance(block, dict):
            continue
        bkind = str(block.get("kind") or "").strip().lower()
        if bkind == "reasoning":
            cleaned = _sanitize_cot_block_text(block.get("text"), limit=4000)
            if cleaned:
                timeline_entries.append((cleaned, protect_markdown_urls(cleaned), None))
        elif bkind == "tool_group":
            steps = [s for s in (block.get("steps") or ()) if isinstance(s, dict)]
            if not steps:
                continue
            count = len(steps)
            if eff_lang == "zh":
                header = f"🛠 已调用 {count} 次工具"
            else:
                noun = "tool" if count == 1 else "tools"
                header = f"🛠 {count} {noun} called"
            shown_steps = steps[-20:] if count > 20 else steps
            raw_step_lines = [_format_cot_tool_step(st, lang=eff_lang) for st in shown_steps]
            protected_step_lines = [protect_markdown_urls(line) for line in raw_step_lines]
            raw_lines = [header]
            protected_lines = [header]
            if count > 20:
                offset = count - 20
                omit_note = i18n.tr(f"… 前略 {offset} 步", f"… +{offset} earlier steps", lang=eff_lang)
                raw_lines.append(omit_note)
                protected_lines.append(omit_note)
            raw_lines.extend(raw_step_lines)
            protected_lines.extend(protected_step_lines)
            timeline_entries.append((
                "\n".join(raw_lines),
                "\n".join(protected_lines),
                (header, count, raw_step_lines, protected_step_lines),
            ))
        elif bkind == "note":
            cleaned = _sanitize_cot_block_text(block.get("text"), limit=1200)
            if cleaned:
                timeline_entries.append((cleaned, protect_markdown_urls(cleaned), None))

    norm_retries = [sanitize_process_text(r, limit=140) for r in retry_notes if str(r or "").strip()]
    raw_retry_section: str | None = None
    retry_section: str | None = None
    if norm_retries:
        retry_label = i18n.tr("**重试记录**", "**Retries**", lang=eff_lang)
        raw_retry_section = retry_label + "\n" + "\n".join(f"- {r}" for r in norm_retries)
        retry_section = protect_markdown_urls(raw_retry_section)

    all_raw_sections = [raw for raw, _, _ in timeline_entries]
    all_sections = [prot for _, prot, _ in timeline_entries]
    if raw_retry_section and retry_section:
        all_raw_sections.append(raw_retry_section)
        all_sections.append(retry_section)
    raw_full_body = "\n\n".join(all_raw_sections).strip()
    full_body = "\n\n".join(all_sections).strip()
    if not full_body:
        return i18n.tr("💭 正在分析与准备执行…", "💭 Analyzing and preparing…", lang=eff_lang)

    budget = max(256, int(max_bytes))
    if len(full_body.encode("utf-8")) <= budget:
        return full_body
    if not timeline_entries:
        return _truncate_utf8_tail_protected(raw_full_body, budget, lang=eff_lang)

    timeline_full = "\n\n".join(prot for _, prot, _ in timeline_entries)
    suffix_str = ""
    if raw_retry_section:
        max_retry_bytes = max(64, budget // 3)
        timeline_full_bytes = len(timeline_full.encode("utf-8"))
        if timeline_full_bytes + 2 < budget - max_retry_bytes:
            max_retry_bytes = budget - timeline_full_bytes - 2
        eff_retry = _truncate_utf8_tail_protected(raw_retry_section, max_retry_bytes, lang=eff_lang)
        suffix_str = "\n\n" + eff_retry

    timeline_budget = budget - len(suffix_str.encode("utf-8"))
    if len(timeline_full.encode("utf-8")) <= timeline_budget:
        return timeline_full + suffix_str

    # Tail-window overflow: keep the latest blocks so live updates never freeze on an immutable prefix.
    kept_rev: list[str] = []
    used_bytes = 0
    sep_bytes = 2
    for idx in range(len(timeline_entries) - 1, 0, -1):
        sec_text = timeline_entries[idx][1]
        sec_bytes = len(sec_text.encode("utf-8"))
        banner_bytes = len(_cot_omitted_banner(idx, lang=eff_lang).encode("utf-8"))
        extra = sec_bytes + (sep_bytes if kept_rev else 0)
        if banner_bytes + sep_bytes + used_bytes + extra <= timeline_budget:
            kept_rev.append(sec_text)
            used_bytes += extra
        else:
            break

    if kept_rev:
        omitted = len(timeline_entries) - len(kept_rev)
        banner = _cot_omitted_banner(omitted, lang=eff_lang)
        return banner + "\n\n" + "\n\n".join(reversed(kept_rev)) + suffix_str

    latest_raw, _latest_prot, latest_tool_meta = timeline_entries[-1]
    omitted = len(timeline_entries) - 1
    banner_prefix = (_cot_omitted_banner(omitted, lang=eff_lang) + "\n\n") if omitted > 0 else ""
    remaining = timeline_budget - len(banner_prefix.encode("utf-8"))
    if remaining < 48 and banner_prefix:
        return _truncate_utf8_tail_protected(raw_full_body, budget, lang=eff_lang)
    if latest_tool_meta is not None:
        header, total_steps, raw_step_lines, protected_step_lines = latest_tool_meta
        clipped_latest = _clip_cot_tool_group(
            header,
            total_steps,
            raw_step_lines,
            protected_step_lines,
            remaining,
            raw_fallback_text=latest_raw,
            lang=eff_lang,
        )
    else:
        clipped_latest = _truncate_utf8_tail_protected(latest_raw, remaining, lang=eff_lang)
    out = banner_prefix + clipped_latest + suffix_str
    if len(out.encode("utf-8")) > budget:
        return _truncate_utf8_tail_protected(raw_full_body, budget, lang=eff_lang)
    return out


def build_cot_card_spec(
    *,
    title: str,
    process_md: str,
    streaming: bool = False,
    stop_value: dict[str, Any] | None = None,
    summary: str = "",
    lang: str = "zh",
) -> dict[str, Any]:
    """Build the live-verified single-row collapsed CoT Card JSON 2.0 (思考中 > ⏹ -> 已思考 >)."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    eff_title = str(title or "").strip() or format_cot_card_title(status="running", lang=eff_lang)
    default_process = i18n.tr("💭 正在分析与准备执行…", "💭 Analyzing and preparing…", lang=eff_lang)
    protected_process_md = _truncate_utf8_tail_protected(process_md or default_process, 24000, lang=eff_lang)

    columns: list[dict[str, Any]] = [
        {
            "tag": "column",
            "width": "auto",
            "vertical_align": "center",
            "elements": [
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {"tag": "plain_text", "content": eff_title},
                        "vertical_align": "center",
                        "padding": "2px 0px 2px 0px",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "right-small-ccm_outlined",
                            "size": "16px 16px",
                        },
                        "icon_position": "follow_text",
                        "icon_expanded_angle": 90,
                    },
                    "elements": [
                        {
                            "tag": "markdown",
                            "element_id": PROCESS_ELEMENT_ID,
                            "content": protected_process_md,
                            "text_size": "notation",
                        }
                    ],
                }
            ],
        }
    ]
    if isinstance(stop_value, dict) and stop_value:
        payload = dict(stop_value)
        columns.append({
            "tag": "column",
            "width": "auto",
            "vertical_align": "center",
            "elements": [
                {
                    "tag": "button",
                    "name": "ray_stop_turn_btn",
                    "type": "text",
                    "size": "tiny",
                    "icon": {"tag": "standard_icon", "token": "stop-circle_outlined"},
                    "value": payload,
                    "behaviors": [{"type": "callback", "value": dict(payload)}],
                }
            ],
        })

    cfg: dict[str, Any] = {
        "update_multi": True,
        "wide_screen_mode": True,
        "summary": {"content": clean_card_summary(summary or eff_title)},
    }
    if streaming:
        cfg["streaming_mode"] = True

    return {
        "schema": "2.0",
        "config": cfg,
        "body": {
            "elements": [
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "horizontal_spacing": "8px",
                    "horizontal_align": "left",
                    "columns": columns,
                }
            ]
        },
    }


def build_streaming_card_spec(initial_text: str, summary: str = "") -> dict[str, Any]:
    """Build a CardKit v1 streaming Card JSON 2.0 spec with a single stream_md element."""
    raw_content = initial_text or "💭 思考中…"
    content = protect_markdown_urls(raw_content)
    return {
        "schema": "2.0",
        "config": {
            "streaming_mode": True,
            "update_multi": True,
            "wide_screen_mode": True,
            "summary": {"content": clean_card_summary(summary or raw_content)},
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "element_id": STREAM_ELEMENT_ID,
                    "content": content,
                }
            ]
        },
    }


def build_live_patch_card(live_markdown: str, *, summary: str = "") -> dict[str, Any]:
    """Build a schema 2.0 live-progress card safe for non-CardKit im/v1/messages PATCH updates."""
    raw_content = live_markdown or "💭 思考中…"
    content = protect_markdown_urls(raw_content)
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "wide_screen_mode": True,
            "summary": {"content": clean_card_summary(summary or raw_content)},
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "element_id": STREAM_ELEMENT_ID,
                    "content": content,
                }
            ]
        },
    }


def _step_icon(status: str) -> str:
    st = str(status or "").lower()
    if st in ("error", "failed"):
        return "✗"
    if st in ("done", "ok"):
        return "✓"
    return "⏳"


def _format_step_line(step: dict[str, Any]) -> str:
    icon = _step_icon(str(step.get("status") or "running"))
    name = sanitize_process_text(step.get("name") or "tool", limit=32) or "tool"
    summary = sanitize_process_text(step.get("summary") or "", limit=100)
    elapsed_ms = step.get("elapsed_ms")
    dur = ""
    if elapsed_ms is not None:
        try:
            ms_val = float(elapsed_ms)
            if ms_val >= 0:
                dur = f" ({ms_val / 1000.0:.1f}s)" if ms_val >= 1000.0 else f" ({int(ms_val)}ms)"
        except (TypeError, ValueError):
            dur = ""
    if summary:
        return f"{icon} `{name}` {summary}{dur}"
    return f"{icon} `{name}`{dur}"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text cleanly without splitting UTF-8 codepoints."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "\n…(已截断)"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    clipped = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + suffix


def _tail_utf8_bytes(encoded: bytes, max_tail_bytes: int) -> str:
    if max_tail_bytes <= 0 or not encoded:
        return ""
    start = max(0, len(encoded) - max_tail_bytes)
    while start < len(encoded) and (encoded[start] & 0xC0) == 0x80:
        start += 1
    return encoded[start:].decode("utf-8").lstrip("\r\n")


def _truncate_utf8_tail(text: str, max_bytes: int, *, lang: str = "zh") -> str:
    """Keep trailing UTF-8 bytes cleanly without splitting multi-byte codepoints."""
    limit = max(0, int(max_bytes))
    if limit == 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    prefix = i18n.tr("…(已省略较早内容)\n", "…(earlier content omitted)\n", lang=eff_lang)
    prefix_encoded = prefix.encode("utf-8")
    if limit <= len(prefix_encoded):
        return prefix_encoded[:limit].decode("utf-8", errors="ignore")
    return prefix + _tail_utf8_bytes(encoded, limit - len(prefix_encoded))


def _truncate_utf8_tail_protected(raw_text: str, max_bytes: int, *, lang: str = "zh") -> str:
    """Clip raw text from the head before URL protection so output stays within max_bytes and idempotent."""
    limit = max(0, int(max_bytes))
    if limit == 0:
        return ""
    protected_full = protect_markdown_urls(raw_text)
    if len(protected_full.encode("utf-8")) <= limit:
        return protected_full
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    prefix = i18n.tr("…(已省略较早内容)\n", "…(earlier content omitted)\n", lang=eff_lang)
    prefix_encoded = prefix.encode("utf-8")
    if limit <= len(prefix_encoded):
        return prefix_encoded[:limit].decode("utf-8", errors="ignore")
    encoded = raw_text.encode("utf-8")
    max_tail = min(limit - len(prefix_encoded), max(0, len(encoded) - 1))
    cand = prefix + protect_markdown_urls(_tail_utf8_bytes(encoded, max_tail))
    if len(cand.encode("utf-8")) <= limit:
        return cand
    lo, hi = 0, max_tail - 1
    best = prefix
    while lo <= hi:
        mid = (lo + hi) // 2
        trial = prefix + protect_markdown_urls(_tail_utf8_bytes(encoded, mid))
        if len(trial.encode("utf-8")) <= limit:
            best = trial
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def build_live_progress_markdown(
    *,
    phase: str = "thinking",
    tool_steps: Sequence[dict[str, Any]] = (),
    reasoning_text: str = "",
    answer_text: str = "",
    retry_text: str = "",
    elapsed_s: float = 0.0,
    lang: str = "zh",
    max_chars: int = 10000,
) -> str:
    """Format live in-progress markdown covering retry notice, tool steps, thinking, and answer."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    header_parts: list[str] = []

    clean_retry = str(retry_text or "").strip()
    if clean_retry:
        header_parts.append(clean_retry)

    steps = [s for s in tool_steps if isinstance(s, dict)]
    if steps:
        lines: list[str] = []
        if len(steps) > 6:
            hidden = len(steps) - 6
            lines.append(
                i18n.tr(f"… 前略 {hidden} 步", f"… +{hidden} earlier steps", lang=eff_lang)
            )
        for st in steps[-6:]:
            lines.append(_format_step_line(st))
        header_parts.append("\n".join(lines))

    answer = str(answer_text or "")
    has_answer = bool(answer.strip())
    if has_answer:
        if header_parts:
            combined = "\n\n".join(header_parts) + "\n\n---\n\n" + answer
        else:
            combined = answer
    else:
        if not header_parts or phase == "thinking":
            dur = format_elapsed(elapsed_s) if float(elapsed_s or 0.0) >= 1.0 else ""
            think_label = i18n.tr("💭 思考中…", "💭 Thinking…", lang=eff_lang)
            if dur:
                think_label = f"{think_label} ({dur})"
            header_parts.insert(0, think_label)
        clean_reason = sanitize_process_text(reasoning_text, limit=400)
        if clean_reason:
            header_parts.append(f"> {clean_reason}")
        combined = "\n\n".join(header_parts)

    if max_chars > 0 and len(combined) > max_chars:
        if has_answer:
            combined = "…\n\n" + combined[-(max_chars - 3) :]
        else:
            combined = combined[: max_chars - 1].rstrip() + "…"
    return combined


def build_collapsible_process_panel(
    steps: Sequence[dict[str, Any]] = (),
    reasoning_text: str = "",
    elapsed_s: float = 0.0,
    lang: str = "zh",
    retries: Sequence[str] = (),
    max_bytes: int = 8000,
) -> dict[str, Any]:
    """Build a collapsed Card JSON 2.0 `collapsible_panel` element for thinking/tools/retries."""
    eff_lang = lang if lang in i18n.SUPPORTED_LANGUAGES else "zh"
    norm_steps = [s for s in steps if isinstance(s, dict)]
    norm_retries = [sanitize_process_text(r, limit=140) for r in retries if str(r or "").strip()]
    clean_reason = sanitize_process_text(reasoning_text, limit=1500)
    dur = format_elapsed(elapsed_s)

    if norm_steps:
        n = len(norm_steps)
        if dur:
            title = i18n.tr(
                f"💭 思考与执行过程（{n} 步 · {dur}）",
                f"💭 Thought & steps ({n} steps · {dur})",
                lang=eff_lang,
            )
        else:
            title = i18n.tr(
                f"💭 思考与执行过程（{n} 步）",
                f"💭 Thought & steps ({n} steps)",
                lang=eff_lang,
            )
    elif clean_reason:
        if dur:
            title = i18n.tr(
                f"💭 思考过程（{dur}）",
                f"💭 Thought process ({dur})",
                lang=eff_lang,
            )
        else:
            title = i18n.tr("💭 思考过程", "💭 Thought process", lang=eff_lang)
    elif norm_retries:
        m = len(norm_retries)
        title = i18n.tr(
            f"⏳ 重试记录（{m} 次）",
            f"⏳ Retry log ({m})",
            lang=eff_lang,
        )
    else:
        title = i18n.tr("💭 思考过程", "💭 Thought process", lang=eff_lang)

    sections: list[str] = []
    if clean_reason:
        label = i18n.tr("**思考摘要**", "**Reasoning**", lang=eff_lang)
        sections.append(f"{label}\n{clean_reason}")
    if norm_steps:
        step_lines = [f"{idx}. {_format_step_line(st)}" for idx, st in enumerate(norm_steps, start=1)]
        sections.append("\n".join(step_lines))
    if norm_retries:
        retry_label = i18n.tr("**重试记录**", "**Retries**", lang=eff_lang)
        sections.append(retry_label + "\n" + "\n".join(f"- {r}" for r in norm_retries))

    body_md = protect_markdown_urls("\n\n".join(sections)) or i18n.tr("（无详细信息）", "(no details)", lang=eff_lang)
    capped_md = _truncate_utf8(body_md, max(256, int(max_bytes)))

    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "padding": "8px 12px 8px 12px",
        "vertical_spacing": "4px",
        "border": {"color": "grey", "corner_radius": "5px"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "padding": "4px 0px 4px 8px",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "size": "14px 14px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": [
            {
                "tag": "markdown",
                "content": capped_md,
                "text_size": "notation",
            }
        ],
    }


def _card_json_bytes(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode("utf-8"))


def build_final_turn_card(
    answer_md: str,
    *,
    process_panel: dict[str, Any] | None = None,
    footer_text: str = "",
    upload_image: Callable[[bytes], str | None] | None = None,
    resolve_dirs: Sequence[Path | str] | None = None,
    max_chunk_chars: int = MAX_MESSAGE_CHARS,
    max_card_bytes: int = 26000,
    safe_degraded: bool = False,
    max_image_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build final Card JSON 2.0 payload(s) with optional collapsed process panel and footer."""
    text = str(answer_md or "")
    summary = clean_card_summary(text, limit=120)
    chunk_limit = max(200, int(max_chunk_chars))
    cards: list[dict[str, Any]] = []
    chunks: list[str] = []

    for attempt in range(3):
        raw_chunks = chunk_markdown(text, chunk_limit) if text else [""]
        chunks = raw_chunks or [""]
        cards = []
        for chunk in chunks:
            card = build_markdown_card(
                chunk,
                image_uploader=upload_image,
                resolve_dirs=resolve_dirs,
                safe_degraded=safe_degraded,
                max_image_bytes=max_image_bytes,
            )
            card["config"] = {
                "wide_screen_mode": True,
                "update_multi": True,
                "summary": {"content": summary},
            }
            cards.append(card)
        if process_panel is not None:
            cards[0]["body"]["elements"].insert(0, process_panel)
        if footer_text.strip():
            cards[-1]["body"]["elements"].append({
                "tag": "markdown",
                "content": f"<font color='grey'>{footer_text.strip()}</font>",
                "text_size": "notation",
            })
        if max_card_bytes <= 0 or all(_card_json_bytes(c) <= max_card_bytes for c in cards):
            break
        if attempt == 2 or chunk_limit <= 800:
            break
        chunk_limit = max(800, chunk_limit // 2)

    return cards, chunks


__all__ = [
    "CHANNEL_SECRET_FIELDS",
    "DEFAULT_MAX_IMAGES",
    "MAX_IMAGE_BYTES",
    "MAX_MESSAGE_CHARS",
    "MAX_NATIVE_TABLES",
    "MAX_TABLE_COLUMNS",
    "PROCESS_ELEMENT_ID",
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
    "format_cot_card_title",
    "format_elapsed",
    "format_live_status_markdown",
    "format_turn_footer",
    "has_markdown_formatting",
    "normalize_secret_kind",
    "protect_markdown_urls",
    "sanitize_process_text",
]
