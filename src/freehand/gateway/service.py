"""Turnkey service configuration generators for macOS launchd and Linux systemd --user."""
from __future__ import annotations

import os
import plistlib
import shlex
import sys
from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.runtime import auth, pylaunch

DEFAULT_LAUNCHD_LABEL = "com.freehand.gateway"
DEFAULT_SYSTEMD_NAME = "freehand-gateway"


def _default_argv(port: int | None = None) -> list[str]:
    base = ([sys.executable, "daemon", "run"] if getattr(sys, "frozen", False)
            else pylaunch.module_command("freehand", "daemon", "run"))
    if port is not None and port > 0:
        base += ["--port", str(int(port))]
    return base


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {
        "FREEHAND_HOME": str(auth.home()),
        "FREEHAND_ASSISTANT_HOME": str(assistant_home.assistant_home()),
    }
    if os.environ.get("PATH"):
        env["PATH"] = os.environ["PATH"]
    for k, v in (extra or {}).items():
        if k and v is not None:
            env[str(k)] = str(v)
    return env


def _systemd_quote(arg: str) -> str:
    if not arg or any(ch in arg for ch in (" ", "\t", '"', "'", "\\", "$")):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$") + '"'
    return arg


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
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": list(freehand_argv or _default_argv(port)),
        "WorkingDirectory": str((cwd or assistant_home.workspace_dir()).resolve()),
        "EnvironmentVariables": _base_env(env),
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
    env_lines = [f'Environment="{k}={v.replace(chr(34), chr(92) + chr(34))}"' for k, v in _base_env(env).items()]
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


def install_service(
    platform: str = "auto",
    *,
    label: str = "",
    port: int | None = None,
    cwd: Path | None = None,
    freehand_argv: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    target = resolve_platform(platform)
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
    return {"platform": target, "path": str(path), "hint": hint}


def uninstall_service(platform: str = "auto", *, label: str = "") -> dict[str, Any]:
    target = resolve_platform(platform)
    path = service_file_path(target, label=label)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return {"platform": target, "path": str(path), "removed": existed}
