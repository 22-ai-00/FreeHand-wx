"""Tests for macOS launchd-aware `daemon restart` and detached self-restart."""
from __future__ import annotations

import http.server
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from freehand import cli, daemon
from freehand.gateway import service as gw_service
from freehand.runtime import auth


def _write_plist(
    directory: Path,
    filename: str,
    *,
    label: str = "com.freehand.gateway",
    argv: list[str] | None = None,
    env: dict[str, str] | None = None,
    program: str | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"Label": label}
    if program is not None:
        payload["Program"] = program
    if argv is not None:
        payload["ProgramArguments"] = argv
    if env is not None:
        payload["EnvironmentVariables"] = env
    path = directory / filename
    path.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False))
    return path


def _boot_script() -> str:
    return (
        "import sys\n"
        "if sys.path and sys.path[0] in ('', '.'):\n"
        "    del sys.path[0]\n"
        "module = sys.argv.pop(1)\n"
        "import runpy\n"
        "runpy.run_module(module, run_name='__main__', alter_sys=True)\n"
    )


def _sample_launchctl_print(
    *,
    domain: str = "gui/501",
    label: str = "com.freehand.gateway",
    plist_path: str = "/Users/demo/Library/LaunchAgents/com.freehand.gateway.plist",
    pid: int | None = 4242,
    fh_home: str = "",
    ah_home: str = "",
    multiline_boot: bool = True,
    extra_args: list[str] | None = None,
) -> str:
    pid_line = f"\tpid = {pid}\n" if pid is not None else ""
    env_lines = ["\t\tPATH => /usr/local/bin:/usr/bin:/bin"]
    if fh_home:
        env_lines.append(f"\t\tFREEHAND_HOME => {fh_home}")
    if ah_home:
        env_lines.append(f"\t\tFREEHAND_ASSISTANT_HOME => {ah_home}")
    if extra_args is not None:
        arg_lines = "\n".join(f"\t\t{arg}" for arg in extra_args)
    elif multiline_boot:
        arg_lines = (
            "\t\t/opt/ray/bin/python3\n"
            "\t\t-c\n"
            f"\t\t{_boot_script()}"
            "\t\tfreehand\n"
            "\t\tdaemon\n"
            "\t\trun"
        )
    else:
        arg_lines = "\t\t/usr/local/bin/ray\n\t\tdaemon\n\t\trun"
    return (
        f"{domain}/{label} = {{\n"
        "\tactive count = 1\n"
        f"\tpath = {plist_path}\n"
        "\ttype = LaunchAgent\n"
        "\tstate = running\n"
        "\targuments = {\n"
        f"{arg_lines}\n"
        "\t}\n"
        "\tinherited environment = {\n"
        "\t\tFREEHAND_HOME => /ignored/inherited\n"
        "\t\tFREEHAND_ASSISTANT_HOME => /ignored/inherited-ray\n"
        "\t}\n"
        "\tdefault environment = {\n"
        "\t\tPATH => /usr/bin:/bin\n"
        "\t}\n"
        "\tenvironment = {\n"
        + "\n".join(env_lines)
        + "\n\t}\n"
        + pid_line
        + "\tresource coalition = {\n"
        "\t\tstate = active\n"
        "\t}\n"
        "}\n"
    )


def _sample_launchctl_list(*, label: str = "com.freehand.gateway", pid: int | None = 5151) -> str:
    pid_line = f'\t"PID" = {pid};\n' if pid is not None else ""
    return (
        "{\n"
        f'\t"Label" = "{label}";\n'
        + pid_line
        + '\t"ProgramArguments" = (\n'
        '\t\t"/opt/ray/bin/python3";\n'
        '\t\t"-c";\n'
        '\t\t"import runpy; runpy.run_module(\\"freehand\\", run_name=\'__main__\')";\n'
        '\t\t"freehand";\n'
        '\t\t"daemon";\n'
        '\t\t"run";\n'
        "\t);\n"
        "};\n"
    )


