"""Turnkey service configuration generators and activators for macOS launchd and Linux systemd --user."""
from __future__ import annotations

import getpass
import os
import plistlib
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from freehand.assistant import home as assistant_home
from freehand.runtime import auth, pylaunch

DEFAULT_LAUNCHD_LABEL = "com.freehand.gateway"
DEFAULT_SYSTEMD_NAME = "freehand-gateway"

_BLOCKED_ENV_NAMES = frozenset({
    "ALL_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "http_proxy",
    "https_proxy",
})
_SECRET_ENV_RE = re.compile(r"(api_key|secret|token|password|credential|private_key)", re.IGNORECASE)
_STANDARD_PATH_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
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

CommandRunner = Callable[[list[str]], tuple[int, str, str]]


def _default_argv(port: int | None = None) -> list[str]:
    base = ([sys.executable, "daemon", "run"] if getattr(sys, "frozen", False)
            else pylaunch.module_command("freehand", "daemon", "run"))
    if port is not None and port > 0:
        base += ["--port", str(int(port))]
    return base


def _is_ephemeral_path(entry: str) -> bool:
    raw = str(entry or "").strip()
    if not raw or not os.path.isabs(raw):
        return True
    norm = os.path.normpath(raw)
    low = norm.lower()
    for prefix in _EPHEMERAL_PREFIXES:
        if low == prefix or low.startswith(prefix + "/"):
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
            candidates.append(str(Path(exe).resolve().parent))
    exe_dir = str(Path(sys.executable).resolve().parent)
    if exe_dir not in candidates:
        candidates.append(exe_dir)
    for name in ("freehand", "freehand-wx"):
        sibling = Path(exe_dir) / name
        if sibling.is_file() and os.access(sibling, os.X_OK):
            if exe_dir not in candidates:
                candidates.append(exe_dir)
            break
    return candidates


def build_service_path(
    base_path: str | None = None,
    *,
    tool_bin_dir: Path | str | None = None,
    freehand_argv: list[str] | None = None,
) -> str:
    """Build a deterministic, deduplicated PATH excluding ephemeral, session, temp, and .venv directories."""
    raw_candidates: list[str] = []
    if tool_bin_dir is not None:
        raw_candidates.append(str(tool_bin_dir))
    else:
        raw_candidates.extend(_infer_tool_bin_dir(freehand_argv))
    raw_candidates.append(str(Path.home() / ".local" / "bin"))
    raw_candidates.extend(_STANDARD_PATH_DIRS)
    source_path = os.environ.get("PATH", "") if base_path is None else base_path
    if source_path:
        raw_candidates.extend(p for p in source_path.split(os.pathsep) if p)

    out: list[str] = []
    seen: set[str] = set()
    for item in raw_candidates:
        cleaned = os.path.normpath(str(item).strip()) if str(item).strip() else ""
        if not cleaned or cleaned in seen or _is_ephemeral_path(cleaned):
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return os.pathsep.join(out)


def _base_env(
    extra: dict[str, str] | None = None,
    *,
    freehand_argv: list[str] | None = None,
) -> dict[str, str]:
    env: dict[str, str] = {
        "FREEHAND_HOME": str(auth.home()),
        "FREEHAND_ASSISTANT_HOME": str(assistant_home.assistant_home()),
        "PATH": build_service_path(freehand_argv=freehand_argv),
    }
    for k, v in (extra or {}).items():
        key = str(k or "").strip()
        if not key or v is None:
            continue
        if key in _BLOCKED_ENV_NAMES or _SECRET_ENV_RE.search(key):
            continue
        env[key] = str(v)
    return env


def _systemd_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in (" ", "\t", '"', "'", "\\", "$")):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$") + '"'
    return arg


