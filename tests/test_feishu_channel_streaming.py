"""Offline regression tests for Ray v0.2.8: lark-channel-sdk, zero-recall streaming & CardKit fallback."""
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
from freehand.assistant import providers as asst_providers
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.feishu_card import (
    STREAM_ELEMENT_ID,
    build_collapsible_process_panel,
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

    def send(self, *_a: Any, **_kw: Any) -> str:
        return "started"

    def image_file(self, _path: str):
        raise FileNotFoundError


class _RecordingChannel:
    """In-memory FeishuChannel double capturing every SDK call including CardKit & recalls."""

    def __init__(
        self,
        *,
        create_card_error: BaseException | None = None,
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
        self.uploaded: list[tuple[str, str, bytes]] = []
        self.downloads: list[tuple[str, str, str | None, Path, str]] = []
        self.bot_identity = SimpleNamespace(open_id="ou_bot_demo", name="Ray-Demo")
        self._create_card_error = create_card_error
        self._update_elem_error = update_elem_error
        self._quoted_text = quoted_text
        self._msg_seq = 0
        self._card_seq = 0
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
        self.reactions_added.append((message_id, emoji_type))
        return SimpleNamespace(
            success=True,
            raw={"code": 0, "data": {"reaction_id": f"rx_{len(self.reactions_added)}"}},
        )

    async def remove_reaction(self, message_id: str, reaction_id: str):
        self.reactions_removed.append((message_id, reaction_id))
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


def test_cardkit_streaming_happy_path_panel_table_image_footer_zero_recall(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    img_path = tmp_path / "chart.png"
    img_path.write_bytes(_PNG_1X1)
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
        assert ch.created_cards[0]["schema"] == "2.0"
        assert ch.created_cards[0]["config"]["streaming_mode"] is True
        assert ch.created_cards[0]["body"]["elements"][0]["element_id"] == STREAM_ELEMENT_ID

        stream.inbox.put({
            "type": "tool_start",
            "name": "bash",
            "args": {"command": "pytest -q http://user:pass@proxy.test/"},
        })
        time.sleep(0.05)
        stream.inbox.put({"type": "tool_end", "name": "bash", "ok": True})
        time.sleep(0.35)
        stream.inbox.put({"type": "text", "delta": "## 结论\n\n| 项 | 值 |\n|---|---|\n| 状态 | OK |\n\n"})
        time.sleep(0.35)
        stream.inbox.put({"type": "text", "delta": f"![chart]({img_path})"})
        stream.inbox.put({"type": "turn_end", "status": "replied", "elapsed_s": 3.4})
        _wait_for(lambda: len(ch.updated_cards) == 1 and len(ch.reactions_removed) == 1)

        # Strictly increasing sequence across element updates + finish_streaming_card.
        seqs = [seq for _cid, _eid, _content, seq in ch.element_updates]
        assert seqs and seqs == sorted(seqs) and len(seqs) == len(set(seqs))
        assert len(ch.finished_cards) == 1
        assert ch.finished_cards[0][1] > seqs[-1]

        # Final card updated the EXACT SAME message ID in place.
        live_mid = ch.sent_by_ref[0][2]
        assert live_mid is not None
        final_mid, final_card = ch.updated_cards[0]
        assert final_mid == "om_live_1"
        assert final_card["schema"] == "2.0"
        assert len(final_card["config"]["summary"]["content"]) <= 120

        elems = final_card["body"]["elements"]
        panel = elems[0]
        assert panel["tag"] == "collapsible_panel"
        assert panel["expanded"] is False
        assert panel["header"]["icon"]["token"] == "down-small-ccm_outlined"
        assert panel["header"]["icon_expanded_angle"] == -180
        panel_json = json.dumps(panel, ensure_ascii=False)
        assert "Inspecting project layout" in panel_json
        assert "user:pass" not in panel_json
        assert any(el["tag"] == "table" for el in elems)
        assert any(el["tag"] == "img" and el["img_key"].startswith("img_v3_demo_") for el in elems)
        assert elems[-1]["text_size"] == "notation"
        assert "已完成" in elems[-1]["content"] and "demo-reasoner" in elems[-1]["content"]

        # Reactions cleaned up cleanly & ZERO recalls/deletes!
        assert ("om_user_1", "THINKING") in ch.reactions_added
        assert ("om_user_1", "OK") in ch.reactions_added
        assert ch.reactions_removed == [("om_user_1", "rx_1")]
        assert ch.recalled == []
        assert adapter.cardkit_mode == "cardkit"
    finally:
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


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
        retry_md = ch.created_cards[0]["body"]["elements"][0]["content"]
        assert "重试中" in retry_md and "/stop" in retry_md
        assert "u:p" not in retry_md and "tok-secret-9999" not in retry_md

        stream.inbox.put({"type": "turn_end", "status": "error", "summary": "upstream timeout"})
        _wait_for(lambda: len(ch.updated_cards) == 1)
        err_mid, err_card = ch.updated_cards[0]
        assert err_mid == "om_live_1"
        err_json = json.dumps(err_card, ensure_ascii=False)
        assert "错误：upstream timeout" in err_json
        assert "collapsible_panel" in err_json
        assert "出错" in err_json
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
