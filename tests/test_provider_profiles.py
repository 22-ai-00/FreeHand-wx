"""Tests for unified provider profiles, redaction, detection, live hot-switch, env precedence, and /providers."""
from __future__ import annotations

import io
import json
import stat
import subprocess
import threading
import time
from typing import Any

from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import home as assistant_home
from freehand.assistant import providers as asst_providers
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


class _FakeResp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.status = status
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def test_provider_store_permissions_gitignore_and_redaction(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    store = asst_providers.ProviderStore(home_root=home.root)

    fake_secret = "sk-test-fake-value-1234567890"
    prof = store.add_profile(
        "grok-main",
        preset="grok",
        api_key=fake_secret,
        model="grok-4.6",
        activate=True,
    )
    assert prof["active"] is True
    assert fake_secret not in json.dumps(prof)
    assert prof["api_key_masked"].endswith("7890")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    # Defense-in-depth: providers.json must never enter assistant-home Git even if .gitignore is emptied.
    home.gitignore_path.write_text("# emptied\n", encoding="utf-8")
    home.memory_path.write_text("# MEMORY\n- 2026-12-20: note\n", encoding="utf-8")
    home.commit_turn(session_id="s1", turn_index=1)
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=home.root, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert "providers.json" not in tracked

    # All major presets resolve cleanly.
    for preset in ("openai", "chatgpt", "codex", "copilot", "anthropic", "grok", "deepseek", "openrouter", "ollama"):
        p = store.add_profile(f"p-{preset}", preset=preset)
        assert p["preset"] == preset

    # Remove clears stored key bridge cleanly.
    assert store.remove_profile("grok-main")["removed"] is True
    assert all(p["name"] != "grok-main" for p in store.list_profiles())


def test_detect_host_providers_and_assistant_info_readonly(tmp_path, monkeypatch):
    root = assistant_home._resolve_home_path()
    assert not root.exists()
    info = assistant_home.assistant_info(None)
    assert info["providers"]["exists"] is False
    assert info["providers"]["count"] == 0
    assert not (root / "providers.json").exists()

    secret_env_val = "dummy-env-secret-9999"
    monkeypatch.setenv("XAI_API_KEY", secret_env_val)
    detected = asst_providers.detect_host_providers(home_root=root, probe_local=False)
    assert "XAI_API_KEY" in detected["env_vars_present"]
    assert secret_env_val not in json.dumps(detected)
    assert "codex" in detected["coding_tools"] and "claude" in detected["coding_tools"]
    assert "agy" in detected["coding_tools"] and "dsh" in detected["coding_tools"]
    assert not (root / "providers.json").exists()


def test_provider_env_precedence_and_profile_key_isolation(tmp_path, monkeypatch):
    store = asst_providers.ProviderStore()
    store.add_profile(
        "prof-a",
        protocol="openai-chat",
        api_base="https://prof-a.example.test/v1",
        model="model-a",
        api_key="dummy-prof-a-key-123456",
        activate=True,
    )
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["api_base"] == "https://prof-a.example.test/v1"
    assert cfg["model"] == "model-a"
    assert cfg["api_key_env"] == "FREEHAND_PROFILE_KEY_PROF_A"

    # Explicit FREEHAND_API_BASE overrides providers.json and drops prof-a's api_key_env!
    monkeypatch.setenv("FREEHAND_API_BASE", "https://override.example.test/v1")
    monkeypatch.setenv("FREEHAND_MODEL", "model-override")
    cfg2 = session.new_config(tmp_path, interactive=True)
    assert cfg2["api_base"] == "https://override.example.test/v1"
    assert cfg2["model"] == "model-override"
    assert cfg2["api_key_env"] is None


def test_provider_test_profile_and_cli_add_stdin(tmp_path, capsys, monkeypatch):
    seen_auth: list[str] = []

    def fake_open(req: Any, timeout: float = 10.0) -> _FakeResp:
        seen_auth.append(str(req.get_header("Authorization") or ""))
        return _FakeResp({"data": [{"id": "demo-model-1"}]})

    store = asst_providers.ProviderStore()
    store.add_profile(
        "mock-ep",
        protocol="openai-chat",
        api_base="https://mock.example.test/v1",
        model="demo-model-1",
        api_key="dummy-key-abcde12345",
    )
    res = asst_providers.test_profile("mock-ep", opener=fake_open)
    assert res["ok"] is True and res["http_status"] == 200
    assert res["models_sample"] == ["demo-model-1"]
    assert seen_auth == ["Bearer dummy-key-abcde12345"]

    # CLI add with --api-key-stdin reads secret cleanly and redacts JSON output.
    monkeypatch.setattr("sys.stdin", io.StringIO("dummy-stdin-key-xyz98765\n"))
    assert cli.main([
        "provider", "add", "stdin-prof",
        "--protocol", "openai-chat",
        "--base-url", "https://stdin.example.test/v1",
        "--model", "m-stdin",
        "--api-key-stdin",
        "--json",
    ]) == 0
    raw_out = capsys.readouterr().out
    assert "dummy-stdin-key-xyz98765" not in raw_out
    data = json.loads(raw_out)
    assert data["profile"]["name"] == "stdin-prof" and data["profile"]["has_api_key"] is True


def test_hot_switch_provider_profile_and_gateway_commands(tmp_path):
    srv1 = FakeChat([{"content": "from srv1"}])
    srv2 = FakeChat([{"content": "from srv2"}])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        hub.providers.add_profile(
            "one",
            protocol="openai-chat",
            api_base=srv1.url,
            model="model-one",
            activate=True,
        )
        hub.providers.add_profile(
            "two",
            protocol="openai-chat",
            api_base=srv2.url,
            model="model-two",
        )

        # Turn 1 runs on profile "one".
        r1 = local.submit({"text": "first", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=20)
        assert r1["result"]["status"] == "started"
        canon = hub.ensure_assistant_session()
        deadline = time.time() + 10
        while (canon.busy or len(srv1.requests) < 1) and time.time() < deadline:
            time.sleep(0.02)
        assert len(srv1.requests) == 1

        # /providers lists both profiles cleanly.
        p_cmd = local.submit({"text": "/providers", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        p_text = p_cmd["outbox"][-1]["text"]
        assert "one" in p_text and "two" in p_text

        # /model two hot-switches live canonical session WITHOUT restart!
        sw_cmd = local.submit({"text": "/model two", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert any(t in sw_cmd["outbox"][-1]["text"] for t in ("Switched to profile `two`", "已切换至配置 `two`"))

        # Turn 2 runs on srv2.
        r2 = local.submit({"text": "second", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=20)
        assert r2["result"]["status"] == "started"
        deadline = time.time() + 10
        while (canon.busy or len(srv2.requests) < 1) and time.time() < deadline:
            time.sleep(0.02)
        assert len(srv2.requests) == 1 and srv2.requests[0]["model"] == "model-two"

        # Busy deferral stores pending profile cleanly.
        canon.busy = True
        try:
            d_res = canon.apply_provider_profile({"provider": "openai-chat", "api_base": srv1.url, "model": "m-def"})
            assert d_res["deferred"] is True and canon._pending_profile is not None
        finally:
            canon.busy = False
        assert canon.apply_pending() is None
        assert canon.agent.cfg["model"] == "m-def"
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv1.close()
        srv2.close()
