"""Portable assistant-home export/import, integrity doctor, and provenance skill/topic sharing.

Pure stdlib, zero new SQLite databases. Exports SQLite DBs via online `VACUUM INTO`, verifies SHA-256
manifests before restoring, strictly excludes secrets/credentials/runtime locks, and Git-commits imports
so `/veto` reverts cleanly.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from freehand import __version__, session
from freehand.assistant import home as assistant_home

HOME_BUNDLE_FORMAT = "freehand-home-bundle/v1"
TEACH_BUNDLE_FORMAT = "freehand-teach-bundle/v1"
MANIFEST_NAME = "manifest.json"
TEACH_MANIFEST_NAME = "teach-manifest.json"

CORE_MARKDOWN_FILES: tuple[str, ...] = (
    "SELF.md",
    "USER.md",
    "MEMORY.md",
    "AUTOBIOGRAPHY.md",
    "MAP.md",
)
TRACKED_DIRS: tuple[str, ...] = ("topics", "journal", "epochs", "skills", "bin")
KNOWN_DBS: tuple[str, ...] = (
    "episodes.sqlite",
    "workers.sqlite",
    "schedules.sqlite",
    "budget.sqlite",
    "ideas.sqlite",
    "rsi.sqlite",
)
SECRET_CONFIG_FILES: tuple[str, ...] = ("channels.json", "providers.json", "daemon.json", "secrets.env")

_EXCLUDED_DIRS = frozenset({
    ".git",
    "attachments",
    "logs",
    "sessions",
    "workspace",
    "rsi-worktrees",
    "__pycache__",
})
_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    "channels.json",
    "providers.json",
    "daemon.json",
    "web.json",
    "hub.json",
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
    "*.wal",
    "*.shm",
    "*-wal",
    "*-shm",
    "*.lock",
    ".*.tmp",
    "auth.json",
    "*credential*",
    "id_rsa*",
    "*.pyc",
    ".ds_store",
)
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class PortableError(ValueError):
    """Raised when a portable home or teach bundle operation fails validation."""


def _iso_now() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_tar_dest(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".tar.gz") or name.endswith(".tgz")


def _normalize_rel(rel: str) -> str:
    cleaned = rel.replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned or _WIN_DRIVE_RE.match(cleaned):
        raise PortableError(f"Unsafe relative path in bundle: {rel!r}")
    parts = cleaned.split("/")
    if any(p in ("", ".", "..") or _WIN_DRIVE_RE.match(p) for p in parts):
        raise PortableError(f"Unsafe relative path segment in bundle: {rel!r}")
    return "/".join(parts)


def _resolve_contained_path(base_dir: Path, rel: str, *, must_exist: bool = False) -> Path:
    norm = _normalize_rel(rel)
    root = base_dir.resolve()
    cur = base_dir
    for part in norm.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise PortableError(f"Refusing symlink path in bundle: {rel!r}")
    resolved = cur.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise PortableError(f"Path escapes target directory: {rel!r}")
    if must_exist and not cur.is_file():
        raise PortableError(f"Bundle file missing: {rel}")
    return cur


def _scrub_exported_schedules_db(db_path: Path) -> None:
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=10.0)) as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(schedules)").fetchall()}
        if "webhook_token" in cols:
            with conn:
                conn.execute("UPDATE schedules SET webhook_token = '' WHERE webhook_token != ''")
            conn.execute("VACUUM")


def _is_excluded_portable_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm:
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    if any(p in _EXCLUDED_DIRS for p in parts):
        return True
    name = parts[-1]
    return any(fnmatch.fnmatchcase(name, pat) for pat in _EXCLUDED_FILE_PATTERNS)


def _vacuum_backup_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dst.exists():
        dst.unlink()
    uri = f"{src.resolve().as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
            escaped = str(dst).replace("'", "''")
            conn.execute(f"VACUUM INTO '{escaped}'")
    except sqlite3.Error:
        if dst.exists():
            dst.unlink()
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as src_conn:
            with contextlib.closing(sqlite3.connect(str(dst))) as dst_conn:
                src_conn.backup(dst_conn)
    with contextlib.suppress(OSError):
        os.chmod(dst, 0o600)


def _write_dir_to_targz(src_dir: Path, dest_tar: Path) -> None:
    dest_tar.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fh-bundle-", suffix=".tar.gz", dir=str(dest_tar.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, "w:gz") as tf:
            for item in sorted(src_dir.rglob("*")):
                if not item.is_file():
                    continue
                rel = item.relative_to(src_dir).as_posix()
                tf.add(item, arcname=rel, recursive=False)
        os.replace(tmp_path, dest_tar)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _extract_bundle_to_temp(src: Path, tmp_dir: Path) -> Path:
    if not src.exists():
        raise PortableError(f"Bundle path does not exist: {src}")
    if src.is_dir():
        return src
    if not _is_tar_dest(src):
        raise PortableError(f"Unsupported bundle format (expected directory or .tar.gz): {src}")
    try:
        with tarfile.open(src, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isreg() and not member.isdir():
                    raise PortableError(f"Refusing non-regular tar entry: {member.name!r}")
                if member.isdir():
                    dir_name = member.name.rstrip("/")
                    if dir_name and dir_name != ".":
                        _normalize_rel(dir_name)
                    continue
                rel = _normalize_rel(member.name)
                target = _resolve_contained_path(tmp_dir, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise PortableError(f"Could not read archive entry: {member.name!r}")
                target.write_bytes(extracted.read())
                with contextlib.suppress(OSError):
                    os.chmod(target, 0o700 if (member.mode & 0o111) else 0o600)
    except tarfile.TarError as exc:
        raise PortableError(f"Invalid .tar.gz bundle: {exc}") from None
    return tmp_dir


def _resolve_home_root(home_root: Path | None) -> Path:
    return Path(home_root).expanduser() if home_root is not None else assistant_home._resolve_home_path()


def _copy_export_tree(root: Path, stage: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []

    def _add_file(src: Path, rel: str, kind: str) -> None:
        if _is_excluded_portable_path(rel):
            return
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        mode = stat.S_IMODE(src.stat().st_mode)
        records.append({
            "path": rel,
            "size": dst.stat().st_size,
            "sha256": _sha256_file(dst),
            "mode": oct(mode),
            "kind": kind,
        })

    for fname in CORE_MARKDOWN_FILES:
        src = root / fname
        if src.is_file() and not src.is_symlink():
            _add_file(src, fname, "markdown")

    for dname in TRACKED_DIRS:
        base = root / dname
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if item.is_symlink() or not item.is_file():
                continue
            rel = item.relative_to(root).as_posix()
            if _is_excluded_portable_path(rel):
                continue
            _add_file(item, rel, dname)

    for db_name in KNOWN_DBS:
        db_src = root / db_name
        if not db_src.is_file() or db_src.is_symlink():
            continue
        db_dst = stage / db_name
        _vacuum_backup_sqlite(db_src, db_dst)
        if db_name == "schedules.sqlite":
            _scrub_exported_schedules_db(db_dst)
        records.append({
            "path": db_name,
            "size": db_dst.stat().st_size,
            "sha256": _sha256_file(db_dst),
            "mode": oct(0o600),
            "kind": "sqlite",
        })

    return records


def export_home(dest: Path | str, *, home_root: Path | None = None) -> dict[str, Any]:
    """Export assistant home knowledge, skills, bin, and hot SQLite backups without any secrets."""
    root = _resolve_home_root(home_root)
    if not root.is_dir():
        raise PortableError(f"Assistant home does not exist: {root}")
    dest_path = Path(dest).expanduser()
    is_tar = _is_tar_dest(dest_path)

    with tempfile.TemporaryDirectory(prefix="fh-export-") as tmpdir:
        stage = Path(tmpdir) if is_tar else dest_path
        if not is_tar:
            if stage.exists() and any(stage.iterdir()):
                raise PortableError(f"Export destination directory is not empty: {stage}")
            stage.mkdir(parents=True, exist_ok=True, mode=0o700)
        files = _copy_export_tree(root, stage)
        manifest = {
            "format": HOME_BUNDLE_FORMAT,
            "exported_at": _iso_now(),
            "freehand_version": __version__,
            "file_count": len(files),
            "files": files,
        }
        (stage / MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if is_tar:
            _write_dir_to_targz(stage, dest_path)

    return {
        "ok": True,
        "format": HOME_BUNDLE_FORMAT,
        "dest": str(dest_path),
        "file_count": len(files),
        "databases": [f["path"] for f in files if f["kind"] == "sqlite"],
        "exported_at": manifest["exported_at"],
    }


def _missing_credentials_checklist(root: Path) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if not (root / "providers.json").is_file():
        items.append({
            "item": "providers.json",
            "status": "missing",
            "action": "Configure a model or local subscription via `freehand provider add ... --use`.",
        })
    if not (root / "channels.json").is_file():
        items.append({
            "item": "channels.json",
            "status": "missing",
            "action": "Re-link messaging channels via `freehand gateway add-channel ... --reload`.",
        })
    return items


def import_home(src: Path | str, *, home_root: Path | None = None, force: bool = False) -> dict[str, Any]:
    """Verify SHA-256 manifest, restore an exported home bundle, ensure Git validity, and list missing creds."""
    root = _resolve_home_root(home_root)
    src_path = Path(src).expanduser()

    with tempfile.TemporaryDirectory(prefix="fh-import-") as tmpdir:
        bundle_dir = _extract_bundle_to_temp(src_path, Path(tmpdir))
        manifest_path = bundle_dir / MANIFEST_NAME
        if not manifest_path.is_file():
            raise PortableError(f"Missing {MANIFEST_NAME} in bundle: {src_path}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PortableError(f"Invalid {MANIFEST_NAME}: {exc}") from None
        if not isinstance(manifest, dict) or manifest.get("format") != HOME_BUNDLE_FORMAT:
            raise PortableError(f"Unsupported bundle format: {manifest.get('format')!r}")
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise PortableError("Manifest `files` must be a list.")

        # Validate every entry and checksum BEFORE touching target home.
        verified: list[tuple[Path, str, int, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise PortableError("Invalid manifest file entry.")
            rel = _normalize_rel(str(entry.get("path") or ""))
            if _is_excluded_portable_path(rel):
                raise PortableError(f"Refusing excluded/secret file inside bundle: {rel}")
            expected_sha = str(entry.get("sha256") or "").lower()
            src_file = _resolve_contained_path(bundle_dir, rel, must_exist=True)
            actual_sha = _sha256_file(src_file)
            if actual_sha != expected_sha:
                raise PortableError(f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}")
            try:
                mode = int(str(entry.get("mode") or "0o600"), 8)
            except ValueError:
                mode = 0o600
            verified.append((src_file, rel, mode, str(entry.get("kind") or "")))

        if root.exists() and any(root.iterdir()) and not force:
            raise PortableError(f"Target assistant home is not empty: {root} (pass --force to overwrite).")

        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        restored: list[str] = []
        for src_file, rel, mode, kind in verified:
            dst = _resolve_contained_path(root, rel)
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if kind == "sqlite":
                for suffix in ("-wal", "-shm"):
                    sidecar = root / f"{rel}{suffix}"
                    if sidecar.exists():
                        sidecar.unlink()
            shutil.copy2(src_file, dst)
            if kind == "sqlite":
                target_mode = 0o600
            elif kind == "bin" or (mode & 0o111):
                target_mode = 0o700
            else:
                target_mode = 0o600
            with contextlib.suppress(OSError):
                os.chmod(dst, target_mode)
            restored.append(rel)

    home = assistant_home.AssistantHome(root)
    home.bootstrap()
    git_res = home.commit_turn(reason="home-import")
    return {
        "ok": True,
        "home": str(root),
        "restored_count": len(restored),
        "restored": restored,
        "git_head": git_res.get("commit") or home._head_sha(),
        "missing_credentials": _missing_credentials_checklist(root),
    }


def _check_sqlite_integrity(db_path: Path) -> tuple[bool, str]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            msg = str(row[0] if row else "unknown")
            return msg.lower() == "ok", msg
    except sqlite3.Error as exc:
        return False, str(exc)


def doctor_home(*, home_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only health check of assistant home files, Git repo, SQLite DBs, and secret perms."""
    root = _resolve_home_root(home_root)
    exists = root.is_dir()
    issues: list[str] = []

    markdown: dict[str, bool] = {}
    for fname in CORE_MARKDOWN_FILES:
        ok = (root / fname).is_file()
        markdown[fname] = ok
        if exists and not ok:
            issues.append(f"Missing core file: {fname}")

    git_info = assistant_home.AssistantHome(root).git_status_summary() if exists else {
        "initialized": False,
        "commits": 0,
        "head": "",
        "head_short": "",
    }
    if exists and not git_info["initialized"]:
        issues.append("Assistant home Git repository is not initialized.")

    databases: dict[str, dict[str, Any]] = {}
    for db_name in KNOWN_DBS:
        db_path = root / db_name
        if not db_path.is_file():
            continue
        ok, msg = _check_sqlite_integrity(db_path)
        databases[db_name] = {"ok": ok, "integrity": msg, "size": db_path.stat().st_size}
        if not ok:
            issues.append(f"SQLite integrity check failed for {db_name}: {msg}")

    config_perms: dict[str, dict[str, Any]] = {}
    for cname in SECRET_CONFIG_FILES:
        cpath = root / cname
        if not cpath.is_file():
            continue
        if sys.platform == "win32":
            config_perms[cname] = {"mode": "ntfs_user_profile", "ntfs_user_profile": True, "secure_0600": True}
            continue
        mode = stat.S_IMODE(cpath.stat().st_mode)
        secure = (mode & 0o077) == 0
        config_perms[cname] = {"mode": oct(mode), "secure_0600": secure}
        if not secure:
            issues.append(f"{cname} has loose permissions {oct(mode)} (expected 0o600).")

    missing_creds = _missing_credentials_checklist(root) if exists else []
    return {
        "ok": exists and not issues,
        "exists": exists,
        "home": str(root),
        "markdown": markdown,
        "git": git_info,
        "databases": databases,
        "config_perms": config_perms,
        "missing_credentials": missing_creds,
        "issues": issues,
    }


