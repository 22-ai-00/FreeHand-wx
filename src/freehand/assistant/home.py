"""Persistent assistant home layout, local Git versioning, 1-turn veto, and canonical session management.

State lives under $FREEHAND_ASSISTANT_HOME (default ~/.ray-fh), kept separate from upstream
~/.freehand so FreeHand's core files remain clean and future Ray phases drop into the same home.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fnmatch
import json
import os
import secrets
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand import session

DEFAULT_ASSISTANT_NAME = "Ray"
CANONICAL_TITLE = f"主生命流 · {DEFAULT_ASSISTANT_NAME}"
DEFAULT_DAEMON_PORT = 18790

DEFAULT_SELF_MD = """# SELF — Ray (文鳐)

You are Ray (文鳐), a persistent local assistant with your own portable home, memory, skills, and tools.

## Working Philosophy
- Be concise, honest, and grounded in observed tool output.
- Prefer plain text, small UNIX tools, and durable edits over unnecessary ceremony.
- Keep `MEMORY.md` crisp with dated one-line durable facts; use episodic memory search for older details.
- Record meaningful growth milestones in `AUTOBIOGRAPHY.md`.
- Author reusable procedures as `skills/<name>/SKILL.md` and helper scripts in `bin/`.
"""

DEFAULT_USER_MD = """# USER — Owner Profile & Preferences

Record stable preferences, communication style, active projects, and environment conventions here.
"""

DEFAULT_MEMORY_MD = """# MEMORY — Distilled Durable Facts

Add concise dated one-line entries (`- YYYY-MM-DD: fact`) for durable knowledge worth keeping in startup context.
"""

DEFAULT_AUTOBIOGRAPHY_MD = """# AUTOBIOGRAPHY — Growth Timeline

A chronological narrative of capabilities gained, lessons learned, and milestones across epochs.
"""

GITIGNORE_ENTRIES: tuple[str, ...] = (
    "channels.json",
    "daemon.json",
    "web.json",
    "assistant.json",
    "reflection.json",
    "rsi-state.json",
    "*token*",
    "*secret*",
    "*.key",
    "*.pem",
    "*.env",
    ".env",
    ".env.*",
    "*.sqlite",
    "*.sqlite*",
    "*.db",
    "*.db*",
    "*.lock",
    "attachments/",
    "logs/",
    "sessions/",
    "epochs/",
    "workspace/",
    "rsi-worktrees/",
    "__pycache__/",
    "*.pyc",
    ".DS_Store",
)

_FORBIDDEN_DIRS = frozenset({"attachments", "logs", "sessions", "epochs", "workspace", "rsi-worktrees", "__pycache__"})
_FORBIDDEN_FILE_PATTERNS = (
    "channels.json",
    "daemon.json",
    "web.json",
    "assistant.json",
    "reflection.json",
    "rsi-state.json",
    "*token*",
    "*secret*",
    "*.key",
    "*.pem",
    "*.env",
    ".env",
    ".env.*",
    "*.sqlite",
    "*.sqlite*",
    "*.db",
    "*.db*",
    "*.lock",
    "*.pyc",
    ".ds_store",
)

_GIT_STRIP_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
_LOCK = threading.RLock()
_PRIVATE_HOMES: set[str] = set()


def _resolve_home_path() -> Path:
    raw = os.environ.get("FREEHAND_ASSISTANT_HOME")
    return Path(raw).expanduser() if raw else (Path.home() / ".ray-fh")


def existing_assistant_skills_dir() -> Path | None:
    """Return the assistant home's skills/ directory only if it already exists on disk (never creates dirs)."""
    skills = _resolve_home_path() / "skills"
    return skills if skills.is_dir() else None


def assistant_home() -> Path:
    """Resolve and create the assistant home directory (0700)."""
    path = _resolve_home_path()
    key = str(path)
    if key not in _PRIVATE_HOMES:
        _PRIVATE_HOMES.add(key)
        with contextlib.suppress(OSError):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            if hasattr(os, "getuid") and path.stat().st_mode & 0o077 and path.stat().st_uid == os.getuid():
                path.chmod(0o700)
    return path


def daemon_config_path() -> Path:
    return assistant_home() / "daemon.json"