def _make_fake_launchctl(bin_dir: Path, log_path: Path, *, mode: str = "ok") -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    ctl = bin_dir / "launchctl"
    script = (
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"log_path = {str(log_path)!r}\n"
        f"mode = {mode!r}\n"
        "args = sys.argv[1:]\n"
        "with open(log_path, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        "if mode == 'fail_first_kickstart' and args[:2] == ['kickstart', '-k']:\n"
        "    with open(log_path, 'r', encoding='utf-8') as f:\n"
        "        kicks = sum(1 for ln in f if json.loads(ln)[:2] == ['kickstart', '-k'])\n"
        "    raise SystemExit(3 if kicks == 1 else 0)\n"
        "raise SystemExit(0)\n"
    )
    ctl.write_text(script, encoding="utf-8")
    ctl.chmod(ctl.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return ctl


def test_detect_default_plist_and_launchctl_parsing(tmp_path, monkeypatch):
    fh_home = Path(os.environ["FREEHAND_HOME"]).resolve()
    ah_home = Path(os.environ["FREEHAND_ASSISTANT_HOME"]).resolve()
    plist_dir = tmp_path / "LaunchAgents"
    plist_path = _write_plist(
        plist_dir,
        "com.freehand.gateway.plist",
        label=gw_service.DEFAULT_LAUNCHD_LABEL,
        argv=["/opt/ray/bin/python3", "-c", _boot_script(), "freehand", "daemon", "run"],
        env={"FREEHAND_HOME": str(fh_home), "FREEHAND_ASSISTANT_HOME": str(ah_home)},
    )
    domain = gw_service._launchd_domain()
    cmds: list[list[str]] = []

    def print_runner(cmd, env=None):
        cmds.append(cmd)
        if cmd[:2] == ["launchctl", "print"]:
            return (
                0,
                _sample_launchctl_print(
                    domain=domain,
                    plist_path=str(plist_path),
                    pid=4242,
                    fh_home=str(fh_home),
                    ah_home=str(ah_home),
                ),
                "",
            )
        return 1, "", "not found"

    monkeypatch.setattr(gw_service, "_is_same_launchd_job", lambda *a, **kw: False)
    info = gw_service.detect_managed_launchd_service(
        daemon_pid=4242,
        plist_dirs=[plist_dir],
        runner=print_runner,
    )
    assert info == {
        "managed_by": "launchd",
        "label": gw_service.DEFAULT_LAUNCHD_LABEL,
        "domain": domain,
        "plist_path": str(plist_path),
        "loaded": True,
        "launchd_pid": 4242,
        "in_same_job": False,
        "unmanaged_running": False,
    }
    assert cmds == [["launchctl", "print", f"{domain}/{gw_service.DEFAULT_LAUNCHD_LABEL}"]]

    # Fallback to `launchctl list` when `launchctl print` fails.
    list_cmds: list[list[str]] = []

    def list_runner(cmd, env=None):
        list_cmds.append(cmd)
        if cmd[:2] == ["launchctl", "print"]:
            return 113, "", "print unsupported"
        if cmd[:2] == ["launchctl", "list"]:
            return 0, _sample_launchctl_list(pid=5151), ""
        return 1, "", ""

    info_list = gw_service.detect_managed_launchd_service(
        daemon_pid=5151,
        plist_dirs=[plist_dir],
        runner=list_runner,
    )
    assert info_list is not None
    assert info_list["loaded"] is True
    assert info_list["launchd_pid"] == 5151
    assert info_list["unmanaged_running"] is False
    assert list_cmds == [
        ["launchctl", "print", f"{domain}/{gw_service.DEFAULT_LAUNCHD_LABEL}"],
        ["launchctl", "list", gw_service.DEFAULT_LAUNCHD_LABEL],
    ]

    # Non-macOS host skips immediately when runner is None.
    monkeypatch.setattr(gw_service, "resolve_platform", lambda platform="auto": "linux")
    assert gw_service.detect_managed_launchd_service(daemon_pid=4242, plist_dirs=[plist_dir]) is None

    # Parser ignores inherited/default env blocks and preserves multiline -c argv.
    parsed = gw_service._parse_launchctl_print(
        _sample_launchctl_print(fh_home=str(fh_home), ah_home=str(ah_home))
    )
    assert parsed["pid"] == 4242
    assert parsed["env"]["FREEHAND_HOME"] == str(fh_home)
    assert parsed["env"]["FREEHAND_ASSISTANT_HOME"] == str(ah_home)
    assert gw_service._is_ray_launchd_argv(parsed["args"]) is True
    parsed_list = gw_service._parse_launchctl_list(_sample_launchctl_list(pid=99))
    assert parsed_list["pid"] == 99
    assert gw_service._is_ray_launchd_argv(parsed_list["args"]) is True


def test_home_mismatch_and_unrelated_agent_guards(tmp_path, monkeypatch):
    fh_home = Path(os.environ["FREEHAND_HOME"]).resolve()
    ah_home = Path(os.environ["FREEHAND_ASSISTANT_HOME"]).resolve()
    plist_dir = tmp_path / "LaunchAgents"
    queried: list[list[str]] = []

    def recording_runner(cmd, env=None):
        queried.append(cmd)
        return (
            0,
            _sample_launchctl_print(
                pid=7000,
                fh_home=str(fh_home),
                ah_home=str(ah_home),
            ),
            "",
        )

    # Default plist pointing to another FREEHAND_ASSISTANT_HOME must be rejected and NOT re-probed.
    _write_plist(
        plist_dir,
        "com.freehand.gateway.plist",
        label=gw_service.DEFAULT_LAUNCHD_LABEL,
        argv=["/usr/local/bin/ray", "daemon", "run"],
        env={"FREEHAND_HOME": str(fh_home), "FREEHAND_ASSISTANT_HOME": str(tmp_path / "other-ray-fh")},
    )
    _write_plist(
        plist_dir,
        "com.other.agent.plist",
        label="com.other.agent",
        argv=["/usr/bin/python3", "-m", "http.server"],
        env={"FREEHAND_HOME": str(fh_home), "FREEHAND_ASSISTANT_HOME": str(ah_home)},
    )
    assert gw_service.detect_managed_launchd_service(
        daemon_pid=7000,
        plist_dirs=[plist_dir],
        runner=recording_runner,
    ) is None
    assert queried == []

    # Default label without env vars is accepted ONLY on default home.
    fake_home = tmp_path / "fake-user-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    empty_dir = tmp_path / "empty-agents"
    empty_dir.mkdir()
    _write_plist(
        empty_dir,
        "com.freehand.gateway.plist",
        label=gw_service.DEFAULT_LAUNCHD_LABEL,
        argv=["/usr/local/bin/ray", "daemon", "run"],
        env={},
    )
    # Non-default env still active -> rejected.
    assert gw_service.detect_managed_launchd_service(
        daemon_pid=7000,
        plist_dirs=[empty_dir],
        runner=recording_runner,
    ) is None

    # Default home active -> default label without env matches, custom label without env does NOT.
    monkeypatch.delenv("FREEHAND_HOME", raising=False)
    monkeypatch.delenv("FREEHAND_ASSISTANT_HOME", raising=False)
    assert auth.home().resolve() == (fake_home / ".freehand").resolve()
    _write_plist(
        empty_dir,
        "com.custom.ray.plist",
        label="com.custom.ray",
        argv=["/usr/local/bin/ray", "daemon", "run"],
        env={},
    )
    assert gw_service.detect_managed_launchd_service(
        label="com.custom.ray",
        plist_dirs=[empty_dir],
        runner=recording_runner,
    ) is None
    matched_default = gw_service.detect_managed_launchd_service(
        daemon_pid=7000,
        plist_dirs=[empty_dir],
        runner=recording_runner,
    )
    assert matched_default is not None
    assert matched_default["label"] == gw_service.DEFAULT_LAUNCHD_LABEL

    # Explicit loaded label without a disk plist requires Ray ProgramArguments + matching home env.
    no_plist_dir = tmp_path / "no-plists"
    no_plist_dir.mkdir()
    def unrelated_agent_runner(cmd, env=None):
        return (
            0,
            _sample_launchctl_print(
                label="com.apple.unrelated",
                plist_path="/System/Library/LaunchAgents/com.apple.unrelated.plist",
                pid=800,
                extra_args=["/usr/sbin/cfprefsd"],
            ),
            "",
        )
    assert gw_service.detect_managed_launchd_service(
        label="com.apple.unrelated",
        plist_dirs=[no_plist_dir],
        runner=unrelated_agent_runner,
    ) is None

    def ray_loaded_no_disk_runner(cmd, env=None):
        return (
            0,
            _sample_launchctl_print(
                label="com.custom.inmem",
                plist_path="/tmp/inmem.plist",
                pid=801,
                fh_home=str((fake_home / ".freehand").resolve()),
                ah_home=str((fake_home / ".ray-fh").resolve()),
                multiline_boot=False,
            ),
            "",
        )
    matched_mem = gw_service.detect_managed_launchd_service(
        daemon_pid=801,
        label="com.custom.inmem",
        plist_dirs=[no_plist_dir],
        runner=ray_loaded_no_disk_runner,
    )
    assert matched_mem is not None
    assert matched_mem["label"] == "com.custom.inmem"
    assert matched_mem["plist_path"] == "/tmp/inmem.plist"


def test_custom_label_unloaded_plist_and_unmanaged_running(tmp_path, monkeypatch):
    fh_home = Path(os.environ["FREEHAND_HOME"]).resolve()
    ah_home = Path(os.environ["FREEHAND_ASSISTANT_HOME"]).resolve()
    plist_dir = tmp_path / "LaunchAgents"
    custom_plist = _write_plist(
        plist_dir,
        "com.example.ray-alt.plist",
        label="com.example.ray-alt",
        program="/usr/local/bin/freehand-wx",
        argv=["daemon", "run", "--port", "18888"],
        env={"FREEHAND_HOME": str(fh_home), "FREEHAND_ASSISTANT_HOME": str(ah_home)},
    )
    # Symlink, oversized, and corrupt plists are ignored safely.
    target = tmp_path / "target.plist"
    target.write_bytes(custom_plist.read_bytes())
    (plist_dir / "symlink.plist").symlink_to(target)
    (plist_dir / "oversized.plist").write_bytes(b"a" * (128 * 1024 + 64))
    (plist_dir / "corrupt.plist").write_bytes(b"<not-xml")

    # Unloaded custom plist while an unmanaged daemon PID 9999 holds the port.
    monkeypatch.setattr(gw_service, "_is_same_launchd_job", lambda *a, **kw: False)
    info = gw_service.detect_managed_launchd_service(
        daemon_pid=9999,
        label="com.example.ray-alt.plist",
        plist_dirs=[plist_dir],
        runner=lambda cmd, env=None: (113, "", "Could not find service"),
    )
    assert info is not None
    assert info["label"] == "com.example.ray-alt"
    assert info["plist_path"] == str(custom_plist)
    assert info["loaded"] is False
    assert info["launchd_pid"] is None
    assert info["unmanaged_running"] is True

    # Selection prefers PID match over unloaded default plist.
    _write_plist(
        plist_dir,
        "com.freehand.gateway.plist",
        label=gw_service.DEFAULT_LAUNCHD_LABEL,
        argv=["/usr/local/bin/ray", "daemon", "run"],
        env={"FREEHAND_HOME": str(fh_home), "FREEHAND_ASSISTANT_HOME": str(ah_home)},
    )
    def multi_runner(cmd, env=None):
        if cmd[-1].endswith("/com.example.ray-alt"):
            return (
                0,
                _sample_launchctl_print(
                    label="com.example.ray-alt",
                    plist_path=str(custom_plist),
                    pid=9999,
                    fh_home=str(fh_home),
                    ah_home=str(ah_home),
                    multiline_boot=False,
                ),
                "",
            )
        return 113, "", "Could not find service"

    chosen = gw_service.detect_managed_launchd_service(
        daemon_pid=9999,
        plist_dirs=[plist_dir],
        runner=multi_runner,
    )
    assert chosen is not None
    assert chosen["label"] == "com.example.ray-alt"
    assert chosen["loaded"] is True
    assert chosen["unmanaged_running"] is False


def test_is_same_launchd_job_ancestor_chain_and_guards(monkeypatch):
    # Direct self
    assert gw_service._is_same_launchd_job([100], self_pid=100, parent_pid_fn=lambda _: None) is True
    # Parent
    assert gw_service._is_same_launchd_job([200], self_pid=201, parent_pid_fn={201: 200}.get) is True
    # Grandparent
    chain = {303: 302, 302: 301, 301: 1}
    assert gw_service._is_same_launchd_job([301], self_pid=303, parent_pid_fn=chain.get) is True
    # Unrelated PID
    assert gw_service._is_same_launchd_job([999], self_pid=303, parent_pid_fn=chain.get) is False
    # 2-node cycle and self-cycle terminate cleanly
    assert gw_service._is_same_launchd_job([999], self_pid=10, parent_pid_fn={10: 20, 20: 10}.get) is False
    assert gw_service._is_same_launchd_job([999], self_pid=10, parent_pid_fn={10: 10}.get) is False
    # Max depth 32 stops before reaching ancestor at depth 35
    deep = {p: p - 1 for p in range(100, 140)}
    assert gw_service._is_same_launchd_job([100], self_pid=135, parent_pid_fn=deep.get) is False
    # PID 1 is never treated as the launchd job itself
    assert gw_service._is_same_launchd_job([1, None], self_pid=303, parent_pid_fn=chain.get) is False

    # _read_parent_pid handles subprocess exceptions safely.
    def boom(*args, **kwargs):
        raise OSError("ps missing")

    monkeypatch.setattr(subprocess, "run", boom)
    assert gw_service._read_parent_pid(123) is None


def test_restart_launchd_service_detached_and_frozen_cli(tmp_path, monkeypatch):
    captured: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(argv, **kwargs):
        captured.append((list(argv), dict(kwargs)))
        return object()

    monkeypatch.setattr(gw_service.osutil, "popen_detached", fake_popen)
    monkeypatch.setattr(gw_service, "_resolve_launchctl", lambda runner=None: "/bin/launchctl")

    res = gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        plist_path="/tmp/com.freehand.gateway.plist",
        loaded=True,
        unmanaged_running=True,
        detach=True,
        delay_s=0.75,
        wait_idle_s=12.0,
        current_url="http://127.0.0.1:18790/?token=secret-tok",
    )
    assert res["managed_by"] == "launchd"
    assert res["label"] == "com.freehand.gateway"
    assert res["domain"] == "gui/501"
    assert res["detached"] is True
    assert len(captured) == 1
    argv, kwargs = captured[0]
    assert argv[:3] == [sys.executable, "-c", gw_service._LAUNCHD_DETACHED_RESTART_SCRIPT]
    assert "secret-tok" not in " ".join(argv)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True

    # Frozen CLI uses python3 from PATH (or python), raises when missing with wait_idle_s > 0,
    # and falls back to /bin/sh when wait_idle_s == 0.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/ray/ray-bin")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, path=None: "/usr/local/bin/python3" if name == "python3" else None,
    )
    gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        detach=True,
        wait_idle_s=5.0,
    )
    assert captured[-1][0][0] == "/usr/local/bin/python3"

    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, path=None: "/opt/bin/python" if name == "python" else None,
    )
    gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        detach=True,
        wait_idle_s=5.0,
    )
    assert captured[-1][0][0] == "/opt/bin/python"

    monkeypatch.setattr(shutil, "which", lambda name, path=None: "/bin/sh" if name == "sh" else None)
    with pytest.raises(RuntimeError, match="--wait-idle"):
        gw_service.restart_launchd_service(
            "com.freehand.gateway",
            domain="gui/501",
            detach=True,
            wait_idle_s=5.0,
        )

    gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        plist_path="/tmp/com.freehand.gateway.plist",
        loaded=False,
        detach=True,
        delay_s=0.25,
        wait_idle_s=0.0,
    )
    assert captured[-1][0][:2] == ["/bin/sh", "-c"]
    assert "bootstrap gui/501 /tmp/com.freehand.gateway.plist" in captured[-1][0][2]
    assert "kickstart -k gui/501/com.freehand.gateway" in captured[-1][0][2]


