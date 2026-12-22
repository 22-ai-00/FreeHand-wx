"""External RSI watchdog: promotes or rolls back code, restarts the daemon, and probes health.

Designed to run as an independent subprocess (`python -m freehand.assistant.watchdog ...`) outside
the daemon being restarted so a broken self-modification automatically triggers `git reset --hard`
back to `rollback_commit`, restarts the stable daemon, updates `rsi.sqlite`, and alerts the owner.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from freehand import net
from freehand.assistant import home as assistant_home
from freehand.runtime import auth, osutil

DEFAULT_HEALTH_TIMEOUT_S = 30.0
DEFAULT_STABILITY_S = 1.5
_GIT_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo),
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=check,
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _web_state_path() -> Path:
    return auth.home() / "web.json"


def _rsi_state_path() -> Path:
    return assistant_home._resolve_home_path() / "rsi-state.json"


def _rsi_db_path() -> Path:
    return assistant_home._resolve_home_path() / "rsi.sqlite"


def _write_rsi_state(payload: dict[str, Any]) -> None:
    assistant_home.atomic_write_json(_rsi_state_path(), payload, mode=0o600)


def _update_experiment_row(
    exp_id: str,
    *,
    status: str,
    candidate_commit: str = "",
    rollback_commit: str = "",
    error: str = "",
    summary: str = "",
    promoted_at: float | None = None,
    rolled_back_at: float | None = None,
    clear_worktree: bool = False,
) -> None:
    db_path = _rsi_db_path()
    if not exp_id or not db_path.is_file():
        return
    now = time.time()
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                conn.execute(
                    """
                    UPDATE experiments
                    SET status = ?,
                        candidate_commit = COALESCE(NULLIF(?, ''), candidate_commit),
                        rollback_commit = COALESCE(NULLIF(?, ''), rollback_commit),
                        error = ?,
                        summary = COALESCE(NULLIF(?, ''), summary),
                        promoted_at = COALESCE(?, promoted_at),
                        rolled_back_at = COALESCE(?, rolled_back_at),
                        worktree_path = CASE WHEN ? THEN '' ELSE worktree_path END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        candidate_commit,
                        rollback_commit,
                        error[:1200],
                        summary[:1200],
                        promoted_at,
                        rolled_back_at,
                        1 if clear_worktree else 0,
                        now,
                        exp_id,
                    ),
                )
    except sqlite3.Error:
        pass


def _hub_request(
    state: dict[str, Any],
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 4.0,
) -> tuple[int, dict[str, Any]]:
    url = str(state.get("url") or "")
    token = str(state.get("token") or "")
    if not url or not token:
        return 0, {}
    base = url.split("/?", 1)[0].rstrip("/")
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with net.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            payload = json.loads(raw.decode("utf-8") or "{}")
            return resp.status, payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"error": raw}
        return exc.code, payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return 0, {"error": str(exc)}


def _notify_via_hub(text: str) -> bool:
    state = _read_json(_web_state_path())
    if not state:
        return False
    code, _ = _hub_request(state, "/api/assistant/notify", {"message": text}, timeout=5.0)
    return 200 <= code < 300


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            try:
                k32 = windll.kernel32
                handle = k32.OpenProcess(0x1000, False, int(pid))
                if not handle:
                    return False
                try:
                    code = ctypes.c_ulong(0)
                    ok = bool(k32.GetExitCodeProcess(handle, ctypes.byref(code)))
                    return ok and code.value == 259
                finally:
                    k32.CloseHandle(handle)
            except (OSError, AttributeError, ValueError):
                pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_daemon(state: dict[str, Any], proc: subprocess.Popen[Any] | None = None, *, timeout: float = 10.0) -> None:
    if state:
        _hub_request(state, "/api/shutdown", {"force": True}, timeout=3.0)
    pid = int(state.get("pid") or 0) if state.get("pid") else 0
    if proc is not None and proc.pid:
        pid = proc.pid
    end = time.time() + max(1.0, float(timeout))
    while time.time() < end:
        alive_state = state and _hub_request(state, "/api/health", timeout=1.0)[0] == 200
        alive_proc = proc is not None and proc.poll() is None
        alive_pid = _pid_alive(pid) if pid and pid != os.getpid() else False
        if not alive_state and not alive_proc and not alive_pid:
            break
        time.sleep(0.1)
    if pid and pid != os.getpid() and _pid_alive(pid):
        if sys.platform == "win32":
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=10.0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    check=False,
                )
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
        else:
            if hasattr(os, "killpg"):
                with contextlib.suppress(OSError):
                    os.killpg(pid, signal.SIGTERM)
                time.sleep(0.5)
            if _pid_alive(pid):
                sig_kill = getattr(signal, "SIGKILL", signal.SIGTERM)
                if hasattr(os, "killpg"):
                    with contextlib.suppress(OSError):
                        os.killpg(pid, sig_kill)
                with contextlib.suppress(OSError):
                    os.kill(pid, sig_kill)
    if proc is not None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)


