"""The browser interface's server kept running in the background, for the desktop app.

Quitting the app (or closing its window) leaves the server, and every turn running in it, going; opening the app
again finds the server through ~/.freehand/web.json and shows the same page. The server ends by itself once nothing
has run in it and no page has been open for IDLE_S. A server of an older build is replaced when it is idle, and
kept (and used) while it is working, so an update never cuts a running turn.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from freehand import net
from freehand.runtime import auth, osutil, pylaunch

# a server with nothing running and no page open this long ends (FREEHAND_WEB_IDLE_S: for tests)
IDLE_S = float(os.environ.get("FREEHAND_WEB_IDLE_S") or 600)
START_TIMEOUT_S = 45.0
_PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _daemon_env(persistent: bool, start_gateway: bool) -> dict[str, str]:
    """Return child env for daemon spawn, stripping proxies and sanitizing PATH for persistent/gateway runs."""
    env = pylaunch.child_env()
    if not persistent and not start_gateway:
        return env
    keep_proxy = os.environ.get("FREEHAND_DAEMON_KEEP_PROXY", "").strip().lower() in ("1", "true", "yes", "on")
    if not keep_proxy:
        for var in _PROXY_ENV_VARS:
            env.pop(var, None)
    from freehand.gateway import service as gw_service
    env["PATH"] = gw_service.build_service_path(env.get("PATH"), platform=gw_service.resolve_platform("auto"))
    return env


def state_path() -> Path:
    return auth.home() / "web.json"


def build_id() -> str:
    """What this installation's code is: changes with any file of the package, unlike the version number."""
    if os.environ.get("FREEHAND_WEB_BUILD"):          # for tests: two builds without two installations
        return os.environ["FREEHAND_WEB_BUILD"]
    root = Path(__file__).resolve().parent
    h = hashlib.sha256()
    if getattr(sys, "frozen", False):
        with open(sys.executable, "rb") as binary:
            for block in iter(lambda: binary.read(1_000_000), b""):
                h.update(block)
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc",):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def read_state() -> dict[str, Any] | None:
    try:
        state = json.loads(osutil.read_text(state_path()))
        return state if isinstance(state, dict) and state.get("url") and state.get("token") else None
    except (FileNotFoundError, ValueError):
        return None


def _call(state: dict[str, Any], path: str, body: dict[str, Any] | None = None, timeout: float = 3.0) -> Any:
    base = state["url"].split("/?", 1)[0]
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST",
                                 headers={"Authorization": f"Bearer {state['token']}", "Content-Type": "application/json"})
    with net.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def ping(state: dict[str, Any]) -> dict[str, Any] | None:
    """The running server's answer (its build, whether it works), or None when nothing answers there."""
    try:
        return _call(state, "/api/ping")
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return None


def ensure(
    cwd: Path,
    *,
    persistent: bool = False,
    port: int | None = None,
    start_gateway: bool = False,
) -> dict[str, Any]:
    """The address of a background server of this build, started when there is none. {"url", "version", "reused",
    "stale"}: stale when an older build is kept because something is running in it (or it is persistent)."""
    from freehand import __version__
    build = build_id()
    state = read_state()
    answer = ping(state) if state else None
    if answer is not None:
        extra = {"persistent": True} if answer.get("persistent") else {}
        if answer.get("build") == build:
            return {"url": state["url"], "version": __version__, "reused": True, "stale": False, **extra}
        if answer.get("busy") or answer.get("persistent"):
            return {"url": state["url"], "version": answer.get("version"), "reused": True, "stale": True, **extra}
        # Older servers can exit before the shutdown response finishes arriving.
        try:                                              # idle and out of date: replaced
            _call(state, "/api/shutdown", {})
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            # A task started after the ping: keep tracking this server rather than starting a second one.
            return {"url": state["url"], "version": answer.get("version"), "reused": True, "stale": True}
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
            pass
        end = time.time() + 10
        while time.time() < end and ping(state) is not None:
            time.sleep(0.1)
    auth.home().mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = auth.home() / "web.log"
    try:
        if log_path.exists() and log_path.stat().st_size > 5_000_000:
            osutil.replace(log_path, auth.home() / "web.log.1")
    except OSError:
        pass
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    extra_args: list[str] = []
    if persistent:
        extra_args.append("--persistent")
    if start_gateway:
        extra_args.append("--gateway")
    if port is not None:
        extra_args += ["--port", str(int(port))]
    with os.fdopen(log_fd, "ab") as log:
        command = ([sys.executable, "web", "--daemon", *extra_args] if getattr(sys, "frozen", False)
                   else pylaunch.module_command("freehand", "web", "--daemon", *extra_args))
        osutil.popen_detached(command, cwd=str(cwd), stdin=subprocess.DEVNULL,
                              env=_daemon_env(persistent=persistent, start_gateway=start_gateway),
                              stdout=log, stderr=log)
    end = time.time() + START_TIMEOUT_S
    while time.time() < end:
        state = read_state()
        if state and state.get("build") == build and ping(state) is not None:
            extra = {"persistent": True} if state.get("persistent") else {}
            return {"url": state["url"], "version": __version__, "reused": False, "stale": False, **extra}
        time.sleep(0.1)
    detail = ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:]
        if tail:
            detail = ": " + " | ".join(tail)
    except OSError:
        pass
    raise RuntimeError(f"the background server did not start; see {log_path}{detail}")


