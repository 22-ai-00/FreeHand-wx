"""Offline tests for Ray v0.2.6 native Windows support, install.ps1, install.sh CJK fix, and README contracts."""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from freehand import RAY_VERSION, __version__, cli, daemon
from freehand.assistant import auth_wizard, home as assistant_home, i18n, portable, sub_bridge, watchdog
from freehand.gateway import service as gw_service
from freehand.runtime import auth

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    fake_home = tmp_path / "user-home"
    fh_home = tmp_path / "fh-home"
    ray_home = tmp_path / "ray-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(ray_home))
    monkeypatch.delenv("RAY_LANG", raising=False)
    monkeypatch.delenv("FREEHAND_LANG", raising=False)
    return fake_home, fh_home, ray_home


# ---- 1. install.sh CJK unbraced variable regression & LANG=C.UTF-8 check ------------------------------------------- #


def test_install_sh_has_no_unbraced_vars_before_non_ascii_and_runs_c_utf8(tmp_path):
    text = INSTALL_SH.read_text(encoding="utf-8")
    matches = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", text)
    assert matches == [], f"Found unbraced variables followed by non-ASCII chars: {matches}"

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool_bin = tmp_path / "tools-bin"
    tool_bin.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(f'#!/bin/sh\n[ "$1 $2" = "tool dir" ] && echo "{tool_bin}"\nexit 0\n', encoding="utf-8")
    uv.chmod(0o755)
    fake_ray = tool_bin / "ray"
    fake_ray.write_text('#!/bin/sh\necho "ray 0.2.6 (freehand 0.1.6)"\n', encoding="utf-8")
    fake_ray.chmod(0o755)

    env = {
        "HOME": str(fake_home),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "UV_TOOL_BIN_DIR": str(tool_bin),
        "FREEHAND_INSTALL_SPEC": str(REPO_ROOT),
    }
    proc = subprocess.run(
        ["/bin/sh", str(INSTALL_SH), "--upgrade", "--no-setup"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "unbound variable" not in (proc.stderr + proc.stdout).lower()
    assert "ray 0.2.6 (freehand 0.1.6)" in proc.stdout


# ---- 2. Windows UI locale detection (GetUserDefaultUILanguage) ----------------------------------------------------- #


def test_windows_ui_language_detection_and_override(tmp_path, monkeypatch):
    _fake_home, _fh_home, ray_home = _isolate(tmp_path, monkeypatch)
    for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    i18n.clear_system_language_cache()

    def _set_lang_id(val: int | Exception) -> None:
        class _K32:
            @staticmethod
            def GetUserDefaultUILanguage() -> int:
                if isinstance(val, Exception):
                    raise val
                return val

        monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=_K32()), raising=False)

    _set_lang_id(0x0804)  # zh_CN
    assert i18n.detect_system_language() == "zh"

    _set_lang_id(0x0409)  # en_US
    assert i18n.detect_system_language() == "en"

    _set_lang_id(0x0809)  # en_GB
    assert i18n.detect_system_language() == "en"

    _set_lang_id(0x0411)  # ja_JP -> default zh
    assert i18n.detect_system_language() == "zh"

    _set_lang_id(0xFFFF)  # unknown -> default zh
    assert i18n.detect_system_language() == "zh"

    _set_lang_id(OSError("kernel32 failed"))
    assert i18n.detect_system_language() == "zh"

    _set_lang_id(0x0409)
    monkeypatch.setenv("RAY_LANG", "zh")
    assert i18n.resolve_language(ray_home) == "zh"


# ---- 3. Windows admin-free auto-start service (Task Scheduler + Startup fallback) ---------------------------------- #


