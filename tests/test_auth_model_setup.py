"""Tests for Hermes-style auth, model, setup wizards, aliases, effort/engine persistence, and /auth."""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
from pathlib import Path

from freehand import cli, server
from freehand.assistant import auth_wizard
from freehand.assistant import providers as asst_providers
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


def _make_script(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


def test_aliases_and_effort_engine_persistence_and_backcompat(tmp_path):
    assert asst_providers.resolve_provider_alias("agy") == "agy-sub"
    assert asst_providers.resolve_provider_alias("antigravity") == "agy-sub"
    assert asst_providers.resolve_provider_alias("antigravity-acp") == "agy-sub"
    assert asst_providers.resolve_provider_alias("codex") == "codex-sub"
    assert asst_providers.resolve_provider_alias("openai-codex") == "codex-sub"
    assert asst_providers.resolve_provider_alias("claude") == "claude-sub"
    assert asst_providers.resolve_provider_alias("claude-code") == "claude-sub"
    assert asst_providers.resolve_provider_alias("grok") == "grok-sub"
    assert asst_providers.resolve_provider_alias("cursor") == "cursor-sub"
    assert asst_providers.resolve_provider_alias("dsh") == "dsh-sub"
    assert asst_providers.resolve_provider_alias("copilot") == "copilot-acp"

    store = asst_providers.ProviderStore(home_root=tmp_path)
    # Backwards-compat: existing profile dict lacking effort/engine loads cleanly.
    store.path.write_text(json.dumps({
        "active": "legacy",
        "profiles": {
            "legacy": {
                "preset": "agy-sub",
                "protocol": "openai-chat",
                "auth": "subscription_bridge",
                "backend": "agy-sub",
                "model": "agy-sub/default",
            }
        },
    }), encoding="utf-8")
    leg = store.get_profile("legacy")
    assert leg["effort"] == "" and leg["engine"] == ""

    # Alias + effort + engine persist with 0600 permissions.
    prof = store.add_profile(
        "agy-main",
        preset="antigravity",
        model="gemini-4-neon",
        effort="low",
        engine="parked-mcp",
        activate=True,
    )
    assert prof["preset"] == "agy-sub"
    assert prof["effort"] == "low" and prof["engine"] == "parked-mcp"
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    ov = asst_providers.profile_to_overrides("agy-main", store.get_profile("agy-main", include_secret=True))
    assert ov["request_extra"]["freehand_bridge"] == {
        "profile": "agy-main",
        "effort": "low",
        "engine": "parked-mcp",
    }
    assert ov["reasoning_effort"] == "low"

    # ProviderProfile dataclass round-trip.
    dc = asst_providers.ProviderProfile.from_dict(prof)
    assert dc.effort == "low" and dc.engine == "parked-mcp"


def test_auth_status_redacts_emails_and_secrets(tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_script(
        bin_dir / "agy",
        """
import sys
if sys.argv[1:] == ["login", "--status"]:
    print("Signed in as someone.private@example.com (Google OAuth).")
    sys.exit(0)
sys.exit(1)
""",
    )
    _make_script(
        bin_dir / "codex",
        """
import sys
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT (token sk-FAKE1234567890abcdef)")
    sys.exit(0)
sys.exit(1)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    assert auth_wizard.redact_detail("Signed in as alice@example.com sk-1234567890abc") == (
        "Signed in as <redacted> <redacted>"
    )

    assert cli.main(["auth", "status", "--json"]) == 0
    raw = capsys.readouterr().out
    assert "someone.private@example.com" not in raw
    assert "sk-FAKE1234567890abcdef" not in raw
    data = json.loads(raw)
    assert data["ok"] is True
    by_id = {p["id"]: p for p in data["providers"]}
    assert by_id["agy-sub"]["badge"] == "✓" and by_id["agy-sub"]["authenticated"] is True
    assert by_id["codex-sub"]["badge"] == "✓" and by_id["codex-sub"]["authenticated"] is True
    assert by_id["claude-sub"]["badge"] == "✗"


def test_auth_login_logout_and_model_picker_interactive_and_flags(tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_file = tmp_path / "agy_signed_in"
    _make_script(
        bin_dir / "agy",
        f"""
import pathlib, sys
state = pathlib.Path({str(state_file)!r})
if sys.argv[1:] == ["login", "--status"]:
    sys.exit(0 if state.exists() else 1)
if sys.argv[1:2] == ["login"]:
    state.write_text("ok", encoding="utf-8")
    sys.exit(0)
if sys.argv[1:2] == ["logout"]:
    state.unlink(missing_ok=True)
    sys.exit(0)
sys.exit(0)
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(
        auth_wizard,
        "discover_provider_models",
        lambda pid, force_refresh=False, timeout=12.0: {
            "ok": True,
            "provider": "agy-sub",
            "source": "acp",
            "supports_http_mcp": True,
            "models": ["gemini-4-neon", "claude-opus-5-5"],
            "available_models": [],
            "thought_levels": ["low", "medium", "high", "xhigh"],
            "engines": ["parked-mcp", "replay"],
            "error": "",
        },
    )

    # Interactive model picker hits login gate when unsigned, runs login inline, picks model/effort/engine.
    # Interactive picker: agy-sub, login=Y, model=claude-opus-5-5, effort=low, engine=parked-mcp.
    answers = iter(["1", "", "2", "1", "1"])
    ran_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], env: dict[str, str]) -> int:
        ran_cmds.append(cmd)
        if "login" in cmd:
            state_file.write_text("ok", encoding="utf-8")
        elif "logout" in cmd:
            state_file.unlink(missing_ok=True)
        return 0

    res = auth_wizard.run_model_picker(
        home_root=tmp_path / "ray",
        input_fn=lambda _p: next(answers),
        output_fn=lambda _s: None,
        runner_fn=fake_runner,
    )
    assert res["ok"] is True
    assert any("login" in c for c in ran_cmds)
    prof = res["profile"]
    assert prof["model"] == "agy-sub/claude-opus-5-5"
    assert prof["effort"] == "low" and prof["engine"] == "parked-mcp"
    assert stat.S_IMODE((tmp_path / "ray" / "providers.json").stat().st_mode) == 0o600

    # Non-interactive `freehand model --provider agy --model gemini-4-neon --effort medium --engine replay`.
    assert cli.main([
        "model", "--provider", "agy", "--model", "gemini-4-neon",
        "--effort", "medium", "--engine", "replay", "--json",
    ]) == 0
    m_out = json.loads(capsys.readouterr().out)
    assert m_out["ok"] is True
    assert m_out["profile"]["model"] == "agy-sub/gemini-4-neon"
    assert m_out["profile"]["effort"] == "medium" and m_out["profile"]["engine"] == "replay"

    # `freehand model --list`
    assert cli.main(["model", "--list", "--json"]) == 0
    l_out = json.loads(capsys.readouterr().out)
    assert l_out["ok"] is True and l_out["profiles"]

    # Logout via auth_wizard
    lo = auth_wizard.run_logout("agy", yes=True, runner_fn=fake_runner, output_fn=lambda _s: None)
    assert lo["ok"] is True and not state_file.exists()


def test_setup_wizard_and_gateway_auth_model_providers_commands(tmp_path):
    # Setup wizard: skip model, configure telegram channel via env ref, skip living presets, skip daemon.
    inputs = iter(["n", "y", "2", "", "n", "n"])
    res = auth_wizard.run_setup_wizard(
        home_root=tmp_path / "ray",
        input_fn=lambda _p: next(inputs),
        output_fn=lambda _s: None,
    )
    assert res["ok"] is True
    assert res["sections"]["home"]["ok"] is True
    assert res["sections"]["model"]["skipped"] is True
    assert res["sections"]["channels"]["platform"] == "telegram"
    assert res["sections"]["living"]["skipped"] is True
    assert res["sections"]["daemon"]["skipped"] is True
    ch_path = tmp_path / "ray" / "channels.json"
    assert ch_path.is_file() and stat.S_IMODE(ch_path.stat().st_mode) == 0o600

    # Gateway /auth, /providers, and /model display effort and engine cleanly.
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
            "agy-main",
            preset="agy-sub",
            model="gemini-4-neon",
            effort="low",
            engine="parked-mcp",
            activate=True,
        )
        r_auth = local.submit({"text": "/auth", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        auth_txt = r_auth["outbox"][-1]["text"]
        assert ("Auth status" in auth_txt or "认证状态" in auth_txt) and "agy-sub" in auth_txt and "@" not in auth_txt

        r_prov = local.submit({"text": "/providers", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        prov_txt = r_prov["outbox"][-1]["text"]
        assert "effort=low" in prov_txt and "engine=parked-mcp" in prov_txt

        r_mod = local.submit({"text": "/model", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        mod_txt = r_mod["outbox"][-1]["text"]
        assert "effort=low" in mod_txt and "engine=parked-mcp" in mod_txt
    finally:
        gw.stop()
        httpd.shutdown()
        httpd.server_close()
