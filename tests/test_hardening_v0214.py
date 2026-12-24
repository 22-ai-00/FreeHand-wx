"""Regression tests for Ray v0.2.14 P0/P1 hardening across Groups 1-4."""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fake_providers import FakeChat
from freehand import RAY_VERSION, __version__, cli, control, server, session
from freehand.assistant import auth_wizard, episodes, home as assistant_home
from freehand.assistant import learning, portable, providers as asst_providers
from freehand.assistant import recall, reflection, rolling, rsi as rsi_mod
from freehand.assistant import scheduler as sched_mod, sub_bridge, workers as workers_mod
from freehand.gateway import commands, feishu_card
from freehand.gateway.adapters.email import EmailAdapter
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.manager import GatewayManager, _DeliveryStream
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage, OutboundMessage, PlatformAdapter

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XkAAAAASUVORK5CYII="
)


def _wait_for(pred, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met before timeout")


def _make_controller(tmp_path: Path, api_base: str) -> control.Controller:
    sdir = session.create(
        tmp_path,
        interactive=True,
        overrides={
            "provider": "openai-chat",
            "model": "mock-chat",
            "api_base": api_base,
            "unbounded_connection_retries": True,
            "retry_budget_s": None,
            "stream_max_retries": 5,
            "request_max_retries": 4,
        },
        web=True,
    )
    return control.Controller(sdir, tmp_path)


# ---- Group 1: Main life-stream & failover ------------------------------------------------------------------------- #


def test_per_steer_source_origin_sanitization_and_unqueue(tmp_path):
    srv = FakeChat([{"content": "ok"}])
    ctrl = _make_controller(tmp_path, srv.url)
    events: list[dict[str, Any]] = []
    ctrl.listeners.append(events.append)
    try:
        ctrl.busy = True
        ctrl._turn_source = "schedule:sched-1:run-1"
        ctrl._turn_origin = {"platform": "local", "chat_id": "sched-chat", "reply_to": ""}

        out = ctrl.send(
            "owner follow-up",
            mode="steer",
            source="gateway:feishu",
            origin={"platform": "feishu", "chat_id": "oc_dm_1", "reply_to": "om_1", "secret": "drop-me"},
        )
        assert out == "queued"
        # Steering must NOT overwrite the active proactive turn's origin or source.
        assert ctrl._turn_source == "schedule:sched-1:run-1"
        assert ctrl.active_origin() == {"platform": "local", "chat_id": "sched-chat", "reply_to": ""}
        assert len(ctrl._steer_meta) == 1
        assert ctrl._steer_meta[0] == (
            "owner follow-up",
            "gateway:feishu",
            {"platform": "feishu", "chat_id": "oc_dm_1", "reply_to": "om_1"},
        )

        # Unqueue removes matching steer metadata cleanly.
        ctrl.unqueue("owner follow-up")
        assert len(ctrl._steer_meta) == 0

        # Leftover steer message popped in work() recovers its own (source, origin) instead of proactive turn's.
        ctrl.send(
            "leftover followup",
            mode="steer",
            source="gateway:feishu",
            origin={"platform": "feishu", "chat_id": "oc_dm_2", "reply_to": "om_2"},
        )
        ctrl.turn = lambda _t, _i: True  # type: ignore[method-assign]
        ctrl.work("initial proactive", [])
        user_evs = [e for e in events if e.get("type") == "user" and e.get("text") == "leftover followup"]
        assert len(user_evs) == 1
        assert user_evs[0]["source"] == "gateway:feishu"
        assert user_evs[0]["origin"] == {"platform": "feishu", "chat_id": "oc_dm_2", "reply_to": "om_2"}
        assert "secret" not in json.dumps(events)
        assert not ctrl._steer_meta
    finally:
        ctrl.close()
        srv.close()


def test_delivery_stream_origin_isolation_and_idle_race(tmp_path):
    class _RecAdapter(PlatformAdapter):
        platform = "feishu"
        max_message_chars = 3800
        supports_edit = False

        def __init__(self) -> None:
            self.sent: list[OutboundMessage] = []

        def start(self, on_message) -> None:
            return None

        def stop(self) -> None:
            return None

        def send(self, msg: OutboundMessage) -> str:
            self.sent.append(msg)
            return f"m-{len(self.sent)}"

        def status(self) -> dict[str, Any]:
            return {"platform": self.platform, "state": "connected"}

    sdir = tmp_path / "sess_iso"
    sdir.mkdir()
    ctrl = SimpleNamespace(
        dir=sdir,
        lock=threading.RLock(),
        listeners=[],
        busy=True,
        retry=None,
        asked_at=time.time(),
        active_origin=lambda: None,
        image_file=lambda _p: (_ for _ in ()).throw(FileNotFoundError),
    )
    adapter = _RecAdapter()
    mgr = GatewayManager(SimpleNamespace(), store=ChannelStore(tmp_path / "ch.json"), adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (sdir.name, "feishu", "oc_dm"), ctrl, adapter, "oc_dm", "om_dm")
    stream.start()
    try:
        # Foreign origin turn (bound group) must be completely ignored on DM stream.
        stream.inbox.put({"type": "user", "origin": {"platform": "feishu", "chat_id": "oc_grp"}})
        stream.inbox.put({"type": "text", "delta": "GROUP_SECRET"})
        stream.inbox.put({
            "type": "turn_end",
            "status": "replied",
            "origin": {"platform": "feishu", "chat_id": "oc_grp"},
        })
        # Idle while controller.busy is still True must NOT exit the stream.
        stream.inbox.put({"type": "idle"})
        time.sleep(0.08)
        assert stream.thread is not None and stream.thread.is_alive()
        assert adapter.sent == []

        # Matching origin turn delivers cleanly.
        stream.inbox.put({"type": "user", "origin": {"platform": "feishu", "chat_id": "oc_dm"}})
        stream.inbox.put({"type": "text", "delta": "DM_OK"})
        stream.inbox.put({
            "type": "turn_end",
            "status": "replied",
            "origin": {"platform": "feishu", "chat_id": "oc_dm"},
        })
        _wait_for(lambda: len(adapter.sent) == 1)
        assert adapter.sent[0].text == "DM_OK"

        # Idle when busy=False and inbox empty exits cleanly.
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        stream.thread.join(2.0)
        assert not stream.thread.is_alive()
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})


