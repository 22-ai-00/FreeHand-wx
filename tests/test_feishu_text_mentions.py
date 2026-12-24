"""Tests for opt-in Feishu standard text delivery, <at> mentions, thread replies, and self-mention loop guards."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from freehand import cli, server
from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    build_feishu_mention_text,
    format_feishu_at_tag,
    is_valid_feishu_mention_id,
    parse_feishu_mention_spec,
    sanitize_feishu_at_name,
)
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import Attachment, OutboundMessage


def test_feishu_mention_helpers_validation_sanitization_and_loop_guard():
    assert is_valid_feishu_mention_id("ou_abc123") is True
    assert is_valid_feishu_mention_id("on_union_9") is True
    assert is_valid_feishu_mention_id("all") is True
    assert is_valid_feishu_mention_id("cli_app123") is False
    assert is_valid_feishu_mention_id('ou_bad"><at') is False
    assert is_valid_feishu_mention_id("") is False

    # Strips markup/quotes/newlines rather than HTML-encoding (Feishu renders <at> body literally).
    assert sanitize_feishu_at_name('Bot <"Evil">\nName') == "Bot EvilName"

    assert parse_feishu_mention_spec("ou_peer1:Peer Bot") == ("ou_peer1", "Peer Bot")
    assert parse_feishu_mention_spec("ou_peer1") == ("ou_peer1", "ou_peer1")
    assert parse_feishu_mention_spec("all") == ("all", "All")
    assert parse_feishu_mention_spec(("ou_peer2", "Bot<2>")) == ("ou_peer2", "Bot2")
    assert parse_feishu_mention_spec({"open_id": "ou_peer3", "display_name": "Bot 3"}) == ("ou_peer3", "Bot 3")
    with pytest.raises(ValueError, match="Invalid Feishu mention user_id"):
        parse_feishu_mention_spec("cli_not_an_open_id:App")
    with pytest.raises(ValueError, match="Unsupported Feishu mention"):
        parse_feishu_mention_spec(12345)

    assert format_feishu_at_tag("ou_peer1", 'Peer "Bot"') == '<at user_id="ou_peer1">Peer Bot</at>'

    # Prepends mentions and deduplicates against both explicit repeats and inline <at> tags.
    text, mentions = build_feishu_mention_text(
        'Please check with <at user_id="ou_inline">InlineBot</at>.',
        ["ou_peer1:PeerBot", "ou_inline:DupInline", "ou_peer1:DupPeer"],
        self_open_ids=["ou_self"],
    )
    assert text == (
        '<at user_id="ou_peer1">PeerBot</at> '
        'Please check with <at user_id="ou_inline">InlineBot</at>.'
    )
    assert [m["open_id"] for m in mentions] == ["ou_inline", "ou_peer1"]

    # Self-mention loop guard blocks both explicit mentions and inline <at> tags by default.
    with pytest.raises(ValueError, match="self-mention"):
        build_feishu_mention_text("hi", ["ou_self:Ray"], self_open_ids=["ou_self"])
    with pytest.raises(ValueError, match="self-mention"):
        build_feishu_mention_text('<at user_id="ou_self">Ray</at> hi', [], self_open_ids=["ou_self"])
    with pytest.raises(ValueError, match="self-mention"):
        build_feishu_mention_text("<AT  user_id = 'ou_self' >Ray</AT> hi", [], self_open_ids=["ou_self"])

    # Explicit opt-in override allows self-mention when intentionally requested.
    allowed_text, allowed_mentions = build_feishu_mention_text(
        "self ping",
        ["ou_self:Ray"],
        self_open_ids=["ou_self"],
        allow_self_mention=True,
    )
    assert allowed_text == '<at user_id="ou_self">Ray</at> self ping'
    assert allowed_mentions == [{"open_id": "ou_self", "name": "Ray"}]


def test_feishu_adapter_opt_in_text_mentions_thread_reply_and_self_guard():
    calls: list[tuple[str, dict, dict]] = []

    class _FakeChannel:
        async def send(self, to, payload, opts=None):
            calls.append((to, dict(payload), dict(opts or {})))
            return SimpleNamespace(success=True, message_id=f"om_sent_{len(calls)}", error=None, raw={"code": 0})

        async def upload_media(self, source, *, kind, file_name=""):
            return "img_k1"

    adapter = FeishuAdapter(
        {
            "app_id": "cli_test",
            "app_secret": "sec_test",
            "bot_open_id": "ou_self_primary",
            "self_open_ids": ["ou_self_alt"],
        },
        channel=_FakeChannel(),
    )
    try:
        # 1. Default Markdown delivery still upgrades to interactive Card (zero regression).
        mid_card = adapter.send(OutboundMessage(chat_id="oc_grp", text="**bold** `code`"))
        assert mid_card == "om_sent_1"
        assert "card" in calls[-1][1] and "text" not in calls[-1][1]

        # 2. Opt-in as_text / msg_type="text" forces standard text even with Markdown formatting.
        mid_txt = adapter.send(
            OutboundMessage(
                chat_id="oc_grp",
                text="**bold** `code`\n- item 1",
                metadata={"msg_type": "text"},
            )
        )
        assert mid_txt == "om_sent_2"
        assert calls[-1][1] == {"text": "**bold** `code`\n- item 1"}
        assert calls[-1][2] == {"receive_id_type": "chat_id"}

        # 3. Mentions automatically force standard text, prepend <at>, and pass reply_in_thread.
        mid_mention = adapter.send(
            OutboundMessage(
                chat_id="oc_grp",
                text="Please verify **checkpoint**.",
                reply_to="om_parent",
                metadata={
                    "mentions": ["ou_peer:PeerBot"],
                    "reply_in_thread": True,
                },
            )
        )
        assert mid_mention == "om_sent_3"
        assert calls[-1][1] == {"text": '<at user_id="ou_peer">PeerBot</at> Please verify **checkpoint**.'}
        assert calls[-1][2] == {"reply_to": "om_parent", "reply_in_thread": True}

        # 4. Self-mention loop guard blocks both bot_open_id and configured self_open_ids without sending.
        before = len(calls)
        with pytest.raises(ValueError, match="self-mention"):
            adapter.send(
                OutboundMessage(
                    chat_id="oc_grp",
                    text="loop",
                    metadata={"mentions": ["ou_self_primary:Self"]},
                )
            )
        with pytest.raises(ValueError, match="self-mention"):
            adapter.send(
                OutboundMessage(
                    chat_id="oc_grp",
                    text='ping <at user_id="ou_self_alt">SelfAlt</at>',
                    metadata={"as_text": True},
                )
            )
        assert len(calls) == before

        # Dynamic identity synced via _sync_bot_identity_obj is also guarded.
        adapter._sync_bot_identity_obj(SimpleNamespace(open_id="ou_synced_bot", name="Ray"))
        with pytest.raises(ValueError, match="self-mention"):
            adapter.send(
                OutboundMessage(
                    chat_id="oc_grp",
                    text="loop",
                    metadata={"mentions": ["ou_synced_bot:Ray"]},
                )
            )
        assert len(calls) == before

        # 5. Multi-chunk reply_in_thread keeps EVERY chunk (and attachments) in-thread,
        #    while mentions appear only on chunk 0.
        adapter.max_message_chars = 70
        calls.clear()
        long_body = ("Line with `markdown` content. " * 6).strip()
        mid_multi = adapter.send(
            OutboundMessage(
                chat_id="oc_grp",
                text=long_body,
                reply_to="om_root",
                attachments=[Attachment(kind="image", name="shot.png", mime="image/png", data=b"\x89PNG")],
                metadata={
                    "mentions": ["ou_peer:PeerBot"],
                    "reply_in_thread": True,
                },
            )
        )
        assert mid_multi is not None
        text_calls = [c for c in calls if "text" in c[1]]
        img_calls = [c for c in calls if "image" in c[1]]
        assert len(text_calls) >= 2
        assert '<at user_id="ou_peer">PeerBot</at>' in text_calls[0][1]["text"]
        assert all('<at user_id="ou_peer">' not in c[1]["text"] for c in text_calls[1:])
        assert all(c[2] == {"reply_to": "om_root", "reply_in_thread": True} for c in text_calls)
        assert len(img_calls) == 1
        assert img_calls[0][2] == {"reply_to": "om_root", "reply_in_thread": True}

        # 6. Reply without chat_id sets reply_target_gone="fail" so SDK won't fall back to create("").
        calls.clear()
        adapter.max_message_chars = 3800
        mid_reply_only = adapter.send(
            OutboundMessage(
                chat_id="",
                text="Reply without chat_id",
                reply_to="om_only",
                metadata={"as_text": True, "reply_in_thread": False},
            )
        )
        assert mid_reply_only == "om_sent_1"
        assert calls[0][0] == ""
        assert calls[0][2] == {
            "reply_to": "om_only",
            "reply_in_thread": False,
            "reply_target_gone": "fail",
        }
    finally:
        adapter.stop()


def test_gateway_manager_notify_owner_feishu_text_mentions_and_guards(tmp_path):
    calls: list[tuple[str, dict, dict]] = []

    class _FakeChannel:
        async def send(self, to, payload, opts=None):
            calls.append((to, dict(payload), dict(opts or {})))
            return SimpleNamespace(success=True, message_id=f"om_{len(calls)}", error=None, raw={"code": 0})

    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "ou_owner")
    store.record_owner_dm("feishu", "oc_owner_dm", user_id="ou_owner")
    feishu = FeishuAdapter(
        {"app_id": "cli_test", "app_secret": "sec_test", "bot_open_id": "ou_self"},
        channel=_FakeChannel(),
    )
    gw = GatewayManager(SimpleNamespace(), store=store, adapters={"feishu": feishu})
    try:
        # Multi-chunk proactive notify with mentions (without explicit as_text=True):
        # all chunks stay plain text & in-thread; mentions only on chunk 0.
        feishu.max_message_chars = 75
        res = gw.notify_owner(
            "Check `a` and `b` carefully. " * 5,
            platform="feishu",
            chat_id="oc_group",
            reply_to="om_thread_root",
            reply_in_thread=True,
            mentions=["ou_peer:PeerBot"],
        )
        assert res["delivered"] is True
        assert res["platform"] == "feishu"
        assert res["reply_to"] == "om_thread_root"
        assert res["reply_in_thread"] is True
        assert len(calls) >= 2
        assert all("text" in c[1] for c in calls)
        assert all(c[2] == {"reply_to": "om_thread_root", "reply_in_thread": True} for c in calls)
        assert '<at user_id="ou_peer">PeerBot</at>' in calls[0][1]["text"]
        assert all('<at user_id="ou_peer">' not in c[1]["text"] for c in calls[1:])

        # Explicit platform + reply_to works even without chat_id.
        calls.clear()
        feishu.max_message_chars = 3800
        res_reply = gw.notify_owner(
            "Ack in thread.",
            platform="feishu",
            reply_to="om_target",
            reply_in_thread=True,
            mentions=["ou_peer:PeerBot"],
        )
        assert res_reply["delivered"] is True
        assert res_reply["chat_id"] == ""
        assert calls[0][2]["reply_to"] == "om_target"
        assert calls[0][2]["reply_in_thread"] is True
        assert calls[0][2]["reply_target_gone"] == "fail"

        # Pre-validation fails closed BEFORE sending chunk 0 even if self-mention appears late in a long message.
        calls.clear()
        feishu.max_message_chars = 60
        bad = gw.notify_owner(
            ("Safe intro text. " * 5) + '<at user_id="ou_self">Ray</at>',
            platform="feishu",
            chat_id="oc_group",
            as_text=True,
        )
        assert bad["delivered"] is False
        assert bad["error_code"] == "invalid_request"
        assert "self-mention" in bad["error"]
        assert calls == []

        # Guard invalid combinations.
        bad_all = gw.notify_owner("hi", channel="all", mentions=["ou_peer:PeerBot"])
        assert bad_all["delivered"] is False and bad_all["error_code"] == "invalid_request"
        bad_thread = gw.notify_owner("hi", platform="feishu", reply_in_thread=True)
        assert bad_thread["delivered"] is False and bad_thread["error_code"] == "invalid_request"
        bad_auto_reply = gw.notify_owner("hi", channel="auto", reply_to="om_1")
        assert bad_auto_reply["delivered"] is False and bad_auto_reply["error_code"] == "invalid_request"
    finally:
        feishu.stop()


def test_server_and_cli_notify_feishu_text_mentions_end_to_end(tmp_path, monkeypatch, capsys):
    calls: list[tuple[str, dict, dict]] = []

    class _FakeChannel:
        async def send(self, to, payload, opts=None):
            calls.append((to, dict(payload), dict(opts or {})))
            return SimpleNamespace(success=True, message_id=f"om_api_{len(calls)}", error=None, raw={"code": 0})

    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "fh"))
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(tmp_path / "ah"))
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    store = ChannelStore(tmp_path / "ah" / "channels.json")
    store.allow_owner("feishu", "ou_owner")
    store.record_owner_dm("feishu", "oc_dm", user_id="ou_owner")
    feishu = FeishuAdapter(
        {"app_id": "cli_test", "app_secret": "sec_test", "bot_open_id": "ou_self"},
        channel=_FakeChannel(),
    )
    gw = GatewayManager(hub, store=store, adapters={"feishu": feishu})
    hub.gateway = gw

    from freehand.attach import HubClient

    monkeypatch.setattr("freehand.attach.discover_hub", lambda: HubClient(f"http://127.0.0.1:{port}", hub.token))

    try:
        # 1. CLI --in-thread without --reply-to fails fast with exit code 2.
        rc_bad = cli.main(["notify", "hello", "--platform", "feishu", "--in-thread"])
        assert rc_bad == 2
        assert "--in-thread requires --reply-to" in capsys.readouterr().err

        # 2. CLI --at + --reply-to + --in-thread delivers standard text with <at> tags end-to-end.
        rc_ok = cli.main([
            "notify",
            "Please review **item**.",
            "--platform", "feishu",
            "--reply-to", "om_orig",
            "--in-thread",
            "--at", "ou_bot1:Bot One,ou_bot2:Bot Two",
            "--json",
        ])
        assert rc_ok == 0
        out = json.loads(capsys.readouterr().out)
        assert out["delivered"] is True
        assert out["platform"] == "feishu"
        assert out["reply_to"] == "om_orig"
        assert out["reply_in_thread"] is True
        assert len(calls) == 1
        assert calls[0][1] == {
            "text": '<at user_id="ou_bot1">Bot One</at> <at user_id="ou_bot2">Bot Two</at> Please review **item**.'
        }
        assert calls[0][2] == {
            "reply_to": "om_orig",
            "reply_in_thread": True,
            "reply_target_gone": "fail",
        }

        # 3. Self-mention via CLI returns non-zero (HTTP 400 invalid_request) and does not send.
        before = len(calls)
        rc_self = cli.main([
            "notify",
            "ping self",
            "--platform", "feishu",
            "--chat", "oc_grp",
            "--at", "ou_self:Ray",
            "--json",
        ])
        assert rc_self == 1
        err_payload = json.loads(capsys.readouterr().err)
        assert err_payload["delivered"] is False
        assert "self-mention" in err_payload["error"]
        assert len(calls) == before

        # 4. Existing --mention flag (queue single-surface pending note) stays completely untouched.
        rc_note = cli.main(["notify", "Low-urgency note", "--mention", "--json"])
        assert rc_note == 0
        note_out = json.loads(capsys.readouterr().out)
        assert note_out["queued"] is True
        assert note_out["mention"]["text"] == "Low-urgency note"
    finally:
        feishu.stop()
        httpd.shutdown()
        httpd.server_close()


def test_gateway_manager_notify_owner_auto_reply_and_mentions_guards(tmp_path):
    feishu_calls: list[tuple[str, dict, dict]] = []

    class _FakeChannel:
        async def send(self, to, payload, opts=None):
            feishu_calls.append((to, dict(payload), dict(opts or {})))
            return SimpleNamespace(success=True, message_id=f"om_{len(feishu_calls)}", error=None, raw={"code": 0})

    class _StubTelegramAdapter:
        platform = "telegram"
        max_message_chars = 4000

        def __init__(self) -> None:
            self.sent: list[OutboundMessage] = []

        def send(self, message: OutboundMessage) -> str:
            self.sent.append(message)
            return f"tg_{len(self.sent)}"

        def status(self) -> dict[str, str]:
            return {"platform": self.platform, "state": "connected"}

    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "ou_owner")
    store.allow_owner("telegram", "tg_owner")
    store.record_owner_dm("feishu", "oc_owner_dm", user_id="ou_owner")
    store.record_owner_dm("telegram", "tg_owner_dm", user_id="tg_owner")

    telegram = _StubTelegramAdapter()
    feishu = FeishuAdapter(
        {"app_id": "cli_test", "app_secret": "sec_test", "bot_open_id": "ou_self"},
        channel=_FakeChannel(),
    )
    gw = GatewayManager(SimpleNamespace(), store=store, adapters={"telegram": telegram, "feishu": feishu})
    try:
        # Ensure Telegram is primary and ranked ahead of Feishu.
        assert [c[0] for c in gw._owner_dm_candidates()] == ["telegram", "feishu"]

        # auto + reply_to + chat_id (no explicit platform) fails closed with zero sends.
        bad_reply = gw.notify_owner("hi", channel="auto", reply_to="om_123", chat_id="oc_456")
        assert bad_reply["delivered"] is False
        assert bad_reply["error_code"] == "invalid_request"
        assert telegram.sent == []
        assert feishu_calls == []

        # auto + mentions + chat_id (no explicit platform) fails closed with zero sends.
        bad_mentions_chat = gw.notify_owner(
            "hi",
            channel="auto",
            mentions=["ou_peer:PeerBot"],
            chat_id="oc_456",
        )
        assert bad_mentions_chat["delivered"] is False
        assert bad_mentions_chat["error_code"] == "invalid_request"
        assert bad_mentions_chat["chat_id"] == "oc_456"
        assert telegram.sent == []
        assert feishu_calls == []

        # auto + mentions skips Telegram even when Telegram is primary, delivering via Feishu with mention intact.
        ok_mentions = gw.notify_owner("Ping peer", channel="auto", mentions=["ou_peer:PeerBot"])
        assert ok_mentions["delivered"] is True
        assert ok_mentions["platform"] == "feishu"
        assert ok_mentions["chat_id"] == "oc_owner_dm"
        assert telegram.sent == []
        assert len(feishu_calls) == 1
        assert feishu_calls[0][1]["text"] == '<at user_id="ou_peer">PeerBot</at> Ping peer'

        # auto + mentions with only a non-Feishu owner DM paired fails closed with zero sends.
        tg_store = ChannelStore(tmp_path / "tg_only_channels.json")
        tg_store.allow_owner("telegram", "tg_owner")
        tg_store.record_owner_dm("telegram", "tg_owner_dm", user_id="tg_owner")
        tg_only = _StubTelegramAdapter()
        gw_tg_only = GatewayManager(SimpleNamespace(), store=tg_store, adapters={"telegram": tg_only})
        bad_no_feishu = gw_tg_only.notify_owner("Ping peer", channel="auto", mentions=["ou_peer:PeerBot"])
        assert bad_no_feishu["delivered"] is False
        assert bad_no_feishu["error_code"] == "invalid_request"
        assert bad_no_feishu["attempts"] == []
        assert tg_only.sent == []
    finally:
        feishu.stop()
