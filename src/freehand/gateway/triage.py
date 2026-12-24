"""Side-channel human-like busy triage, language helper, and localized acks."""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from freehand.assistant import i18n
from freehand.runtime.agent import Agent

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_FENCE_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_VALID_ROUTES = frozenset({"steer", "quick_reply", "defer"})
_BRIDGE_MARKER = "/api/bridge/v1"


def _prefer_zh(text: str) -> bool:
    """Resolve Chinese vs English for incoming chat feedback without clobbering explicit RAY_LANG."""
    ray_lang = os.environ.get("RAY_LANG", "").strip().lower()
    if ray_lang.startswith("zh"):
        return True
    if ray_lang.startswith("en"):
        return False
    if _CJK_RE.search(text or ""):
        return True
    return i18n.is_zh()


def default_steer_ack(incoming_text: str) -> str:
    if _prefer_zh(incoming_text):
        return "👌 收到，已补充进当前任务（正在执行中，下一步会按此处理）。"
    return "👌 Got it — folded into the current task; I'll apply it on the next step."


def default_defer_ack(incoming_text: str) -> str:
    if _prefer_zh(incoming_text):
        return "👌 这件事和手头正在跑的任务独立，我先记下来，当前任务收尾后立刻单独处理（如需马上切换可发 /stop）。"
    return (
        "👌 This is separate from the current task — noted, and I'll handle it right after "
        "this finishes (send /stop to switch now)."
    )


def _clip_line(text: str, limit: int = 160) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def format_steered_note(incoming_text: str, *, limit: int = 160) -> str:
    clipped = _clip_line(incoming_text, limit)
    if _prefer_zh(incoming_text):
        return f"💬 已听取补充：{clipped}"
    return f"💬 Noted update: {clipped}"


def _extract_json_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx >= 0:
        try:
            obj, _end = decoder.raw_decode(text, idx)
        except ValueError:
            idx = text.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            return obj
        idx = text.find("{", idx + 1)
    return None


