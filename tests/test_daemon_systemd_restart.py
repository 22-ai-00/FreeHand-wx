"""Tests for systemd-aware `daemon restart` and same-cgroup protection on Linux."""
from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from freehand import cli, daemon
from freehand.gateway import service as gw_service
from freehand.runtime import auth


def _write_cgroup(proc_root: Path, pid: int | str, content: str) -> None:
    d = proc_root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cgroup").write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "11:blkio:/\n"
            "1:name=systemd:/user.slice/user-1001.slice/user@1001.service/app.slice/freehand-gateway.service\n",
            ("freehand-gateway.service", "user"),
        ),
        (
            "0::/user.slice/user-1000.slice/user@1000.service/freehand-gateway.service\n",
            ("freehand-gateway.service", "user"),
        ),
        (
            "0::/\n"
            "1:name=systemd:/user.slice/user-1001.slice/user@1001.service/app.slice/custom-ray.service\n",
            ("custom-ray.service", "user"),
        ),
        (
            "0::/system.slice/freehand-gateway.service\n",
            ("freehand-gateway.service", "system"),
        ),
        (
            "0::/user.slice/user-1001.slice/user@1001.service/app.slice/freehand-gateway.service/subworker\n",
            ("freehand-gateway.service", "user"),
        ),
        (
            "0::/user.slice/user-1001.slice/session-42.scope\n",
            None,
        ),
        (
            "0::/user.slice/user-1001.slice/user@1001.service/init.scope\n",
            None,
        ),
        ("", None),
    ],
)
def test_parse_systemd_cgroup(text: str, expected: tuple[str, str] | None):
    assert gw_service.parse_systemd_cgroup(text) == expected


def test_is_same_systemd_cgroup():
    user_cg = "1:name=systemd:/user.slice/user-1001.slice/user@1001.service/app.slice/freehand-gateway.service\n"
    transient_cg = (
        "1:name=systemd:/user.slice/user-1001.slice/user@1001.service/app.slice/"
        "freehand-daemon-restart-123.service\n"
    )
    assert gw_service.is_same_systemd_cgroup("freehand-gateway", scope="user", cgroup_text=user_cg) is True
    assert gw_service.is_same_systemd_cgroup("freehand-gateway.service", scope="user", cgroup_text=user_cg) is True
    assert gw_service.is_same_systemd_cgroup("freehand-gateway.service", scope="system", cgroup_text=user_cg) is False
    assert gw_service.is_same_systemd_cgroup(
        "freehand-gateway.service",
        scope="user",
        cgroup_text=transient_cg,
    ) is False
    assert gw_service.is_same_systemd_cgroup("freehand-gateway.service", scope="user", cgroup_text="") is False


def test_detect_managed_systemd_service_running_same_and_different_cgroup(tmp_path):
    proc_root = tmp_path / "proc"
    service_cg = "1:name=systemd:/user.slice/user-1001.slice/user@1001.service/app.slice/freehand-gateway.service\n"
    _write_cgroup(proc_root, 4242, service_cg)
    _write_cgroup(proc_root, "self", service_cg)

    show_out = (
        "LoadState=loaded\n"
        "ActiveState=active\n"
        "SubState=running\n"
        "UnitFileState=enabled\n"
        "MainPID=4242\n"
        "KillMode=control-group\n"
        "Restart=on-failure\n"
        "FragmentPath=/home/demo/.config/systemd/user/freehand-gateway.service\n"
        "Environment=FREEHAND_HOME=/unrelated\n"
    )
    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, show_out, ""

    info = gw_service.detect_managed_systemd_service(
        daemon_pid=4242,
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
    )
    assert info is not None
    assert info["managed_by"] == "systemd"
    assert info["unit"] == "freehand-gateway.service"
    assert info["scope"] == "user"
    assert info["main_pid"] == 4242
    assert info["kill_mode"] == "control-group"
    assert info["in_same_cgroup"] is True
    assert cmds[0][:3] == ["systemctl", "--user", "show"]

    # Outside cgroup (e.g. interactive SSH session scope)
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-7.scope\n")
    outside = gw_service.detect_managed_systemd_service(
        daemon_pid=4242,
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
    )
    assert outside is not None
    assert outside["in_same_cgroup"] is False


