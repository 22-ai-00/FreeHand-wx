"""Unit and integration tests for Phase 3 persistent background worker pool and handback."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import AssistantHome
from freehand.assistant import home as assistant_home
from freehand.assistant import workers as workers_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from repl_driver import wait_until


def _all_text(body: dict) -> str:
    parts: list[str] = []
    for msg in body.get("messages") or []:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
    return "\n".join(parts)


def _last_user_text(body: dict) -> str:
    for msg in reversed(body.get("messages") or []):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "\n".join(
                    str(b.get("text") or "") for b in content if isinstance(b, dict)
                )
    return ""


def _user_payload(body: dict) -> str:
    return _last_user_text(body).rsplit("</context>", 1)[-1].strip()


def _hub_req(base: str, token: str, path: str, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode()}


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
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, hub, local, base


def _configure_chat(url: str, model: str = "mock-chat") -> None:
    session.save_setting("provider", "openai-chat")
    session.save_setting("model", model)
    session.save_setting("api_base", url)


def test_assistant_info_and_worker_cli_command_invariants():
    info = assistant_home.assistant_info(None)
    assert info["workers"]["exists"] is False
    assert info["workers"]["running"] == 0
    assert info["workers"]["queued"] == 0
    assert info["workers"]["max_concurrent"] == 4
    root = assistant_home._resolve_home_path()
    assert not (root / "workers.sqlite").exists()

    cmd = f"{assistant_home.worker_cli_command()} list --json"
    proc = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"cmd failed ({cmd}): {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["count"] == 0
    assert payload["workers"] == []
    assert not (root / "workers.sqlite").exists()


def test_workers_sqlite_excluded_from_assistant_home_git():
    home = AssistantHome()
    home.bootstrap()
    db = home.workers_db_path
    db.write_bytes(b"sqlite-bytes")
    db.with_name("workers.sqlite-wal").write_bytes(b"wal-bytes")
    db.with_name("workers.sqlite-shm").write_bytes(b"shm-bytes")
    res = home.commit_turn(reason="test")
    assert res["committed"] is False
    home.memory_path.write_text("# MEMORY\n- 2026-12-19: worker check\n", encoding="utf-8")
    res2 = home.commit_turn(reason="test")
    assert res2["committed"] is True
    assert not any("workers.sqlite" in f for f in res2["files"])


def test_concurrency_limit_fifo_queue_and_burst_coalesced_handback(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_MAX_WORKERS", "2")
    assert workers_mod.load_max_workers() == 2

    started_order: list[str] = []
    started_lock = threading.Lock()
    active_workers = 0
    max_observed = 0
    gate = threading.Event()
    handback_calls: list[str] = []

    def handler(body):
        nonlocal active_workers, max_observed
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            handback_calls.append(payload)
            return {"content": f"SYNTH_BURST({len(handback_calls)})"}
        for tag in ("TASK_1", "TASK_2", "TASK_3"):
            if tag in payload:
                with started_lock:
                    started_order.append(tag)
                    active_workers += 1
                    max_observed = max(max_observed, active_workers)
                if tag in ("TASK_1", "TASK_2"):
                    gate.wait(timeout=10.0)
                with started_lock:
                    active_workers -= 1
                return {"content": f"DONE_{tag}"}
        return {"content": "UNKNOWN"}

    srv = FakeChat([handler] * 20)
    httpd, hub, local, _base = _start_hub_with_local(tmp_path)
    hub.workers.handback_coalesce_s = 0.35
    try:
        _configure_chat(srv.url)
        w1 = hub.workers.spawn("Run TASK_1", title="T1", cwd=tmp_path)
        w2 = hub.workers.spawn("Run TASK_2", title="T2", cwd=tmp_path)
        w3 = hub.workers.spawn("Run TASK_3", title="T3", cwd=tmp_path)

        assert w1["status"] == "running"
        assert w2["status"] == "running"
        assert w3["status"] == "queued"

        wait_until(lambda: len(started_order) == 2, timeout=10.0)
        assert set(started_order) == {"TASK_1", "TASK_2"}
        assert hub.workers.get_worker(w3["id"])["status"] == "queued"

        gate.set()
        wait_until(
            lambda: all(hub.workers.get_worker(w["id"])["status"] == "completed" for w in (w1, w2, w3)),
            timeout=15.0,
        )
        assert max_observed <= 2
        assert started_order[2] == "TASK_3"

        wait_until(
            lambda: all(hub.workers.get_worker(w["id"])["reported_at"] is not None for w in (w1, w2, w3)),
            timeout=15.0,
        )
        # All 3 completions finished within the coalesce window and share no gateway origin -> reported cleanly once.
        combined = "\n".join(handback_calls)
        for w in (w1, w2, w3):
            assert combined.count(f"Worker `{w['id']}`") == 1
        assert len(handback_calls) <= 2
        # No gateway origin -> nothing spammed to LocalAdapter outbox.
        assert local.outbox() == []
    finally:
        gate.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_cold_start_reconciliation_and_queued_resume(tmp_path):
    # Prepare one session that finished before crash, one mid-turn orphan, and one queued worker.
    done_dir = session.create(tmp_path, interactive=True, web=True)
    (done_dir / "log").mkdir(exist_ok=True)
    (done_dir / "log" / "journal.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "user", "text": "do work"}),
            json.dumps({"kind": "assistant", "text": "RECOVERED_RESULT_OK"}),
            json.dumps({"kind": "turn_end", "status": "replied", "summary": ""}),
        ]) + "\n",
        encoding="utf-8",
    )

    orphan_dir = session.create(tmp_path, interactive=True, web=True)
    (orphan_dir / "log").mkdir(exist_ok=True)
    (orphan_dir / "log" / "journal.jsonl").write_text(
        json.dumps({"kind": "user", "text": "halfway"}) + "\n",
        encoding="utf-8",
    )

    already_reported_dir = session.create(tmp_path, interactive=True, web=True)
    (already_reported_dir / "log").mkdir(exist_ok=True)
    (already_reported_dir / "log" / "journal.jsonl").write_text(
        "\n".join([
            json.dumps({"kind": "user", "text": "old task"}),
            json.dumps({"kind": "assistant", "text": "OLD_DONE"}),
            json.dumps({"kind": "turn_end", "status": "replied", "summary": ""}),
        ]) + "\n",
        encoding="utf-8",
    )

    db_path = assistant_home.workers_db_path()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(workers_mod._SCHEMA_SQL)
    now = time.time()
    rows = [
        ("w-done1111", "Done before crash", "p", str(tmp_path), done_dir.name, "running", now - 30, None, None),
        ("w-orph2222", "Mid-turn crash", "p", str(tmp_path), orphan_dir.name, "running", now - 20, None, None),
        ("w-old33333", "Already reported", "p", str(tmp_path), already_reported_dir.name, "completed",
         now - 60, now - 50, now - 45),
        ("w-que44444", "Queued task", "Run RECOVERED_QUEUE", str(tmp_path), "", "queued", now - 10, None, None),
    ]
    conn.executemany(
        """
        INSERT INTO workers (
            id, title, prompt, cwd, session_id, status, created_at, finished_at, reported_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()

    handback_texts: list[str] = []

    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            handback_texts.append(payload)
            return {"content": "RECOVERY_HANDBACK_OK"}
        if "RECOVERED_QUEUE" in payload:
            return {"content": "QUEUE_FINISHED_OK"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 10)
    _configure_chat(srv.url)
    httpd, hub, _local, _base = _start_hub_with_local(tmp_path, max_workers=2)
    hub.workers.handback_coalesce_s = 0.05
    try:
        # make_server already ran reconcile_on_startup()!
        assert hub.workers.get_worker("w-done1111")["status"] == "completed"
        assert "RECOVERED_RESULT_OK" in hub.workers.get_worker("w-done1111")["result_summary"]
        assert hub.workers.get_worker("w-orph2222")["status"] == "interrupted"
        assert "restart" in hub.workers.get_worker("w-orph2222")["error"].lower()

        wait_until(lambda: hub.workers.get_worker("w-que44444")["status"] == "completed", timeout=10.0)
        wait_until(
            lambda: (
                hub.workers.get_worker("w-done1111")["reported_at"] is not None
                and hub.workers.get_worker("w-que44444")["reported_at"] is not None
            ),
            timeout=10.0,
        )
        # Already-reported worker must NOT be handed back again after restart.
        combined = "\n".join(handback_texts)
        assert "w-old33333" not in combined
        assert combined.count("Worker `w-done1111`") == 1
        assert combined.count("Worker `w-que44444`") == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_foreground_isolation_stop_busy_queue_and_single_origin_handback(tmp_path):
    worker_started = threading.Event()
    worker_release = threading.Event()
    fg_entered = threading.Event()
    fg_release = threading.Event()
    events_log: list[str] = []

    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            events_log.append("handback")
            return {"content": "PROACTIVE_HANDBACK: WORKER_ARTIFACT_DONE"}
        if "DO_BG_TASK" in payload:
            worker_started.set()
            worker_release.wait(timeout=10.0)
            events_log.append("worker_done")
            return {"content": "WORKER_ARTIFACT_DONE"}
        if "HOLD_FG" in payload:
            fg_entered.set()
            fg_release.wait(timeout=10.0)
            events_log.append("fg_done")
            return {"content": "FG_REPLY_OK"}
        return {"content": "OTHER"}

    srv = FakeChat([handler] * 12)
    httpd, hub, local, _base = _start_hub_with_local(tmp_path, max_workers=2)
    hub.workers.handback_coalesce_s = 0.05
    try:
        _configure_chat(srv.url)
        # Spawn a worker originating from local:dm-iso.
        w = hub.workers.spawn(
            "DO_BG_TASK",
            title="Isolated worker",
            cwd=tmp_path,
            origin_platform="local",
            origin_chat_id="dm-iso",
            origin_reply_to="msg-orig",
        )
        assert worker_started.wait(timeout=10.0)

        # Hold foreground busy while worker completes!
        fg_req = local.submit(
            {"text": "HOLD_FG", "chat_id": "dm-iso", "sender_id": "owner-1", "message_id": "msg-fg"},
            wait=False,
        )
        assert fg_req["result"]["status"] == "started"
        assert fg_entered.wait(timeout=10.0)

        # Worker finishes while foreground is busy: must queue handback without SessionBusy or interrupting FG.
        worker_release.set()
        wait_until(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=10.0)
        time.sleep(0.25)
        canonical = hub.ensure_assistant_session()
        assert canonical.busy is True
        assert "fg_done" not in events_log

        # Release foreground turn: FG reply arrives, then queued handback runs and delivers ONCE proactively.
        fg_release.set()
        wait_until(lambda: hub.workers.get_worker(w["id"])["reported_at"] is not None, timeout=15.0)
        wait_until(
            lambda: any("PROACTIVE_HANDBACK" in m["text"] for m in local.outbox("dm-iso") if not m["progress"]),
            timeout=10.0,
        )
        time.sleep(0.2)
        finals = [m["text"] for m in local.outbox("dm-iso") if not m["progress"] and m["text"]]
        assert sum("FG_REPLY_OK" in t for t in finals) == 1
        assert sum("PROACTIVE_HANDBACK" in t for t in finals) == 1
        assert events_log.index("fg_done") < events_log.index("handback")

        # Now start a second worker and run foreground /stop while BOTH run -> worker must NOT be canceled.
        worker_started.clear()
        worker_release.clear()
        fg_entered.clear()
        fg_release.clear()
        w2 = hub.workers.spawn("DO_BG_TASK", title="Survives /stop", cwd=tmp_path)
        assert worker_started.wait(timeout=10.0)
        local.submit({"text": "HOLD_FG", "chat_id": "dm-iso", "sender_id": "owner-1"}, wait=False)
        assert fg_entered.wait(timeout=10.0)
        stop_res = local.submit({"text": "/stop", "chat_id": "dm-iso", "sender_id": "owner-1"}, wait=True)
        assert any(t in stop_res["outbox"][-1]["text"] for t in ("Stop requested", "已请求停止"))
        wait_until(lambda: not canonical.busy, timeout=10.0)
        assert hub.workers.get_worker(w2["id"])["status"] == "running"

        worker_release.set()
        wait_until(lambda: hub.workers.get_worker(w2["id"])["status"] == "completed", timeout=10.0)
    finally:
        worker_release.set()
        fg_release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_handback_evicted_by_foreground_stop_retries_and_delivers(tmp_path):
    fg_entered = threading.Event()
    fg_release = threading.Event()

    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            return {"content": "RETRIED_HANDBACK_OK"}
        if "HOLD_FG" in payload:
            fg_entered.set()
            fg_release.wait(timeout=10.0)
            return {"content": "FG_DONE"}
        if "FAST_BG" in payload:
            return {"content": "FAST_BG_OK"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 10)
    httpd, hub, local, _base = _start_hub_with_local(tmp_path, max_workers=2)
    hub.workers.handback_coalesce_s = 0.05
    hub.workers.handback_retry_s = 0.15
    try:
        _configure_chat(srv.url)
        canonical = hub.ensure_assistant_session()
        local.submit({"text": "HOLD_FG", "chat_id": "dm-ev", "sender_id": "owner-1"}, wait=False)
        assert fg_entered.wait(timeout=10.0)

        w = hub.workers.spawn(
            "FAST_BG",
            title="Evicted handback",
            cwd=tmp_path,
            origin_platform="local",
            origin_chat_id="dm-ev",
        )
        wait_until(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=10.0)
        wait_until(lambda: len(canonical.deferred) == 1, timeout=10.0)

        # /stop clears canonical.deferred -> handback must detect eviction and retry automatically.
        local.submit({"text": "/stop", "chat_id": "dm-ev", "sender_id": "owner-1"}, wait=True)
        fg_release.set()
        wait_until(lambda: hub.workers.get_worker(w["id"])["reported_at"] is not None, timeout=15.0)
        assert hub.workers.get_worker(w["id"])["report_attempts"] >= 2
        wait_until(
            lambda: any("RETRIED_HANDBACK_OK" in m["text"] for m in local.outbox("dm-ev") if not m["progress"]),
            timeout=10.0,
        )
    finally:
        fg_release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_worker_send_cancel_and_max_turns_override(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            return {"content": "HB_OK"}
        if "LOOP_FOREVER" in _all_text(body):
            return {"tool_calls": [("bash", {"command": "echo tick"})]}
        if "HOLD_CANCEL" in payload:
            entered.set()
            release.wait(timeout=10.0)
            return {"content": "SHOULD_STOP"}
        if "STEP_TWO" in payload:
            return {"content": "RESUMED_OK"}
        if "FIRST_STEP" in payload:
            return {"content": "FIRST_OK"}
        if "HOLD_SLOT" in payload:
            entered.set()
            release.wait(timeout=10.0)
            return {"content": "SLOT_DONE"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 25)
    httpd, hub, _local, base = _start_hub_with_local(tmp_path, max_workers=1)
    hub.workers.handback_coalesce_s = 0.05
    try:
        _configure_chat(srv.url)

        # 1. Resume a finished worker via HTTP /send (reuses session_id, increments run_generation).
        st, spawned = _hub_req(base, hub.token, "/api/assistant/workers", {
            "prompt": "FIRST_STEP",
            "title": "Send test",
            "cwd": str(tmp_path),
        })
        assert st == 200
        wid = spawned["id"]
        orig_sid = spawned["session_id"]
        wait_until(lambda: hub.workers.get_worker(wid)["status"] == "completed", timeout=10.0)
        wait_until(lambda: hub.workers.get_worker(wid)["reported_at"] is not None, timeout=10.0)

        st, sent = _hub_req(base, hub.token, f"/api/assistant/workers/{wid}/send", {"message": "STEP_TWO"})
        assert st == 200 and sent["delivery"] == "resumed"
        wait_until(
            lambda: (
                hub.workers.get_worker(wid)["status"] == "completed"
                and hub.workers.get_worker(wid)["run_generation"] == 2
            ),
            timeout=10.0,
        )
        rec = hub.workers.get_worker(wid)
        assert rec["session_id"] == orig_sid
        assert "RESUMED_OK" in rec["result_summary"]

        # 2. Cancel queued worker while slot is occupied, then cancel running worker.
        st, holder = _hub_req(base, hub.token, "/api/assistant/workers", {
            "prompt": "HOLD_CANCEL",
            "title": "Holder",
            "cwd": str(tmp_path),
        })
        assert st == 200 and entered.wait(timeout=10.0)
        st, queued = _hub_req(base, hub.token, "/api/assistant/workers", {
            "prompt": "NEVER_RUN",
            "title": "Queued",
            "cwd": str(tmp_path),
        })
        assert st == 200 and queued["status"] == "queued"

        st, c_q = _hub_req(base, hub.token, f"/api/assistant/workers/{queued['id']}/cancel", {})
        assert st == 200 and c_q["canceled"] is True and c_q["worker"]["status"] == "canceled"

        st, c_r = _hub_req(base, hub.token, f"/api/assistant/workers/{holder['id']}/cancel", {})
        assert st == 200 and c_r["canceled"] is True
        release.set()
        wait_until(lambda: hub.workers.get_worker(holder["id"])["status"] == "canceled", timeout=10.0)

        # 3. max_turns per-worker override is enforced by worker session.
        st, capped = _hub_req(base, hub.token, "/api/assistant/workers", {
            "prompt": "LOOP_FOREVER",
            "title": "Turn cap",
            "cwd": str(tmp_path),
            "max_turns": 1,
        })
        assert st == 200
        wait_until(lambda: hub.workers.get_worker(capped["id"])["status"] == "failed", timeout=10.0)
        assert "max_turns=1" in hub.workers.get_worker(capped["id"])["error"]
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_origin_propagation_via_bash_cli_and_gateway_workers_commands(tmp_path, capsys):
    def handler(body):
        payload = _user_payload(body)
        if payload.startswith("[worker-handback]"):
            return {"content": "ORIGIN_HANDBACK_OK"}
        if "SPAWN_VIA_CLI" in _all_text(body) and any(m.get("role") == "tool" for m in body.get("messages") or []):
            return {"content": "SPAWNED_PROMPTLY"}
        if "SPAWN_VIA_CLI" in payload:
            spawn_cmd = (
                f"{assistant_home.worker_cli_command()} spawn "
                f"'DO_CHILD_JOB' --title 'CLI child' --cwd {tmp_path} --json"
            )
            return {"tool_calls": [("bash", {"command": spawn_cmd})]}
        if "DO_CHILD_JOB" in payload:
            return {"content": "CHILD_JOB_FINISHED"}
        return {"content": "OK"}

    srv = FakeChat([handler] * 12)
    httpd, hub, local, _base = _start_hub_with_local(tmp_path, max_workers=2)
    hub.workers.handback_coalesce_s = 0.05
    try:
        _configure_chat(srv.url)
        # Foreground turn spawns a worker via login-shell `worker_cli_command()`; origin inherits from FREEHAND_SESSION.
        res = local.submit(
            {
                "text": "SPAWN_VIA_CLI",
                "chat_id": "dm-origin",
                "sender_id": "owner-1",
                "message_id": "msg-origin-1",
            },
            wait=True,
            timeout=20,
        )
        assert res["result"]["status"] == "started"
        assert any("SPAWNED_PROMPTLY" in m["text"] for m in res["outbox"] if not m["progress"])

        listed = hub.workers.list_workers(limit=10)["workers"]
        assert len(listed) == 1
        child = listed[0]
        assert child["origin_platform"] == "local"
        assert child["origin_chat_id"] == "dm-origin"
        assert child["origin_reply_to"] == "msg-origin-1"

        wait_until(lambda: hub.workers.get_worker(child["id"])["status"] == "completed", timeout=10.0)
        wait_until(
            lambda: any("ORIGIN_HANDBACK_OK" in m["text"] for m in local.outbox("dm-origin") if not m["progress"]),
            timeout=10.0,
        )

        # Gateway /workers and /status commands run in Python with zero extra LLM calls.
        before = len(srv.requests)
        st_cmd = local.submit({"text": "/status", "chat_id": "dm-origin", "sender_id": "owner-1"}, wait=True)
        assert any(t in st_cmd["outbox"][-1]["text"] for t in ("Workers:", "后台 Worker"))

        wk_cmd = local.submit({"text": "/workers", "chat_id": "dm-origin", "sender_id": "owner-1"}, wait=True)
        assert child["id"] in wk_cmd["outbox"][-1]["text"]

        wk_st = local.submit(
            {"text": f"/workers status {child['id']}", "chat_id": "dm-origin", "sender_id": "owner-1"},
            wait=True,
        )
        assert "completed" in wk_st["outbox"][-1]["text"]

        wk_c = local.submit(
            {"text": f"/workers cancel {child['id']}", "chat_id": "dm-origin", "sender_id": "owner-1"},
            wait=True,
        )
        wk_c_txt = wk_c["outbox"][-1]["text"]
        assert "already `completed`" in wk_c_txt or "已处于 `completed`" in wk_c_txt
        assert len(srv.requests) == before

        # CLI `freehand worker result <id> --json` works cleanly too.
        rc = cli.main(["worker", "result", child["id"], "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["id"] == child["id"] and out["status"] == "completed"
        assert "CHILD_JOB_FINISHED" in out["result_text"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
