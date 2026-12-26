"""Unit and integration tests for ideas pool, reflection loop, presets, self-evolution, and /veto."""
from __future__ import annotations

import datetime as _dt
import json
import subprocess
import threading

import pytest
from fake_providers import FakeChat
from freehand import cli, server, session, usercommands
from freehand.assistant import AssistantHome
from freehand.assistant import budget as budget_mod
from freehand.assistant import episodes
from freehand.assistant import home as assistant_home
from freehand.assistant import ideas as ideas_mod
from freehand.assistant import reflection
from freehand.assistant import scheduler as sched_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


def _configure_chat(url: str, model: str = "mock-chat") -> None:
    session.save_setting("provider", "openai-chat")
    session.save_setting("model", model)
    session.save_setting("api_base", url)


def test_idea_store_and_cli_crud(capsys):
    store = ideas_mod.IdeaStore()
    a = store.add("Digest automation", body="Summarize nightly diffs", tags="Ops, Release, ops", priority=2)
    b = store.add("CLI polish", tags=["ux"], priority=4, status="exploring")
    assert a["tags"] == ["ops", "release"]
    assert a["id"].startswith("idea-")

    # Prefix lookup works.
    assert store.show(a["id"][:10])["id"] == a["id"]

    # Tag & active status filtering.
    ops = store.list(tag="ops")
    assert [x["id"] for x in ops] == [a["id"]]
    active = store.list(status="active")
    assert [x["id"] for x in active] == [a["id"], b["id"]]

    # Invalid priority/status rejected.
    with pytest.raises(ideas_mod.IdeaError):
        store.add("Bad", priority=9)
    with pytest.raises(ideas_mod.IdeaError):
        store.add("Bad", status="unknown")

    # CLI round-trip.
    assert cli.main(["ideas", "add", "Prompt cache study", "--tags", "perf,cache", "--priority", "1", "--json"]) == 0
    c = json.loads(capsys.readouterr().out)
    assert cli.main(["ideas", "list", "--status", "active", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["count"] == 3 and listed["ideas"][0]["id"] == c["id"]

    assert cli.main(["ideas", "update", c["id"], "--status", "exploring", "--priority", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "exploring"

    assert cli.main(["ideas", "done", c["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"

    assert cli.main(["ideas", "dismiss", b["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "dismissed"

    summary = store.readonly_summary()
    assert summary["open"] == 1 and summary["done"] == 1 and summary["dismissed"] == 1


def test_reflection_dry_run_cursor_idempotency_and_veto(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    ep_store = episodes.EpisodeStore(home.episodes_db_path)
    now = _dt.datetime(2026, 12, 19, 21, 0, tzinfo=_dt.timezone.utc).timestamp()

    # No episodes yet -> dry_run says would_run=False and skips cleanly.
    dry_empty = reflection.run_reflection("light", dry_run=True, now_ts=now)
    assert dry_empty["ok"] is True and dry_empty["would_run"] is False
    assert dry_empty["reason"] == "no_new_episodes"
    assert not home.reflection_state_path.exists()
    assert not home.budget_db_path.exists()

    ep1 = ep_store.record_episode(
        session_id="s-1",
        epoch_id=1,
        turn_index=1,
        user_text="Remember I prefer concise zh replies.",
        assistant_text="Noted.",
        timestamp=now - 60,
    )

    # Dry-run with episodes is strictly side-effect-free.
    dry = reflection.run_reflection("light", dry_run=True, now_ts=now)
    assert dry["would_run"] is True and dry["counts"]["episodes"] == 1
    assert "concise zh replies" in dry["prompt"]
    assert not home.reflection_state_path.exists()
    assert not home.budget_db_path.exists()

    # Live light reflection edits MEMORY.md & records an idea -> auto-commits Git -> cursor advances.
    ideas_cmd = assistant_home.ideas_cli_command()
    update_cmd = (
        f"echo '- 2026-12-19: Owner prefers concise zh replies' >> '{home.memory_path}' && "
        f"{ideas_cmd} add 'Add daily digest template' --tags reflect --source reflect:light --json"
    )
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": update_cmd})]},
        {"content": "Distilled preference and recorded idea."},
    ])
    try:
        _configure_chat(srv.url)
        orig_mem = home.memory_path.read_text(encoding="utf-8")
        res1 = reflection.run_reflection("light", now_ts=now)
        assert res1["ok"] is True and res1["status"] == "completed"
        assert res1["git"]["committed"] is True
        assert res1["cursor"]["last_episode_id"] == ep1["id"]
        assert "concise zh replies" in home.memory_path.read_text(encoding="utf-8")
        assert len(ideas_mod.IdeaStore(home.ideas_db_path).list()) == 1

        # Re-running immediately skips at zero LLM cost (cursor idempotency).
        calls_before = len(srv.requests)
        res2 = reflection.run_reflection("light", now_ts=now + 10)
        assert res2["ok"] is True and res2["status"] == "skipped"
        assert res2["reason"] == "no_new_episodes"
        assert len(srv.requests) == calls_before

        # Single /veto rolls back MEMORY.md reflection edit cleanly.
        veto = home.veto_last_turn()
        assert veto["ok"] is True
        assert home.memory_path.read_text(encoding="utf-8") == orig_mem
    finally:
        srv.close()


def test_reflection_daily_weekly_budget_block_and_paused_presets(tmp_path, monkeypatch):
    home = AssistantHome()
    home.bootstrap()
    ep_store = episodes.EpisodeStore(home.episodes_db_path)
    now = _dt.datetime(2026, 12, 19, 12, 0, tzinfo=_dt.timezone.utc).timestamp()
    today_str = _dt.datetime.fromtimestamp(now).date().isoformat()
    ep_store.record_episode(
        session_id="s-day",
        epoch_id=1,
        turn_index=1,
        user_text="Finished phase 4 scheduler.",
        assistant_text="All tests green.",
        timestamp=now - 30,
    )
    ideas_mod.IdeaStore(home.ideas_db_path).add("Stale idea", status="open")

    journal_path = home.journal_dir / f"{today_str}.md"
    daily_cmd = (
        f"mkdir -p '{home.journal_dir}' && "
        f"echo '# {today_str}\\n- Finished phase 4 scheduler.' > '{journal_path}'"
    )
    weekly_cmd = f"echo '- 2026-12-19: Weekly milestone consolidated' >> '{home.memory_path}'"
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": daily_cmd})]},
        {"content": "Daily journal updated."},
        {"tool_calls": [("bash", {"command": weekly_cmd})]},
        {"content": "Weekly reflection done."},
    ])
    try:
        _configure_chat(srv.url)
        d_res = reflection.run_reflection("daily", now_ts=now)
        assert d_res["ok"] is True and d_res["status"] == "completed"
        assert journal_path.is_file()

        w_dry = reflection.run_reflection("weekly", dry_run=True, now_ts=now + 60)
        assert w_dry["would_run"] is True
        assert w_dry["counts"]["journals"] == 1
        assert w_dry["counts"]["ideas"] == 1
        w_res = reflection.run_reflection("weekly", now_ts=now + 60)
        assert w_res["ok"] is True and w_res["status"] == "completed"
        assert "Weekly milestone consolidated" in home.memory_path.read_text(encoding="utf-8")

        # Budget tripped -> reflection blocked and cursor NOT advanced.
        monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS", "2")
        before_state = reflection.load_reflection_state(home.root)
        ep_store.record_episode(
            session_id="s-day",
            epoch_id=1,
            turn_index=2,
            user_text="Another note",
            assistant_text="Sure",
            timestamp=now + 120,
        )
        blocked = reflection.run_reflection("light", now_ts=now + 120)
        assert blocked["ok"] is False and blocked["status"] == "budget_exceeded"
        after_state = reflection.load_reflection_state(home.root)
        assert after_state["light"] == before_state["light"]
        assert budget_mod.BudgetTracker(home.budget_db_path).status(now_ts=now + 120)["blocked_runs"] == 1
    finally:
        srv.close()

    # install-reflection creates paused-by-default presets idempotently.
    sm = sched_mod.SchedulerManager(None, db_path=home.schedules_db_path)
    p1 = sm.install_reflection_presets()
    assert len(p1["created"]) == 2
    assert all(not s["enabled"] for s in p1["created"])
    p2 = sm.install_reflection_presets()
    assert len(p2["created"]) == 0 and len(p2["existing"]) == 2


def test_self_evolution_live_skill_bin_and_veto_and_gitignore(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    skill_md = home.skills_dir / "ray-ping-skill" / "SKILL.md"
    bin_tool = home.bin_dir / "ray-ping"
    author_cmd = (
        f"mkdir -p '{skill_md.parent}' && "
        f"cat <<'EOF' > '{skill_md}'\n"
        "---\nname: ray-ping-skill\ndescription: Live self-authored ping skill\n---\n# Ray Ping\n"
        "EOF\n"
        f"cat <<'EOF' > '{bin_tool}'\n#!/bin/sh\necho RAY_BIN_LIVE_OK\nEOF\n"
        f"chmod +x '{bin_tool}' && "
        f"mkdir -p '{home.journal_dir}' && echo '# Note' > '{home.journal_dir / '2026-12-19.md'}' && "
        f"echo '- 2026-12-19: self-evolved' >> '{home.memory_path}'"
    )
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": author_cmd})]},
        {"content": "Created ray-ping helper and skill."},
    ])
    try:
        _configure_chat(srv.url)
        orig_mem = home.memory_path.read_text(encoding="utf-8")
        # Create ignored runtime files to prove they never enter Git.
        for name in ("schedules.sqlite", "ideas.sqlite", "budget.sqlite", "reflection.json"):
            (home.root / name).write_text("runtime-state\n", encoding="utf-8")

        res = local.submit(
            {"text": "Author ray-ping tool and skill", "chat_id": "dm-evo", "sender_id": "owner-1"},
            wait=True,
            timeout=20.0,
        )
        assert res["result"]["status"] == "started"

        # Immediately usable without restarting the daemon!
        assert any(s["name"] == "ray-ping-skill" for s in session.skills(tmp_path, project=False))
        assert any(c["name"] == "ray-ping-skill" for c in usercommands.available(tmp_path, project=False))
        proc = subprocess.run(["bash", "-lc", "ray-ping"], capture_output=True, text=True, check=False)
        assert proc.returncode == 0 and "RAY_BIN_LIVE_OK" in proc.stdout

        # Tracked commit contains skill/bin/journal/memory and excludes runtime DBs & reflection.json.
        latest = home.history(limit=1)[0]
        assert "skills/ray-ping-skill/SKILL.md" in latest["files"]
        assert "bin/ray-ping" in latest["files"]
        assert "MEMORY.md" in latest["files"]
        for bad in ("schedules.sqlite", "ideas.sqlite", "budget.sqlite", "reflection.json"):
            assert bad not in latest["files"]

        # Single /veto reverts ALL self-authored files cleanly while keeping ignored runtime state.
        v_res = local.submit({"text": "/veto", "chat_id": "dm-evo", "sender_id": "owner-1"}, wait=True, timeout=10.0)
        assert any(t in v_res["outbox"][-1]["text"] for t in ("Reverted commit", "已回滚提交"))
        assert not skill_md.exists()
        assert not bin_tool.exists()
        assert not (home.journal_dir / "2026-12-19.md").exists()
        assert home.memory_path.read_text(encoding="utf-8") == orig_mem
        for name in ("schedules.sqlite", "ideas.sqlite", "budget.sqlite", "reflection.json"):
            assert (home.root / name).is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_reflection_tier_default_max_turns_and_budget_clamp():
    assert reflection.default_max_turns_for_tier("light") == 24
    assert reflection.default_max_turns_for_tier("daily") == 40
    assert reflection.default_max_turns_for_tier("weekly") == 48
    assert reflection.default_max_turns_for_tier("unknown") == reflection.DEFAULT_REFLECTION_MAX_TURNS

    home = AssistantHome()
    home.bootstrap()
    ep_store = episodes.EpisodeStore(home.episodes_db_path)
    now = _dt.datetime(2026, 12, 23, 22, 0, tzinfo=_dt.timezone.utc).timestamp()
    ep_store.record_episode(
        session_id="s-tier",
        epoch_id=1,
        turn_index=1,
        user_text="Busy day with many topics.",
        assistant_text="Logged everything.",
        timestamp=now - 60,
    )
    home.journal_dir.mkdir(parents=True, exist_ok=True)
    (home.journal_dir / "2026-12-23.md").write_text("# 2026-12-23\n- Summary\n", encoding="utf-8")

    # Unlimited autonomous budget -> each tier gets its own default max_turns.
    budget_mod.update_budget_config(home_root=home.root, unlimited=True)
    srv = FakeChat([
        {"content": "Light done."},
        {"content": "Daily done."},
        {"content": "Weekly done."},
        {"content": "Override done."},
    ])
    try:
        _configure_chat(srv.url)
        for tier, expected in (("light", 24), ("daily", 40), ("weekly", 48)):
            res = reflection.run_reflection(tier, force=True, now_ts=now)
            assert res["ok"] is True and res["error"] == ""
            cfg = json.loads((session.sessions_dir() / res["session_id"] / "config.json").read_text(encoding="utf-8"))
            assert cfg["max_turns"] == expected

        # Explicit max_turns override takes precedence over tier default.
        res_override = reflection.run_reflection("daily", max_turns=40, force=True, now_ts=now)
        assert res_override["ok"] is True
        cfg_override_path = session.sessions_dir() / res_override["session_id"] / "config.json"
        cfg_override = json.loads(cfg_override_path.read_text(encoding="utf-8"))
        assert cfg_override["max_turns"] == 40
    finally:
        srv.close()

    # Tight daily turn budget still clamps tier default.
    budget_mod.update_budget_config(home_root=home.root, unlimited=False, daily_max_turns=15, daily_max_runs=10)
    srv2 = FakeChat([{"content": "Clamped daily done."}])
    try:
        _configure_chat(srv2.url)
        res_clamped = reflection.run_reflection("daily", force=True, now_ts=now + 3600)
        assert res_clamped["ok"] is True
        cfg_clamped_path = session.sessions_dir() / res_clamped["session_id"] / "config.json"
        cfg_clamped = json.loads(cfg_clamped_path.read_text(encoding="utf-8"))
        assert 1 <= cfg_clamped["max_turns"] <= 15
    finally:
        srv2.close()


def test_reflection_max_turns_failure_surfaces_error_and_preserves_cursor():
    home = AssistantHome()
    home.bootstrap()
    budget_mod.update_budget_config(home_root=home.root, unlimited=True)
    ep_store = episodes.EpisodeStore(home.episodes_db_path)
    now = _dt.datetime(2026, 12, 23, 22, 0, tzinfo=_dt.timezone.utc).timestamp()
    ep_store.record_episode(
        session_id="s-maxturns",
        epoch_id=1,
        turn_index=1,
        user_text="Long day.",
        assistant_text="Many files.",
        timestamp=now - 30,
    )
    before = reflection.load_reflection_state(home.root)

    # Every turn returns a tool call so the 2-turn reflection hits stopped_max_turns.
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": "echo step1"})]},
        {"tool_calls": [("bash", {"command": "echo step2"})]},
    ])
    try:
        _configure_chat(srv.url)
        res = reflection.run_reflection("daily", max_turns=2, force=True, now_ts=now)
        assert res["ok"] is False
        assert res["status"] == "failed"
        assert "max_turns=2" in res["error"]
        assert reflection.load_reflection_state(home.root)["daily"] == before["daily"]
    finally:
        srv.close()


def test_reflection_assistant_json_tier_max_turns_override():
    home = AssistantHome()
    home.bootstrap()
    meta_path = home.root / "assistant.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    meta["reflection"] = {
        "max_turns": {
            "light": 30,
            "daily": 50,
            "weekly": True,  # invalid bool ignored
            "bad": -5,
        }
    }
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert reflection.default_max_turns_for_tier("light", home_root=home.root) == 30
    assert reflection.default_max_turns_for_tier("daily", home_root=home.root) == 50
    assert reflection.default_max_turns_for_tier("weekly", home_root=home.root) == 48
