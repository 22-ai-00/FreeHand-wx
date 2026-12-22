"""Turnkey service configuration generators and activators for launchd, systemd, and Windows Task Scheduler."""
from __future__ import annotations

import getpass
import inspect
import ntpath
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from freehand.assistant import home as assistant_home
from freehand.runtime import auth, pylaunch

DEFAULT_LAUNCHD_LABEL = "com.freehand.gateway"
DEFAULT_SYSTEMD_NAME = "freehand-gateway"
DEFAULT_WINDOWS_TASK_NAME = "RayGateway"
_SYSTEMD_RUN_DIR = Path("/run/systemd/system")
_SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")
_RUN_USER_DIR = Path("/run/user")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_TASK_RE = re.compile(r"[^A-Za-z0-9._-]+")

_BLOCKED_ENV_NAMES = frozenset({
    "ALL_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "http_proxy",
    "https_proxy",
})
_SECRET_ENV_RE = re.compile(r"(api_key|secret|token|password|credential|private_key)", re.IGNORECASE)
_SYSTEMD_UNAVAILABLE_RE = re.compile(
    r"(not been booted with systemd"
    r"|failed to connect to (?:user scope )?bus"
    r"|no medium found"
    r"|systemctl.*not found"
    r"|no such file or directory"
    r"|transport endpoint is not connected"
    r"|dbus"
    r"|offline"
    r"|systemd.*not (?:running|active))",
    re.IGNORECASE,
)
_STANDARD_PATH_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)
_LINUX_STANDARD_PATH_DIRS: tuple[str, ...] = (
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)
_EPHEMERAL_PREFIXES: tuple[str, ...] = (
    "/tmp",
    "/private/tmp",
    "/var/tmp",
    "/private/var/tmp",
    "/var/folders",
    "/private/var/folders",
)

CommandRunner = Callable[..., tuple[int, str, str]]


def _effective_uid() -> int:
    if hasattr(os, "geteuid"):
        return int(os.geteuid())
    if hasattr(os, "getuid"):
        return int(os.getuid())
    return 1000


def _has_system_systemd() -> bool:
    return _SYSTEMD_RUN_DIR.is_dir()


def _normalize_systemd_unit_name(label: str = "") -> tuple[str, str]:
    raw = str(label or "").strip() or DEFAULT_SYSTEMD_NAME
    base = raw[:-8] if raw.endswith(".service") else raw
    base = base or DEFAULT_SYSTEMD_NAME
    return base, f"{base}.service"


def resolve_linux_scope(scope: str = "auto") -> str:
    """Resolve Linux systemd scope (`auto`, `user`, or `system`)."""
    raw = str(scope or "auto").strip().lower()
    if raw in ("user", "system"):
        return raw
    if raw == "auto":
        return "system" if (_effective_uid() == 0 and _has_system_systemd()) else "user"
    raise ValueError(f"Unsupported systemd scope {scope!r}; expected auto, user, or system.")


def _build_systemd_env(scope: str, *, env: dict[str, str] | None = None) -> dict[str, str]:
    sub_env = dict(os.environ if env is None else env)
    if scope == "user" and _effective_uid() != 0:
        uid = _effective_uid()
        if not sub_env.get("XDG_RUNTIME_DIR"):
            runtime_dir = _RUN_USER_DIR / str(uid)
            if runtime_dir.is_dir():
                sub_env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        xdg_rt = sub_env.get("XDG_RUNTIME_DIR")
        if xdg_rt and not sub_env.get("DBUS_SESSION_BUS_ADDRESS"):
            bus_path = Path(xdg_rt) / "bus"
            if bus_path.exists():
                sub_env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
    return sub_env


def _is_systemd_unavailable_error(text: str) -> bool:
    return bool(_SYSTEMD_UNAVAILABLE_RE.search(str(text or "")))


_SYSTEMD_BOOT = (
    "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
    "import runpy; mod = sys.argv.pop(1); "
    "runpy.run_module(mod, run_name='__main__', alter_sys=True)"
)


