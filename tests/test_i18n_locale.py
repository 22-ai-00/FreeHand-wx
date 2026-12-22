"""Comprehensive offline tests for Ray v0.2.2 system-language auto-detection (zh / en)."""
from __future__ import annotations

import datetime as _dt
import json
import plistlib
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_providers import FakeChat, _Server
from freehand import RAY_VERSION, __version__, cli, net, server
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import i18n, learning
from freehand.gateway.adapters.feishu import FeishuAdapter, build_secret_input_card
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.runtime import auth

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


def _clear_locale_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("RAY_LANG", "FREEHAND_LANG", "LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        monkeypatch.delenv(key, raising=False)
    i18n.clear_system_language_cache()


def _hub_req(base: str, token: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with net.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode()}


def _start_hub_with_local(tmp_path: Path):
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local}, progress_interval_s=999.0)
    hub.gateway = gw
    gw.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, hub, local, store, base


def _make_error_server(status_code: int, message: str) -> _Server:
    def respond(handler: Any, _index: int, _body: Any) -> None:
        payload = json.dumps({"error": {"message": message}}).encode("utf-8")
        handler.send_response(status_code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    return _Server(respond)


def _extract_nonce(card: dict[str, Any]) -> str:
    form = next(el for el in card["body"]["elements"] if el["tag"] == "form")
    btn = next(el for el in form["elements"] if el.get("name") == "secret_submit_btn")
    return str(btn["value"]["nonce"])


# ---- 1. Locale Resolution Priority & Preference Persistence ------------------------------------------------------- #


def test_locale_priority_env_pref_posix_macos_linux_and_fallback(tmp_path, monkeypatch):
    _clear_locale_env(monkeypatch)
    home = tmp_path / "ray-home"
    home.mkdir()

    # Fake macOS plist holding zh-Hans-CN.
    plist_file = tmp_path / ".GlobalPreferences.plist"
    plist_file.write_bytes(plistlib.dumps({"AppleLanguages": ["zh-Hans-CN", "en-US"]}))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(i18n, "_macos_global_prefs_path", lambda: plist_file)
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("LC_ALL", "")
    assert i18n.resolve_language(home) == "zh"

    # Plist cache is invalidated automatically when mtime/content changes.
    plist_file.write_bytes(plistlib.dumps({"AppleLanguages": ["en-US", "zh-Hans-CN"]}))
    new_ns = time.time_ns() + 10_000_000
    import os
    os.utime(plist_file, ns=(new_ns, new_ns))
    assert i18n.resolve_language(home) == "en"

    # When plist is missing/unreadable, macOS falls back to `defaults read -g AppleLanguages`.
    missing_plist = tmp_path / "missing.plist"
    monkeypatch.setattr(i18n, "_macos_global_prefs_path", lambda: missing_plist)
    i18n.clear_system_language_cache()
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout='(\n    "zh-Hans-CN",\n    "en-US"\n)\n')

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert i18n.resolve_language(home) == "zh"
    assert i18n.resolve_language(home) == "zh"
    assert len(calls) == 1  # cached!

    # Explicit non-generic POSIX env beats macOS plist (even while generic values are skipped).
    for generic in ("C", "POSIX", "C.UTF-8", "C.utf8", "UTF-8", "utf8"):
        monkeypatch.setenv("LANG", generic)
        i18n.clear_system_language_cache()
        assert i18n.resolve_language(home) == "zh"
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert i18n.resolve_language(home) == "en"
    monkeypatch.setenv("LC_MESSAGES", "zh_CN.UTF-8")
    assert i18n.resolve_language(home) == "zh"
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    assert i18n.resolve_language(home) == "en"
    monkeypatch.delenv("LC_ALL")
    monkeypatch.delenv("LC_MESSAGES")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setenv("LANGUAGE", "C:zh_CN:en")
    assert i18n.resolve_language(home) == "zh"
    monkeypatch.delenv("LANGUAGE")

    # assistant.json["language"] overrides system locale and preserves unrelated keys.
    assistant_home.atomic_write_json(home / "assistant.json", {"custom_keep": "yes"}, mode=0o600)
    assert i18n.get_language_preference(home) == "auto"
    assert i18n.set_language_preference(home, "en") == "en"
    assert stat.S_IMODE((home / "assistant.json").stat().st_mode) == 0o600
    assert json.loads((home / "assistant.json").read_text(encoding="utf-8"))["custom_keep"] == "yes"
    assert i18n.resolve_language(home) == "en"

    # FREEHAND_LANG overrides assistant.json; RAY_LANG overrides FREEHAND_LANG.
    monkeypatch.setenv("FREEHAND_LANG", "zh")
    assert i18n.resolve_language(home) == "zh"
    monkeypatch.setenv("RAY_LANG", "en")
    assert i18n.resolve_language(home) == "en"
    # RAY_LANG=auto skips FREEHAND_LANG and consults assistant.json -> system locale.
    monkeypatch.setenv("RAY_LANG", "auto")
    assert i18n.resolve_language(home) == "en"  # assistant.json still "en"
    i18n.set_language_preference(home, "auto")
    assert i18n.resolve_language(home) == "zh"  # falls through to mocked defaults zh-Hans-CN

    with pytest.raises(ValueError, match="Unsupported language"):
        i18n.set_language_preference(home, "klingon")

    # Read-only get_language_preference never creates missing homes.
    absent = tmp_path / "does-not-exist"
    assert i18n.get_language_preference(absent) == "auto"
    assert not absent.exists()

    # Linux /etc/locale.conf & /etc/default/locale & locale.getlocale() & final "zh" fallback.
    _clear_locale_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    loc_conf = tmp_path / "locale.conf"
    def_loc = tmp_path / "default-locale"
    loc_conf.write_text('# comment\nLANG="C.UTF-8"\n', encoding="utf-8")
    def_loc.write_text('export LANG="zh_CN.UTF-8"\n', encoding="utf-8")
    monkeypatch.setattr(i18n, "_LINUX_LOCALE_FILES", (loc_conf, def_loc))
    assert i18n.resolve_language(home) == "zh"

    loc_conf.write_text('LC_MESSAGES="en_GB.UTF-8"\n', encoding="utf-8")
    new_ns2 = time.time_ns() + 20_000_000
    os.utime(loc_conf, ns=(new_ns2, new_ns2))
    assert i18n.resolve_language(home) == "en"

    monkeypatch.setattr(i18n, "_LINUX_LOCALE_FILES", (tmp_path / "no1", tmp_path / "no2"))
    i18n.clear_system_language_cache()
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("zh_TW", "UTF-8"))
    assert i18n.resolve_language(home) == "zh"
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("C", "UTF-8"))
    assert i18n.resolve_language(home) == "zh"
    for generic in ("", "C", "POSIX", "C.UTF-8", "C.utf8", "UTF-8", "utf8"):
        if generic:
            monkeypatch.setenv("LANG", generic)
        else:
            monkeypatch.delenv("LANG", raising=False)
        i18n.clear_system_language_cache()
        assert i18n.resolve_language(home) == "zh"
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert i18n.resolve_language(home) == "en"
    monkeypatch.setenv("RAY_LANG", "en")
    assert i18n.resolve_language(home) == "en"