def test_detached_restart_helper_script_end_to_end(tmp_path):
    """Verify detached helper waits for /api/ping idle, stops unmanaged daemon, and runs launchctl."""
    busy_states = [True, False]
    events: list[str] = []
    shut_down = False

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            events.append(f"GET {self.path} {self.headers.get('Authorization', '')}")
            if shut_down:
                self.send_response(503)
                self.end_headers()
                return
            busy = busy_states.pop(0) if busy_states else False
            body = json.dumps({"busy": busy, "pid": 1}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            nonlocal shut_down
            events.append(f"POST {self.path} {self.headers.get('Authorization', '')}")
            if self.path == "/api/shutdown":
                shut_down = True
            body = b'{"ok": true}'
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
            json.dumps({"url": f"http://127.0.0.1:{port}/?token=tok-xyz", "token": "tok-xyz"}),
            encoding="utf-8",
        )
        log_path = tmp_path / "launchctl.log"
        fake_ctl = _make_fake_launchctl(tmp_path / "bin", log_path, mode="fail_first_kickstart")
        plist_path = str(tmp_path / "com.freehand.gateway.plist")
        env = {**os.environ, "ALL_PROXY": "socks5h://127.0.0.1:9", "NO_PROXY": ""}

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                gw_service._LAUNCHD_DETACHED_RESTART_SCRIPT,
                str(fh_home),
                "5.0",
                "0.05",
                str(fake_ctl),
                "gui/501",
                "com.freehand.gateway",
                plist_path,
                "0",
                "1",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert events[0] == "GET /api/ping Bearer tok-xyz"
        assert events[1] == "GET /api/ping Bearer tok-xyz"
        assert "POST /api/shutdown Bearer tok-xyz" in events
        logged = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        assert logged == [
            ["bootstrap", "gui/501", plist_path],
            ["kickstart", "-k", "gui/501/com.freehand.gateway"],
            ["bootout", "gui/501/com.freehand.gateway"],
            ["bootstrap", "gui/501", plist_path],
            ["kickstart", "-k", "gui/501/com.freehand.gateway"],
        ]
    finally:
        srv.shutdown()
        srv.server_close()


