"""Offline tests for Ray v0.2.3 Feishu official QR-code one-click bot creation & auto-auth."""
from __future__ import annotations

import base64
import builtins
import gzip
import json
import stat
import threading
import types
from pathlib import Path
from typing import Any

import pytest
from freehand import RAY_VERSION, __version__, attach, cli
from freehand.assistant import auth_wizard
from freehand.assistant import home as assistant_home
from freehand.gateway import feishu_setup
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.security import ChannelStore
from lark_oapi.scene.registration import _encode_addons
from lark_oapi.scene.registration.errors import AppAccessDeniedError, AppExpiredError, RegisterAppError

REPO_ROOT = Path(__file__).resolve().parents[1]
FAKE_APP_ID = "cli_ray_demo_0001"
FAKE_APP_SECRET = "demo_feishu_val_never_log_x9z7q1"
FAKE_OWNER_OPEN_ID = "ou_ray_owner_demo_8842"
FAKE_QR_URL = "https://accounts.feishu.cn/oauth/v1/app/registration?user_code=DEMO-CODE"


def _decode_addons(encoded: str) -> dict[str, Any]:
    padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
    raw = gzip.decompress(base64.urlsafe_b64decode(padded.encode("ascii")))
    return json.loads(raw.decode("utf-8"))


def test_ray_feishu_addons_encode_and_contain_required_items():
    from urllib.parse import parse_qs, urlparse
    from lark_oapi.scene.registration import _RegistrationFlow

    assert feishu_setup.RAY_FEISHU_ADDONS is feishu_setup.DEFAULT_RAY_FEISHU_ADDONS
    encoded = _encode_addons(feishu_setup.DEFAULT_RAY_FEISHU_ADDONS)
    assert isinstance(encoded, str) and encoded
    decoded = _decode_addons(encoded)
    assert decoded["preset"] is True
    tenant_scopes = set(decoded["scopes"]["tenant"])
    for scope in (
        "im:message",
        "im:message.p2p_msg:readonly",
        "im:message.group_at_msg:readonly",
        "im:message:send_as_bot",
        "im:message:update",
        "im:resource",
        "im:chat:readonly",
        "contact:user.basic_profile:readonly",
        "cardkit:card:write",
        "cardkit:card",
    ):
        assert scope in tenant_scopes, scope
    assert "im:message:recall" not in tenant_scopes
    tenant_events = set(decoded["events"]["items"]["tenant"])
    for event in (
        "im.message.receive_v1",
        "im.message.reaction.created_v1",
        "im.message.reaction.deleted_v1",
    ):
        assert event in tenant_events, event
    assert "card.action.trigger" in decoded["callbacks"]["items"]

    # Verify real lark-oapi _RegistrationFlow._build_qr_url encodes valid gzip+base64url addons & clientID.
    flow = _RegistrationFlow(
        on_qr_code=lambda _i: None,
        on_status_change=None,
        source="ray",
        domain=feishu_setup.FEISHU_ACCOUNTS_DOMAIN,
        lark_domain=feishu_setup.LARK_ACCOUNTS_DOMAIN,
        app_preset={"name": "Ray", "desc": "Ray assistant"},
        addons=feishu_setup.DEFAULT_RAY_FEISHU_ADDONS,
        app_id="cli_existing_upgrade",
    )
    qr_url = flow._build_qr_url("https://accounts.feishu.cn/oauth/v1/app/registration?user_code=DEMO")
    qs = parse_qs(urlparse(qr_url).query)
    assert qs["clientID"] == ["cli_existing_upgrade"]
    url_addons = _decode_addons(qs["addons"][0])
    assert "cardkit:card:write" in url_addons["scopes"]["tenant"]
    assert "cardkit:card" in url_addons["scopes"]["tenant"]
    assert "card.action.trigger" in url_addons["callbacks"]["items"]