def _port_from_state(state: dict[str, Any]) -> int | None:
    url = str(state.get("url") or "")
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        return parsed.port
    except ValueError:
        return None


def _spawn_daemon(
    repo_path: Path,
    *,
    port: int | None,
    persistent: bool,
    start_gateway: bool,
) -> subprocess.Popen[bytes]:
    auth.home().mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = auth.home() / "web.log"
    extra_args: list[str] = []
    if persistent:
        extra_args.append("--persistent")
    if start_gateway:
        extra_args.append("--gateway")
    if port is not None:
        extra_args += ["--port", str(int(port))]

    env = dict(os.environ)
    src_dir = repo_path / "src"
    if (src_dir / "freehand").is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)

    cmd = [sys.executable, "-m", "freehand", "web", "--daemon", *extra_args]
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab") as log_fh:
        return osutil.popen_detached(
            cmd,
            cwd=str(repo_path),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            env=env,
        )


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def probe_health(
    *,
    old_pid: int | None = None,
    timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S,
    stability_s: float | None = None,
    health_cmd: str = "",
    repo_path: Path | None = None,
    proc: subprocess.Popen[Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Poll /api/health and /api/gateway/status across startup + stability window."""
    timeout = max(1.0, float(timeout_s))
    stab = _env_float("FREEHAND_WATCHDOG_STABILITY_S", DEFAULT_STABILITY_S) if stability_s is None else stability_s
    deadline = time.time() + timeout
    healthy_since: float | None = None
    last_err = "daemon did not become healthy before timeout"
    last_health: dict[str, Any] = {}

    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, f"daemon process exited prematurely (rc={proc.returncode})", last_health
        state = _read_json(_web_state_path())
        pid = int(state.get("pid") or 0) if state.get("pid") else 0
        if not state or (old_pid and pid == old_pid):
            time.sleep(0.15)
            continue
        if proc is not None and pid and pid != proc.pid:
            time.sleep(0.15)
            continue
        code_h, health = _hub_request(state, "/api/health", timeout=2.0)
        if code_h != 200 or health.get("ok") is not True:
            healthy_since = None
            last_err = f"/api/health returned HTTP {code_h}: {health.get('error') or ''}".strip()
            time.sleep(0.2)
            continue
        code_g, gw = _hub_request(state, "/api/gateway/status", timeout=2.0)
        if code_g != 200:
            healthy_since = None
            last_err = f"/api/gateway/status returned HTTP {code_g}"
            time.sleep(0.2)
            continue
        for adapter in gw.get("adapters") or []:
            if not isinstance(adapter, dict):
                continue
            if adapter.get("state") == "error":
                return False, f"adapter {adapter.get('platform')} entered error: {adapter.get('error')}", health
            if int(adapter.get("reconnects") or 0) >= 3:
                return False, f"adapter {adapter.get('platform')} crash-looping (reconnects>=3)", health
        last_health = health
        if healthy_since is None:
            healthy_since = time.time()
        if time.time() - healthy_since >= stab:
            if health_cmd.strip():
                cwd = str(repo_path) if repo_path else str(Path.cwd())
                env = dict(os.environ)
                if repo_path and (repo_path / "src" / "freehand").is_dir():
                    existing = env.get("PYTHONPATH", "")
                    env["PYTHONPATH"] = f"{repo_path / 'src'}{os.pathsep}{existing}" if existing else str(
                        repo_path / "src"
                    )
                shell = osutil.find_bash()
                if shell is None:
                    return False, f"health_cmd failed: {osutil.NO_BASH}", last_health
                osutil.bash_env(env)
                try:
                    hc = subprocess.run(
                        osutil.bash_argv(shell, health_cmd, env, login=True),
                        cwd=cwd,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=min(timeout, 30.0),
                        check=False,
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    return False, f"health_cmd failed: {exc}", last_health
                if hc.returncode != 0:
                    detail = (hc.stderr or hc.stdout or "").strip()[:300]
                    return False, f"health_cmd exited {hc.returncode}: {detail}", last_health
            return True, "ok", last_health
        time.sleep(0.2)

    return False, last_err, last_health


def _cleanup_worktree(repo_path: Path, worktree_path: str, branch: str) -> None:
    if worktree_path:
        wt = Path(worktree_path)
        _git(repo_path, "worktree", "remove", "--force", str(wt), check=False)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    if branch and branch.startswith("rsi/"):
        _git(repo_path, "branch", "-D", branch, check=False)


def _is_dirty(repo_path: Path) -> bool:
    proc = _git(repo_path, "status", "--porcelain", check=False)
    return proc.returncode != 0 or bool(proc.stdout.strip())


def promote_and_verify(
    *,
    repo_path: Path,
    candidate_commit: str,
    exp_id: str = "",
    rollback_commit: str = "",
    worktree_path: str = "",
    branch: str = "",
    no_restart: bool = False,
    health_timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S,
    health_cmd: str = "",
) -> dict[str, Any]:
    """Promote candidate commit onto repo_path, restart daemon, probe health, and auto-rollback on failure."""
    repo = repo_path.resolve()
    if _is_dirty(repo):
        err = f"Refusing RSI promotion: repository working tree is dirty ({repo})."
        _update_experiment_row(exp_id, status="failed", error=err)
        return {"ok": False, "status": "failed", "error": err, "rolled_back": False}

    base_sha = rollback_commit or _git(repo, "rev-parse", "HEAD").stdout.strip()
    old_state = _read_json(_web_state_path())
    old_pid = int(old_state.get("pid") or 0) if old_state.get("pid") else None
    was_running = bool(old_state and _hub_request(old_state, "/api/health", timeout=1.5)[0] == 200)
    was_persistent = bool(old_state.get("persistent", True))
    was_gateway = bool(old_state.get("gateway", was_persistent))
    restart_port = _port_from_state(old_state) if was_running else None

    _write_rsi_state({
        "status": "promoting",
        "exp_id": exp_id,
        "repo_path": str(repo),
        "rollback_commit": base_sha,
        "candidate_commit": candidate_commit,
        "updated_at": time.time(),
    })
    _update_experiment_row(exp_id, status="promoting", rollback_commit=base_sha)

    # Apply candidate commit cleanly onto the live branch.
    ff = _git(repo, "merge", "--ff-only", candidate_commit, check=False)
    if ff.returncode != 0:
        mg = _git(repo, "merge", "--no-edit", candidate_commit, check=False)
        if mg.returncode != 0:
            _git(repo, "merge", "--abort", check=False)
            err = f"Merge conflict promoting {candidate_commit[:8]}: {(mg.stderr or mg.stdout).strip()[:400]}"
            _update_experiment_row(exp_id, status="failed", rollback_commit=base_sha, error=err)
            _write_rsi_state({
                "status": "failed",
                "exp_id": exp_id,
                "repo_path": str(repo),
                "rollback_commit": base_sha,
                "error": err,
                "updated_at": time.time(),
            })
            return {"ok": False, "status": "failed", "error": err, "rolled_back": False}

    promoted_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if no_restart or not was_running:
        now = time.time()
        _update_experiment_row(
            exp_id,
            status="promoted",
            candidate_commit=promoted_sha,
            rollback_commit=base_sha,
            promoted_at=now,
            clear_worktree=True,
        )
        _write_rsi_state({
            "status": "promoted",
            "exp_id": exp_id,
            "repo_path": str(repo),
            "rollback_commit": base_sha,
            "promoted_commit": promoted_sha,
            "updated_at": now,
        })
        _cleanup_worktree(repo, worktree_path, branch)
        return {
            "ok": True,
            "status": "promoted",
            "exp_id": exp_id,
            "rollback_commit": base_sha,
            "promoted_commit": promoted_sha,
            "restarted": False,
        }

    # Restart daemon on the newly promoted commit and run the active health probe.
    _stop_daemon(old_state)
    new_proc = _spawn_daemon(repo, port=restart_port, persistent=was_persistent, start_gateway=was_gateway)
    healthy, reason, health = probe_health(
        old_pid=old_pid,
        timeout_s=health_timeout_s,
        health_cmd=health_cmd,
        repo_path=repo,
        proc=new_proc,
    )
    if healthy:
        now = time.time()
        _update_experiment_row(
            exp_id,
            status="promoted",
            candidate_commit=promoted_sha,
            rollback_commit=base_sha,
            promoted_at=now,
            clear_worktree=True,
        )
        _write_rsi_state({
            "status": "promoted",
            "exp_id": exp_id,
            "repo_path": str(repo),
            "rollback_commit": base_sha,
            "promoted_commit": promoted_sha,
            "updated_at": now,
        })
        _cleanup_worktree(repo, worktree_path, branch)
        _notify_via_hub(
            f"RSI promoted `{exp_id}` ({base_sha[:8]} → {promoted_sha[:8]}). "
            "Daemon restarted and passed health probe. Use `/veto-code` to revert."
        )
        return {
            "ok": True,
            "status": "promoted",
            "exp_id": exp_id,
            "rollback_commit": base_sha,
            "promoted_commit": promoted_sha,
            "restarted": True,
            "health": health,
        }

    # Automatic crash rollback!
    _stop_daemon(_read_json(_web_state_path()), proc=new_proc, timeout=5.0)
    _git(repo, "reset", "--hard", base_sha, check=False)
    rec_proc = _spawn_daemon(repo, port=restart_port, persistent=was_persistent, start_gateway=was_gateway)
    rec_ok, rec_reason, rec_health = probe_health(
        old_pid=new_proc.pid,
        timeout_s=health_timeout_s,
        repo_path=repo,
        proc=rec_proc,
    )
    now = time.time()
    err_msg = f"Health probe failed ({reason}); auto-rolled back to {base_sha[:8]}."
    if not rec_ok:
        err_msg += f" Recovery probe warning: {rec_reason}"
    _update_experiment_row(
        exp_id,
        status="rolled_back",
        rollback_commit=base_sha,
        rolled_back_at=now,
        error=err_msg,
        clear_worktree=True,
    )
    _write_rsi_state({
        "status": "rolled_back",
        "exp_id": exp_id,
        "repo_path": str(repo),
        "rollback_commit": base_sha,
        "failed_commit": promoted_sha,
        "recovered": rec_ok,
        "error": err_msg,
        "updated_at": now,
    })
    _cleanup_worktree(repo, worktree_path, branch)
    if rec_ok:
        _notify_via_hub(
            f"RSI auto-rollback triggered for `{exp_id}`: {reason}. "
            f"Repository restored to `{base_sha[:8]}` and daemon recovered."
        )
    return {
        "ok": False,
        "status": "rolled_back",
        "rolled_back": True,
        "recovered": rec_ok,
        "exp_id": exp_id,
        "rollback_commit": base_sha,
        "failed_commit": promoted_sha,
        "reason": reason,
        "error": err_msg,
        "health": rec_health,
    }


def rollback_to_commit(
    *,
    repo_path: Path,
    rollback_commit: str,
    exp_id: str = "",
    no_restart: bool = False,
    health_timeout_s: float = DEFAULT_HEALTH_TIMEOUT_S,
) -> dict[str, Any]:
    """Roll back repo_path to rollback_commit (used by /veto-code) and restart daemon if running."""
    repo = repo_path.resolve()
    if _is_dirty(repo):
        return {"ok": False, "status": "failed", "error": f"Repository working tree is dirty ({repo})."}
    prev_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    old_state = _read_json(_web_state_path())
    old_pid = int(old_state.get("pid") or 0) if old_state.get("pid") else None
    was_running = bool(old_state and _hub_request(old_state, "/api/health", timeout=1.5)[0] == 200)
    was_persistent = bool(old_state.get("persistent", True))
    was_gateway = bool(old_state.get("gateway", was_persistent))
    restart_port = _port_from_state(old_state) if was_running else None

    if was_running and not no_restart:
        _stop_daemon(old_state)

    reset = _git(repo, "reset", "--hard", rollback_commit, check=False)
    if reset.returncode != 0:
        return {"ok": False, "status": "failed", "error": (reset.stderr or reset.stdout).strip()[:400]}

    now = time.time()
    recovered = True
    health: dict[str, Any] = {}
    if was_running and not no_restart:
        rec_proc = _spawn_daemon(repo, port=restart_port, persistent=was_persistent, start_gateway=was_gateway)
        recovered, reason, health = probe_health(
            old_pid=old_pid,
            timeout_s=health_timeout_s,
            repo_path=repo,
            proc=rec_proc,
        )
        if not recovered:
            err = f"Rolled back to {rollback_commit[:8]}, but daemon recovery probe failed: {reason}"
            _update_experiment_row(exp_id, status="rolled_back", rolled_back_at=now, error=err)
            return {
                "ok": False,
                "status": "rolled_back",
                "recovered": False,
                "reverted_commit": prev_sha,
                "rollback_commit": rollback_commit,
                "error": err,
            }

    _update_experiment_row(
        exp_id,
        status="rolled_back",
        rollback_commit=rollback_commit,
        rolled_back_at=now,
        error=f"Reverted by veto-code from {prev_sha[:8]} to {rollback_commit[:8]}.",
    )
    _write_rsi_state({
        "status": "rolled_back",
        "exp_id": exp_id,
        "repo_path": str(repo),
        "reverted_commit": prev_sha,
        "rollback_commit": rollback_commit,
        "recovered": recovered,
        "updated_at": now,
    })
    if was_running and not no_restart:
        _notify_via_hub(
            f"RSI `/veto-code` reverted `{prev_sha[:8]}` → `{rollback_commit[:8]}` and restarted cleanly."
        )
    return {
        "ok": True,
        "status": "rolled_back",
        "exp_id": exp_id,
        "reverted_commit": prev_sha,
        "rollback_commit": rollback_commit,
        "restarted": bool(was_running and not no_restart),
        "recovered": recovered,
        "health": health,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="freehand-watchdog", description="External RSI promotion/rollback watchdog.")
    sub = parser.add_subparsers(dest="action", required=True)

    p = sub.add_parser("promote")
    p.add_argument("--repo", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--exp-id", default="")
    p.add_argument("--rollback-commit", default="")
    p.add_argument("--worktree", default="")
    p.add_argument("--branch", default="")
    p.add_argument("--no-restart", action="store_true")
    p.add_argument("--timeout", type=float, default=DEFAULT_HEALTH_TIMEOUT_S)
    p.add_argument("--health-cmd", default="")

    r = sub.add_parser("rollback")
    r.add_argument("--repo", required=True)
    r.add_argument("--commit", required=True)
    r.add_argument("--exp-id", default="")
    r.add_argument("--no-restart", action="store_true")
    r.add_argument("--timeout", type=float, default=DEFAULT_HEALTH_TIMEOUT_S)

    args = parser.parse_args(argv)
    if args.action == "promote":
        res = promote_and_verify(
            repo_path=Path(args.repo),
            candidate_commit=args.candidate,
            exp_id=args.exp_id,
            rollback_commit=args.rollback_commit,
            worktree_path=args.worktree,
            branch=args.branch,
            no_restart=bool(args.no_restart),
            health_timeout_s=float(args.timeout),
            health_cmd=args.health_cmd,
        )
    else:
        res = rollback_to_commit(
            repo_path=Path(args.repo),
            rollback_commit=args.commit,
            exp_id=args.exp_id,
            no_restart=bool(args.no_restart),
            health_timeout_s=float(args.timeout),
        )
    print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