def _default_runner(cmd: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, check=False)
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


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
) -> str:
    """Render a Linux systemd --user unit running the persistent FreeHand gateway daemon (never embeds secrets)."""
    argv = list(freehand_argv or _default_argv(port))
    workdir = str((cwd or assistant_home.workspace_dir()).resolve())
    exec_start = " ".join(_systemd_quote(part) for part in argv)
    env_lines = [
        f'Environment="{k}={v.replace(chr(34), chr(92) + chr(34))}"'
        for k, v in _base_env(env, freehand_argv=argv).items()
    ]
    lines = [
        "[Unit]",
        f"Description=FreeHand persistent gateway daemon ({service_name})",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={workdir}",
        f"ExecStart={exec_start}",
        *env_lines,
        "Restart=on-failure",
        "RestartSec=3",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def resolve_platform(platform: str = "auto") -> str:
    target = (platform or "auto").lower()
    if target in ("macos", "darwin", "launchd"):
        return "macos"
    if target in ("linux", "systemd"):
        return "linux"
    if target == "auto":
        return "macos" if sys.platform == "darwin" else "linux"
    raise ValueError(f"Unsupported platform {platform!r}; expected auto, macos, or linux.")


def service_file_path(platform: str = "auto", *, label: str = "") -> Path:
    target = resolve_platform(platform)
    if target == "macos":
        name = label or DEFAULT_LAUNCHD_LABEL
        return Path.home() / "Library" / "LaunchAgents" / f"{name}.plist"
    name = label or DEFAULT_SYSTEMD_NAME
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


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
    runner: CommandRunner | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pre-bootstrap assistant home, write launchd/systemd config, and optionally load & start it."""
    assistant_home.AssistantHome().ensure()
    target = resolve_platform(platform)
    native = resolve_platform("auto")
    path = service_file_path(target, label=label)
    if target == "macos":
        name = label or DEFAULT_LAUNCHD_LABEL
        content = render_launchd_plist(label=name, port=port, cwd=cwd, freehand_argv=freehand_argv, env=env)
        hint = f"launchctl load -w {shlex.quote(str(path))}"
    else:
        name = label or DEFAULT_SYSTEMD_NAME
        content = render_systemd_unit(service_name=name, port=port, cwd=cwd, freehand_argv=freehand_argv, env=env)
        hint = f"systemctl --user daemon-reload && systemctl --user enable --now {shlex.quote(name)}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

    result: dict[str, Any] = {
        "platform": target,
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

    run = runner or _default_runner
    commands: list[list[str]] = []
    start_error = ""
    started = False
    if target == "macos":
        uid = os.getuid() if hasattr(os, "getuid") else 0
        domain = f"gui/{uid}"
        bootout_cmd = ["launchctl", "bootout", f"{domain}/{name}"]
        commands.append(bootout_cmd)
        run(bootout_cmd)  # Ignore not-loaded errors.

        bootstrap_cmd = ["launchctl", "bootstrap", domain, str(path)]
        commands.append(bootstrap_cmd)
        rc, out, err = run(bootstrap_cmd)
        if rc == 0:
            started = True
        else:
            fallback_cmd = ["launchctl", "load", "-w", str(path)]
            commands.append(fallback_cmd)
            rc2, out2, err2 = run(fallback_cmd)
            if rc2 == 0:
                started = True
            else:
                start_error = (err2 or out2 or err or out or f"exit {rc2}").strip()
    else:
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        enable_cmd = ["systemctl", "--user", "enable", "--now", name]
        commands.extend([reload_cmd, enable_cmd])
        rc1, out1, err1 = run(reload_cmd)
        if rc1 != 0:
            start_error = (err1 or out1 or f"daemon-reload exit {rc1}").strip()
        else:
            rc2, out2, err2 = run(enable_cmd)
            if rc2 == 0:
                started = True
            else:
                start_error = (err2 or out2 or f"enable --now exit {rc2}").strip()
        user = getpass.getuser()
        result["linger_tip"] = f"loginctl enable-linger {shlex.quote(user)}"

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
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Unload/disable the service (best effort) before removing the plist/unit file."""
    target = resolve_platform(platform)
    native = resolve_platform("auto")
    name = label or (DEFAULT_LAUNCHD_LABEL if target == "macos" else DEFAULT_SYSTEMD_NAME)
    path = service_file_path(target, label=label)
    commands: list[list[str]] = []
    unloaded = False
    should_stop = bool(stop) and (runner is not None or target == native)
    run = runner or _default_runner

    if should_stop:
        if target == "macos":
            uid = os.getuid() if hasattr(os, "getuid") else 0
            bootout_cmd = ["launchctl", "bootout", f"gui/{uid}/{name}"]
            commands.append(bootout_cmd)
            rc, _out, _err = run(bootout_cmd)
            if rc == 0:
                unloaded = True
            elif path.exists():
                unload_cmd = ["launchctl", "unload", "-w", str(path)]
                commands.append(unload_cmd)
                rc2, _out2, _err2 = run(unload_cmd)
                unloaded = rc2 == 0
        else:
            disable_cmd = ["systemctl", "--user", "disable", "--now", name]
            commands.append(disable_cmd)
            rc, _out, _err = run(disable_cmd)
            unloaded = rc == 0

    existed = path.exists()
    path.unlink(missing_ok=True)
    if should_stop and target == "linux":
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        commands.append(reload_cmd)
        run(reload_cmd)
    return {
        "platform": target,
        "label": name,
        "path": str(path),
        "removed": existed,
        "unloaded": unloaded,
        "commands": commands,
    }
