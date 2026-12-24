"""Tests for local coding-tool subscription bridge, ACP/CLI adapters, tool bridging, and Hub /api/bridge/v1/*."""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from freehand import server
from freehand.assistant import home as assistant_home
from freehand.assistant import providers as asst_providers
from freehand.assistant import sub_bridge
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


def _make_exec_script(path: Path, body: str) -> str:
    content = f"#!{sys.executable}\n{body}\n"
    path.write_text(content, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


def _http_call(
    base: str,
    path: str,
    *,
    token: str = "",
    body: dict[str, Any] | None = None,
) -> tuple[int, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        base + path,
        data=data,
        headers=headers,
        method="GET" if body is None else "POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def test_strip_api_keys_and_parse_bridge_model(monkeypatch):
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "XAI_API_KEY",
        "CURSOR_API_KEY",
    ):
        monkeypatch.setenv(key, "should-be-stripped")
    monkeypatch.setenv("KEEP_ME_VAR", "ok")
    clean = sub_bridge.build_clean_env()
    for key in sub_bridge.STRIP_API_KEY_ENVS:
        assert key not in clean
    assert clean.get("KEEP_ME_VAR") == "ok"

    assert sub_bridge.parse_bridge_model("agy-sub/gemini-4-neon-low") == ("agy-sub", "gemini-4-neon-low")
    assert sub_bridge.parse_bridge_model("codex/default") == ("codex-sub", "default")
    assert sub_bridge.parse_bridge_model("grok-sub") == ("grok-sub", "default")
    with pytest.raises(sub_bridge.BridgeError) as exc:
        sub_bridge.parse_bridge_model("unknown/model")
    assert exc.value.code == "INVALID_BACKEND"


def test_parse_tool_calls_single_parallel_stringified_and_guard():
    single = '```freehand-tool-call\n{"name":"bash","arguments":{"command":"echo hi","description":"hi"}}\n```'
    txt, calls = sub_bridge.parse_tool_calls(single, allowed_tools={"bash"})
    assert txt == "" and len(calls) == 1
    assert calls[0]["type"] == "function"
    assert calls[0]["id"].startswith("call_")
    assert calls[0]["function"]["name"] == "bash"
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "echo hi", "description": "hi"}

    parallel = (
        "```freehand-tool-call\n"
        '[{"name":"bash","arguments":{"command":"echo 1"}},'
        '{"name":"bash","arguments":"{\\"command\\":\\"echo 2\\"}"}]\n'
        "```"
    )
    txt2, calls2 = sub_bridge.parse_tool_calls(parallel, allowed_tools={"bash"})
    assert txt2 == "" and len(calls2) == 2
    assert json.loads(calls2[1]["function"]["arguments"]) == {"command": "echo 2"}

    # Disallowed tool name is rejected and left untouched as plain text.
    bad = '```freehand-tool-call\n{"name":"secret_tool","arguments":{}}\n```'
    txt3, calls3 = sub_bridge.parse_tool_calls(bad, allowed_tools={"bash"})
    assert calls3 == [] and "secret_tool" in txt3

    # Plain reply stays plain.
    plain, calls4 = sub_bridge.parse_tool_calls("Hello world", allowed_tools={"bash"})
    assert plain == "Hello world" and calls4 == []


