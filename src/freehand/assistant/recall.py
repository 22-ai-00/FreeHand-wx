"""Prompt-cache-safe automatic per-turn recall over episodes.sqlite and 1-hop [[linked]] topics.

Zero new databases: reads the existing FTS5 episode store and Git-versioned MAP.md / topics/*.md strictly
read-only, injects <recalled-memory>...</recalled-memory> only into the incoming user turn so prior
provider prompt-cache prefixes stay intact, and strips recalled blocks before persisting episodes.
"""
from __future__ import annotations

import dataclasses
import os
import re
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
MAX_LINKED_PER_TOPIC = 2
MAX_QUERY_TOKENS = 12

_LEADING_RECALL_RE = re.compile(r"^\s*<recalled-memory>.*?</recalled-memory>\s*", re.DOTALL)
_WIKILINK_RE = re.compile(r"\[\[([a-zA-Z0-9_\u4e00-\u9fff-]+)(?:\|[^\]]+)?\]\]")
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

    seen: set[str] = set()
    tokens: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in seen and len(tokens) < MAX_QUERY_TOKENS:
            seen.add(tok)
            tokens.append(tok)

    for match in _RUN_RE.finditer(norm_full):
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


def _clip_line(text: str, limit: int = 160) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _parse_topic_file(path: Path) -> dict[str, Any]:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    slug = path.stem
    title = slug
    summary = ""
    for line in content.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#") and title == slug:
            title = s.lstrip("#").strip() or slug
            continue
        if not s.startswith("#"):
            summary = s
            break
    links: list[str] = []
    seen_links: set[str] = set()
    for target in _WIKILINK_RE.findall(content):
        if target != slug and target not in seen_links:
            seen_links.add(target)
            links.append(target)
    return {
        "slug": slug,
        "title": title,
        "summary": _clip_line(summary or title, 150),
        "body": content[:4000],
        "links": links,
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
            {"slug": primary, "title": primary, "summary": _clip_line(s.lstrip("-* "), 150), "body": s, "links": []},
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


def _recall_topics(home_root: Path, tokens: list[str], *, query: str = "") -> list[str]:
    """Read-only topic + 1-hop [[link]] associative recall across topics/*.md and MAP.md."""
    topics_map: dict[str, dict[str, Any]] = {}
    map_entries = _scan_map_entries(home_root / "MAP.md")
    topics_dir = home_root / "topics"
    if topics_dir.is_dir():
        for path in sorted(topics_dir.glob("*.md")):
            if path.name.startswith("."):
                continue
            parsed = _parse_topic_file(path)
            if parsed:
                topics_map[parsed["slug"]] = parsed
    # Fill summaries/links for slugs referenced only in MAP.md.
    for slug, m_entry in map_entries.items():
        if slug not in topics_map:
            topics_map[slug] = m_entry
        else:
            for lk in m_entry["links"]:
                if lk != slug and lk not in topics_map[slug]["links"]:
                    topics_map[slug]["links"].append(lk)
    if not topics_map:
        return []

    scored: list[tuple[float, str, dict[str, Any]]] = []
    matched_slugs: set[str] = set()
    for slug, info in topics_map.items():
        header_norm = _norm(f"{slug} {info['title']}")
        body_norm = _norm(info["body"])
        header_hits = [t for t in tokens if t in header_norm]
        body_hits = [t for t in tokens if t in body_norm]
        if not body_hits and not header_hits:
            continue
        unique_hits = set(header_hits) | set(body_hits)
        if len(tokens) >= 4 and len(unique_hits) < 2 and not any(ch.isdigit() for t in unique_hits for ch in t):
            continue
        score = len(header_hits) * 2.0 + len(body_hits)
        scored.append((score, slug, info))
        matched_slugs.add(slug)

    if len(scored) < MAX_TOPIC_MATCHES and query:
        q_grams = _char_ngrams(strip_recalled_memory(query))
        if len(q_grams) >= 2:
            fuzzy: list[tuple[float, str, dict[str, Any]]] = []
            for slug, info in topics_map.items():
                if slug in matched_slugs:
                    continue
                d_grams = _char_ngrams(f"{slug} {info['title']} {info['body'][:600]}")
                jac, inter = _jaccard_overlap(q_grams, d_grams)
                if jac >= 0.08 and inter >= 2:
                    fuzzy.append((jac, slug, info))
            fuzzy.sort(key=lambda item: (-item[0], item[1]))
            scored.extend(fuzzy[: MAX_TOPIC_MATCHES - len(scored)])

    if not scored:
        return []

    scored.sort(key=lambda item: (-item[0], item[1]))
    lines: list[str] = []
    emitted: set[str] = set()
    for _score, slug, info in scored[:MAX_TOPIC_MATCHES]:
        if slug in emitted:
            continue
        emitted.add(slug)
        lines.append(f"- Topic [[{slug}]] — {info['summary']}")
        linked_count = 0
        for target in info["links"]:
            if linked_count >= MAX_LINKED_PER_TOPIC:
                break
            if target in emitted:
                continue
            linked = topics_map.get(target)
            if linked is not None:
                emitted.add(target)
                lines.append(f"  -> linked [[{target}]] — {linked['summary']}")
                linked_count += 1
    return lines


def _recall_episodes(
    db_path: Path,
    query: str,
    tokens: list[str],
    *,
    session_id: str | None,
    max_items: int,
    exclude_recent: int,
    active_turns: int | None,
    now_ts: float,
) -> list[str]:
    if not db_path.is_file():
        return []
    try:
        store = episodes.EpisodeStore(db_path)
        excluded_ids: set[int] = set()
        if session_id:
            eff_excl = exclude_recent if active_turns is None else min(exclude_recent, max(0, int(active_turns)))
            if eff_excl > 0:
                excluded_ids = {int(r["id"]) for r in store.recent(limit=eff_excl, session_id=session_id)}
        candidates = store.search(
            query,
            limit=max(max_items * 6, 18),
            match_any=True,
            query_tokens=tokens,
        )
    except Exception:  # noqa: BLE001  (recall must never break a live turn)
        return []

    ranked: list[tuple[float, dict[str, Any]]] = []
    for row in candidates:
        if int(row["id"]) in excluded_ids:
            continue
        haystack = _norm(f"{row.get('user_text', '')}\n{row.get('assistant_text', '')}\n{row.get('tool_summary', '')}")
        hits = [t for t in tokens if t in haystack]
        if not hits:
            continue
        has_digit_hit = any(ch.isdigit() for t in hits for ch in t)
        if len(tokens) >= 4 and len(hits) < 2 and not has_digit_hit:
            continue
        if len(tokens) >= 2 and (len(hits) / len(tokens)) < 0.25 and len(hits) < 2:
            continue
        if len(tokens) == 1 and len(tokens[0]) < 2:
            continue
        overlap = len(hits) / max(1, len(tokens))
        bm25_mag = max(0.0, -float(row.get("score") or 0.0))
        bm25_norm = bm25_mag / (1.0 + bm25_mag)
        age_days = max(0.0, (now_ts - float(row.get("timestamp") or now_ts)) / 86400.0)
        recency = 1.0 / (1.0 + age_days / 14.0)
        combined = overlap * 0.65 + bm25_norm * 0.20 + recency * 0.15
        ranked.append((combined, row))

    ranked.sort(key=lambda item: (-item[0], -float(item[1].get("timestamp") or 0.0)))
    kept_rows: list[dict[str, Any]] = [row for _score, row in ranked[:max_items]]

    if len(kept_rows) < max_items:
        q_grams = _char_ngrams(strip_recalled_memory(query))
        if len(q_grams) >= 2:
            seen_ids = set(excluded_ids) | {int(r["id"]) for r in kept_rows}
            try:
                recent_rows = store.recent(limit=40)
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
        date_tag = str(row.get("iso_time") or "")[:10] or "past"
        u_snip = _clip_line(row.get("user_text") or "", 140)
        a_snip = _clip_line(row.get("assistant_text") or "", 160)
        parts: list[str] = []
        if u_snip:
            parts.append(f"U: {u_snip}")
        if a_snip:
            parts.append(f"A: {a_snip}")
        if not parts and row.get("snippet"):
            parts.append(_clip_line(row["snippet"], 180))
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

    topic_lines = _recall_topics(root, tokens, query=query)
    episode_lines = _recall_episodes(
        target_db,
        query,
        tokens,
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
                kept.append(_clip_line(line, max(20, budget - 1)))
            break
        kept.append(line)
        used += need
    if not kept:
        return ""
    return header + "\n" + "\n".join(kept) + footer