def test_detect_managed_systemd_service_recognizes_custom_label_and_rejects_unrelated_units(tmp_path):
    proc_root = tmp_path / "proc"
    _write_cgroup(
        proc_root,
        9001,
        "0::/user.slice/user-1001.slice/user@1001.service/app.slice/my-ray-bot.service\n",
    )
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-3.scope\n")

    def fake_runner(cmd, env=None):
        unit = cmd[3]
        if unit == "my-ray-bot.service":
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=9001\nKillMode=control-group\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    found = gw_service.detect_managed_systemd_service(
        daemon_pid=9001,
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
    )
    assert found is not None
    assert found["unit"] == "my-ray-bot.service"
    assert found["scope"] == "user"

    # Unrelated parent service (e.g. daemon started manually inside sshd.service) must NOT match.
    _write_cgroup(proc_root, 7777, "0::/system.slice/sshd.service\n")

    def sshd_runner(cmd, env=None):
        if "sshd.service" in cmd:
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=100\nEnvironment=PATH=/usr/bin\n",
                "",
            )
        return (
            0,
            "LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n",
            "",
        )

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=7777,
        runner=sshd_runner,
        proc_root=proc_root,
        platform="linux",
    ) is None


def test_detect_managed_systemd_service_when_stopped_checks_home_and_enabled_state(tmp_path, isolated_home):
    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-1.scope\n")
    asst_home = tmp_path / "ray-fh"

    def matching_enabled(cmd, env=None):
        return (
            0,
            "LoadState=loaded\n"
            "ActiveState=inactive\n"
            "SubState=dead\n"
            "UnitFileState=enabled\n"
            "MainPID=0\n"
            f"Environment=FREEHAND_HOME={isolated_home} FREEHAND_ASSISTANT_HOME={asst_home}\n",
            "",
        )

    detected = gw_service.detect_managed_systemd_service(
        daemon_pid=None,
        runner=matching_enabled,
        proc_root=proc_root,
        platform="linux",
    )
    assert detected is not None
    assert detected["unit"] == "freehand-gateway.service"
    assert detected["in_same_cgroup"] is False

    # Disabled + inactive unit (e.g. written with --no-start) must not hijack restart.
    def disabled_unit(cmd, env=None):
        return (
            0,
            "LoadState=loaded\n"
            "ActiveState=inactive\n"
            "UnitFileState=disabled\n"
            "MainPID=0\n"
            f"Environment=FREEHAND_HOME={isolated_home} FREEHAND_ASSISTANT_HOME={asst_home}\n",
            "",
        )

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=None,
        runner=disabled_unit,
        proc_root=proc_root,
        platform="linux",
    ) is None

    # Unit pointing to a different FREEHAND_HOME must not match.
    def different_home(cmd, env=None):
        return (
            0,
            "LoadState=loaded\n"
            "ActiveState=inactive\n"
            "UnitFileState=enabled\n"
            "MainPID=0\n"
            f"Environment=FREEHAND_HOME={tmp_path / 'other-home'}\n",
            "",
        )

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=None,
        runner=different_home,
        proc_root=proc_root,
        platform="linux",
    ) is None


def test_detect_managed_systemd_service_skips_non_linux():
    called = []
    assert gw_service.detect_managed_systemd_service(
        daemon_pid=123,
        runner=lambda cmd: (called.append(cmd) or (0, "", "")),
        platform="macos",
    ) is None
    assert gw_service.detect_managed_systemd_service(
        daemon_pid=123,
        runner=lambda cmd: (called.append(cmd) or (0, "", "")),
        platform="windows",
    ) is None
    assert called == []