def _validate_slug(name: str) -> str:
    cleaned = str(name or "").strip()
    if cleaned.endswith(".md"):
        cleaned = cleaned[:-3]
    if not _SAFE_SLUG_RE.fullmatch(cleaned):
        raise PortableError(f"Invalid skill/topic name: {name!r}")
    return cleaned


def teach_export(
    dest: Path | str,
    *,
    skills: list[str] | None = None,
    topics: list[str] | None = None,
    home_root: Path | None = None,
    source: str = "",
) -> dict[str, Any]:
    """Export selected skills and topics with SHA-256 checksums and provenance metadata."""
    root = _resolve_home_root(home_root)
    if not root.is_dir():
        raise PortableError(f"Assistant home does not exist: {root}")
    skill_list = [_validate_slug(s) for s in (skills or []) if str(s).strip()]
    topic_list = [_validate_slug(t) for t in (topics or []) if str(t).strip()]
    if not skill_list and not topic_list:
        raise PortableError("Specify at least one --skills or --topics entry to export.")

    dest_path = Path(dest).expanduser()
    is_tar = _is_tar_dest(dest_path)
    exported_at = _iso_now()
    src_label = str(source or root.name or "local").strip()

    with tempfile.TemporaryDirectory(prefix="fh-teach-exp-") as tmpdir:
        stage = Path(tmpdir) if is_tar else dest_path
        if not is_tar:
            if stage.exists() and any(stage.iterdir()):
                raise PortableError(f"Export destination directory is not empty: {stage}")
            stage.mkdir(parents=True, exist_ok=True, mode=0o700)

        files: list[dict[str, Any]] = []
        for sname in skill_list:
            sdir = root / "skills" / sname
            if not sdir.is_dir() or not (sdir / "SKILL.md").is_file():
                raise PortableError(f"Skill not found (missing SKILL.md): {sname}")
            for item in sorted(sdir.rglob("*")):
                if item.is_symlink() or not item.is_file():
                    continue
                if item.name == ".provenance.json" or item.name.endswith(".pyc"):
                    continue
                rel = f"skills/{sname}/{item.relative_to(sdir).as_posix()}"
                if _is_excluded_portable_path(rel):
                    continue
                dst = stage / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dst)
                files.append({
                    "path": rel,
                    "kind": "skill",
                    "item": sname,
                    "size": dst.stat().st_size,
                    "sha256": _sha256_file(dst),
                })

        for tname in topic_list:
            tpath = root / "topics" / f"{tname}.md"
            if not tpath.is_file():
                raise PortableError(f"Topic not found: {tname}.md")
            rel = f"topics/{tname}.md"
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tpath, dst)
            files.append({
                "path": rel,
                "kind": "topic",
                "item": tname,
                "size": dst.stat().st_size,
                "sha256": _sha256_file(dst),
            })

        manifest = {
            "format": TEACH_BUNDLE_FORMAT,
            "source": src_label,
            "exported_at": exported_at,
            "freehand_version": __version__,
            "skills": skill_list,
            "topics": topic_list,
            "files": files,
        }
        (stage / TEACH_MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if is_tar:
            _write_dir_to_targz(stage, dest_path)

    return {
        "ok": True,
        "format": TEACH_BUNDLE_FORMAT,
        "dest": str(dest_path),
        "source": src_label,
        "skills": skill_list,
        "topics": topic_list,
        "file_count": len(files),
        "exported_at": exported_at,
    }


def _validate_skill_dir(skill_dir: Path, name: str) -> None:
    if skill_dir.is_symlink():
        raise PortableError(f"Skill {name!r} directory cannot be a symlink.")
    for entry in sorted(skill_dir.rglob("*")):
        if entry.is_symlink():
            raise PortableError(f"Skill {name!r} contains disallowed symlink: {entry.name}")
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise PortableError(f"Skill {name!r} is missing SKILL.md.")
    try:
        raw = skill_md.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise PortableError(f"Skill {name!r} SKILL.md is not valid UTF-8: {exc}") from None
    meta = session.front_matter(raw)
    if not meta.get("name") or not meta.get("description"):
        raise PortableError(f"Skill {name!r} SKILL.md requires `name` and `description` frontmatter.")
    for py_file in sorted(skill_dir.rglob("*.py")):
        try:
            src = py_file.read_text(encoding="utf-8")
            compile(src, str(py_file.name), "exec")
        except (UnicodeDecodeError, SyntaxError) as exc:
            raise PortableError(f"Skill {name!r} Python syntax error in {py_file.name}: {exc}") from None


def teach_import(
    src: Path | str,
    *,
    apply: bool = False,
    home_root: Path | None = None,
) -> dict[str, Any]:
    """Validate and optionally import a teach bundle with conflict guards, provenance, and Git snapshot."""
    root = _resolve_home_root(home_root)
    src_path = Path(src).expanduser()

    with tempfile.TemporaryDirectory(prefix="fh-teach-imp-") as tmpdir:
        bundle_dir = _extract_bundle_to_temp(src_path, Path(tmpdir))
        manifest_path = bundle_dir / TEACH_MANIFEST_NAME
        if not manifest_path.is_file():
            raise PortableError(f"Missing {TEACH_MANIFEST_NAME} in bundle: {src_path}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PortableError(f"Invalid {TEACH_MANIFEST_NAME}: {exc}") from None
        if not isinstance(manifest, dict) or manifest.get("format") != TEACH_BUNDLE_FORMAT:
            raise PortableError(f"Unsupported teach bundle format: {manifest.get('format')!r}")

        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise PortableError("Teach manifest `files` must be a list.")

        by_skill: dict[str, list[tuple[Path, str, str]]] = {}
        by_topic: dict[str, tuple[Path, str, str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise PortableError("Invalid teach manifest file entry.")
            rel = _normalize_rel(str(entry.get("path") or ""))
            if _is_excluded_portable_path(rel):
                raise PortableError(f"Refusing excluded/secret file inside bundle: {rel}")
            kind = str(entry.get("kind") or "")
            item = _validate_slug(str(entry.get("item") or ""))
            if kind == "skill" and not rel.startswith(f"skills/{item}/"):
                raise PortableError(f"Skill entry path escapes skills/{item}/: {rel}")
            if kind == "topic" and rel != f"topics/{item}.md":
                raise PortableError(f"Topic entry path mismatch for {item!r}: {rel}")
            expected_sha = str(entry.get("sha256") or "").lower()
            src_file = _resolve_contained_path(bundle_dir, rel, must_exist=True)
            actual_sha = _sha256_file(src_file)
            if actual_sha != expected_sha:
                raise PortableError(f"SHA-256 mismatch for {rel}.")
            if kind == "skill":
                by_skill.setdefault(item, []).append((src_file, rel, actual_sha))
            elif kind == "topic":
                by_topic[item] = (src_file, rel, actual_sha)
            else:
                raise PortableError(f"Unknown teach entry kind: {kind!r}")

        for sname in sorted(by_skill):
            _validate_skill_dir(bundle_dir / "skills" / sname, sname)
        for tname, (tfile, _rel, _sha) in sorted(by_topic.items()):
            try:
                content = tfile.read_text(encoding="utf-8").strip()
            except UnicodeDecodeError as exc:
                raise PortableError(f"Topic {tname!r} is not valid UTF-8: {exc}") from None
            if not content:
                raise PortableError(f"Topic {tname!r} is empty.")

        conflicts: list[str] = []
        ready_skills: list[str] = []
        ready_topics: list[str] = []
        for sname in sorted(by_skill):
            if (root / "skills" / sname).exists():
                conflicts.append(f"skills/{sname}")
            else:
                ready_skills.append(sname)
        for tname in sorted(by_topic):
            if (root / "topics" / f"{tname}.md").exists():
                conflicts.append(f"topics/{tname}.md")
            else:
                ready_topics.append(tname)

        result: dict[str, Any] = {
            "ok": True,
            "applied": bool(apply),
            "source": str(manifest.get("source") or ""),
            "exported_at": str(manifest.get("exported_at") or ""),
            "ready_skills": ready_skills,
            "ready_topics": ready_topics,
            "conflicts": conflicts,
            "imported_skills": [],
            "imported_topics": [],
            "git_commit": "",
        }
        if not apply or (not ready_skills and not ready_topics):
            return result

        home = assistant_home.AssistantHome(root)
        home.bootstrap()
        imported_at = _iso_now()
        prov_meta = {
            "source": result["source"],
            "exported_at": result["exported_at"],
            "imported_at": imported_at,
        }
        for sname in ready_skills:
            target_dir = root / "skills" / sname
            file_hashes: dict[str, str] = {}
            for src_file, rel, digest in by_skill[sname]:
                sub_rel = rel.split("/", 2)[2]
                dst = _resolve_contained_path(root, f"skills/{sname}/{sub_rel}")
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                shutil.copy2(src_file, dst)
                file_hashes[sub_rel] = digest
            (target_dir / ".provenance.json").write_text(
                json.dumps({**prov_meta, "files": file_hashes}, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            result["imported_skills"].append(sname)

        for tname in ready_topics:
            src_file, _rel, digest = by_topic[tname]
            body = src_file.read_text(encoding="utf-8")
            header = (
                f"<!-- provenance: source={result['source']} "
                f"exported_at={result['exported_at']} sha256={digest[:16]} -->\n"
            )
            dst = _resolve_contained_path(root, f"topics/{tname}.md")
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            dst.write_text(header + body, encoding="utf-8")
            result["imported_topics"].append(tname)

        commit_res = home.commit_turn(reason="teach-import")
        result["git_commit"] = str(commit_res.get("commit") or "")
        return result


__all__ = [
    "HOME_BUNDLE_FORMAT",
    "TEACH_BUNDLE_FORMAT",
    "PortableError",
    "doctor_home",
    "export_home",
    "import_home",
    "teach_export",
    "teach_import",
]