def test_render_terminal_qr_with_and_without_segno(monkeypatch):
    assert feishu_setup.render_terminal_qr("") == ""
    art = feishu_setup.render_terminal_qr(FAKE_QR_URL)
    assert art and "\n" in art
    assert any(ch in art for ch in ("▄", "▀", "█"))

    real_import = builtins.__import__

    def block_segno(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "segno":
            raise ImportError("segno simulated missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_segno)
    assert feishu_setup.render_terminal_qr(FAKE_QR_URL) == ""


def test_qr_registration_success_persists_0600_autopairs_owner_and_redacts_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")
    home = tmp_path / "ray-home"
    store = ChannelStore(home / "channels.json")
    store.set_adapter_config(
        "feishu",
        {
            "enabled": False,
            "app_id_env": "OLD_FEISHU_ID",
            "app_secret_env": "OLD_FEISHU_SECRET",
            "bot_open_id": "ou_old_bot",
            "domain": "lark",
        },
    )

    lines: list[str] = []
    seen_kwargs: dict[str, Any] = {}

    def fake_register(**kwargs: Any) -> dict[str, Any]:
        seen_kwargs.update(kwargs)
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 300})
        for _ in range(5):
            kwargs["on_status_change"]({"status": "polling"})
        kwargs["on_status_change"]({"status": "slow_down", "interval": 10})
        kwargs["on_status_change"]({"status": "slow_down", "interval": 10})
        return {
            "client_id": FAKE_APP_ID,
            "client_secret": FAKE_APP_SECRET,
            "user_info": {"open_id": FAKE_OWNER_OPEN_ID},
        }

    res = feishu_setup.run_feishu_qr_registration(
        home_root=home,
        output_fn=lines.append,
        register_fn=fake_register,
    )

    assert res["ok"] is True
    assert res["platform"] == "feishu"
    assert res["domain"] == "feishu"
    assert res["app_id"] == FAKE_APP_ID
    assert res["app_secret_masked"] and res["app_secret_masked"] != FAKE_APP_SECRET
    assert res["owner_paired"] is True
    assert res["owner_open_id_masked"] and res["owner_open_id_masked"] != FAKE_OWNER_OPEN_ID
    assert res["reloaded"] is False

    # Confirm registration kwargs passed cleanly.
    assert seen_kwargs["source"] == "ray"
    assert seen_kwargs["domain"] == feishu_setup.FEISHU_ACCOUNTS_DOMAIN
    assert seen_kwargs["lark_domain"] == feishu_setup.LARK_ACCOUNTS_DOMAIN
    assert seen_kwargs["app_preset"]["name"] == "Ray"
    assert seen_kwargs["app_id"] is None
    assert _encode_addons(seen_kwargs["addons"]) == _encode_addons(feishu_setup.RAY_FEISHU_ADDONS)

    # Raw secret NEVER appears in return dict, JSON, output lines, or redacted status.
    joined_out = "\n".join(lines)
    assert FAKE_APP_SECRET not in joined_out
    assert FAKE_APP_SECRET not in json.dumps(res, ensure_ascii=False)
    assert FAKE_QR_URL in joined_out
    # Polling ticks are suppressed (no noisy spam).
    assert "polling" not in joined_out.lower() or "slower polling" in joined_out.lower()
    assert joined_out.lower().count("slower polling") == 1
    assert "Owner auto-paired" in joined_out

    # File permissions and cleared stale env refs / domain / bot_open_id.
    ch_path = home / "channels.json"
    assert stat.S_IMODE(ch_path.stat().st_mode) == 0o600
    saved_cfg = store.adapter_config("feishu")
    assert saved_cfg["enabled"] is True
    assert saved_cfg["app_id"] == FAKE_APP_ID
    assert saved_cfg["app_secret"] == FAKE_APP_SECRET
    assert "app_id_env" not in saved_cfg
    assert "app_secret_env" not in saved_cfg
    assert "bot_open_id" not in saved_cfg
    assert "domain" not in saved_cfg
    assert store.is_owner("feishu", FAKE_OWNER_OPEN_ID) is True
    assert FAKE_APP_SECRET not in json.dumps(store.redacted_status(), ensure_ascii=False)