def _default_argv(port: int | None = None) -> list[str]:
    base = ([sys.executable, "daemon", "run"] if getattr(sys, "frozen", False)
            else pylaunch.module_command("freehand", "daemon", "run"))
    if port is not None and port > 0:
        base += ["--port", str(int(port))]
    return base


def _default_systemd_argv(port: int | None = None) -> list[str]:
    base = (
        [sys.executable, "daemon", "run"]
        if getattr(sys, "frozen", False)
        else [sys.executable, "-c", _SYSTEMD_BOOT, "freehand", "daemon", "run"]
    )
    if port is not None and port > 0:
        base += ["--port", str(int(port))]
    return base


def _normalize_windows_task_name(label: str = "") -> str:
    raw = str(label or "").strip() or DEFAULT_WINDOWS_TASK_NAME
    cleaned = _WIN_TASK_RE.sub("-", raw).strip("-._")
    return cleaned or DEFAULT_WINDOWS_TASK_NAME


def _windows_launcher_filename(task_name: str) -> str:
    if task_name == DEFAULT_WINDOWS_TASK_NAME:
        return "ray-gateway-launcher.vbs"
    return f"{task_name.lower()}-launcher.vbs"


def _windows_startup_filename(task_name: str) -> str:
    if task_name == DEFAULT_WINDOWS_TASK_NAME:
        return "ray-gateway.vbs"
    return f"{task_name.lower()}.vbs"


def _windows_startup_vbs_path(label: str = "") -> Path:
    task_name = _normalize_windows_task_name(label)
    appdata = os.environ.get("APPDATA", "").strip()
    base = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
    return (
        base
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / _windows_startup_filename(task_name)
    )


def _is_ephemeral_path(entry: str, *, windows: bool = False) -> bool:
    raw = str(entry or "").strip()
    if not raw:
        return True
    is_win_abs = bool(_WIN_ABS_RE.match(raw) or raw.startswith("\\\\"))
    if windows:
        if not (is_win_abs or os.path.isabs(raw)):
            return True
    elif not os.path.isabs(raw):
        return True
    norm = ntpath.normpath(raw) if (windows and is_win_abs) else os.path.normpath(raw)
    low = norm.replace("\\", "/").lower()
    for prefix in _EPHEMERAL_PREFIXES:
        if low == prefix or low.startswith(prefix + "/"):
            return True
    if windows:
        for marker in ("/appdata/local/temp", "/windows/temp"):
            if low.endswith(marker) or (marker + "/") in low:
                return True
    if "/agy-sessions" in low or "orca.app" in low:
        return True
    if "pytest-of-" in low or "fh-install-e2e" in low:
        return True
    parts = [p for p in low.split("/") if p]
    if ".venv" in parts:
        return True
    return False


def _infer_tool_bin_dir(freehand_argv: list[str] | None = None) -> list[str]:
    candidates: list[str] = []
    if freehand_argv:
        exe = str(freehand_argv[0] or "").strip()
        if exe and os.path.isabs(exe):
            raw_parent = str(Path(exe).parent)
            if raw_parent not in candidates:
                candidates.append(raw_parent)
            resolved_parent = str(Path(exe).resolve().parent)
            if resolved_parent not in candidates:
                candidates.append(resolved_parent)
    exe_parent = str(Path(sys.executable).parent)
    exe_dir = str(Path(sys.executable).resolve().parent)
    for cand in (exe_parent, exe_dir):
        if cand not in candidates:
            candidates.append(cand)
    for name in ("freehand", "freehand-wx"):
        for cand in (exe_parent, exe_dir):
            sibling = Path(cand) / name
            if sibling.is_file() and os.access(sibling, os.X_OK):
                if cand not in candidates:
                    candidates.append(cand)
                break
    return candidates