def test_windows_service_platform_launcher_schtasks_fallback_and_uninstall(tmp_path, monkeypatch, capsys):
    fake_home, fh_home, ray_home = _isolate(tmp_path, monkeypatch)
    appdata = tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(sys, "platform", "win32")

    assert gw_service.resolve_platform("auto") == "windows"
    for alias in ("windows", "win32", "taskscheduler"):
        assert gw_service.resolve_platform(alias) == "windows"

    launcher = gw_service.service_file_path("windows")
    assert launcher == ray_home / "ray-gateway-launcher.vbs"
    assert not ray_home.exists()

    # build_service_path on Windows strips ephemeral dirs, deduplicates case-insensitively, keeps ';'.
    win_path = gw_service.build_service_path(
        r"C:\Temp\bad;C:\Users\demo\AppData\Local\Temp\x;C:\Tools\bin;c:\tools\bin;C:\repo\.venv\Scripts",
        tool_bin_dir=r"C:\Users\demo\.local\bin",
        platform="windows",
    )
    parts = win_path.split(";")
    assert r"C:\Users\demo\.local\bin" in parts
    assert r"C:\Windows\System32" in parts
    assert r"C:\Tools\bin" in parts
    assert not any("appdata\\local\\temp" in p.lower() for p in parts)
    assert not any(".venv" in p.lower() for p in parts)
    assert len([p for p in parts if p.lower() == r"c:\tools\bin"]) == 1
    assert "/opt/homebrew/bin" not in parts

    # render_windows_launcher creates silent VBScript with zero secrets or proxy env vars.
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:1080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8080")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leak")
    vbs = gw_service.render_windows_launcher(
        port=18955,
        cwd=Path(r"C:\Users\demo\.ray-fh\workspace"),
        freehand_argv=[r"C:\Program Files\Python\python.exe", "-c", gw_service._SYSTEMD_BOOT, "freehand", "daemon"],
        env={
            "SAFE_FLAG": "yes",
            "ALL_PROXY": "socks5h://127.0.0.1:9",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "OPENAI_API_KEY": "sk-never-embed-999",
            "CUSTOM_SECRET_TOKEN": "tok-never-embed",
        },
    )
    assert 'CreateObject("WScript.Shell")' in vbs
    assert ", 0, False" in vbs
    assert "shell.Run " in vbs
    assert 'procEnv.Item("FREEHAND_HOME") = ' in vbs and str(fh_home) in vbs
    assert 'procEnv.Item("FREEHAND_ASSISTANT_HOME") = ' in vbs and str(ray_home) in vbs
    assert 'procEnv.Item("PYTHONUTF8") = "1"' in vbs
    assert 'procEnv.Item("SAFE_FLAG") = "yes"' in vbs
    for bad in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "OPENAI_API_KEY", "sk-never-embed", "tok-never-embed"):
        assert bad not in vbs
    run_line = next(ln for ln in vbs.splitlines() if ln.startswith("shell.Run "))
    assert "\n" not in run_line

    # Happy path: schtasks /Create /F /SC ONLOGON without /RL HIGHEST, starts daemon immediately.
    cmds: list[list[str]] = []
    started: list[bool] = []
    res = gw_service.install_service(
        "windows",
        port=18955,
        runner=lambda c: (cmds.append(c) or (0, "SUCCESS", "")),
        daemon_starter=lambda: (
            started.append(True) or {"url": "http://127.0.0.1:18955/?token=hide-tok", "pid": 8080}
        ),
    )
    assert launcher.is_file()
    assert (ray_home / "SELF.md").is_file()
    assert cmds == [[
        "schtasks", "/Create", "/F", "/SC", "ONLOGON",
        "/TN", "RayGateway", "/TR", f'wscript.exe "{launcher}"',
    ]]
    assert "/RL" not in cmds[0] and "HIGHEST" not in cmds[0]
    assert started == [True]
    assert res["autostart"] == "schtasks"
    assert res["started"] is True and res["running"] is True
    assert res["status"]["url"] == "http://127.0.0.1:18955"
    assert "hide-tok" not in json.dumps(res)

    # Failure fallback: schtasks fails -> copies silent .vbs to Startup folder & starts daemon.
    startup_vbs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "ray-gateway.vbs"
    fb_started: list[bool] = []
    res_fb = gw_service.install_service(
        "windows",
        port=18956,
        runner=lambda _c: (1, "", "Access is denied."),
        daemon_starter=lambda: (
            fb_started.append(True) or {"url": "http://127.0.0.1:18956/?token=hide-2", "pid": 8081}
        ),
    )
    assert fb_started == [True]
    assert res_fb["autostart"] == "startup" and res_fb["fallback"] == "startup"
    assert startup_vbs.is_file()
    assert ", 0, False" in startup_vbs.read_text(encoding="utf-8")
    assert res_fb["running"] is True
    assert res_fb["status"]["url"] == "http://127.0.0.1:18956"

    # Uninstall deletes scheduled task and removes both launcher & Startup .vbs files.
    un_cmds: list[list[str]] = []
    un = gw_service.uninstall_service("windows", runner=lambda c: (un_cmds.append(c) or (0, "", "")))
    assert un_cmds == [["schtasks", "/Delete", "/F", "/TN", "RayGateway"]]
    assert un["removed"] is True and un["removed_startup"] is True and un["unloaded"] is True
    assert not launcher.exists() and not startup_vbs.exists()

    # CLI preview, --no-start install, and --help list 'windows'.
    assert cli.main(["gateway", "service-config", "--platform", "windows"]) == 0
    assert 'CreateObject("WScript.Shell")' in capsys.readouterr().out
    assert cli.main(["gateway", "service-config", "--platform", "windows", "--install", "--no-start", "--json"]) == 0
    cli_res = json.loads(capsys.readouterr().out)
    assert cli_res["platform"] == "windows" and Path(cli_res["path"]).is_file()
    with pytest.raises(SystemExit) as exc:
        cli.main(["gateway", "service-config", "--help"])
    assert exc.value.code == 0
    assert "windows" in capsys.readouterr().out
    assert fake_home.is_dir()


