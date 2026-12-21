"""Tests for rolling epoch archival, tool-pair safety across all 3 providers, triggers, and atomicity."""
from __future__ import annotations

import datetime as _dt
import json
import threading
import time

import pytest

from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import episodes, rolling
from freehand.assistant import home as assistant_home
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from repl_driver import wait_until


def _make_session_with_items(provider: str, items: list[dict], *, last_turn_ts: float | None = None):
    d = assistant_home.ensure_canonical_session(reset=True)
    cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    cfg["provider"] = provider
    (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    (d / ".state").mkdir(parents=True, exist_ok=True)
    raw = (json.dumps({"items": items}, indent=1, ensure_ascii=False) + "\n").encode("utf-8")
    (d / "transcript.json").write_bytes(raw)
    (d / ".state" / "transcript.last_good.json").write_bytes(b'{"items": [{"role": "user", "content": "LAST_GOOD"}]}\n')
    meta_path = d / ".state" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {
        "turn": 3,
        "t0": time.time() - 3600,
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    if last_turn_ts is not None:
        ep = rolling.load_epoch_state(d)
        ep["last_turn_ts"] = last_turn_ts
        rolling.save_epoch_state(d, ep)
    return d


def _provider_multi_tool_items(provider: str) -> list[dict]:
    if provider == "openai-responses":
        return [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "T1 secret_alpha"}]},
            {"type": "function_call", "call_id": "c1", "name": "bash", "arguments": '{"command":"echo 1"}'},
            {"type": "function_call", "call_id": "c2", "name": "bash", "arguments": '{"command":"echo 2"}'},
            {"type": "function_call_output", "call_id": "c1", "output": "1"},
            {"type": "function_call_output", "call_id": "c2", "output": "2"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "T1 done"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "T2 mid_beta"}]},
            {"type": "function_call", "call_id": "c3", "name": "bash", "arguments": '{"command":"echo 3"}'},
            {"type": "function_call_output", "call_id": "c3", "output": "3"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "T2 done"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "T3 keep_gamma"}]},
            {"type": "function_call", "call_id": "c4", "name": "bash", "arguments": '{"command":"echo 4"}'},
            {"type": "function_call_output", "call_id": "c4", "output": "4"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "T3 done"}]},
        ]
    if provider == "openai-chat":
        return [
            {"role": "user", "content": "T1 secret_alpha"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 1"}'}},
                    {"id": "c2", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 2"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "1"},
            {"role": "tool", "tool_call_id": "c2", "content": "2"},
            {"role": "assistant", "content": "T1 done"},
            {"role": "user", "content": "T2 mid_beta"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c3", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 3"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c3", "content": "3"},
            {"role": "assistant", "content": "T2 done"},
            {"role": "user", "content": "T3 keep_gamma"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c4", "type": "function", "function": {"name": "bash", "arguments": '{"command":"echo 4"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c4", "content": "4"},
            {"role": "assistant", "content": "T3 done"},
        ]
    return [
        {"role": "user", "content": [{"type": "text", "text": "T1 secret_alpha"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "t1", "signature": "sig1"},
                {"type": "tool_use", "id": "c1", "name": "bash", "input": {"command": "echo 1"}},
                {"type": "tool_use", "id": "c2", "name": "bash", "input": {"command": "echo 2"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": "1"},
                {"type": "tool_result", "tool_use_id": "c2", "content": "2"},
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "T1 done"}]},
        {"role": "user", "content": [{"type": "text", "text": "T2 mid_beta"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "c3", "name": "bash",
                                           "input": {"command": "echo 3"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c3", "content": "3"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "T2 done"}]},
        {"role": "user", "content": [{"type": "text", "text": "T3 keep_gamma"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "t3", "signature": "sig3"},
                {"type": "tool_use", "id": "c4", "name": "bash", "input": {"command": "echo 4"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c4", "content": "4"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "T3 done"}]},
    ]


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat", "anthropic"])
def test_rollover_preserves_tool_pairs_and_archives_losslessly(provider):
    items = _provider_multi_tool_items(provider)
    d = _make_session_with_items(provider, items)
    orig_last_good = (d / ".state" / "transcript.last_good.json").read_text(encoding="utf-8")

    res = rolling.rollover_session(d, force=True, keep_turns=1, reason="manual")
    assert res["rolled"] is True
    assert res["previous_epoch"] == 1 and res["epoch_id"] == 2
    assert res["rolled_turns"] == 2 and res["kept_turns"] == 1
    assert res["archived_episodes"] == 3

    # Active transcript holds handoff + T3 verbatim, with zero broken tool pairs.
    new_items = json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"]
    assert rolling.is_handoff_item(new_items[0])
    assert rolling.validate_tool_pairs(new_items) == []
    serialized = json.dumps(new_items, ensure_ascii=False)
    assert "secret_alpha" not in serialized and "mid_beta" not in serialized
    assert "keep_gamma" in serialized
    if provider == "anthropic":
        assert "sig3" not in serialized  # stripped on kept copies only
    # transcript.last_good.json preserved (never overwritten by unverified rolled transcript).
    assert (d / ".state" / "transcript.last_good.json").read_text(encoding="utf-8") == orig_last_good

    # Immutable snapshot preserves full pre-rollover items (including Anthropic thinking signature).
    snap = json.loads(open(res["snapshot"], encoding="utf-8").read())
    assert snap["items"] == items
    # All 3 turns exist in episodes.sqlite.
    store = episodes.EpisodeStore()
    assert store.stats()["episodes"] == 3
    assert store.search("secret_alpha")[0]["epoch_id"] == 1

    # Second rollover with T4 appended must NOT duplicate carried T3 in episodes.sqlite.
    if provider == "openai-responses":
        t4 = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "T4 final_delta"}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "T4 done"}]},
        ]
    elif provider == "openai-chat":
        t4 = [{"role": "user", "content": "T4 final_delta"}, {"role": "assistant", "content": "T4 done"}]
    else:
        t4 = [
            {"role": "user", "content": [{"type": "text", "text": "T4 final_delta"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "T4 done"}]},
        ]
    (d / "transcript.json").write_text(json.dumps({"items": new_items + t4}), encoding="utf-8")
    res2 = rolling.rollover_session(d, force=True, keep_turns=1, reason="manual")
    assert res2["rolled"] is True and res2["epoch_id"] == 3
    assert res2["archived_episodes"] == 1  # only T4!
    assert store.stats()["episodes"] == 4
    assert len(store.search("keep_gamma")) == 1


def test_open_tool_call_refuses_rollover():
    items = [
        {"role": "user", "content": "T1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "open-1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
    ]
    d = _make_session_with_items("openai-chat", items)
    res = rolling.rollover_session(d, force=True)
    assert res["rolled"] is False and res["reason"] == "open_tool_calls"
    assert json.loads((d / "transcript.json").read_text(encoding="utf-8"))["items"] == items


def test_threshold_and_cross_day_triggers_and_negatives(monkeypatch):
    items = [
        {"role": "user", "content": "turn 1 " + "x" * 200},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2 " + "y" * 200},
        {"role": "assistant", "content": "reply 2"},
        {"role": "user", "content": "turn 3 " + "z" * 200},
        {"role": "assistant", "content": "reply 3"},
        {"role": "user", "content": "turn 4 " + "w" * 200},
        {"role": "assistant", "content": "reply 4"},
    ]
    now_ts = _dt.datetime(2026, 12, 19, 10, 0).timestamp()
    prev_day_ts = _dt.datetime(2026, 12, 18, 22, 0).timestamp()
    same_day_ts = _dt.datetime(2026, 12, 19, 1, 0).timestamp()
    short_idle_ts = _dt.datetime(2026, 12, 19, 8, 0).timestamp()

    cfg_high = rolling.RollingConfig(max_tokens=100_000, keep_turns=2, idle_hours=4.0, cross_day_min_turns=4)
    assert rolling.should_rollover(items, {"last_turn_ts": prev_day_ts}, now_ts=now_ts, config=cfg_high) == (
        True, "cross_day"
    )
    assert rolling.should_rollover(items, {"last_turn_ts": same_day_ts}, now_ts=now_ts, config=cfg_high) == (False, "")
    assert rolling.should_rollover(items, {"last_turn_ts": short_idle_ts}, now_ts=now_ts, config=cfg_high) == (
        False, ""
    )
    assert rolling.should_rollover(items[:4], {"last_turn_ts": prev_day_ts}, now_ts=now_ts, config=cfg_high) == (
        False, ""
    )
    # Token threshold via env override.
    monkeypatch.setenv("FREEHAND_ROLLING_MAX_TOKENS", "100")
    assert rolling.should_rollover(items, {"last_turn_ts": same_day_ts}, now_ts=now_ts) == (True, "threshold")


def test_atomic_archival_before_truncation_aborts_on_failure(monkeypatch):
    items = _provider_multi_tool_items("openai-chat")
    d = _make_session_with_items("openai-chat", items)
    orig_transcript = (d / "transcript.json").read_text(encoding="utf-8")
    orig_last_good = (d / ".state" / "transcript.last_good.json").read_text(encoding="utf-8")

    # 1. Fail during episode archival -> transcript.json untouched.
    def boom_record(self, **kwargs):
        raise RuntimeError("disk full during sqlite insert")

    with monkeypatch.context() as mp:
        mp.setattr(episodes.EpisodeStore, "record_episode", boom_record)
        with pytest.raises(RuntimeError, match="disk full"):
            rolling.rollover_session(d, force=True, keep_turns=1)
    assert (d / "transcript.json").read_text(encoding="utf-8") == orig_transcript
    assert (d / ".state" / "transcript.last_good.json").read_text(encoding="utf-8") == orig_last_good

    # 2. Fail during snapshot write -> transcript.json untouched.
    orig_write = rolling._atomic_write_bytes

    def boom_snapshot(path, raw, *, mode=0o600):
        if "epochs" in path.parts:
            raise OSError("snapshot write failed")
        return orig_write(path, raw, mode=mode)

    with monkeypatch.context() as mp:
        mp.setattr(rolling, "_atomic_write_bytes", boom_snapshot)
        with pytest.raises(OSError, match="snapshot write failed"):
            rolling.rollover_session(d, force=True, keep_turns=1)
    assert (d / "transcript.json").read_text(encoding="utf-8") == orig_transcript
    assert (d / ".state" / "transcript.last_good.json").read_text(encoding="utf-8") == orig_last_good


def test_gateway_rollover_compact_status_and_cli_rollover(tmp_path, capsys):
    srv = FakeChat([
        {"content": "Alpha reply."},
        {"content": "Beta reply."},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        r1 = local.submit({"text": "Turn one secret_one", "chat_id": "dm-1", "sender_id": "owner-1"},
                          wait=True, timeout=20)
        ctrl = hub.controller(r1["result"]["session_id"])
        wait_until(lambda: not ctrl.busy, timeout=10.0)
        local.submit({"text": "Turn two secret_two", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=20)
        wait_until(lambda: not ctrl.busy, timeout=10.0)

        # Gateway /rollover keeps 1 turn verbatim.
        r_res = local.submit({"text": "/rollover --keep 1", "chat_id": "dm-1", "sender_id": "owner-1"},
                             wait=True, timeout=10)
        assert r_res["result"]["status"] == "command"
        assert any(t in r_res["outbox"][-1]["text"] for t in ("Rolled Epoch 1 → Epoch 2", "已滚动纪元 1 → 纪元 2"))
        ep_hits = episodes.EpisodeStore().search("secret_one")
        assert len(ep_hits) == 1 and ep_hits[0]["source"] == "gateway:local"

        # Gateway /status surfaces Epoch & Memory stats.
        s_res = local.submit({"text": "/status", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        s_txt = s_res["outbox"][-1]["text"]
        assert "Epoch: 2 (rollovers: 1)" in s_txt or "纪元：2（已滚动 1 次）" in s_txt
        assert "Memory: 2 episodes" in s_txt or "记忆库：2 条" in s_txt

        # Hub API exposes memory summary.
        info = hub.assistant_summary()
        assert info["memory"]["epoch_id"] == 2 and info["memory"]["episodes"] == 2

        # Gateway /compact alias works too.
        c_res = local.submit({"text": "/compact", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert any(t in c_res["outbox"][-1]["text"] for t in ("Rolled Epoch 2 → Epoch 3", "已滚动纪元 2 → 纪元 3"))

        # CLI rollover --force --json.
        d = assistant_home.ensure_canonical_session()
        assert (d / "transcript.json").is_file()
        assert cli.main(["memory", "rollover", "--force", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["rolled"] is False and out["reason"] == "no_turns"
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
