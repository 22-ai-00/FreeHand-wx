"""Comprehensive offline tests for Ray v0.2.0: unlimited budget, auto fallback, secret card, help & install."""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import stat
import subprocess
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
from freehand.assistant import providers as asst_providers
from freehand.gateway.adapters.feishu import (
    SECRET_NONCE_MAX,
    FeishuAdapter,
    build_secret_input_card,
)
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage
from freehand.runtime import auth
from repl_driver import wait_until

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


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


def _write_hub_json(base: str, token: str) -> None:
    assistant_home.atomic_write_json(
        auth.home() / "hub.json",
        {"url": f"{base}/?token={token}", "token": token, "pid": 1},
        mode=0o600,
    )


def _start_hub_with_local(tmp_path: Path, *, extra_adapters: dict[str, Any] | None = None):
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    adapters: dict[str, Any] = {"local": local}
    if extra_adapters:
        adapters.update(extra_adapters)
    gw = GatewayManager(hub, store=store, adapters=adapters, progress_interval_s=999.0)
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


def _count_user_messages(session_dir: Path) -> int:
    tx = json.loads((session_dir / "transcript.json").read_text(encoding="utf-8"))
    items = tx.get("items") if isinstance(tx, dict) else tx
    return sum(
        1
        for it in items
        if isinstance(it, dict)
        and it.get("role") == "user"
        and not str(it.get("content") or "").lstrip().startswith("[harness]")
    )


# ---- Deliverable 1: Unlimited Autonomous Budget ------------------------------------------------------------------- #


@pytest.mark.parametrize("token", ["unlimited", "none", "off", "inf", "∞", "UNLIMITED", -1, "-5", None])
def test_budget_unlimited_token_parsing(token):
    assert budget_mod.parse_budget_float(token) is None
    assert budget_mod.parse_budget_int(token) is None


def test_budget_zero_still_blocks_and_unlimited_never_trips_or_winds_down(tmp_path, monkeypatch):
    now = _dt.datetime(2026, 12, 21, 10, 0, tzinfo=_dt.timezone.utc).timestamp()

    # Zero preserves immediate blocking.
    zero_bt = budget_mod.BudgetTracker(
        tmp_path / "zero.sqlite",
        config=budget_mod.BudgetConfig(daily_max_cost_usd=1.0, daily_max_turns=10, daily_max_runs=0),
    )
    z_res = zero_bt.try_acquire(kind="cron", source_id="s1", title="zero", now_ts=now)
    assert z_res["allowed"] is False and z_res["tripped_by"] == "daily_max_runs"

    # Top-level shorthand "unlimited": true + JSON null axis overrides.
    home = tmp_path / "ray-home"
    home.mkdir()
    (home / "assistant.json").write_text(
        json.dumps({"custom_key": "keep-me", "autonomous_budget": {"unlimited": True}}),
        encoding="utf-8",
    )
    cfg = budget_mod.load_budget_config(home)
    assert cfg.is_all_unlimited is True
    assert cfg.daily_max_cost_usd is None and cfg.daily_max_turns is None and cfg.daily_max_runs is None

    unlim_bt = budget_mod.BudgetTracker(home / "budget.sqlite")
    acq = unlim_bt.try_acquire(kind="heartbeat", source_id="h1", title="u1", now_ts=now)
    assert acq["allowed"] is True
    assert acq["remaining_cost_usd"] is None and acq["remaining_turns"] is None and acq["remaining_runs"] is None
    unlim_bt.record_outcome(acq["run_id"], status="completed", cost_usd=999.0, turns=5000, now_ts=now + 1)
    snap = unlim_bt.status(now_ts=now + 2)
    assert snap["tripped"] is False and snap["wind_down"] is False and snap["unlimited"] is True
    assert budget_mod.per_run_limits(None, None) == (None, None)
    assert budget_mod.per_run_limits(None, None, requested_max_turns=12, requested_max_cost_usd=1.5) == (12, 1.5)

    summary = budget_mod.format_summary(snap)
    assert any(t in summary for t in ("5000 / unlimited", "5000 / 无限制"))
    assert any(t in summary for t in ("[UNLIMITED]", "[无限制]"))

    # Partial unlimited: cost unlimited, turns=5 trips only turns and triggers 85% wind-down at 5.
    (home / "assistant.json").write_text(
        json.dumps({
            "custom_key": "keep-me",
            "autonomous_budget": {"daily_max_cost_usd": None, "daily_max_turns": 5, "daily_max_runs": -1},
        }),
        encoding="utf-8",
    )
    p_snap = unlim_bt.status(now_ts=now + 3)
    assert p_snap["tripped"] is True and p_snap["tripped_by"] == "daily_max_turns"
    assert p_snap["daily_max_cost_usd"] is None and p_snap["daily_max_runs"] is None

    # Env vars override assistant.json with unlimited tokens.
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD", "∞")
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS", "inf")
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS", "off")
    env_cfg = budget_mod.load_budget_config(home)
    assert env_cfg.is_all_unlimited is True
    monkeypatch.delenv("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD")
    monkeypatch.delenv("FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS")
    monkeypatch.delenv("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS")

    # update_budget_config preserves unrelated keys and applies live without restart.
    budget_mod.update_budget_config(daily_max_turns=100, daily_max_runs="unlimited", home_root=home)
    raw = json.loads((home / "assistant.json").read_text(encoding="utf-8"))
    assert raw["custom_key"] == "keep-me"
    live_snap = unlim_bt.status(now_ts=now + 4)
    assert live_snap["daily_max_turns"] == 100 and live_snap["daily_max_runs"] is None


