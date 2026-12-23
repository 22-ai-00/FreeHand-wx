"""Prompt-cache-safe automatic per-turn recall over episodes.sqlite and bidirectional 2-hop [[linked]] topics.

Zero new databases: reads the existing FTS5 episode store and Git-versioned MAP.md / topics/*.md strictly
read-only, bridges topic aliases into episode recall with zero extra LLM calls, applies supersedes damping,
injects <recalled-memory>...</recalled-memory> only into the incoming user turn so prior provider prompt-cache
prefixes stay intact, and strips recalled blocks before persisting episodes.
"""
from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from freehand.assistant import episodes
from freehand.assistant import home as assistant_home

RECALL_OPEN = "<recalled-memory>"
RECALL_CLOSE = "</recalled-memory>"
DEFAULT_MAX_ITEMS = 3
DEFAULT_MAX_CHARS = 1200
DEFAULT_EXCLUDE_RECENT = 2
MAX_TOPIC_MATCHES = 2
MAX_ASSOCIATED_TOPICS = 3
MAX_QUERY_TOKENS = 12
MAX_EXPANSION_TOKENS = 8
FORWARD_EDGE_WEIGHT = 1.0
REVERSE_EDGE_WEIGHT = 0.65
PPR_ALPHA = 0.35
PPR_ITERATIONS = 8
PPR_MAX_HOPS = 2
SUPERSEDED_DAMPING = 0.2
SUPERSEDE_REDIRECT_WEIGHT = 0.5

_LEADING_RECALL_RE = re.compile(r"^\s*<recalled-memory>.*?</recalled-memory>\s*", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([a-zA-Z0-9_\u4e00-\u9fff-]+)(?:\|[^\]]+)?\]\]")
_YAML_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_YAML_ITEM_RE = re.compile(r"^\s*-\s+(.*)$")
_YAML_BLOCK_SCALARS = frozenset({"|", ">", "|-", ">-", "|+", ">+"})
_PLAIN_META_RE = re.compile(r"^(aliases?|supersedes|summary)\s*[:：]\s*(.*)$", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^#{1,6}(?:\s+.*)?$")
_LEADING_MD_PREFIX_RE = re.compile(r"^(?:[-*+]\s+|>\s*)+")
_HR_RE = re.compile(r"^(?:[-*_]\s*){3,}$")
_TABLE_SEP_RE = re.compile(r"^\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?$")
_FENCE_RE = re.compile(r"^(?:`{3,}|~{3,})")
_HASHTAG_RE = re.compile(r"(?:^|\s)#[A-Za-z0-9_\u4e00-\u9fff-]+(?=$|\s|[,，、;；|·])")
_META_CONNECTOR_RE = re.compile(r"\b(?:and|or|with|to|from)\b|[与和及跟]|&", re.IGNORECASE)
_META_PUNCT_RE = re.compile(
    r"[\s.,!?;:~`'\"()\[\]{}<>/\\|@#$%^&*+=_\-–—·•→↔。，！？；：～、（）【】《》“”‘’]+"
)
_LINK_META_LABEL_RE = re.compile(
    r"^(?:related(?:\s+(?:topics?|notes?|links?))?|see\s+also|links?|references?|refs?|"
    r"cross-?links?|backlinks?|linked(?:\s+topics?)?|"
    r"关联(?:主题|链接|笔记)?|相关(?:主题|链接|笔记)?|参见|链接|参考)\s*(?:[:：]\s*|\s+)(.*)$",
    re.IGNORECASE,
)
_TAG_META_LABEL_RE = re.compile(r"^(?:tags?|keywords?|labels?|标签|关键词)\s*[:：]\s*(.*)$", re.IGNORECASE)
_DATE_VALUE_RE = re.compile(
    r"^(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日)"
    r"(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"(?:\s*(?:UTC|GMT|CST|EST|PST|实测(?:验证)?|已验证|核对|更新|verified|checked|updated))?$",
    re.IGNORECASE,
)
_DATE_META_LABEL_RE = re.compile(
    r"^(?:(?:last\s+)?updated|date|created|modified|verified|checked|"
    r"日期|最后更新|更新(?:时间|日期)?|创建(?:时间|日期)?|核对(?:日期)?|实测(?:日期)?)\s*(?:[:：]\s*|\s+)(.*)$",
    re.IGNORECASE,
)
_STATUS_META_RE = re.compile(
    r"^(?:status|state|状态)\s*[:：]\s*"
    r"(?:active|draft|wip|deprecated|archived|ongoing|stable|done|completed|superseded|"
    r"活跃|草稿|进行中|已废弃|已归档|有效|已完成|已替代)$",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"^[a-zA-Z0-9_\u4e00-\u9fff-]+$")
_ASCII_WORD_RE = re.compile(r"^[a-z0-9_]+$")
_MEANINGFUL_RE = re.compile(r"[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_CJK_RANGES = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af"
_RUN_RE = re.compile(rf"([{_CJK_RANGES}]+|[A-Za-z0-9_]+)")
_CJK_ONLY_RE = re.compile(rf"^[{_CJK_RANGES}]+$")
_CJK_PARTICLES = frozenset("的了吗呢吧啊呀嘛哦么啦呗哈着过")

_TRIVIAL_MESSAGES = frozenset({
    "hi", "hello", "hey", "yo", "ok", "okay", "k", "yes", "no", "yep", "nope", "sure",
    "thanks", "thank you", "thx", "ty", "good", "great", "nice", "cool", "got it", "done",
    "bye", "continue", "go", "ping", "test",
    "好的", "好", "嗯", "哦", "行", "可以", "收到", "明白", "知道了", "没问题", "谢谢", "感谢",
    "多谢", "你好", "您好", "嗨", "在吗", "继续", "再见", "拜拜", "测试",
})

_LATIN_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had", "not",
    "but", "are", "was", "were", "will", "would", "could", "should", "can", "may",
    "what", "when", "where", "which", "who", "how", "why", "about", "into", "your",
    "you", "our", "their", "them", "they", "she", "him", "his", "her", "its", "just",
    "also", "very", "more", "some", "any", "all", "did", "does", "done", "please",
    "tell", "remember", "recall", "mentioned", "before", "earlier", "last", "time",
    "is", "to", "in", "on", "of", "it", "at", "by", "as", "an", "be", "do", "no",
    "so", "up", "we", "he", "me", "my", "us", "or", "if",
})

