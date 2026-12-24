"""Tests for fresh-machine install.sh, loopback proxy bypass, service-config, setup, home init, and doctor."""
from __future__ import annotations

import getpass
import http.server
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
from freehand import attach, cli, daemon, mcp, net
from freehand.assistant import auth_wizard
from freehand.assistant import home as assistant_home
from freehand.assistant import portable
from freehand.assistant import providers as asst_providers
from freehand.assistant import scheduler as sched_mod
from freehand.assistant import watchdog
from freehand.gateway import service as gw_service
from freehand.gateway.security import ChannelStore

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


def _make_fake_uv(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o755)
    return uv


def _run_install(
    *args: str,
    path_env: str,
    home_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home_dir),
        "PATH": path_env,
        "TERM": "dumb",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/sh", str(INSTALL_SH), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_install_sh_syntax_and_dry_run_flags(tmp_path):
    assert subprocess.run(["sh", "-n", str(INSTALL_SH)], check=False).returncode == 0
    assert subprocess.run(["bash", "-n", str(INSTALL_SH)], check=False).returncode == 0

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    uv_bin = tmp_path / "uv-bin"
    _make_fake_uv(uv_bin)

    # Local checkout uses --python ">=3.11" and [all] by default.
    local = _run_install("--dry-run", path_env=f"{uv_bin}:/usr/bin:/bin", home_dir=fake_home)
    assert local.returncode == 0
    assert 'uv tool install --force --python ">=3.11"' in local.stdout
    assert "[all]" in local.stdout

    # --github with git present selects git+https URL.
    git_bin = tmp_path / "git-bin"
    git_bin.mkdir()
    fake_git = git_bin / "git"
    fake_git.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o755)
    gh_git = _run_install("--dry-run", "--github", path_env=f"{uv_bin}:{git_bin}", home_dir=fake_home)
    assert gh_git.returncode == 0
    assert "git+https://github.com/22-ai-00/ray.git" in gh_git.stdout

    # --github without git falls back cleanly to the GitHub tarball URL.
    gh_nogit = _run_install("--dry-run", "--github", path_env=str(uv_bin), home_dir=fake_home)
    assert gh_nogit.returncode == 0
    assert "https://github.com/22-ai-00/ray/archive/refs/heads/main.tar.gz" in gh_nogit.stdout
    assert "git+https://" not in gh_nogit.stdout

    # Missing uv auto-installs in dry-run unless --no-auto-uv is passed.
    no_uv = _run_install("--dry-run", path_env="/usr/bin:/bin", home_dir=fake_home)
    assert no_uv.returncode == 0
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in no_uv.stdout

    no_auto = _run_install("--dry-run", "--no-auto-uv", path_env="/usr/bin:/bin", home_dir=fake_home)
    assert no_auto.returncode == 0
    assert "astral.sh/uv/install.sh" not in no_auto.stdout

    no_auto_real = _run_install("--no-auto-uv", path_env="/nonexistent", home_dir=fake_home)
    assert no_auto_real.returncode == 1
    assert "uv is required" in no_auto_real.stderr

    # --setup, --no-setup, and --from-backup handling.
    with_setup = _run_install("--dry-run", "--setup", path_env=str(uv_bin), home_dir=fake_home)
    assert with_setup.returncode == 0 and "ray setup" in with_setup.stdout
    assert "freehand setup" not in with_setup.stdout

    with_no_setup = _run_install("--dry-run", "--no-setup", path_env=str(uv_bin), home_dir=fake_home)
    assert with_no_setup.returncode == 0 and "ray setup" not in with_no_setup.stdout

    backup_arg = str(tmp_path / "backup.tar.gz")
    with_backup = _run_install("--dry-run", "--from-backup", backup_arg, path_env=str(uv_bin), home_dir=fake_home)
    assert with_backup.returncode == 0
    assert f'ray setup --from-backup "{backup_arg}"' in with_backup.stdout

    missing_backup = _run_install("--from-backup", path_env=str(uv_bin), home_dir=fake_home)
    assert missing_backup.returncode == 2
    assert "--from-backup requires" in missing_backup.stderr

    assert "22-ai-00/FreeHand-wx" not in INSTALL_SH.read_text(encoding="utf-8")