def test_qr_registration_live_reload_non_fatal_when_offline(monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")

    class FakeHub:
        def request(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            assert path == "/api/gateway/reload"
            return {"ok": True}

    def fake_register(**_kwargs: Any) -> dict[str, Any]:
        return {"client_id": FAKE_APP_ID, "client_secret": FAKE_APP_SECRET}

    monkeypatch.setattr(attach, "discover_hub", lambda: FakeHub())
    res_ok = feishu_setup.run_feishu_qr_registration(
        reload_gateway=True,
        output_fn=lambda _line: None,
        register_fn=fake_register,
    )
    assert res_ok["ok"] is True and res_ok["reloaded"] is True and res_ok["owner_paired"] is False

    def fail_hub() -> Any:
        raise attach.AttachError("daemon offline")

    monkeypatch.setattr(attach, "discover_hub", fail_hub)
    res_off = feishu_setup.run_feishu_qr_registration(
        reload_gateway=True,
        output_fn=lambda _line: None,
        register_fn=fake_register,
    )
    assert res_off["ok"] is True and res_off["reloaded"] is False


def test_qr_registration_domain_switch_and_explicit_lark_and_existing_app_id(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    home_sw = tmp_path / "sw"
    lines_sw: list[str] = []

    def fake_switch(**kwargs: Any) -> dict[str, Any]:
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 600})
        kwargs["on_status_change"]({"status": "domain_switched"})
        return {
            "client_id": FAKE_APP_ID,
            "client_secret": FAKE_APP_SECRET,
            "user_info": {"open_id": FAKE_OWNER_OPEN_ID, "tenant_brand": "lark"},
        }

    res_sw = feishu_setup.run_feishu_qr_registration(
        home_root=home_sw,
        output_fn=lines_sw.append,
        register_fn=fake_switch,
    )
    assert res_sw["ok"] is True and res_sw["domain"] == "lark"
    out_sw = "\n".join(lines_sw)
    assert "Lark" in out_sw and "已自动切换到 Lark 国际域名" in out_sw
    assert "Owner 已自动配对" in out_sw
    assert FAKE_APP_SECRET not in out_sw
    saved_sw = ChannelStore(home_sw / "channels.json").adapter_config("feishu")
    assert saved_sw["domain"] == "lark"
    assert FeishuAdapter(saved_sw).domain == "lark"

    # Explicit brand="lark", custom name/desc, existing app_id, show_qr=False.
    monkeypatch.setenv("RAY_LANG", "en")
    home_lk = tmp_path / "lk"
    lines_lk: list[str] = []
    captured: dict[str, Any] = {}

    def fake_lark(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 120})
        return {"client_id": "cli_existing_99", "client_secret": FAKE_APP_SECRET}

    res_lk = feishu_setup.run_feishu_qr_registration(
        home_root=home_lk,
        brand="lark",
        bot_name="MyRay",
        bot_desc="Custom desc",
        app_id="cli_existing_99",
        show_qr=False,
        output_fn=lines_lk.append,
        register_fn=fake_lark,
    )
    assert res_lk["ok"] is True and res_lk["domain"] == "lark"
    assert captured["domain"] == feishu_setup.LARK_ACCOUNTS_DOMAIN
    assert captured["app_preset"] == {"name": "MyRay", "desc": "Custom desc"}
    assert captured["app_id"] == "cli_existing_99"
    out_lk = "\n".join(lines_lk)
    assert FAKE_QR_URL in out_lk
    assert "cli_existing_99" in out_lk
    assert "▄" not in out_lk and "█" not in out_lk
    assert FAKE_APP_SECRET not in out_lk


@pytest.mark.parametrize(
    "exc,expect_code,expect_cancelled,zh_needle,en_needle",
    [
        (AppExpiredError("expired_token", "timed out"), "expired_token", False, "已过期", "expired"),
        (AppAccessDeniedError("access_denied", "rejected"), "access_denied", False, "被拒绝", "denied"),
        (
            RegisterAppError("server_err", f"boom client_secret={FAKE_APP_SECRET}"),
            "server_err",
            False,
            "注册失败",
            "failed",
        ),
        (RegisterAppError("abort", "cancelled by caller"), None, True, "已取消", "Cancelled"),
        (KeyboardInterrupt(), None, True, "已取消", "Cancelled"),
    ],
)
def test_qr_registration_error_and_cancel_paths(
    tmp_path, monkeypatch, exc, expect_code, expect_cancelled, zh_needle, en_needle
):
    for lang, needle in (("zh", zh_needle), ("en", en_needle)):
        monkeypatch.setenv("RAY_LANG", lang)
        home = tmp_path / f"err-{lang}-{type(exc).__name__}"
        lines: list[str] = []
        cancel_ev = threading.Event()

        def raising_register(**_kwargs: Any) -> dict[str, Any]:
            raise exc

        res = feishu_setup.run_feishu_qr_registration(
            home_root=home,
            output_fn=lines.append,
            register_fn=raising_register,
            cancel_event=cancel_ev,
        )
        assert res["ok"] is False
        assert bool(res.get("cancelled")) is expect_cancelled
        if expect_code is not None:
            assert res.get("error_code") == expect_code
        if isinstance(exc, KeyboardInterrupt):
            assert cancel_ev.is_set() is True
        joined = "\n".join(lines)
        assert needle in joined
        assert FAKE_APP_SECRET not in joined
        assert FAKE_APP_SECRET not in json.dumps(res, ensure_ascii=False)
        assert not (home / "channels.json").exists()