def test_restart_systemd_service_outside_cgroup_runs_systemctl_and_waits_for_new_pid():
    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "", ""

    polls = iter([
        {"running": False},
        {"running": True, "pid": 111, "url": "http://127.0.0.1:18790/?token=old"},
        {"running": True, "pid": 222, "url": "http://127.0.0.1:18790/?token=new", "version": "0.2.10", "build": "abc"},
    ])
    res = gw_service.restart_systemd_service(
        "freehand-gateway.service",
        scope="user",
        detach=False,
        timeout_s=5.0,
        old_pid=111,
        runner=fake_runner,
        status_fn=lambda: next(polls),
    )
    assert cmds == [["systemctl", "--user", "restart", "freehand-gateway.service"]]
    assert res["managed_by"] == "systemd"
    assert res["detached"] is False
    assert res["in_same_cgroup"] is False
    assert res["pid"] == 222
    assert res["url"] == "http://127.0.0.1:18790/?token=new"


def test_restart_systemd_service_outside_cgroup_timeout_includes_journalctl_hint():
    with pytest.raises(RuntimeError, match="journalctl --user -u freehand-gateway.service"):
        gw_service.restart_systemd_service(
            "freehand-gateway.service",
            scope="user",
            detach=False,
            timeout_s=0.05,
            old_pid=111,
            runner=lambda cmd, env=None: (0, "", ""),
            status_fn=lambda: {"running": False},
        )


def test_restart_systemd_service_detached_via_systemd_run_modes():
    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "Running as unit: freehand-daemon-restart.service\n", ""

    # Default delay > 0 wraps systemctl in /bin/sh sleep && exec
    res1 = gw_service.restart_systemd_service(
        "freehand-gateway.service",
        scope="user",
        detach=True,
        delay_s=1.5,
        wait_idle_s=0.0,
        current_url="http://127.0.0.1:18790/?token=t",
        runner=fake_runner,
    )
    assert res1["managed_by"] == "systemd"
    assert res1["detached"] is True
    assert res1["scheduled"] is True
    assert res1["in_same_cgroup"] is True
    assert res1["transient_unit"].startswith("freehand-daemon-restart-")
    assert res1["transient_unit"].endswith(".service")
    cmd1 = cmds[-1]
    assert cmd1[:2] == ["systemd-run", "--user"]
    assert "--collect" in cmd1
    sep1 = cmd1.index("--")
    assert cmd1[sep1 + 1:sep1 + 3] == ["/bin/sh", "-c"]
    assert "sleep 1.500 && exec systemctl --user restart freehand-gateway.service" == cmd1[sep1 + 3]

    # delay == 0 runs systemctl directly inside systemd-run
    res2 = gw_service.restart_systemd_service(
        "freehand-gateway.service",
        scope="system",
        detach=True,
        delay_s=0.0,
        wait_idle_s=0.0,
        runner=fake_runner,
    )
    assert res2["scope"] == "system"
    cmd2 = cmds[-1]
    assert cmd2[0] == "systemd-run" and "--user" not in cmd2
    sep2 = cmd2.index("--")
    assert cmd2[sep2 + 1:] == ["systemctl", "restart", "freehand-gateway.service"]

    # wait_idle > 0 runs stdlib idle-polling script via sys.executable
    res3 = gw_service.restart_systemd_service(
        "freehand-gateway.service",
        scope="user",
        detach=True,
        delay_s=0.5,
        wait_idle_s=20.0,
        runner=fake_runner,
    )
    assert res3["wait_idle_s"] == 20.0
    cmd3 = cmds[-1]
    sep3 = cmd3.index("--")
    assert cmd3[sep3 + 1:sep3 + 3] == [sys.executable, "-c"]
    assert cmd3[-4:] == ["systemctl", "--user", "restart", "freehand-gateway.service"]