def test_loopback_proxy_bypass_and_socksio(monkeypatch):
    assert net.is_loopback_url("http://127.0.0.1:18790/api/ping") is True
    assert net.is_loopback_url("http://localhost:11434/v1/models") is True
    assert net.is_loopback_url("http://[::1]:8317/v1/models") is True
    assert net.is_loopback_url("https://api.openai.com/v1/models") is False
    assert net.is_loopback_url("") is False

    # Force a dead proxy and empty NO_PROXY so any caller failing to bypass proxies fails immediately.
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    # Reset stdlib's cached global opener so earlier tests do not leak stale NO_PROXY rules.
    monkeypatch.setattr(urllib.request, "_opener", None)

    # httpx must initialize cleanly under socks5h:// with socksio installed.
    client = httpx.Client()
    client.close()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"ok": True, "data": [{"id": "local-m"}], "build": "b1"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_port
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # net.urlopen
        with net.urlopen(f"{base}/api/ping", timeout=3.0) as resp:
            assert json.loads(resp.read())["ok"] is True

        # daemon._call / daemon.ping
        state = {"url": f"{base}/?token=fake-tok", "token": "fake-tok"}
        assert daemon.ping(state)["build"] == "b1"

        # attach.HubClient.request
        assert attach.HubClient(state["url"], state["token"]).request("/api/ping")["ok"] is True

        # providers._probe_loopback & test_profile
        assert asst_providers._probe_loopback(f"{base}/v1/models", timeout=3.0)["reachable"] is True
        store = asst_providers.ProviderStore()
        store.add_profile("local-test", protocol="openai-chat", api_base=f"{base}/v1", model="local-m", activate=True)
        t_res = asst_providers.test_profile("local-test", timeout=3.0)
        assert t_res["ok"] is True and t_res["models_sample"] == ["local-m"]

        # watchdog._hub_request
        code, payload = watchdog._hub_request(state, "/api/health", timeout=3.0)
        assert code == 200 and payload["ok"] is True

        # mcp.Http loopback bypass
        http_mcp = mcp.Http({"url": f"{base}/mcp"})
        http_mcp.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert http_mcp.inbox[0]["result"]["ok"] is True

        # Confirm urllib proxy is still active for remote URLs (sanity: target is NOT loopback).
        with pytest.raises(OSError):
            urllib.request.urlopen(f"{base}/api/ping", timeout=2.0)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_service_config_sanitizes_path_prebootstraps_and_activates(tmp_path, monkeypatch):
    fake_home = tmp_path / "user-home"
    ray_home = tmp_path / "ray-assistant"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(ray_home))

    dirty_path = os.pathsep.join([
        "/tmp/ephemeral/bin",
        "/private/tmp/other/bin",
        "/var/folders/ab/cd/T/bin",
        "/Users/demo/Library/Application Support/orca/agy-sessions/xyz/bin",
        "/Applications/Orca.app/Contents/Resources/bin",
        "/Users/demo/repo/.venv/bin",
        "/opt/homebrew/bin",
        "/usr/bin",
        "/Users/demo/.cargo/bin",
    ])
    monkeypatch.setenv("PATH", dirty_path)
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://user:pass@proxy.example:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@proxy.example:8080")
    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://user:pass@proxy.example:8080")
    monkeypatch.setenv("https_proxy", "http://user:pass@proxy.example:8080")

    clean_path = gw_service.build_service_path(dirty_path, tool_bin_dir="/Users/demo/.local/bin")
    parts = clean_path.split(os.pathsep)
    for bad in ("/tmp/ephemeral/bin", "/private/tmp/other/bin", "/var/folders/ab/cd/T/bin"):
        assert bad not in parts
    assert all("agy-sessions" not in p and "orca.app" not in p.lower() and ".venv" not in p for p in parts)
    assert parts[0] == "/Users/demo/.local/bin"
    assert "/opt/homebrew/bin" in parts and "/usr/bin" in parts and "/Users/demo/.cargo/bin" in parts

    # Plist and systemd unit strip proxy/secret vars even if explicitly passed in env={...}.
    extra_env = {
        "ALL_PROXY": "socks5h://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "OPENAI_API_KEY": "sk-never-embed-12345",
        "SAFE_FLAG": "yes",
    }
    plist_xml = gw_service.render_launchd_plist(port=18901, env=extra_env)
    parsed = plistlib.loads(plist_xml.encode("utf-8"))
    env_vars = parsed["EnvironmentVariables"]
    assert env_vars["SAFE_FLAG"] == "yes"
    for forbidden in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "http_proxy", "https_proxy",
                      "OPENAI_API_KEY"):
        assert forbidden not in env_vars
    assert "sk-never-embed-12345" not in plist_xml

    unit_text = gw_service.render_systemd_unit(port=18901, env=extra_env)
    assert "SAFE_FLAG=yes" in unit_text
    assert "ALL_PROXY" not in unit_text and "HTTPS_PROXY" not in unit_text and "sk-never-embed-12345" not in unit_text

    # install_service pre-bootstraps ~/.ray-fh, calls bootout -> bootstrap, and falls back to load -w.
    calls: list[list[str]] = []

    def mac_runner(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if cmd[:2] == ["launchctl", "bootstrap"]:
            return 1, "", "bootstrap unavailable"
        return 0, "", ""

    res = gw_service.install_service(
        "macos",
        label="com.test.ray",
        port=18901,
        runner=mac_runner,
        status_fn=lambda: {"running": True, "pid": 4242, "url": "http://127.0.0.1:18901/?token=secret-tok"},
        wait_s=0.5,
    )
    assert (ray_home / "SELF.md").is_file()
    assert (ray_home / "MAP.md").is_file()
    assert (ray_home / "workspace").is_dir()
    assert (ray_home / "logs").is_dir()
    assert (ray_home / ".git").is_dir()
    assert res["started"] is True and res["running"] is True
    assert res["status"]["pid"] == 4242
    assert "secret-tok" not in str(res["status"].get("url") or "")
    assert calls[0][:2] == ["launchctl", "bootout"]
    assert calls[1][:2] == ["launchctl", "bootstrap"]
    assert calls[2][:2] == ["launchctl", "load"]

    un_calls: list[list[str]] = []

    def mac_unload(cmd: list[str]) -> tuple[int, str, str]:
        un_calls.append(cmd)
        return (1, "", "not found") if cmd[:2] == ["launchctl", "bootout"] else (0, "", "")

    un = gw_service.uninstall_service("macos", label="com.test.ray", runner=mac_unload)
    assert un["removed"] is True and un["unloaded"] is True
    assert un_calls[0][:2] == ["launchctl", "bootout"]
    assert un_calls[1][:2] == ["launchctl", "unload"]
    assert not Path(res["path"]).exists()

    # Linux systemctl --user enable --now + loginctl enable-linger + disable --now + daemon-reload.
    lin_calls: list[list[str]] = []
    cur_user = getpass.getuser()
    lin_res = gw_service.install_service(
        "linux",
        label="ray-test",
        port=18902,
        scope="user",
        runner=lambda c: (lin_calls.append(c) or (0, "", "")),
        status_fn=lambda: {"running": True, "pid": 5151, "url": "http://127.0.0.1:18902"},
        wait_s=0.5,
    )
    assert lin_res["started"] is True and lin_res["running"] is True
    assert lin_res["linger_enabled"] is True
    assert lin_calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "ray-test.service"],
        ["systemctl", "--user", "restart", "ray-test.service"],
        ["loginctl", "enable-linger", cur_user],
    ]
    lin_un_calls: list[list[str]] = []
    lin_un = gw_service.uninstall_service(
        "linux",
        label="ray-test",
        scope="user",
        runner=lambda c: (lin_un_calls.append(c) or (0, "", "")),
    )
    assert lin_un["removed"] is True and lin_un["unloaded"] is True
    assert lin_un_calls == [
        ["systemctl", "--user", "disable", "--now", "ray-test.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]

    # CLI --no-start writes config cleanly without calling launchctl/systemctl.
    assert cli.main(["gateway", "service-config", "--platform", "macos", "--label", "com.test.nostart",
                     "--install", "--no-start", "--json"]) == 0
    assert (fake_home / "Library" / "LaunchAgents" / "com.test.nostart.plist").is_file()
    gw_service.uninstall_service("macos", label="com.test.nostart", stop=False)


def test_home_init_setup_walkthrough_backup_and_doctor(tmp_path, monkeypatch, capsys):
    # 1. `freehand home init` yields an immediately green `freehand home doctor`.
    ray_init = tmp_path / "ray-init"
    assert cli.main(["home", "init", "--home", str(ray_init), "--json"]) == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["ok"] is True and (ray_init / "SELF.md").is_file()
    assert cli.main(["home", "doctor", "--home", str(ray_init), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # 2. Full `freehand setup` walkthrough with model test, channel, living presets, service install + pairing hint.
    ray_full = tmp_path / "ray-full"
    logs: list[str] = []
    answers = iter([
        "y",   # configure model
        "y",   # run live connectivity test
        "y",   # configure channel
        "2",   # telegram
        "",    # default TELEGRAM_BOT_TOKEN env ref
        "y",   # enable living presets
        "y",   # install & start 7x24 service
    ])

    def fake_picker(**kwargs: Any) -> dict[str, Any]:
        store = asst_providers.ProviderStore(home_root=kwargs["home_root"])
        prof = store.add_profile("demo-model", preset="openai", model="gpt-test", api_key_env="OPENAI_API_KEY")
        return {"ok": True, "profile": prof, "hub": None}

    monkeypatch.setattr(auth_wizard, "run_model_picker", fake_picker)
    res = auth_wizard.run_setup_wizard(
        home_root=ray_full,
        input_fn=lambda _p: next(answers),
        output_fn=logs.append,
        provider_tester=lambda name, home_root=None: {"ok": True, "profile": name, "latency_ms": 12.3},
        service_installer=lambda plat, start=True: {
            "platform": plat,
            "path": str(tmp_path / "fake.plist"),
            "started": True,
            "running": True,
            "status": {
                "running": True,
                "pid": 9001,
                "url": "http://127.0.0.1:18790/?token=should-hide-tok",
                "gateway": {"enabled": True, "summary": {"connected": 1, "total": 1}},
            },
        },
    )
    assert res["ok"] is True
    assert res["sections"]["home"]["action"] == "ensure"
    assert res["sections"]["model"]["test"]["ok"] is True
    assert res["sections"]["channels"]["platform"] == "telegram"
    assert stat.S_IMODE((ray_full / "channels.json").stat().st_mode) == 0o600
    assert res["sections"]["living"]["ok"] is True
    scheds = sched_mod.SchedulerManager(None, db_path=ray_full / "schedules.sqlite").list_schedules()
    assert {s["name"] for s in scheds} >= {"idle-explore", "daily-reflection"}
    assert all(s["enabled"] for s in scheds)
    joined_logs = "\n".join(logs)
    assert ("Connectivity check passed" in joined_logs or "连通性测试通过" in joined_logs)
    assert "Web IDE: http://127.0.0.1:18790" in joined_logs
    assert "should-hide-tok" not in joined_logs
    assert ("Pairing hint:" in joined_logs or "配对提示：" in joined_logs) and "telegram" in joined_logs

    # 3. Export -> `freehand setup --from-backup` restores cleanly and shows missing credentials checklist.
    (ray_full / "MEMORY.md").write_text("# MEMORY\n- 2026-12-20: backup-marker\n", encoding="utf-8")
    backup_tar = tmp_path / "ray-backup.tar.gz"
    assert portable.export_home(backup_tar, home_root=ray_full)["ok"] is True

    ray_restored = tmp_path / "ray-restored"
    restore_logs: list[str] = []
    skip_answers = iter(["n", "n", "n", "n"])
    res_b = auth_wizard.run_setup_wizard(
        from_backup=backup_tar,
        home_root=ray_restored,
        input_fn=lambda _p: next(skip_answers),
        output_fn=restore_logs.append,
    )
    assert res_b["ok"] is True and res_b["sections"]["home"]["action"] == "import"
    assert "backup-marker" in (ray_restored / "MEMORY.md").read_text(encoding="utf-8")
    restore_out = "\n".join(restore_logs)
    assert ("Missing credentials checklist:" in restore_out or "待补齐的凭据清单：" in restore_out)
    assert "providers.json" in restore_out and "channels.json" in restore_out

    # 4. Top-level `freehand doctor --json` redacts emails, Hub tokens, and proxy passwords.
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(ray_full))
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pw-secret@proxy.example:8080")
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=3.0: {
            "ok": True,
            "active_profile": "demo-model",
            "providers": [
                {
                    "id": "agy-sub",
                    "status": "ready",
                    "installed": True,
                    "authenticated": True,
                    "active": False,
                    "model": "gemini-4-neon",
                    "effort": "low",
                    "engine": "parked-mcp",
                    "detail": "Signed in as leak@example.com sk-SECRET1234567890",
                }
            ],
        },
    )
    ChannelStore(ray_full / "channels.json").allow_owner("email", "owner.private@example.com")
    monkeypatch.setattr(
        daemon,
        "status",
        lambda: {
            "running": True,
            "pid": 7777,
            "url": "http://127.0.0.1:18790/?token=hub-bearer-token-secret",
            "gateway": {
                "enabled": True,
                "owners": {"email": ["owner.private@example.com"]},
                "adapters": [{"platform": "email", "state": "connected", "error": ""}],
                "adapters_config": {"email": {"enabled": True}},
                "pairings": [],
            },
        },
    )
    assert cli.main(["doctor", "--home", str(ray_full), "--json"]) == 0
    raw = capsys.readouterr().out
    assert "leak@example.com" not in raw
    assert "owner.private@example.com" not in raw
    assert "sk-SECRET1234567890" not in raw
    assert "hub-bearer-token-secret" not in raw
    assert "pw-secret" not in raw
    report = json.loads(raw)
    assert report["ok"] is True
    assert report["home"]["ok"] is True
    assert report["daemon"]["running"] is True
    assert report["daemon"]["url"] == "http://127.0.0.1:18790"
    assert report["gateway"]["connected"] == 1
    assert report["gateway"]["owner_counts"] == {"email": 1}

    # Uninitialized home & stopped daemon reports ok=False with actionable hints.
    empty_home = tmp_path / "ray-missing"
    monkeypatch.setattr(daemon, "status", lambda: {"running": False})
    assert cli.main(["doctor", "--home", str(empty_home), "--json"]) == 1
    bad_report = json.loads(capsys.readouterr().out)
    assert bad_report["ok"] is False
    assert "freehand home init" in bad_report["hints"]
    assert "freehand gateway service-config --install" in bad_report["hints"]

    # Ensure assistant_home.AssistantHome.ensure() matches bootstrap() contract.
    assert assistant_home.AssistantHome(empty_home).ensure()["head"]


def test_install_sh_posix_wget_xdg_and_linux_capabilities(tmp_path):
    dash_bin = shutil.which("dash")
    for sh_exe in ("sh", "bash", *([dash_bin] if dash_bin else [])):
        assert subprocess.run([sh_exe, "-n", str(INSTALL_SH)], check=False).returncode == 0

    # Strict POSIX bashism scan across non-comment lines of install.sh.
    bashism_patterns = [
        r"(?:^|[;&|]\s*)local\s+",
        r"\[\[",
        r"\]\]",
        r"(?:^|[;&|]\s*)source\s+",
        r"\$'",
        r"\bset\s+-o\s+pipefail\b",
        r"(?:^|[;&|]\s*)function\s+[A-Za-z_]",
        r"(?:^|\s)[A-Za-z_][A-Za-z0-9_]*=\(",
    ]
    code_lines = [
        ln for ln in INSTALL_SH.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    joined = "\n".join(code_lines)
    for pat in bashism_patterns:
        assert re.search(pat, joined, re.MULTILINE) is None, f"bashism matched {pat!r}"

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    runner_sh = dash_bin or "/bin/sh"

    # --help focuses on fresh install only (does not advertise --from-backup).
    help_res = subprocess.run(
        [runner_sh, str(INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={"HOME": str(fake_home), "PATH": "/usr/bin:/bin"},
    )
    assert help_res.returncode == 0
    assert "--from-backup" not in help_res.stdout

    # $XDG_BIN_HOME/uv detection skips auto-installing uv even when uv is absent from PATH.
    xdg_bin = tmp_path / "xdg-bin"
    _make_fake_uv(xdg_bin)
    xdg_dry = subprocess.run(
        [runner_sh, str(INSTALL_SH), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
        env={"HOME": str(fake_home), "PATH": "/usr/bin:/bin", "XDG_BIN_HOME": str(xdg_bin)},
    )
    assert xdg_dry.returncode == 0
    assert "astral.sh/uv/install.sh" not in xdg_dry.stdout
    assert 'uv tool install --force --python ">=3.11"' in xdg_dry.stdout

    # Minimal POSIX bin dir with NO curl, only fake wget (plus dirname/uname/id/etc.).
    mini_bin = tmp_path / "mini-bin"
    mini_bin.mkdir()
    for tool in ("dirname", "pwd", "cat", "sh", "tr", "id", "mkdir", "chmod"):
        found = shutil.which(tool)
        if found:
            (mini_bin / tool).symlink_to(found)
    wget_log = tmp_path / "wget.log"
    fake_wget = mini_bin / "wget"
    fake_wget.write_text(
        f"#!/bin/sh\n"
        f'echo "$@" >> "{wget_log}"\n'
        f"cat <<'SCRIPT'\n"
        f'mkdir -p "$HOME/.local/bin"\n'
        f'cat >"$HOME/.local/bin/uv" <<\'UVEOF\'\n'
        f"#!/bin/sh\n"
        f'[ "$1 $2" = "tool dir" ] && echo "$HOME/.local/bin"\n'
        f"exit 0\n"
        f"UVEOF\n"
        f'chmod 755 "$HOME/.local/bin/uv"\n'
        f"SCRIPT\n",
        encoding="utf-8",
    )
    fake_wget.chmod(0o755)
    fake_uname = mini_bin / "uname"
    fake_uname.write_text("#!/bin/sh\necho Linux\n", encoding="utf-8")
    fake_uname.chmod(0o755)

    wget_dry = subprocess.run(
        [runner_sh, str(INSTALL_SH), "--dry-run", "--github"],
        capture_output=True,
        text=True,
        check=False,
        env={"HOME": str(fake_home), "PATH": str(mini_bin), "TERM": "dumb"},
    )
    assert wget_dry.returncode == 0
    assert "wget -qO- https://astral.sh/uv/install.sh | sh" in wget_dry.stdout
    assert "curl -LsSf" not in wget_dry.stdout
    assert "https://github.com/22-ai-00/ray/archive/refs/heads/main.tar.gz" in wget_dry.stdout

    wget_real = subprocess.run(
        [runner_sh, str(INSTALL_SH), "--no-setup"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "HOME": str(fake_home),
            "PATH": str(mini_bin),
            "TERM": "dumb",
            "SSH_CONNECTION": "1.2.3.4 2222 5.6.7.8 22",
        },
    )
    assert wget_real.returncode == 0, wget_real.stderr
    assert "-qO- https://astral.sh/uv/install.sh" in wget_log.read_text(encoding="utf-8")
    assert ("Linux headless SSH" in wget_real.stdout or "Linux 无头 SSH" in wget_real.stdout)
    assert "ssh -L 18790:127.0.0.1:18790" in wget_real.stdout
    assert ("Service: systemd" in wget_real.stdout or "后台服务：" in wget_real.stdout)
    assert "systemd" in wget_real.stdout
    assert ("no Chrome/Chromium detected" in wget_real.stdout or "未检测到 Chrome/Chromium" in wget_real.stdout)

    # Neither curl nor wget exits 1 with crisp distro install hints.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    no_fetch_bin = tmp_path / "no-fetch-bin"
    no_fetch_bin.mkdir()
    for tool in ("dirname", "pwd", "cat", "sh"):
        found = shutil.which(tool)
        if found:
            (no_fetch_bin / tool).symlink_to(found)
    no_fetch = subprocess.run(
        [runner_sh, str(INSTALL_SH), "--no-setup"],
        capture_output=True,
        text=True,
        check=False,
        env={"HOME": str(empty_home), "PATH": str(no_fetch_bin), "TERM": "dumb"},
    )
    assert no_fetch.returncode == 1
    assert "apt-get install -y curl" in no_fetch.stderr
    assert "dnf install -y curl" in no_fetch.stderr

    # Prefer $bin_dir/ray over $bin_dir/freehand, falling back to freehand when ray is absent.
    pref_home = tmp_path / "pref-home"
    pref_home.mkdir()
    pref_bin = tmp_path / "pref-bin"
    pref_bin.mkdir()
    inv_log = tmp_path / "inv.log"
    pref_uv = pref_bin / "uv"
    pref_uv.write_text(f'#!/bin/sh\n[ "$1 $2" = "tool dir" ] && echo "{pref_bin}"\nexit 0\n', encoding="utf-8")
    pref_uv.chmod(0o755)
    for cli_name in ("ray", "freehand"):
        shim = pref_bin / cli_name
        shim.write_text(f'#!/bin/sh\necho "{cli_name} $*" >> "{inv_log}"\nexit 0\n', encoding="utf-8")
        shim.chmod(0o755)
    both_res = _run_install("--setup", path_env=f"{pref_bin}:/usr/bin:/bin", home_dir=pref_home)
    assert both_res.returncode == 0, both_res.stderr
    assert "Ray（文鳐）installed into" in both_res.stdout or "Ray（文鳐）已安装到" in both_res.stdout
    for expected in ("ray setup", "ray model", "ray auth status", "ray doctor"):
        assert expected in both_res.stdout
    assert inv_log.read_text(encoding="utf-8").splitlines() == ["ray --version", "ray setup"]
    inv_log.unlink()
    (pref_bin / "ray").unlink()
    fb_res = _run_install("--setup", path_env=f"{pref_bin}:/usr/bin:/bin", home_dir=pref_home)
    assert fb_res.returncode == 0, fb_res.stderr
    assert inv_log.read_text(encoding="utf-8").splitlines() == ["freehand --version", "freehand setup"]


def test_linux_systemd_user_system_and_container_fallback(tmp_path, monkeypatch, capsys):
    fake_home = tmp_path / "linux-home"
    ray_home = tmp_path / "ray-linux"
    etc_systemd = tmp_path / "etc-systemd"
    run_user = tmp_path / "run-user"
    fake_home.mkdir()
    etc_systemd.mkdir()
    (run_user / "1000").mkdir(parents=True)
    (run_user / "1000" / "bus").write_text("", encoding="utf-8")

    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(ray_home))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setattr(gw_service, "_SYSTEMD_SYSTEM_DIR", etc_systemd)
    monkeypatch.setattr(gw_service, "_RUN_USER_DIR", run_user)
    monkeypatch.setattr(gw_service, "_has_system_systemd", lambda: True)
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("PATH", "/tmp/bad-bin:/usr/bin:/usr/local/bin:/bin:/usr/bin")

    # Mode 1: non-root systemd --user + XDG_RUNTIME_DIR auto-fill + loginctl enable-linger (both ok and fail).
    monkeypatch.setattr(gw_service, "_effective_uid", lambda: 1000)
    assert gw_service.resolve_linux_scope("auto") == "user"
    user_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def user_runner_linger_fail(cmd: list[str], env: dict[str, str] | None) -> tuple[int, str, str]:
        user_calls.append((cmd, env))
        if cmd[0] == "loginctl":
            return 1, "", "Access denied"
        return 0, "", ""

    res_u = gw_service.install_service(
        "linux",
        scope="auto",
        port=18910,
        runner=user_runner_linger_fail,
        status_fn=lambda: {"running": True, "pid": 3101, "url": "http://127.0.0.1:18910"},
        wait_s=0.2,
    )
    user_unit = fake_home / ".config" / "systemd" / "user" / "freehand-gateway.service"
    assert user_unit.is_file()
    u_txt = user_unit.read_text(encoding="utf-8")
    assert "WantedBy=default.target" in u_txt
    assert "User=" not in u_txt
    assert "/opt/homebrew/bin" not in u_txt
    assert "/tmp/bad-bin" not in u_txt
    assert "ALL_PROXY" not in u_txt
    path_line = next(ln for ln in u_txt.splitlines() if ln.startswith('Environment="PATH='))
    path_val = path_line.split('PATH=', 1)[1].rstrip('"')
    path_parts = path_val.split(":")
    assert path_parts == list(dict.fromkeys(path_parts))
    for req_dir in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        assert req_dir in path_parts
    # Confirm non-ephemeral $HOME/.local/bin is included ahead of standard dirs on real Linux hosts.
    monkeypatch.setattr("pathlib.Path.home", lambda: Path("/home/demo"))
    demo_path = gw_service.build_service_path(
        "/tmp/bad-bin:/usr/bin:/usr/local/bin:/bin:/usr/bin",
        tool_bin_dir="/opt/freehand/bin",
        platform="linux",
    ).split(":")
    assert demo_path == [
        "/opt/freehand/bin",
        "/home/demo/.local/bin",
        "/home/demo/.npm-global/bin",
        "/home/demo/.ray-fh/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    assert res_u["scope"] == "user" and res_u["started"] is True and res_u["running"] is True
    assert res_u["linger_enabled"] is False
    assert res_u["linger_tip"].startswith("sudo loginctl enable-linger ")
    for _cmd, env in user_calls:
        assert env is not None
        assert env["XDG_RUNTIME_DIR"] == str(run_user / "1000")
        assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={run_user / '1000' / 'bus'}"
    assert [c for c, _ in user_calls] == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "freehand-gateway.service"],
        ["systemctl", "--user", "restart", "freehand-gateway.service"],
        ["loginctl", "enable-linger", getpass.getuser()],
    ]

    un_u_calls: list[tuple[list[str], dict[str, str] | None]] = []
    un_u = gw_service.uninstall_service(
        "linux",
        scope="user",
        runner=lambda c, e: (un_u_calls.append((c, e)) or (0, "", "")),
    )
    assert un_u["removed"] is True and un_u["unloaded"] is True and not user_unit.exists()
    assert [c for c, _ in un_u_calls] == [
        ["systemctl", "--user", "disable", "--now", "freehand-gateway.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]
    assert un_u_calls[0][1] is not None and un_u_calls[0][1]["XDG_RUNTIME_DIR"] == str(run_user / "1000")

    # Non-root explicit --scope system via CLI emits User=<user>, Environment="HOME=...", multi-user.target.
    assert cli.main(["gateway", "service-config", "--platform", "linux", "--scope", "system"]) == 0
    sys_stdout = capsys.readouterr().out
    assert f"User={getpass.getuser()}" in sys_stdout
    assert f'Environment="HOME={fake_home}"' in sys_stdout
    assert "WantedBy=multi-user.target" in sys_stdout

    # Mode 2: root auto-resolves to system scope under /etc/systemd/system.
    monkeypatch.setattr(gw_service, "_effective_uid", lambda: 0)
    assert gw_service.resolve_linux_scope("auto") == "system"
    sys_calls: list[list[str]] = []
    res_s = gw_service.install_service(
        "linux",
        scope="auto",
        port=18911,
        runner=lambda c, _e: (sys_calls.append(c) or (0, "", "")),
        status_fn=lambda: {"running": True, "pid": 3102, "url": "http://127.0.0.1:18911"},
        wait_s=0.2,
    )
    sys_unit = etc_systemd / "freehand-gateway.service"
    assert sys_unit.is_file()
    s_txt = sys_unit.read_text(encoding="utf-8")
    assert "WantedBy=multi-user.target" in s_txt
    assert f'Environment="HOME={fake_home}"' in s_txt
    assert "User=" not in s_txt
    assert res_s["scope"] == "system" and res_s["started"] is True and res_s["running"] is True
    assert sys_calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "freehand-gateway.service"],
        ["systemctl", "restart", "freehand-gateway.service"],
    ]
    un_s_calls: list[list[str]] = []
    un_s = gw_service.uninstall_service(
        "linux",
        scope="auto",
        runner=lambda c, _e: (un_s_calls.append(c) or (0, "", "")),
    )
    assert un_s["removed"] is True and un_s["unloaded"] is True and not sys_unit.exists()
    assert un_s_calls == [
        ["systemctl", "disable", "--now", "freehand-gateway.service"],
        ["systemctl", "daemon-reload"],
    ]

    # Mode 3a: container / WSL with no /run/systemd/system falls back cleanly to daemon start.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(gw_service, "_effective_uid", lambda: 1000)
    monkeypatch.setattr(gw_service, "_has_system_systemd", lambda: False)
    started_flag: list[bool] = []
    res_fb = gw_service.install_service(
        "linux",
        scope="auto",
        daemon_starter=lambda: (
            started_flag.append(True) or {"url": "http://127.0.0.1:18912/?token=hide-me", "pid": 4444}
        ),
    )
    assert started_flag == [True]
    assert res_fb["systemd_unavailable"] is True and res_fb["fallback"] == "daemon"
    assert res_fb["started"] is True and res_fb["running"] is True
    assert res_fb["status"]["url"] == "http://127.0.0.1:18912"

    # Mode 3b: DBus failure from systemctl --user falls back cleanly to daemon start.
    dbus_fb: list[bool] = []
    res_dbus = gw_service.install_service(
        "linux",
        scope="user",
        runner=lambda _c, _e: (1, "", "Failed to connect to bus: No medium found"),
        daemon_starter=lambda: (
            dbus_fb.append(True) or {"url": "http://127.0.0.1:18913/?token=hide-too", "pid": 4445}
        ),
    )
    assert dbus_fb == [True]
    assert res_dbus["systemd_unavailable"] is True and res_dbus["fallback"] == "daemon"
    assert res_dbus["status"]["url"] == "http://127.0.0.1:18913"

    # Mode 3c: freehand setup gracefully falls back to daemon start without crashing.
    setup_logs: list[str] = []
    setup_started: list[bool] = []
    setup_answers = iter(["n", "n", "n", "y"])
    setup_res = auth_wizard.run_setup_wizard(
        home_root=tmp_path / "ray-container",
        input_fn=lambda _p: next(setup_answers),
        output_fn=setup_logs.append,
        daemon_starter=lambda: (
            setup_started.append(True) or {"url": "http://127.0.0.1:18914/?token=secret-t", "pid": 4446}
        ),
    )
    assert setup_res["ok"] is True
    assert setup_started == [True]
    assert setup_res["sections"]["daemon"]["fallback"] == "daemon"
    assert setup_res["sections"]["daemon"]["running"] is True
    joined_setup = "\n".join(setup_logs)
    assert ("Systemd unavailable" in joined_setup or "不支持 systemd" in joined_setup)
    assert "secret-t" not in joined_setup


def test_headless_linux_auto_no_browser_auth_and_model(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agy_state = tmp_path / "agy_ok"
    codex_state = tmp_path / "codex_ok"
    for name, st_file in (("agy", agy_state), ("codex", codex_state)):
        script = bin_dir / name
        script.write_text(
            f"#!{sys.executable}\n"
            f"import pathlib, sys\n"
            f"st = pathlib.Path({str(st_file)!r})\n"
            f"if sys.argv[1:] in (['login', '--status'], ['login', 'status']):\n"
            f"    if st.exists():\n"
            f"        print('Logged in using ChatGPT' if {name!r} == 'codex' else 'ok')\n"
            f"        sys.exit(0)\n"
            f"    sys.exit(1)\n"
            f"sys.exit(0)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        auth_wizard,
        "discover_provider_models",
        lambda pid, force_refresh=False, timeout=12.0: {
            "ok": True,
            "provider": pid,
            "source": "mock",
            "supports_http_mcp": True,
            "models": ["demo-model"],
            "available_models": [],
            "thought_levels": ["low"],
            "engines": ["parked-mcp"],
            "error": "",
        },
    )

    assert auth_wizard.is_headless_linux() is True
    ran: list[list[str]] = []

    def fake_run(cmd: list[str], _env: dict[str, str]) -> int:
        ran.append(cmd)
        if Path(cmd[0]).name == "agy":
            agy_state.write_text("1", encoding="utf-8")
        elif Path(cmd[0]).name == "codex":
            codex_state.write_text("1", encoding="utf-8")
        return 0

    # CLI `freehand auth login agy` (no --no-browser flag) auto-uses --no-browser on headless Linux.
    monkeypatch.setattr(auth_wizard, "_default_runner", fake_run)
    assert cli.main(["auth", "login", "agy", "--model", "demo-model", "--effort", "low", "--engine", "parked-mcp"]) == 0
    assert ran[-1][1:] == ["login", "--no-browser"]

    # `codex` auto-uses --device-auth on headless Linux.
    assert auth_wizard.run_interactive_login(
        "codex",
        force=True,
        interactive=False,
        home_root=tmp_path / "ray-codex",
        output_fn=lambda _s: None,
        runner_fn=fake_run,
    )["ok"] is True
    assert ran[-1][1:] == ["login", "--device-auth"]

    # `run_model_picker` hitting the login gate also auto-uses --no-browser on headless Linux.
    agy_state.unlink(missing_ok=True)
    picker_ans = iter(["1", "y", "1", "1", "1"])
    assert auth_wizard.run_model_picker(
        home_root=tmp_path / "ray-picker",
        input_fn=lambda _p: next(picker_ans),
        output_fn=lambda _s: None,
        runner_fn=fake_run,
    )["ok"] is True
    assert ran[-1][1:] == ["login", "--no-browser"]

    # With DISPLAY set, Linux GUI does NOT force --no-browser.
    monkeypatch.setenv("DISPLAY", ":0")
    assert auth_wizard.is_headless_linux() is False
    assert auth_wizard.run_interactive_login(
        "agy",
        force=True,
        interactive=False,
        home_root=tmp_path / "ray-gui",
        output_fn=lambda _s: None,
        runner_fn=fake_run,
    )["ok"] is True
    assert ran[-1][1:] == ["login"]
