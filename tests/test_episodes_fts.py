"""Tests for SQLite FTS5 episodic memory store, CJK+English tokenization, CLI, and automatic turn capture."""
from __future__ import annotations

import json
import threading
import time

from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import episodes
from freehand.assistant import home as assistant_home
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from repl_driver import wait_until


def test_tokenizer_deterministic_nfkc_and_cjk_bigrams():
    t1 = episodes.tokenize_for_fts("文鳐 飞书WS ＦＴＳ５ qwen4-abliterated-35b")
    t2 = episodes.tokenize_for_fts("文鳐 飞书WS ＦＴＳ５ qwen4-abliterated-35b")
    assert t1 == t2
    tokens = t1.split()
    for expected in ("文", "鳐", "文鳐", "飞", "书", "飞书", "ws", "fts5", "qwen4", "abliterated", "35b"):
        assert expected in tokens


def test_fts5_search_cjk_mixed_punctuation_bm25_filters_and_idempotency(tmp_path):
    store = episodes.EpisodeStore(tmp_path / "episodes.sqlite")
    t_old = episodes.parse_since("2026-12-01")
    t_new = episodes.parse_since("2026-12-18")
    assert t_old is not None and t_new is not None

    r1 = store.record_episode(
        session_id="sess-alpha",
        epoch_id=1,
        turn_index=1,
        user_text="飞书 WS 长连接和记忆检索测试，代号：文鳐-BlueWhale",
        assistant_text="已记录飞书 WS 配置，并验证 SQLite FTS5 检索。",
        tool_summary="call bash: echo foo/bar /veto qwen4-abliterated-35b",
        raw_json=json.dumps([{"role": "user", "content": "飞书 WS 代号：文鳐-BlueWhale"}], ensure_ascii=False),
        timestamp=t_old,
    )
    # Idempotent retry with identical (session_id, epoch_id, turn_index) updates without duplicating.
    r1_dup = store.record_episode(
        session_id="sess-alpha",
        epoch_id=1,
        turn_index=1,
        user_text="飞书 WS 长连接和记忆检索测试，代号：文鳐-BlueWhale",
        assistant_text="已记录飞书 WS 配置，并验证 SQLite FTS5 检索（已更新）。",
        tool_summary="call bash: echo foo/bar /veto qwen4-abliterated-35b",
        raw_json=json.dumps([{"role": "user", "content": "飞书 WS 代号：文鳐-BlueWhale"}], ensure_ascii=False),
        timestamp=t_old,
    )
    assert r1_dup["id"] == r1["id"]

    # Second episode with weaker match (only in tool output) vs strong match in user_text for BM25 check.
    r2 = store.record_episode(
        session_id="sess-beta",
        epoch_id=1,
        turn_index=1,
        user_text="讨论一般日志",
        assistant_text="没有特别说明",
        tool_summary="result: mention 记忆检索 once in output",
        timestamp=t_new,
    )
    st = store.stats()
    assert st["episodes"] == 2 and st["fts_rows"] == 2 and st["sessions"] == 2
    ro_st = episodes.readonly_stats(store.db_path)
    assert ro_st["exists"] is True
    assert ro_st["episodes"] == 2 and ro_st["fts_rows"] == 2 and ro_st["sessions"] == 2

    # Chinese substrings (single char, bigram, 4-char phrase).
    for q in ("鳐", "飞书", "文鳐", "记忆检索"):
        hits = store.search(q)
        assert hits, f"expected hits for {q!r}"
        assert hits[0]["id"] == r1["id"]

    # BM25 prioritizes user_text (weight 2.0) over tool_summary (weight 1.0).
    ranked = store.search("记忆检索")
    assert [h["id"] for h in ranked] == [r1["id"], r2["id"]]
    # Readable snippet comes from original text, not spaced bigram soup.
    assert "飞书 WS" in ranked[0]["snippet"]
    assert "记 忆 检 索" not in ranked[0]["snippet"]

    # Mixed CJK + English and punctuation-heavy queries never raise FTS5 syntax errors.
    for q in (
        "飞书 WS",
        "SQLite FTS5",
        "qwen4-abliterated-35b",
        "/veto",
        "foo/bar",
        'OR NOT "unclosed" (x)*',
        "///---",
    ):
        hits = store.search(q)
        if q in ('OR NOT "unclosed" (x)*', "///---"):
            assert hits == []
        else:
            assert hits and hits[0]["id"] == r1["id"], f"failed query: {q!r}"

    # Date and session filters.
    assert [h["session_id"] for h in store.search("记忆检索", since="2026-12-10")] == ["sess-beta"]
    assert [h["session_id"] for h in store.search("记忆检索", session_id="sess-alpha")] == ["sess-alpha"]
    assert len(store.recent(limit=1)) == 1 and store.recent(limit=1)[0]["session_id"] == "sess-beta"

    full = store.show(r1["id"])
    assert full is not None and full["raw_items"][0]["role"] == "user"
    assert "已更新" in full["assistant_text"]