def test_restart_systemd_service_detached_failure_refuses_unsafe_fallback():
    with pytest.raises(RuntimeError, match="KillMode=control-group"):
        gw_service.restart_systemd_service(
            "freehand-gateway.service",
            scope="user",
            detach=True,
            runner=lambda cmd, env=None: (1, "", "Failed to connect to bus"),
        )


def test_restart_systemd_service_missing_systemd_run_refuses_unsafe_fallback(monkeypatch):
    monkeypatch.setattr(gw_service, "_resolve_linux_binary", lambda name, env, runner=None: (
        "/usr/bin/systemctl" if name == "systemctl" else None
    ))
    with pytest.raises(RuntimeError, match="systemd-run"):
        gw_service.restart_systemd_service(
            "freehand-gateway.service",
            scope="user",
            detach=True,
        )


def test_daemon_restart_dispatches_systemd_and_guards_flag_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(gw_service, "resolve_platform", lambda platform="auto": "linux")
    monkeypatch.setattr(
        daemon,
        "status",
        lambda: {"running": True, "pid": 555, "url": "http://127.0.0.1:18790/?token=t"},
    )
    monkeypatch.setattr(
        daemon,
        "stop",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("daemon.stop must not be called under systemd")),
    )
    monkeypatch.setattr(
        daemon,
        "ensure",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("daemon.ensure must not be called under systemd")),
    )

    monkeypatch.setattr(
        gw_service,
        "detect_managed_systemd_service",
        lambda **kwargs: {
            "managed_by": "systemd",
            "unit": "freehand-gateway.service",
            "scope": "user",
            "in_same_cgroup": True,
        },
    )
    captured = {}

    def fake_restart(unit, **kwargs):
        captured["unit"] = unit
        captured.update(kwargs)
        return {
            "managed_by": "systemd",
            "unit": unit,
            "scope": kwargs["scope"],
            "detached": kwargs["detach"],
            "scheduled": True,
            "in_same_cgroup": True,
            "transient_unit": "freehand-daemon-restart-test.service",
        }

    monkeypatch.setattr(gw_service, "restart_systemd_service", fake_restart)

    res = daemon.restart(tmp_path, wait_idle=12.0, delay=0.5)
    assert res["detached"] is True
    assert captured["unit"] == "freehand-gateway.service"
    assert captured["detach"] is True
    assert captured["wait_idle_s"] == 12.0
    assert captured["delay_s"] == 0.5
    assert captured["old_pid"] == 555

    # Explicit --port or --no-gateway must fail clearly rather than killing the cgroup.
    with pytest.raises(RuntimeError, match="--port"):
        daemon.restart(tmp_path, port=19999)
    with pytest.raises(RuntimeError, match="--no-gateway"):
        daemon.restart(tmp_path, start_gateway=False)


def test_daemon_restart_unmanaged_falls_back_to_stop_and_ensure(tmp_path, monkeypatch):
    monkeypatch.setattr(gw_service, "detect_managed_systemd_service", lambda **kwargs: None)
    calls: list[str] = []
    monkeypatch.setattr(daemon, "status", lambda: {"running": False})
    monkeypatch.setattr(daemon, "stop", lambda **kwargs: (calls.append("stop") or {"stopped": True}))
    monkeypatch.setattr(
        daemon,
        "ensure",
        lambda cwd, **kwargs: (calls.append("ensure") or {"url": "http://127.0.0.1:18790/?token=x", "reused": False}),
    )

    info = daemon.restart(tmp_path, port=18790, start_gateway=True)
    assert calls == ["stop", "ensure"]
    assert info["url"] == "http://127.0.0.1:18790/?token=x"


