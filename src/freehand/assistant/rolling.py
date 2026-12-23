"""Perpetual living stream rolling epoch archive with strict tool-pair safety.

Mirrors the transcript structure and repair_tool_pairs invariant of src/freehand/runtime/agent.py
and src/freehand/runtime/compaction.py without modifying anything under runtime/.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from freehand import session
from freehand.assistant import episodes
from freehand.assistant import home as assistant_home
from freehand.runtime import osutil, providers

HANDOFF_TAG = "<rolling-epoch-handoff"


@dataclasses.dataclass(frozen=True)
class RollingConfig:
    enabled: bool = True
    max_tokens: int = 140_000
    keep_turns: int = 4
    idle_hours: float = 4.0
    cross_day_min_turns: int = 4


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
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _parse_float(raw: Any, default: float, *, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(raw))
    except (TypeError, ValueError):
        return default


def load_rolling_config(home_root: Path | None = None) -> RollingConfig:
    """Load rolling epoch settings from assistant.json['rolling'], overridden by env vars."""
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    raw = data.get("rolling") if isinstance(data.get("rolling"), dict) else {}

    enabled = _parse_bool(raw.get("enabled"), True)
    max_tokens = _parse_int(raw.get("max_tokens"), 140_000, minimum=1)
    keep_turns = _parse_int(raw.get("keep_turns"), 4, minimum=0)
    idle_hours = _parse_float(raw.get("idle_hours"), 4.0, minimum=0.0)
    cross_day_min_turns = _parse_int(raw.get("cross_day_min_turns"), 4, minimum=1)

    if "FREEHAND_ROLLING_ENABLED" in os.environ:
        enabled = _parse_bool(os.environ.get("FREEHAND_ROLLING_ENABLED"), enabled)
    if os.environ.get("FREEHAND_ROLLING_MAX_TOKENS"):
        max_tokens = _parse_int(os.environ.get("FREEHAND_ROLLING_MAX_TOKENS"), max_tokens, minimum=1)
    env_keep = os.environ.get("FREEHAND_ROLLING_KEEP_TURNS")
    if env_keep is not None and env_keep != "":
        keep_turns = _parse_int(env_keep, keep_turns, minimum=0)
    if os.environ.get("FREEHAND_ROLLING_IDLE_HOURS"):
        idle_hours = _parse_float(os.environ.get("FREEHAND_ROLLING_IDLE_HOURS"), idle_hours, minimum=0.0)
    if os.environ.get("FREEHAND_ROLLING_CROSS_DAY_MIN_TURNS"):
        cross_day_min_turns = _parse_int(
            os.environ.get("FREEHAND_ROLLING_CROSS_DAY_MIN_TURNS"),
            cross_day_min_turns,
            minimum=1,
        )
    return RollingConfig(
        enabled=enabled,
        max_tokens=max_tokens,
        keep_turns=keep_turns,
        idle_hours=idle_hours,
        cross_day_min_turns=cross_day_min_turns,
    )


def calls_and_results(item: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (tool_call_ids, tool_result_ids) for any of the 3 FreeHand provider formats."""
    calls: list[str] = []
    results: list[str] = []
    if not isinstance(item, dict):
        return calls, results
    typ = item.get("type")
    if typ == "function_call" and item.get("call_id"):
        calls.append(str(item["call_id"]))
    if typ == "function_call_output" and item.get("call_id"):
        results.append(str(item["call_id"]))
    if item.get("role") == "tool" and item.get("tool_call_id"):
        results.append(str(item["tool_call_id"]))
    for tc in item.get("tool_calls") or []:
        if isinstance(tc, dict) and tc.get("id"):
            calls.append(str(tc["id"]))
    content = item.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use" and block.get("id"):
                calls.append(str(block["id"]))
            elif btype == "tool_result" and block.get("tool_use_id"):
                results.append(str(block["tool_use_id"]))
    return calls, results


def _item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
            if isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


