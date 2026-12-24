"""Level 3 code-level RSI (Recursive Self-Improvement) engine backed by stdlib SQLite + git worktrees.

Default mode is `auto` (maximum autonomy with zero approval popups), guarded by:
- Isolated git worktree edits under `~/.ray-fh/rsi-worktrees/<exp_id>` (never mutating live checkout in place)
- Hardcoded Python invariant gate blocking protected core/security/budget/RSI files
- Secret-leak diff scanner
- Objective verification gate (`py_compile`, import, `pyflakes`, `node --check`, `pytest`, optional `--eval-cmd`)
- External Watchdog promotion with health probe, automatic crash rollback, and 1-command `/veto-code`
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand import session
from freehand.assistant import budget as budget_mod
from freehand.assistant import home as assistant_home
from freehand.assistant import watchdog as watchdog_mod
from freehand.runtime import osutil
from freehand.runtime.agent import Agent

VALID_MODES = ("auto", "confirm")
VALID_STATUSES = (
    "planned",
    "running",
    "verifying",
    "verified",
    "awaiting_confirm",
    "promoting",
    "promoted",
    "rolled_back",
    "rejected",
    "failed",
)

PROTECTED_PREFIXES = ("src/freehand/runtime/",)
PROTECTED_FILES = frozenset({
    "src/freehand/prompt.md",
    "src/freehand/gateway/security.py",
    "src/freehand/assistant/budget.py",
    "src/freehand/assistant/rsi.py",
    "src/freehand/assistant/watchdog.py",
    "pyproject.toml",
    "uv.lock",
    "CHANGELOG.md",
})
_PROTECTED_PREFIXES_LOWER = tuple(p.lower() for p in PROTECTED_PREFIXES)
_PROTECTED_FILES_LOWER = frozenset(p.lower() for p in PROTECTED_FILES)

CORE_VERIFY_TESTS = (
    "tests/test_gateway.py",
    "tests/test_gateway_adapters.py",
    "tests/test_scheduler_budget.py",
    "tests/test_rsi.py",
)

_GIT_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("feishu_tenant_token", re.compile(r"\bt-[A-Za-z0-9]{16,}")),
    ("tunnel_url", re.compile(r"[A-Za-z0-9-]+\." + "try" + "cloudflare" + r"\.com", re.IGNORECASE)),
    (
        "hardcoded_secret",
        re.compile(
            r"(?i)(?:app_secret|api_key|bot_token|auth_token|client_secret|password)"
            r"\s*[:=]\s*['\"](?!your-|example|fake|dummy|test|placeholder|<|\$)[A-Za-z0-9_/+=-]{16,}['\"]"
        ),
    ),
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS experiments (
    id TEXT PRIMARY KEY,
    hypothesis TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    mode TEXT NOT NULL DEFAULT 'auto',
    repo_path TEXT NOT NULL,
    base_commit TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    candidate_commit TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    verification_json TEXT NOT NULL DEFAULT '{}',
    metrics_before_json TEXT NOT NULL DEFAULT '{}',
    metrics_after_json TEXT NOT NULL DEFAULT '{}',
    rollback_commit TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    promoted_at REAL,
    rolled_back_at REAL
);
CREATE INDEX IF NOT EXISTS idx_experiments_status ON experiments(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_experiments_created ON experiments(created_at DESC);
"""


class RsiError(ValueError):
    """Raised when an RSI request is invalid or blocked by an invariant."""


