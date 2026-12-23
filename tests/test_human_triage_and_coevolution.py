"""Tests for Ray v0.2.13: burst coalescing, busy 3-way triage, cognitive elevation, and concentric idle learning."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fake_providers import FakeChat
from freehand import server, session
from freehand.assistant import episodes, ideas as ideas_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import reflection
from freehand.assistant import scheduler as sched_mod
from freehand.gateway import triage
from freehand.gateway.manager import GatewayManager, _DeliveryStream
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage
from repl_driver import wait_until


class _RecordingAdapter:
    def __init__(self, platform: str = "feishu", *, live_turn_card: bool = False) -> None:
        self.platform = platform
        self.max_message_chars = 3800
        self.supports_edit = True
        self.supports_live_turn_card = live_turn_card
        self.thinking_emoji = "Typing" if platform == "feishu" else "THINKING"
        self.lock = threading.Lock()
        self.sent: list[OutboundMessage] = []
        self.edited: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str, str]] = []
        self.unreactions: list[tuple[str, str, str, str]] = []
        self.cards_created: list[dict[str, Any]] = []
        self.cards_updated: list[dict[str, Any]] = []
        self._seq = 0

    def start(self, on_message) -> None:
        return None

    def stop(self) -> None:
        return None

    def send(self, msg: OutboundMessage) -> str:
        with self.lock:
            self._seq += 1
            self.sent.append(msg)
            return f"out-{self._seq}"

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        with self.lock:
            self.edited.append((chat_id, message_id, text))
        return True

    def delete(self, chat_id: str, message_id: str) -> bool:
        with self.lock:
            self.deleted.append((chat_id, message_id))
        return True

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        with self.lock:
            self.reactions.append((chat_id, message_id, emoji))
        return True

    def last_reaction_id(self, message_id: str, emoji: str = "") -> str:
        return f"rid-{message_id}"

    def unreact(self, chat_id: str, message_id: str, emoji: str = "", reaction_id: str = "") -> bool:
        with self.lock:
            self.unreactions.append((chat_id, message_id, emoji, reaction_id))
        return True

    def create_turn_card(
        self,
        chat_id: str,
        initial_text: str = "",
        *,
        reply_to: str = "",
        summary: str = "",
        status_md: str = "",
        process_md: str = "",
        answer_md: str | None = None,
        stop_value: dict[str, Any] | None = None,
        lang: str = "",
        card_style: str = "cot",
    ) -> dict[str, Any]:
        with self.lock:
            self._seq += 1
            handle = {"message_id": f"card-{self._seq}", "mode": "cardkit"}
            self.cards_created.append({
                "handle": handle,
                "process_md": process_md,
                "initial_text": initial_text,
                "card_style": card_style,
            })
            return handle

    def update_turn_card(
        self,
        handle: dict[str, Any],
        live_md: str,
        *,
        status_md: str = "",
        process_md: str = "",
        answer_md: str | None = None,
    ) -> bool:
        with self.lock:
            self.cards_updated.append({"handle": handle, "live_md": live_md, "process_md": process_md})
        return True

    def finalize_cot_card(self, handle: dict[str, Any], *, title: str, process_md: str, lang: str = "") -> bool:
        with self.lock:
            self.cards_updated.append({"handle": handle, "title": title, "process_md": process_md, "final": True})
        return True

    def status(self) -> dict[str, Any]:
        return {"platform": self.platform, "state": "connected"}


class _RecordingController:
    def __init__(self, sdir: Path, *, busy: bool = False, tool_count: int = 0) -> None:
        self.dir = sdir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.listeners: list[Any] = []
        self.busy = busy
        self.retry: dict[str, Any] | None = None
        self.asked_at = time.time()
        self.active_turn_text = "Fixing gateway reconnect loop"
        self.active_tool_count = tool_count
        self.active_recent_steps = ["pytest -q tests/test_gateway.py"]
        self.agent = SimpleNamespace(cfg={"provider": "openai-chat", "model": "mock-m"})
        self.sent_calls: list[dict[str, Any]] = []
        self.side_exchanges: list[tuple[str, str, str]] = []
        self.send_outcome = "queued" if busy else "started"
        self.on_send: Any = None

    def send(
        self,
        text: str,
        images: list[tuple[str, bytes]] | None = None,
        mode: str = "steer",
        *,
        source: str = "",
        origin: dict[str, str] | None = None,
    ) -> str:
        with self.lock:
            self.sent_calls.append({
                "text": text,
                "images": list(images or []),
                "mode": mode,
                "source": source,
                "origin": dict(origin) if origin else None,
            })
        if callable(self.on_send):
            return self.on_send(text, mode)
        return self.send_outcome

    def record_side_exchange(self, user_text: str, reply_text: str, *, source: str = "") -> None:
        with self.lock:
            self.side_exchanges.append((user_text, reply_text, source))

    def image_file(self, _path: str):
        raise FileNotFoundError


class _StubHub:
    def __init__(self, ctrl: Any) -> None:
        self.controllers = {ctrl.dir.name: ctrl}
        self._ctrl = ctrl

    def ensure_assistant_session(self) -> Any:
        return self._ctrl

    def controller(self, _sid: str) -> Any:
        return self._ctrl

    def expand(self, _ctrl: Any, text: str) -> str:
        return text


# ---- 1. triage._prefer_zh --------------------------------------------------------------------------------------- #


def test_triage_prefer_zh_respects_env_cjk_and_fallback(monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    assert triage._prefer_zh("hello world") is True
    monkeypatch.setenv("RAY_LANG", "zh-CN")
    assert triage._prefer_zh("hello world") is True

    monkeypatch.setenv("RAY_LANG", "en")
    assert triage._prefer_zh("你好世界") is False
    monkeypatch.setenv("RAY_LANG", "en-US")
    assert triage._prefer_zh("改代码记得提PR") is False

    monkeypatch.delenv("RAY_LANG", raising=False)
    monkeypatch.setattr("freehand.gateway.triage.i18n.is_zh", lambda: False)
    assert triage._prefer_zh("请帮我看看这个方案") is True
    assert triage._prefer_zh("plain ascii question") is False

    monkeypatch.setattr("freehand.gateway.triage.i18n.is_zh", lambda: True)
    assert triage._prefer_zh("plain ascii question") is True


# ---- 2. triage._parse_triage_json ------------------------------------------------------------------------------- #


def test_triage_parse_json_variants_and_strict_validation():
    assert triage._parse_triage_json('{"route":"steer","ack":"ok","reply":""}') == {
        "route": "steer",
        "ack": "ok",
        "reply": "",
    }
    fenced = 'Here is my decision:\n```json\n{"route": "quick_reply", "ack": "", "reply": "Yes, go ahead."}\n```\nDone.'
    assert triage._parse_triage_json(fenced) == {
        "route": "quick_reply",
        "ack": "",
        "reply": "Yes, go ahead.",
    }
    prosed = 'Sure! {"route": "defer", "ack": "Noted {later}", "reply": ""} thanks!'
    assert triage._parse_triage_json(prosed) == {
        "route": "defer",
        "ack": "Noted {later}",
        "reply": "",
    }
    assert triage._parse_triage_json('{"route":"invalid","ack":"x","reply":""}') is None
    assert triage._parse_triage_json('{"route":"quick_reply","ack":"ok","reply":"   "}') is None
    assert triage._parse_triage_json("not json at all") is None
    assert triage._parse_triage_json("") is None


# ---- 3. triage.classify_and_maybe_reply ------------------------------------------------------------------------- #


def test_triage_classify_runner_bridge_isolation_fakechat_and_timeout(tmp_path):
    ctrl = _RecordingController(tmp_path / "sess")
    seen_prompts: list[str] = []

    def _runner(prompt: str) -> str:
        seen_prompts.append(prompt)
        return '{"route":"quick_reply","ack":"","reply":"Direct answer!"}'

    res = triage.classify_and_maybe_reply(
        ctrl,
        "Can this integrate with AIHOT directly?",
        active_turn_text="Refactor retry logic",
        active_tool_count=2,
        active_recent_steps=["git status", "pytest -q"],
        recalled_context="<recalled-memory>AIHOT uses JSON webhook</recalled-memory>",
        runner=_runner,
    )
    assert res == {"route": "quick_reply", "ack": "", "reply": "Direct answer!"}
    assert "Refactor retry logic" in seen_prompts[0]
    assert "AIHOT uses JSON webhook" in seen_prompts[0]
    assert "Can this integrate with AIHOT directly?" in seen_prompts[0]

    # subscription_bridge config must force replay + low effort and drop Parked-MCP session_id.
    bridge_cfg = {
        "provider": "openai-chat",
        "model": "agy-sub/gemini-4-neon",
        "auth": "api_key",
        "profile_auth": "subscription_bridge",
        "api_base": "http://127.0.0.1:18790/api/bridge/v1",
        "reasoning_effort": "xhigh",
        "request_extra": {"freehand_bridge": {"profile": "local-agy", "engine": "parked-mcp", "session_id": "s-1"}},
    }
    iso = triage._build_triage_agent_cfg(bridge_cfg, str(tmp_path), timeout_s=8.0)
    assert iso["reasoning_effort"] == "low"
    assert iso["max_turns"] == 1
    assert iso["max_output_tokens"] == 1024
    assert iso["status_line"] is False and iso["progress_updates"] is False
    assert iso["request_extra"]["engine"] == "replay"
    assert iso["request_extra"]["effort"] == "low"
    assert iso["request_extra"]["freehand_bridge"]["engine"] == "replay"
    assert iso["request_extra"]["freehand_bridge"]["effort"] == "low"
    assert "session_id" not in iso["request_extra"]["freehand_bridge"]

    # Real FakeChat side-channel call must send tools=[] and parse JSON reply.
    srv = FakeChat([{"content": '```json\n{"route":"steer","ack":"收到啦","reply":""}\n```'}])
    try:
        real_ctrl = SimpleNamespace(
            dir=tmp_path / "real-sess",
            agent=SimpleNamespace(cfg={
                "provider": "openai-chat",
                "model": "mock-chat",
                "api_base": srv.url,
                "auth": "none",
            }),
        )
        out = triage.classify_and_maybe_reply(
            real_ctrl,
            "改代码记得提PR",
            active_turn_text="修复重试逻辑",
            active_tool_count=1,
            timeout_s=5.0,
        )
        assert out == {"route": "steer", "ack": "收到啦", "reply": ""}
        assert len(srv.requests) == 1
        assert srv.requests[0].get("tools") == []
    finally:
        srv.close()

    # Timeout fail-safe returns None promptly.
    release = threading.Event()

    def _slow(_prompt: str) -> str:
        release.wait(timeout=3.0)
        return '{"route":"steer","ack":"late","reply":""}'

    t0 = time.monotonic()
    timed = triage.classify_and_maybe_reply(ctrl, "hi", timeout_s=0.1, runner=_slow)
    assert timed is None
    assert (time.monotonic() - t0) < 1.0
    release.set()


# ---- 4. GatewayManager idle burst coalescing -------------------------------------------------------------------- #


def test_gateway_burst_coalescing_bypasses_and_stop_cleanup(tmp_path):
    ctrl = _RecordingController(tmp_path / "sess_burst", busy=False)
    adapter = _RecordingAdapter("feishu")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_1")
    store.allow_owner("local", "owner-l")

    # Production default (no explicit adapters, started=True) is 1.2s for IM platforms, 0.0s for local/email.
    prod_gw = GatewayManager(_StubHub(ctrl), store=store)
    prod_gw.started = True
    assert prod_gw._resolve_debounce_s("feishu") == pytest.approx(1.2)
    assert prod_gw._resolve_debounce_s("local") == 0.0
    assert prod_gw._resolve_debounce_s("email") == 0.0

    # Explicit adapters default to 0.0s for backward compatibility with unit tests.
    compat_gw = GatewayManager(_StubHub(ctrl), store=store, adapters={"feishu": adapter})
    compat_gw.started = True
    assert compat_gw._resolve_debounce_s("feishu") == 0.0

    # Explicit debounce_s=0.12 merges 3 rapid short bubbles with "\n" and latest message_id.
    gw = GatewayManager(
        _StubHub(ctrl),
        store=store,
        adapters={"feishu": adapter, "local": _RecordingAdapter("local")},
        debounce_s=0.12,
    )
    gw.started = True
    try:
        for idx, text in enumerate(("第一句", "第二句", "第三句"), start=1):
            res = gw.handle_inbound(InboundMessage(
                platform="feishu",
                chat_id="oc_1",
                sender_id="ou_1",
                is_dm=True,
                text=text,
                message_id=f"om_b{idx}",
            ))
            assert res["status"] == "coalescing"
            time.sleep(0.03)
        wait_until(lambda: len(ctrl.sent_calls) == 1, timeout=3.0)
        call = ctrl.sent_calls[0]
        assert "第一句\n第二句\n第三句" in call["text"]
        assert call["origin"]["reply_to"] == "om_b3"

        # Bypass: local platform.
        r_local = gw.handle_inbound(InboundMessage(
            platform="local", chat_id="dm-l", sender_id="owner-l", is_dm=True, text="hi", message_id="ml-1",
        ))
        assert r_local["status"] == "started"

        # Bypass: long text (>= 200 chars).
        r_long = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_1", sender_id="ou_1", is_dm=True, text="x" * 205, message_id="om_long",
        ))
        assert r_long["status"] == "started"

        # Bypass: attachment.
        r_att = gw.handle_inbound(InboundMessage(
            platform="feishu",
            chat_id="oc_1",
            sender_id="ou_1",
            is_dm=True,
            text="see file",
            message_id="om_att",
            attachments=[Attachment(kind="file", name="note.txt", data=b"hello")],
        ))
        assert r_att["status"] == "started"

        # Bypass: busy controller.
        ctrl.busy = True
        ctrl.send_outcome = "queued"
        ctrl.active_tool_count = 0
        ctrl.asked_at = time.time()
        r_busy = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_1", sender_id="ou_1", is_dm=True, text="short", message_id="om_busy",
        ))
        assert r_busy["status"] == "queued"

        # Pending burst timer is cancelled cleanly on stop().
        ctrl.busy = False
        ctrl.send_outcome = "started"
        before_stop = len(ctrl.sent_calls)
        r_pend = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_1", sender_id="ou_1", is_dm=True, text="will cancel", message_id="om_c",
        ))
        assert r_pend["status"] == "coalescing"
        gw.stop()
        time.sleep(0.2)
        assert len(ctrl.sent_calls) == before_stop
    finally:
        gw.stop()


# ---- 5. GatewayManager busy 3-way triage & post-turn side note flush ------------------------------------------- #


def test_gateway_busy_triage_steer_cot_note_defer_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    sdir = tmp_path / "sess_triage"
    ctrl = _RecordingController(sdir, busy=True, tool_count=1)
    ctrl.asked_at = time.time() - 12.0
    adapter = _RecordingAdapter("feishu", live_turn_card=True)
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_1")

    next_decision: list[Any] = []

    def _triage_fn(*_a, **_kw):
        item = next_decision.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    gw = GatewayManager(
        _StubHub(ctrl),
        store=store,
        adapters={"feishu": adapter},
        triage_fn=_triage_fn,
    )
    key = (sdir.name, "feishu", "oc_t")
    stream = _DeliveryStream(gw, key, ctrl, adapter, "oc_t", "om_init")
    stream.started_at = time.monotonic() - 12.0
    gw._deliveries[key] = stream
    stream.start()
    try:
        # 5a. steer: folds into running turn, adds CoT steered_note, sends warm ack (not cold queued banner).
        next_decision.append({"route": "steer", "ack": "", "reply": ""})
        r_steer = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_t", sender_id="ou_1", is_dm=True,
            text="改代码记得提PR", message_id="om_steer",
        ))
        assert r_steer["status"] == "triaging"
        wait_until(lambda: len(ctrl.sent_calls) == 1 and len(adapter.sent) == 1, timeout=3.0)
        assert ctrl.sent_calls[0]["mode"] == "steer"
        assert "已补充进当前任务" in adapter.sent[0].text
        assert "加入队列" not in adapter.sent[0].text
        wait_until(lambda: any("已听取补充：改代码记得提PR" in c.get("process_md", "")
                               for c in (adapter.cards_created + adapter.cards_updated)), timeout=3.0)

        # 5b. defer: calls send(mode="queue") and sends warm defer ack.
        next_decision.append({"route": "defer", "ack": "", "reply": ""})
        r_defer = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_t", sender_id="ou_1", is_dm=True,
            text="顺便帮我重构日志模块", message_id="om_defer",
        ))
        assert r_defer["status"] == "triaging"
        wait_until(lambda: len(ctrl.sent_calls) == 2 and len(adapter.sent) == 2, timeout=3.0)
        assert ctrl.sent_calls[1]["mode"] == "queue"
        assert "单独处理" in adapter.sent[1].text

        # 5c. Exception/None fallback fails safe to steer.
        next_decision.append(RuntimeError("classifier boom"))
        r_err = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_t", sender_id="ou_1", is_dm=True,
            text="补充一条约束", message_id="om_err",
        ))
        assert r_err["status"] == "triaging"
        wait_until(lambda: len(ctrl.sent_calls) == 3, timeout=3.0)
        assert ctrl.sent_calls[2]["mode"] == "steer"

        # 5d. Turn finishes mid-triage: starts fresh _DeliveryStream and sends zero spurious ack.
        def _finish_during_triage(*_a, **_kw):
            ctrl.busy = False
            ctrl.send_outcome = "started"
            return {"route": "defer", "ack": "should not send", "reply": ""}

        gw._triage_fn = _finish_during_triage
        ctrl.busy = True
        sent_before = len(adapter.sent)
        r_race = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_t", sender_id="ou_1", is_dm=True,
            text="新的独立问题", message_id="om_race",
        ))
        assert r_race["status"] == "triaging"
        wait_until(lambda: len(ctrl.sent_calls) == 4, timeout=3.0)
        time.sleep(0.1)
        assert ctrl.sent_calls[3]["mode"] == "steer"
        assert len(adapter.sent) == sent_before
        with gw._lock:
            assert gw._deliveries.get(key) is not stream
    finally:
        gw.stop()


def test_gateway_busy_quick_reply_real_controller_persists_episode_and_flushes_note_after_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    entered = threading.Event()
    release = threading.Event()

    def _slow_first(_body):
        entered.set()
        release.wait(timeout=5.0)
        return {"content": "FIRST_TASK_DONE"}

    srv = FakeChat([_slow_first, {"content": "SECOND_TASK_OK"}])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    adapter = _RecordingAdapter("feishu")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_1")
    gw = GatewayManager(
        hub,
        store=store,
        adapters={"feishu": adapter},
        triage_fn=lambda *_a, **_kw: {
            "route": "quick_reply",
            "ack": "",
            "reply": "更适合直接由我通过统一脚本接入。",
        },
    )
    hub.gateway = gw
    gw.start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        r1 = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_q", sender_id="ou_1", is_dm=True,
            text="执行一个耗时任务", message_id="om_1",
        ))
        assert r1["status"] == "started"
        assert entered.wait(timeout=5.0)

        canon = hub.ensure_assistant_session()
        canon.asked_at = time.time() - 10.0
        r2 = gw.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_q", sender_id="ou_1", is_dm=True,
            text="能接进 AIHOT 那是不是你帮我更好", message_id="om_2",
        ))
        assert r2["status"] == "triaging"
        wait_until(
            lambda: any("更适合直接由我通过统一脚本接入。" in m.text for m in adapter.sent),
            timeout=3.0,
        )
        wait_until(
            lambda: any(mid == "om_2" for _cid, mid, _emoji, _rid in adapter.unreactions),
            timeout=3.0,
        )
        # Side note MUST NOT be injected mid-turn (prompt cache safety).
        assert not any("[Side Q&A handled while busy]" in json.dumps(it, ensure_ascii=False)
                       for it in canon.agent.items)
        # Side exchange IS persisted immediately in episodes.sqlite with epoch_id=0.
        ep_store = episodes.EpisodeStore(assistant_home.episodes_db_path())
        rec = next(e for e in ep_store.recent(limit=5, session_id=canon.dir.name) if e["epoch_id"] == 0)
        assert "AIHOT" in rec["user_text"]
        assert "更适合直接由我通过统一脚本接入" in rec["assistant_text"]
        assert rec["source"] == "gateway:feishu:side"

        # Finish active turn -> pending side note is flushed AFTER turn ends.
        release.set()
        wait_until(lambda: not canon.busy, timeout=10.0)
        assert any("[Side Q&A handled while busy]" in json.dumps(it, ensure_ascii=False)
                   for it in canon.agent.items)
        wait_until(lambda: any("FIRST_TASK_DONE" in m.text for m in adapter.sent), timeout=5.0)
    finally:
        release.set()
        gw.stop()
        httpd.server_close()
        srv.close()


def test_gateway_fallback_busy_notice_auto_localizes_cjk_when_ray_lang_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("RAY_LANG", raising=False)
    monkeypatch.setattr("freehand.gateway.triage.i18n.is_zh", lambda: False)
    sdir = tmp_path / "sess_fb"
    ctrl = _RecordingController(sdir, busy=True, tool_count=0)
    ctrl.asked_at = time.time() - 25.0
    adapter = _RecordingAdapter("feishu")
    store = ChannelStore(tmp_path / "ch.json")
    store.allow_owner("feishu", "ou_1")
    gw = GatewayManager(_StubHub(ctrl), store=store, adapters={"feishu": adapter}, busy_triage=False)
    key = (sdir.name, "feishu", "oc_fb")
    stream = _DeliveryStream(gw, key, ctrl, adapter, "oc_fb", "om_0")
    stream.started_at = time.monotonic() - 25.0
    gw._deliveries[key] = stream
    res = gw.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_fb", sender_id="ou_1", is_dm=True,
        text="顺便问一下进展", message_id="om_fb",
    ))
    assert res["status"] == "queued"
    assert len(adapter.sent) == 1
    assert "仍在处理中" in adapter.sent[0].text


# ---- 6. Cognitive elevation ethos in SELF.md & problem-solving ------------------------------------------------- #


def test_cognitive_elevation_ethos_zh_and_en():
    assert "认知伙伴与双向共进" in assistant_home.DEFAULT_SELF_MD
    assert "1–3 个主人可能没注意到的盲区" in assistant_home.DEFAULT_SELF_MD
    assert "Cognitive Partner & Co-Evolution" in assistant_home.DEFAULT_SELF_MD_EN
    assert "1-3 blind spots" in assistant_home.DEFAULT_SELF_MD_EN

    assert "交付前认知拔高自检" in assistant_home.DEFAULT_STARTER_SKILLS["problem-solving"]
    assert "Pre-delivery cognitive elevation check" in assistant_home.DEFAULT_STARTER_SKILLS_EN["problem-solving"]


# ---- 7. Concentric idle learning (check_idle_explore & rotation) ------------------------------------------------ #


def test_check_idle_explore_tier1_tier2_rotation_and_scheduler_mark(tmp_path, capsys, monkeypatch):
    root = tmp_path / "ray-home"
    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    now = 1_800_000_000.0

    # Fresh bootstrapped home (only placeholder MAP.md links, zero real topics/episodes) skips quietly.
    assert sched_mod.check_idle_explore(root, now_ts=now) == 1
    assert capsys.readouterr().out == ""

    # Tier 1 backwards compatibility: open idea emits mode="idea".
    idea_store = ideas_mod.IdeaStore(root / "ideas.sqlite")
    idea = idea_store.add("Optimize recall ranking", body="Test weighting", tags="perf", priority=2)
    assert sched_mod.check_idle_explore(root, now_ts=now) == 0
    out_idea = json.loads(capsys.readouterr().out)
    assert out_idea["mode"] == "idea"
    assert out_idea["id"] == idea["id"] and out_idea["title"] == "Optimize recall ranking"
    idea_store.update(idea["id"], status="done")

    # Episodes-only (no topics/*.md yet) synthesizes recent-focus.
    ep_store = episodes.EpisodeStore(root / "episodes.sqlite")
    ep_store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=1,
        user_text="Tuning feishu streaming latency",
        assistant_text="Switched to diff-only updates",
        timestamp=now - 3600.0,
    )
    assert sched_mod.check_idle_explore(root, now_ts=now) == 0
    out_ep = json.loads(capsys.readouterr().out)
    assert out_ep["mode"] == "focus_expand" and out_ep["topic_slug"] == "recent-focus"
    assert out_ep["recent_signals"]

    # Add active topics + superseded topic; superseded must be ignored.
    (root / "topics" / "alpha-old.md").write_text("# Alpha Old\nLegacy approach.\n", encoding="utf-8")
    (root / "topics" / "alpha-new.md").write_text(
        "---\nsupersedes: [[alpha-old]]\n---\n# Alpha New\nModern streaming setup; see [[beta-core]].\n",
        encoding="utf-8",
    )
    (root / "topics" / "beta-core.md").write_text(
        "# Beta Core\nCore architecture hub linked with [[alpha-new]].\n",
        encoding="utf-8",
    )
    assert sched_mod.check_idle_explore(root, now_ts=now) == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["mode"] == "focus_expand"
    assert p1["topic_slug"] in ("alpha-new", "beta-core")
    assert p1["topic_slug"] != "alpha-old"
    first_slug = p1["topic_slug"]
    other_slug = "beta-core" if first_slug == "alpha-new" else "alpha-new"

    # Mark first studied -> respects 4h cooldown.
    assistant_home.mark_focus_topic_studied(first_slug, home_root=root, now_ts=now)
    assert sched_mod.check_idle_explore(root, now_ts=now + 1000.0) == 1
    assert capsys.readouterr().out == ""

    # Widened nudge_cooldown_factor extends cooldown beyond 4h.
    assistant_home.set_quiet_mode(hours=0.0, home_root=root, now_ts=now)
    assistant_home.atomic_write_json(
        root / "assistant.json",
        {**assistant_home._read_json(root / "assistant.json"), "nudge_cooldown_factor": 2.0},
    )
    assert sched_mod.check_idle_explore(root, now_ts=now + 15000.0) == 1
    assert capsys.readouterr().out == ""

    # Reset factor & advance past 4h -> rotates to unstudied active topic.
    assistant_home.atomic_write_json(
        root / "assistant.json",
        {**assistant_home._read_json(root / "assistant.json"), "nudge_cooldown_factor": 1.0},
    )
    assert sched_mod.check_idle_explore(root, now_ts=now + 14500.0) == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["mode"] == "focus_expand" and p2["topic_slug"] == other_slug

    # SchedulerManager dispatch marks focus_expand topic studied automatically.
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(root))
    spawned: list[str] = []

    class _FakeWorkers:
        def spawn(self, prompt: str, **_kw):
            spawned.append(prompt)
            return {"id": "w-1", "session_id": "s-1", "status": "running"}

    sched_mgr = sched_mod.SchedulerManager(
        SimpleNamespace(workers=_FakeWorkers(), gateway=None),
        db_path=root / "schedules.sqlite",
    )
    installed = sched_mgr.install_living_presets(enable=True)
    idle_sched = next(s for s in installed["created"] if s["name"] == "idle-explore")
    assert "focus_expand" in idle_sched["prompt"]
    payload_str = json.dumps({"mode": "focus_expand", "topic_slug": other_slug, "topic_title": "Other"})
    monkeypatch.setattr(sched_mod, "_run_check_cmd", lambda *_a, **_kw: (True, 0, payload_str))
    sched_mgr.trigger_schedule(idle_sched["id"], wait=False)
    assert spawned and "focus_expand" in spawned[0]
    st = assistant_home.get_focus_learning_state(root)
    assert other_slug in st["topics"] and st["last_run_ts"] > 0.0


# ---- 8. reflection.py prompts (zh & en) ------------------------------------------------------------------------ #


def test_reflection_prompts_include_focus_blind_spots_and_outer_ring_tags(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-refl")
    ctx = {
        "date": "2026-12-23",
        "week": "2026-W52",
        "episodes": [{"id": 1, "session_id": "s1", "epoch_id": 1, "turn_index": 1, "user_text": "u",
                      "assistant_text": "a", "tool_summary": ""}],
        "workers": [],
        "journals": [{"date": "2026-12-22", "path": "/tmp/j.md", "content": "note"}],
        "ideas": [],
    }
    for tier in ("light", "daily", "weekly"):
        p_zh = reflection.build_reflection_prompt(tier, home, ctx, lang="zh")
        assert "--tags focus-expand,co-evolve" in p_zh
        assert "盲区" in p_zh and "高杠杆" in p_zh
        p_en = reflection.build_reflection_prompt(tier, home, ctx, lang="en")
        assert "--tags focus-expand,co-evolve" in p_en
        assert "blind spots" in p_en and "high-leverage" in p_en
def test_focus_expand_filters_internal_episodes_and_channel_tags(tmp_path, capsys):
    root = tmp_path / "ray-clean-signals"
    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    now = 1_800_000_000.0

    ep_store = episodes.EpisodeStore(root / "episodes.sqlite")
    # Only internal system episodes and no topics -> must skip quietly instead of synthesizing recent-focus.
    ep_store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=1,
        source="worker-handback:abc1234567",
        user_text="[worker-handback] 1 background worker(s) finished. (Origin channel: feishu:oc_1)",
        assistant_text="Completed background check for feishu and ray.",
        timestamp=now - 60.0,
    )
    ep_store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=2,
        source="canonical",
        user_text="[worker-handback] Legacy unlabeled handback text",
        assistant_text="Summary",
        timestamp=now - 50.0,
    )
    ep_store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=3,
        source="secret-card:sc-1",
        user_text="[secret-card-saved] Updated provider key",
        assistant_text="Saved",
        timestamp=now - 40.0,
    )
    assert sched_mod.check_idle_explore(root, now_ts=now) == 1
    assert capsys.readouterr().out == ""

    # Real Feishu owner message wrapped in recalled-memory + channel tag about kernel QA (not feishu/ray).
    ep_store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=4,
        source="gateway:feishu",
        user_text=(
            "<recalled-memory>\n- feishu-collab: Feishu bot notes\n</recalled-memory>\n"
            "[channel: feishu | secret-card: ray gateway secret-card]\n"
            "Please audit kernel panic crash dumps on desktop OS."
        ),
        assistant_text="Checking desktop OS kernel panic logs.",
        timestamp=now - 30.0,
    )
    (root / "topics" / "feishu-collab.md").write_text(
        "---\naliases:\n  - feishu\n  - ray\n---\n# Feishu Collab\nBot collab guide.\n",
        encoding="utf-8",
    )
    (root / "topics" / "kernel-qa.md").write_text(
        "---\naliases:\n  - kernel\n  - desktop OS\n---\n# Kernel QA\nCrash dump triage.\n",
        encoding="utf-8",
    )

    assert sched_mod.check_idle_explore(root, now_ts=now) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "focus_expand"
    assert payload["topic_slug"] == "kernel-qa"
    assert len(payload["recent_signals"]) == 1
    sig = payload["recent_signals"][0]
    assert "[worker-handback]" not in sig
    assert "[channel:" not in sig
    assert "<recalled-memory>" not in sig
    assert "Please audit kernel panic crash dumps on desktop OS." in sig


def test_legacy_living_idle_explore_prompt_migrates_safely(tmp_path):
    db_path = tmp_path / "schedules.sqlite"
    mgr_init = sched_mod.SchedulerManager(None, db_path=db_path)
    legacy_prompt = (
        "Silently explore and advance the top open idea shown in `[Pre-filter output]`.\n"
        "- Update its status/notes via `ray ideas update <id> --status exploring` or `done <id>`.\n"
        "- Record genuinely durable insights in `MEMORY.md` / `topics/` / `MAP.md` (`[[links]]`).\n"
        "- ONLY call `ray notify \"...\"` if you produce a concrete, high-value result worth interrupting "
        "the owner; for low-urgency notes, queue a single-surface mention with `ray notify \"...\" --mention` instead."
    )
    living = mgr_init.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=1800.0,
        prompt=legacy_prompt,
        target="worker",
        handback="on_error",
        metadata={"preset": "living"},
        enabled=True,
    )
    custom_living = mgr_init.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=3600.0,
        prompt="Custom owner idle exploration instructions.",
        target="worker",
        handback="on_error",
        metadata={"preset": "living"},
        enabled=True,
    )
    non_living = mgr_init.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=3600.0,
        prompt=legacy_prompt,
        target="worker",
        handback="always",
        metadata={},
        enabled=True,
    )

    # install_living_presets() on an already-enabled legacy DB must also run the migration immediately.
    mgr_reopened = sched_mod.SchedulerManager(None, db_path=db_path)
    preset_res = mgr_reopened.install_living_presets(enable=True)
    idle_kept = next(s for s in preset_res["existing"] if s["id"] == living["id"])
    assert 'mode == "focus_expand"' in idle_kept["prompt"]
    upgraded = mgr_reopened.get_schedule(living["id"])
    assert 'mode == "focus_expand"' in upgraded["prompt"]
    assert 'mode == "idea"' in upgraded["prompt"]
    assert upgraded["handback"] == "on_error"
    assert upgraded["enabled"] is True

    # Custom prompt and non-living schedule must remain untouched.
    assert mgr_reopened.get_schedule(custom_living["id"])["prompt"] == "Custom owner idle exploration instructions."
    assert mgr_reopened.get_schedule(non_living["id"])["prompt"] == legacy_prompt

    # Idempotent on subsequent opens (updated_at unchanged).
    first_updated_at = upgraded["updated_at"]
    mgr_again = sched_mod.SchedulerManager(None, db_path=db_path)
    assert mgr_again.get_schedule(living["id"])["updated_at"] == first_updated_at


def _make_legacy_idle_explore_prompt(ideas_cli: str, notify_cli: str) -> str:
    return (
        "Silently explore and advance the top open idea shown in `[Pre-filter output]`.\n"
        f"- Update its status/notes via `{ideas_cli} update <id> --status exploring` or `done <id>`.\n"
        "- Record genuinely durable insights in `MEMORY.md` / `topics/` / `MAP.md` (`[[links]]`).\n"
        f'- ONLY call `{notify_cli} "..."` if you produce a concrete, high-value result worth '
        "interrupting the owner; for low-urgency notes, queue a single-surface mention with "
        f'`{notify_cli} "..." --mention` instead.'
    )


def test_legacy_idle_explore_matcher_and_migration_accepts_exact_variants(tmp_path, monkeypatch):
    variants = [
        _make_legacy_idle_explore_prompt("ray ideas", "ray notify"),
        _make_legacy_idle_explore_prompt("freehand ideas", "freehand notify"),
        _make_legacy_idle_explore_prompt("freehand-wx ideas", "freehand-wx notify"),
        _make_legacy_idle_explore_prompt("ray ideas", "ray notify").replace("\n", " \t\r\n") + "  \r\n",
        _make_legacy_idle_explore_prompt("/opt/ray/bin/freehand ideas", "/opt/ray/bin/freehand notify"),
        _make_legacy_idle_explore_prompt(
            "'/Users/alice/My Apps/bin/ray' ideas",
            "'/Users/alice/My Apps/bin/ray' notify",
        ),
        _make_legacy_idle_explore_prompt(
            "/usr/bin/python3 -m freehand ideas",
            "/usr/bin/python3 -m freehand notify",
        ),
        _make_legacy_idle_explore_prompt(
            assistant_home.ideas_cli_command(),
            assistant_home.notify_cli_command(),
        ),
    ]
    for prompt in variants:
        assert sched_mod._is_legacy_idle_explore_prompt(prompt) is True

    monkeypatch.setattr(assistant_home, "ideas_cli_command", lambda: "/opt/custom/my-ray-bin ideas")
    monkeypatch.setattr(assistant_home, "notify_cli_command", lambda: "/opt/custom/my-ray-bin notify")
    custom_runtime_prompt = _make_legacy_idle_explore_prompt(
        "/opt/custom/my-ray-bin ideas",
        "/opt/custom/my-ray-bin notify",
    )
    assert sched_mod._is_legacy_idle_explore_prompt(custom_runtime_prompt) is True
    variants.append(custom_runtime_prompt)

    db_path = tmp_path / "schedules.sqlite"
    mgr_init = sched_mod.SchedulerManager(None, db_path=db_path)
    created_ids = [
        mgr_init.add_schedule(
            name="idle-explore",
            kind="heartbeat",
            interval_s=1800.0,
            prompt=prompt,
            target="worker",
            handback="on_error",
            metadata={"preset": "living"},
            enabled=True,
        )["id"]
        for prompt in variants
    ]

    mgr_reopened = sched_mod.SchedulerManager(None, db_path=db_path)
    for sid in created_ids:
        upgraded = mgr_reopened.get_schedule(sid)
        assert 'mode == "focus_expand"' in upgraded["prompt"]
        assert 'mode == "idea"' in upgraded["prompt"]


def test_legacy_idle_explore_matcher_and_migration_preserves_customized_prompts(tmp_path):
    base = _make_legacy_idle_explore_prompt("ray ideas", "ray notify")
    appended = base + "\n- Focus only on Python repos."
    edited_notify = base.replace("concrete, high-value result", "concrete, urgent result")
    edited_memory = base.replace("genuinely durable insights", "only verified durable insights")
    extra_blank_line = base.replace("\n- Record", "\n\n- Record")
    mismatched_cli = _make_legacy_idle_explore_prompt("ray ideas", "freehand notify")

    for customized in (appended, edited_notify, edited_memory, extra_blank_line, mismatched_cli):
        assert sched_mod._is_legacy_idle_explore_prompt(customized) is False

    db_path = tmp_path / "schedules.sqlite"
    mgr_init = sched_mod.SchedulerManager(None, db_path=db_path)
    appended_rec = mgr_init.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=1800.0,
        prompt=appended,
        target="worker",
        handback="on_error",
        metadata={"preset": "living"},
        enabled=True,
    )
    edited_rec = mgr_init.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=1800.0,
        prompt=edited_notify,
        target="worker",
        handback="on_error",
        metadata={"preset": "living"},
        enabled=True,
    )

    mgr_reopened = sched_mod.SchedulerManager(None, db_path=db_path)
    mgr_reopened.install_living_presets(enable=True)
    assert mgr_reopened.get_schedule(appended_rec["id"])["prompt"] == appended
    assert mgr_reopened.get_schedule(edited_rec["id"])["prompt"] == edited_notify
