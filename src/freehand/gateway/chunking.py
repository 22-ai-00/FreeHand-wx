"""Code-fence-aware Markdown chunking so long replies stay within platform limits."""
from __future__ import annotations

import re

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


def _update_fence(line: str, state: tuple[str, int, str] | None) -> tuple[str, int, str] | None:
    match = _FENCE_RE.match(line)
    if not match:
        return state
    marker, info = match.group(1), match.group(2)
    char, length = marker[0], len(marker)
    if state is None:
        return (char, length, info.strip())
    if char == state[0] and length >= state[1] and not info.strip():
        return None
    return state


def _split_oversized(line: str, limit: int) -> list[str]:
    parts: list[str] = []
    remaining = line
    while len(remaining) > limit:
        cut = remaining.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        piece = remaining[:cut]
        parts.append(piece)
        remaining = remaining[cut:].lstrip(" ") if cut < len(remaining) and remaining[cut] == " " else remaining[cut:]
    if remaining:
        parts.append(remaining)
    return parts


def chunk_markdown(text: str, limit: int = 3800) -> list[str]:
    """Split *text* into chunks each of length <= *limit*, preserving fenced code blocks across splits."""
    if limit < 32:
        raise ValueError("limit must be at least 32 characters")
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    lines = text.split("\n")
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    fence: tuple[str, int, str] | None = None

    def closing_fence(state: tuple[str, int, str] | None) -> str:
        return (state[0] * state[1]) if state else ""

    def opening_fence(state: tuple[str, int, str] | None) -> str:
        if not state:
            return ""
        return f"{state[0] * state[1]}{state[2]}"

    def flush(reopen_state: tuple[str, int, str] | None) -> None:
        nonlocal buf, buf_len
        if not buf:
            return
        body = "\n".join(buf)
        if reopen_state is not None:
            close_line = closing_fence(reopen_state)
            body = f"{body}\n{close_line}"
        chunks.append(body)
        if reopen_state is not None:
            open_line = opening_fence(reopen_state)
            buf = [open_line]
            buf_len = len(open_line)
        else:
            buf = []
            buf_len = 0

    for raw_line in lines:
        reserve_close = (len(closing_fence(fence)) + 1) if fence else 0
        line_parts = [raw_line]
        # Account for reopening fence if a single line inside a code block must be split.
        effective_max = max(1, limit - reserve_close)
        if len(raw_line) > effective_max:
            if buf:
                flush(fence)
                reserve_close = (len(closing_fence(fence)) + 1) if fence else 0
                effective_max = max(1, limit - reserve_close)
                if buf:
                    effective_max = max(1, limit - buf_len - 1 - reserve_close)
            line_parts = _split_oversized(raw_line, effective_max)

        for idx, part in enumerate(line_parts):
            next_fence = _update_fence(part, fence) if idx == len(line_parts) - 1 else fence
            next_reserve = (len(closing_fence(next_fence)) + 1) if next_fence else 0
            add_len = len(part) if not buf else (buf_len + 1 + len(part))
            if buf and add_len + next_reserve > limit:
                flush(fence)
                # After reopening a fence, re-check if part still fits; if not, split cleanly.
                open_reserve = (buf_len + 1) if buf else 0
                room = max(1, limit - open_reserve - next_reserve)
                if len(part) > room:
                    for sub in _split_oversized(part, room):
                        if buf and buf_len + 1 + len(sub) + next_reserve > limit:
                            flush(fence)
                        buf.append(sub)
                        buf_len = len(sub) if len(buf) == 1 else buf_len + 1 + len(sub)
                    fence = next_fence
                    continue
                add_len = len(part) if not buf else (buf_len + 1 + len(part))
            buf.append(part)
            buf_len = add_len
            fence = next_fence

    flush(None)
    return chunks
