"""`freehand web`: the sessions of this machine in a browser window, and what the desktop app shows.

A small HTTP server on the loopback interface, standard library only. It serves the page in web/ and a JSON API over
the same sessions the terminal interface uses (control.py runs them), with one stream of events per session
(server-sent events).

Whoever can call this API can run commands as you, so three things keep it to the person who started it:
- it listens on 127.0.0.1 only;
- every request needs the token made at startup. The address `freehand web` opens carries it once; the page keeps
  it in this origin's storage and sends it with each request. URLs the browser loads itself (images, PDFs,
  EventSource, downloads and the UI bootstrap) use short-lived, path-scoped tickets instead of the token;
- the Host header must be this server's own, so a foreign name that was pointed at 127.0.0.1 (DNS rebinding) is
  refused, and a request that changes something must come from this server's own page (Origin).
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import csv
import io
import hmac
import json
import math
import os
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from freehand import (RAY_VERSION, __version__, attachments, connections, export, mcp, modelicons, session, ui,
                      usercommands, workbench)
from freehand.control import IMAGES_MAX, ControlError, Controller, history
from freehand.html_preview import HTML_FILES, HTMLPreviews
from freehand.runtime import auth, osutil, providers
from freehand.runtime.agent import plan_signs

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
# every file of the page, by the address it is asked for at, read once: the page a server hands out is the one it
# was started with, so an update on disk does not pair a new page with the old API until the server restarts
STATIC = {"/" + ("" if p.name == "index.html" else p.name): (p.read_bytes(), TYPES[p.suffix])
          for p in sorted(WEB.iterdir()) if p.suffix in TYPES}
def themed(page: bytes) -> bytes:
    """The page with the chosen theme already on it: the opening animation and the first paint come before the
    script that asks for the settings, and would otherwise be in the system's colours."""
    try:
        theme = session.load_settings().get("web_theme") or "dark"
    except Exception:  # noqa: BLE001 - keep the default when settings cannot be read
        theme = "dark"
    if theme not in ("light", "dark"):
        return page
    return page.replace(b'<html lang="en">', b'<html lang="en" data-theme="' + theme.encode() + b'">', 1)


PING_S = 15.0                  # a comment line this often keeps an idle event stream open through proxies and sleeps
TICKET_TTL_S = 1800.0          # a short-lived, path-scoped ticket for URLs that cannot carry an Authorization header
TICKET_ROUTES = frozenset({"images", "queued-images", "file", "pdf", "events"})
BODY_MAX = 64_000_000          # a message may carry a few images
WEBHOOK_BODY_MAX = 1_000_000
WEBHOOK_READ_TIMEOUT_S = 10.0
WEBHOOK_WAIT_TIMEOUT_MAX_S = 120.0
IMAGE_MAX = attachments.OUTPUT_MAX       # prepared attachments and local file previews
FILES_MAX = 20000              # files looked through for an @ mention
# what the page may change in config.json, and the values each takes (None: back to the default)
MAX_LISTED = 60                                   # projects in the sidebar, and sessions sent for each, at first
PICTURE = re.compile(r"\d{4}\.(png|jpg|gif|webp)")    # an image kept with a session (export.store_image)
# the page's own slash commands: a command file or skill of the same name does not take their place
PAGE_COMMANDS = ("new", "model", "effort", "diff", "undo", "rewind", "context", "rename", "export", "copy", "mcp",
                 "skills", "login", "settings", "help", "pin", "archive", "add-dir", "remove-dir")
SETTINGS = {"show_thinking": (None, "titles", "full", "off"), "web_theme": (None, "system", "light", "dark"),
            "notify": (None, "bell", "system", "off"), "progress_updates": (None, False, True),
            "next_question": (None, False, True)}
KEYS = {name: (f"{spec['label']} API key", spec["provider"], spec["api_key_env"])
        for name, spec in session.SERVICES.items() if spec.get("api_key_env")}


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error", **extra: Any) -> None:
        super().__init__(message)
        self.status, self.payload = status, {"error": message, "code": code, **extra}


# A reply may point at a document, not launch a program. Unknown types can still be revealed or downloaded.
PREVIEW_FILES = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic"}
OPEN_FILES = PREVIEW_FILES | {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".rtf", ".docx", ".xlsx", ".pptx",
                              ".odt", ".ods", ".odp", ".svg"}
EDITOR_FILES = {".txt", ".md", ".markdown", ".json", ".jsonl", ".log", ".csv", ".tsv", ".yaml", ".yml", ".toml",
                ".ini", ".cfg", ".xml", ".svg", ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
                ".py", ".pyi", ".rb", ".go", ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".swift", ".kt",
                ".sh", ".bash", ".zsh", ".sql", ".r", ".vue", ".svelte"} | HTML_FILES
DOWNLOAD_MAX = 100_000_000
TEXT_PREVIEW_MAX = 2_000_000


def linked_file(c: Controller, raw: str) -> Path:
    """Use the session's actual cwd (also for No project), never the server's launch directory.

    Resolve symlinks before checking the same roots and registered Git worktrees used for reply images.
    A link in a reply is not permission to read or open unrelated files elsewhere on the machine.
    """
    if not isinstance(raw, str) or not raw or any(ord(ch) < 32 for ch in raw):
        raise ApiError(400, "That is not a local file path.")
    if raw.lower().startswith("file:"):
        try:
            url = urllib.parse.urlsplit(raw)
        except ValueError:
            raise ApiError(400, "That is not a local file path.") from None
        if url.netloc not in ("", "localhost") or not url.path.startswith("/"):
            raise ApiError(400, "That is not a local file path.")
        raw = url.path
        if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", raw):
            raw = raw[1:]
    elif (re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw)
          and not (os.name == "nt" and re.match(r"^[a-zA-Z]:[/\\]", raw))):
        raise ApiError(400, "That is not a local file path.")
    raw = urllib.parse.unquote(raw)
    if raw.startswith(("//", "\\")) or any(ord(ch) < 32 for ch in raw):
        raise ApiError(400, "That is not a local file path.")
    workdir = Path(c.agent.cfg.get("workdir") or c.cwd).expanduser().resolve()
    roots = {workdir, c.dir.resolve(), Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    try:
        path = Path(raw).expanduser()
        path = (path if path.is_absolute() else workdir / path).resolve()
        if (not any(path == r or r in path.parents for r in roots)
                and not workbench.in_related_worktree(workdir, path)):
            raise ApiError(404, "This file is outside the session's working directory, its Git worktrees, "
                           "and the session or temporary directories.")
        if not path.is_file():
            raise ApiError(404, "This file no longer exists, or is not a regular file.")
        return path
    except (OSError, ValueError, RuntimeError):
        raise ApiError(404, "This file could not be found or read.") from None


def linked_file_info(path: Path) -> dict[str, Any]:
    # The executable bit is not meaningful on Windows; the extension allowlist still applies there.
    can_open = path.suffix.lower() in OPEN_FILES and (os.name == "nt" or not os.access(path, os.X_OK))
    return {"path": str(path), "name": path.name, "can_open": can_open,
            "can_browse": path.suffix.lower() in HTML_FILES,
            "can_edit": path.suffix.lower() in EDITOR_FILES or path.name in ("Makefile", "Dockerfile"),
            "can_preview": can_open and sys.platform == "darwin" and path.suffix.lower() in PREVIEW_FILES,
            "reveal_label": "Show in Finder" if sys.platform == "darwin" else "Show in folder"}


def file_preview(path: Path) -> dict[str, Any]:
    """Only data; executable documents are served separately by HTMLPreviews."""
    info = linked_file_info(path)
    image = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
    if path.suffix.lower() in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip"}:
        raise ApiError(415, "This document type has no inline preview. "
                       "Download it or open it with an app instead.", file=info)
    if path.suffix.lower() == ".pdf":
        if path.stat().st_size > 30_000_000:
            raise ApiError(413, "PDF preview is limited to 30 MB. Use Download or Open in app.", file=info)
        with path.open("rb") as stream:
            if not stream.read(5).startswith(b"%PDF-"):
                raise ApiError(415, "This file does not look like a PDF.", file=info)
        return {**info, "kind": "pdf", "size": path.stat().st_size}
    limit = IMAGE_MAX if image else TEXT_PREVIEW_MAX
    try:
        size = path.stat().st_size
        if size > limit:
            raise ApiError(413, f"This file is too large to preview (limit {limit // 1_000_000} MB). "
                           "Download it or open it with an app instead.", file=info)
        if image:
            return {**info, "kind": "image", "size": size}
        with path.open("rb") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise ApiError(413, "This file grew beyond the preview limit. Download it instead.", file=info)
        text = data.decode("utf-8-sig")
        if any(ord(c) < 32 and c not in "\n\r\t\f" for c in text):
            raise ValueError
    except (UnicodeError, ValueError):
        raise ApiError(415, "This is a binary file or not UTF-8 text. "
                       "Download it or open it with an app instead.", file=info) from None
    except OSError:
        raise ApiError(404, "This file could not be found or read.") from None
    if path.suffix.lower() in (".csv", ".tsv"):
        try:
            reader = csv.reader(io.StringIO(text), delimiter="\t" if path.suffix.lower() == ".tsv" else ",")
            rows = []
            for row in reader:
                rows.append(row[:100])
                if len(rows) > 1000:
                    break
        except csv.Error:
            raise ApiError(415, "The CSV could not be parsed.", file=info) from None
        return {**info, "kind": "csv", "size": len(data), "rows": rows[:1000], "cut": len(rows) > 1000}
    return {**info, "kind": "html" if info["can_browse"] else "text", "size": len(data), "text": text}


def linked_file_action(path: Path, action: str, *, browser_url: str = "", editor: str = "code") -> None:
    info = linked_file_info(path)
    if action not in ("open", "reveal", "preview", "browser", "editor"):
        raise ApiError(400, "Unknown file action.")
    if action == "open" and not info["can_open"]:
        raise ApiError(415, "This type of file is not opened automatically. Use Show in folder or Download instead.")
    if action == "preview" and not info["can_preview"]:
        raise ApiError(415, "Preview is available for PDFs and images on macOS.")
    if action == "browser" and (not info["can_browse"] or not browser_url):
        raise ApiError(415, "Open in browser is available for HTML pages.")
    if action == "editor" and (not info["can_edit"] or editor not in ("code", "cursor", "windsurf", "zed")):
        raise ApiError(415, "Choose a supported editor and a text or code file.")
    target = browser_url if action == "browser" else str(path)
    if action == "editor":
        apps = {"code": "Visual Studio Code", "cursor": "Cursor", "windsurf": "Windsurf", "zed": "Zed"}
        # GUI installations on macOS need not install the optional shell command.
        args = ["/usr/bin/open", "-a", apps[editor], str(path)] if sys.platform == "darwin" else [editor, str(path)]
        if sys.platform == "win32":
            try:
                args = workbench.windows_editor_command(editor, path)
            except workbench.WorkbenchError as exc:
                raise ApiError(exc.status, str(exc)) from None
    elif sys.platform == "darwin":
        args = ["/usr/bin/open", *({"reveal": ["-R"], "preview": ["-a", "Preview"]}.get(action, [])), target]
    elif sys.platform == "win32":
        # One argument, as Explorer reads it: after "/select, " with a space it opens the Documents folder instead.
        args = f'explorer.exe /select,"{path}"'
    else:
        args = ["xdg-open", str(path.parent) if action == "reveal" else target]
    try:
        if sys.platform == "win32" and action in ("open", "browser"):
            os.startfile(target)
            return
        # Paths are absolute, separate argv entries: spaces, quotes and shell syntax are just filename characters.
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10)
        # Explorer hands the request to the running shell and exits with 1 whether or not the window opened.
        if result.returncode and not (sys.platform == "win32" and action == "reveal"):
            raise ApiError(409, "The system could not open this file. Check that a suitable application is installed.")
    except (OSError, subprocess.TimeoutExpired):
        raise ApiError(409, "The system could not open this file. Use Download or Copy path instead.") from None


