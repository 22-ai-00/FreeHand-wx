"""Tests for Sprint 8 portable bundles, teach sharing, learning scorecard, fuzzy recall, mentions, and Feishu."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tarfile
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from freehand import cli, server
from freehand.assistant import budget as budget_mod
from freehand.assistant import episodes
from freehand.assistant import home as assistant_home
from freehand.assistant import ideas as ideas_mod
from freehand.assistant import learning, portable, recall
from freehand.assistant import rsi as rsi_mod
from freehand.assistant import scheduler as sched_mod
from freehand.assistant import workers as workers_mod
from freehand.gateway.adapters import feishu as feishu_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import Attachment


def test_home_export_import_tamper_reject_and_doctor(tmp_path):
    src_root = tmp_path / "src-ray"
    home = assistant_home.AssistantHome(src_root)
    home.bootstrap()
    home.memory_path.write_text("# MEMORY\n- 2026-12-20: portable test fact\n", encoding="utf-8")
    (home.topics_dir / "deploy.md").write_text("# Deploy\nUses git tags.\n", encoding="utf-8")
    helper = home.bin_dir / "my-tool.sh"
    helper.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    helper.chmod(0o755)
    # Plant secrets that must NEVER enter the export bundle.
    assistant_home.atomic_write_json(src_root / "providers.json", {"active": "x", "secret": "nope"}, mode=0o600)
    assistant_home.atomic_write_json(src_root / "channels.json", {"feishu": {"app_secret": "nope"}}, mode=0o600)
    (src_root / "secret.env").write_text("TOKEN=do-not-export\n", encoding="utf-8")

    # Create WAL-backed DBs.
    ep = episodes.EpisodeStore(src_root / "episodes.sqlite")
    ep.record_episode(session_id="s1", epoch_id=1, turn_index=1, user_text="hello", assistant_text="world")
    ideas_mod.IdeaStore(src_root / "ideas.sqlite").add("Try portable backup")
    home.commit_turn(session_id="s1", turn_index=1)

    bundle = tmp_path / "ray-export.tar.gz"
    exp = portable.export_home(bundle, home_root=src_root)
    assert exp["ok"] is True and "episodes.sqlite" in exp["databases"] and "ideas.sqlite" in exp["databases"]
    with tarfile.open(bundle, "r:gz") as tf:
        names = tf.getnames()
    assert "providers.json" not in names and "channels.json" not in names and "secret.env" not in names
    assert all(not n.endswith(("-wal", "-shm")) for n in names)

    # Doctor on absent directory is strictly read-only.
    absent = tmp_path / "does-not-exist"
    doc_absent = portable.doctor_home(home_root=absent)
    assert doc_absent["ok"] is False and doc_absent["exists"] is False and not absent.exists()

    # Import into fresh dir succeeds and returns missing credentials checklist.
    dst_root = tmp_path / "dst-ray"
    imp = portable.import_home(bundle, home_root=dst_root)
    assert imp["ok"] is True and (dst_root / "MEMORY.md").is_file()
    assert "portable test fact" in (dst_root / "MEMORY.md").read_text(encoding="utf-8")
    assert os.access(dst_root / "bin" / "my-tool.sh", os.X_OK)
    missing_items = {c["item"] for c in imp["missing_credentials"]}
    assert "providers.json" in missing_items and "channels.json" in missing_items

    # Refuses non-empty target without --force.
    with pytest.raises(portable.PortableError):
        portable.import_home(bundle, home_root=dst_root, force=False)

    # Healthy doctor check, then detect loose perms on providers.json.
    assert portable.doctor_home(home_root=dst_root)["ok"] is True
    loose = dst_root / "providers.json"
    loose.write_text("{}\n", encoding="utf-8")
    loose.chmod(0o644)
    doc_loose = portable.doctor_home(home_root=dst_root)
    assert doc_loose["ok"] is False and any("0o644" in i for i in doc_loose["issues"])

    # Tampered directory bundle fails SHA-256 verification before touching target.
    bundle_dir = tmp_path / "bundle-dir"
    portable.export_home(bundle_dir, home_root=src_root)
    (bundle_dir / "MEMORY.md").write_text("TAMPERED", encoding="utf-8")
    tamper_target = tmp_path / "untouched"
    with pytest.raises(portable.PortableError, match="SHA-256"):
        portable.import_home(bundle_dir, home_root=tamper_target)
    assert not tamper_target.exists()


def test_teach_export_import_validation_conflict_guard_and_veto(tmp_path):
    src_root = tmp_path / "teacher"
    src_home = assistant_home.AssistantHome(src_root)
    src_home.bootstrap()
    sk_dir = src_home.skills_dir / "demo-skill"
    sk_dir.mkdir(parents=True)
    (sk_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo helper\n---\n# Demo\n", encoding="utf-8")
    (sk_dir / "helper.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (src_home.topics_dir / "shared-topic.md").write_text("# Shared Topic\nReusable pattern.\n", encoding="utf-8")

    bundle = tmp_path / "teach.tar.gz"
    exp = portable.teach_export(
        bundle,
        skills=["demo-skill"],
        topics=["shared-topic"],
        home_root=src_root,
        source="mentor-box",
    )
    assert exp["ok"] is True and exp["skills"] == ["demo-skill"]

    dst_root = tmp_path / "student"
    dst_home = assistant_home.AssistantHome(dst_root)
    dst_home.bootstrap()
    # Dry-run preview does not write.
    prev = portable.teach_import(bundle, apply=False, home_root=dst_root)
    assert prev["applied"] is False and prev["ready_skills"] == ["demo-skill"]
    assert not (dst_root / "skills" / "demo-skill").exists()

    # Apply writes provenance and commits so /veto rolls back cleanly.
    applied = portable.teach_import(bundle, apply=True, home_root=dst_root)
    assert applied["applied"] is True and applied["imported_skills"] == ["demo-skill"]
    assert (dst_root / "skills" / "demo-skill" / ".provenance.json").is_file()
    topic_text = (dst_root / "topics" / "shared-topic.md").read_text(encoding="utf-8")
    assert "provenance: source=mentor-box" in topic_text

    # Re-importing flags conflicts without clobbering.
    (dst_root / "skills" / "demo-skill" / "SKILL.md").write_text("CUSTOM", encoding="utf-8")
    reimp = portable.teach_import(bundle, apply=True, home_root=dst_root)
    assert "skills/demo-skill" in reimp["conflicts"]
    assert "topics/shared-topic.md" in reimp["conflicts"]
    assert (dst_root / "skills" / "demo-skill" / "SKILL.md").read_text(encoding="utf-8") == "CUSTOM"

    # Undo the teach import commit via /veto.
    (dst_root / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\n---\n", encoding="utf-8")
    dst_home.commit_turn(session_id="s1", turn_index=1)
    assert dst_home.veto_last_turn()["ok"] is True

    # Invalid Python helper syntax is rejected.
    bad_dir = tmp_path / "bad-teach"
    (sk_dir / "bad.py").write_text("def broken(:\n", encoding="utf-8")
    portable.teach_export(bad_dir, skills=["demo-skill"], home_root=src_root)
    with pytest.raises(portable.PortableError, match="syntax error"):
        portable.teach_import(bad_dir, apply=False, home_root=tmp_path / "fresh-student")


def test_learning_scorecard_readonly_and_gateway_command(tmp_path, capsys, monkeypatch):
    absent = tmp_path / "no-ray"
    empty = learning.compute_learning_scorecard(days=30, home_root=absent)
    assert empty["episodes"]["turns_completed"] == 0
    assert not absent.exists()

    root = tmp_path / "ray-score"
    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    (home.bin_dir / "my-check.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (home.bin_dir / "my-check.sh").chmod(0o755)
    home.commit_turn(session_id="s1", turn_index=1)
    # Commit a second edit and veto it so my-check.sh remains present while reflog records a veto.
    home.memory_path.write_text("# MEMORY\n- temporary\n", encoding="utf-8")
    home.commit_turn(session_id="s1", turn_index=2)
    home.veto_last_turn()

    ep = episodes.EpisodeStore(root / "episodes.sqlite")
    now = time.time()
    ep.record_episode(
        session_id="s1",
        epoch_id=1,
        turn_index=1,
        user_text="run helper",
        assistant_text="done",
        tool_summary="call bash: cat ~/.ray-fh/skills/problem-solving/SKILL.md && my-check.sh",
        timestamp=now - 60,
    )
    with sqlite3.connect(root / "workers.sqlite") as conn:
        conn.executescript(workers_mod._SCHEMA_SQL)
        conn.execute(
            "INSERT INTO workers(id, title, prompt, cwd, status, created_at) VALUES (?,?,?,?,?,?)",
            ("w_ok", "ok", "p", str(root), "done", now - 30),
        )
        conn.execute(
            "INSERT INTO workers(id, title, prompt, cwd, status, created_at) VALUES (?,?,?,?,?,?)",
            ("w_err", "err", "p", str(root), "error", now - 20),
        )
    bt = budget_mod.BudgetTracker(db_path=root / "budget.sqlite")
    acq = bt.try_acquire(kind="cron", source_id="c1", title="tick", now_ts=now)
    bt.record_outcome(acq["run_id"], status="completed", cost_usd=0.25, turns=2, now_ts=now)
    ideas_mod.IdeaStore(root / "ideas.sqlite").add("Idea 1")
    with sqlite3.connect(root / "rsi.sqlite") as conn:
        conn.executescript(rsi_mod._SCHEMA_SQL)
        conn.execute(
            "INSERT INTO experiments(id, hypothesis, repo_path, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("rsi_1", "h1", str(root), "promoted", now - 10, now - 10),
        )
        conn.execute(
            "INSERT INTO experiments(id, hypothesis, repo_path, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("rsi_2", "h2", str(root), "rolled_back", now - 10, now - 10),
        )

    rep = learning.compute_learning_scorecard(days=30, home_root=root, now_ts=now)
    assert rep["episodes"]["turns_completed"] == 1
    assert rep["episodes"]["skills_invocations"].get("problem-solving", 0) >= 1
    assert rep["episodes"]["bin_invocations"].get("my-check.sh", 0) >= 1
    assert rep["veto"]["veto_count"] >= 1
    assert rep["veto"]["veto_code_count"] == 1
    assert rep["workers"]["completed"] == 1 and rep["workers"]["failed"] == 1
    assert rep["workers"]["completion_rate"] == 50.0
    assert rep["rsi"]["promoted"] == 1 and rep["rsi"]["rolled_back"] == 1

    # CLI JSON output.
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(root))
    assert cli.main(["learning", "--days", "30", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["episodes"]["turns_completed"] == 1

    # Hub endpoint & gateway /learning + /quiet commands.
    httpd, hub = server.make_server(tmp_path, 0)
    local = LocalAdapter()
    gw = GatewayManager(hub, store=ChannelStore(), adapters={"local": local})
    hub.gateway = gw
    gw.start()
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        gw.store.allow_owner("local", "owner-1")
        import urllib.request
        req = urllib.request.Request(
            hub.url + "/api/assistant/learning?days=30",
            headers={"Authorization": f"Bearer {hub.token}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            api_rep = json.loads(resp.read().decode("utf-8"))
        assert api_rep["episodes"]["turns_completed"] == 1

        res = local.submit({"text": "/learning 30", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True)
        assert any(t in res["outbox"][-1]["text"] for t in ("Growth Scorecard", "成长分报告"))
    finally:
        gw.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_fuzzy_recall_pending_mentions_and_quiet_cooldown(tmp_path, monkeypatch):
    root = tmp_path / "ray-fuzzy"
    root.mkdir()
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(root))
    ep = episodes.EpisodeStore(root / "episodes.sqlite")
    now = time.time()
    ep.record_episode(
        session_id="s1",
        epoch_id=1,
        turn_index=1,
        user_text="杭州西湖周末晨跑路线推荐与天气准备",
        assistant_text="建议苏堤晨跑六公里并带防晒水壶。",
        timestamp=now - 3600,
    )
    # Paraphrased Chinese query that misses strict FTS AND still hits via Jaccard bigram/trigram fallback.
    hit = recall.build_recall_context("周末西湖晨跑苏堤路线水壶", home_root=root, now_ts=now)
    assert "苏堤晨跑" in hit
    # Unrelated query still stays empty.
    assert recall.build_recall_context("量子力学波函数坍缩", home_root=root, now_ts=now) == ""

    # pending_mentions queues cleanly, skips trivial turns, surfaces once on substantive turn.
    assert cli.main(["notify", "Remember to rotate deploy SSH key", "--mention"]) == 0
    assert recall.build_recall_context("ok", home_root=root, consume_mention=True) == ""
    blk1 = recall.build_recall_context("聊聊今天的部署计划", home_root=root, consume_mention=True)
    assert "[顺口提]" in blk1 and "rotate deploy SSH key" in blk1
    blk2 = recall.build_recall_context("再聊聊今天的部署计划", home_root=root, consume_mention=True)
    assert "rotate deploy SSH key" not in blk2

    # Quiet mode pauses check_idle_explore cleanly.
    ideas_mod.IdeaStore(root / "ideas.sqlite").add("Idle idea")
    assert sched_mod.check_idle_explore(root, now_ts=now) == 0
    res_q = assistant_home.set_quiet_mode(hours=12.0, widen_factor=2.0, home_root=root, now_ts=now)
    assert res_q["active"] is True and res_q["nudge_cooldown_factor"] == 2.0
    assert sched_mod.check_idle_explore(root, now_ts=now) == 1

    # Passive quiet phrase and /quiet command both widen cooldown in assistant.json.
    httpd, hub = server.make_server(tmp_path, 0)
    local = LocalAdapter()
    gw = GatewayManager(hub, store=ChannelStore(), adapters={"local": local})
    hub.gateway = gw
    gw.start()
    try:
        gw.store.allow_owner("local", "owner-1")
        assistant_home.set_quiet_mode(hours=0.0, home_root=root, now_ts=now)
        assert assistant_home.get_proactive_prefs(root)["nudge_cooldown_factor"] == 1.0
        local.submit({"text": "/quiet 6", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True)
        assert assistant_home.get_proactive_prefs(root)["nudge_cooldown_factor"] >= 2.0
        # Passive quiet phrase on inbound owner message also widens nudge_cooldown_factor.
        assistant_home.set_quiet_mode(hours=0.0, home_root=root, now_ts=now)
        assert assistant_home.get_proactive_prefs(root)["nudge_cooldown_factor"] == 1.0
        from freehand.gateway.types import InboundMessage
        monkeypatch.setattr(gw, "resolve_controller", lambda _m, create=True: SimpleNamespace(
            dir=tmp_path / "dummy-s",
            send=lambda *a, **kw: "started",
            lock=threading.RLock(),
            listeners=[],
            busy=False,
        ))
        monkeypatch.setattr(hub, "expand", lambda _c, t: t)
        gw.handle_inbound(InboundMessage(
            platform="local",
            chat_id="dm-1",
            sender_id="owner-1",
            is_dm=True,
            text="最近太频繁了，别打扰我",
            message_id="quiet-phrase-1",
        ))
        assert assistant_home.get_proactive_prefs(root)["nudge_cooldown_factor"] > 1.0
    finally:
        gw.stop()
        httpd.server_close()


def test_feishu_audio_image_file_inbound_and_transcription(tmp_path, monkeypatch):
    now = 1_700_000_000.0
    audio_msg = feishu_mod.parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {
                "message_id": "om_aud",
                "chat_id": "oc_dm",
                "chat_type": "p2p",
                "message_type": "audio",
                "create_time": str(int(now * 1000)),
                "content": json.dumps({"file_key": "fk_audio_1"}),
            },
        }
    }, now=now)
    assert audio_msg is not None
    assert audio_msg.attachments[0].kind == "audio"
    assert audio_msg.attachments[0].name == "fk_audio_1.opus"

    # Mocked HTTP resource download fallback (no lark-oapi client needed).
    seen_urls: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes, hdrs: dict[str, str]) -> None:
            self._buf = io.BytesIO(body)
            self.headers = hdrs

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    def fake_open(req: Any, timeout: float = 15.0) -> Any:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen_urls.append(url)
        if "tenant_access_token" in url:
            body = json.dumps({"code": 0, "tenant_access_token": "tok_mock", "expire": 7200}).encode("utf-8")
            hdrs = {"Content-Type": "application/json"}
        else:
            body = b"OggS-fake-audio"
            hdrs = {"Content-Type": "audio/ogg"}
        return _FakeResp(body, hdrs)

    adapter = feishu_mod.FeishuAdapter({"app_id": "id", "app_secret": "sec"}, opener=fake_open)
    att = audio_msg.attachments[0]
    adapter._download_resource("om_aud", att)
    assert att.data == b"OggS-fake-audio" and att.mime == "audio/ogg"
    assert any("/resources/fk_audio_1?type=file" in u for u in seen_urls)

    # Manager saves audio/image into session attachments dir and runs optional transcribe cmd.
    sdir = tmp_path / "sess-1"
    sdir.mkdir()
    gw = GatewayManager(None, store=ChannelStore(), adapters={})
    monkeypatch.delenv("FREEHAND_AUDIO_TRANSCRIBE_CMD", raising=False)
    imgs, notes = gw._prepare_attachments([
        Attachment(kind="audio", name="note.opus", mime="audio/opus", data=b"audio-bytes"),
        Attachment(kind="image", name="shot.png", mime="image/png", data=b"png-bytes"),
        Attachment(kind="file", name="doc.txt", mime="text/plain", data=b"doc-bytes"),
    ], session_dir=sdir)
    assert len(imgs) == 1
    assert any("[Audio attachment saved to:" in n and "bash" in n for n in notes)
    assert any("[Attached image saved to:" in n for n in notes)
    assert any("[Attached file saved to:" in n for n in notes)

    # With FREEHAND_AUDIO_TRANSCRIBE_CMD configured, transcript is injected.
    tx = tmp_path / "fake_tx.py"
    tx.write_text(f"#!{sys.executable}\nimport sys; print('TRANSCRIBED:' + sys.argv[1])\n", encoding="utf-8")
    tx.chmod(0o755)
    monkeypatch.setenv("FREEHAND_AUDIO_TRANSCRIBE_CMD", f"{tx} {{path}}")
    _imgs2, notes2 = gw._prepare_attachments(
        [Attachment(kind="audio", name="voice.opus", mime="audio/opus", data=b"audio-bytes")],
        session_dir=sdir,
    )
    assert any("[Audio transcript]: TRANSCRIBED:" in n for n in notes2)