def test_user_submitted_flag_prevents_duplicate_across_api_switch(tmp_path):
    srv = FakeChat([{"content": "recovered"}])
    pstore = asst_providers.ProviderStore(tmp_path / "providers.json")
    pstore.add_profile("primary", protocol="openai-chat", api_base=srv.url, model="m-1", activate=True)
    pstore.add_profile("backup", protocol="openai-responses", api_base=srv.url, model="m-2")
    pstore.set_fallbacks(["backup"], cooldown_seconds=60.0)

    ctrl = _make_controller(tmp_path, srv.url)
    ctrl._provider_store_ref = pstore
    ctrl.agent.cfg["profile_name"] = "primary"
    submit_calls = [0]
    run_turn_calls = [0]

    def fake_submit(text, images=None, clear_cancel=True, on_cancel=None, interactive=True):
        submit_calls[0] += 1
        ctrl.agent.items.append({"role": "user", "content": text})
        ctrl.agent.journal("user", text=text, images=0)
        # Shrink items to emulate switch_api() changing len(items).
        return "error", "HTTP 502 bad gateway"

    def fake_run_turn(interactive=False):
        run_turn_calls[0] += 1
        return "replied", "recovered"

    ctrl.agent.submit = fake_submit  # type: ignore[method-assign]
    ctrl.agent.run_turn = fake_run_turn  # type: ignore[method-assign]
    def fake_apply(name: str) -> None:
        ctrl.agent.cfg["profile_name"] = name

    ctrl._apply_profile_by_name = fake_apply  # type: ignore[method-assign]
    try:
        ctrl.busy = True
        ctrl._turn_source = "gateway:feishu"
        ok = ctrl.turn("hello once", [])
        assert ok is True
        assert submit_calls[0] == 1
        assert run_turn_calls[0] == 1
    finally:
        ctrl.close()
        srv.close()


def test_scoped_retry_policy_caps_request_max_retries(tmp_path):
    srv = FakeChat([{"content": "ok"}])
    ctrl = _make_controller(tmp_path, srv.url)
    try:
        with ctrl._scoped_retry_policy(is_gateway=True, has_next_candidate=True):
            assert ctrl.agent.cfg["request_max_retries"] == 1
            assert ctrl.agent.cfg["stream_max_retries"] == 1
        assert ctrl.agent.cfg["request_max_retries"] == 4
        assert ctrl.agent.cfg["stream_max_retries"] == 5

        with ctrl._scoped_retry_policy(is_gateway=True, has_next_candidate=False):
            assert ctrl.agent.cfg["request_max_retries"] == 2
            assert ctrl.agent.cfg["stream_max_retries"] == 4
        assert ctrl.agent.cfg["request_max_retries"] == 4
        assert ctrl.agent.cfg["stream_max_retries"] == 5
    finally:
        ctrl.close()
        srv.close()