def test_budget_cli_and_gateway_commands(tmp_path, capsys):
    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        _write_hub_json(base, hub.token)
        # Preserve an unrelated key in assistant.json across mutations.
        assistant_home.atomic_write_json(
            assistant_home.state_path(),
            {"keep_flag": "yes"},
            mode=0o600,
        )

        # CLI --unlimited, --set-*, --reset-defaults
        assert cli.main(["cron", "budget", "--unlimited", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["unlimited"] is True and out["daily_max_turns"] is None

        assert cli.main(["cron", "budget", "--set-turns", "120", "--set-runs", "inf", "--set-cost", "3.5",
                         "--json"]) == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["daily_max_turns"] == 120 and out2["daily_max_runs"] is None
        assert out2["daily_max_cost_usd"] == 3.5

        assert cli.main(["cron", "budget", "--reset-defaults", "--json"]) == 0
        out3 = json.loads(capsys.readouterr().out)
        assert out3["daily_max_turns"] == budget_mod.DEFAULT_DAILY_MAX_TURNS
        assert out3["daily_max_runs"] == budget_mod.DEFAULT_DAILY_MAX_RUNS
        assert out3["daily_max_cost_usd"] == budget_mod.DEFAULT_DAILY_MAX_COST_USD
        assert json.loads(assistant_home.state_path().read_text(encoding="utf-8"))["keep_flag"] == "yes"

        # Invalid combination returns 2.
        assert cli.main(["cron", "budget", "--unlimited", "--reset-defaults"]) == 2
        capsys.readouterr()

        # Gateway slash commands
        r_unlim = local.submit(
            {"text": "/cron budget unlimited", "chat_id": "dm-b", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in r_unlim["outbox"][-1]["text"].lower() for t in ("unlimited", "无限制"))

        r_set = local.submit(
            {"text": "/cron budget set turns=90 runs=unlimited cost=2.5", "chat_id": "dm-b", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        r_set_txt = r_set["outbox"][-1]["text"]
        assert "90" in r_set_txt and any(t in r_set_txt for t in ("unlimited", "无限制"))

        r_def = local.submit(
            {"text": "/cron budget reset", "chat_id": "dm-b", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert str(budget_mod.DEFAULT_DAILY_MAX_TURNS) in r_def["outbox"][-1]["text"]
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---- Deliverable 2: Automatic Fallback Model ---------------------------------------------------------------------- #


def test_provider_store_fallbacks_validation_and_redaction(tmp_path):
    store = asst_providers.ProviderStore(home_root=tmp_path)
    store.add_profile("primary", protocol="openai-chat", api_base="https://p.example/v1", model="m-p", activate=True)
    store.add_profile("fb1", protocol="openai-chat", api_base="https://f1.example/v1", model="m-1")
    store.add_profile("fb2", protocol="openai-chat", api_base="https://f2.example/v1", model="m-2")

    with pytest.raises(asst_providers.ProviderNotFoundError):
        store.set_fallbacks(["missing"])

    res = store.set_fallbacks(["fb1", "fb2", "fb1"], cooldown_seconds=120)
    assert res["fallbacks"] == ["fb1", "fb2"]
    assert res["fallback_cooldown_seconds"] == 120.0
    assert store.list_fallbacks() == ["fb1", "fb2"]
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    summary = store.readonly_summary()
    assert summary["fallbacks"] == ["fb1", "fb2"]
    by_name = {p["name"]: p for p in summary["profiles"]}
    assert by_name["fb1"]["fallback_order"] == 1 and by_name["fb2"]["fallback_order"] == 2
    assert by_name["primary"]["fallback_order"] is None

    # Removing a profile prunes it from fallbacks.
    store.remove_profile("fb1")
    assert store.list_fallbacks() == ["fb2"]

    store.clear_fallbacks()
    assert store.list_fallbacks() == []


def test_classify_failover_error_and_redaction():
    for msg in (
        "host did not accept the API key (HTTP 401): bad key sk-test1234567890abcdef",
        "host refused the request (HTTP 403): forbidden",
        "host does not know model (HTTP 404): missing",
        "host is limiting requests (HTTP 429): rate limit",
        "host is failing (HTTP 503): service unavailable",
        "No answer from 127.0.0.1: connection refused",
        "Bridge CLI_FAILED: auth_required in agy acp",
    ):
        ok, reason = asst_providers.classify_failover_error("error", msg)
        assert ok is True, msg
        assert "sk-test1234567890abcdef" not in reason

    assert asst_providers.classify_failover_error("stopped_usage_limit", "limit")[0] is True
    for st in ("interrupted", "context_full", "stopped_max_turns", "stopped_max_cost", "stopped_refusal"):
        assert asst_providers.classify_failover_error(st, "stop")[0] is False
    assert asst_providers.classify_failover_error("error", "HTTP 400: invalid reasoning_effort")[0] is False


def test_auto_fallback_cooldown_cascade_recovery_no_dup_and_manual_clear(tmp_path):
    dead_503 = _make_error_server(503, "upstream down")
    dead_429 = _make_error_server(429, "rate limited")
    ok_fb2 = FakeChat([{"content": "REPLY_FROM_FB2"}, {"content": "REPLY_FROM_FB2_COOLDOWN"}])
    ok_primary = FakeChat([{"content": "REPLY_FROM_PRIMARY_RECOVERED"}])

    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        _write_hub_json(base, hub.token)
        hub.providers.add_profile(
            "primary",
            protocol="openai-chat",
            api_base=dead_503.url,
            model="m-primary",
            activate=True,
        )
        hub.providers.add_profile(
            "fb1",
            protocol="openai-chat",
            api_base=dead_429.url,
            model="m-fb1",
        )
        hub.providers.add_profile(
            "fb2",
            protocol="openai-chat",
            api_base=ok_fb2.url,
            model="m-fb2",
        )
        hub.providers.set_fallbacks(["fb1", "fb2"], cooldown_seconds=1.5)

        # Turn 1: primary (503) -> fb1 (429) -> fb2 (200); ZERO user-message duplication!
        r1 = local.submit({"text": "first question", "chat_id": "dm-fb", "sender_id": "owner-1"}, wait=True, timeout=20)
        assert r1["result"]["status"] == "started"
        finals1 = [m["text"] for m in r1["outbox"] if not m["progress"]]
        assert any("REPLY_FROM_FB2" in t for t in finals1)
        assert any(
            "⚠️ 主模型 primary 暂不可用，已自动降级到备用模型 fb2 完成本次回复" in t
            or "Primary model primary is unavailable; automatically fell back to fb2" in t
            for t in finals1
        )

        canon = hub.ensure_assistant_session()
        assert _count_user_messages(canon.dir) == 1
        # providers.json["active"] must remain "primary"!
        assert hub.providers.readonly_summary()["active"] == "primary"
        assert hub.fallback_state.status()["degraded"] is True
        assert hub.fallback_state.status()["active_fallback"] == "fb2"

        # Turn 2 during cooldown routes directly to fb2 without hitting dead primary again.
        p_calls_before = len(dead_503.requests)
        r2 = local.submit(
            {"text": "second during cooldown", "chat_id": "dm-fb", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r2["result"]["status"] == "started"
        assert len(dead_503.requests) == p_calls_before
        finals2 = [m["text"] for m in r2["outbox"] if not m["progress"]]
        assert any("REPLY_FROM_FB2_COOLDOWN" in t for t in finals2)

        # /model shows primary + fallback chain + degraded state.
        m_info = local.submit({"text": "/model", "chat_id": "dm-fb", "sender_id": "owner-1"}, wait=True, timeout=10)
        m_text = m_info["outbox"][-1]["text"]
        assert "primary" in m_text and "fb1" in m_text and "fb2" in m_text
        assert any(t in m_text for t in ("Degraded:", "降级中："))

        # Swap primary URL to healthy server (simulating recovery) and wait for cooldown expiry.
        hub.providers.add_profile(
            "primary",
            protocol="openai-chat",
            api_base=ok_primary.url,
            model="m-primary",
            activate=True,
        )
        time.sleep(1.6)
        r3 = local.submit(
            {"text": "third after recovery", "chat_id": "dm-fb", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r3["result"]["status"] == "started"
        finals3 = [m["text"] for m in r3["outbox"] if not m["progress"]]
        assert any("REPLY_FROM_PRIMARY_RECOVERED" in t for t in finals3)
        assert any(
            "✅ 主模型 primary 已恢复" in t or "Primary model primary has recovered." in t
            for t in finals3
        )
        assert hub.fallback_state.status()["degraded"] is False

        # Manual /model <name> immediately clears degraded cooldown state.
        hub.fallback_state.activate_fallback("primary", "fb2", cooldown_s=300.0, reason="HTTP 503")
        assert hub.fallback_state.status()["degraded"] is True
        local.submit({"text": "/model primary", "chat_id": "dm-fb", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert hub.fallback_state.status()["degraded"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()
        dead_503.close()
        dead_429.close()
        ok_fb2.close()
        ok_primary.close()


def test_stop_never_triggers_fallback_and_worker_inherits_fallback(tmp_path, capsys):
    # 1. Explicit cancel/stop must NEVER failover to backup profile.
    fb_srv = FakeChat([{"content": "SHOULD_NOT_BE_CALLED"}])
    started_ev = threading.Event()

    def slow_respond(handler: Any, _index: int, _body: Any) -> None:
        started_ev.set()
        time.sleep(2.0)
        payload = json.dumps({"error": {"message": "cancelled"}}).encode("utf-8")
        try:
            handler.send_response(503)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
        except OSError:
            pass

    slow_primary = _Server(slow_respond)
    dead_primary = _make_error_server(503, "down")
    ok_worker_fb = FakeChat([{"content": "WORKER_FALLBACK_OK"}])

    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        _write_hub_json(base, hub.token)
        hub.providers.add_profile(
            "p-main", protocol="openai-chat", api_base=slow_primary.url, model="m-p", activate=True
        )
        hub.providers.add_profile("p-fb", protocol="openai-chat", api_base=fb_srv.url, model="m-fb")
        hub.providers.set_fallbacks(["p-fb"], cooldown_seconds=60)

        local.submit({"text": "run slow task", "chat_id": "dm-s", "sender_id": "owner-1"}, wait=False)
        assert started_ev.wait(timeout=5.0)
        local.submit({"text": "/stop", "chat_id": "dm-s", "sender_id": "owner-1"}, wait=True, timeout=10)
        canon = hub.ensure_assistant_session()
        wait_until(lambda: not canon.busy, timeout=10.0)
        assert len(fb_srv.requests) == 0

        # 2. Background worker inherits automatic failover cleanly.
        hub.providers.add_profile(
            "p-main", protocol="openai-chat", api_base=dead_primary.url, model="m-p", activate=True
        )
        hub.providers.add_profile("p-fb", protocol="openai-chat", api_base=ok_worker_fb.url, model="m-fb")
        hub.fallback_state.clear()
        w = hub.workers.spawn("bg failover task", title="fb-worker", cwd=tmp_path)
        wait_until(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=15.0)
        assert "WORKER_FALLBACK_OK" in hub.workers.get_worker(w["id"])["result_summary"]

        # 3. CLI & Gateway fallback commands.
        assert cli.main(["provider", "fallback", "set", "p-fb", "--cooldown", "90", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["fallbacks"] == ["p-fb"]
        assert cli.main(["provider", "fallback", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["fallbacks"] == ["p-fb"]
        assert cli.main(["provider", "fallback", "clear", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["fallbacks"] == []

        gw_set = local.submit(
            {"text": "/model fallback set p-fb", "chat_id": "dm-s", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert "p-fb" in gw_set["outbox"][-1]["text"]
        gw_clr = local.submit(
            {"text": "/model fallback clear", "chat_id": "dm-s", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in gw_clr["outbox"][-1]["text"].lower() for t in ("cleared", "已清空"))
    finally:
        httpd.shutdown()
        httpd.server_close()
        slow_primary.close()
        dead_primary.close()
        fb_srv.close()
        ok_worker_fb.close()


# ---- Deliverable 3: Feishu Password-Masked Secret-Input Card ------------------------------------------------------ #


def _make_fake_feishu_builder():
    registered: dict[str, Any] = {}

    class _Builder:
        def register_p2_im_message_receive_v1(self, fn: Any) -> "_Builder":
            registered["receive_v1"] = fn
            return self

        def register_p2_card_action_trigger(self, fn: Any) -> "_Builder":
            registered["card_action_trigger"] = fn
            return self

        def build(self) -> object:
            return object()

    class _FakeWs:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

    lark_mod = SimpleNamespace(
        FEISHU_DOMAIN="https://open.feishu.cn",
        JSON=SimpleNamespace(marshal=lambda obj: json.dumps(obj)),
        Client=SimpleNamespace(builder=lambda: SimpleNamespace(
            app_id=lambda _v: SimpleNamespace(
                app_secret=lambda _v: SimpleNamespace(
                    domain=lambda _v: SimpleNamespace(build=lambda: SimpleNamespace())
                )
            )
        )),
        EventDispatcherHandler=SimpleNamespace(builder=lambda _a, _b: _Builder()),
        ws=SimpleNamespace(Client=_FakeWs),
    )
    return lark_mod, registered


def test_feishu_secret_card_schema_owner_gate_nonce_persistence_and_redaction(tmp_path, caplog):
    # 1. Pure schema checks for all 3 scopes.
    p_card = build_secret_input_card(
        nonce="n1",
        kind="provider",
        target="demo-llm",
        defaults={"base_url": "https://api.example.test/v1", "model": "demo-m"},
    )
    assert p_card["schema"] == "2.0" and p_card["config"]["update_multi"] is True
    form = next(el for el in p_card["body"]["elements"] if el["tag"] == "form")
    by_name = {el["name"]: el for el in form["elements"]}
    assert by_name["profile_name"]["default_value"] == "demo-llm"
    assert by_name["base_url"]["default_value"] == "https://api.example.test/v1"
    assert by_name["api_key"]["input_type"] == "password"
    assert by_name["secret_submit_btn"]["action_type"] == "form_submit"
    assert by_name["secret_submit_btn"]["value"]["nonce"] == "n1"
    cancel_btn = next(el for el in p_card["body"]["elements"] if el.get("name") == "secret_cancel_btn")
    assert cancel_btn["value"]["ray_action"] == "secret_cancel"

    k_card = build_secret_input_card(nonce="n2", kind="provider_key", target="demo-llm")
    k_form = next(el for el in k_card["body"]["elements"] if el["tag"] == "form")
    k_inputs = [el for el in k_form["elements"] if el["tag"] == "input"]
    assert len(k_inputs) == 1 and k_inputs[0]["input_type"] == "password"

    c_card = build_secret_input_card(nonce="n3", kind="channel", target="telegram")
    c_form = next(el for el in c_card["body"]["elements"] if el["tag"] == "form")
    assert any(el.get("input_type") == "password" and el.get("name") == "bot_token" for el in c_form["elements"])

    # 2. _run_ws registers p2_card_action_trigger.
    lark_mod, registered = _make_fake_feishu_builder()
    ad_ws = FeishuAdapter({"app_id": "a", "app_secret": "s", "bot_open_id": "ou_b"}, lark_module=lark_mod)
    ad_ws.start(lambda _m: None)
    time.sleep(0.15)
    ad_ws.stop()
    assert "card_action_trigger" in registered

    # 3. Full interactive lifecycle with fake stores & hooks.
    pstore = asst_providers.ProviderStore(home_root=tmp_path)
    cstore = ChannelStore(tmp_path / "channels.json")
    cstore.allow_owner("feishu", "ou_owner_fake")
    activated: list[str] = []
    reloaded: list[int] = []
    sent_cards: list[dict[str, Any]] = []

    adapter = FeishuAdapter(
        {"app_id": "a", "app_secret": "s"},
        owner_checker=lambda uid: cstore.is_owner("feishu", uid),
        provider_store=pstore,
        channel_store=cstore,
        on_provider_activate=lambda name: activated.append(name),
        on_channel_reload=lambda: reloaded.append(1),
    )
    adapter._deliver_raw = lambda _cid, _mt, content, _rt: (sent_cards.append(content), f"om_{len(sent_cards)}")[1]

    fake_secret = "sk-fake-card-secret-value-505c"
    meta = adapter.send_secret_card(
        chat_id="oc_dm_fake",
        owner_open_id="ou_owner_fake",
        kind="provider",
        target="deepseek-flash",
        note="Enter key",
        now=1000.0,
    )
    assert meta["ok"] is True
    nonce = next(
        el["value"]["nonce"]
        for el in next(e for e in sent_cards[0]["body"]["elements"] if e["tag"] == "form")["elements"]
        if el.get("name") == "secret_submit_btn"
    )

    with caplog.at_level(logging.DEBUG):
        # Non-owner rejected WITHOUT burning the owner's nonce!
        r_bad = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_intruder"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": nonce},
                "form_value": {"profile_name": "deepseek-flash", "api_key": "sk-evil"},
            },
        }, now=1005.0)
        assert r_bad["toast"]["type"] == "error"
        assert nonce in adapter._secret_nonces

        # Chat mismatch rejected without burning nonce.
        r_chat = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_wrong"},
            "action": {"value": {"ray_action": "secret_submit", "nonce": nonce}, "form_value": {"api_key": "x"}},
        }, now=1006.0)
        assert r_chat["toast"]["type"] == "error"
        assert nonce in adapter._secret_nonces

        # Valid owner submission persists to 0600 providers.json, destroys form, and masks secret!
        r_ok = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": nonce},
                "form_value": {
                    "profile_name": "deepseek-flash",
                    "base_url": "https://api.deepseek.example/v1",
                    "model": "deepseek-chat",
                    "api_key": fake_secret,
                    "activate": "true",
                },
            },
        }, now=1010.0)
        assert r_ok["toast"]["type"] == "success"
        repl_card = r_ok["card"]["data"]
        assert repl_card["schema"] == "2.0"
        repl_json = json.dumps(repl_card, ensure_ascii=False)
        assert "deepseek-flash" in repl_json and "sk-...505c" in repl_json
        assert any(t in repl_json for t in ("密钥未进入聊天记录与记忆库", "Secret never entered chat history or memory"))
        assert fake_secret not in repl_json
        assert all(el["tag"] != "form" and el["tag"] != "input" for el in repl_card["body"]["elements"])
        assert stat.S_IMODE(pstore.path.stat().st_mode) == 0o600
        assert pstore.get_profile("deepseek-flash", include_secret=True)["api_key"] == fake_secret
        time.sleep(0.05)
        assert activated == ["deepseek-flash"]

        # Replay of consumed nonce is rejected.
        r_replay = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {"value": {"ray_action": "secret_submit", "nonce": nonce}, "form_value": {"api_key": "again"}},
        }, now=1011.0)
        assert r_replay["toast"]["type"] == "error"

        # Cancel burns nonce and replaces card with cancel message.
        adapter.send_secret_card(
            chat_id="oc_dm_fake", owner_open_id="ou_owner_fake", kind="provider_key",
            target="deepseek-flash", now=1020.0,
        )
        c_nonce = next(
            el["value"]["nonce"]
            for el in next(e for e in sent_cards[-1]["body"]["elements"] if e["tag"] == "form")["elements"]
            if el.get("name") == "secret_submit_btn"
        )
        r_cancel = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {"value": {"ray_action": "secret_cancel", "nonce": c_nonce}},
        }, now=1021.0)
        assert r_cancel["toast"]["type"] == "info"
        cancel_json = json.dumps(r_cancel["card"]["data"], ensure_ascii=False)
        assert any(t in cancel_json for t in ("已取消本次安全录入", "Secret entry canceled."))
        assert c_nonce not in adapter._secret_nonces

        # Channel submission saves to 0600 channels.json and triggers non-blocking reload.
        fake_tg_tok = "123456:fake-tg-token-9988"
        adapter.send_secret_card(
            chat_id="oc_dm_fake", owner_open_id="ou_owner_fake", kind="channel", target="telegram", now=1030.0
        )
        ch_nonce = next(
            el["value"]["nonce"]
            for el in next(e for e in sent_cards[-1]["body"]["elements"] if e["tag"] == "form")["elements"]
            if el.get("name") == "secret_submit_btn"
        )
        r_ch = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": ch_nonce},
                "form_value": {"bot_token": fake_tg_tok},
            },
        }, now=1031.0)
        assert r_ch["toast"]["type"] == "success"
        assert fake_tg_tok not in json.dumps(r_ch, ensure_ascii=False)
        assert stat.S_IMODE(cstore.path.stat().st_mode) == 0o600
        assert cstore.adapter_config("telegram")["bot_token"] == fake_tg_tok
        time.sleep(0.05)
        assert len(reloaded) == 1

        # TTL expiry check.
        adapter.send_secret_card(
            chat_id="oc_dm_fake", owner_open_id="ou_owner_fake", kind="provider", target="exp-p",
            ttl_s=60.0, now=2000.0,
        )
        e_nonce = next(
            el["value"]["nonce"]
            for el in next(e for e in sent_cards[-1]["body"]["elements"] if e["tag"] == "form")["elements"]
            if el.get("name") == "secret_submit_btn"
        )
        r_exp = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm_fake"},
            "action": {"value": {"ray_action": "secret_submit", "nonce": e_nonce}, "form_value": {"api_key": "sk-x"}},
        }, now=2100.0)
        assert r_exp["toast"]["type"] == "error"

    # Zero secret leakage in logs.
    for rec in caplog.records:
        assert fake_secret not in rec.getMessage()
        assert fake_tg_tok not in rec.getMessage()

    # Cap eviction holds at SECRET_NONCE_MAX.
    for i in range(SECRET_NONCE_MAX + 10):
        adapter.send_secret_card(
            chat_id="oc_dm_fake", owner_open_id="ou_owner_fake", kind="provider", target=f"p{i}", now=3000.0 + i
        )
    assert len(adapter._secret_nonces) == SECRET_NONCE_MAX


def test_secret_card_gateway_commands_hub_endpoint_and_cli(tmp_path, capsys):
    sent_cards: list[tuple[str, dict[str, Any]]] = []
    feishu = FeishuAdapter({"app_id": "fake_id", "app_secret": "fake_sec", "bot_open_id": "ou_bot"})
    feishu._deliver_raw = lambda cid, _mt, content, _rt: (sent_cards.append((cid, content)), f"om_{len(sent_cards)}")[1]

    httpd, hub, local, store, base = _start_hub_with_local(tmp_path, extra_adapters={"feishu": feishu})
    try:
        _write_hub_json(base, hub.token)
        store.allow_owner("feishu", "ou_owner_fake")
        store.record_owner_dm("feishu", "oc_owner_dm", user_id="ou_owner_fake")

        # Non-Feishu channel gets polite guidance.
        non_fs = local.submit({"text": "/secret provider", "chat_id": "dm-l", "sender_id": "owner-1"},
                              wait=True, timeout=10)
        non_fs_txt = non_fs["outbox"][-1]["text"]
        assert ("Feishu" in non_fs_txt or "飞书" in non_fs_txt) and "ray auth" in non_fs_txt

        # Feishu /secret command sends card directly (no extra text reply).
        fs_res = hub.gateway.handle_inbound(
            InboundMessage(
                platform="feishu",
                chat_id="oc_owner_dm",
                sender_id="ou_owner_fake",
                is_dm=True,
                text="/secret channel telegram",
                message_id="om_in_1",
            )
        )
        assert fs_res["status"] == "command" and fs_res["reply"] == ""
        assert len(sent_cards) == 1 and sent_cards[0][0] == "oc_owner_dm"

        # Hub HTTP POST /api/gateway/secret-card defaults to paired Feishu owner DM.
        st, resp = _hub_req(base, hub.token, "/api/gateway/secret-card", {"kind": "provider", "target": "demo-p"})
        assert st == 200 and resp["ok"] is True and resp["chat_id"] == "oc_owner_dm"
        assert len(sent_cards) == 2

        # CLI ray gateway secret-card
        assert cli.main(["gateway", "secret-card", "--kind", "provider", "--target", "cli-p",
                         "--note", "Fill key", "--json"]) == 0
        cli_out = json.loads(capsys.readouterr().out)
        assert cli_out["ok"] is True and cli_out["target"] == "cli-p"
        assert len(sent_cards) == 3
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---- Deliverable 4: /help config, self-config skill, version 0.2.0 & install.sh ---------------------------------- #


def test_help_config_self_config_skill_and_ray_version(tmp_path):
    httpd, hub, local, _store, base = _start_hub_with_local(tmp_path)
    try:
        # /help & /help config
        h1 = local.submit({"text": "/help", "chat_id": "dm-h", "sender_id": "owner-1"}, wait=True, timeout=10)
        h_text = h1["outbox"][-1]["text"]
        assert "/help config" in h_text and "/secret" in h_text and "/model fallback" in h_text

        h2 = local.submit({"text": "/help config", "chat_id": "dm-h", "sender_id": "owner-1"}, wait=True, timeout=10)
        hc_text = h2["outbox"][-1]["text"]
        for zh_n, en_n in (
            ("模型与自动降级", "Model & Fallback"),
            ("自主预算", "Autonomous Budget"),
            ("飞书密文录入卡", "Feishu Secret Card"),
            ("静默模式", "Quiet Mode"),
            ("定时任务", "Cron"),
            ("RSI", "RSI"),
            ("记忆召回与闲时回味", "Recall & Savoring"),
            ("unlimited", "unlimited"),
        ):
            assert zh_n in hc_text or en_n in hc_text, f"{zh_n}/{en_n}"

        # /api/health reports ray_version 0.2.5 alongside upstream compat version.
        st, hl = _hub_req(base, hub.token, "/api/health")
        assert st == 200 and hl["ray_version"] == "0.2.5" and hl["version"] == __version__
    finally:
        httpd.shutdown()
        httpd.server_close()

    skill = assistant_home.DEFAULT_STARTER_SKILLS["self-config"]
    assert "ray provider fallback" in skill
    assert "ray cron budget --unlimited" in skill
    assert "ray gateway secret-card" in skill

    assert RAY_VERSION == "0.2.5"
    assert 'version = "0.2.5"' in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    ver_proc = subprocess.run([os.environ.get("PYTHON", "python3"), "-m", "freehand", "--version"],
                              capture_output=True, text=True, check=True)
    assert "0.2.5" in ver_proc.stdout and "freehand" in ver_proc.stdout.lower()


def test_install_sh_version_and_upgrade_dry_runs(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    uv_bin = tmp_path / "uv-bin"
    uv_bin.mkdir()
    uv = uv_bin / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o755)
    git_bin = tmp_path / "git-bin"
    git_bin.mkdir()
    git = git_bin / "git"
    git.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    git.chmod(0o755)

    def _run(*args: str, path: str, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(fake_home), "PATH": path, "TERM": "dumb"}
        if extra:
            env.update(extra)
        return subprocess.run(["/bin/sh", str(INSTALL_SH), *args], capture_output=True, text=True, check=False, env=env)

    # --version with git -> git+...@v0.2.0
    v_git = _run("--dry-run", "--version", "v0.2.0", path=f"{uv_bin}:{git_bin}")
    assert v_git.returncode == 0
    assert "git+https://github.com/22-ai-00/ray.git@v0.2.0" in v_git.stdout
    assert "ray --version" in v_git.stdout

    # --version without leading v + no git -> tags/v0.2.0.tar.gz
    v_tar = _run("--dry-run", "--version=0.2.0", path=str(uv_bin))
    assert v_tar.returncode == 0
    assert "https://github.com/22-ai-00/ray/archive/refs/tags/v0.2.0.tar.gz" in v_tar.stdout

    # RAY_VERSION env var works identically.
    v_env = _run("--dry-run", path=f"{uv_bin}:{git_bin}", extra={"RAY_VERSION": "v0.2.0"})
    assert v_env.returncode == 0
    assert "git+https://github.com/22-ai-00/ray.git@v0.2.0" in v_env.stdout

    # --upgrade emits --reinstall --upgrade and preserves existing ~/.ray-fh.
    up = _run("--dry-run", "--upgrade", path=str(uv_bin))
    assert up.returncode == 0
    assert "--force --reinstall --upgrade" in up.stdout
    assert "ray --version" in up.stdout
    assert "ray setup" not in up.stdout

    # Invalid version rejected cleanly.
    bad = _run("--dry-run", "--version", "v0.2.0;rm -rf /", path=str(uv_bin))
    assert bad.returncode == 2