# ---- 2. Gateway Commands, /lang, Budget, Learning & JSON English Keys --------------------------------------------- #


def test_gateway_commands_help_lang_budget_learning_zh_and_en(tmp_path, monkeypatch):
    _clear_locale_env(monkeypatch)
    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        # Prepare a sample budget trip & learning data.
        now = _dt.datetime(2026, 12, 21, 10, 0, tzinfo=_dt.timezone.utc).timestamp()
        bt = budget_mod.BudgetTracker(
            assistant_home.budget_db_path(),
            config=budget_mod.BudgetConfig(daily_max_cost_usd=1.0, daily_max_turns=1, daily_max_runs=10),
        )
        acq = bt.try_acquire(kind="cron", source_id="s1", title="t", now_ts=now)
        bt.record_outcome(acq["run_id"], status="completed", cost_usd=0.1, turns=1, now_ts=now + 1)

        # ---- zh ----
        r_lang_zh = local.submit({"text": "/lang zh", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "中文" in r_lang_zh["outbox"][-1]["text"]
        assert i18n.get_language_preference() == "zh"

        r_help_zh = local.submit({"text": "/help", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        h_zh = r_help_zh["outbox"][-1]["text"]
        for needle in ("对话与控制", "模型与备用降级", "安全密钥录入", "自主预算与定时", "记忆、任务与自进化", "/lang"):
            assert needle in h_zh, needle

        r_hc_zh = local.submit(
            {"text": "/help config", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "显示语言与系统自动检测" in r_hc_zh["outbox"][-1]["text"]
        assert "自主预算与无限模式" in r_hc_zh["outbox"][-1]["text"]

        r_bud_zh = local.submit(
            {"text": "/cron budget", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "每日自主预算" in r_bud_zh["outbox"][-1]["text"]
        assert "轮次" in r_bud_zh["outbox"][-1]["text"]

        r_lrn_zh = local.submit(
            {"text": "/learning 30", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "成长分报告" in r_lrn_zh["outbox"][-1]["text"]

        r_st_zh = local.submit({"text": "/status", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "守护进程：" in r_st_zh["outbox"][-1]["text"]

        r_wk_zh = local.submit({"text": "/workers", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "后台 Worker" in r_wk_zh["outbox"][-1]["text"]

        r_rsi_zh = local.submit(
            {"text": "/rsi status", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "RSI 模式：" in r_rsi_zh["outbox"][-1]["text"]

        # Budget trip reason follows zh.
        snap_zh = bt.status(now_ts=now + 2)
        assert "已达每日自主轮次上限" in snap_zh["trip_reason"]

        # JSON API keys stay strictly English regardless of zh preference.
        st, bud_json = _hub_req(base, hub.token, "/api/assistant/budget")
        assert st == 200
        assert {"daily_max_turns", "daily_max_runs", "daily_max_cost_usd", "tripped"} <= set(bud_json)

        st2, lrn_json = _hub_req(base, hub.token, "/api/assistant/learning?days=30")
        assert st2 == 200
        assert {"window_days", "episodes", "workers", "budget", "ideas", "rsi", "git"} <= set(lrn_json)

        # ---- en (live switch without restart!) ----
        r_lang_en = local.submit({"text": "/lang en", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "English" in r_lang_en["outbox"][-1]["text"]
        assert i18n.get_language_preference() == "en"

        r_help_en = local.submit({"text": "/help", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        h_en = r_help_en["outbox"][-1]["text"]
        for needle in ("Conversation & Control", "Models & Automatic Fallback", "Secure Secret Entry",
                       "Autonomous Budget & Schedules", "Memory, Workers & Self-Evolution", "/lang"):
            assert needle in h_en, needle

        r_hc_en = local.submit(
            {"text": "/help config", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "Interface Language" in r_hc_en["outbox"][-1]["text"]
        assert "Autonomous Budget & Unlimited" in r_hc_en["outbox"][-1]["text"]

        r_bud_en = local.submit(
            {"text": "/cron budget", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "Autonomous budget" in r_bud_en["outbox"][-1]["text"]

        r_lrn_en = local.submit(
            {"text": "/learning 30", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10
        )
        assert "Growth Scorecard" in r_lrn_en["outbox"][-1]["text"]

        r_st_en = local.submit({"text": "/status", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "Daemon: persistent" in r_st_en["outbox"][-1]["text"]

        snap_en = bt.status(now_ts=now + 3)
        assert "Daily autonomous turn budget reached" in snap_en["trip_reason"]

        # Invalid /lang argument returns clean usage hint.
        r_bad = local.submit({"text": "/lang jp", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "/lang [auto|zh|en]" in r_bad["outbox"][-1]["text"]

        # /lang auto persists "auto"; env override notice shown when RAY_LANG pins language.
        monkeypatch.setenv("RAY_LANG", "zh")
        r_show = local.submit({"text": "/lang", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "RAY_LANG=zh" in r_show["outbox"][-1]["text"]
        r_auto = local.submit({"text": "/lang auto", "chat_id": "dm-i", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert i18n.get_language_preference() == "auto"
        assert "RAY_LANG=zh" in r_auto["outbox"][-1]["text"]

        # Explicit format_learning_scorecard lang param works both ways.
        rep = learning.compute_learning_scorecard(days=7)
        assert "成长分报告" in learning.format_learning_scorecard(rep, lang="zh")
        assert "Growth Scorecard" in learning.format_learning_scorecard(rep, lang="en")
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---- 3. Feishu Secret Cards & Failover/Recovery Notices in zh & en ------------------------------------------------ #


def test_feishu_secret_cards_bilingual(tmp_path, monkeypatch):
    _clear_locale_env(monkeypatch)
    for lang, expect_submit, expect_cancel, expect_saved, expect_canceled in (
        ("zh", "🔒 安全保存", "取消", "已安全保存环境变量", "已取消本次安全录入"),
        ("en", "🔒 Save Securely", "Cancel", "Saved env secret", "Secret entry canceled."),
    ):
        sub_home = tmp_path / f"fs-{lang}"
        sub_home.mkdir()
        i18n.set_language_preference(sub_home, lang)
        for kind, target in (("provider", "demo"), ("provider_key", "demo"), ("channel", "telegram"), ("env", "TOK")):
            card = build_secret_input_card(nonce="n", kind=kind, target=target, home=sub_home)
            blob = json.dumps(card, ensure_ascii=False)
            assert expect_submit in blob and expect_cancel in blob
            if kind == "env":
                assert "OPENAI_API_KEY / NOTION_TOKEN" in blob

        cstore = ChannelStore(sub_home / "channels.json")
        cstore.allow_owner("feishu", "ou_owner")
        sent: list[dict[str, Any]] = []
        ad = FeishuAdapter(
            {"app_id": "a", "app_secret": "s"},
            owner_checker=lambda uid: cstore.is_owner("feishu", uid),
            channel_store=cstore,
            home_root=sub_home,
        )
        ad._deliver_raw = lambda _cid, _mt, content, _rt: (sent.append(content), f"om_{len(sent)}")[1]

        ad.send_secret_card(chat_id="oc_1", owner_open_id="ou_owner", kind="env", target="RAY_I18N_TOK", now=100.0)
        n1 = _extract_nonce(sent[-1])
        ok = ad.handle_card_action_dict({
            "operator": {"open_id": "ou_owner"},
            "context": {"open_chat_id": "oc_1"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": n1},
                "form_value": {"key_name": "RAY_I18N_TOK", "secret_value": "fake_val_1234"},
            },
        }, now=101.0)
        assert expect_saved in json.dumps(ok["card"]["data"], ensure_ascii=False)
        assert "fake_val_1234" not in json.dumps(ok, ensure_ascii=False)

        ad.send_secret_card(chat_id="oc_1", owner_open_id="ou_owner", kind="env", target="RAY_I18N_TOK2", now=102.0)
        n2 = _extract_nonce(sent[-1])
        cc = ad.handle_card_action_dict({
            "operator": {"open_id": "ou_owner"},
            "context": {"open_chat_id": "oc_1"},
            "action": {"value": {"ray_action": "secret_cancel", "nonce": n2}},
        }, now=103.0)
        assert expect_canceled in json.dumps(cc["card"]["data"], ensure_ascii=False)


def test_failover_and_recovery_notices_follow_locale(tmp_path, monkeypatch):
    _clear_locale_env(monkeypatch)
    assert "自动降级" in i18n.format_failover_notice("p", "fb", lang="zh")
    assert "automatically fell back" in i18n.format_failover_notice("p", "fb", lang="en")
    assert "已恢复" in i18n.format_recovery_notice("p", lang="zh")
    assert "has recovered" in i18n.format_recovery_notice("p", lang="en")

    dead = _make_error_server(503, "down")
    fb = FakeChat([{"content": "FB_EN_OK"}])
    ok_p = FakeChat([{"content": "PRIMARY_EN_OK"}])
    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        assistant_home.atomic_write_json(
            auth.home() / "hub.json",
            {"url": f"{base}/?token={hub.token}", "token": hub.token, "pid": 1},
            mode=0o600,
        )
        monkeypatch.setenv("RAY_LANG", "en")
        hub.providers.add_profile("main-p", protocol="openai-chat", api_base=dead.url, model="m1", activate=True)
        hub.providers.add_profile("bak-p", protocol="openai-chat", api_base=fb.url, model="m2")
        hub.providers.set_fallbacks(["bak-p"], cooldown_seconds=0.5)

        r1 = local.submit({"text": "hello failover", "chat_id": "dm-fo", "sender_id": "owner-1"}, wait=True, timeout=20)
        finals1 = [m["text"] for m in r1["outbox"] if not m["progress"]]
        assert any("automatically fell back to bak-p" in t for t in finals1)

        hub.providers.add_profile("main-p", protocol="openai-chat", api_base=ok_p.url, model="m1", activate=True)
        time.sleep(0.6)
        r2 = local.submit({"text": "hello recover", "chat_id": "dm-fo", "sender_id": "owner-1"}, wait=True, timeout=20)
        finals2 = [m["text"] for m in r2["outbox"] if not m["progress"]]
        assert any("Primary model main-p has recovered." in t for t in finals2)
    finally:
        httpd.shutdown()
        httpd.server_close()
        dead.close()
        fb.close()
        ok_p.close()


# ---- 4. CLI Help & install.sh Bilingual Behavior ------------------------------------------------------------------ #


@pytest.mark.parametrize("lang,needle_top,needle_gw,needle_cron,needle_prov,needle_setup", [
    ("zh", "常驻、自进化本地个人 AI 助手", "管理消息网关通道", "管理定时任务", "探测、配置、测试", "交互式初始化向导"),
    ("en", "always-on, self-evolving local personal AI assistant", "manage messaging gateway channels",
     "manage persistent schedules", "discover, configure, test", "interactive setup wizard"),
])
def test_cli_help_bilingual(lang, needle_top, needle_gw, needle_cron, needle_prov, needle_setup, monkeypatch, capsys):
    _clear_locale_env(monkeypatch)
    monkeypatch.setenv("RAY_LANG", lang)
    for argv, needle in (
        (["--help"], needle_top),
        (["gateway", "--help"], needle_gw),
        (["cron", "--help"], needle_cron),
        (["provider", "--help"], needle_prov),
        (["setup", "--help"], needle_setup),
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert needle in out, f"{lang} {argv}: missing {needle!r}"


def test_install_sh_bilingual_and_macos_apple_languages(tmp_path):
    runner = shutil.which("dash") or "/bin/sh"
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    def _run_help(extra_env: dict[str, str], path: str = "/usr/bin:/bin") -> str:
        env = {"HOME": str(fake_home), "PATH": path, "TERM": "dumb", **extra_env}
        res = subprocess.run([runner, str(INSTALL_SH), "--help"], capture_output=True, text=True, check=False, env=env)
        assert res.returncode == 0, res.stderr
        assert "--from-backup" not in res.stdout
        return res.stdout

    assert "用法：install.sh [选项]" in _run_help({"RAY_LANG": "zh"})
    assert "Usage: install.sh [options]" in _run_help({"RAY_LANG": "en"})
    assert "用法：install.sh [选项]" in _run_help({"LANG": "zh_CN.UTF-8"})
    assert "Usage: install.sh [options]" in _run_help({"LANG": "en_US.UTF-8"})

    # Mock Darwin uname + defaults returning zh-Hans-CN vs en-US, and Linux with no locale file.
    mock_zh = tmp_path / "mock-zh"
    mock_en = tmp_path / "mock-en"
    mock_linux = tmp_path / "mock-linux"
    for d, lang_out in ((mock_zh, '(\n    "zh-Hans-CN"\n)'), (mock_en, '(\n    "en-US"\n)')):
        d.mkdir()
        un = d / "uname"
        un.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
        un.chmod(0o755)
        df = d / "defaults"
        df.write_text(f"#!/bin/sh\nprintf '%s\\n' '{lang_out}'\n", encoding="utf-8")
        df.chmod(0o755)
    mock_linux.mkdir()
    lun = mock_linux / "uname"
    lun.write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
    lun.chmod(0o755)

    assert "用法：install.sh [选项]" in _run_help({"LANG": "C.UTF-8"}, path=f"{mock_zh}:/usr/bin:/bin")
    assert "Usage: install.sh [options]" in _run_help({"LANG": "C.UTF-8"}, path=f"{mock_en}:/usr/bin:/bin")
    if not Path("/etc/locale.conf").exists() and not Path("/etc/default/locale").exists():
        assert "用法：install.sh [选项]" in _run_help({"LANG": "C.UTF-8"}, path=f"{mock_linux}:/usr/bin:/bin")
        assert "用法：install.sh [选项]" in _run_help({}, path=f"{mock_linux}:/usr/bin:/bin")

    # Quickstart & capability hints follow locale (zh default on undetermined POSIX, en on explicit en).
    uv_bin = tmp_path / "uv-bin"
    uv_bin.mkdir()
    (uv_bin / "uv").write_text(f'#!/bin/sh\n[ "$1 $2" = "tool dir" ] && echo "{uv_bin}"\nexit 0\n', encoding="utf-8")
    (uv_bin / "uv").chmod(0o755)
    (uv_bin / "ray").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (uv_bin / "ray").chmod(0o755)
    # Verify under both dash (when present) and /bin/sh (macOS bash 3.2 UTF-8 var-boundary check).
    shells = [runner] if runner == "/bin/sh" else [runner, "/bin/sh"]
    for sh_exe in shells:
        q_zh = subprocess.run(
            [sh_exe, str(INSTALL_SH), "--no-setup"],
            capture_output=True, text=True, check=False,
            env={
                "HOME": str(fake_home),
                "PATH": f"{uv_bin}:{mock_zh}:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "TERM": "dumb",
            },
        )
        assert q_zh.returncode == 0, q_zh.stderr
        assert "Ray（文鳐）已安装到" in q_zh.stdout and "快速开始" in q_zh.stdout
        assert "宿主机能力检测：" in q_zh.stdout
        q_en = subprocess.run(
            [sh_exe, str(INSTALL_SH), "--no-setup"],
            capture_output=True, text=True, check=False,
            env={
                "HOME": str(fake_home),
                "PATH": f"{uv_bin}:{mock_en}:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "TERM": "dumb",
            },
        )
        assert q_en.returncode == 0, q_en.stderr
        assert "Ray（文鳐）installed into" in q_en.stdout and "Quickstart" in q_en.stdout
        assert "Host capabilities check:" in q_en.stdout
        if not Path("/etc/locale.conf").exists() and not Path("/etc/default/locale").exists():
            q_def = subprocess.run(
                [sh_exe, str(INSTALL_SH), "--no-setup"],
                capture_output=True, text=True, check=False,
                env={
                    "HOME": str(fake_home),
                    "PATH": f"{uv_bin}:{mock_linux}:/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                    "TERM": "dumb",
                },
            )
            assert q_def.returncode == 0, q_def.stderr
            assert "Ray（文鳐）已安装到" in q_def.stdout and "宿主机能力检测：" in q_def.stdout
    install_txt = INSTALL_SH.read_text(encoding="utf-8")
    assert "现在运行交互式配置向导吗？[Y/n]:" in install_txt
    assert "Run interactive setup now? [Y/n]:" in install_txt


def test_assistant_home_ensure_bilingual_starter_docs_and_skills(tmp_path, monkeypatch):
    _clear_locale_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(i18n, "_LINUX_LOCALE_FILES", (tmp_path / "no1", tmp_path / "no2"))
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("C", "UTF-8"))
    monkeypatch.setenv("LANG", "C.UTF-8")

    zh_home = assistant_home.AssistantHome(tmp_path / "home-zh")
    zh_home.ensure()
    assert "你是 Ray（文鳐）" in zh_home.self_path.read_text(encoding="utf-8")
    assert "主人画像与偏好" in zh_home.user_path.read_text(encoding="utf-8")
    assert "提炼后的持久事实" in zh_home.memory_path.read_text(encoding="utf-8")
    assert "成长编年史" in zh_home.autobiography_path.read_text(encoding="utf-8")
    assert "统一心智地图" in zh_home.map_path.read_text(encoding="utf-8")
    for sname in ("problem-solving", "browser-control", "desktop-control", "skill-learning", "self-config"):
        content = (zh_home.skills_dir / sname / "SKILL.md").read_text(encoding="utf-8")
        assert content == assistant_home.DEFAULT_STARTER_SKILLS[sname]
        assert "name: " + sname in content
        assert any("\u4e00" <= ch <= "\u9fff" for ch in content)

    monkeypatch.setenv("RAY_LANG", "en")
    en_home = assistant_home.AssistantHome(tmp_path / "home-en")
    en_home.ensure()
    assert "You are Ray" in en_home.self_path.read_text(encoding="utf-8")
    assert "Owner Profile & Preferences" in en_home.user_path.read_text(encoding="utf-8")
    assert "Distilled Durable Facts" in en_home.memory_path.read_text(encoding="utf-8")
    assert "Growth Timeline" in en_home.autobiography_path.read_text(encoding="utf-8")
    assert "Unified Mental Map" in en_home.map_path.read_text(encoding="utf-8")
    for sname in ("problem-solving", "browser-control", "desktop-control", "skill-learning", "self-config"):
        content = (en_home.skills_dir / sname / "SKILL.md").read_text(encoding="utf-8")
        assert content == assistant_home.DEFAULT_STARTER_SKILLS_EN[sname]
        assert content == assistant_home.get_starter_skills("en")[sname]

    monkeypatch.delenv("RAY_LANG")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    en_os_home = assistant_home.AssistantHome(tmp_path / "home-en-os")
    en_os_home.ensure()
    assert "You are Ray" in en_os_home.self_path.read_text(encoding="utf-8")
    assert "Unified Mental Map" in en_os_home.map_path.read_text(encoding="utf-8")

    assert assistant_home.get_starter_docs("zh")["SELF.md"] == assistant_home.DEFAULT_SELF_MD
    assert assistant_home.get_starter_docs("en")["SELF.md"] == assistant_home.DEFAULT_SELF_MD_EN


def test_setup_wizard_and_model_picker_bilingual(tmp_path, monkeypatch):
    from freehand.assistant import auth_wizard

    _clear_locale_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(i18n, "_LINUX_LOCALE_FILES", (tmp_path / "no1", tmp_path / "no2"))
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("C", "UTF-8"))
    monkeypatch.setenv("LANG", "C.UTF-8")

    fake_status = {
        "ok": True,
        "active_profile": "demo",
        "providers": [{"id": "agy-sub", "badge": "✓", "active": True, "detail": "ok"}],
    }
    assert "认证状态（当前配置：demo）" in auth_wizard.format_auth_status(fake_status)
    assert "Auth status (active profile: demo):" in auth_wizard.format_auth_status(fake_status, lang="en")

    zh_prompts: list[str] = []
    zh_logs: list[str] = []
    zh_ans = iter(["n", "n", "n", "n"])
    assert auth_wizard.run_setup_wizard(
        home_root=tmp_path / "wiz-zh",
        input_fn=lambda p: (zh_prompts.append(p), next(zh_ans))[1],
        output_fn=zh_logs.append,
    )["ok"] is True
    assert "助手家目录已就绪：" in "\n".join(zh_logs)
    assert any("现在配置模型 / 订阅吗？" in p for p in zh_prompts)
    assert any("现在配置消息通道吗？" in p for p in zh_prompts)
    assert any("启用主动生命心跳预设" in p for p in zh_prompts)
    assert any("现在安装并启动 7x24 后台服务吗？" in p for p in zh_prompts)

    zh_mp_logs: list[str] = []
    zh_mp_prompts: list[str] = []
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda *_a, **_kw: {
            "ok": True,
            "active_profile": "",
            "providers": [
                {"id": "openai", "label": "OpenAI API", "kind": "api_key", "installed": True, "authenticated": False}
            ],
        },
    )
    zh_mp_ans = iter(["2", "1", "https://api.example.com/v1", "sk-test", "demo-model", "custom-zh"])
    assert auth_wizard.run_model_picker(
        home_root=tmp_path / "mp-zh",
        input_fn=lambda p: (zh_mp_prompts.append(p), next(zh_mp_ans))[1],
        secret_fn=lambda p: (zh_mp_prompts.append(p), next(zh_mp_ans))[1],
        output_fn=zh_mp_logs.append,
    )["ok"] is True
    assert "选择模型服务商：" in "\n".join(zh_mp_logs)
    assert any("请选择 [" in p for p in zh_mp_prompts)

    monkeypatch.setenv("RAY_LANG", "en")
    en_prompts: list[str] = []
    en_logs: list[str] = []
    en_ans = iter(["n", "n", "n", "n"])
    assert auth_wizard.run_setup_wizard(
        home_root=tmp_path / "wiz-en",
        input_fn=lambda p: (en_prompts.append(p), next(en_ans))[1],
        output_fn=en_logs.append,
    )["ok"] is True
    assert "Assistant home ready at" in "\n".join(en_logs)
    assert any("Configure model / subscription now?" in p for p in en_prompts)
    assert any("Configure a messaging channel now?" in p for p in en_prompts)

    en_mp_logs: list[str] = []
    en_mp_prompts: list[str] = []
    en_mp_ans = iter(["2", "1", "https://api.example.com/v1", "sk-test", "demo-model", "custom-en"])
    assert auth_wizard.run_model_picker(
        home_root=tmp_path / "mp-en",
        input_fn=lambda p: (en_mp_prompts.append(p), next(en_mp_ans))[1],
        secret_fn=lambda p: (en_mp_prompts.append(p), next(en_mp_ans))[1],
        output_fn=en_mp_logs.append,
    )["ok"] is True
    assert "Select provider:" in "\n".join(en_mp_logs)
    assert any("Select [" in p for p in en_mp_prompts)


def test_reflection_prompts_bilingual(tmp_path, monkeypatch):
    from freehand.assistant import reflection

    _clear_locale_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(i18n, "_LINUX_LOCALE_FILES", (tmp_path / "no1", tmp_path / "no2"))
    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("C", "UTF-8"))
    monkeypatch.setenv("LANG", "C.UTF-8")

    home = assistant_home.AssistantHome(tmp_path / "ref-home")
    ctx = {"date": "2026-12-22", "week": "2026-W52", "episodes": [], "workers": [], "journals": [], "ideas": []}

    p_light_zh = reflection.build_reflection_prompt("light", home, ctx)
    p_daily_zh = reflection.build_reflection_prompt("daily", home, ctx)
    p_weekly_zh = reflection.build_reflection_prompt("weekly", home, ctx)
    assert "# 轻度复盘 (2026-12-22)" in p_light_zh
    assert "# 每日复盘 (2026-12-22)" in p_daily_zh
    assert "# 每周复盘 (2026-W52，截至 2026-12-22)" in p_weekly_zh
    for p in (p_light_zh, p_daily_zh):
        assert "aliases:" in p and "supersedes: [[old-slug]]" in p and "（无）" in p

    monkeypatch.setenv("RAY_LANG", "en")
    p_light_en = reflection.build_reflection_prompt("light", home, ctx)
    p_daily_en = reflection.build_reflection_prompt("daily", home, ctx)
    p_weekly_en = reflection.build_reflection_prompt("weekly", home, ctx)
    assert "# Light Reflection (2026-12-22)" in p_light_en
    assert "# Daily Reflection (2026-12-22)" in p_daily_en
    assert "# Weekly Reflection (2026-W52, ending 2026-12-22)" in p_weekly_en
    for p in (p_light_en, p_daily_en):
        assert "aliases:" in p and "supersedes: [[old-slug]]" in p and "(none)" in p

    monkeypatch.delenv("RAY_LANG")
    i18n.set_language_preference(home.root, "en")
    assert "# Light Reflection" in reflection.build_reflection_prompt("light", home, ctx)


def test_version_022_and_self_config_language_skill():
    assert RAY_VERSION == "0.2.11"
    assert __version__ == "0.1.6"
    assert 'version = "0.2.11"' in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    skill = assistant_home.DEFAULT_STARTER_SKILLS["self-config"]
    assert 'assistant.json["language"]' in skill
    assert "/lang auto" in skill and "/lang zh" in skill and "/lang en" in skill