def stop(*, force: bool = False, timeout: float = 10.0) -> dict[str, Any]:
    """Ask the running background/persistent daemon to shut down and wait until it stops answering."""
    state = read_state()
    if state is None or ping(state) is None:
        return {"stopped": False, "reason": "not running"}
    try:
        _call(state, "/api/shutdown", {"force": bool(force)})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body).get("error") or body
        except ValueError:
            detail = body
        raise RuntimeError(f"Could not stop daemon (HTTP {exc.code}): {detail}") from None
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        pass
    end = time.time() + max(1.0, float(timeout))
    while time.time() < end and ping(state) is not None:
        time.sleep(0.1)
    return {"stopped": ping(state) is None, "pid": state.get("pid")}


def status() -> dict[str, Any]:
    """Return status of the running background/persistent daemon and its gateway (if active)."""
    state = read_state()
    if state is None:
        return {"running": False, "persistent": False}
    answer = ping(state)
    if answer is None:
        return {"running": False, "stale_state": True, "pid": state.get("pid"), "url": state.get("url")}
    gw_status = None
    try:
        gw_status = _call(state, "/api/gateway/status")
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        gw_status = None
    return {
        "running": True,
        "url": state.get("url"),
        "pid": answer.get("pid") or state.get("pid"),
        "version": answer.get("version"),
        "build": answer.get("build"),
        "busy": bool(answer.get("busy")),
        "persistent": bool(answer.get("persistent")),
        "assistant_home": state.get("assistant_home"),
        "gateway": gw_status,
    }


def restart(
    cwd: Path,
    *,
    port: int | None = None,
    start_gateway: bool = True,
    timeout: float = START_TIMEOUT_S,
    use_systemd: bool = True,
    service_label: str = "",
    scope: str = "auto",
    wait_idle: float = 0.0,
    delay: float = 1.0,
) -> dict[str, Any]:
    """Restart the persistent daemon, preserving Linux systemd or macOS launchd ownership.

    When managed by a Linux systemd service, delegates to `systemctl [--user] restart` and
    detaches via `systemd-run [--user]` if called from inside that service's cgroup. When
    managed by a macOS launchd LaunchAgent, delegates to `launchctl kickstart -k` (bootstrapping
    unloaded plists and stopping stale unmanaged daemons first), and spawns a detached helper
    when called from inside the launchd job's own process tree.
    """
    if use_systemd:
        from freehand.gateway import service as gw_service

        platform = gw_service.resolve_platform("auto")
        if platform == "linux":
            current = status()
            old_pid = current.get("pid") if current.get("running") else None
            current_url = current.get("url") if current.get("running") else None
            managed = gw_service.detect_managed_systemd_service(
                daemon_pid=old_pid,
                label=service_label,
                scope=scope,
            )
            if managed is not None:
                if port is not None or not start_gateway:
                    flag = "--port" if port is not None else "--no-gateway"
                    raise RuntimeError(
                        f"Daemon is managed by systemd service {managed['unit']} ({managed['scope']} scope); "
                        f"cannot apply {flag} via `daemon restart`. "
                        "Update the service unit with `ray gateway service-config --install` "
                        "or stop the service from outside its cgroup first."
                    )
                return gw_service.restart_systemd_service(
                    managed["unit"],
                    scope=managed["scope"],
                    detach=bool(managed.get("in_same_cgroup")),
                    delay_s=delay,
                    wait_idle_s=wait_idle,
                    timeout_s=timeout,
                    old_pid=old_pid,
                    current_url=current_url,
                    status_fn=status,
                )
        elif platform == "macos":
            current = status()
            old_pid = current.get("pid") if current.get("running") else None
            current_url = current.get("url") if current.get("running") else None
            managed = gw_service.detect_managed_launchd_service(
                daemon_pid=old_pid,
                label=service_label,
            )
            if managed is not None:
                if port is not None or not start_gateway:
                    flag = "--port" if port is not None else "--no-gateway"
                    raise RuntimeError(
                        f"Daemon is managed by launchd service {managed['label']}; "
                        f"cannot apply {flag} via `daemon restart`. "
                        "Update the service plist with `ray gateway service-config --install` "
                        "or unload the service first."
                    )
                return gw_service.restart_launchd_service(
                    managed["label"],
                    domain=managed["domain"],
                    plist_path=managed["plist_path"],
                    loaded=bool(managed["loaded"]),
                    unmanaged_running=bool(managed["unmanaged_running"]),
                    detach=bool(managed["in_same_job"]),
                    delay_s=delay,
                    wait_idle_s=wait_idle,
                    timeout_s=timeout,
                    old_pid=old_pid,
                    current_url=current_url,
                    status_fn=status,
                    stop_fn=lambda: stop(force=True),
                )

    stop(force=True)
    return ensure(cwd, persistent=True, port=port, start_gateway=start_gateway)


