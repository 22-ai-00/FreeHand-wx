"""Turnkey service configuration generators and activators for launchd, systemd, and Windows Task Scheduler."""
from __future__ import annotations

import getpass
import inspect
import json
import math
import ntpath
import os
import plistlib
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Sequence

from freehand.assistant import home as assistant_home
from freehand.runtime import auth, osutil, pylaunch

DEFAULT_LAUNCHD_LABEL = "com.freehand.gateway"
DEFAULT_SYSTEMD_NAME = "freehand-gateway"
DEFAULT_WINDOWS_TASK_NAME = "RayGateway"
_DEFAULT_UPDATE_SYSTEMD_UNITS: tuple[str, ...] = (
    "freehand-gateway.service",
    "freehand-daemon.service",
)
_KNOWN_GATEWAY_EXTERNAL_PLATFORMS: frozenset[str] = frozenset({
    "feishu",
    "telegram",
    "discord",
    "slack",
    "dingtalk",
    "email",
})
_EXTERNAL_REQUIRED_SECRET_SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    "feishu": (("app_id", "app_id_env"), ("app_secret", "app_secret_env")),
    "telegram": (("bot_token", "bot_token_env"),),
    "discord": (("bot_token", "bot_token_env"),),
    "slack": (("app_token", "app_token_env"), ("bot_token", "bot_token_env")),
    "dingtalk": (("client_id", "client_id_env"), ("client_secret", "client_secret_env")),
    "email": (
        ("imap_host", "imap_host_env"),
        ("smtp_host", "smtp_host_env"),
        ("address", "address_env"),
        ("password", "password_env"),
    ),
}
_EXTERNAL_ENV_ONLY_VARS: dict[str, tuple[str, ...]] = {
    "feishu": ("FEISHU_APP_ID", "FEISHU_APP_SECRET"),
    "telegram": ("TELEGRAM_BOT_TOKEN",),
    "discord": ("DISCORD_BOT_TOKEN",),
    "slack": ("SLACK_APP_TOKEN", "SLACK_BOT_TOKEN"),
    "dingtalk": ("DINGTALK_CLIENT_ID", "DINGTALK_CLIENT_SECRET"),
    "email": ("EMAIL_IMAP_HOST", "EMAIL_SMTP_HOST", "EMAIL_ADDRESS", "EMAIL_PASSWORD"),
}
# Exceed each adapter's own connect/readiness timeout so healthy slow handshakes are not aborted early.
_CHANNEL_HEALTH_DEFAULT_TIMEOUTS: dict[str, int] = {
    "feishu": 45,
    "telegram": 90,
    "discord": 35,
    "slack": 65,
    "dingtalk": 45,
    "email": 160,
}
_ACTIVE_SYSTEMD_STATES: frozenset[str] = frozenset({"active", "activating", "reloading"})
_TRANSIENT_FREEHAND_UNIT_PREFIXES: tuple[str, ...] = (
    "freehand-update-",
    "freehand-daemon-restart-",
)
_SYSTEMD_RUN_DIR = Path("/run/systemd/system")
_SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")
_RUN_USER_DIR = Path("/run/user")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_TASK_RE = re.compile(r"[^A-Za-z0-9._-]+")
_USER_MANAGER_SERVICE_RE = re.compile(r"^user@\d+\.service$")
_SYSTEMD_UNIT_SCAN_MAX_BYTES = 32 * 1024
_LAUNCHD_PLIST_SCAN_MAX_BYTES = 128 * 1024
_DEFAULT_LAUNCHD_LABELS: frozenset[str] = frozenset({DEFAULT_LAUNCHD_LABEL, "com.ray.gateway"})
_RAY_CLI_NAMES: frozenset[str] = frozenset({"ray", "freehand", "freehand-wx"})
_LAUNCHD_PID_PRINT_RE = re.compile(r"(?m)^\s*pid\s*=\s*(\d+)\s*$")
_LAUNCHD_PID_LIST_RE = re.compile(r'"PID"\s*=\s*(\d+)\s*;')
_LAUNCHD_PATH_PRINT_RE = re.compile(r"(?m)^\s+path\s*=\s*(.+?)\s*$")
_LAUNCHD_DETACHED_RESTART_SCRIPT = (
    "import json, os, subprocess, sys, time, urllib.request\n"
    "home, wait_s, delay_s, ctl, domain, label, plist_path, loaded_f, unm_f = (\n"
    "    sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4],\n"
    "    sys.argv[5], sys.argv[6], sys.argv[7], sys.argv[8] == '1', sys.argv[9] == '1',\n"
    ")\n"
    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "def _read_state():\n"
    "    try:\n"
    "        with open(os.path.join(home, 'web.json'), encoding='utf-8') as f:\n"
    "            st = json.load(f)\n"
    "        base = str(st.get('url', '')).split('/?', 1)[0]\n"
    "        tok = str(st.get('token', ''))\n"
    "        return base, tok\n"
    "    except Exception:\n"
    "        return '', ''\n"
    "deadline = time.monotonic() + max(0.0, wait_s)\n"
    "while wait_s > 0 and time.monotonic() < deadline:\n"
    "    try:\n"
    "        base, tok = _read_state()\n"
    "        if not base or not tok:\n"
    "            break\n"
    "        req = urllib.request.Request(base + '/api/ping', headers={'Authorization': 'Bearer ' + tok})\n"
    "        with opener.open(req, timeout=2.0) as r:\n"
    "            ans = json.loads(r.read() or b'{}')\n"
    "        if not ans.get('busy'):\n"
    "            break\n"
    "    except Exception:\n"
    "        break\n"
    "    time.sleep(0.5)\n"
    "if delay_s > 0:\n"
    "    time.sleep(delay_s)\n"
    "if unm_f:\n"
    "    try:\n"
    "        base, tok = _read_state()\n"
    "        if base and tok:\n"
    "            hdrs = {'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'}\n"
    "            req = urllib.request.Request(base + '/api/shutdown', data=b'{\"force\": true}',\n"
    "                                         method='POST', headers=hdrs)\n"
    "            try:\n"
    "                with opener.open(req, timeout=3.0):\n"
    "                    pass\n"
    "            except Exception:\n"
    "                pass\n"
    "            stop_deadline = time.monotonic() + 5.0\n"
    "            while time.monotonic() < stop_deadline:\n"
    "                try:\n"
    "                    preq = urllib.request.Request(base + '/api/ping',\n"
    "                                                  headers={'Authorization': 'Bearer ' + tok})\n"
    "                    with opener.open(preq, timeout=1.0):\n"
    "                        pass\n"
    "                except Exception:\n"
    "                    break\n"
    "                time.sleep(0.1)\n"
    "    except Exception:\n"
    "        pass\n"
    "target = f'{domain}/{label}'\n"
    "if not loaded_f and plist_path:\n"
    "    subprocess.call([ctl, 'bootstrap', domain, plist_path])\n"
    "rc = subprocess.call([ctl, 'kickstart', '-k', target])\n"
    "if rc != 0 and plist_path:\n"
    "    subprocess.call([ctl, 'bootout', target])\n"
    "    subprocess.call([ctl, 'bootstrap', domain, plist_path])\n"
    "    rc = subprocess.call([ctl, 'kickstart', '-k', target])\n"
    "raise SystemExit(rc)\n"
)
_SYSTEMD_SHOW_PROPS: tuple[str, ...] = (
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "KillMode",
    "Restart",
    "FragmentPath",
    "User",
    "Environment",
    "EnvironmentFiles",
    "ExecStart",
)
_SYSTEMD_ENV_FILE_MAX_BYTES = 64 * 1024
_SYSTEMD_ENV_FILE_LINE_RE = re.compile(r"^(.*?)\s+\(ignore_errors=(yes|no)\)\s*$")
_SYSTEMD_UPDATE_XDG_ENV_KEYS: tuple[str, ...] = (
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_BIN_HOME",
)
_SYSTEMD_UPDATE_INSTALLER_ENV_KEYS: tuple[str, ...] = (
    "UV_TOOL_DIR",
    "UV_TOOL_BIN_DIR",
    "UV_CACHE_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "UV_PYTHON_BIN_DIR",
    "UV_PYTHON",
    "UV_CONFIG_FILE",
    "UV_NO_CONFIG",
    "UV_LINK_MODE",
    "UV_OFFLINE",
    "UV_SYSTEM_CERTS",
    "PIPX_HOME",
    "PIPX_BIN_DIR",
    "PIPX_MAN_DIR",
    "PIPX_SHARED_LIBS",
    "PIPX_DEFAULT_PYTHON",
    "PIP_CACHE_DIR",
)
_SYSTEMD_IDLE_RESTART_SCRIPT = (
    "import json, os, subprocess, sys, time, urllib.request\n"
    "home, wait_s, delay_s, ctl = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), sys.argv[4:]\n"
    "if delay_s > 0:\n"
    "    time.sleep(delay_s)\n"
    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "deadline = time.monotonic() + max(0.0, wait_s)\n"
    "while wait_s > 0 and time.monotonic() < deadline:\n"
    "    try:\n"
    "        with open(os.path.join(home, 'web.json'), encoding='utf-8') as f:\n"
    "            st = json.load(f)\n"
    "        base = str(st.get('url', '')).split('/?', 1)[0]\n"
    "        tok = str(st.get('token', ''))\n"
    "        if not base or not tok:\n"
    "            break\n"
    "        req = urllib.request.Request(base + '/api/ping', headers={'Authorization': 'Bearer ' + tok})\n"
    "        with opener.open(req, timeout=2.0) as r:\n"
    "            ans = json.loads(r.read() or b'{}')\n"
    "        if not ans.get('busy'):\n"
    "            break\n"
    "    except Exception:\n"
    "        break\n"
    "    time.sleep(0.5)\n"
    "raise SystemExit(subprocess.call(ctl))\n"
)
_SYSTEMD_CHANNEL_HEALTH_SCRIPT = (
    "import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request\n"
    "home = sys.argv[1]\n"
    "timeout_s = max(1.0, float(sys.argv[2]))\n"
    "expected = [a.strip().lower() for a in sys.argv[3:] if a.strip()]\n"
    "expected_set = set(expected)\n"
    "opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
    "def _scrub(text):\n"
    "    s = ' '.join(str(text or '').split())\n"
    "    s = re.sub(r'(?i)(bearer\\s+)\\S+', r'\\1[REDACTED]', s)\n"
    "    s = re.sub(r'sk-[A-Za-z0-9_-]{8,}', '[REDACTED]', s)\n"
    "    s = re.sub(\n"
    "        r'(?i)([\\x27\"]?(?:token|secret|password|api_key|access_key|access_token|ticket)'\n"
    "        r'[\\x27\"]?\\s*[:=]\\s*)(?:\"[^\"]+\"|\\x27[^\\x27]+\\x27|[^\\s&,;}\\]]+)',\n"
    "        r'\\1[REDACTED]',\n"
    "        s,\n"
    "    )\n"
    "    s = re.sub(r'https?://\\S+', '[URL]', s)\n"
    "    return s[:240]\n"
    "deadline = time.monotonic() + timeout_s\n"
    "last_detail = 'waiting for web.json'\n"
    "while True:\n"
    "    try:\n"
    "        with open(os.path.join(home, 'web.json'), encoding='utf-8') as f:\n"
    "            st = json.load(f)\n"
    "    except Exception as exc:\n"
    "        last_detail = 'web.json unavailable (' + type(exc).__name__ + ')'\n"
    "        st = None\n"
    "    if isinstance(st, dict):\n"
    "        base = str(st.get('url') or '').split('/?', 1)[0].rstrip('/')\n"
    "        tok = str(st.get('token') or '')\n"
    "        if base:\n"
    "            parsed = urllib.parse.urlparse(base)\n"
    "            if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):\n"
    "                sys.stderr.write('Channel health check refused non-loopback gateway URL.\\n')\n"
    "                raise SystemExit(1)\n"
    "            if tok:\n"
    "                try:\n"
    "                    req = urllib.request.Request(\n"
    "                        base + '/api/gateway/status',\n"
    "                        headers={'Authorization': 'Bearer ' + tok},\n"
    "                    )\n"
    "                    with opener.open(req, timeout=2.0) as r:\n"
    "                        gw = json.loads(r.read() or b'{}')\n"
    "                except urllib.error.HTTPError as exc:\n"
    "                    last_detail = 'gateway status HTTP ' + str(exc.code)\n"
    "                    gw = None\n"
    "                except Exception as exc:\n"
    "                    last_detail = 'gateway status error (' + type(exc).__name__ + ')'\n"
    "                    gw = None\n"
    "                if isinstance(gw, dict):\n"
    "                    if gw.get('enabled') is False:\n"
    "                        if not expected:\n"
    "                            raise SystemExit(0)\n"
    "                        if st.get('gateway') is False:\n"
    "                            sys.stderr.write(\n"
    "                                'Channel health check failed: gateway is disabled while '\n"
    "                                'expected channels (' + ', '.join(expected) + ') are configured.\\n'\n"
    "                            )\n"
    "                            raise SystemExit(1)\n"
    "                        last_detail = 'gateway disabled while waiting for ' + ', '.join(expected)\n"
    "                    elif gw.get('enabled') is not True:\n"
    "                        last_detail = 'gateway not enabled yet'\n"
    "                    else:\n"
    "                        adapters = gw.get('adapters') if isinstance(gw.get('adapters'), list) else []\n"
    "                        by_plat = {}\n"
    "                        for item in adapters:\n"
    "                            if not isinstance(item, dict):\n"
    "                                continue\n"
    "                            plat = str(item.get('platform') or '').strip().lower()\n"
    "                            if plat:\n"
    "                                by_plat[plat] = item\n"
    "                        errors = []\n"
    "                        for plat, item in sorted(by_plat.items()):\n"
    "                            if (plat != 'local' or plat in expected_set) and item.get('state') == 'error':\n"
    "                                msg = _scrub(item.get('error') or 'startup error')\n"
    "                                errors.append(plat + '=error (' + msg + ')')\n"
    "                        if errors:\n"
    "                            sys.stderr.write('Channel health check failed: ' + '; '.join(errors) + '\\n')\n"
    "                            raise SystemExit(1)\n"
    "                        if not expected:\n"
    "                            raise SystemExit(0)\n"
    "                        states = {p: str((by_plat.get(p) or {}).get('state') or 'missing') for p in expected}\n"
    "                        if all(states[p] == 'connected' for p in expected):\n"
    "                            sys.stdout.write('Verified channels connected: ' + ', '.join(expected) + '\\n')\n"
    "                            raise SystemExit(0)\n"
    "                        last_detail = ', '.join(p + '=' + states[p] for p in expected)\n"
    "            else:\n"
    "                last_detail = 'gateway auth token missing in web.json'\n"
    "        else:\n"
    "            last_detail = 'gateway URL missing in web.json'\n"
    "    if time.monotonic() >= deadline:\n"
    "        sys.stderr.write(\n"
    "            'Channel health check timed out after ' + str(int(timeout_s)) + 's: ' + last_detail + '\\n'\n"
    "        )\n"
    "        raise SystemExit(1)\n"
    "    time.sleep(0.5)\n"
)
_RAY_STATUS_HEALTH_SH = (
    'ray_bin="$1"; timeout_s="$2"; shift 2\n'
    'elapsed=0\n'
    'last_detail="no status yet"\n'
    'while [ "$elapsed" -lt "$timeout_s" ]; do\n'
    '  out=$("$ray_bin" gateway status 2>/dev/null || true)\n'
    '  if [ -n "$out" ]; then\n'
    '    err_plats=$(printf "%s\\n" "$out" | sed -n "s/^  - \\([^:]*\\): error.*/\\1=error/p" | head -n 5 || true)\n'
    '    if [ -n "$err_plats" ]; then\n'
    '      printf "Channel health check failed: %s\\n" "$err_plats" >&2\n'
    '      exit 1\n'
    '    fi\n'
    '    all_ok=1\n'
    '    summary=""\n'
    '    for plat in "$@"; do\n'
    '      line=$(printf "%s\\n" "$out" | grep -E "^  - ${plat}: " | head -n 1 || true)\n'
    '      case "$line" in\n'
    '        "  - ${plat}: connected"*)\n'
    '          summary="${summary:+$summary, }${plat}=connected"\n'
    '          ;;\n'
    '        *)\n'
    '          all_ok=0\n'
    '          summary="${summary:+$summary, }${plat}=not_connected"\n'
    '          ;;\n'
    '      esac\n'
    '    done\n'
    '    last_detail="$summary"\n'
    '    if [ "$all_ok" -eq 1 ]; then\n'
    '      printf "Verified channels connected: %s\\n" "$summary"\n'
    '      exit 0\n'
    '    fi\n'
    '  fi\n'
    '  elapsed=$((elapsed + 1))\n'
    '  [ "$elapsed" -lt "$timeout_s" ] && sleep 1\n'
    'done\n'
    'printf "Channel health check timed out after %ss: %s\\n" "$timeout_s" "$last_detail" >&2\n'
    'exit 1\n'
)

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
        hint = (
            f"systemctl daemon-reload && systemctl enable {shlex.quote(unit_name)} "
            f"&& systemctl restart {shlex.quote(unit_name)}"
        )
    else:
        hint = (
            f"systemctl --user daemon-reload && "
            f"systemctl --user enable {shlex.quote(unit_name)} && "
            f"systemctl --user restart {shlex.quote(unit_name)}"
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
        enable_cmd = ["systemctl", "enable", unit_name]
        restart_cmd = ["systemctl", "restart", unit_name]
        commands.extend([reload_cmd, enable_cmd, restart_cmd])
        rc1, out1, err1 = _invoke_runner(runner, reload_cmd, env=sub_env)
        if rc1 != 0:
            err_msg = (err1 or out1 or f"daemon-reload exit {rc1}").strip()
            if _is_systemd_unavailable_error(err_msg):
                result["commands"] = commands
                return _fallback_daemon(err_msg)
            start_error = err_msg
        else:
            rc2, out2, err2 = _invoke_runner(runner, enable_cmd, env=sub_env)
            if rc2 != 0:
                err_msg = (err2 or out2 or f"enable exit {rc2}").strip()
                if _is_systemd_unavailable_error(err_msg):
                    result["commands"] = commands
                    return _fallback_daemon(err_msg)
                start_error = err_msg
            else:
                rc3, out3, err3 = _invoke_runner(runner, restart_cmd, env=sub_env)
                if rc3 == 0:
                    started = True
                else:
                    err_msg = (err3 or out3 or f"restart exit {rc3}").strip()
                    if _is_systemd_unavailable_error(err_msg):
                        result["commands"] = commands
                        return _fallback_daemon(err_msg)
                    start_error = err_msg
    else:
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        enable_cmd = ["systemctl", "--user", "enable", unit_name]
        restart_cmd = ["systemctl", "--user", "restart", unit_name]
        commands.extend([reload_cmd, enable_cmd, restart_cmd])
        rc1, out1, err1 = _invoke_runner(runner, reload_cmd, env=sub_env)
        if rc1 != 0:
            err_msg = (err1 or out1 or f"daemon-reload exit {rc1}").strip()
            if _is_systemd_unavailable_error(err_msg):
                result["commands"] = commands
                return _fallback_daemon(err_msg)
            start_error = err_msg
        else:
            rc2, out2, err2 = _invoke_runner(runner, enable_cmd, env=sub_env)
            if rc2 != 0:
                err_msg = (err2 or out2 or f"enable exit {rc2}").strip()
                if _is_systemd_unavailable_error(err_msg):
                    result["commands"] = commands
                    return _fallback_daemon(err_msg)
                start_error = err_msg
            else:
                rc3, out3, err3 = _invoke_runner(runner, restart_cmd, env=sub_env)
                if rc3 == 0:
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
                    err_msg = (err3 or out3 or f"restart exit {rc3}").strip()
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


def read_proc_cgroup(pid: int | str = "self", *, proc_root: Path = Path("/proc")) -> str:
    """Return raw `/proc/<pid>/cgroup` contents, or an empty string if unavailable."""
    try:
        return (proc_root / str(pid) / "cgroup").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def parse_systemd_cgroup(cgroup_text: str) -> tuple[str, str] | None:
    """Extract `(unit_name, scope)` for a `.service` unit from `/proc/<pid>/cgroup` text.

    Supports cgroup v2 (`0::/...`), cgroup v1 (`N:name=systemd:/...`), and hybrid layouts.
    Distinguishes user services under `user@<uid>.service/.../<unit>.service` (`scope='user'`)
    from system services (`scope='system'`), ignoring `user@<uid>.service` itself and `.scope` units.
    """
    for line in str(cgroup_text or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        _hier, controllers, raw_path = parts
        ctrl_tokens = [tok.strip() for tok in controllers.split(",") if tok.strip()]
        if controllers != "" and "name=systemd" not in ctrl_tokens and "systemd" not in ctrl_tokens:
            continue
        segments = [seg for seg in raw_path.strip().split("/") if seg]
        if not segments:
            continue
        user_mgr_idx = next(
            (idx for idx, seg in enumerate(segments) if _USER_MANAGER_SERVICE_RE.match(seg)),
            None,
        )
        if user_mgr_idx is not None:
            for seg in reversed(segments[user_mgr_idx + 1:]):
                if seg.endswith(".service"):
                    return seg, "user"
            continue
        for seg in reversed(segments):
            if seg.endswith(".service"):
                return seg, "system"
    return None


def is_same_systemd_cgroup(
    unit_name: str,
    *,
    scope: str | None = None,
    cgroup_text: str | None = None,
    proc_root: Path = Path("/proc"),
) -> bool:
    """Return True if the current process runs inside `unit_name`'s systemd cgroup."""
    _base, normalized_unit = _normalize_systemd_unit_name(unit_name)
    text = read_proc_cgroup("self", proc_root=proc_root) if cgroup_text is None else cgroup_text
    parsed = parse_systemd_cgroup(text)
    if parsed is None:
        return False
    self_unit, self_scope = parsed
    if self_unit != normalized_unit:
        return False
    if scope is not None and self_scope != scope:
        return False
    return True


def _parse_systemd_show(stdout: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in str(stdout or "").splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        clean_val = val.strip()
        # systemd emits one EnvironmentFiles= line per configured file.
        if clean_key == "EnvironmentFiles" and props.get(clean_key):
            props[clean_key] = f"{props[clean_key]}\n{clean_val}"
        else:
            props[clean_key] = clean_val
    return props


def _parse_systemd_environment_files(raw_env_files: str) -> list[tuple[str, bool]]:
    entries: list[tuple[str, bool]] = []
    for raw_line in str(raw_env_files or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _SYSTEMD_ENV_FILE_LINE_RE.match(line)
        if match is not None:
            raw_path = match.group(1).strip()
            ignore_errors = match.group(2) == "yes"
        else:
            raw_path = line
            ignore_errors = False
        if raw_path.startswith("-"):
            ignore_errors = True
            raw_path = raw_path[1:]
        if len(raw_path) >= 2 and raw_path[0] == raw_path[-1] and raw_path[0] in ("'", '"'):
            raw_path = raw_path[1:-1]
        if raw_path:
            entries.append((raw_path, ignore_errors))
    return entries


def _read_systemd_environment_file(path: Path) -> dict[str, str] | None:
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _SYSTEMD_ENV_FILE_MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    env_map: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            continue
        clean_val = val.strip()
        if len(clean_val) >= 2 and clean_val[0] == clean_val[-1] and clean_val[0] in ("'", '"'):
            if clean_val[0] == "'":
                clean_val = clean_val[1:-1]
            else:
                clean_val = (
                    clean_val[1:-1]
                    .replace(r"\\", "\x00")
                    .replace(r'\"', '"')
                    .replace(r"\n", "\n")
                    .replace(r"\r", "\r")
                    .replace(r"\t", "\t")
                    .replace("\x00", "\\")
                )
        env_map[clean_key] = clean_val
    return env_map


def _parse_systemd_environment(raw_env: str) -> dict[str, str]:
    env_map: dict[str, str] = {}
    text = str(raw_env or "").strip()
    if not text:
        return env_map
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    for token in tokens:
        if "=" not in token:
            continue
        key, val = token.split("=", 1)
        if key:
            env_map[key] = val
    return env_map


def _collect_systemd_unit_env(props: dict[str, str]) -> tuple[dict[str, str], bool]:
    """Collect Environment= and EnvironmentFiles= entries in systemd precedence order."""
    unit_env = _parse_systemd_environment(props.get("Environment", ""))
    indeterminate = False
    for raw_path, ignore_errors in _parse_systemd_environment_files(props.get("EnvironmentFiles", "")):
        resolved_raw = raw_path.replace("%h", str(Path.home()))
        if any(ch in resolved_raw for ch in ("%", "*", "?", "[")):
            indeterminate = True
            continue
        ef_path = Path(resolved_raw).expanduser()
        try:
            exists = ef_path.exists()
        except OSError:
            indeterminate = True
            continue
        if not exists:
            if ignore_errors:
                continue
            indeterminate = True
            continue
        ef_vars = _read_systemd_environment_file(ef_path)
        if ef_vars is None:
            indeterminate = True
            continue
        # systemd applies EnvironmentFile= after Environment=, so file values override directive values.
        unit_env.update(ef_vars)
    return unit_env, indeterminate


def _evaluate_systemd_unit_home(
    props: dict[str, str],
    *,
    require_explicit: bool = False,
) -> str:
    """Classify a unit's Environment/EnvironmentFiles as 'match', 'mismatch', or 'indeterminate'."""
    unit_env, indeterminate = _collect_systemd_unit_env(props)
    if indeterminate:
        return "indeterminate"
    cur_fh = auth.home().expanduser().resolve()
    cur_ah = assistant_home.assistant_home().expanduser().resolve()
    unit_fh = unit_env.get("FREEHAND_HOME")
    unit_ah = unit_env.get("FREEHAND_ASSISTANT_HOME")
    if unit_fh:
        if Path(unit_fh).expanduser().resolve() != cur_fh:
            return "mismatch"
    if unit_ah:
        if Path(unit_ah).expanduser().resolve() != cur_ah:
            return "mismatch"
    if unit_fh or unit_ah:
        return "match"
    if require_explicit:
        return "mismatch"
    default_fh = (Path.home() / ".freehand").expanduser().resolve()
    return "match" if cur_fh == default_fh else "mismatch"


def _systemd_unit_matches_home(
    props: dict[str, str],
    *,
    require_explicit: bool = False,
) -> bool:
    """Verify a systemd unit's Environment/EnvironmentFiles target the active Ray/FreeHand home."""
    return _evaluate_systemd_unit_home(props, require_explicit=require_explicit) == "match"


def _discover_installed_systemd_units(
    scope: str,
    *,
    unit_dirs: Sequence[Path] | None = None,
) -> list[str]:
    """Scan the scope's unit dir(s) for small regular `.service` files mentioning Ray/FreeHand."""
    if unit_dirs is None:
        resolved_scope = resolve_linux_scope(scope)
        dirs: Sequence[Path] = (
            (_SYSTEMD_SYSTEM_DIR,)
            if resolved_scope == "system"
            else (Path.home() / ".config" / "systemd" / "user",)
        )
    else:
        dirs = unit_dirs

    found: set[str] = set()
    for raw_dir in dirs:
        unit_dir = Path(raw_dir)
        try:
            if not unit_dir.is_dir():
                continue
            entries = list(unit_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".service"):
                continue
            try:
                st = entry.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > _SYSTEMD_UNIT_SCAN_MAX_BYTES:
                    continue
                text = entry.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lower = text.lower()
            if (
                "FREEHAND_HOME" in text
                or "FREEHAND_ASSISTANT_HOME" in text
                or "freehand" in lower
                or "ray" in lower
            ):
                found.add(entry.name)
    return sorted(found)


def _resolve_linux_binary(name: str, env: dict[str, str], *, runner: CommandRunner | None) -> str | None:
    if runner is not None:
        return name
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    for candidate in (f"/usr/bin/{name}", f"/bin/{name}"):
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def detect_managed_systemd_service(
    *,
    daemon_pid: int | None = None,
    label: str = "",
    scope: str = "auto",
    runner: CommandRunner | None = None,
    proc_root: Path = Path("/proc"),
    platform: str = "auto",
    unit_dirs: Sequence[Path] | None = None,
) -> dict[str, Any] | None:
    """Detect whether the persistent daemon is managed by a Linux systemd service.

    When `daemon_pid` is running, checks `/proc/<daemon_pid>/cgroup` first so custom unit
    labels are recognized, and verifies ownership via `systemctl show` (`MainPID == daemon_pid`,
    or active unit in the same cgroup matching `FREEHAND_HOME`). When stopped, matches the
    installed unit only if its `Environment` matches the active `FREEHAND_HOME` / assistant home.
    """
    if resolve_platform(platform) != "linux":
        return None
    if runner is None and not _has_system_systemd():
        return None

    candidates: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    _default_base, default_unit = _normalize_systemd_unit_name("")
    explicit_unit = _normalize_systemd_unit_name(label)[1] if str(label or "").strip() else ""
    primary_unit = explicit_unit or default_unit
    if daemon_pid is not None and int(daemon_pid) > 0:
        pid_cg = parse_systemd_cgroup(read_proc_cgroup(int(daemon_pid), proc_root=proc_root))
        if pid_cg is not None:
            cg_unit, cg_scope = pid_cg
            if (not explicit_unit or cg_unit == explicit_unit) and (scope == "auto" or cg_scope == scope):
                seen.add((cg_unit, cg_scope))
                candidates.append((cg_unit, cg_scope, "pid_cgroup"))

    resolved_scope = resolve_linux_scope(scope)
    if (primary_unit, resolved_scope) not in seen:
        seen.add((primary_unit, resolved_scope))
        candidates.append((primary_unit, resolved_scope, "unit_file"))
    if daemon_pid is None and not explicit_unit:
        for scanned_unit in _discover_installed_systemd_units(resolved_scope, unit_dirs=unit_dirs):
            if (scanned_unit, resolved_scope) not in seen:
                seen.add((scanned_unit, resolved_scope))
                candidates.append((scanned_unit, resolved_scope, "unit_file_scan"))

    for unit_name, cand_scope, source in candidates:
        sub_env = _build_systemd_env(cand_scope)
        ctl = _resolve_linux_binary("systemctl", sub_env, runner=runner)
        if not ctl:
            return None
        prefix = [ctl] if cand_scope == "system" else [ctl, "--user"]
        show_cmd = [
            *prefix,
            "show",
            unit_name,
            *(f"--property={prop}" for prop in _SYSTEMD_SHOW_PROPS),
        ]
        rc, out, _err = _invoke_runner(runner, show_cmd, env=sub_env)
        if rc != 0:
            continue
        props = _parse_systemd_show(out)
        if props.get("LoadState") != "loaded":
            continue
        try:
            main_pid = int(props.get("MainPID") or 0)
        except ValueError:
            main_pid = 0

        is_known_ray_unit = (
            (unit_name == default_unit)
            or (bool(explicit_unit) and unit_name == explicit_unit)
        )

        if daemon_pid is not None and int(daemon_pid) > 0:
            pid_matches = (main_pid == int(daemon_pid)) or (
                source == "pid_cgroup"
                and props.get("ActiveState") == "active"
                and _systemd_unit_matches_home(props, require_explicit=not is_known_ray_unit)
            )
            if not pid_matches:
                continue
        else:
            active_state = props.get("ActiveState", "").lower()
            unit_file_state = props.get("UnitFileState", "").lower()
            if active_state == "inactive" and unit_file_state in ("disabled", "masked", "masked-runtime"):
                continue
            if not _systemd_unit_matches_home(props, require_explicit=not is_known_ray_unit):
                continue

        return {
            "managed_by": "systemd",
            "unit": unit_name,
            "scope": cand_scope,
            "load_state": props.get("LoadState", ""),
            "active_state": props.get("ActiveState", ""),
            "sub_state": props.get("SubState", ""),
            "main_pid": main_pid,
            "kill_mode": props.get("KillMode", ""),
            "restart_policy": props.get("Restart", ""),
            "fragment_path": props.get("FragmentPath", ""),
            "user": props.get("User", ""),
            "in_same_cgroup": is_same_systemd_cgroup(
                unit_name,
                scope=cand_scope,
                proc_root=proc_root,
            ),
        }
    return None


def detect_active_systemd_services(
    *,
    daemon_pid: int | None = None,
    runner: CommandRunner | None = None,
    proc_root: Path = Path("/proc"),
    platform: str = "auto",
    scopes: Sequence[str] = ("user", "system"),
    unit_dirs: dict[str, Sequence[Path]] | Sequence[Path] | None = None,
    raise_on_indeterminate: bool = False,
) -> list[dict[str, Any]]:
    """Detect all active/activating FreeHand/Ray Linux systemd services across requested scopes."""
    if resolve_platform(platform) != "linux":
        return []
    if runner is None and not _has_system_systemd():
        return []

    resolved_scopes: list[str] = []
    for raw_scope in scopes:
        cand = resolve_linux_scope(raw_scope)
        if cand not in resolved_scopes:
            resolved_scopes.append(cand)
    if not resolved_scopes:
        return []

    self_cgroup = read_proc_cgroup("self", proc_root=proc_root)
    candidates: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    if daemon_pid is not None and int(daemon_pid) > 0:
        pid_cg = parse_systemd_cgroup(read_proc_cgroup(int(daemon_pid), proc_root=proc_root))
        if pid_cg is not None:
            cg_unit, cg_scope = pid_cg
            if (
                cg_scope in resolved_scopes
                and not cg_unit.startswith(_TRANSIENT_FREEHAND_UNIT_PREFIXES)
                and (cg_unit, cg_scope) not in seen
            ):
                seen.add((cg_unit, cg_scope))
                candidates.append((cg_unit, cg_scope, "pid_cgroup"))

    for cand_scope in resolved_scopes:
        for unit_name in _DEFAULT_UPDATE_SYSTEMD_UNITS:
            if (unit_name, cand_scope) not in seen:
                seen.add((unit_name, cand_scope))
                candidates.append((unit_name, cand_scope, "default_unit"))

    for cand_scope in resolved_scopes:
        dirs = unit_dirs.get(cand_scope, ()) if isinstance(unit_dirs, dict) else unit_dirs
        for scanned_unit in _discover_installed_systemd_units(cand_scope, unit_dirs=dirs):
            if scanned_unit.startswith(_TRANSIENT_FREEHAND_UNIT_PREFIXES):
                continue
            if (scanned_unit, cand_scope) not in seen:
                seen.add((scanned_unit, cand_scope))
                candidates.append((scanned_unit, cand_scope, "unit_file_scan"))

    active_services: list[dict[str, Any]] = []
    manager_env_cache: dict[str, dict[str, str]] = {}
    for unit_name, cand_scope, source in candidates:
        sub_env = _build_systemd_env(cand_scope)
        ctl = _resolve_linux_binary("systemctl", sub_env, runner=runner)
        if not ctl:
            continue
        prefix = [ctl] if cand_scope == "system" else [ctl, "--user"]
        show_cmd = [
            *prefix,
            "show",
            unit_name,
            *(f"--property={prop}" for prop in _SYSTEMD_SHOW_PROPS),
        ]
        rc, out, _err = _invoke_runner(runner, show_cmd, env=sub_env)
        if rc != 0:
            continue
        props = _parse_systemd_show(out)
        if props.get("LoadState") != "loaded":
            continue
        active_state = props.get("ActiveState", "").strip().lower()
        if active_state not in _ACTIVE_SYSTEMD_STATES:
            continue
        try:
            main_pid = int(props.get("MainPID") or 0)
        except ValueError:
            main_pid = 0

        is_known_ray_unit = unit_name in _DEFAULT_UPDATE_SYSTEMD_UNITS
        if source == "pid_cgroup" and daemon_pid is not None and int(daemon_pid) > 0:
            if main_pid != int(daemon_pid):
                verdict = _evaluate_systemd_unit_home(
                    props,
                    require_explicit=not is_known_ray_unit,
                )
                if verdict == "indeterminate" and raise_on_indeterminate:
                    raise RuntimeError(
                        f"Cannot verify home ownership for active systemd unit {unit_name} ({cand_scope} scope): "
                        "an EnvironmentFile could not be read or resolved. Refusing direct in-place update; "
                        "re-run with sufficient permissions or stop/upgrade/start the service manually."
                    )
                if verdict != "match":
                    continue
        else:
            verdict = _evaluate_systemd_unit_home(
                props,
                require_explicit=not is_known_ray_unit,
            )
            if verdict == "indeterminate" and raise_on_indeterminate:
                raise RuntimeError(
                    f"Cannot verify home ownership for active systemd unit {unit_name} ({cand_scope} scope): "
                    "an EnvironmentFile could not be read or resolved. Refusing direct in-place update; "
                    "re-run with sufficient permissions or stop/upgrade/start the service manually."
                )
            if verdict != "match":
                continue

        has_gateway = not _exec_start_disables_gateway(props.get("ExecStart", ""))
        unit_channels: list[str] = []
        if has_gateway:
            if cand_scope not in manager_env_cache:
                manager_env_cache[cand_scope] = _read_systemd_manager_env(
                    ctl, cand_scope, sub_env, runner=runner,
                )
            unit_env, _indet = _collect_systemd_unit_env(props)
            base_env = manager_env_cache[cand_scope] or sub_env
            merged_env = {**base_env, **unit_env}
            # Store only non-secret channel names on the service record.
            unit_channels = enabled_external_channels(env=merged_env)

        active_services.append({
            "managed_by": "systemd",
            "unit": unit_name,
            "scope": cand_scope,
            "load_state": props.get("LoadState", ""),
            "active_state": props.get("ActiveState", ""),
            "sub_state": props.get("SubState", ""),
            "main_pid": main_pid,
            "kill_mode": props.get("KillMode", ""),
            "restart_policy": props.get("Restart", ""),
            "fragment_path": props.get("FragmentPath", ""),
            "user": props.get("User", ""),
            "gateway": has_gateway,
            "enabled_channels": unit_channels,
            "in_same_cgroup": is_same_systemd_cgroup(
                unit_name,
                scope=cand_scope,
                cgroup_text=self_cgroup,
                proc_root=proc_root,
            ),
        })
    return active_services


def restart_systemd_service(
    unit_name: str,
    *,
    scope: str = "user",
    detach: bool = False,
    delay_s: float = 1.0,
    wait_idle_s: float = 0.0,
    timeout_s: float = 30.0,
    old_pid: int | None = None,
    current_url: str | None = None,
    runner: CommandRunner | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Restart a managed Linux systemd daemon service.

    When `detach=True` (used when the caller runs inside `unit_name`'s own cgroup), schedules
    the `systemctl [--user] restart` in a separate transient unit via `systemd-run [--user]`
    so `KillMode=control-group` does not kill the restart command before the new service starts.
    """
    _base, normalized_unit = _normalize_systemd_unit_name(unit_name)
    resolved_scope = resolve_linux_scope(scope)
    sub_env = _build_systemd_env(resolved_scope)
    ctl = _resolve_linux_binary("systemctl", sub_env, runner=runner)
    if not ctl:
        raise RuntimeError(f"Cannot restart systemd service {normalized_unit}: systemctl not found on PATH.")
    restart_cmd = (
        [ctl, "restart", normalized_unit]
        if resolved_scope == "system"
        else [ctl, "--user", "restart", normalized_unit]
    )
    manual_restart = " ".join(shlex.quote(part) for part in restart_cmd)

    delay_val = max(0.0, float(delay_s))
    wait_idle_val = max(0.0, float(wait_idle_s))

    if detach:
        srun = _resolve_linux_binary("systemd-run", sub_env, runner=runner)
        if not srun:
            srun_hint = (
                f"systemd-run --collect {manual_restart}"
                if resolved_scope == "system"
                else f"systemd-run --user --collect {manual_restart}"
            )
            raise RuntimeError(
                f"Caller is inside {normalized_unit}'s cgroup and `systemd-run` was not found; "
                "refusing in-cgroup stop/start because systemd KillMode=control-group would terminate "
                f"the restart mid-flight. Run `{srun_hint}` or `{manual_restart}` from outside the service cgroup."
            )
        transient_unit = f"freehand-daemon-restart-{int(time.time())}-{os.getpid()}-{secrets.token_hex(3)}.service"
        if wait_idle_val > 0.0:
            if not getattr(sys, "frozen", False):
                py_bin: str | None = sys.executable
            else:
                py_bin = (
                    _resolve_linux_binary("python3", sub_env, runner=runner)
                    or _resolve_linux_binary("python", sub_env, runner=runner)
                )
            if not py_bin:
                raise RuntimeError(
                    f"Cannot honor --wait-idle for {normalized_unit} in a frozen CLI build "
                    "because neither `python3` nor `python` was found on PATH. "
                    f"Re-run with `--wait-idle 0` or run `{manual_restart}` from outside "
                    "the service cgroup."
                )
            payload_cmd = [
                py_bin,
                "-c",
                _SYSTEMD_IDLE_RESTART_SCRIPT,
                str(auth.home()),
                f"{wait_idle_val:.3f}",
                f"{delay_val:.3f}",
                *restart_cmd,
            ]
        elif delay_val > 0.0:
            sh_bin = "/bin/sh" if (runner is not None or Path("/bin/sh").exists()) else (shutil.which("sh") or "sh")
            payload_cmd = [sh_bin, "-c", f"sleep {delay_val:.3f} && exec {manual_restart}"]
        else:
            payload_cmd = list(restart_cmd)

        run_cmd = [srun]
        if resolved_scope == "user":
            run_cmd.append("--user")
        run_cmd.extend([
            f"--unit={transient_unit}",
            "--collect",
            f"--description=Restart {normalized_unit} outside its cgroup",
        ])
        if resolved_scope == "user":
            for env_key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
                env_val = sub_env.get(env_key)
                if env_val:
                    run_cmd.append(f"--setenv={env_key}={env_val}")
        run_cmd.append("--")
        run_cmd.extend(payload_cmd)

        rc, out, err = _invoke_runner(runner, run_cmd, env=sub_env)
        if rc != 0:
            detail = (err or out or f"exit {rc}").strip()
            raise RuntimeError(
                f"Failed to schedule detached systemd restart for {normalized_unit} via systemd-run ({detail}); "
                "refusing in-cgroup stop/start to avoid KillMode=control-group termination. "
                f"Run `{manual_restart}` from outside the service cgroup."
            )
        result: dict[str, Any] = {
            "managed_by": "systemd",
            "unit": normalized_unit,
            "scope": resolved_scope,
            "detached": True,
            "scheduled": True,
            "in_same_cgroup": True,
            "transient_unit": transient_unit,
            "delay_s": delay_val,
            "wait_idle_s": wait_idle_val,
            "commands": [run_cmd],
        }
        if current_url:
            result["url"] = current_url
        return result

    rc, out, err = _invoke_runner(runner, restart_cmd, env=sub_env)
    if rc != 0:
        detail = (err or out or f"exit {rc}").strip()
        raise RuntimeError(f"Failed to restart systemd service {normalized_unit} ({resolved_scope}): {detail}")

    if status_fn is None:
        from freehand import daemon
        probe = daemon.status
    else:
        probe = status_fn

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    last: dict[str, Any] = {}
    while True:
        try:
            raw = probe()
            last = raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001
            last = {}
        new_pid = last.get("pid")
        pid_ready = old_pid is None or new_pid is None or new_pid != old_pid
        if last.get("running") and pid_ready:
            return {
                "url": last.get("url") or current_url or "",
                "pid": new_pid,
                "version": last.get("version"),
                "build": last.get("build"),
                "persistent": bool(last.get("persistent", True)),
                "reused": False,
                "stale": False,
                "managed_by": "systemd",
                "unit": normalized_unit,
                "scope": resolved_scope,
                "detached": False,
                "in_same_cgroup": False,
                "commands": [restart_cmd],
            }
        if time.monotonic() >= deadline:
            journal_hint = (
                f"journalctl -u {shlex.quote(normalized_unit)}"
                if resolved_scope == "system"
                else f"journalctl --user -u {shlex.quote(normalized_unit)}"
            )
            raise RuntimeError(
                f"Systemd service {normalized_unit} restarted, but daemon did not become ready "
                f"within {float(timeout_s):.0f}s; check `{journal_hint}`."
            )
        time.sleep(0.25)


def _resolve_installer_binary(name: str, env: dict[str, str], *, runner: CommandRunner | None) -> str | None:
    raw = str(name or "").strip()
    if not raw:
        return None
    cand_path = Path(raw)
    if cand_path.is_absolute():
        if runner is not None or (cand_path.is_file() and os.access(raw, os.X_OK)):
            return raw
        return None
    found = shutil.which(raw, path=env.get("PATH"))
    if found:
        return found
    home = Path.home()
    for directory in (
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        Path("/usr/local/bin"),
        Path("/usr/bin"),
        Path("/bin"),
    ):
        probe = directory / raw
        if probe.is_file() and os.access(probe, os.X_OK):
            return str(probe)
    if runner is not None:
        return raw
    return None


def _resolve_sh_binary(env: dict[str, str], *, runner: CommandRunner | None) -> str:
    if runner is not None or (Path("/bin/sh").is_file() and os.access("/bin/sh", os.X_OK)):
        return "/bin/sh"
    found = shutil.which("sh", path=env.get("PATH"))
    if found:
        return found
    if Path("/usr/bin/sh").is_file() and os.access("/usr/bin/sh", os.X_OK):
        return "/usr/bin/sh"
    raise RuntimeError("POSIX shell /bin/sh not found; cannot run systemd-safe update.")


def _build_systemd_update_env(
    scope: str,
    sub_env: dict[str, str],
    resolved_upgrade_bin: str,
    *,
    preserve_xdg: bool = True,
) -> dict[str, str]:
    prefix_resolved = Path(sys.prefix).resolve()
    bin_inside_prefix = False
    installer_dir = ""
    if os.path.isabs(resolved_upgrade_bin):
        bin_parent = Path(resolved_upgrade_bin).parent
        try:
            parent_resolved = bin_parent.resolve()
            bin_inside_prefix = parent_resolved == prefix_resolved or prefix_resolved in parent_resolved.parents
        except OSError:
            bin_inside_prefix = False
        if not bin_inside_prefix and not _is_ephemeral_path(str(bin_parent), windows=False):
            installer_dir = str(bin_parent)

    # Pass a non-None tool_bin_dir so build_service_path does not infer the soon-to-be-replaced venv bin dir.
    raw_path = build_service_path(
        base_path=sub_env.get("PATH", ""),
        tool_bin_dir=installer_dir,
        platform="linux",
    )
    path_entries: list[str] = []
    seen_entries: set[str] = set()
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        if not bin_inside_prefix:
            try:
                entry_resolved = Path(entry).resolve()
                if entry_resolved == prefix_resolved or prefix_resolved in entry_resolved.parents:
                    continue
            except OSError:
                pass
        if entry not in seen_entries:
            seen_entries.add(entry)
            path_entries.append(entry)

    cargo_bin = os.path.normpath(str(Path.home() / ".cargo" / "bin"))
    if (
        (Path(cargo_bin).is_dir() or installer_dir == cargo_bin)
        and not _is_ephemeral_path(cargo_bin, windows=False)
        and cargo_bin not in seen_entries
    ):
        path_entries.append(cargo_bin)

    safe_keys: list[tuple[str, str]] = [
        ("PATH", os.pathsep.join(path_entries)),
        ("HOME", str(sub_env.get("HOME") or Path.home())),
    ]
    if scope == "user":
        safe_keys.extend([
            ("XDG_RUNTIME_DIR", str(sub_env.get("XDG_RUNTIME_DIR") or "")),
            ("DBUS_SESSION_BUS_ADDRESS", str(sub_env.get("DBUS_SESSION_BUS_ADDRESS") or "")),
        ])
    safe_keys.extend([
        ("FREEHAND_HOME", str(sub_env.get("FREEHAND_HOME") or auth.home())),
        ("FREEHAND_ASSISTANT_HOME", str(sub_env.get("FREEHAND_ASSISTANT_HOME") or assistant_home.assistant_home())),
    ])
    if scope == "user" or preserve_xdg:
        for key in _SYSTEMD_UPDATE_XDG_ENV_KEYS:
            safe_keys.append((key, str(sub_env.get(key) or "")))
    for key in _SYSTEMD_UPDATE_INSTALLER_ENV_KEYS:
        safe_keys.append((key, str(sub_env.get(key) or "")))

    result: dict[str, str] = {}
    for key, val in safe_keys:
        if val and not any(ch in val for ch in ("\r", "\n", "\x00")) and not re.search(r"://[^/\s]*@", val):
            result[key] = val
    return result


def _default_install_target() -> Path:
    """Return the installed `freehand` package directory (falling back to `sys.prefix`)."""
    try:
        import freehand
        pkg_file = getattr(freehand, "__file__", None)
        if pkg_file:
            return Path(pkg_file).resolve().parent
    except Exception:  # noqa: BLE001
        pass
    return Path(sys.prefix)


def _resolve_system_upgrade_user(
    services: Sequence[dict[str, Any]],
    *,
    runner: CommandRunner | None,
    install_prefix: Path | None = None,
) -> tuple[str, int | None, int | None, str | None] | None:
    """Resolve the account that should execute the upgrade inside a system-scope unit.

    Prefers the owner of the actual installed package directory (covering ``pip --user``,
    ``uv tool``, ``pipx``, and root-owned system installs) so a root-owned site-packages
    is upgraded as root even when the unit sets ``User=``, while a user-owned package
    (even under a root-owned interpreter ``sys.prefix``) is upgraded as its owning account.
    """
    try:
        import pwd
    except ImportError:
        pwd = None  # type: ignore[assignment]

    target_path = (
        install_prefix
        if install_prefix is not None
        else (_default_install_target() if runner is None else None)
    )
    if target_path is not None:
        try:
            owner_uid: int | None = int(os.stat(target_path.resolve()).st_uid)
        except OSError:
            owner_uid = None
        if owner_uid == 0:
            return None
        if owner_uid is not None:
            if pwd is not None:
                try:
                    pw = pwd.getpwuid(owner_uid)
                    return pw.pw_name, pw.pw_uid, pw.pw_gid, pw.pw_dir
                except KeyError:
                    pass
            raise RuntimeError(
                f"Cannot determine account name for non-root package owner UID {owner_uid}; "
                "refusing to run system-scope upgrade as root."
            )

    explicit_users: list[str] = []
    for svc in services:
        raw_user = str(svc.get("user") or "").strip()
        if not raw_user or raw_user in ("root", "0"):
            continue
        if raw_user not in explicit_users:
            explicit_users.append(raw_user)

    if len(explicit_users) > 1:
        raise RuntimeError(
            "Active system-scope Ray/FreeHand units run as different users "
            f"({', '.join(explicit_users)}); refusing to guess which account should run the upgrade."
        )

    target: str | None = explicit_users[0] if explicit_users else None
    if target is None:
        return None

    if pwd is not None:
        try:
            pw = pwd.getpwuid(int(target)) if target.isdigit() else pwd.getpwnam(target)
            return pw.pw_name, pw.pw_uid, pw.pw_gid, pw.pw_dir
        except (KeyError, ValueError):
            pass
    if runner is None:
        raise RuntimeError(
            f"Configured system-scope service user {target!r} was not found; "
            "refusing to run upgrade as root."
        )
    return target, None, None, None


def _resolve_privdrop_prefix(
    target_user: str,
    uid: int | None,
    gid: int | None,
    env: dict[str, str],
    *,
    runner: CommandRunner | None,
) -> list[str]:
    """Build a privilege-drop command prefix so root-run system units upgrade as the service user."""
    if uid is not None and gid is not None:
        setpriv_bin = _resolve_linux_binary("setpriv", env, runner=runner)
        if setpriv_bin:
            return [setpriv_bin, f"--reuid={uid}", f"--regid={gid}", "--init-groups", "--"]

    runuser_bin: str | None = None
    if runner is not None:
        runuser_bin = "runuser"
    else:
        found = shutil.which("runuser", path=env.get("PATH"))
        if found:
            runuser_bin = found
        else:
            for candidate in ("/usr/sbin/runuser", "/sbin/runuser"):
                p = Path(candidate)
                if p.is_file() and os.access(p, os.X_OK):
                    runuser_bin = str(p)
                    break
    if runuser_bin:
        return [runuser_bin, "-p", "-u", target_user, "--"]

    raise RuntimeError(
        f"System-scope service runs as non-root user {target_user!r}, but neither `setpriv` nor "
        "`runuser` was found; refusing to run the upgrade as root and leave root-owned files."
    )


def _resolve_secret_from_env(
    cfg: dict[str, Any],
    key: str,
    env_key: str,
    env_map: Mapping[str, str],
) -> str:
    env_name = cfg.get(env_key)
    if isinstance(env_name, str) and env_name.strip():
        value = str(env_map.get(env_name.strip(), "")).strip()
        if value:
            return value
    raw = cfg.get(key)
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", raw)
    if match:
        return str(env_map.get(match.group(1), "")).strip()
    return raw


def _parse_systemd_show_environment(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        val = value
        if len(val) >= 3 and val.startswith("$'") and val.endswith("'"):
            inner = val[2:-1]
            try:
                val = bytes(inner, "utf-8").decode("unicode_escape")
            except (ValueError, UnicodeError):
                val = inner
        elif len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            try:
                parts = shlex.split(val)
                val = parts[0] if len(parts) == 1 else val[1:-1]
            except ValueError:
                val = val[1:-1]
        parsed[key] = val
    return parsed


def _read_systemd_manager_env(
    ctl: str,
    scope: str,
    sub_env: dict[str, str],
    *,
    runner: CommandRunner | None = None,
) -> dict[str, str]:
    prefix = [ctl] if scope == "system" else [ctl, "--user"]
    try:
        rc, out, _err = _invoke_runner(runner, [*prefix, "show-environment"], env=sub_env)
    except Exception:  # noqa: BLE001
        return {}
    if rc != 0 or not out:
        return {}
    return _parse_systemd_show_environment(out)


def enabled_external_channels(
    channels_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Read-only lookup of enabled external channels from channels.json, secrets.env, or env vars."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    if channels_path is not None:
        path = Path(channels_path)
        root = path.parent
    else:
        raw_home = str(env_map.get("FREEHAND_ASSISTANT_HOME") or "").strip()
        root = Path(raw_home).expanduser() if raw_home else assistant_home._resolve_home_path()
        path = root / "channels.json"
    secrets_vars = assistant_home.parse_secrets_env(root / "secrets.env")
    # Match load_secrets_env(override=False): explicit environment variables override secrets.env.
    effective_env: dict[str, str] = {**secrets_vars, **env_map}
    adapters: dict[str, Any] = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("adapters"), dict):
            adapters = data["adapters"]
    except (OSError, ValueError):
        adapters = {}
    enabled: set[str] = set()
    configured: set[str] = set()
    for raw_plat, cfg in adapters.items():
        plat = str(raw_plat or "").strip().lower()
        if not plat or plat == "local" or not isinstance(cfg, dict) or not cfg:
            continue
        configured.add(plat)
        flag = cfg.get("enabled")
        if flag is False:
            continue
        if flag is True:
            enabled.add(plat)
            continue
        secret_specs = _EXTERNAL_REQUIRED_SECRET_SPECS.get(plat)
        if secret_specs is not None:
            if all(_resolve_secret_from_env(cfg, k, ek, effective_env) for k, ek in secret_specs):
                enabled.add(plat)
        elif any(v not in (None, "", False, [], {}) for k, v in cfg.items() if k != "enabled"):
            enabled.add(plat)
    for plat, req_vars in _EXTERNAL_ENV_ONLY_VARS.items():
        if plat not in configured and all(str(effective_env.get(v) or "").strip() for v in req_vars):
            enabled.add(plat)
    return sorted(enabled)


_VALUE_TAKING_TOP_FLAGS: frozenset[str] = frozenset({
    "--model",
    "--provider",
    "--api-base",
    "--api-key-env",
    "--lang",
    "--effort",
    "--resume",
    "-r",
    "--attach",
})
_EXEC_START_END_RE = re.compile(r"\s;\s(?:ignore_errors|flags|start_time|stop_time|pid|code|status)=")


def _extract_exec_start_tokens(exec_start: str) -> list[str]:
    text = str(exec_start or "").strip()
    if not text:
        return []
    if "argv[]=" in text:
        after = text.split("argv[]=", 1)[1]
        match = _EXEC_START_END_RE.search(after)
        text = after[: match.start()].strip() if match else after.rstrip(" }").strip()
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if len(tokens) >= 3 and Path(tokens[0]).name.lower() in ("sh", "bash", "dash", "zsh") and tokens[1] == "-c":
        try:
            tokens = shlex.split(tokens[2])
        except ValueError:
            tokens = tokens[2].split()
    return tokens


def _exec_start_disables_gateway(exec_start: str) -> bool:
    tokens = _extract_exec_start_tokens(exec_start)
    if not tokens:
        return False
    cli_args: list[str] | None = None
    for idx, tok in enumerate(tokens):
        name = Path(tok).name.lower().removesuffix(".exe")
        if name in _RAY_CLI_NAMES and idx + 1 < len(tokens) and tokens[idx + 1].lower() in ("daemon", "gateway", "web"):
            cli_args = tokens[idx + 1 :]
            break
    if cli_args is None:
        for idx in range(len(tokens) - 1, -1, -1):
            if Path(tokens[idx]).name.lower().removesuffix(".exe") in _RAY_CLI_NAMES:
                cli_args = tokens[idx + 1 :]
                break
    if cli_args is None:
        cli_args = tokens[1:]
    sub_cmd = ""
    sub_args: list[str] = []
    pos = 0
    while pos < len(cli_args):
        arg = cli_args[pos]
        if arg in _VALUE_TAKING_TOP_FLAGS:
            pos += 2
            continue
        if arg.startswith("-"):
            pos += 1
            continue
        if arg in ("daemon", "gateway", "web"):
            sub_cmd = arg
            sub_args = cli_args[pos + 1 :]
            break
        pos += 1
    if sub_cmd == "daemon":
        return "--no-gateway" in sub_args
    if sub_cmd == "gateway":
        return False
    if sub_cmd == "web":
        return not ("--gateway" in sub_args or "--persistent" in sub_args)
    return "--no-gateway" in cli_args


def _service_has_gateway(svc: Mapping[str, Any]) -> bool:
    gw_flag = svc.get("gateway")
    if isinstance(gw_flag, bool):
        return gw_flag
    exec_start = str(svc.get("exec_start") or "").strip()
    if exec_start:
        return not _exec_start_disables_gateway(exec_start)
    return True


def _is_venv_prefix(prefix: Path) -> bool:
    try:
        resolved = prefix.resolve()
        base_resolved = Path(sys.base_prefix).resolve()
    except OSError:
        return False
    return (
        (prefix / "pyvenv.cfg").exists()
        or (prefix / "uv-receipt.toml").exists()
        or resolved != base_resolved
    )


def _is_inside_prefix(candidate: Path, prefix_resolved: Path) -> bool:
    try:
        parent_resolved = candidate.parent.resolve()
        if parent_resolved == prefix_resolved or prefix_resolved in parent_resolved.parents:
            return True
    except OSError:
        pass
    try:
        target_resolved = candidate.resolve()
        if target_resolved == prefix_resolved or prefix_resolved in target_resolved.parents:
            return True
    except OSError:
        pass
    return False


def _resolve_system_python(env: dict[str, str], *, runner: CommandRunner | None) -> str | None:
    """Resolve a system python3/python outside the active venv/tool prefix."""
    prefix = Path(sys.prefix)
    prefix_resolved = prefix.resolve()
    is_venv = _is_venv_prefix(prefix)
    search_dirs: list[str] = [p for p in str(env.get("PATH") or "").split(os.pathsep) if p]
    for std_dir in ("/usr/bin", "/usr/local/bin", "/bin"):
        if std_dir not in search_dirs:
            search_dirs.append(std_dir)
    for exe_name in ("python3", "python"):
        for directory in search_dirs:
            cand = Path(directory) / exe_name
            if not cand.is_absolute():
                continue
            if is_venv and _is_inside_prefix(cand, prefix_resolved):
                continue
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    if runner is not None:
        return "/usr/bin/python3"
    return None


def _resolve_non_venv_binary(name: str, env: dict[str, str]) -> str | None:
    prefix = Path(sys.prefix)
    prefix_resolved = prefix.resolve()
    is_venv = _is_venv_prefix(prefix)
    search_dirs: list[str] = [p for p in str(env.get("PATH") or "").split(os.pathsep) if p]
    home = Path.home()
    for extra in (str(home / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"):
        if extra not in search_dirs:
            search_dirs.append(extra)
    for directory in search_dirs:
        cand = Path(directory) / name
        if not cand.is_absolute():
            continue
        if is_venv and _is_inside_prefix(cand, prefix_resolved):
            continue
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _build_channel_health_cmd(
    python_bin: str | None,
    freehand_home: Path | str,
    expected_channels: Sequence[str],
    *,
    timeout_s: int = 20,
    sh_bin: str = "/bin/sh",
    ray_bin: str | None = None,
) -> list[str] | None:
    channels = [str(ch).strip().lower() for ch in expected_channels if str(ch).strip()]
    if not channels:
        return None
    wait_s = max(1, int(timeout_s))
    if python_bin:
        return [
            str(python_bin),
            "-c",
            _SYSTEMD_CHANNEL_HEALTH_SCRIPT,
            str(freehand_home),
            str(wait_s),
            *channels,
        ]
    if ray_bin:
        return [sh_bin, "-c", _RAY_STATUS_HEALTH_SH, "_", str(ray_bin), str(wait_s), *channels]
    return None


def _build_systemd_update_script(
    *,
    ctl: str,
    scope: str,
    units: Sequence[str],
    upgrade_cmd: Sequence[str],
    delay_s: float,
    health_timeout_s: int = 20,
    upgrade_privdrop_prefix: Sequence[str] | None = None,
    channel_check_cmd: Sequence[str] | None = None,
) -> str:
    ctl_prefix = shlex.quote(ctl) if scope == "system" else f"{shlex.quote(ctl)} --user"
    units_q = " ".join(shlex.quote(u) for u in units)
    upgrade_q = " ".join(shlex.quote(str(part)) for part in upgrade_cmd)
    max_checks = max(1, int(health_timeout_s))

    lines: list[str] = []
    if delay_s > 0.0:
        lines.append(f"sleep {delay_s:.3f}")
    lines.extend([
        "stop_rc=0",
        f"{ctl_prefix} stop {units_q} || stop_rc=$?",
        "upgrade_rc=0",
        'if [ "$stop_rc" -eq 0 ]; then',
    ])
    if upgrade_privdrop_prefix:
        privdrop_q = " ".join(shlex.quote(str(part)) for part in upgrade_privdrop_prefix)
        lines.extend([
            '  if [ "$(id -u)" -eq 0 ]; then',
            f"    {privdrop_q} {upgrade_q} || upgrade_rc=$?",
            "  else",
            f"    {upgrade_q} || upgrade_rc=$?",
            "  fi",
        ])
    else:
        lines.append(f"  {upgrade_q} || upgrade_rc=$?")
    lines.extend([
        "else",
        '  upgrade_rc="$stop_rc"',
        "fi",
        "start_rc=0",
        f"{ctl_prefix} start {units_q} || start_rc=$?",
        "active_rc=0",
        f"for u in {units_q}; do",
        "  ok=0",
        "  i=0",
        f'  while [ "$i" -lt {max_checks} ]; do',
        f'    if {ctl_prefix} is-active --quiet "$u"; then',
        "      ok=1",
        "      break",
        "    fi",
        "    i=$((i + 1))",
        f'    [ "$i" -lt {max_checks} ] && sleep 1',
        "  done",
        '  if [ "$ok" -ne 1 ]; then',
        "    active_rc=1",
        "  fi",
        "done",
    ])
    if channel_check_cmd:
        check_q = " ".join(shlex.quote(str(part)) for part in channel_check_cmd)
        lines.extend([
            "channel_rc=0",
            'if [ "$upgrade_rc" -eq 0 ] && [ "$start_rc" -eq 0 ] && [ "$active_rc" -eq 0 ]; then',
            f"  {check_q} || channel_rc=$?",
            "fi",
        ])
    lines.extend([
        'if [ "$upgrade_rc" -ne 0 ]; then',
        '  exit "$upgrade_rc"',
        "fi",
        'if [ "$start_rc" -ne 0 ]; then',
        '  exit "$start_rc"',
        "fi",
    ])
    if channel_check_cmd:
        lines.extend([
            'if [ "$active_rc" -ne 0 ]; then',
            '  exit "$active_rc"',
            "fi",
            'exit "$channel_rc"',
        ])
    else:
        lines.append('exit "$active_rc"')
    return "\n".join(lines)


def run_systemd_safe_update(
    services: Sequence[dict[str, Any]],
    upgrade_cmd: Sequence[str],
    *,
    delay_s: float | None = None,
    wait: bool | None = None,
    health_timeout_s: int = 20,
    channel_health_timeout_s: int | None = None,
    channels_path: Path | None = None,
    verify_channels: bool = True,
    wait_timeout_s: float = 600.0,
    runner: CommandRunner | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run an atomic stop -> upgrade -> start -> is-active update in a transient systemd unit."""
    if not services:
        raise ValueError("services must contain at least one active systemd service.")
    if not upgrade_cmd:
        raise ValueError("upgrade_cmd must not be empty.")

    normalized: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    scopes: list[str] = []
    in_same_cgroup = False
    for svc in services:
        _base, unit_name = _normalize_systemd_unit_name(str(svc.get("unit") or ""))
        svc_scope = resolve_linux_scope(str(svc.get("scope") or "user"))
        if svc.get("in_same_cgroup"):
            in_same_cgroup = True
        if (unit_name, svc_scope) not in seen:
            seen.add((unit_name, svc_scope))
            normalized.append((unit_name, svc_scope))
        if svc_scope not in scopes:
            scopes.append(svc_scope)

    if len(scopes) > 1:
        grouped_lines: list[str] = []
        stop_parts: list[str] = []
        start_parts: list[str] = []
        for sc in scopes:
            sc_units = [u for u, s in normalized if s == sc]
            sc_units_q = " ".join(shlex.quote(u) for u in sc_units)
            sc_prefix = "systemctl" if sc == "system" else "systemctl --user"
            grouped_lines.append(f"  - {sc}: {', '.join(sc_units)}")
            stop_parts.append(f"{sc_prefix} stop {sc_units_q}")
            start_parts.insert(0, f"{sc_prefix} start {sc_units_q}")
        upgrade_q = " ".join(shlex.quote(str(part)) for part in upgrade_cmd)
        manual_mixed = " && ".join([*stop_parts, upgrade_q, *start_parts])
        raise RuntimeError(
            "Detected active Ray/FreeHand services in multiple systemd scopes; refusing to run an "
            "update inside a single systemd-run scope because doing so would miss services:\n"
            + "\n".join(grouped_lines)
            + f"\nRun manually from outside the service cgroups:\n  {manual_mixed}"
        )

    resolved_scope = scopes[0]
    units = [unit_name for unit_name, _sc in normalized]

    if delay_s is not None:
        effective_delay = float(delay_s)
        if not math.isfinite(effective_delay) or effective_delay < 0.0:
            raise ValueError(f"delay_s must be a non-negative finite number, got {delay_s!r}.")
    else:
        effective_delay = 3.0 if in_same_cgroup else 0.0
    effective_wait = False if in_same_cgroup else (True if wait is None else bool(wait))

    sub_env = _build_systemd_env(resolved_scope, env=env)
    ctl = _resolve_linux_binary("systemctl", sub_env, runner=runner)
    if not ctl:
        raise RuntimeError("Cannot run systemd-safe update: systemctl not found on PATH.")
    resolved_bin = _resolve_installer_binary(str(upgrade_cmd[0]), sub_env, runner=runner)
    if not resolved_bin:
        raise RuntimeError(
            f"Cannot run systemd-safe update: installer executable {upgrade_cmd[0]!r} not found. "
            "Refusing to stop active services."
        )
    resolved_upgrade = [resolved_bin, *(str(arg) for arg in upgrade_cmd[1:])]

    system_owner: tuple[str, int | None, int | None, str | None] | None = None
    privdrop_prefix: list[str] = []
    if resolved_scope == "system":
        system_owner = _resolve_system_upgrade_user(services, runner=runner)
        if system_owner is not None:
            owner_name, owner_uid, owner_gid, _owner_home = system_owner
            privdrop_prefix = _resolve_privdrop_prefix(
                owner_name,
                owner_uid,
                owner_gid,
                sub_env,
                runner=runner,
            )

    ctl_prefix = shlex.quote(ctl) if resolved_scope == "system" else f"{shlex.quote(ctl)} --user"
    units_q = " ".join(shlex.quote(u) for u in units)
    upgrade_q = " ".join(shlex.quote(p) for p in resolved_upgrade)
    manual_upgrade_q = (
        f"{' '.join(shlex.quote(p) for p in privdrop_prefix)} {upgrade_q}"
        if privdrop_prefix
        else upgrade_q
    )
    manual_cmd = f"{ctl_prefix} stop {units_q} && {manual_upgrade_q} && {ctl_prefix} start {units_q}"

    srun = _resolve_linux_binary("systemd-run", sub_env, runner=runner)
    if not srun:
        if in_same_cgroup:
            raise RuntimeError(
                f"Caller is inside {', '.join(units)}'s cgroup and `systemd-run` was not found; "
                "refusing in-cgroup stop/start because systemd KillMode=control-group would terminate "
                f"the update mid-flight. Run from outside the service cgroup:\n  {manual_cmd}"
            )
        raise RuntimeError(
            "`systemd-run` was not found; cannot run an isolated systemd-safe update. "
            f"Run manually:\n  {manual_cmd}"
        )

    sh_bin = _resolve_sh_binary(sub_env, runner=runner)
    transient_unit = f"freehand-update-{int(time.time())}-{os.getpid()}-{secrets.token_hex(3)}.service"
    journal_cmd = (
        f"journalctl -u {shlex.quote(transient_unit)}"
        if resolved_scope == "system"
        else f"journalctl --user -u {shlex.quote(transient_unit)}"
    )
    safe_setenv = _build_systemd_update_env(
        resolved_scope,
        sub_env,
        resolved_bin,
        preserve_xdg=(system_owner is None or not system_owner[3]),
    )
    if system_owner is not None and system_owner[3]:
        safe_setenv["HOME"] = system_owner[3]
    expected_set: set[str] = set()
    gateway_services = [svc for svc in services if _service_has_gateway(svc)]
    if verify_channels and gateway_services:
        needs_lookup_env = any(
            bool(svc.get("environment") or svc.get("environment_files"))
            or not ("enabled_channels" in svc and isinstance(svc.get("enabled_channels"), (list, tuple, set)))
            for svc in gateway_services
        )
        lookup_env = sub_env
        if needs_lookup_env and runner is None:
            manager_env = _read_systemd_manager_env(ctl, resolved_scope, sub_env, runner=None)
            if manager_env:
                lookup_env = manager_env
        for svc in gateway_services:
            if svc.get("environment") or svc.get("environment_files"):
                unit_props = {
                    "Environment": str(svc.get("environment") or ""),
                    "EnvironmentFiles": str(svc.get("environment_files") or ""),
                }
                unit_env, _indet = _collect_systemd_unit_env(unit_props)
                merged_env = {**lookup_env, **unit_env}
                svc_ch_path = None if "FREEHAND_ASSISTANT_HOME" in unit_env else channels_path
                expected_set.update(enabled_external_channels(channels_path=svc_ch_path, env=merged_env))
            elif "enabled_channels" in svc and isinstance(svc.get("enabled_channels"), (list, tuple, set)):
                for item in svc["enabled_channels"]:
                    name = str(item or "").strip().lower()
                    if name and name != "local":
                        expected_set.add(name)
            else:
                expected_set.update(enabled_external_channels(channels_path=channels_path, env=lookup_env))
    expected_channels = sorted(p for p in expected_set if p in _KNOWN_GATEWAY_EXTERNAL_PLATFORMS)
    effective_channel_timeout_s = (
        int(channel_health_timeout_s)
        if channel_health_timeout_s is not None
        else max((_CHANNEL_HEALTH_DEFAULT_TIMEOUTS.get(p, 30) for p in expected_channels), default=20)
    )
    channel_check_cmd: list[str] | None = None
    if expected_channels:
        sys_py = _resolve_system_python(safe_setenv, runner=runner)
        ray_bin = None if sys_py else _resolve_non_venv_binary("ray", safe_setenv)
        channel_check_cmd = _build_channel_health_cmd(
            sys_py,
            safe_setenv.get("FREEHAND_HOME") or auth.home(),
            expected_channels,
            timeout_s=effective_channel_timeout_s,
            sh_bin=sh_bin,
            ray_bin=ray_bin,
        )
        if channel_check_cmd is None:
            raise RuntimeError(
                f"Cannot verify enabled gateway channels ({', '.join(expected_channels)}) after restart "
                "because neither a non-venv python3/python nor a non-venv `ray` binary was found. "
                f"Refusing to skip channel verification; run manually:\n  {manual_cmd}"
            )
    script = _build_systemd_update_script(
        ctl=ctl,
        scope=resolved_scope,
        units=units,
        upgrade_cmd=resolved_upgrade,
        delay_s=effective_delay,
        health_timeout_s=health_timeout_s,
        upgrade_privdrop_prefix=privdrop_prefix,
        channel_check_cmd=channel_check_cmd,
    )

    run_cmd = [srun]
    if resolved_scope == "user":
        run_cmd.append("--user")
    run_cmd.append("--collect")
    if effective_wait:
        run_cmd.append("--wait")
    run_cmd.extend([
        f"--unit={transient_unit}",
        f"--description=FreeHand/Ray safe self-update ({', '.join(units)})",
    ])
    for env_key, env_val in safe_setenv.items():
        run_cmd.append(f"--setenv={env_key}={env_val}")
    run_cmd.extend(["--", sh_bin, "-c", script])

    if runner is not None:
        rc, out, err = _invoke_runner(runner, run_cmd, env=sub_env)
    else:
        run_timeout = float(wait_timeout_s) if effective_wait else 30.0
        try:
            proc = subprocess.run(
                run_cmd,
                env=sub_env,
                capture_output=True,
                text=True,
                timeout=run_timeout,
                check=False,
            )
            rc, out, err = int(proc.returncode), proc.stdout or "", proc.stderr or ""
        except subprocess.TimeoutExpired:
            rc = 124
            out = ""
            err = f"Timed out waiting for {transient_unit}; check `{journal_cmd}`."
        except (OSError, subprocess.SubprocessError) as exc:
            rc, out, err = 1, "", str(exc)

    if not effective_wait and rc != 0:
        detail = (err or out or f"exit {rc}").strip()
        raise RuntimeError(
            f"Failed to schedule systemd-safe update for {', '.join(units)} via systemd-run ({detail}); "
            "refusing unsafe direct update while managed services are running. "
            f"Run from outside the service cgroup:\n  {manual_cmd}"
        )

    return {
        "managed_by": "systemd",
        "scope": resolved_scope,
        "units": units,
        "in_same_cgroup": in_same_cgroup,
        "detached": not effective_wait,
        "waited": effective_wait,
        "scheduled": (rc == 0) if not effective_wait else True,
        "transient_unit": transient_unit,
        "delay_s": effective_delay,
        "upgrade_cmd": resolved_upgrade,
        "upgrade_user": system_owner[0] if system_owner is not None else "",
        "returncode": int(rc),
        "stdout": out,
        "stderr": err,
        "journal_cmd": journal_cmd,
        "verified_channels": list(expected_channels) if channel_check_cmd else [],
        "commands": [run_cmd],
    }


def _launchd_domain() -> str:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"gui/{uid}"


def _resolve_launchctl(*, runner: CommandRunner | None = None) -> str | None:
    if runner is not None:
        return "launchctl"
    found = shutil.which("launchctl")
    if found:
        return found
    fallback = Path("/bin/launchctl")
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def _is_ray_launchd_argv(argv: Sequence[str]) -> bool:
    args = [str(item) for item in argv]
    for i in range(1, len(args) - 1):
        if (args[i], args[i + 1]) not in (("daemon", "run"), ("gateway", "run")):
            continue
        if i == 1:
            if Path(args[0]).name.lower() in _RAY_CLI_NAMES:
                return True
            continue
        prev = args[i - 1]
        prefix = args[:i - 1]
        first_name = Path(args[0]).name.lower()
        if prev == "freehand":
            if "-m" in prefix:
                return True
            if "-c" in prefix and any("runpy.run_module" in tok for tok in prefix):
                return True
            if first_name in ("env", "uv"):
                return True
        elif Path(prev).name.lower() in _RAY_CLI_NAMES and first_name in ("env", "uv"):
            return True
    return False


def _launchd_env_matches_home(
    env_map: dict[str, str],
    *,
    require_explicit: bool = False,
) -> bool:
    cur_fh = auth.home().expanduser().resolve()
    cur_ah = assistant_home.assistant_home().expanduser().resolve()
    unit_fh = env_map.get("FREEHAND_HOME")
    unit_ah = env_map.get("FREEHAND_ASSISTANT_HOME")
    if unit_fh:
        if Path(unit_fh).expanduser().resolve() != cur_fh:
            return False
    if unit_ah:
        if Path(unit_ah).expanduser().resolve() != cur_ah:
            return False
    if unit_fh or unit_ah:
        return True
    if require_explicit:
        return False
    default_fh = (Path.home() / ".freehand").expanduser().resolve()
    default_ah = (Path.home() / ".ray-fh").expanduser().resolve()
    return cur_fh == default_fh and cur_ah == default_ah


def _parse_launchctl_print(stdout: str) -> dict[str, Any]:
    text = str(stdout or "")
    pid_match = _LAUNCHD_PID_PRINT_RE.search(text)
    pid_val = int(pid_match.group(1)) if pid_match else None
    pid = pid_val if (pid_val is not None and pid_val > 0) else None

    path = ""
    env_map: dict[str, str] = {}
    args: list[str] = []
    lines = text.splitlines()
    idx = 0
    in_nested = False
    while idx < len(lines):
        line = lines[idx]
        env_hdr = re.match(r"^(\s*)environment\s*=\s*\{\s*$", line)
        if env_hdr is not None:
            hdr_len = len(env_hdr.group(1))
            idx += 1
            while idx < len(lines):
                sub = lines[idx]
                close_m = re.match(r"^(\s*)\}\s*$", sub)
                if close_m is not None and len(close_m.group(1)) <= hdr_len:
                    break
                if " => " in sub:
                    key, val = sub.split(" => ", 1)
                    key_s = key.strip()
                    if key_s:
                        env_map[key_s] = val.strip()
                idx += 1
            idx += 1
            continue

        arg_hdr = re.match(r"^(\s*)arguments\s*=\s*\{\s*$", line)
        if arg_hdr is not None:
            hdr_len = len(arg_hdr.group(1))
            item_ws: str | None = None
            idx += 1
            while idx < len(lines):
                sub = lines[idx]
                close_m = re.match(r"^(\s*)\}\s*$", sub)
                if close_m is not None and len(close_m.group(1)) <= hdr_len:
                    break
                if item_ws is None:
                    if not sub.strip():
                        idx += 1
                        continue
                    lead = sub[:len(sub) - len(sub.lstrip(" \t"))]
                    if len(lead) > hdr_len:
                        item_ws = lead
                        args.append(sub[len(item_ws):])
                    else:
                        args.append(sub)
                elif sub.startswith(item_ws):
                    args.append(sub[len(item_ws):])
                elif args:
                    args[-1] += "\n" + sub
                else:
                    args.append(sub)
                idx += 1
            idx += 1
            continue

        if not in_nested and not path:
            path_m = _LAUNCHD_PATH_PRINT_RE.match(line)
            if path_m is not None:
                path = path_m.group(1).strip()
        if re.match(r"^\s+.+=\s*\{\s*$", line):
            in_nested = True
        elif in_nested and re.match(r"^\s*\}\s*$", line):
            in_nested = False
        idx += 1

    return {"pid": pid, "path": path, "env": env_map, "args": args}


def _parse_launchctl_list(stdout: str) -> dict[str, Any]:
    text = str(stdout or "")
    pid_match = _LAUNCHD_PID_LIST_RE.search(text)
    pid_val = int(pid_match.group(1)) if pid_match else None
    pid = pid_val if (pid_val is not None and pid_val > 0) else None
    args: list[str] = []
    block_m = re.search(r'"ProgramArguments"\s*=\s*\((.*?)\)\s*;', text, re.DOTALL)
    if block_m is not None:
        for raw in re.findall(r'"((?:[^"\\]|\\.)*)"', block_m.group(1)):
            args.append(raw.replace('\\"', '"').replace("\\\\", "\\"))
    return {"pid": pid, "args": args}


def _read_parent_pid(pid: int) -> int | None:
    try:
        ps_bin = shutil.which("ps") or "/bin/ps"
        proc = subprocess.run(
            [ps_bin, "-o", "ppid=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            return None
        val = int((proc.stdout or "").strip())
        return val if val > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _is_same_launchd_job(
    target_pids: Sequence[int | None],
    *,
    self_pid: int | None = None,
    parent_pid_fn: Callable[[int], int | None] | None = None,
    max_depth: int = 32,
) -> bool:
    targets = {int(p) for p in target_pids if p is not None and int(p) > 1}
    if not targets:
        return False
    cur = int(os.getpid() if self_pid is None else self_pid)
    if cur in targets:
        return True
    get_ppid = parent_pid_fn or _read_parent_pid
    visited: set[int] = {cur}
    for _ in range(max(0, int(max_depth))):
        ppid = get_ppid(cur)
        if ppid is None or ppid <= 0:
            break
        if ppid in targets:
            return True
        if ppid == 1 or ppid in visited:
            break
        visited.add(ppid)
        cur = ppid
    return False


def _probe_launchd_job(
    ctl: str,
    domain: str,
    label: str,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    rc, out, _err = _invoke_runner(runner, [ctl, "print", f"{domain}/{label}"])
    if rc == 0:
        parsed = _parse_launchctl_print(out)
        return {
            "loaded": True,
            "pid": parsed["pid"],
            "path": parsed["path"],
            "env": parsed["env"],
            "args": parsed["args"],
        }
    rc2, out2, _err2 = _invoke_runner(runner, [ctl, "list", label])
    if rc2 == 0:
        parsed2 = _parse_launchctl_list(out2)
        return {
            "loaded": True,
            "pid": parsed2["pid"],
            "path": "",
            "env": {},
            "args": parsed2["args"],
        }
    return {"loaded": False, "pid": None, "path": "", "env": {}, "args": []}


def _load_launchd_plist(path: Path) -> dict[str, Any] | None:
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _LAUNCHD_PLIST_SCAN_MAX_BYTES:
            return None
        data = plistlib.loads(path.read_bytes())
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _plist_argv(data: dict[str, Any]) -> list[str]:
    raw_args = data.get("ProgramArguments")
    argv = [str(item) for item in raw_args] if isinstance(raw_args, list) else []
    program = data.get("Program")
    if program is not None and str(program):
        prog_str = str(program)
        if not argv or argv[0] != prog_str:
            argv.insert(0, prog_str)
    return argv


def detect_managed_launchd_service(
    daemon_pid: int | None = None,
    label: str = "",
    *,
    plist_dirs: Sequence[Path] | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any] | None:
    """Detect whether the persistent daemon is managed by a macOS launchd LaunchAgent.

    Scans `plist_dirs` (defaulting to `~/Library/LaunchAgents`) for Ray/FreeHand plists,
    enforces `FREEHAND_HOME` / `FREEHAND_ASSISTANT_HOME` ownership checks so another home's
    agent is never matched, probes `launchctl print` (falling back to `launchctl list`),
    and checks whether the caller runs inside the launchd job's ancestor process tree.
    """
    if runner is None and resolve_platform("auto") != "macos":
        return None
    ctl = _resolve_launchctl(runner=runner)
    if not ctl:
        return None
    domain = _launchd_domain()
    raw_label = str(label or "").strip()
    explicit_label = raw_label[:-6] if raw_label.endswith(".plist") else raw_label
    dirs: tuple[Path, ...] = (
        (Path.home() / "Library" / "LaunchAgents",)
        if plist_dirs is None
        else tuple(Path(item) for item in plist_dirs)
    )

    disk_seen_labels: set[str] = set()
    candidates: list[tuple[str, Path | None]] = []
    queued_labels: set[str] = set()

    for plist_dir in dirs:
        try:
            if not plist_dir.is_dir():
                continue
            entries = sorted(plist_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".plist"):
                continue
            data = _load_launchd_plist(entry)
            if data is None:
                continue
            cand_label = str(data.get("Label") or "").strip() or entry.stem
            if explicit_label and cand_label != explicit_label:
                continue
            # Track seen disk labels so a rejected plist is never re-probed as a missing-plist fallback.
            disk_seen_labels.add(cand_label)
            if not _is_ray_launchd_argv(_plist_argv(data)):
                continue
            raw_env = data.get("EnvironmentVariables")
            env_vars = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
            require_explicit = cand_label not in _DEFAULT_LAUNCHD_LABELS
            if not _launchd_env_matches_home(env_vars, require_explicit=require_explicit):
                continue
            if cand_label not in queued_labels:
                queued_labels.add(cand_label)
                candidates.append((cand_label, entry))

    if explicit_label:
        if explicit_label not in disk_seen_labels and explicit_label not in queued_labels:
            candidates.append((explicit_label, None))
    elif DEFAULT_LAUNCHD_LABEL not in disk_seen_labels and DEFAULT_LAUNCHD_LABEL not in queued_labels:
        candidates.append((DEFAULT_LAUNCHD_LABEL, None))

    matches: list[dict[str, Any]] = []
    for cand_label, plist_path in candidates:
        probe = _probe_launchd_job(ctl, domain, cand_label, runner=runner)
        loaded = bool(probe["loaded"])
        if plist_path is None:
            if not loaded:
                continue
            if not _is_ray_launchd_argv(probe["args"]):
                continue
            require_explicit = cand_label not in _DEFAULT_LAUNCHD_LABELS
            if not _launchd_env_matches_home(probe["env"], require_explicit=require_explicit):
                continue
            resolved_plist = str(probe["path"] or "")
        else:
            resolved_plist = str(plist_path)
        launchd_pid = probe["pid"]
        in_same_job = _is_same_launchd_job((daemon_pid, launchd_pid))
        unmanaged_running = bool(daemon_pid and launchd_pid != daemon_pid)
        matches.append({
            "managed_by": "launchd",
            "label": cand_label,
            "domain": domain,
            "plist_path": resolved_plist,
            "loaded": loaded,
            "launchd_pid": launchd_pid,
            "in_same_job": in_same_job,
            "unmanaged_running": unmanaged_running,
        })

    if not matches:
        return None

    def _rank(item: dict[str, Any]) -> tuple[int, int, int, int]:
        pid_match = 1 if (daemon_pid is not None and item["launchd_pid"] == daemon_pid) else 0
        loaded_score = 1 if item["loaded"] else 0
        disk_score = 1 if item["plist_path"] else 0
        default_score = 1 if item["label"] == DEFAULT_LAUNCHD_LABEL else 0
        return (pid_match, loaded_score, disk_score, default_score)

    return max(matches, key=_rank)


def restart_launchd_service(
    label: str,
    *,
    domain: str = "",
    plist_path: str = "",
    loaded: bool = True,
    unmanaged_running: bool = False,
    detach: bool = False,
    delay_s: float = 1.0,
    wait_idle_s: float = 0.0,
    timeout_s: float = 30.0,
    old_pid: int | None = None,
    current_url: str | None = None,
    status_fn: Callable[[], dict[str, Any]] | None = None,
    stop_fn: Callable[[], Any] | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Restart a managed macOS launchd LaunchAgent service.

    When `detach=True` (caller runs inside the launchd job's own process tree), spawns a
    detached helper process that optionally waits for `/api/ping` idle, stops any stale
    unmanaged daemon, bootstraps unloaded plists, and calls `launchctl kickstart -k`.
    """
    ctl = _resolve_launchctl(runner=runner)
    if not ctl:
        raise RuntimeError(f"Cannot restart launchd service {label}: launchctl not found.")
    resolved_domain = str(domain or "").strip() or _launchd_domain()
    target = f"{resolved_domain}/{label}"
    kickstart_cmd = [ctl, "kickstart", "-k", target]
    delay_val = max(0.0, float(delay_s))
    wait_idle_val = max(0.0, float(wait_idle_s))

    if detach:
        if not getattr(sys, "frozen", False):
            py_bin: str | None = sys.executable
        else:
            py_bin = shutil.which("python3") or shutil.which("python")
        if py_bin:
            helper_cmd = [
                py_bin,
                "-c",
                _LAUNCHD_DETACHED_RESTART_SCRIPT,
                str(auth.home()),
                f"{wait_idle_val:.3f}",
                f"{delay_val:.3f}",
                ctl,
                resolved_domain,
                label,
                str(plist_path or ""),
                "1" if loaded else "0",
                "1" if unmanaged_running else "0",
            ]
        elif wait_idle_val > 0.0:
            manual = " ".join(shlex.quote(part) for part in kickstart_cmd)
            raise RuntimeError(
                f"Cannot honor --wait-idle for {label} in a frozen CLI build "
                "because neither `python3` nor `python` was found on PATH. "
                f"Re-run with `--wait-idle 0` or run `{manual}` from outside the launchd job."
            )
        else:
            sh_bin = shutil.which("sh") or "/bin/sh"
            q_ctl = shlex.quote(ctl)
            q_domain = shlex.quote(resolved_domain)
            q_target = shlex.quote(target)
            parts: list[str] = []
            if delay_val > 0.0:
                parts.append(f"sleep {delay_val:.3f}")
            if not loaded and plist_path:
                q_plist = shlex.quote(str(plist_path))
                parts.append(f"{q_ctl} bootstrap {q_domain} {q_plist} >/dev/null 2>&1 || true")
            kick = f"{q_ctl} kickstart -k {q_target}"
            if plist_path:
                q_plist = shlex.quote(str(plist_path))
                parts.append(
                    f"{kick} || ({q_ctl} bootout {q_target} >/dev/null 2>&1 || true; "
                    f"{q_ctl} bootstrap {q_domain} {q_plist} >/dev/null 2>&1 || true; {kick})"
                )
            else:
                parts.append(kick)
            helper_cmd = [sh_bin, "-c", "; ".join(parts)]

        osutil.popen_detached(
            helper_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        result: dict[str, Any] = {
            "managed_by": "launchd",
            "label": label,
            "domain": resolved_domain,
            "detached": True,
            "scheduled": True,
            "in_same_job": True,
            "delay_s": delay_val,
            "wait_idle_s": wait_idle_val,
            "commands": [helper_cmd],
        }
        if current_url:
            result["url"] = current_url
        return result

    if unmanaged_running and stop_fn is not None:
        stop_fn()

    commands: list[list[str]] = []
    if not loaded and plist_path:
        bootstrap_cmd = [ctl, "bootstrap", resolved_domain, str(plist_path)]
        commands.append(bootstrap_cmd)
        # Ignore already-loaded errors (e.g. exit 37); kickstart below verifies final state.
        _invoke_runner(runner, bootstrap_cmd)

    commands.append(list(kickstart_cmd))
    rc, out, err = _invoke_runner(runner, kickstart_cmd)
    if rc != 0 and plist_path:
        bootout_cmd = [ctl, "bootout", target]
        bootstrap_cmd = [ctl, "bootstrap", resolved_domain, str(plist_path)]
        commands.append(bootout_cmd)
        _invoke_runner(runner, bootout_cmd)
        commands.append(bootstrap_cmd)
        _b_rc, b_out, b_err = _invoke_runner(runner, bootstrap_cmd)
        commands.append(list(kickstart_cmd))
        rc, out, err = _invoke_runner(runner, kickstart_cmd)
        if rc != 0 and not (err or out).strip() and (b_err or b_out).strip():
            err = b_err or b_out

    if rc != 0:
        detail = (err or out or f"exit {rc}").strip()
        cmd_text = " ".join(shlex.quote(part) for part in kickstart_cmd)
        raise RuntimeError(
            f"Failed to restart launchd service {label} ({resolved_domain}) via `{cmd_text}`: {detail}"
        )

    if status_fn is None:
        from freehand import daemon
        probe = daemon.status
    else:
        probe = status_fn

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    last: dict[str, Any] = {}
    while True:
        try:
            raw = probe()
            last = raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001
            last = {}
        new_pid = last.get("pid")
        pid_ready = old_pid is None or new_pid != old_pid or unmanaged_running
        if last.get("running") and pid_ready:
            ready = dict(last)
            ready.update({
                "url": last.get("url") or current_url or "",
                "pid": new_pid,
                "version": last.get("version"),
                "build": last.get("build"),
                "persistent": bool(last.get("persistent", True)),
                "reused": False,
                "stale": False,
                "managed_by": "launchd",
                "label": label,
                "domain": resolved_domain,
                "detached": False,
                "in_same_job": False,
                "commands": commands,
            })
            return ready
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"launchd restarted {label} ({resolved_domain}), but daemon did not become ready "
                f"within {float(timeout_s):.0f}s."
            )
        time.sleep(0.25)