def test_thread_safe_concurrent_writes_and_cli(tmp_path, capsys):
    db = tmp_path / "episodes.sqlite"
    store = episodes.EpisodeStore(db)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for t in range(5):
                store.record_episode(
                    session_id=f"s-{idx}",
                    epoch_id=1,
                    turn_index=t + 1,
                    user_text=f"线程 {idx} 回合 {t} 珊瑚礁-{idx}-{t}",
                    assistant_text="ok",
                    timestamp=1_700_000_000.0 + idx * 10 + t,
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    assert store.stats()["episodes"] == 30

    home_arg = ["--home", str(tmp_path)]
    assert cli.main(["memory", *home_arg, "search", "珊瑚礁", "--limit", "5", "--json"]) == 0
    s_out = json.loads(capsys.readouterr().out)
    assert s_out["count"] == 5

    assert cli.main(["memory", *home_arg, "recent", "--limit", "3", "--json"]) == 0
    r_out = json.loads(capsys.readouterr().out)
    assert r_out["count"] == 3

    ep_id = r_out["results"][0]["id"]
    assert cli.main(["memory", *home_arg, "show", str(ep_id), "--json"]) == 0
    sh_out = json.loads(capsys.readouterr().out)
    assert sh_out["id"] == ep_id and sh_out["raw_items"] == []

    assert cli.main(["memory", *home_arg, "stats", "--json"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["episodes"]["episodes"] == 30


def test_automatic_capture_canonical_and_gateway_only(tmp_path):
    srv = FakeChat([
        {"content": "Plain IDE reply."},
        {"content": "Canonical answered 极光代号."},
        {"content": "Group answered 群聊记录."},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store_gw = ChannelStore()
    store_gw.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store_gw, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        # 1. Ordinary non-canonical session does NOT create or write episodes.sqlite.
        proj_plain = tmp_path / "plain"
        proj_plain.mkdir()
        session.set_trust(proj_plain, True)
        plain_ctrl = hub.create(proj_plain)
        plain_ctrl.send("Plain IDE question")
        wait_until(lambda: not plain_ctrl.busy, timeout=10.0)
        time.sleep(0.05)
        assert not assistant_home.episodes_db_path().exists()

        # 2. Canonical DM turn is automatically archived.
        res1 = local.submit({"text": "记住 极光代号", "chat_id": "dm-1", "sender_id": "owner-1"},
                            wait=True, timeout=20)
        assert res1["result"]["status"] == "started"
        ep_store = episodes.EpisodeStore()
        hits1 = ep_store.search("极光代号")
        assert len(hits1) == 1 and hits1[0]["source"] == "gateway:local"

        # 3. Bound group chat turn is also archived automatically.
        grp_dir = tmp_path / "grp-proj"
        grp_dir.mkdir()
        local.submit({"text": f"/bind {grp_dir}", "chat_id": "g-9", "sender_id": "owner-1", "is_dm": False},
                     wait=True, timeout=10)
        res2 = local.submit({"text": "保存 群聊记录", "chat_id": "g-9", "sender_id": "owner-1", "is_dm": False},
                            wait=True, timeout=20)
        assert res2["result"]["status"] == "started"
        hits2 = ep_store.search("群聊记录")
        assert len(hits2) == 1 and hits2[0]["session_id"] == res2["result"]["session_id"]
        assert ep_store.stats()["episodes"] == 2
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
