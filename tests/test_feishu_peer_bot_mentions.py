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
        sender=SimpleNamespace(open_id="ou_peer", sender_type="app", is_bot=True, display_name="PeerBot"),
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
        sender_name="PeerBot",
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))
    assert len(received) == 1
    assert received[0].is_bot is True and received[0].mentioned_bot is True
    assert received[0].sender_name == "PeerBot"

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
            text=text, mentioned_bot=True, is_bot=True, sender_name="PeerBot",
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
    assert "[Peer bot @mention | PeerBot]" in framed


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


def test_real_lark_channel_sdk_delivers_peer_bot_and_trips_loop_guard():
    import lark_channel
    from lark_channel.channel.safety.pipeline import SafetyPipeline

    adapter = FeishuAdapter(
        {"app_id": "cli_test_app", "app_secret": "sec_test_val", "peer_bot_open_ids": ["ou_peer"]},
    )
    kwargs = adapter._build_channel_kwargs(lark_channel)
    policy = kwargs["policy"]
    assert isinstance(policy, lark_channel.PolicyConfig)
    assert isinstance(policy.bot_loop_guard, lark_channel.BotLoopGuardConfig)
    assert policy.bot_loop_guard.enabled is True
    assert policy.bot_loop_guard.max_bot_mentions == 3
    assert policy.bot_loop_guard.window_ms == 10 * 60 * 1000
    assert policy.bot_loop_guard.scope == "chat"
    assert policy.bot_loop_guard.on_trip == "reject"
    assert isinstance(kwargs["inbound"], lark_channel.InboundConfig)
    assert kwargs["inbound"].drop_self_sent is True

    ch = lark_channel.FeishuChannel(**kwargs)
    assert isinstance(ch, lark_channel.FeishuChannel)

    received: list[InboundMessage] = []
    rejected: list[tuple[str, str]] = []
    adapter._channel = ch
    adapter._on_message = received.append

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        sp = SafetyPipeline(
            loop=loop,
            on_message=adapter._on_sdk_message,
            on_reject=lambda ev: rejected.append((ev.message_id, ev.reason)),
            policy=policy,
            batch_config=kwargs["safety"].text_batch,
            queue_config=kwargs["safety"].chat_queue,
            stale_window_ms=kwargs["safety"].stale_message_window_ms,
            drop_self_sent=kwargs["inbound"].drop_self_sent,
        )
        ch._pipeline.set_bot_open_id("ou_self")
        sp.set_bot_open_id("ou_self")
        ch._bot_identity = lark_channel.BotIdentity(open_id="ou_self", name="Ray")
        now_ms = int(time.time() * 1000)
        for i in range(1, 5):
            inbound = await ch._pipeline.process(
                event_id=f"ev_peer_{i}",
                message_event={
                    "message_id": f"om_peer_sdk_{i}",
                    "chat_id": "oc_g",
                    "chat_type": "group",
                    "message_type": "text",
                    "create_time": str(now_ms + i * 1000),
                    "content": json.dumps({"text": "@_user_1 hello"}),
                    "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_self"}, "name": "Ray"}],
                },
                sender={"sender_type": "app", "sender_id": {"open_id": "ou_peer"}},
            )
            assert inbound is not None and inbound.sender.is_bot is True
            await sp.push_message(inbound)

    asyncio.run(_run())
    # lark_channel LoopGuard appends before checking >= max_bot_mentions, so 2 pass and #3/#4 trip bot_loop.
    assert [m.message_id for m in received] == ["om_peer_sdk_1", "om_peer_sdk_2"]
    assert all(m.is_bot is True and m.mentioned_bot is True for m in received)
    assert rejected == [("om_peer_sdk_3", "bot_loop"), ("om_peer_sdk_4", "bot_loop")]