def test_cli_daemon_and_gateway_restart_output(monkeypatch, capsys):
    seen: list[dict] = []

    def fake_restart(cwd, **kwargs):
        seen.append(kwargs)
        return {
            "managed_by": "systemd",
            "unit": "freehand-gateway.service",
            "scope": "user",
            "detached": True,
            "scheduled": True,
            "in_same_cgroup": True,
            "transient_unit": "freehand-daemon-restart-abc.service",
        }

    monkeypatch.setattr(daemon, "restart", fake_restart)

    rc = cli.main(["daemon", "restart"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Scheduled detached systemd restart for freehand-gateway.service" in out
    assert "freehand-daemon-restart-abc.service" in out

    rc2 = cli.main(["gateway", "restart", "--wait-idle", "15", "--delay", "0.25", "--json"])
    assert rc2 == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["detached"] is True
    assert payload["unit"] == "freehand-gateway.service"
    assert seen[-1]["wait_idle"] == 15.0
    assert seen[-1]["delay"] == 0.25


def test_systemd_idle_restart_helper_script_waits_until_idle(tmp_path):
    """End-to-end check that the stdlib idle-polling script polls /api/ping and then executes target command."""
    busy_states = [True, True, False]
    seen_auth: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_auth.append(self.headers.get("Authorization", ""))
            busy = busy_states.pop(0) if busy_states else False
            body = json.dumps({"busy": busy, "pid": 1}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        fh_home = tmp_path / "fh"
        fh_home.mkdir()
        (fh_home / "web.json").write_text(
            json.dumps({"url": f"http://127.0.0.1:{port}/?token=tok123", "token": "tok123"}),
            encoding="utf-8",
        )
        marker = tmp_path / "restarted.txt"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                gw_service._SYSTEMD_IDLE_RESTART_SCRIPT,
                str(fh_home),
                "5.0",
                "0.05",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('done', encoding='utf-8')",
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert marker.read_text(encoding="utf-8") == "done"
        assert len(seen_auth) == 3
        assert all(h == "Bearer tok123" for h in seen_auth)
    finally:
        srv.shutdown()
        srv.server_close()


def test_detect_managed_systemd_service_default_home_rejects_unrelated_and_accepts_explicit_wrapper(
    tmp_path,
    monkeypatch,
):
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("FREEHAND_HOME", raising=False)
    monkeypatch.delenv("FREEHAND_ASSISTANT_HOME", raising=False)

    cur_fh = auth.home().resolve()
    cur_ah = (fake_home / ".ray-fh").resolve()
    assert cur_fh == (Path.home() / ".freehand").resolve()

    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-3.scope\n")
    _write_cgroup(proc_root, 7777, "0::/system.slice/sshd.service\n")

    def sshd_runner(cmd, env=None):
        if "sshd.service" in cmd:
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=100\nEnvironment=PATH=/usr/bin\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=7777,
        runner=sshd_runner,
        proc_root=proc_root,
        platform="linux",
    ) is None

    # Custom wrapper unit with explicit matching FREEHAND_HOME / FREEHAND_ASSISTANT_HOME still matches.
    _write_cgroup(
        proc_root,
        7777,
        "0::/user.slice/user-1001.slice/user@1001.service/app.slice/my-wrapper-ray.service\n",
    )

    def wrapper_runner(cmd, env=None):
        if "my-wrapper-ray.service" in cmd:
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MainPID=5000\n"
                f"Environment=FREEHAND_HOME={cur_fh} FREEHAND_ASSISTANT_HOME={cur_ah}\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    matched = gw_service.detect_managed_systemd_service(
        daemon_pid=7777,
        runner=wrapper_runner,
        proc_root=proc_root,
        platform="linux",
    )
    assert matched is not None
    assert matched["unit"] == "my-wrapper-ray.service"
    assert matched["scope"] == "user"

    # Same custom wrapper unit WITHOUT explicit FREEHAND_HOME/FREEHAND_ASSISTANT_HOME must NOT match.
    def wrapper_no_env_runner(cmd, env=None):
        if "my-wrapper-ray.service" in cmd:
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=active\n"
                "SubState=running\n"
                "MainPID=5000\n"
                "Environment=PATH=/usr/bin\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=7777,
        runner=wrapper_no_env_runner,
        proc_root=proc_root,
        platform="linux",
    ) is None