_CJK_STOP_BIGRAMS = frozenset({
    "什么", "怎么", "如何", "为什", "么样", "是不是", "有没", "没有", "记得", "还记",
    "你还", "之前", "刚才", "提到", "一下", "帮我", "请问", "告诉", "知道", "我们",
    "你们", "他们", "这个", "那个", "可以", "能够", "需要", "应该", "已经", "现在",
    "最近", "关于", "就是", "不是", "一个", "一些", "是否", "哪里", "哪个", "多少",
    "还有", "以及", "因为", "所以", "但是", "如果", "虽然", "然后", "或者", "还是",
    "这是", "那是", "是什", "叫什", "是哪",
})


@dataclasses.dataclass(frozen=True)
class RecallConfig:
    enabled: bool = True
    max_items: int = DEFAULT_MAX_ITEMS
    max_chars: int = DEFAULT_MAX_CHARS
    exclude_recent_turns: int = DEFAULT_EXCLUDE_RECENT


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    return default


def _parse_int(raw: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def load_recall_config(home_root: Path | None = None) -> RecallConfig:
    """Resolve auto-recall settings from assistant.json['auto_recall'] overridden by FREEHAND_AUTO_RECALL."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    raw = data.get("auto_recall")

    enabled = True
    max_items = DEFAULT_MAX_ITEMS
    max_chars = DEFAULT_MAX_CHARS
    exclude_recent = DEFAULT_EXCLUDE_RECENT
    if isinstance(raw, bool):
        enabled = raw
    elif isinstance(raw, dict):
        enabled = _parse_bool(raw.get("enabled"), enabled)
        max_items = _parse_int(raw.get("max_items"), max_items, minimum=1)
        max_chars = _parse_int(raw.get("max_chars"), max_chars, minimum=120)
        exclude_recent = _parse_int(raw.get("exclude_recent_turns"), exclude_recent, minimum=0)

    if "FREEHAND_AUTO_RECALL" in os.environ:
        enabled = _parse_bool(os.environ.get("FREEHAND_AUTO_RECALL"), enabled)
    return RecallConfig(
        enabled=enabled,
        max_items=max_items,
        max_chars=max_chars,
        exclude_recent_turns=exclude_recent,
    )


def strip_recalled_memory(text: str) -> str:
    """Strip leading <recalled-memory>...</recalled-memory> block(s) without touching quoted text later."""
    cur = str(text or "")
    while cur.lstrip().startswith(RECALL_OPEN):
        nxt = _LEADING_RECALL_RE.sub("", cur, count=1)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").lower()


def _tokenize_text(text: str, *, max_tokens: int = MAX_QUERY_TOKENS) -> list[str]:
    norm_text = _norm(text)
    if not norm_text:
        return []
    seen: set[str] = set()
    tokens: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in seen and len(tokens) < max_tokens:
            seen.add(tok)
            tokens.append(tok)

    for match in _RUN_RE.finditer(norm_text):
        run = match.group(0)
        if _CJK_ONLY_RE.match(run):
            # Split around pure grammatical particles so bigrams stay semantic.
            parts = [p for p in re.split(f"[{''.join(_CJK_PARTICLES)}]+", run) if p]
            for part in parts:
                if len(part) >= 2:
                    for idx in range(len(part) - 1):
                        bg = part[idx:idx + 2]
                        if bg not in _CJK_STOP_BIGRAMS:
                            _add(bg)
        else:
            if len(run) >= 2 and run not in _LATIN_STOPWORDS:
                _add(run)
    return tokens


def extract_query_tokens(query: str) -> list[str]:
    """Return deduplicated content tokens for auto-recall, or [] for trivial/slash/short inputs."""
    raw = strip_recalled_memory(query).strip()
    if not raw or raw.startswith("/"):
        return []
    stripped_punct = re.sub(r"[\s.,!?;:~`'\"()\[\]{}<>/\\|@#$%^&*+=_\-。，！？；：～、（）【】《》“”‘’]+$", "", raw)
    stripped_punct = stripped_punct.strip()
    norm_full = _norm(stripped_punct)
    if not norm_full or norm_full in _TRIVIAL_MESSAGES:
        return []
    if len(_MEANINGFUL_RE.findall(norm_full)) < 4:
        return []
    return _tokenize_text(norm_full, max_tokens=MAX_QUERY_TOKENS)


def _clip_line(text: str, limit: int = 160) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _strip_yaml_inline_comment(raw: str) -> str:
    """Strip a YAML inline `# ...` comment outside quoted scalars."""
    s = (raw or "").strip()
    if not s:
        return ""
    quote: str | None = None
    i = 0
    n = len(s)
    if s[0] in ("'", '"'):
        quote = s[0]
        i = 1
    while i < n:
        ch = s[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        else:
            if ch == "#" and (i == 0 or s[i - 1].isspace()):
                return s[:i].strip()
        i += 1
    return s


def _unquote(text: str) -> str:
    s = (text or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1].strip()
    return s


def _normalize_slug(raw: str) -> str:
    s = _unquote(raw)
    wl = _WIKILINK_RE.search(s)
    if wl:
        s = wl.group(1)
    else:
        s = s.strip().strip("[]").strip()
        if s.startswith("topics/"):
            s = s[len("topics/"):]
        if s.lower().endswith(".md"):
            s = s[:-3]
    s = unicodedata.normalize("NFKC", s).strip()
    return s if _SLUG_RE.match(s) else ""


def _split_metadata_values(raw: str, *, is_slug_list: bool = False) -> list[str]:
    s = (raw or "").strip()
    if not s:
        return []
    if not is_slug_list:
        if s.startswith("[") and s.endswith("]"):
            s = s[1:-1]
        return [val for piece in re.split(r"[,，]", s) if (val := _unquote(piece))]
    s = _unquote(s)
    single_wikilink = s.startswith("[[") and s.endswith("]]") and "," not in s and "，" not in s
    if s.startswith("[") and s.endswith("]") and not single_wikilink:
        s = s[1:-1]
    out: list[str] = []
    for piece in re.split(r"[,，]", s):
        wlinks = _WIKILINK_RE.findall(piece)
        if wlinks:
            out.extend(wlinks)
        else:
            norm = _normalize_slug(piece)
            if norm:
                out.append(norm)
    return out


def _dedupe_strings(items: list[str], *, exclude: str = "") -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        val = (raw or "").strip()
        if not val or val == exclude or val in seen:
            continue
        seen.add(val)
        out.append(val)
    return out


def _strip_inline_emphasis(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\w)__([^_]+)__(?!\w)", r"\1", s)
    s = re.sub(r"\*([^*]+)\*", r"\1", s)
    s = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", s)
    return s.strip()


def _is_full_parenthetical(text: str) -> bool:
    s = (text or "").strip()
    if len(s) < 2 or s[0] not in ("(", "（") or s[-1] not in (")", "）"):
        return False
    depth = 0
    for idx, ch in enumerate(s):
        if ch in ("(", "（"):
            depth += 1
        elif ch in (")", "）"):
            depth -= 1
            if depth == 0:
                return idx == len(s) - 1
    return False


def _split_meta_segments(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    bracket_depth = 0
    for ch in text:
        if ch == "[":
            bracket_depth += 1
            buf.append(ch)
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            buf.append(ch)
        elif bracket_depth == 0 and ch in ";；|·":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _is_pure_wikilinks(text: str) -> bool:
    if not _WIKILINK_RE.search(text):
        return False
    without_links = _WIKILINK_RE.sub(" ", text)
    without_connectors = _META_CONNECTOR_RE.sub(" ", without_links)
    return not _META_PUNCT_RE.sub("", without_connectors)


def _is_metadata_segment(seg: str) -> bool:
    s = _strip_inline_emphasis(seg).strip()
    if not s or not _META_PUNCT_RE.sub("", s):
        return True
    if _is_pure_wikilinks(s):
        return True
    if "#" in s and not _META_PUNCT_RE.sub("", _HASHTAG_RE.sub(" ", s)):
        return True
    lm = _LINK_META_LABEL_RE.match(s)
    if lm:
        val = lm.group(1).strip()
        if not val or _is_pure_wikilinks(val):
            return True
        if "#" in val and not _META_PUNCT_RE.sub("", _HASHTAG_RE.sub(" ", val)):
            return True
    tm = _TAG_META_LABEL_RE.match(s)
    if tm:
        val = tm.group(1).strip()
        if not val or (len(val) <= 80 and not re.search(r"[.。!?！？]", val)):
            return True
    if _DATE_VALUE_RE.match(s):
        return True
    dm = _DATE_META_LABEL_RE.match(s)
    if dm and _DATE_VALUE_RE.match(dm.group(1).strip()):
        return True
    if _STATUS_META_RE.match(s):
        return True
    return False


def _is_non_substantive_summary_line(text: str) -> bool:
    """Return True for parenthetical notes or pure link/date/tag/status metadata lines."""
    cleaned = _strip_inline_emphasis(text).strip()
    if not cleaned:
        return True
    if _is_full_parenthetical(cleaned.rstrip(".。")):
        return True
    segments = [seg.strip() for seg in _split_meta_segments(cleaned) if seg.strip()]
    return bool(segments) and all(_is_metadata_segment(seg) for seg in segments)


def _extract_body_summary(body_lines: list[str]) -> str:
    """Select the first substantive non-heading, non-metadata prose line from a topic body."""
    in_code_fence = False
    fence_char = ""
    fence_len = 0
    in_html_comment = False
    for line in body_lines:
        s = line.strip()
        if in_html_comment:
            if "-->" in s:
                in_html_comment = False
            continue
        if in_code_fence:
            if len(s) >= fence_len and set(s) == {fence_char}:
                in_code_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if not s:
            continue
        if s.startswith("<!--"):
            if "-->" not in s:
                in_html_comment = True
            continue
        fm = _FENCE_RE.match(s)
        if fm:
            in_code_fence = True
            fence_char = fm.group(0)[0]
            fence_len = len(fm.group(0))
            continue
        if _MD_HEADING_RE.match(s) or _HR_RE.match(s) or _TABLE_SEP_RE.match(s):
            continue
        candidate = _LEADING_MD_PREFIX_RE.sub("", s).strip()
        if not candidate or _HR_RE.match(candidate) or _MD_HEADING_RE.match(candidate):
            continue
        if _is_non_substantive_summary_line(candidate):
            continue
        return candidate
    return ""


def _parse_topic_file(path: Path) -> dict[str, Any]:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return {}
    slug = path.stem
    lines = content.splitlines()
    raw_aliases: list[str] = []
    raw_supersedes: list[str] = []
    explicit_summary = ""
    summary_block_lines: list[str] = []
    remaining = lines

    if len(lines) >= 3 and lines[0].strip() == "---":
        end_idx = next(
            (i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")),
            -1,
        )
        if end_idx > 0:
            current_key: str | None = None
            for line in lines[1:end_idx]:
                s = line.strip()
                if not s or (s.startswith("#") and not (current_key == "summary" and line[:1].isspace())):
                    continue
                if not line[:1].isspace():
                    km = _YAML_KEY_RE.match(line)
                    if km:
                        key = km.group(1).lower()
                        val = km.group(2).strip()
                        if key in ("aliases", "alias"):
                            if val:
                                raw_aliases.extend(_split_metadata_values(val, is_slug_list=False))
                                current_key = None
                            else:
                                current_key = "aliases"
                        elif key == "supersedes":
                            if val:
                                raw_supersedes.extend(_split_metadata_values(val, is_slug_list=True))
                                current_key = None
                            else:
                                current_key = "supersedes"
                        elif key == "summary":
                            summary_block_lines.clear()
                            val = _strip_yaml_inline_comment(val)
                            if val and val not in _YAML_BLOCK_SCALARS:
                                explicit_summary = _unquote(val)
                                current_key = None
                            else:
                                explicit_summary = ""
                                current_key = "summary"
                        else:
                            current_key = None
                        continue
                if current_key == "summary" and line[:1].isspace():
                    summary_block_lines.append(s)
                    continue
                im = _YAML_ITEM_RE.match(line) if current_key else None
                if im:
                    item_raw = im.group(1).strip()
                    if current_key == "aliases":
                        val = _unquote(item_raw)
                        if val:
                            raw_aliases.append(val)
                    else:
                        raw_supersedes.extend(_split_metadata_values(item_raw, is_slug_list=True))
                    continue
                current_key = None
            if not explicit_summary and summary_block_lines:
                explicit_summary = " ".join(summary_block_lines)
            remaining = lines[end_idx + 1:]

    title = slug
    in_header = True
    plain_list_key: str | None = None
    body_lines: list[str] = []
    for line in remaining:
        if not in_header:
            body_lines.append(line)
            continue
        s = line.strip()
        if not s:
            plain_list_key = None
            continue
        if _MD_HEADING_RE.match(s):
            plain_list_key = None
            if title == slug:
                title = s.lstrip("#").strip() or slug
            body_lines.append(line)
            continue
        mm = _PLAIN_META_RE.match(s)
        if mm:
            raw_key = mm.group(1).lower()
            val = mm.group(2).strip()
            if raw_key == "summary":
                unquoted = _unquote(val)
                if unquoted and not explicit_summary:
                    explicit_summary = unquoted
                plain_list_key = None
            else:
                key = "supersedes" if raw_key == "supersedes" else "aliases"
                if val:
                    target = raw_supersedes if key == "supersedes" else raw_aliases
                    target.extend(_split_metadata_values(val, is_slug_list=(key == "supersedes")))
                    plain_list_key = None
                else:
                    plain_list_key = key
            continue
        im = _YAML_ITEM_RE.match(line) if plain_list_key else None
        if im:
            item_raw = im.group(1).strip()
            if plain_list_key == "aliases":
                val = _unquote(item_raw)
                if val:
                    raw_aliases.append(val)
            else:
                raw_supersedes.extend(_split_metadata_values(item_raw, is_slug_list=True))
            continue
        in_header = False
        plain_list_key = None
        body_lines.append(line)

    aliases = _dedupe_strings(raw_aliases)
    supersedes = _dedupe_strings(raw_supersedes, exclude=slug)
    superseded_set = set(supersedes)
    body_text = "\n".join(body_lines)
    summary = explicit_summary or _extract_body_summary(body_lines)
    links: list[str] = []
    seen_links: set[str] = set()
    link_source = f"{explicit_summary}\n{body_text}" if explicit_summary else body_text
    for target in _WIKILINK_RE.findall(link_source):
        if target != slug and target not in superseded_set and target not in seen_links:
            seen_links.add(target)
            links.append(target)
    return {
        "slug": slug,
        "title": title,
        "summary": _clip_line(summary or title, 150),
        "body": body_text[:4000],
        "links": links,
        "aliases": aliases,
        "supersedes": supersedes,
    }


def _scan_map_entries(map_path: Path) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if not map_path.is_file():
        return entries
    try:
        text = map_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        slugs = _WIKILINK_RE.findall(s)
        if not slugs:
            continue
        primary = slugs[0]
        others = [lk for lk in slugs[1:] if lk != primary]
        entry = entries.setdefault(
            primary,
            {
                "slug": primary,
                "title": primary,
                "summary": _clip_line(s.lstrip("-* "), 150),
                "body": s,
                "links": [],
                "aliases": [],
                "supersedes": [],
            },
        )
        for lk in others:
            if lk not in entry["links"]:
                entry["links"].append(lk)
    return entries


def _char_ngrams(text: str) -> set[str]:
    """Return character bigrams and trigrams over NFKC-lowercased stripped text for fuzzy fallback recall."""
    compact = re.sub(r"[\s.,!?;:~`'\"()\[\]{}<>/\\|@#$%^&*+=_\-。，！？；：～、（）【】《》“”‘’]+", "", _norm(text))
    if len(compact) < 2:
        return set()
    grams: set[str] = set()
    for i in range(len(compact) - 1):
        grams.add(compact[i:i + 2])
    for i in range(len(compact) - 2):
        grams.add(compact[i:i + 3])
    return grams


def _jaccard_overlap(q_grams: set[str], doc_grams: set[str]) -> tuple[float, int]:
    if not q_grams or not doc_grams:
        return 0.0, 0
    inter = len(q_grams & doc_grams)
    if inter == 0:
        return 0.0, 0
    return inter / len(q_grams | doc_grams), inter


def _build_superseded_by(topics_map: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    lower_to_slug = {s.lower(): s for s in topics_map}
    raw: dict[str, list[str]] = {}
    for slug, info in topics_map.items():
        for old in info.get("supersedes") or ():
            target = old if old in topics_map else lower_to_slug.get(old.lower(), "")
            if not target or target == slug:
                continue
            bucket = raw.setdefault(target, [])
            if slug not in bucket:
                bucket.append(slug)
    for repls in raw.values():
        # Prefer active (non-superseded) replacements first when ranking or formatting.
        repls.sort(key=lambda repl: (1 if repl in raw else 0, repl))
    return raw


def _active_replacements(slug: str, superseded_by: dict[str, list[str]]) -> list[str]:
    if slug not in superseded_by:
        return []
    seen: set[str] = {slug}
    queue = list(superseded_by[slug])
    active: list[str] = []
    while queue:
        cur = queue.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        nxt = superseded_by.get(cur)
        if nxt:
            queue.extend(nxt)
        else:
            active.append(cur)
    return sorted(active) if active else list(superseded_by[slug])


def _format_topic_tag(slug: str, superseded_by: dict[str, list[str]]) -> str:
    repls = _active_replacements(slug, superseded_by)
    return f"[[{slug}]] (superseded by [[{repls[0]}]])" if repls else f"[[{slug}]]"


def _alias_in_query(alias: str, query_norm: str) -> bool:
    a = _norm(alias).strip()
    if len(a) < 2 or not query_norm:
        return False
    if _ASCII_WORD_RE.match(a):
        return re.search(rf"(?<![a-z0-9_]){re.escape(a)}(?![a-z0-9_])", query_norm) is not None
    return a in query_norm


def _spread_activation(
    topics_map: dict[str, dict[str, Any]],
    seed_scores: dict[str, float],
    superseded_by: dict[str, list[str]],
    *,
    max_hops: int = PPR_MAX_HOPS,
    iterations: int = PPR_ITERATIONS,
    alpha: float = PPR_ALPHA,
) -> list[tuple[float, str]]:
    """Bidirectional 2-hop damped spreading activation (lightweight PPR) over topics."""
    adj: dict[str, dict[str, float]] = {}
    for u, info in topics_map.items():
        for v in info.get("links") or ():
            if v not in topics_map or v == u:
                continue
            fwd = adj.setdefault(u, {})
            fwd[v] = max(fwd.get(v, 0.0), FORWARD_EDGE_WEIGHT)
            rev = adj.setdefault(v, {})
            rev[u] = max(rev.get(u, 0.0), REVERSE_EDGE_WEIGHT)

    positive_seeds = {s: float(w) for s, w in seed_scores.items() if s in topics_map and w > 0.0}
    if not positive_seeds:
        return []
    total_seed = sum(positive_seeds.values())
    norm_seeds = {s: w / total_seed for s, w in positive_seeds.items()}

    # Restrict diffusion strictly to nodes within max_hops to prevent distant noise leaking in.
    dist: dict[str, int] = {s: 0 for s in norm_seeds}
    frontier = list(norm_seeds)
    for depth in range(1, max_hops + 1):
        next_frontier: list[str] = []
        for u in frontier:
            for v in adj.get(u, ()):
                if v not in dist:
                    dist[v] = depth
                    next_frontier.append(v)
        frontier = next_frontier
        if not frontier:
            break

    subgraph = set(dist)
    total_out = {u: sum(adj.get(u, {}).values()) for u in subgraph}
    sub_adj = {u: [(v, w) for v, w in adj.get(u, {}).items() if v in subgraph] for u in subgraph}

    rank = {u: norm_seeds.get(u, 0.0) for u in subgraph}
    for _ in range(iterations):
        nxt = {u: alpha * norm_seeds.get(u, 0.0) for u in subgraph}
        for u, r_u in rank.items():
            if r_u <= 0.0:
                continue
            out_w = total_out[u]
            edges = sub_adj[u]
            if out_w <= 0.0 or not edges:
                continue
            share = (1.0 - alpha) * r_u / out_w
            for v, w in edges:
                nxt[v] += share * w
        rank = nxt

    out: list[tuple[float, str]] = []
    for u in subgraph:
        if u in norm_seeds:
            continue
        score = rank[u] * (SUPERSEDED_DAMPING if u in superseded_by else 1.0)
        if score > 0.0:
            out.append((score, u))
    out.sort(key=lambda item: (-item[0], item[1]))
    return out


def _extract_expansion_tokens(
    active_infos: list[dict[str, Any]],
    base_tokens: list[str],
    *,
    limit: int = MAX_EXPANSION_TOKENS,
) -> list[str]:
    base_set = set(base_tokens)
    seen: set[str] = set()
    out: list[str] = []

    def _collect(text: str) -> None:
        if len(out) >= limit or not text:
            return
        for tok in _tokenize_text(text, max_tokens=limit):
            if tok not in base_set and tok not in seen:
                seen.add(tok)
                out.append(tok)
                if len(out) >= limit:
                    return

    for info in active_infos:
        for alias in info.get("aliases") or ():
            _collect(alias)
    for info in active_infos:
        _collect(str(info.get("title") or ""))
    return out


_TOPIC_CACHE_LOCK = threading.RLock()
_TOPIC_GRAPH_CACHE: dict[tuple[Any, ...], tuple[dict[str, dict[str, Any]], dict[str, list[str]]]] = {}
_TOPIC_CACHE_MAX = 32


def _compile_token_matchers(tokens: list[str]) -> list[tuple[str, re.Pattern[str] | None]]:
    out: list[tuple[str, re.Pattern[str] | None]] = []
    for tok in tokens:
        if tok and tok.isascii():
            out.append((tok, re.compile(rf"\b{re.escape(tok)}\b", re.ASCII)))
        else:
            out.append((tok, None))
    return out


def _matched_tokens(matchers: list[tuple[str, re.Pattern[str] | None]], haystack: str) -> list[str]:
    return [tok for tok, pat in matchers if (pat.search(haystack) is not None if pat is not None else tok in haystack)]


def _load_topic_graph(home_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    map_path = home_root / "MAP.md"
    topics_dir = home_root / "topics"
    try:
        map_st = map_path.stat()
        map_sig: tuple[int, int] | None = (map_st.st_mtime_ns, map_st.st_size)
    except OSError:
        map_sig = None
    topic_files: list[Path] = []
    topics_sig_items: list[tuple[str, int, int]] = []
    if topics_dir.is_dir():
        for path in sorted(topics_dir.glob("*.md")):
            if path.name.startswith("."):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            topic_files.append(path)
            topics_sig_items.append((path.name, st.st_mtime_ns, st.st_size))
    cache_key = (str(home_root.resolve()), map_sig, tuple(topics_sig_items))
    with _TOPIC_CACHE_LOCK:
        cached = _TOPIC_GRAPH_CACHE.get(cache_key)
        if cached is not None:
            return cached

    topics_map: dict[str, dict[str, Any]] = {}
    map_entries = _scan_map_entries(map_path)
    for path in topic_files:
        parsed = _parse_topic_file(path)
        if parsed:
            topics_map[parsed["slug"]] = parsed
    # Fill summaries/links for slugs referenced only in MAP.md.
    for slug, m_entry in map_entries.items():
        if slug not in topics_map:
            topics_map[slug] = m_entry
        else:
            superseded_set = set(topics_map[slug]["supersedes"])
            for lk in m_entry["links"]:
                if lk != slug and lk not in superseded_set and lk not in topics_map[slug]["links"]:
                    topics_map[slug]["links"].append(lk)
    superseded_by = _build_superseded_by(topics_map) if topics_map else {}
    value = (topics_map, superseded_by)
    with _TOPIC_CACHE_LOCK:
        if len(_TOPIC_GRAPH_CACHE) >= _TOPIC_CACHE_MAX:
            _TOPIC_GRAPH_CACHE.clear()
        _TOPIC_GRAPH_CACHE[cache_key] = value
    return value


def _recall_topics(home_root: Path, tokens: list[str], *, query: str = "") -> tuple[list[str], list[str]]:
    """Read-only topic recall with aliases, supersedes damping, and bidirectional 2-hop PPR."""
    topics_map, superseded_by = _load_topic_graph(home_root)
    if not topics_map:
        return [], []

    matchers = _compile_token_matchers(tokens)
    query_norm = _norm(strip_recalled_memory(query)) if query else ""
    raw_scores: dict[str, float] = {}
    for slug, info in topics_map.items():
        aliases_text = " ".join(info["aliases"])
        header_norm = _norm(f"{slug} {info['title']} {aliases_text}")
        body_norm = _norm(f"{info['summary']}\n{info['body']}")
        header_hits = _matched_tokens(matchers, header_norm)
        body_hits = _matched_tokens(matchers, body_norm)
        exact_aliases = [a for a in info["aliases"] if _alias_in_query(a, query_norm)]
        if not body_hits and not header_hits and not exact_aliases:
            continue
        unique_hits = set(header_hits) | set(body_hits)
        has_digit_hit = any(ch.isdigit() for t in unique_hits for ch in t)
        if not exact_aliases and len(tokens) >= 4 and len(unique_hits) < 2 and not has_digit_hit:
            continue
        raw_scores[slug] = len(header_hits) * 2.0 + len(body_hits) + len(exact_aliases) * 2.0

    if len(raw_scores) < MAX_TOPIC_MATCHES and query:
        q_grams = _char_ngrams(strip_recalled_memory(query))
        if len(q_grams) >= 2:
            fuzzy: list[tuple[float, str]] = []
            for slug, info in topics_map.items():
                if slug in raw_scores:
                    continue
                aliases_text = " ".join(info["aliases"])
                summary_prefix = "" if info["summary"] in info["body"][:600] else f"{info['summary']} "
                candidates = [
                    f"{slug} {info['title']} {aliases_text} {summary_prefix}{info['body'][:600]}",
                    f"{slug} {info['title']}",
                    *info["aliases"],
                ]
                best_jac = 0.0
                for cand in candidates:
                    jac, inter = _jaccard_overlap(q_grams, _char_ngrams(cand))
                    if jac >= 0.08 and inter >= 2 and jac > best_jac:
                        best_jac = jac
                if best_jac > 0.0:
                    fuzzy.append((best_jac, slug))
            fuzzy.sort(key=lambda item: (-item[0], item[1]))
            for jac, slug in fuzzy[: MAX_TOPIC_MATCHES - len(raw_scores)]:
                raw_scores[slug] = jac

    if not raw_scores:
        return [], []

    # Damp superseded hits and redirect part of their score to active replacements.
    effective_scores: dict[str, float] = {}
    for slug, raw in raw_scores.items():
        if slug in superseded_by:
            effective_scores[slug] = effective_scores.get(slug, 0.0) + raw * SUPERSEDED_DAMPING
            for repl in _active_replacements(slug, superseded_by):
                if repl in topics_map:
                    effective_scores[repl] = effective_scores.get(repl, 0.0) + raw * SUPERSEDE_REDIRECT_WEIGHT
        else:
            effective_scores[slug] = effective_scores.get(slug, 0.0) + raw

    ranked_direct = sorted(
        ((score, slug) for slug, score in effective_scores.items() if score > 0.0),
        key=lambda item: (-item[0], 1 if item[1] in superseded_by else 0, item[1]),
    )
    direct_items = ranked_direct[:MAX_TOPIC_MATCHES]
    seed_scores = {slug: score for score, slug in direct_items}
    associated = _spread_activation(topics_map, seed_scores, superseded_by)[:MAX_ASSOCIATED_TOPICS]

    lines: list[str] = []
    for _score, slug in direct_items:
        lines.append(f"- Topic {_format_topic_tag(slug, superseded_by)} — {topics_map[slug]['summary']}")
    for _score, slug in associated:
        lines.append(f"  -> linked {_format_topic_tag(slug, superseded_by)} — {topics_map[slug]['summary']}")

    active_infos = [topics_map[slug] for _sc, slug in direct_items if slug not in superseded_by]
    expansion_tokens = _extract_expansion_tokens(active_infos, tokens)
    return lines, expansion_tokens


def _fts_or_expr(query_tokens: list[str]) -> str:
    cleaned = [str(t).strip() for t in query_tokens if str(t).strip()]
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in cleaned)


def _recall_episodes(
    db_path: Path,
    query: str,
    tokens: list[str],
    *,
    expansion_tokens: list[str] | None = None,
    session_id: str | None,
    max_items: int,
    exclude_recent: int,
    active_turns: int | None,
    now_ts: float,
) -> list[str]:
    if not db_path.is_file():
        return []
    exp_tokens = [t for t in (expansion_tokens or []) if t and t not in set(tokens)]
    excluded_ids: set[int] = set()
    candidates_by_id: dict[int, dict[str, Any]] = {}
    fuzzy_pool: list[dict[str, Any]] = []
    search_sql = (
        "SELECT e.id, e.timestamp, e.user_text, e.assistant_text, e.tool_summary, "
        "bm25(episodes_fts, 2.0, 1.5, 1.0) AS score "
        "FROM episodes_fts "
        "JOIN episodes e ON e.id = episodes_fts.rowid "
        "WHERE episodes_fts MATCH ? "
        "ORDER BY score ASC, e.timestamp DESC "
        "LIMIT ?"
    )
    search_limit = max(max_items * 6, 18)
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    # Open a single strictly read-only connection (zero RW handles, zero DDL, no unused snippet building).
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            if session_id:
                eff_excl = exclude_recent if active_turns is None else min(exclude_recent, max(0, int(active_turns)))
                if eff_excl > 0:
                    excl_rows = conn.execute(
                        "SELECT id FROM episodes WHERE (session_id = ? OR session_id LIKE ?) "
                        "ORDER BY timestamp DESC, id DESC LIMIT ?",
                        (str(session_id), f"{session_id}%", eff_excl),
                    ).fetchall()
                    excluded_ids = {int(r["id"]) for r in excl_rows}
            direct_expr = _fts_or_expr(tokens)
            if direct_expr:
                for row in conn.execute(search_sql, (direct_expr, search_limit)).fetchall():
                    candidates_by_id[int(row["id"])] = dict(row)
            if exp_tokens:
                exp_expr = _fts_or_expr(exp_tokens)
                if exp_expr:
                    for row in conn.execute(search_sql, (exp_expr, search_limit)).fetchall():
                        candidates_by_id.setdefault(int(row["id"]), dict(row))
            if len(candidates_by_id) < max_items + len(excluded_ids):
                rows = conn.execute(
                    "SELECT id, timestamp, user_text, assistant_text, tool_summary "
                    "FROM episodes ORDER BY timestamp DESC, id DESC LIMIT 40"
                ).fetchall()
                fuzzy_pool = [dict(r) for r in rows]
    except Exception:  # noqa: BLE001  (recall must never break a live turn)
        return []

    direct_matchers = _compile_token_matchers(tokens)
    exp_matchers = _compile_token_matchers(exp_tokens) if exp_tokens else []
    ranked: list[tuple[int, float, dict[str, Any]]] = []
    for rid, row in candidates_by_id.items():
        if rid in excluded_ids:
            continue
        haystack = _norm(f"{row.get('user_text', '')}\n{row.get('assistant_text', '')}\n{row.get('tool_summary', '')}")
        direct_hits = _matched_tokens(direct_matchers, haystack)
        exp_hits = _matched_tokens(exp_matchers, haystack) if exp_matchers else []

        direct_qual = bool(direct_hits)
        if direct_qual:
            has_digit_hit = any(ch.isdigit() for t in direct_hits for ch in t)
            if len(tokens) >= 4 and len(direct_hits) < 2 and not has_digit_hit:
                direct_qual = False
            elif len(tokens) >= 2 and (len(direct_hits) / len(tokens)) < 0.25 and len(direct_hits) < 2:
                direct_qual = False
            elif len(tokens) == 1 and len(tokens[0]) < 2:
                direct_qual = False

        exp_qual = bool(exp_hits) and (
            len(exp_hits) >= 2
            or any(ch.isdigit() for t in exp_hits for ch in t)
            or len(exp_tokens) <= 2
            or any(len(t) >= 4 and t.isascii() for t in exp_hits)
        )
        if not direct_qual and not exp_qual:
            continue

        if direct_qual:
            overlap = len(direct_hits) / max(1, len(tokens))
            tier = 1
        else:
            overlap = len(exp_hits) / max(1, len(exp_tokens))
            tier = 0
        bm25_mag = max(0.0, -float(row.get("score") or 0.0))
        bm25_norm = bm25_mag / (1.0 + bm25_mag)
        age_days = max(0.0, (now_ts - float(row.get("timestamp") or now_ts)) / 86400.0)
        recency = 1.0 / (1.0 + age_days / 14.0)
        combined = overlap * 0.65 + bm25_norm * 0.20 + recency * 0.15
        ranked.append((tier, combined, row))

    ranked.sort(key=lambda item: (-item[0], -item[1], -float(item[2].get("timestamp") or 0.0)))
    kept_rows: list[dict[str, Any]] = [row for _tier, _score, row in ranked[:max_items]]

    if len(kept_rows) < max_items:
        q_grams = _char_ngrams(strip_recalled_memory(query))
        if len(q_grams) >= 2:
            seen_ids = set(excluded_ids) | {int(r["id"]) for r in kept_rows}
            recent_rows = fuzzy_pool
            if not recent_rows:
                try:
                    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
                        conn.row_factory = sqlite3.Row
                        recent_rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT id, timestamp, user_text, assistant_text, tool_summary "
                                "FROM episodes ORDER BY timestamp DESC, id DESC LIMIT 40"
                            ).fetchall()
                        ]
                except Exception:  # noqa: BLE001
                    recent_rows = []
            fuzzy: list[tuple[float, dict[str, Any]]] = []
            for row in recent_rows:
                rid = int(row["id"])
                if rid in seen_ids:
                    continue
                hay = f"{row.get('user_text', '')}\n{row.get('assistant_text', '')}"
                jac, inter = _jaccard_overlap(q_grams, _char_ngrams(hay))
                if jac >= 0.08 and inter >= 2:
                    fuzzy.append((jac, row))
            fuzzy.sort(key=lambda item: (-item[0], -float(item[1].get("timestamp") or 0.0)))
            kept_rows.extend(row for _sc, row in fuzzy[: max_items - len(kept_rows)])

    if not kept_rows:
        return []
    lines: list[str] = []
    for row in kept_rows:
        ts_val = row.get("timestamp")
        date_tag = episodes._format_ts(float(ts_val))[:10] if ts_val is not None else "past"
        u_snip = _clip_line(row.get("user_text") or "", 140)
        a_snip = _clip_line(row.get("assistant_text") or "", 160)
        parts: list[str] = []
        if u_snip:
            parts.append(f"U: {u_snip}")
        if a_snip:
            parts.append(f"A: {a_snip}")
        lines.append(f"- [ep#{row['id']} {date_tag}] " + " | ".join(parts))
    return lines


def build_recall_context(
    query: str,
    *,
    session_id: str | None = None,
    db_path: Path | None = None,
    home_root: Path | None = None,
    max_items: int | None = None,
    max_chars: int | None = None,
    exclude_recent_turns: int | None = None,
    active_turns: int | None = None,
    now_ts: float | None = None,
    consume_mention: bool = False,
) -> str:
    """Return a compact <recalled-memory>...</recalled-memory> block or '' when nothing relevant matches."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    cfg = load_recall_config(root)
    if not cfg.enabled:
        return ""
    tokens = extract_query_tokens(query)
    if not tokens:
        return ""

    target_db = Path(db_path).expanduser() if db_path is not None else (root / "episodes.sqlite")
    limit_items = cfg.max_items if max_items is None else max(1, int(max_items))
    limit_chars = cfg.max_chars if max_chars is None else max(120, int(max_chars))
    excl = cfg.exclude_recent_turns if exclude_recent_turns is None else max(0, int(exclude_recent_turns))
    ts = time.time() if now_ts is None else float(now_ts)

    mention_lines: list[str] = []
    if consume_mention:
        mention = assistant_home.consume_next_mention(home_root=root, now_ts=ts)
        if mention and str(mention.get("text") or "").strip():
            mention_lines.append(f"- [顺口提] {_clip_line(str(mention['text']), 220)}")

    topic_lines, expansion_tokens = _recall_topics(root, tokens, query=query)
    episode_lines = _recall_episodes(
        target_db,
        query,
        tokens,
        expansion_tokens=expansion_tokens,
        session_id=session_id,
        max_items=limit_items,
        exclude_recent=excl,
        active_turns=active_turns,
        now_ts=ts,
    )
    candidate_lines = mention_lines + topic_lines + episode_lines
    if not candidate_lines:
        return ""

    header = f"{RECALL_OPEN}\nRelevant prior notes and episodes (background reference only):"
    footer = f"\n{RECALL_CLOSE}"
    budget = limit_chars - len(header) - len(footer)
    if budget <= 0:
        return ""

    kept: list[str] = []
    used = 0
    for line in candidate_lines:
        need = len(line) + 1
        if used + need > budget:
            if not kept:
                kept.append(_clip_line(line, max(1, budget - 1)))
            break
        kept.append(line)
        used += need
    if not kept:
        return ""
    return header + "\n" + "\n".join(kept) + footer
