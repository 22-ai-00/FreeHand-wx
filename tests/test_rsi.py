"""Unit and integration tests for Phase 5 Level 3 RSI engine, Watchdog, rollback, and /veto-code."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.request
from pathlib import Path

import pytest
from freehand import cli, daemon
from freehand.assistant import AssistantHome
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import rsi as rsi_mod
from freehand.assistant import watchdog as watchdog_mod
from freehand.runtime import auth


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "-c", "commit.gpgsign=false", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_sample_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    (repo / "src" / "freehand").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n", encoding="utf-8")
    (repo / "src" / "freehand" / "__init__.py").write_text('__version__ = "0.0.0"\n', encoding="utf-8")
    (repo / "src" / "freehand" / "helper_mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_helper.py").write_text(
        "from freehand import helper_mod\n\ndef test_add():\n    assert helper_mod.add(1, 2) == 3\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _make_daemon_repo(tmp_path: Path) -> tuple[Path, str]:
    """Copy current repo src/ into an isolated git repo so Watchdog can restart a real daemon on it."""
    repo = tmp_path / "live-repo"
    src_root = Path(__file__).resolve().parents[1] / "src" / "freehand"
    dst = repo / "src" / "freehand"
    import shutil
    shutil.copytree(src_root, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_marker.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base daemon")
    return repo, _git(repo, "rev-parse", "HEAD")


def _api_get(state: dict, path: str) -> tuple[int, dict]:
    base = state["url"].split("/?", 1)[0]
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {state['token']}"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_rsi_readonly_info_gitignore_and_cli_command():
    root = assistant_home._resolve_home_path()
    assert not root.exists()
    info = assistant_home.assistant_info(None)
    assert info["rsi"]["exists"] is False
    assert info["rsi"]["mode"] == "auto"
    assert not (root / "rsi.sqlite").exists()

    proc = subprocess.run(
        ["bash", "-lc", f"{assistant_home.rsi_cli_command()} list --json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["count"] == 0
    assert not (root / "rsi.sqlite").exists()

    home = AssistantHome()
    home.bootstrap()
    home.rsi_db_path.write_text("db", encoding="utf-8")
    home.rsi_state_path.write_text("{}", encoding="utf-8")
    wt = home.rsi_worktrees_dir / "rsi-123"
    wt.mkdir(parents=True)
    (wt / "file.py").write_text("x = 1\n", encoding="utf-8")
    home.memory_path.write_text("# MEMORY\n- 2026-12-19: rsi check\n", encoding="utf-8")
    commit = home.commit_turn(reason="test")
    assert commit["committed"] is True
    for bad in ("rsi.sqlite", "rsi-state.json", "rsi-worktrees/rsi-123/file.py"):
        assert bad not in commit["files"]


def test_invariant_gate_blocks_protected_paths_and_secret_leaks(tmp_path):
    repo, base = _make_sample_repo(tmp_path)

    # Protected paths must be rejected unless allow_protected=True.
    protected_paths = (
        "src/freehand/runtime/agent.py",
        "src/freehand/prompt.md",
        "src/freehand/gateway/security.py",
        "src/freehand/assistant/budget.py",
        "src/freehand/assistant/rsi.py",
        "src/freehand/assistant/watchdog.py",
        "pyproject.toml",
        "uv.lock",
    )
    for idx, rel in enumerate(protected_paths):
        br = f"rsi/prot-{idx}"
        wt = tmp_path / f"wt-prot-{idx}"
        _git(repo, "worktree", "add", "-b", br, str(wt), base)
        target = wt / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# touched\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-m", f"touch {rel}")
        inv = rsi_mod.check_invariants(wt, base)
        assert inv["ok"] is False and rel in inv["error"]
        assert inv["protected_hits"] == [rel]
        _git(repo, "worktree", "remove", "--force", str(wt))

    # Secret-leak gate rejects added fake credentials & tunnel URLs dynamically (no literals in repo!).
    fake_sk = "sk-" + "a1b2c3d4" * 4
    fake_tunnel = "demo-host." + "try" + "cloudflare" + ".com"
    for label, payload in (("api_key_sk", fake_sk), ("tunnel_url", fake_tunnel)):
        br = f"rsi/sec-{label}"
        wt = tmp_path / f"wt-sec-{label}"
        _git(repo, "worktree", "add", "-b", br, str(wt), base)
        (wt / "src" / "freehand" / "helper_mod.py").write_text(
            f"VAL = '{payload}'\n",
            encoding="utf-8",
        )
        _git(wt, "add", "-A")
        _git(wt, "commit", "-m", f"leak {label}")
        inv = rsi_mod.check_invariants(wt, base)
        assert inv["ok"] is False and label in inv["secret_hits"]
        assert payload not in inv["error"]
        _git(repo, "worktree", "remove", "--force", str(wt))


def test_verify_worktree_pass_reject_and_confirm_vs_auto(tmp_path, capsys):
    repo, base = _make_sample_repo(tmp_path)
    rm = rsi_mod.RsiManager(None, db_path=tmp_path / "rsi.sqlite")

    # 1. Passing candidate worktree -> verify ok, confirm mode waits for promote/reject.
    wt_ok = tmp_path / "wt-ok"
    _git(repo, "worktree", "add", "-b", "rsi/ok1", str(wt_ok), base)
    (wt_ok / "src" / "freehand" / "helper_mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    (wt_ok / "tests" / "test_helper.py").write_text(
        "from freehand import helper_mod\n\n"
        "def test_add():\n    assert helper_mod.add(2, 3) == 5\n\n"
        "def test_mul():\n    assert helper_mod.mul(2, 3) == 6\n",
        encoding="utf-8",
    )
    _git(wt_ok, "add", "-A")
    _git(wt_ok, "commit", "-m", "add mul")
    cand_ok = _git(wt_ok, "rev-parse", "HEAD")

    ver_ok = rsi_mod.verify_worktree(wt_ok, base, cand_ok, eval_cmd="test -f src/freehand/helper_mod.py")
    assert ver_ok["ok"] is True
    assert ver_ok["checks"]["py_compile"]["ok"] is True
    assert ver_ok["checks"]["pyflakes"]["ok"] is True
    assert ver_ok["checks"]["pytest"]["ok"] is True
    assert ver_ok["checks"]["eval_cmd"]["ok"] is True

    # 2. Failing pytest candidate -> rejected!
    wt_bad = tmp_path / "wt-bad"
    _git(repo, "worktree", "add", "-b", "rsi/bad1", str(wt_bad), base)
    (wt_bad / "src" / "freehand" / "helper_mod.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    _git(wt_bad, "add", "-A")
    _git(wt_bad, "commit", "-m", "break add")
    ver_bad = rsi_mod.verify_worktree(wt_bad, base)
    assert ver_bad["ok"] is False and "pytest failed" in ver_bad["error"]
    _git(repo, "worktree", "remove", "--force", str(wt_bad))

    # 3. Budget circuit breaker blocks autonomous RSI but never manual owner RSI.
    bt = budget_mod.BudgetTracker(
        tmp_path / "budget.sqlite",
        config=budget_mod.BudgetConfig(daily_max_cost_usd=1.0, daily_max_turns=10, daily_max_runs=0),
    )
    rm_bud = rsi_mod.RsiManager(None, db_path=tmp_path / "rsi.sqlite", budget=bt)
    with pytest.raises(rsi_mod.RsiError, match="Autonomous budget exceeded"):
        rm_bud.run_experiment("auto try", repo_path=repo, source="reflection")

    # Reject cleans up worktree cleanly.
    with rm._connect() as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO experiments (
                    id, hypothesis, source, mode, repo_path, base_commit, branch, worktree_path,
                    candidate_commit, status, created_at, updated_at
                ) VALUES ('rsi-conf1', 'add mul', 'manual', 'confirm', ?, ?, 'rsi/ok1', ?, ?, 'verified', 1, 1)
                """,
                (str(repo), base, str(wt_ok), cand_ok),
            )
    re_ver = rm.verify_experiment("rsi-conf1")
    assert re_ver["experiment"]["status"] == "awaiting_confirm"
    rej = rm.reject_experiment("rsi-conf1", reason="nope")
    assert rej["experiment"]["status"] == "rejected"
    assert not wt_ok.exists()