def test_qr_registration_missing_and_outdated_sdk(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")
    real_import = builtins.__import__

    def missing_sdk(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "lark_oapi" or name.startswith("lark_oapi."):
            raise ImportError("no lark_oapi")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_sdk)
    res_miss = feishu_setup.run_feishu_qr_registration(
        home_root=tmp_path / "miss",
        output_fn=lambda _s: None,
    )
    assert res_miss["ok"] is False and res_miss["error_code"] == "sdk_missing"
    assert "lark-oapi>=1.10.0" in res_miss["error"]

    # Simulate pre-1.10.0 lark_oapi without scene.registration.register_app.
    fake_pkg = types.ModuleType("lark_oapi")

    def old_sdk(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "lark_oapi":
            return fake_pkg
        if name.startswith("lark_oapi.scene"):
            raise ImportError("no scene.registration")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", old_sdk)
    res_old = feishu_setup.run_feishu_qr_registration(
        home_root=tmp_path / "old",
        output_fn=lambda _s: None,
    )
    assert res_old["ok"] is False and res_old["error_code"] == "sdk_outdated"
    assert ">=1.10.0" in res_old["error"]


def test_upgrade_scopes_and_legacy_register_signature_compat(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RAY_LANG", "en")
    home = tmp_path / "upgrade-home"
    store = ChannelStore(home / "channels.json")
    store.set_adapter_config(
        "feishu",
        {"enabled": True, "app_id": FAKE_APP_ID, "app_secret": FAKE_APP_SECRET, "domain": "lark"},
    )
    store.allow_owner("feishu", FAKE_OWNER_OPEN_ID)

    # 1. upgrade_scopes reads existing app_id & domain automatically and preserves existing owner.
    seen: dict[str, Any] = {}

    def fake_upgrade(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 300})
        return {"client_id": FAKE_APP_ID, "client_secret": FAKE_APP_SECRET}

    res = feishu_setup.run_feishu_qr_registration(
        home_root=home,
        upgrade_scopes=True,
        output_fn=lambda _s: None,
        register_fn=fake_upgrade,
    )
    assert res["ok"] is True
    assert res["domain"] == "lark"
    assert res["owner_paired"] is True
    assert seen["app_id"] == FAKE_APP_ID
    assert seen["domain"] == feishu_setup.LARK_ACCOUNTS_DOMAIN
    assert "cardkit:card:write" in seen["addons"]["scopes"]["tenant"]
    assert "cardkit:card" in seen["addons"]["scopes"]["tenant"]
    assert "card.action.trigger" in seen["addons"]["callbacks"]["items"]
    assert store.is_owner("feishu", FAKE_OWNER_OPEN_ID) is True

    # 2. CLI --upgrade-scopes passes flag cleanly and errors cleanly when no app_id is configured.
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    res_missing = feishu_setup.run_feishu_qr_registration(
        home_root=empty_home,
        upgrade_scopes=True,
        output_fn=lambda _s: None,
        register_fn=fake_upgrade,
    )
    assert res_missing["ok"] is False and res_missing["error_code"] == "missing_app_id"

    import lark_oapi.scene.registration as reg_mod

    cli_seen: dict[str, Any] = {}
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(home))
    monkeypatch.setattr(
        reg_mod,
        "register_app",
        lambda **kw: (cli_seen.update(kw), {"client_id": FAKE_APP_ID, "client_secret": FAKE_APP_SECRET})[1],
    )
    assert cli.main(["gateway", "feishu-init", "--upgrade-scopes", "--no-qr", "--no-reload", "--json"]) == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["ok"] is True and cli_data["app_id"] == FAKE_APP_ID
    assert cli_seen["app_id"] == FAKE_APP_ID
    assert "cardkit:card:write" in cli_seen["addons"]["scopes"]["tenant"]

    # 3. Minimal register_fn without addons/app_id parameters does not raise TypeError.
    def minimal_register(on_qr_code, on_status_change=None):
        on_qr_code({"url": FAKE_QR_URL, "expire_in": 60})
        return {"client_id": FAKE_APP_ID, "client_secret": FAKE_APP_SECRET}

    res_min = feishu_setup.run_feishu_qr_registration(
        home_root=tmp_path / "min-home",
        output_fn=lambda _s: None,
        register_fn=minimal_register,
    )
    assert res_min["ok"] is True


def test_cli_gateway_feishu_init_json_and_bilingual_help(monkeypatch, capsys):
    monkeypatch.setenv("RAY_LANG", "en")
    captured: dict[str, Any] = {}

    def fake_register(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 300})
        return {
            "client_id": FAKE_APP_ID,
            "client_secret": FAKE_APP_SECRET,
            "user_info": {"open_id": FAKE_OWNER_OPEN_ID},
        }

    import lark_oapi.scene.registration as reg_mod

    monkeypatch.setattr(reg_mod, "register_app", fake_register)
    rc = cli.main([
        "gateway", "feishu-init",
        "--brand", "lark",
        "--name", "RayBot",
        "--desc", "Test bot",
        "--app-id", "cli_up_1",
        "--no-qr",
        "--no-reload",
        "--json",
    ])
    assert rc == 0
    cap = capsys.readouterr()
    assert FAKE_APP_SECRET not in cap.out
    assert FAKE_APP_SECRET not in cap.err
    # QR/URL/progress go to stderr while stdout is pure redacted JSON.
    assert FAKE_QR_URL in cap.err
    data = json.loads(cap.out)
    assert data["ok"] is True
    assert data["domain"] == "lark"
    assert data["app_id"] == FAKE_APP_ID
    assert data["owner_paired"] is True
    assert data["reloaded"] is False
    assert captured["app_id"] == "cli_up_1"
    assert captured["app_preset"] == {"name": "RayBot", "desc": "Test bot"}
    assert captured["domain"] == feishu_setup.LARK_ACCOUNTS_DOMAIN

    # Bilingual --help
    for lang, needle in (("zh", "扫码一键创建并授权飞书机器人"), ("en", "create & authorize a Feishu bot")):
        monkeypatch.setenv("RAY_LANG", lang)
        with pytest.raises(SystemExit) as exc_info:
            cli.main(["gateway", "feishu-init", "--help"])
        assert exc_info.value.code == 0
        help_out = capsys.readouterr().out
        assert needle in help_out or ("--brand" in help_out and "--no-qr" in help_out)
    monkeypatch.setenv("RAY_LANG", "zh")
    with pytest.raises(SystemExit):
        cli.main(["gateway", "--help"])
    assert "扫码一键创建并授权飞书机器人" in capsys.readouterr().out
    monkeypatch.setenv("RAY_LANG", "en")
    with pytest.raises(SystemExit):
        cli.main(["gateway", "--help"])
    assert "create & authorize a Feishu bot via QR code" in capsys.readouterr().out


