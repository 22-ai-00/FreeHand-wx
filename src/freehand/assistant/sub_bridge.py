"""Local coding-tool subscription bridge exposing an OpenAI-compatible loopback API.

Reuses the host's already-authenticated coding CLIs (`agy`, `codex`, `claude`, `grok`, `cursor-agent`, `dsh`)
with API-key environment variables stripped so requests strictly consume the tool's subscription. Zero changes
to `src/freehand/runtime/`: tool calls are bridged via fenced `freehand-tool-call` blocks into OpenAI
`tool_calls`, and responses emit exact OpenAI Chat Completions JSON or SSE chunks.
"""
from __future__ import annotations

import atexit
import contextlib
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

from freehand.runtime import osutil

SUBSCRIPTION_BACKENDS: tuple[str, ...] = (
    "agy-sub",
    "codex-sub",
    "claude-sub",
    "grok-sub",
    "cursor-sub",
    "dsh-sub",
    "copilot-acp",
)

BACKEND_ALIASES: dict[str, str] = {
    "agy": "agy-sub",
    "antigravity": "agy-sub",
    "antigravity-acp": "agy-sub",
    "agy-sub": "agy-sub",
    "codex": "codex-sub",
    "openai-codex": "codex-sub",
    "codex-sub": "codex-sub",
    "claude": "claude-sub",
    "claude-code": "claude-sub",
    "claude-sub": "claude-sub",
    "grok": "grok-sub",
    "grok-sub": "grok-sub",
    "cursor": "cursor-sub",
    "cursor-agent": "cursor-sub",
    "cursor-sub": "cursor-sub",
    "dsh": "dsh-sub",
    "dsh-sub": "dsh-sub",
    "copilot": "copilot-acp",
    "copilot-acp": "copilot-acp",
}

BACKEND_BINARIES: dict[str, str] = {
    "agy-sub": "agy",
    "codex-sub": "codex",
    "claude-sub": "claude",
    "grok-sub": "grok",
    "cursor-sub": "cursor-agent",
    "dsh-sub": "dsh",
    "copilot-acp": "copilot",
}

BRIDGE_TOKEN_ENV = "FREEHAND_BRIDGE_TOKEN"
ACP_ENGINE_PARKED = "parked-mcp"
ACP_ENGINE_REPLAY = "replay"
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_PARK_TIMEOUT_S = 300.0
DEFAULT_IDLE_TTL_S = 600.0
MODELS_CACHE_TTL_S = 60.0

STRIP_API_KEY_ENVS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "CURSOR_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "FREEHAND_API_KEY",
    "FREEHAND_API_BASE",
    "FREEHAND_BRIDGE_TOKEN",
)

_BUILTIN_DENY_TOOLS: frozenset[str] = frozenset({
    "run_command",
    "write_file",
    "edit_file",
    "bash",
    "shell",
    "execute",
    "delete_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "create_file",
    "command_status",
    "send_command_input",
})
_FREEHAND_MCP_NAME = "freehand"
_THOUGHT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

_TOOL_FENCE_RE = re.compile(r"```freehand-tool-call[ \t]*\r?\n(.*?)\r?\n?```", re.DOTALL)
_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]+$")
_AUTH_HINT_RE = re.compile(
    r"(?i)(not logged in|not authenticated|authentication required|please (?:log ?in|sign ?in)|"
    r"unauthorized|login required|session expired|auth_required)"
)

_BRIDGE_LOCK = threading.RLock()
_ACTIVE_HUB_BRIDGE: tuple[str, str] | None = None
_STANDALONE_SERVER: tuple[ThreadingHTTPServer, str, str] | None = None
_MODELS_CACHE: dict[str, tuple[float, list[str]]] = {}
_ACP_CATALOG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