def test_restart_launchd_service_immediate_self_heal_bootstrap_and_errors(monkeypatch):
    # Unmanaged running daemon stops before kickstart -k and preserves status_fn fields.
    events: list[Any] = []

    def stop_fn():
        events.append("stop")

    def heal_runner(cmd, env=None):
        events.append(cmd)
        return 0, "", ""

    polls = iter([
        {"running": True, "pid": 333, "url": "http://127.0.0.1:18790/?token=new", "custom_field": "kept"},
    ])
    res = gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        plist_path="/tmp/com.freehand.gateway.plist",
        loaded=True,
        unmanaged_running=True,
        detach=False,
        old_pid=333,
        runner=heal_runner,
        stop_fn=stop_fn,
        status_fn=lambda: next(polls),
    )
    assert events == ["stop", ["launchctl", "kickstart", "-k", "gui/501/com.freehand.gateway"]]
    assert res["managed_by"] == "launchd"
    assert res["pid"] == 333
    assert res["custom_field"] == "kept"

    # Unloaded plist runs bootstrap (ignoring exit 37) then kickstart -k.
    unloaded_cmds: list[list[str]] = []

    def unloaded_runner(cmd, env=None):
        unloaded_cmds.append(cmd)
        if cmd[1] == "bootstrap":
            return 37, "", "Operation already in progress"
        return 0, "", ""

    res2 = gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        plist_path="/tmp/com.freehand.gateway.plist",
        loaded=False,
        detach=False,
        old_pid=100,
        runner=unloaded_runner,
        status_fn=lambda: {"running": True, "pid": 200, "url": "http://127.0.0.1:18790"},
    )
    assert unloaded_cmds == [
        ["launchctl", "bootstrap", "gui/501", "/tmp/com.freehand.gateway.plist"],
        ["launchctl", "kickstart", "-k", "gui/501/com.freehand.gateway"],
    ]
    assert res2["pid"] == 200

    # Kickstart failure falls back to bootout + bootstrap + kickstart.
    fb_cmds: list[list[str]] = []
    kick_count = 0

    def fallback_runner(cmd, env=None):
        nonlocal kick_count
        fb_cmds.append(cmd)
        if cmd[1] == "kickstart":
            kick_count += 1
            return (113, "", "Could not find service") if kick_count == 1 else (0, "", "")
        return 0, "", ""

    gw_service.restart_launchd_service(
        "com.freehand.gateway",
        domain="gui/501",
        plist_path="/tmp/com.freehand.gateway.plist",
        loaded=True,
        detach=False,
        runner=fallback_runner,
        status_fn=lambda: {"running": True, "pid": 300, "url": "http://127.0.0.1:18790"},
    )
    assert fb_cmds == [
        ["launchctl", "kickstart", "-k", "gui/501/com.freehand.gateway"],
        ["launchctl", "bootout", "gui/501/com.freehand.gateway"],
        ["launchctl", "bootstrap", "gui/501", "/tmp/com.freehand.gateway.plist"],
        ["launchctl", "kickstart", "-k", "gui/501/com.freehand.gateway"],
    ]

    # Persistent failure raises RuntimeError including command text.
    with pytest.raises(RuntimeError, match="launchctl kickstart -k gui/501/com.freehand.gateway"):
        gw_service.restart_launchd_service(
            "com.freehand.gateway",
            domain="gui/501",
            plist_path="/tmp/com.freehand.gateway.plist",
            loaded=True,
            detach=False,
            runner=lambda cmd, env=None: (1, "", "permission denied"),
        )

    # Timeout raises RuntimeError explaining daemon did not become ready.
    with pytest.raises(RuntimeError, match="did not become ready within 0s"):
        gw_service.restart_launchd_service(
            "com.freehand.gateway",
            domain="gui/501",
            detach=False,
            timeout_s=0.05,
            runner=lambda cmd, env=None: (0, "", ""),
            status_fn=lambda: {"running": False},
        )

    # Missing launchctl raises RuntimeError.
    monkeypatch.setattr(gw_service, "_resolve_launchctl", lambda runner=None: None)
    with pytest.raises(RuntimeError, match="launchctl not found"):
        gw_service.restart_launchd_service("com.freehand.gateway", detach=False)