def test_setup_wizard_feishu_qr_default_fallback_and_manual_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")

    def fake_ok(**kwargs: Any) -> dict[str, Any]:
        kwargs["on_qr_code"]({"url": FAKE_QR_URL, "expire_in": 300})
        return {
            "client_id": FAKE_APP_ID,
            "client_secret": FAKE_APP_SECRET,
            "user_info": {"open_id": FAKE_OWNER_OPEN_ID},
        }

    # 1. section="channels" with Enter (feishu) -> Enter (default QR option).
    home_qr = tmp_path / "wiz-qr"
    ans_qr = iter(["", ""])
    logs_qr: list[str] = []
    res_qr = auth_wizard.run_setup_wizard(
        "channels",
        home_root=home_qr,
        input_fn=lambda _p: next(ans_qr),
        output_fn=logs_qr.append,
        feishu_register_fn=fake_ok,
    )
    assert res_qr["ok"] is True
    assert res_qr["sections"]["channels"]["owner_paired"] is True
    assert stat.S_IMODE((home_qr / "channels.json").stat().st_mode) == 0o600
    assert ChannelStore(home_qr / "channels.json").is_owner("feishu", FAKE_OWNER_OPEN_ID) is True
    assert FAKE_APP_SECRET not in "\n".join(logs_qr)

    # 2. Full setup with Feishu QR + daemon suppresses 6-digit pairing hint and confirms auto-pair.
    home_full = tmp_path / "wiz-full"
    ans_full = iter(["n", "y", "1", "1", "n", "y"])
    logs_full: list[str] = []
    res_full = auth_wizard.run_setup_wizard(
        home_root=home_full,
        input_fn=lambda _p: next(ans_full),
        output_fn=logs_full.append,
        feishu_register_fn=fake_ok,
        service_installer=lambda plat, start=True: {
            "platform": plat,
            "path": str(tmp_path / "fake.plist"),
            "started": True,
            "running": True,
            "status": {
                "running": True,
                "pid": 1234,
                "url": "http://127.0.0.1:18790",
                "gateway": {"enabled": True, "summary": {"connected": 1, "total": 1}},
            },
        },
    )
    assert res_full["ok"] is True
    full_out = "\n".join(logs_full)
    assert ("Owner already paired" in full_out or "Owner 已自动配对" in full_out)
    assert "Pairing hint:" not in full_out and "配对提示：" not in full_out

    # 3. QR failure smoothly prompts and falls back to manual entry.
    home_fb = tmp_path / "wiz-fb"
    ans_fb = iter(["1", "1", "y", "", "", ""])
    logs_fb: list[str] = []

    def fake_fail(**_kwargs: Any) -> dict[str, Any]:
        raise AppExpiredError("expired_token", "expired")

    res_fb = auth_wizard.run_setup_wizard(
        "channels",
        home_root=home_fb,
        input_fn=lambda _p: next(ans_fb),
        output_fn=logs_fb.append,
        feishu_register_fn=fake_fail,
    )
    assert res_fb["ok"] is True
    assert res_fb["sections"]["channels"]["platform"] == "feishu"
    fb_cfg = ChannelStore(home_fb / "channels.json").adapter_config("feishu")
    assert fb_cfg["app_id_env"] == "FEISHU_APP_ID"
    assert fb_cfg["app_secret_env"] == "FEISHU_APP_SECRET"

    # 4. Explicit manual choice ("2") preserves existing manual flow without calling register_fn.
    home_man = tmp_path / "wiz-man"
    ans_man = iter(["1", "2", "", "", ""])
    called_reg = False

    def should_not_call(**_kwargs: Any) -> dict[str, Any]:
        nonlocal called_reg
        called_reg = True
        return {}

    res_man = auth_wizard.run_setup_wizard(
        "channels",
        home_root=home_man,
        input_fn=lambda _p: next(ans_man),
        output_fn=lambda _s: None,
        feishu_register_fn=should_not_call,
    )
    assert res_man["ok"] is True and not called_reg
    man_cfg = ChannelStore(home_man / "channels.json").adapter_config("feishu")
    assert man_cfg["app_id_env"] == "FEISHU_APP_ID"