# ---- 4. Windows NTFS permission tolerance & capability probe ------------------------------------------------------- #


def test_windows_ntfs_doctor_and_capability_probe(tmp_path, monkeypatch, capsys):
    _fake_home, fh_home, ray_home = _isolate(tmp_path, monkeypatch)
    home = assistant_home.AssistantHome(ray_home)
    home.bootstrap()

    # Create loose-mode secret files to simulate NTFS st_mode (0o666/0o644) on Windows.
    for name in ("providers.json", "channels.json", "secrets.env"):
        p = ray_home / name
        p.write_text("{}\n" if name.endswith(".json") else "FOO=bar\n", encoding="utf-8")
        p.chmod(0o644)
    fh_home.mkdir(parents=True, exist_ok=True)
    for name in ("auth.json", "web.json"):
        p = auth.home() / name
        p.write_text("{}\n", encoding="utf-8")
        p.chmod(0o644)

    prog = tmp_path / "ProgramFiles"
    chrome = prog / "Google" / "Chrome" / "Application" / "chrome.exe"
    edge = prog / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    chrome.parent.mkdir(parents=True)
    edge.parent.mkdir(parents=True)
    chrome.write_text("", encoding="utf-8")
    edge.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(assistant_home.platform, "system", lambda: "Windows")
    monkeypatch.setattr(assistant_home.platform, "release", lambda: "11")
    monkeypatch.setenv("ProgramFiles", str(prog))
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("FREEHAND_HEADLESS", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(assistant_home.osutil, "find_bash", lambda: r"C:\Program Files\Git\bin\bash.exe")

    doc_home = portable.doctor_home(home_root=ray_home)
    assert doc_home["ok"] is True, doc_home["issues"]
    for name in ("providers.json", "channels.json", "secrets.env"):
        assert doc_home["config_perms"][name]["mode"] == "ntfs_user_profile"
        assert doc_home["config_perms"][name]["secure_0600"] is True

    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=3.0: {
            "ok": True,
            "active_profile": "demo",
            "providers": [],
        },
    )
    monkeypatch.setattr(daemon, "status", lambda: {"running": True, "pid": 9001, "url": "http://127.0.0.1:18790"})
    monkeypatch.setattr(cli.shutil, "which", lambda _cmd: None)
    assert cli.main(["doctor", "--home", str(ray_home), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    for name in ("auth.json", "web.json"):
        assert report["environment"]["file_perms"][name]["mode"] == "ntfs_user_profile"
        assert report["environment"]["file_perms"][name]["secure_0600"] is True

    monkeypatch.setattr(
        assistant_home.shutil,
        "which",
        lambda cmd: f"C:\\bin\\{cmd}.exe" if cmd in ("pwsh", "git", "uv", "winget") else None,
    )
    caps = assistant_home.probe_host_capabilities(ray_home)
    assert caps["os"] == "Windows 11"
    assert caps["desktop_gui"] is True
    assert caps["service"] == "Task Scheduler / Startup"
    assert "Chrome" in caps["browsers"] and "Edge" in caps["browsers"]
    assert "Git Bash" in caps["shells"] and "PowerShell" in caps["shells"]
    assert "winget" in caps["tools"]
    formatted = assistant_home.format_host_capabilities(caps)
    assert "Task Scheduler / Startup" in formatted and "Git Bash" in formatted


# ---- 5. Windows audit guards (watchdog & command splitting) -------------------------------------------------------- #


def test_watchdog_and_sub_bridge_windows_guards(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(watchdog, "_hub_request", lambda *a, **k: (0, {}))
    monkeypatch.setattr(watchdog, "_pid_alive", lambda pid: pid == 4242)
    kill_calls: list[list[str]] = []
    monkeypatch.setattr(
        watchdog.subprocess,
        "run",
        lambda cmd, **k: (kill_calls.append(list(cmd)) or types.SimpleNamespace(returncode=0)),
    )
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *_a, **_k: pytest.fail("os.killpg must not be called on Windows"),
        raising=False,
    )
    watchdog._stop_daemon({"pid": 4242}, timeout=0.05)
    assert kill_calls == [["taskkill", "/T", "/F", "/PID", "4242"]]

    monkeypatch.setattr(sub_bridge.osutil, "WINDOWS", True)
    monkeypatch.setattr(sub_bridge.shutil, "which", lambda name: name)
    expected_exe = r"C:\Tools\GitHub Copilot\copilot.exe"
    monkeypatch.setattr(Path, "is_file", lambda self: str(self) == expected_exe)
    argv = sub_bridge.resolve_copilot_acp_command(f'"{expected_exe}" --flag')
    assert argv[0] == expected_exe
    assert "--flag" in argv and "--acp" in argv and "--stdio" in argv


# ---- 6. install.ps1 pure ASCII (no BOM), irm | iex, bilingual UX & README Quick Install --------------------------- #


def test_install_ps1_ascii_no_bom_parameters_bilingual_and_iex_syntax():
    raw = INSTALL_PS1.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), (
        "install.ps1 must not have a UTF-8 BOM because `irm ... | iex` fails on [CmdletBinding()]/param()"
    )
    text = raw.decode("ascii")
    for token in (
        "[switch]$All",
        "[switch]$Feishu",
        "[switch]$NoChannels",
        "[switch]$Editable",
        "[switch]$GitHub",
        "[string]$Version",
        "[switch]$Upgrade",
        "[switch]$Setup",
        "[switch]$NoSetup",
        "[switch]$NoAutoUv",
        "[switch]$DryRun",
        "[Alias('h')][switch]$Help",
        "$env:RAY_VERSION",
        "$env:FREEHAND_INSTALL_SPEC",
        "$env:RAY_LANG",
        "CurrentUICulture.Name",
        "https://astral.sh/uv/install.ps1",
        "uv tool update-shell",
        "--python",
        ">=3.11",
        "ray --version",
        "winget install --id Git.Git -e",
    ):
        assert token in text, f"install.ps1 missing {token!r}"

    shells: list[str] = []
    seen_shells: set[str] = set()
    for candidate in (shutil.which("pwsh"), shutil.which("powershell")):
        if not candidate:
            continue
        norm = os.path.normcase(os.path.realpath(candidate))
        if norm not in seen_shells:
            seen_shells.add(norm)
            shells.append(candidate)

    ps_check = r"""
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$errs = $null; $toks = $null
[System.Management.Automation.Language.Parser]::ParseFile($env:P, [ref]$toks, [ref]$errs) | Out-Null
if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }

$bytes = [System.IO.File]::ReadAllBytes($env:P)
$latin1 = [System.Text.Encoding]::GetEncoding('ISO-8859-1').GetString($bytes)
$utf8 = [System.Text.Encoding]::UTF8.GetString($bytes)
foreach ($src in @($latin1, $utf8)) {
    $e = $null; $t = $null
    [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$t, [ref]$e) | Out-Null
    if ($e.Count -gt 0) { $e | ForEach-Object { Write-Error $_.Message }; exit 1 }
}

$env:CI = '1'
$env:RAY_LANG = 'zh'
$env:FREEHAND_INSTALL_SPEC = ''
$env:RAY_VERSION = ''
$env:UV_TOOL_BIN_DIR = ''
$env:Path = 'C:\Existing'
$global:LASTEXITCODE = 0
$script:uvSeen = @()
function git {}
function uv {
    if (($args -join ' ') -eq 'tool dir --bin') { return 'C:/Ray Test Bin' }
    if (($args -join ' ') -eq 'tool update-shell') { return }
    $script:uvSeen += ($args -join ' ')
}

$ErrorActionPreference = 'Continue'
$latin1 | Invoke-Expression
if ($ErrorActionPreference -ne 'Continue') {
    throw "iex leaked ErrorActionPreference: $ErrorActionPreference"
}
$expectedUv = 'tool install --force --python >=3.11 freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git'
if (($script:uvSeen -join ';') -ne $expectedUv) {
    throw "Unexpected uv args from iex: $($script:uvSeen -join ';')"
}
if ($env:Path -ne 'C:\Ray Test Bin;C:\Existing') {
    throw "Unexpected PATH after iex: $env:Path"
}

Write-Host '---DRYRUN---'
& ([scriptblock]::Create($latin1)) -Version v0.2.24 -Upgrade -DryRun
Write-Host '---HELP-ZH---'
$env:RAY_LANG = 'zh'
& ([scriptblock]::Create($latin1)) -Help
Write-Host '---HELP-EN---'
$env:RAY_LANG = 'en'
& ([scriptblock]::Create($latin1)) -Help
"""

    for shell in shells:
        res = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", ps_check],
            env={**os.environ, "P": str(INSTALL_PS1), "POWERSHELL_TELEMETRY_OPTOUT": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert res.returncode == 0, f"{shell} failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        assert "Ray（文鳐）已安装到 C:\\Ray Test Bin。" in res.stdout, res.stdout
        assert "宿主机能力检测：" in res.stdout, res.stdout
        assert "快速开始（Ray / 文鳐" in res.stdout, res.stdout
        assert "--reinstall --upgrade" in res.stdout and "v0.2.24" in res.stdout, res.stdout
        assert "用法：install.ps1 [选项]" in res.stdout, res.stdout
        assert "Usage: install.ps1 [options]" in res.stdout, res.stdout


def test_readme_quick_install_copy_blocks_and_v026_metadata():
    assert RAY_VERSION == "0.2.24"
    assert __version__ == "0.1.6"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.2.24"' in pyproject
    assert "Operating System :: Microsoft :: Windows" in pyproject

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for asset in (
        "docs/assets/ray-hero.jpg",
        "docs/assets/ray-ecosystem.jpg",
        "docs/assets/ray-architecture.jpg",
        "docs/assets/ray-memory-graph.jpg",
    ):
        assert asset in readme and (REPO_ROOT / asset).is_file()

    # Extract Quick Install section and verify each primary command is a standalone 1-line block without '#' comments.
    qi = readme.split("## 快速安装", 1)[1].split("\n---", 1)[0]
    primary_part = qi.split("<details>", 1)[0]
    blocks = re.findall(r"```(?:bash|sh|powershell)\n(.*?)\n```", primary_part, re.DOTALL)
    expected_cmds = [
        "curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh",
        "wget -qO- https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh",
        "curl -fsSL https://github.com/22-ai-00/ray/releases/latest/download/install.sh | sh -s -- --upgrade",
        "irm https://github.com/22-ai-00/ray/releases/latest/download/install.ps1 | iex",
        (
            "& ([scriptblock]::Create((irm "
            "https://github.com/22-ai-00/ray/releases/latest/download/install.ps1))) -Upgrade"
        ),
    ]
    assert blocks == expected_cmds
    for blk in blocks:
        assert "\n" not in blk and "#" not in blk

    details_part = qi.split("<details>", 1)[1]
    details_blocks = re.findall(r"```(?:bash|sh|powershell)\n(.*?)\n```", details_part, re.DOTALL)
    assert len(details_blocks) >= 5
    for blk in details_blocks:
        assert "\n" not in blk and not blk.lstrip().startswith("#")

    doc = (REPO_ROOT / "docs" / "ray-assistant.md").read_text(encoding="utf-8")
    assert "install.ps1" in doc and "RayGateway" in doc and "ntfs_user_profile" in doc
    assert "GetUserDefaultUILanguage" in doc
    assert "v0.2.6" in doc and "v0.2.6" in readme
