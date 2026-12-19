"""Attach the CLI to a running Hub session over local HTTP + SSE without taking session.lock."""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, TextIO

from freehand import daemon, session


class AttachError(RuntimeError):
    """Raised when the CLI cannot attach to or communicate with the running Hub."""


class HubClient:
    """Thin stdlib HTTP + SSE client talking to the local FreeHand Hub."""

    def __init__(self, url: str, token: str) -> None:
        self.base = url.split("/?", 1)[0].rstrip("/")
        self.token = token

    def request(self, path: str, body: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers=headers,
            method="GET" if data is None else "POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw).get("error") or raw
            except ValueError:
                msg = raw
            raise AttachError(f"Hub error (HTTP {exc.code}): {msg}") from None
        except OSError as exc:
            raise AttachError(f"Could not reach Hub at {self.base}: {exc}") from None

    def stream_events(
        self,
        sid: str,
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> None:
        last_id: str | None = None
        while not stop_event.is_set():
            headers = {"Authorization": f"Bearer {self.token}"}
            if last_id is not None:
                headers["Last-Event-ID"] = last_id
            req = urllib.request.Request(f"{self.base}/api/sessions/{sid}/events", headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=60.0) as resp:
                    cur_id: str | None = None
                    data_lines: list[str] = []
                    for raw_line in resp:
                        if stop_event.is_set():
                            return
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line:
                            if data_lines:
                                if cur_id is not None:
                                    last_id = cur_id
                                try:
                                    ev = json.loads("\n".join(data_lines))
                                except ValueError:
                                    ev = None
                                if isinstance(ev, dict):
                                    on_event(ev)
                            cur_id = None
                            data_lines = []
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("id:"):
                            cur_id = line[3:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip(" "))
            except OSError:
                if stop_event.is_set():
                    return
                stop_event.wait(0.5)


def _read_hub_state() -> dict[str, Any] | None:
    from freehand.runtime import auth
    try:
        state = json.loads((auth.home() / "hub.json").read_text(encoding="utf-8"))
        return state if isinstance(state, dict) and state.get("url") and state.get("token") else None
    except (FileNotFoundError, ValueError, OSError):
        return None


def discover_hub() -> HubClient:
    for state in (daemon.read_state(), _read_hub_state()):
        if state is not None and daemon.ping(state) is not None:
            return HubClient(str(state["url"]), str(state["token"]))
    raise AttachError("No running FreeHand daemon found. Start one with `freehand daemon start`.")


def resolve_session_id(client: HubClient, target: str | None) -> str:
    wanted = (target or "").strip()
    if not wanted:
        res = client.request("/api/assistant/session", {})
        return str(res["id"])
    try:
        client.request(f"/api/sessions/{wanted}?history=recent")
        return wanted
    except AttachError:
        found = session.find(wanted)
        if found is None:
            raise AttachError(f"No session matches {wanted!r}.") from None
        return found.name


def _format_history_line(item: dict[str, Any]) -> str | None:
    kind = item.get("type")
    if kind == "user":
        prefix = "[queued] " if item.get("queued") else ""
        return f"> {prefix}{str(item.get('text') or '').strip()}"
    if kind == "assistant":
        text = str(item.get("text") or "").strip()
        return text if text else None
    if kind == "tool":
        name = item.get("name") or "tool"
        status = item.get("status") or ("ok" if item.get("ok") else "error")
        return f"[{name}: {status}]"
    if kind == "turn_end" and item.get("status") not in ("replied", "done", ""):
        return f"[turn {item.get('status')}: {item.get('summary') or ''}]".strip()
    return None


def _print_history(history: list[dict[str, Any]], out: TextIO, *, limit: int = 8) -> None:
    lines: list[str] = []
    for entry in history[-limit:]:
        rendered = _format_history_line(entry)
        if rendered:
            lines.append(rendered)
    if lines:
        out.write("--- recent history ---\n")
        for line in lines:
            out.write(line + "\n")
        out.write("----------------------\n")
        out.flush()


def _handle_local_command(
    client: HubClient,
    sid: str,
    line: str,
    out: TextIO,
) -> tuple[bool, bool]:
    """Handle attach-mode slash commands. Returns (handled, should_quit)."""
    stripped = line.strip()
    if not stripped.startswith("/"):
        return False, False
    parts = stripped.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/quit", "/exit", "/detach"):
        return True, True
    if cmd == "/help":
        out.write(
            "Attach commands: /help, /status, /stop, /model [name], /history, /quit (detach)\n"
        )
        out.flush()
        return True, False
    if cmd == "/status":
        data = client.request(f"/api/sessions/{sid}?history=recent")
        st = data.get("state") or {}
        out.write(
            f"session={st.get('id')} busy={st.get('busy')} "
            f"model={st.get('model')} provider={st.get('provider')} cwd={st.get('cwd')}\n"
        )
        out.flush()
        return True, False
    if cmd == "/stop":
        client.request(f"/api/sessions/{sid}/interrupt", {})
        out.write("[stop requested]\n")
        out.flush()
        return True, False
    if cmd == "/model":
        if not arg:
            data = client.request(f"/api/sessions/{sid}?history=recent")
            st = data.get("state") or {}
            out.write(f"model={st.get('model')} provider={st.get('provider')}\n")
        else:
            res = client.request(f"/api/sessions/{sid}/config", {"key": "model", "value": arg})
            st = res.get("state") or {}
            out.write(f"model set to {arg}" + (" (pending turn end)\n" if st.get("busy") else "\n"))
        out.flush()
        return True, False
    if cmd == "/history":
        data = client.request(f"/api/sessions/{sid}?history=recent")
        _print_history(data.get("history") or [], out, limit=20)
        return True, False
    return False, False


def run(
    target: str | None = None,
    *,
    task: str | None = None,
    as_json: bool = False,
    client: HubClient | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    timeout: float = 300.0,
) -> int:
    """Attach to a running Hub session in one-shot (-p) or interactive mode."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    inp = stdin or sys.stdin
    try:
        hub_client = client or discover_hub()
        sid = resolve_session_id(hub_client, target)
        snapshot = hub_client.request(f"/api/sessions/{sid}?history=recent")
    except AttachError as exc:
        err.write(f"{exc}\n")
        return 1

    state = snapshot.get("state") or {}
    history = snapshot.get("history") or []
    one_shot = task is not None
    if one_shot and task.strip() == "-":
        task = inp.read()

    if not one_shot:
        out.write(
            f"Attached to {sid} ({state.get('title') or 'untitled'}) "
            f"model={state.get('model')} cwd={state.get('cwd')}\n"
            "Type /help for commands, Ctrl-D or /quit to detach (session keeps running).\n"
        )
        _print_history(history, out)

    stop_event = threading.Event()
    hello_ready = threading.Event()
    turn_done = threading.Event()
    lock = threading.Lock()
    status_box = {"error": False, "busy": bool(state.get("busy")), "streamed": False, "sent": False}
    last_text: list[str] = []

    def on_event(ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if as_json and one_shot:
            if kind != "hello":
                out.write(json.dumps(ev, ensure_ascii=False) + "\n")
                out.flush()
        with lock:
            if kind == "hello":
                status_box["busy"] = bool((ev.get("state") or {}).get("busy"))
                hello_ready.set()
                return
            if kind == "user":
                status_box["busy"] = True
                if not as_json and not one_shot:
                    out.write(f"\n> {ev.get('text') or ''}\n")
                    out.flush()
            elif kind == "text":
                delta = str(ev.get("delta") or "")
                last_text.append(delta)
                status_box["streamed"] = True
                if not as_json:
                    out.write(delta)
                    out.flush()
            elif kind == "tool_start":
                if not as_json:
                    args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
                    cmd = str(args.get("command") or args.get("description") or "").strip().splitlines()
                    preview = f" {cmd[0][:80]}" if cmd else ""
                    target_stream = err if one_shot else out
                    target_stream.write(f"\n[{ev.get('name')}{preview}]\n")
                    target_stream.flush()
            elif kind == "tool_end":
                if not as_json:
                    target_stream = err if one_shot else out
                    status_label = ev.get("status") or ("ok" if ev.get("ok") else "err")
                    target_stream.write(f"[{ev.get('name')}: {status_label}]\n")
                    target_stream.flush()
            elif kind == "stopping":
                if not as_json:
                    (err if one_shot else out).write("\n[stopping...]\n")
                    (err if one_shot else out).flush()
            elif kind == "turn_end":
                st = str(ev.get("status") or "")
                if st == "error":
                    status_box["error"] = True
                    if not as_json:
                        err.write(f"\n[error: {ev.get('summary') or 'turn failed'}]\n")
                        err.flush()
                elif not as_json and last_text:
                    out.write("\n")
                    out.flush()
                elif not as_json and ev.get("summary") and st not in ("replied", "done"):
                    (err if one_shot else out).write(f"\n[{st}: {ev.get('summary')}]\n")
                    (err if one_shot else out).flush()
                last_text.clear()
            elif kind == "idle":
                status_box["busy"] = False
                if status_box["sent"] or not one_shot:
                    turn_done.set()

    stream_thread = threading.Thread(
        target=hub_client.stream_events,
        args=(sid, on_event, stop_event),
        name="freehand-attach-sse",
        daemon=True,
    )
    stream_thread.start()
    hello_ready.wait(timeout=5.0)

    try:
        if one_shot:
            prompt = (task or "").strip()
            if not prompt:
                err.write("No task provided.\n")
                return 2
            handled, _ = _handle_local_command(hub_client, sid, prompt, out)
            if handled:
                return 0
            try:
                res = hub_client.request(f"/api/sessions/{sid}/message", {"text": prompt, "mode": "steer"})
            except AttachError as exc:
                err.write(f"{exc}\n")
                return 1
            with lock:
                status_box["sent"] = True
            if res.get("result") == "queued" and not as_json:
                err.write("[steered into running turn]\n")
                err.flush()
            finished = turn_done.wait(timeout=max(1.0, float(timeout)))
            if not finished:
                err.write("Timed out waiting for turn to finish.\n")
                return 1
            return 1 if status_box["error"] else 0

        if inp.isatty() and stdout is None and stdin is None:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.patch_stdout import patch_stdout

            prompt_session: Any = PromptSession()
            with patch_stdout(raw=True):
                while True:
                    try:
                        line = prompt_session.prompt("attach> ")
                    except KeyboardInterrupt:
                        if status_box["busy"]:
                            try:
                                hub_client.request(f"/api/sessions/{sid}/interrupt", {})
                                out.write("[stop requested]\n")
                                out.flush()
                            except AttachError as exc:
                                err.write(f"{exc}\n")
                        continue
                    except EOFError:
                        break
                    if not line.strip():
                        continue
                    try:
                        handled, quit_now = _handle_local_command(hub_client, sid, line, out)
                        if quit_now:
                            break
                        if handled:
                            continue
                        hub_client.request(f"/api/sessions/{sid}/message", {"text": line, "mode": "steer"})
                    except AttachError as exc:
                        err.write(f"{exc}\n")
        else:
            for raw in inp:
                line = raw.rstrip("\r\n")
                if not line.strip():
                    continue
                try:
                    handled, quit_now = _handle_local_command(hub_client, sid, line, out)
                    if quit_now:
                        break
                    if handled:
                        continue
                    with lock:
                        turn_done.clear()
                        status_box["sent"] = True
                    hub_client.request(f"/api/sessions/{sid}/message", {"text": line, "mode": "steer"})
                    turn_done.wait(timeout=max(1.0, float(timeout)))
                except AttachError as exc:
                    err.write(f"{exc}\n")
            time.sleep(0.05)
    finally:
        stop_event.set()
        stream_thread.join(timeout=2.0)
    return 0