def test_sdk_message_self_open_ids_and_fail_closed_boundaries():
    def _make_msg(*, mentions, mentioned_bot, sender=None, sender_id="ou_peer"):
        return SimpleNamespace(
            sender=sender or SimpleNamespace(
                open_id="ou_peer", user_id="", sender_type="app", is_bot=True, display_name="PeerBot",
            ),
            sender_type="app",
            conversation=SimpleNamespace(chat_id="oc_group", chat_type="group"),
            chat_id="oc_group",
            sender_id=sender_id,
            message_id="om_peer_edge",
            chat_type="group",
            mentions=mentions,
            mentioned_bot=mentioned_bot,
            body_text="@_user_1 check",
            content_text="@_user_1 check",
            raw={"chat_id": "oc_group"},
            resources=[],
            create_time=time.time() * 1000,
            sender_name="PeerBot",
        )

    # 1. bot_open_id empty + self_open_ids set + mention matches alias + mentioned_bot=False -> accepted.
    got1: list[InboundMessage] = []
    ad1 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "self_open_ids": ["ou_self_alias"], "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    ad1._on_message = got1.append
    asyncio.run(ad1._on_sdk_message(
        _make_msg(mentions=[SimpleNamespace(open_id="ou_self_alias", is_bot=True)], mentioned_bot=False)
    ))
    assert len(got1) == 1 and got1[0].is_bot is True and got1[0].mentioned_bot is True

    # 2. bot_open_id empty + self_open_ids set + mention targets someone else + mentioned_bot=True -> rejected.
    got2: list[InboundMessage] = []
    ad2 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "self_open_ids": ["ou_self_alias"], "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    ad2._on_message = got2.append
    asyncio.run(ad2._on_sdk_message(
        _make_msg(mentions=[SimpleNamespace(open_id="ou_other", is_bot=False)], mentioned_bot=True)
    ))
    assert got2 == []

    # 3. bot_open_id set + empty mentions + mentioned_bot=True -> rejected (fail closed).
    got3: list[InboundMessage] = []
    ad3 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    ad3._on_message = got3.append
    asyncio.run(ad3._on_sdk_message(_make_msg(mentions=[], mentioned_bot=True)))
    assert got3 == []

    # 4. Bot sender with empty open_id and only user_id fallback -> rejected.
    got4: list[InboundMessage] = []
    ad4 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
    )
    ad4._on_message = got4.append
    asyncio.run(ad4._on_sdk_message(
        _make_msg(
            mentions=[SimpleNamespace(open_id="ou_self", is_bot=True)],
            mentioned_bot=True,
            sender=SimpleNamespace(open_id="", user_id="ou_peer", sender_type="app", is_bot=True),
            sender_id="",
        )
    ))
    assert got4 == []

    # 5. Runtime _sync_bot_identity_obj strips newly resolved self open_id from peer_bot_open_ids.
    got5: list[InboundMessage] = []
    ad5 = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "peer_bot_open_ids": ["ou_self", "ou_peer"]},
        channel=SimpleNamespace(),
    )
    ad5._on_message = got5.append
    ad5._sync_bot_identity_obj(SimpleNamespace(open_id="ou_self", name="Ray"))
    assert "ou_self" not in ad5.peer_bot_open_ids and "ou_peer" in ad5.peer_bot_open_ids
    asyncio.run(ad5._on_sdk_message(
        _make_msg(
            mentions=[SimpleNamespace(open_id="ou_self", is_bot=True)],
            mentioned_bot=True,
            sender=SimpleNamespace(open_id="ou_self", sender_type="app", is_bot=True),
            sender_id="ou_self",
        )
    ))
    assert got5 == []