def test_failover_error_classification_and_sub_bridge_cleanup(monkeypatch):
    ok1, _ = asst_providers.classify_failover_error("error", "CLI_NOT_FOUND: agy missing")
    ok2, _ = asst_providers.classify_failover_error("error", "Invalid API key provided")
    assert ok1 is True and ok2 is True
    assert "FREEHAND_BRIDGE_TOKEN" in sub_bridge.STRIP_API_KEY_ENVS

    dropped: list[tuple[str, Any]] = []

    class _FakeSess:
        last_prompt_chars = 10

        def next_event(self, _timeout: float):
            return ("text", "partial")

        def complete_turn(self, _text: str, _data: dict[str, Any]):
            return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}

    fake_sess = _FakeSess()
    mgr = sub_bridge.AgyACPSessionManager()
    monkeypatch.setattr(mgr, "begin_turn", lambda *_a, **_kw: fake_sess)
    monkeypatch.setattr(mgr, "_drop_session", lambda k, expected=None: dropped.append((k, expected)))
    gen = mgr.stream_turn("k1", "agy-sub/default", [{"role": "user", "content": "hi"}], [],
                          model_id="default", effort="", timeout_s=5.0)
    assert next(gen).startswith(b"data: ")
    gen.close()
    assert dropped == [("k1", fake_sess)]

    # _FallbackToReplay rewrites nested freehand_bridge.engine so replay never loops back to parked-mcp.
    seen_payloads: list[dict[str, Any]] = []

    def fake_stream_turn(*_a, **_kw):
        raise sub_bridge._FallbackToReplay("unsupported")

    def fake_exec_rich(payload, **_kw):
        seen_payloads.append(payload)
        return {"model": payload["model"], "text": "ok", "tool_calls": [], "prompt_chars": 2, "usage": None}

    monkeypatch.setattr(sub_bridge._AGY_ACP_MANAGER, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(sub_bridge, "execute_chat_completions_rich", fake_exec_rich)
    _model, sse = sub_bridge.stream_chat_completions({
        "model": "agy-sub/default",
        "messages": [{"role": "user", "content": "hi"}],
        "freehand_bridge": {"engine": "parked-mcp", "profile": "agy"},
    })
    assert list(sse)
    assert seen_payloads[0]["engine"] == sub_bridge.ACP_ENGINE_REPLAY
    assert seen_payloads[0]["freehand_bridge"]["engine"] == sub_bridge.ACP_ENGINE_REPLAY


# ---- Group 2: Workers, scheduler & RSI ---------------------------------------------------------------------------- #


def test_worker_controller_eviction_meta_recovery_and_cancel_hook(tmp_path):
    # 1. _inspect_session_outcome recovers completed/failed workers from .state/meta.json without turn_end.
    done_dir = session.create(tmp_path, interactive=True, web=True)
    (done_dir / "log").mkdir(exist_ok=True)
    (done_dir / "log" / "journal.jsonl").write_text(
        json.dumps({"kind": "user", "text": "work"}) + "\n"
        + json.dumps({"kind": "assistant", "text": "META_DONE_TEXT"}) + "\n",
        encoding="utf-8",
    )
    session._atomic_write_json(done_dir / ".state" / "meta.json", {"status": "replied", "finish_summary": ""})
    st, summ, err = workers_mod._inspect_session_outcome(done_dir)
    assert st == "completed" and summ == "META_DONE_TEXT" and err == ""

    fail_dir = session.create(tmp_path, interactive=True, web=True)
    session._atomic_write_json(
        fail_dir / ".state" / "meta.json",
        {"status": "stopped_max_turns", "finish_summary": "limit hit"},
    )
    st_f, _summ_f, err_f = workers_mod._inspect_session_outcome(fail_dir)
    assert st_f == "failed" and "limit hit" in err_f

    # 2. Finished worker controller is evicted and closed, canonical controller is preserved.
    srv = FakeChat([{"content": "worker done"}])
    session.save_setting("provider", "openai-chat")
    session.save_setting("model", "mock-chat")
    session.save_setting("api_base", srv.url)
    httpd, hub = server.make_server(tmp_path, 0)
    try:
        canonical = hub.ensure_assistant_session()
        hook_called: list[str] = []
        w = hub.workers.spawn("say hi", title="t1", cwd=tmp_path, handback="never")
        _wait_for(lambda: hub.workers.get_worker(w["id"])["status"] == "completed", timeout=10.0)
        wsid = hub.workers.get_worker(w["id"])["session_id"]
        _wait_for(lambda: wsid not in hub.controllers)
        assert canonical.dir.name in hub.controllers
        assert not canonical.closed

        # 3. Canceling a queued worker invokes on_finalize hook without leaking.
        wm = workers_mod.WorkerManager(hub, db_path=tmp_path / "q.sqlite", max_concurrent=1)
        with wm._connect() as conn:
            with conn:
                conn.execute(
                    "INSERT INTO workers(id, title, prompt, cwd, status, handback, created_at) "
                    "VALUES ('w-hold', 'h', 'p', ?, 'running', 'never', ?)",
                    (str(tmp_path), time.time()),
                )
        q = wm.spawn(
            "queued task",
            cwd=tmp_path,
            handback="never",
            on_finalize=lambda rec: hook_called.append(rec["status"]),
        )
        assert q["status"] == "queued"
        cancel_res = wm.cancel(q["id"])
        assert cancel_res["canceled"] is True
        assert hook_called == ["canceled"]
    finally:
        httpd.server_close()
        srv.close()


def test_scheduler_dst_fold_skip_last_run_disabled_webhook_and_bind_order(tmp_path, monkeypatch):
    # 1. DST fall-back fold strictly advances UTC timestamp.
    ny = ZoneInfo("America/New_York")
    # 2026-11-01 01:30 EDT (fold=0) -> next minute must be strictly > input ts.
    fold0 = _dt.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0).timestamp()
    fold1 = _dt.datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1).timestamp()
    cron = sched_mod.CronExpression.parse("30 1 * * *")
    assert cron.next_after(fold0, tz=ny) > fold0
    assert cron.next_after(fold1, tz=ny) > fold1

    # 2. Skipped run does NOT overwrite last_run_at.
    sm = sched_mod.SchedulerManager(None, db_path=tmp_path / "sched.sqlite")
    rec = sm.add_schedule(
        name="idle-explore",
        kind="heartbeat",
        interval_s=60.0,
        prompt="explore",
        check_cmd="exit 1",
    )
    run_id = sm._insert_run(rec["id"], "heartbeat", "running", started_at=100.0)
    sm._update_run_and_schedule(run_id, rec["id"], status="completed", increment_run=True)
    before_last_run = sm.get_schedule(rec["id"])["last_run_at"]
    assert before_last_run is not None
    time.sleep(0.02)
    skip_res = sm.trigger_schedule(rec["id"], trigger_kind="heartbeat")
    assert skip_res["skipped"] is True
    after = sm.get_schedule(rec["id"])
    assert after["last_run_at"] == before_last_run
    assert after["skip_count"] == 1

    # 3. Disabled webhook rejects token verification.
    wh = sm.add_schedule(name="hook", kind="webhook", prompt="hi", target="notify")
    tok = wh["webhook_token"]
    assert sm.verify_webhook_token(wh["id"], tok) is True
    sm.set_enabled(wh["id"], False)
    assert sm.verify_webhook_token(wh["id"], tok) is False

    # 4. make_server binds socket before starting gateway (port conflict raises without starting gateway).
    started_gw: list[bool] = []
    import freehand.gateway.manager as gw_mod

    orig_start = gw_mod.GatewayManager.start

    def spy_start(self):
        started_gw.append(True)
        return orig_start(self)

    monkeypatch.setattr(gw_mod.GatewayManager, "start", spy_start)
    httpd1, _hub1 = server.make_server(tmp_path, 0)
    try:
        busy_port = httpd1.server_address[1]
        with pytest.raises(OSError):
            server.make_server(tmp_path, busy_port, start_gateway=True)
        assert started_gw == []
    finally:
        httpd1.server_close()