def test_version_023_extras_skill_and_docs():
    import ast
    import re

    assert RAY_VERSION == "0.2.23"
    assert __version__ == "0.1.6"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.2.23"' in pyproject
    assert 'feishu = ["lark-channel-sdk>=1.4.0", "lark-oapi>=1.10.0", "segno>=1.6.0"]' in pyproject
    assert 'channels = ["lark-channel-sdk>=1.4.0", "lark-oapi>=1.10.0", "segno>=1.6.0", "websockets>=13"]' in pyproject
    assert 'all = ["lark-channel-sdk>=1.4.0", "lark-oapi>=1.10.0", "segno>=1.6.0", "websockets>=13"]' in pyproject
    # Channel dependencies are bundled in core [project].dependencies while optional aliases remain compatible.
    deps_match = re.search(r"(?ms)^dependencies = (\[.*?\])", pyproject)
    assert deps_match is not None
    core_deps = ast.literal_eval(deps_match.group(1))
    for pkg in ("lark-channel-sdk>=1.4.0", "lark-oapi>=1.10.0", "segno>=1.6.0", "websockets>=13"):
        assert pkg in core_deps

    skill = assistant_home.DEFAULT_STARTER_SKILLS["self-config"]
    assert "ray gateway feishu-init" in skill

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    doc = (REPO_ROOT / "docs" / "ray-assistant.md").read_text(encoding="utf-8")
    assert "feishu-init" in readme and "lark-channel-sdk" in readme
    assert "feishu-init" in doc and "card.action.trigger" in doc and "v0.2.3" in doc and "v0.2.8" in doc