def test_watchdog_promote_veto_and_auto_rollback_on_broken_candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WATCHDOG_STABILITY_S", "0.4")
    repo, base_sha = _make_daemon_repo(tmp_path)

    # Start a real persistent daemon running from `repo/src`!
    proc = watchdog_mod._spawn_daemon(repo, port=0, persistent=True, start_gateway=True)
    try:
        ok, err, health = watchdog_mod.probe_health(timeout_s=20.0, stability_s=0.3, proc=proc)
        assert ok is True, f"initial daemon failed: {err}"
        assert health["ok"] is True

        # Register an owner DM so Watchdog proactive alerts land in LocalAdapter outbox!
        state = json.loads((auth.home() / "web.json").read_text(encoding="utf-8"))
        base_url = state["url"].split("/?", 1)[0]
        req = urllib.request.Request(
            base_url + "/api/gateway/allow",
            data=json.dumps({"platform": "local", "user_id": "owner-1"}).encode("utf-8"),
            headers={"Authorization": f"Bearer {state['token']}", "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=5).read()

        # 1. Valid candidate -> Watchdog promotes, restarts daemon, probes /api/health 200.
        wt_good = tmp_path / "wt-good"
        _git(repo, "worktree", "add", "-b", "rsi/good", str(wt_good), base_sha)
        (wt_good / "src" / "freehand" / "rsi_marker.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(wt_good, "add", "-A")
        _git(wt_good, "commit", "-m", "add rsi_marker")
        good_sha = _git(wt_good, "rev-parse", "HEAD")

        rm = rsi_mod.RsiManager(None)
        with rm._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO experiments (
                        id, hypothesis, source, mode, repo_path, base_commit, branch, worktree_path,
                        candidate_commit, status, created_at, updated_at
                    ) VALUES ('rsi-good1', 'add marker', 'manual', 'auto', ?, ?, 'rsi/good', ?, ?, 'verified', 1, 1)
                    """,
                    (str(repo), base_sha, str(wt_good), good_sha),
                )

        promo = rm.promote_experiment("rsi-good1", health_timeout_s=25.0, detach=False)
        assert promo["ok"] is True and promo["status"] == "promoted" and promo["restarted"] is True
        assert _git(repo, "rev-parse", "HEAD") == good_sha
        assert (repo / "src" / "freehand" / "rsi_marker.py").is_file()
        assert rm.get_experiment("rsi-good1")["status"] == "promoted"

        # 2. /veto-code rolls back cleanly to base_sha and restarts daemon!
        veto = rm.veto_last_code_change(repo_path=repo, health_timeout_s=25.0, detach=False)
        assert veto["ok"] is True and veto["status"] == "rolled_back" and veto["restarted"] is True
        assert _git(repo, "rev-parse", "HEAD") == base_sha
        assert not (repo / "src" / "freehand" / "rsi_marker.py").exists()
        assert rm.get_experiment("rsi-good1")["status"] == "rolled_back"

        # 3. Failure injection: broken candidate crashes daemon on startup -> Watchdog auto-rolls back!
        wt_crash = tmp_path / "wt-crash"
        _git(repo, "worktree", "add", "-b", "rsi/crash", str(wt_crash), base_sha)
        srv_file = wt_crash / "src" / "freehand" / "server.py"
        srv_file.write_text("raise RuntimeError('RSI_INJECTED_CRASH')\n", encoding="utf-8")
        _git(wt_crash, "add", "-A")
        _git(wt_crash, "commit", "-m", "inject crash")
        crash_sha = _git(wt_crash, "rev-parse", "HEAD")

        with rm._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO experiments (
                        id, hypothesis, source, mode, repo_path, base_commit, branch, worktree_path,
                        candidate_commit, status, created_at, updated_at
                    ) VALUES (
                        'rsi-crash1', 'broken server', 'manual', 'auto', ?, ?, 'rsi/crash', ?, ?, 'verified', 2, 2
                    )
                    """,
                    (str(repo), base_sha, str(wt_crash), crash_sha),
                )

        bad_promo = rm.promote_experiment("rsi-crash1", health_timeout_s=20.0, detach=False)
        assert bad_promo["ok"] is False
        assert bad_promo["status"] == "rolled_back"
        assert bad_promo["rolled_back"] is True
        assert bad_promo["recovered"] is True
        assert _git(repo, "rev-parse", "HEAD") == base_sha
        assert rm.get_experiment("rsi-crash1")["status"] == "rolled_back"

        # Recovered daemon answers /api/health and received proactive rollback alert!
        rec_state = json.loads((auth.home() / "web.json").read_text(encoding="utf-8"))
        st_h, h_rec = _api_get(rec_state, "/api/health")
        assert st_h == 200 and h_rec["ok"] is True
        st_o, outbox = _api_get(rec_state, "/api/gateway/local/outbox?chat_id=local-dm")
        assert st_o == 200
        assert any("auto-rollback triggered" in item["text"] for item in outbox["items"])

        # CLI status/list sanity
        assert cli.main(["rsi", "status", "--json"]) == 0
    finally:
        with pytest.MonkeyPatch.context():
            try:
                daemon.stop(force=True, timeout=8.0)
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