def test_daemon_restart_dispatches_macos_launchd_and_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(gw_service, "resolve_platform", lambda platform="auto": "macos")
    monkeypatch.setattr(
        daemon,
        "status",
        lambda: {"running": True, "pid": 555, "url": "http://127.0.0.1:18790/?token=t"},
    )
    monkeypatch.setattr(
        gw_service,
        "detect_managed_launchd_service",
        lambda **kwargs: {
            "managed_by": "launchd",
            "label": "com.freehand.gateway",
            "domain": "gui/501",
            "plist_path": "/tmp/com.freehand.gateway.plist",
            "loaded": False,
            "launchd_pid": None,
            "in_same_job": True,
            "unmanaged_running": True,
        },
    )
    captured: dict[str, Any] = {}
    stop_calls: list[bool] = []
    monkeypatch.setattr(daemon, "stop", lambda force=False: (stop_calls.append(force) or {"stopped": True}))

    def fake_restart(label, **kwargs):
        captured["label"] = label
        captured.update(kwargs)
        return {
            "managed_by": "launchd",
            "label": label,
            "domain": kwargs["domain"],
            "detached": kwargs["detach"],
        }

    monkeypatch.setattr(gw_service, "restart_launchd_service", fake_restart)

    res = daemon.restart(tmp_path, service_label="com.freehand.gateway", wait_idle=12.0, delay=0.5)
    assert res["managed_by"] == "launchd"
    assert res["detached"] is True
    assert captured["label"] == "com.freehand.gateway"
    assert captured["domain"] == "gui/501"
    assert captured["plist_path"] == "/tmp/com.freehand.gateway.plist"
    assert captured["loaded"] is False
    assert captured["unmanaged_running"] is True
    assert captured["detach"] is True
    assert captured["delay_s"] == 0.5
    assert captured["wait_idle_s"] == 12.0
    assert captured["old_pid"] == 555
    captured["stop_fn"]()
    assert stop_calls == [True]

    # Conflicting --port / --no-gateway raise actionable RuntimeError.
    with pytest.raises(RuntimeError, match="ray gateway service-config --install"):
        daemon.restart(tmp_path, port=19999)
    with pytest.raises(RuntimeError, match="--no-gateway"):
        daemon.restart(tmp_path, start_gateway=False)

    # Unmanaged fallback calls stop + ensure.
    monkeypatch.setattr(gw_service, "detect_managed_launchd_service", lambda **kwargs: None)
    seq: list[str] = []
    monkeypatch.setattr(daemon, "stop", lambda **kwargs: (seq.append("stop") or {"stopped": True}))
    monkeypatch.setattr(
        daemon,
        "ensure",
        lambda cwd, **kwargs: (seq.append("ensure") or {"url": "http://127.0.0.1:18790/?token=x"}),
    )
    info = daemon.restart(tmp_path, port=18790, start_gateway=True)
    assert seq == ["stop", "ensure"]
    assert info["url"] == "http://127.0.0.1:18790/?token=x"


