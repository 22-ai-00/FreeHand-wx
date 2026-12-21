"""Code-fence-aware Markdown chunking so long replies stay within platform limits."""
from __future__ import annotations

import re

_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_SEP_CELL_RE = re.compile(r"^:?-{1,}:?$")
_HEADING_BREAK_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:\s|$)")


def _update_fence(line: str, state: tuple[str, int, str] | None) -> tuple[str, int, str] | None:
    match = _FENCE_RE.match(line)
    if not match:
        return state
    marker, info = match.group(1), match.group(2)
    char, length = marker[0], len(marker)
    if state is None:
        # Per CommonMark, backtick info strings cannot contain backticks (that's an inline code span).
        if char == "`" and "`" in info:
            return None
        return (char, length, info.strip())
    if char == state[0] and length >= state[1] and not info.strip():
        return None
    return state


def split_table_row(line: str) -> list[str] | None:
    """Split a GFM pipe-table row respecting escaped `\\|` pipes, or return None if not a table row."""
    stripped = line.strip()
    if not stripped:
        return None
    cells: list[str] = []
    cur: list[str] = []
    has_pipe = False
    ended_with_pipe = False
    idx = 0
    length = len(stripped)
    while idx < length:
        ch = stripped[idx]
        if ch == "\\" and idx + 1 < length and stripped[idx + 1] == "|":
            cur.append("|")
            ended_with_pipe = False
            idx += 2
            continue
        if ch == "|":
            has_pipe = True
            ended_with_pipe = True
            cells.append("".join(cur))
            cur = []
            idx += 1
            continue
        cur.append(ch)
        ended_with_pipe = False
        idx += 1
    if not has_pipe:
        return None
    cells.append("".join(cur))
    if stripped.startswith("|") and cells and cells[0] == "":
        cells = cells[1:]
    if ended_with_pipe and cells and cells[-1] == "":
        cells = cells[:-1]
    if not cells:
        return None
    return [cell.strip() for cell in cells]


def parse_table_separator(line: str) -> list[str] | None:
    """Parse a GFM table alignment separator row into per-column alignments, or None if invalid."""
    cells = split_table_row(line)
    if not cells:
        return None
    aligns: list[str] = []
    for cell in cells:
        if not _SEP_CELL_RE.match(cell):
            return None
        if cell.startswith(":") and cell.endswith(":") and len(cell) >= 2:
            aligns.append("center")
        elif cell.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def detect_table_end(lines: list[str], start: int) -> tuple[list[str], list[str], int] | None:
    """Detect a GFM pipe table starting at *start*; return `(header, aligns, end_index)` or None."""
    if start + 1 >= len(lines):
        return None
    header = split_table_row(lines[start])
    if not header:
        return None
    aligns = parse_table_separator(lines[start + 1])
    if not aligns or len(header) != len(aligns):
        return None
    end = start + 2
    while end < len(lines):
        cur = lines[end]
        if not cur.strip():
            break
        if _update_fence(cur, None) is not None:
            break
        if _HEADING_BREAK_RE.match(cur):
            break
        if split_table_row(cur) is None:
            break
        end += 1
    return (header, aligns, end)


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

    i = 0
    total_lines = len(lines)
    while i < total_lines:
        if fence is None:
            table = detect_table_end(lines, i)
            if table is not None:
                _, _, end = table
                table_lines = lines[i:end]
                table_text = "\n".join(table_lines)
                if len(table_text) <= limit:
                    if buf and buf_len + 1 + len(table_text) > limit:
                        flush(None)
                    buf_len = len(table_text) if not buf else (buf_len + 1 + len(table_text))
                    buf.extend(table_lines)
                    i = end
                    continue
                header_line, sep_line = table_lines[0], table_lines[1]
                head_block = f"{header_line}\n{sep_line}"
                body_lines = table_lines[2:]
                if len(head_block) < limit:
                    first_row = body_lines[0] if body_lines else ""
                    first_needed = len(head_block)
                    if first_row and len(head_block) + 1 + len(first_row) <= limit:
                        first_needed += 1 + len(first_row)
                    if buf and buf_len + 1 + first_needed > limit:
                        flush(None)
                    buf_len = len(head_block) if not buf else (buf_len + 1 + len(head_block))
                    buf.extend([header_line, sep_line])
                    for row_line in body_lines:
                        if len(row_line) <= limit:
                            if buf and buf_len + 1 + len(row_line) > limit:
                                flush(None)
                                if len(head_block) + 1 + len(row_line) <= limit:
                                    buf.extend([header_line, sep_line])
                                    buf_len = len(head_block)
                            buf_len = len(row_line) if not buf else (buf_len + 1 + len(row_line))
                            buf.append(row_line)
                        else:
                            if buf:
                                flush(None)
                            for sub in _split_oversized(row_line, limit):
                                if buf and buf_len + 1 + len(sub) > limit:
                                    flush(None)
                                buf_len = len(sub) if not buf else (buf_len + 1 + len(sub))
                                buf.append(sub)
                    i = end
                    continue

        raw_line = lines[i]
        i += 1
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
