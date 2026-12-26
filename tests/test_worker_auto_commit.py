"""Tests for automatic AssistantHome Git checkpoints on background worker completion."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from fake_providers import FakeChat
from freehand import server, session
from freehand.assistant import AssistantHome
from freehand.assistant import workers as workers_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from repl_driver import wait_until


def _last_user_text(body: dict) -> str:
    for msg in reversed(body.get("messages") or []):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def _user_payload(body: dict) -> str:
    return _last_user_text(body).rsplit("</context>", 1)[-1].strip()


def _configure_chat(url: str, model: str = "mock-chat") -> None:
    session.save_setting("provider", "openai-chat")
    session.save_setting("model", model)
    session.save_setting("api_base", url)


def _start_hub_with_local(tmp_path: Path, *, max_workers: int | None = None):
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    if max_workers is not None:
        hub.workers._explicit_max = max_workers
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local}, progress_interval_s=999.0)
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, hub, local


def _git_log_body(home: AssistantHome, rev: str = "HEAD") -> str:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "show", "-s", "--format=%B", rev],
        cwd=home.root,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_load_worker_auto_commit_config_precedence(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    cfg_path = root / "assistant.json"

    # Default is enabled.
    assert workers_mod.load_worker_auto_commit(root) is True

    # Nested assistant.json["workers"]["auto_commit"] toggles it off/on.
    cfg_path.write_text(json.dumps({"workers": {"auto_commit": False}}), encoding="utf-8")
    assert workers_mod.load_worker_auto_commit(root) is False

    cfg_path.write_text(json.dumps({"workers": {"auto_commit": "yes"}}), encoding="utf-8")
    assert workers_mod.load_worker_auto_commit(root) is True

    # Legacy top-level fallback works when nested key is absent.
    cfg_path.write_text(json.dumps({"worker_auto_commit": False}), encoding="utf-8")
    assert workers_mod.load_worker_auto_commit(root) is False

    # Nested key wins over top-level fallback.
    cfg_path.write_text(
        json.dumps({"worker_auto_commit": False, "workers": {"auto_commit": True}}),
        encoding="utf-8",
    )
    assert workers_mod.load_worker_auto_commit(root) is True

    # Env var overrides assistant.json; invalid env var falls back cleanly.
    monkeypatch.setenv("FREEHAND_WORKER_AUTO_COMMIT", "0")
    assert workers_mod.load_worker_auto_commit(root) is False
    monkeypatch.setenv("FREEHAND_WORKER_AUTO_COMMIT", "not-a-bool")
    assert workers_mod.load_worker_auto_commit(root) is True

    # Corrupt workers config degrades safely to default.
    monkeypatch.delenv("FREEHAND_WORKER_AUTO_COMMIT", raising=False)
    cfg_path.write_text(json.dumps({"workers": "invalid"}), encoding="utf-8")
    assert workers_mod.load_worker_auto_commit(root) is True


def test_commit_turn_subject_prefix_extra_meta_and_bootstrap_guard(tmp_path):
    home = AssistantHome(tmp_path / "ray-home")
    home.bootstrap()

    # Custom subject prefix + extra metadata headers.
    home.memory_path.write_text("# MEMORY\n- checkpoint item\n", encoding="utf-8")
    res = home.commit_turn(
        session_id="sess-w1",
        reason="worker:completed",
        subject_prefix="worker w-12345678\nignored-line",
        extra_meta={
            "Worker": "w-12345678",
            "Title": "[Cron] nightly-audit\nwith newline",
            "Kind": "should-not-override",
            "Session": "should-not-override",
        },
    )
    assert res["committed"] is True
    assert res["subject"].startswith("worker w-12345678 ignored-line: MEMORY.md")
    body = _git_log_body(home)
    assert "Kind: worker:completed" in body
    assert "Session: sess-w1" in body
    assert "Worker: w-12345678" in body
    assert "Title: [Cron] nightly-audit with newline" in body
    assert "should-not-override" not in body

    # Spoofed bootstrap prefix is neutralized so /veto cannot be permanently blocked.
    home.memory_path.write_text("# MEMORY\n- second item\n", encoding="utf-8")
    spoof = home.commit_turn(reason="worker:completed", subject_prefix="  Bootstrap : ")
    assert spoof["committed"] is True
    assert not spoof["subject"].lower().startswith("bootstrap:")
    assert spoof["subject"].startswith("turn n/a:")
    veto = home.veto_last_turn()
    assert veto["ok"] is True


def test_completed_worker_auto_commits_managed_edits_excludes_secrets_and_vetos_cleanly(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    orig_mem = home.memory_path.read_text(encoding="utf-8")
    base_commits = len(home.history(limit=20))

    # Simulate a worker that writes tracked files (MEMORY.md, skill, bin) AND forbidden runtime/secret files.
    def handler(body):
        payload = _user_payload(body)
        if "EDIT_HOME_TASK" in payload:
            home.memory_path.write_text(orig_mem + "- 2026-12-26: worker fact\n", encoding="utf-8")
            skill_md = home.skills_dir / "audit-helper" / "SKILL.md"
            skill_md.parent.mkdir(parents=True, exist_ok=True)
            skill_md.write_text("---\nname: audit-helper\ndescription: Helper\n---\n", encoding="utf-8")
            tool = home.bin_dir / "check-tool"
            tool.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            (home.root / "secrets.env").write_text("API_KEY=do-not-commit\n", encoding="utf-8")
            (home.root / "channels.json").write_text('{"secret":"nope"}\n', encoding="utf-8")
            return {"content": "WORKER_EDITS_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 6)
    _configure_chat(srv.url)
    httpd, hub, _local = _start_hub_with_local(tmp_path, max_workers=2)
    try:
        w = hub.workers.spawn(
            "EDIT_HOME_TASK",
            title="Autonomous audit",
            cwd=home.workspace_dir,
            handback="never",
        )
        wait_until(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=10.0)

        # Commit must already exist deterministically the moment status == completed.
        hist = home.history(limit=20)
        assert len(hist) == base_commits + 1
        latest = hist[0]
        assert latest["subject"].startswith(f"worker {w['id']}:")
        assert latest["kind"] == "worker:completed"
        assert latest["is_bootstrap"] is False
        assert "MEMORY.md" in latest["files"]
        assert "skills/audit-helper/SKILL.md" in latest["files"]
        assert "bin/check-tool" in latest["files"]
        for forbidden in ("secrets.env", "channels.json", "workers.sqlite"):
            assert forbidden not in latest["files"]

        body = _git_log_body(home)
        assert f"Worker: {w['id']}" in body
        assert "Title: Autonomous audit" in body

        # Single /veto rolls back ONLY this worker's edits and leaves forbidden/runtime files untouched.
        veto = home.veto_last_turn()
        assert veto["ok"] is True
        assert home.memory_path.read_text(encoding="utf-8") == orig_mem
        assert not (home.bin_dir / "check-tool").exists()
        assert not (home.skills_dir / "audit-helper" / "SKILL.md").exists()
        assert (home.root / "secrets.env").is_file()
        assert (home.root / "channels.json").is_file()
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_scheduled_worker_commits_before_wait_returns_and_before_handback(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    orig_mem = home.memory_path.read_text(encoding="utf-8")
    handback_seen_commits: list[str] = []

    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            # By the time handback runs, the worker commit must already be at HEAD and tree must be clean.
            hist = home.history(limit=5)
            handback_seen_commits.append(hist[0]["subject"] if hist else "")
            return {"content": "HANDBACK_OK"}
        if "CRON_EDIT_HOME" in payload:
            home.memory_path.write_text(orig_mem + "- 2026-12-26: scheduled update\n", encoding="utf-8")
            return {"content": "CRON_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 8)
    _configure_chat(srv.url)
    httpd, hub, _local = _start_hub_with_local(tmp_path, max_workers=2)
    hub.workers.handback_coalesce_s = 0.05
    try:
        sched = hub.scheduler.add_schedule(
            name="nightly-audit",
            kind="cron",
            expr="0 3 * * *",
            target="worker",
            prompt="CRON_EDIT_HOME",
            handback="always",
        )
        res = hub.scheduler.trigger_schedule(sched["id"], force=True, wait=True, timeout=15.0)
        wid = res["worker"]["id"]
        assert res["run"]["status"] == "completed"

        # Immediately upon trigger_schedule(wait=True) returning, checkpoint commit is already landed.
        hist = home.history(limit=5)
        assert hist[0]["subject"].startswith(f"worker {wid}: MEMORY.md")
        assert hist[0]["kind"] == "worker:completed"
        assert "Title: [Cron] nightly-audit" in _git_log_body(home)

        wait_until(lambda: hub.workers.get_worker(wid)["reported_at"] is not None, timeout=10.0)
        assert handback_seen_commits and handback_seen_commits[0].startswith(f"worker {wid}: MEMORY.md")
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_clean_worker_failed_worker_canceled_worker_and_opt_out_skip_commit(tmp_path, monkeypatch):
    home = AssistantHome()
    home.bootstrap()
    orig_mem = home.memory_path.read_text(encoding="utf-8")
    base_commits = len(home.history(limit=20))

    cancel_entered = threading.Event()
    cancel_release = threading.Event()

    def handler(body):
        payload = _user_payload(body)
        if "CLEAN_TASK" in payload:
            return {"content": "NO_FILES_TOUCHED"}
        if "FAIL_TASK" in payload:
            home.memory_path.write_text(orig_mem + "- partial failed edit\n", encoding="utf-8")
            return {"tool_calls": [("bash", {"command": "echo step"})]}
        if "CANCEL_TASK" in payload:
            home.memory_path.write_text(orig_mem + "- partial canceled edit\n", encoding="utf-8")
            cancel_entered.set()
            cancel_release.wait(timeout=10.0)
            return {"content": "AFTER_CANCEL"}
        if "OPTOUT_TASK" in payload:
            home.memory_path.write_text(orig_mem + "- opt-out edit\n", encoding="utf-8")
            return {"content": "OPTOUT_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 12)
    _configure_chat(srv.url)
    httpd, hub, _local = _start_hub_with_local(tmp_path, max_workers=2)
    try:
        # 1. Clean completed worker produces zero empty commits.
        w_clean = hub.workers.spawn("CLEAN_TASK", title="clean", cwd=home.workspace_dir, handback="never")
        wait_until(lambda: hub.workers.get_worker(w_clean["id"])["status"] == "completed", timeout=10.0)
        assert len(home.history(limit=20)) == base_commits

        # 2. Failed worker (max_turns reached) does NOT auto-commit partial edits.
        w_fail = hub.workers.spawn(
            "FAIL_TASK",
            title="max-turns fail",
            cwd=home.workspace_dir,
            max_turns=1,
            handback="never",
        )
        wait_until(lambda: hub.workers.get_worker(w_fail["id"])["status"] == "failed", timeout=10.0)
        assert len(home.history(limit=20)) == base_commits
        home.memory_path.write_text(orig_mem, encoding="utf-8")

        # 3. Canceled worker does NOT auto-commit partial edits.
        w_cancel = hub.workers.spawn("CANCEL_TASK", title="to cancel", cwd=home.workspace_dir, handback="never")
        assert cancel_entered.wait(timeout=10.0)
        hub.workers.cancel(w_cancel["id"])
        cancel_release.set()
        wait_until(lambda: hub.workers.get_worker(w_cancel["id"])["status"] == "canceled", timeout=10.0)
        assert len(home.history(limit=20)) == base_commits
        home.memory_path.write_text(orig_mem, encoding="utf-8")

        # 4. Opt-out via assistant.json (live, no restart) skips auto-commit.
        (home.root / "assistant.json").write_text(
            json.dumps({"workers": {"auto_commit": False}}),
            encoding="utf-8",
        )
        w_off = hub.workers.spawn("OPTOUT_TASK", title="opt-out json", cwd=home.workspace_dir, handback="never")
        wait_until(lambda: hub.workers.get_worker(w_off["id"])["status"] == "completed", timeout=10.0)
        assert len(home.history(limit=20)) == base_commits

        # 5. Live env override re-enables auto-commit without restarting the daemon.
        monkeypatch.setenv("FREEHAND_WORKER_AUTO_COMMIT", "1")
        w_on = hub.workers.spawn("OPTOUT_TASK", title="opt-in env", cwd=home.workspace_dir, handback="never")
        wait_until(lambda: hub.workers.get_worker(w_on["id"])["status"] == "completed", timeout=10.0)
        assert len(home.history(limit=20)) == base_commits + 1
        assert home.history(limit=1)[0]["subject"].startswith(f"worker {w_on['id']}:")
    finally:
        cancel_release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_uninitialized_standalone_db_dir_is_never_bootstrapped(tmp_path):
    standalone_dir = tmp_path / "standalone"
    standalone_dir.mkdir()
    db_path = standalone_dir / "workers.sqlite"
    (standalone_dir / "unrelated.txt").write_text("leave me alone\n", encoding="utf-8")

    wm = workers_mod.WorkerManager(hub=None, db_path=db_path)
    try:
        now = time.time()
        with wm._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at, run_generation)
                    VALUES ('w-solo1', 'solo', 'p', ?, '', 'running', 'never', ?, 1)
                    """,
                    (str(standalone_dir), now),
                )
        assert wm._finalize_worker("w-solo1", 1, "completed", "done", "") is True
        assert not (standalone_dir / ".git").exists()
        assert not (standalone_dir / "SELF.md").exists()
    finally:
        wm.shutdown()