def test_cli_daemon_and_gateway_restart_launchd_output(monkeypatch, capsys):
    seen: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = [
        {
            "managed_by": "launchd",
            "label": "com.freehand.gateway",
            "domain": "gui/501",
            "detached": True,
        },
        {
            "managed_by": "launchd",
            "label": "com.freehand.gateway",
            "domain": "gui/501",
            "detached": False,
            "pid": 6789,
            "url": "http://127.0.0.1:18790",
        },
        {
            "managed_by": "launchd",
            "label": "com.custom.ray",
            "domain": "gui/501",
            "detached": False,
            "url": "http://127.0.0.1:18791",
        },
        {
            "managed_by": "launchd",
            "label": "com.custom.ray",
            "domain": "gui/501",
            "detached": True,
        },
    ]

    def fake_restart(cwd, **kwargs):
        seen.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr(daemon, "restart", fake_restart)

    assert cli.main(["daemon", "restart"]) == 0
    assert capsys.readouterr().out.strip() == "Scheduled detached launchd restart for com.freehand.gateway."

    assert cli.main(["daemon", "restart"]) == 0
    assert (
        capsys.readouterr().out.strip()
        == "Restarted launchd service com.freehand.gateway (PID 6789) at http://127.0.0.1:18790"
    )

    assert cli.main(["daemon", "restart", "--label", "com.custom.ray"]) == 0
    assert capsys.readouterr().out.strip() == "Restarted launchd service com.custom.ray at http://127.0.0.1:18791"
    assert seen[-1]["service_label"] == "com.custom.ray"

    assert cli.main(["gateway", "restart", "--label", "com.custom.ray", "--wait-idle", "10", "--delay", "0.5",
                     "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "managed_by": "launchd",
        "label": "com.custom.ray",
        "domain": "gui/501",
        "detached": True,
    }
    assert seen[-1]["service_label"] == "com.custom.ray"
    assert seen[-1]["wait_idle"] == 10.0
    assert seen[-1]["delay"] == 0.5