def test_agy_acp_mock_handshake_env_strip_permission_cancel_and_auth_error(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "leak-check-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak-check-anthropic")
    log_file = tmp_path / "agy-log.json"

    fake_agy = _make_exec_script(
        tmp_path / "fake_agy.py",
        f"""
import json, os, sys
if sys.argv[1:] == ["models"]:
    print("Fetching available models...")
    print("gemini-4-neon-low\\tGemini Neon (Low)")
    print("gemini-4-carbon-high\\tGemini Carbon (High)")
    sys.exit(0)
assert sys.argv[1:4] == ["acp", "--sandbox", "--include-default-customizations=false"]
assert "--disable-telemetry" in sys.argv
mode = os.environ.get("FAKE_AGY_MODE", "ok")
log = {{"env_openai": "OPENAI_API_KEY" in os.environ, "env_anth": "ANTHROPIC_API_KEY" in os.environ, "methods": []}}
def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    if m:
        log["methods"].append(m)
    if m == "initialize":
        emit({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"protocolVersion": 1, "agentInfo": {{"name": "mock"}}}}}})
    elif m == "session/new":
        # Startup warning chunk arriving before session/new response must be ignored.
        emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": "s1",
            "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "IGNORE"}}}}
        }}}})
        if mode == "auth_err":
            err = {{"code": -32000, "message": "Authentication required"}}
            emit({{"jsonrpc": "2.0", "id": msg["id"], "error": err}})
            break
        emit({{"jsonrpc": "2.0", "id": msg["id"], "result": {{
            "sessionId": "s1",
            "configOptions": [{{"id": "model", "category": "model", "currentValue": "gemini-4-neon"}}]
        }}}})
    elif m == "session/set_config_option":
        log["set_model"] = msg["params"]["value"]
        emit({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"configOptions": []}}}})
    elif m == "session/prompt":
        if mode == "hang":
            import time; time.sleep(10)
        emit({{"jsonrpc": "2.0", "id": 999, "method": "session/request_permission", "params": {{}}}})
        perm_resp = json.loads(sys.stdin.readline())
        log["perm_outcome"] = perm_resp["result"]["outcome"]["outcome"]
        emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": "s1",
            "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "AGY_"}}}}
        }}}})
        emit({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": "s1",
            "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "REPLY"}}}}
        }}}})
        with open({str(log_file)!r}, "w", encoding="utf-8") as lf:
            lf.write(json.dumps(log))
        emit({{"jsonrpc": "2.0", "id": msg["id"], "result": {{"stopReason": "end_turn"}}}})
        break
""",
    )

    disc = sub_bridge.discover_agy_models(binary=fake_agy, use_cache=False)
    assert disc["ok"] is True and "gemini-4-neon-low" in disc["models"]

    monkeypatch.setenv("FAKE_AGY_MODE", "ok")
    reply = sub_bridge.run_agy_acp("hello", model_id="gemini-4-neon-low", binary=fake_agy, timeout_s=10)
    assert reply == "AGY_REPLY"
    logged = json.loads(log_file.read_text(encoding="utf-8"))
    assert logged["env_openai"] is False and logged["env_anth"] is False
    assert logged["set_model"] == "gemini-4-neon-low"
    assert logged["perm_outcome"] == "cancelled"

    monkeypatch.setenv("FAKE_AGY_MODE", "auth_err")
    with pytest.raises(sub_bridge.BridgeError) as auth_exc:
        sub_bridge.run_agy_acp("hello", binary=fake_agy, timeout_s=10)
    assert auth_exc.value.code == "SUBSCRIPTION_AUTH_REQUIRED" and auth_exc.value.status == 401

    monkeypatch.setenv("FAKE_AGY_MODE", "hang")
    with pytest.raises(sub_bridge.BridgeError) as to_exc:
        sub_bridge.run_agy_acp("hello", binary=fake_agy, timeout_s=1.0)
    assert to_exc.value.code == "CLI_TIMEOUT" and to_exc.value.status == 504