def test_reconcile_on_startup_commits_completed_workers_only(tmp_path):
    # Case 1: single completed stale worker -> commits with worker <id> subject.
    home1 = AssistantHome(tmp_path / "home1")
    home1.bootstrap()
    done_dir = session.create(tmp_path, interactive=True, web=True)
    (done_dir / "log").mkdir(exist_ok=True)
    (done_dir / "log" / "journal.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "user", "text": "work"}),
            json.dumps({"kind": "assistant", "text": "DONE_BEFORE_RESTART"}),
            json.dumps({"kind": "turn_end", "status": "replied", "summary": ""}),
        ]) + "\n",
        encoding="utf-8",
    )
    home1.memory_path.write_text(home1.memory_path.read_text(encoding="utf-8") + "- crash recovery\n", encoding="utf-8")

    db1 = home1.root / "workers.sqlite"
    conn = sqlite3.connect(str(db1))
    conn.executescript(workers_mod._SCHEMA_SQL)
    conn.execute(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at)
        VALUES ('w-rec1111', '[Cron] recovered', 'p', ?, ?, 'running', 'never', ?)
        """,
        (str(tmp_path), done_dir.name, time.time() - 20),
    )
    conn.commit()
    conn.close()

    wm1 = workers_mod.WorkerManager(hub=None, db_path=db1)
    try:
        stats1 = wm1.reconcile_on_startup()
        assert stats1["completed"] == 1
        latest1 = home1.history(limit=5)[0]
        assert latest1["subject"].startswith("worker w-rec1111: MEMORY.md")
        assert latest1["kind"] == "worker:reconcile"
    finally:
        wm1.shutdown()

    # Case 2: multiple completed stale workers -> combined 'workers reconcile' checkpoint.
    home2 = AssistantHome(tmp_path / "home2")
    home2.bootstrap()
    done_dir2 = session.create(tmp_path, interactive=True, web=True)
    (done_dir2 / "log").mkdir(exist_ok=True)
    (done_dir2 / "log" / "journal.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "user", "text": "work2"}),
            json.dumps({"kind": "assistant", "text": "DONE2"}),
            json.dumps({"kind": "turn_end", "status": "replied", "summary": ""}),
        ]) + "\n",
        encoding="utf-8",
    )
    home2.memory_path.write_text(home2.memory_path.read_text(encoding="utf-8") + "- multi recovery\n", encoding="utf-8")

    db2 = home2.root / "workers.sqlite"
    conn2 = sqlite3.connect(str(db2))
    conn2.executescript(workers_mod._SCHEMA_SQL)
    conn2.executemany(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at)
        VALUES (?, ?, 'p', ?, ?, 'running', 'never', ?)
        """,
        [
            ("w-reca", "A", str(tmp_path), done_dir.name, time.time() - 30),
            ("w-recb", "B", str(tmp_path), done_dir2.name, time.time() - 25),
        ],
    )
    conn2.commit()
    conn2.close()

    wm2 = workers_mod.WorkerManager(hub=None, db_path=db2)
    try:
        stats2 = wm2.reconcile_on_startup()
        assert stats2["completed"] == 2
        latest2 = home2.history(limit=5)[0]
        assert latest2["subject"].startswith("workers reconcile: MEMORY.md")
        assert latest2["kind"] == "worker:reconcile"
        body2 = _git_log_body(home2)
        assert "Workers: w-reca, w-recb" in body2
    finally:
        wm2.shutdown()

    # Case 3: interrupted-only stale worker must NOT auto-commit dirty files.
    home3 = AssistantHome(tmp_path / "home3")
    home3.bootstrap()
    base3 = len(home3.history(limit=10))
    orphan_dir = session.create(tmp_path, interactive=True, web=True)
    (orphan_dir / "log").mkdir(exist_ok=True)
    (orphan_dir / "log" / "journal.jsonl").write_text(
        json.dumps({"kind": "user", "text": "halfway"}) + "\n",
        encoding="utf-8",
    )
    home3.memory_path.write_text(home3.memory_path.read_text(encoding="utf-8") + "- half write\n", encoding="utf-8")

    db3 = home3.root / "workers.sqlite"
    conn3 = sqlite3.connect(str(db3))
    conn3.executescript(workers_mod._SCHEMA_SQL)
    conn3.execute(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at)
        VALUES ('w-orph1', 'orphan', 'p', ?, ?, 'running', 'never', ?)
        """,
        (str(tmp_path), orphan_dir.name, time.time() - 10),
    )
    conn3.commit()
    conn3.close()

    wm3 = workers_mod.WorkerManager(hub=None, db_path=db3)
    try:
        stats3 = wm3.reconcile_on_startup()
        assert stats3["interrupted"] == 1
        assert len(home3.history(limit=10)) == base3
    finally:
        wm3.shutdown()


def test_concurrent_cancel_and_send_wait_for_in_flight_commit_without_dropping_hook(tmp_path, monkeypatch):
    home = AssistantHome(tmp_path / "race-home")
    home.bootstrap()
    home.memory_path.write_text(home.memory_path.read_text(encoding="utf-8") + "- race edit\n", encoding="utf-8")

    commit_entered = threading.Event()
    commit_release = threading.Event()
    orig_commit_turn = AssistantHome.commit_turn

    def slow_commit(self, *args, **kwargs):
        commit_entered.set()
        commit_release.wait(timeout=10.0)
        return orig_commit_turn(self, *args, **kwargs)

    monkeypatch.setattr(AssistantHome, "commit_turn", slow_commit)

    class _DummyHub:
        controllers: dict = {}

    wm = workers_mod.WorkerManager(hub=_DummyHub(), db_path=home.root / "workers.sqlite")
    try:
        now = time.time()
        with wm._connect() as conn:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at, run_generation)
                    VALUES (?, ?, 'p', ?, '', 'running', 'never', ?, 1)
                    """,
                    [
                        ("w-race-cancel", "race-cancel", str(tmp_path), now),
                        ("w-race-send", "race-send", str(tmp_path), now),
                    ],
                )

        # 1. cancel() during in-flight commit waits and observes settled 'completed' state.
        cancel_hook_statuses: list[str] = []
        wm.register_finalize_hook("w-race-cancel", lambda rec: cancel_hook_statuses.append(rec["status"]))
        fin_res: list[bool] = []
        t_fin = threading.Thread(
            target=lambda: fin_res.append(wm._finalize_worker("w-race-cancel", 1, "completed", "ok", "")),
        )
        t_fin.start()
        assert commit_entered.wait(timeout=5.0)

        cancel_out: dict = {}
        t_cancel = threading.Thread(target=lambda: cancel_out.update(wm.cancel("w-race-cancel")))
        t_cancel.start()
        time.sleep(0.08)
        assert t_cancel.is_alive()  # Blocked waiting on fin_ev, did not race to cancel!
        commit_release.set()
        t_fin.join(timeout=5.0)
        t_cancel.join(timeout=5.0)

        assert fin_res == [True]
        assert cancel_out["canceled"] is False
        assert cancel_out["already_terminal"] is True
        assert cancel_out["worker"]["status"] == "completed"
        assert cancel_hook_statuses == ["completed"]
        assert home.history(limit=5)[0]["subject"].startswith("worker w-race-cancel:")

        # 2. send() during in-flight commit waits so gen-1 finishes & runs hook before gen-2 resumes.
        commit_entered.clear()
        commit_release.clear()
        home.memory_path.write_text(home.memory_path.read_text(encoding="utf-8") + "- send race\n", encoding="utf-8")
        send_hook_statuses: list[str] = []
        wm.register_finalize_hook("w-race-send", lambda rec: send_hook_statuses.append(rec["status"]))
        monkeypatch.setattr(wm, "_drain_queue", lambda: 0)

        t_fin2 = threading.Thread(
            target=lambda: wm._finalize_worker("w-race-send", 1, "completed", "gen1-ok", ""),
        )
        t_fin2.start()
        assert commit_entered.wait(timeout=5.0)

        send_out: dict = {}
        t_send = threading.Thread(target=lambda: send_out.update(wm.send("w-race-send", "follow up gen2")))
        t_send.start()
        time.sleep(0.08)
        assert t_send.is_alive()  # Waiting for gen-1 finalization!
        commit_release.set()
        t_fin2.join(timeout=5.0)
        t_send.join(timeout=5.0)

        assert send_hook_statuses == ["completed"]
        assert send_out["delivery"] == "resumed"
        assert send_out["worker"]["run_generation"] == 2
        assert home.history(limit=5)[0]["subject"].startswith("worker w-race-send:")
    finally:
        commit_release.set()
        wm.shutdown()