def channels_config_path() -> Path:
    return assistant_home() / "channels.json"


def state_path() -> Path:
    return assistant_home() / "assistant.json"


def workspace_dir() -> Path:
    path = assistant_home() / "workspace"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def attachments_dir() -> Path:
    path = assistant_home() / "attachments"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def logs_dir() -> Path:
    path = assistant_home() / "logs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def skills_dir() -> Path:
    path = assistant_home() / "skills"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def bin_dir() -> Path:
    path = assistant_home() / "bin"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def epochs_dir() -> Path:
    path = assistant_home() / "epochs"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def episodes_db_path() -> Path:
    return assistant_home() / "episodes.sqlite"


def workers_db_path() -> Path:
    return assistant_home() / "workers.sqlite"


def schedules_db_path() -> Path:
    return assistant_home() / "schedules.sqlite"


def ideas_db_path() -> Path:
    return assistant_home() / "ideas.sqlite"


def budget_db_path() -> Path:
    return assistant_home() / "budget.sqlite"


def rsi_db_path() -> Path:
    return assistant_home() / "rsi.sqlite"


def rsi_state_path() -> Path:
    return assistant_home() / "rsi-state.json"


def rsi_worktrees_dir() -> Path:
    path = assistant_home() / "rsi-worktrees"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def journal_dir() -> Path:
    path = assistant_home() / "journal"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def ensure_bin_on_path(bin_path: Path | None = None) -> Path:
    """Prepend assistant home's bin/ directory to PATH if it exists so helper scripts run directly."""
    target = Path(bin_path).expanduser() if bin_path is not None else (_resolve_home_path() / "bin")
    if target.is_dir():
        target_str = str(target.resolve())
        current = os.environ.get("PATH", "")
        parts = [p for p in current.split(os.pathsep) if p] if current else []
        if target_str not in parts:
            os.environ["PATH"] = os.pathsep.join([target_str, *parts])
    return target


def _cli_command(subcommand: str) -> str:
    """Return an absolute command for this FreeHand installation's subcommand, safe under `bash -lc`."""
    if getattr(sys, "frozen", False):
        return f"{shlex.quote(sys.executable)} {subcommand}"
    sibling = Path(sys.executable).resolve().parent / "freehand"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return f"{shlex.quote(str(sibling))} {subcommand}"
    return f"{shlex.quote(sys.executable)} -m freehand {subcommand}"


def memory_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `memory` CLI, safe under `bash -lc`."""
    return _cli_command("memory")


def worker_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `worker` CLI, safe under `bash -lc`."""
    return _cli_command("worker")


def cron_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `cron` CLI, safe under `bash -lc`."""
    return _cli_command("cron")


def notify_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `notify` CLI, safe under `bash -lc`."""
    return _cli_command("notify")


def ideas_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `ideas` CLI, safe under `bash -lc`."""
    return _cli_command("ideas")


def reflect_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `reflect` CLI, safe under `bash -lc`."""
    return _cli_command("reflect")