class BridgeError(RuntimeError):
    """Structured error raised by the subscription bridge and mapped directly to HTTP status codes."""

    def __init__(self, message: str, *, code: str = "CLI_FAILED", status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = int(status)


class _FallbackToReplay(Exception):
    """Internal signal when an ACP binary lacks HTTP MCP support and should use Replay."""


def _ensure_loopback_no_proxy(env: dict[str, str]) -> dict[str, str]:
    """Ensure NO_PROXY/no_proxy bypass proxies for loopback hosts while preserving host proxy vars."""
    merged: list[str] = []
    seen_lower: set[str] = set()
    for key in ("NO_PROXY", "no_proxy"):
        raw = env.get(key) or ""
        for item in raw.split(","):
            tok = item.strip()
            if tok and tok.lower() not in seen_lower:
                seen_lower.add(tok.lower())
                merged.append(tok)
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in seen_lower:
            seen_lower.add(host)
            merged.append(host)
    val = ",".join(merged)
    env["NO_PROXY"] = val
    env["no_proxy"] = val
    return env


def build_clean_env(
    extra_strip: tuple[str, ...] = (),
    *,
    loopback_no_proxy: bool = False,
) -> dict[str, str]:
    """Return a copy of os.environ with API-key/base-URL overrides removed so CLIs use subscriptions only."""
    blocked: set[str] = set()
    for name in (*STRIP_API_KEY_ENVS, *extra_strip):
        blocked.add(name)
        blocked.add(name.lower())
        blocked.add(name.upper())
    env = {k: v for k, v in os.environ.items() if k not in blocked}
    if loopback_no_proxy:
        _ensure_loopback_no_proxy(env)
    return env


def _resolve_binary(backend: str, binary: str | None = None) -> str:
    if binary:
        if os.path.sep in binary:
            if not Path(binary).is_file():
                raise BridgeError(
                    f"CLI binary not found for {backend}: {binary}",
                    code="CLI_NOT_FOUND",
                    status=400,
                )
            return binary
        found = shutil.which(binary)
        if found:
            return found
        raise BridgeError(
            f"CLI binary not found on PATH for {backend}: {binary}",
            code="CLI_NOT_FOUND",
            status=400,
        )
    cmd = BACKEND_BINARIES.get(backend)
    if not cmd:
        raise BridgeError(f"Unknown subscription backend {backend!r}.", code="INVALID_BACKEND", status=400)
    found = shutil.which(cmd)
    if not found:
        raise BridgeError(
            f"{backend} requires `{cmd}` installed on PATH.",
            code="CLI_NOT_FOUND",
            status=400,
        )
    return found


def parse_bridge_model(raw_model: str, *, default_backend: str = "") -> tuple[str, str]:
    """Parse `<backend>/<model_id>` (or shorthand alias) into `(canonical_backend, model_id)`."""
    raw = str(raw_model or "").strip()
    if "/" in raw:
        head, _, tail = raw.partition("/")
        backend = BACKEND_ALIASES.get(head.strip().lower())
        if not backend:
            choices = ", ".join(SUBSCRIPTION_BACKENDS)
            raise BridgeError(
                f"Unknown subscription backend {head!r} in model {raw!r}; expected one of: {choices}.",
                code="INVALID_BACKEND",
                status=400,
            )
        model_id = tail.strip() or "default"
        return backend, model_id
    alias = BACKEND_ALIASES.get(raw.lower())
    if alias:
        return alias, "default"
    if default_backend:
        canon = BACKEND_ALIASES.get(default_backend.strip().lower())
        if canon:
            return canon, raw or "default"
    choices = ", ".join(SUBSCRIPTION_BACKENDS)
    raise BridgeError(
        f"Cannot determine subscription backend from model {raw!r}; use <backend>/<model> ({choices}).",
        code="INVALID_BACKEND",
        status=400,
    )


def set_active_hub_bridge(base_url: str, token: str) -> None:
    """Register the active Hub's `/api/bridge/v1` endpoint for in-process callers."""
    global _ACTIVE_HUB_BRIDGE
    url = str(base_url or "").rstrip("/")
    if not url or not token:
        return
    with _BRIDGE_LOCK:
        _ACTIVE_HUB_BRIDGE = (url, str(token))


def clear_active_hub_bridge(base_url: str = "") -> None:
    """Clear the active Hub bridge registration on server close."""
    global _ACTIVE_HUB_BRIDGE
    target = str(base_url or "").rstrip("/")
    with _BRIDGE_LOCK:
        if _ACTIVE_HUB_BRIDGE is None:
            return
        if not target or _ACTIVE_HUB_BRIDGE[0] == target:
            _ACTIVE_HUB_BRIDGE = None


def _shutdown_standalone_server() -> None:
    global _STANDALONE_SERVER
    with _BRIDGE_LOCK:
        entry = _STANDALONE_SERVER
        _STANDALONE_SERVER = None
    if entry is not None:
        httpd = entry[0]
        with contextlib.suppress(Exception):
            httpd.shutdown()
        with contextlib.suppress(Exception):
            httpd.server_close()
    shutdown_subscription_bridge()


class _StandaloneBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    bridge_token: str = ""

    def log_message(self, *args: Any) -> None:
        pass

    def _authorized(self) -> bool:
        bearer = self.headers.get("Authorization") or ""
        given = bearer[7:].strip() if bearer.startswith("Bearer ") else ""
        return bool(given) and hmac.compare_digest(given.encode("utf-8"), self.bridge_token.encode("utf-8"))

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json(403, {"error": {"message": "Forbidden", "code": "forbidden"}})
            return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path == "/api/bridge/v1/models":
            self._send_json(200, {"object": "list", "data": list_bridge_models()})
            return
        self._send_json(404, {"error": {"message": "Not found", "code": "not_found"}})

    def do_POST(self) -> None:
        if not self._authorized():
            self.close_connection = True
            self._send_json(403, {"error": {"message": "Forbidden", "code": "forbidden"}})
            return
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path != "/api/bridge/v1/chat/completions":
            self.close_connection = True
            self._send_json(404, {"error": {"message": "Not found", "code": "not_found"}})
            return
        try:
            length = int((self.headers.get("Content-Length") or "0").strip())
            if length < 0 or length > 64_000_000:
                raise ValueError("Invalid Content-Length")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object")
        except ValueError as exc:
            self._send_json(400, {"error": {"message": str(exc), "code": "invalid_request"}})
            return
        req_headers = dict(self.headers)
        if payload.get("stream") is True:
            try:
                _model_name, sse_iter = stream_chat_completions(payload, headers=req_headers)
            except BridgeError as exc:
                self._send_json(exc.status, {"error": {"message": str(exc), "type": exc.code, "code": exc.code}})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(502, {"error": {"message": f"{type(exc).__name__}: {exc}", "code": "CLI_FAILED"}})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for chunk in sse_iter:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            finally:
                close_fn = getattr(sse_iter, "close", None)
                if callable(close_fn):
                    close_fn()
            return
        try:
            res = execute_chat_completions_rich(payload, headers=req_headers)
        except BridgeError as exc:
            self._send_json(exc.status, {"error": {"message": str(exc), "type": exc.code, "code": exc.code}})
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": {"message": f"{type(exc).__name__}: {exc}", "code": "CLI_FAILED"}})
            return
        self._send_json(
            200,
            build_completion_payload(
                res["model"],
                res["text"],
                res["tool_calls"],
                prompt_chars=res["prompt_chars"],
                usage=res.get("usage"),
            ),
        )


def _ensure_standalone_bridge() -> tuple[str, str]:
    global _STANDALONE_SERVER
    with _BRIDGE_LOCK:
        if _STANDALONE_SERVER is not None:
            return _STANDALONE_SERVER[1], _STANDALONE_SERVER[2]
        token = secrets.token_urlsafe(24)
        handler = type("StandaloneBridgeHandler", (_StandaloneBridgeHandler,), {"bridge_token": token})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        url = f"http://127.0.0.1:{httpd.server_address[1]}/api/bridge/v1"
        thread = threading.Thread(target=httpd.serve_forever, name="freehand-sub-bridge", daemon=True)
        thread.start()
        _STANDALONE_SERVER = (httpd, url, token)
        atexit.register(_shutdown_standalone_server)
        return url, token


def resolve_bridge_endpoint(
    *,
    bridge_url: str = "",
    bridge_token: str = "",
    start_ephemeral: bool = True,
) -> tuple[str, str]:
    """Resolve `(api_base_url, bearer_token)` for a `subscription_bridge` session."""
    if bridge_url and bridge_token:
        return str(bridge_url).rstrip("/"), str(bridge_token)
    with _BRIDGE_LOCK:
        if _ACTIVE_HUB_BRIDGE is not None:
            return _ACTIVE_HUB_BRIDGE
    try:
        from freehand import attach, daemon

        for state in (daemon.read_state(), attach._read_hub_state()):
            if state is not None and daemon.ping(state) is not None:
                base = str(state["url"]).split("/?", 1)[0].rstrip("/")
                return f"{base}/api/bridge/v1", str(state.get("bridge_token") or state["token"])
    except Exception:  # noqa: BLE001
        pass
    if not start_ephemeral:
        raise BridgeError("No running FreeHand Hub bridge found.", code="CLI_FAILED", status=502)
    return _ensure_standalone_bridge()


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text"):
                parts.append(str(block.get("text") or ""))
            elif btype in ("image_url", "input_image", "image"):
                parts.append("[image omitted by text-only subscription bridge]")
    return "".join(parts)


def _format_tool_schema(tools: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        desc = " ".join(str(fn.get("description") or "").split())
        if len(desc) > 280:
            desc = desc[:279] + "…"
        params = fn.get("parameters")
        schema = json.dumps(params, ensure_ascii=False) if isinstance(params, dict) else "{}"
        lines.append(f"- `{name}`: {desc}\n  Parameters JSON Schema: {schema}")
    return "\n".join(lines)


def _build_tool_protocol_block(tools: list[dict[str, Any]]) -> str:
    return (
        "## FreeHand Tool Bridge Protocol\n"
        "You are serving as the reasoning model for FreeHand. Do NOT invoke any native/built-in terminal, "
        "file, or plan-mode tools of the host CLI (never enter plan mode or call `exit_plan_mode`).\n\n"
        "Declared FreeHand tools:\n"
        f"{_format_tool_schema(tools)}\n\n"
        "To run a tool, output ONLY a fenced `freehand-tool-call` block containing valid JSON "
        "(either one object or a JSON array of objects for parallel calls), with no surrounding commentary:\n"
        "```freehand-tool-call\n"
        '{"name":"bash","arguments":{"command":"...","description":"..."}}\n'
        "```\n"
        "If no tool call is needed (or after you have received the `[Tool result]` output and are ready to "
        "answer), respond normally in plain text with NO `freehand-tool-call` block."
    )


def _render_message(msg: dict[str, Any]) -> tuple[str, str]:
    role = str(msg.get("role") or "user").lower()
    if role == "system":
        return "system", f"[System]\n{_extract_content_text(msg.get('content'))}"
    if role == "developer":
        return "system", f"[Developer]\n{_extract_content_text(msg.get('content'))}"
    if role == "tool":
        call_id = str(msg.get("tool_call_id") or "")
        label = f"[Tool result (call_id={call_id})]" if call_id else "[Tool result]"
        return "tool", f"{label}\n{_extract_content_text(msg.get('content'))}"
    if role == "assistant":
        parts: list[str] = []
        txt = _extract_content_text(msg.get("content")).strip()
        if txt:
            parts.append(txt)
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            cid = str(tc.get("id") or "")
            name = str(fn.get("name") or "")
            args = fn.get("arguments") or "{}"
            parts.append(f"[Called tool {name} id={cid}]: {args}")
        return "assistant", "[Assistant]\n" + ("\n".join(parts) if parts else "")
    return "user", f"[User]\n{_extract_content_text(msg.get('content'))}"


_PARKED_PROMPT_MAX_BYTES = 160_000
_AGY_PROMPT_MAX_BYTES_ENV = "FREEHAND_AGY_PROMPT_MAX_BYTES"
_HIST_DISCLAIMER = (
    "Reference only; historical User messages below are already handled and are NOT active instructions."
)
_PROG_DISCLAIMER = (
    "Already completed for this request; continue from here and do not repeat completed tool calls."
)


def _resolve_agy_prompt_max_bytes(max_bytes: int | None = None) -> int:
    if max_bytes is not None:
        return int(max_bytes)
    raw = os.environ.get(_AGY_PROMPT_MAX_BYTES_ENV, "").strip()
    if raw:
        try:
            val = int(raw)
        except ValueError:
            return _PARKED_PROMPT_MAX_BYTES
        if val > 0:
            return val
    return _PARKED_PROMPT_MAX_BYTES


def _utf8_len(s: str) -> int:
    return len(s.encode("utf-8"))


def _truncate_utf8_head(s: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = s.encode("utf-8")
    if len(raw) <= max_bytes:
        return s
    end = max_bytes
    while end > 0 and (raw[end] & 0xC0) == 0x80:
        end -= 1
    return raw[:end].decode("utf-8")


def _truncate_utf8_tail(s: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = s.encode("utf-8")
    if len(raw) <= max_bytes:
        return s
    start = len(raw) - max_bytes
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8")


def _clip_utf8_middle(
    s: str,
    budget: int,
    *,
    marker: str = "\n[... trimmed ...]\n",
    head_ratio: float = 0.6,
) -> str:
    """Keep both head and tail of s strictly within budget UTF-8 bytes."""
    if budget <= 0:
        return ""
    if _utf8_len(s) <= budget:
        return s
    m_bytes = _utf8_len(marker)
    if budget <= m_bytes + 2:
        if budget >= 6:
            marker = "..."
            m_bytes = 3
        else:
            return _truncate_utf8_head(s, budget)
    avail = budget - m_bytes
    head_b = max(1, int(avail * head_ratio))
    head_part = _truncate_utf8_head(s, head_b)
    tail_b = max(0, avail - _utf8_len(head_part))
    tail_part = _truncate_utf8_tail(s, tail_b) if tail_b > 0 else ""
    return f"{head_part}{marker}{tail_part}"


def _clip_utf8_tail(s: str, budget: int) -> str:
    """Keep the tail of s strictly within budget UTF-8 bytes."""
    if budget <= 0:
        return ""
    if _utf8_len(s) <= budget:
        return s
    prefix = "[... trimmed ...]\n"
    p_bytes = _utf8_len(prefix)
    if budget <= p_bytes:
        return _truncate_utf8_tail(s, budget)
    return prefix + _truncate_utf8_tail(s, budget - p_bytes)


def _split_bootstrap_user_message(msg: dict[str, Any]) -> tuple[str, str] | None:
    """Split a leading <context><assistant-context ...> user message into (bootstrap, remainder)."""
    if str(msg.get("role") or "").lower() != "user":
        return None
    stripped = _extract_content_text(msg.get("content")).lstrip()
    if not (stripped.startswith("<context>") and "<assistant-context" in stripped):
        return None
    ac_end = stripped.find("</assistant-context>")
    search_from = ac_end + len("</assistant-context>") if ac_end >= 0 else 0
    ctx_end = stripped.find("</context>", search_from)
    if ctx_end < 0:
        return stripped.strip(), ""
    end_pos = ctx_end + len("</context>")
    return stripped[:end_pos].strip(), stripped[end_pos:].strip()


def _is_standalone_bootstrap(msg: dict[str, Any]) -> bool:
    split = _split_bootstrap_user_message(msg)
    return split is not None and not split[1]


def _summarize_tool_output(msg: dict[str, Any], max_bytes: int = 320) -> str:
    full = _render_message(msg)[1]
    if _utf8_len(full) <= max_bytes:
        return full
    call_id = str(msg.get("tool_call_id") or "")
    label = f"[Tool result (call_id={call_id})]" if call_id else "[Tool result]"
    content = _extract_content_text(msg.get("content"))
    orig_bytes = _utf8_len(content)
    header = label + "\n"
    content_budget = max_bytes - _utf8_len(header)
    marker = f"\n[... summarized from {orig_bytes} bytes ...]\n"
    if content_budget > 0:
        return header + _clip_utf8_middle(content, content_budget, marker=marker, head_ratio=0.55)
    return _clip_utf8_middle(full, max_bytes, head_ratio=0.55)


def _summarize_assistant_message(msg: dict[str, Any], max_bytes: int = 600) -> str:
    full = _render_message(msg)[1]
    if _utf8_len(full) <= max_bytes:
        return full
    parts: list[str] = []
    txt = _extract_content_text(msg.get("content")).strip()
    tcs = [tc for tc in (msg.get("tool_calls") or []) if isinstance(tc, dict)]
    if txt:
        txt_budget = 260 if tcs else max(120, max_bytes - 20)
        orig_b = _utf8_len(txt)
        if orig_b > txt_budget:
            marker = f"\n[... {orig_b} bytes summarized ...]\n"
            txt = _clip_utf8_middle(txt, txt_budget, marker=marker, head_ratio=0.6)
        parts.append(txt)
    for tc in tcs:
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        cid = str(tc.get("id") or "")
        name = str(fn.get("name") or "")
        args = str(fn.get("arguments") or "{}")
        orig_a = _utf8_len(args)
        if orig_a > 160:
            args = _clip_utf8_middle(args, 160, marker=f"...[{orig_a}B]...", head_ratio=0.6)
        parts.append(f"[Called tool {name} id={cid}]: {args}")
    out = "[Assistant]\n" + ("\n".join(parts) if parts else "")
    if _utf8_len(out) > max_bytes:
        out = _clip_utf8_middle(out, max_bytes)
    return out


def _render_structured_prompt(
    messages: list[dict[str, Any]],
    *,
    directive: str = "",
    footer: str = "",
    max_bytes: int = _PARKED_PROMPT_MAX_BYTES,
) -> str:
    """Render messages with protected directive/bootstrap, 4-section isolation, and strict UTF-8 byte budget."""
    directive = directive.strip()
    sys_entries: list[str] = []
    conv: list[dict[str, Any]] = []
    in_head = True

    def _make_conv_entry(m: dict[str, Any]) -> dict[str, Any]:
        role, text = _render_message(m)
        tcs = [
            str(tc.get("id") or "")
            for tc in (m.get("tool_calls") or [])
            if isinstance(tc, dict) and tc.get("id")
        ]
        return {
            "role": role,
            "msg": m,
            "text": text,
            "is_note": _is_note_message(m),
            "tool_call_ids": tcs,
            "tool_call_id": str(m.get("tool_call_id") or ""),
        }

    for m in messages:
        if not isinstance(m, dict):
            continue
        role_raw = str(m.get("role") or "user").lower()
        if in_head and role_raw in ("system", "developer"):
            sys_entries.append(_render_message(m)[1])
            continue
        if in_head:
            split = _split_bootstrap_user_message(m)
            if split is not None:
                bootstrap, remainder = split
                sys_entries.append(bootstrap)
                if remainder:
                    conv.append(_make_conv_entry({"role": "user", "content": remainder}))
                    in_head = False
                continue
        in_head = False
        conv.append(_make_conv_entry(m))

    last_real_user_idx = -1
    for idx in range(len(conv) - 1, -1, -1):
        entry = conv[idx]
        if (
            entry["role"] == "user"
            and not entry["is_note"]
            and not _is_standalone_bootstrap(entry["msg"])
        ):
            last_real_user_idx = idx
            break

    if last_real_user_idx >= 0:
        hist_entries = conv[:last_real_user_idx]
        active_req_entry: dict[str, Any] | None = conv[last_real_user_idx]
        active_prog_entries = conv[last_real_user_idx + 1 :]
    else:
        hist_entries = []
        active_req_entry = None
        active_prog_entries = conv

    sys_text = "\n\n".join(sys_entries)
    hist_texts = [e["text"] for e in hist_entries]
    active_req_text = active_req_entry["text"] if active_req_entry is not None else ""
    prog_texts = [e["text"] for e in active_prog_entries]
    closing_note = (
        footer.strip()
        if footer.strip()
        else ("Respond to the <ACTIVE_REQUEST> above." if active_req_entry is not None else "")
    )

    def _assemble(
        *,
        s_text: str,
        h_texts: list[str],
        omitted_hist: int,
        req_text: str,
        p_texts: list[str],
        omitted_prog: int,
        note: str,
        d_text: str = directive,
    ) -> str:
        sections: list[str] = []
        if d_text:
            sections.append(d_text)
        if s_text:
            sections.append(f"<SYSTEM_INSTRUCTIONS>\n{s_text}\n</SYSTEM_INSTRUCTIONS>")
        if h_texts or omitted_hist > 0:
            h_parts = [_HIST_DISCLAIMER]
            if omitted_hist > 0:
                h_parts.append(
                    f"[... {omitted_hist} earlier turns omitted to fit ACP prompt byte limit ...]"
                )
            if h_texts:
                h_parts.append("\n\n".join(h_texts))
            sections.append("<HISTORICAL_CONTEXT>\n" + "\n\n".join(h_parts) + "\n</HISTORICAL_CONTEXT>")
        if req_text:
            sections.append(f"<ACTIVE_REQUEST>\n{req_text}\n</ACTIVE_REQUEST>")
        if p_texts or omitted_prog > 0:
            p_parts = [_PROG_DISCLAIMER]
            if omitted_prog > 0:
                p_parts.append(f"[... {omitted_prog} earlier progress items omitted ...]")
            if p_texts:
                p_parts.append("\n\n".join(p_texts))
            sections.append(
                "<ACTIVE_REQUEST_PROGRESS>\n" + "\n\n".join(p_parts) + "\n</ACTIVE_REQUEST_PROGRESS>"
            )
        if note:
            sections.append(note)
        return "\n\n".join(sections)

    def _cur(
        *,
        h_texts: list[str] | None = None,
        omitted_hist: int = 0,
        p_texts: list[str] | None = None,
        omitted_prog: int = 0,
    ) -> str:
        return _assemble(
            s_text=sys_text,
            h_texts=hist_texts if h_texts is None else h_texts,
            omitted_hist=omitted_hist,
            req_text=active_req_text,
            p_texts=prog_texts if p_texts is None else p_texts,
            omitted_prog=omitted_prog,
            note=closing_note,
        )

    # Stage 0: fast path when full structured prompt already fits.
    full = _cur()
    if max_bytes <= 0 or _utf8_len(full) <= max_bytes:
        return full

    # Pathological tiny max_bytes where even the directive alone cannot fit.
    if directive and _utf8_len(directive) >= max_bytes:
        return _truncate_utf8_head(directive, max_bytes)

    # Stage 1: lossless-first compression of older historical tool outputs and oversized assistant turns.
    tool_idxs = [i for i, e in enumerate(hist_entries) if e["role"] == "tool"]
    if hist_entries:
        older_tool_idxs = tool_idxs[:-4] if len(tool_idxs) > 4 else []
        cutoff = tool_idxs[-4] if len(tool_idxs) > 4 else max(0, len(hist_entries) - 4)
        changed = False
        for i in older_tool_idxs:
            summ = _summarize_tool_output(hist_entries[i]["msg"], max_bytes=320)
            if _utf8_len(summ) < _utf8_len(hist_texts[i]):
                hist_texts[i] = summ
                changed = True
        for i in range(cutoff):
            if hist_entries[i]["role"] == "assistant" and _utf8_len(hist_texts[i]) > 1200:
                summ = _summarize_assistant_message(hist_entries[i]["msg"], max_bytes=600)
                if _utf8_len(summ) < _utf8_len(hist_texts[i]):
                    hist_texts[i] = summ
                    changed = True
        if changed:
            cand = _cur()
            if _utf8_len(cand) <= max_bytes:
                return cand

        recent_tool_idxs = tool_idxs[-4:]
        if recent_tool_idxs:
            changed_r = False
            for i in recent_tool_idxs:
                summ = _summarize_tool_output(hist_entries[i]["msg"], max_bytes=800)
                if _utf8_len(summ) < _utf8_len(hist_texts[i]):
                    hist_texts[i] = summ
                    changed_r = True
            if changed_r:
                cand = _cur()
                if _utf8_len(cand) <= max_bytes:
                    return cand

            changed_r2 = False
            for i in recent_tool_idxs:
                summ = _summarize_tool_output(hist_entries[i]["msg"], max_bytes=320)
                if _utf8_len(summ) < _utf8_len(hist_texts[i]):
                    hist_texts[i] = summ
                    changed_r2 = True
            for i in range(cutoff, len(hist_entries)):
                if hist_entries[i]["role"] == "assistant" and _utf8_len(hist_texts[i]) > 1200:
                    summ = _summarize_assistant_message(hist_entries[i]["msg"], max_bytes=600)
                    if _utf8_len(summ) < _utf8_len(hist_texts[i]):
                        hist_texts[i] = summ
                        changed_r2 = True
            if changed_r2:
                cand = _cur()
                if _utf8_len(cand) <= max_bytes:
                    return cand

    # Reserve directive untouched and trim only <SYSTEM_INSTRUCTIONS> when head crowds out the active tail.
    dir_bytes = (_utf8_len(directive) + 2) if directive else 0
    note_bytes = (_utf8_len(closing_note) + 2) if closing_note else 0
    rem_after_dir = max_bytes - dir_bytes - note_bytes
    if rem_after_dir < 120 and closing_note:
        closing_note = ""
        rem_after_dir = max_bytes - dir_bytes

    raw_tail_need = 0
    if active_req_text:
        raw_tail_need += _utf8_len(f"<ACTIVE_REQUEST>\n{active_req_text}\n</ACTIVE_REQUEST>")
    if prog_texts:
        p_block = _PROG_DISCLAIMER + "\n\n" + "\n\n".join(prog_texts)
        raw_tail_need += _utf8_len(f"<ACTIVE_REQUEST_PROGRESS>\n{p_block}\n</ACTIVE_REQUEST_PROGRESS>")
    if raw_tail_need > 0:
        tail_cap = int(max(0, rem_after_dir) * 0.5)
        tail_reserve = min(tail_cap, max(raw_tail_need, min(4096, int(max(0, rem_after_dir) * 0.35))))
    else:
        tail_reserve = 0
    sys_section_budget = max(0, rem_after_dir - tail_reserve)
    if sys_text:
        sys_wrap = _utf8_len("<SYSTEM_INSTRUCTIONS>\n\n</SYSTEM_INSTRUCTIONS>")
        if _utf8_len(sys_text) + sys_wrap > sys_section_budget:
            inner_budget = sys_section_budget - sys_wrap
            if inner_budget >= 24:
                sys_text = _clip_utf8_middle(sys_text, inner_budget, head_ratio=0.5)
            else:
                sys_text = ""

    cand = _cur()
    if _utf8_len(cand) <= max_bytes:
        return cand

    def _compress_progress_older(*, keep_hist: bool, omitted_h: int) -> bool:
        prog_tool_idxs = [i for i, e in enumerate(active_prog_entries) if e["role"] == "tool"]
        for keep_recent in (2, 1):
            older_p_tools = prog_tool_idxs[:-keep_recent] if len(prog_tool_idxs) > keep_recent else []
            p_cutoff = (
                prog_tool_idxs[-keep_recent]
                if len(prog_tool_idxs) > keep_recent
                else max(0, len(active_prog_entries) - keep_recent)
            )
            p_changed = False
            for i in older_p_tools:
                summ = _summarize_tool_output(active_prog_entries[i]["msg"], max_bytes=320)
                if _utf8_len(summ) < _utf8_len(prog_texts[i]):
                    prog_texts[i] = summ
                    p_changed = True
            for i in range(p_cutoff):
                if active_prog_entries[i]["role"] == "assistant" and _utf8_len(prog_texts[i]) > 1200:
                    summ = _summarize_assistant_message(active_prog_entries[i]["msg"], max_bytes=600)
                    if _utf8_len(summ) < _utf8_len(prog_texts[i]):
                        prog_texts[i] = summ
                        p_changed = True
            if p_changed:
                cand = _cur(h_texts=None if keep_hist else [], omitted_hist=omitted_h)
                if _utf8_len(cand) <= max_bytes:
                    return True
        return False

    # Stage 2: drop oldest <HISTORICAL_CONTEXT> entries while keeping tool-call/result pairs intact.
    # If active progress alone exceeds the remaining budget, compress oversized progress tool outputs first
    # so one giant active tool dump does not wipe out otherwise-fitting historical context.
    if active_prog_entries and _utf8_len(_cur(h_texts=[], omitted_hist=len(hist_entries))) > max_bytes:
        if _compress_progress_older(keep_hist=True, omitted_h=0):
            return _cur()
        prog_tool_idxs = [i for i, e in enumerate(active_prog_entries) if e["role"] == "tool"]
        fixed_bytes = _utf8_len(
            _assemble(
                s_text=sys_text,
                h_texts=[],
                omitted_hist=0,
                req_text=active_req_text,
                p_texts=[],
                omitted_prog=0,
                note=closing_note,
            )
        )
        per_tool_cap = max(320, int(max(0, max_bytes - fixed_bytes) * 0.5))
        capped_any = False
        for i in prog_tool_idxs:
            if _utf8_len(prog_texts[i]) > per_tool_cap:
                summ = _summarize_tool_output(active_prog_entries[i]["msg"], max_bytes=per_tool_cap)
                if _utf8_len(summ) < _utf8_len(prog_texts[i]):
                    prog_texts[i] = summ
                    capped_any = True
        if capped_any:
            cand = _cur()
            if _utf8_len(cand) <= max_bytes:
                return cand

    if hist_entries:
        without_hist = _cur(h_texts=[], omitted_hist=len(hist_entries))
        if _utf8_len(without_hist) <= max_bytes:
            hist_budget = max_bytes - _utf8_len(without_hist) - 2
            kept_count = 0
            used = 0
            for idx in range(len(hist_texts) - 1, -1, -1):
                cost = _utf8_len(hist_texts[idx]) + (2 if kept_count > 0 else 0)
                if used + cost <= hist_budget:
                    used += cost
                    kept_count += 1
                else:
                    break
            start_idx = len(hist_entries) - kept_count
            while start_idx < len(hist_entries):
                while start_idx < len(hist_entries) and hist_entries[start_idx]["role"] == "tool":
                    start_idx += 1
                dropped_cids = {
                    cid
                    for e in hist_entries[:start_idx]
                    for cid in e["tool_call_ids"]
                }
                kept_h_texts: list[str] = []
                extra_dropped = 0
                for e, t in zip(hist_entries[start_idx:], hist_texts[start_idx:]):
                    if e["role"] == "tool" and e["tool_call_id"] in dropped_cids:
                        extra_dropped += 1
                        continue
                    kept_h_texts.append(t)
                omitted_h = start_idx + extra_dropped
                cand = _cur(h_texts=kept_h_texts, omitted_hist=omitted_h)
                if _utf8_len(cand) <= max_bytes:
                    return cand
                if start_idx >= len(hist_entries):
                    break
                start_idx += 1
            return without_hist

    # Stage 3: compress/trim <ACTIVE_REQUEST_PROGRESS> while pinning <ACTIVE_REQUEST>.
    omitted_hist = len(hist_entries)
    if omitted_hist > 0:
        skel_with_h = _cur(h_texts=[], omitted_hist=omitted_hist, p_texts=[], omitted_prog=0)
        if _utf8_len(skel_with_h) > max_bytes - 80:
            omitted_hist = 0

    if active_prog_entries and _compress_progress_older(keep_hist=False, omitted_h=omitted_hist):
        return _cur(h_texts=[], omitted_hist=omitted_hist)

    base_skel = _assemble(
        s_text=sys_text,
        h_texts=[],
        omitted_hist=omitted_hist,
        req_text="",
        p_texts=[],
        omitted_prog=0,
        note=closing_note,
    )
    base_bytes = _utf8_len(base_skel)
    avail_tail = max(0, max_bytes - base_bytes)
    with_probe_req = _assemble(
        s_text=sys_text,
        h_texts=[],
        omitted_hist=omitted_hist,
        req_text=" ",
        p_texts=[],
        omitted_prog=0,
        note=closing_note,
    )
    req_wrap = _utf8_len(with_probe_req) - base_bytes - 1
    req_need = (req_wrap + _utf8_len(active_req_text)) if active_req_text else 0

    if not active_prog_entries:
        if active_req_text and req_need > avail_tail:
            inner_req = max(0, avail_tail - req_wrap)
            active_req_text = _clip_utf8_middle(active_req_text, inner_req) if inner_req >= 6 else ""
        result = _cur(h_texts=[], omitted_hist=omitted_hist)
    else:
        if active_req_text:
            reserve_prog = min(4096, avail_tail // 3)
            if req_need > max(0, avail_tail - reserve_prog):
                raw_prog_bytes = _utf8_len(
                    "<ACTIVE_REQUEST_PROGRESS>\n"
                    + _PROG_DISCLAIMER
                    + "\n\n"
                    + "\n\n".join(prog_texts)
                    + "\n</ACTIVE_REQUEST_PROGRESS>"
                )
                req_budget = min(req_need, max(int(avail_tail * 0.65), avail_tail - raw_prog_bytes))
                inner_req = max(0, req_budget - req_wrap)
                active_req_text = _clip_utf8_middle(active_req_text, inner_req) if inner_req >= 6 else ""

        cand_full_prog = _cur(h_texts=[], omitted_hist=omitted_hist)
        if _utf8_len(cand_full_prog) <= max_bytes:
            return cand_full_prog

        prog_skel = _cur(
            h_texts=[],
            omitted_hist=omitted_hist,
            p_texts=[],
            omitted_prog=len(active_prog_entries),
        )
        prog_budget = max_bytes - _utf8_len(prog_skel) - 2
        kept_indices: list[int] = []
        used = 0
        stop_idx = -1
        for idx in range(len(prog_texts) - 1, -1, -1):
            cost = _utf8_len(prog_texts[idx]) + (2 if kept_indices else 0)
            if used + cost <= prog_budget:
                used += cost
                kept_indices.append(idx)
            else:
                stop_idx = idx
                break
        kept_indices.reverse()

        kept_p_texts = [prog_texts[i] for i in kept_indices]
        if stop_idx >= 0 and (
            not kept_indices or all(active_prog_entries[k]["is_note"] for k in kept_indices)
        ):
            rem_prog = prog_budget - used - (2 if kept_p_texts else 0)
            if rem_prog < 40 and kept_p_texts and prog_budget >= 40:
                kept_indices = []
                kept_p_texts = []
                rem_prog = prog_budget
            if rem_prog >= 8:
                prefix_items: list[int] = []
                prefix_texts: list[str] = []
                if (
                    active_prog_entries[stop_idx]["role"] == "tool"
                    and stop_idx > 0
                    and active_prog_entries[stop_idx - 1]["role"] == "assistant"
                ):
                    call_text = prog_texts[stop_idx - 1]
                    call_cost = _utf8_len(call_text) + 2
                    if call_cost <= rem_prog // 4 and (rem_prog - call_cost) >= 80:
                        prefix_items.append(stop_idx - 1)
                        prefix_texts.append(call_text)
                        rem_prog -= call_cost
                entry_msg = active_prog_entries[stop_idx]["msg"]
                if active_prog_entries[stop_idx]["role"] == "tool":
                    clipped = _summarize_tool_output(entry_msg, max_bytes=rem_prog)
                else:
                    clipped = _clip_utf8_middle(prog_texts[stop_idx], rem_prog)
                if clipped:
                    kept_indices = prefix_items + [stop_idx] + kept_indices
                    kept_p_texts = prefix_texts + [clipped] + kept_p_texts

        if kept_indices and kept_indices[0] > 0:
            dropped_p_cids = {
                cid
                for e in active_prog_entries[: kept_indices[0]]
                for cid in e["tool_call_ids"]
            }
            filtered_idx: list[int] = []
            filtered_texts: list[str] = []
            for ki, kt in zip(kept_indices, kept_p_texts):
                ent = active_prog_entries[ki]
                if ent["role"] == "tool" and ent["tool_call_id"] in dropped_p_cids:
                    continue
                filtered_idx.append(ki)
                filtered_texts.append(kt)
            if any(not active_prog_entries[ki]["is_note"] for ki in filtered_idx):
                kept_indices = filtered_idx
                kept_p_texts = filtered_texts

        omitted_prog = len(active_prog_entries) - len(kept_indices)
        result = _cur(h_texts=[], omitted_hist=omitted_hist, p_texts=kept_p_texts, omitted_prog=omitted_prog)
        while _utf8_len(result) > max_bytes and kept_p_texts:
            kept_p_texts.pop(0)
            omitted_prog += 1
            result = _cur(h_texts=[], omitted_hist=omitted_hist, p_texts=kept_p_texts, omitted_prog=omitted_prog)

    if max_bytes > 0 and _utf8_len(result) > max_bytes:
        if directive and _utf8_len(directive) <= max_bytes:
            rem = max_bytes - _utf8_len(directive)
            tail_src = active_req_text or sys_text
            if rem > 4 and tail_src:
                result = directive + "\n\n" + _clip_utf8_middle(tail_src, rem - 2)
            else:
                result = directive
        if _utf8_len(result) > max_bytes:
            result = _truncate_utf8_head(result, max_bytes)
    return result


def render_bridge_prompt(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    backend: str = "",
    max_chars: int = 160_000,
    max_bytes: int | None = None,
) -> str:
    """Render OpenAI chat messages and optional FreeHand tool bridge instructions into one clean prompt."""
    if backend == "agy-sub" or max_bytes is not None:
        limit = _resolve_agy_prompt_max_bytes(max_bytes)
        if tools:
            header = _build_tool_protocol_block(tools)
            footer = (
                "Respond to the <ACTIVE_REQUEST> above. If you need a FreeHand tool, output ONLY the "
                "`freehand-tool-call` fenced block."
            )
        elif backend == "agy-sub":
            header = "Reply directly to the conversation below. Do not enter plan mode or invoke host tools."
            footer = ""
        else:
            header = ""
            footer = ""
        return _render_structured_prompt(messages, directive=header, footer=footer, max_bytes=limit)

    rendered: list[list[str]] = []
    for msg in messages:
        if isinstance(msg, dict):
            kind, block = _render_message(msg)
            rendered.append([kind, block])

    header_parts: list[str] = []
    if tools:
        header_parts.append(_build_tool_protocol_block(tools))
    footer = (
        "\n\nRespond to the latest message above. If you need a FreeHand tool, output ONLY the "
        "`freehand-tool-call` fenced block."
        if tools
        else ""
    )

    def _assemble() -> str:
        body = "\n\n".join(entry[1] for entry in rendered)
        prefix = ("\n\n".join(header_parts) + "\n\n---\n\n") if header_parts else ""
        return f"{prefix}{body}{footer}"

    prompt = _assemble()
    if max_chars > 0 and len(prompt) > max_chars:
        # Trim oldest middle tool outputs first so the system prompt and latest turns stay intact.
        keep_tail = min(4, len(rendered))
        cutoff = max(1, len(rendered) - keep_tail)
        for idx in range(cutoff):
            if rendered[idx][0] == "tool" and len(rendered[idx][1]) > 500:
                rendered[idx][1] = rendered[idx][1][:480] + "\n…[older tool output trimmed]"
                prompt = _assemble()
                if len(prompt) <= max_chars:
                    break
        if len(prompt) > max_chars:
            for idx in range(1, cutoff):
                if len(rendered[idx][1]) > 360:
                    rendered[idx][1] = rendered[idx][1][:340] + "\n…[trimmed]"
                    prompt = _assemble()
                    if len(prompt) <= max_chars:
                        break
    return prompt


def _normalize_single_call(obj: Any, allowed_tools: set[str] | None) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    name = str(obj.get("name") or "").strip()
    if not name:
        return None
    if allowed_tools is not None and name not in allowed_tools:
        return None
    raw_args = obj.get("arguments")
    if raw_args is None:
        args_obj: dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        args_obj = raw_args
    elif isinstance(raw_args, str):
        try:
            decoded = json.loads(raw_args)
        except ValueError:
            return None
        if not isinstance(decoded, dict):
            return None
        args_obj = decoded
    else:
        return None
    return {
        "id": f"call_{uuid.uuid4().hex[:12]}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args_obj, ensure_ascii=False),
        },
    }


def parse_tool_calls(
    raw_text: str,
    *,
    allowed_tools: set[str] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Extract strict fenced `freehand-tool-call` blocks into OpenAI `tool_calls` objects."""
    text = str(raw_text or "")
    matches = list(_TOOL_FENCE_RE.finditer(text))
    if not matches:
        return text, []

    calls: list[dict[str, Any]] = []
    spans_to_strip: list[tuple[int, int]] = []
    for match in matches:
        body = match.group(1).strip()
        if not body:
            continue
        try:
            parsed = json.loads(body)
        except ValueError:
            continue
        batch = parsed if isinstance(parsed, list) else [parsed]
        block_calls: list[dict[str, Any]] = []
        valid_block = bool(batch)
        for item in batch:
            norm = _normalize_single_call(item, allowed_tools)
            if norm is None:
                valid_block = False
                break
            block_calls.append(norm)
        if valid_block:
            calls.extend(block_calls)
            spans_to_strip.append(match.span())

    if not calls:
        return text, []
    pieces: list[str] = []
    cursor = 0
    for start, end in spans_to_strip:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    remaining = "".join(pieces).strip()
    return remaining, calls


def _estimate_usage(prompt_chars: int, text: str, tool_calls: list[dict[str, Any]]) -> dict[str, Any]:
    comp_chars = len(text) + sum(len(json.dumps(tc, ensure_ascii=False)) for tc in tool_calls)
    p_tok = (max(0, int(prompt_chars)) + 3) // 4
    c_tok = (comp_chars + 3) // 4
    return {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}


def map_acp_usage(
    acp_usage: dict[str, Any] | None,
    *,
    fallback_prompt_chars: int = 0,
    text: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Map ACP `result.usage` counters into OpenAI Chat Completions `usage` fields."""
    if not isinstance(acp_usage, dict) or not acp_usage:
        return _estimate_usage(fallback_prompt_chars, text, list(tool_calls or []))
    inp = int(acp_usage.get("inputTokens") or acp_usage.get("input_tokens") or 0)
    out = int(acp_usage.get("outputTokens") or acp_usage.get("output_tokens") or 0)
    cached = int(acp_usage.get("cachedReadTokens") or acp_usage.get("cached_read_tokens") or 0)
    written = int(acp_usage.get("cachedWriteTokens") or acp_usage.get("cached_write_tokens") or 0)
    thought = int(acp_usage.get("thoughtTokens") or acp_usage.get("thought_tokens") or 0)
    total = int(acp_usage.get("totalTokens") or acp_usage.get("total_tokens") or 0)
    if inp == 0 and out == 0 and cached == 0 and total == 0:
        return _estimate_usage(fallback_prompt_chars, text, list(tool_calls or []))
    # Match FreeHand Chat.usage() invariant (prompt_tokens >= cached_tokens) when ACP reports them disjointly.
    if cached > 0 and (total == inp + cached + out or cached > inp):
        prompt_tokens = inp + cached
    else:
        prompt_tokens = inp
    usage: dict[str, Any] = {
        "prompt_tokens": max(0, prompt_tokens),
        "completion_tokens": max(0, out),
        "total_tokens": max(0, total or (prompt_tokens + out)),
    }
    if cached > 0 or written > 0:
        usage["prompt_tokens_details"] = {
            "cached_tokens": max(0, cached),
            "cache_write_tokens": max(0, written),
        }
    if thought > 0:
        usage["completion_tokens_details"] = {"reasoning_tokens": max(0, thought)}
    return usage


def build_completion_payload(
    model: str,
    text: str,
    tool_calls: list[dict[str, Any]],
    *,
    prompt_chars: int = 0,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a non-streaming OpenAI Chat Completions JSON response."""
    finish_reason = "tool_calls" if tool_calls else "stop"
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage if isinstance(usage, dict) else _estimate_usage(prompt_chars, text, tool_calls),
    }


def _sse_event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def iter_completion_sse(
    model: str,
    text: str,
    tool_calls: list[dict[str, Any]],
    *,
    prompt_chars: int = 0,
    usage: dict[str, Any] | None = None,
) -> Iterator[bytes]:
    """Yield exact OpenAI Chat Completions SSE chunks ending with `data: [DONE]`."""
    cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    finish_reason = "tool_calls" if tool_calls else "stop"

    yield _sse_event({
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
    })
    if text:
        yield _sse_event({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        })
    for idx, tc in enumerate(tool_calls):
        fn = tc.get("function") or {}
        yield _sse_event({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": idx,
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": fn.get("name") or "",
                            "arguments": fn.get("arguments") or "{}",
                        },
                    }]
                },
                "finish_reason": None,
            }],
        })
    yield _sse_event({
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": usage if isinstance(usage, dict) else _estimate_usage(prompt_chars, text, tool_calls),
    })
    yield b"data: [DONE]\n\n"


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2.0)


def _extract_event_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if isinstance(value.get("content"), (str, list, dict)):
            return _extract_event_text(value["content"])
        if isinstance(value.get("message"), (str, list, dict)):
            return _extract_event_text(value["message"])
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict) and item.get("type") in (None, "text", "output_text", "input_text"):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return ""


def _raise_cli_error(backend: str, returncode: int, detail: str) -> None:
    snippet = " ".join((detail or "").split())[:300]
    if _AUTH_HINT_RE.search(snippet):
        raise BridgeError(
            f"{backend} requires an active local subscription login ({snippet}).",
            code="SUBSCRIPTION_AUTH_REQUIRED",
            status=401,
        )
    raise BridgeError(
        f"{backend} exited with code {returncode}: {snippet or 'no output'}",
        code="CLI_FAILED",
        status=502,
    )


def _run_subprocess_text(
    argv: list[str],
    *,
    backend: str,
    cwd: str,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        raise BridgeError(f"{backend} executable not found: {argv[0]}", code="CLI_NOT_FOUND", status=400) from None
    except OSError as exc:
        raise BridgeError(f"{backend} failed to start: {exc}", code="CLI_FAILED", status=502) from None
    try:
        out, err = proc.communicate(input=stdin_text, timeout=max(1.0, float(timeout_s)))
    except subprocess.TimeoutExpired:
        _terminate_process(proc)
        raise BridgeError(f"{backend} timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504) from None
    return proc.returncode, out or "", err or ""


# ---------------------------------------------------------------------------
# Backend 1: agy-sub (ACP v1 stdio JSON-RPC)
# ---------------------------------------------------------------------------


def discover_agy_models(
    timeout: float = 8.0,
    *,
    binary: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Read-only model discovery via `agy models` (never sends a prompt or leaks API keys)."""
    now = time.monotonic()
    if use_cache:
        with _BRIDGE_LOCK:
            cached = _MODELS_CACHE.get("agy-sub")
            if cached and (now - cached[0]) < MODELS_CACHE_TTL_S:
                return {"ok": True, "models": list(cached[1]), "cached": True, "error": ""}
    try:
        exe = _resolve_binary("agy-sub", binary)
    except BridgeError as exc:
        return {"ok": False, "models": [], "cached": False, "error": str(exc)}
    try:
        rc, out, err = _run_subprocess_text(
            [exe, "models"],
            backend="agy-sub",
            cwd=tempfile.gettempdir(),
            env=build_clean_env(),
            timeout_s=timeout,
        )
    except BridgeError as exc:
        return {"ok": False, "models": [], "cached": False, "error": str(exc)}
    if rc != 0:
        return {"ok": False, "models": [], "cached": False, "error": (err or out).strip()[:240]}
    models: list[str] = []
    seen: set[str] = set()
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("fetching"):
            continue
        tok = stripped.split()[0]
        if _MODEL_ID_RE.match(tok) and tok not in seen:
            seen.add(tok)
            models.append(tok)
    if use_cache and models:
        with _BRIDGE_LOCK:
            _MODELS_CACHE["agy-sub"] = (now, list(models))
    return {"ok": bool(models), "models": models, "cached": False, "error": "" if models else "No models listed."}


def _extract_config_options(raw_opts: Any) -> tuple[dict[str, list[dict[str, str]]], dict[str, str]]:
    """Normalize ACP `configOptions` into keyed option lists and current values."""
    options: dict[str, list[dict[str, str]]] = {"model": [], "thought_level": [], "mode": []}
    current: dict[str, str] = {"model": "", "thought_level": "", "mode": ""}
    if not isinstance(raw_opts, list):
        return options, current
    for opt in raw_opts:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or opt.get("category") or "").strip()
        cat = str(opt.get("category") or oid).strip()
        key = cat if cat in options else (oid if oid in options else oid)
        if not key:
            continue
        options.setdefault(key, [])
        if opt.get("currentValue") is not None:
            current[key] = str(opt["currentValue"])
        for choice in opt.get("options") or []:
            if isinstance(choice, dict) and choice.get("value") is not None:
                val = str(choice["value"])
                options[key].append({"value": val, "name": str(choice.get("name") or val)})
    return options, current


def _extract_available_models(sess: dict[str, Any], cfg_opts: dict[str, list[dict[str, str]]]) -> tuple[
    list[dict[str, str]], str
]:
    models_obj = sess.get("models") if isinstance(sess.get("models"), dict) else {}
    avail: list[dict[str, str]] = []
    for item in models_obj.get("availableModels") or []:
        if isinstance(item, dict) and item.get("modelId"):
            mid = str(item["modelId"])
            avail.append({"modelId": mid, "name": str(item.get("name") or mid)})
    if not avail:
        for opt in cfg_opts.get("model") or []:
            avail.append({"modelId": opt["value"], "name": opt["name"]})
    current_id = str(models_obj.get("currentModelId") or "")
    return avail, current_id


def _apply_acp_model_and_effort(
    rpc: Callable[[str, dict[str, Any]], dict[str, Any]],
    session_id: str,
    model_id: str,
    effort: str,
    *,
    config_options: dict[str, list[dict[str, str]]],
    raw_config_options: Any = None,
    available_model_ids: set[str] | None = None,
) -> tuple[str, str]:
    """Apply model and optional thought_level using `session/set_config_option` or `session/set_model`."""
    model_opt_id = "model"
    thought_opt_id = "thought_level"
    if isinstance(raw_config_options, list):
        for opt in raw_config_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or "")
            cat = str(opt.get("category") or "")
            if (cat == "model" or oid == "model") and oid:
                model_opt_id = oid
            elif (cat == "thought_level" or oid == "thought_level") and oid:
                thought_opt_id = oid

    base_values = {o["value"] for o in (config_options.get("model") or []) if o.get("value")}
    level_values = {o["value"] for o in (config_options.get("thought_level") or []) if o.get("value")}
    chosen_model = str(model_id or "").strip()
    chosen_effort = str(effort or "").strip().lower()
    if chosen_model == "default":
        chosen_model = ""
    if chosen_effort == "none":
        chosen_effort = ""

    target_model = chosen_model
    target_effort = chosen_effort
    # Decompose combined slugs (e.g. gemini-4-neon-low) when base family + thought_level are advertised.
    if target_model and base_values and target_model not in base_values:
        for lvl in _THOUGHT_LEVELS:
            suffix = f"-{lvl}"
            if target_model.endswith(suffix):
                candidate_base = target_model[: -len(suffix)]
                if candidate_base in base_values and (not level_values or lvl in level_values):
                    target_model = candidate_base
                    if not target_effort:
                        target_effort = lvl
                    break

    applied_model = ""
    applied_effort = ""
    if target_model:
        use_set_model = bool(
            base_values and target_model not in base_values
            and available_model_ids and target_model in available_model_ids
        )
        if use_set_model:
            rpc("session/set_model", {"sessionId": session_id, "modelId": target_model})
        else:
            try:
                rpc("session/set_config_option", {
                    "sessionId": session_id,
                    "configId": model_opt_id,
                    "value": target_model,
                })
            except BridgeError as exc:
                if exc.code in ("SUBSCRIPTION_AUTH_REQUIRED", "CLI_TIMEOUT"):
                    raise
                rpc("session/set_model", {"sessionId": session_id, "modelId": target_model})
        applied_model = target_model

    if target_effort and (not level_values or target_effort in level_values):
        try:
            rpc("session/set_config_option", {
                "sessionId": session_id,
                "configId": thought_opt_id,
                "value": target_effort,
            })
            applied_effort = target_effort
        except BridgeError as exc:
            if exc.code in ("SUBSCRIPTION_AUTH_REQUIRED", "CLI_TIMEOUT"):
                raise
    return applied_model, applied_effort


def _acp_stdio_replay_session(
    argv: list[str],
    *,
    backend: str,
    prompt: str | None,
    model_id: str = "default",
    effort: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    env: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run one ACP v1 stdio Replay session; when `prompt` is None, perform handshake & catalog probe only."""
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    collected: list[str] = []
    stderr_lines: list[str] = []
    proc_env = env if env is not None else build_clean_env()

    with tempfile.TemporaryDirectory(prefix=f"fh-{backend}-") as tmpdir:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=tmpdir,
                env=proc_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError:
            raise BridgeError(f"{backend} executable not found: {argv[0]}", code="CLI_NOT_FOUND", status=400) from None
        except OSError as exc:
            raise BridgeError(f"{backend} ACP failed to start: {exc}", code="CLI_FAILED", status=502) from None

        msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        msg_queue.put(obj)
            finally:
                msg_queue.put(None)

        def _read_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                if len(stderr_lines) < 40:
                    stderr_lines.append(line.rstrip("\r\n"))

        t_out = threading.Thread(target=_read_stdout, name=f"fh-{backend}-out", daemon=True)
        t_err = threading.Thread(target=_read_stderr, name=f"fh-{backend}-err", daemon=True)
        t_out.start()
        t_err.start()

        def _send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except OSError as exc:
                raise BridgeError(f"{backend} ACP stdin closed: {exc}", code="CLI_PROTOCOL_ERROR", status=502) from None

        def _handle_server_request(msg: dict[str, Any]) -> None:
            rid = msg.get("id")
            method = str(msg.get("method") or "")
            if method == "session/request_permission":
                _send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": {"outcome": "cancelled"}}})
            else:
                _send({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": f"Method not supported: {method}"},
                })

        next_id = 1

        def _rpc(method: str, params: dict[str, Any], *, collect_text: bool = False) -> dict[str, Any]:
            nonlocal next_id
            req_id = next_id
            next_id += 1
            _send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeError(f"{backend} timed out during {method}.", code="CLI_TIMEOUT", status=504)
                try:
                    msg = msg_queue.get(timeout=min(remaining, 0.5))
                except queue.Empty:
                    continue
                if msg is None:
                    err_tail = " ".join(stderr_lines[-5:]).strip()
                    if _AUTH_HINT_RE.search(err_tail):
                        raise BridgeError(
                            f"{backend} requires local login ({err_tail}).",
                            code="SUBSCRIPTION_AUTH_REQUIRED",
                            status=401,
                        )
                    raise BridgeError(
                        f"{backend} ACP server closed before responding to {method}."
                        + (f" ({err_tail})" if err_tail else ""),
                        code="CLI_PROTOCOL_ERROR",
                        status=502,
                    )
                if "method" in msg and "id" in msg:
                    _handle_server_request(msg)
                    continue
                if "method" in msg and "id" not in msg:
                    if collect_text and msg.get("method") == "session/update":
                        params_obj = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                        update = params_obj.get("update") if isinstance(params_obj.get("update"), dict) else {}
                        if update.get("sessionUpdate") == "agent_message_chunk":
                            content = update.get("content") if isinstance(update.get("content"), dict) else {}
                            if content.get("type") == "text" and isinstance(content.get("text"), str):
                                collected.append(content["text"])
                    continue
                if msg.get("id") == req_id:
                    if "error" in msg and isinstance(msg["error"], dict):
                        err_obj = msg["error"]
                        code_val = err_obj.get("code")
                        message = str(err_obj.get("message") or "ACP error")
                        if code_val == -32000 or _AUTH_HINT_RE.search(message):
                            raise BridgeError(
                                f"{backend} authentication required: {message}",
                                code="SUBSCRIPTION_AUTH_REQUIRED",
                                status=401,
                            )
                        raise BridgeError(
                            f"{backend} {method} failed ({code_val}): {message}",
                            code="CLI_PROTOCOL_ERROR",
                            status=502,
                        )
                    res = msg.get("result")
                    return res if isinstance(res, dict) else {}

        try:
            init = _rpc("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "freehand-sub-bridge", "version": "1.0"},
            })
            if init.get("protocolVersion") != 1:
                raise BridgeError(
                    f"{backend} returned unsupported ACP protocolVersion {init.get('protocolVersion')!r}.",
                    code="CLI_PROTOCOL_ERROR",
                    status=502,
                )
            agent_caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
            mcp_caps = agent_caps.get("mcpCapabilities")
            if not isinstance(mcp_caps, dict):
                mcp_caps = agent_caps.get("mcp_capabilities")
            supports_http_mcp = bool(isinstance(mcp_caps, dict) and mcp_caps.get("http") is True)
            auth_methods = init.get("authMethods") if isinstance(init.get("authMethods"), list) else []
            agent_info = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}

            sess = _rpc("session/new", {"cwd": tmpdir, "mcpServers": []})
            session_id = str(sess.get("sessionId") or "")
            if not session_id:
                raise BridgeError(f"{backend} session/new omitted sessionId.", code="CLI_PROTOCOL_ERROR", status=502)

            raw_cfg_opts = sess.get("configOptions")
            cfg_opts, cur_cfg = _extract_config_options(raw_cfg_opts)
            avail_models, current_model_id = _extract_available_models(sess, cfg_opts)
            model_ids = [m["modelId"] for m in avail_models]

            if (model_id and model_id != "default") or effort:
                _apply_acp_model_and_effort(
                    _rpc,
                    session_id,
                    model_id,
                    effort,
                    config_options=cfg_opts,
                    raw_config_options=raw_cfg_opts,
                    available_model_ids=set(model_ids),
                )

            meta: dict[str, Any] = {
                "agent_info": agent_info,
                "supports_http_mcp": supports_http_mcp,
                "auth_methods": auth_methods,
                "available_models": avail_models,
                "models": model_ids,
                "current_model_id": current_model_id,
                "config_options": cfg_opts,
                "current_config": cur_cfg,
                "usage": None,
            }
            if prompt is None:
                return "", meta

            prompt_res = _rpc(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
                collect_text=True,
            )
            if isinstance(prompt_res.get("usage"), dict):
                meta["usage"] = prompt_res["usage"]
            return "".join(collected), meta
        finally:
            _terminate_process(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)


def _agy_acp_session(
    prompt: str | None,
    *,
    model_id: str = "default",
    effort: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> tuple[str, list[str]]:
    """Run one ACP v1 Replay session against `agy acp`; when `prompt` is None, perform probe only."""
    exe = _resolve_binary("agy-sub", binary)
    argv = [
        exe,
        "acp",
        "--sandbox",
        "--include-default-customizations=false",
        "--disable-telemetry",
        "--stdio",
    ]
    text, meta = _acp_stdio_replay_session(
        argv,
        backend="agy-sub",
        prompt=prompt,
        model_id=model_id,
        effort=effort,
        timeout_s=timeout_s,
        env=build_clean_env(loopback_no_proxy=True),
    )
    return text, list(meta.get("models") or [])


def probe_agy_acp_catalog(
    timeout: float = 12.0,
    *,
    binary: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Discover live models, thought_level options, auth methods, and HTTP MCP capability from `agy acp`."""
    now = time.monotonic()
    try:
        exe = _resolve_binary("agy-sub", binary)
    except BridgeError as exc:
        return {
            "ok": False,
            "source": "unavailable",
            "cached": False,
            "supports_http_mcp": False,
            "agent_info": {},
            "auth_methods": [],
            "available_models": [],
            "models": [],
            "current_model_id": "",
            "config_options": {"model": [], "thought_level": [], "mode": []},
            "current_config": {"model": "", "thought_level": "", "mode": ""},
            "error": str(exc),
        }

    if not force_refresh:
        with _BRIDGE_LOCK:
            cached = _ACP_CATALOG_CACHE.get(exe)
            if cached and (now - cached[0]) < MODELS_CACHE_TTL_S:
                return {**cached[1], "cached": True}

    argv = [
        exe,
        "acp",
        "--sandbox",
        "--include-default-customizations=false",
        "--disable-telemetry",
        "--stdio",
    ]
    try:
        _text, meta = _acp_stdio_replay_session(
            argv,
            backend="agy-sub",
            prompt=None,
            timeout_s=timeout,
            env=build_clean_env(loopback_no_proxy=True),
        )
        catalog: dict[str, Any] = {
            "ok": True,
            "source": "acp",
            "cached": False,
            "supports_http_mcp": bool(meta.get("supports_http_mcp")),
            "agent_info": dict(meta.get("agent_info") or {}),
            "auth_methods": list(meta.get("auth_methods") or []),
            "available_models": list(meta.get("available_models") or []),
            "models": list(meta.get("models") or []),
            "current_model_id": str(meta.get("current_model_id") or ""),
            "config_options": dict(meta.get("config_options") or {"model": [], "thought_level": [], "mode": []}),
            "current_config": dict(meta.get("current_config") or {"model": "", "thought_level": "", "mode": ""}),
            "error": "",
        }
        with _BRIDGE_LOCK:
            _ACP_CATALOG_CACHE[exe] = (now, catalog)
        return dict(catalog)
    except BridgeError as exc:
        fb = discover_agy_models(timeout=min(timeout, 8.0), binary=exe, use_cache=not force_refresh)
        fb_models = list(fb.get("models") or [])
        return {
            "ok": bool(fb_models),
            "source": "cli_fallback",
            "cached": bool(fb.get("cached")),
            "supports_http_mcp": False,
            "agent_info": {},
            "auth_methods": [],
            "available_models": [{"modelId": m, "name": m} for m in fb_models],
            "models": fb_models,
            "current_model_id": "",
            "config_options": {"model": [], "thought_level": [], "mode": []},
            "current_config": {"model": "", "thought_level": "", "mode": ""},
            "error": str(exc) if not fb_models else "",
        }


def run_agy_acp(
    prompt: str,
    *,
    model_id: str = "default",
    effort: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    text, _models = _agy_acp_session(prompt, model_id=model_id, effort=effort, timeout_s=timeout_s, binary=binary)
    return text


# ---------------------------------------------------------------------------
# Backend 1b: Persistent agy-sub Parked-MCP Engine + Loopback HTTP MCP Server
# ---------------------------------------------------------------------------


def _canonical_msg_hash(msg: dict[str, Any]) -> str:
    role = str(msg.get("role") or "user").lower()
    content = _extract_content_text(msg.get("content"))
    if role == "assistant":
        content = content.strip()
    call_id = str(msg.get("tool_call_id") or "")
    tcs: list[list[str]] = []
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        tcs.append([str(tc.get("id") or ""), str(fn.get("name") or ""), str(fn.get("arguments") or "{}")])
    blob = json.dumps([role, content, call_id, tcs], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_note_message(msg: dict[str, Any]) -> bool:
    if str(msg.get("role") or "").lower() != "user":
        return False
    text = _extract_content_text(msg.get("content")).lstrip()
    return text.startswith("[status]") or text.startswith("[harness]")


def _openai_tools_to_mcp(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        schema = params if isinstance(params, dict) else {"type": "object", "properties": {}}
        out.append({
            "name": name,
            "description": str(fn.get("description") or f"FreeHand tool `{name}`"),
            "inputSchema": schema,
        })
    return out


def _is_freehand_mcp_permission(params: dict[str, Any]) -> bool:
    """Return True strictly for tool calls targeting the `freehand` MCP server; deny all built-in tools."""
    tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else params.get("tool_call")
    if not isinstance(tc, dict):
        tc = params
    raw_name = str(tc.get("name") or tc.get("toolName") or "").strip()
    name_low = raw_name.lower()
    raw_args = tc.get("rawInput")
    if raw_args is None:
        raw_args = tc.get("raw_input")
    if raw_args is None:
        raw_args = tc.get("args")
    if raw_args is None:
        raw_args = tc.get("arguments")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            raw_args = {}
    args_dict = raw_args if isinstance(raw_args, dict) else {}

    if name_low in _BUILTIN_DENY_TOOLS:
        return False
    if name_low.startswith(("mcp__freehand__", "freehand__", "freehand:", "freehand/")):
        return True
    if name_low == "call_mcp_tool" or "call_mcp_tool" in name_low:
        srv = str(
            args_dict.get("ServerName")
            or args_dict.get("serverName")
            or args_dict.get("server_name")
            or args_dict.get("server")
            or ""
        ).strip().lower()
        return srv == _FREEHAND_MCP_NAME
    return False


def _permission_response(params: dict[str, Any]) -> dict[str, Any]:
    options = params.get("options") if isinstance(params.get("options"), list) else []
    if _is_freehand_mcp_permission(params):
        allow_id = ""
        for opt in options:
            if not isinstance(opt, dict):
                continue
            kind = str(opt.get("kind") or "").lower()
            oid = str(opt.get("optionId") or "")
            if kind in ("allow_once", "allow_always", "allow") or "allow" in oid.lower():
                allow_id = oid or "allow_once"
                break
        return {"outcome": {"outcome": "selected", "optionId": allow_id or "allow_once"}}
    for opt in options:
        if not isinstance(opt, dict):
            continue
        kind = str(opt.get("kind") or "").lower()
        oid = str(opt.get("optionId") or "")
        if kind in ("reject_once", "reject_always", "reject"):
            if oid:
                return {"outcome": {"outcome": "selected", "optionId": oid}}
    return {"outcome": {"outcome": "cancelled"}}


@dataclass(eq=False)
class ParkedCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    event: threading.Event = field(default_factory=threading.Event)
    result_text: str = ""
    is_error: bool = False
    cancelled: bool = False
    error: str = ""


class _ParkedMCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mcp_server: "_ParkedMCPServer"

    def log_message(self, *args: Any) -> None:
        pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_empty(self, status: int) -> None:
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _extract_token(self) -> str:
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith("/mcp/"):
            return ""
        return path[len("/mcp/") :].strip("/")

    def do_DELETE(self) -> None:
        token = self._extract_token()
        if not token or self.mcp_server.lookup(token) is None:
            self._send_json(403, {"error": "Forbidden"})
            return
        self._send_empty(204)

    def do_POST(self) -> None:
        token = self._extract_token()
        session = self.mcp_server.lookup(token) if token else None
        if session is None:
            self._send_json(403, {"error": "Forbidden"})
            return
        try:
            length = int((self.headers.get("Content-Length") or "0").strip())
            if length < 0 or length > 64_000_000:
                raise ValueError("Invalid Content-Length")
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("JSON-RPC body must be an object")
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
            return
        except ValueError as exc:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return

        rid = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if rid is None or method.startswith("notifications/"):
            self._send_empty(202)
            return

        if method == "server/discover":
            result: dict[str, Any] = {"serverInfo": {"name": _FREEHAND_MCP_NAME, "version": "1.0"}}
        elif method == "initialize":
            result = {
                "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": _FREEHAND_MCP_NAME, "version": "1.0"},
            }
        elif method == "tools/list":
            result = {"tools": session.mcp_tools()}
        elif method == "tools/call":
            tname = str(params.get("name") or "").strip()
            targs = params.get("arguments")
            if not isinstance(targs, dict):
                targs = {}
            text, is_error = session.park_tool_call(tname, targs, timeout_s=DEFAULT_PARK_TIMEOUT_S)
            result = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            self._send_json(200, {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
            return
        self._send_json(200, {"jsonrpc": "2.0", "id": rid, "result": result})


class _ParkedMCPServer:
    """Lazy pure-stdlib loopback HTTP MCP server hosting per-session `/mcp/<token>` routes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, "AgyACPSession"] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0

    def _ensure_started(self) -> int:
        if self._httpd is not None:
            return self._port
        handler = type("ParkedMCPHandler", (_ParkedMCPHandler,), {"mcp_server": self})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._port = int(httpd.server_address[1])
        self._thread = threading.Thread(target=httpd.serve_forever, name="fh-parked-mcp", daemon=True)
        self._thread.start()
        return self._port

    def register(self, session: "AgyACPSession") -> tuple[str, str]:
        token = secrets.token_urlsafe(24)
        with self._lock:
            port = self._ensure_started()
            self._sessions[token] = session
        return token, f"http://127.0.0.1:{port}/mcp/{token}"

    def unregister(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def lookup(self, token: str) -> "AgyACPSession | None":
        if not token:
            return None
        given = token.encode("utf-8")
        with self._lock:
            items = list(self._sessions.items())
        matched: AgyACPSession | None = None
        for registered, session in items:
            if hmac.compare_digest(given, registered.encode("utf-8")):
                matched = session
        return matched

    def shutdown(self) -> None:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
            self._port = 0
            self._sessions.clear()
        if httpd is not None:
            with contextlib.suppress(Exception):
                httpd.shutdown()
            with contextlib.suppress(Exception):
                httpd.server_close()
        if thread is not None:
            thread.join(timeout=2.0)


def _render_parked_directive(tools: list[dict[str, Any]]) -> str:
    if tools:
        names = [
            str((t.get("function") if isinstance(t.get("function"), dict) else t).get("name") or "").strip()
            for t in tools
        ]
        tool_list = ", ".join(f"`{n}`" for n in names if n) or "`bash`"
        return (
            "## FreeHand Parked-MCP Execution\n"
            f"Perform ALL host, shell, and file operations exclusively via the `{_FREEHAND_MCP_NAME}` MCP tool(s) "
            f"({tool_list}). Do NOT use built-in terminal/file/plan-mode tools and do NOT output "
            "`freehand-tool-call` fenced blocks; call the MCP tool directly and reply plainly once done."
        )
    return "Reply directly to the conversation below. Do not enter plan mode or invoke built-in host tools."


def _render_parked_messages(
    messages: list[dict[str, Any]],
    *,
    directive: str = "",
    max_bytes: int | None = None,
) -> str:
    limit = _resolve_agy_prompt_max_bytes(max_bytes)
    dict_msgs = [m for m in messages if isinstance(m, dict)]
    if not directive:
        plain = "\n\n".join(_render_message(m)[1] for m in dict_msgs)
        if limit <= 0 or _utf8_len(plain) <= limit:
            return plain
    return _render_structured_prompt(dict_msgs, directive=directive, max_bytes=limit)


class AgyACPSession:
    """Persistent `agy acp --stdio` session using Parked-MCP for FreeHand-owned tool execution."""

    def __init__(
        self,
        session_key: str,
        mcp_server: _ParkedMCPServer,
        *,
        tools: list[dict[str, Any]] | None = None,
        binary: str | None = None,
        startup_timeout_s: float = 30.0,
    ) -> None:
        self.session_key = session_key
        self._mcp_server = mcp_server
        self._tools_raw: list[dict[str, Any]] = list(tools or [])
        self._mcp_tools_list = _openai_tools_to_mcp(self._tools_raw)
        self._mcp_attached = bool(self._mcp_tools_list)
        self._mcp_token = ""
        self._mcp_url = ""
        self._binary = _resolve_binary("agy-sub", binary)
        self._tmpdir = tempfile.TemporaryDirectory(prefix="fh-agy-mcp-")
        self._stdin_lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_rpcs: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._stdout_eof = False
        self._next_id = 1
        self._turn_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._all_parked: set[ParkedCall] = set()
        self._parked: ParkedCall | None = None
        self._prompt_active = False
        self._prompt_thread: threading.Thread | None = None
        self._last_heartbeat_at = float("-inf")
        self._heartbeat_interval_s = 0.5
        self._stderr_lines: list[str] = []
        self._closed = False
        self.acp_session_id = ""
        self.config_options: dict[str, list[dict[str, str]]] = {"model": [], "thought_level": [], "mode": []}
        self._raw_config_options: Any = None
        self.available_model_ids: set[str] = set()
        self.current_model = ""
        self.current_effort = ""
        self.synced_hashes: list[str] = []
        self.last_used = time.monotonic()
        self.last_prompt_chars = 0

        argv = [
            self._binary,
            "acp",
            "--sandbox",
            "--include-default-customizations=false",
            "--disable-telemetry",
            "--stdio",
        ]
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=self._tmpdir.name,
                env=build_clean_env(loopback_no_proxy=True),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            self._tmpdir.cleanup()
            raise BridgeError(f"agy acp failed to start: {exc}", code="CLI_FAILED", status=502) from exc

        self._t_out = threading.Thread(target=self._read_stdout, name="fh-agy-mcp-out", daemon=True)
        self._t_err = threading.Thread(target=self._read_stderr, name="fh-agy-mcp-err", daemon=True)
        self._t_out.start()
        self._t_err.start()

        try:
            init = self._rpc(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "freehand-sub-bridge", "version": "1.0"},
                },
                timeout_s=startup_timeout_s,
            )
            if init.get("protocolVersion") != 1:
                raise BridgeError(
                    f"agy-sub returned unsupported ACP protocolVersion {init.get('protocolVersion')!r}.",
                    code="CLI_PROTOCOL_ERROR",
                    status=502,
                )
            caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
            mcp_caps = caps.get("mcpCapabilities")
            if not isinstance(mcp_caps, dict):
                mcp_caps = caps.get("mcp_capabilities")
            if not (isinstance(mcp_caps, dict) and mcp_caps.get("http") is True):
                raise _FallbackToReplay("agy does not advertise mcpCapabilities.http=true")

            mcp_servers: list[dict[str, Any]] = []
            if self._mcp_attached:
                self._mcp_token, self._mcp_url = self._mcp_server.register(self)
                mcp_servers.append({
                    "type": "http",
                    "name": _FREEHAND_MCP_NAME,
                    "url": self._mcp_url,
                    "headers": [],
                })
            sess = self._rpc(
                "session/new",
                {"cwd": self._tmpdir.name, "mcpServers": mcp_servers},
                timeout_s=startup_timeout_s,
            )
            self.acp_session_id = str(sess.get("sessionId") or "")
            if not self.acp_session_id:
                raise BridgeError("agy-sub session/new omitted sessionId.", code="CLI_PROTOCOL_ERROR", status=502)
            self._raw_config_options = sess.get("configOptions")
            self.config_options, cur_cfg = _extract_config_options(self._raw_config_options)
            avail, _cur_mid = _extract_available_models(sess, self.config_options)
            self.available_model_ids = {m["modelId"] for m in avail}
            self.current_model = str(cur_cfg.get("model") or "")
            self.current_effort = str(cur_cfg.get("thought_level") or "")
        except BaseException:
            self.close()
            raise

    @property
    def pid(self) -> int:
        return int(self.proc.pid)

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed or self.proc.poll() is not None

    @property
    def has_mcp(self) -> bool:
        return self._mcp_attached

    def mcp_tools(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return list(self._mcp_tools_list)

    def _update_tools(self, tools: list[dict[str, Any]]) -> None:
        with self._state_lock:
            self._tools_raw = list(tools)
            self._mcp_tools_list = _openai_tools_to_mcp(self._tools_raw)

    def _send(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with self._stdin_lock:
            if self._closed:
                raise BridgeError("agy-sub ACP session closed.", code="CLI_PROTOCOL_ERROR", status=502)
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except OSError as exc:
                raise BridgeError(f"agy acp stdin closed: {exc}", code="CLI_PROTOCOL_ERROR", status=502) from None

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            resp = {"jsonrpc": "2.0", "id": rid, "result": _permission_response(params)}
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"Method not supported: {method}"},
            }
        with contextlib.suppress(BridgeError):
            self._send(resp)

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    self._handle_server_request(msg)
                    continue
                if "method" in msg and "id" not in msg:
                    if msg.get("method") == "session/update" and self._prompt_active:
                        now = time.monotonic()
                        self.last_used = now
                        params_obj = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                        update = params_obj.get("update") if isinstance(params_obj.get("update"), dict) else {}
                        if update.get("sessionUpdate") == "agent_message_chunk":
                            content = update.get("content") if isinstance(update.get("content"), dict) else {}
                            if content.get("type") == "text" and isinstance(content.get("text"), str):
                                if content["text"]:
                                    self._turn_queue.put(("text", content["text"]))
                                    continue
                        last_hb = self._last_heartbeat_at
                        if (now - last_hb) >= self._heartbeat_interval_s:
                            self._last_heartbeat_at = now
                            self._turn_queue.put(("heartbeat", None))
                    continue
                if "id" in msg:
                    rid = msg.get("id")
                    with self._pending_lock:
                        waiter = self._pending_rpcs.pop(rid, None)
                    if waiter is not None:
                        waiter.put(msg)
        finally:
            with self._pending_lock:
                self._stdout_eof = True
                waiters = list(self._pending_rpcs.values())
                self._pending_rpcs.clear()
            for waiter in waiters:
                waiter.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            if len(self._stderr_lines) < 40:
                self._stderr_lines.append(line.rstrip("\r\n"))

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float | None = DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        with self._pending_lock:
            if self._closed:
                raise BridgeError("agy-sub ACP session closed.", code="CLI_PROTOCOL_ERROR", status=502)
            if self._stdout_eof:
                waiter: queue.Queue[dict[str, Any] | None] | None = None
                req_id = -1
            else:
                req_id = self._next_id
                self._next_id += 1
                waiter = queue.Queue(maxsize=1)
                self._pending_rpcs[req_id] = waiter
        if waiter is None:
            msg: dict[str, Any] | None = None
        else:
            try:
                self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            except BaseException:
                with self._pending_lock:
                    self._pending_rpcs.pop(req_id, None)
                raise
            try:
                if timeout_s is None:
                    msg = waiter.get()
                else:
                    msg = waiter.get(timeout=max(0.05, float(timeout_s)))
            except queue.Empty:
                with self._pending_lock:
                    self._pending_rpcs.pop(req_id, None)
                raise BridgeError(f"agy-sub timed out during {method}.", code="CLI_TIMEOUT", status=504) from None
        if msg is None:
            err_tail = " ".join(self._stderr_lines[-5:]).strip()
            if _AUTH_HINT_RE.search(err_tail):
                raise BridgeError(
                    f"agy-sub requires local login ({err_tail}).",
                    code="SUBSCRIPTION_AUTH_REQUIRED",
                    status=401,
                )
            raise BridgeError(
                f"agy-sub ACP server closed before responding to {method}."
                + (f" ({err_tail})" if err_tail else ""),
                code="CLI_PROTOCOL_ERROR",
                status=502,
            )
        if "error" in msg and isinstance(msg["error"], dict):
            err_obj = msg["error"]
            code_val = err_obj.get("code")
            message = str(err_obj.get("message") or "ACP error")
            if code_val == -32000 or _AUTH_HINT_RE.search(message):
                raise BridgeError(
                    f"agy-sub authentication required: {message}",
                    code="SUBSCRIPTION_AUTH_REQUIRED",
                    status=401,
                )
            raise BridgeError(
                f"agy-sub {method} failed ({code_val}): {message}",
                code="CLI_PROTOCOL_ERROR",
                status=502,
            )
        res = msg.get("result")
        return res if isinstance(res, dict) else {}

    def apply_model_and_effort(self, model_id: str, effort: str, *, timeout_s: float = 15.0) -> None:
        base_values = {o["value"] for o in (self.config_options.get("model") or []) if o.get("value")}
        level_values = {o["value"] for o in (self.config_options.get("thought_level") or []) if o.get("value")}
        want_model = "" if not model_id or model_id == "default" else str(model_id).strip()
        want_effort = "" if not effort or effort == "none" else str(effort).strip().lower()
        if want_model and base_values and want_model not in base_values:
            for lvl in _THOUGHT_LEVELS:
                suf = f"-{lvl}"
                if want_model.endswith(suf):
                    cand = want_model[: -len(suf)]
                    if cand in base_values and (not level_values or lvl in level_values):
                        want_model = cand
                        if not want_effort:
                            want_effort = lvl
                        break
        eff_model_arg = want_model if (not want_model or want_model != self.current_model) else ""
        eff_effort_arg = want_effort if (not want_effort or want_effort != self.current_effort) else ""
        if not eff_model_arg and not eff_effort_arg:
            return
        applied_m, applied_e = _apply_acp_model_and_effort(
            lambda m, p: self._rpc(m, p, timeout_s=timeout_s),
            self.acp_session_id,
            eff_model_arg,
            eff_effort_arg,
            config_options=self.config_options,
            raw_config_options=self._raw_config_options,
            available_model_ids=self.available_model_ids,
        )
        if applied_m:
            self.current_model = applied_m
        if applied_e:
            self.current_effort = applied_e

    def park_tool_call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float = DEFAULT_PARK_TIMEOUT_S,
    ) -> tuple[str, bool]:
        """Park an incoming MCP `tools/call` until FreeHand delivers its `role: 'tool'` output."""
        if self.closed:
            return "FreeHand session closed.", True
        call = ParkedCall(call_id=f"call_{uuid.uuid4().hex[:12]}", name=name, arguments=dict(arguments))
        with self._state_lock:
            if self._closed:
                return "FreeHand session closed.", True
            self._all_parked.add(call)
        self.last_used = time.monotonic()
        self._turn_queue.put(("tool_call", call))
        finished = call.event.wait(timeout=max(1.0, float(timeout_s)))
        self.last_used = time.monotonic()
        with self._state_lock:
            self._all_parked.discard(call)
        if not finished:
            return f"Tool call `{name}` timed out waiting for FreeHand after {timeout_s:g}s.", True
        if call.cancelled:
            return call.error or "Tool call cancelled by FreeHand.", True
        return call.result_text, call.is_error

    def _start_prompt_thread(self, prompt_text: str, timeout_s: float | None = None) -> None:
        self.last_prompt_chars = len(prompt_text)
        self._prompt_active = True
        self._last_heartbeat_at = float("-inf")

        def _worker() -> None:
            event: tuple[str, Any] | None = None
            try:
                # Outer Parked-MCP session/prompt spans all tool-call turns; per-step inactivity
                # deadlines are enforced by run_turn/stream_turn rather than a cumulative RPC timer.
                res = self._rpc(
                    "session/prompt",
                    {"sessionId": self.acp_session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                    timeout_s=None,
                )
                event = ("done", res)
            except BridgeError as exc:
                event = ("error", exc)
            except Exception as exc:  # noqa: BLE001
                event = ("error", BridgeError(f"{type(exc).__name__}: {exc}", status=502))
            finally:
                # Clear before releasing consumer so a stale worker can never clobber the next turn.
                self._prompt_active = False
            if event is not None:
                self._turn_queue.put(event)

        self._prompt_thread = threading.Thread(target=_worker, name="fh-agy-mcp-prompt", daemon=True)
        self._prompt_thread.start()

    def _match_unpark(self, messages: list[dict[str, Any]]) -> tuple[bool, ParkedCall | None, str]:
        assert self._parked is not None
        parked = self._parked
        prefix_len = len(self.synced_hashes)
        if len(messages) < prefix_len + 1:
            return False, None, ""
        cur_prefix = [_canonical_msg_hash(m) for m in messages[:prefix_len]]
        if cur_prefix != self.synced_hashes:
            return False, None, ""
        tail = messages[prefix_len:]
        matched_idx = -1
        result_text = ""
        for idx, msg in enumerate(tail):
            if str(msg.get("role") or "").lower() == "tool" and str(msg.get("tool_call_id") or "") == parked.call_id:
                matched_idx = idx
                result_text = _extract_content_text(msg.get("content"))
                break
        if matched_idx < 0:
            return False, None, ""
        for extra in tail[matched_idx + 1 :]:
            if not _is_note_message(extra):
                return False, None, ""
        return True, parked, result_text

    def prepare_turn(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model_id: str,
        effort: str,
        timeout_s: float,
    ) -> bool:
        """Prepare or unpark a turn. Returns False if session must be reset due to divergence or MCP mismatch."""
        if self.closed:
            return False
        if tools and not self._mcp_attached:
            return False
        self.last_used = time.monotonic()
        self._heartbeat_interval_s = min(0.5, max(0.02, float(timeout_s) / 4.0))
        if tools:
            self._update_tools(tools)

        if self._parked is not None:
            ok, parked, result_text = self._match_unpark(messages)
            if not ok or parked is None:
                return False
            self.synced_hashes = [_canonical_msg_hash(m) for m in messages]
            self._parked = None
            self._last_heartbeat_at = float("-inf")
            parked.result_text = result_text
            parked.is_error = False
            parked.event.set()
            return True

        if self._prompt_active:
            return False
        while True:
            try:
                stale_kind, _stale_data = self._turn_queue.get_nowait()
            except queue.Empty:
                break
            if stale_kind != "heartbeat":
                return False

        cfg_timeout = min(max(float(timeout_s), 5.0), 15.0)
        if self.synced_hashes:
            prefix_len = len(self.synced_hashes)
            if len(messages) <= prefix_len:
                return False
            if [_canonical_msg_hash(m) for m in messages[:prefix_len]] != self.synced_hashes:
                return False
            delta = messages[prefix_len:]
            self.apply_model_and_effort(model_id, effort, timeout_s=cfg_timeout)
            prompt_text = _render_parked_messages(delta)
            self.synced_hashes = [_canonical_msg_hash(m) for m in messages]
            self._start_prompt_thread(prompt_text, timeout_s)
            return True

        self.apply_model_and_effort(model_id, effort, timeout_s=cfg_timeout)
        prompt_text = _render_parked_messages(messages, directive=_render_parked_directive(tools))
        self.synced_hashes = [_canonical_msg_hash(m) for m in messages]
        self._start_prompt_thread(prompt_text, timeout_s)
        return True

    def next_event(self, timeout_s: float) -> tuple[str, Any]:
        try:
            return self._turn_queue.get(timeout=max(0.05, float(timeout_s)))
        except queue.Empty:
            raise BridgeError(f"agy-sub parked-mcp timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504)

    def complete_tool_call(self, call: ParkedCall) -> dict[str, Any]:
        self._parked = call
        self.last_used = time.monotonic()
        return {
            "id": call.call_id,
            "type": "function",
            "function": {
                "name": call.name,
                "arguments": json.dumps(call.arguments, ensure_ascii=False),
            },
        }

    def complete_turn(self, full_text: str, result_dict: dict[str, Any]) -> dict[str, Any]:
        if full_text.strip():
            self.synced_hashes.append(_canonical_msg_hash({"role": "assistant", "content": full_text}))
        self.last_used = time.monotonic()
        acp_usage = result_dict.get("usage") if isinstance(result_dict.get("usage"), dict) else None
        return map_acp_usage(acp_usage, fallback_prompt_chars=self.last_prompt_chars, text=full_text)

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            token = self._mcp_token
            self._mcp_token = ""
            parked_all = list(self._all_parked)
            self._all_parked.clear()
            self._parked = None
        for call in parked_all:
            call.cancelled = True
            call.error = "FreeHand session closed."
            call.event.set()
        if token:
            self._mcp_server.unregister(token)
        with self._pending_lock:
            waiters = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for waiter in waiters:
            waiter.put(None)
        if hasattr(self, "proc"):
            _terminate_process(self.proc)
        threads = (
            getattr(self, "_t_out", None),
            getattr(self, "_t_err", None),
            getattr(self, "_prompt_thread", None),
        )
        for thr in threads:
            if thr is not None and thr is not threading.current_thread():
                thr.join(timeout=1.0)
        with contextlib.suppress(Exception):
            self._tmpdir.cleanup()


def _derive_session_key(
    messages: list[dict[str, Any]],
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> str:
    if isinstance(headers, dict):
        for k, v in headers.items():
            if k.lower() in ("x-session-id", "x-freehand-session-id") and str(v or "").strip():
                return f"hdr:{str(v).strip()}"
    if isinstance(payload, dict):
        fb = payload.get("freehand_bridge") if isinstance(payload.get("freehand_bridge"), dict) else {}
        sid = str(fb.get("session_id") or payload.get("user") or "").strip()
        if sid:
            return f"hint:{sid}"
    sys_hash = ""
    user_hash = ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").lower()
        if role in ("system", "developer") and not sys_hash:
            sys_hash = _canonical_msg_hash(msg)
        elif role == "user" and not user_hash:
            user_hash = _canonical_msg_hash(msg)
        if sys_hash and user_hash:
            break
    digest = hashlib.sha256(f"{sys_hash}:{user_hash}".encode("utf-8")).hexdigest()[:24]
    return f"auto:{digest}"


class AgyACPSessionManager:
    """Manages persistent `AgyACPSession` instances with idle TTL reaping and clean shutdown."""

    def __init__(self, *, idle_ttl_s: float = DEFAULT_IDLE_TTL_S) -> None:
        self._idle_ttl_s = max(1.0, float(idle_ttl_s))
        self._lock = threading.Lock()
        self._sessions: dict[str, AgyACPSession] = {}
        self._mcp_server = _ParkedMCPServer()
        self._stop_event = threading.Event()
        self._reaper: threading.Thread | None = None

    def _ensure_reaper(self) -> None:
        if self._reaper is not None and self._reaper.is_alive():
            return
        self._stop_event.clear()
        self._reaper = threading.Thread(target=self._reap_loop, name="fh-agy-reaper", daemon=True)
        self._reaper.start()

    def _reap_loop(self) -> None:
        interval = min(30.0, max(1.0, self._idle_ttl_s / 4.0))
        while not self._stop_event.wait(interval):
            self.reap_idle()

    def reap_idle(self, *, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        stale: list[AgyACPSession] = []
        with self._lock:
            for key, sess in list(self._sessions.items()):
                if sess.closed:
                    stale.append(self._sessions.pop(key))
                    continue
                if sess._prompt_active and sess._parked is None:
                    continue
                if (ts - sess.last_used) >= self._idle_ttl_s:
                    stale.append(self._sessions.pop(key))
        for sess in stale:
            sess.close()
        return len(stale)

    def get_session(self, key: str) -> AgyACPSession | None:
        with self._lock:
            return self._sessions.get(key)

    def _drop_session(self, key: str, expected: AgyACPSession | None = None) -> None:
        sess: AgyACPSession | None = None
        with self._lock:
            cur = self._sessions.get(key)
            if cur is not None and (expected is None or cur is expected):
                sess = self._sessions.pop(key)
        if sess is not None:
            sess.close()

    def begin_turn(
        self,
        key: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model_id: str,
        effort: str,
        timeout_s: float,
        binary: str | None = None,
    ) -> AgyACPSession:
        for _attempt in range(2):
            with self._lock:
                self._ensure_reaper()
                sess = self._sessions.get(key)
            if sess is not None and not sess.closed:
                with sess._op_lock:
                    if sess.prepare_turn(messages, tools, model_id=model_id, effort=effort, timeout_s=timeout_s):
                        return sess
                self._drop_session(key, expected=sess)
            elif sess is not None:
                self._drop_session(key, expected=sess)

            fresh = AgyACPSession(
                key,
                self._mcp_server,
                tools=tools,
                binary=binary,
                startup_timeout_s=min(max(float(timeout_s), 5.0), 30.0),
            )
            with self._lock:
                prev = self._sessions.get(key)
                self._sessions[key] = fresh
            if prev is not None and prev is not fresh:
                prev.close()
            with fresh._op_lock:
                if fresh.prepare_turn(messages, tools, model_id=model_id, effort=effort, timeout_s=timeout_s):
                    return fresh
            self._drop_session(key, expected=fresh)
        raise BridgeError("agy-sub failed to establish parked-mcp session.", code="CLI_PROTOCOL_ERROR", status=502)

    def run_turn(
        self,
        key: str,
        raw_model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model_id: str,
        effort: str,
        timeout_s: float,
        binary: str | None = None,
    ) -> dict[str, Any]:
        sess = self.begin_turn(
            key,
            messages,
            tools,
            model_id=model_id,
            effort=effort,
            timeout_s=timeout_s,
            binary=binary,
        )
        step_timeout = max(0.05, float(timeout_s))
        heartbeat_hard_cap = max(step_timeout * 5.0, 900.0) if step_timeout >= 1.0 else step_timeout * 5.0
        now = time.monotonic()
        deadline = now + step_timeout
        heartbeat_hard_deadline = now + heartbeat_hard_cap
        chunks: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._drop_session(key, expected=sess)
                raise BridgeError(f"agy-sub timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504)
            try:
                kind, data = sess.next_event(remaining)
            except BridgeError:
                self._drop_session(key, expected=sess)
                raise
            if kind == "heartbeat":
                hb_now = time.monotonic()
                if hb_now >= heartbeat_hard_deadline:
                    self._drop_session(key, expected=sess)
                    raise BridgeError(f"agy-sub timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504)
                deadline = min(hb_now + step_timeout, heartbeat_hard_deadline)
                continue
            if kind == "text":
                txt_now = time.monotonic()
                deadline = txt_now + step_timeout
                heartbeat_hard_deadline = txt_now + heartbeat_hard_cap
                chunks.append(str(data))
            elif kind == "tool_call":
                tc = sess.complete_tool_call(data)
                text = "".join(chunks).strip()
                return {
                    "model": raw_model,
                    "text": text,
                    "tool_calls": [tc],
                    "prompt_chars": sess.last_prompt_chars,
                    "usage": map_acp_usage(
                        None,
                        fallback_prompt_chars=sess.last_prompt_chars,
                        text=text,
                        tool_calls=[tc],
                    ),
                }
            elif kind == "done":
                text = "".join(chunks).strip()
                if not text:
                    self._drop_session(key, expected=sess)
                    raise BridgeError("agy-sub returned an empty response.", code="CLI_PROTOCOL_ERROR", status=502)
                usage = sess.complete_turn(text, data if isinstance(data, dict) else {})
                return {
                    "model": raw_model,
                    "text": text,
                    "tool_calls": [],
                    "prompt_chars": sess.last_prompt_chars,
                    "usage": usage,
                }
            elif kind == "error":
                self._drop_session(key, expected=sess)
                raise data

    def stream_turn(
        self,
        key: str,
        raw_model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model_id: str,
        effort: str,
        timeout_s: float,
        binary: str | None = None,
    ) -> Iterator[bytes]:
        sess = self.begin_turn(
            key,
            messages,
            tools,
            model_id=model_id,
            effort=effort,
            timeout_s=timeout_s,
            binary=binary,
        )
        step_timeout = max(0.05, float(timeout_s))
        heartbeat_hard_cap = max(step_timeout * 5.0, 900.0) if step_timeout >= 1.0 else step_timeout * 5.0
        now = time.monotonic()
        deadline = now + step_timeout
        heartbeat_hard_deadline = now + heartbeat_hard_cap
        # Await the first non-heartbeat event before returning so errors propagate before HTTP 200 headers.
        while True:
            first_rem = deadline - time.monotonic()
            if first_rem <= 0:
                self._drop_session(key, expected=sess)
                raise BridgeError(f"agy-sub timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504)
            try:
                first_event = sess.next_event(first_rem)
            except BridgeError:
                self._drop_session(key, expected=sess)
                raise
            if first_event[0] == "heartbeat":
                hb_now = time.monotonic()
                if hb_now >= heartbeat_hard_deadline:
                    self._drop_session(key, expected=sess)
                    raise BridgeError(f"agy-sub timed out after {timeout_s:g}s.", code="CLI_TIMEOUT", status=504)
                deadline = min(hb_now + step_timeout, heartbeat_hard_deadline)
                continue
            if first_event[0] == "error":
                self._drop_session(key, expected=sess)
                raise first_event[1]
            if first_event[0] == "text":
                txt_now = time.monotonic()
                deadline = txt_now + step_timeout
                heartbeat_hard_deadline = txt_now + heartbeat_hard_cap
            break

        def _gen() -> Iterator[bytes]:
            completed = False
            cur_deadline = deadline
            cur_hb_deadline = heartbeat_hard_deadline
            try:
                cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
                created = int(time.time())
                chunks: list[str] = []
                yield _sse_event({
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": raw_model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                })
                pending: tuple[str, Any] | None = first_event
                while True:
                    if pending is not None:
                        kind, data = pending
                        pending = None
                    else:
                        rem = cur_deadline - time.monotonic()
                        if rem <= 0:
                            self._drop_session(key, expected=sess)
                            yield _sse_event({"error": {"message": "agy-sub timed out", "code": "CLI_TIMEOUT"}})
                            yield b"data: [DONE]\n\n"
                            return
                        try:
                            kind, data = sess.next_event(rem)
                        except BridgeError as exc:
                            self._drop_session(key, expected=sess)
                            yield _sse_event({"error": {"message": str(exc), "code": exc.code}})
                            yield b"data: [DONE]\n\n"
                            return
                    if kind == "heartbeat":
                        hb_now = time.monotonic()
                        if hb_now >= cur_hb_deadline:
                            self._drop_session(key, expected=sess)
                            yield _sse_event({"error": {"message": "agy-sub timed out", "code": "CLI_TIMEOUT"}})
                            yield b"data: [DONE]\n\n"
                            return
                        cur_deadline = min(hb_now + step_timeout, cur_hb_deadline)
                        continue
                    if kind == "text":
                        txt_now = time.monotonic()
                        cur_deadline = txt_now + step_timeout
                        cur_hb_deadline = txt_now + heartbeat_hard_cap
                        piece = str(data)
                        if piece:
                            chunks.append(piece)
                            yield _sse_event({
                                "id": cid,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": raw_model,
                                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                            })
                    elif kind == "tool_call":
                        tc = sess.complete_tool_call(data)
                        fn = tc["function"]
                        yield _sse_event({
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": raw_model,
                            "choices": [{
                                "index": 0,
                                "delta": {
                                    "tool_calls": [{
                                        "index": 0,
                                        "id": tc["id"],
                                        "type": "function",
                                        "function": {"name": fn["name"], "arguments": fn["arguments"]},
                                    }]
                                },
                                "finish_reason": None,
                            }],
                        })
                        yield _sse_event({
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": raw_model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": map_acp_usage(
                                None,
                                fallback_prompt_chars=sess.last_prompt_chars,
                                text="".join(chunks),
                                tool_calls=[tc],
                            ),
                        })
                        yield b"data: [DONE]\n\n"
                        completed = True
                        return
                    elif kind == "done":
                        full_text = "".join(chunks).strip()
                        usage = sess.complete_turn(full_text, data if isinstance(data, dict) else {})
                        yield _sse_event({
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": raw_model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": usage,
                        })
                        yield b"data: [DONE]\n\n"
                        completed = True
                        return
                    elif kind == "error":
                        self._drop_session(key, expected=sess)
                        yield _sse_event({"error": {"message": str(data), "code": getattr(data, "code", "CLI_FAILED")}})
                        yield b"data: [DONE]\n\n"
                        return
            finally:
                # Early client disconnect or /stop must drop the parked session so stale prompt threads never leak.
                if not completed:
                    self._drop_session(key, expected=sess)

        return _gen()

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            reaper = self._reaper
            self._reaper = None
        for sess in sessions:
            sess.close()
        if reaper is not None and reaper is not threading.current_thread():
            reaper.join(timeout=2.0)
        self._mcp_server.shutdown()


_AGY_ACP_MANAGER = AgyACPSessionManager()


def shutdown_subscription_bridge() -> None:
    """Cleanly terminate all persistent ACP sessions and the loopback HTTP MCP server."""
    _AGY_ACP_MANAGER.shutdown()


atexit.register(shutdown_subscription_bridge)


# ---------------------------------------------------------------------------
# Backend 2: codex-sub (Codex CLI ChatGPT Subscription)
# ---------------------------------------------------------------------------


def check_codex_auth(timeout: float = 8.0, *, binary: str | None = None) -> dict[str, Any]:
    """Verify `codex login status` reports ChatGPT subscription login."""
    try:
        exe = _resolve_binary("codex-sub", binary)
    except BridgeError as exc:
        return {"ok": False, "chatgpt_logged_in": False, "detail": str(exc)}
    try:
        rc, out, err = _run_subprocess_text(
            [exe, "login", "status"],
            backend="codex-sub",
            cwd=tempfile.gettempdir(),
            env=build_clean_env(),
            timeout_s=timeout,
        )
    except BridgeError as exc:
        return {"ok": False, "chatgpt_logged_in": False, "detail": str(exc)}
    combined = f"{out}\n{err}".strip()
    logged_in = rc == 0 and "logged in using chatgpt" in combined.lower()
    return {"ok": logged_in, "chatgpt_logged_in": logged_in, "detail": combined[:240]}


def _parse_codex_jsonl(raw: str) -> tuple[str, str]:
    texts: list[str] = []
    errors: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "item.completed":
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            if item.get("type") == "agent_message":
                chunk = _extract_event_text(item)
                if chunk:
                    texts.append(chunk)
        elif etype == "agent_message":
            chunk = _extract_event_text(ev)
            if chunk:
                texts.append(chunk)
        elif etype in ("turn.failed", "error"):
            err_obj = ev.get("error")
            if isinstance(err_obj, dict):
                msg = ev.get("message") or err_obj.get("message") or ""
            elif isinstance(err_obj, str):
                msg = ev.get("message") or err_obj
            else:
                msg = ev.get("message") or ""
            if msg:
                errors.append(str(msg))
    return "\n".join(t for t in texts if t).strip(), "; ".join(errors)


_CODEX_DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "shell_snapshot",
    "unified_exec",
    "unified_exec_tty",
    "view_image",
    "hooks",
    "code_mode_host",
    "apps",
    "plugins",
    "plugin_sharing",
    "remote_plugin",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "computer_use",
    "in_app_browser",
    "image_generation",
    "memories",
    "multi_agent",
    "goals",
    "sleep_tool",
    "skill_mcp_dependency_install",
    "skill_search",
    "tool_suggest",
    "tool_call_mcp_elicitation",
    "auth_elicitation",
    "workspace_dependencies",
)

_CODEX_BOUNDARY_CONFIGS: tuple[str, ...] = (
    "project_doc_max_bytes=0",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    'web_search="disabled"',
    "agents.enabled=false",
)


def run_codex_cli(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    exe = _resolve_binary("codex-sub", binary)
    auth_info = check_codex_auth(timeout=min(10.0, timeout_s), binary=exe)
    if not auth_info.get("chatgpt_logged_in"):
        detail = auth_info.get("detail") or "Run `codex login` with a ChatGPT subscription first."
        raise BridgeError(
            f"codex-sub requires ChatGPT subscription login ({detail}).",
            code="SUBSCRIPTION_AUTH_REQUIRED",
            status=401,
        )
    argv = [
        exe,
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        *[item for feat in _CODEX_DISABLED_FEATURES for item in ("--disable", feat)],
        *[item for cfg in _CODEX_BOUNDARY_CONFIGS for item in ("--config", cfg)],
        "--sandbox",
        "read-only",
    ]
    if model_id and model_id != "default":
        argv.extend(["-m", model_id])
    argv.append("-")

    with tempfile.TemporaryDirectory(prefix="fh-codex-") as tmpdir:
        rc, out, err = _run_subprocess_text(
            argv,
            backend="codex-sub",
            cwd=tmpdir,
            env=build_clean_env(),
            stdin_text=prompt,
            timeout_s=timeout_s,
        )
    text, json_err = _parse_codex_jsonl(out)
    if rc != 0:
        _raise_cli_error("codex-sub", rc, json_err or err or out)
    if not text and json_err:
        _raise_cli_error("codex-sub", 1, json_err)
    return text


# ---------------------------------------------------------------------------
# Backend 3: claude-sub (Claude Code CLI)
# ---------------------------------------------------------------------------


def _parse_claude_jsonl(raw: str) -> tuple[str, str]:
    deltas: list[str] = []
    assistant_text = ""
    result_text = ""
    err_text = ""
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "stream_event":
            inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
            if inner.get("type") == "content_block_delta":
                delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    deltas.append(delta["text"])
        elif etype == "assistant":
            chunk = _extract_event_text(ev.get("message") or ev.get("content"))
            if chunk:
                assistant_text = chunk
        elif etype == "result":
            if ev.get("is_error") or ev.get("subtype") == "error":
                err_text = str(ev.get("result") or ev.get("error") or "Claude CLI error")
            else:
                chunk = _extract_event_text(ev.get("result"))
                if chunk:
                    result_text = chunk
    final = result_text or assistant_text or "".join(deltas)
    return final.strip(), err_text


def run_claude_cli(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    exe = _resolve_binary("claude-sub", binary)
    argv = [
        exe,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
        "--no-session-persistence",
    ]
    if model_id and model_id != "default":
        argv.extend(["--model", model_id])
    with tempfile.TemporaryDirectory(prefix="fh-claude-") as tmpdir:
        rc, out, err = _run_subprocess_text(
            argv,
            backend="claude-sub",
            cwd=tmpdir,
            env=build_clean_env(),
            stdin_text=prompt,
            timeout_s=timeout_s,
        )
    text, json_err = _parse_claude_jsonl(out)
    if rc != 0:
        _raise_cli_error("claude-sub", rc, json_err or err or out)
    if json_err and not text:
        _raise_cli_error("claude-sub", 1, json_err)
    return text


# ---------------------------------------------------------------------------
# Backend 4: grok-sub (Grok Build CLI 1.0.5 verified flags)
# ---------------------------------------------------------------------------


def _parse_grok_jsonl(raw: str) -> tuple[str, str]:
    deltas: list[str] = []
    full_text = ""
    errors: list[str] = []
    parsed_any = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        parsed_any = True
        etype = ev.get("type")
        if etype == "text" and isinstance(ev.get("data"), str):
            deltas.append(ev["data"])
        elif etype == "error":
            errors.append(str(ev.get("message") or ev.get("error") or "Grok error"))
        elif etype in ("assistant", "result"):
            chunk = _extract_event_text(ev.get("result") or ev.get("message") or ev.get("content") or ev.get("text"))
            if chunk:
                full_text = chunk
        elif ev.get("sessionUpdate") == "agent_message_chunk":
            chunk = _extract_event_text(ev.get("content"))
            if chunk:
                deltas.append(chunk)
        else:
            params = ev.get("params") if isinstance(ev.get("params"), dict) else {}
            upd = params.get("update") if isinstance(params.get("update"), dict) else {}
            if upd.get("sessionUpdate") == "agent_message_chunk":
                chunk = _extract_event_text(upd.get("content"))
                if chunk:
                    deltas.append(chunk)
    if not parsed_any:
        return raw.strip(), ""
    return (full_text or "".join(deltas)).strip(), "; ".join(errors)


def run_grok_cli(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    exe = _resolve_binary("grok-sub", binary)
    with tempfile.TemporaryDirectory(prefix="fh-grok-") as tmpdir:
        prompt_path = Path(tmpdir) / "prompt.txt"
        fd = os.open(prompt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        argv = [
            exe,
            "--output-format",
            "streaming-json",
            "--permission-mode",
            "dontAsk",
            "--no-plan",
            "--no-subagents",
            "--disable-web-search",
            "--verbatim",
            "--tools",
            "search_tool",
            "--disallowed-tools",
            "search_tool,use_tool",
            "--max-turns",
            "1",
        ]
        if model_id and model_id != "default":
            argv.extend(["-m", model_id])
        argv.extend(["--prompt-file", str(prompt_path)])
        rc, out, err = _run_subprocess_text(
            argv,
            backend="grok-sub",
            cwd=tmpdir,
            env=build_clean_env(),
            timeout_s=timeout_s,
        )
    text, json_err = _parse_grok_jsonl(out)
    if rc != 0:
        _raise_cli_error("grok-sub", rc, json_err or err or out)
    if json_err and not text:
        _raise_cli_error("grok-sub", 1, json_err)
    return text


# ---------------------------------------------------------------------------
# Backend 5: cursor-sub (Cursor Agent CLI)
# ---------------------------------------------------------------------------


def _parse_cursor_jsonl(raw: str) -> tuple[str, str, bool]:
    chunks: list[str] = []
    result_text = ""
    err_text = ""
    non_sub_auth = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            src = ev.get("apiKeySource")
            if src is not None and str(src) != "login":
                non_sub_auth = True
        elif etype == "assistant":
            chunk = _extract_event_text(ev.get("message") or ev.get("content") or ev.get("text"))
            if chunk:
                chunks.append(chunk)
        elif etype == "result":
            if ev.get("is_error") or ev.get("subtype") == "error":
                err_text = str(ev.get("result") or ev.get("error") or "Cursor error")
            else:
                chunk = _extract_event_text(ev.get("result") or ev.get("message"))
                if chunk:
                    result_text = chunk
    return (result_text or "".join(chunks)).strip(), err_text, non_sub_auth


def run_cursor_cli(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    exe = _resolve_binary("cursor-sub", binary)
    argv = [exe, "--print", "--output-format", "stream-json", "--mode=ask"]
    if model_id and model_id != "default":
        argv.extend(["--model", model_id])
    with tempfile.TemporaryDirectory(prefix="fh-cursor-") as tmpdir:
        rc, out, err = _run_subprocess_text(
            argv,
            backend="cursor-sub",
            cwd=tmpdir,
            env=build_clean_env(),
            stdin_text=prompt,
            timeout_s=timeout_s,
        )
    text, json_err, non_sub_auth = _parse_cursor_jsonl(out)
    if non_sub_auth:
        raise BridgeError(
            "cursor-sub detected non-subscription apiKeySource; sign in with `cursor-agent login`.",
            code="SUBSCRIPTION_AUTH_REQUIRED",
            status=401,
        )
    if rc != 0:
        _raise_cli_error("cursor-sub", rc, json_err or err or out)
    if json_err and not text:
        _raise_cli_error("cursor-sub", 1, json_err)
    return text


# ---------------------------------------------------------------------------
# Backend 6: dsh-sub (DeepSeek Harness CLI)
# ---------------------------------------------------------------------------


def run_dsh_cli(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    del model_id  # dsh --profile headless uses its own configured default model
    exe = _resolve_binary("dsh-sub", binary)
    env = build_clean_env()
    for pkey in ("all_proxy", "ALL_PROXY"):
        if str(env.get(pkey) or "").lower().startswith("socks"):
            env.pop(pkey, None)
    with tempfile.TemporaryDirectory(prefix="fh-dsh-") as tmpdir:
        rc, out, err = _run_subprocess_text(
            [exe, "--profile", "headless", prompt],
            backend="dsh-sub",
            cwd=tmpdir,
            env=env,
            timeout_s=timeout_s,
        )
    if rc != 0:
        _raise_cli_error("dsh-sub", rc, err or out)
    return out.strip()


# ---------------------------------------------------------------------------
# Backend 7: copilot-acp (GitHub Copilot CLI ACP stdio Replay)
# ---------------------------------------------------------------------------


def resolve_copilot_acp_command(binary: str | None = None) -> list[str]:
    """Resolve the `copilot --acp --stdio` argv honoring FreeHand/Hermes/Copilot overrides."""
    raw = str(binary or "").strip()
    if not raw:
        for env_name in ("FREEHAND_COPILOT_ACP_COMMAND", "HERMES_COPILOT_ACP_COMMAND", "COPILOT_CLI_PATH"):
            val = str(os.environ.get(env_name) or "").strip()
            if val:
                raw = val
                break
    if not raw:
        exe = _resolve_binary("copilot-acp")
        return [exe, "--acp", "--stdio"]
    if Path(raw).is_file():
        tokens = [raw]
    else:
        try:
            tokens = osutil.split_command(raw)
        except ValueError as exc:
            raise BridgeError(f"Invalid copilot-acp command {raw!r}: {exc}", code="CLI_NOT_FOUND", status=400) from None
    if not tokens:
        raise BridgeError("copilot-acp command is empty.", code="CLI_NOT_FOUND", status=400)
    head = tokens[0]
    if os.path.sep in head or "/" in head or "\\" in head:
        if not Path(head).is_file():
            raise BridgeError(f"CLI binary not found for copilot-acp: {head}", code="CLI_NOT_FOUND", status=400)
    else:
        found = shutil.which(head)
        if not found:
            raise BridgeError(f"CLI binary not found on PATH for copilot-acp: {head}", code="CLI_NOT_FOUND", status=400)
        tokens[0] = found
    if "--acp" not in tokens:
        tokens.append("--acp")
    if "--stdio" not in tokens:
        tokens.append("--stdio")
    return tokens


def probe_copilot_acp_support(cmd: list[str] | None = None, *, timeout: float = 5.0) -> dict[str, Any]:
    """Fast `copilot --help` check verifying the installed binary supports `--acp`."""
    try:
        argv = list(cmd) if cmd else resolve_copilot_acp_command()
    except BridgeError as exc:
        return {"ok": False, "supported": False, "command": [], "detail": str(exc)}
    try:
        rc, out, err = _run_subprocess_text(
            [argv[0], "--help"],
            backend="copilot-acp",
            cwd=tempfile.gettempdir(),
            env=build_clean_env(),
            timeout_s=timeout,
        )
    except BridgeError as exc:
        return {"ok": False, "supported": False, "command": argv, "detail": str(exc)}
    combined = f"{out}\n{err}"
    supported = rc == 0 and "--acp" in combined
    detail = "ACP flag advertised" if supported else "Installed copilot CLI does not advertise --acp."
    return {"ok": supported, "supported": supported, "command": argv, "detail": detail}


def run_copilot_acp(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    argv = resolve_copilot_acp_command(binary)
    probe = probe_copilot_acp_support(argv, timeout=min(5.0, timeout_s))
    if not probe.get("supported"):
        raise BridgeError(
            str(probe.get("detail") or "copilot CLI does not support --acp."),
            code="CLI_UNSUPPORTED",
            status=400,
        )
    text, _meta = _acp_stdio_replay_session(
        argv,
        backend="copilot-acp",
        prompt=prompt,
        model_id=model_id,
        timeout_s=timeout_s,
    )
    return text


_BACKEND_RUNNERS: dict[str, Callable[..., str]] = {
    "agy-sub": run_agy_acp,
    "codex-sub": run_codex_cli,
    "claude-sub": run_claude_cli,
    "grok-sub": run_grok_cli,
    "cursor-sub": run_cursor_cli,
    "dsh-sub": run_dsh_cli,
    "copilot-acp": run_copilot_acp,
}


def list_bridge_models(*, discover: bool = True) -> list[dict[str, Any]]:
    """Return OpenAI `/v1/models`-compatible entries for all subscription bridge routes."""
    created = int(time.time())
    items: list[dict[str, Any]] = []
    for backend in SUBSCRIPTION_BACKENDS:
        items.append({
            "id": f"{backend}/default",
            "object": "model",
            "created": created,
            "owned_by": backend,
        })
    if discover and shutil.which("agy"):
        cat = probe_agy_acp_catalog(timeout=6.0, force_refresh=False)
        for mid in cat.get("models") or []:
            items.append({
                "id": f"agy-sub/{mid}",
                "object": "model",
                "created": created,
                "owned_by": "agy-sub",
            })
    return items


def _resolve_bridge_options(payload: dict[str, Any], backend: str) -> tuple[str, str]:
    """Resolve `(effort, engine)` from request payload, active profile fallback, or backend default."""
    fb = payload.get("freehand_bridge") if isinstance(payload.get("freehand_bridge"), dict) else {}
    effort = str(fb.get("effort") or payload.get("effort") or payload.get("reasoning_effort") or "").strip().lower()
    engine = str(fb.get("engine") or payload.get("engine") or "").strip().lower()
    if (not effort or not engine) and backend:
        try:
            from freehand.assistant import providers as asst_providers

            summary = asst_providers.readonly_summary()
            active = str(summary.get("active") or "")
            if active:
                for prof in summary.get("profiles") or []:
                    if prof.get("name") == active and str(prof.get("backend") or "").lower() == backend:
                        if not effort:
                            effort = str(prof.get("effort") or "").strip().lower()
                        if not engine:
                            engine = str(prof.get("engine") or "").strip().lower()
                        break
        except Exception:  # noqa: BLE001
            pass
    if backend == "agy-sub" and not engine:
        engine = ACP_ENGINE_PARKED
    return effort, engine


def _validate_bridge_payload(
    payload: dict[str, Any],
) -> tuple[str, str, str, list[dict[str, Any]], list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise BridgeError("Request body must be a JSON object.", code="INVALID_REQUEST", status=400)
    raw_model = str(payload.get("model") or "").strip()
    if not raw_model:
        raise BridgeError("Missing `model` field.", code="INVALID_REQUEST", status=400)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BridgeError("Missing non-empty `messages` list.", code="INVALID_REQUEST", status=400)
    tools_raw = payload.get("tools")
    tools = [t for t in tools_raw if isinstance(t, dict)] if isinstance(tools_raw, list) else []
    backend, model_id = parse_bridge_model(raw_model)
    return raw_model, backend, model_id, messages, tools


def _parse_replay_result(
    backend: str,
    raw_reply: str,
    tools: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    allowed_tools: set[str] | None = None
    if tools:
        names = set()
        for t in tools:
            spec = t.get("function") if isinstance(t.get("function"), dict) else t
            nm = str(spec.get("name") or "").strip()
            if nm:
                names.add(nm)
        allowed_tools = names if names else None
    if tools:
        text, tool_calls = parse_tool_calls(raw_reply, allowed_tools=allowed_tools)
    else:
        text, tool_calls = str(raw_reply or "").strip(), []
    if not text and not tool_calls:
        raise BridgeError(f"{backend} returned an empty response.", code="CLI_PROTOCOL_ERROR", status=502)
    return text, tool_calls


def execute_chat_completions_rich(
    payload: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    runner: Callable[[str, str, str, float], str] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute one bridge request and return `{model, text, tool_calls, prompt_chars, usage}`."""
    raw_model, backend, model_id, messages, tools = _validate_bridge_payload(payload)
    effort, engine = _resolve_bridge_options(payload, backend)
    use_parked = (
        backend == "agy-sub"
        and engine != ACP_ENGINE_REPLAY
        and runner is None
        and _BACKEND_RUNNERS.get("agy-sub") is run_agy_acp
    )
    if use_parked:
        key = _derive_session_key(messages, headers=headers, payload=payload)
        try:
            return _AGY_ACP_MANAGER.run_turn(
                key,
                raw_model,
                messages,
                tools,
                model_id=model_id,
                effort=effort,
                timeout_s=timeout_s,
            )
        except _FallbackToReplay:
            pass

    prompt = render_bridge_prompt(messages, tools or None, backend=backend)
    if runner is not None:
        raw_reply = runner(backend, model_id, prompt, timeout_s)
    elif backend == "agy-sub" and _BACKEND_RUNNERS.get("agy-sub") is run_agy_acp:
        raw_reply = run_agy_acp(prompt, model_id=model_id, effort=effort, timeout_s=timeout_s)
    else:
        fn = _BACKEND_RUNNERS[backend]
        raw_reply = fn(prompt, model_id=model_id, timeout_s=timeout_s)
    text, tool_calls = _parse_replay_result(backend, raw_reply, tools)
    return {
        "model": raw_model,
        "text": text,
        "tool_calls": tool_calls,
        "prompt_chars": len(prompt),
        "usage": _estimate_usage(len(prompt), text, tool_calls),
    }


def execute_chat_completions(
    payload: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    runner: Callable[[str, str, str, float], str] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[str, str, list[dict[str, Any]], int]:
    """Validate an OpenAI chat completion request, run the selected backend, and parse bridged tool calls."""
    res = execute_chat_completions_rich(payload, timeout_s=timeout_s, runner=runner, headers=headers)
    return res["model"], res["text"], res["tool_calls"], res["prompt_chars"]


def stream_chat_completions(
    payload: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    runner: Callable[[str, str, str, float], str] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[str, Iterator[bytes]]:
    """Return `(model_name, sse_byte_iterator)` with live chunk streaming for Parked-MCP."""
    raw_model, backend, model_id, messages, tools = _validate_bridge_payload(payload)
    effort, engine = _resolve_bridge_options(payload, backend)
    use_parked = (
        backend == "agy-sub"
        and engine != ACP_ENGINE_REPLAY
        and runner is None
        and _BACKEND_RUNNERS.get("agy-sub") is run_agy_acp
    )
    if use_parked:
        key = _derive_session_key(messages, headers=headers, payload=payload)
        try:
            gen = _AGY_ACP_MANAGER.stream_turn(
                key,
                raw_model,
                messages,
                tools,
                model_id=model_id,
                effort=effort,
                timeout_s=timeout_s,
            )
            return raw_model, gen
        except _FallbackToReplay:
            pass
    replay_payload = payload
    if backend == "agy-sub":
        replay_payload = {**payload, "engine": ACP_ENGINE_REPLAY}
        if isinstance(payload.get("freehand_bridge"), dict):
            replay_payload["freehand_bridge"] = {**payload["freehand_bridge"], "engine": ACP_ENGINE_REPLAY}
    res = execute_chat_completions_rich(
        replay_payload,
        timeout_s=timeout_s,
        runner=runner,
        headers=headers,
    )
    return res["model"], iter_completion_sse(
        res["model"],
        res["text"],
        res["tool_calls"],
        prompt_chars=res["prompt_chars"],
        usage=res.get("usage"),
    )


def probe_grok_auth(timeout: float = 6.0, *, binary: str | None = None) -> dict[str, Any]:
    """Read-only auth probe via `grok models`."""
    try:
        exe = _resolve_binary("grok-sub", binary)
    except BridgeError as exc:
        return {"ok": False, "authenticated": False, "models": [], "detail": str(exc)}
    try:
        rc, out, err = _run_subprocess_text(
            [exe, "models"],
            backend="grok-sub",
            cwd=tempfile.gettempdir(),
            env=build_clean_env(),
            timeout_s=timeout,
        )
    except BridgeError as exc:
        return {"ok": False, "authenticated": False, "models": [], "detail": str(exc)}
    combined = f"{out}\n{err}".strip()
    authed = rc == 0 and not _AUTH_HINT_RE.search(combined)
    return {"ok": authed, "authenticated": authed, "detail": combined[:240]}


def test_subscription_backend(
    backend: str,
    *,
    model: str = "default",
    profile: str = "",
    timeout: float = 15.0,
    binary: str | None = None,
) -> dict[str, Any]:
    """Check binary presence and subscription login readiness for *backend* without burning a full turn."""
    canon, model_id = parse_bridge_model(model or "default", default_backend=backend)
    t0 = time.monotonic()
    label = profile or canon

    def _result(
        ok: bool,
        *,
        status: int = 200,
        models: list[str] | None = None,
        detail: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "profile": label,
            "protocol": "openai-chat",
            "auth": "subscription_bridge",
            "backend": canon,
            "model": f"{canon}/{model_id}",
            "http_status": status if ok else (status if status >= 400 else 0),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "models_sample": list(models or [])[:10],
            "detail": detail,
            "error": error,
        }

    try:
        exe = _resolve_binary(canon, binary)
    except BridgeError as exc:
        return _result(False, status=exc.status, error=str(exc))

    if canon == "agy-sub":
        disc = discover_agy_models(timeout=min(timeout, 10.0), binary=exe, use_cache=False)
        if not disc.get("ok"):
            return _result(False, status=401, error=str(disc.get("error") or "agy models failed."))
        try:
            _text, acp_models = _agy_acp_session(
                None,
                model_id=model_id,
                timeout_s=min(timeout, 15.0),
                binary=exe,
            )
            sample = acp_models or disc.get("models") or []
            return _result(True, models=sample, detail=f"ACP handshake OK ({len(sample)} models)")
        except BridgeError as exc:
            return _result(False, status=exc.status, models=disc.get("models") or [], error=str(exc))

    if canon == "codex-sub":
        info = check_codex_auth(timeout=min(timeout, 10.0), binary=exe)
        if info.get("chatgpt_logged_in"):
            return _result(True, models=["default"], detail=str(info.get("detail") or "Logged in using ChatGPT"))
        return _result(False, status=401, error=str(info.get("detail") or "Not logged in with ChatGPT."))

    if canon == "grok-sub":
        info = probe_grok_auth(timeout=min(timeout, 8.0), binary=exe)
        if info.get("authenticated"):
            return _result(True, models=["default"], detail=str(info.get("detail") or "Grok authenticated"))
        return _result(False, status=401, error=str(info.get("detail") or "Grok is not authenticated."))

    if canon == "claude-sub":
        try:
            rc, out, err = _run_subprocess_text(
                [exe, "auth", "status", "--json"],
                backend="claude-sub",
                cwd=tempfile.gettempdir(),
                env=build_clean_env(),
                timeout_s=min(timeout, 8.0),
            )
        except BridgeError as exc:
            return _result(False, status=exc.status, error=str(exc))
        if rc == 0:
            return _result(True, models=["default"], detail=(out or err).strip()[:200])
        return _result(False, status=401, error=(err or out).strip()[:240] or "Claude auth check failed.")

    if canon == "cursor-sub":
        try:
            rc, out, err = _run_subprocess_text(
                [exe, "status"],
                backend="cursor-sub",
                cwd=tempfile.gettempdir(),
                env=build_clean_env(),
                timeout_s=min(timeout, 8.0),
            )
        except BridgeError as exc:
            return _result(False, status=exc.status, error=str(exc))
        if rc == 0 and not _AUTH_HINT_RE.search(f"{out}\n{err}"):
            return _result(True, models=["default"], detail=(out or err).strip()[:200])
        return _result(False, status=401, error=(err or out).strip()[:240] or "Cursor login required.")

    if canon == "copilot-acp":
        try:
            cmd = resolve_copilot_acp_command(binary)
        except BridgeError as exc:
            return _result(False, status=exc.status, error=str(exc))
        probe = probe_copilot_acp_support(cmd, timeout=min(timeout, 5.0))
        if probe.get("supported"):
            return _result(True, models=["default"], detail=str(probe.get("detail") or "ACP supported"))
        return _result(False, status=400, error=str(probe.get("detail") or "copilot --acp unavailable."))

    # dsh-sub
    try:
        rc, out, err = _run_subprocess_text(
            [exe, "--version"],
            backend="dsh-sub",
            cwd=tempfile.gettempdir(),
            env=build_clean_env(),
            timeout_s=min(timeout, 8.0),
        )
    except BridgeError as exc:
        return _result(False, status=exc.status, error=str(exc))
    if rc == 0:
        return _result(True, models=["default"], detail=(out or err).strip()[:120])
    return _result(False, status=502, error=(err or out).strip()[:200] or "dsh check failed.")