def _parse_triage_json(raw: str) -> dict[str, str] | None:
    """Parse strict triage JSON tolerating optional Markdown fences and surrounding prose."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return None
    candidates: list[str] = []
    for match in _FENCE_JSON_RE.finditer(cleaned):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)
    candidates.append(cleaned)

    for cand in candidates:
        obj = _extract_json_object(cand)
        if obj is None:
            continue
        route = str(obj.get("route") or "").strip().lower()
        if route not in _VALID_ROUTES:
            return None
        ack = obj.get("ack").strip() if isinstance(obj.get("ack"), str) else ""
        reply = obj.get("reply").strip() if isinstance(obj.get("reply"), str) else ""
        if route == "quick_reply" and not reply:
            return None
        return {"route": route, "ack": ack, "reply": reply}
    return None


class _TriageAgent(Agent):
    """Side-channel Agent variant exposing zero tools (Agent.tools is a read-only property)."""

    @property
    def tools(self) -> list[dict[str, Any]]:
        return []


def _is_subscription_bridge(cfg: dict[str, Any]) -> bool:
    if str(cfg.get("auth") or "").strip() == "subscription_bridge":
        return True
    if str(cfg.get("profile_auth") or "").strip() == "subscription_bridge":
        return True
    extra = cfg.get("request_extra")
    if isinstance(extra, dict) and isinstance(extra.get("freehand_bridge"), dict):
        return True
    if _BRIDGE_MARKER in str(cfg.get("api_base") or ""):
        return True
    return False


def _build_triage_agent_cfg(base_cfg: dict[str, Any], workdir: str, *, timeout_s: float) -> dict[str, Any]:
    """Build an isolated low-effort single-shot config that never collides with Parked-MCP sessions."""
    cfg = dict(base_cfg)
    cfg.update({
        "workdir": workdir,
        "reasoning_effort": "low",
        "max_turns": 1,
        "status_line": False,
        "progress_updates": False,
        "stream_max_retries": 0,
        "request_max_retries": 0,
        "unbounded_connection_retries": False,
        "retry_budget_s": max(1.0, float(timeout_s)),
    })
    if str(cfg.get("provider") or "") != "copilot":
        cfg["max_output_tokens"] = 1024
    if _is_subscription_bridge(cfg):
        existing_extra = cfg.get("request_extra")
        extra = dict(existing_extra) if isinstance(existing_extra, dict) else {}
        existing_fb = extra.get("freehand_bridge")
        fb = dict(existing_fb) if isinstance(existing_fb, dict) else {}
        fb.pop("session_id", None)
        fb["engine"] = "replay"
        fb["effort"] = "low"
        extra["freehand_bridge"] = fb
        extra["engine"] = "replay"
        extra["effort"] = "low"
        cfg["request_extra"] = extra
    return cfg


def _build_triage_prompts(
    incoming_text: str,
    *,
    active_turn_text: str = "",
    active_tool_count: int = 0,
    active_recent_steps: list[str] | None = None,
    recalled_context: str = "",
) -> tuple[str, str]:
    steps = [s.strip() for s in (active_recent_steps or [])[-4:] if str(s or "").strip()]
    task_clip = _clip_line(active_turn_text, 400)
    recall_clip = str(recalled_context or "").strip()[:800]
    incoming_clip = str(incoming_text or "").strip()[:1200]

    if _prefer_zh(incoming_text):
        sys_prompt = (
            "你是 Ray 的并行听觉分诊器。Ray 当前正在执行一个后台任务，此时主人发来了新消息。\n"
            "你没有任何工具可用，只输出一个严格的 JSON 对象，不要附加解释文字：\n"
            '{"route": "steer"|"quick_reply"|"defer", "ack": "简短自然的确认", "reply": "仅 quick_reply 填写"}\n\n'
            "分诊规则：\n"
            '- "steer"：和当前任务同一主题的补充、约束、纠偏或追加要求（如“改代码记得提PR”）。\n'
            '- "quick_reply"：与当前任务独立（或轻量讨论/判断/咨询），无需运行工具、读文件或查网页就能准确直接回答。\n'
            '  在 reply 中给出简洁、真诚、有认知增量的回答，ack 留空。\n'
            '- "defer"：与当前任务独立，但确实需要执行工具、读文件、写代码或联网调研才能完成。\n'
            "不确定时选 steer。"
        )
        lines = [
            f"当前任务：{task_clip or '（正在执行中）'}",
            f"已执行工具次数：{max(0, int(active_tool_count))}",
        ]
        if steps:
            lines.append("最近步骤：" + " | ".join(steps))
        if recall_clip:
            lines.append(f"相关记忆（只读参考）：\n{recall_clip}")
        lines.append(f"主人刚发来的新消息：\n{incoming_clip}")
        return sys_prompt, "\n".join(lines)

    sys_prompt = (
        "You are Ray's concurrent listening triage classifier. Ray is busy executing an active task and the "
        "owner just sent a new message.\n"
        "You have NO tools. Reply with ONLY one strict JSON object and no extra prose:\n"
        '{"route": "steer"|"quick_reply"|"defer", "ack": "brief warm ack", "reply": "only for quick_reply"}\n\n'
        "Routing rules:\n"
        '- "steer": supplement, constraint, correction, or follow-up detail for the SAME active task.\n'
        '- "quick_reply": separate question, judgment, or discussion that can be answered directly and accurately '
        "from your knowledge + recalled context WITHOUT running tools, reading files, or searching the web.\n"
        "  Write a crisp, human, high-signal answer in `reply` and leave `ack` empty.\n"
        '- "defer": unrelated topic that genuinely requires tools, files, code edits, or web research.\n'
        "When unsure, choose steer."
    )
    lines = [
        f"Active task: {task_clip or '(in progress)'}",
        f"Tools run so far: {max(0, int(active_tool_count))}",
    ]
    if steps:
        lines.append("Recent steps: " + " | ".join(steps))
    if recall_clip:
        lines.append(f"Recalled context (read-only):\n{recall_clip}")
    lines.append(f"New incoming message:\n{incoming_clip}")
    return sys_prompt, "\n".join(lines)


def _extract_base_cfg(controller: Any) -> dict[str, Any] | None:
    agent = getattr(controller, "agent", None)
    cfg = getattr(agent, "cfg", None)
    if isinstance(cfg, dict) and cfg:
        return dict(cfg)
    cdir = getattr(controller, "dir", None)
    if cdir is not None:
        cfg_path = Path(cdir) / "config.json"
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded:
                    return loaded
            except (OSError, ValueError):
                return None
    return None


def classify_and_maybe_reply(
    controller: Any,
    incoming_text: str,
    *,
    active_turn_text: str = "",
    active_tool_count: int = 0,
    active_recent_steps: list[str] | None = None,
    recalled_context: str = "",
    timeout_s: float = 12.0,
    runner: Callable[[str], str] | None = None,
) -> dict[str, str] | None:
    """Classify a busy-turn inbound message into steer, quick_reply, or defer within timeout_s."""
    sys_prompt, user_prompt = _build_triage_prompts(
        incoming_text,
        active_turn_text=active_turn_text,
        active_tool_count=active_tool_count,
        active_recent_steps=active_recent_steps,
        recalled_context=recalled_context,
    )
    base_cfg: dict[str, Any] | None = None
    if runner is None:
        base_cfg = _extract_base_cfg(controller)
        if not base_cfg:
            return None

    done = threading.Event()
    timed_out = threading.Event()
    result_box: list[str | None] = [None]
    agent_holder: list[Any] = [None]

    def _run() -> None:
        try:
            if runner is not None:
                result_box[0] = str(runner(user_prompt) or "")
                return
            assert base_cfg is not None
            with tempfile.TemporaryDirectory(prefix="ray-triage-") as td:
                h = Path(td) / "triage"
                h.mkdir()
                triage_cfg = _build_triage_agent_cfg(base_cfg, td, timeout_s=timeout_s)
                (h / "config.json").write_text(json.dumps(triage_cfg), encoding="utf-8")
                (h / "prompt.md").write_text(sys_prompt, encoding="utf-8", newline="\n")
                agent = _TriageAgent(h)
                agent.log_to_stderr = False
                agent_holder[0] = agent
                if timed_out.is_set():
                    return
                agent.start()
                if timed_out.is_set():
                    return
                agent.items = [agent.provider.user([{"type": "input_text", "text": user_prompt}])]
                _, calls, reply = agent.provider.digest(agent.call_model(), False)
                result_box[0] = "" if (calls and not (reply or "").strip()) else str(reply or "")
        except Exception:  # noqa: BLE001
            result_box[0] = None
        finally:
            done.set()

    worker = threading.Thread(target=_run, name="ray-triage-call", daemon=True)
    worker.start()
    if not done.wait(timeout=max(0.05, float(timeout_s))):
        timed_out.set()
        agent = agent_holder[0]
        if agent is not None:
            with contextlib.suppress(Exception):
                agent.cancel()
        return None
    if result_box[0] is None:
        return None
    return _parse_triage_json(result_box[0])
