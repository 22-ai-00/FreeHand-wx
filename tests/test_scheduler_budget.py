"""Unit and integration tests for Phase 4 scheduler, triggers, pre-filters, notify, and budget guard."""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import scheduler as sched_mod
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.runtime import auth
from repl_driver import wait_until


def _hub_req(base: str, token: str | None, path: str, body=None, *, extra_headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        base + path,
        data=data,
        headers=headers,
        method="GET" if data is None else "POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw.startswith(b"{") else {"text": raw.decode()}


def _start_hub_with_local(tmp_path: Path, *, allow_owner: bool = True):
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    if allow_owner:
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


def _write_hub_json(base: str, token: str) -> None:
    assistant_home.atomic_write_json(
        auth.home() / "hub.json",
        {"url": f"{base}/?token={token}", "token": token, "pid": 1},
        mode=0o600,
    )


def test_assistant_info_read_only_and_cli_helpers():
    root = assistant_home._resolve_home_path()
    assert not root.exists()
    info = assistant_home.assistant_info(None)
    assert info["schedules"]["exists"] is False
    assert info["budget"]["exists"] is False
    assert info["ideas"]["exists"] is False
    assert info["workers"]["exists"] is False
    assert not root.exists()
    assert not (root / "schedules.sqlite").exists()
    assert not (root / "budget.sqlite").exists()
    assert not (root / "ideas.sqlite").exists()

    for cmd in (
        f"{assistant_home.cron_cli_command()} list --json",
        f"{assistant_home.cron_cli_command()} budget --json",
        f"{assistant_home.ideas_cli_command()} list --json",
    ):
        proc = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{cmd} failed: {proc.stderr}"
    assert not (root / "schedules.sqlite").exists()
    assert not (root / "budget.sqlite").exists()
    assert not (root / "ideas.sqlite").exists()
    assert "freehand" in assistant_home.notify_cli_command() or "-m freehand notify" in (
        assistant_home.notify_cli_command()
    )
    assert "reflect" in assistant_home.reflect_cli_command()


def test_cron_expression_parser_and_semantics():
    utc = _dt.timezone.utc
    c1 = sched_mod.CronExpression.parse("*/15 9-17 1,15 JAN-DEC MON-FRI")
    assert c1.matches(_dt.datetime(2026, 1, 15, 9, 30, tzinfo=utc))
    assert not c1.matches(_dt.datetime(2026, 1, 15, 9, 10, tzinfo=utc))
    assert not c1.matches(_dt.datetime(2026, 1, 15, 18, 0, tzinfo=utc))

    # Aliases
    assert sched_mod.CronExpression.parse("@hourly").minutes == frozenset({0})
    assert sched_mod.CronExpression.parse("@daily").hours == frozenset({0})
    assert sched_mod.CronExpression.parse("@weekly").dows == frozenset({0})
    assert sched_mod.CronExpression.parse("@monthly").doms == frozenset({1})

    # DOM + DOW both restricted -> OR semantics (Vixie cron).
    vixie = sched_mod.CronExpression.parse("0 12 13 * FRI")
    assert vixie.matches(_dt.datetime(2026, 3, 13, 12, 0, tzinfo=utc))  # Friday the 13th
    assert vixie.matches(_dt.datetime(2026, 4, 13, 12, 0, tzinfo=utc))  # Monday the 13th (DOM match)
    assert vixie.matches(_dt.datetime(2026, 3, 20, 12, 0, tzinfo=utc))  # Friday the 20th (DOW match)
    assert not vixie.matches(_dt.datetime(2026, 3, 14, 12, 0, tzinfo=utc))

    # DOW 7 normalizes to Sunday (0).
    sun = sched_mod.CronExpression.parse("0 10 * * 7")
    assert sun.matches(_dt.datetime(2026, 12, 20, 10, 0, tzinfo=utc))  # Sunday

    # Leap day jump-ahead resolves instantaneously.
    leap = sched_mod.CronExpression.parse("0 0 29 2 *")
    nxt = leap.next_after(_dt.datetime(2025, 1, 1, 0, 0, tzinfo=utc).timestamp(), tz=utc)
    nxt_dt = _dt.datetime.fromtimestamp(nxt, tz=utc)
    assert (nxt_dt.year, nxt_dt.month, nxt_dt.day, nxt_dt.hour, nxt_dt.minute) == (2028, 2, 29, 0, 0)

    for bad in ("", "* * *", "60 * * * *", "*/0 * * * *", "5-2 * * * *", "abc * * * *"):
        with pytest.raises(sched_mod.ScheduleError):
            sched_mod.CronExpression.parse(bad)


def test_once_heartbeat_and_file_watch_triggers(tmp_path):
    mgr = sched_mod.SchedulerManager(None, db_path=tmp_path / "schedules.sqlite")
    now = 1_700_000_000.0

    # Once auto-disables after firing.
    once = mgr.add_schedule(
        name="one-shot",
        kind="once",
        run_at=now - 5.0,
        prompt="hello once",
        target="notify",
        now_ts=now - 10.0,
    )
    assert once["enabled"] is True
    mgr.tick(now_ts=now)
    after_once = mgr.get_schedule(once["id"])
    assert after_once["enabled"] is False
    assert after_once["next_run_at"] is None
    assert after_once["run_count"] == 1
    assert mgr.tick(now_ts=now + 60.0) == []

    # Heartbeat advances next_run_at by interval_s.
    hb = mgr.add_schedule(
        name="hb",
        kind="heartbeat",
        interval_s=30.0,
        prompt="beat",
        target="notify",
        now_ts=now,
    )
    assert mgr.tick(now_ts=now + 10.0) == []
    fired = mgr.tick(now_ts=now + 31.0)
    assert len(fired) == 1
    after_hb = mgr.get_schedule(hb["id"])
    assert after_hb["next_run_at"] == pytest.approx(now + 61.0)
    assert after_hb["run_count"] == 1

    # File-watch does not spuriously fire on creation; fires once on change; skips unchanged ticks.
    watched = tmp_path / "inbox"
    watched.mkdir()
    fw = mgr.add_schedule(
        name="watch-inbox",
        kind="file_watch",
        watch_path=str(watched),
        interval_s=5.0,
        prompt="check inbox",
        target="notify",
        now_ts=now,
    )
    assert mgr.tick(now_ts=now + 6.0) == []
    assert mgr.get_schedule(fw["id"])["run_count"] == 0

    (watched / "note.md").write_text("new event\n", encoding="utf-8")
    res_fw = mgr.tick(now_ts=now + 12.0)
    assert len(res_fw) == 1
    assert mgr.get_schedule(fw["id"])["run_count"] == 1
    assert mgr.tick(now_ts=now + 18.0) == []
    assert mgr.get_schedule(fw["id"])["run_count"] == 1


def test_check_cmd_prefilter_skip_and_fire_with_worker_and_notify(tmp_path):
    flag = tmp_path / "trigger.flag"
    out_flag = tmp_path / "output.txt"
    llm_calls: list[dict] = []

    def handler(body):
        llm_calls.append(body)
        text = json.dumps(body)
        if "[worker-handback]" in text:
            return {"content": "HANDBACK: TRIGGERED_ALERT_SUMMARY"}
        return {"content": "TRIGGERED_ALERT_SUMMARY"}

    srv = FakeChat([handler] * 5)
    httpd, hub, local, base = _start_hub_with_local(tmp_path)
    try:
        _configure_chat(srv.url)
        # Register primary owner DM.
        local.submit({"text": "/help", "chat_id": "owner-chat", "sender_id": "owner-1"}, wait=True, timeout=10)

        # 1. Non-zero check_cmd skips at zero LLM cost.
        sched = hub.scheduler.add_schedule(
            name="flag-watch",
            kind="heartbeat",
            interval_s=3600.0,
            check_cmd=f"test -f '{flag}' && echo FOUND_FLAG",
            prompt="Summarize the flag condition.",
            target="worker",
            cwd=tmp_path,
        )
        skipped = hub.scheduler.trigger_schedule(sched["id"], wait=True)
        assert skipped["skipped"] is True
        assert skipped["run"]["status"] == "skipped"
        assert len(llm_calls) == 0
        assert hub.budget.status()["runs"] == 0
        assert hub.scheduler.get_schedule(sched["id"])["skip_count"] == 1

        # 2. require_output=True skips when stdout is empty even on exit 0.
        sched_empty = hub.scheduler.add_schedule(
            name="empty-out",
            kind="heartbeat",
            interval_s=3600.0,
            check_cmd=f"cat '{out_flag}' 2>/dev/null || true",
            require_output=True,
            prompt="Process output.",
            target="notify",
        )
        out_flag.write_text("   \n", encoding="utf-8")
        sk2 = hub.scheduler.trigger_schedule(sched_empty["id"], wait=True)
        assert sk2["skipped"] is True
        assert len(local.outbox("owner-chat")) == 1  # only the /help reply

        # 3. Once flag exists, check_cmd passes -> worker runs -> budget tracked -> proactive delivery!
        flag.write_text("ready\n", encoding="utf-8")
        fired = hub.scheduler.trigger_schedule(sched["id"], wait=True, timeout=20.0)
        assert fired["run"]["status"] == "completed"
        assert fired["run"]["turns"] >= 1
        assert "FOUND_FLAG" in json.dumps(llm_calls[0])

        bud = hub.budget.status()
        assert bud["runs"] == 1
        assert bud["turns"] >= 1
        wait_until(
            lambda: any("TRIGGERED_ALERT_SUMMARY" in m["text"] for m in local.outbox("owner-chat")),
            timeout=10.0,
        )

        # 4. require_output=True notify target fires with zero LLM cost when output is non-empty.
        calls_before_notify = len(llm_calls)
        out_flag.write_text("DISK_WARN_90", encoding="utf-8")
        n_res = hub.scheduler.trigger_schedule(sched_empty["id"], wait=True)
        assert n_res["run"]["status"] == "completed"
        assert len(llm_calls) == calls_before_notify
        assert any("DISK_WARN_90" in m["text"] for m in local.outbox("owner-chat"))
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_webhook_auth_and_foreground_non_duplicate_delivery(tmp_path):
    srv = FakeChat([{"content": "FOREGROUND_HOOK_OK"}])
    httpd, hub, local, base = _start_hub_with_local(tmp_path)
    try:
        _configure_chat(srv.url)
        local.submit({"text": "/help", "chat_id": "dm-hook", "sender_id": "owner-1"}, wait=True, timeout=10)

        st, created = _hub_req(base, hub.token, "/api/assistant/schedules", {
            "name": "deploy-hook",
            "kind": "webhook",
            "prompt": "Handle incoming deploy event.",
            "target": "foreground",
        })
        assert st == 200
        sched = created["schedule"]
        wh_token = sched["webhook_token"]
        assert wh_token

        # Listing endpoint must NEVER leak webhook_token.
        st, listed = _hub_req(base, hub.token, "/api/assistant/schedules")
        assert st == 200
        assert "webhook_token" not in listed["schedules"][0]
        assert listed["schedules"][0]["has_webhook_token"] is True

        # Missing or wrong token rejected (403).
        st_no, _ = _hub_req(base, None, f"/api/assistant/webhooks/{sched['id']}", {"event": "x"})
        assert st_no == 403
        st_bad, _ = _hub_req(
            base,
            None,
            f"/api/assistant/webhooks/{sched['id']}",
            {"event": "x"},
            extra_headers={"X-Webhook-Token": "wrong-token"},
        )
        assert st_bad == 403

        # Valid per-webhook token fires foreground turn and delivers ONCE.
        before = len(local.outbox("dm-hook"))
        st_ok, hook_res = _hub_req(
            base,
            None,
            f"/api/assistant/webhooks/{sched['id']}",
            {"event": "deploy_prod", "wait": True, "timeout": 20},
            extra_headers={"X-Webhook-Token": wh_token},
        )
        assert st_ok == 200
        assert hook_res["run"]["status"] == "completed"
        assert "deploy_prod" in json.dumps(srv.requests[0])

        time.sleep(0.3)
        new_msgs = [m["text"] for m in local.outbox("dm-hook")[before:] if not m["progress"]]
        assert sum("FOREGROUND_HOOK_OK" in t for t in new_msgs) == 1

        # Hub Bearer token also works.
        st_hub, _ = _hub_req(
            base,
            hub.token,
            f"/api/assistant/webhooks/{sched['id']}",
            {"event": "manual_hub", "wait": False},
        )
        assert st_hub == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_budget_circuit_breaker_cost_turns_runs_notice_and_manual_bypass(tmp_path, monkeypatch):
    # 1. Pure unit checks for cost trip, turn trip ($0 local endpoint), day rollover, and single notice.
    day1 = _dt.datetime(2026, 12, 19, 10, 0, tzinfo=_dt.timezone.utc).timestamp()
    day2 = _dt.datetime(2026, 12, 20, 10, 0, tzinfo=_dt.timezone.utc).timestamp()

    cost_bt = budget_mod.BudgetTracker(
        tmp_path / "cost.sqlite",
        config=budget_mod.BudgetConfig(daily_max_cost_usd=0.50, daily_max_turns=100, daily_max_runs=100),
    )
    a1 = cost_bt.try_acquire(kind="cron", source_id="s1", title="c1", now_ts=day1)
    assert a1["allowed"] is True
    cost_bt.record_outcome(a1["run_id"], status="completed", cost_usd=0.55, turns=2, now_ts=day1 + 1)
    b1 = cost_bt.try_acquire(kind="cron", source_id="s1", title="c1", now_ts=day1 + 2)
    assert b1["allowed"] is False and b1["tripped_by"] == "daily_max_cost_usd" and b1["should_notify"] is True
    b2 = cost_bt.try_acquire(kind="cron", source_id="s1", title="c1", now_ts=day1 + 3)
    assert b2["allowed"] is False and b2["should_notify"] is False  # deduplicated
    assert cost_bt.try_acquire(kind="cron", source_id="s1", title="c1", now_ts=day2)["allowed"] is True

    # Local $0 cost model protected by daily_max_turns.
    turn_bt = budget_mod.BudgetTracker(
        tmp_path / "turn.sqlite",
        config=budget_mod.BudgetConfig(daily_max_cost_usd=10.0, daily_max_turns=3, daily_max_runs=100),
    )
    t1 = turn_bt.try_acquire(kind="heartbeat", source_id="h1", title="hb", now_ts=day1)
    assert t1["allowed"] is True
    turn_bt.record_outcome(t1["run_id"], status="completed", cost_usd=0.0, cost_known=False, turns=3, now_ts=day1 + 1)
    t2 = turn_bt.try_acquire(kind="heartbeat", source_id="h1", title="hb", now_ts=day1 + 2)
    assert t2["allowed"] is False and t2["tripped_by"] == "daily_max_turns" and t2["should_notify"] is True

    # 2. Integration: daily_max_runs=1 blocks 2nd autonomous run (1 notice),
    #    while manual owner DM AND manual worker spawn remain completely unrestricted!
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_MAX_RUNS", "1")
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_MAX_TURNS", "20")
    monkeypatch.setenv("FREEHAND_DAILY_AUTONOMOUS_BUDGET_USD", "5.0")

    def handler(body):
        last_user = ""
        for msg in reversed(body.get("messages") or []):
            if msg.get("role") == "user":
                content = msg.get("content")
                last_user = content if isinstance(content, str) else json.dumps(content)
                break
        payload = last_user.rsplit("</context>", 1)[-1].strip()
        if payload.startswith("[worker-handback]"):
            return {"content": "HANDBACK_OK"}
        if "Manual check from owner" in payload:
            return {"content": "MANUAL_DM_STILL_WORKS"}
        if "Manual task" in payload:
            return {"content": "MANUAL_WORKER_STILL_WORKS"}
        return {"content": "AUTO_RUN_1_OK"}

    srv = FakeChat([handler] * 10)
    httpd, hub, local, _base = _start_hub_with_local(tmp_path)
    try:
        _configure_chat(srv.url)
        local.submit({"text": "/help", "chat_id": "owner-dm", "sender_id": "owner-1"}, wait=True, timeout=10)
        sched = hub.scheduler.add_schedule(
            name="auto-job",
            kind="heartbeat",
            interval_s=3600.0,
            prompt="Run auto job.",
            target="worker",
            cwd=tmp_path,
        )
        r1 = hub.scheduler.trigger_schedule(sched["id"], wait=True, timeout=20.0)
        assert r1["run"]["status"] == "completed"

        # 2nd and 3rd autonomous runs blocked with ONLY ONE daily notice sent to owner DM.
        r2 = hub.scheduler.trigger_schedule(sched["id"], wait=True)
        r3 = hub.scheduler.trigger_schedule(sched["id"], wait=True)
        assert r2["blocked"] is True and r2["run"]["status"] == "budget_exceeded"
        assert r3["blocked"] is True and r3["run"]["status"] == "budget_exceeded"
        notices = [m["text"] for m in local.outbox("owner-dm") if "Autonomous budget guard tripped" in m["text"]]
        assert len(notices) == 1

        # Direct owner DM succeeds despite tripped autonomous budget.
        dm_res = local.submit(
            {"text": "Manual check from owner", "chat_id": "owner-dm", "sender_id": "owner-1"},
            wait=True,
            timeout=20.0,
        )
        assert dm_res["result"]["status"] == "started"
        assert any("MANUAL_DM_STILL_WORKS" in m["text"] for m in dm_res["outbox"])

        # Manual worker spawn also succeeds despite tripped autonomous budget.
        mw = hub.workers.spawn("Manual task", title="manual", cwd=tmp_path)
        wait_until(lambda: hub.workers.get_worker(mw["id"])["status"] == "completed", timeout=15.0)
        assert "MANUAL_WORKER_STILL_WORKS" in hub.workers.get_worker(mw["id"])["result_summary"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_cli_notify_cron_and_gateway_cron_commands(tmp_path, capsys):
    httpd, hub, local, base = _start_hub_with_local(tmp_path)
    try:
        _write_hub_json(base, hub.token)
        local.submit({"text": "/help", "chat_id": "dm-cli", "sender_id": "owner-1"}, wait=True, timeout=10)

        # freehand notify
        assert cli.main(["notify", "PING_OWNER_PROACTIVE", "--json"]) == 0
        n_out = json.loads(capsys.readouterr().out)
        assert n_out["delivered"] is True and n_out["chat_id"] == "dm-cli"
        assert any("PING_OWNER_PROACTIVE" in m["text"] for m in local.outbox("dm-cli"))

        # freehand cron add / list / show / disable / enable / run / budget / delete
        assert cli.main([
            "cron", "add", "--name", "cli-hb", "--every", "600",
            "--prompt", "CLI_HB_MSG", "--target", "notify", "--json",
        ]) == 0
        created = json.loads(capsys.readouterr().out)
        sid = created["id"]

        assert cli.main(["cron", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["count"] == 1

        assert cli.main(["cron", "show", sid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["name"] == "cli-hb"

        assert cli.main(["cron", "disable", sid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["schedule"]["enabled"] is False

        assert cli.main(["cron", "enable", sid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["schedule"]["enabled"] is True

        assert cli.main(["cron", "run", sid, "--wait", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["run"]["status"] == "completed"
        assert any("CLI_HB_MSG" in m["text"] for m in local.outbox("dm-cli"))

        assert cli.main(["cron", "budget", "--json"]) == 0
        assert "daily_max_runs" in json.loads(capsys.readouterr().out)

        # Gateway /status and /cron commands
        st_res = local.submit({"text": "/status", "chat_id": "dm-cli", "sender_id": "owner-1"}, wait=True, timeout=10)
        st_text = st_res["outbox"][-1]["text"]
        assert any(t in st_text for t in ("Schedules:", "定时任务："))
        assert any(t in st_text for t in ("Autonomous budget", "自主预算"))
        assert any(t in st_text for t in ("Ideas:", "灵感池："))

        c_res = local.submit({"text": "/cron", "chat_id": "dm-cli", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert sid in c_res["outbox"][-1]["text"]

        p_res = local.submit(
            {"text": f"/cron pause {sid}", "chat_id": "dm-cli", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in p_res["outbox"][-1]["text"] for t in ("Paused", "已暂停"))

        r_res = local.submit(
            {"text": f"/cron resume {sid}", "chat_id": "dm-cli", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in r_res["outbox"][-1]["text"] for t in ("Resumed", "已恢复"))

        b_res = local.submit(
            {"text": "/cron budget", "chat_id": "dm-cli", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in b_res["outbox"][-1]["text"] for t in ("Autonomous budget", "每日自主预算"))

        d_res = local.submit(
            {"text": f"/cron del {sid}", "chat_id": "dm-cli", "sender_id": "owner-1"},
            wait=True,
            timeout=10,
        )
        assert any(t in d_res["outbox"][-1]["text"] for t in ("Deleted", "已删除"))
        assert hub.scheduler.list_schedules() == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_schedule_handback_quiet_completion_failure_and_explicit_notify(tmp_path, capsys):
    handback_calls: list[str] = []

    def handler(body):
        last_user = ""
        for msg in reversed(body.get("messages") or []):
            if msg.get("role") == "user":
                content = msg.get("content")
                last_user = content if isinstance(content, str) else json.dumps(content)
                break
        payload = last_user.rsplit("</context>", 1)[-1].strip()
        if payload.startswith("[worker-handback]"):
            handback_calls.append(payload)
            return {"content": "SCHED_FAIL_HANDBACK_OK"}
        if "SILENT_EXPLORE_OK" in payload:
            return {"content": "SILENT_EXPLORE_DONE"}
        if "SILENT_EXPLORE_FAIL" in payload:
            return {
                "content": "",
                "tool_calls": [
                    ("bash", {"command": "echo fail", "description": "fail"})
                ],
            }
        if "NEVER_FAIL_JOB" in payload:
            return {
                "content": "",
                "tool_calls": [
                    ("bash", {"command": "echo never", "description": "never"})
                ],
            }
        return {"content": "OK"}

    srv = FakeChat([handler] * 16)
    httpd, hub, local, base = _start_hub_with_local(tmp_path)
    hub.workers.handback_coalesce_s = 0.05
    try:
        _configure_chat(srv.url)
        _write_hub_json(base, hub.token)
        local.submit({"text": "/help", "chat_id": "owner-dm", "sender_id": "owner-1"}, wait=True, timeout=10)
        initial_dm_count = len(local.outbox("owner-dm"))

        # Non-worker targets reject non-default handback modes cleanly.
        with pytest.raises(sched_mod.ScheduleError):
            hub.scheduler.add_schedule(
                name="bad-notify",
                kind="heartbeat",
                interval_s=3600.0,
                prompt="hi",
                target="notify",
                handback="on_error",
            )
        with pytest.raises(sched_mod.ScheduleError):
            hub.scheduler.add_schedule(
                name="bad-fg",
                kind="heartbeat",
                interval_s=3600.0,
                prompt="hi",
                target="foreground",
                handback="never",
            )

        # 1. Quiet worker schedule (handback="on_error") completes silently without waking foreground or DM.
        quiet_sched = hub.scheduler.add_schedule(
            name="quiet-explore",
            kind="heartbeat",
            interval_s=3600.0,
            prompt="SILENT_EXPLORE_OK",
            target="worker",
            handback="on_error",
            cwd=tmp_path,
        )
        assert quiet_sched["handback"] == "on_error"
        res_ok = hub.scheduler.trigger_schedule(quiet_sched["id"], wait=True, timeout=15.0)
        assert res_ok["run"]["status"] == "completed"
        assert res_ok["worker"]["handback"] == "on_error"
        time.sleep(0.2)
        assert handback_calls == []
        assert len(local.outbox("owner-dm")) == initial_dm_count

        # Explicit notify and notify --mention continue working independently of quiet handback.
        assert cli.main(["notify", "EXPLICIT_HIGH_VALUE", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["delivered"] is True
        assert any("EXPLICIT_HIGH_VALUE" in m["text"] for m in local.outbox("owner-dm"))
        assert cli.main(["notify", "LOW_URGENCY_NOTE", "--mention", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["queued"] is True

        # 2. Quiet worker schedule failing STILL surfaces failure via [worker-handback] to owner DM.
        dm_before_fail = len(local.outbox("owner-dm"))
        fail_sched = hub.scheduler.add_schedule(
            name="quiet-fail",
            kind="heartbeat",
            interval_s=3600.0,
            prompt="SILENT_EXPLORE_FAIL",
            target="worker",
            handback="on_error",
            max_turns=1,
            cwd=tmp_path,
        )
        res_fail = hub.scheduler.trigger_schedule(fail_sched["id"], wait=True, timeout=15.0)
        assert res_fail["run"]["status"] == "failed"
        wait_until(lambda: len(handback_calls) == 1, timeout=10.0)
        assert res_fail["worker"]["id"] in handback_calls[0]
        wait_until(lambda: len(local.outbox("owner-dm")) > dm_before_fail, timeout=10.0)

        # 3. handback="never" suppresses even failure handbacks.
        dm_before_never = len(local.outbox("owner-dm"))
        never_sched = hub.scheduler.add_schedule(
            name="never-fail",
            kind="heartbeat",
            interval_s=3600.0,
            prompt="NEVER_FAIL_JOB",
            target="worker",
            handback="never",
            max_turns=1,
            cwd=tmp_path,
        )
        res_never = hub.scheduler.trigger_schedule(never_sched["id"], wait=True, timeout=15.0)
        assert res_never["run"]["status"] == "failed"
        time.sleep(0.2)
        assert len(handback_calls) == 1
        assert len(local.outbox("owner-dm")) == dm_before_never

        # 4. CLI & HTTP API: cron add --quiet, conflict check, list/show display, and cron handback update.
        assert cli.main([
            "cron", "add", "--name", "bad-combo", "--every", "600",
            "--prompt", "x", "--quiet", "--handback", "always", "--json",
        ]) == 2
        capsys.readouterr()

        assert cli.main([
            "cron", "add", "--name", "cli-quiet", "--every", "600",
            "--prompt", "SILENT_EXPLORE_OK", "--quiet", "--json",
        ]) == 0
        created = json.loads(capsys.readouterr().out)
        assert created["handback"] == "on_error"
        cid = created["id"]

        assert cli.main(["cron", "list"]) == 0
        list_out = capsys.readouterr().out
        assert "handback=on_error" in list_out

        assert cli.main(["cron", "show", cid]) == 0
        assert "Handback: on_error" in capsys.readouterr().out

        assert cli.main(["cron", "handback", cid, "never", "--json"]) == 0
        upd = json.loads(capsys.readouterr().out)
        assert upd["schedule"]["handback"] == "never"

        assert cli.main(["cron", "handback", cid, "always", "--json"]) == 0
        upd2 = json.loads(capsys.readouterr().out)
        assert upd2["schedule"]["handback"] == "always"

        st_missing, _ = _hub_req(base, hub.token, f"/api/assistant/schedules/{cid}/handback", {})
        assert st_missing == 400
        st_bad, _ = _hub_req(base, hub.token, f"/api/assistant/schedules/{cid}/handback", {"handback": "bogus"})
        assert st_bad == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_schedule_legacy_db_migration_upgrades_living_idle_explore_once(tmp_path):
    db_path = tmp_path / "schedules.sqlite"
    legacy_sql = """
    CREATE TABLE schedules (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        expr TEXT NOT NULL DEFAULT '',
        interval_s REAL,
        run_at REAL,
        watch_path TEXT NOT NULL DEFAULT '',
        watch_state TEXT NOT NULL DEFAULT '',
        webhook_token TEXT NOT NULL DEFAULT '',
        prompt TEXT NOT NULL DEFAULT '',
        check_cmd TEXT NOT NULL DEFAULT '',
        require_output INTEGER NOT NULL DEFAULT 0,
        check_timeout_s REAL NOT NULL DEFAULT 30.0,
        target TEXT NOT NULL DEFAULT 'worker',
        cwd TEXT NOT NULL DEFAULT '',
        model TEXT,
        provider TEXT,
        max_turns INTEGER,
        max_cost_usd REAL,
        notify_platform TEXT NOT NULL DEFAULT '',
        notify_chat_id TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        enabled INTEGER NOT NULL DEFAULT 1,
        next_run_at REAL,
        last_run_at REAL,
        last_status TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '',
        run_count INTEGER NOT NULL DEFAULT 0,
        skip_count INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE schedule_runs (
        id TEXT PRIMARY KEY,
        schedule_id TEXT NOT NULL,
        trigger_kind TEXT NOT NULL,
        status TEXT NOT NULL,
        check_exit_code INTEGER,
        check_output TEXT NOT NULL DEFAULT '',
        worker_id TEXT NOT NULL DEFAULT '',
        session_id TEXT NOT NULL DEFAULT '',
        budget_run_id TEXT NOT NULL DEFAULT '',
        cost_usd REAL NOT NULL DEFAULT 0.0,
        turns INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        started_at REAL NOT NULL,
        finished_at REAL
    );
    """
    now = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.executescript(legacy_sql)
    conn.executemany(
        """
        INSERT INTO schedules (
            id, name, kind, interval_s, prompt, target, metadata_json, enabled, created_at, updated_at
        )
        VALUES (?, ?, 'heartbeat', 1800.0, 'p', 'worker', ?, 1, ?, ?)
        """,
        [
            ("sched-idle1111", "idle-explore", json.dumps({"preset": "living"}), now, now),
            ("sched-user2222", "custom-job", "{}", now, now),
        ],
    )
    conn.commit()
    conn.close()

    # Strictly read-only listing works on the unmigrated DB without mutating it.
    pre_rows = {s["id"]: s for s in sched_mod.readonly_list(db_path)}
    assert pre_rows["sched-idle1111"]["handback"] == "always"
    assert pre_rows["sched-user2222"]["handback"] == "always"

    # First SchedulerManager access migrates the schema and upgrades living idle-explore once.
    mgr = sched_mod.SchedulerManager(None, db_path=db_path)
    assert mgr.get_schedule("sched-idle1111")["handback"] == "on_error"
    assert mgr.get_schedule("sched-user2222")["handback"] == "always"

    # Explicit user override back to 'always' is preserved across future manager initializations & install_living.
    mgr.set_handback("sched-idle1111", "always")
    mgr2 = sched_mod.SchedulerManager(None, db_path=db_path)
    assert mgr2.get_schedule("sched-idle1111")["handback"] == "always"
    mgr2.install_living_presets(enable=False)
    assert mgr2.get_schedule("sched-idle1111")["handback"] == "always"


def test_scheduler_and_budget_reconcile_stale_running_on_startup(tmp_path):
    """Stale 'running' schedule_runs and autonomous_runs left from a prior daemon restart are reconciled cleanly."""
    import sqlite3
    import time

    from freehand.assistant import budget as budget_mod
    from freehand.assistant import scheduler as scheduler_mod
    from freehand.assistant import workers as workers_mod

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    sched_db = home_dir / "schedules.sqlite"
    bud_db = home_dir / "budget.sqlite"
    work_db = home_dir / "workers.sqlite"

    bud = budget_mod.BudgetTracker(bud_db)
    sched = scheduler_mod.SchedulerManager(hub=None, db_path=sched_db, budget=bud)
    # Initialize schemas.
    s_hist = sched.add_schedule(name="hist-job", kind="heartbeat", interval_s=600, prompt="ping")
    s_stale = sched.add_schedule(name="stale-job", kind="heartbeat", interval_s=600, prompt="ping")
    s_active = sched.add_schedule(name="active-job", kind="heartbeat", interval_s=600, prompt="ping")

    now = time.time()
    # Seed workers.sqlite with one interrupted worker, one completed worker, and one still-running worker.
    wconn = sqlite3.connect(str(work_db))
    wconn.executescript(workers_mod._SCHEMA_SQL)
    wconn.executemany(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, result_summary, error, created_at, finished_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "w-int-1",
                "t1",
                "p1",
                str(tmp_path),
                "",
                "interrupted",
                "",
                "Worker interrupted by daemon restart.",
                now - 400,
                now - 10,
            ),
            ("w-done-2", "t2", "p2", str(tmp_path), "", "completed", "DONE_OK", "", now - 300, now - 20),
            ("w-live-3", "t3", "p3", str(tmp_path), "", "running", "", "", now - 5, None),
        ],
    )
    wconn.commit()
    wconn.close()

    # Acquire budget runs for each + one standalone orphaned reflection budget run.
    b1 = bud.try_acquire(kind="heartbeat", source_id=s_hist["id"], title="hist", now_ts=now - 400)["run_id"]
    b2 = bud.try_acquire(kind="heartbeat", source_id=s_stale["id"], title="stale", now_ts=now - 300)["run_id"]
    b3 = bud.try_acquire(kind="heartbeat", source_id=s_active["id"], title="active", now_ts=now - 5)["run_id"]
    b_orphan = bud.try_acquire(kind="reflection", source_id="reflect:light", title="orph", now_ts=now - 200)["run_id"]

    # Stamp worker_id on b3 so budget reconcile skips active worker.
    with sqlite3.connect(str(bud_db)) as bc:
        bc.execute("UPDATE autonomous_runs SET worker_id = ? WHERE id = ?", ("w-live-3", b3))
        bc.commit()

    # Insert stale running schedule_runs + a newer completed run on s_hist.
    with sqlite3.connect(str(sched_db)) as sc:
        sc.executemany(
            """
            INSERT INTO schedule_runs (
                id, schedule_id, trigger_kind, status, worker_id, budget_run_id, started_at, finished_at
            )
            VALUES (?, ?, 'heartbeat', ?, ?, ?, ?, ?)
            """,
            [
                ("srun-old-int", s_hist["id"], "running", "w-int-1", b1, now - 400, None),
                ("srun-newer-ok", s_hist["id"], "completed", "", "", now - 100, now - 90),
                ("srun-done", s_stale["id"], "running", "w-done-2", b2, now - 300, None),
                ("srun-live", s_active["id"], "running", "w-live-3", b3, now - 5, None),
            ],
        )
        sc.execute(
            "UPDATE schedules SET last_status = 'completed', last_run_at = ? WHERE id = ?",
            (now - 90, s_hist["id"]),
        )
        sc.execute("UPDATE schedules SET last_status = 'running' WHERE id = ?", (s_stale["id"],))
        sc.commit()

    s_stats = sched.reconcile_on_startup(workers_db_path=work_db, now_ts=now)
    assert s_stats["reconciled"] == 2
    assert s_stats["interrupted"] == 1
    assert s_stats["completed"] == 1
    assert s_stats["skipped_active"] == 1

    b_stats = bud.reconcile_on_startup(workers_db_path=work_db, now_ts=now)
    assert b_stats["reconciled"] == 1  # b_orphan only; b1/b2 already reconciled by scheduler, b3 active
    assert b_stats["skipped_active"] == 1

    # Verify DB state.
    with sqlite3.connect(str(sched_db)) as sc:
        sc.row_factory = sqlite3.Row
        r_old = sc.execute("SELECT status, error, finished_at FROM schedule_runs WHERE id = 'srun-old-int'").fetchone()
        assert (
            r_old["status"] == "interrupted"
            and "restart" in r_old["error"].lower()
            and r_old["finished_at"] is not None
        )
        r_done = sc.execute("SELECT status, summary, finished_at FROM schedule_runs WHERE id = 'srun-done'").fetchone()
        assert r_done["status"] == "completed" and r_done["summary"] == "DONE_OK"
        r_live = sc.execute("SELECT status FROM schedule_runs WHERE id = 'srun-live'").fetchone()
        assert r_live["status"] == "running"
        # Newer run status on s_hist MUST NOT be clobbered by older interrupted run.
        hist_sched = sc.execute("SELECT last_status FROM schedules WHERE id = ?", (s_hist["id"],)).fetchone()
        assert hist_sched["last_status"] == "completed"
        stale_sched = sc.execute("SELECT last_status FROM schedules WHERE id = ?", (s_stale["id"],)).fetchone()
        assert stale_sched["last_status"] == "completed"

    with sqlite3.connect(str(bud_db)) as bc:
        bc.row_factory = sqlite3.Row
        statuses = {r["id"]: r["status"] for r in bc.execute("SELECT id, status FROM autonomous_runs").fetchall()}
        assert statuses[b1] == "interrupted"
        assert statuses[b2] == "completed"
        assert statuses[b3] == "running"
        assert statuses[b_orphan] == "interrupted"


def test_reconcile_interrupted_usage_stays_counted_in_budget_totals(tmp_path):
    """Interrupted runs preserve their spent turns/cost in daily totals and block over-admission."""
    import sqlite3
    import time

    from freehand.assistant import budget as budget_mod

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    bud_db = home_dir / "budget.sqlite"
    cfg = budget_mod.BudgetConfig(daily_max_cost_usd=1.0, daily_max_turns=10, daily_max_runs=5)
    bud = budget_mod.BudgetTracker(bud_db, config=cfg)

    now = time.time()
    acq = bud.try_acquire(kind="heartbeat", source_id="sched-a", title="run1", now_ts=now - 120)
    assert acq["allowed"] is True
    run_id = acq["run_id"]

    # Simulate partial spend recorded before daemon restart left row in 'running'.
    with sqlite3.connect(str(bud_db)) as conn:
        conn.execute(
            "UPDATE autonomous_runs SET cost_usd = 1.0, turns = 10 WHERE id = ?",
            (run_id,),
        )
        conn.commit()

    stats = bud.reconcile_on_startup(now_ts=now)
    assert stats["reconciled"] == 1

    snap = budget_mod.readonly_status(bud_db, now_ts=now, config=cfg)
    assert snap["cost_usd"] == 1.0
    assert snap["turns"] == 10
    assert snap["runs"] == 1
    assert snap["tripped"] is True
    assert snap["recent"][0]["status"] == "interrupted"

    # Subsequent try_acquire must see the interrupted spend and refuse admission.
    acq2 = bud.try_acquire(kind="heartbeat", source_id="sched-a", title="run2", now_ts=now)
    assert acq2["allowed"] is False


def test_reconcile_updates_schedule_metadata_when_interrupted_run_is_latest(tmp_path):
    """Latest reconciled run updates last_status/last_run_at/last_error even after an earlier completed run."""
    import sqlite3
    import time

    from freehand.assistant import budget as budget_mod
    import json
    from freehand.assistant import ideas as ideas_mod
    from freehand.assistant import scheduler as scheduler_mod
    from freehand.assistant import workers as workers_mod

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    sched_db = home_dir / "schedules.sqlite"
    bud_db = home_dir / "budget.sqlite"
    work_db = home_dir / "workers.sqlite"

    bud = budget_mod.BudgetTracker(bud_db)
    sched = scheduler_mod.SchedulerManager(hub=None, db_path=sched_db, budget=bud)
    s_idle = sched.add_schedule(name="idle-explore", kind="heartbeat", interval_s=1800, prompt="explore")
    ideas_mod.IdeaStore(home_dir / "ideas.sqlite").add(title="Open test idea", body="details", priority=1)
    (home_dir / "assistant.json").write_text(json.dumps({"nudge_cooldown_factor": 2.0}), encoding="utf-8")

    now = time.time()
    prev_finished = now - 5000.0
    int_finished = now - 30.0

    wconn = sqlite3.connect(str(work_db))
    wconn.executescript(workers_mod._SCHEMA_SQL)
    wconn.execute(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, result_summary, error, created_at, finished_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "w-idle-int",
            "idle",
            "explore",
            str(tmp_path),
            "",
            "interrupted",
            "",
            "Worker interrupted by daemon restart.",
            now - 120.0,
            int_finished,
        ),
    )
    wconn.commit()
    wconn.close()

    with sqlite3.connect(str(sched_db)) as sc:
        sc.executemany(
            """
            INSERT INTO schedule_runs (
                id, schedule_id, trigger_kind, status, worker_id, budget_run_id, started_at, finished_at
            )
            VALUES (?, ?, 'heartbeat', ?, ?, '', ?, ?)
            """,
            [
                ("srun-prev-ok", s_idle["id"], "completed", "", now - 5100.0, prev_finished),
                ("srun-latest-int", s_idle["id"], "running", "w-idle-int", now - 120.0, None),
            ],
        )
        # Before restart, schedules table still reflected the earlier completed run.
        sc.execute(
            "UPDATE schedules SET last_status = 'completed', last_run_at = ?, last_error = '' WHERE id = ?",
            (prev_finished, s_idle["id"]),
        )
        sc.commit()

    stats = sched.reconcile_on_startup(workers_db_path=work_db, now_ts=now)
    assert stats["reconciled"] == 1
    assert stats["interrupted"] == 1

    rec = sched.get_schedule(s_idle["id"])
    assert rec["last_status"] == "interrupted"
    assert abs(float(rec["last_run_at"]) - int_finished) < 1e-3
    assert "restart" in rec["last_error"].lower()

    # Cooldown (1800 * 2.0 = 3600s) is measured from int_finished (30s ago), not prev_finished (5000s ago).
    assert scheduler_mod.check_idle_explore(home_dir, now_ts=now) == 1


def test_e2e_daemon_restart_resumed_queued_scheduled_worker_finalizes_schedule_and_budget(tmp_path):
    """Queued scheduled worker resumed on startup stays attached to budget and finalizes schedule metadata."""
    from freehand.assistant import workers as workers_mod

    home_dir = assistant_home._resolve_home_path()
    home_dir.mkdir(parents=True, exist_ok=True)
    sched_db = home_dir / "schedules.sqlite"
    bud_db = home_dir / "budget.sqlite"
    work_db = home_dir / "workers.sqlite"

    bud = budget_mod.BudgetTracker(bud_db)
    seed_sched = sched_mod.SchedulerManager(hub=None, db_path=sched_db, budget=bud)
    sched = seed_sched.add_schedule(
        name="resumed-queued-job",
        kind="heartbeat",
        interval_s=3600.0,
        prompt="RESUMED_QUEUED_TASK",
        target="worker",
        handback="never",
        cwd=tmp_path,
    )

    now = time.time()
    bud_id = bud.try_acquire(
        kind="heartbeat",
        source_id=sched["id"],
        title="resumed-queued-job",
        now_ts=now - 20.0,
    )["run_id"]
    with sqlite3.connect(str(bud_db)) as bc:
        bc.row_factory = sqlite3.Row
        brow = bc.execute(
            "SELECT status, worker_id, session_id FROM autonomous_runs WHERE id = ?",
            (bud_id,),
        ).fetchone()
        assert brow["status"] == "running"
        assert brow["worker_id"] == ""
        assert brow["session_id"] == ""

    with sqlite3.connect(str(sched_db)) as sc:
        sc.execute(
            """
            INSERT INTO schedule_runs (
                id, schedule_id, trigger_kind, status, worker_id, session_id, budget_run_id, started_at
            ) VALUES (?, ?, 'heartbeat', 'running', ?, '', ?, ?)
            """,
            ("srun-q-resumed", sched["id"], "w-q-resumed", bud_id, now - 20.0),
        )
        sc.commit()

    wconn = sqlite3.connect(str(work_db))
    wconn.executescript(workers_mod._SCHEMA_SQL)
    wconn.execute(
        """
        INSERT INTO workers (id, title, prompt, cwd, session_id, status, handback, created_at)
        VALUES (?, ?, ?, ?, '', 'queued', 'never', ?)
        """,
        ("w-q-resumed", "[Cron] resumed-queued-job", "RESUMED_QUEUED_TASK", str(tmp_path), now - 20.0),
    )
    wconn.commit()
    wconn.close()

    entered = threading.Event()
    release = threading.Event()

    def handler(body):
        entered.set()
        release.wait(timeout=10.0)
        return {"content": "RESUMED_QUEUED_DONE"}

    srv = FakeChat([handler] * 4)
    _configure_chat(srv.url)
    hub = server.Hub(tmp_path, persistent=True)
    try:
        # Mirror make_server() startup order: workers -> scheduler -> budget.
        w_stats = hub.workers.reconcile_on_startup()
        assert w_stats["queued_started"] == 1
        assert entered.wait(timeout=10.0)

        s_stats = hub.scheduler.reconcile_on_startup()
        assert s_stats["skipped_active"] == 1
        assert s_stats["hooks_attached"] == 1

        b_stats = hub.budget.reconcile_on_startup()
        assert b_stats["reconciled"] == 0
        assert b_stats["skipped_active"] == 1

        release.set()
        wait_until(lambda: hub.workers.get_worker("w-q-resumed")["status"] == "completed", timeout=15.0)
        wait_until(
            lambda: hub.scheduler.get_schedule(sched["id"])["last_status"] == "completed",
            timeout=15.0,
        )
        wait_until(
            lambda: budget_mod.readonly_status(hub.budget.db_path)["recent"][0]["status"] == "completed",
            timeout=15.0,
        )

        wrec = hub.workers.get_worker("w-q-resumed")
        actual_sid = wrec["session_id"]
        assert actual_sid

        with sqlite3.connect(str(sched_db)) as sc:
            sc.row_factory = sqlite3.Row
            sr = sc.execute(
                "SELECT status, worker_id, session_id, turns, summary, finished_at "
                "FROM schedule_runs WHERE id = 'srun-q-resumed'"
            ).fetchone()
            assert sr["status"] == "completed"
            assert sr["worker_id"] == "w-q-resumed"
            assert sr["session_id"] == actual_sid
            assert sr["turns"] >= 1
            assert "RESUMED_QUEUED_DONE" in sr["summary"]
            assert sr["finished_at"] is not None

        rec = hub.scheduler.get_schedule(sched["id"])
        assert rec["last_status"] == "completed"
        assert rec["run_count"] == 1
        assert rec["last_error"] == ""
        assert rec["last_run_at"] is not None
        assert sched["id"] not in hub.scheduler._in_flight

        with sqlite3.connect(str(bud_db)) as bc:
            bc.row_factory = sqlite3.Row
            br = bc.execute(
                "SELECT status, worker_id, session_id, turns FROM autonomous_runs WHERE id = ?",
                (bud_id,),
            ).fetchone()
            assert br["status"] == "completed"
            assert br["worker_id"] == "w-q-resumed"
            assert br["session_id"] == actual_sid
            assert br["turns"] >= 1

        snap = budget_mod.readonly_status(hub.budget.db_path)
        assert snap["runs"] == 1
        assert snap["turns"] >= 1
        assert snap["recent"][0]["status"] == "completed"
        assert snap["recent"][0]["worker_id"] == "w-q-resumed"
        assert snap["recent"][0]["session_id"] == actual_sid
    finally:
        release.set()
        hub.scheduler.shutdown()
        hub.workers.shutdown()
        for controller in list(hub.controllers.values()):
            controller.close()
        srv.close()


def test_queued_scheduled_worker_attaches_worker_id_to_budget_immediately(tmp_path, monkeypatch):
    """Spawning a scheduled worker while queued immediately persists worker_id in autonomous_runs."""
    monkeypatch.setenv("FREEHAND_MAX_WORKERS", "1")
    blocker_entered = threading.Event()
    gate = threading.Event()

    def handler(body):
        raw = json.dumps(body)
        if "BLOCKER_SLOT" in raw:
            blocker_entered.set()
            gate.wait(timeout=10.0)
            return {"content": "BLOCKER_DONE"}
        return {"content": "QUEUED_SCHED_DONE"}

    srv = FakeChat([handler] * 6)
    httpd, hub, _local, _base = _start_hub_with_local(tmp_path)
    try:
        _configure_chat(srv.url)
        blocker = hub.workers.spawn("BLOCKER_SLOT", title="blocker", cwd=tmp_path, handback="never")
        assert blocker_entered.wait(timeout=10.0)

        sched = hub.scheduler.add_schedule(
            name="queued-attach-job",
            kind="heartbeat",
            interval_s=3600.0,
            prompt="QUEUED_SCHED_TASK",
            target="worker",
            handback="never",
            cwd=tmp_path,
        )
        res = hub.scheduler.trigger_schedule(sched["id"], wait=False)
        worker_id = res["worker"]["id"]
        assert res["worker"]["status"] == "queued"

        with sqlite3.connect(str(hub.budget.db_path)) as bc:
            bc.row_factory = sqlite3.Row
            brow = bc.execute(
                "SELECT id, status, worker_id FROM autonomous_runs WHERE source_id = ?",
                (sched["id"],),
            ).fetchone()
            assert brow is not None
            assert brow["status"] == "running"
            assert brow["worker_id"] == worker_id

        assert hub.budget.reconcile_on_startup() == {"reconciled": 0, "skipped_active": 1}

        gate.set()
        wait_until(lambda: hub.workers.get_worker(blocker["id"])["status"] == "completed", timeout=15.0)
        wait_until(lambda: hub.workers.get_worker(worker_id)["status"] == "completed", timeout=15.0)
        wait_until(
            lambda: hub.scheduler.get_schedule(sched["id"])["last_status"] == "completed",
            timeout=15.0,
        )
        wait_until(
            lambda: budget_mod.readonly_status(hub.budget.db_path)["recent"][0]["status"] == "completed",
            timeout=15.0,
        )

        with sqlite3.connect(str(hub.budget.db_path)) as bc:
            bc.row_factory = sqlite3.Row
            brow = bc.execute(
                "SELECT status, worker_id, session_id, turns FROM autonomous_runs WHERE source_id = ?",
                (sched["id"],),
            ).fetchone()
            assert brow["status"] == "completed"
            assert brow["worker_id"] == worker_id
            assert brow["session_id"] != ""
            assert brow["turns"] >= 1
    finally:
        gate.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_worker_register_finalize_hook_terminal_race_and_chaining(tmp_path):
    """register_finalize_hook runs immediately for terminal workers and chains active hooks safely."""
    from freehand.assistant import workers as workers_mod

    db_path = tmp_path / "workers.sqlite"
    wm = workers_mod.WorkerManager(hub=None, db_path=db_path)
    try:
        assert wm.register_finalize_hook("w-missing", lambda _r: None) is False
        assert not db_path.exists()

        now = time.time()
        conn = sqlite3.connect(str(db_path))
        conn.executescript(workers_mod._SCHEMA_SQL)
        conn.executemany(
            """
            INSERT INTO workers (
                id, title, prompt, cwd, session_id, status, handback, result_summary, created_at, finished_at
            ) VALUES (?, ?, ?, ?, '', ?, 'never', ?, ?, ?)
            """,
            [
                ("w-done-race", "done", "p", str(tmp_path), "completed", "ALREADY_DONE", now - 10, now - 5),
                ("w-chain-1", "queued", "p", str(tmp_path), "queued", "", now - 5, None),
            ],
        )
        conn.commit()
        conn.close()

        assert wm.register_finalize_hook("w-nonexistent", lambda _r: None) is False

        seen_terminal: list[dict] = []
        assert wm.register_finalize_hook("w-done-race", seen_terminal.append) is True
        assert len(seen_terminal) == 1
        assert seen_terminal[0]["id"] == "w-done-race"
        assert seen_terminal[0]["status"] == "completed"
        assert seen_terminal[0]["result_summary"] == "ALREADY_DONE"

        def _boom(_rec):
            raise RuntimeError("hook boom")

        assert wm.register_finalize_hook("w-done-race", _boom) is True

        order: list[str] = []

        def _h1(rec):
            order.append(f"h1:{rec['status']}")

        def _bad(rec):
            order.append(f"bad:{rec['status']}")
            raise RuntimeError("chain boom")

        def _h2(rec):
            order.append(f"h2:{rec['status']}")

        assert wm.register_finalize_hook("w-chain-1", _h1) is True
        assert wm.register_finalize_hook("w-chain-1", _bad) is True
        assert wm.register_finalize_hook("w-chain-1", _h2) is True
        assert order == []

        wm.cancel("w-chain-1")
        assert order == ["h1:canceled", "bad:canceled", "h2:canceled"]

        late: list[str] = []
        assert wm.register_finalize_hook("w-chain-1", lambda rec: late.append(rec["status"])) is True
        assert late == ["canceled"]
    finally:
        wm.shutdown()