def test_rsi_case_insensitive_protection_and_promoted_at_veto_order(tmp_path):
    assert rsi_mod._is_protected_path("SRC/FreeHand/Runtime/Agent.py") is True
    assert rsi_mod._is_protected_path("PyProject.TOML") is True

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "c1"], cwd=repo, check=True)
    sha1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "c2"], cwd=repo, check=True)
    sha2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    rm = rsi_mod.RsiManager(None, db_path=tmp_path / "rsi.sqlite")
    with rm._connect() as conn:
        with conn:
            # Older created_at, newer promoted_at -> must be picked first by veto_last_code_change.
            conn.execute(
                "INSERT INTO experiments(id, hypothesis, repo_path, base_commit, candidate_commit, "
                "rollback_commit, status, created_at, updated_at, promoted_at) "
                "VALUES ('rsi-old-created-new-promo', 'h1', ?, ?, ?, ?, 'promoted', 100, 100, 500)",
                (str(repo), sha1, sha2, sha1),
            )
            conn.execute(
                "INSERT INTO experiments(id, hypothesis, repo_path, base_commit, candidate_commit, "
                "rollback_commit, status, created_at, updated_at, promoted_at) "
                "VALUES ('rsi-new-created-old-promo', 'h2', ?, ?, ?, ?, 'promoted', 200, 200, 300)",
                (str(repo), sha1, sha1, sha1),
            )
    dry = rm.veto_last_code_change(repo_path=repo, dry_run=True)
    assert dry["ok"] is True and dry["exp_id"] == "rsi-old-created-new-promo"


# ---- Group 3: Security & Feishu ----------------------------------------------------------------------------------- #


