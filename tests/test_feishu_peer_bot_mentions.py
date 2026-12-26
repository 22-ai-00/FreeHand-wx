"""Tests for explicit peer-bot @mention support in Feishu group chats (with loop guards)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from freehand.gateway.adapters.feishu import FeishuAdapter, parse_feishu_event
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage


def _event(sender_type="app", sender_open_id="ou_peer", chat_type="group", mention_ray=True):
    now = 1_700_000_000.0
    msg = {
        "message_id": "om_peer_1",
        "chat_id": "oc_group",
        "chat_type": chat_type,
        "message_type": "text",
        "create_time": str(int(now * 1000)),
        "content": json.dumps({"text": "@_user_1 请审查这份文档"}),
    }
    if mention_ray:
        msg["mentions"] = [{"id": {"open_id": "ou_self"}, "name": "Ray"}]
    return {
        "event": {
            "sender": {"sender_type": sender_type, "sender_id": {"open_id": sender_open_id}},
            "message": msg,
        }
    }, now


def test_parse_feishu_event_peer_bot_allowlist_and_boundaries():
    ev, now = _event()
    # Disabled by default: app senders are still dropped.
    assert parse_feishu_event(ev, now=now, require_mention_in_groups=True, bot_open_id="ou_self") is None
    # Allowlisted peer bot @mention in group passes and is tagged is_bot=True.
    parsed = parse_feishu_event(
        ev,
        now=now,
        require_mention_in_groups=True,
        bot_open_id="ou_self",
        allow_peer_bot_mentions=True,
        peer_bot_open_ids=["ou_peer"],
    )
    assert parsed is not None
    assert parsed.is_bot is True and parsed.mentioned_bot is True and parsed.text == "请审查这份文档"

    # Non-allowlisted peer bot is still dropped.
    ev_other, _ = _event(sender_open_id="ou_other")
    assert parse_feishu_event(
        ev_other, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is None
    # Missing @mention dropped.
    ev_no_mention, _ = _event(mention_ray=False)
    assert parse_feishu_event(
        ev_no_mention, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is None
    # Bot DM dropped even when allowlisted.
    ev_dm, _ = _event(chat_type="p2p")
    assert parse_feishu_event(
        ev_dm, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is None
    # Self message dropped.
    ev_self, _ = _event(sender_open_id="ou_self")
    assert parse_feishu_event(
        ev_self, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_self", "ou_peer"],
    ) is None
    # Missing bot_open_id must fail closed for peer bots even when mentions exist (e.g. @another_user).
    ev_other_mention, _ = _event()
    ev_other_mention["event"]["message"]["mentions"] = [{"id": {"open_id": "ou_someone_else"}, "name": "Alice"}]
    assert parse_feishu_event(
        ev_other_mention, now=now, require_mention_in_groups=True, bot_open_id="",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is None
    assert parse_feishu_event(
        ev, now=now, require_mention_in_groups=True, bot_open_id="",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is None
    # sender_type="bot" follows the same allowlist + fail-closed gate as sender_type="app".
    ev_bot_type, _ = _event(sender_type="bot")
    assert parse_feishu_event(
        ev_bot_type, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
    ) is None
    assert parse_feishu_event(
        ev_bot_type, now=now, require_mention_in_groups=True, bot_open_id="ou_self",
        allow_peer_bot_mentions=True, peer_bot_open_ids=["ou_peer"],
    ) is not None


def test_sdk_message_handler_accepts_allowlisted_peer_bot_mention():
    received: list[InboundMessage] = []
    adapter = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    adapter._on_message = received.append
    sdk_msg = SimpleNamespace(
        sender=SimpleNamespace(open_id="ou_peer", sender_type="app", is_bot=True, display_name="暖树"),
        sender_type="app",
        conversation=SimpleNamespace(chat_id="oc_group", chat_type="group"),
        chat_id="oc_group",
        sender_id="ou_peer",
        message_id="om_peer_ws_1",
        chat_type="group",
        mentions=[SimpleNamespace(open_id="ou_self", is_bot=False)],
        mentioned_bot=True,
        body_text="@_user_1 请审查",
        content_text="@_user_1 请审查",
        raw={"chat_id": "oc_group"},
        resources=[],
        create_time=time.time() * 1000,
        sender_name="暖树",
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))
    assert len(received) == 1
    assert received[0].is_bot is True and received[0].mentioned_bot is True
    assert received[0].sender_name == "暖树"

    # Without allowlist, same peer bot message is ignored.
    received2: list[InboundMessage] = []
    adapter2 = FeishuAdapter({"app_id": "a", "app_secret": "s", "bot_open_id": "ou_self"}, channel=SimpleNamespace())
    adapter2._on_message = received2.append
    asyncio.run(adapter2._on_sdk_message(sdk_msg))
    assert received2 == []

    # Without a known bot_open_id / self_open_ids, peer-bot messages fail closed on WS path too.
    received3: list[InboundMessage] = []
    adapter3 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    adapter3._on_message = received3.append
    asyncio.run(adapter3._on_sdk_message(sdk_msg))
    assert received3 == []

    # When channel provides runtime bot_identity, WS path syncs bot_open_id and accepts the mention.
    received4: list[InboundMessage] = []
    adapter4 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(bot_identity=SimpleNamespace(open_id="ou_self", name="Ray")),
    )
    adapter4._on_message = received4.append
    asyncio.run(adapter4._on_sdk_message(sdk_msg))
    assert len(received4) == 1 and adapter4.bot_open_id == "ou_self"


def test_channel_store_authorizes_allowlisted_peer_bot_group_mention_only(tmp_path):
    store = ChannelStore(tmp_path / "channels.json")
    store.set_adapter_config("feishu", {"bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]})

    ok = store.authorize(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
        text="hi", mentioned_bot=True, is_bot=True,
    ))
    assert ok.allowed is True and ok.reason == "peer_bot_group_mention"

    # Unmentioned, unlisted, or DM bot messages are denied.
    assert store.authorize(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
        text="hi", mentioned_bot=False, is_bot=True,
    )).allowed is False
    assert store.authorize(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_other", is_dm=False,
        text="hi", mentioned_bot=True, is_bot=True,
    )).allowed is False
    dm = store.authorize(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=True,
        text="hi", mentioned_bot=True, is_bot=True,
    ))
    assert dm.allowed is False and dm.reason == "bot_dm_ignored" and dm.challenge_code is None

    # Self IDs (bot_open_id or self_open_ids) are never authorized as peer bots.
    store.set_adapter_config(
        "feishu",
        {
            "bot_open_id": "ou_self",
            "self_open_ids": ["ou_self_alias"],
            "peer_bot_open_ids": ["ou_self_alias", "ou_peer"],
        },
    )
    assert store.authorize(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_self_alias", is_dm=False,
        text="hi", mentioned_bot=True, is_bot=True,
    )).allowed is False


def test_manager_peer_bot_loop_guard_blocks_fourth_turn_and_slash_commands(tmp_path):
    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "ou_owner")
    store.set_adapter_config("feishu", {"bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]})
    gw = GatewayManager(hub=SimpleNamespace(), store=store, adapters={})
    gw.resolve_controller = lambda msg, create=True: None  # stop after guard/auth (returns unbound)

    def peer_msg(text="检查下这份报告"):
        return InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text=text, mentioned_bot=True, is_bot=True, sender_name="暖树",
        )

    # 3 peer-bot turns pass the guard (reach unbound because controller is None).
    for _ in range(3):
        res = gw.handle_inbound(peer_msg())
        assert res["status"] == "unbound"
    # 4th within 10 min is blocked by loop guard.
    blocked = gw.handle_inbound(peer_msg())
    assert blocked["status"] == "ignored" and blocked["reason"] == "peer_bot_loop_guard"
    # A human message resets the counter.
    gw.handle_inbound(InboundMessage(platform="feishu", chat_id="oc_g", sender_id="ou_owner", is_dm=False, text="ok"))
    res_after_human = gw.handle_inbound(peer_msg())
    assert res_after_human["status"] == "unbound"
    # Slash commands from peer bots are always ignored.
    cmd = gw.handle_inbound(peer_msg("/stop"))
    assert cmd["status"] == "ignored" and cmd["reason"] == "peer_bot_command_ignored"
    # Framing includes clear peer-bot provenance.
    framed = gw._frame_inbound_text(peer_msg(), "请审查")
    assert "[Peer bot @mention | 暖树]" in framed


def test_feishu_channel_kwargs_enable_bot_loop_guard_when_sdk_supports_it():
    class _Sdk:
        @staticmethod
        def PolicyConfig(**kwargs):
            return ("policy", kwargs)

        @staticmethod
        def BotLoopGuardConfig(**kwargs):
            return ("guard", kwargs)

        @staticmethod
        def SafetyConfig(**kwargs):
            return ("safety", kwargs)

        @staticmethod
        def TextBatchConfig(**kwargs):
            return ("text_batch", kwargs)

        @staticmethod
        def ChatQueueConfig(**kwargs):
            return ("chat_queue", kwargs)

        @staticmethod
        def InboundConfig(**kwargs):
            return ("inbound", kwargs)

    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, channel=SimpleNamespace())
    kwargs = adapter._build_channel_kwargs(_Sdk)
    assert kwargs["policy"][0] == "policy"
    guard = kwargs["policy"][1].get("bot_loop_guard")
    assert guard is not None and guard[1]["on_trip"] == "reject" and guard[1]["max_bot_mentions"] == 3

    class _LegacySdk(_Sdk):
        BotLoopGuardConfig = None
    kwargs2 = adapter._build_channel_kwargs(_LegacySdk)
    assert "bot_loop_guard" not in kwargs2["policy"][1]