def build_service_path(
    base_path: str | None = None,
    *,
    tool_bin_dir: Path | str | None = None,
    freehand_argv: list[str] | None = None,
    platform: str | None = None,
) -> str:
    """Build a deterministic, deduplicated PATH excluding ephemeral, session, temp, and .venv directories."""
    is_win = platform == "windows"
    raw_candidates: list[str] = []
    if tool_bin_dir is not None:
        raw_candidates.append(str(tool_bin_dir))
    else:
        raw_candidates.extend(_infer_tool_bin_dir(freehand_argv))
    if not is_win:
        xdg_bin = os.environ.get("XDG_BIN_HOME", "").strip()
        if xdg_bin:
            raw_candidates.append(xdg_bin)
    raw_candidates.append(str(Path.home() / ".local" / "bin"))
    if not is_win:
        raw_candidates.append(str(Path.home() / ".npm-global" / "bin"))
        raw_candidates.append(str(Path.home() / ".ray-fh" / "bin"))
        asst_bin = str(assistant_home._resolve_home_path() / "bin")
        if asst_bin not in raw_candidates:
            raw_candidates.append(asst_bin)
    if is_win:
        win_root = os.environ.get("SystemRoot", "").strip() or os.environ.get("WINDIR", "").strip()
        std_dirs: tuple[str, ...] = (
            (f"{win_root}\\System32", f"{win_root}\\System32\\WindowsPowerShell\\v1.0")
            if win_root
            else ()
        )
    else:
        std_dirs = _LINUX_STANDARD_PATH_DIRS if platform == "linux" else _STANDARD_PATH_DIRS
    raw_candidates.extend(std_dirs)
    source_path = os.environ.get("PATH", "") if base_path is None else base_path
    if source_path:
        sep = ";" if (is_win and ";" in source_path) else os.pathsep
        raw_candidates.extend(p for p in source_path.split(sep) if p)

    out: list[str] = []
    seen: set[str] = set()
    for item in raw_candidates:
        raw_item = str(item).strip()
        if not raw_item:
            continue
        is_win_abs = bool(_WIN_ABS_RE.match(raw_item) or raw_item.startswith("\\\\"))
        cleaned = ntpath.normpath(raw_item) if (is_win and is_win_abs) else os.path.normpath(raw_item)
        key = cleaned.lower() if is_win else cleaned
        if not cleaned or key in seen or _is_ephemeral_path(cleaned, windows=is_win):
            continue
        seen.add(key)
        out.append(cleaned)
    return (";" if is_win else os.pathsep).join(out)


def _base_env(
    extra: dict[str, str] | None = None,
    *,
    freehand_argv: list[str] | None = None,
    platform: str | None = None,
    include_home: bool = False,
) -> dict[str, str]:
    env: dict[str, str] = {}
    if include_home:
        env["HOME"] = str(Path.home())
    env["FREEHAND_HOME"] = str(auth.home())
    env["FREEHAND_ASSISTANT_HOME"] = str(assistant_home.assistant_home())
    env["PATH"] = build_service_path(freehand_argv=freehand_argv, platform=platform)
    for k, v in (extra or {}).items():
        key = str(k or "").strip()
        if not key or v is None:
            continue
        if key in _BLOCKED_ENV_NAMES or _SECRET_ENV_RE.search(key):
            continue
        env[key] = str(v)
    return env


def _systemd_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in (" ", "\t", "\n", "\r", '"', "'", "\\", "$", "%")):
        escaped = (
            arg.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("$", "$$")
            .replace("%", "%%")
        )
        return f'"{escaped}"'
    return arg


def _systemd_env_line(key: str, val: str) -> str | None:
    if not key or "\r" in key or "\n" in key:
        return None
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("%", "%%")
    )
    return f'Environment="{key}={escaped}"'