def test_manager_peer_bot_auth_quiet_coalescing_triage_and_card_actions(tmp_path, monkeypatch):
    import threading
    from freehand.assistant import home as assistant_home
    from freehand.gateway.manager import _DeliveryStream
    from freehand.gateway.types import OutboundMessage
    from repl_driver import wait_until

    class _FakeAdapter:
        platform = "feishu"
        max_message_chars = 3800
        supports_edit = True
        supports_live_turn_card = False
        thinking_emoji = "Typing"

        def __init__(self) -> None:
            self.sent: list[OutboundMessage] = []
            self._seq = 0

        def start(self, _on_message) -> None:
            return None

        def stop(self) -> None:
            return None

        def send(self, msg: OutboundMessage) -> str:
            self._seq += 1
            self.sent.append(msg)
            return f"out-{self._seq}"

        def edit(self, _chat_id: str, _msg_id: str, _text: str) -> bool:
            return True

        def delete(self, _chat_id: str, _msg_id: str) -> bool:
            return True

        def react(self, _chat_id: str, _msg_id: str, _emoji: str) -> bool:
            return True

        def last_reaction_id(self, msg_id: str, _emoji: str = "") -> str:
            return f"rid-{msg_id}"

        def unreact(self, _chat_id: str, _msg_id: str, _emoji: str = "", _rid: str = "") -> bool:
            return True

        def status(self) -> dict[str, str]:
            return {"platform": "feishu", "state": "connected"}

    class _FakeController:
        def __init__(self, sdir, *, busy: bool = False) -> None:
            self.dir = sdir
            self.dir.mkdir(parents=True, exist_ok=True)
            self.lock = threading.RLock()
            self.listeners: list = []
            self.busy = busy
            self.retry = None
            self.asked_at = time.time() - 15.0
            self.active_turn_text = "Investigating CI flake"
            self.active_tool_count = 2
            self.active_recent_steps = ["pytest -q"]
            self.agent = SimpleNamespace(cfg={"provider": "openai-chat", "model": "mock"})
            self.sent_calls: list[dict] = []
            self.side_exchanges: list[tuple[str, str, str]] = []
            self.send_outcome = "queued" if busy else "started"
            self.interrupted = False

        def send(self, text, images=None, mode="steer", *, source="", origin=None):
            with self.lock:
                self.sent_calls.append({"text": text, "mode": mode, "source": source})
            return self.send_outcome

        def record_side_exchange(self, user_text: str, reply_text: str, *, source: str = "") -> None:
            with self.lock:
                self.side_exchanges.append((user_text, reply_text, source))

        def interrupt(self) -> None:
            self.interrupted = True

    class _FakeHub:
        def __init__(self, ctrl) -> None:
            self.controllers = {ctrl.dir.name: ctrl}
            self._ctrl = ctrl

        def ensure_assistant_session(self):
            return self._ctrl

        def controller(self, _sid: str):
            return self._ctrl

        def expand(self, _ctrl, text: str) -> str:
            return text

    # 1. Unauthorized non-owner human cannot reset _peer_bot_turns.
    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "ou_owner")
    store.set_adapter_config("feishu", {"bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]})
    store.bind_chat("feishu", "oc_g", "canonical")
    ctrl = _FakeController(tmp_path / "sess_guard", busy=False)
    gw_guard = GatewayManager(_FakeHub(ctrl), store=store, adapters={})
    for i in range(3):
        res = gw_guard.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text=f"m{i}", mentioned_bot=True, is_bot=True, sender_name="PeerBot",
        ))
        assert res["status"] == "started"
    denied = gw_guard.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_stranger", is_dm=False, text="reset me",
    ))
    assert denied["status"] == "denied"
    blocked = gw_guard.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
        text="m3", mentioned_bot=True, is_bot=True, sender_name="PeerBot",
    ))
    assert blocked["status"] == "ignored" and blocked["reason"] == "peer_bot_loop_guard"

    # 2. Peer bot message with quiet phrase must not toggle owner quiet mode.
    quiet_calls: list[tuple] = []
    monkeypatch.setattr(assistant_home, "set_quiet_mode", lambda *a, **kw: quiet_calls.append((a, kw)))
    gw_guard.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_owner", is_dm=False, text="reset",
    ))
    quiet_res = gw_guard.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
        text="不要推送 quiet down", mentioned_bot=True, is_bot=True, sender_name="PeerBot",
    ))
    assert quiet_res["status"] == "started" and quiet_calls == []

    # 3. Idle burst coalescing isolates peer bots from pending human bursts.
    ctrl_c = _FakeController(tmp_path / "sess_coalesce", busy=False)
    ad_c = _FakeAdapter()
    gw_c = GatewayManager(_FakeHub(ctrl_c), store=store, adapters={"feishu": ad_c}, debounce_s=0.15)
    try:
        r_h = gw_c.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_owner", is_dm=False, text="human part 1",
        ))
        assert r_h["status"] == "coalescing"
        r_b = gw_c.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="bot note", mentioned_bot=True, is_bot=True, sender_name="PeerBot",
        ))
        assert r_b["status"] == "started"
        assert len(ctrl_c.sent_calls) == 1
        assert "[Peer bot @mention | PeerBot]" in ctrl_c.sent_calls[0]["text"]
        assert "human part 1" not in ctrl_c.sent_calls[0]["text"]
        wait_until(lambda: len(ctrl_c.sent_calls) == 2, timeout=2.0)
        assert "human part 1" in ctrl_c.sent_calls[1]["text"]
        assert "[Peer bot @mention" not in ctrl_c.sent_calls[1]["text"]
    finally:
        gw_c.stop()

    # 4. Busy triage preserves peer-bot provenance, defaults error fallback to defer, and queues non-triage turns.
    ctrl_t = _FakeController(tmp_path / "sess_triage", busy=True)
    ad_t = _FakeAdapter()
    triage_prompts: list[str] = []
    decisions: list = []

    def _triage(_c, prompt_text, **_kw):
        triage_prompts.append(prompt_text)
        item = decisions.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    gw_t = GatewayManager(_FakeHub(ctrl_t), store=store, adapters={"feishu": ad_t}, triage_fn=_triage)
    key = (ctrl_t.dir.name, "feishu", "oc_g")
    stream = _DeliveryStream(gw_t, key, ctrl_t, ad_t, "oc_g", "om_init")
    stream.started_at = time.monotonic() - 12.0
    inbox_events: list[dict] = []
    orig_put = stream.inbox.put

    def _spy_put(ev):
        inbox_events.append(ev)
        orig_put(ev)

    stream.inbox.put = _spy_put  # type: ignore[method-assign]
    gw_t._deliveries[key] = stream
    stream.start()
    try:
        # 4a. quick_reply
        decisions.append({"route": "quick_reply", "ack": "", "reply": "Looks fine."})
        r1 = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="quick check?", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t1",
        ))
        assert r1["status"] == "triaging"
        wait_until(lambda: len(ctrl_t.side_exchanges) == 1, timeout=3.0)
        assert "[Peer bot @mention | PeerBot]" in triage_prompts[-1]
        assert "[Peer bot @mention | PeerBot]" in ctrl_t.side_exchanges[0][0]

        # 4b. steer
        decisions.append({"route": "steer", "ack": "", "reply": ""})
        r2 = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="extra constraint", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t2",
        ))
        assert r2["status"] == "triaging"
        wait_until(lambda: len(ctrl_t.sent_calls) == 1, timeout=3.0)
        assert ctrl_t.sent_calls[0]["mode"] == "steer"
        assert "[Peer bot @mention | PeerBot]" in ctrl_t.sent_calls[0]["text"]
        assert any(
            ev.get("type") == "steered_note" and "[Peer bot @mention | PeerBot]" in ev.get("text", "")
            for ev in inbox_events
        )

        # 4c. defer
        decisions.append({"route": "defer", "ack": "", "reply": ""})
        r3 = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="separate job", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t3",
        ))
        assert r3["status"] == "triaging"
        wait_until(lambda: len(ctrl_t.sent_calls) == 2, timeout=3.0)
        assert ctrl_t.sent_calls[1]["mode"] == "queue"
        assert "[Peer bot @mention | PeerBot]" in ctrl_t.sent_calls[1]["text"]

        # 4d. Busy slash command and 4th turn are still blocked before triage.
        triage_count = len(triage_prompts)
        cmd = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="/stop", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_tcmd",
        ))
        assert cmd["status"] == "ignored" and cmd["reason"] == "peer_bot_command_ignored"
        hit_cap = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="fourth", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t4",
        ))
        assert hit_cap["status"] == "ignored" and hit_cap["reason"] == "peer_bot_loop_guard"
        assert len(triage_prompts) == triage_count

        # 4e. Owner resets counter; triage exception fallback defaults to queue ("defer") for peer bots.
        gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_owner", is_dm=False,
            text="continue", message_id="om_owner_rst",
        ))
        wait_until(lambda: len(ctrl_t.sent_calls) == 3, timeout=3.0)
        decisions.append(RuntimeError("triage boom"))
        r5 = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="fallback check", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t5",
        ))
        assert r5["status"] == "triaging"
        wait_until(lambda: len(ctrl_t.sent_calls) == 4, timeout=3.0)
        assert ctrl_t.sent_calls[3]["mode"] == "queue"
        assert "[Peer bot @mention | PeerBot]" in ctrl_t.sent_calls[3]["text"]

        # 4f. Untriaged busy path queues peer bot turns instead of steering them mid-turn.
        ctrl_t.agent = None
        gw_t._triage_fn = None
        r6 = gw_t.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_g", sender_id="ou_peer", is_dm=False,
            text="no triage busy", mentioned_bot=True, is_bot=True, sender_name="PeerBot", message_id="om_t6",
        ))
        assert r6["status"] == "queued"
        assert len(ctrl_t.sent_calls) == 5
        assert ctrl_t.sent_calls[4]["mode"] == "queue"
        assert "[Peer bot @mention | PeerBot]" in ctrl_t.sent_calls[4]["text"]
    finally:
        gw_t.stop()

    # 5. Owner-only card actions reject allowlisted peer bots.
    stop_res = gw_guard.handle_stop_turn_action(
        platform="feishu", chat_id="oc_g", sender_id="ou_peer", message_id="om_card",
    )
    assert stop_res["authorized"] is False and stop_res["stopped"] is False
    card_adapter = FeishuAdapter(
        {"app_id": "a", "app_secret": "s", "bot_open_id": "ou_self", "peer_bot_open_ids": ["ou_peer"]},
        channel=SimpleNamespace(),
        owner_checker=lambda uid: store.is_owner("feishu", uid),
        channel_store=store,
        on_stop_turn=gw_guard.handle_stop_turn_action,
    )
    card_adapter._secret_nonces["n1"] = {
        "owner_open_id": "ou_owner", "chat_id": "oc_dm", "kind": "env",
        "target": "MY_KEY", "created_at": time.time(), "expires_at": time.time() + 300,
    }
    stop_card = card_adapter.handle_card_action_dict({
        "operator": {"open_id": "ou_peer"},
        "context": {"open_chat_id": "oc_g", "open_message_id": "om_card"},
        "action": {"value": {"ray_action": "stop_turn"}},
    })
    assert stop_card["toast"]["type"] == "error" and ctrl.interrupted is False
    sec_card = card_adapter.handle_card_action_dict({
        "operator": {"open_id": "ou_peer"},
        "context": {"open_chat_id": "oc_dm", "open_message_id": "om_sec"},
        "action": {"value": {"ray_action": "secret_submit", "nonce": "n1"}, "form_value": {"secret_value": "x"}},
    })
    assert sec_card["toast"]["type"] == "error" and "n1" in card_adapter._secret_nonces
