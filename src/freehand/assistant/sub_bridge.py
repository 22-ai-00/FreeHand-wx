"""Local coding-tool subscription bridge exposing an OpenAI-compatible loopback API.

Reuses the host's already-authenticated coding CLIs (`agy`, `codex`, `claude`, `grok`, `cursor-agent`, `dsh`)
with API-key environment variables stripped so requests strictly consume the tool's subscription. Zero changes
to `src/freehand/runtime/`: tool calls are bridged via fenced `freehand-tool-call` blocks into OpenAI
`tool_calls`, and responses emit exact OpenAI Chat Completions JSON or SSE chunks.
"""
from __future__ import annotations

import atexit
import contextlib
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

SUBSCRIPTION_BACKENDS: tuple[str, ...] = (
    "agy-sub",
    "codex-sub",
    "claude-sub",
    "grok-sub",
    "cursor-sub",
    "dsh-sub",
)

BACKEND_ALIASES: dict[str, str] = {
    "agy": "agy-sub",
    "agy-sub": "agy-sub",
    "codex": "codex-sub",
    "codex-sub": "codex-sub",
    "claude": "claude-sub",
    "claude-sub": "claude-sub",
    "grok": "grok-sub",
    "grok-sub": "grok-sub",
    "cursor": "cursor-sub",
    "cursor-agent": "cursor-sub",
    "cursor-sub": "cursor-sub",
    "dsh": "dsh-sub",
    "dsh-sub": "dsh-sub",
}

BACKEND_BINARIES: dict[str, str] = {
    "agy-sub": "agy",
    "codex-sub": "codex",
    "claude-sub": "claude",
    "grok-sub": "grok",
    "cursor-sub": "cursor-agent",
    "dsh-sub": "dsh",
}

BRIDGE_TOKEN_ENV = "FREEHAND_BRIDGE_TOKEN"
DEFAULT_TIMEOUT_S = 180.0
MODELS_CACHE_TTL_S = 60.0

STRIP_API_KEY_ENVS: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "XAI_API_KEY",
    "CURSOR_API_KEY",
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "FREEHAND_API_KEY",
    "FREEHAND_API_BASE",
)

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