def _default_runner(cmd: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15.0, check=False)
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _invoke_runner(
    runner: CommandRunner | None,
    cmd: list[str],
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    if runner is None:
        return _default_runner(cmd, env=env)
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return runner(cmd)
    params = list(sig.parameters.values())
    has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    pos_count = sum(
        1 for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    has_env_kw = any(
        p.name == "env" and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        for p in params
    )
    if has_varargs or pos_count >= 2:
        return runner(cmd, env)
    if has_env_kw:
        return runner(cmd, env=env)
    return runner(cmd)


def _redact_status(status: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(status, dict):
        return {}
    out = dict(status)
    url = out.get("url")
    if isinstance(url, str) and "/?" in url:
        out["url"] = url.split("/?", 1)[0]
    return out


def render_launchd_plist(
    *,
    label: str = DEFAULT_LAUNCHD_LABEL,
    port: int | None = None,
    cwd: Path | None = None,
    freehand_argv: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Render a macOS launchd plist running the persistent FreeHand gateway daemon (never embeds secrets)."""
    logs = assistant_home.logs_dir()
    argv = list(freehand_argv or _default_argv(port))
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": argv,
        "WorkingDirectory": str((cwd or assistant_home.workspace_dir()).resolve()),
        "EnvironmentVariables": _base_env(env, freehand_argv=argv),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(logs / "gateway.out.log"),
        "StandardErrorPath": str(logs / "gateway.err.log"),
        "ProcessType": "Background",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def render_systemd_unit(
    *,
    service_name: str = DEFAULT_SYSTEMD_NAME,
    port: int | None = None,
    cwd: Path | None = None,
    freehand_argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    scope: str = "user",
    user: str | None = None,
) -> str:
    """Render a Linux systemd unit (`user` or `system` scope; never embeds secrets or proxies)."""
    resolved_scope = resolve_linux_scope(scope)
    unit_base, _unit_name = _normalize_systemd_unit_name(service_name)
    argv = list(freehand_argv or _default_systemd_argv(port))
    workdir = (
        str((cwd or assistant_home.workspace_dir()).resolve())
        .replace("%", "%%")
        .replace("\r", "")
        .replace("\n", "")
    )
    exec_start = " ".join(_systemd_quote(part) for part in argv)
    env_map = _base_env(
        env,
        freehand_argv=argv,
        platform="linux",
        include_home=(resolved_scope == "system"),
    )
    env_lines = [line for k, v in env_map.items() if (line := _systemd_env_line(k, v))]
    service_lines = [
        "[Service]",
        "Type=simple",
    ]
    if resolved_scope == "system":
        run_user = str(user).strip() if user is not None else (
            getpass.getuser() if _effective_uid() != 0 else ""
        )
        if run_user and run_user != "root":
            service_lines.append(f"User={run_user}")
    service_lines.extend([
        f"WorkingDirectory={workdir}",
        f"ExecStart={exec_start}",
        *env_lines,
        "Restart=on-failure",
        "RestartSec=3",
    ])
    wanted_by = "multi-user.target" if resolved_scope == "system" else "default.target"
    unit_lines = [
        "[Unit]",
        f"Description=FreeHand persistent gateway daemon ({unit_base})",
    ]
    if resolved_scope == "system":
        unit_lines.extend([
            "After=network-online.target",
            "Wants=network-online.target",
        ])
    lines = [
        *unit_lines,
        "",
        *service_lines,
        "",
        "[Install]",
        f"WantedBy={wanted_by}",
        "",
    ]
    return "\n".join(lines)


def _vbs_quote(value: str) -> str:
    cleaned = str(value).replace("\r", "").replace("\n", "")
    return '"' + cleaned.replace('"', '""') + '"'


def render_windows_launcher(
    *,
    label: str = DEFAULT_WINDOWS_TASK_NAME,
    port: int | None = None,
    cwd: Path | None = None,
    freehand_argv: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Render a silent Windows VBScript launcher (window style 0, no console flash, no secrets or proxies)."""
    task_name = _normalize_windows_task_name(label)
    argv = list(freehand_argv or _default_systemd_argv(port))
    if cwd is not None and _WIN_ABS_RE.match(str(cwd)):
        workdir = str(cwd)
    else:
        workdir = str((cwd or assistant_home.workspace_dir()).resolve())
    env_map = _base_env(env, freehand_argv=argv, platform="windows")
    env_map.setdefault("PYTHONUTF8", "1")
    cmdline = subprocess.list2cmdline(argv)
    lines = [
        f"' Ray persistent gateway launcher ({task_name}) - silent, no console window",
        "Option Explicit",
        "Dim shell, procEnv",
        'Set shell = CreateObject("WScript.Shell")',
        'Set procEnv = shell.Environment("PROCESS")',
    ]
    for key, val in env_map.items():
        if not key or "\r" in key or "\n" in key:
            continue
        lines.append(f"procEnv.Item({_vbs_quote(key)}) = {_vbs_quote(val)}")
    lines.extend([
        f"shell.CurrentDirectory = {_vbs_quote(workdir)}",
        f"shell.Run {_vbs_quote(cmdline)}, 0, False",
        "",
    ])
    return "\n".join(lines)


def resolve_platform(platform: str = "auto") -> str:
    target = (platform or "auto").lower()
    if target in ("macos", "darwin", "launchd"):
        return "macos"
    if target in ("windows", "win32", "taskscheduler"):
        return "windows"
    if target in ("linux", "systemd"):
        return "linux"
    if target == "auto":
        if sys.platform == "darwin":
            return "macos"
        if sys.platform == "win32":
            return "windows"
        return "linux"
    raise ValueError(f"Unsupported platform {platform!r}; expected auto, macos, linux, or windows.")


def service_file_path(platform: str = "auto", *, label: str = "", scope: str = "auto") -> Path:
    target = resolve_platform(platform)
    if target == "macos":
        name = label or DEFAULT_LAUNCHD_LABEL
        return Path.home() / "Library" / "LaunchAgents" / f"{name}.plist"
    if target == "windows":
        task_name = _normalize_windows_task_name(label)
        return assistant_home._resolve_home_path() / _windows_launcher_filename(task_name)
    resolved_scope = resolve_linux_scope(scope)
    _unit_base, unit_name = _normalize_systemd_unit_name(label)
    if resolved_scope == "system":
        return _SYSTEMD_SYSTEM_DIR / unit_name
    return Path.home() / ".config" / "systemd" / "user" / unit_name


def _poll_daemon_running(
    wait_s: float,
    status_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if status_fn is None:
        from freehand import daemon
        probe = daemon.status
    else:
        probe = status_fn
    deadline = time.monotonic() + max(0.0, float(wait_s))
    last: dict[str, Any] = {}
    while True:
        try:
            raw = probe()
            last = raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001
            last = {}
        if last.get("running"):
            return _redact_status(last)
        if time.monotonic() >= deadline:
            return _redact_status(last)
        time.sleep(0.25)


def install_service(
    platform: str = "auto",
    *,
    label: str = "",
    port: int | None = None,
    cwd: Path | None = None,
    freehand_argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    start: bool = True,
    wait_s: float = 8.0,
    scope: str = "auto",
    user: str | None = None,
    fallback_to_daemon: bool = True,
    runner: CommandRunner | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
    daemon_starter: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pre-bootstrap assistant home, write launchd/systemd config, and optionally load & start it."""
    assistant_home.AssistantHome().ensure()
    target = resolve_platform(platform)
    native = resolve_platform("auto")
    if target == "macos":
        name = label or DEFAULT_LAUNCHD_LABEL
        path = service_file_path("macos", label=name)
        content = render_launchd_plist(
            label=name, port=port, cwd=cwd, freehand_argv=freehand_argv, env=env
        )
        hint = f"launchctl load -w {shlex.quote(str(path))}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        result: dict[str, Any] = {
            "platform": "macos",
            "label": name,
            "path": str(path),
            "hint": hint,
            "started": False,
            "running": False,
            "status": {},
            "commands": [],
        }
        if not start:
            return result
        if runner is None and target != native:
            result["skipped_start"] = f"target platform {target!r} does not match host {native!r}"
            return result
        commands: list[list[str]] = []
        start_error = ""
        started = False
        uid = os.getuid() if hasattr(os, "getuid") else 0
        domain = f"gui/{uid}"
        bootout_cmd = ["launchctl", "bootout", f"{domain}/{name}"]
        commands.append(bootout_cmd)
        _invoke_runner(runner, bootout_cmd)  # Ignore not-loaded errors.

        bootstrap_cmd = ["launchctl", "bootstrap", domain, str(path)]
        commands.append(bootstrap_cmd)
        rc, out, err = _invoke_runner(runner, bootstrap_cmd)
        if rc == 0:
            started = True
        else:
            fallback_cmd = ["launchctl", "load", "-w", str(path)]
            commands.append(fallback_cmd)
            rc2, out2, err2 = _invoke_runner(runner, fallback_cmd)
            if rc2 == 0:
                started = True
            else:
                start_error = (err2 or out2 or err or out or f"exit {rc2}").strip()
        result["commands"] = commands
        result["started"] = started
        if start_error:
            result["start_error"] = start_error
        if started:
            st = _poll_daemon_running(wait_s, status_fn=status_fn)
            result["status"] = st
            result["running"] = bool(st.get("running"))
        return result

    if target == "windows":
        task_name = _normalize_windows_task_name(label)
        path = service_file_path("windows", label=task_name)
        startup_path = _windows_startup_vbs_path(task_name)
        content = render_windows_launcher(
            label=task_name, port=port, cwd=cwd, freehand_argv=freehand_argv, env=env
        )
        schtasks_cmd = [
            "schtasks",
            "/Create",
            "/F",
            "/SC",
            "ONLOGON",
            "/TN",
            task_name,
            "/TR",
            f'wscript.exe "{path}"',
        ]
        hint = subprocess.list2cmdline(schtasks_cmd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        result = {
            "platform": "windows",
            "label": task_name,
            "task": task_name,
            "path": str(path),
            "startup_path": str(startup_path),
            "hint": hint,
            "autostart": "",
            "started": False,
            "running": False,
            "status": {},
            "commands": [],
        }
        if not start:
            return result
        if runner is None and target != native:
            result["skipped_start"] = f"target platform {target!r} does not match host {native!r}"
            return result

        commands = [schtasks_cmd]
        rc, out, err = _invoke_runner(runner, schtasks_cmd)
        if rc == 0:
            result["autostart"] = "schtasks"
        else:
            err_msg = (err or out or f"schtasks exit {rc}").strip()
            result["schtasks_error"] = err_msg
            try:
                startup_path.parent.mkdir(parents=True, exist_ok=True)
                startup_path.write_text(content, encoding="utf-8")
                result["autostart"] = "startup"
                result["fallback"] = "startup"
            except OSError as exc:
                result["start_error"] = f"{err_msg}; Startup folder fallback failed: {exc}"
        result["commands"] = commands

        try:
            if daemon_starter is not None:
                started_info = daemon_starter()
            else:
                from freehand import daemon

                workdir = cwd if (cwd is not None and _WIN_ABS_RE.match(str(cwd))) else (
                    cwd or assistant_home.workspace_dir()
                ).resolve()
                started_info = daemon.ensure(
                    workdir, persistent=True, port=port, start_gateway=True
                )
        except Exception as exc:  # noqa: BLE001
            prior = result.get("start_error", "")
            result["start_error"] = f"{prior}; daemon start failed: {exc}" if prior else f"daemon start failed: {exc}"
            return result

        info = dict(started_info) if isinstance(started_info, dict) else {}
        if status_fn is not None:
            probed = _poll_daemon_running(wait_s, status_fn=status_fn)
            if probed:
                info = {**info, **probed}
        elif daemon_starter is None:
            probed = _poll_daemon_running(wait_s)
            if probed:
                info = {**info, **probed}
        info.setdefault("running", True)
        redacted = _redact_status(info)
        result["started"] = True
        result["running"] = bool(redacted.get("running"))
        result["status"] = redacted
        return result

    resolved_scope = resolve_linux_scope(scope)
    unit_base, unit_name = _normalize_systemd_unit_name(label)
    path = service_file_path("linux", label=unit_base, scope=resolved_scope)
    if resolved_scope == "system":
        hint = f"systemctl daemon-reload && systemctl enable --now {shlex.quote(unit_name)}"
    else:
        hint = (
            f"systemctl --user daemon-reload && "
            f"systemctl --user enable --now {shlex.quote(unit_name)}"
        )
    result = {
        "platform": "linux",
        "scope": resolved_scope,
        "label": unit_base,
        "unit": unit_name,
        "path": str(path),
        "hint": hint,
        "started": False,
        "running": False,
        "status": {},
        "commands": [],
    }

    def _fallback_daemon(reason: str) -> dict[str, Any]:
        result["systemd_unavailable"] = True
        result["systemd_reason"] = reason
        result["hint"] = "freehand daemon start"
        if not fallback_to_daemon:
            result["start_error"] = reason
            return result
        try:
            if daemon_starter is not None:
                started_info = daemon_starter()
            else:
                from freehand import daemon

                workdir = (cwd or assistant_home.workspace_dir()).resolve()
                started_info = daemon.ensure(
                    workdir, persistent=True, port=port, start_gateway=True
                )
        except Exception as exc:  # noqa: BLE001
            result["start_error"] = f"{reason}; daemon fallback failed: {exc}"
            return result
        info = dict(started_info) if isinstance(started_info, dict) else {}
        if status_fn is not None:
            try:
                probed = status_fn()
                if isinstance(probed, dict) and probed:
                    info = {**info, **probed}
            except Exception:  # noqa: BLE001
                pass
        elif daemon_starter is None:
            try:
                from freehand import daemon

                probed = daemon.status()
                if isinstance(probed, dict) and probed:
                    info = {**info, **probed}
            except Exception:  # noqa: BLE001
                pass
        info.setdefault("running", True)
        redacted = _redact_status(info)
        result["fallback"] = "daemon"
        result["started"] = True
        result["running"] = bool(redacted.get("running"))
        result["status"] = redacted
        return result

    if start and runner is None and target == native:
        if not _has_system_systemd():
            return _fallback_daemon("systemd is not active on this host (/run/systemd/system missing)")
        if shutil.which("systemctl") is None:
            return _fallback_daemon("systemctl not found on PATH")

    content = render_systemd_unit(
        service_name=unit_base,
        port=port,
        cwd=cwd,
        freehand_argv=freehand_argv,
        env=env,
        scope=resolved_scope,
        user=user,
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except PermissionError as exc:
        result["start_error"] = (
            f"Permission denied writing {path}: {exc} (run with sudo or use --scope user)"
        )
        return result

    if not start:
        return result
    if runner is None and target != native:
        result["skipped_start"] = f"target platform {target!r} does not match host {native!r}"
        return result

    sub_env = _build_systemd_env(resolved_scope)
    commands = []
    start_error = ""
    started = False
    if resolved_scope == "system":
        reload_cmd = ["systemctl", "daemon-reload"]
        enable_cmd = ["systemctl", "enable", "--now", unit_name]
        commands.extend([reload_cmd, enable_cmd])
        rc1, out1, err1 = _invoke_runner(runner, reload_cmd, env=sub_env)
        if rc1 != 0:
            err_msg = (err1 or out1 or f"daemon-reload exit {rc1}").strip()
            if _is_systemd_unavailable_error(err_msg):
                result["commands"] = commands
                return _fallback_daemon(err_msg)
            start_error = err_msg
        else:
            rc2, out2, err2 = _invoke_runner(runner, enable_cmd, env=sub_env)
            if rc2 == 0:
                started = True
            else:
                err_msg = (err2 or out2 or f"enable --now exit {rc2}").strip()
                if _is_systemd_unavailable_error(err_msg):
                    result["commands"] = commands
                    return _fallback_daemon(err_msg)
                start_error = err_msg
    else:
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        enable_cmd = ["systemctl", "--user", "enable", "--now", unit_name]
        commands.extend([reload_cmd, enable_cmd])
        rc1, out1, err1 = _invoke_runner(runner, reload_cmd, env=sub_env)
        if rc1 != 0:
            err_msg = (err1 or out1 or f"daemon-reload exit {rc1}").strip()
            if _is_systemd_unavailable_error(err_msg):
                result["commands"] = commands
                return _fallback_daemon(err_msg)
            start_error = err_msg
        else:
            rc2, out2, err2 = _invoke_runner(runner, enable_cmd, env=sub_env)
            if rc2 == 0:
                started = True
                linger_user = str(user).strip() if user is not None else getpass.getuser()
                linger_cmd = ["loginctl", "enable-linger", linger_user]
                commands.append(linger_cmd)
                lrc, lout, lerr = _invoke_runner(runner, linger_cmd, env=sub_env)
                if lrc == 0:
                    result["linger_enabled"] = True
                else:
                    result["linger_enabled"] = False
                    result["linger_error"] = (lerr or lout or f"exit {lrc}").strip()
                    result["linger_tip"] = f"sudo loginctl enable-linger {shlex.quote(linger_user)}"
            else:
                err_msg = (err2 or out2 or f"enable --now exit {rc2}").strip()
                if _is_systemd_unavailable_error(err_msg):
                    result["commands"] = commands
                    return _fallback_daemon(err_msg)
                start_error = err_msg

    result["commands"] = commands
    result["started"] = started
    if start_error:
        result["start_error"] = start_error
    if started:
        st = _poll_daemon_running(wait_s, status_fn=status_fn)
        result["status"] = st
        result["running"] = bool(st.get("running"))
    return result


def uninstall_service(
    platform: str = "auto",
    *,
    label: str = "",
    stop: bool = True,
    scope: str = "auto",
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Unload/disable the service (best effort) before removing the plist/unit file."""
    target = resolve_platform(platform)
    native = resolve_platform("auto")
    commands: list[list[str]] = []
    unloaded = False
    should_stop = bool(stop) and (runner is not None or target == native)

    if target == "macos":
        name = label or DEFAULT_LAUNCHD_LABEL
        path = service_file_path("macos", label=name)
        if should_stop:
            uid = os.getuid() if hasattr(os, "getuid") else 0
            bootout_cmd = ["launchctl", "bootout", f"gui/{uid}/{name}"]
            commands.append(bootout_cmd)
            rc, _out, _err = _invoke_runner(runner, bootout_cmd)
            if rc == 0:
                unloaded = True
            elif path.exists():
                unload_cmd = ["launchctl", "unload", "-w", str(path)]
                commands.append(unload_cmd)
                rc2, _out2, _err2 = _invoke_runner(runner, unload_cmd)
                unloaded = rc2 == 0
        existed = path.exists()
        path.unlink(missing_ok=True)
        return {
            "platform": "macos",
            "label": name,
            "path": str(path),
            "removed": existed,
            "unloaded": unloaded,
            "commands": commands,
        }

    if target == "windows":
        task_name = _normalize_windows_task_name(label)
        path = service_file_path("windows", label=task_name)
        startup_path = _windows_startup_vbs_path(task_name)
        if should_stop:
            delete_cmd = ["schtasks", "/Delete", "/F", "/TN", task_name]
            commands.append(delete_cmd)
            rc, _out, _err = _invoke_runner(runner, delete_cmd)
            unloaded = rc == 0
        existed = path.exists()
        existed_startup = startup_path.exists()
        path.unlink(missing_ok=True)
        startup_path.unlink(missing_ok=True)
        return {
            "platform": "windows",
            "label": task_name,
            "task": task_name,
            "path": str(path),
            "startup_path": str(startup_path),
            "removed": existed,
            "removed_startup": existed_startup,
            "unloaded": unloaded,
            "commands": commands,
        }

    resolved_scope = resolve_linux_scope(scope)
    unit_base, unit_name = _normalize_systemd_unit_name(label)
    path = service_file_path("linux", label=unit_base, scope=resolved_scope)
    sub_env = _build_systemd_env(resolved_scope)
    prefix = ["systemctl"] if resolved_scope == "system" else ["systemctl", "--user"]
    if should_stop:
        disable_cmd = [*prefix, "disable", "--now", unit_name]
        commands.append(disable_cmd)
        rc, _out, _err = _invoke_runner(runner, disable_cmd, env=sub_env)
        unloaded = rc == 0

    existed = path.exists()
    remove_error = ""
    try:
        path.unlink(missing_ok=True)
    except PermissionError as exc:
        remove_error = f"Permission denied removing {path}: {exc}"
    if should_stop:
        reload_cmd = [*prefix, "daemon-reload"]
        commands.append(reload_cmd)
        _invoke_runner(runner, reload_cmd, env=sub_env)
    out_dict: dict[str, Any] = {
        "platform": "linux",
        "scope": resolved_scope,
        "label": unit_base,
        "unit": unit_name,
        "path": str(path),
        "removed": existed and not remove_error,
        "unloaded": unloaded,
        "commands": commands,
    }
    if remove_error:
        out_dict["error"] = remove_error
    return out_dict
