"""Unit & integration tests for Parked-MCP engine, live ACP catalog, permission gate, and copilot-acp."""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from freehand import server
from freehand.assistant import sub_bridge


def _make_script(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


def _http_call(
    base: str,
    path: str,
    *,
    token: str = "",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, str]:
    hdrs: dict[str, str] = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        base + path,
        data=data,
        headers=hdrs,
        method="GET" if body is None else "POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


_FAKE_PARKED_AGY = r"""
import json, os, sys, urllib.request

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def mcp_post(url, body):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8")
        return resp.status, (json.loads(raw) if raw else None)

if sys.argv[1:] == ["models"]:
    print("Fetching available models...")
    print("fallback-model-low\tFallback Model Low")
    sys.exit(0)

mode = os.environ.get("FAKE_ACP_MODE", "parked")
if mode == "fail_acp":
    sys.stderr.write("acp crashed\n")
    sys.exit(1)

log_path = os.environ.get("FAKE_ACP_LOG", "")
def record(entry):
    if not log_path:
        return
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")

record({
    "event": "start",
    "pid": os.getpid(),
    "has_gemini_key": "GEMINI_API_KEY" in os.environ,
    "has_google_key": "GOOGLE_API_KEY" in os.environ,
    "has_openai_key": "OPENAI_API_KEY" in os.environ,
    "all_proxy": os.environ.get("ALL_PROXY", ""),
    "no_proxy": os.environ.get("NO_PROXY", ""),
    "no_proxy_low": os.environ.get("no_proxy", ""),
})

mcp_url = ""
turn_num = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Fake AGY", "version": "1.6.1"},
                "agentCapabilities": {"mcpCapabilities": {"http": mode != "no_http_mcp"}},
                "authMethods": [{"id": "oauth-personal", "name": "Google"}],
            },
        })
    elif m == "session/new":
        srvs = msg.get("params", {}).get("mcpServers") or []
        if srvs:
            mcp_url = srvs[0]["url"]
            st0, _ = mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}})
            st1, init_r = mcp_post(mcp_url, {
                "jsonrpc": "2.0", "id": 2, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            })
            st2, _ = mcp_post(mcp_url, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            st3, tools_r = mcp_post(mcp_url, {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
            record({"event": "mcp_handshake", "statuses": [st0, st1, st2, st3], "init": init_r, "tools": tools_r})
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": "sess-1",
                "models": {
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [
                        {"modelId": "gemini-4-neon-low", "name": "Gemini Neon (Low)"},
                        {"modelId": "gemini-4-neon-high", "name": "Gemini Neon (High)"},
                        {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
                    ],
                },
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "currentValue": "gemini-4-neon",
                        "options": [
                            {"value": "gemini-4-neon", "name": "Gemini Neon"},
                            {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                        ],
                    },
                    {
                        "id": "thought_level",
                        "category": "thought_level",
                        "currentValue": "high",
                        "options": [
                            {"value": "low", "name": "Low"},
                            {"value": "medium", "name": "Medium"},
                            {"value": "high", "name": "High"},
                            {"value": "xhigh", "name": "Extra"},
                        ],
                    },
                    {
                        "id": "mode",
                        "category": "mode",
                        "currentValue": "default",
                        "options": [{"value": "default", "name": "Default"}],
                    },
                ],
            },
        })
    elif m == "session/set_config_option":
        record({"event": "set_config_option", "params": msg["params"]})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}})
    elif m == "session/set_model":
        record({"event": "set_model", "params": msg["params"]})
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif m == "session/prompt":
        turn_num += 1
        prompt_text = msg["params"]["prompt"][0]["text"]
        record({"event": "prompt", "turn": turn_num, "text": prompt_text})
        if mode == "no_http_mcp":
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "REPLAY_FALLBACK_OK"},
                }},
            })
            emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
            continue
        if mode == "hang_park":
            import time
            time.sleep(10)
            continue
        if turn_num == 1 and mcp_url:
            # First verify permission gate approves freehand MCP and rejects built-in run_command.
            emit({
                "jsonrpc": "2.0",
                "id": 901,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "rawInput": {"ServerName": "freehand", "ToolName": "bash", "Arguments": {"command": "echo ok"}},
                    },
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once"},
                        {"optionId": "reject_once", "kind": "reject_once"},
                    ],
                },
            })
            p_allow = json.loads(sys.stdin.readline())
            emit({
                "jsonrpc": "2.0",
                "id": 902,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"name": "run_command", "rawInput": {"CommandLine": "rm -rf /"}},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once"},
                        {"optionId": "reject_once", "kind": "reject_once"},
                    ],
                },
            })
            p_deny = json.loads(sys.stdin.readline())
            record({"event": "permissions", "allow": p_allow["result"], "deny": p_deny["result"]})
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Calling "},
                }},
            })
            _st, call_res = mcp_post(mcp_url, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "bash", "arguments": {"command": "echo PARK_OK"}},
            })
            tool_out = call_res["result"]["content"][0]["text"]
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "DONE:"},
                }},
            })
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": tool_out},
                }},
            })
            emit({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 120,
                        "outputTokens": 45,
                        "cachedReadTokens": 80,
                        "thoughtTokens": 15,
                        "totalTokens": 245,
                    },
                },
            })
        else:
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"WARM_T{turn_num}:{os.getpid()}"},
                }},
            })
            emit({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 50, "outputTokens": 20, "cachedReadTokens": 100, "totalTokens": 170},
                },
            })
"""


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_env_hygiene_and_permission_gate(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "strip-gem")
    monkeypatch.setenv("GOOGLE_API_KEY", "strip-goog")
    monkeypatch.setenv("OPENAI_API_KEY", "strip-oai")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7891")
    monkeypatch.setenv("NO_PROXY", "example.internal")
    monkeypatch.delenv("no_proxy", raising=False)

    clean = sub_bridge.build_clean_env(loopback_no_proxy=True)
    assert "GEMINI_API_KEY" not in clean
    assert "GOOGLE_API_KEY" not in clean
    assert "OPENAI_API_KEY" not in clean
    assert clean["ALL_PROXY"] == "socks5://127.0.0.1:7890"
    assert clean["HTTPS_PROXY"] == "http://127.0.0.1:7891"
    for key in ("NO_PROXY", "no_proxy"):
        items = [x.strip() for x in clean[key].split(",")]
        assert "example.internal" in items and "127.0.0.1" in items and "localhost" in items

    # Permission gate allows only freehand MCP calls and rejects built-ins.
    assert sub_bridge._is_freehand_mcp_permission({
        "toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "freehand", "ToolName": "bash"}},
    }) is True
    assert sub_bridge._is_freehand_mcp_permission({
        "toolCall": {"name": "mcp__freehand__bash", "rawInput": {"command": "echo hi"}},
    }) is True
    assert sub_bridge._is_freehand_mcp_permission({
        "toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "other", "ToolName": "bash"}},
    }) is False
    for builtin in ("run_command", "write_file", "edit_file", "bash"):
        assert sub_bridge._is_freehand_mcp_permission({"toolCall": {"name": builtin}}) is False


def test_probe_agy_acp_catalog_cache_and_cli_fallback(tmp_path, monkeypatch):
    fake_agy = _make_script(tmp_path / "agy", _FAKE_PARKED_AGY)
    monkeypatch.setenv("FAKE_ACP_MODE", "parked")
    sub_bridge._ACP_CATALOG_CACHE.clear()
    sub_bridge._MODELS_CACHE.clear()

    cat1 = sub_bridge.probe_agy_acp_catalog(binary=fake_agy, force_refresh=True)
    assert cat1["ok"] is True and cat1["source"] == "acp" and cat1["cached"] is False
    assert cat1["supports_http_mcp"] is True
    assert len(cat1["available_models"]) == 3
    assert [o["value"] for o in cat1["config_options"]["thought_level"]] == ["low", "medium", "high", "xhigh"]
    assert cat1["auth_methods"][0]["id"] == "oauth-personal"

    cat2 = sub_bridge.probe_agy_acp_catalog(binary=fake_agy, force_refresh=False)
    assert cat2["cached"] is True

    monkeypatch.setenv("FAKE_ACP_MODE", "fail_acp")
    cat_fb = sub_bridge.probe_agy_acp_catalog(binary=fake_agy, force_refresh=True)
    assert cat_fb["ok"] is True and cat_fb["source"] == "cli_fallback"
    assert cat_fb["supports_http_mcp"] is False
    assert "fallback-model-low" in cat_fb["models"]


def test_parked_mcp_multiturn_reuse_sse_usage_reset_and_cleanup(tmp_path, monkeypatch):
    fake_agy = _make_script(tmp_path / "agy", _FAKE_PARKED_AGY)
    log_path = tmp_path / "acp.jsonl"
    monkeypatch.setenv("FAKE_ACP_MODE", "parked")
    monkeypatch.setenv("FAKE_ACP_LOG", str(log_path))
    monkeypatch.setenv("GEMINI_API_KEY", "must-strip")
    monkeypatch.setenv("GOOGLE_API_KEY", "must-strip")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")

    httpd, hub = server.make_server(tmp_path, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    tools = [{
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run shell command",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
    }]
    try:
        # Turn 1 step A (non-stream): parks on MCP tools/call and returns OpenAI tool_calls.
        msgs = [
            {"role": "system", "content": "You are Ray."},
            {"role": "user", "content": "Run echo PARK_OK"},
        ]
        st, body = _http_call(
            hub.url,
            "/api/bridge/v1/chat/completions",
            token=hub.token,
            headers={"X-Session-Id": "conv-1"},
            body={
                "model": "agy-sub/gemini-4-neon",
                "freehand_bridge": {"effort": "low", "engine": "parked-mcp"},
                "messages": msgs,
                "tools": tools,
                "stream": False,
            },
        )
        assert st == 200
        p1 = json.loads(body)
        assert p1["choices"][0]["finish_reason"] == "tool_calls"
        tc = p1["choices"][0]["message"]["tool_calls"][0]
        assert tc["function"]["name"] == "bash"
        assert json.loads(tc["function"]["arguments"]) == {"command": "echo PARK_OK"}

        # Turn 1 step B (stream=true): unpark with tool result + FreeHand [status] note.
        msgs_unpark = msgs + [
            {"role": "assistant", "content": p1["choices"][0]["message"]["content"], "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": tc["id"], "content": "PARK_OK"},
            {"role": "user", "content": "[status] turn 1 | ok"},
        ]
        st2, sse = _http_call(
            hub.url,
            "/api/bridge/v1/chat/completions",
            token=hub.token,
            headers={"X-Session-Id": "conv-1"},
            body={
                "model": "agy-sub/gemini-4-neon",
                "freehand_bridge": {"effort": "low", "engine": "parked-mcp"},
                "messages": msgs_unpark,
                "tools": tools,
                "stream": True,
            },
        )
        assert st2 == 200 and "data: [DONE]" in sse and "DONE:" in sse and "PARK_OK" in sse
        assert '"prompt_tokens": 200' in sse and '"cached_tokens": 80' in sse and '"reasoning_tokens": 15' in sse

        # Turn 2: warm reuse with identical child PID + in-place model/effort switch.
        msgs_t2 = msgs_unpark + [
            {"role": "assistant", "content": "DONE:PARK_OK"},
            {"role": "user", "content": "Follow up"},
        ]
        st3, body3 = _http_call(
            hub.url,
            "/api/bridge/v1/chat/completions",
            token=hub.token,
            headers={"X-Session-Id": "conv-1"},
            body={
                "model": "agy-sub/claude-opus-5-5-high",
                "messages": msgs_t2,
                "tools": tools,
                "stream": False,
            },
        )
        assert st3 == 200
        p3 = json.loads(body3)
        assert p3["choices"][0]["message"]["content"].startswith("WARM_T2:")
        assert p3["usage"]["prompt_tokens"] == 150
        assert p3["usage"]["prompt_tokens_details"]["cached_tokens"] == 100

        events = _read_jsonl(log_path)
        starts = [e for e in events if e["event"] == "start"]
        assert len(starts) == 1
        pid1 = starts[0]["pid"]
        assert starts[0]["has_gemini_key"] is False and starts[0]["has_google_key"] is False
        assert "127.0.0.1" in starts[0]["no_proxy"] and "localhost" in starts[0]["no_proxy_low"]
        assert p3["choices"][0]["message"]["content"] == f"WARM_T2:{pid1}"

        perms = [e for e in events if e["event"] == "permissions"][0]
        assert perms["allow"]["outcome"]["outcome"] == "selected"
        assert perms["allow"]["outcome"]["optionId"] == "allow_once"
        assert perms["deny"]["outcome"]["outcome"] == "selected"
        assert perms["deny"]["outcome"]["optionId"] == "reject_once"

        cfg_updates = [e["params"] for e in events if e["event"] == "set_config_option"]
        assert any(u["configId"] == "model" and u["value"] == "claude-opus-5-5" for u in cfg_updates)
        assert any(u["configId"] == "thought_level" and u["value"] == "high" for u in cfg_updates)

        # Prefix mismatch / rollover cleanly closes old session and spawns a new PID.
        st4, body4 = _http_call(
            hub.url,
            "/api/bridge/v1/chat/completions",
            token=hub.token,
            headers={"X-Session-Id": "conv-1"},
            body={
                "model": "agy-sub/gemini-4-neon",
                "messages": [{"role": "system", "content": "ROLLED"}, {"role": "user", "content": "Fresh"}],
                "tools": tools,
                "stream": False,
            },
        )
        assert st4 == 200
        starts_after = [e for e in _read_jsonl(log_path) if e["event"] == "start"]
        assert len(starts_after) == 2 and starts_after[1]["pid"] != pid1
        assert "PARK_OK" in json.loads(body4)["choices"][0]["message"]["content"] or json.loads(body4)["choices"][0][
            "finish_reason"
        ] == "tool_calls"

        # Verify Hub close shuts down sessions and terminates child subprocesses cleanly.
        assert fake_agy
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
    assert len(sub_bridge._AGY_ACP_MANAGER._sessions) == 0


def test_parked_mcp_fallback_when_no_http_mcp_and_replay_engine(tmp_path, monkeypatch):
    _make_script(tmp_path / "agy", _FAKE_PARKED_AGY)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_ACP_MODE", "no_http_mcp")
    try:
        res = sub_bridge.execute_chat_completions_rich({
            "model": "agy-sub/gemini-4-neon",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert res["text"] == "REPLAY_FALLBACK_OK"

        # Explicit engine="replay" bypasses Parked-MCP even when http MCP is supported.
        monkeypatch.setenv("FAKE_ACP_MODE", "parked")
        res2 = sub_bridge.execute_chat_completions_rich({
            "model": "agy-sub/gemini-4-neon",
            "freehand_bridge": {"engine": "replay"},
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert res2["text"].startswith("WARM_T1:")
    finally:
        sub_bridge.shutdown_subscription_bridge()


def test_parked_mcp_timeout_cleans_up_session(tmp_path, monkeypatch):
    _make_script(tmp_path / "agy", _FAKE_PARKED_AGY)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_ACP_MODE", "hang_park")
    try:
        with pytest.raises(sub_bridge.BridgeError) as exc:
            sub_bridge.execute_chat_completions_rich(
                {
                    "model": "agy-sub/gemini-4-neon",
                    "messages": [{"role": "user", "content": "hang"}],
                },
                timeout_s=1.0,
            )
        assert exc.value.code == "CLI_TIMEOUT"
        assert len(sub_bridge._AGY_ACP_MANAGER._sessions) == 0
    finally:
        sub_bridge.shutdown_subscription_bridge()


def test_copilot_acp_overrides_help_probe_and_replay(tmp_path, monkeypatch):
    good = _make_script(
        tmp_path / "fake_copilot.py",
        """
import json, sys
if sys.argv[1:] == ["--help"]:
    print("Usage: copilot [--acp] [--stdio]")
    sys.exit(0)
assert "--acp" in sys.argv and "--stdio" in sys.argv
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1}}) + "\\n")
    elif m == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "cp1"}}) + "\\n")
    elif m == "session/prompt":
        upd = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "CP_OK"}}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": upd}}) + "\\n")
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}}) + "\\n")
    sys.stdout.flush()
""",
    )
    bad = _make_script(
        tmp_path / "old_copilot.py",
        "import sys\nprint('Usage: copilot [no acp flag]')\n",
    )

    monkeypatch.setenv("FREEHAND_COPILOT_ACP_COMMAND", good)
    monkeypatch.delenv("HERMES_COPILOT_ACP_COMMAND", raising=False)
    monkeypatch.delenv("COPILOT_CLI_PATH", raising=False)
    assert sub_bridge.resolve_copilot_acp_command() == [good, "--acp", "--stdio"]
    assert sub_bridge.probe_copilot_acp_support()["supported"] is True
    assert sub_bridge.run_copilot_acp("hello") == "CP_OK"

    monkeypatch.delenv("FREEHAND_COPILOT_ACP_COMMAND")
    monkeypatch.setenv("HERMES_COPILOT_ACP_COMMAND", bad)
    assert sub_bridge.probe_copilot_acp_support()["supported"] is False
    with pytest.raises(sub_bridge.BridgeError) as exc:
        sub_bridge.run_copilot_acp("hello")
    assert exc.value.code == "CLI_UNSUPPORTED"

    monkeypatch.delenv("HERMES_COPILOT_ACP_COMMAND")
    monkeypatch.setenv("COPILOT_CLI_PATH", good)
    assert sub_bridge.resolve_copilot_acp_command()[0] == good


def test_render_parked_messages_preserves_head_and_latest_tail_under_byte_budget() -> None:
    """Regression test: large transcripts must never drop the latest user turn at the tail."""
    msgs = [{"role": "system", "content": "You are Ray."}]
    for i in range(60):
        msgs.append({"role": "user", "content": f"old turn {i} " + ("x" * 4000)})
    msgs.append({"role": "user", "content": "LATEST_USER_MESSAGE_MUST_SURVIVE"})

    rendered = sub_bridge._render_parked_messages(
        msgs,
        directive="DIRECTIVE_HEADER",
        max_bytes=36_000,
    )
    assert len(rendered.encode("utf-8")) <= 36_000
    assert rendered.startswith("DIRECTIVE_HEADER")
    assert "<SYSTEM_INSTRUCTIONS>" in rendered and "You are Ray." in rendered
    assert "<HISTORICAL_CONTEXT>" in rendered and "earlier turns omitted" in rendered
    assert "<ACTIVE_REQUEST>" in rendered
    req_start = rendered.index("<ACTIVE_REQUEST>")
    assert "LATEST_USER_MESSAGE_MUST_SURVIVE" in rendered[req_start:]
    assert "old turn 0" not in rendered[req_start:]


def test_render_parked_messages_small_payload_unchanged() -> None:
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]
    rendered = sub_bridge._render_parked_messages(msgs, directive="DIR", max_bytes=36_000)
    assert "DIR" in rendered
    assert "hello" in rendered
    assert "earlier turns omitted" not in rendered


def test_default_byte_budget_and_env_override(monkeypatch) -> None:
    assert sub_bridge._PARKED_PROMPT_MAX_BYTES == 160_000
    monkeypatch.delenv("FREEHAND_AGY_PROMPT_MAX_BYTES", raising=False)
    assert sub_bridge._resolve_agy_prompt_max_bytes() == 160_000
    monkeypatch.setenv("FREEHAND_AGY_PROMPT_MAX_BYTES", "12345")
    assert sub_bridge._resolve_agy_prompt_max_bytes() == 12_345
    assert sub_bridge._resolve_agy_prompt_max_bytes(4000) == 4000
    monkeypatch.setenv("FREEHAND_AGY_PROMPT_MAX_BYTES", "not-a-number")
    assert sub_bridge._resolve_agy_prompt_max_bytes() == 160_000
    monkeypatch.setenv("FREEHAND_AGY_PROMPT_MAX_BYTES", "-10")
    assert sub_bridge._resolve_agy_prompt_max_bytes() == 160_000


def test_render_parked_messages_strict_utf8_invariant_multibyte_and_tiny_budgets() -> None:
    multibyte_msgs = [
        {"role": "system", "content": "系统人设🚀" * 200},
        {"role": "user", "content": "历史消息😀中文测试" * 500},
        {"role": "assistant", "content": "回复内容🔥" * 500},
        {"role": "user", "content": "最新问题🎯请完整处理" * 30},
    ]
    for limit in (500, 200, 80, 25):
        out = sub_bridge._render_parked_messages(
            multibyte_msgs,
            directive="MCP_DIR",
            max_bytes=limit,
        )
        encoded = out.encode("utf-8")
        assert len(encoded) <= limit
        assert encoded.decode("utf-8") == out

    giant_single = [
        {"role": "system", "content": "Ray"},
        {"role": "user", "content": "头部标识 " + ("汉😀" * 80_000) + " 尾部标识"},
    ]
    out_giant = sub_bridge._render_parked_messages(
        giant_single,
        directive="KEEP_DIRECTIVE",
        max_bytes=160_000,
    )
    assert len(out_giant.encode("utf-8")) <= 160_000
    assert out_giant.startswith("KEEP_DIRECTIVE")
    assert "头部标识" in out_giant and "尾部标识" in out_giant

    oversized_delta = [
        {"role": "user", "content": "DELTA_OLD " + ("中" * 40_000)},
        {"role": "user", "content": "DELTA_LATEST_REQUEST"},
    ]
    out_delta = sub_bridge._render_parked_messages(oversized_delta, directive="", max_bytes=2000)
    assert len(out_delta.encode("utf-8")) <= 2000
    assert "DELTA_LATEST_REQUEST" in out_delta


def test_render_parked_messages_never_trims_directive_on_huge_system_prompt() -> None:
    """Codex P2 regression: trimming a huge system prompt must never trim the MCP directive."""
    directive = "PARKED_MCP_DIRECTIVE_MUST_SURVIVE"
    msgs = [
        {"role": "system", "content": "SYS_HEAD " + ("S" * 80_000) + " SYS_TAIL"},
        {"role": "user", "content": "LATEST_QUESTION_AFTER_HUGE_SYS"},
    ]
    for limit in (2000, 36_000):
        out = sub_bridge._render_parked_messages(msgs, directive=directive, max_bytes=limit)
        assert len(out.encode("utf-8")) <= limit
        assert out.startswith(directive)
        assert "SYS_HEAD" in out and "SYS_TAIL" in out
        assert "LATEST_QUESTION_AFTER_HUGE_SYS" in out


def test_render_parked_messages_protects_assistant_context_bootstrap_in_500kb_transcript() -> None:
    """Ray amnesia regression: leading <context><assistant-context> user block stays protected."""
    bootstrap_standalone = (
        "<context>\n"
        '<assistant-context home="/home/ray">\n'
        "SELF_MARKER\nUSER_MARKER\nMEMORY_MARKER\n"
        "</assistant-context>\n"
        "</context>"
    )
    for combined in (False, True):
        first_user = (
            bootstrap_standalone + ("\n\nFIRST_REAL_TURN_QUESTION" if combined else "")
        )
        msgs = [
            {"role": "system", "content": "prompt.md short system prompt"},
            {"role": "user", "content": first_user},
        ]
        for i in range(130):
            msgs.append({"role": "user", "content": f"old user {i} " + ("x" * 2000)})
            msgs.append({"role": "assistant", "content": f"old reply {i} " + ("y" * 2000)})
        msgs.append({"role": "user", "content": "LATEST_REAL_REQUEST"})

        out = sub_bridge._render_parked_messages(msgs, directive="DIR", max_bytes=160_000)
        assert len(out.encode("utf-8")) <= 160_000
        sys_start = out.index("<SYSTEM_INSTRUCTIONS>")
        sys_end = out.index("</SYSTEM_INSTRUCTIONS>")
        sys_section = out[sys_start:sys_end]
        assert "prompt.md short system prompt" in sys_section
        for marker in ("SELF_MARKER", "USER_MARKER", "MEMORY_MARKER"):
            assert marker in sys_section
        if combined:
            assert "FIRST_REAL_TURN_QUESTION" not in sys_section
        req_section = out[out.index("<ACTIVE_REQUEST>") : out.index("</ACTIVE_REQUEST>")]
        assert "LATEST_REAL_REQUEST" in req_section


def test_render_parked_messages_pins_latest_real_user_and_isolates_progress() -> None:
    msgs = [
        {"role": "system", "content": "Ray sys"},
        {"role": "user", "content": "OLD_COMPLETED_TASK_ALPHA"},
        {"role": "assistant", "content": "Done alpha."},
        {"role": "user", "content": "CURRENT_ACTIVE_TASK_BETA"},
        {
            "role": "assistant",
            "content": "Checking logs.",
            "tool_calls": [
                {"id": "call_prog1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"ls"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_prog1", "content": "LOG_HEAD " + ("L" * 200_000) + " LOG_TAIL"},
        {"role": "user", "content": "[harness] turn 7 | context 12,000 tokens"},
        {"role": "user", "content": "[status] turn 7 | ok"},
    ]
    out = sub_bridge._render_parked_messages(msgs, directive="DIR", max_bytes=160_000)
    assert len(out.encode("utf-8")) <= 160_000

    hist_sec = out[out.index("<HISTORICAL_CONTEXT>") : out.index("</HISTORICAL_CONTEXT>")]
    req_sec = out[out.index("<ACTIVE_REQUEST>") : out.index("</ACTIVE_REQUEST>")]
    prog_sec = out[out.index("<ACTIVE_REQUEST_PROGRESS>") : out.index("</ACTIVE_REQUEST_PROGRESS>")]

    assert sub_bridge._HIST_DISCLAIMER in hist_sec
    assert "OLD_COMPLETED_TASK_ALPHA" in hist_sec
    assert "CURRENT_ACTIVE_TASK_BETA" in req_sec
    assert "[harness]" not in req_sec and "[status]" not in req_sec
    assert sub_bridge._PROG_DISCLAIMER in prog_sec
    assert "[harness] turn 7" in prog_sec and "[status] turn 7" in prog_sec
    assert "LOG_HEAD" in prog_sec and "LOG_TAIL" in prog_sec


def test_render_parked_messages_stage1_compresses_old_tools_and_stage2_drops_orphan_tools() -> None:
    # Stage 1: 8 historical tool turns (~120KB) under 80KB compresses oldest 4 and keeps latest 4 full.
    msgs_s1: list[dict[str, Any]] = [{"role": "system", "content": "Ray sys"}]
    for i in range(8):
        cid = f"c_{i}"
        msgs_s1.append({"role": "user", "content": f"ask {i}"})
        msgs_s1.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "bash", "arguments": f'{{"i":{i}}}'}}
            ],
        })
        msgs_s1.append({"role": "tool", "tool_call_id": cid, "content": f"TOOL_{i}_" + ("Z" * 15_000)})
    msgs_s1.append({"role": "user", "content": "FINAL_REQUEST"})

    out_s1 = sub_bridge._render_parked_messages(msgs_s1, directive="DIR", max_bytes=80_000)
    assert len(out_s1.encode("utf-8")) <= 80_000
    assert "earlier turns omitted" not in out_s1
    assert "summarized from" in out_s1
    for i in range(4, 8):
        assert f"TOOL_{i}_" + ("Z" * 15_000) in out_s1
    for i in range(4):
        assert f"TOOL_{i}_" + ("Z" * 15_000) not in out_s1

    # Stage 2: aggressive drop leaves no orphan leading tool result or dangling call_id.
    msgs_s2: list[dict[str, Any]] = [{"role": "system", "content": "Ray sys"}]
    for i in range(25):
        cid = f"pair_{i}"
        msgs_s2.append({"role": "user", "content": f"user turn {i} " + ("U" * 800)})
        msgs_s2.append({
            "role": "assistant",
            "content": f"asst turn {i}",
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "bash", "arguments": f'{{"i":{i}}}'}}
            ],
        })
        msgs_s2.append({"role": "tool", "tool_call_id": cid, "content": f"RESULT_{i}_" + ("R" * 1800)})
    msgs_s2.append({"role": "user", "content": "NEWEST_REQUEST"})

    out_s2 = sub_bridge._render_parked_messages(msgs_s2, directive="DIR", max_bytes=12_000)
    assert len(out_s2.encode("utf-8")) <= 12_000
    hist_s2 = out_s2[out_s2.index("<HISTORICAL_CONTEXT>") : out_s2.index("</HISTORICAL_CONTEXT>")]
    import re

    tool_matches = list(re.finditer(r"\[Tool result \(call_id=(pair_\d+)\)\]", hist_s2))
    assert tool_matches
    first_tool_pos = tool_matches[0].start()
    first_user_or_asst = min(
        [p for p in (hist_s2.find("[User]\n"), hist_s2.find("[Assistant]\n")) if p >= 0]
    )
    assert first_user_or_asst < first_tool_pos
    for m in tool_matches:
        cid = m.group(1)
        assert f"id={cid}]" in hist_s2[: m.start()]