class Hub:
    """What one server process holds: the token, the folder it was started in, and the sessions it has open."""

    def __init__(self, cwd: Path, *, token: str | None = None, persistent: bool = False) -> None:
        self.cwd = cwd.resolve()
        self.token = token or secrets.token_urlsafe(24)
        self.bridge_token = secrets.token_urlsafe(32)
        self.tickets: dict[str, tuple[str, float]] = {}
        self.controllers: dict[str, Controller] = {}
        self.lock = threading.Lock()
        self._signin_lock = threading.Lock()
        self.signin: dict[str, Any] = {}             # the ChatGPT sign-in under way, if any: its address, how it ended
        self.build = ""                              # set by a background server (daemon.py), for its client
        self.url = ""
        self.persistent = bool(persistent)
        self.gateway: Any = None
        from freehand.assistant.budget import BudgetTracker
        from freehand.assistant.ideas import IdeaStore
        from freehand.assistant.providers import FallbackState, ProviderStore
        from freehand.assistant.rsi import RsiManager
        from freehand.assistant.scheduler import SchedulerManager
        from freehand.assistant.workers import WorkerManager
        self.budget = BudgetTracker()
        self.ideas = IdeaStore()
        self.providers = ProviderStore()
        self.fallback_state = FallbackState()
        self.workers = WorkerManager(self)
        self.scheduler = SchedulerManager(self, budget=self.budget)
        self.rsi = RsiManager(self, budget=self.budget)
        self.active = time.time()                    # the last request: a background server ends once idle
        self.workbench = workbench.Workbench(self)
        self.html_previews = HTMLPreviews()
        self.on_shutdown: Any = None                 # a background server: how /api/shutdown stops it

    def ensure_assistant_session(self, *, reset: bool = False) -> Controller:
        """Open (or rotate) the single canonical persistent assistant session hosted on this Hub."""
        from freehand.assistant import home as assistant_home
        from freehand.assistant import providers as asst_providers

        overrides = None
        if self.url:
            ov = asst_providers.active_profile_overrides(
                bridge_url=f"{self.url}/api/bridge/v1",
                bridge_token=self.bridge_token,
            )
            if ov.get("profile_auth") == "subscription_bridge":
                overrides = ov
        d = assistant_home.ensure_canonical_session(overrides=overrides, reset=reset)
        return self.controller(d.name)

    def assistant_summary(self) -> dict[str, Any]:
        from freehand.assistant import home as assistant_home
        return assistant_home.assistant_info(self)

    def issue_ticket(self, scope: str, held: str = "") -> str:
        """A value for one GET scope, so an image/PDF/EventSource URL does not have to carry the session token.

        *held* is the ticket the page already has for this scope. While it is still good it is given more time
        rather than replaced, so the URLs the page built with it (an image not loaded yet, the event stream when it
        reconnects) stay good for as long as the page is open, and run out once it stops asking."""
        with self.lock:
            now = time.time()
            self.tickets = {value: item for value, item in self.tickets.items() if item[1] > now}
            ticket = held if held and self.tickets.get(held, ("", 0.0))[0] == scope else secrets.token_urlsafe(24)
            self.tickets[ticket] = (scope, now + TICKET_TTL_S)
        return ticket

    def ticket_allows(self, ticket: str, path: str) -> bool:
        with self.lock:
            item = self.tickets.get(ticket)
            if not item or item[1] <= time.time():
                self.tickets.pop(ticket, None)
                return False
            scope = item[0]
        if scope == "/api/workbench/bootstrap.js":
            return path == scope
        if scope.startswith("/api/sessions/") and scope.endswith("/") and path.startswith(scope):
            # A ticket that ends up in a copied image URL must not read the whole session.
            return path[len(scope):].split("/", 1)[0] in TICKET_ROUTES
        return False

    def busy(self) -> bool:
        with self.lock:
            controllers_busy = any(c.busy for c in self.controllers.values())
        return controllers_busy or self.workers.has_active()

    def idle_for(self) -> float:
        """How long nothing has run and no page has been open (0 while either)."""
        with self.lock:
            watched = any(c.listeners for c in self.controllers.values())
        if self.busy() or watched or self.workbench.terminals_running():
            self.active = time.time()
            return 0.0
        return time.time() - self.active

    def folder(self, raw: Any) -> Path:
        path = Path(str(raw)).expanduser() if raw else self.cwd
        if not path.exists():
            raise ApiError(400, f"{path} does not exist.")
        if not path.is_dir():
            raise ApiError(400, f"{path} is not a folder.")
        return path.resolve()

    def location(self, data: dict[str, Any]) -> Path | None:
        """An explicit No project selection is different from omitting cwd (the server's launch folder)."""
        if data.get("no_project") in (True, "1") or ("project" in data and data["project"] is None):
            return None
        return self.folder(data.get("cwd"))

    def _bridge_info(self) -> tuple[str, str]:
        return (f"{self.url}/api/bridge/v1", self.bridge_token) if self.url else ("", "")

    def file_search_location(self, data: dict[str, Any]) -> tuple[Path | None, Path | None]:
        """A worktree searches its own files but shares the extra folders selected for its project."""
        sid = data.get("session")
        if sid:
            c = self.controller(str(sid))
            project = session.project_path(session.info(c.dir))
            return c.cwd, Path(project) if project else None
        cwd = self.location(data)
        return cwd, cwd

    def controller(self, sid: str) -> Controller:
        with self.lock:
            if sid not in self.controllers:
                d = session.sessions_dir() / sid
                if "/" in sid or sid in (".", "..") or not (d / "session.json").is_file():
                    raise ApiError(404, "No such session.")
                info = session.info(d)
                self.controllers[sid] = Controller(
                    d,
                    Path(info.get("cwd") or self.cwd),
                    user_input=not bool(info.get("assistant_worker")),
                    fallback_state=self.fallback_state,
                    provider_store=self.providers,
                    bridge_info_fn=self._bridge_info,
                )
            return self.controllers[sid]

    def listed_sessions(self) -> list[dict[str, Any]]:
        found = session.all_sessions()
        known = {s["id"] for s in found}
        with self.lock:                     # a first message being set up (snapshot, files) is not on disk yet
            starting = [c for c in self.controllers.values() if c.busy and c.dir.name not in known]
        for c in starting:
            s = session.info(c.dir)
            if s:
                found.append({**s, "asked": c.asked_at or s["asked"]})
        found.sort(key=lambda s: s["asked"], reverse=True)
        return found

    def projects(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = (),
                 found: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """The sidebar's projects, each a folder with its sessions: every folder an interactive session was started
        in and every folder added by hand, less the ones taken off the list. *cwd*, the folder being looked at, is
        always there. Folders with sessions come first, the one written to last at the top (a session that is working
        does not move it), then folders without a session yet. The first *limit* projects are listed, each with its
        first MAX_LISTED sessions, or all of them for a folder in *every* (the page asked for them); pinned sessions
        come first in their project, and archived ones are left out (search finds them)."""
        saved = session.load_settings().get("web_projects") or {}
        rows: dict[str, list[dict[str, Any]]] = {}
        found = self.listed_sessions() if found is None else found
        archived: dict[str, int] = {}
        for s in found:
            folder = session.project_path(s)
            if s.get("interactive") and folder:          # a worktree's conversations are listed under its project
                if s.get("archived"):
                    archived[folder] = archived.get(folder, 0) + 1
                    rows.setdefault(folder, [])
                    continue
                rows.setdefault(folder, []).append(self.row(s))
        for listed in rows.values():
            listed.sort(key=lambda r: not r["pinned"])         # stable: pinned first, each part newest first
        fresh = [p for p in dict.fromkeys(([str(cwd)] if cwd else []) + list(reversed(saved.get("added") or [])))
                 if p not in rows and Path(p).is_dir()]
        hidden = set(saved.get("hidden") or []) - {str(cwd)}
        every = set(every)
        shown = [p for p in list(rows) + fresh if p not in hidden]
        # two folders of one name (~/a/proj, ~/b/proj) read as two "proj": the one above tells them apart
        names = [Path(p).name or p for p in shown]
        twice = {n for n in names if names.count(n) > 1}
        return [{"path": p, "name": f"{Path(p).parent.name}/{n}" if n in twice and Path(p).parent.name else n,
                 "missing": not Path(p).is_dir(),
                 "sessions": rows.get(p, []) if p in every else rows.get(p, [])[:MAX_LISTED],
                 "count": len(rows.get(p, [])), "archived": archived.get(p, 0)}
                for p, n in list(zip(shown, names))[:max(limit, 1)]]

    def row(self, s: dict[str, Any]) -> dict[str, Any]:
        """A session as the sidebar lists it."""
        c = self.controllers.get(s["id"])
        folder = session.project_path(s)
        return {"id": s["id"], "title": s.get("title") or "", "updated": s["updated"], "asked": s["asked"],
                "project": Path(folder).name if folder else "No project",
                "branch": (s.get("worktree") or {}).get("branch") or "",
                "calls": s.get("turns", 0), "busy": bool(c and (c.busy or c.elsewhere)),
                "question_count": sum(len(q["questions"]) for q in c.questions.snapshot()) if c else 0,
                "pinned": bool(s.get("pinned")), "archived": bool(s.get("archived"))}

    def flag(self, sid: str, name: str, on: bool) -> None:
        """Pin a session to the top of its project, or archive it out of the list (search still finds it). Kept in
        its session.json, as its title is."""
        c = self.controller(sid)
        path = c.dir / "session.json"
        data = json.loads(osutil.read_text(path))
        if on:
            data[name] = True
        else:
            data.pop(name, None)
        if name == "archived" and on:
            data.pop("pinned", None)                         # an archived session is out of the list, pins too
        session._atomic_write_json(path, data)
        c.emit({"type": "flags", "state": c.state()})       # the other tabs

    def search(self, q: str, limit: int = 40) -> list[dict[str, Any]]:
        """The sessions whose name, project or conversation (the person's messages and the replies) has *q* in it,
        newest first, with the line it is in: the sidebar's search, which otherwise only sees the names it lists.
        Archived sessions are found too, and say so."""
        needle = q.strip().lower()
        if not needle:
            return []
        hits: list[dict[str, Any]] = []
        for s in session.all_sessions():
            if not (s.get("interactive") and s.get("cwd")):
                continue
            title = s.get("title") or ""
            line = ""
            project = self.row(s)["project"]
            if needle not in title.lower() and needle not in project.lower():
                d = session.sessions_dir() / s["id"]
                try:
                    raw = (d / "log" / "journal.jsonl").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if needle not in raw.lower():                   # most sessions are passed over without parsing
                    continue
                said = (e.get("text") or "" for e in export.timeline(d) if e["kind"] in ("user", "assistant"))
                line = next((ln.strip() for text in said for ln in text.splitlines() if needle in ln.lower()), "")
                if not line:
                    continue                                    # only in commands or their output
                at = line.lower().index(needle)
                line = ("…" if at > 40 else "") + line[max(0, at - 40):at + 80]
            hits.append({**self.row(s), "line": line})
            if len(hits) >= limit:
                break
        return hits

    def list_project(self, raw: Any, listed: bool) -> str:
        """Put a folder on the sidebar's list of projects, or take it off. Its sessions are not touched."""
        path = str(self.folder(raw)) if listed else str(raw or "")
        if not path:
            raise ApiError(400, "Which folder?")
        saved = session.load_settings().get("web_projects") or {}
        added = [p for p in saved.get("added") or [] if p != path]
        hidden = [p for p in saved.get("hidden") or [] if p != path]
        session.save_setting("web_projects", {"added": added + [path] if listed else added,
                                              "hidden": hidden if listed else hidden + [path]})
        return path

    def found_projects(self, q: str, cwd: Path | None) -> list[dict[str, Any]]:
        """The sidebar's projects whose folder name has *q* in it, for the search to offer them."""
        needle = q.strip().lower()
        if not needle:
            return []
        return [{"path": p["path"], "name": p["name"], "count": p["count"]}
                for p in self.projects(cwd, limit=10**6) if needle in p["name"].lower() and not p["missing"]][:10]

    def sidebar(self, query: dict[str, str]) -> dict[str, Any]:
        """Page one list independently of the polled overview. Filter before slicing, even for older titles."""
        kind = query.get("kind")
        needle = query.get("q", "").strip().casefold()
        if kind == "projects":
            projects = self.projects(self.location(query), limit=10**6)
            rows = [{k: p[k] for k in ("name", "path", "count", "missing", "archived")} for p in projects]
        elif kind == "conversations" or (kind == "sessions" and query.get("path")):
            project = query["path"] if kind == "sessions" else None
            rows = [self.row(s) for s in self.listed_sessions() if s.get("interactive") and not s.get("archived")
                    and session.project_path(s) == project]
            rows.sort(key=lambda r: not r["pinned"])
        else:
            raise ApiError(400, "Choose a sidebar list.")
        key = "name" if kind == "projects" else "title"
        matches = [r for r in rows if needle in r[key].casefold()] if needle else rows
        offset = int(query["offset"]) if query.get("offset", "").isdecimal() else 0
        pages = int(query["pages"]) if query.get("pages", "").isdecimal() else 1
        page = matches[offset:offset + max(pages, 1) * MAX_LISTED]
        return {"rows": page, "total": len(rows), "matches": len(matches)}

    def overview(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = ()) -> dict[str, Any]:
        found = self.listed_sessions()
        projects = self.projects(cwd, limit=10**6, every=every, found=found)
        listed = {p["path"] for p in projects}           # a project taken off the sidebar takes its pins with it
        loose = [s for s in found if s.get("interactive") and session.project_path(s) is None]
        archived = sum(bool(s.get("archived")) for s in loose)
        loose = sorted((self.row(s) for s in loose if not s.get("archived")), key=lambda r: not r["pinned"])
        no_project = {"path": None, "name": "No project", "missing": False,
                      "sessions": loose if None in every else loose[:MAX_LISTED],
                      "count": len(loose), "archived": archived}
        # every pinned conversation, from any project or none, also above both lists: newest first, as found is
        pinned = [self.row(s) for s in found if s.get("interactive") and s.get("pinned") and not s.get("archived")
                  and (session.project_path(s) is None or session.project_path(s) in listed)]
        total, projects = len(projects), projects[:max(limit, 1)]
        rows = next((p["sessions"] for p in projects if p["path"] == str(cwd)), []) if cwd else no_project["sessions"]
        settings = session.load_settings()
        fresh = session.new_config(cwd or self.cwd, interactive=True)
        return {"version": __version__, "message_modes": ["steer", "queue"],
                "cwd": str(cwd) if cwd else None, "no_project": no_project,
                "home": str(Path.home()), "sessions": rows,
                "image_input_max": attachments.INPUT_MAX, "image_max_bytes": attachments.budget(fresh),
                "model": fresh.get("model"), "reasoning_effort": fresh.get("reasoning_effort"),
                "models_scope": ui.models_scope(fresh), "service": ui.service_text(fresh),
                "connection": fresh.get("connection_id") or "current",
                # An open conversation can still use a different connection from the new-session default.
                "connection_names": {cid: profile["name"] for cid, profile in settings.get("connections", {}).items()
                                     if isinstance(profile, dict) and isinstance(profile.get("name"), str)},
                "projects": projects, "projects_total": total, "pinned": pinned,
                "trust": session.trust(cwd) if cwd else None, "project": session.project_key(cwd) if cwd else None,
                "efforts": session.model_efforts(fresh), "default_efforts": list(ui.EFFORTS),
                "theme": settings.get("web_theme") or "dark",
                # not set, the page shows thoughts as text (the terminal, short of room, shows their titles); the
                # work of a turn is folded into one line either way
                "show_thinking": settings.get("show_thinking") or "full",
                "assistant": self.assistant_summary(),
                "ready": self.ready(settings), "git": bool(cwd and session.git_root(cwd) is not None)}

    def ready(self, settings: dict[str, Any]) -> bool:
        """Whether a new session would have something to sign its requests with."""
        env = session.env_overrides()
        cfg = {k: settings.get(k) for k in ("provider", "api_base", "api_key_env", "auth")}
        cfg.update(env)
        if settings.get("gateway") and not env.get("provider"):
            return True
        if settings.get("active_connection") and not env:
            from freehand import connections
            return connections.credential(settings)["ready"]
        return session.credentials_problem({k: v for k, v in cfg.items() if v is not None}) is None

    def credentials(self) -> list[dict[str, Any]]:
        """Every credential Freehand could use; never the credentials themselves."""
        store = auth.Store()
        acct = store.active() or {}
        signed_in = bool(acct.get("refresh_token"))
        rows = [{"id": "chatgpt", "label": "ChatGPT", "present": signed_in, "source": "sign-in" if signed_in else "",
                 "detail": str(acct.get("email") or acct.get("plan") or "") if signed_in else "", "primary": True}]
        rows[0]["name"] = "ChatGPT"
        from freehand.runtime import copilot
        ready = copilot.ready()
        rows.append({"id": "copilot", "name": "GitHub Copilot", "label": "GitHub Copilot",
                     "present": ready, "source": "sign-in" if ready else "",
                     "detail": copilot.cached_status().get("login", ""), "provider": providers.COPILOT,
                     "primary": True})
        saved = store.api_keys()
        for name, (label, prov, env) in KEYS.items():
            source = "environment" if os.environ.get(env) else "saved" if saved.get(env) else ""
            rows.append({"id": name, "label": label, "name": session.SERVICES[name]["label"], "present": bool(source),
                         "source": source, "detail": env, "provider": prov,
                         "primary": name in ("openai", "anthropic")})
        google = auth.google_problem() is None                  # Vertex AI: the Google Cloud sign-in, no key
        for name, spec in session.SERVICES.items():
            if spec.get("auth") == "google":
                rows.append({"id": name, "label": spec["label"], "name": spec["label"], "present": google,
                             "source": "sign-in" if google else "", "detail": "Google Cloud sign-in",
                             "provider": spec["provider"], "primary": False})
        return rows

    @staticmethod
    def current_service(s: dict[str, Any]) -> str | None:
        """Which row of credentials() new sessions use: None for a gateway or an endpoint of the person's own."""
        if s.get("gateway"):
            return None
        name = str(s.get("provider") or providers.RESPONSES)
        try:
            own = providers.get(name).api_base.rstrip("/")
        except Exception:                       # a provider this version does not know: not one of the rows
            return None
        base = str(s.get("api_base") or own).rstrip("/")
        if name == providers.COPILOT:
            return "copilot"
        if name == providers.RESPONSES and base == own:
            return "chatgpt" if plan_signs(s) else "openai"
        return session.service_of(name, base)

    def settings(self, cwd: Path | None) -> dict[str, Any]:
        """What the settings panel shows: credentials, the defaults of new sessions, MCP servers, skills."""
        from freehand import connections
        s = session.load_settings()
        user = session.user_file()
        return {"credentials": self.credentials(),
                "signin": {k: self.signin.get(k) for k in ("url", "error", "done", "code", "service")},
                "provider": s.get("provider") or providers.RESPONSES,
                "model": session.new_config(cwd or self.cwd, interactive=True).get("model"),
                "current": self.current_service(s),
                "gateway": bool(s.get("gateway")), "api_base": s.get("api_base"),
                "connection_name": (s.get("connections", {}).get(s.get("active_connection")) or {}).get("name"),
                "connection_credential": connections.credential(s),
                "values": {k: s.get(k) for k in SETTINGS},
                "mcp": [{"name": n, "target": mcp.describe(spec), "kind": "url" if spec.get("url") else "command"}
                        for n, spec in mcp.servers(s).items()],
                "skills": session.skills(cwd or auth.home(), project=cwd is not None and session.trust(cwd) is True),
                "instructions": str(user) if user else None, "home": str(auth.home()), "version": __version__,
                "paths": {"config": str(session.settings_path()), "sessions": str(session.sessions_dir())}}

    def save_key(self, service: str, key: str, make_default: bool = False) -> None:
        """An API key typed into the page: kept in auth.json like `freehand login <service>` keeps it. The only
        credential there is (or when *make_default* is set) becomes what new sessions use."""
        if service not in KEYS or not key.strip():
            raise ApiError(400, "No key was given.")
        _, provider, env = KEYS[service]
        store = auth.Store()
        from freehand.runtime import copilot
        others = store.has_login() or copilot.ready() or any(providers.api_key(v[2]) for v in KEYS.values())
        preset = self.preset(service) if make_default or not others else None
        store.set_api_key(env, key.strip())
        if preset is not None:
            session.set_default_provider(provider, preset)

    def use_service(self, service: str) -> None:
        """Make an already-configured built-in service (or chatgpt) the default for new sessions."""
        if service == "copilot":
            session.set_default_provider(providers.COPILOT)
            return
        if service == "chatgpt":
            session.set_default_provider(providers.RESPONSES, self.preset(service))
            return
        if service not in KEYS:
            raise ApiError(400, f"Unknown service {service!r}.")
        session.set_default_provider(KEYS[service][1], self.preset(service))

    @staticmethod
    def preset(service: str) -> dict[str, Any]:
        """The settings that pick *service* out of the others on its provider. The sign-in and an OpenAI key share
        one provider, and auth says which of the two signs (without it the sign-in always would)."""
        if service == "chatgpt":
            return {"auth": "auto"}
        if service == "openai":
            return {"auth": "api_key"}
        try:
            return session.service_settings(service)
        except ValueError as exc:            # an Azure resource's name: asked for where a connection is added
            raise ApiError(400, f"{exc} Add it in Settings → Models.") from None

    def sign_out(self, service: str) -> None:
        store = auth.Store()
        if service in KEYS:
            store.set_api_key(KEYS[service][2], None)
        elif service == "copilot":
            from freehand.runtime import copilot
            try:
                copilot.invoke("logout")
            except copilot.CopilotError as exc:
                raise ApiError(400, str(exc)) from None
        elif service == "chatgpt":
            auth.logout(store)
        else:
            raise ApiError(400, "There is no such credential.")

    def sign_in_copilot(self, allow_plaintext: bool = False) -> dict[str, Any]:
        from freehand.runtime import copilot
        if not copilot.available():
            raise ApiError(400, copilot.INSTALL)
        if not allow_plaintext:
            # Nothing is started: the page asks first, so that no device code is issued for a sign-in that the
            # runtime, its keychain turned off, could then only keep in a file the person never agreed to.
            return {"service": "copilot", "consent": str(copilot.storage()), "url": None, "code": None,
                    "error": None, "done": False}
        state: dict[str, Any] = {"url": None, "code": None, "error": None, "done": False, "service": "copilot"}
        ready = threading.Event()

        def notify(message: dict) -> None:
            if message.get("login"):
                state.update(message["login"])
                ready.set()

        def run() -> None:
            try:
                result = copilot.invoke("login", notify=notify, timeout=600, data={"allow_plaintext": True})
                if not result.get("authenticated"):
                    raise copilot.CopilotError("GitHub Copilot sign-in was not completed.")
                state["done"] = True
            except copilot.CopilotError as exc:
                state["error"] = str(exc)
            except Exception:
                state["error"] = "Could not sign in with GitHub Copilot. Check the SDK installation and network."
            finally:
                ready.set()
        with self._signin_lock:
            if self.signin.get("service") == "copilot" and not (self.signin.get("done") or self.signin.get("error")):
                return dict(self.signin)
            self.signin = state
        threading.Thread(target=run, name="freehand-copilot-signin", daemon=True).start()
        ready.wait(1)
        return dict(state)

    def sign_in(self) -> dict[str, Any]:
        """Start the ChatGPT sign-in: the browser part happens at the address returned, and settings() says when
        it is done."""
        state: dict[str, Any] = {"url": None, "error": None, "done": False}
        ready = threading.Event()

        def opened(url: str) -> None:
            state["url"] = url
            ready.set()

        def run() -> None:
            try:
                auth.login(auth.Store(), open_browser=opened, notify=lambda text: None)
                state["done"] = True
            except Exception as exc:  # noqa: BLE001  (AuthError, a port in use, no network: all are told to the person)
                state["error"] = str(exc) or exc.__class__.__name__
            ready.set()

        self.signin = state
        threading.Thread(target=run, name="freehand-signin", daemon=True).start()
        ready.wait(20)
        return {k: state.get(k) for k in ("url", "error", "done", "code", "service")}

    def remove(self, sid: str) -> None:
        """Take a session out of the list. Its directory is moved to trash/ under Freehand's home, not deleted."""
        c = self.controller(sid)
        c.idle()
        c._wait_snapshot()  # a completed text reply can still be writing to the directory about to move
        if c.locked_elsewhere():
            raise ApiError(409, "This session is working in another process. Stop it before deleting it.")
        owned = [t for t in list(self.workbench.terminals.values()) if t.owner == sid]
        if any(t.process.poll() is None for t in owned):
            raise ApiError(409, "Close this conversation's integrated terminals before deleting it.")
        try:
            session.trash(c.dir)  # another process may still be finishing a checkpoint
        except RuntimeError as exc:
            raise ApiError(409, str(exc)) from None
        for terminal in owned:
            self.workbench.terminals.pop(terminal.id, None)
        c.emit({"type": "deleted"})                     # a page open on it elsewhere moves on, and says why
        c.closed = True
        c.suggestions.cancel()
        with self.lock:
            self.controllers.pop(sid, None)

    @staticmethod
    def _files_in(cwd: Path) -> list[str]:
        try:
            # -z: without it Git quotes and escapes a name with non-ASCII bytes, a quote, a backslash or a tab
            out = subprocess.run([*session.GIT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                 cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=10)
            names = [n for n in out.stdout.split("\0") if n] if out.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            names = None
        if names is None:
            names = []
            for root, dirs, found in os.walk(cwd):
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
                names += [os.path.relpath(os.path.join(root, f), cwd).replace(os.sep, "/") for f in found]  # as git
                if len(names) > FILES_MAX:
                    break
        return names[:FILES_MAX]

    def files(self, cwd: Path, q: str, project: Path | None = None) -> list[str]:
        """Paths matching what was typed after an @, best first: git's own list where there is one."""
        q = q.lower()
        absolute = Path(q).is_absolute()
        names = {}
        for root in session.file_search_roots(cwd, project):
            prefix = "" if root == cwd else root.name + "/"
            for name in self._files_in(root):
                path = root / name
                shown = name if root == cwd else path.as_posix()
                names.setdefault(path, (shown, shown if absolute else prefix + name))
        hits = [(shown, name) for shown, name in names.values() if q in name.lower()]
        hits.sort(key=lambda hit: (q not in os.path.basename(hit[1]).lower(),
                                   not os.path.basename(hit[1]).lower().startswith(q), len(hit[1])))
        return [shown for shown, _ in hits[:30]]

    def commands(self, cwd: Path | None, c: Controller | None) -> list[dict[str, str]]:
        """The slash commands that are messages (usercommands.py), for the page's `/` menu: the project's own only
        where the session (or, before there is one, the folder) is trusted, as for its skills."""
        project = (c.agent.cfg.get("project_instructions", True) is not False if c
                   else cwd is not None and session.trust(cwd) is True)
        return [{k: cmd[k] for k in ("name", "description", "kind")}
                for cmd in usercommands.available(c.cwd if c else cwd or auth.home(), project, PAGE_COMMANDS)]

    def expand(self, c: Controller, text: str) -> str:
        """A message that starts with the name of a command (`/review this`): the text it stands for. Anything else
        is sent as it was written."""
        if not text.lstrip().startswith("/"):
            return text
        project = c.agent.cfg.get("project_instructions", True) is not False
        return usercommands.expand(c.cwd, text, project, PAGE_COMMANDS) or text

    def pictures(self, c: Controller, names: Any) -> list[tuple[str, bytes]]:
        """Images kept with the session, by name, to send again (a message tried again or edited)."""
        found = []
        for name in (names if isinstance(names, list) else [])[:IMAGES_MAX]:
            path = c.dir / "images" / str(name)
            if not PICTURE.fullmatch(str(name)) or not path.is_file():
                raise ApiError(404, "An image of that message is no longer there.")
            found.append((str(name), path.read_bytes()))
        return found

    def create(self, cwd: Path | None, worktree: Any = None) -> Controller:
        """A new session in *cwd*, started as the terminal interface starts one: whether the folder's AGENTS.md and
        skills are loaded follows whether it is trusted, and a folder nobody has decided about is asked about first
        (code "needs_trust")."""
        if self.workbench.config_problem():
            raise ApiError(409, "Fix the invalid configuration in Service health before starting a conversation.")
        if cwd is not None and session.trust(cwd) is None:
            raise ApiError(409, "Do you trust the files in this folder?", "needs_trust",
                           project=session.project_key(cwd))
        if worktree and cwd is not None:              # a branch and folder of its own, then the session in it
            if not isinstance(worktree, dict):
                raise ApiError(400, "Invalid worktree.")
            from freehand import gitflow
            base = str(worktree.get("base") or "")
            target = gitflow.new_worktree(cwd, worktree.get("branch"), base)
            d = session.create(target, interactive=True, worktree={"project": cwd, "branch": worktree["branch"],
                                                                   "base": base}, web=True)
        else:
            d = session.create(cwd, interactive=True, web=True)
        if str(cwd) in ((session.load_settings().get("web_projects") or {}).get("hidden") or []):
            self.list_project(cwd, True)              # worked in again: it is a project of the sidebar again
        with self.lock:
            self.controllers[d.name] = Controller(d, Path(session.info(d)["cwd"]), user_input=True)
            return self.controllers[d.name]


def unexpected(exc: Exception) -> dict[str, Any]:
    """A failure nobody planned for, said as one: what to do first, and the technical detail kept apart for a bug
    report rather than shown as the message."""
    return {"error": "Something went wrong in Freehand's local service. Try again; if it happens again, Service "
                     "health in Settings has diagnostics to copy.",
            "detail": f"{exc.__class__.__name__}: {exc}"[:2000], "code": "error"}


class Handler(BaseHTTPRequestHandler):
    server_version = "freehand"
    protocol_version = "HTTP/1.1"
    hub: Hub

    def log_message(self, *args: Any) -> None:     # the terminal that started the server stays quiet
        pass

    # ---- who is asking -------------------------------------------------------------------------------------------- #
    def own_origin(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def own_host(self) -> bool:
        """The Host header must be this server's own, before any static file is served too (DNS rebinding)."""
        return f"http://{self.headers.get('Host', '')}" in self.own_origin()

    def allowed(self, changing: bool, query: dict[str, str] | None = None, path: str = "") -> bool:
        if not self.own_host():
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.own_origin():
            return False
        if changing and (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return False                              # a plain form posted from another page cannot be JSON
        if not changing and query:
            ticket = str(query.get("ticket") or "")
            if ticket and self.hub.ticket_allows(ticket, path):
                return True                           # EventSource, images, PDF frames and downloads cannot set headers
        given = ""
        bearer = self.headers.get("Authorization") or ""
        if bearer.startswith("Bearer "):
            given = bearer[7:]
        given_bytes = given.encode()
        if hmac.compare_digest(given_bytes, self.hub.token.encode()):
            return True
        parts = [p for p in path.split("/") if p]
        bridge_tok = str(getattr(self.hub, "bridge_token", "") or "")
        if len(parts) >= 3 and parts[:3] == ["api", "bridge", "v1"] and ".." not in parts and bridge_tok:
            return hmac.compare_digest(given_bytes, bridge_tok.encode())
        return False

    def webhook_allowed(self, path: str) -> bool:
        """Allow POST /api/assistant/webhooks/<id> with its per-webhook token."""
        if not self.own_host():
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.own_origin():
            return False
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return False
        parts = [p for p in path.split("/") if p]
        if len(parts) != 4 or parts[:3] != ["api", "assistant", "webhooks"]:
            return False
        token = (self.headers.get("X-Webhook-Token") or "").strip()
        if not token:
            bearer = self.headers.get("Authorization") or ""
            if bearer.startswith("Bearer "):
                token = bearer[7:].strip()
        return bool(token) and self.hub.scheduler.verify_webhook_token(parts[3], token)

    # ---- replies -------------------------------------------------------------------------------------------------- #
    def reply(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.close_connection:                     # so the browser opens another for what it sends next
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, payload: Any, status: int = 200) -> None:
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def body(self, *, max_bytes: int | None = None, read_timeout: float | None = None) -> dict[str, Any]:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            n = int(raw_len)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length header.") from None
        if n < 0:
            raise ApiError(400, "Invalid Content-Length header.")
        limit = BODY_MAX if max_bytes is None else max_bytes
        if n > limit:
            raise ApiError(413, "The request is too large.")
        prev_timeout = None
        if read_timeout is not None:
            try:
                prev_timeout = self.connection.gettimeout()
                self.connection.settimeout(read_timeout)
            except OSError:
                prev_timeout = None
        try:
            raw = self.rfile.read(n) or b"{}"
        except (TimeoutError, OSError) as exc:
            if isinstance(exc, TimeoutError):
                raise ApiError(408, "The request body timed out.") from None
            raise
        finally:
            if read_timeout is not None:
                with contextlib.suppress(OSError):
                    self.connection.settimeout(prev_timeout)
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "The request body is not JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "The request body must be a JSON object.")
        return data

    # ---- routes --------------------------------------------------------------------------------------------------- #
    def do_GET(self) -> None:
        self.hub.active = time.time()
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if not self.own_host():
            self.reply(403, b"Not this server's host.\n", "text/plain; charset=utf-8")
            return
        if url.path.startswith("/api/model-icons/") and url.path.endswith(".svg"):
            body = modelicons.svg(url.path[len("/api/model-icons/"):-4])
            if body is None:
                self.reply(404, b"No such icon.\n", "text/plain; charset=utf-8")
                return
            # Public brand assets; still behind Host so a rebound name cannot read them.
            self.reply(200, body, "image/svg+xml", {"Cache-Control": "max-age=604800",
                                                    "Content-Security-Policy": "sandbox; default-src 'none'; "
                                                                               "style-src 'unsafe-inline'"})
            return
        if url.path in STATIC:
            if url.path == "/" and "token" in query:
                ok = hmac.compare_digest(query["token"].encode(), self.hub.token.encode())
                if not ok:
                    self.reply(403, b"This link is not valid for the running server.\n", "text/plain; charset=utf-8")
                    return
            data, kind = STATIC[url.path]
            if url.path == "/":
                data = themed(data)
            self.reply(200, data, kind, {
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob: "
                                           # site icons of web links in replies (md.js `webIcon`)
                                           "https://www.google.com https://*.gstatic.com; "
                                           "frame-src 'self' blob: http://localhost:* http://127.0.0.1:*; "
                                           "frame-ancestors 'none'"})
            return
        if not self.allowed(changing=False, query=query, path=url.path):
            self.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                       "text/plain; charset=utf-8")
            return
        try:
            self.get(url.path, query)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except ApiError as exc:
            self.json(exc.payload, exc.status)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)

    def get(self, path: str, query: dict[str, str]) -> None:
        hub = self.hub
        parts = [p for p in path.split("/") if p]
        if parts == ["api", "ticket"]:
            scope = str(query.get("scope") or "")
            if not (scope == "/api/workbench/bootstrap.js"
                    or re.fullmatch(r"/api/sessions/[A-Za-z0-9_.-]+/", scope)):
                raise ApiError(400, "That scope cannot receive a ticket.")
            self.json({"ticket": hub.issue_ticket(scope, str(query.get("held") or "")), "expires_in": TICKET_TTL_S})
        elif parts == ["api", "workbench", "bootstrap.js"]:
            values = json.dumps(workbench.workbench_state.read(), ensure_ascii=True).replace("<", "\\u003c")
            self.reply(200, ("window.freehandSavedState=" + values + ";").encode(), "text/javascript; charset=utf-8")
        elif len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            self.json(hub.workbench.get(parts[2], query))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pdf":
            file = linked_file(hub.controller(parts[2]), query.get("path", ""))
            info = file_preview(file)
            if info["kind"] != "pdf":
                raise ApiError(415, "Not a PDF.")
            with file.open("rb") as stream:
                body = stream.read(30_000_001)
            if len(body) > 30_000_000:
                raise ApiError(413, "PDF is too large.")
            self.reply(200, body, "application/pdf", {"Content-Disposition": "inline",
                       "Content-Security-Policy": "sandbox; frame-ancestors 'self'"})
        elif parts == ["api", "ping"]:              # desktop heartbeat and build replacement safety
            self.json({"build": hub.build, "version": __version__,
                       "busy": hub.busy() or hub.workbench.terminals_running(), "pid": os.getpid(),
                       "persistent": hub.persistent,
                       "gateway": hub.gateway.summary() if hub.gateway is not None else None})
        elif parts == ["api", "health"]:
            self.json({
                "ok": True,
                "status": "ok",
                "version": __version__,
                "ray_version": RAY_VERSION,
                "build": hub.build,
                "pid": os.getpid(),
                "persistent": hub.persistent,
                "busy": hub.busy() or hub.workbench.terminals_running(),
                "gateway": hub.gateway.summary() if hub.gateway is not None else None,
            })
        elif parts == ["api", "assistant"]:
            self.json(hub.assistant_summary())
        elif parts == ["api", "assistant", "workers"]:
            from freehand.assistant.workers import WorkerError
            raw_limit = query.get("limit") or "50"
            limit = int(raw_limit) if raw_limit.isdigit() else 50
            try:
                self.json(hub.workers.list_workers(status=query.get("status") or "all", limit=limit))
            except WorkerError as exc:
                raise ApiError(400, str(exc)) from None
        elif len(parts) == 4 and parts[:3] == ["api", "assistant", "workers"]:
            from freehand.assistant.workers import WorkerError, WorkerNotFoundError
            full = str(query.get("full") or "").lower() in ("1", "true", "yes")
            try:
                self.json({"worker": hub.workers.get_worker(parts[3], full=full)})
            except WorkerNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except WorkerError as exc:
                raise ApiError(400, str(exc)) from None
        elif parts == ["api", "assistant", "schedules"]:
            items = hub.scheduler.list_schedules()
            self.json({
                "schedules": items,
                "count": len(items),
                "summary": hub.scheduler.readonly_summary(limit=8),
            })
        elif len(parts) == 4 and parts[:3] == ["api", "assistant", "schedules"]:
            from freehand.assistant.scheduler import ScheduleError, ScheduleNotFoundError
            raw_runs = query.get("runs") or "10"
            runs_limit = int(raw_runs) if raw_runs.isdigit() else 10
            try:
                self.json({"schedule": hub.scheduler.get_schedule(parts[3], runs_limit=runs_limit)})
            except ScheduleNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except ScheduleError as exc:
                raise ApiError(400, str(exc)) from None
        elif parts == ["api", "assistant", "budget"]:
            self.json(hub.budget.status(recent_limit=20))
        elif parts == ["api", "assistant", "ideas"]:
            from freehand.assistant.ideas import IdeaError
            raw_limit = query.get("limit") or "50"
            limit = int(raw_limit) if raw_limit.isdigit() else 50
            try:
                items = hub.ideas.list(
                    status=query.get("status") or "all",
                    tag=query.get("tag") or "",
                    limit=limit,
                )
            except IdeaError as exc:
                raise ApiError(400, str(exc)) from None
            self.json({"ideas": items, "count": len(items), "summary": hub.ideas.readonly_summary(limit=5)})
        elif parts == ["api", "assistant", "providers"]:
            from freehand.assistant import providers as asst_providers
            summary = hub.providers.readonly_summary()
            payload: dict[str, Any] = dict(summary)
            payload["fallback_state"] = hub.fallback_state.status()
            if query.get("detect") == "1":
                payload["detected"] = asst_providers.detect_host_providers(probe_local=query.get("probe", "1") != "0")
            self.json(payload)
        elif parts == ["api", "assistant", "learning"]:
            from freehand.assistant import learning as learning_mod
            raw_days = str(query.get("days") or "30").strip()
            days = int(raw_days) if raw_days.isdigit() else 30
            self.json(learning_mod.compute_learning_scorecard(days=days))
        elif parts == ["api", "bridge", "v1", "models"]:
            from freehand.assistant import sub_bridge
            discover = query.get("discover", "1") != "0"
            self.json({"object": "list", "data": sub_bridge.list_bridge_models(discover=discover)})
        elif parts == ["api", "assistant", "rsi"]:
            from freehand.assistant.rsi import RsiError
            raw_limit = query.get("limit") or "30"
            limit = int(raw_limit) if raw_limit.isdigit() else 30
            try:
                items = hub.rsi.list_experiments(status=query.get("status") or "all", limit=limit)
            except RsiError as exc:
                raise ApiError(400, str(exc)) from None
            self.json({"experiments": items, "count": len(items), "summary": hub.rsi.readonly_summary(limit=5)})
        elif parts == ["api", "assistant", "rsi", "status"]:
            self.json(hub.rsi.status())
        elif len(parts) == 4 and parts[:3] == ["api", "assistant", "rsi"]:
            from freehand.assistant.rsi import RsiError, RsiNotFoundError
            try:
                self.json({"experiment": hub.rsi.get_experiment(parts[3])})
            except RsiNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except RsiError as exc:
                raise ApiError(400, str(exc)) from None
        elif parts == ["api", "gateway", "status"]:
            if hub.gateway is not None:
                self.json(hub.gateway.status())
            else:
                from freehand.gateway.security import ChannelStore
                store = ChannelStore()
                self.json({"enabled": False, "assistant": hub.assistant_summary(),
                           "summary": {"started": False, "connected": 0, "total": 0, "adapters": []},
                           "adapters": [], **store.redacted_status()})
        elif parts == ["api", "gateway", "local", "outbox"]:
            local = hub.gateway.local_adapter() if hub.gateway is not None else None
            if local is None:
                raise ApiError(409, "Local gateway adapter is not active.", code="gateway_inactive")
            after = int(query["after"]) if str(query.get("after") or "").isdigit() else 0
            chat_id = query.get("chat_id") or None
            self.json({"items": local.outbox(chat_id, after=after)})
        elif parts == ["api", "state"]:
            limit = int(query["projects"]) if str(query.get("projects") or "").isdigit() else MAX_LISTED
            every = [p for p in str(query.get("all") or "").split("\n") if p]
            if query.get("all_no_project") == "1":
                every.append(None)
            self.json(hub.overview(hub.location(query), limit, every))
        elif parts == ["api", "models"]:              # before there is a session: what one started here could use
            cid = query.get("connection")
            if cid:                                   # another saved connection's models, grouped in the picker
                cfg = connections.picker_config(cid, hub.location(query) or hub.cwd)
            else:
                cfg = session.new_config(hub.location(query) or hub.cwd, interactive=True)
            try:
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif parts == ["api", "sidebar"]:
            self.json(hub.sidebar(query))
        elif parts == ["api", "archived"]:            # a project's archived sessions, which the list leaves out
            project = None if query.get("no_project") == "1" else str(query.get("path") or "")
            self.json({"hits": [hub.row(s) for s in session.all_sessions()
                                if s.get("archived") and s.get("interactive") and session.project_path(s) == project]})
        elif parts == ["api", "commands"]:
            sid = str(query.get("session") or "")
            self.json({"commands": hub.commands(hub.location(query), hub.controller(sid) if sid else None)})
        elif parts == ["api", "settings"]:
            self.json(hub.settings(hub.location(query)))
        elif parts == ["api", "search"]:
            q = str(query.get("q") or "")[:200]
            self.json({"hits": hub.search(q), "projects": hub.found_projects(q, hub.location(query))})
        elif parts == ["api", "files"]:
            cwd, project = hub.file_search_location(query)
            self.json({"files": hub.files(cwd, query.get("q", ""), project) if cwd else []})
        elif parts == ["api", "additional-directories"]:
            _, project = hub.file_search_location(query)
            self.json({"directories": [str(p) for p in session.additional_directories(project)] if project else []})
        elif len(parts) == 4 and parts[:2] == ["api", "mcp"] and parts[3] == "tools":
            spec = mcp.servers(session.load_settings()).get(parts[2])
            if spec is None:
                raise ApiError(404, "No such MCP server.")
            try:
                with mcp.open_client(parts[2], spec, timeout=30) as client:
                    tools = client.tools()
            except mcp.McpError as exc:
                raise ApiError(502, f"{parts[2]}: {exc}") from None
            self.json({"tools": [{"name": t["name"], "description": str(t.get("description") or "").strip()[:400]}
                                 for t in tools]})
        elif len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            c = hub.controller(parts[2])
            mode = query.get("history")
            before = query.get("before", "") if mode in ("recent", "sent") else ""
            if before or mode == "sent":
                if not re.fullmatch(r"[0-9]{1,12}:[0-9]{1,20}", before):
                    raise ApiError(400, "Invalid history cursor.")
                page = c.history_index.page(c.dir, before, sent_only=mode == "sent")
            else:
                page = c.opening_history(recent=mode == "recent")
            if page is None:
                raise ApiError(409, "Conversation changed. Reopen it to see earlier messages.", "history_changed")
            if before:
                self.json(page)
                return
            self.json({"state": c.state(), **page,
                       "asset_ticket": hub.issue_ticket(f"/api/sessions/{parts[2]}/"),
                       "asset_ticket_expires_in": TICKET_TTL_S})
        elif len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] in ("images", "queued-images"):
            if not PICTURE.fullmatch(parts[4]):
                raise ApiError(404, "No such image.")
            folder = hub.controller(parts[2]).dir
            if parts[3] == "queued-images":
                folder = folder / ".state" / "queue"
            path = folder / "images" / parts[4]
            if not path.is_file():
                raise ApiError(404, "No such image.")
            kind = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
            self.reply(200, path.read_bytes(), kind[path.suffix[1:]], {"Cache-Control": "private, max-age=86400"})
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "file":
            data, kind = hub.controller(parts[2]).image_file(query.get("path", ""))
            self.reply(200, data, kind, {"Cache-Control": "no-store"})
        elif (len(parts) == 4 and parts[:2] == ["api", "sessions"]
              and parts[3] in ("file-info", "file-preview", "download")):
            path = linked_file(hub.controller(parts[2]), query.get("path", ""))
            if parts[3] == "file-info":
                self.json(linked_file_info(path))
            elif parts[3] == "file-preview":
                info = file_preview(path)
                if info["kind"] == "html":
                    info["preview_url"] = hub.html_previews.url(path)
                self.json(info)
            else:
                try:
                    with path.open("rb") as f:
                        if path.stat().st_size > DOWNLOAD_MAX:
                            raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                        body = f.read(DOWNLOAD_MAX + 1)
                    if len(body) > DOWNLOAD_MAX:
                        raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                except OSError:
                    raise ApiError(404, "This file could not be found or read.") from None
                # Never serve model-written HTML/SVG as our page's origin, even when opened outside the UI.
                self.reply(200, body, "application/octet-stream", {
                    "Content-Disposition": "attachment; filename=download; filename*=UTF-8''"
                                           + urllib.parse.quote(path.name, safe=""),
                    "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
                })
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "changes":
            c = hub.controller(parts[2])
            sha = re.compile(r"[0-9a-f]{7,64}")
            for name in ("commit", "to"):
                if query.get(name) and not sha.fullmatch(query[name]):
                    raise ApiError(400, "That is not a checkpoint.")
            self.json(c.changes(query.get("commit"), query.get("to")))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "rewind-preview":
            c = hub.controller(parts[2])
            preview = c.rewind_preview(int(query.get("n", -1)))
            try:
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
            except (ControlError, workbench.WorkbenchError):
                preview = {"files": [], "off": "Another conversation is working in this folder. "
                           "Only the conversation will be undone."}
            self.json(preview)
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "context":
            self.json(hub.controller(parts[2]).context())
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "export":
            c = hub.controller(parts[2])
            md = query.get("format") == "md"
            body = session.export_markdown(c.dir) if md else export.export_html(c.dir)
            ext = "md" if md else "html"
            # named after the session's title, cleaned of what a file name cannot hold; an ASCII name for old browsers
            title = re.sub(r"[\s.]+", "-", re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "", session.info(c.dir).get("title")
                                                  or "")).strip("-_")[:80]
            plain = re.sub(r"[^A-Za-z0-9_-]+", "", title).strip("-_") or c.dir.name
            wide = urllib.parse.quote(f"freehand-{title or c.dir.name}.{ext}", safe="")
            self.reply(200, body.encode("utf-8"), "text/markdown; charset=utf-8" if md else "text/html; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="freehand-{plain}.{ext}"; '
                                               f"filename*=UTF-8''{wide}",
                        "Content-Security-Policy": "sandbox"})
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "models":
            c = hub.controller(parts[2])
            try:
                cfg = c.agent.cfg.copy()
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events":
            raw_after = self.headers.get("Last-Event-ID") or query.get("after")
            after = int(raw_after) if raw_after and raw_after.isdigit() else None
            self.events(hub.controller(parts[2]), after=after)
        else:
            raise ApiError(404, "Not found.")

    def events(self, c: Controller, after: int | None = None) -> None:
        """Server-sent events: the session's state first, then any missed buffered events (Last-Event-ID), then live."""
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        with c.lock:
            missed = c.replay_after(after) if after is not None else None
            c.listeners.append(inbox.put)
            hello_seq = c.seq
        try:
            pending: list[dict[str, Any]] = [
                {"type": "hello", "resumed": missed is not None, "seq": hello_seq}, *(missed or []),
            ]
            if after is not None and missed is None:
                # Subscribe first: even if more than a buffer of events arrives while we read, none can escape.
                snapshot = c.opening_history(recent=True)
                if snapshot is None:
                    raise ApiError(409, "Conversation changed. Reopen it to see new messages.", "history_changed")
                hello_seq = snapshot["seq"]
                pending[0].update(snapshot=snapshot, seq=hello_seq)
                del snapshot  # don't keep a history page alive for the lifetime of the connection
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            pending[0]["state"] = c.state()
            while True:
                if pending:
                    event: dict[str, Any] | None = pending.pop(0)
                else:
                    try:
                        event = inbox.get(timeout=PING_S)
                        if event["seq"] <= hello_seq:  # already included in the replacement snapshot
                            continue
                    except queue.Empty:
                        event = None
                if event:
                    eid = f"id: {event['seq']}\n" if "seq" in event else ""
                    data = f"{eid}data: {json.dumps(event, ensure_ascii=False)}\n\n"
                else:
                    data = ": ping\n\n"
                self.wfile.write(data.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with c.lock:
                if inbox.put in c.listeners:
                    c.listeners.remove(inbox.put)

    def bridge_chat_completions(self, data: dict[str, Any]) -> None:
        from freehand.assistant import sub_bridge

        req_headers = dict(self.headers)
        if data.get("stream") is True:
            try:
                _model_name, sse_iter = sub_bridge.stream_chat_completions(data, headers=req_headers)
            except sub_bridge.BridgeError as exc:
                self.json({"error": {"message": str(exc), "type": exc.code, "code": exc.code}}, exc.status)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for chunk in sse_iter:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            finally:
                close_fn = getattr(sse_iter, "close", None)
                if callable(close_fn):
                    close_fn()
            return
        try:
            res = sub_bridge.execute_chat_completions_rich(data, headers=req_headers)
        except sub_bridge.BridgeError as exc:
            self.json({"error": {"message": str(exc), "type": exc.code, "code": exc.code}}, exc.status)
            return
        self.json(
            sub_bridge.build_completion_payload(
                res["model"],
                res["text"],
                res["tool_calls"],
                prompt_chars=res["prompt_chars"],
                usage=res.get("usage"),
            )
        )

    def _discard_refused_body(self) -> None:
        # Closing with pending input can reset the socket on Windows before the client receives the 403.
        # Reply first, then discard a bounded amount without parsing it or waiting for a slow sender.
        try:
            left = min(int(self.headers.get("Content-Length", "0")), 64 * 1024)
            deadline = time.monotonic() + 0.25
            while left > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(left)
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, ValueError):
            pass  # Invalid length, timeout or peer already gone. This connection will not be reused.

    def do_POST(self) -> None:
        self.hub.active = time.time()
        raw_path = urllib.parse.urlsplit(self.path).path
        if not self.allowed(changing=True, path=raw_path) and not self.webhook_allowed(raw_path):
            # the body is not read: the connection cannot carry another request, which would start inside it
            self.close_connection = True
            self.json({"error": "This request did not come from Freehand's own page.", "code": "forbidden"}, 403)
            self._discard_refused_body()
            return
        parts = [p for p in raw_path.split("/") if p]
        if parts == ["api", "bridge", "v1", "chat", "completions"]:
            try:
                self.bridge_chat_completions(self.body())
            except ApiError as exc:
                self.close_connection = True
                self.json(exc.payload, exc.status)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:  # noqa: BLE001
                self.json({"error": {"message": f"{type(exc).__name__}: {exc}", "code": "CLI_FAILED"}}, 502)
            return
        try:
            if len(parts) == 4 and parts[:3] == ["api", "assistant", "webhooks"]:
                payload = self.body(max_bytes=WEBHOOK_BODY_MAX, read_timeout=WEBHOOK_READ_TIMEOUT_S)
            else:
                payload = self.body()
            self.json(self.post(parts, payload))
        except ApiError as exc:
            if exc.status in (400, 408, 413):         # perhaps refused before the body was read: as above
                self.close_connection = True
            self.json(exc.payload, exc.status)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)

    def post(self, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        hub = self.hub
        if parts == ["api", "model-icons"]:          # the brand icons of model names, asked for in one batch
            asked = data.get("models") if isinstance(data.get("models"), list) else []
            names = [str(n)[:200] for n in asked[:1000] if n]
            return {"icons": modelicons.icons_for(names)}
        if len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            try:
                return hub.workbench.post(parts[2], data)
            except ValueError as exc:
                if isinstance(exc, workbench.WorkbenchError):
                    raise
                raise workbench.WorkbenchError(str(exc)) from None
        if parts == ["api", "shutdown"]:             # a background server being replaced by a newer build
            if hub.on_shutdown is None:
                raise ApiError(404, "Not found.")
            force = data.get("force") is True
            if hub.persistent and not force:
                raise ApiError(409, "Persistent gateway daemon is running; pass force=true or run "
                               "`freehand daemon stop` to shut it down.", code="persistent_daemon")
            if hub.busy() and not force:
                raise ApiError(409, "Something is running here.")
            hub.on_shutdown()
            return {"ok": True}
        if parts == ["api", "assistant", "session"]:
            c = hub.ensure_assistant_session(reset=data.get("reset") is True)
            return {"id": c.dir.name, "state": c.state()}
        if parts == ["api", "assistant", "workers"]:
            from freehand.assistant.workers import WorkerError
            origin_sid = str(data.get("origin_session_id") or "")
            origin_platform = str(data.get("origin_platform") or "")
            origin_chat_id = str(data.get("origin_chat_id") or "")
            origin_reply_to = str(data.get("origin_reply_to") or "")
            with hub.lock:
                origin_ctrl = hub.controllers.get(origin_sid) if origin_sid else None
            if origin_ctrl is not None and not (origin_platform and origin_chat_id):
                active_origin = origin_ctrl.active_origin()
                if active_origin:
                    origin_platform = origin_platform or str(active_origin.get("platform") or "")
                    origin_chat_id = origin_chat_id or str(active_origin.get("chat_id") or "")
                    origin_reply_to = origin_reply_to or str(active_origin.get("reply_to") or "")
            raw_cwd = data.get("cwd")
            if not raw_cwd and origin_ctrl is not None:
                raw_cwd = str(origin_ctrl.cwd)
            try:
                rec = hub.workers.spawn(
                    str(data.get("prompt") or data.get("task") or ""),
                    title=str(data.get("title") or ""),
                    cwd=raw_cwd,
                    origin_platform=origin_platform,
                    origin_chat_id=origin_chat_id,
                    origin_reply_to=origin_reply_to,
                    origin_session_id=origin_sid,
                    handback=data.get("handback"),
                    model=data.get("model"),
                    provider=data.get("provider"),
                    max_turns=data.get("max_turns"),
                    max_cost_usd=data.get("max_cost_usd"),
                )
            except (WorkerError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
            return {"worker": rec, "id": rec["id"], "status": rec["status"], "session_id": rec["session_id"]}
        if len(parts) == 5 and parts[:3] == ["api", "assistant", "workers"] and parts[4] == "send":
            from freehand.assistant.workers import WorkerError, WorkerNotFoundError
            try:
                return hub.workers.send(parts[3], str(data.get("message") or data.get("text") or ""))
            except WorkerNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except (WorkerError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if len(parts) == 5 and parts[:3] == ["api", "assistant", "workers"] and parts[4] == "cancel":
            from freehand.assistant.workers import WorkerError, WorkerNotFoundError
            try:
                return hub.workers.cancel(parts[3])
            except WorkerNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except WorkerError as exc:
                raise ApiError(400, str(exc)) from None
        if parts == ["api", "assistant", "schedules"]:
            from freehand.assistant.scheduler import ScheduleError
            try:
                rec = hub.scheduler.add_schedule(
                    name=str(data.get("name") or ""),
                    kind=str(data.get("kind") or ""),
                    prompt=str(data.get("prompt") or ""),
                    expr=str(data.get("expr") or data.get("cron") or ""),
                    interval_s=data.get("interval_s"),
                    run_at=data.get("run_at"),
                    watch_path=str(data.get("watch_path") or ""),
                    check_cmd=str(data.get("check_cmd") or ""),
                    require_output=bool(data.get("require_output", False)),
                    check_timeout_s=float(data.get("check_timeout_s") or 30.0),
                    target=str(data.get("target") or "worker"),
                    handback=data.get("handback"),
                    cwd=data.get("cwd"),
                    model=data.get("model"),
                    provider=data.get("provider"),
                    max_turns=data.get("max_turns"),
                    max_cost_usd=data.get("max_cost_usd"),
                    notify_platform=str(data.get("notify_platform") or ""),
                    notify_chat_id=str(data.get("notify_chat_id") or ""),
                    metadata=data.get("metadata") if isinstance(data.get("metadata"), dict) else None,
                    enabled=data.get("enabled", True) is not False,
                )
            except (ScheduleError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
            if rec.get("enabled") and rec.get("kind") != "webhook":
                hub.scheduler.start()
            return {"schedule": rec, "id": rec["id"]}
        if parts == ["api", "assistant", "schedules", "install-reflection"]:
            return hub.scheduler.install_reflection_presets()
        if parts == ["api", "assistant", "schedules", "install-living"]:
            res = hub.scheduler.install_living_presets(enable=data.get("enable") is True)
            if res.get("enabled"):
                hub.scheduler.start()
            return res
        if len(parts) == 5 and parts[:3] == ["api", "assistant", "schedules"]:
            from freehand.assistant.scheduler import ScheduleError, ScheduleNotFoundError
            sched_id, action = parts[3], parts[4]
            try:
                if action == "enable":
                    rec = hub.scheduler.set_enabled(sched_id, True)
                    if rec.get("kind") != "webhook":
                        hub.scheduler.start()
                    return {"schedule": rec}
                if action == "disable":
                    return {"schedule": hub.scheduler.set_enabled(sched_id, False)}
                if action == "handback":
                    raw_hb = data.get("handback")
                    if raw_hb is None or (isinstance(raw_hb, str) and not raw_hb.strip()):
                        raise ApiError(400, "handback mode is required.")
                    return {"schedule": hub.scheduler.set_handback(sched_id, raw_hb)}
                if action == "delete":
                    return hub.scheduler.delete_schedule(sched_id)
                if action == "run":
                    return hub.scheduler.trigger_schedule(
                        sched_id,
                        trigger_kind="manual",
                        payload=data.get("payload"),
                        force=data.get("force") is True,
                        wait=data.get("wait") is True,
                        timeout=float(data.get("timeout") or 120.0),
                    )
            except ScheduleNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except (ScheduleError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if len(parts) == 4 and parts[:3] == ["api", "assistant", "webhooks"]:
            from freehand.assistant.scheduler import ScheduleError, ScheduleNotFoundError
            raw_timeout = data.get("timeout")
            try:
                wait_timeout = 60.0 if raw_timeout is None else float(raw_timeout)
            except (TypeError, ValueError):
                raise ApiError(400, "Invalid webhook timeout.") from None
            if not math.isfinite(wait_timeout):
                wait_timeout = 60.0
            wait_timeout = max(1.0, min(wait_timeout, WEBHOOK_WAIT_TIMEOUT_MAX_S))
            try:
                return hub.scheduler.trigger_schedule(
                    parts[3],
                    trigger_kind="webhook",
                    payload=data,
                    wait=data.get("wait") is True,
                    timeout=wait_timeout,
                )
            except ScheduleNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except (ScheduleError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if parts == ["api", "assistant", "notify"]:
            msg_text = str(data.get("message") or data.get("text") or "").strip()
            if not msg_text:
                raise ApiError(400, "Message must not be empty.")
            gateway = getattr(hub, "gateway", None)
            if gateway is None:
                raise ApiError(409, "Gateway is not active.", code="gateway_inactive")
            raw_in_thread = data.get("reply_in_thread")
            reply_in_thread = bool(raw_in_thread) if raw_in_thread is not None else None
            raw_mentions = data.get("mentions")
            if raw_mentions is not None and not isinstance(raw_mentions, (list, tuple, str, dict)):
                raise ApiError(400, "mentions must be a list, string, or object.")
            as_text = bool(data.get("as_text")) or str(data.get("msg_type") or "").strip().lower() == "text"
            res = gateway.notify_owner(
                msg_text,
                platform=str(data.get("platform") or ""),
                channel=str(data.get("channel") or ""),
                chat_id=str(data.get("chat_id") or data.get("chat") or ""),
                subject=str(data.get("subject") or ""),
                reply_to=str(data.get("reply_to") or ""),
                reply_in_thread=reply_in_thread,
                as_text=as_text,
                mentions=raw_mentions or (),
                allow_self_mention=bool(data.get("allow_self_mention")),
            )
            if not res.get("delivered"):
                if res.get("error_code") == "invalid_request":
                    raise ApiError(
                        400,
                        str(res.get("error") or "Invalid notification request."),
                        code="invalid_request",
                    )
                raise ApiError(
                    409,
                    str(res.get("error") or "Notification could not be delivered."),
                    code="not_delivered",
                )
            return res
        if parts == ["api", "assistant", "ideas"]:
            from freehand.assistant.ideas import IdeaError
            try:
                rec = hub.ideas.add(
                    str(data.get("title") or ""),
                    body=str(data.get("body") or ""),
                    tags=data.get("tags") or (),
                    priority=data.get("priority", 3),
                    status=str(data.get("status") or "open"),
                    source=str(data.get("source") or "api"),
                )
            except IdeaError as exc:
                raise ApiError(400, str(exc)) from None
            return {"idea": rec, "id": rec["id"]}
        if parts == ["api", "assistant", "rsi", "run"]:
            from freehand.assistant.rsi import RsiError
            try:
                return hub.rsi.run_experiment(
                    str(data.get("hypothesis") or ""),
                    repo_path=data.get("repo_path") or data.get("repo"),
                    mode=data.get("mode"),
                    source=str(data.get("source") or "manual"),
                    eval_cmd=str(data.get("eval_cmd") or ""),
                    model=data.get("model"),
                    provider=data.get("provider"),
                    max_turns=data.get("max_turns"),
                    max_cost_usd=data.get("max_cost_usd"),
                    allow_protected=data.get("allow_protected") is True,
                    no_restart=data.get("no_restart") is True,
                    wait=data.get("wait") is True,
                    timeout=float(data.get("timeout") or 300.0),
                )
            except (RsiError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if parts == ["api", "assistant", "providers", "use"]:
            from freehand.assistant.providers import ProviderError, ProviderNotFoundError
            name = str(data.get("name") or data.get("profile") or "").strip()
            model = str(data.get("model") or "").strip() or None
            effort = str(data["effort"]).strip() if "effort" in data and data.get("effort") is not None else None
            engine = str(data["engine"]).strip() if "engine" in data and data.get("engine") is not None else None
            try:
                bridge_url = f"{hub.url}/api/bridge/v1" if hub.url else ""
                profile, overrides = hub.providers.use_profile(
                    name,
                    model=model,
                    effort=effort,
                    engine=engine,
                    bridge_url=bridge_url,
                    bridge_token=hub.bridge_token if bridge_url else "",
                )
            except ProviderNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except ProviderError as exc:
                raise ApiError(400, str(exc)) from None
            hot_switched = False
            deferred = False
            hub.fallback_state.clear()
            from freehand.assistant import home as assistant_home
            sid = assistant_home.get_canonical_session_id()
            ctrl = hub.controllers.get(sid) if sid else None
            if ctrl is not None:
                try:
                    sw = ctrl.apply_provider_profile(overrides)
                    hot_switched = not sw.get("deferred")
                    deferred = bool(sw.get("deferred"))
                except ControlError as exc:
                    raise ApiError(409, str(exc)) from None
            return {"ok": True, "profile": profile, "hot_switched": hot_switched, "deferred": deferred}
        if parts == ["api", "assistant", "providers", "fallbacks"]:
            from freehand.assistant.providers import ProviderError, ProviderNotFoundError
            try:
                if data.get("clear") is True:
                    res = hub.providers.clear_fallbacks()
                    hub.fallback_state.clear()
                else:
                    raw_fb = data.get("fallbacks")
                    if not isinstance(raw_fb, list):
                        raise ProviderError("fallbacks must be a list of profile names.")
                    cooldown = data.get("cooldown_seconds")
                    res = hub.providers.set_fallbacks(
                        [str(x) for x in raw_fb],
                        cooldown_seconds=float(cooldown) if cooldown is not None else None,
                    )
            except ProviderNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except (ProviderError, ValueError, TypeError) as exc:
                raise ApiError(400, str(exc)) from None
            return {"ok": True, **res, "fallback_state": hub.fallback_state.status()}
        if parts == ["api", "assistant", "providers", "test"]:
            from freehand.assistant import providers as asst_providers
            from freehand.assistant.providers import ProviderError, ProviderNotFoundError
            name = str(data.get("name") or data.get("profile") or "").strip()
            model = str(data.get("model") or "").strip() or None
            try:
                return asst_providers.test_profile(name, model=model)
            except ProviderNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except ProviderError as exc:
                raise ApiError(400, str(exc)) from None
        if parts == ["api", "assistant", "rsi", "veto"]:
            from freehand.assistant.rsi import RsiError
            try:
                return hub.rsi.veto_last_code_change(
                    repo_path=data.get("repo_path") or data.get("repo"),
                    dry_run=data.get("dry_run") is True,
                    no_restart=data.get("no_restart") is True,
                    health_timeout_s=float(data.get("timeout") or 30.0),
                    detach=(data.get("detach", True) is not False and data.get("dry_run") is not True
                            and data.get("no_restart") is not True),
                )
            except (RsiError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if len(parts) == 5 and parts[:3] == ["api", "assistant", "rsi"]:
            from freehand.assistant.rsi import RsiError, RsiNotFoundError
            exp_id, action = parts[3], parts[4]
            try:
                if action == "verify":
                    return hub.rsi.verify_experiment(
                        exp_id,
                        eval_cmd=str(data.get("eval_cmd") or ""),
                        allow_protected=data.get("allow_protected") is True,
                    )
                if action == "promote":
                    return hub.rsi.promote_experiment(
                        exp_id,
                        no_restart=data.get("no_restart") is True,
                        health_timeout_s=float(data.get("timeout") or 30.0),
                        health_cmd=str(data.get("health_cmd") or ""),
                        detach=(data.get("detach", True) is not False and data.get("no_restart") is not True),
                    )
                if action == "reject":
                    return hub.rsi.reject_experiment(exp_id, reason=str(data.get("reason") or ""))
            except RsiNotFoundError as exc:
                raise ApiError(404, str(exc), code="not_found") from None
            except (RsiError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if len(parts) >= 3 and parts[:2] == ["api", "gateway"]:
            from freehand.gateway.security import ChannelStore
            store = hub.gateway.store if hub.gateway is not None else ChannelStore()
            action = parts[2]
            if action == "approve" and len(parts) == 3:
                try:
                    return store.approve_code(str(data.get("code") or ""),
                                              platform=str(data.get("platform") or ""),
                                              user_id=str(data.get("user_id") or ""))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
            if action == "allow" and len(parts) == 3:
                try:
                    added = store.allow_owner(str(data.get("platform") or ""), str(data.get("user_id") or ""))
                    return {"ok": True, "added": added}
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
            if action == "revoke" and len(parts) == 3:
                removed = store.revoke_owner(str(data.get("platform") or ""), str(data.get("user_id") or ""))
                return {"ok": True, "removed": removed}
            if action == "bind" and len(parts) == 3:
                try:
                    return store.bind_chat(str(data.get("platform") or ""), str(data.get("chat_id") or ""),
                                           str(data.get("mode") or ""), path=data.get("path"))
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
            if action == "unbind" and len(parts) == 3:
                removed = store.unbind_chat(str(data.get("platform") or ""), str(data.get("chat_id") or ""))
                return {"ok": True, "removed": removed}
            if action == "reload" and len(parts) == 3:
                if hub.gateway is None:
                    raise ApiError(409, "Gateway is not active.", code="gateway_inactive")
                return hub.gateway.reload()
            if action == "secret-card" and len(parts) == 3:
                if hub.gateway is None:
                    raise ApiError(409, "Gateway is not active.", code="gateway_inactive")
                raw_notify = data.get("notify_on_save")
                notify_on_save = True if raw_notify is None else bool(raw_notify)
                try:
                    return hub.gateway.send_secret_card(
                        kind=str(data.get("kind") or "provider"),
                        target=str(data.get("target") or ""),
                        chat_id=str(data.get("chat_id") or data.get("chat") or ""),
                        owner_open_id=str(data.get("owner_open_id") or ""),
                        note=str(data.get("note") or ""),
                        notify_on_save=notify_on_save,
                    )
                except ValueError as exc:
                    raise ApiError(400, str(exc)) from None
                except Exception as exc:  # noqa: BLE001
                    raise ApiError(409, str(exc), code="secret_card_failed") from None
            if parts[2:] == ["local", "inbound"]:
                local = hub.gateway.local_adapter() if hub.gateway is not None else None
                if local is None:
                    raise ApiError(409, "Local gateway adapter is not active.", code="gateway_inactive")
                wait = data.get("wait") is True
                timeout = float(data.get("timeout") or 60.0)
                return local.submit(data, wait=wait, timeout=timeout)
        if parts == ["api", "trust"]:
            session.set_trust(hub.folder(data.get("cwd")), bool(data.get("trusted")))
            return {"ok": True}
        if parts == ["api", "sessions"]:
            return {"id": hub.create(hub.location(data), data.get("worktree")).dir.name}
        if parts == ["api", "projects"]:
            return {"path": hub.list_project(data.get("path"), not data.get("remove"))}
        if parts == ["api", "additional-directories"]:
            cwd, project = hub.file_search_location(data)
            if cwd is None or project is None:
                raise ApiError(400, "Open a project to manage additional folders.")
            raw, remove = data.get("path"), data.get("remove", False)
            if not isinstance(raw, str) or not isinstance(remove, bool):
                raise ApiError(400, "Which folder?")
            try:
                directories = session.set_additional_directory(project, cwd, raw, remove=remove)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            return {"directories": [str(p) for p in directories]}
        if parts == ["api", "settings"]:
            key, value = str(data.get("key")), data.get("value")
            if (key not in SETTINGS or value not in SETTINGS[key]
                    or (key in ("progress_updates", "next_question")
                        and value is not None and type(value) is not bool)):
                raise ApiError(400, f"{key} cannot be set to that here.")
            if value is None:
                kept = session.read_settings()
                kept.pop(key, None)
                session.write_settings(kept)
            else:
                session.save_setting(key, value)
            return hub.settings(hub.location(data))
        if parts == ["api", "login"]:
            if data.get("service") == "chatgpt":
                return {"signin": hub.sign_in()}
            if data.get("service") == "copilot":
                return {"signin": hub.sign_in_copilot(data.get("allow_plaintext") is True)}
            hub.save_key(str(data.get("service")), str(data.get("key") or ""),
                         make_default=bool(data.get("default")))
            return hub.settings(hub.location(data))
        if parts == ["api", "provider"]:
            hub.use_service(str(data.get("service") or ""))
            return hub.settings(hub.location(data))
        if parts == ["api", "logout"]:
            hub.sign_out(str(data.get("service")))
            return hub.settings(hub.location(data))
        if parts == ["api", "mcp"]:
            name, raw = str(data.get("name") or ""), session.read_settings().get("mcp_servers")
            raw = raw if isinstance(raw, dict) else {}
            if data.get("remove"):
                session.save_setting("mcp_servers", {k: v for k, v in raw.items() if k != name})
                return hub.settings(hub.location(data))
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ApiError(400, "A server's name is letters, digits, `_`, `.` and `-`.")
            if "command_line" in data or "pairs_line" in data:
                argv, pairs = workbench.parse_mcp(str(data.get("command_line") or ""),
                                                   str(data.get("pairs_line") or ""))
                data = {**data, "argv": argv, "pairs": pairs}
            pairs = {k: v for k, v in (data.get("pairs") or {}).items() if isinstance(k, str) and isinstance(v, str)}
            if str(data.get("url") or "").startswith(("http://", "https://")):
                spec: dict[str, Any] = {"url": str(data["url"]), **({"headers": pairs} if pairs else {})}
            elif isinstance(data.get("argv"), list) and data["argv"] and all(isinstance(a, str) for a in data["argv"]):
                spec = {"command": data["argv"][0], "args": data["argv"][1:], **({"env": pairs} if pairs else {})}
            else:
                raise ApiError(400, "Give the command that starts the server, or its http(s) address.")
            session.save_setting("mcp_servers", {**raw, name: spec})
            return hub.settings(hub.location(data))
        if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
            c, action = hub.controller(parts[2]), parts[3]
            if action == "file-action":
                path = linked_file(c, data.get("path", ""))
                action = str(data.get("action", ""))
                url = hub.html_previews.url(path) if action == "browser" and path.suffix.lower() in HTML_FILES else ""
                linked_file_action(path, action, browser_url=url, editor=str(data.get("editor", "code")))
                return {"ok": True}
            if action == "message":
                images = []
                for img in (data.get("images") or [])[:IMAGES_MAX]:
                    try:
                        raw = base64.b64decode(str(img.get("data") or ""), validate=True)
                    except (binascii.Error, ValueError, AttributeError):
                        raise ApiError(400, "An image could not be read.") from None
                    if len(raw) > IMAGE_MAX:
                        raise ApiError(413, f"{img.get('name') or 'An image'} is larger than 4 MB.")
                    images.append((str(img.get("name") or "image"), raw))
                images += hub.pictures(c, data.get("pictures"))       # kept with the session: sent once more
                mode = data.get("mode", "steer")
                if mode not in ("steer", "queue"):
                    raise ApiError(400, "Message mode must be steer or queue.")
                return {"result": c.send(hub.expand(c, str(data.get("text") or "")),
                                         images[:IMAGES_MAX], mode=mode)}
            if action == "shell":
                return c.shell(str(data.get("command") or ""), share=data.get("share") is not False)
            if action == "revert-files":
                paths = data.get("paths")
                if not (isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths)):
                    raise ApiError(400, "Choose the files to put back.")
                return c.revert_files(paths)
            if action == "put-back":
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                return {**c.put_back(), "state": c.state()}
            if action == "undo":
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                return {**c.undo(), "state": c.state()}
            if action == "rewind":
                c.idle()
                if data.get("what") in ("code", "both"):
                    try:
                        hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                    except (ControlError, workbench.WorkbenchError):
                        raise ApiError(409, "Another conversation is working in this folder. "
                                       "Uncheck ‘Revert file changes’ to undo the conversation only, "
                                       "or stop that conversation first.", code="folder_busy") from None
                n = int(data.get("n", -1))
                asked = [e for e in history(c.dir) if e["type"] == "user" and e.get("n") == n]
                done = c.rewind(n, str(data.get("what")), force=data.get("force") is True)
                # the message's images, for the input (or to send again): they stay in the session's folder
                pictures = asked[0].get("pictures", []) if asked and done["conversation"] else []
                return {**done, "pictures": pictures, "state": c.state(), "history": history(c.dir)}
            if action == "flag":
                name = str(data.get("name"))
                if name not in ("pinned", "archived"):
                    raise ApiError(400, "A session is pinned or archived.")
                hub.flag(parts[2], name, bool(data.get("on")))
                return {"state": c.state()}
            if action == "branch":
                return {"id": c.branch(int(data.get("n", -1))).name}
            if action == "delete":
                hub.remove(parts[2])
                return {"ok": True}
            if action == "interrupt":
                c.interrupt()
                return {"ok": True}
            if action == "answer":
                if "answers" not in data:
                    raise ControlError("An answer or explicit skip is required.")
                c.answer(str(data.get("id") or ""), data["answers"])
                return {"ok": True}
            if action == "unqueue":
                c.unqueue(str(data.get("text") or ""), queue_id=str(data.get("queue_id") or ""))
                return {"state": c.state()}
            if action == "suggestion":
                return c.suggest(str(data.get("turn") or ""), cancel=data.get("cancel") is True)
            if action == "config":
                c.configure(str(data.get("key")), data.get("value"))
                return {"state": c.state()}
            if action == "title":
                session.set_title(c.dir, " ".join(str(data.get("title") or "").split())[:200])
                c.emit({"type": "title", "title": c.state().get("title") or ""})   # the other tabs
                return {"state": c.state()}
        raise ApiError(404, "Not found.")


def make_server(
    cwd: Path,
    port: int = 0,
    *,
    token: str | None = None,
    persistent: bool = False,
    start_gateway: bool = False,
) -> tuple[ThreadingHTTPServer, Hub]:
    from freehand.assistant import home as assistant_home

    if persistent or start_gateway:
        assistant_home.AssistantHome().load_secrets_env(override=False)
    hub = Hub(cwd, token=token, persistent=persistent)
    handler = type("FreehandHandler", (Handler,), {"hub": hub})
    # Bind the HTTP socket before starting gateway threads so port conflicts fail cleanly without leaks.
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    hub.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    if start_gateway:
        from freehand.gateway.manager import GatewayManager
        hub.gateway = GatewayManager(hub)
        try:
            hub.gateway.start()
        except Exception:
            with contextlib.suppress(Exception):
                hub.gateway.stop()
            with contextlib.suppress(Exception):
                httpd.server_close()
            raise
    from freehand.assistant import sub_bridge
    bridge_base = f"{hub.url}/api/bridge/v1"
    sub_bridge.set_active_hub_bridge(bridge_base, hub.bridge_token)
    server_url = address(httpd, hub)
    hub_state_path = auth.home() / "hub.json"
    try:
        assistant_home.atomic_write_json(
            hub_state_path,
            {"url": server_url, "token": hub.token, "bridge_token": hub.bridge_token, "pid": os.getpid()},
            mode=0o600,
        )
    except OSError:
        pass
    hub.workers.reconcile_on_startup()
    hub.scheduler.reconcile_on_startup()
    hub.budget.reconcile_on_startup()
    if persistent or start_gateway:
        hub.scheduler.start()
    close = httpd.server_close

    def close_workbench() -> None:
        sub_bridge.clear_active_hub_bridge(bridge_base)
        sub_bridge.shutdown_subscription_bridge()
        hub.scheduler.shutdown()
        hub.workers.shutdown()
        if hub.gateway is not None:
            hub.gateway.stop()
        for controller in list(hub.controllers.values()):
            controller.close()
        hub.workbench.close()
        hub.html_previews.close()
        try:
            saved = json.loads(hub_state_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("url") == server_url:
                hub_state_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        close()

    httpd.server_close = close_workbench
    return httpd, hub


def address(httpd: ThreadingHTTPServer, hub: Hub) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/?token={hub.token}"
