"""Persistent daemon lifecycle, restart identity stability, shutdown guards, and service configs."""
from __future__ import annotations

import os
import plistlib
import socket
import time
import urllib.error

import pytest

from freehand import daemon
from freehand.assistant import home as assistant_home
from freehand.gateway import service as gw_service


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_pid(state: dict | None) -> None:
    if not state or not state.get("pid"):
        return
    try:
        os.kill(int(state["pid"]), 15)
    except (ProcessLookupError, TypeError, ValueError):
        pass


def test_persistent_daemon_keeps_port_token_ignores_idle_and_guards_shutdown(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_IDLE_S", "0.5")
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-1")
    port = _free_port()
    first = daemon.ensure(tmp_path, persistent=True, port=port, start_gateway=True)
    state = daemon.read_state()
    try:
        assert first["reused"] is False and first["persistent"] is True
        assert state is not None and state["persistent"] is True and state["gateway"] is True
        assert f":{port}/?token=" in state["url"]
        assert oct(daemon.state_path().stat().st_mode)[-3:] == "600"
        assert oct(assistant_home.daemon_config_path().stat().st_mode)[-3:] == "600"
        saved_cfg = assistant_home.load_daemon_config()
        assert saved_cfg["port"] == port and saved_cfg["token"] == state["token"]

        ping_resp = daemon.ping(state)
        assert ping_resp is not None and ping_resp["persistent"] is True
        assert ping_resp["gateway"]["started"] is True

        # Wait past IDLE_S=0.5 to prove idle auto-shutdown is disabled.
        time.sleep(1.5)
        assert daemon.ping(state) is not None

        # Blind shutdown without force=true must fail with 409 persistent_daemon.
        with pytest.raises(urllib.error.HTTPError) as exc:
            daemon._call(state, "/api/shutdown", {})
        assert exc.value.code == 409
        assert daemon.ping(state) is not None

        # Build mismatch must NOT shut down a running persistent daemon.
        monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-2")
        reused = daemon.ensure(tmp_path, persistent=False)
        assert reused["reused"] is True and reused["stale"] is True and reused["persistent"] is True
        assert daemon.ping(state) is not None

        # Explicit forced stop shuts it down cleanly.
        stopped = daemon.stop(force=True)
        assert stopped["stopped"] is True
        assert daemon.ping(state) is None

        # Restarting persistent daemon reuses the exact same port and auth token.
        monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-2")
        restarted = daemon.ensure(tmp_path, persistent=True, start_gateway=True)
        state2 = daemon.read_state()
        assert restarted["url"] == first["url"]
        assert state2 is not None and state2["token"] == state["token"]
    finally:
        try:
            daemon.stop(force=True, timeout=5.0)
        except Exception:  # noqa: BLE001
            _stop_pid(daemon.read_state())


def test_ensure_daemon_config_port_zero_preserves_saved_port():
    cfg = assistant_home.ensure_daemon_config(port=19234)
    assert cfg["port"] == 19234
    ephemeral = assistant_home.ensure_daemon_config(port=0)
    assert ephemeral["port"] == 0
    assert ephemeral["token"] == cfg["token"]
    assert assistant_home.load_daemon_config()["port"] == 19234


def test_service_config_render_and_install_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setenv("FREEHAND_API_KEY", "super-secret-value-never-embed")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-secret-never-embed")

    plist_xml = gw_service.render_launchd_plist(port=18801, cwd=tmp_path / "work")
    parsed = plistlib.loads(plist_xml.encode("utf-8"))
    assert parsed["Label"] == gw_service.DEFAULT_LAUNCHD_LABEL
    assert parsed["RunAtLoad"] is True
    assert "--port" in parsed["ProgramArguments"] and "18801" in parsed["ProgramArguments"]
    assert "super-secret-value-never-embed" not in plist_xml
    assert "tg-secret-never-embed" not in plist_xml

    unit_text = gw_service.render_systemd_unit(port=18801, cwd=tmp_path / "work")
    assert "[Unit]" in unit_text and "[Service]" in unit_text and "[Install]" in unit_text
    assert "ExecStart=" in unit_text and "18801" in unit_text
    assert "super-secret-value-never-embed" not in unit_text
    assert "tg-secret-never-embed" not in unit_text

    mac = gw_service.install_service("macos", label="com.test.gw", port=18801, cwd=tmp_path, start=False)
    assert (tmp_path / "Library" / "LaunchAgents" / "com.test.gw.plist").is_file()
    assert gw_service.uninstall_service("macos", label="com.test.gw", stop=False)["removed"] is True
    assert mac["platform"] == "macos"

    lin = gw_service.install_service("linux", label="test-gw", port=18801, cwd=tmp_path, start=False)
    assert (tmp_path / ".config" / "systemd" / "user" / "test-gw.service").is_file()
    assert gw_service.uninstall_service("linux", label="test-gw", stop=False)["removed"] is True
    assert lin["platform"] == "linux"