def test_stopped_custom_labeled_unit_discovered_and_restarted_via_systemd(tmp_path, isolated_home, monkeypatch):
    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-1.scope\n")
    asst_home = tmp_path / "ray-fh"

    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    (unit_dir / "my-custom-ray.service").write_text(
        "[Service]\n"
        f'Environment="FREEHAND_HOME={isolated_home}"\n'
        "ExecStart=/usr/bin/ray daemon run\n",
        encoding="utf-8",
    )

    def show_runner(cmd, env=None):
        unit = cmd[3]
        if unit == "my-custom-ray.service":
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=inactive\n"
                "SubState=dead\n"
                "UnitFileState=enabled\n"
                "MainPID=0\n"
                f"Environment=FREEHAND_HOME={isolated_home} FREEHAND_ASSISTANT_HOME={asst_home}\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    detected = gw_service.detect_managed_systemd_service(
        daemon_pid=None,
        runner=show_runner,
        proc_root=proc_root,
        platform="linux",
        unit_dirs=[unit_dir],
    )
    assert detected is not None
    assert detected["unit"] == "my-custom-ray.service"
    assert detected["scope"] == "user"

    # End-to-end daemon.restart discovers the stopped unit from ~/.config/systemd/user and restarts via systemctl.
    fake_home = tmp_path / "fake-home"
    user_units = fake_home / ".config" / "systemd" / "user"
    user_units.mkdir(parents=True)
    (user_units / "my-custom-ray.service").write_text(
        "[Service]\n"
        f'Environment="FREEHAND_HOME={isolated_home}"\n'
        "ExecStart=/usr/bin/ray daemon run\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(gw_service, "resolve_platform", lambda platform="auto": "linux")
    monkeypatch.setattr(gw_service, "_has_system_systemd", lambda: True)
    monkeypatch.setattr(gw_service, "_resolve_linux_binary", lambda name, env, runner=None: name)

    cmds: list[list[str]] = []

    def e2e_runner(cmd, env=None):
        cmds.append(cmd)
        if cmd[:3] == ["systemctl", "--user", "show"]:
            return show_runner(cmd, env=env)
        if cmd == ["systemctl", "--user", "restart", "my-custom-ray.service"]:
            return 0, "", ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(gw_service, "_default_runner", e2e_runner)
    statuses = iter([
        {"running": False},
        {"running": True, "pid": 444, "url": "http://127.0.0.1:18790/?token=ok"},
    ])
    monkeypatch.setattr(daemon, "status", lambda: next(statuses))

    info = daemon.restart(tmp_path)
    assert info["managed_by"] == "systemd"
    assert info["unit"] == "my-custom-ray.service"
    assert info["pid"] == 444
    assert ["systemctl", "--user", "restart", "my-custom-ray.service"] in cmds


def test_stopped_unit_scan_ignores_unrelated_disabled_and_mismatched_units(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.delenv("FREEHAND_HOME", raising=False)
    monkeypatch.delenv("FREEHAND_ASSISTANT_HOME", raising=False)

    cur_fh = auth.home().resolve()
    cur_ah = (fake_home / ".ray-fh").resolve()
    assert cur_fh == (Path.home() / ".freehand").resolve()

    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1001.slice/session-1.scope\n")

    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    (unit_dir / "nginx.service").write_text("[Service]\nExecStart=/usr/sbin/nginx\n", encoding="utf-8")

    sym_target = tmp_path / "target.service"
    sym_target.write_text("[Service]\nEnvironment=FREEHAND_HOME=/x\n", encoding="utf-8")
    (unit_dir / "symlink-ray.service").symlink_to(sym_target)

    (unit_dir / "oversized-ray.service").write_text(
        "FREEHAND_HOME=/x\n" + ("#" * (32 * 1024 + 64)),
        encoding="utf-8",
    )
    (unit_dir / "disabled-ray.service").write_text(
        "[Service]\nEnvironment=FREEHAND_HOME=/x\n",
        encoding="utf-8",
    )
    (unit_dir / "other-home-ray.service").write_text(
        "[Service]\nEnvironment=FREEHAND_HOME=/other\n",
        encoding="utf-8",
    )
    (unit_dir / "no-env-ray.service").write_text(
        "[Service]\nDescription=custom ray helper\n",
        encoding="utf-8",
    )

    queried: list[str] = []

    def fake_runner(cmd, env=None):
        unit = cmd[3]
        queried.append(unit)
        if unit == "disabled-ray.service":
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=inactive\n"
                "UnitFileState=disabled\n"
                "MainPID=0\n"
                f"Environment=FREEHAND_HOME={cur_fh} FREEHAND_ASSISTANT_HOME={cur_ah}\n",
                "",
            )
        if unit == "other-home-ray.service":
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=inactive\n"
                "UnitFileState=enabled\n"
                "MainPID=0\n"
                f"Environment=FREEHAND_HOME={tmp_path / 'other-home'}\n",
                "",
            )
        if unit == "no-env-ray.service":
            return (
                0,
                "LoadState=loaded\n"
                "ActiveState=inactive\n"
                "UnitFileState=enabled\n"
                "MainPID=0\n"
                "Environment=PATH=/usr/bin\n",
                "",
            )
        return 0, "LoadState=not-found\n", ""

    assert gw_service.detect_managed_systemd_service(
        daemon_pid=None,
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
        unit_dirs=[unit_dir],
    ) is None
    assert "nginx.service" not in queried
    assert "symlink-ray.service" not in queried
    assert "oversized-ray.service" not in queried
    assert set(queried) == {
        "freehand-gateway.service",
        "disabled-ray.service",
        "other-home-ray.service",
        "no-env-ray.service",
    }