def _remove_own_state(path: Path, tmp: Path) -> None:
    for attempt in range(40):
        current = read_state()
        if not current or current.get("pid") != os.getpid():
            return
        if not osutil.WINDOWS:
            path.unlink(missing_ok=True)
            return
        # An open handle can leave a deleted name inaccessible on Windows. Retire the published name
        # before unlinking. If a reader blocked the rename, recheck ownership before trying again.
        try:
            path.replace(tmp)
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)
        else:
            tmp.unlink(missing_ok=True)
            return


def serve(
    cwd: Path,
    *,
    persistent: bool = False,
    port: int | None = None,
    start_gateway: bool = False,
) -> int:
    """Run as the background server: say where in web.json (readable by this account only).

    In persistent mode idle auto-shutdown is disabled and host/port/token persist in daemon.json.
    """
    from freehand import __version__, server
    from freehand.assistant import home as assistant_home
    token: str | None = None
    bind_port = 0 if port is None else int(port)
    if persistent:
        assistant_home.AssistantHome().load_secrets_env(override=False)
        cfg = assistant_home.ensure_daemon_config(port=port)
        token = cfg["token"]
        bind_port = 0 if port == 0 else int(cfg["port"])
    httpd, hub = server.make_server(
        cwd,
        bind_port,
        token=token,
        persistent=persistent,
        start_gateway=start_gateway,
    )
    if persistent:
        assistant_home.ensure_bin_on_path()
        hub.ensure_assistant_session()
    build = build_id()
    hub.build = build
    state: dict[str, Any] = {
        "url": server.address(httpd, hub),
        "token": hub.token,
        "pid": os.getpid(),
        "build": build,
        "version": __version__,
        "started": time.time(),
    }
    if persistent:
        state["persistent"] = True
        state["gateway"] = bool(start_gateway)
        state["assistant_home"] = str(assistant_home.assistant_home())
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(state))
        f.flush()
        os.fsync(f.fileno())
    osutil.replace(tmp, path)
    os.chmod(path, 0o600)

    if not persistent:
        def watch() -> None:
            while True:
                time.sleep(min(30.0, IDLE_S / 4))
                if hub.idle_for() >= IDLE_S:
                    httpd.shutdown()
                    return
        threading.Thread(target=watch, name="freehand-idle", daemon=True).start()
    hub.on_shutdown = lambda: threading.Thread(target=httpd.shutdown, daemon=True).start()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    if persistent:
        signal.signal(signal.SIGINT, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    finally:
        hub.scheduler.shutdown()
        hub.workers.shutdown()
        if hub.gateway is not None:
            hub.gateway.stop()
        for c in list(hub.controllers.values()):         # stop what is running so every transcript is left closed
            c.interrupt()
        for c in list(hub.controllers.values()):
            if c.worker:
                c.worker.join(15)
        httpd.server_close()
        _remove_own_state(path, tmp)
    return 0
