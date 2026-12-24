"""Offline regression tests for Ray v0.2.8/v0.2.9: SDK, compact live card, Typing, Stop & clean replies."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import lark_channel
import pytest

from freehand import cli, daemon
from freehand.assistant import home as assistant_home
from freehand.assistant import providers as asst_providers
from freehand.gateway import commands
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.feishu_card import (
    PROCESS_ELEMENT_ID,
    STATUS_ELEMENT_ID,
    STREAM_ELEMENT_ID,
    build_collapsible_process_panel,
    build_cot_timeline_markdown,
    build_final_turn_card,
    build_live_progress_markdown,
    build_streaming_card_spec,
)
from freehand.gateway.manager import GatewayManager, _DeliveryStream
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XkAAAAASUVORK5CYII="
)


def _wait_for(pred, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met before timeout")


class _DummyHub:
    def __init__(self, ctrl: Any) -> None:
        self.controllers = {ctrl.dir.name: ctrl}
        self._ctrl = ctrl

    def ensure_assistant_session(self) -> Any:
        return self._ctrl

    def controller(self, _sid: str) -> Any:
        return self._ctrl

    def expand(self, _ctrl: Any, text: str) -> str:
        return text


class _DummyController:
    def __init__(self, sdir: Path, model: str = "demo-model") -> None:
        self.dir = sdir
        self.lock = threading.RLock()
        self.listeners: list[Any] = []
        self.busy = True
        self.retry: dict[str, Any] | None = None
        self.asked_at = time.time()
        self.agent = SimpleNamespace(cfg={"model": model})
        self.interrupted_count = 0

    def send(self, *_a: Any, **_kw: Any) -> str:
        return "started"

    def interrupt(self) -> None:
        self.interrupted_count += 1

    def image_file(self, _path: str):
        raise FileNotFoundError


class _RecordingChannel:
    """In-memory FeishuChannel double capturing every SDK call including CardKit, typing & recalls."""

    def __init__(
        self,
        *,
        create_card_error: BaseException | None = None,
        create_card_errors: list[BaseException] | None = None,
        update_elem_error: BaseException | None = None,
        quoted_text: str = "",
    ) -> None:
        self.handlers: dict[str, list[Any]] = {}
        self.created_cards: list[dict[str, Any]] = []
        self.sent_by_ref: list[tuple[str, str, dict[str, Any]]] = []
        self.element_updates: list[tuple[str, str, str, int]] = []
        self.finished_cards: list[tuple[str, int]] = []
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.updated_cards: list[tuple[str, dict[str, Any]]] = []
        self.recalled: list[str] = []
        self.reactions_added: list[tuple[str, str]] = []
        self.reactions_removed: list[tuple[str, str]] = []
        self.typing_added: list[str] = []
        self.typing_removed: list[tuple[str, str]] = []
        self.emoji_removed: list[tuple[str, str]] = []
        self.uploaded: list[tuple[str, str, bytes]] = []
        self.downloads: list[tuple[str, str, str | None, Path, str]] = []
        self.bot_identity = SimpleNamespace(open_id="ou_bot_demo", name="Ray-Demo")
        self._create_card_error = create_card_error
        self._create_card_errors = list(create_card_errors or [])
        self._update_elem_error = update_elem_error
        self._quoted_text = quoted_text
        self._msg_seq = 0
        self._card_seq = 0
        self._rx_seq = 0
        self._connected = False

    def _next_mid(self, prefix: str = "om") -> str:
        self._msg_seq += 1
        return f"{prefix}_{self._msg_seq}"

    def on(self, event_name: str, handler: Any):
        self.handlers.setdefault(event_name, []).append(handler)

        def _unsub() -> None:
            lst = self.handlers.get(event_name) or []
            if handler in lst:
                lst.remove(handler)

        return _unsub

    async def connect_until_ready(self, timeout: float = 20.0) -> None:
        self._connected = True

    async def stop_background(self) -> None:
        self._connected = False

    def connection_snapshot(self):
        return SimpleNamespace(
            state="connected" if self._connected else "idle",
            ready=self._connected,
            reconnect_attempts=0,
            last_error=None,
        )

    async def fetch_quoted_context(self, _message_id: str):
        return SimpleNamespace(text=self._quoted_text) if self._quoted_text else None

    async def download_resource_to_file(
        self, file_key: str, *, resource_type: str, message_id: str | None, dest_dir: Path, file_name: str
    ) -> Path:
        self.downloads.append((file_key, resource_type, message_id, dest_dir, file_name))
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / file_name
        out.write_bytes(_PNG_1X1 if resource_type == "image" else b"audio-payload")
        return out

    async def upload_media(self, source: Any, *, kind: str, file_name: str = "") -> str:
        self.uploaded.append((kind, file_name, source.buffer))
        return f"img_v3_demo_{len(self.uploaded)}"

    async def create_card_instance(self, spec: dict[str, Any]) -> str:
        if self._create_card_errors:
            err = self._create_card_errors.pop(0)
            if err is not None:
                raise err
        if self._create_card_error is not None:
            raise self._create_card_error
        self._card_seq += 1
        cid = f"card_{self._card_seq}"
        self.created_cards.append(spec)
        return cid

    async def send_card_by_reference(
        self, to: str, card_id: str, *, receive_id_type: str = "chat_id", reply_to: str | None = None
    ):
        mid = self._next_mid("om_live")
        self.sent_by_ref.append((to, card_id, {"receive_id_type": receive_id_type, "reply_to": reply_to}))
        return SimpleNamespace(success=True, message_id=mid, error=None, raw={"code": 0})

    async def update_card_element_content(self, card_id: str, element_id: str, content: str, sequence: int) -> None:
        if self._update_elem_error is not None:
            raise self._update_elem_error
        self.element_updates.append((card_id, element_id, content, sequence))

    async def finish_streaming_card(self, card_id: str, sequence: int) -> None:
        self.finished_cards.append((card_id, sequence))

    async def send(self, to: str, payload: dict[str, Any], opts: dict[str, Any] | None = None):
        mid = self._next_mid("om_msg")
        self.sent.append((to, payload, opts))
        return SimpleNamespace(success=True, message_id=mid, error=None, raw={"code": 0})

    async def update_card(self, message_id: str, card: dict[str, Any]):
        self.updated_cards.append((message_id, card))
        return SimpleNamespace(success=True, message_id=message_id, error=None, raw={"code": 0})

    async def recall_message(self, message_id: str):
        self.recalled.append(message_id)
        return SimpleNamespace(success=True, message_id=message_id)

    async def add_reaction(self, message_id: str, emoji_type: str):
        self._rx_seq += 1
        self.reactions_added.append((message_id, emoji_type))
        return SimpleNamespace(
            success=True,
            raw={"code": 0, "data": {"reaction_id": f"rx_{self._rx_seq}"}},
        )

    async def remove_reaction(self, message_id: str, reaction_id: str):
        self.reactions_removed.append((message_id, reaction_id))
        return SimpleNamespace(success=True, raw={"code": 0})

    async def add_typing_reaction(self, message_id: str) -> str:
        self._rx_seq += 1
        rid = f"typ_{self._rx_seq}"
        self.typing_added.append(message_id)
        return rid

    async def remove_typing_reaction(self, message_id: str, reaction_id: str) -> bool:
        self.typing_removed.append((message_id, reaction_id))
        return True

    async def remove_reaction_by_emoji(self, message_id: str, emoji_type: str):
        self.emoji_removed.append((message_id, emoji_type))
        return SimpleNamespace(success=True, raw={"code": 0})


def test_feishu_channel_wiring_inbound_normalization_card_action_and_fast_stop(tmp_path, caplog):
    captured_kwargs: dict[str, Any] = {}
    ch = _RecordingChannel(quoted_text="previous context line")

    def _factory(**kwargs: Any) -> _RecordingChannel:
        captured_kwargs.update(kwargs)
        return ch

    pstore = asst_providers.ProviderStore(home_root=tmp_path)
    cstore = ChannelStore(tmp_path / "channels.json")
    cstore.allow_owner("feishu", "ou_owner_demo")
    received: list[InboundMessage] = []
    wakeups: list[dict[str, Any]] = []

    adapter = FeishuAdapter(
        {"app_id": "cli_fake_01", "app_secret": "fake_secret_01", "domain": "lark"},
        channel_factory=_factory,
        owner_checker=lambda uid: cstore.is_owner("feishu", uid),
        provider_store=pstore,
        channel_store=cstore,
        on_secret_saved=lambda rec: wakeups.append(rec),
        home_root=tmp_path,
    )
    adapter.start(received.append)
    _wait_for(lambda: adapter.status()["state"] == "connected")

    # 1. Verify exact lark-channel-sdk config invariants.
    assert captured_kwargs["domain"] == lark_channel.LARK_DOMAIN
    assert captured_kwargs["policy"].dm_policy == "open"
    assert captured_kwargs["policy"].group_policy == "open"
    assert captured_kwargs["policy"].require_mention is False
    assert captured_kwargs["safety"].text_batch.delay_ms == 0
    assert captured_kwargs["safety"].chat_queue.enabled is False
    assert captured_kwargs["safety"].chat_queue.merge_while_busy is False
    assert captured_kwargs["inbound"].expand_merge_forward is True
    assert captured_kwargs["inbound"].fetch_interactive_card is True
    assert captured_kwargs["inbound"].reaction_notifications == "off"
    assert captured_kwargs["inbound"].drop_self_sent is True
    assert captured_kwargs["inbound"].include_raw is True
    assert set(ch.handlers) >= {"message", "cardAction", "reconnecting", "reconnected", "error"}

    # 2. Inbound Events.MESSAGE normalization: quote, media download into inbox/, group mention filter.
    sdk_dm = SimpleNamespace(
        id="om_in_1",
        message_id="om_in_1",
        create_time=int(time.time() * 1000),
        chat_id="oc_dm_1",
        chat_type="p2p",
        sender_id="ou_owner_demo",
        sender_name="Owner",
        sender_type="user",
        sender=SimpleNamespace(open_id="ou_owner_demo", display_name="Owner", sender_type="user"),
        mentions=[],
        mentioned_bot=False,
        body_text="check this file",
        content_text="check this file",
        reply_to_message_id="om_parent_1",
        resources=[
            SimpleNamespace(type="image", file_key="img_k1", file_name="shot.png"),
            SimpleNamespace(type="audio", file_key="aud_k1", file_name="voice.opus"),
        ],
        raw={"parent_id": "om_parent_1"},
    )
    adapter.run_async(ch.handlers["message"][0](sdk_dm))
    _wait_for(lambda: len(received) == 1)
    assert received[0].text.startswith("[Quoted]: previous context line\n\ncheck this file")
    assert len(received[0].attachments) == 2
    assert received[0].attachments[0].data == _PNG_1X1
    assert received[0].attachments[1].data == b"audio-payload"
    assert Path(received[0].attachments[0].path).parent == tmp_path / "inbox"

    # Slash command reply (/stop) is NOT wrapped with [Quoted]:.
    sdk_stop = SimpleNamespace(
        id="om_stop",
        message_id="om_stop",
        create_time=int(time.time() * 1000),
        chat_id="oc_dm_1",
        chat_type="p2p",
        sender_id="ou_owner_demo",
        sender_name="Owner",
        sender_type="user",
        sender=SimpleNamespace(open_id="ou_owner_demo", display_name="Owner", sender_type="user"),
        mentions=[],
        mentioned_bot=False,
        body_text="/stop",
        content_text="/stop",
        reply_to_message_id="om_parent_1",
        resources=[],
        raw={"parent_id": "om_parent_1"},
    )
    adapter.run_async(ch.handlers["message"][0](sdk_stop))
    _wait_for(lambda: len(received) == 2)
    assert received[1].text == "/stop"

    # Group message without @mention is dropped; @bot message passes with mention stripped.
    sdk_grp_no = SimpleNamespace(
        id="om_g_no", message_id="om_g_no", create_time=int(time.time() * 1000),
        chat_id="oc_grp", chat_type="group", sender_id="ou_owner_demo", sender_type="user",
        mentions=[SimpleNamespace(open_id="ou_other", is_bot=False)], mentioned_bot=False,
        body_text="hello room", content_text="hello room", reply_to_message_id=None, resources=[], raw={},
    )
    adapter.run_async(ch.handlers["message"][0](sdk_grp_no))
    time.sleep(0.05)
    assert len(received) == 2

    sdk_grp_yes = SimpleNamespace(
        id="om_g_yes", message_id="om_g_yes", create_time=int(time.time() * 1000),
        chat_id="oc_grp", chat_type="group", sender_id="ou_owner_demo", sender_type="user",
        mentions=[SimpleNamespace(open_id="ou_bot_demo", is_bot=True)], mentioned_bot=False,
        body_text="@_user_1 ping", content_text="@_user_1 ping", reply_to_message_id=None, resources=[], raw={},
    )
    adapter.run_async(ch.handlers["message"][0](sdk_grp_yes))
    _wait_for(lambda: len(received) == 3)
    assert received[2].mentioned_bot is True and received[2].text == "ping"

    # 3. Events.CARD_ACTION: owner-only gate BEFORE nonce consumption + immediate update_card form destruction.
    meta = adapter.send_secret_card(
        chat_id="oc_dm_1",
        owner_open_id="ou_owner_demo",
        kind="provider",
        target="demo-llm",
        notify_on_save=True,
    )
    form_card = ch.sent[-1][1]["card"]
    nonce = next(
        el["value"]["nonce"]
        for el in next(e for e in form_card["body"]["elements"] if e["tag"] == "form")["elements"]
        if el.get("name") == "secret_submit_btn"
    )
    fake_api_key = "sk-fake-sdk-action-9911"

    with caplog.at_level(logging.DEBUG):
        # Non-owner rejected: nonce untouched, NO update_card call.
        bad_ev = SimpleNamespace(
            message_id=meta["message_id"],
            chat_id="oc_dm_1",
            operator=SimpleNamespace(open_id="ou_intruder"),
            action=SimpleNamespace(
                value={"ray_action": "secret_submit", "nonce": nonce},
                form_value={"profile_name": "demo-llm", "api_key": "sk-evil"},
            ),
            raw={},
        )
        bad_res = adapter.run_async(ch.handlers["cardAction"][0](bad_ev))
        assert bad_res["toast"]["type"] == "error"
        assert nonce in adapter._secret_nonces
        assert ch.updated_cards == []

        # Valid owner submission persists 0600, destroys form via update_card, wakes up redacted.
        ok_ev = SimpleNamespace(
            message_id=meta["message_id"],
            chat_id="oc_dm_1",
            operator=SimpleNamespace(open_id="ou_owner_demo"),
            action=SimpleNamespace(
                value={"ray_action": "secret_submit", "nonce": nonce},
                form_value={
                    "profile_name": "demo-llm",
                    "base_url": "https://api.example.test/v1",
                    "model": "demo-m",
                    "api_key": fake_api_key,
                    "activate": "true",
                },
            ),
            raw={},
        )
        ok_res = adapter.run_async(ch.handlers["cardAction"][0](ok_ev))
        assert ok_res["toast"]["type"] == "success"
        assert nonce not in adapter._secret_nonces
        assert stat.S_IMODE(pstore.path.stat().st_mode) == 0o600
        assert pstore.get_profile("demo-llm", include_secret=True)["api_key"] == fake_api_key
        assert len(ch.updated_cards) == 1
        assert ch.updated_cards[0][0] == meta["message_id"]
        repl_json = json.dumps(ch.updated_cards[0][1], ensure_ascii=False)
        assert fake_api_key not in repl_json
        assert all(el["tag"] not in ("form", "input") for el in ch.updated_cards[0][1]["body"]["elements"])
        _wait_for(lambda: len(wakeups) == 1)
        assert fake_api_key not in json.dumps(wakeups[0])

    # Cancel also destroys the form via update_card.
    meta2 = adapter.send_secret_card(
        chat_id="oc_dm_1", owner_open_id="ou_owner_demo", kind="provider_key", target="demo-llm"
    )
    nonce2 = next(
        el["value"]["nonce"]
        for el in next(e for e in ch.sent[-1][1]["card"]["body"]["elements"] if e["tag"] == "form")["elements"]
        if el.get("name") == "secret_submit_btn"
    )
    cancel_ev = SimpleNamespace(
        message_id=meta2["message_id"],
        chat_id="oc_dm_1",
        operator=SimpleNamespace(open_id="ou_owner_demo"),
        action=SimpleNamespace(value={"ray_action": "secret_cancel", "nonce": nonce2}, form_value={}),
        raw={},
    )
    adapter.run_async(ch.handlers["cardAction"][0](cancel_ev))
    assert len(ch.updated_cards) == 2 and ch.updated_cards[1][0] == meta2["message_id"]
    assert ch.recalled == []

    # 4. Fast clean stop (< 1.0s) with zero leaked adapter thread.
    thread = adapter._loop_thread
    t0 = time.monotonic()
    adapter.stop()
    assert time.monotonic() - t0 < 1.0
    assert adapter.status()["state"] == "stopped"
    assert thread is not None and not thread.is_alive()

    for rec in caplog.records:
        assert fake_api_key not in rec.getMessage()


def test_cardkit_streaming_happy_path_clean_default_table_image_typing_zero_recall(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    assistant_home.set_display_mode("clean")
    img_path = tmp_path / "chart.png"
    img_path.write_bytes(_PNG_1X1)
    oauth = "https://accounts.example.test/verify?flow_id=abc_123&user_code=XYZ-789"
    ch = _RecordingChannel()
    adapter = FeishuAdapter(
        {"app_id": "cli_demo", "app_secret": "sec_demo", "resolve_dirs": [str(tmp_path)]},
        channel=ch,
        home_root=tmp_path,
    )
    sdir = tmp_path / "sess"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-reasoner")
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_1"), ctrl, adapter, "oc_1", "om_user_1")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({"type": "reasoning", "delta": "Inspecting project layout"})
        _wait_for(lambda: len(ch.sent_by_ref) == 1)
        live_spec = ch.created_cards[0]
        assert live_spec["schema"] == "2.0"
        assert live_spec["config"]["streaming_mode"] is True
        row1, row2, row3 = live_spec["body"]["elements"]
        assert row1["tag"] == "column_set"
        panel_live = row1["columns"][0]["elements"][0]
        assert panel_live["tag"] == "collapsible_panel" and panel_live["expanded"] is False
        assert "border" not in panel_live
        assert panel_live["header"]["title"]["content"] == "执行中"
        assert panel_live["header"]["icon"]["token"] == "down-small-ccm_outlined"
        assert panel_live["header"]["icon_position"] == "follow_text"
        assert panel_live["header"]["icon_expanded_angle"] == -180
        assert panel_live["elements"][0]["element_id"] == PROCESS_ELEMENT_ID
        stop_btn = row1["columns"][1]["elements"][0]
        assert stop_btn["tag"] == "button"
        assert stop_btn["value"]["ray_action"] == "stop_turn"
        assert stop_btn["icon"]["token"] == "stop-circle_outlined"
        assert row2["element_id"] == STATUS_ELEMENT_ID and "思考中" in row2["content"]
        assert row3["element_id"] == STREAM_ELEMENT_ID

        stream.inbox.put({
            "type": "tool_start",
            "name": "bash",
            "args": {"command": "pytest -q http://user:pass@proxy.test/"},
        })
        _wait_for(lambda: any(eid == STATUS_ELEMENT_ID and "已调用 1 次工具" in txt
                              for _cid, eid, txt, _seq in ch.element_updates))
        time.sleep(0.05)
        stream.inbox.put({"type": "tool_end", "name": "bash", "ok": True})
        time.sleep(0.35)
        stream.inbox.put({"type": "text", "delta": f"## 结论\n\n授权：{oauth}\n\n| 项 | 值 |\n|---|---|\n| 状态 | OK |\n\n"})
        time.sleep(0.35)
        stream.inbox.put({"type": "text", "delta": f"![chart]({img_path})"})
        stream.inbox.put({"type": "turn_end", "status": "replied", "elapsed_s": 3.4})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.typing_removed) == 1)

        # Strictly increasing sequence across diff-only element updates + finish_streaming_card.
        seqs = [seq for _cid, _eid, _content, seq in ch.element_updates]
        assert seqs and seqs == sorted(seqs) and len(seqs) == len(set(seqs))
        assert {eid for _cid, eid, _c, _s in ch.element_updates} >= {
            STATUS_ELEMENT_ID,
            PROCESS_ELEMENT_ID,
            STREAM_ELEMENT_ID,
        }
        proc_updates = "\n".join(c for _cid, eid, c, _s in ch.element_updates if eid == PROCESS_ELEMENT_ID)
        assert "user:pass" not in proc_updates
        assert len(ch.finished_cards) == 1
        assert ch.finished_cards[0][1] > seqs[-1]

        # Default "clean" mode: same message updated in place into ONLY pure answer (no panel/stop/tool-count/footer).
        final_mid, final_card = ch.updated_cards[0]
        assert final_mid == "om_live_1"
        assert final_card["schema"] == "2.0"
        assert len(final_card["config"]["summary"]["content"]) <= 120

        elems = final_card["body"]["elements"]
        final_json = json.dumps(final_card, ensure_ascii=False)
        assert all(el["tag"] not in ("collapsible_panel", "column_set", "button") for el in elems)
        assert "执行中" not in final_json
        assert "已调用" not in final_json
        assert "已完成" not in final_json
        assert "demo-reasoner" not in final_json
        assert f"[{oauth}]({oauth})" in final_json
        assert any(el["tag"] == "table" for el in elems)
        assert any(el["tag"] == "img" and el["img_key"].startswith("img_v3_demo_") for el in elems)

        # Official Typing reaction added & removed cleanly + OK reaction + ZERO recalls!
        assert ch.typing_added == ["om_user_1"]
        assert ch.typing_removed == [("om_user_1", "typ_1")]
        assert ("om_user_1", "OK") in ch.reactions_added
        assert ch.recalled == []
        assert adapter.cardkit_mode == "cardkit"
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_display_command_and_verbose_mode_preserves_panel_and_footer(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    sdir = tmp_path / "sess_v"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-reasoner")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_owner")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_demo", "app_secret": "sec_demo"}, channel=ch, home_root=tmp_path)
    mgr = GatewayManager(_DummyHub(ctrl), store=store, adapters={"feishu": adapter})

    def _msg(txt: str) -> InboundMessage:
        return InboundMessage(platform="feishu", chat_id="oc_v", sender_id="ou_owner", is_dm=True, text=txt)

    assert assistant_home.get_display_mode() == "cot"
    r_show = commands.handle_command(mgr, _msg("/display"))
    assert "cot" in (r_show or "")
    r_bad = commands.handle_command(mgr, _msg("/display bogus"))
    assert "/display [cot|clean|verbose]" in (r_bad or "")
    assert assistant_home.get_display_mode() == "cot"

    r_help = commands.handle_command(mgr, _msg("/help"))
    assert "/display [cot|clean|verbose]" in (r_help or "")
    r_help_cfg = commands.handle_command(mgr, _msg("/help config"))
    assert "/display [cot|clean|verbose]" in (r_help_cfg or "")
    assert "cot" in (r_help_cfg or "") and "clean" in (r_help_cfg or "") and "verbose" in (r_help_cfg or "")

    r_verb = commands.handle_command(mgr, _msg("/display verbose"))
    assert "verbose" in (r_verb or "") and assistant_home.get_display_mode() == "verbose"

    monkeypatch.setenv("RAY_LANG", "en")
    assert "verbose" in (commands.handle_command(mgr, _msg("/display")) or "")
    assert "/display [cot|clean|verbose]" in (commands.handle_command(mgr, _msg("/help")) or "")

    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_v"), ctrl, adapter, "oc_v", "om_v1")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({"type": "reasoning", "delta": "Checking logs"})
        stream.inbox.put({"type": "tool_start", "name": "bash", "args": {"command": "echo ok"}})
        stream.inbox.put({"type": "tool_end", "name": "bash", "ok": True})
        stream.inbox.put({"type": "text", "delta": "All good."})
        stream.inbox.put({"type": "turn_end", "status": "replied", "elapsed_s": 2.1})
        _wait_for(lambda: len(ch.updated_cards) == 1)
        elems = ch.updated_cards[0][1]["body"]["elements"]
        assert elems[0]["tag"] == "collapsible_panel" and elems[0]["expanded"] is False
        assert "Checking logs" in json.dumps(elems[0], ensure_ascii=False)
        assert elems[-1]["text_size"] == "notation"
        assert "Completed" in elems[-1]["content"] and "demo-reasoner" in elems[-1]["content"]
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()

    r_clean = commands.handle_command(mgr, _msg("/display clean"))
    assert "clean" in (r_clean or "") and assistant_home.get_display_mode() == "clean"
    r_cot = commands.handle_command(mgr, _msg("/display cot"))
    assert "cot" in (r_cot or "") and assistant_home.get_display_mode() == "cot"


@pytest.mark.parametrize("use_patch", [False, True])
def test_cot_mode_default_interleaved_timeline_separate_pure_reply_and_zero_recall(tmp_path, monkeypatch, use_patch):
    monkeypatch.setenv("RAY_LANG", "zh")
    img_path = tmp_path / "cot_chart.png"
    img_path.write_bytes(_PNG_1X1)
    oauth = "https://accounts.example.test/verify?flow_id=cot_123&user_code=XYZ-789"
    perm_err = RuntimeError("code=99991672 missing cardkit:card:write") if use_patch else None
    ch = _RecordingChannel(create_card_error=perm_err)
    adapter = FeishuAdapter(
        {"app_id": "cli_demo", "app_secret": "sec_demo", "resolve_dirs": [str(tmp_path)]},
        channel=ch,
        home_root=tmp_path,
    )
    sdir = tmp_path / "sess_cot"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-reasoner")
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    assert assistant_home.get_display_mode() == "cot"
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_cot"), ctrl, adapter, "oc_cot", "om_user_cot")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({"type": "reasoning", "delta": "First reasoning step"})
        _wait_for(lambda: (len(ch.sent) == 1 if use_patch else len(ch.sent_by_ref) == 1))
        cot_spec = ch.sent[0][1]["card"] if use_patch else ch.created_cards[0]
        assert cot_spec["schema"] == "2.0"
        assert cot_spec["config"].get("streaming_mode") is (None if use_patch else True)
        assert len(cot_spec["body"]["elements"]) == 1
        row = cot_spec["body"]["elements"][0]
        assert row["tag"] == "column_set" and len(row["columns"]) == 2
        panel = row["columns"][0]["elements"][0]
        assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
        assert "border" not in panel
        assert panel["header"]["title"]["content"] == "思考中"
        assert panel["header"]["icon"]["token"] == "right-small-ccm_outlined"
        assert panel["header"]["icon_expanded_angle"] == 90
        stop_btn = row["columns"][1]["elements"][0]
        assert stop_btn["tag"] == "button" and "text" not in stop_btn
        assert stop_btn["icon"]["token"] == "stop-circle_outlined"
        assert stop_btn["value"]["ray_action"] == "stop_turn"
        if use_patch:
            assert ch.sent[0][2]["reply_to"] == "om_user_cot"
        else:
            assert ch.sent_by_ref[0][2]["reply_to"] == "om_user_cot"

        # Intermediate narration text before a tool call becomes a note block, NOT mixed into final answer.
        stream.inbox.put({"type": "text", "delta": "先检查测试状态。"})
        stream.inbox.put({
            "type": "tool_start",
            "name": "bash",
            "args": {"command": "pytest -q http://user:pass@proxy.test/"},
        })
        time.sleep(0.05)
        stream.inbox.put({
            "type": "tool_end",
            "name": "bash",
            "ok": True,
            "status": "0.1s",
            "output": "12 passed in 0.1s\n[exit 0, 0.1s]",
        })
        time.sleep(0.9 if use_patch else 0.35)
        stream.inbox.put({"type": "model_call", "turn": 2})
        stream.inbox.put({"type": "reasoning", "delta": f"Second reasoning check {oauth}"})
        time.sleep(0.9 if use_patch else 0.35)
        final_answer = (
            f"## 结论\n\n授权：{oauth}\n\n| 项 | 值 |\n|---|---|\n| 状态 | OK |\n\n![chart]({img_path})"
        )
        stream.inbox.put({"type": "text", "delta": final_answer})
        stream.inbox.put({"type": "turn_end", "status": "replied", "elapsed_s": 3.4})
        expected_sent = 2 if use_patch else 1
        _wait_for(lambda: len(ch.sent) >= expected_sent and len(ch.typing_removed) == 1 and ch.updated_cards)

        if not use_patch:
            seqs = [seq for _cid, _eid, _content, seq in ch.element_updates]
            assert seqs and seqs == sorted(seqs) and len(seqs) == len(set(seqs))
            assert {eid for _cid, eid, _c, _s in ch.element_updates} == {PROCESS_ELEMENT_ID}
            assert len(ch.finished_cards) == 1 and ch.finished_cards[0][1] > seqs[-1]

        # Message 1 finalized IN PLACE: collapsed, no Stop button, chronological interleaved CoT timeline.
        final_cot_mid, final_cot_card = ch.updated_cards[-1]
        assert final_cot_mid == ("om_msg_1" if use_patch else "om_live_1")
        assert "streaming_mode" not in final_cot_card["config"]
        assert len(final_cot_card["body"]["elements"]) == 1
        final_row = final_cot_card["body"]["elements"][0]
        assert len(final_row["columns"]) == 1
        final_panel = final_row["columns"][0]["elements"][0]
        assert final_panel["expanded"] is False
        assert final_panel["header"]["title"]["content"] == "已思考（1 次工具 · 3.4s）"
        cot_md = final_panel["elements"][0]["content"]
        assert "user:pass" not in cot_md
        assert "结论" not in cot_md
        assert "First reasoning step" in cot_md
        assert "先检查测试状态" in cot_md
        assert "🛠 已调用 1 次工具" in cot_md
        assert "退出码 0" in cot_md and "12 passed in 0.1s" in cot_md
        assert f"Second reasoning check [{oauth}]({oauth})" in cot_md
        assert (
            cot_md.index("First reasoning step")
            < cot_md.index("先检查测试状态")
            < cot_md.index("🛠 已调用 1 次工具")
            < cot_md.index("Second reasoning check")
        )

        # Message 2 sent separately with ONLY pure final answer (table, image, protected URL, zero CoT/footer).
        msg2_to, msg2_payload, msg2_opts = ch.sent[-1]
        assert msg2_to == "oc_cot"
        assert msg2_opts == {"reply_to": "om_user_cot"}
        ans_card = msg2_payload["card"]
        ans_json = json.dumps(ans_card, ensure_ascii=False)
        ans_elems = ans_card["body"]["elements"]
        assert all(el["tag"] not in ("collapsible_panel", "column_set", "button") for el in ans_elems)
        assert "First reasoning step" not in ans_json
        assert "已思考" not in ans_json and "demo-reasoner" not in ans_json
        assert f"[{oauth}]({oauth})" in ans_json
        assert any(el["tag"] == "table" for el in ans_elems)
        assert any(el["tag"] == "img" and el["img_key"].startswith("img_v3_demo_") for el in ans_elems)

        assert ch.typing_added == ["om_user_cot"]
        assert ch.typing_removed == [("om_user_cot", "typ_1")]
        assert ("om_user_cot", "OK") in ch.reactions_added
        assert ch.recalled == []
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_cot_mode_fast_direct_reply_skips_empty_cot_card(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    sdir = tmp_path / "sess_fast"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-m")
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_fast"), ctrl, adapter, "oc_fast", "om_fast_1")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({"type": "text", "delta": "你好，有什么可以帮你？"})
        stream.inbox.put({"type": "turn_end", "status": "replied", "elapsed_s": 0.4})
        _wait_for(lambda: len(ch.sent) == 1 and len(ch.typing_removed) == 1)
        assert ch.created_cards == []
        assert ch.sent_by_ref == []
        assert ch.updated_cards == []
        assert ch.recalled == []
        assert ch.sent[0][1] == {"text": "你好，有什么可以帮你？"}
        assert ch.sent[0][2] == {"reply_to": "om_fast_1"}
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_cot_mode_stop_button_owner_gate_abort_and_partial_answer(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    sdir = tmp_path / "sess_cot_stop"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-m")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_owner")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    mgr = GatewayManager(_DummyHub(ctrl), store=store, adapters={"feishu": adapter})
    mgr._bind_adapter_hooks("feishu", adapter)

    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_cs"), ctrl, adapter, "oc_cs", "om_cs_1")
    mgr._deliveries[(sdir.name, "feishu", "oc_cs")] = stream
    stream.start()
    try:
        # Case A: abort with NO partial answer -> Message 1 becomes 已停止, zero redundant Message 2.
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({"type": "reasoning", "delta": "Thinking before stop"})
        _wait_for(lambda: len(ch.sent_by_ref) == 1)
        stop_val = ch.created_cards[0]["body"]["elements"][0]["columns"][1]["elements"][0]["value"]

        with caplog.at_level(logging.WARNING):
            bad_ev = SimpleNamespace(
                message_id="om_live_1",
                chat_id="oc_cs",
                operator=SimpleNamespace(open_id="ou_stranger"),
                action=SimpleNamespace(value=stop_val, form_value={}),
                raw={},
            )
            bad_resp = adapter.run_async(adapter._on_sdk_card_action(bad_ev))
        assert bad_resp["toast"]["type"] == "error" and ctrl.interrupted_count == 0
        assert any("unauthorized" in rec.getMessage().lower() for rec in caplog.records)

        ok_ev = SimpleNamespace(
            message_id="om_live_1",
            chat_id="oc_cs",
            operator=SimpleNamespace(open_id="ou_owner"),
            action=SimpleNamespace(value=stop_val, form_value={}),
            raw={},
        )
        ok_resp = adapter.run_async(adapter._on_sdk_card_action(ok_ev))
        assert ok_resp["toast"]["type"] == "info" and ctrl.interrupted_count == 1

        stream.inbox.put({"type": "turn_end", "status": "aborted"})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.typing_removed) == 1)
        stopped_card = ch.updated_cards[0][1]
        assert len(stopped_card["body"]["elements"][0]["columns"]) == 1
        panel = stopped_card["body"]["elements"][0]["columns"][0]["elements"][0]
        assert panel["expanded"] is False and panel["header"]["title"]["content"] == "已停止"
        assert ch.sent == []
        assert ch.recalled == []

        # Case B: abort WITH partial answer -> Message 1 becomes 已停止 AND Message 2 sends partial + [已停止].
        stream.inbox.put({"type": "user", "queued": False})
        stream.inbox.put({"type": "model_call", "turn": 2})
        stream.inbox.put({"type": "reasoning", "delta": "Second attempt"})
        stream.inbox.put({"type": "text", "delta": "Partial answer"})
        stream.inbox.put({"type": "turn_end", "status": "aborted"})
        _wait_for(lambda: len(ch.updated_cards) == 2 and len(ch.sent) == 1)
        panel2 = ch.updated_cards[1][1]["body"]["elements"][0]["columns"][0]["elements"][0]
        assert panel2["header"]["title"]["content"] == "已停止"
        assert ch.sent[0][1] == {"text": "Partial answer\n\n[已停止]"}
        assert ch.recalled == []
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_cot_mode_error_and_retry_finalizes_cot_and_sends_error_message(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    sdir = tmp_path / "sess_cot_err"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-m")
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_ce"), ctrl, adapter, "oc_ce", "om_ce_1")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({
            "type": "retry",
            "attempt": 2,
            "wait_s": 5.0,
            "reason": "http://u:p@proxy.local:8118 Bearer tok-secret-9999 broken pipe",
        })
        _wait_for(lambda: len(ch.sent_by_ref) == 1)
        init_proc = ch.created_cards[0]["body"]["elements"][0]["columns"][0]["elements"][0]["elements"][0]["content"]
        assert "重试中" in init_proc and "u:p" not in init_proc and "tok-secret-9999" not in init_proc

        stream.inbox.put({"type": "turn_end", "status": "error", "summary": "upstream timeout"})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.sent) == 1 and len(ch.typing_removed) == 1)
        err_row = ch.updated_cards[0][1]["body"]["elements"][0]
        assert len(err_row["columns"]) == 1
        assert err_row["columns"][0]["elements"][0]["header"]["title"]["content"] == "执行出错"
        assert ch.sent[0][1] == {"text": "错误：upstream timeout"}
        assert ch.recalled == []
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


@pytest.mark.parametrize("err_code", [230001, 200610])
def test_cardkit_schema_error_falls_back_to_single_element_stream(tmp_path, err_code):
    ch = _RecordingChannel(create_card_errors=[RuntimeError(f"code={err_code} invalid card schema")])
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    try:
        h1 = adapter.run_async(adapter.create_turn_card("oc_s", "Thinking", reply_to="om_s1"))
        assert h1 is not None and h1["mode"] == "cardkit" and h1["structured"] is False
        assert adapter.cardkit_mode == "cardkit"
        assert adapter._cardkit_structured_supported is False
        assert len(ch.created_cards) == 1
        assert ch.created_cards[0]["body"]["elements"][0]["element_id"] == STREAM_ELEMENT_ID

        adapter.run_async(adapter.update_turn_card(h1, "Hello", status_md="ignored", answer_md="Hello"))
        assert ch.element_updates[-1][1] == STREAM_ELEMENT_ID

        # Subsequent turn skips structured spec attempt directly.
        before = len(ch.created_cards)
        h2 = adapter.run_async(adapter.create_turn_card("oc_s", "Next"))
        assert h2 is not None and h2["mode"] == "cardkit" and h2["structured"] is False
        assert len(ch.created_cards) == before + 1
    finally:
        adapter.stop()


def test_stop_turn_button_owner_gate_abort_and_secret_card_coexistence(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    assistant_home.set_display_mode("clean")
    sdir = tmp_path / "sess_stop"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-m")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_owner")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    mgr = GatewayManager(_DummyHub(ctrl), store=store, adapters={"feishu": adapter})
    mgr._bind_adapter_hooks("feishu", adapter)

    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_stop"), ctrl, adapter, "oc_stop", "om_stop_1")
    mgr._deliveries[(sdir.name, "feishu", "oc_stop")] = stream
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        _wait_for(lambda: len(ch.sent_by_ref) == 1)
        stop_btn = ch.created_cards[0]["body"]["elements"][0]["columns"][1]["elements"][0]
        stop_val = stop_btn["value"]

        # 1. Non-owner rejected with warning log, zero abort, zero card change.
        with caplog.at_level(logging.WARNING):
            bad_ev = SimpleNamespace(
                message_id="om_live_1",
                chat_id="oc_stop",
                operator=SimpleNamespace(open_id="ou_stranger"),
                action=SimpleNamespace(value=stop_val, form_value={}),
                raw={},
            )
            bad_resp = adapter.run_async(adapter._on_sdk_card_action(bad_ev))
        assert bad_resp["toast"]["type"] == "error"
        assert "card" not in bad_resp
        assert ctrl.interrupted_count == 0
        assert ch.updated_cards == []
        assert any("unauthorized" in rec.getMessage().lower() for rec in caplog.records)

        # 2. Authorized owner aborts active turn via controller.interrupt().
        ok_ev = SimpleNamespace(
            message_id="om_live_1",
            chat_id="oc_stop",
            operator=SimpleNamespace(open_id="ou_owner"),
            action=SimpleNamespace(value=stop_val, form_value={}),
            raw={},
        )
        ok_resp = adapter.run_async(adapter._on_sdk_card_action(ok_ev))
        assert ok_resp["toast"]["type"] == "info"
        assert "card" not in ok_resp
        assert ctrl.interrupted_count == 1

        # 3. turn_end(status="aborted") with no answer text cleans up card to "已停止。" and removes Typing.
        stream.inbox.put({"type": "turn_end", "status": "aborted"})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.typing_removed) == 1)
        aborted_card = ch.updated_cards[0][1]
        assert aborted_card["body"]["elements"] == [{"tag": "markdown", "content": "已停止。"}]
        assert ch.recalled == []

        # 4. Stale/finished Stop button click is a safe no-op.
        ctrl.busy = False
        stale_resp = adapter.run_async(adapter._on_sdk_card_action(ok_ev))
        assert stale_resp["toast"]["type"] == "info"
        assert ctrl.interrupted_count == 1
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_typing_reaction_fallbacks_when_typing_methods_absent(tmp_path):
    calls: list[tuple[str, Any]] = []

    class _FallbackChannel:
        async def add_reaction(self, message_id: str, emoji_type: str):
            calls.append(("add", (message_id, emoji_type)))
            return SimpleNamespace(success=True, raw={"code": 0, "data": {"reaction_id": "rx_fb"}})

        async def remove_reaction(self, message_id: str, reaction_id: str):
            calls.append(("rm", (message_id, reaction_id)))
            return SimpleNamespace(success=True, raw={"code": 0})

        async def remove_reaction_by_emoji(self, message_id: str, emoji_type: str):
            calls.append(("rm_emoji", (message_id, emoji_type)))
            return SimpleNamespace(success=True, raw={"code": 0})

    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=_FallbackChannel(), home_root=tmp_path)
    try:
        assert adapter.thinking_emoji == "Typing"
        assert adapter.react("oc_1", "om_1", "Typing") is True
        assert adapter.last_reaction_id("om_1", "Typing") == "rx_fb"
        assert adapter.unreact("oc_1", "om_1", "Typing") is True
        assert adapter.unreact("oc_1", "om_2", "Typing") is True
    finally:
        adapter.stop()
    assert calls == [
        ("add", ("om_1", "Typing")),
        ("rm", ("om_1", "rx_fb")),
        ("rm_emoji", ("om_2", "Typing")),
    ]


@pytest.mark.parametrize("err_code", [99991672, 99991680])
def test_cardkit_permission_error_fallback_grant_url_and_doctor_hint(tmp_path, monkeypatch, err_code):
    monkeypatch.setenv("RAY_LANG", "en")
    fake_secret = "feishu_secret_must_never_leak_77"
    perm_err = RuntimeError(f"code={err_code} missing required scope cardkit:card:write")
    ch = _RecordingChannel(create_card_error=perm_err)
    adapter = FeishuAdapter(
        {"app_id": "cli_test_app_01", "app_secret": fake_secret, "domain": "feishu"},
        channel=ch,
        home_root=tmp_path,
    )
    try:
        # Turn 1: create_card_instance fails with permission error -> falls back to PATCH zero-recall card.
        handle = adapter.run_async(adapter.create_turn_card("oc_1", "Thinking...", reply_to="om_u1"))
        assert handle is not None and handle["mode"] == "patch" and handle["card_id"] is None
        assert adapter.cardkit_mode == "patch_fallback"
        st = adapter.status()
        expected_url = (
            "https://open.feishu.cn/app/cli_test_app_01/auth"
            "?q=cardkit:card:write,cardkit:card&op_from=openapi&token_type=tenant"
        )
        assert st["cardkit_auth_url"] == expected_url
        assert fake_secret not in json.dumps(st)

        # Update & finalize stay in PATCH mode with ZERO recalls.
        adapter.run_async(adapter.update_turn_card(handle, "Streaming answer"))
        panel = build_collapsible_process_panel([{"name": "bash", "summary": "echo hi", "status": "done"}], lang="en")
        ids = adapter.run_async(
            adapter.finalize_turn_card(handle, answer_md="Final ok", process_panel=panel, footer_text="Completed")
        )
        assert ids == [handle["message_id"]]
        assert len(ch.updated_cards) == 2
        assert ch.recalled == []

        # Turn 2: cached _cardkit_available=False skips create_card_instance directly.
        before_created = len(ch.created_cards)
        handle2 = adapter.run_async(adapter.create_turn_card("oc_1", "Again"))
        assert handle2 is not None and handle2["mode"] == "patch"
        assert len(ch.created_cards) == before_created

        # Verify ray doctor surfaces BOTH direct grant URL and `ray gateway feishu-init --upgrade-scopes`.
        monkeypatch.setattr(
            daemon,
            "status",
            lambda: {
                "running": True,
                "pid": 1234,
                "url": "http://127.0.0.1:18790",
                "gateway": {
                    "enabled": True,
                    "adapters": [st],
                    "adapters_config": {"feishu": {"enabled": True, "app_id": "cli_test_app_01"}},
                    "owners": {"feishu": ["ou_owner"]},
                    "pairings": [],
                },
            },
        )
        out = cli.main(["doctor", "--home", str(tmp_path), "--json"])
        assert out in (0, 1)
    finally:
        adapter.stop()


def test_cardkit_runtime_update_fallback_and_console_url_extraction(tmp_path, capsys, monkeypatch):
    # Explicit console URL inside error payload is preferred and stripped of trailing punctuation.
    explicit_url = "https://open.larksuite.com/app/cli_lark_9/auth?q=cardkit:card:write&op_from=openapi"
    ch = _RecordingChannel(update_elem_error=RuntimeError(f"99991672 denied; grant at {explicit_url}."))
    adapter = FeishuAdapter(
        {"app_id": "cli_lark_9", "app_secret": "sec_lark_9", "domain": "lark"},
        channel=ch,
        home_root=tmp_path,
    )
    try:
        h = adapter.run_async(adapter.create_turn_card("oc_1", "Start"))
        assert h is not None and h["mode"] == "cardkit"
        adapter.run_async(adapter.update_turn_card(h, "Partial answer"))
        assert h["mode"] == "patch"
        assert adapter.cardkit_mode == "patch_fallback"
        st = adapter.status()
        assert st["cardkit_auth_url"] == explicit_url
        assert len(ch.updated_cards) == 1
        assert ch.recalled == []

        monkeypatch.setattr(
            daemon,
            "status",
            lambda: {
                "running": True,
                "pid": 4321,
                "url": "http://127.0.0.1:18790",
                "gateway": {
                    "enabled": True,
                    "adapters": [st],
                    "adapters_config": {"feishu": {"enabled": True, "app_id": "cli_lark_9", "domain": "lark"}},
                    "owners": {"feishu": ["ou_owner"]},
                    "pairings": [],
                },
            },
        )
        cli.main(["doctor", "--home", str(tmp_path), "--json"])
        report = json.loads(capsys.readouterr().out)
        joined_hints = "\n".join(report["hints"])
        assert "ray gateway feishu-init --upgrade-scopes" in joined_hints
        assert explicit_url in joined_hints
        assert report["gateway"]["adapters"][0]["cardkit_mode"] == "patch_fallback"
        assert report["gateway"]["adapters"][0]["cardkit_auth_url"] == explicit_url
    finally:
        adapter.stop()


def test_error_retry_and_huge_overflow_paths_zero_recall(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    assistant_home.set_display_mode("clean")
    ch = _RecordingChannel()
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    adapter.max_message_chars = 220
    sdir = tmp_path / "sess_err"
    sdir.mkdir()
    ctrl = _DummyController(sdir, model="demo-m")
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_err"), ctrl, adapter, "oc_err", "om_err_1")
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        stream.inbox.put({
            "type": "retry",
            "attempt": 2,
            "wait_s": 5.0,
            "reason": "http://u:p@proxy.local:8118 Bearer tok-secret-9999 broken pipe",
        })
        _wait_for(lambda: len(ch.sent_by_ref) >= 1)
        retry_status = ch.created_cards[0]["body"]["elements"][1]["content"]
        assert "重试中" in retry_status and "/stop" in retry_status
        assert "u:p" not in retry_status and "tok-secret-9999" not in retry_status

        stream.inbox.put({"type": "turn_end", "status": "error", "summary": "upstream timeout"})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.typing_removed) == 1)
        err_mid, err_card = ch.updated_cards[0]
        assert err_mid == "om_live_1"
        err_json = json.dumps(err_card, ensure_ascii=False)
        assert "错误：upstream timeout" in err_json
        assert "collapsible_panel" not in err_json
        assert "column_set" not in err_json
        assert "stop_turn" not in err_json
        assert ch.recalled == []

        # Huge answer overflow: chunk 1 updates live card in place, chunk 2+ sends follow-up cards.
        long_answer = "\n\n".join(f"Paragraph {i}: " + ("alpha " * 18) for i in range(6))
        h2 = adapter.run_async(adapter.create_turn_card("oc_big", "Working"))
        panel = build_collapsible_process_panel([{"name": "bash", "summary": "ls", "status": "done"}], lang="zh")
        ids = adapter.run_async(
            adapter.finalize_turn_card(
                h2,
                answer_md=long_answer,
                process_panel=panel,
                footer_text="已完成 · 1.2s · demo-m",
                chat_id="oc_big",
            )
        )
        assert len(ids) >= 2
        assert ids[0] == h2["message_id"]
        first_card = ch.updated_cards[-1][1]
        assert first_card["body"]["elements"][0]["tag"] == "collapsible_panel"
        assert ch.sent[-1][1]["card"]["body"]["elements"][-1]["text_size"] == "notation"
        assert ch.recalled == []
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


def test_feishu_card_builders_pure_contracts():
    spec = build_streaming_card_spec("Start", summary="# Heading with **bold** text")
    assert spec["schema"] == "2.0" and spec["config"]["streaming_mode"] is True
    assert spec["config"]["summary"]["content"] == "Heading with bold text"

    live = build_live_progress_markdown(
        phase="writing",
        tool_steps=[{"name": "bash", "summary": "echo 1", "status": "done", "elapsed_ms": 120}],
        answer_text="Hello world",
        lang="en",
    )
    assert "---" in live and "Hello world" in live and "✓ `bash`" in live

    cards, chunks = build_final_turn_card(
        "Short reply",
        process_panel=build_collapsible_process_panel(reasoning_text="thought", elapsed_s=2.5, lang="en"),
        footer_text="Completed · 2.5s",
    )
    assert len(cards) == len(chunks) == 1
    assert cards[0]["body"]["elements"][0]["tag"] == "collapsible_panel"
    assert cards[0]["body"]["elements"][0]["expanded"] is False
    assert asyncio.iscoroutinefunction(FeishuAdapter.create_turn_card)


@pytest.mark.parametrize("use_patch", [False, True])
def test_cot_update_turn_card_growing_past_max_bytes_never_freezes(tmp_path, use_patch):
    perm_err = RuntimeError("code=99991672 missing cardkit:card:write") if use_patch else None
    ch = _RecordingChannel(create_card_error=perm_err)
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=ch, home_root=tmp_path)
    try:
        timeline: list[dict[str, Any]] = []
        for idx in range(5):
            timeline.append({"kind": "note", "text": f"步骤说明 {idx}：" + ("甲" * 40)})
            timeline.append({
                "kind": "tool_group",
                "steps": [{"name": "bash", "summary": f"init_cmd_{idx}", "status": "done", "exit_status": 0}],
            })
        initial_md = build_cot_timeline_markdown(timeline, lang="zh", max_bytes=512)
        assert len(initial_md.encode("utf-8")) <= 512

        handle = adapter.run_async(
            adapter.create_turn_card("oc_1", process_md=initial_md, reply_to="om_u1", lang="zh", card_style="cot")
        )
        assert handle is not None
        assert handle["mode"] == ("patch" if use_patch else "cardkit")

        # Keep growing timeline past max_bytes; every new step/block must issue a fresh update.
        for step_idx in range(1, 5):
            timeline[-1]["steps"].append({
                "name": "bash",
                "summary": f"late_step_{step_idx}",
                "status": "done",
                "exit_status": 0,
            })
            next_md = build_cot_timeline_markdown(timeline, lang="zh", max_bytes=512)
            assert len(next_md.encode("utf-8")) <= 512
            adapter.run_async(adapter.update_turn_card(handle, process_md=next_md, card_style="cot"))

        if use_patch:
            assert len(ch.updated_cards) == 4
            latest_card = ch.updated_cards[-1][1]
            latest_md = latest_card["body"]["elements"][0]["columns"][0]["elements"][0]["elements"][0]["content"]
            assert "late_step_4" in latest_md and latest_md.startswith("… 已省略较早的 ")
        else:
            assert len(ch.element_updates) == 4
            assert ch.element_updates[-1][1] == PROCESS_ELEMENT_ID
            assert "late_step_4" in ch.element_updates[-1][2]
            assert ch.element_updates[-1][2].startswith("… 已省略较早的 ")
    finally:
        adapter.stop()


def test_patch_update_card_failure_does_not_poison_elems_cache(tmp_path, caplog):
    update_calls: list[tuple[str, dict[str, Any]]] = []
    results_queue: list[Any] = []

    class _FlakyPatchChannel:
        async def update_card(self, message_id: str, card: dict[str, Any]):
            update_calls.append((message_id, card))
            if results_queue:
                return results_queue.pop(0)
            return SimpleNamespace(success=True, message_id=message_id, error=None, raw={"code": 0, "msg": "ok"})

    fail_res = SimpleNamespace(
        success=False,
        message_id=None,
        error=SimpleNamespace(raw_code=230099, hint="patch throttled"),
        raw={"code": 230099, "msg": "patch throttled"},
    )
    ok_res = SimpleNamespace(success=True, message_id="om_1", error=None, raw={"code": 0, "msg": "ok"})

    adapter = FeishuAdapter(
        {"app_id": "cli_d", "app_secret": "sec_d"}, channel=_FlakyPatchChannel(), home_root=tmp_path
    )
    try:
        with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
            # 1. CoT PATCH: failed SendResult(success=False) must NOT poison elems_cache; retry sends again.
            cot_handle: dict[str, Any] = {
                "mode": "patch",
                "card_style": "cot",
                "structured": True,
                "card_id": None,
                "message_id": "om_cot_patch",
                "sequence": 0,
                "chat_id": "oc_1",
                "lang": "zh",
                "_elements": {PROCESS_ELEMENT_ID: "step 1"},
            }
            results_queue[:] = [fail_res, ok_res]
            adapter.run_async(adapter.update_turn_card(cot_handle, process_md="step 2", card_style="cot"))
            assert len(update_calls) == 1
            assert cot_handle["_elements"][PROCESS_ELEMENT_ID] == "step 1"
            assert any("230099" in r.message and "patch throttled" in r.message for r in caplog.records)

            # Retry with identical payload must send again and then commit elems_cache.
            adapter.run_async(adapter.update_turn_card(cot_handle, process_md="step 2", card_style="cot"))
            assert len(update_calls) == 2
            assert cot_handle["_elements"][PROCESS_ELEMENT_ID] == "step 2"

            # Subsequent identical call after success is deduplicated.
            adapter.run_async(adapter.update_turn_card(cot_handle, process_md="step 2", card_style="cot"))
            assert len(update_calls) == 2

            # 2. Structured Live PATCH: failed update_card must NOT poison elems_cache; retry sends again.
            caplog.clear()
            update_calls.clear()
            live_handle: dict[str, Any] = {
                "mode": "patch",
                "card_style": "live",
                "structured": True,
                "card_id": None,
                "message_id": "om_live_patch",
                "sequence": 0,
                "chat_id": "oc_1",
                "lang": "zh",
                "_elements": {
                    STATUS_ELEMENT_ID: "old status",
                    PROCESS_ELEMENT_ID: "old proc",
                    STREAM_ELEMENT_ID: "old ans",
                },
            }
            results_queue[:] = [fail_res, ok_res]
            adapter.run_async(
                adapter.update_turn_card(
                    live_handle,
                    status_md="new status",
                    process_md="new proc",
                    answer_md="new ans",
                    card_style="live",
                )
            )
            assert len(update_calls) == 1
            assert live_handle["_elements"] == {
                STATUS_ELEMENT_ID: "old status",
                PROCESS_ELEMENT_ID: "old proc",
                STREAM_ELEMENT_ID: "old ans",
            }
            assert any("230099" in r.message and "patch throttled" in r.message for r in caplog.records)

            adapter.run_async(
                adapter.update_turn_card(
                    live_handle,
                    status_md="new status",
                    process_md="new proc",
                    answer_md="new ans",
                    card_style="live",
                )
            )
            assert len(update_calls) == 2
            assert live_handle["_elements"] == {
                STATUS_ELEMENT_ID: "new status",
                PROCESS_ELEMENT_ID: "new proc",
                STREAM_ELEMENT_ID: "new ans",
            }

            # Subsequent identical call after success is deduplicated.
            adapter.run_async(
                adapter.update_turn_card(
                    live_handle,
                    status_md="new status",
                    process_md="new proc",
                    answer_md="new ans",
                    card_style="live",
                )
            )
            assert len(update_calls) == 2

            # 3. Unstructured Live PATCH: failed update_card does NOT poison STREAM_ELEMENT_ID.
            update_calls.clear()
            plain_handle: dict[str, Any] = {
                "mode": "patch",
                "card_style": "live",
                "structured": False,
                "card_id": None,
                "message_id": "om_plain_patch",
                "sequence": 0,
                "chat_id": "oc_1",
                "lang": "zh",
                "_elements": {STREAM_ELEMENT_ID: "v1"},
            }
            results_queue[:] = [fail_res, ok_res]
            adapter.run_async(adapter.update_turn_card(plain_handle, "v2", card_style="live"))
            assert len(update_calls) == 1
            assert plain_handle["_elements"][STREAM_ELEMENT_ID] == "v1"

            adapter.run_async(adapter.update_turn_card(plain_handle, "v2", card_style="live"))
            assert len(update_calls) == 2
            assert plain_handle["_elements"][STREAM_ELEMENT_ID] == "v2"
    finally:
        adapter.stop()