def test_codex_claude_grok_cursor_dsh_mock_adapters_and_env_stripping(tmp_path, monkeypatch):
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "CURSOR_API_KEY"):
        monkeypatch.setenv(key, "secret-must-strip")

    fake_codex = _make_exec_script(
        tmp_path / "fake_codex.py",
        """
import json, os, sys
assert "OPENAI_API_KEY" not in os.environ and "CODEX_API_KEY" not in os.environ
if sys.argv[1:] == ["login", "status"]:
    print(os.environ.get("FAKE_CODEX_AUTH", "Logged in using ChatGPT"))
    sys.exit(0 if "ChatGPT" in os.environ.get("FAKE_CODEX_AUTH", "Logged in using ChatGPT") else 1)
assert sys.argv[1:3] == ["exec", "--json"] and sys.argv[-1] == "-"
assert "--disable" in sys.argv and "shell_tool" in sys.argv and "unified_exec" in sys.argv
_prompt = sys.stdin.read()
assert "PROMPT_CODEX" in _prompt
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "CODEX_OK"}}))
print(json.dumps({"type": "turn.completed"}))
""",
    )
    assert sub_bridge.run_codex_cli("PROMPT_CODEX", binary=fake_codex) == "CODEX_OK"
    monkeypatch.setenv("FAKE_CODEX_AUTH", "Not logged in")
    with pytest.raises(sub_bridge.BridgeError) as exc:
        sub_bridge.run_codex_cli("PROMPT_CODEX", binary=fake_codex)
    assert exc.value.code == "SUBSCRIPTION_AUTH_REQUIRED"

    fake_claude = _make_exec_script(
        tmp_path / "fake_claude.py",
        """
import json, os, sys
assert "ANTHROPIC_API_KEY" not in os.environ
assert "--tools" in sys.argv and "--no-session-persistence" in sys.argv
_ = sys.stdin.read()
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "CLAUDE_OK"}]}}))
print(json.dumps({"type": "result", "result": "CLAUDE_OK"}))
""",
    )
    assert sub_bridge.run_claude_cli("hi", binary=fake_claude) == "CLAUDE_OK"

    fake_grok = _make_exec_script(
        tmp_path / "fake_grok.py",
        """
import json, os, sys
assert "XAI_API_KEY" not in os.environ
assert "--no-auto-update" not in sys.argv and "--no-memory" not in sys.argv
assert "--no-plan" in sys.argv and "--prompt-file" in sys.argv
pf = sys.argv[sys.argv.index("--prompt-file") + 1]
assert "GROK_PROMPT" in open(pf, encoding="utf-8").read()
print(json.dumps({"type": "text", "data": "GROK_OK"}))
""",
    )
    assert sub_bridge.run_grok_cli("GROK_PROMPT", binary=fake_grok) == "GROK_OK"

    fake_cursor = _make_exec_script(
        tmp_path / "fake_cursor.py",
        """
import json, os, sys
assert "CURSOR_API_KEY" not in os.environ
src = os.environ.get("FAKE_CURSOR_SRC", "login")
print(json.dumps({"type": "system", "subtype": "init", "apiKeySource": src}))
print(json.dumps({"type": "result", "result": "CURSOR_OK"}))
""",
    )
    assert sub_bridge.run_cursor_cli("hi", binary=fake_cursor) == "CURSOR_OK"
    monkeypatch.setenv("FAKE_CURSOR_SRC", "env")
    with pytest.raises(sub_bridge.BridgeError) as c_exc:
        sub_bridge.run_cursor_cli("hi", binary=fake_cursor)
    assert c_exc.value.code == "SUBSCRIPTION_AUTH_REQUIRED"

    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:8119")
    fake_dsh = _make_exec_script(
        tmp_path / "fake_dsh.py",
        """
import os, sys
assert "all_proxy" not in os.environ
assert sys.argv[1:3] == ["--profile", "headless"]
print("DSH_OK:" + sys.argv[3])
""",
    )
    assert sub_bridge.run_dsh_cli("hello", binary=fake_dsh) == "DSH_OK:hello"


