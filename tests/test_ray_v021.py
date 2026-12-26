"""Comprehensive offline tests for Ray v0.2.1: proactive secret cards, env scope, secrets.env & wakeup."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_providers import FakeChat
from freehand import RAY_VERSION, __version__, cli, daemon, net, server
from freehand.assistant import episodes
from freehand.assistant import home as assistant_home
from freehand.assistant import lifecycle, portable
from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    build_secret_input_card,
    normalize_secret_kind,
)
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import FEISHU_INBOUND_TAG, GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage
from freehand.runtime import auth
from repl_driver import wait_until

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _extract_nonce(card: dict[str, Any]) -> str:
    form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
    btn = next(e for e in form["elements"] if e.get("name") == "secret_submit_btn")
    return str(btn["value"]["nonce"])


def _start_hub_with_feishu(tmp_path: Path):
    sent_cards: list[tuple[str, dict[str, Any]]] = []
    sent_msgs: list[tuple[str, str, dict[str, Any]]] = []

    def _deliver_raw(cid: str, msg_type: str, content: dict[str, Any], _rt: str | None) -> str:
        if msg_type == "interactive":
            sent_cards.append((cid, content))
            return f"om_card_{len(sent_cards)}"
        sent_msgs.append((cid, msg_type, content))
        return f"om_msg_{len(sent_msgs)}"

    feishu = FeishuAdapter(
        {"app_id": "fake_id", "app_secret": "fake_sec", "bot_open_id": "ou_bot"},
        channel=SimpleNamespace(),
    )
    feishu._deliver_raw = _deliver_raw

    local = LocalAdapter()
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    store.allow_owner("feishu", "ou_owner_fake")
    store.record_owner_dm("feishu", "oc_owner_dm", user_id="ou_owner_fake")

    gw = GatewayManager(hub, store=store, adapters={"local": local, "feishu": feishu}, progress_interval_s=999.0)
    hub.gateway = gw
    gw.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, hub, local, feishu, store, base, sent_cards, sent_msgs


def _dump_sqlite_text(db_path: Path) -> str:
    if not db_path.is_file():
        return ""
    out: list[str] = []
    with sqlite3.connect(db_path) as conn:
        for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            try:
                for row in conn.execute(f'SELECT * FROM "{tbl}"'):
                    out.append(str(row))
            except sqlite3.Error:
                pass
    return "\n".join(out)


def test_self_md_proactive_secret_card_rule_and_self_config_skill():
    self_md = assistant_home.DEFAULT_SELF_MD
    assert "5. **安全录入凭据（飞书优先密文卡片）**" in self_md
    assert "ray gateway secret-card --kind <provider|provider-key|channel|env>" in self_md
    assert "绝不要让主人在聊天里贴明文" in self_md

    skill = assistant_home.DEFAULT_STARTER_SKILLS["self-config"]
    assert "--kind env --target <VAR_NAME>" in skill
    assert "secrets.env" in skill
    assert "[secret-card-saved]" in skill
    assert "--no-wakeup" in skill
    assert "alias `secret`" in skill

    ctx = assistant_home.AssistantHome().context_block()
    assert "provider/channel/env" in ctx
    assert "secret-card" in ctx


def test_self_upgrade_discipline_in_startup_context_and_skills():
    for text in (
        assistant_home.DEFAULT_SELF_MD,
        assistant_home.DEFAULT_SELF_MD_EN,
        assistant_home.DEFAULT_STARTER_SKILLS["self-config"],
        assistant_home.DEFAULT_STARTER_SKILLS_EN["self-config"],
        assistant_home.AssistantHome().context_block(),
    ):
        assert "ray update" in text
        assert "uv tool install" in text
        assert "ray gateway status" in text
        assert "connected" in text


def test_feishu_inbound_framing_and_recall_safety(tmp_path, monkeypatch):
    srv = FakeChat([{"content": "FRAMED_OK"}, {"content": "LOCAL_OK"}])
    httpd, hub, local, _feishu, _store, base, _cards, _msgs = _start_hub_with_feishu(tmp_path)
    try:
        _write_hub_json(base, hub.token)
        hub.providers.add_profile("fake", protocol="openai-chat", api_base=srv.url, model="m-fake", activate=True)

        # Seed episode memory so we can verify recall strips channel framing before trivial-message filtering.
        ep = episodes.EpisodeStore()
        ep.record_episode(
            session_id="old-s",
            epoch_id=1,
            turn_index=1,
            user_text="feishu secret card discussion about ray gateway",
            assistant_text="use ray gateway secret-card for Feishu secrets",
        )

        canon = hub.ensure_assistant_session()
        assert lifecycle.prepare_turn_recall(canon, f"{FEISHU_INBOUND_TAG}\nhi", source="gateway:feishu") == ""
        assert lifecycle.prepare_turn_recall(canon, f"{FEISHU_INBOUND_TAG}\n你好", source="gateway:feishu") == ""
        assert lifecycle.prepare_turn_recall(
            canon,
            "[secret-card-saved] kind=env target=NOTION_TOKEN masked=ntn_...9a2b",
            source="secret-card:abc123",
        ) == ""

        res = hub.gateway.handle_inbound(
            InboundMessage(
                platform="feishu",
                chat_id="oc_owner_dm",
                sender_id="ou_owner_fake",
                is_dm=True,
                text="hello from feishu",
                message_id="om_frame_1",
            )
        )
        assert res["status"] == "started"
        wait_until(lambda: not canon.busy, timeout=15.0)
        first_req_blob = json.dumps(srv.requests[0], ensure_ascii=False)
        assert FEISHU_INBOUND_TAG in first_req_blob
        assert "hello from feishu" in first_req_blob
        # System message must remain free of per-turn channel tags for prompt-cache stability.
        sys_msgs = [m for m in srv.requests[0].get("messages", []) if m.get("role") == "system"]
        assert all(FEISHU_INBOUND_TAG not in str(m.get("content") or "") for m in sys_msgs)

        # Non-Feishu inbound messages are not prefixed with the Feishu framing tag.
        local_res = local.submit(
            {"text": "hello local", "chat_id": "dm-l", "sender_id": "owner-1"},
            wait=True,
            timeout=15,
        )
        assert local_res["result"]["status"] == "started"
        last_user = [m for m in srv.requests[-1].get("messages", []) if m.get("role") == "user"][-1]
        assert FEISHU_INBOUND_TAG not in str(last_user.get("content") or "")
        assert "hello local" in str(last_user.get("content") or "")
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_env_secret_card_schema_and_validation_does_not_burn_nonce(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    assert normalize_secret_kind("env") == "env"
    assert normalize_secret_kind("secret") == "env"

    card = build_secret_input_card(nonce="n-env", kind="env", target="NOTION_TOKEN", note="For workspace sync")
    assert card["schema"] == "2.0" and card["config"]["update_multi"] is True
    form = next(el for el in card["body"]["elements"] if el["tag"] == "form")
    by_name = {el["name"]: el for el in form["elements"]}
    assert by_name["key_name"]["input_type"] == "text"
    assert by_name["key_name"]["default_value"] == "NOTION_TOKEN"
    assert by_name["key_name"]["placeholder"]["content"] == "OPENAI_API_KEY / NOTION_TOKEN"
    assert by_name["secret_value"]["input_type"] == "password"
    assert by_name["secret_value"]["required"] is True

    # Blank target works and leaves key_name ready for manual input.
    blank_card = build_secret_input_card(nonce="n-blank", kind="secret", target="")
    blank_form = next(el for el in blank_card["body"]["elements"] if el["tag"] == "form")
    blank_by_name = {el["name"]: el for el in blank_form["elements"]}
    assert "default_value" not in blank_by_name["key_name"]

    cstore = ChannelStore(tmp_path / "channels.json")
    cstore.allow_owner("feishu", "ou_owner_fake")
    sent_cards: list[dict[str, Any]] = []
    adapter = FeishuAdapter(
        {"app_id": "a", "app_secret": "s"},
        owner_checker=lambda uid: cstore.is_owner("feishu", uid),
        channel_store=cstore,
        home_root=tmp_path,
    )
    adapter._deliver_raw = lambda _cid, _mt, content, _rt: (sent_cards.append(content), f"om_{len(sent_cards)}")[1]

    # Reject invalid prefill target on send_secret_card.
    with pytest.raises(ValueError, match="Invalid environment variable name"):
        adapter.send_secret_card(chat_id="oc_dm", owner_open_id="ou_owner_fake", kind="env", target="123BAD")

    meta = adapter.send_secret_card(
        chat_id="oc_dm",
        owner_open_id="ou_owner_fake",
        kind="secret",
        target="",
        now=1000.0,
    )
    assert meta["ok"] is True and meta["kind"] == "env" and meta["notify_on_save"] is False
    nonce = _extract_nonce(sent_cards[0])

    # Invalid variable names and empty secret must NOT burn the nonce.
    for bad_name, val in (
        ("123BAD", "ntn_dummy_9a2b"),
        ("BAD-NAME", "ntn_dummy_9a2b"),
        ("FOO;bar", "ntn_dummy_9a2b"),
        ("", "ntn_dummy_9a2b"),
        ("NOTION_TOKEN", ""),
        ("NOTION_TOKEN", "   "),
    ):
        resp = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": nonce},
                "form_value": {"key_name": bad_name, "secret_value": val},
            },
        }, now=1005.0)
        assert resp["toast"]["type"] in ("error", "warning")
        assert "card" not in resp
        assert nonce in adapter._secret_nonces

    # Fixing the typo with the SAME nonce succeeds and burns the nonce.
    fake_tok = "ntn_fake_fixed_value_9a2b"
    ok_resp = adapter.handle_card_action_dict({
        "operator": {"open_id": "ou_owner_fake"},
        "context": {"open_chat_id": "oc_dm"},
        "action": {
            "value": {"ray_action": "secret_submit", "nonce": nonce},
            "form_value": {"key_name": "NOTION_TOKEN", "secret_value": fake_tok},
        },
    }, now=1010.0)
    assert ok_resp["toast"]["type"] == "success"
    assert nonce not in adapter._secret_nonces
    assert os.environ["NOTION_TOKEN"] == fake_tok
    assert fake_tok not in json.dumps(ok_resp, ensure_ascii=False)


def test_secrets_env_atomic_0600_write_escaping_doctor_and_startup_loading(tmp_path, monkeypatch):
    home_root = tmp_path / "ray-test-home"
    home = assistant_home.AssistantHome(home_root)
    home.bootstrap()

    k1, k2, k3 = "RAY_TEST_FIRST_KEY", "RAY_TEST_SPECIAL_VAL", "RAY_TEST_EXPLICIT_VAR"
    for k in (k1, k2, k3):
        monkeypatch.delenv(k, raising=False)

    # Seed an existing comment + key to confirm comments and unrelated keys are preserved.
    env_file = home.secrets_env_path
    env_file.write_text("# user comment\nRAY_TEST_FIRST_KEY=old-val\n", encoding="utf-8")
    os.chmod(env_file, 0o600)

    special_val = 'fake$val "quoted" \'sq\' \\slash `tick` #hash space'
    res1 = home.set_secret_env(k1, "first_dummy_1111", inject_env=True)
    res2 = home.set_secret_env(k2, special_val, inject_env=False)
    res3 = home.set_secret_env(k1, "updated_dummy_2222", inject_env=True)
    assert res1["updated"] is True and res2["updated"] is False and res3["updated"] is True
    assert "first_dummy_1111" not in json.dumps(res1)
    assert special_val not in json.dumps(res2)
    assert os.environ[k1] == "updated_dummy_2222"
    assert k2 not in os.environ

    # File permissions are strictly 0600, comments preserved, no duplicate keys, round-trip exact.
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    raw_lines = env_file.read_text(encoding="utf-8").splitlines()
    assert "# user comment" in raw_lines
    assert sum(1 for ln in raw_lines if ln.startswith(f"{k1}=")) == 1
    parsed = assistant_home.parse_secrets_env(env_file)
    assert parsed[k1] == "updated_dummy_2222"
    assert parsed[k2] == special_val

    # Git commit_turn must never stage or commit secrets.env.
    commit_res = home.commit_turn(reason="check-ignore")
    assert commit_res["committed"] is False

    # doctor_home reports config_perms["secrets.env"] secure at 0600 and insecure at 0644.
    doc_ok = portable.doctor_home(home_root=home_root)
    assert doc_ok["config_perms"]["secrets.env"]["secure_0600"] is True
    os.chmod(env_file, 0o644)
    doc_bad = portable.doctor_home(home_root=home_root)
    assert doc_bad["config_perms"]["secrets.env"]["secure_0600"] is False
    assert any("secrets.env" in iss for iss in doc_bad["issues"])
    os.chmod(env_file, 0o600)

    # load_secrets_env(override=False) does not clobber explicit env var; override=True replaces it.
    home.set_secret_env(k3, "from_file_dummy", inject_env=False)
    monkeypatch.setenv(k3, "explicit_env_dummy")
    monkeypatch.delenv(k1, raising=False)
    loaded = home.load_secrets_env(override=False)
    assert k1 in loaded["loaded"] and k2 in loaded["loaded"] and k3 in loaded["skipped"]
    assert os.environ[k3] == "explicit_env_dummy"
    assert os.environ[k2] == special_val
    assert "from_file_dummy" not in json.dumps(loaded)

    overridden = home.load_secrets_env(override=True)
    assert k3 in overridden["loaded"]
    assert os.environ[k3] == "from_file_dummy"

    # server.make_server(..., persistent=True) loads secrets.env without clobbering explicit env vars.
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(home_root))
    monkeypatch.delenv(k1, raising=False)
    monkeypatch.setenv(k3, "keep_explicit_server")
    httpd, _hub = server.make_server(tmp_path, 0, persistent=True)
    try:
        assert os.environ[k1] == "updated_dummy_2222"
        assert os.environ[k3] == "keep_explicit_server"
    finally:
        httpd.server_close()

    # daemon.serve loads secrets.env on startup too.
    monkeypatch.delenv(k1, raising=False)
    monkeypatch.setenv(k3, "keep_explicit_daemon")
    real_make_server = server.make_server

    def _stop_immediately(cwd: Path, port: int = 0, **kwargs: Any):
        assert os.environ[k1] == "updated_dummy_2222"
        assert os.environ[k3] == "keep_explicit_daemon"
        h, hb = real_make_server(cwd, 0, **kwargs)
        threading.Timer(0.1, h.shutdown).start()
        return h, hb

    monkeypatch.setattr(server, "make_server", _stop_immediately)
    assert daemon.serve(tmp_path, persistent=True, port=0, start_gateway=False) == 0


def test_env_secret_card_save_masks_response_injects_env_and_zero_log_leak(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("RAY_V021_NOTION_DEMO", raising=False)
    cstore = ChannelStore(tmp_path / "channels.json")
    cstore.allow_owner("feishu", "ou_owner_fake")
    sent_cards: list[dict[str, Any]] = []
    adapter = FeishuAdapter(
        {"app_id": "a", "app_secret": "s"},
        owner_checker=lambda uid: cstore.is_owner("feishu", uid),
        channel_store=cstore,
        home_root=tmp_path,
    )
    adapter._deliver_raw = lambda _cid, _mt, content, _rt: (sent_cards.append(content), f"om_{len(sent_cards)}")[1]

    fake_secret = "ntn_fake_masked_secret_9a2b"
    adapter.send_secret_card(
        chat_id="oc_dm",
        owner_open_id="ou_owner_fake",
        kind="env",
        target="RAY_V021_NOTION_DEMO",
        now=1000.0,
    )
    nonce = _extract_nonce(sent_cards[0])

    with caplog.at_level(logging.DEBUG):
        resp = adapter.handle_card_action_dict({
            "operator": {"open_id": "ou_owner_fake"},
            "context": {"open_chat_id": "oc_dm"},
            "action": {
                "value": {"ray_action": "secret_submit", "nonce": nonce},
                "form_value": {"key_name": "RAY_V021_NOTION_DEMO", "secret_value": fake_secret},
            },
        }, now=1001.0)

    assert resp["toast"]["type"] == "success"
    repl_card = resp["card"]["data"]
    repl_json = json.dumps(repl_card, ensure_ascii=False)
    assert any(
        t in repl_json
        for t in (
            "✅ 已安全保存环境变量：RAY_V021_NOTION_DEMO (ntn...9a2b)",
            "✅ Saved env secret: RAY_V021_NOTION_DEMO (ntn...9a2b)",
        )
    )
    assert fake_secret not in repl_json
    assert all(el["tag"] not in ("form", "input") for el in repl_card["body"]["elements"])
    assert os.environ["RAY_V021_NOTION_DEMO"] == fake_secret
    env_file = tmp_path / "secrets.env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert assistant_home.parse_secrets_env(env_file)["RAY_V021_NOTION_DEMO"] == fake_secret
    for rec in caplog.records:
        assert fake_secret not in rec.getMessage()


def test_notify_on_save_redacted_wakeup_vs_quiet_manual_secret_and_cli(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.delenv("RAY_V021_WAKE_TOKEN", raising=False)
    monkeypatch.delenv("RAY_V021_QUIET_TOKEN", raising=False)
    monkeypatch.delenv("RAY_V021_ALIAS_TOKEN", raising=False)
    monkeypatch.delenv("RAY_V021_API_QUIET", raising=False)

    order_events: list[str] = []
    srv = FakeChat([
        {"content": "CONT_REPLY_ENV_OK"},
        {"content": "CONT_REPLY_PROVIDER_OK"},
    ])
    httpd, hub, _local, feishu, _store, base, sent_cards, sent_msgs = _start_hub_with_feishu(tmp_path)
    orig_activate = hub.gateway._bg_apply_active_provider

    def _tracked_activate(name: str) -> None:
        time.sleep(0.05)
        order_events.append(f"activated:{name}")
        orig_activate(name)

    hub.gateway._bg_apply_active_provider = _tracked_activate
    feishu._on_provider_activate = _tracked_activate

    try:
        _write_hub_json(base, hub.token)
        hub.providers.add_profile("fake", protocol="openai-chat", api_base=srv.url, model="m-fake", activate=True)

        fake_env_secret = "ntn_fake_wakeup_secret_4e8f"
        fake_quiet_secret = "sk-fake-quiet-manual-7711"
        fake_alias_secret = "sk-fake-alias-manual-8822"
        fake_prov_secret = "sk-fake-prov-wake-3344"

        with caplog.at_level(logging.DEBUG):
            # 1. API /api/gateway/secret-card defaults to notify_on_save=True -> redacted wakeup!
            st, resp = _hub_req(
                base,
                hub.token,
                "/api/gateway/secret-card",
                {"kind": "env", "target": "RAY_V021_WAKE_TOKEN", "note": "Need token"},
            )
            assert st == 200 and resp["ok"] is True and resp["notify_on_save"] is True
            wake_nonce = _extract_nonce(sent_cards[-1][1])

            t0 = time.monotonic()
            cb_resp = feishu.handle_card_action_dict({
                "operator": {"open_id": "ou_owner_fake"},
                "context": {"open_chat_id": "oc_owner_dm"},
                "action": {
                    "value": {"ray_action": "secret_submit", "nonce": wake_nonce},
                    "form_value": {"key_name": "RAY_V021_WAKE_TOKEN", "secret_value": fake_env_secret},
                },
            })
            assert time.monotonic() - t0 < 1.0
            assert cb_resp["toast"]["type"] == "success"
            assert os.environ["RAY_V021_WAKE_TOKEN"] == fake_env_secret

            wait_until(lambda: any("CONT_REPLY_ENV_OK" in json.dumps(m) for m in sent_msgs), timeout=15.0)
            req_blob = json.dumps(srv.requests[0], ensure_ascii=False)
            assert "[secret-card-saved]" in req_blob
            assert "kind=env target=RAY_V021_WAKE_TOKEN" in req_blob
            assert "ntn...4e8f" in req_blob
            assert fake_env_secret not in req_blob

            # 2. Manual /secret env and /secret secret stay quiet (notify_on_save=False).
            calls_before = len(srv.requests)
            r_env = hub.gateway.handle_inbound(
                InboundMessage(
                    platform="feishu",
                    chat_id="oc_owner_dm",
                    sender_id="ou_owner_fake",
                    is_dm=True,
                    text="/secret env RAY_V021_QUIET_TOKEN",
                    message_id="om_sec_env_1",
                )
            )
            assert r_env["status"] == "command" and r_env["reply"] == ""
            q_nonce = _extract_nonce(sent_cards[-1][1])
            assert feishu._secret_nonces[q_nonce]["notify_on_save"] is False
            feishu.handle_card_action_dict({
                "operator": {"open_id": "ou_owner_fake"},
                "context": {"open_chat_id": "oc_owner_dm"},
                "action": {
                    "value": {"ray_action": "secret_submit", "nonce": q_nonce},
                    "form_value": {"key_name": "RAY_V021_QUIET_TOKEN", "secret_value": fake_quiet_secret},
                },
            })

            r_alias = hub.gateway.handle_inbound(
                InboundMessage(
                    platform="feishu",
                    chat_id="oc_owner_dm",
                    sender_id="ou_owner_fake",
                    is_dm=True,
                    text="/secret secret RAY_V021_ALIAS_TOKEN",
                    message_id="om_sec_alias_1",
                )
            )
            assert r_alias["status"] == "command" and r_alias["reply"] == ""
            a_nonce = _extract_nonce(sent_cards[-1][1])
            assert feishu._secret_nonces[a_nonce]["notify_on_save"] is False
            feishu.handle_card_action_dict({
                "operator": {"open_id": "ou_owner_fake"},
                "context": {"open_chat_id": "oc_owner_dm"},
                "action": {
                    "value": {"ray_action": "secret_submit", "nonce": a_nonce},
                    "form_value": {"key_name": "RAY_V021_ALIAS_TOKEN", "secret_value": fake_alias_secret},
                },
            })

            # 3. API notify_on_save=False and CLI --no-wakeup stay quiet.
            st2, resp2 = _hub_req(
                base,
                hub.token,
                "/api/gateway/secret-card",
                {"kind": "env", "target": "RAY_V021_API_QUIET", "notify_on_save": False},
            )
            assert st2 == 200 and resp2["notify_on_save"] is False

            assert cli.main([
                "gateway", "secret-card", "--kind", "env", "--target", "RAY_V021_CLI_QUIET",
                "--no-wakeup", "--json",
            ]) == 0
            cli_out = json.loads(capsys.readouterr().out)
            assert cli_out["ok"] is True and cli_out["notify_on_save"] is False

            # 4. Cancel on a notify_on_save=True card burns nonce and sends zero wakeup.
            st3, resp3 = _hub_req(
                base,
                hub.token,
                "/api/gateway/secret-card",
                {"kind": "env", "target": "RAY_V021_CANCELLED"},
            )
            assert st3 == 200 and resp3["notify_on_save"] is True
            c_nonce = _extract_nonce(sent_cards[-1][1])
            c_resp = feishu.handle_card_action_dict({
                "operator": {"open_id": "ou_owner_fake"},
                "context": {"open_chat_id": "oc_owner_dm"},
                "action": {"value": {"ray_action": "secret_cancel", "nonce": c_nonce}},
            })
            assert c_resp["toast"]["type"] == "info"
            assert c_nonce not in feishu._secret_nonces

            time.sleep(0.25)
            assert len(srv.requests) == calls_before

            # 5. Provider card with activate=True and notify_on_save=True activates before wakeup runs.
            def _record_before_wakeup(receipt: dict[str, Any]) -> None:
                order_events.append(f"wakeup:{receipt['target']}")
                hub.gateway._on_secret_card_saved(receipt)

            feishu._on_secret_saved = _record_before_wakeup
            st4, resp4 = _hub_req(
                base,
                hub.token,
                "/api/gateway/secret-card",
                {"kind": "provider", "target": "fake"},
            )
            assert st4 == 200 and resp4["notify_on_save"] is True
            p_nonce = _extract_nonce(sent_cards[-1][1])
            feishu.handle_card_action_dict({
                "operator": {"open_id": "ou_owner_fake"},
                "context": {"open_chat_id": "oc_owner_dm"},
                "action": {
                    "value": {"ray_action": "secret_submit", "nonce": p_nonce},
                    "form_value": {
                        "profile_name": "fake",
                        "base_url": srv.url,
                        "model": "m-fake",
                        "api_key": fake_prov_secret,
                        "activate": "true",
                    },
                },
            })
            wait_until(lambda: any("CONT_REPLY_PROVIDER_OK" in json.dumps(m) for m in sent_msgs), timeout=15.0)
            assert order_events == ["activated:fake", "wakeup:fake"]

        # Verify zero plaintext secret leakage in transcript, episodes.sqlite, sent messages, or logs.
        canon = hub.ensure_assistant_session()
        tx_text = (canon.dir / "transcript.json").read_text(encoding="utf-8")
        ep_text = _dump_sqlite_text(assistant_home.episodes_db_path())
        msgs_text = json.dumps(sent_msgs, ensure_ascii=False)
        for sec in (fake_env_secret, fake_quiet_secret, fake_alias_secret, fake_prov_secret):
            assert sec not in tx_text
            assert sec not in ep_text
            assert sec not in msgs_text
            for rec in caplog.records:
                assert sec not in rec.getMessage()
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_ray_v021_version_and_help_docs(tmp_path):
    httpd, hub, local, _feishu, _store, base, _cards, _msgs = _start_hub_with_feishu(tmp_path)
    try:
        st, hl = _hub_req(base, hub.token, "/api/health")
        assert st == 200 and hl["ray_version"] == "0.2.25" and hl["version"] == __version__

        h1 = local.submit({"text": "/help", "chat_id": "dm-h", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert "/secret [provider [name]|key <name>|channel <name>|env [VAR]]" in h1["outbox"][-1]["text"]

        h2 = local.submit({"text": "/help config", "chat_id": "dm-h", "sender_id": "owner-1"}, wait=True, timeout=10)
        hc = h2["outbox"][-1]["text"]
        assert "/secret env [VAR_NAME]" in hc and "secrets.env" in hc and "[secret-card-saved]" in hc
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert RAY_VERSION == "0.2.25"
    assert __version__ == "0.1.6"
    assert 'version = "0.2.25"' in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    doc = (REPO_ROOT / "docs" / "ray-assistant.md").read_text(encoding="utf-8")
    assert "secrets.env" in readme and "[secret-card-saved]" in readme
    assert "secrets.env" in doc and "notify_on_save" in doc and "load_secrets_env" in doc