def test_render_parked_messages_small_delta_passthrough() -> None:
    delta = [{"role": "tool", "tool_call_id": "c1", "content": "ok"}, {"role": "user", "content": "next"}]
    out = sub_bridge._render_parked_messages(delta, directive="", max_bytes=160_000)
    assert "<SYSTEM_INSTRUCTIONS>" not in out
    assert "<HISTORICAL_CONTEXT>" not in out
    assert "<ACTIVE_REQUEST>" not in out
    assert "[Tool result (call_id=c1)]\nok" in out
    assert "[User]\nnext" in out


def test_agy_acp_session_aborted_sse_and_empty_complete_turn(tmp_path, monkeypatch) -> None:
    fake_agy = _make_script(tmp_path / "agy", _FAKE_PARKED_AGY)
    monkeypatch.setenv("FAKE_ACP_MODE", "parked")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    mgr = sub_bridge.AgyACPSessionManager()
    try:
        gen = mgr.stream_turn(
            "sse-abort",
            "agy-sub/gemini-4-neon",
            [{"role": "user", "content": "hi"}],
            [],
            model_id="gemini-4-neon",
            effort="",
            timeout_s=10.0,
            binary=fake_agy,
        )
        first_chunk = next(gen)
        assert b"chat.completion.chunk" in first_chunk
        assert mgr.get_session("sse-abort") is not None
        gen.close()
        assert mgr.get_session("sse-abort") is None

        sess = mgr.begin_turn(
            "empty-turn",
            [{"role": "user", "content": "hello"}],
            [],
            model_id="gemini-4-neon",
            effort="",
            timeout_s=10.0,
            binary=fake_agy,
        )
        before_hashes = list(sess.synced_hashes)
        sess.complete_turn("   ", {})
        assert sess.synced_hashes == before_hashes
        sess.complete_turn("actual reply", {})
        assert len(sess.synced_hashes) == len(before_hashes) + 1
    finally:
        mgr.shutdown()