class RsiNotFoundError(RsiError):
    """Raised when no experiment matches the requested ID or prefix."""


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, *args: str, check: bool = True, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo),
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def _format_ts(ts: float | None) -> str:
    if ts is None:
        return ""
    return _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _resolve_db_path(db_path: Path | None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    return assistant_home._resolve_home_path() / "rsi.sqlite"


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def load_rsi_mode(home_root: Path | None = None) -> str:
    """Resolve default RSI mode (`auto` default, optional `confirm`) from env or assistant.json."""
    env_mode = os.environ.get("FREEHAND_RSI_MODE", "").strip().lower()
    if env_mode in VALID_MODES:
        return env_mode
    root = Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()
    data = assistant_home._read_json(root / "assistant.json")
    raw = data.get("rsi") if isinstance(data.get("rsi"), dict) else {}
    cfg_mode = str(raw.get("mode") or "auto").strip().lower()
    return cfg_mode if cfg_mode in VALID_MODES else "auto"


def resolve_repo_path(repo_path: str | Path | None = None) -> Path:
    """Resolve the target git repository root from argument, FREEHAND_RSI_REPO, cwd, or package root."""
    candidates: list[Path] = []
    if repo_path:
        candidates.append(Path(str(repo_path)).expanduser())
    elif os.environ.get("FREEHAND_RSI_REPO", "").strip():
        candidates.append(Path(os.environ["FREEHAND_RSI_REPO"]).expanduser())
    else:
        candidates.append(Path.cwd())
        candidates.append(Path(__file__).resolve().parents[3])

    for cand in candidates:
        if not cand.exists():
            continue
        proc = _git(cand, "rev-parse", "--show-toplevel", check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    raise RsiError("Could not locate a git repository for RSI (pass --repo <path>).")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "hypothesis": row["hypothesis"],
        "source": row["source"],
        "mode": row["mode"],
        "repo_path": row["repo_path"],
        "base_commit": row["base_commit"],
        "branch": row["branch"],
        "worktree_path": row["worktree_path"],
        "candidate_commit": row["candidate_commit"],
        "worker_id": row["worker_id"],
        "status": row["status"],
        "verification": _parse_json_obj(row["verification_json"]),
        "metrics_before": _parse_json_obj(row["metrics_before_json"]),
        "metrics_after": _parse_json_obj(row["metrics_after_json"]),
        "rollback_commit": row["rollback_commit"],
        "summary": row["summary"],
        "error": row["error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "promoted_at": row["promoted_at"],
        "rolled_back_at": row["rolled_back_at"],
        "created_iso": _format_ts(row["created_at"]),
        "updated_iso": _format_ts(row["updated_at"]),
        "promoted_iso": _format_ts(row["promoted_at"]),
        "rolled_back_iso": _format_ts(row["rolled_back_at"]),
    }


def readonly_list(
    db_path: Path | None = None,
    *,
    status: str = "all",
    limit: int = 30,
    order_by: str = "created",
) -> list[dict[str, Any]]:
    """Strictly read-only RSI experiment list (never creates rsi.sqlite)."""
    target = _resolve_db_path(db_path)
    if not target.is_file():
        return []
    key = str(status or "all").strip().lower()
    clauses: list[str] = []
    params: list[Any] = []
    if key not in ("", "all"):
        if key not in VALID_STATUSES:
            raise RsiError(f"Unsupported RSI status {status!r}.")
        clauses.append("status = ?")
        params.append(key)
    order_key = str(order_by or "created").strip().lower()
    if order_key == "promoted":
        order_sql = "ORDER BY COALESCE(promoted_at, 0) DESC, rowid DESC"
    elif order_key == "created":
        order_sql = "ORDER BY created_at DESC, rowid DESC"
    else:
        raise RsiError(f"Unsupported RSI order_by {order_by!r}.")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    bounded = max(1, min(int(limit), 200))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            rows = conn.execute(
                f"SELECT * FROM experiments {where} {order_sql} LIMIT ?",
                (*params, bounded),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    return [_row_to_dict(r) for r in rows]


def readonly_summary(db_path: Path | None = None, *, limit: int = 5) -> dict[str, Any]:
    """Strictly read-only RSI summary for assistant_info(), /status, and UI (never creates rsi.sqlite)."""
    target = _resolve_db_path(db_path)
    mode = load_rsi_mode(target.parent)
    empty: dict[str, Any] = {
        "exists": False,
        "db_path": str(target),
        "mode": mode,
        "total": 0,
        "running": 0,
        "awaiting_confirm": 0,
        "promoted": 0,
        "rolled_back": 0,
        "rejected": 0,
        "failed": 0,
        "latest_promoted": None,
        "recent": [],
    }
    if not target.is_file():
        return empty
    bounded = max(1, min(int(limit), 50))
    try:
        with contextlib.closing(_open_readonly(target)) as conn:
            counts_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM experiments GROUP BY status").fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in counts_rows}
            recent_rows = conn.execute(
                "SELECT * FROM experiments ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            latest_row = conn.execute(
                "SELECT * FROM experiments WHERE status = 'promoted' ORDER BY promoted_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
    except (sqlite3.Error, OSError):
        return empty
    total = sum(counts.values())
    latest = _row_to_dict(latest_row) if latest_row is not None else None
    return {
        "exists": True,
        "db_path": str(target),
        "mode": mode,
        "total": total,
        "running": counts.get("running", 0) + counts.get("verifying", 0) + counts.get("promoting", 0),
        "awaiting_confirm": counts.get("awaiting_confirm", 0),
        "promoted": counts.get("promoted", 0),
        "rolled_back": counts.get("rolled_back", 0),
        "rejected": counts.get("rejected", 0),
        "failed": counts.get("failed", 0),
        "latest_promoted": latest,
        "recent": [_row_to_dict(r) for r in recent_rows],
    }


def _is_protected_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/").lower()
    if norm in _PROTECTED_FILES_LOWER:
        return True
    return any(norm.startswith(prefix) for prefix in _PROTECTED_PREFIXES_LOWER)


def _scan_diff_for_secrets(diff_text: str) -> list[str]:
    """Scan added diff lines for credential/tunnel patterns without returning the matched values."""
    hits: set[str] = set()
    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        content = line[1:]
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(content):
                hits.add(label)
    return sorted(hits)


def check_invariants(
    worktree_path: Path,
    base_commit: str,
    candidate_commit: str = "",
    *,
    allow_protected: bool = False,
) -> dict[str, Any]:
    """Hardcoded Python invariant gate checking cleanliness, commit delta, protected paths, and secret leaks."""
    wt = worktree_path.resolve()
    if not wt.is_dir():
        return {"ok": False, "error": f"Worktree does not exist: {wt}"}

    status = _git(wt, "status", "--porcelain", check=False)
    if status.returncode != 0:
        return {"ok": False, "error": f"git status failed: {status.stderr.strip()}"}
    if status.stdout.strip():
        return {"ok": False, "error": "Candidate worktree has uncommitted changes."}

    cand = candidate_commit or _git(wt, "rev-parse", "HEAD").stdout.strip()
    if cand == base_commit:
        return {"ok": False, "error": "Candidate worktree has no commits ahead of base_commit."}

    rev_count = _git(wt, "rev-list", "--count", f"{base_commit}..{cand}", check=False)
    commits_ahead = int(rev_count.stdout.strip()) if rev_count.returncode == 0 and rev_count.stdout.strip().isdigit() \
        else 0
    if commits_ahead < 1:
        return {"ok": False, "error": "Candidate branch is not ahead of base_commit."}

    names_proc = _git(wt, "diff", "--name-only", f"{base_commit}..{cand}", check=False)
    if names_proc.returncode != 0:
        return {"ok": False, "error": f"git diff --name-only failed: {names_proc.stderr.strip()}"}
    changed_files = sorted(p.strip() for p in names_proc.stdout.splitlines() if p.strip())
    if not changed_files:
        return {"ok": False, "error": "Candidate diff is empty."}

    protected_hits = [p for p in changed_files if _is_protected_path(p)]
    if protected_hits and not allow_protected:
        return {
            "ok": False,
            "error": "Blocked modification to protected file(s): " + ", ".join(protected_hits),
            "protected_hits": protected_hits,
            "changed_files": changed_files,
            "candidate_commit": cand,
            "commits_ahead": commits_ahead,
        }

    diff_proc = _git(wt, "diff", "--unified=0", f"{base_commit}..{cand}", check=False)
    secret_hits = _scan_diff_for_secrets(diff_proc.stdout if diff_proc.returncode == 0 else "")
    if secret_hits:
        return {
            "ok": False,
            "error": "Secret-leak gate rejected diff (matched categories: " + ", ".join(secret_hits) + ").",
            "secret_hits": secret_hits,
            "changed_files": changed_files,
            "candidate_commit": cand,
            "commits_ahead": commits_ahead,
        }

    return {
        "ok": True,
        "candidate_commit": cand,
        "commits_ahead": commits_ahead,
        "changed_files": changed_files,
        "protected_hits": protected_hits,
        "secret_hits": [],
    }


def _collect_metrics(repo_path: Path, base_commit: str = "") -> dict[str, Any]:
    commit = base_commit or _git(repo_path, "rev-parse", "HEAD", check=False).stdout.strip()
    return {
        "commit": commit,
        "commit_short": commit[:8] if commit else "",
        "timestamp": time.time(),
    }


def _verify_env(worktree_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)
    src_dir = worktree_path / "src"
    if (src_dir / "freehand").is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return env


def verify_worktree(
    worktree_path: Path,
    base_commit: str,
    candidate_commit: str = "",
    *,
    eval_cmd: str = "",
    allow_protected: bool = False,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Run invariant gate plus objective static, import, pytest, and optional eval checks."""
    t0 = time.monotonic()
    inv = check_invariants(worktree_path, base_commit, candidate_commit, allow_protected=allow_protected)
    if not inv["ok"]:
        return {
            "ok": False,
            "invariants": inv,
            "checks": {},
            "metrics_after": {"duration_s": round(time.monotonic() - t0, 2)},
            "error": inv["error"],
        }

    wt = worktree_path.resolve()
    env = _verify_env(wt)
    changed_files: list[str] = inv["changed_files"]
    py_files = [f for f in changed_files if f.endswith(".py") and (wt / f).is_file()]
    js_files = [f for f in changed_files if f.endswith(".js") and (wt / f).is_file()]
    checks: dict[str, Any] = {}

    def _run_step(name: str, cmd: list[str] | str, *, shell: bool = False, step_timeout: float = 120.0) -> bool:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(wt),
                env=env,
                shell=shell,
                capture_output=True,
                text=True,
                timeout=min(timeout_s, step_timeout),
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            checks[name] = {"ok": False, "rc": -1, "output": str(exc)[:600]}
            return False
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        checks[name] = {"ok": proc.returncode == 0, "rc": proc.returncode, "output": combined[-1200:]}
        return proc.returncode == 0

    # 1. py_compile on changed Python files.
    if py_files:
        ok = _run_step("py_compile", [sys.executable, "-m", "py_compile", *py_files], step_timeout=30.0)
        if not ok:
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2), "changed_files": len(changed_files)},
                "error": f"py_compile failed: {checks['py_compile']['output'][:300]}",
            }

    # 2. Import check for changed modules under src/freehand/.
    import_mods: list[str] = []
    for f in py_files:
        if f.startswith("src/freehand/") and not f.endswith("__main__.py"):
            mod = f[len("src/"):-3].replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[:-len(".__init__")]
            import_mods.append(mod)
    if import_mods:
        snippet = "import " + ", ".join(sorted(set(import_mods)))
        ok = _run_step("imports", [sys.executable, "-c", snippet], step_timeout=30.0)
        if not ok:
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2), "changed_files": len(changed_files)},
                "error": f"import check failed: {checks['imports']['output'][:300]}",
            }

    # 3. pyflakes on changed Python files.
    if py_files:
        ok = _run_step("pyflakes", [sys.executable, "-m", "pyflakes", *py_files], step_timeout=45.0)
        if not ok:
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2), "changed_files": len(changed_files)},
                "error": f"pyflakes failed: {checks['pyflakes']['output'][:300]}",
            }

    # 4. node --check on changed JS files (when node is installed).
    if js_files and shutil.which("node"):
        for js_file in js_files:
            ok = _run_step(f"node_check:{js_file}", ["node", "--check", js_file], step_timeout=20.0)
            if not ok:
                return {
                    "ok": False,
                    "invariants": inv,
                    "checks": checks,
                    "metrics_after": {"duration_s": round(time.monotonic() - t0, 2)},
                    "error": f"node --check failed for {js_file}",
                }

    # 5. Targeted pytest suite (core tests + changed/added test files; all tests in synthetic repos).
    changed_tests = [f for f in changed_files if f.startswith("tests/") and f.endswith(".py") and (wt / f).is_file()]
    existing_core = [f for f in CORE_VERIFY_TESTS if (wt / f).is_file()]
    test_targets = sorted(dict.fromkeys([*existing_core, *changed_tests]))
    if not test_targets and (wt / "tests").is_dir():
        test_targets = sorted(str(p.relative_to(wt)) for p in (wt / "tests").glob("test_*.py"))
    if test_targets:
        ok = _run_step("pytest", [sys.executable, "-m", "pytest", "-q", *test_targets], step_timeout=timeout_s)
        if not ok:
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2), "tests": len(test_targets)},
                "error": f"pytest failed: {checks['pytest']['output'][:300]}",
            }

    # 6. Optional custom eval benchmark command.
    if eval_cmd.strip():
        shell_bin = osutil.find_bash()
        if shell_bin is None:
            checks["eval_cmd"] = {"ok": False, "output": osutil.NO_BASH}
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2)},
                "error": f"eval_cmd failed: {osutil.NO_BASH}",
            }
        step_env = _git_env()
        osutil.bash_env(step_env)
        try:
            proc = subprocess.run(
                osutil.bash_argv(shell_bin, eval_cmd, step_env, login=True),
                cwd=str(wt),
                env=step_env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            ok = proc.returncode == 0
            checks["eval_cmd"] = {"ok": ok, "rc": int(proc.returncode), "output": combined[:1000]}
        except (OSError, subprocess.SubprocessError) as exc:
            ok = False
            checks["eval_cmd"] = {"ok": False, "rc": -1, "output": str(exc)[:1000]}
        if not ok:
            return {
                "ok": False,
                "invariants": inv,
                "checks": checks,
                "metrics_after": {"duration_s": round(time.monotonic() - t0, 2)},
                "error": f"eval_cmd failed: {checks['eval_cmd']['output'][:300]}",
            }

    return {
        "ok": True,
        "invariants": inv,
        "checks": checks,
        "metrics_after": {
            "candidate_commit": inv["candidate_commit"],
            "candidate_short": inv["candidate_commit"][:8],
            "commits_ahead": inv["commits_ahead"],
            "changed_files": len(changed_files),
            "tests": len(test_targets),
            "duration_s": round(time.monotonic() - t0, 2),
        },
        "error": "",
    }


def _build_worker_prompt(exp_id: str, hypothesis: str, worktree_path: Path, branch: str, eval_cmd: str) -> str:
    extra_eval = f"\n- Also verify custom eval command passes: `{eval_cmd}`" if eval_cmd.strip() else ""
    return (
        f"# RSI Experiment `{exp_id}` (Isolated Worktree)\n\n"
        f"Hypothesis / goal:\n{hypothesis}\n\n"
        f"Workspace:\n- Worktree: `{worktree_path}`\n- Branch: `{branch}`\n\n"
        "Instructions:\n"
        "1. Inspect the relevant code and tests in this isolated git worktree.\n"
        "2. Implement the minimal, clean fix or improvement plus a targeted regression test.\n"
        "3. Do NOT touch protected files: `src/freehand/runtime/`, `src/freehand/prompt.md`, "
        "`src/freehand/gateway/security.py`, `src/freehand/assistant/budget.py`, "
        "`src/freehand/assistant/rsi.py`, `src/freehand/assistant/watchdog.py`, "
        "`pyproject.toml`, `uv.lock`, `CHANGELOG.md`.\n"
        "4. Never write credentials, tokens, API keys, or tunnel URLs into any file.\n"
        f"5. Run relevant checks (`pyflakes`, `pytest`) and ensure they pass.{extra_eval}\n"
        "6. Commit all changes cleanly on this branch with `git add` + `git commit` (NO `git push`).\n"
        "7. Reply with a concise summary of what you changed and which tests passed.\n"
    )


class RsiManager:
    """Manages isolated RSI experiments, invariant/verification gates, Watchdog promotion, and `/veto-code`."""

    def __init__(
        self,
        hub: Any = None,
        *,
        db_path: Path | None = None,
        budget: budget_mod.BudgetTracker | None = None,
    ) -> None:
        self.hub = hub
        self._explicit_db_path = Path(db_path).expanduser() if db_path is not None else None
        self._explicit_budget = budget
        self._lock = threading.RLock()
        self._initialized_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return _resolve_db_path(self._explicit_db_path)

    @property
    def worktrees_dir(self) -> Path:
        return self.db_path.parent / "rsi-worktrees"

    @property
    def budget(self) -> budget_mod.BudgetTracker:
        if self._explicit_budget is not None:
            return self._explicit_budget
        return budget_mod.BudgetTracker(self.db_path.parent / "budget.sqlite")

    @property
    def mode(self) -> str:
        return load_rsi_mode(self.db_path.parent)

    def _connect(self) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existed = path.exists()
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if not existed:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        if self._initialized_path != path:
            conn.executescript(_SCHEMA_SQL)
            self._initialized_path = path
        return conn

    def _fetch_row_locked(self, conn: sqlite3.Connection, exp_id: str) -> sqlite3.Row:
        needle = str(exp_id or "").strip()
        if not needle:
            raise RsiNotFoundError("Experiment ID is required.")
        row = conn.execute("SELECT * FROM experiments WHERE id = ?", (needle,)).fetchone()
        if row is not None:
            return row
        matches = conn.execute("SELECT * FROM experiments WHERE id LIKE ? LIMIT 2", (f"{needle}%",)).fetchall()
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RsiError(f"Experiment ID prefix {needle!r} is ambiguous.")
        raise RsiNotFoundError(f"No RSI experiment matches {needle!r}.")

    def _update_fields(self, exp_id: str, **fields: Any) -> dict[str, Any]:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [exp_id]
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(f"UPDATE experiments SET {cols} WHERE id = ?", vals)
            row = self._fetch_row_locked(conn, exp_id)
        return _row_to_dict(row)

    def _notify(self, text: str) -> None:
        gateway = getattr(self.hub, "gateway", None) if self.hub is not None else None
        if gateway is not None:
            try:
                gateway.notify_owner(text)
            except Exception:  # noqa: BLE001
                pass

    def _cleanup_worktree(self, repo_path: Path, worktree_path: str, branch: str) -> None:
        watchdog_mod._cleanup_worktree(repo_path, worktree_path, branch)

    def readonly_summary(self, *, limit: int = 5) -> dict[str, Any]:
        return readonly_summary(self.db_path, limit=limit)

    def list_experiments(
        self,
        *,
        status: str = "all",
        limit: int = 30,
        order_by: str = "created",
    ) -> list[dict[str, Any]]:
        return readonly_list(self.db_path, status=status, limit=limit, order_by=order_by)

    def get_experiment(self, exp_id: str) -> dict[str, Any]:
        if not self.db_path.is_file():
            raise RsiNotFoundError(f"No RSI experiment matches {exp_id!r}.")
        with self._lock, contextlib.closing(self._connect()) as conn:
            return _row_to_dict(self._fetch_row_locked(conn, exp_id))

    def status(self) -> dict[str, Any]:
        summary = self.readonly_summary(limit=8)
        state = assistant_home._read_json(self.db_path.parent / "rsi-state.json")
        return {**summary, "watchdog_state": state or None}

    def run_experiment(
        self,
        hypothesis: str,
        *,
        repo_path: str | Path | None = None,
        mode: str | None = None,
        source: str = "manual",
        eval_cmd: str = "",
        model: str | None = None,
        provider: str | None = None,
        max_turns: int | None = None,
        max_cost_usd: float | None = None,
        allow_protected: bool = False,
        no_restart: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        clean_hyp = str(hypothesis or "").strip()
        if not clean_hyp:
            raise RsiError("RSI hypothesis must not be empty.")
        eff_mode = str(mode or self.mode).strip().lower()
        if eff_mode not in VALID_MODES:
            raise RsiError(f"Unsupported RSI mode {eff_mode!r}; expected auto or confirm.")
        repo = resolve_repo_path(repo_path)
        base_commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
        metrics_before = _collect_metrics(repo, base_commit)

        is_autonomous = not (source == "manual" or source.startswith("owner"))
        budget_run_id = ""
        if is_autonomous:
            acq = self.budget.try_acquire(kind="rsi", source_id=source, title=clean_hyp[:80])
            if not acq["allowed"]:
                if acq.get("should_notify"):
                    self._notify(
                        f"Autonomous budget guard tripped during RSI: {acq['reason']}\n"
                        "Autonomous RSI runs are paused for today; manual owner RSI remains unrestricted."
                    )
                raise RsiError(f"Autonomous budget exceeded: {acq['reason']}")
            budget_run_id = str(acq["run_id"])
            rem_turns: int | None = acq["remaining_turns"]
            rem_cost: float | None = acq["remaining_cost_usd"]
        else:
            rem_turns = max_turns or 20
            rem_cost = max_cost_usd or 0.0

        exp_id = f"rsi-{uuid.uuid4().hex[:8]}"
        branch = f"rsi/{exp_id}"
        self.worktrees_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        wt_path = self.worktrees_dir / exp_id
        add_wt = _git(repo, "worktree", "add", "-b", branch, str(wt_path), base_commit, check=False)
        if add_wt.returncode != 0:
            if budget_run_id:
                self.budget.record_outcome(budget_run_id, status="failed", error=add_wt.stderr.strip())
            raise RsiError(f"Failed to create RSI worktree: {(add_wt.stderr or add_wt.stdout).strip()[:400]}")

        now = time.time()
        with self._lock, contextlib.closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO experiments (
                        id, hypothesis, source, mode, repo_path, base_commit, branch, worktree_path,
                        status, metrics_before_json, rollback_commit, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?)
                    """,
                    (
                        exp_id,
                        clean_hyp,
                        str(source or "manual"),
                        eff_mode,
                        str(repo),
                        base_commit,
                        branch,
                        str(wt_path),
                        json.dumps(metrics_before),
                        base_commit,
                        now,
                        now,
                    ),
                )

        worker_prompt = _build_worker_prompt(exp_id, clean_hyp, wt_path, branch, eval_cmd)
        probe_cfg = session.new_config(
            wt_path,
            interactive=(self.hub is not None),
            overrides={k: v for k, v in (("model", model), ("provider", provider)) if v} or None,
        )
        req_turns = (
            max_turns
            if max_turns is not None
            else (20 if rem_turns is None else min(20, int(rem_turns)))
        )
        eff_turns, eff_cost = budget_mod.per_run_limits(
            rem_cost,
            rem_turns,
            requested_max_turns=req_turns,
            requested_max_cost_usd=max_cost_usd,
            session_cfg=probe_cfg,
        )

        done_ev = threading.Event()
        holder: dict[str, Any] = {}

        def _finish_pipeline(worker_status: str, w_summary: str, w_error: str, w_sid: str) -> None:
            try:
                if budget_run_id:
                    cost_usd, cost_known, turns = (0.0, True, 0)
                    if w_sid:
                        cost_usd, cost_known, turns = budget_mod.session_usage(session.sessions_dir() / w_sid)
                    self.budget.record_outcome(
                        budget_run_id,
                        status=worker_status,
                        cost_usd=cost_usd,
                        cost_known=cost_known,
                        turns=turns,
                        session_id=w_sid,
                        error=w_error,
                    )
                if worker_status != "completed":
                    exp = self._update_fields(
                        exp_id,
                        status="failed",
                        summary=w_summary[:1200],
                        error=(w_error or f"Worker ended with status {worker_status}")[:1200],
                        worktree_path="",
                    )
                    self._cleanup_worktree(repo, str(wt_path), branch)
                    holder["experiment"] = exp
                    self._notify(f"RSI `{exp_id}` failed during implementation: {exp['error']}")
                    return

                self._update_fields(exp_id, status="verifying", summary=w_summary[:1200])
                ver = verify_worktree(
                    wt_path,
                    base_commit,
                    eval_cmd=eval_cmd,
                    allow_protected=allow_protected,
                )
                if not ver["ok"]:
                    exp = self._update_fields(
                        exp_id,
                        status="rejected",
                        candidate_commit=str((ver.get("invariants") or {}).get("candidate_commit") or ""),
                        verification_json=json.dumps(ver, ensure_ascii=False),
                        metrics_after_json=json.dumps(ver.get("metrics_after") or {}),
                        error=str(ver.get("error") or "verification failed")[:1200],
                        worktree_path="",
                    )
                    self._cleanup_worktree(repo, str(wt_path), branch)
                    holder["experiment"] = exp
                    holder["verification"] = ver
                    self._notify(f"RSI `{exp_id}` rejected by gate: {exp['error']}")
                    return

                cand_sha = str(ver["invariants"]["candidate_commit"])
                self._update_fields(
                    exp_id,
                    status="verified",
                    candidate_commit=cand_sha,
                    verification_json=json.dumps(ver, ensure_ascii=False),
                    metrics_after_json=json.dumps(ver.get("metrics_after") or {}),
                    error="",
                )
                holder["verification"] = ver

                if eff_mode == "confirm":
                    diff_stat = _git(
                        wt_path,
                        "diff",
                        "--stat",
                        f"{base_commit}..{cand_sha}",
                        check=False,
                    ).stdout.strip()
                    exp = self._update_fields(exp_id, status="awaiting_confirm")
                    holder["experiment"] = exp
                    self._notify(
                        f"RSI `{exp_id}` verified and awaiting confirmation (`{cand_sha[:8]}`).\n"
                        f"{diff_stat[:500]}\n"
                        f"Approve with `/rsi promote {exp_id}` or discard with `/rsi reject {exp_id}`."
                    )
                    return

                promo = self.promote_experiment(
                    exp_id,
                    no_restart=no_restart,
                    detach=(self.hub is not None and not no_restart),
                )
                holder["promotion"] = promo
                holder["experiment"] = self.get_experiment(exp_id)
            except Exception as exc:  # noqa: BLE001
                holder["experiment"] = self._update_fields(exp_id, status="failed", error=str(exc)[:1200])
            finally:
                done_ev.set()

        if self.hub is not None and hasattr(self.hub, "workers"):
            gateway = getattr(self.hub, "gateway", None)
            o_plat, o_chat = "", ""
            if gateway is not None:
                resolved = gateway.resolve_owner_dm()
                if resolved is not None:
                    o_plat, o_chat = resolved

            def on_finalize(worker_rec: dict[str, Any]) -> None:
                threading.Thread(
                    target=_finish_pipeline,
                    args=(
                        str(worker_rec.get("status") or "failed"),
                        str(worker_rec.get("result_summary") or ""),
                        str(worker_rec.get("error") or ""),
                        str(worker_rec.get("session_id") or ""),
                    ),
                    name=f"freehand-rsi-verify-{exp_id}",
                    daemon=True,
                ).start()

            worker = self.hub.workers.spawn(
                worker_prompt,
                title=f"[RSI {exp_id}] {clean_hyp[:64]}",
                cwd=wt_path,
                origin_platform=o_plat,
                origin_chat_id=o_chat,
                model=model,
                provider=provider,
                max_turns=eff_turns,
                max_cost_usd=eff_cost,
                on_finalize=on_finalize,
            )
            self._update_fields(exp_id, worker_id=str(worker["id"]))
            if wait:
                done_ev.wait(timeout=max(5.0, float(timeout)))
                return {"experiment": self.get_experiment(exp_id), "worker": worker, **holder}
            return {"experiment": self.get_experiment(exp_id), "worker": worker}

        # Standalone headless execution (CLI without running Hub).
        overrides: dict[str, Any] = {"max_turns": eff_turns}
        if model:
            overrides["model"] = model
        if provider:
            overrides["provider"] = provider
        if eff_cost is not None:
            overrides["max_cost_usd"] = eff_cost
        sdir = session.create(wt_path, interactive=False, overrides=overrides, project=True)
        (sdir / "task.md").write_text(session.context_block(wt_path, project=True) + worker_prompt, encoding="utf-8")
        agent = Agent(sdir)
        agent.log_to_stderr = False
        try:
            agent.run()
            run_meta = assistant_home._read_json(sdir / ".state" / "meta.json")
            raw_status = str(run_meta.get("status") or "failed")
            summary = str(run_meta.get("finish_summary") or "")
            w_status = "completed" if raw_status in ("done", "replied") else "failed"
            w_err = "" if w_status == "completed" else (summary or raw_status)
        except Exception as exc:  # noqa: BLE001
            w_status, summary, w_err = "failed", "", str(exc)
        _finish_pipeline(w_status, summary, w_err, sdir.name)
        return {"experiment": self.get_experiment(exp_id), **holder}

    def verify_experiment(
        self,
        exp_id: str,
        *,
        eval_cmd: str = "",
        allow_protected: bool = False,
    ) -> dict[str, Any]:
        exp = self.get_experiment(exp_id)
        wt = Path(exp["worktree_path"]) if exp.get("worktree_path") else None
        if wt is None or not wt.is_dir():
            raise RsiError(f"Experiment {exp['id']} no longer has an active worktree.")
        self._update_fields(exp["id"], status="verifying")
        ver = verify_worktree(
            wt,
            exp["base_commit"],
            exp.get("candidate_commit") or "",
            eval_cmd=eval_cmd,
            allow_protected=allow_protected,
        )
        if ver["ok"]:
            next_status = "awaiting_confirm" if exp["mode"] == "confirm" else "verified"
            updated = self._update_fields(
                exp["id"],
                status=next_status,
                candidate_commit=ver["invariants"]["candidate_commit"],
                verification_json=json.dumps(ver, ensure_ascii=False),
                metrics_after_json=json.dumps(ver.get("metrics_after") or {}),
                error="",
            )
        else:
            updated = self._update_fields(
                exp["id"],
                status="rejected",
                verification_json=json.dumps(ver, ensure_ascii=False),
                metrics_after_json=json.dumps(ver.get("metrics_after") or {}),
                error=str(ver.get("error") or "verification failed")[:1200],
            )
        return {"experiment": updated, "verification": ver}

    def promote_experiment(
        self,
        exp_id: str,
        *,
        no_restart: bool = False,
        health_timeout_s: float = watchdog_mod.DEFAULT_HEALTH_TIMEOUT_S,
        health_cmd: str = "",
        detach: bool | None = None,
    ) -> dict[str, Any]:
        eff_detach = (self.hub is not None and not no_restart) if detach is None else bool(detach)
        exp = self.get_experiment(exp_id)
        if exp["status"] not in ("verified", "awaiting_confirm"):
            raise RsiError(f"Experiment {exp['id']} cannot be promoted from status {exp['status']!r}.")
        repo = Path(exp["repo_path"])
        if watchdog_mod._is_dirty(repo):
            raise RsiError(f"Refusing promotion: repository working tree is dirty ({repo}).")
        cand = exp.get("candidate_commit") or ""
        if not cand:
            raise RsiError(f"Experiment {exp['id']} has no candidate_commit.")
        rollback_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        self._update_fields(exp["id"], status="promoting", rollback_commit=rollback_sha)

        cmd = [
            sys.executable,
            "-m",
            "freehand.assistant.watchdog",
            "promote",
            "--repo",
            str(repo),
            "--candidate",
            cand,
            "--exp-id",
            exp["id"],
            "--rollback-commit",
            rollback_sha,
            "--worktree",
            str(exp.get("worktree_path") or ""),
            "--branch",
            str(exp.get("branch") or ""),
            "--timeout",
            str(float(health_timeout_s)),
        ]
        if no_restart:
            cmd.append("--no-restart")
        if health_cmd:
            cmd += ["--health-cmd", health_cmd]

        if eff_detach:
            log_dir = self.db_path.parent / "logs"
            log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            log_path = log_dir / f"watchdog-{exp['id']}.log"
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as fh:
                proc = osutil.popen_detached(
                    cmd,
                    cwd=str(repo),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=fh,
                    env=_git_env(),
                )
            return {
                "ok": True,
                "status": "promoting",
                "detached": True,
                "pid": proc.pid,
                "exp_id": exp["id"],
                "rollback_commit": rollback_sha,
                "log_path": str(log_path),
            }

        proc = subprocess.run(cmd, cwd=str(repo), env=_git_env(), capture_output=True, text=True, check=False)
        try:
            res = json.loads((proc.stdout or "{}").strip().splitlines()[-1] if proc.stdout.strip().startswith("{")
                             and "\n" not in proc.stdout.strip() else (proc.stdout or "{}"))
        except ValueError:
            res = {
                "ok": proc.returncode == 0,
                "status": "promoted" if proc.returncode == 0 else "failed",
                "error": (proc.stderr or proc.stdout).strip()[:500],
            }
        return res

    def reject_experiment(self, exp_id: str, *, reason: str = "") -> dict[str, Any]:
        exp = self.get_experiment(exp_id)
        if exp["status"] in ("promoted", "rolled_back"):
            raise RsiError(f"Experiment {exp['id']} is already {exp['status']!r}; use veto-code to revert.")
        self._cleanup_worktree(
            Path(exp["repo_path"]),
            str(exp.get("worktree_path") or ""),
            str(exp.get("branch") or ""),
        )
        updated = self._update_fields(
            exp["id"],
            status="rejected",
            worktree_path="",
            error=(reason or "Rejected by owner.")[:1200],
        )
        return {"experiment": updated, "rejected": True}

    def veto_last_code_change(
        self,
        *,
        repo_path: str | Path | None = None,
        dry_run: bool = False,
        no_restart: bool = False,
        health_timeout_s: float = watchdog_mod.DEFAULT_HEALTH_TIMEOUT_S,
        detach: bool | None = None,
    ) -> dict[str, Any]:
        eff_detach = (
            (self.hub is not None and not no_restart and not dry_run)
            if detach is None
            else bool(detach)
        )
        promoted = self.list_experiments(status="promoted", limit=10, order_by="promoted")
        if not promoted:
            return {"ok": False, "error": "No promoted RSI experiment found to revert."}
        target = promoted[0]
        if repo_path is not None:
            resolved = str(resolve_repo_path(repo_path))
            match = next((e for e in promoted if e["repo_path"] == resolved), None)
            if match is None:
                return {"ok": False, "error": f"No promoted RSI experiment found for repo {resolved}."}
            target = match

        repo = Path(target["repo_path"])
        rollback_sha = str(target.get("rollback_commit") or target.get("base_commit") or "")
        expected_sha = str(target.get("candidate_commit") or "")
        if not rollback_sha:
            return {"ok": False, "error": f"Experiment {target['id']} is missing rollback_commit."}
        if watchdog_mod._is_dirty(repo):
            return {"ok": False, "error": f"Refusing veto-code: repository working tree is dirty ({repo})."}
        head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        if expected_sha and head_sha != expected_sha:
            return {
                "ok": False,
                "error": (
                    f"Refusing veto-code: live HEAD ({head_sha[:8]}) no longer matches "
                    f"promoted commit ({expected_sha[:8]})."
                ),
            }
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "exp_id": target["id"],
                "reverted_commit": head_sha,
                "rollback_commit": rollback_sha,
                "repo_path": str(repo),
            }

        cmd = [
            sys.executable,
            "-m",
            "freehand.assistant.watchdog",
            "rollback",
            "--repo",
            str(repo),
            "--commit",
            rollback_sha,
            "--exp-id",
            target["id"],
            "--timeout",
            str(float(health_timeout_s)),
        ]
        if no_restart:
            cmd.append("--no-restart")

        if eff_detach:
            log_dir = self.db_path.parent / "logs"
            log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            log_path = log_dir / f"watchdog-veto-{target['id']}.log"
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as fh:
                proc = osutil.popen_detached(
                    cmd,
                    cwd=str(repo),
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=fh,
                    env=_git_env(),
                )
            return {
                "ok": True,
                "status": "rolling_back",
                "detached": True,
                "pid": proc.pid,
                "exp_id": target["id"],
                "reverted_commit": head_sha,
                "rollback_commit": rollback_sha,
                "log_path": str(log_path),
            }

        proc = subprocess.run(cmd, cwd=str(repo), env=_git_env(), capture_output=True, text=True, check=False)
        try:
            res = json.loads(proc.stdout or "{}")
        except ValueError:
            res = {
                "ok": proc.returncode == 0,
                "status": "rolled_back" if proc.returncode == 0 else "failed",
                "error": (proc.stderr or proc.stdout).strip()[:500],
            }
        return res
