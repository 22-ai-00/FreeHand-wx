"""Tests for fresh-machine install.sh, loopback proxy bypass, service-config, setup, home init, and doctor."""
from __future__ import annotations

import http.server
import json
import os
import plistlib
import stat
import subprocess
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
    assert "git+https://github.com/22-ai-00/FreeHand-wx.git" in gh_git.stdout

    # --github without git falls back cleanly to the GitHub tarball URL.
    gh_nogit = _run_install("--dry-run", "--github", path_env=str(uv_bin), home_dir=fake_home)
    assert gh_nogit.returncode == 0
    assert "https://github.com/22-ai-00/FreeHand-wx/archive/refs/heads/main.tar.gz" in gh_nogit.stdout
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
    assert with_setup.returncode == 0 and "freehand setup" in with_setup.stdout

    with_no_setup = _run_install("--dry-run", "--no-setup", path_env=str(uv_bin), home_dir=fake_home)
    assert with_no_setup.returncode == 0 and "freehand setup" not in with_no_setup.stdout

    backup_arg = str(tmp_path / "backup.tar.gz")
    with_backup = _run_install("--dry-run", "--from-backup", backup_arg, path_env=str(uv_bin), home_dir=fake_home)
    assert with_backup.returncode == 0
    assert f'freehand setup --from-backup "{backup_arg}"' in with_backup.stdout

    missing_backup = _run_install("--from-backup", path_env=str(uv_bin), home_dir=fake_home)
    assert missing_backup.returncode == 2
    assert "--from-backup requires" in missing_backup.stderr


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

    # Linux systemctl --user enable --now + disable --now + daemon-reload.
    lin_calls: list[list[str]] = []
    lin_res = gw_service.install_service(
        "linux",
        label="ray-test",
        port=18902,
        runner=lambda c: (lin_calls.append(c) or (0, "", "")),
        status_fn=lambda: {"running": True, "pid": 5151, "url": "http://127.0.0.1:18902"},
        wait_s=0.5,
    )
    assert lin_res["started"] is True and lin_res["running"] is True
    assert lin_res.get("linger_tip", "").startswith("loginctl enable-linger ")
    assert lin_calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "ray-test"],
    ]
    lin_un_calls: list[list[str]] = []
    lin_un = gw_service.uninstall_service(
        "linux",
        label="ray-test",
        runner=lambda c: (lin_un_calls.append(c) or (0, "", "")),
    )
    assert lin_un["removed"] is True and lin_un["unloaded"] is True
    assert lin_un_calls == [
        ["systemctl", "--user", "disable", "--now", "ray-test"],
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
    assert "Connectivity check passed" in joined_logs
    assert "Web IDE: http://127.0.0.1:18790" in joined_logs
    assert "should-hide-tok" not in joined_logs
    assert "Pairing hint:" in joined_logs and "telegram" in joined_logs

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
    assert "Missing credentials checklist:" in restore_out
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