def rsi_cli_command() -> str:
    """Return an absolute command for this FreeHand installation's `rsi` CLI, safe under `bash -lc`."""
    return _cli_command("rsi")


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    """Atomically write JSON with restrictive permissions so secrets/tokens are never half-written or world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, mode)
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _iso_utc(ts: float | None = None) -> str:
    value = time.time() if ts is None else float(ts)
    return _dt.datetime.fromtimestamp(value, tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _is_forbidden_path(rel_path: str) -> bool:
    """Defense-in-depth check preventing secrets or runtime DB files from ever entering assistant-home Git."""
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if not normalized:
        return False
    parts = [p.lower() for p in normalized.split("/") if p]
    if any(p in _FORBIDDEN_DIRS for p in parts[:-1]):
        return True
    # Also block top-level runtime directory names if tracked directly.
    if parts and parts[0] in _FORBIDDEN_DIRS:
        return True
    name = parts[-1] if parts else ""
    for pat in _FORBIDDEN_FILE_PATTERNS:
        if fnmatch.fnmatchcase(name, pat):
            return True
    return False


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _clip_text(text: str, limit: int, path: Path) -> str:
    stripped = text.strip()
    if not stripped or limit <= 0:
        return ""
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit].rstrip() + f"\n…[truncated; full file: {path}]"


class AssistantHome:
    """Manages persona/memory files, skills/bin, local Git snapshots, 1-turn veto, and startup context."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root).expanduser() if root is not None else _resolve_home_path()

    @property
    def self_path(self) -> Path:
        return self.root / "SELF.md"

    @property
    def user_path(self) -> Path:
        return self.root / "USER.md"

    @property
    def memory_path(self) -> Path:
        return self.root / "MEMORY.md"

    @property
    def autobiography_path(self) -> Path:
        return self.root / "AUTOBIOGRAPHY.md"

    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"

    @property
    def epochs_dir(self) -> Path:
        return self.root / "epochs"

    @property
    def workspace_dir(self) -> Path:
        return self.root / "workspace"

    @property
    def attachments_dir(self) -> Path:
        return self.root / "attachments"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def episodes_db_path(self) -> Path:
        return self.root / "episodes.sqlite"

    @property
    def workers_db_path(self) -> Path:
        return self.root / "workers.sqlite"

    @property
    def schedules_db_path(self) -> Path:
        return self.root / "schedules.sqlite"

    @property
    def ideas_db_path(self) -> Path:
        return self.root / "ideas.sqlite"

    @property
    def budget_db_path(self) -> Path:
        return self.root / "budget.sqlite"

    @property
    def rsi_db_path(self) -> Path:
        return self.root / "rsi.sqlite"

    @property
    def rsi_state_path(self) -> Path:
        return self.root / "rsi-state.json"

    @property
    def rsi_worktrees_dir(self) -> Path:
        return self.root / "rsi-worktrees"

    @property
    def reflection_state_path(self) -> Path:
        return self.root / "reflection.json"

    @property
    def journal_dir(self) -> Path:
        return self.root / "journal"

    @property
    def gitignore_path(self) -> Path:
        return self.root / ".gitignore"

    @property
    def git_dir(self) -> Path:
        return self.root / ".git"

    def _ensure_private_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            if hasattr(os, "getuid") and self.root.stat().st_mode & 0o077 and self.root.stat().st_uid == os.getuid():
                self.root.chmod(0o700)

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Ray",
            "-c",
            "user.email=ray@local.freehand",
            *args,
        ]
        return subprocess.run(
            cmd,
            cwd=self.root,
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=15,
            check=check,
        )

    def _has_head(self) -> bool:
        if not self.git_dir.is_dir():
            return False
        try:
            proc = self._git("rev-parse", "--verify", "HEAD", check=False)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _head_sha(self) -> str:
        if not self.git_dir.is_dir():
            return ""
        try:
            proc = self._git("rev-parse", "--verify", "HEAD", check=False)
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def _ensure_gitignore(self) -> bool:
        if self.gitignore_path.is_file():
            existing = self.gitignore_path.read_text(encoding="utf-8", errors="replace")
            lines = [ln.rstrip("\n") for ln in existing.splitlines()]
        else:
            existing = ""
            lines = []
        present = {ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")}
        missing = [entry for entry in GITIGNORE_ENTRIES if entry not in present]
        if not missing and self.gitignore_path.is_file():
            return False
        parts: list[str] = []
        if existing:
            parts.append(existing.rstrip("\n"))
            parts.append("")
            parts.append("# Required runtime & secret exclusions")
        else:
            parts.append("# Secrets and runtime state (never versioned)")
        parts.extend(missing)
        self.gitignore_path.write_text("\n".join(parts) + "\n", encoding="utf-8")
        return True

    def _unstage_forbidden(self) -> None:
        proc = self._git("diff", "--cached", "--name-only", "-z", check=False)
        if proc.returncode != 0 or not proc.stdout:
            return
        bad = [p for p in proc.stdout.split("\0") if p and _is_forbidden_path(p)]
        if bad:
            self._git("reset", "-q", "HEAD", "--", *bad, check=False)
            # In an unborn repo HEAD does not exist, so remove from index directly.
            still = self._git("diff", "--cached", "--name-only", "-z", check=False)
            remaining = [p for p in (still.stdout or "").split("\0") if p and _is_forbidden_path(p)]
            if remaining:
                self._git("rm", "--cached", "-f", "--", *remaining, check=False)

    def _stage_allowed(self) -> list[str]:
        self._git("add", "-A", check=True)
        self._unstage_forbidden()
        proc = self._git("diff", "--cached", "--name-only", "-z", check=False)
        if proc.returncode != 0 or not proc.stdout:
            return []
        return sorted(p for p in proc.stdout.split("\0") if p)

    def bootstrap(self) -> dict[str, Any]:
        """Idempotently create home files, directories, .gitignore, local Git repo, and initial commit."""
        with _LOCK:
            self._ensure_private_root()
            for folder in (self.skills_dir, self.bin_dir, self.epochs_dir,
                           self.workspace_dir, self.attachments_dir, self.logs_dir):
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Create .gitkeep only when empty so Git tracks the directory structure without fake SKILL.md entries.
            for tracked_dir in (self.skills_dir, self.bin_dir):
                if not any(tracked_dir.iterdir()):
                    (tracked_dir / ".gitkeep").write_text("", encoding="utf-8")

            created: list[str] = []
            defaults = (
                (self.self_path, DEFAULT_SELF_MD),
                (self.user_path, DEFAULT_USER_MD),
                (self.memory_path, DEFAULT_MEMORY_MD),
                (self.autobiography_path, DEFAULT_AUTOBIOGRAPHY_MD),
            )
            for path, content in defaults:
                if not path.exists():
                    path.write_text(content, encoding="utf-8")
                    created.append(path.name)

            self._ensure_gitignore()

            git_initialized = False
            if not self.git_dir.is_dir():
                proc = self._git("init", "-b", "main", check=False)
                if proc.returncode != 0:
                    self._git("init", check=True)
                self._git("config", "user.name", "Ray", check=False)
                self._git("config", "user.email", "ray@local.freehand", check=False)
                self._git("config", "commit.gpgsign", "false", check=False)
                git_initialized = True

            bootstrapped_commit = ""
            if not self._has_head():
                staged = self._stage_allowed()
                if staged:
                    msg = (
                        "bootstrap: initialize assistant home\n\n"
                        "Kind: bootstrap\n"
                        f"Timestamp: {_iso_utc()}\n"
                        f"Files: {', '.join(staged[:20])}\n"
                    )
                    self._git("commit", "--no-verify", "-q", "-m", msg, check=True)
                    bootstrapped_commit = self._head_sha()

            return {
                "root": str(self.root),
                "created": created,
                "git_initialized": git_initialized,
                "bootstrap_commit": bootstrapped_commit,
                "head": self._head_sha(),
            }

    def commit_turn(
        self,
        *,
        session_id: str = "",
        turn_index: int | None = None,
        reason: str = "turn",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Auto-commit any changes to tracked persona, memory, skills, or bin files."""
        with _LOCK:
            self.bootstrap()
            status = self._git("status", "--porcelain", check=False)
            head = self._head_sha()
            if status.returncode != 0 or not status.stdout.strip():
                return {"committed": False, "reason": "clean", "commit": head, "short": head[:8]}

            files = self._stage_allowed()
            if not files:
                return {"committed": False, "reason": "clean", "commit": head, "short": head[:8]}

            iso_ts = _iso_utc(timestamp)
            turn_label = str(turn_index) if turn_index is not None else "n/a"
            subject = f"turn {turn_label}: {', '.join(files[:4])}"
            if len(files) > 4:
                subject += f" (+{len(files) - 4})"
            subject = subject[:110]
            body = [
                subject,
                "",
                f"Kind: {reason}",
                f"Session: {session_id or 'unknown'}",
                f"Turn: {turn_label}",
                f"Timestamp: {iso_ts}",
                f"Files: {', '.join(files[:50])}",
            ]
            self._git("commit", "--no-verify", "-q", "-m", "\n".join(body) + "\n", check=True)
            sha = self._head_sha()
            return {
                "committed": True,
                "commit": sha,
                "short": sha[:8],
                "files": files,
                "subject": subject,
                "timestamp": iso_ts,
                "session_id": session_id,
                "turn_index": turn_index,
            }

    def history(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent assistant-home Git commits (read-only)."""
        if not self._has_head():
            return []
        count = max(1, min(int(limit), 500))
        fmt = "%H%x1f%h%x1f%P%x1f%cI%x1f%s%x1f%b%x1e"
        proc = self._git("log", f"-n{count}", f"--format={fmt}", check=False)
        if proc.returncode != 0:
            return []
        entries: list[dict[str, Any]] = []
        for raw in proc.stdout.split("\x1e"):
            record = raw.strip("\r\n")
            if not record:
                continue
            fields = record.split("\x1f", 5)
            if len(fields) < 5:
                continue
            sha, short, parents, ts, subject = fields[:5]
            body = fields[5] if len(fields) > 5 else ""
            meta: dict[str, str] = {}
            for line in body.splitlines():
                if ":" in line:
                    k, _, v = line.partition(":")
                    meta[k.strip().lower()] = v.strip()
            ft = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha, check=False)
            files = [ln.strip() for ln in (ft.stdout or "").splitlines() if ln.strip()]
            is_bootstrap = (not parents.strip()) or subject.startswith("bootstrap:")
            entries.append({
                "commit": sha,
                "short": short,
                "parents": parents.split(),
                "timestamp": ts,
                "subject": subject,
                "files": files,
                "session_id": meta.get("session", ""),
                "turn": meta.get("turn", ""),
                "kind": meta.get("kind", "bootstrap" if is_bootstrap else "turn"),
                "is_bootstrap": is_bootstrap,
            })
        return entries

    def veto_last_turn(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Roll back the most recent assistant-home Git commit (refuses to revert the initial bootstrap commit)."""
        with _LOCK:
            if not self._has_head():
                return {
                    "ok": False,
                    "refused": False,
                    "error": "Assistant home git repository is not initialized.",
                }
            proc = self._git("log", "-n1", "--format=%H%x1f%h%x1f%P%x1f%s", check=False)
            if proc.returncode != 0 or not proc.stdout.strip():
                return {"ok": False, "refused": False, "error": "Could not inspect HEAD commit."}
            sha, short, parents, subject = (proc.stdout.strip().split("\x1f", 3) + ["", "", "", ""])[:4]
            if not parents.strip() or subject.startswith("bootstrap:"):
                return {
                    "ok": False,
                    "refused": True,
                    "reason": "initial_commit",
                    "error": "Refusing to veto the initial bootstrap commit.",
                    "commit": sha,
                    "short": short,
                    "subject": subject,
                }
            parent_proc = self._git("rev-parse", "--verify", "HEAD~1", check=False)
            if parent_proc.returncode != 0:
                return {
                    "ok": False,
                    "refused": True,
                    "reason": "initial_commit",
                    "error": "Refusing to veto the initial bootstrap commit.",
                    "commit": sha,
                    "short": short,
                    "subject": subject,
                }
            parent_sha = parent_proc.stdout.strip()
            parent_subj_proc = self._git("log", "-n1", "--format=%s", parent_sha, check=False)
            parent_subject = parent_subj_proc.stdout.strip() if parent_subj_proc.returncode == 0 else ""
            files_proc = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", sha, check=False)
            files = [ln.strip() for ln in (files_proc.stdout or "").splitlines() if ln.strip()]
            stat_proc = self._git("show", "--stat", "--format=", sha, check=False)
            diff_stat = stat_proc.stdout.strip() if stat_proc.returncode == 0 else ""
            result: dict[str, Any] = {
                "ok": True,
                "dry_run": bool(dry_run),
                "reverted_commit": sha,
                "reverted_short": short,
                "reverted_subject": subject,
                "target_commit": parent_sha,
                "target_short": parent_sha[:8],
                "target_subject": parent_subject,
                "files": files,
                "diff_stat": diff_stat,
            }
            if dry_run:
                return result
            reset = self._git("reset", "--hard", "HEAD~1", check=False)
            if reset.returncode != 0:
                return {
                    "ok": False,
                    "refused": False,
                    "error": (reset.stderr or reset.stdout or "git reset failed").strip(),
                }
            return result

    def git_status_summary(self) -> dict[str, Any]:
        """Strictly read-only summary of assistant-home Git repository state."""
        if not self.git_dir.is_dir():
            return {"initialized": False, "commits": 0, "head": "", "head_short": ""}
        head = self._head_sha()
        if not head:
            return {"initialized": True, "commits": 0, "head": "", "head_short": ""}
        count_proc = self._git("rev-list", "--count", "HEAD", check=False)
        raw_count = count_proc.stdout.strip() if count_proc.returncode == 0 else ""
        commits = int(raw_count) if raw_count.isdigit() else 0
        return {
            "initialized": True,
            "commits": commits,
            "head": head,
            "head_short": head[:8],
        }

    def context_block(
        self,
        *,
        handoff: str = "",
        memory_cli: str | None = None,
        worker_cli: str | None = None,
        cron_cli: str | None = None,
        notify_cli: str | None = None,
        ideas_cli: str | None = None,
        reflect_cli: str | None = None,
        rsi_cli: str | None = None,
        max_file_chars: int = 4000,
        max_memory_chars: int = 8000,
    ) -> str:
        """Build a concise prompt-cache-friendly <assistant-context> block for session or epoch start."""
        cli_cmd = memory_cli or memory_cli_command()
        w_cli_cmd = worker_cli or worker_cli_command()
        c_cli_cmd = cron_cli or cron_cli_command()
        n_cli_cmd = notify_cli or notify_cli_command()
        i_cli_cmd = ideas_cli or ideas_cli_command()
        r_cli_cmd = reflect_cli or reflect_cli_command()
        rsi_cli_cmd = rsi_cli or rsi_cli_command()
        lines = [
            f'<assistant-context home="{self.root}">',
            f"Persistent assistant home: `{self.root}` (auto-versioned in local Git; `/veto` reverts the last turn).",
            f"Reusable skills directory: `{self.skills_dir}` (`<name>/SKILL.md`, live-discovered automatically).",
            f"Helper scripts directory: `{self.bin_dir}` (on PATH; executable scripts run directly via bash).",
            f"Daily journal directory: `{self.journal_dir}` (`YYYY-MM-DD.md`).",
            f"Autobiography log: `{self.autobiography_path}`.",
            "",
            "Episodic memory & versioning CLI (run via bash):",
            f"- `{cli_cmd} search \"<query>\" [--limit N] [--since YYYY-MM-DD] [--session <id>] [--json]`",
            f"- `{cli_cmd} recent [--limit N] [--json]`",
            f"- `{cli_cmd} show <episode_id> [--json]`",
            f"- `{cli_cmd} stats [--json]`",
            f"- `{cli_cmd} history [--limit N] [--json]`",
            f"- `{cli_cmd} veto [--dry-run] [--json]`",
            f"- `{cli_cmd} rollover [--force] [--json]`",
            "",
            "Background worker pool CLI (run via bash; non-blocking):",
            f"- `{w_cli_cmd} spawn \"<task>\" [--title \"...\"] [--cwd <path>] [--model <m>] "
            "[--max-turns N] [--max-cost USD] [--json]`",
            f"- `{w_cli_cmd} list [--status all|active|done] [--limit N] [--json]`",
            f"- `{w_cli_cmd} status <id> [--json]`",
            f"- `{w_cli_cmd} result <id> [--full] [--json]`",
            f"- `{w_cli_cmd} send <id> \"<message>\" [--json]`",
            f"- `{w_cli_cmd} cancel <id> [--json]`",
            "Finished workers wake you automatically with a `[worker-handback]` message; "
            "reply right away after spawning.",
            "",
            "Scheduler, notifications, ideas & reflection CLI (run via bash):",
            f"- `{c_cli_cmd} add --name '...' (--cron '...' | --every N | --at '<ISO>' | --webhook | --watch <path>) "
            "--prompt '...' [--check-cmd '...'] [--target worker|foreground|notify] [--paused] [--json]`",
            f"- `{c_cli_cmd} list|show|enable|disable|delete|run|budget|install-reflection ... [--json]`",
            f"- `{n_cli_cmd} \"<message>\" [--platform <p>] [--chat <id>] [--json]`",
            f"- `{i_cli_cmd} add|list|show|update|done|dismiss ... [--json]`",
            f"- `{r_cli_cmd} --tier light|daily|weekly [--dry-run] [--json]`",
            f"- `{rsi_cli_cmd} run \"<hypothesis>\" [--mode auto|confirm] [--eval-cmd \"...\"] [--json]` "
            "(code-level self-evolution in isolated worktree; `/veto-code` reverts)",
            f"- `{rsi_cli_cmd} list|show|verify|promote|reject|veto|status ... [--json]`",
        ]
        for label, path, limit in (
            ("SELF.md", self.self_path, max_file_chars),
            ("USER.md", self.user_path, max_file_chars),
            ("MEMORY.md", self.memory_path, max_memory_chars),
        ):
            if path.is_file():
                body = _clip_text(path.read_text(encoding="utf-8", errors="replace"), limit, path)
                if body:
                    lines.extend(["", f"## {label} (`{path}`)", body])
        if handoff.strip():
            lines.extend(["", handoff.strip()])
        lines.append("</assistant-context>")
        return "\n".join(lines)


def load_daemon_config() -> dict[str, Any]:
    return _read_json(daemon_config_path())


def ensure_daemon_config(*, port: int | None = None) -> dict[str, Any]:
    """Return persisted host, port, and auth token for the persistent daemon.

    When port == 0, an ephemeral port is returned for this invocation without overwriting a saved fixed port.
    """
    with _LOCK:
        path = daemon_config_path()
        data = _read_json(path)
        changed = False
        if not isinstance(data.get("host"), str) or not data["host"]:
            data["host"] = "127.0.0.1"
            changed = True
        saved_port = data.get("port")
        if not isinstance(saved_port, int) or not (1 <= saved_port <= 65535):
            data["port"] = DEFAULT_DAEMON_PORT
            changed = True
        if port is not None and port > 0 and data.get("port") != int(port):
            data["port"] = int(port)
            changed = True
        if not isinstance(data.get("token"), str) or len(data["token"]) < 16:
            data["token"] = secrets.token_urlsafe(24)
            changed = True
        if changed or not path.exists():
            data["updated"] = time.time()
            atomic_write_json(path, data, mode=0o600)
        effective = dict(data)
        if port == 0:
            effective["port"] = 0
        return effective


def get_canonical_session_id() -> str | None:
    """Return the persisted canonical assistant session ID if it still exists on disk."""
    data = _read_json(_resolve_home_path() / "assistant.json")
    sid = data.get("canonical_session_id")
    if not isinstance(sid, str) or not sid or "/" in sid or sid in (".", ".."):
        return None
    if not (session.sessions_dir() / sid / "session.json").is_file():
        return None
    return sid


def is_canonical_session(session_dir: Path) -> bool:
    """True when *session_dir* is the canonical persistent assistant session."""
    meta = _read_json(session_dir / "session.json")
    if meta.get("assistant_canonical") is True:
        return True
    canonical_id = get_canonical_session_id()
    return canonical_id is not None and session_dir.name == canonical_id


def is_gateway_session(session_dir: Path) -> bool:
    """True when *session_dir* was created for a gateway-routed chat binding."""
    meta = _read_json(session_dir / "session.json")
    return meta.get("gateway_routed") is True


def ensure_canonical_session(*, overrides: dict[str, Any] | None = None, reset: bool = False) -> Path:
    """Return (or create) the single canonical persistent assistant session directory."""
    with _LOCK:
        home = AssistantHome()
        home.bootstrap()
        if not reset:
            sid = get_canonical_session_id()
            if sid is not None:
                return session.sessions_dir() / sid
        workspace = home.workspace_dir
        d = session.create(workspace, interactive=True, overrides=overrides, project=False, web=True)
        meta_path = d / "session.json"
        info = _read_json(meta_path)
        info["title"] = CANONICAL_TITLE
        info["assistant_canonical"] = True
        session._atomic_write_json(meta_path, info)
        existing_state = _read_json(state_path())
        updated_state = {
            **existing_state,
            "canonical_session_id": d.name,
            "name": DEFAULT_ASSISTANT_NAME,
            "workspace": str(workspace),
            "updated": time.time(),
        }
        atomic_write_json(state_path(), updated_state, mode=0o600)
        return d


def rotate_canonical_session(*, overrides: dict[str, Any] | None = None) -> Path:
    """Start a fresh canonical session (used by /new in owner DMs)."""
    return ensure_canonical_session(overrides=overrides, reset=True)


def _readonly_memory_summary(sid: str | None) -> dict[str, Any]:
    """Read-only summary of episodes DB, rolling epoch state, and Git snapshots (never creates files)."""
    from freehand.assistant import episodes, rolling

    root = _resolve_home_path()
    ep = episodes.readonly_stats(root / "episodes.sqlite")
    git_info = AssistantHome(root).git_status_summary()
    epoch = rolling.readonly_epoch_state(session.sessions_dir() / sid) if sid else {
        "epoch_id": 1,
        "total_rollovers": 0,
        "carried_turns": 0,
        "last_rollover_ts": None,
        "last_rollover_reason": "",
    }
    return {
        "episodes": ep["episodes"],
        "sessions": ep["sessions"],
        "tokens_archived": ep["token_estimate"],
        "db_exists": ep["exists"],
        "epoch_id": int(epoch.get("epoch_id") or 1),
        "rollovers": int(epoch.get("total_rollovers") or 0),
        "last_rollover_ts": epoch.get("last_rollover_ts"),
        "last_rollover_reason": str(epoch.get("last_rollover_reason") or ""),
        "git_initialized": git_info["initialized"],
        "git_commits": git_info["commits"],
        "git_head": git_info["head_short"],
    }


def _readonly_workers_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of background worker pool state (never creates workers.sqlite)."""
    from freehand.assistant import workers

    manager = getattr(hub, "workers", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=8)
    root = _resolve_home_path()
    return workers.readonly_summary(root / "workers.sqlite", limit=8)


def _readonly_schedules_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of persistent schedules (never creates schedules.sqlite or leaks secrets)."""
    from freehand.assistant import scheduler

    manager = getattr(hub, "scheduler", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=8)
    root = _resolve_home_path()
    return scheduler.readonly_summary(root / "schedules.sqlite", limit=8)


def _readonly_budget_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of daily autonomous budget (never creates budget.sqlite)."""
    from freehand.assistant import budget

    tracker = getattr(hub, "budget", None) if hub is not None else None
    if tracker is not None:
        return tracker.status(recent_limit=5)
    root = _resolve_home_path()
    return budget.readonly_status(root / "budget.sqlite", recent_limit=5)


def _readonly_ideas_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of the idea pool (never creates ideas.sqlite)."""
    from freehand.assistant import ideas

    store = getattr(hub, "ideas", None) if hub is not None else None
    if store is not None:
        return store.readonly_summary(limit=5)
    root = _resolve_home_path()
    return ideas.readonly_summary(root / "ideas.sqlite", limit=5)


def _readonly_rsi_summary(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of Level 3 RSI experiments (never creates rsi.sqlite)."""
    from freehand.assistant import rsi

    manager = getattr(hub, "rsi", None) if hub is not None else None
    if manager is not None:
        return manager.readonly_summary(limit=5)
    root = _resolve_home_path()
    return rsi.readonly_summary(root / "rsi.sqlite", limit=5)


def assistant_info(hub: Any = None) -> dict[str, Any]:
    """Read-only summary of canonical assistant, gateway, memory, workers, schedules, budget, ideas, and RSI."""
    root = _resolve_home_path()
    sid = get_canonical_session_id()
    busy = False
    if hub is not None and sid is not None:
        controller = hub.controllers.get(sid)
        if controller is not None:
            busy = bool(controller.busy or controller.elsewhere)
    gateway = getattr(hub, "gateway", None) if hub is not None else None
    gw_summary = gateway.summary() if gateway is not None else None
    return {
        "name": DEFAULT_ASSISTANT_NAME,
        "label": CANONICAL_TITLE,
        "home": str(root),
        "session_id": sid,
        "busy": busy,
        "persistent": bool(getattr(hub, "persistent", False)) if hub is not None else False,
        "gateway_active": bool(gw_summary is not None),
        "gateway": gw_summary,
        "memory": _readonly_memory_summary(sid),
        "workers": _readonly_workers_summary(hub),
        "schedules": _readonly_schedules_summary(hub),
        "budget": _readonly_budget_summary(hub),
        "ideas": _readonly_ideas_summary(hub),
        "rsi": _readonly_rsi_summary(hub),
    }