class BridgeError(RuntimeError):
    """Structured error raised by the subscription bridge and mapped directly to HTTP status codes."""

    def __init__(self, message: str, *, code: str = "CLI_FAILED", status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = int(status)


def build_clean_env(extra_strip: tuple[str, ...] = ()) -> dict[str, str]:
    """Return a copy of os.environ with API-key/base-URL overrides removed so CLIs use subscriptions only."""
    blocked: set[str] = set()
    for name in (*STRIP_API_KEY_ENVS, *extra_strip):
        blocked.add(name)
        blocked.add(name.lower())
        blocked.add(name.upper())
    return {k: v for k, v in os.environ.items() if k not in blocked}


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
        try:
            model_name, text, tool_calls, prompt_chars = execute_chat_completions(payload)
        except BridgeError as exc:
            self._send_json(exc.status, {"error": {"message": str(exc), "type": exc.code, "code": exc.code}})
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": {"message": f"{type(exc).__name__}: {exc}", "code": "CLI_FAILED"}})
            return
        if payload.get("stream") is True:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            for chunk in iter_completion_sse(model_name, text, tool_calls, prompt_chars=prompt_chars):
                self.wfile.write(chunk)
            self.wfile.flush()
            return
        self._send_json(200, build_completion_payload(model_name, text, tool_calls, prompt_chars=prompt_chars))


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
                return f"{base}/api/bridge/v1", str(state["token"])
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


def render_bridge_prompt(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    backend: str = "",
    max_chars: int = 160_000,
) -> str:
    """Render OpenAI chat messages and optional FreeHand tool bridge instructions into one clean prompt."""
    rendered: list[list[str]] = []
    for msg in messages:
        if isinstance(msg, dict):
            kind, block = _render_message(msg)
            rendered.append([kind, block])

    header_parts: list[str] = []
    if tools:
        header_parts.append(_build_tool_protocol_block(tools))
    if backend == "agy-sub" and not tools:
        header_parts.append(
            "Reply directly to the conversation below. Do not enter plan mode or invoke host tools."
        )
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


def _estimate_usage(prompt_chars: int, text: str, tool_calls: list[dict[str, Any]]) -> dict[str, int]:
    comp_chars = len(text) + sum(len(json.dumps(tc, ensure_ascii=False)) for tc in tool_calls)
    p_tok = (max(0, int(prompt_chars)) + 3) // 4
    c_tok = (comp_chars + 3) // 4
    return {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}


def build_completion_payload(
    model: str,
    text: str,
    tool_calls: list[dict[str, Any]],
    *,
    prompt_chars: int = 0,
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
        "usage": _estimate_usage(prompt_chars, text, tool_calls),
    }


def iter_completion_sse(
    model: str,
    text: str,
    tool_calls: list[dict[str, Any]],
    *,
    prompt_chars: int = 0,
) -> Iterator[bytes]:
    """Yield exact OpenAI Chat Completions SSE chunks ending with `data: [DONE]`."""
    cid = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created = int(time.time())
    finish_reason = "tool_calls" if tool_calls else "stop"

    def _emit(payload: dict[str, Any]) -> bytes:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    yield _emit({
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
    })
    if text:
        yield _emit({
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
        })
    for idx, tc in enumerate(tool_calls):
        fn = tc.get("function") or {}
        yield _emit({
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
    yield _emit({
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": _estimate_usage(prompt_chars, text, tool_calls),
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


def _agy_acp_session(
    prompt: str | None,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> tuple[str, list[str]]:
    """Run one ACP v1 session against `agy acp`; when `prompt` is None, perform handshake/model probe only."""
    exe = _resolve_binary("agy-sub", binary)
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    collected: list[str] = []
    available_models: list[str] = []
    stderr_lines: list[str] = []

    with tempfile.TemporaryDirectory(prefix="fh-agy-") as tmpdir:
        argv = [
            exe,
            "acp",
            "--sandbox",
            "--include-default-customizations=false",
            "--disable-telemetry",
            "--stdio",
        ]
        try:
            proc = subprocess.Popen(
                argv,
                cwd=tmpdir,
                env=build_clean_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except FileNotFoundError:
            raise BridgeError(f"agy executable not found: {exe}", code="CLI_NOT_FOUND", status=400) from None
        except OSError as exc:
            raise BridgeError(f"agy acp failed to start: {exc}", code="CLI_FAILED", status=502) from None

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

        t_out = threading.Thread(target=_read_stdout, name="fh-agy-stdout", daemon=True)
        t_err = threading.Thread(target=_read_stderr, name="fh-agy-stderr", daemon=True)
        t_out.start()
        t_err.start()

        def _send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except OSError as exc:
                raise BridgeError(f"agy acp stdin closed: {exc}", code="CLI_PROTOCOL_ERROR", status=502) from None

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
                    raise BridgeError(f"agy-sub timed out during {method}.", code="CLI_TIMEOUT", status=504)
                try:
                    msg = msg_queue.get(timeout=min(remaining, 0.5))
                except queue.Empty:
                    continue
                if msg is None:
                    err_tail = " ".join(stderr_lines[-5:]).strip()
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

        try:
            init = _rpc("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "freehand-sub-bridge", "version": "1.0"},
            })
            if init.get("protocolVersion") != 1:
                raise BridgeError(
                    f"agy-sub returned unsupported ACP protocolVersion {init.get('protocolVersion')!r}.",
                    code="CLI_PROTOCOL_ERROR",
                    status=502,
                )
            sess = _rpc("session/new", {"cwd": tmpdir, "mcpServers": []})
            session_id = str(sess.get("sessionId") or "")
            if not session_id:
                raise BridgeError("agy-sub session/new omitted sessionId.", code="CLI_PROTOCOL_ERROR", status=502)

            models_obj = sess.get("models") if isinstance(sess.get("models"), dict) else {}
            for item in models_obj.get("availableModels") or []:
                if isinstance(item, dict) and item.get("modelId"):
                    available_models.append(str(item["modelId"]))

            model_opt_id = "model"
            for opt in sess.get("configOptions") or []:
                if isinstance(opt, dict) and (opt.get("category") == "model" or opt.get("id") == "model"):
                    if opt.get("id"):
                        model_opt_id = str(opt["id"])
                    if not available_models:
                        for choice in opt.get("options") or []:
                            if isinstance(choice, dict) and choice.get("value"):
                                available_models.append(str(choice["value"]))
                    break

            chosen = str(model_id or "").strip()
            if chosen and chosen != "default":
                try:
                    # agy 1.6.1 accepts full slugs (e.g. gemini-4-neon-low) and decomposes model + thought_level,
                    # so we check only for absence of RPC error rather than exact currentValue equality.
                    _rpc("session/set_config_option", {
                        "sessionId": session_id,
                        "configId": model_opt_id,
                        "value": chosen,
                    })
                except BridgeError as exc:
                    if exc.code == "SUBSCRIPTION_AUTH_REQUIRED" or exc.code == "CLI_TIMEOUT":
                        raise
                    _rpc("session/set_model", {"sessionId": session_id, "modelId": chosen})

            if prompt is None:
                return "", available_models

            _rpc(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
                collect_text=True,
            )
            return "".join(collected), available_models
        finally:
            _terminate_process(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)


def run_agy_acp(
    prompt: str,
    *,
    model_id: str = "default",
    timeout_s: float = DEFAULT_TIMEOUT_S,
    binary: str | None = None,
) -> str:
    text, _models = _agy_acp_session(prompt, model_id=model_id, timeout_s=timeout_s, binary=binary)
    return text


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


_BACKEND_RUNNERS: dict[str, Callable[..., str]] = {
    "agy-sub": run_agy_acp,
    "codex-sub": run_codex_cli,
    "claude-sub": run_claude_cli,
    "grok-sub": run_grok_cli,
    "cursor-sub": run_cursor_cli,
    "dsh-sub": run_dsh_cli,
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
        disc = discover_agy_models(timeout=5.0, use_cache=True)
        for mid in disc.get("models") or []:
            items.append({
                "id": f"agy-sub/{mid}",
                "object": "model",
                "created": created,
                "owned_by": "agy-sub",
            })
    return items


def execute_chat_completions(
    payload: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    runner: Callable[[str, str, str, float], str] | None = None,
) -> tuple[str, str, list[dict[str, Any]], int]:
    """Validate an OpenAI chat completion request, run the selected backend, and parse bridged tool calls."""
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
    prompt = render_bridge_prompt(messages, tools or None, backend=backend)

    if runner is not None:
        raw_reply = runner(backend, model_id, prompt, timeout_s)
    else:
        fn = _BACKEND_RUNNERS[backend]
        raw_reply = fn(prompt, model_id=model_id, timeout_s=timeout_s)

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
        raise BridgeError(
            f"{backend} returned an empty response.",
            code="CLI_PROTOCOL_ERROR",
            status=502,
        )
    return raw_model, text, tool_calls, len(prompt)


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
