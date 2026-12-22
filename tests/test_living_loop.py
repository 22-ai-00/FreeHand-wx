"""Tests for the first-principles living assistant loop, unified MAP/topics context, auto-recall, and installer."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fake_providers import FakeChat
from freehand import cli, export, server, session
from freehand.assistant import budget as budget_mod
from freehand.assistant import episodes, lifecycle, recall, rolling
from freehand.assistant import home as assistant_home
from freehand.assistant import ideas as ideas_mod
from freehand.assistant import scheduler as sched_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore


def test_bootstrap_ethos_map_topics_and_four_starter_skills(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    res = home.bootstrap()
    assert res["git_initialized"] is True

    from freehand.assistant import i18n

    self_text = home.self_path.read_text(encoding="utf-8")
    if i18n.is_zh(home.root):
        assert "清晰理解目标" in self_text
        assert "人类可行性第一性原理" in self_text
        assert "总结、沉淀、模仿学习与创新" in self_text
        assert "诚实与证据优先" in self_text
    else:
        assert "Clarify the Goal" in self_text
        assert "Human-Feasibility First Principle" in self_text
        assert "Summarize, Distill, Imitate & Innovate" in self_text
        assert "Honesty & Evidence First" in self_text

    assert home.map_path.is_file()
    assert "[[topic-slug]]" in home.map_path.read_text(encoding="utf-8")
    assert (home.topics_dir / ".gitkeep").is_file()

    expected = ("problem-solving", "browser-control", "desktop-control", "skill-learning", "self-config")
    for name in expected:
        skill_path = home.skills_dir / name / "SKILL.md"
        assert skill_path.is_file(), name
        meta = session.front_matter(skill_path.read_text(encoding="utf-8"))
        assert meta.get("name") == name and meta.get("description")

    # Customize one skill and MAP.md; delete another skill and commit.
    ps_path = home.skills_dir / "problem-solving" / "SKILL.md"
    ps_path.write_text("---\nname: problem-solving\ndescription: Custom\n---\n# Custom\n", encoding="utf-8")
    home.map_path.write_text("# MAP\n- [[custom-topic]] active\n", encoding="utf-8")
    bc_path = home.skills_dir / "browser-control" / "SKILL.md"
    bc_path.unlink()
    c1 = home.commit_turn(session_id="s1", turn_index=1)
    assert c1["committed"] is True

    # Re-bootstrap must neither overwrite customized files nor resurrect intentionally deleted starter skills.
    home.bootstrap()
    assert "# Custom" in ps_path.read_text(encoding="utf-8")
    assert "[[custom-topic]]" in home.map_path.read_text(encoding="utf-8")
    assert not bc_path.exists()

    # /veto rolls back all three changes in one step.
    veto = home.veto_last_turn()
    assert veto["ok"] is True
    assert bc_path.is_file()
    assert "# Custom" not in ps_path.read_text(encoding="utf-8")
    assert "[[custom-topic]]" not in home.map_path.read_text(encoding="utf-8")


def test_probe_host_capabilities_is_read_only(tmp_path):
    root = assistant_home._resolve_home_path()
    assert not root.exists()
    caps = assistant_home.probe_host_capabilities(root)
    for key in ("os", "desktop_gui", "cua_driver", "browsers", "npx", "playwright_cli", "browser_mcp", "tools"):
        assert key in caps
    assert not root.exists()
    assert not (root / "episodes.sqlite").exists()

    formatted = assistant_home.format_host_capabilities(caps)
    assert "Host capabilities (observed read-only at start):" in formatted
    assert "OS & Desktop:" in formatted
    assert "Desktop Control: cua-driver" in formatted
    assert "Browser Automation:" in formatted

    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    ctx = home.context_block()
    assert "Host capabilities (observed read-only at start):" in ctx
    assert f"## MAP.md (`{home.map_path}`)" in ctx


def test_auto_recall_episodes_cjk_english_exclusion_and_strip(tmp_path, monkeypatch):
    root = tmp_path / "ray-home"
    # Read-only when episodes.sqlite and topics/ do not exist.
    assert recall.build_recall_context("秘密代号 玄武-7749", home_root=root) == ""
    assert not (root / "episodes.sqlite").exists()

    store = episodes.EpisodeStore(root / "episodes.sqlite")
    now = time.time()
    store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=1,
        user_text="请记住秘密代号 玄武-7749，这是我们下周发布的项目代号。",
        assistant_text="已记住下周发布的秘密代号 玄武-7749。",
        timestamp=now - 3600,
    )
    store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=2,
        user_text="deploy pipeline retry logic uses exponential backoff",
        assistant_text="Confirmed exponential backoff on deploy pipeline.",
        timestamp=now - 1800,
    )
    store.record_episode(
        session_id="canon-1",
        epoch_id=1,
        turn_index=3,
        user_text="今天天气真不错，适合出去散步",
        assistant_text="确实适合放松。",
        timestamp=now - 60,
    )

    # Trivial greetings, short text, slash commands, and irrelevant queries inject nothing.
    for msg in ("", "hi", "ok", "好的", "谢谢！", "在吗", "/status", "量子引力黑洞辐射公式"):
        assert recall.build_recall_context(msg, session_id="canon-1", home_root=root) == "", msg

    # Active turns == 3 excludes the last 2 turns (turn 2 & turn 3), while keeping rolled/older turn 1.
    assert recall.build_recall_context(
        "deploy pipeline backoff", session_id="canon-1", active_turns=3, home_root=root
    ) == ""
    recalled_cjk = recall.build_recall_context(
        "我们下周发布的秘密代号是什么？", session_id="canon-1", active_turns=3, home_root=root
    )
    assert "<recalled-memory>" in recalled_cjk and "玄武-7749" in recalled_cjk

    # After rollover with keep_turns=0, active_turns=0 makes turn 2 immediately recallable too.
    recalled_en = recall.build_recall_context(
        "deploy pipeline backoff", session_id="canon-1", active_turns=0, home_root=root
    )
    assert "exponential backoff" in recalled_en

    # Toggle via env var and assistant.json.
    monkeypatch.setenv("FREEHAND_AUTO_RECALL", "0")
    assert recall.build_recall_context(
        "我们下周发布的秘密代号是什么？", session_id="canon-1", active_turns=0, home_root=root
    ) == ""
    monkeypatch.delenv("FREEHAND_AUTO_RECALL", raising=False)
    assistant_home.atomic_write_json(root / "assistant.json", {"auto_recall": False})
    assert recall.build_recall_context(
        "我们下周发布的秘密代号是什么？", session_id="canon-1", active_turns=0, home_root=root
    ) == ""

    # Stripping removes leading <recalled-memory> block without altering quoted prose later.
    wrapped = "<recalled-memory>\nold note\n</recalled-memory>\n\nHello <recalled-memory>quoted</recalled-memory>"
    assert export.user_text(wrapped) == "Hello <recalled-memory>quoted</recalled-memory>"
    extracted = episodes.extract_turn_fields([{"role": "user", "content": wrapped}])
    assert extracted["user_text"] == "Hello <recalled-memory>quoted</recalled-memory>"


def test_associative_topic_one_hop_link_recall(tmp_path):
    root = tmp_path / "ray-home"
    (root / "topics").mkdir(parents=True)
    (root / "topics" / "feishu-bot.md").write_text(
        "# Feishu Bot Integration\nPersistent WS adapter setup; depends on [[ws-lifecycle]].\n",
        encoding="utf-8",
    )
    (root / "topics" / "ws-lifecycle.md").write_text(
        "# WS Lifecycle\nDedicated per-adapter asyncio loop prevents shutdown hangs.\n",
        encoding="utf-8",
    )
    (root / "MAP.md").write_text(
        "# MAP\n- [[feishu-bot]] active; 依赖 [[ws-lifecycle]]\n- [[unrelated-topic]] cooking recipes\n",
        encoding="utf-8",
    )

    block = recall.build_recall_context(
        "How is the feishu bot integration configured?",
        home_root=root,
        max_chars=1200,
    )
    assert "<recalled-memory>" in block
    assert "[[feishu-bot]]" in block
    assert "[[ws-lifecycle]]" in block
    assert "Dedicated per-adapter asyncio loop" in block
    assert "unrelated-topic" not in block
    assert len(block) <= 1200


def test_controller_auto_recall_prompt_cache_safe_and_no_recursive_pollution(tmp_path):
    srv = FakeChat([
        {"content": "好的，已记住秘密代号 玄武-7749。"},
        {"content": "OK, noted your second topic."},
        {"content": "你们下周发布的秘密代号是 玄武-7749。"},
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

        r1 = local.submit(
            {"text": "请记住秘密代号 玄武-7749，这是我们下周发布的项目代号。", "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r1["result"]["status"] == "started"
        canon = hub.ensure_assistant_session()
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 1) and time.time() < deadline:
            time.sleep(0.02)

        # Turn 2 checks prompt-cache prefix invariance: prior messages stay byte-for-byte identical.
        prefix_after_t1 = json.loads(json.dumps(srv.requests[0]["messages"]))
        r2 = local.submit(
            {"text": "Completely unrelated weather remark about rainy afternoons.",
             "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r2["result"]["status"] == "started"
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 2) and time.time() < deadline:
            time.sleep(0.02)
        assert srv.requests[1]["messages"][:len(prefix_after_t1)] == prefix_after_t1

        # Roll everything out of transcript.json (keep_turns=0).
        roll = rolling.rollover_controller(canon, force=True, keep_turns=0, reason="test")
        assert roll["rolled"] is True
        assert "玄武-7749" not in (canon.dir / "transcript.json").read_text(encoding="utf-8")

        # Turn 3 asks without mentioning memory search -> silent <recalled-memory> injects Turn 1.
        r3 = local.submit(
            {"text": "我们下周发布的秘密代号是什么？", "chat_id": "dm-1", "sender_id": "owner-1"},
            wait=True,
            timeout=20,
        )
        assert r3["result"]["status"] == "started"
        deadline = time.time() + 10.0
        while (canon.busy or len(srv.requests) < 3) and time.time() < deadline:
            time.sleep(0.02)
        last_user = srv.requests[2]["messages"][-1]["content"]
        assert "<recalled-memory>" in last_user and "玄武-7749" in last_user

        # Persisted episode for Turn 3 must NOT contain <recalled-memory>.
        ep_store = episodes.EpisodeStore(assistant_home.episodes_db_path())
        latest = ep_store.recent(limit=1, session_id=canon.dir.name)[0]
        assert "<recalled-memory>" not in latest["user_text"]
        assert "我们下周发布的秘密代号是什么？" in latest["user_text"]
    finally:
        lifecycle.reset_savoring_state()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_budget_wind_down_threshold(tmp_path):
    db = tmp_path / "budget.sqlite"
    cfg = budget_mod.BudgetConfig(daily_max_cost_usd=1.0, daily_max_turns=10, daily_max_runs=10)
    bt = budget_mod.BudgetTracker(db, config=cfg)

    r1 = bt.try_acquire(kind="cron", title="run1", now_ts=1_700_000_000.0)
    bt.record_outcome(r1["run_id"], status="completed", cost_usd=0.80, turns=8, now_ts=1_700_000_010.0)
    st = bt.status(now_ts=1_700_000_010.0)
    assert st["wind_down"] is False and st["tripped"] is False

    # Cost reaches 0.85 -> wind_down=True while tripped stays False.
    r2 = bt.try_acquire(kind="cron", title="run2", now_ts=1_700_000_020.0)
    bt.record_outcome(r2["run_id"], status="completed", cost_usd=0.05, turns=0, now_ts=1_700_000_030.0)
    st2 = bt.status(now_ts=1_700_000_030.0)
    assert st2["wind_down"] is True and st2["wind_down_by"] == "daily_max_cost_usd"
    assert st2["tripped"] is False

    # Turns cap at >=85%.
    db_t = tmp_path / "budget_t.sqlite"
    bt_t = budget_mod.BudgetTracker(db_t, config=budget_mod.BudgetConfig(10.0, 20, 20))
    rt = bt_t.try_acquire(kind="cron", title="t1", now_ts=1_700_000_000.0)
    bt_t.record_outcome(rt["run_id"], status="completed", cost_usd=0.0, turns=17, now_ts=1_700_000_010.0)
    st_t = bt_t.status(now_ts=1_700_000_010.0)
    assert st_t["wind_down"] is True and st_t["wind_down_by"] == "daily_max_turns" and st_t["tripped"] is False

    # Runs cap at >=85%.
    db_r = tmp_path / "budget_r.sqlite"
    bt_r = budget_mod.BudgetTracker(db_r, config=budget_mod.BudgetConfig(10.0, 100, 10))
    for i in range(9):
        rr = bt_r.try_acquire(kind="cron", title=f"r{i}", now_ts=1_700_000_000.0 + i)
        bt_r.record_outcome(rr["run_id"], status="completed", cost_usd=0.0, turns=0, now_ts=1_700_000_001.0 + i)
    st_r = bt_r.status(now_ts=1_700_000_020.0)
    assert st_r["wind_down"] is True and st_r["wind_down_by"] == "daily_max_runs" and st_r["tripped"] is False


def test_idle_light_savoring_trigger_cancel_and_guards(tmp_path, monkeypatch):
    from freehand.assistant import reflection

    root = assistant_home.assistant_home()
    monkeypatch.setenv("FREEHAND_SAVORING_MIN_TURNS", "2")
    monkeypatch.setenv("FREEHAND_SAVORING_IDLE_S", "60")
    lifecycle.reset_savoring_state(root)

    calls: list[str] = []
    monkeypatch.setattr(
        reflection,
        "run_reflection",
        lambda tier, **kw: (calls.append(tier) or {"ok": True, "tier": tier}),
    )

    try:
        ctrl = SimpleNamespace(busy=False, elsewhere=False, closed=False)
        t0 = 1_700_000_000.0
        # 1 turn is below min_turns=2.
        lifecycle._record_savoring_turn(ctrl, source="canonical", now_ts=t0, episode={"turn_index": 1})
        assert lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 120, sync=True) == {
            "triggered": False, "reason": "below_min_turns",
        }
        # 2nd turn qualifies, but not idle yet.
        lifecycle._record_savoring_turn(ctrl, source="canonical", now_ts=t0 + 10, episode={"turn_index": 2})
        assert lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 30, sync=True) == {
            "triggered": False, "reason": "not_idle",
        }
        # Active turn cancels armed timer and refreshes idle clock.
        lifecycle._cancel_savoring_timer(root, touch_ts=t0 + 50)
        assert lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 80, sync=True) == {
            "triggered": False, "reason": "not_idle",
        }
        # Controller busy skips savoring.
        busy_ctrl = SimpleNamespace(busy=True, elsewhere=False, closed=False)
        assert lifecycle.maybe_trigger_savoring(busy_ctrl, home_root=root, now_ts=t0 + 200, sync=True) == {
            "triggered": False, "reason": "controller_busy",
        }
        # Budget wind-down skips savoring.
        monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD", "1.0")
        bt = budget_mod.BudgetTracker(root / "budget.sqlite")
        run = bt.try_acquire(kind="cron", title="spend", now_ts=t0 + 200)
        bt.record_outcome(run["run_id"], status="completed", cost_usd=0.9, turns=1, now_ts=t0 + 201)
        assert lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 202, sync=True) == {
            "triggered": False, "reason": "budget_wind_down",
        }
        # Fresh budget headroom allows savoring to fire once and resets counter.
        (root / "budget.sqlite").unlink()
        fired = lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 202, sync=True)
        assert fired["triggered"] is True and calls == ["light"]
        assert lifecycle.maybe_trigger_savoring(ctrl, home_root=root, now_ts=t0 + 400, sync=True) == {
            "triggered": False, "reason": "below_min_turns",
        }
    finally:
        lifecycle.reset_savoring_state(root)


def test_install_living_idempotent_and_check_idle_explore(tmp_path, capsys, monkeypatch):
    assert cli.main(["cron", "install-living", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert len(first["created"]) == 2
    assert all(not s["enabled"] for s in first["created"])
    by_name = {s["name"]: s for s in first["created"]}
    assert set(by_name) == {"idle-explore", "daily-reflection"}
    assert by_name["idle-explore"]["handback"] == "on_error"
    assert by_name["daily-reflection"]["handback"] == "always"

    # Second call is idempotent.
    assert cli.main(["cron", "install-living", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["created"] == [] and len(second["existing"]) == 2

    # --enable turns both on idempotently.
    assert cli.main(["cron", "install-living", "--enable", "--json"]) == 0
    third = json.loads(capsys.readouterr().out)
    assert len(third["enabled"]) == 2
    assert all(s["enabled"] for s in third["existing"])

    root = assistant_home._resolve_home_path()
    # Empty idea pool -> zero-LLM skip (exit 1).
    assert sched_mod.check_idle_explore(root) == 1
    assert capsys.readouterr().out == ""

    # Add open idea -> returns 0 with compact JSON payload.
    idea_store = ideas_mod.IdeaStore(root / "ideas.sqlite")
    idea = idea_store.add("Benchmark recall latency", body="Measure FTS5 query time", tags="perf", priority=2)
    assert sched_mod.check_idle_explore(root) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == idea["id"] and out["title"] == "Benchmark recall latency"

    # Once budget enters wind_down (>=85%), check_idle_explore skips at zero LLM cost.
    now = time.time()
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD", "1.0")
    bt = budget_mod.BudgetTracker(root / "budget.sqlite")
    r = bt.try_acquire(kind="cron", title="cap", now_ts=now)
    bt.record_outcome(r["run_id"], status="completed", cost_usd=0.90, turns=1, now_ts=now)
    assert sched_mod.check_idle_explore(root, now_ts=now) == 1
    assert capsys.readouterr().out == ""


def test_install_sh_syntax_and_flags():
    repo = Path(__file__).resolve().parents[1]
    script = repo / "install.sh"
    assert subprocess.run(["sh", "-n", str(script)], check=False).returncode == 0
    assert subprocess.run(["bash", "-n", str(script)], check=False).returncode == 0

    dry_local = subprocess.run([str(script), "--dry-run"], capture_output=True, text=True, check=True)
    assert "uv tool install --force" in dry_local.stdout and "[all]" in dry_local.stdout

    dry_feishu = subprocess.run(
        [str(script), "--dry-run", "--feishu"], capture_output=True, text=True, check=True
    )
    assert "[feishu]" in dry_feishu.stdout

    dry_no_ch = subprocess.run(
        [str(script), "--dry-run", "--no-channels"], capture_output=True, text=True, check=True
    )
    assert "[all]" not in dry_no_ch.stdout and "[feishu]" not in dry_no_ch.stdout

    dry_gh = subprocess.run([str(script), "--dry-run", "--github"], capture_output=True, text=True, check=True)
    assert "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git" in dry_gh.stdout

    bad = subprocess.run([str(script), "--github", "--editable"], capture_output=True, text=True, check=False)
    assert bad.returncode == 2 and "--editable requires a local checkout" in bad.stderr