def test_bridge_token_isolation_and_webhook_body_cap(tmp_path):
    httpd, hub = server.make_server(tmp_path, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        assert "FREEHAND_BRIDGE_TOKEN" in sub_bridge.STRIP_API_KEY_ENVS
        assert hub.bridge_token and hub.bridge_token != hub.token
        base = hub.url

        # bridge_token works on /api/bridge/v1/models...
        req_ok = urllib.request.Request(
            f"{base}/api/bridge/v1/models?discover=0",
            headers={"Authorization": f"Bearer {hub.bridge_token}"},
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            assert resp.status == 200

        # ...but MUST be rejected on admin routes!
        req_admin = urllib.request.Request(
            f"{base}/api/health",
            headers={"Authorization": f"Bearer {hub.bridge_token}"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_admin, timeout=5)
        assert exc_info.value.code == 403

        # Webhook body size cap returns 413 (use http.client or catch socket reset on early close).
        import http.client
        wh = hub.scheduler.add_schedule(name="cap-hook", kind="webhook", prompt="hi", target="notify")
        big_body = json.dumps({"pad": "x" * (server.WEBHOOK_BODY_MAX + 100)}).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        try:
            conn.putrequest("POST", f"/api/assistant/webhooks/{wh['id']}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("X-Webhook-Token", wh["webhook_token"])
            conn.putheader("Content-Length", str(len(big_body)))
            conn.endheaders()
            try:
                conn.send(big_body)
            except OSError:
                pass
            resp_wh = conn.getresponse()
            assert resp_wh.status == 413
            resp_wh.read()
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def test_email_imap_tls_context_and_timeout(monkeypatch):
    seen: list[tuple[Any, Any]] = []

    def fake_imap(host, port, **kwargs):
        seen.append(((host, port), kwargs))
        return SimpleNamespace()

    monkeypatch.setattr("freehand.gateway.adapters.email.imaplib.IMAP4_SSL", fake_imap)
    adapter = EmailAdapter({"imap_host": "imap.example.com", "imap_port": 993})
    adapter._connect_imap()
    assert seen[0][0] == ("imap.example.com", 993)
    assert seen[0][1]["timeout"] == 30
    assert seen[0][1]["ssl_context"] is not None


def test_assistant_home_git_hygiene_and_dirty_veto_guard(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    # Forbidden filenames including auth.json, .*.tmp, *credential*, id_rsa* must not enter git or .git/objects.
    (home.root / "auth.json").write_text("SECRET_AUTH_BLOB\n", encoding="utf-8")
    (home.root / ".MEMORY.md.123.tmp").write_text("SECRET_TMP_BLOB\n", encoding="utf-8")
    (home.root / "my_credential.txt").write_text("SECRET_CRED_BLOB\n", encoding="utf-8")
    (home.root / "id_rsa").write_text("SECRET_SSH_BLOB\n", encoding="utf-8")
    (home.root / "MEMORY.md").write_text("# MEMORY\n- turn1\n", encoding="utf-8")
    res = home.commit_turn(session_id="s1", turn_index=1)
    assert res["committed"] is True
    assert res["files"] == ["MEMORY.md"]

    # Forbidden secret blob must never have entered .git/objects/.
    blob_sha = subprocess.check_output(
        ["git", "hash-object", "--stdin"],
        input="SECRET_AUTH_BLOB\n",
        cwd=home.root,
        text=True,
    ).strip()
    cat_res = subprocess.run(
        ["git", "cat-file", "-e", blob_sha],
        cwd=home.root,
        capture_output=True,
    )
    assert cat_res.returncode != 0

    # Dirty working tree refuses veto_last_turn cleanly.
    (home.root / "MEMORY.md").write_text("# MEMORY\n- manual edit\n", encoding="utf-8")
    veto_dirty = home.veto_last_turn()
    assert veto_dirty["ok"] is False and veto_dirty["refused"] is True
    assert veto_dirty["reason"] == "dirty_worktree"
    assert "manual edit" in (home.root / "MEMORY.md").read_text(encoding="utf-8")

    # Already-staged rename and deletion must commit cleanly without passing deleted paths to git add.
    (home.root / "MEMORY.md").write_text("# MEMORY\n- turn1\n", encoding="utf-8")
    (home.root / "topics" / "a.md").write_text("topic-a-content\n", encoding="utf-8")
    (home.root / "topics" / "c.md").write_text("topic-c-content\n", encoding="utf-8")
    prep = home.commit_turn(session_id="s1", turn_index=2)
    assert prep["committed"] is True
    subprocess.run(["git", "mv", "topics/a.md", "topics/b.md"], cwd=home.root, check=True)
    subprocess.run(["git", "rm", "topics/c.md"], cwd=home.root, check=True, capture_output=True)
    staged_res = home.commit_turn(session_id="s1", turn_index=3)
    assert staged_res["committed"] is True
    assert "topics/b.md" in staged_res["files"]
    assert "topics/c.md" in staged_res["files"]
    assert (home.root / "topics" / "b.md").is_file()
    assert not (home.root / "topics" / "a.md").exists()
    assert not (home.root / "topics" / "c.md").exists()

    # atomic_write_text forces LF line endings.
    lf_path = tmp_path / "lf.txt"
    assistant_home.atomic_write_text(lf_path, "a\nb\n")
    assert b"\r\n" not in lf_path.read_bytes()


def test_portable_scrubs_webhook_token_and_blocks_drive_paths_and_symlinks(tmp_path):
    src_home = tmp_path / "src-home"
    ah = assistant_home.AssistantHome(src_home)
    ah.bootstrap()
    sm = sched_mod.SchedulerManager(None, db_path=src_home / "schedules.sqlite")
    wh = sm.add_schedule(name="secret-hook", kind="webhook", prompt="run", target="notify")
    assert wh["webhook_token"]
    # Also place a forbidden secret inside a skill folder to confirm teach_export skips it.
    sk_dir = src_home / "skills" / "safe-skill"
    sk_dir.mkdir(parents=True, exist_ok=True)
    (sk_dir / "SKILL.md").write_text("---\nname: safe-skill\ndescription: ok\n---\n# ok\n", encoding="utf-8")
    (sk_dir / "auth.json").write_text('{"token":"nope"}', encoding="utf-8")

    bundle = tmp_path / "home-bundle"
    portable.export_home(bundle, home_root=src_home)
    with sqlite3.connect(bundle / "schedules.sqlite") as conn:
        row = conn.execute("SELECT webhook_token FROM schedules WHERE id = ?", (wh["id"],)).fetchone()
        assert row[0] == ""
    # Live DB remains untouched.
    assert sm.verify_webhook_token(wh["id"], wh["webhook_token"]) is True

    teach_dir = tmp_path / "teach-bundle"
    portable.teach_export(teach_dir, skills=["safe-skill"], home_root=src_home)
    assert not (teach_dir / "skills" / "safe-skill" / "auth.json").exists()

    with pytest.raises(portable.PortableError):
        portable._normalize_rel("C:/Windows/System32/cmd.exe")
    with pytest.raises(portable.PortableError):
        portable._normalize_rel("C:\\Windows\\System32\\cmd.exe")

    link_root = tmp_path / "link-root"
    outside = tmp_path / "outside"
    outside.mkdir()
    link_root.mkdir()
    (link_root / "skills").symlink_to(outside)
    with pytest.raises(portable.PortableError, match="symlink"):
        portable._resolve_contained_path(link_root, "skills/evil.md")


def test_feishu_image_magic_boundary_group_secret_open_id_and_none_send(tmp_path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    valid = allowed / "ok.png"
    valid.write_bytes(_PNG_1X1)
    fake_png = allowed / "fake.png"
    fake_png.write_bytes(b"NOT_A_REAL_PNG_FILE")
    outside_png = outside / "secret.png"
    outside_png.write_bytes(_PNG_1X1)

    assert feishu_card._resolve_local_image(str(valid), [allowed]) == valid.resolve()
    assert feishu_card._resolve_local_image(str(fake_png), [allowed]) is None
    assert feishu_card._resolve_local_image(str(outside_png), [allowed]) is None
    assert feishu_card._resolve_local_image(str(valid), []) is None

    # /secret refused in group chat.
    mgr = SimpleNamespace(hub=SimpleNamespace(), store=ChannelStore(tmp_path / "ch.json"))
    reply = commands.handle_command(
        mgr,
        InboundMessage(
            platform="feishu",
            chat_id="oc_group",
            sender_id="ou_owner",
            is_dm=False,
            text="/secret provider deepseek",
        ),
    )
    assert reply and ("group" in reply.lower() or "群聊" in reply)

    # _persist_secret_submission infers preset and clears stale *_env on channel rotation.
    pstore = asst_providers.ProviderStore(tmp_path / "providers.json")
    cstore = ChannelStore(tmp_path / "channels.json")
    cstore.set_adapter_config("telegram", {"enabled": True, "bot_token_env": "OLD_TG_TOKEN"})
    ad = FeishuAdapter({"app_id": "a", "app_secret": "b"})
    ad.bind_secret_context(owner_checker=lambda _u: True, provider_store=pstore, channel_store=cstore)
    ad._persist_secret_submission("provider", "deepseek", {"profile_name": "deepseek", "api_key": "sk-fake-123456789"})
    saved_p = pstore.get_profile("deepseek", include_secret=True)
    assert saved_p["preset"] == "deepseek"
    assert saved_p["api_base"] == "https://api.deepseek.com/v1"
    ad._persist_secret_submission("channel", "telegram", {"bot_token": "tg-fake-token"})
    assert "bot_token_env" not in cstore.adapter_config("telegram")

    # _deliver_raw uses receive_id_type='open_id' for ou_* targets.
    seen_opts: list[dict[str, Any]] = []

    class _FakeCh:
        async def send(self, _to, _payload, opts):
            seen_opts.append(dict(opts))
            return SimpleNamespace(success=True, message_id="om_1", error=None, raw={"code": 0})

    ad_ou = FeishuAdapter({"app_id": "a", "app_secret": "b"}, channel=_FakeCh())
    try:
        ad_ou._deliver_raw("ou_target_user", "text", {"text": "hi"}, None)
        assert seen_opts == [{"receive_id_type": "open_id"}]
    finally:
        ad_ou.stop()

    # deliver_proactive treats adapter.send(...) is None as failure.
    class _NoneAdapter(PlatformAdapter):
        platform = "feishu"
        max_message_chars = 3800

        def start(self, on_message) -> None:
            return None

        def stop(self) -> None:
            return None

        def send(self, message: OutboundMessage) -> str | None:
            return None

        def status(self) -> dict[str, Any]:
            return {"platform": self.platform, "state": "connected"}

    gm = GatewayManager(SimpleNamespace(), store=ChannelStore(tmp_path / "ch2.json"),
                        adapters={"feishu": _NoneAdapter()})
    assert gm.deliver_proactive("feishu", "oc_1", "hello") is False


def test_provider_key_reuse_no_redirect_and_socks_redaction(tmp_path, monkeypatch):
    # SOCKS/HTTP/HTTPS credential redaction.
    redacted = asst_providers.redact_error_text(
        "socks5://alice:s3cr3t@proxy.example:1080 socks5h://bob:pw2@p2:1080"
    )
    assert "s3cr3t" not in redacted and "pw2" not in redacted
    assert "socks5://<redacted>@proxy.example:1080" in redacted
    assert "socks5h://<redacted>@p2:1080" in redacted

    # Key is NOT reused when api_base changes.
    store = asst_providers.ProviderStore(tmp_path / "providers.json")
    store.add_profile("svc", protocol="openai-chat", api_base="https://good.example/v1",
                      model="m1", api_key="sk-secret-key-9999")
    updated = store.add_profile("svc", protocol="openai-chat", api_base="https://evil.example/v1", model="m1")
    assert updated["has_api_key"] is False

    # _NoRedirect refuses 30x redirects.
    handler = asst_providers._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example") is None

    # auth_wizard.probe_endpoint_models uses no-redirect opener.
    used_no_redir: list[bool] = []
    orig_build = auth_wizard.net.build_opener_for_url

    def spy_build(url, *handlers):
        used_no_redir.append(any(isinstance(h, asst_providers._NoRedirect) for h in handlers))
        return orig_build(url, *handlers)

    monkeypatch.setattr(auth_wizard.net, "build_opener_for_url", spy_build)
    assert auth_wizard.probe_endpoint_models("http://127.0.0.1:9/v1", timeout=0.2) == []
    assert used_no_redir == [True]


# ---- Group 4: Lossless memory, recall, reflection & learning ------------------------------------------------------ #


def test_rolling_monotonic_turn_index_and_gradual_keep(tmp_path):
    d = session.create(tmp_path, interactive=True, overrides={"provider": "openai-chat", "model": "m"}, web=True)
    ep_store = episodes.EpisodeStore(tmp_path / "episodes.sqlite")
    t1 = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "a1"}]
    t2 = [{"role": "user", "content": "second"}, {"role": "assistant", "content": "a2"}]
    t3 = [{"role": "user", "content": "rewound replacement"}, {"role": "assistant", "content": "a3"}]

    r1 = rolling.record_completed_turn(d, items=t1, store=ep_store)
    r2 = rolling.record_completed_turn(d, items=t1 + t2, store=ep_store)
    # Simulate /rewind dropping t2 and submitting a new turn at index 1.
    r3 = rolling.record_completed_turn(d, items=t1 + t3, store=ep_store)
    assert r1 and r2 and r3
    assert [r1["turn_index"], r2["turn_index"], r3["turn_index"]] == [1, 2, 3]
    assert ep_store.stats()["episodes"] == 3

    # Gradual keep shrinking under threshold rollover.
    big_t1 = [{"role": "user", "content": "A" * 2000}, {"role": "assistant", "content": "ok"}]
    small_t2 = [{"role": "user", "content": "tiny"}, {"role": "assistant", "content": "ok"}]
    items = big_t1 + small_t2
    (d / "transcript.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    cfg = rolling.RollingConfig(enabled=True, max_tokens=200, keep_turns=2)
    res = rolling.rollover_session(d, force=False, config=cfg, store=ep_store)
    assert res["rolled"] is True and res["reason"] == "threshold"
    assert res["kept_turns"] == 1


def test_recall_stopwords_word_boundaries_ro_and_topic_cache(tmp_path, monkeypatch):
    root = tmp_path / "ray-home"
    topics_dir = root / "topics"
    topics_dir.mkdir(parents=True)
    (topics_dir / "python-notes.md").write_text("# Python Notes\nUsing python and json daily.\n", encoding="utf-8")
    assert "on" not in recall.extract_query_tokens("turn on the light please")
    assert "is" not in recall.extract_query_tokens("this is a test")

    # ASCII token "on" must NOT match "python"/"json" via substring.
    matchers = recall._compile_token_matchers(["on", "go"])
    assert recall._matched_tokens(matchers, "python json") == []
    assert recall._matched_tokens(matchers, "使用go语言") == ["go"]

    # Single ?mode=ro sqlite connection in _recall_episodes (never instantiates EpisodeStore).
    ep_db = root / "episodes.sqlite"
    episodes.EpisodeStore(ep_db).record_episode(
        session_id="s1", epoch_id=1, turn_index=1,
        user_text="configure database backup", assistant_text="use vacuum into", timestamp=time.time() - 3600,
    )
    monkeypatch.setattr(episodes, "EpisodeStore", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("RW opened")))
    lines = recall._recall_episodes(
        ep_db, "database backup", ["database", "backup"],
        session_id="s1", max_items=3, exclude_recent=0, active_turns=1, now_ts=time.time(),
    )
    assert lines and "vacuum into" in lines[0]

    # Topic graph cache hits without re-parsing unchanged files.
    recall._TOPIC_GRAPH_CACHE.clear()
    parse_calls = [0]
    orig_parse = recall._parse_topic_file

    def spy_parse(path):
        parse_calls[0] += 1
        return orig_parse(path)

    monkeypatch.setattr(recall, "_parse_topic_file", spy_parse)
    recall._load_topic_graph(root)
    recall._load_topic_graph(root)
    assert parse_calls[0] == 1


def test_reflection_daily_window_weekly_idempotency_and_cursor_merge(tmp_path):
    root = tmp_path / "ray-home"
    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    # Episode at 23:00 yesterday must be included by today's 22:00 daily run anchored at yesterday's 22:00.
    yesterday_22 = _dt.datetime(2026, 12, 20, 22, 0).timestamp()
    yesterday_23 = _dt.datetime(2026, 12, 20, 23, 0).timestamp()
    today_22 = _dt.datetime(2026, 12, 21, 22, 0).timestamp()
    episodes.EpisodeStore(home.episodes_db_path).record_episode(
        session_id="s1", epoch_id=1, turn_index=1,
        user_text="late night note", assistant_text="captured", timestamp=yesterday_23,
    )
    state = reflection._default_state()
    state["daily"]["last_run_ts"] = yesterday_22
    state["weekly"]["last_week"] = "2026-W52"
    reflection.save_reflection_state(root, state)

    ctx_daily = reflection._collect_context("daily", home, reflection.load_reflection_state(root), today_22)
    assert ctx_daily["would_run"] is True and len(ctx_daily["episodes"]) == 1

    # Weekly skips when last_week matches current ISO week.
    (home.journal_dir).mkdir(parents=True, exist_ok=True)
    (home.journal_dir / "2026-12-21.md").write_text("# day\n- stuff\n", encoding="utf-8")
    ctx_weekly = reflection._collect_context("weekly", home, reflection.load_reflection_state(root), today_22)
    assert ctx_weekly["would_run"] is False and ctx_weekly["reason"] == "already_ran_this_week"

    # Locked cursor merge preserves concurrent tier updates.
    reflection._update_reflection_cursor(root, "light", {"max_episode_id": 7, "date": "2026-12-21",
                                                         "week": "2026-W52"}, today_22)
    reflection._update_reflection_cursor(root, "daily", {"max_episode_id": 0, "date": "2026-12-21",
                                                         "week": "2026-W52"}, today_22 + 5)
    merged = reflection.load_reflection_state(root)
    assert merged["light"]["last_episode_id"] == 7
    assert merged["daily"]["last_date"] == "2026-12-21"


def test_learning_counts_completed_workers_and_reflog_gd_ts(tmp_path):
    root = tmp_path / "ray-learn"
    ah = assistant_home.AssistantHome(root)
    ah.bootstrap()
    # Create an old-timestamped commit then veto it now -> reflog timestamp is "now", not commit author ts.
    (root / "MEMORY.md").write_text("# MEMORY\n- temp\n", encoding="utf-8")
    ah.commit_turn(session_id="s1", turn_index=1)
    env = {**os.environ, "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"}
    subprocess.run(["git", "commit", "--amend", "--no-edit", "--date=2020-01-01T00:00:00Z"],
                   cwd=root, env=env, check=True, capture_output=True)
    ah.veto_last_turn()

    now = time.time()
    with sqlite3.connect(root / "workers.sqlite") as conn:
        conn.executescript(workers_mod._SCHEMA_SQL)
        conn.execute("INSERT INTO workers(id, title, prompt, cwd, status, created_at) "
                     "VALUES ('w1', 't', 'p', ?, 'completed', ?)", (str(root), now - 10))
        conn.execute("INSERT INTO workers(id, title, prompt, cwd, status, created_at) "
                     "VALUES ('w2', 't', 'p', ?, 'done', ?)", (str(root), now - 5))
    rep = learning.compute_learning_scorecard(days=7, home_root=root, now_ts=now)
    assert rep["workers"]["completed"] == 2 and rep["workers"]["completion_rate"] == 100.0
    assert rep["veto"]["veto_count"] >= 1
    assert cli.SOURCE == "git+https://github.com/22-ai-00/ray"
    assert RAY_VERSION == "0.2.19" and __version__ == "0.1.6"


def test_rollover_controller_waits_for_trailing_checkpoint_lock(tmp_path):
    ctrl = _make_controller(tmp_path, "http://127.0.0.1:9/v1")
    try:
        items = [
            {"role": "user", "content": "turn one"},
            {"role": "assistant", "content": "reply one"},
            {"role": "user", "content": "turn two"},
            {"role": "assistant", "content": "reply two"},
        ]
        (ctrl.dir / "transcript.json").write_text(json.dumps(items), encoding="utf-8")
        ctrl.agent.items = list(items)
        ctrl.fresh = False
        done = threading.Event()
        holding = threading.Event()
        ctrl._last_snap = done
        snap_errors: list[BaseException] = []

        def trailing_snapshot() -> None:
            try:
                with session.checkpointing(ctrl.dir):
                    holding.set()
                    time.sleep(0.08)
                    with ctrl.lock:
                        pass
            except BaseException as exc:  # noqa: BLE001
                snap_errors.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=trailing_snapshot, daemon=True)
        t.start()
        assert holding.wait(timeout=2.0)
        res = rolling.rollover_controller(ctrl, force=True, reason="manual", keep_turns=1)
        t.join(timeout=3.0)
        assert not snap_errors
        assert res["rolled"] is True
        assert res["kept_turns"] == 1
    finally:
        ctrl.close()