def is_handoff_item(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    text = _item_text(item).lstrip()
    return text.startswith(HANDOFF_TAG) or (text.startswith("<context>") and HANDOFF_TAG in text)


def is_clean_user_turn_start(item: dict[str, Any]) -> bool:
    """True when *item* starts a genuine user turn (not a tool result, harness note, or handoff block)."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    if calls_and_results(item)[1]:
        return False
    if is_handoff_item(item):
        return False
    return not _item_text(item).lstrip().startswith("[harness]")


def split_turns(items: list[dict[str, Any]]) -> tuple[list[tuple[int, int]], bool]:
    """Return ([(start, end), ...], has_open_calls) strictly on clean user-turn boundaries."""
    pending: set[str] = set()
    starts: list[int] = []
    for idx, item in enumerate(items):
        calls, results = calls_and_results(item)
        if not pending and not results and is_clean_user_turn_start(item):
            starts.append(idx)
        pending.update(calls)
        pending.difference_update(results)
    spans: list[tuple[int, int]] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(items)
        spans.append((start, end))
    return spans, bool(pending)


def validate_tool_pairs(items: list[dict[str, Any]]) -> list[str]:
    """Validate that every tool call has a matching result and no tool result is orphaned."""
    problems: list[str] = []
    open_calls: dict[str, int] = {}
    for idx, item in enumerate(items):
        calls, results = calls_and_results(item)
        for rid in results:
            count = open_calls.get(rid, 0)
            if count <= 0:
                problems.append(f"orphan tool_result at index {idx}: {rid}")
            elif count == 1:
                open_calls.pop(rid, None)
            else:
                open_calls[rid] = count - 1
        for cid in calls:
            open_calls[cid] = open_calls.get(cid, 0) + 1
    for cid, count in open_calls.items():
        if count > 0:
            problems.append(f"unclosed tool_call: {cid}")
    return problems


def _epoch_path(session_dir: Path) -> Path:
    return session_dir / ".state" / "epoch.json"


def _turn_fingerprint(fields: dict[str, Any]) -> str:
    payload = "\x1f".join([
        str(fields.get("user_text") or ""),
        str(fields.get("assistant_text") or ""),
        str(fields.get("tool_summary") or ""),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _default_epoch_state() -> dict[str, Any]:
    return {
        "epoch_id": 1,
        "carried_turns": 0,
        "next_turn_index": 1,
        "last_turn_fp": "",
        "last_turn_pos": -1,
        "last_turn_index": 0,
        "recorded_turns": {},
        "last_turn_ts": None,
        "last_rollover_ts": None,
        "last_rollover_reason": "",
        "total_rollovers": 0,
        "last_snapshot": "",
    }


def readonly_epoch_state(session_dir: Path) -> dict[str, Any]:
    data = assistant_home._read_json(_epoch_path(session_dir))
    return {**_default_epoch_state(), **data} if data else _default_epoch_state()


def load_epoch_state(session_dir: Path) -> dict[str, Any]:
    return readonly_epoch_state(session_dir)


def save_epoch_state(session_dir: Path, state: dict[str, Any]) -> None:
    assistant_home.atomic_write_json(_epoch_path(session_dir), state, mode=0o600)


def _atomic_write_bytes(path: Path, raw: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        osutil.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, mode)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _read_transcript_items(session_dir: Path) -> list[dict[str, Any]]:
    path = session_dir / "transcript.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["items"] if isinstance(data, dict) else data
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        raise ValueError("Invalid transcript.json structure")
    return items


def record_completed_turn(
    session_dir: Path,
    *,
    items: list[dict[str, Any]],
    source: str = "canonical",
    timestamp: float | None = None,
    fallback_assistant: str = "",
    store: episodes.EpisodeStore | None = None,
) -> dict[str, Any] | None:
    """Record the latest completed turn of *session_dir* idempotently into episodes.sqlite."""
    turns, _has_open = split_turns(items)
    if not turns:
        return None
    ts = time.time() if timestamp is None else float(timestamp)
    ep_state = load_epoch_state(session_dir)
    epoch_id = int(ep_state.get("epoch_id") or 1)
    carried = int(ep_state.get("carried_turns") or 0)
    idx = len(turns) - 1
    start, end = turns[idx]
    turn_items = items[start:end]
    fields = episodes.extract_turn_fields(turn_items, fallback_assistant=fallback_assistant)
    fp = _turn_fingerprint(fields)
    recorded_raw = ep_state.get("recorded_turns")
    has_recorded_map = "recorded_turns" in ep_state and isinstance(recorded_raw, dict)
    recorded = dict(recorded_raw) if isinstance(recorded_raw, dict) else {}
    next_idx = int(ep_state.get("next_turn_index") or max(1, idx - carried + 1))

    last_pos = int(ep_state.get("last_turn_pos", -1))
    last_fp = str(ep_state.get("last_turn_fp") or "")
    last_tidx = int(ep_state.get("last_turn_index") or 0)
    if idx == last_pos and fp == last_fp and last_tidx >= 1:
        turn_index = last_tidx
    elif idx < carried and ((not has_recorded_map) or recorded.get(str(idx)) == fp):
        return None
    else:
        # Monotonic turn_index ensures /rewind or transcript trimming never overwrites prior episodes.
        turn_index = max(next_idx, 1)
        next_idx = turn_index + 1

    ep_store = store or episodes.EpisodeStore()
    rec = ep_store.record_episode(
        session_id=session_dir.name,
        epoch_id=epoch_id,
        turn_index=turn_index,
        items=turn_items,
        user_text=fields["user_text"],
        assistant_text=fields["assistant_text"],
        tool_summary=fields["tool_summary"],
        token_estimate=fields["token_estimate"],
        source=source,
        timestamp=ts,
    )
    recorded[str(idx)] = fp
    ep_state["next_turn_index"] = max(next_idx, turn_index + 1)
    ep_state["last_turn_fp"] = fp
    ep_state["last_turn_pos"] = idx
    ep_state["last_turn_index"] = turn_index
    ep_state["recorded_turns"] = recorded
    ep_state["last_turn_ts"] = ts
    save_epoch_state(session_dir, ep_state)
    return rec


def should_rollover(
    items: list[dict[str, Any]],
    epoch_state: dict[str, Any],
    *,
    now_ts: float | None = None,
    config: RollingConfig | None = None,
) -> tuple[bool, str]:
    """Evaluate whether the canonical stream should roll to the next epoch."""
    cfg = config or load_rolling_config()
    if not cfg.enabled or not items:
        return False, ""
    turns, has_open = split_turns(items)
    if not turns or has_open:
        return False, ""
    if episodes.estimate_tokens(items) >= cfg.max_tokens:
        return True, "threshold"
    last_ts = epoch_state.get("last_turn_ts")
    if isinstance(last_ts, (int, float)) and last_ts > 0:
        cur = time.time() if now_ts is None else float(now_ts)
        cur_date = _dt.datetime.fromtimestamp(cur).date()
        last_date = _dt.datetime.fromtimestamp(float(last_ts)).date()
        idle_s = cur - float(last_ts)
        if cur_date > last_date and idle_s >= cfg.idle_hours * 3600.0 and len(turns) >= cfg.cross_day_min_turns:
            return True, "cross_day"
    return False, ""


def _build_handoff_message(
    home: assistant_home.AssistantHome,
    *,
    previous_epoch: int,
    next_epoch: int,
    rolled_count: int,
    kept_count: int,
    rolled_range: tuple[float, float],
    snapshot_path: Path,
    reason: str,
) -> str:
    cli_cmd = assistant_home.memory_cli_command()
    start_iso = _dt.datetime.fromtimestamp(rolled_range[0], tz=_dt.timezone.utc).replace(microsecond=0).isoformat()
    end_iso = _dt.datetime.fromtimestamp(rolled_range[1], tz=_dt.timezone.utc).replace(microsecond=0).isoformat()
    handoff = "\n".join([
        f'<rolling-epoch-handoff epoch="{next_epoch}" previous_epoch="{previous_epoch}" reason="{reason}">',
        f"Context rolled from Epoch {previous_epoch} to Epoch {next_epoch} (zero-LLM lossless archive).",
        f"- Archived turns: {rolled_count} (retained verbatim: {kept_count})",
        f"- Archived window (UTC): {start_iso} .. {end_iso}",
        f"- Immutable snapshot: `{snapshot_path}`",
        f"- Search older turns anytime via bash: `{cli_cmd} search \"<query>\"` or `{cli_cmd} recent`.",
        "</rolling-epoch-handoff>",
    ])
    inner = home.context_block(handoff=handoff, memory_cli=cli_cmd)
    return f"<context>\n{inner}\n</context>"


def rollover_session(
    session_dir: Path,
    *,
    force: bool = False,
    reason: str = "",
    keep_turns: int | None = None,
    now_ts: float | None = None,
    config: RollingConfig | None = None,
    store: episodes.EpisodeStore | None = None,
    home: assistant_home.AssistantHome | None = None,
    acquire_lock: bool = True,
) -> dict[str, Any]:
    """Atomically archive the current epoch before truncating transcript.json to a safe boundary."""
    ts = time.time() if now_ts is None else float(now_ts)
    asst_home = home or assistant_home.AssistantHome()
    cfg = config or load_rolling_config(asst_home.root)
    ep_store = store or episodes.EpisodeStore(asst_home.episodes_db_path)

    lock_ctx = session.locked(session_dir) if acquire_lock else contextlib.nullcontext()
    with lock_ctx:
        items = _read_transcript_items(session_dir)
        ep_state = load_epoch_state(session_dir)
        epoch_id = int(ep_state.get("epoch_id") or 1)
        carried = int(ep_state.get("carried_turns") or 0)

        if not force:
            due, auto_reason = should_rollover(items, ep_state, now_ts=ts, config=cfg)
            if not due:
                return {"rolled": False, "reason": "not_due", "epoch_id": epoch_id}
            effective_reason = reason or auto_reason
        else:
            effective_reason = reason or "manual"

        turns, has_open = split_turns(items)
        if not turns:
            return {"rolled": False, "reason": "no_turns", "epoch_id": epoch_id}
        if has_open:
            return {"rolled": False, "reason": "open_tool_calls", "epoch_id": epoch_id}
        full_problems = validate_tool_pairs(items)
        if full_problems:
            return {
                "rolled": False,
                "reason": "invalid_tool_pairs",
                "error": "; ".join(full_problems[:5]),
                "epoch_id": epoch_id,
            }

        total = len(turns)
        if keep_turns is not None:
            requested = max(0, int(keep_turns))
            effective_keep = 0 if requested == 0 else min(requested, total - 1)
        elif effective_reason == "threshold":
            # Shrink kept tail gradually until kept items fit under max_tokens instead of wiping immediately.
            effective_keep = min(cfg.keep_turns, max(0, total - 1))
            while effective_keep > 0:
                tail_start = turns[total - effective_keep][0]
                if episodes.estimate_tokens(items[tail_start:]) < cfg.max_tokens:
                    break
                effective_keep -= 1
        elif total > cfg.keep_turns:
            effective_keep = cfg.keep_turns
        elif force:
            effective_keep = 0
        else:
            effective_keep = max(0, total - 1)

        split_idx = total - effective_keep
        if split_idx <= 0:
            return {"rolled": False, "reason": "nothing_to_roll", "epoch_id": epoch_id}

        rolled_turns = turns[:split_idx]
        kept_turns = turns[split_idx:]
        cut_idx = kept_turns[0][0] if kept_turns else len(items)
        rolled_items = items[:cut_idx]
        kept_items = items[cut_idx:]

        rolled_problems = validate_tool_pairs(rolled_items)
        kept_problems = validate_tool_pairs(kept_items)
        if rolled_problems or kept_problems:
            return {
                "rolled": False,
                "reason": "unsafe_boundary",
                "error": "; ".join((rolled_problems + kept_problems)[:5]),
                "epoch_id": epoch_id,
            }
        rolled_call_ids = {cid for it in rolled_items for cid in calls_and_results(it)[0]}
        kept_result_ids = {rid for it in kept_items for rid in calls_and_results(it)[1]}
        if rolled_call_ids & kept_result_ids:
            return {
                "rolled": False,
                "reason": "unsafe_boundary",
                "error": "tool call/result pair crosses rollover boundary",
                "epoch_id": epoch_id,
            }

        # Step 1: Losslessly archive every unarchived turn of the current epoch into episodes.sqlite BEFORE truncation.
        archived_ids: list[int] = []
        last_ts = ep_state.get("last_turn_ts")
        range_end = float(last_ts) if isinstance(last_ts, (int, float)) else ts
        prev_roll = ep_state.get("last_rollover_ts")
        if isinstance(prev_roll, (int, float)) and 0 < prev_roll <= range_end:
            range_start = float(prev_roll)
        else:
            meta_t0 = assistant_home._read_json(session_dir / ".state" / "meta.json").get("t0")
            if isinstance(meta_t0, (int, float)) and 0 < meta_t0 <= range_end:
                range_start = float(meta_t0)
            else:
                range_start = range_end
        recorded_raw = ep_state.get("recorded_turns")
        has_recorded_map = "recorded_turns" in ep_state and isinstance(recorded_raw, dict)
        recorded = dict(recorded_raw) if isinstance(recorded_raw, dict) else {}
        next_idx = int(ep_state.get("next_turn_index") or max(1, total - carried + 1))
        if not has_recorded_map:
            next_idx = 1
        for pos in range(total):
            start, end = turns[pos]
            turn_items = items[start:end]
            fields = episodes.extract_turn_fields(turn_items)
            fp = _turn_fingerprint(fields)
            if recorded.get(str(pos)) == fp:
                continue
            if not has_recorded_map and pos < carried:
                continue
            if not has_recorded_map:
                turn_index = pos - carried + 1
                next_idx = max(next_idx, turn_index + 1)
            else:
                turn_index = max(next_idx, 1)
                next_idx = turn_index + 1
            rec = ep_store.record_episode(
                session_id=session_dir.name,
                epoch_id=epoch_id,
                turn_index=turn_index,
                items=turn_items,
                user_text=fields["user_text"],
                assistant_text=fields["assistant_text"],
                tool_summary=fields["tool_summary"],
                token_estimate=fields["token_estimate"],
                source="canonical",
                timestamp=range_end,
                preserve_existing_meta=True,
            )
            recorded[str(pos)] = fp
            archived_ids.append(int(rec["id"]))

        # Step 2: Write immutable epoch snapshot JSON under assistant_home/epochs/ BEFORE touching transcript.json.
        asst_home.epochs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snapshot_name = f"epoch-{epoch_id:04d}-{session_dir.name}-{stamp}-{uuid.uuid4().hex[:6]}.json"
        snapshot_path = asst_home.epochs_dir / snapshot_name
        snapshot_payload = {
            "session_id": session_dir.name,
            "epoch_id": epoch_id,
            "created_ts": ts,
            "reason": effective_reason,
            "rolled_turns": len(rolled_turns),
            "kept_turns": len(kept_turns),
            "archived_episode_ids": archived_ids,
            "items": items,
        }
        snapshot_bytes = (json.dumps(snapshot_payload, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
        _atomic_write_bytes(snapshot_path, snapshot_bytes, mode=0o600)

        # Step 3: Build deterministic zero-LLM handoff message in the session's native provider format.
        cfg_json = assistant_home._read_json(session_dir / "config.json")
        prov_name = str(cfg_json.get("provider") or providers.RESPONSES)
        provider = providers.get(prov_name)
        next_epoch = epoch_id + 1
        handoff_text = _build_handoff_message(
            asst_home,
            previous_epoch=epoch_id,
            next_epoch=next_epoch,
            rolled_count=len(rolled_turns),
            kept_count=len(kept_turns),
            rolled_range=(range_start, range_end),
            snapshot_path=snapshot_path,
            reason=effective_reason,
        )
        handoff_item = provider.user([{"type": "input_text", "text": handoff_text}])

        kept_copies = copy.deepcopy(kept_items)
        if prov_name == providers.ANTHROPIC:
            provider.strip_reasoning(kept_copies)
        new_items = [handoff_item, *kept_copies]
        if validate_tool_pairs(new_items):
            raise RuntimeError("Rolled transcript failed tool-pair integrity check")

        # Step 4: Preserve .state/transcript.last_good.json (seed only if missing; never overwrite accepted copy).
        transcript_path = session_dir / "transcript.json"
        last_good = session_dir / ".state" / "transcript.last_good.json"
        last_good.parent.mkdir(parents=True, exist_ok=True)
        if transcript_path.is_file() and not last_good.exists():
            _atomic_write_bytes(last_good, transcript_path.read_bytes(), mode=0o600)

        # Step 5: Atomically rewrite transcript.json, update meta.json, journal, and epoch.json.
        new_raw = (json.dumps({"items": new_items}, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
        new_sha = hashlib.sha256(new_raw).hexdigest()
        _atomic_write_bytes(transcript_path, new_raw, mode=0o600)

        meta_path = session_dir / ".state" / "meta.json"
        meta = assistant_home._read_json(meta_path)
        meta["transcript_sha"] = new_sha
        meta["transcript_edit_pending"] = True
        session._atomic_write_json(meta_path, meta)

        journal_path = session_dir / "log" / "journal.jsonl"
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        journal_rec = {
            "ts": round(ts, 3),
            "turn": meta.get("turn", 0),
            "kind": "rolling_epoch",
            "previous_epoch": epoch_id,
            "epoch_id": next_epoch,
            "reason": effective_reason,
            "rolled_turns": len(rolled_turns),
            "kept_turns": len(kept_turns),
            "snapshot": str(snapshot_path),
        }
        with journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(journal_rec, ensure_ascii=False) + "\n")

        kept_recorded = {
            str(i): _turn_fingerprint(episodes.extract_turn_fields(items[s:e]))
            for i, (s, e) in enumerate(kept_turns)
        }
        new_state = {
            "epoch_id": next_epoch,
            "carried_turns": len(kept_turns),
            "next_turn_index": 1,
            "last_turn_fp": kept_recorded.get(str(len(kept_turns) - 1), ""),
            "last_turn_pos": -1,
            "last_turn_index": 0,
            "recorded_turns": kept_recorded,
            "last_turn_ts": ep_state.get("last_turn_ts"),
            "last_rollover_ts": ts,
            "last_rollover_reason": effective_reason,
            "total_rollovers": int(ep_state.get("total_rollovers") or 0) + 1,
            "last_snapshot": str(snapshot_path),
        }
        save_epoch_state(session_dir, new_state)

        return {
            "rolled": True,
            "reason": effective_reason,
            "session_id": session_dir.name,
            "previous_epoch": epoch_id,
            "epoch_id": next_epoch,
            "rolled_turns": len(rolled_turns),
            "kept_turns": len(kept_turns),
            "archived_episodes": len(archived_ids),
            "snapshot": str(snapshot_path),
            "transcript_sha": new_sha,
            "transcript_bytes": len(new_raw),
            "items": new_items,
            "tokens_before": episodes.estimate_tokens(items),
            "tokens_after": episodes.estimate_tokens(new_items),
        }


def rollover_controller(
    controller: Any,
    *,
    force: bool = False,
    reason: str = "",
    keep_turns: int | None = None,
    now_ts: float | None = None,
    config: RollingConfig | None = None,
    allow_busy: bool = False,
) -> dict[str, Any]:
    """Run rollover_session on a Hub Controller and synchronize its in-memory Agent state."""
    if not allow_busy and getattr(controller, "busy", False):
        return {"rolled": False, "reason": "busy", "error": "Cannot rollover while a turn is running."}
    # Wait for any trailing background snapshot outside controller.lock so checkpoint.lock is released
    # before session.locked() runs (the snapshot callback itself acquires controller.lock).
    last_snap = getattr(controller, "_last_snap", None)
    if last_snap is not None and hasattr(last_snap, "wait"):
        last_snap.wait(timeout=10.0)
    with controller.lock:
        if not allow_busy and getattr(controller, "busy", False):
            return {"rolled": False, "reason": "busy", "error": "Cannot rollover while a turn is running."}
        res = rollover_session(
            controller.dir,
            force=force,
            reason=reason,
            keep_turns=keep_turns,
            now_ts=now_ts,
            config=config,
        )
        if res.get("rolled"):
            new_items = res.pop("items")
            controller.agent.items = new_items
            controller.agent.transcript_sha = res["transcript_sha"]
            controller.agent.saved_len = len(new_items)
            controller.agent.saved_bytes = res["transcript_bytes"]
            controller.agent.edited_pending = True
            controller.agent.meta["transcript_sha"] = res["transcript_sha"]
            controller.agent.meta["transcript_edit_pending"] = True
            controller.agent.request_ends = []
            controller.agent.context_est = None
            controller.fresh = False
            controller.mine()
            controller.emit({
                "type": "context_edit",
                "you": False,
                "note": f"rolled Epoch {res['previous_epoch']} → {res['epoch_id']} "
                        f"({res['rolled_turns']} turns archived)",
                "state": controller.state(),
            })
        return res
