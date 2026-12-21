"""Unit and integration tests for Gateway core: dedup, chunking, security gate, commands, routing, Hub API."""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from fake_providers import FakeChat
from freehand import server, session
from freehand.assistant import home as assistant_home
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.dedup import DedupCache
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import Attachment, InboundMessage
from repl_driver import wait_until

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XkAAAAASUVORK5CYII="
)


def test_dedup_cache_lru_and_ttl(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("freehand.gateway.dedup.time.monotonic", lambda: clock[0])
    cache = DedupCache(max_entries=2, ttl_s=10.0)
    assert cache.seen("a") is False
    assert cache.seen("b") is False
    assert cache.seen("a") is True  # refresh "a" so "b" is now least-recently-used
    assert cache.seen("c") is False  # evicts "b"
    assert cache.seen("b") is False
    clock[0] = 120.0
    assert cache.seen("c") is False  # expired


def test_chunk_markdown_preserves_code_fences_and_respects_limit():
    body = "intro line\n```python\n" + "\n".join(f"x_{i} = {i}" for i in range(40)) + "\n```\noutro"
    chunks = chunk_markdown(body, limit=80)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= 80
    # Every chunk containing code must be properly balanced with ``` fences.
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0
    assert chunks[1].startswith("```python\n")

    oversized = "word " * 50 + "\n" + "x" * 120
    for chunk in chunk_markdown(oversized, limit=50):
        assert len(chunk) <= 50


def test_channel_store_security_gate_pairing_and_bindings(tmp_path):
    store = ChannelStore(tmp_path / "channels.json")

    dm_unknown = InboundMessage(platform="local", chat_id="c1", sender_id="stranger", is_dm=True, text="hi")
    d1 = store.authorize(dm_unknown)
    assert not d1.allowed and d1.reason == "pairing_required" and d1.challenge_code
    assert f"freehand gateway approve {d1.challenge_code}" in (d1.reply_text or "")

    # Repeated DM from same sender reuses unexpired pairing code.
    d2 = store.authorize(dm_unknown)
    assert d2.challenge_code == d1.challenge_code

    # Non-owner group message is silently ignored.
    grp_unknown = InboundMessage(platform="local", chat_id="g1", sender_id="stranger", is_dm=False, text="hi")
    dg = store.authorize(grp_unknown)
    assert not dg.allowed and dg.reason == "group_non_owner_ignored" and dg.reply_text is None

    # Approve pairing code -> sender becomes owner.
    approved = store.approve_code(d1.challenge_code)
    assert approved["platform"] == "local" and approved["user_id"] == "stranger"
    assert store.authorize(dm_unknown).allowed is True
    assert store.authorize(grp_unknown).allowed is True
    assert oct(store.path.stat().st_mode)[-3:] == "600"

    # Expired code cannot be approved.
    code = store.create_pairing_code("local", "u2", ttl_s=60.0)["code"]
    data = json.loads(store.path.read_text(encoding="utf-8"))
    data["pairings"][code]["expires_at"] = time.time() - 5
    store.path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown or expired"):
        store.approve_code(code)

    # Bind & unbind group chat.
    proj = tmp_path / "proj"
    proj.mkdir()
    rec = store.bind_chat("local", "g1", "project", path=str(proj))
    assert rec["mode"] == "project" and rec["path"] == str(proj.resolve())
    assert store.get_binding("local", "g1")["path"] == str(proj.resolve())
    assert store.unbind_chat("local", "g1") is True
    assert store.get_binding("local", "g1") is None

    # Secret redaction never leaks raw tokens.
    store.set_adapter_config("telegram", {"bot_token": "secret-123", "bot_token_env": "TELEGRAM_BOT_TOKEN"})
    status = store.redacted_status()
    assert status["adapters_config"]["telegram"]["bot_token"] == "<configured>"
    assert status["adapters_config"]["telegram"]["bot_token_env"] == "TELEGRAM_BOT_TOKEN"
    assert "secret-123" not in json.dumps(status)


def _hub_request(base: str, token: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode()}


def test_gateway_end_to_end_pairing_tool_call_steer_attachments_and_commands(tmp_path):
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": "echo GW_TOOL_OK"})]},
        {"content": "Tool said GW_TOOL_OK."},
        {"content": "Second reply."},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True, start_gateway=True)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        # 1. Unauthorized DM is rejected with pairing challenge (zero model calls).
        st, denied = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "hello",
            "chat_id": "dm-1",
            "sender_id": "owner-1",
            "message_id": "m-1",
            "wait": True,
        })
        assert st == 200 and denied["result"]["status"] == "denied"
        code = denied["result"]["pairing_code"]
        assert len(srv.requests) == 0

        # 2. Duplicate message_id is suppressed.
        st, dup = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "hello",
            "chat_id": "dm-1",
            "sender_id": "owner-1",
            "message_id": "m-1",
            "wait": True,
        })
        assert st == 200 and dup["result"]["status"] == "duplicate"

        # 3. Approve pairing code via Hub endpoint.
        st, app = _hub_request(base, hub.token, "/api/gateway/approve", {"code": code})
        assert st == 200 and app["user_id"] == "owner-1"

        # 4. Built-in slash commands run in Python before any LLM call.
        for cmd, expected in (
            ("/help", "/status"),
            ("/status", ("Daemon: persistent", "守护进程：常驻")),
            ("/stop", ("Nothing is running", "当前会话没有正在运行的任务")),
            ("/model", "mock-chat"),
        ):
            st, res = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
                "text": cmd,
                "chat_id": "dm-1",
                "sender_id": "owner-1",
                "wait": True,
            })
            assert st == 200 and res["result"]["status"] == "command"
            last_text = res["outbox"][-1]["text"]
            if isinstance(expected, tuple):
                assert any(tok in last_text for tok in expected), last_text
            else:
                assert expected in last_text
        assert len(srv.requests) == 0

        # 5. Owner DM runs real bash tool call and delivers reply back through LocalAdapter.
        st, run_res = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "Run the check command",
            "chat_id": "dm-1",
            "sender_id": "owner-1",
            "message_id": "m-2",
            "attachments": [
                {"kind": "file", "name": "notes.txt", "data": base64.b64encode(b"hello file").decode("ascii")},
                {"kind": "image", "name": "dot.png", "mime": "image/png",
                 "data": base64.b64encode(PNG_1X1).decode("ascii")},
            ],
            "wait": True,
            "timeout": 20,
        })
        assert st == 200 and run_res["result"]["status"] == "started"
        sid = run_res["result"]["session_id"]
        assert sid == assistant_home.get_canonical_session_id()
        finals = [item for item in run_res["outbox"] if not item["progress"]]
        assert finals and "GW_TOOL_OK" in finals[-1]["text"]
        assert any(item.get("reaction") == "THINKING" for item in run_res["outbox"])
        assert any(item.get("reaction") == "OK" for item in run_res["outbox"])
        # File attachment was saved inside assistant_home/attachments.
        saved_files = list(assistant_home.attachments_dir().iterdir())
        assert saved_files and saved_files[0].read_bytes() == b"hello file"

        # 6. /model switch updates session model without calling LLM.
        st, mod = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "/model mock-chat-v2",
            "chat_id": "dm-1",
            "sender_id": "owner-1",
            "wait": True,
        })
        assert st == 200 and "mock-chat-v2" in mod["outbox"][-1]["text"]
        assert hub.controller(sid).state()["model"] == "mock-chat-v2"

        # 7. Group chat binding routes owner message to bound project directory (even when untrusted).
        proj = tmp_path / "group-proj"
        proj.mkdir()
        st, bnd = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": f"/bind {proj}",
            "chat_id": "grp-42",
            "sender_id": "owner-1",
            "is_dm": False,
            "wait": True,
        })
        assert st == 200 and any(tok in bnd["outbox"][-1]["text"] for tok in ("Bound", "已将"))

        st, g_run = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "Say second reply",
            "chat_id": "grp-42",
            "sender_id": "owner-1",
            "is_dm": False,
            "wait": True,
            "timeout": 20,
        })
        assert st == 200 and g_run["result"]["session_id"] != sid
        group_ctrl = hub.controller(g_run["result"]["session_id"])
        assert Path(group_ctrl.cwd).resolve() == proj.resolve()
        assert group_ctrl.agent.cfg.get("project_instructions") is False
        assert any("Second reply." in item["text"] for item in g_run["outbox"] if not item["progress"])

        # 8. Hub /api/assistant and /api/gateway/status report canonical session & local adapter.
        st, asst = _hub_request(base, hub.token, "/api/assistant")
        assert st == 200 and asst["session_id"] == sid and asst["persistent"] is True
        assert asst["rsi"]["exists"] is False and asst["rsi"]["mode"] == "auto"
        st, hl = _hub_request(base, hub.token, "/api/health")
        assert st == 200 and hl["ok"] is True and hl["status"] == "ok"
        st, gws = _hub_request(base, hub.token, "/api/gateway/status")
        assert st == 200 and gws["enabled"] is True and gws["owners"]["local"] == ["owner-1"]
        st, outbox = _hub_request(base, hub.token, "/api/gateway/local/outbox?chat_id=dm-1")
        assert st == 200 and len(outbox["items"]) >= 3

        # 9. Gateway /status includes RSI summary; /rsi and /veto-code work offline with zero LLM calls.
        st_s, s_res = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "/status", "chat_id": "dm-1", "sender_id": "owner-1", "is_dm": True, "wait": True, "timeout": 10,
        })
        assert st_s == 200 and any(tok in s_res["outbox"][-1]["text"] for tok in ("RSI (auto):", "RSI（auto）："))
        st_r, r_res = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "/rsi status", "chat_id": "dm-1", "sender_id": "owner-1",
            "is_dm": True, "wait": True, "timeout": 10,
        })
        assert st_r == 200 and any(tok in r_res["outbox"][-1]["text"] for tok in ("RSI mode:", "RSI 模式："))
        st_v, v_res = _hub_request(base, hub.token, "/api/gateway/local/inbound", {
            "text": "/veto-code --dry-run", "chat_id": "dm-1", "sender_id": "owner-1",
            "is_dm": True, "wait": True, "timeout": 10,
        })
        assert st_v == 200 and "No promoted RSI experiment" in v_res["outbox"][-1]["text"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_gateway_steers_when_controller_already_busy(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def slow_reply(body):
        entered.set()
        release.wait(timeout=5.0)
        return {"content": "Finished first turn."}

    srv = FakeChat([slow_reply, {"content": "Steered reply."}])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local}, progress_interval_s=0.0)
    hub.gateway = gw
    gw.start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        first = local.submit({"text": "first long task", "chat_id": "dm-s", "sender_id": "owner-1"}, wait=False)
        assert first["result"]["status"] == "started"
        assert entered.wait(timeout=5.0)

        # Second inbound message arrives while Controller is busy: must steer/queue, never fail with SessionBusy.
        second = local.submit({"text": "follow up while busy", "chat_id": "dm-s", "sender_id": "owner-1"}, wait=False)
        assert second["result"]["status"] == "queued"

        release.set()
        wait_until(lambda: not hub.controller(first["result"]["session_id"]).busy, timeout=10.0)
        wait_until(
            lambda: any("Finished first turn." in m["text"] or "Steered reply." in m["text"]
                        for m in local.outbox("dm-s") if not m["progress"]),
            timeout=10.0,
        )
    finally:
        release.set()
        httpd.server_close()
        srv.close()


def test_gateway_ignores_non_owner_group_and_handles_attachment_helper(tmp_path):
    httpd, hub = server.make_server(tmp_path, 0)
    local = LocalAdapter()
    store = ChannelStore()
    gw = GatewayManager(hub, store=store, adapters={"local": local})
    gw.start()
    try:
        res = gw.handle_inbound(InboundMessage(
            platform="local",
            chat_id="g-1",
            sender_id="rand-user",
            is_dm=False,
            text="hey",
            attachments=[Attachment(kind="file", name="../escape.txt", data=b"x")],
        ))
        assert res["status"] == "denied" and res["reason"] == "group_non_owner_ignored"
        assert local.outbox("g-1") == []
        images, notes = gw._prepare_attachments([Attachment(kind="file", name="../../evil.txt", data=b"safe")])
        assert images == [] and len(notes) == 1
        assert "evil.txt" in notes[0] and ".." not in notes[0]
    finally:
        gw.stop()
        httpd.server_close()