def test_hub_bridge_endpoints_sse_and_end_to_end_bash_tool_execution(tmp_path, monkeypatch):
    calls: list[str] = []

    def fake_runner(backend: str, model_id: str, prompt: str, timeout_s: float) -> str:
        calls.append(f"{backend}/{model_id}")
        if "\n[Tool result (call_id=" not in prompt:
            return (
                "```freehand-tool-call\n"
                '{"name":"bash","arguments":{"command":"echo BRIDGE_E2E_OK","description":"test"}}\n'
                "```"
            )
        assert "BRIDGE_E2E_OK" in prompt
        return "Verified output: BRIDGE_E2E_OK"

    monkeypatch.setitem(sub_bridge._BACKEND_RUNNERS, "agy-sub", lambda p, model_id="default", timeout_s=180.0: (
        fake_runner("agy-sub", model_id, p, timeout_s)
    ))

    httpd, hub = server.make_server(tmp_path, 0)
    local = LocalAdapter()
    gw = GatewayManager(hub, store=ChannelStore(), adapters={"local": local})
    hub.gateway = gw
    gw.start()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = hub.url
    try:
        # Unauthenticated request is rejected.
        st, _ = _http_call(base, "/api/bridge/v1/models")
        assert st == 403

        st, body = _http_call(base, "/api/bridge/v1/models", token=hub.token)
        assert st == 200
        model_ids = [m["id"] for m in json.loads(body)["data"]]
        assert "agy-sub/default" in model_ids and "codex-sub/default" in model_ids

        # Non-stream completion returns tool_calls cleanly.
        st, resp = _http_call(base, "/api/bridge/v1/chat/completions", token=hub.token, body={
            "model": "agy-sub/gemini-4-neon-low",
            "messages": [{"role": "user", "content": "run echo"}],
            "tools": [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}],
            "stream": False,
        })
        assert st == 200
        parsed = json.loads(resp)
        assert parsed["choices"][0]["finish_reason"] == "tool_calls"
        assert parsed["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "bash"

        # Streaming SSE emits data chunks and terminates with [DONE].
        st, sse = _http_call(base, "/api/bridge/v1/chat/completions", token=hub.token, body={
            "model": "agy-sub/gemini-4-neon-low",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}],
            "stream": True,
        })
        assert st == 200 and "data: [DONE]" in sse and "tool_calls" in sse

        # Provider profile add/use/hot-switch routes real Agent bash turn through Hub bridge!
        prof = hub.providers.add_profile("local-agy", preset="agy-sub", model="gemini-4-neon-low", activate=True)
        assert prof["auth"] == "subscription_bridge" and prof["model"] == "agy-sub/gemini-4-neon-low"
        gw.store.allow_owner("local", "owner-1")
        local.submit({"text": "run test command", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=20)
        sid = assistant_home.get_canonical_session_id()
        assert sid is not None
        deadline = time.time() + 10
        while hub.controller(sid).busy and time.time() < deadline:
            time.sleep(0.05)
        finals = [item["text"] for item in local.outbox("dm-1") if not item["progress"]]
        assert finals and "BRIDGE_E2E_OK" in finals[-1]
        assert any(c == "agy-sub/gemini-4-neon-low" for c in calls)

        # Offline detect lists grok & cursor-agent without spawning subprocesses.
        det = asst_providers.detect_host_providers(probe_local=False)
        assert "grok" in det["coding_tools"] and "cursor-agent" in det["coding_tools"]
        assert "subscription_readiness" in det
    finally:
        gw.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        os.environ.pop(sub_bridge.BRIDGE_TOKEN_ENV, None)


def test_render_bridge_prompt_agy_sub_replay_byte_budget_and_isolation() -> None:
    tools = [{
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run shell command",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }]
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "Short prompt.md instructions"},
        {
            "role": "user",
            "content": (
                "<context>\n"
                '<assistant-context home="/home/ray">\n'
                "RAY_SELF_IDENTITY\nBOSS_PROFILE\nLONG_TERM_MEMORY\n"
                "</assistant-context>\n"
                "</context>"
            ),
        },
        {"role": "user", "content": "OLD_TASK_DO_NOT_REPEAT"},
    ]
    for i in range(40):
        cid = f"hist_{i}"
        msgs.append({
            "role": "assistant",
            "content": f"分析第 {i} 轮",
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo hi"}'}}
            ],
        })
        msgs.append({"role": "tool", "tool_call_id": cid, "content": f"历史输出{i}:" + ("中" * 2600)})
    msgs.extend([
        {"role": "user", "content": "LATEST_BOSS_REQUEST_MUST_WIN"},
        {
            "role": "assistant",
            "content": "执行中",
            "tool_calls": [
                {"id": "cur_1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"pwd"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "cur_1", "content": "/home/ray"},
        {"role": "user", "content": "[harness] turn 42 | context 15,000 tokens"},
    ])

    prompt = sub_bridge.render_bridge_prompt(msgs, tools=tools, backend="agy-sub")
    assert len(prompt.encode("utf-8")) <= 160_000
    assert prompt.startswith("## FreeHand Tool Bridge Protocol")
    sys_sec = prompt[prompt.index("<SYSTEM_INSTRUCTIONS>") : prompt.index("</SYSTEM_INSTRUCTIONS>")]
    assert "<assistant-context" in sys_sec
    assert "RAY_SELF_IDENTITY" in sys_sec and "BOSS_PROFILE" in sys_sec and "LONG_TERM_MEMORY" in sys_sec

    hist_sec = prompt[prompt.index("<HISTORICAL_CONTEXT>") : prompt.index("</HISTORICAL_CONTEXT>")]
    req_sec = prompt[prompt.index("<ACTIVE_REQUEST>") : prompt.index("</ACTIVE_REQUEST>")]
    prog_sec = prompt[prompt.index("<ACTIVE_REQUEST_PROGRESS>") : prompt.index("</ACTIVE_REQUEST_PROGRESS>")]
    assert "OLD_TASK_DO_NOT_REPEAT" in hist_sec
    assert "LATEST_BOSS_REQUEST_MUST_WIN" in req_sec
    assert "/home/ray" in prog_sec and "[harness] turn 42" in prog_sec

    # Explicit max_bytes also engages strict UTF-8 structured rendering for non-agy backends.
    other = sub_bridge.render_bridge_prompt(msgs, tools=tools, backend="codex-sub", max_bytes=20_000)
    assert len(other.encode("utf-8")) <= 20_000
    assert other.startswith("## FreeHand Tool Bridge Protocol")
    assert "LATEST_BOSS_REQUEST_MUST_WIN" in other