def test_cli_daemon_and_gateway_restart_forward_label(monkeypatch, capsys):
    seen: list[dict] = []

    def fake_restart(cwd, **kwargs):
        seen.append(kwargs)
        return {
            "managed_by": "systemd",
            "unit": "custom-ray.service",
            "scope": "user",
            "detached": True,
            "scheduled": True,
            "in_same_cgroup": True,
            "transient_unit": "freehand-daemon-restart-lbl.service",
        }

    monkeypatch.setattr(daemon, "restart", fake_restart)

    rc1 = cli.main(["daemon", "restart", "--label", "custom-ray"])
    assert rc1 == 0
    assert seen[-1]["service_label"] == "custom-ray"
    capsys.readouterr()

    rc2 = cli.main(["gateway", "restart", "--label", "custom-ray"])
    assert rc2 == 0
    assert seen[-1]["service_label"] == "custom-ray"
    capsys.readouterr()


def test_restart_systemd_service_frozen_wait_idle_uses_python3_or_raises(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/ray/ray-bin")

    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "", ""

    res = gw_service.restart_systemd_service(
        "freehand-gateway.service",
        scope="user",
        detach=True,
        delay_s=0.5,
        wait_idle_s=15.0,
        runner=fake_runner,
    )
    assert res["detached"] is True
    sep = cmds[-1].index("--")
    assert cmds[-1][sep + 1:sep + 4] == ["python3", "-c", gw_service._SYSTEMD_IDLE_RESTART_SCRIPT]
    assert "/opt/ray/ray-bin" not in cmds[-1]

    # When neither python3 nor python exists in frozen mode, raise clearly without invoking runner.
    monkeypatch.setattr(
        gw_service,
        "_resolve_linux_binary",
        lambda name, env, runner=None: name if name in ("systemctl", "systemd-run") else None,
    )

    def fail_if_called(cmd, env=None):
        raise AssertionError(f"runner must not be called when python3/python missing: {cmd}")

    with pytest.raises(RuntimeError, match="--wait-idle"):
        gw_service.restart_systemd_service(
            "freehand-gateway.service",
            scope="user",
            detach=True,
            wait_idle_s=15.0,
            runner=fail_if_called,
        )