def test_git_error_does_not_break_worker_finalization_or_hooks(tmp_path, monkeypatch):
    home = AssistantHome(tmp_path / "err-home")
    home.bootstrap()

    def boom(self, *args, **kwargs):
        raise RuntimeError("simulated git lock error")

    monkeypatch.setattr(AssistantHome, "commit_turn", boom)

    wm = workers_mod.WorkerManager(hub=None, db_path=home.root / "workers.sqlite")
    try:
        with wm._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at, run_generation)
                    VALUES ('w-giterr', 'giterr', 'p', ?, '', 'running', 'never', ?, 1)
                    """,
                    (str(tmp_path), time.time()),
                )
        seen: list[str] = []
        wm.register_finalize_hook("w-giterr", lambda rec: seen.append(rec["status"]))
        assert wm._finalize_worker("w-giterr", 1, "completed", "finished ok", "") is True
        assert wm.get_worker("w-giterr")["status"] == "completed"
        assert seen == ["completed"]
    finally:
        wm.shutdown()


def test_concurrent_workers_completing_together_serialize_git_commits_cleanly(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    base_commits = len(home.history(limit=20))

    barrier = threading.Barrier(2, timeout=10.0)

    def handler(body):
        payload = _user_payload(body)
        if "CONC_A" in payload:
            (home.topics_dir / "conc-a.md").write_text("# A\n", encoding="utf-8")
            barrier.wait()
            return {"content": "A_DONE"}
        if "CONC_B" in payload:
            (home.topics_dir / "conc-b.md").write_text("# B\n", encoding="utf-8")
            barrier.wait()
            return {"content": "B_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 6)
    _configure_chat(srv.url)
    httpd, hub, _local = _start_hub_with_local(tmp_path, max_workers=2)
    try:
        w1 = hub.workers.spawn("CONC_A", title="conc-a", cwd=home.workspace_dir, handback="never")
        w2 = hub.workers.spawn("CONC_B", title="conc-b", cwd=home.workspace_dir, handback="never")
        wait_until(
            lambda: (
                hub.workers.get_worker(w1["id"])["status"] == "completed"
                and hub.workers.get_worker(w2["id"])["status"] == "completed"
            ),
            timeout=15.0,
        )
        # Both files are committed with zero git index.lock failures and clean worktree.
        hist = home.history(limit=20)
        assert len(hist) >= base_commits + 1
        committed_files = {f for entry in hist[: len(hist) - base_commits] for f in entry["files"]}
        assert "topics/conc-a.md" in committed_files
        assert "topics/conc-b.md" in committed_files
        st = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "status", "--porcelain"],
            cwd=home.root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert st.stdout.strip() == ""
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_resumed_worker_generation2_creates_separate_checkpoint_and_veto_granularity(tmp_path):
    home = AssistantHome()
    home.bootstrap()
    orig_mem = home.memory_path.read_text(encoding="utf-8")

    def handler(body):
        payload = _user_payload(body)
        if "GEN2_FOLLOWUP" in payload:
            home.memory_path.write_text(orig_mem + "- gen1\n- gen2\n", encoding="utf-8")
            return {"content": "GEN2_DONE"}
        if "GEN1_TASK" in payload:
            home.memory_path.write_text(orig_mem + "- gen1\n", encoding="utf-8")
            return {"content": "GEN1_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 6)
    _configure_chat(srv.url)
    httpd, hub, _local = _start_hub_with_local(tmp_path, max_workers=2)
    try:
        w = hub.workers.spawn("GEN1_TASK", title="Multi-gen worker", cwd=home.workspace_dir, handback="never")
        wait_until(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=10.0)
        c1 = home.history(limit=5)[0]
        assert c1["subject"].startswith(f"worker {w['id']}: MEMORY.md")

        # Resume the same worker for generation 2; it must create a distinct second checkpoint.
        resumed = hub.workers.send(w["id"], "GEN2_FOLLOWUP")
        assert resumed["delivery"] == "resumed"
        assert resumed["worker"]["run_generation"] == 2
        wait_until(
            lambda: (
                hub.workers.get_worker(w["id"])["run_generation"] == 2
                and hub.workers.get_worker(w["id"])["status"] == "completed"
            ),
            timeout=10.0,
        )
        hist = home.history(limit=5)
        assert hist[0]["commit"] != c1["commit"]
        assert hist[0]["subject"].startswith(f"worker {w['id']}: MEMORY.md")
        assert "- gen2" in home.memory_path.read_text(encoding="utf-8")

        # One /veto reverts ONLY generation 2, preserving generation 1 intact.
        veto = home.veto_last_turn()
        assert veto["ok"] is True
        mem_after = home.memory_path.read_text(encoding="utf-8")
        assert "- gen1" in mem_after and "- gen2" not in mem_after
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
