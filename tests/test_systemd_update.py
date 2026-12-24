"""Unit tests for Linux systemd-safe `ray update` and `uv-receipt.toml` extras preservation."""
from __future__ import annotations

import argparse
import builtins
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freehand import cli
from freehand.gateway import service as gw_service
from freehand.runtime import auth


def _write_cgroup(proc_root: Path, pid: int | str, content: str) -> None:
    d = proc_root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cgroup").write_text(content, encoding="utf-8")


def _show_output(
    *,
    load_state: str = "loaded",
    active_state: str = "active",
    sub_state: str = "running",
    main_pid: int = 1000,
    env: str = "",
    exec_start: str = "",
) -> str:
    extra = f"ExecStart={exec_start}\n" if exec_start else ""
    return (
        f"LoadState={load_state}\n"
        f"ActiveState={active_state}\n"
        f"SubState={sub_state}\n"
        "UnitFileState=enabled\n"
        f"MainPID={main_pid}\n"
        "KillMode=control-group\n"
        "Restart=on-failure\n"
        f"Environment={env}\n"
        f"{extra}"
    )


def _block_tomllib(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
        if name == "tomllib":
            raise ImportError("simulated Python 3.10 without tomllib")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)


def test_detect_active_systemd_services_both_default_units_and_scopes(tmp_path, isolated_home):
    proc_root = tmp_path / "proc"
    asst_home = tmp_path / "ray-fh"
    gw_cg = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/freehand-gateway.service\n"
    _write_cgroup(proc_root, "self", gw_cg)

    env_str = f"FREEHAND_HOME={isolated_home} FREEHAND_ASSISTANT_HOME={asst_home}"

    def fake_runner(cmd, env=None):
        is_user = "--user" in cmd
        unit = cmd[3] if is_user else cmd[2]
        if is_user and unit == "freehand-gateway.service":
            return 0, _show_output(active_state="active", main_pid=101, env=env_str), ""
        if is_user and unit == "freehand-daemon.service":
            return 0, _show_output(active_state="activating", sub_state="auto-restart", main_pid=102, env=env_str), ""
        if (not is_user) and unit == "freehand-gateway.service":
            return 0, _show_output(active_state="active", main_pid=201, env=env_str), ""
        return 0, "LoadState=not-found\n", ""

    found = gw_service.detect_active_systemd_services(
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
        unit_dirs={"user": [], "system": []},
    )
    assert [(s["unit"], s["scope"], s["active_state"], s["in_same_cgroup"]) for s in found] == [
        ("freehand-gateway.service", "user", "active", True),
        ("freehand-daemon.service", "user", "activating", False),
        ("freehand-gateway.service", "system", "active", False),
    ]


def test_detect_active_systemd_services_custom_pid_scan_and_rejections(tmp_path, isolated_home):
    proc_root = tmp_path / "proc"
    asst_home = tmp_path / "ray-fh"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1000.slice/session-1.scope\n")
    _write_cgroup(proc_root, 5555, "0::/user.slice/user-1000.slice/user@1000.service/app.slice/my-ray.service\n")

    user_units = tmp_path / "user-units"
    user_units.mkdir()
    for name, body in (
        ("extra-ray.service", f"[Service]\nEnvironment=FREEHAND_HOME={isolated_home}\n"),
        ("other-home-ray.service", "[Service]\nEnvironment=FREEHAND_HOME=/tmp/other-home\n"),
        ("xray.service", "[Service]\nExecStart=/usr/bin/xray\n"),
        ("inactive-ray.service", f"[Service]\nEnvironment=FREEHAND_HOME={isolated_home}\n"),
        ("freehand-update-123.service", f"[Service]\nEnvironment=FREEHAND_HOME={isolated_home}\n"),
        ("freehand-daemon-restart-456.service", f"[Service]\nEnvironment=FREEHAND_HOME={isolated_home}\n"),
    ):
        (user_units / name).write_text(body, encoding="utf-8")

    env_str = f"FREEHAND_HOME={isolated_home} FREEHAND_ASSISTANT_HOME={asst_home}"
    queried: list[str] = []

    def fake_runner(cmd, env=None):
        is_user = "--user" in cmd
        unit = cmd[3] if is_user else cmd[2]
        queried.append(unit)
        if not is_user:
            return 0, "LoadState=not-found\n", ""
        if unit == "my-ray.service":
            return 0, _show_output(active_state="active", main_pid=5555, env=env_str), ""
        if unit == "extra-ray.service":
            return 0, _show_output(active_state="reloading", main_pid=6666, env=env_str), ""
        if unit == "other-home-ray.service":
            return 0, _show_output(active_state="active", main_pid=7777, env="FREEHAND_HOME=/tmp/other-home"), ""
        if unit == "xray.service":
            return 0, _show_output(active_state="active", main_pid=8888, env="PATH=/usr/bin"), ""
        if unit == "inactive-ray.service":
            return 0, _show_output(active_state="inactive", main_pid=0, env=env_str), ""
        return 0, "LoadState=not-found\n", ""

    found = gw_service.detect_active_systemd_services(
        daemon_pid=5555,
        runner=fake_runner,
        proc_root=proc_root,
        platform="linux",
        unit_dirs={"user": [user_units], "system": []},
    )
    assert [(s["unit"], s["scope"], s["active_state"]) for s in found] == [
        ("my-ray.service", "user", "active"),
        ("extra-ray.service", "user", "reloading"),
    ]
    assert "freehand-update-123.service" not in queried
    assert "freehand-daemon-restart-456.service" not in queried

    # Unrelated parent unit (e.g. sshd.service) must be rejected even if daemon_pid sits in its cgroup.
    _write_cgroup(proc_root, 9999, "0::/system.slice/sshd.service\n")
    found_sshd = gw_service.detect_active_systemd_services(
        daemon_pid=9999,
        runner=lambda cmd, env=None: (
            (0, _show_output(active_state="active", main_pid=100, env="PATH=/usr/bin"), "")
            if "sshd.service" in cmd
            else (0, "LoadState=not-found\n", "")
        ),
        proc_root=proc_root,
        platform="linux",
        unit_dirs={"user": [], "system": []},
    )
    assert found_sshd == []


def test_detect_active_systemd_services_skips_non_linux():
    called = []
    assert gw_service.detect_active_systemd_services(
        runner=lambda cmd, env=None: (called.append(cmd) or (0, "", "")),
        platform="macos",
    ) == []
    assert gw_service.detect_active_systemd_services(
        runner=lambda cmd, env=None: (called.append(cmd) or (0, "", "")),
        platform="windows",
    ) == []
    assert called == []


def test_detect_active_systemd_services_respects_environment_files(tmp_path, isolated_home):
    proc_root = tmp_path / "proc"
    asst_home = tmp_path / "ray-fh"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1000.slice/session-1.scope\n")

    other_env = tmp_path / "other.env"
    other_env.write_text(f'FREEHAND_HOME="{tmp_path / "other-home"}"\n', encoding="utf-8")
    match_env = tmp_path / "match.env"
    match_env.write_text(
        f"export FREEHAND_HOME={isolated_home}\n"
        f"FREEHAND_ASSISTANT_HOME={asst_home}\n",
        encoding="utf-8",
    )
    missing_env = tmp_path / "missing.env"
    oversized_env = tmp_path / "oversized.env"
    oversized_env.write_text("X=" + ("a" * (65 * 1024)), encoding="utf-8")

    # 1. Default unit whose EnvironmentFiles overrides matching Environment= to another home must be rejected.
    #    Multiple EnvironmentFiles= lines must ALL be parsed (second missing optional file must not mask first).
    show_override = (
        _show_output(active_state="active", main_pid=301, env=f"FREEHAND_HOME={isolated_home}")
        + f"EnvironmentFiles={other_env} (ignore_errors=no)\n"
        + f"EnvironmentFiles={missing_env} (ignore_errors=yes)\n"
    )
    assert gw_service.detect_active_systemd_services(
        runner=lambda cmd, env=None: (
            (0, show_override, "")
            if ("--user" in cmd and cmd[3] == "freehand-gateway.service")
            else (0, "LoadState=not-found\n", "")
        ),
        proc_root=proc_root,
        platform="linux",
        unit_dirs={"user": [], "system": []},
    ) == []

    # 2. Missing required (ignore_errors=no) or oversized EnvironmentFiles must fail closed.
    for bad_line in (
        f"EnvironmentFiles={missing_env} (ignore_errors=no)\n",
        f"EnvironmentFiles={oversized_env} (ignore_errors=no)\n",
        "EnvironmentFiles=/etc/ray-%u.env (ignore_errors=no)\n",
    ):
        bad_show = _show_output(active_state="active", main_pid=302, env="") + bad_line
        assert gw_service.detect_active_systemd_services(
            runner=lambda cmd, env=None, s=bad_show: (
                (0, s, "")
                if ("--user" in cmd and cmd[3] == "freehand-gateway.service")
                else (0, "LoadState=not-found\n", "")
            ),
            proc_root=proc_root,
            platform="linux",
            unit_dirs={"user": [], "system": []},
        ) == []
        with pytest.raises(RuntimeError, match="Refusing direct in-place update"):
            gw_service.detect_active_systemd_services(
                runner=lambda cmd, env=None, s=bad_show: (
                    (0, s, "")
                    if ("--user" in cmd and cmd[3] == "freehand-gateway.service")
                    else (0, "LoadState=not-found\n", "")
                ),
                proc_root=proc_root,
                platform="linux",
                unit_dirs={"user": [], "system": []},
                raise_on_indeterminate=True,
            )

    # 3. Matching EnvironmentFiles (+ optional missing file) must be accepted.
    show_match = (
        _show_output(active_state="active", main_pid=303, env="")
        + f"EnvironmentFiles={missing_env} (ignore_errors=yes)\n"
        + f"EnvironmentFiles={match_env} (ignore_errors=no)\n"
    )
    found = gw_service.detect_active_systemd_services(
        runner=lambda cmd, env=None: (
            (0, show_match, "")
            if ("--user" in cmd and cmd[3] == "freehand-gateway.service")
            else (0, "LoadState=not-found\n", "")
        ),
        proc_root=proc_root,
        platform="linux",
        unit_dirs={"user": [], "system": []},
    )
    assert [(s["unit"], s["scope"]) for s in found] == [("freehand-gateway.service", "user")]


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.parametrize(
    ("receipt_text", "expected"),
    [
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], directory = "/home/u/ray" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[all]"],
        ),
        (
            '[tool]\nrequirements = [\n'
            '  # trailing slash and multiple extras\n'
            '  { name = "freehand-ai", extras = ["feishu", "channels"], directory = "/home/u/ray/" },\n'
            ']\n',
            ["uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[feishu,channels]"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", directory = "/home/u/ray" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall", "/home/u/ray"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], editable = "/home/u/ray/" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall", "--editable", "/home/u/ray[all]"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", directory = "/home/u/ray", editable = true }]\n',
            ["uv", "tool", "install", "--force", "--reinstall", "--editable", "/home/u/ray"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], '
            'git = "https://github.com/22-ai-00/ray.git" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall",
             "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], '
            'git = "git+https://github.com/22-ai-00/ray.git" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall",
             "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], '
            'git = "git+git+https://github.com/22-ai-00/ray.git" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall",
             "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["feishu"], '
            'url = "git+https://github.com/22-ai-00/ray.git#main" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall",
             "freehand-ai[feishu] @ git+https://github.com/22-ai-00/ray.git#main"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", git = "https://github.com/22-ai-00/ray.git" }]\n',
            ["uv", "tool", "install", "--force", "--reinstall", "git+https://github.com/22-ai-00/ray.git"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"] }]\n',
            ["uv", "tool", "upgrade", "freehand-ai"],
        ),
        (
            '[tool]\nrequirements = [{ name = "freehand-ai" }]\n',
            ["uv", "tool", "upgrade", "freehand-ai"],
        ),
        (
            '[[tool.requirements]]\nname = "freehand_ai"\nextras = ["all"]\ndirectory = \'/opt/my#ray\'\n',
            ["uv", "tool", "install", "--force", "--reinstall", "/opt/my#ray[all]"],
        ),
        (
            "[tool\nmalformed = [{\n",
            ["uv", "tool", "upgrade", "freehand-ai"],
        ),
        (
            "",
            ["uv", "tool", "upgrade", "freehand-ai"],
        ),
    ],
)
def test_update_command_parses_uv_receipt_and_preserves_extras(
    tmp_path,
    monkeypatch,
    use_fallback,
    receipt_text,
    expected,
):
    if use_fallback:
        _block_tomllib(monkeypatch)
    pkg = tmp_path / "lib" / "python3.12" / "site-packages" / "freehand" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    (tmp_path / "uv-receipt.toml").write_text(receipt_text, encoding="utf-8")
    assert cli.update_command(tmp_path, pkg) == expected


def test_update_command_pipx_pip_and_source_checkout(tmp_path):
    import freehand

    pkg = tmp_path / "lib" / "python3.12" / "site-packages" / "freehand" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    assert cli.update_command(tmp_path, pkg) == [
        sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", cli.SOURCE,
    ]
    (tmp_path / "pipx_metadata.json").write_text("{}", encoding="utf-8")
    assert cli.update_command(tmp_path, pkg) == ["pipx", "upgrade", "freehand-ai"]
    assert cli.update_command(tmp_path, Path(freehand.__file__)) is None


def test_run_systemd_safe_update_same_cgroup_detached_and_env(tmp_path, monkeypatch, isolated_home):
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    fake_uv = local_bin / "uv"
    fake_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    venv_prefix = tmp_path / "tool-venv"
    venv_bin = venv_prefix / "bin"
    venv_bin.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(venv_prefix))
    monkeypatch.setattr(sys, "executable", str(venv_bin / "python"))

    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "Running as unit: freehand-update.service\n", ""

    env = {
        "HOME": str(fake_home),
        "PATH": f"{venv_bin}:{local_bin}:/usr/bin:/bin",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "FREEHAND_HOME": str(isolated_home),
        "FREEHAND_ASSISTANT_HOME": str(tmp_path / "ray-fh"),
        "UV_TOOL_DIR": "/opt/custom-uv/tools",
        "UV_TOOL_BIN_DIR": "/opt/custom-uv/bin",
        "PIPX_HOME": "/opt/custom-pipx",
        "PIPX_BIN_DIR": "/opt/custom-pipx/bin",
        "XDG_DATA_HOME": "/opt/custom-xdg/share",
        "UV_INDEX_URL": "https://user:pass@private.invalid/simple",
        "UV_FIND_LINKS": "https://user:pass@wheels.invalid/simple",
        "OPENAI_API_KEY": "sk-secret-should-not-leak",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
    }
    res = gw_service.run_systemd_safe_update(
        [
            {"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": True},
            {"unit": "freehand-daemon.service", "scope": "user", "in_same_cgroup": False},
        ],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        runner=fake_runner,
        env=env,
    )
    assert res["detached"] is True
    assert res["waited"] is False
    assert res["delay_s"] == 3.0
    assert res["units"] == ["freehand-gateway.service", "freehand-daemon.service"]
    assert res["transient_unit"].startswith("freehand-update-")
    assert res["transient_unit"].endswith(".service")
    assert "journalctl --user -u " in res["journal_cmd"]

    cmd = cmds[0]
    assert cmd[:3] == ["systemd-run", "--user", "--collect"]
    assert "--wait" not in cmd
    setenvs = [arg for arg in cmd if arg.startswith("--setenv=")]
    joined_env = "\n".join(setenvs)
    assert "FREEHAND_HOME=" in joined_env
    assert "FREEHAND_ASSISTANT_HOME=" in joined_env
    assert "UV_TOOL_DIR=/opt/custom-uv/tools" in joined_env
    assert "UV_TOOL_BIN_DIR=/opt/custom-uv/bin" in joined_env
    assert "PIPX_HOME=/opt/custom-pipx" in joined_env
    assert "PIPX_BIN_DIR=/opt/custom-pipx/bin" in joined_env
    assert "XDG_DATA_HOME=/opt/custom-xdg/share" in joined_env
    assert "UV_INDEX_URL" not in joined_env
    assert "UV_FIND_LINKS" not in joined_env
    assert "XDG_RUNTIME_DIR=/run/user/1000" in joined_env
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus" in joined_env
    assert "OPENAI_API_KEY" not in joined_env
    assert "HTTPS_PROXY" not in joined_env
    path_arg = next(arg for arg in setenvs if arg.startswith("--setenv=PATH="))
    assert str(venv_bin) not in path_arg
    assert str(local_bin) not in path_arg  # tmp_path is filtered as ephemeral by build_service_path

    # Non-ephemeral installer bin dir is preserved in PATH while tool venv bin dir is stripped.
    non_eph_env = gw_service._build_systemd_update_env(
        "user",
        {**env, "PATH": f"{venv_bin}:/opt/fake-user/.local/bin:/usr/bin:/bin"},
        "/opt/fake-user/.local/bin/uv",
    )
    assert "/opt/fake-user/.local/bin" in non_eph_env["PATH"].split(os.pathsep)
    assert str(venv_bin) not in non_eph_env["PATH"].split(os.pathsep)

    sep = cmd.index("--")
    assert cmd[sep + 1:sep + 3] == ["/bin/sh", "-c"]
    script = cmd[sep + 3]
    assert str(fake_uv) in script
    assert str(venv_bin / "python") not in script
    assert script.startswith("sleep 3.000\n")
    assert script.index(" stop ") < script.index(str(fake_uv)) < script.index(" start ") < script.index("is-active")

    # Explicit delay=0.0 overrides default 3.0s delay inside same cgroup.
    res_zero = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": True}],
        ["uv", "tool", "upgrade", "freehand-ai"],
        delay_s=0.0,
        runner=fake_runner,
        env=env,
    )
    assert res_zero["delay_s"] == 0.0
    sep2 = cmds[-1].index("--")
    assert not cmds[-1][sep2 + 3].startswith("sleep ")


def test_run_systemd_safe_update_outside_cgroup_and_system_scope(tmp_path):
    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "ok", ""

    res_user = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "upgrade", "freehand-ai"],
        runner=fake_runner,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": "/run/user/1000"},
    )
    assert res_user["waited"] is True
    assert res_user["detached"] is False
    assert res_user["delay_s"] == 0.0
    assert "--wait" in cmds[0]

    res_no_wait = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "upgrade", "freehand-ai"],
        wait=False,
        runner=fake_runner,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert res_no_wait["detached"] is True
    assert "--wait" not in cmds[1]

    res_sys = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "system", "in_same_cgroup": False}],
        ["pipx", "upgrade", "freehand-ai"],
        runner=fake_runner,
        env={
            "HOME": "/root",
            "PATH": "/usr/bin:/bin",
            "XDG_RUNTIME_DIR": "/run/user/0",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/0/bus",
        },
    )
    assert "--user" not in cmds[2]
    assert "--wait" in cmds[2]
    assert not any(arg.startswith("--setenv=XDG_RUNTIME_DIR=") for arg in cmds[2])
    assert not any(arg.startswith("--setenv=DBUS_SESSION_BUS_ADDRESS=") for arg in cmds[2])
    assert res_sys["journal_cmd"].startswith("journalctl -u ")
    assert res_sys["upgrade_user"] == ""

    # System-scope service configured with a non-root User= drops privileges for the upgrade command only.
    res_sys_user = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "system", "user": "alice", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/home/alice/ray[all]"],
        runner=fake_runner,
        env={"HOME": "/root", "PATH": "/usr/bin:/bin"},
    )
    assert res_sys_user["upgrade_user"] == "alice"
    sep_sys = cmds[3].index("--")
    script_sys = cmds[3][sep_sys + 3]
    assert 'if [ "$(id -u)" -eq 0 ]; then' in script_sys
    assert "runuser -p -u alice -- " in script_sys or "setpriv --reuid=" in script_sys
    assert script_sys.index(" stop ") < script_sys.index("uv tool install") < script_sys.index(" start ")

    # Conflicting non-root service users in system scope must refuse rather than guess.
    with pytest.raises(RuntimeError, match="different users"):
        gw_service.run_systemd_safe_update(
            [
                {"unit": "freehand-gateway.service", "scope": "system", "user": "alice", "in_same_cgroup": False},
                {"unit": "freehand-daemon.service", "scope": "system", "user": "bob", "in_same_cgroup": False},
            ],
            ["uv", "tool", "upgrade", "freehand-ai"],
            runner=fake_runner,
        )

    # Explicit non-root User= resolved via pwd uses setpriv + service user's HOME.
    if os.name != "nt":
        import pwd
        import types

        mp = pytest.MonkeyPatch()
        try:
            mp.setattr(
                pwd,
                "getpwnam",
                lambda name: types.SimpleNamespace(pw_name=name, pw_uid=1001, pw_gid=1002, pw_dir="/home/alice"),
            )
            res_sys_pwd = gw_service.run_systemd_safe_update(
                [{"unit": "freehand-gateway.service", "scope": "system", "user": "alice", "in_same_cgroup": False}],
                ["uv", "tool", "install", "--force", "--reinstall", "/home/alice/ray[all]"],
                runner=fake_runner,
                env={"HOME": "/root", "PATH": "/usr/bin:/bin"},
            )
            assert res_sys_pwd["upgrade_user"] == "alice"
            assert "--setenv=HOME=/home/alice" in cmds[-1]
            sep_pwd = cmds[-1].index("--")
            script_pwd = cmds[-1][sep_pwd + 3]
            assert "setpriv --reuid=1001 --regid=1002 --init-groups -- " in script_pwd
        finally:
            mp.undo()

        # Root-owned install prefix stays root even if the runtime unit sets User=alice.
        mp_root = pytest.MonkeyPatch()
        try:
            root_prefix = tmp_path / "sys-prefix"
            root_prefix.mkdir()
            mp_root.setattr(
                gw_service.os,
                "stat",
                lambda path, real_stat=os.stat: (
                    types.SimpleNamespace(st_uid=0)
                    if Path(path) == root_prefix.resolve()
                    else real_stat(path)
                ),
            )
            assert gw_service._resolve_system_upgrade_user(
                [{"unit": "freehand-gateway.service", "scope": "system", "user": "alice"}],
                runner=None,
                install_prefix=root_prefix,
            ) is None
        finally:
            mp_root.undo()

        # Non-root install prefix uses its owner UID rather than a different User=.
        mp_owner = pytest.MonkeyPatch()
        try:
            bob_prefix = tmp_path / "bob-prefix"
            bob_prefix.mkdir()
            mp_owner.setattr(
                gw_service.os,
                "stat",
                lambda path, real_stat=os.stat: (
                    types.SimpleNamespace(st_uid=1002)
                    if Path(path) == bob_prefix.resolve()
                    else real_stat(path)
                ),
            )
            mp_owner.setattr(
                pwd,
                "getpwuid",
                lambda uid: types.SimpleNamespace(pw_name="bob", pw_uid=uid, pw_gid=1002, pw_dir="/home/bob"),
            )
            assert gw_service._resolve_system_upgrade_user(
                [{"unit": "freehand-gateway.service", "scope": "system", "user": "alice"}],
                runner=None,
                install_prefix=bob_prefix,
            ) == ("bob", 1002, 1002, "/home/bob")
        finally:
            mp_owner.undo()

        # pip --user install: root-owned sys.prefix, user-owned freehand.__file__ must select the package owner.
        mp_user_site = pytest.MonkeyPatch()
        try:
            import freehand

            sys_prefix = tmp_path / "usr-root"
            user_site_pkg = tmp_path / "alice-user-site" / "freehand"
            sys_prefix.mkdir()
            user_site_pkg.mkdir(parents=True)
            mp_user_site.setattr(sys, "prefix", str(sys_prefix))
            mp_user_site.setattr(freehand, "__file__", str(user_site_pkg / "__init__.py"))
            mp_user_site.setattr(
                gw_service.os,
                "stat",
                lambda path, real_stat=os.stat: (
                    types.SimpleNamespace(st_uid=0)
                    if Path(path) == sys_prefix.resolve()
                    else types.SimpleNamespace(st_uid=1001)
                    if Path(path) == user_site_pkg.resolve()
                    else real_stat(path)
                ),
            )
            mp_user_site.setattr(
                pwd,
                "getpwuid",
                lambda uid: types.SimpleNamespace(pw_name="alice", pw_uid=uid, pw_gid=1001, pw_dir="/home/alice"),
            )
            assert gw_service._resolve_system_upgrade_user(
                [{"unit": "freehand-gateway.service", "scope": "system", "user": "alice"}],
                runner=None,
            ) == ("alice", 1001, 1001, "/home/alice")
        finally:
            mp_user_site.undo()

    # Missing both setpriv and runuser fails closed before stopping services.
    mp2 = pytest.MonkeyPatch()
    try:
        mp2.setattr(
            gw_service,
            "_resolve_linux_binary",
            lambda name, env, runner=None: (
                f"/usr/bin/{name}" if name in ("systemctl", "systemd-run") else None
            ),
        )
        mp2.setattr(gw_service.shutil, "which", lambda name, path=None: None)
        real_is_file = Path.is_file
        mp2.setattr(
            Path,
            "is_file",
            lambda self: False if self.name == "runuser" else real_is_file(self),
        )
        with pytest.raises(RuntimeError, match="refusing to run the upgrade as root"):
            gw_service._resolve_privdrop_prefix("alice", 1001, 1001, {"PATH": "/nonexistent"}, runner=None)
    finally:
        mp2.undo()


def test_run_systemd_safe_update_guards_mixed_scopes_and_missing_binaries(monkeypatch):
    with pytest.raises(RuntimeError, match="multiple systemd scopes") as exc_info:
        gw_service.run_systemd_safe_update(
            [
                {"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": True},
                {"unit": "freehand-daemon.service", "scope": "system", "in_same_cgroup": False},
            ],
            ["uv", "tool", "upgrade", "freehand-ai"],
            runner=lambda cmd, env=None: (_ for _ in ()).throw(AssertionError("must not execute")),
        )
    msg = str(exc_info.value)
    assert "freehand-gateway.service" in msg and "freehand-daemon.service" in msg
    assert "systemctl --user stop" in msg and "systemctl stop" in msg

    monkeypatch.setattr(
        gw_service,
        "_resolve_linux_binary",
        lambda name, env, runner=None: "/usr/bin/systemctl" if name == "systemctl" else None,
    )
    with pytest.raises(RuntimeError, match="KillMode=control-group"):
        gw_service.run_systemd_safe_update(
            [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": True}],
            ["uv", "tool", "upgrade", "freehand-ai"],
        )

    monkeypatch.setattr(
        gw_service,
        "_resolve_linux_binary",
        lambda name, env, runner=None: f"/usr/bin/{name}",
    )
    monkeypatch.setattr(gw_service, "_resolve_installer_binary", lambda name, env, runner=None: None)
    with pytest.raises(RuntimeError, match="Refusing to stop active services"):
        gw_service.run_systemd_safe_update(
            [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
            ["definitely-missing-uv", "tool", "upgrade", "freehand-ai"],
        )


@pytest.mark.skipif(os.name == "nt", reason="POSIX /bin/sh atomic script test")
def test_systemd_update_script_atomic_order_and_failure_recovery(tmp_path):
    log_file = tmp_path / "events.log"
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    fake_ctl = tmp_path / "systemctl"
    fake_ctl.write_text(
        "#!/bin/sh\n"
        f'LOG="{log_file}"\n'
        f'STATE="{state_dir}"\n'
        'if [ "$1" = "--user" ]; then shift; fi\n'
        'action="$1"; shift\n'
        'echo "ctl:$action:$*" >> "$LOG"\n'
        'if [ "$action" = "stop" ] && [ -f "$STATE/fail_stop" ]; then exit 5; fi\n'
        'if [ "$action" = "start" ] && [ -f "$STATE/fail_start" ]; then exit 6; fi\n'
        'if [ "$action" = "is-active" ]; then\n'
        '  if [ -f "$STATE/never_active" ]; then exit 3; fi\n'
        '  unit="$2"\n'
        '  cnt_file="$STATE/cnt_$unit"\n'
        '  cnt=0\n'
        '  [ -f "$cnt_file" ] && cnt=$(cat "$cnt_file")\n'
        '  cnt=$((cnt + 1))\n'
        '  echo "$cnt" > "$cnt_file"\n'
        '  if [ "$cnt" -lt 2 ]; then exit 3; fi\n'
        '  exit 0\n'
        'fi\n'
        'exit 0\n',
        encoding="utf-8",
    )
    fake_ctl.chmod(0o755)

    fake_uv = tmp_path / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f'echo "uv:$*" >> "{log_file}"\n'
        f'if [ -f "{state_dir}/fail_uv" ]; then exit 42; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    units = ["freehand-gateway.service", "freehand-daemon.service"]
    script = gw_service._build_systemd_update_script(
        ctl=str(fake_ctl),
        scope="user",
        units=units,
        upgrade_cmd=[str(fake_uv), "tool", "install", "--force", "--reinstall", "/repo[all]"],
        delay_s=0.0,
        health_timeout_s=2,
    )

    # 1. Success path: stop -> uv -> start -> is-active (passes on retry #2) -> exit 0
    proc_ok = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=15, check=False)
    assert proc_ok.returncode == 0, proc_ok.stderr
    lines_ok = log_file.read_text(encoding="utf-8").splitlines()
    assert lines_ok[0] == "ctl:stop:freehand-gateway.service freehand-daemon.service"
    assert lines_ok[1] == "uv:tool install --force --reinstall /repo[all]"
    assert lines_ok[2] == "ctl:start:freehand-gateway.service freehand-daemon.service"
    assert any(line.startswith("ctl:is-active:--quiet freehand-gateway.service") for line in lines_ok[3:])
    assert any(line.startswith("ctl:is-active:--quiet freehand-daemon.service") for line in lines_ok[3:])

    # 2. Upgrade failure: start MUST still run; exit code preserves upgrade failure (42)
    log_file.unlink()
    for p in state_dir.iterdir():
        p.unlink()
    (state_dir / "fail_uv").write_text("1", encoding="utf-8")
    proc_fail_uv = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=15, check=False)
    assert proc_fail_uv.returncode == 42
    lines_fail = log_file.read_text(encoding="utf-8").splitlines()
    assert lines_fail[0] == "ctl:stop:freehand-gateway.service freehand-daemon.service"
    assert lines_fail[1].startswith("uv:")
    assert lines_fail[2] == "ctl:start:freehand-gateway.service freehand-daemon.service"

    # 3. Health check timeout: unit never becomes active -> exit 1
    log_file.unlink()
    for p in state_dir.iterdir():
        p.unlink()
    (state_dir / "never_active").write_text("1", encoding="utf-8")
    proc_timeout = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=15, check=False)
    assert proc_timeout.returncode == 1

    # 4. Stop failure: uv skipped, start MUST still run to recover -> exit 5
    log_file.unlink()
    for p in state_dir.iterdir():
        p.unlink()
    (state_dir / "fail_stop").write_text("1", encoding="utf-8")
    proc_fail_stop = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, timeout=15, check=False)
    assert proc_fail_stop.returncode == 5
    lines_stop = log_file.read_text(encoding="utf-8").splitlines()
    assert lines_stop[0].startswith("ctl:stop:")
    assert not any(line.startswith("uv:") for line in lines_stop)
    assert lines_stop[1] == "ctl:start:freehand-gateway.service freehand-daemon.service"


def test_cli_update_systemd_flags_and_dispatch(tmp_path, monkeypatch, capsys):
    import freehand

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["update", "--help"])
    assert exc_info.value.code == 0
    help_out = capsys.readouterr().out
    assert "--delay" in help_out and "--no-wait" in help_out

    assert cli.cmd_update(argparse.Namespace(delay=-1.0, no_wait=False)) == 2
    assert "Invalid --delay" in capsys.readouterr().err
    assert cli.cmd_update(argparse.Namespace(delay=float("nan"), no_wait=False)) == 2
    capsys.readouterr()

    root = tmp_path / "tool"
    pkg = root / "lib" / "python3.12" / "site-packages" / "freehand" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    (root / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], directory = "/repo" }]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(freehand, "__file__", str(pkg))
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        gw_service,
        "detect_active_systemd_services",
        lambda **kwargs: [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": True}],
    )
    seen: list[dict] = []

    def fake_safe_update(services, cmd, **kwargs):
        seen.append({"services": services, "cmd": cmd, **kwargs})
        return {
            "managed_by": "systemd",
            "scope": "user",
            "units": ["freehand-gateway.service"],
            "in_same_cgroup": True,
            "detached": True,
            "waited": False,
            "scheduled": True,
            "transient_unit": "freehand-update-xyz.service",
            "delay_s": 3.0 if kwargs["delay_s"] is None else kwargs["delay_s"],
            "upgrade_cmd": cmd,
            "returncode": 0,
            "stdout": "",
            "stderr": "",
            "journal_cmd": "journalctl --user -u freehand-update-xyz.service",
        }

    monkeypatch.setattr(gw_service, "run_systemd_safe_update", fake_safe_update)
    assert cli.main(["update"]) == 0
    out = capsys.readouterr().out
    assert "freehand-update-xyz.service" in out
    assert "delay:   3.0s" in out
    assert "freehand-gateway.service" in out
    assert "journalctl --user -u freehand-update-xyz.service" in out
    assert seen[-1]["cmd"] == ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"]

    # Indeterminate active unit (e.g. unreadable EnvironmentFile) must refuse direct update.
    def raise_indeterminate(**kwargs):
        assert kwargs.get("raise_on_indeterminate") is True
        raise RuntimeError("Cannot verify home ownership for active systemd unit freehand-gateway.service")

    monkeypatch.setattr(gw_service, "detect_active_systemd_services", raise_indeterminate)
    monkeypatch.setattr(
        cli.subprocess,
        "call",
        lambda cmd: (_ for _ in ()).throw(AssertionError("must not fall through to direct update")),
    )
    assert cli.main(["update"]) == 1
    assert "Cannot verify home ownership" in capsys.readouterr().err

    # Linux with NO active systemd services falls back to direct subprocess.call.
    monkeypatch.setattr(gw_service, "detect_active_systemd_services", lambda **kwargs: [])
    called: list[list[str]] = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd: (called.append(cmd) or 0))
    assert cli.main(["update"]) == 0
    assert called == [["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"]]
    capsys.readouterr()

    # Windows quotes arguments containing spaces (e.g. git spec with extras) while preserving cmd_update(None).
    from importlib import metadata

    (root / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["all"], '
        'git = "https://github.com/22-ai-00/ray.git" }]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(metadata, "distribution", lambda name: SimpleNamespace(read_text=lambda path: None))
    assert cli.cmd_update(None) == 0
    win_out = capsys.readouterr().out
    assert "'freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git'" in win_out
    assert auth.home() is not None


def test_update_command_self_heals_extras_from_channels_json(tmp_path, monkeypatch):
    import json

    pkg = tmp_path / "tool" / "lib" / "python3.12" / "site-packages" / "freehand" / "__init__.py"
    pkg.parent.mkdir(parents=True)
    receipt = tmp_path / "tool" / "uv-receipt.toml"
    asst_home = tmp_path / "missing-ray-fh"
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", str(asst_home))

    # Missing channels.json must leave extras empty and MUST NOT create assistant home dir on disk.
    receipt.write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", directory = "/home/u/ray" }]\n',
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray",
    ]
    assert not asst_home.exists()

    ch_path = asst_home / "channels.json"
    asst_home.mkdir()

    # Disabled feishu / local-only / corrupt JSON must leave extras empty.
    for raw_body in (
        json.dumps({"adapters": {"feishu": {"enabled": False, "app_id": "a", "app_secret": "b"}}}),
        json.dumps({"adapters": {"local": {"enabled": True}}}),
        "{corrupt json",
    ):
        ch_path.write_text(raw_body, encoding="utf-8")
        assert cli.update_command(tmp_path / "tool", pkg) == [
            "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray",
        ]

    # Enabled feishu heals missing extras back to [all] for directory, editable, and git URL receipts.
    ch_path.write_text(
        json.dumps({"adapters": {"feishu": {"enabled": True, "app_id": "cli_a", "app_secret": "sec_a"}}}),
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[all]",
    ]

    receipt.write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", editable = "/home/u/ray" }]\n',
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall", "--editable", "/home/u/ray[all]",
    ]

    receipt.write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", git = "https://github.com/22-ai-00/ray.git" }]\n',
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall",
        "freehand-ai[all] @ git+https://github.com/22-ai-00/ray.git",
    ]

    # Non-channel extra with enabled feishu appends "all"; other external adapters (discord, wecom) also heal.
    receipt.write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", extras = ["vertex"], directory = "/home/u/ray" }]\n',
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[vertex,all]",
    ]

    receipt.write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", directory = "/home/u/ray" }]\n',
        encoding="utf-8",
    )
    ch_path.write_text(
        json.dumps({"adapters": {"discord": {"enabled": True}, "wecom": {"enabled": True}}}),
        encoding="utf-8",
    )
    assert cli.update_command(tmp_path / "tool", pkg) == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[all]",
    ]

    # Enabled feishu without explicit "enabled" key but with resolved credentials also heals.
    ch_path.write_text(
        json.dumps({"adapters": {"feishu": {"app_id": "cli_x", "app_secret": "sec_x"}}}),
        encoding="utf-8",
    )
    assert gw_service.enabled_external_channels(ch_path) == ["feishu"]
    assert cli.update_command(tmp_path / "tool", pkg, channels_path=ch_path) == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[all]",
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX /bin/sh channel health check test")
def test_systemd_update_post_restart_channel_health_verification(tmp_path):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    fake_tok = "fake_loopback_tok_never_print_9f3c"
    fh_home = tmp_path / "fh-home"
    fh_home.mkdir()
    asst_home = tmp_path / "ray-fh"
    asst_home.mkdir()
    ch_path = asst_home / "channels.json"
    ch_path.write_text(json.dumps({"adapters": {"feishu": {"enabled": True}}}), encoding="utf-8")

    # Helper to run a local loopback status server with scripted adapter states.
    def _run_status_server(responses: list[dict], check_auth: bool = True):
        state = {"idx": 0, "seen_auth": []}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                state["seen_auth"].append(self.headers.get("Authorization", ""))
                if self.path != "/api/gateway/status":
                    self.send_response(404)
                    self.end_headers()
                    return
                if check_auth and self.headers.get("Authorization") != f"Bearer {fake_tok}":
                    self.send_response(401)
                    self.end_headers()
                    return
                idx = min(state["idx"], len(responses) - 1)
                state["idx"] += 1
                body = json.dumps(responses[idx]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}", state

    # Fake systemctl/uv so we exercise the exact /bin/sh update script end-to-end.
    fake_ctl = tmp_path / "systemctl"
    fake_ctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_ctl.chmod(0o755)
    fake_uv = tmp_path / "uv"
    fake_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_uv.chmod(0o755)

    sys_py = gw_service._resolve_system_python({"PATH": "/usr/bin:/bin"}, runner=None) or sys.executable

    # 1. feishu transitioning connecting -> connected passes and never leaks token.
    srv_ok, url_ok, st_ok = _run_status_server([
        {"enabled": True, "adapters": [{"platform": "local", "state": "connected"},
                                       {"platform": "feishu", "state": "connecting"}]},
        {"enabled": True, "adapters": [{"platform": "local", "state": "connected"},
                                       {"platform": "feishu", "state": "connected"}]},
    ])
    try:
        (fh_home / "web.json").write_text(
            json.dumps({"url": f"{url_ok}/?token={fake_tok}", "token": fake_tok}),
            encoding="utf-8",
        )
        check_cmd = gw_service._build_channel_health_cmd(sys_py, fh_home, ["feishu"], timeout_s=5)
        script_ok = gw_service._build_systemd_update_script(
            ctl=str(fake_ctl),
            scope="user",
            units=["freehand-gateway.service"],
            upgrade_cmd=[str(fake_uv), "tool", "install", "/repo[all]"],
            delay_s=0.0,
            health_timeout_s=2,
            channel_check_cmd=check_cmd,
        )
        proc = subprocess.run(["/bin/sh", "-c", script_ok], capture_output=True, text=True, timeout=15, check=False)
        assert proc.returncode == 0, proc.stderr
        assert "Verified channels connected: feishu" in proc.stdout
        assert fake_tok not in proc.stdout and fake_tok not in proc.stderr
        assert f"Bearer {fake_tok}" in st_ok["seen_auth"]
    finally:
        srv_ok.shutdown()
        srv_ok.server_close()

    # 2. feishu entering error state fails non-zero, reports redacted error, and never leaks token.
    srv_err, url_err, _st_err = _run_status_server([
        {"enabled": True, "adapters": [
            {"platform": "local", "state": "connected"},
            {"platform": "feishu", "state": "error",
             "error": f"Feishu adapter requires lark-channel-sdk token={fake_tok}"},
        ]},
    ])
    try:
        (fh_home / "web.json").write_text(
            json.dumps({"url": url_err, "token": fake_tok}),
            encoding="utf-8",
        )
        check_cmd_err = gw_service._build_channel_health_cmd(sys_py, fh_home, ["feishu"], timeout_s=5)
        script_err = gw_service._build_systemd_update_script(
            ctl=str(fake_ctl),
            scope="user",
            units=["freehand-gateway.service"],
            upgrade_cmd=[str(fake_uv), "tool", "install", "/repo[all]"],
            delay_s=0.0,
            health_timeout_s=2,
            channel_check_cmd=check_cmd_err,
        )
        proc_err = subprocess.run(
            ["/bin/sh", "-c", script_err],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc_err.returncode == 1
        assert "feishu=error" in proc_err.stderr and "lark-channel-sdk" in proc_err.stderr
        assert fake_tok not in proc_err.stdout and fake_tok not in proc_err.stderr
    finally:
        srv_err.shutdown()
        srv_err.server_close()

    # 3. Non-loopback URL in web.json is rejected without sending the bearer token.
    (fh_home / "web.json").write_text(
        json.dumps({"url": "https://evil.example.invalid", "token": fake_tok}),
        encoding="utf-8",
    )
    check_cmd_nl = gw_service._build_channel_health_cmd(sys_py, fh_home, ["feishu"], timeout_s=2)
    proc_nl = subprocess.run(check_cmd_nl, capture_output=True, text=True, timeout=10, check=False)
    assert proc_nl.returncode == 1
    assert "non-loopback" in proc_nl.stderr
    assert fake_tok not in proc_nl.stderr and fake_tok not in proc_nl.stdout

    # 4. run_systemd_safe_update emits system python3 (not venv python) for gateway + enabled feishu,
    #    and skips channel check for daemon-only or when no external channels are enabled.
    cmds: list[list[str]] = []

    def fake_runner(cmd, env=None):
        cmds.append(cmd)
        return 0, "ok", ""

    base_env = {
        "HOME": str(tmp_path),
        "PATH": f"{Path(sys.prefix) / 'bin'}:/usr/bin:/bin",
        "FREEHAND_HOME": str(fh_home),
        "FREEHAND_ASSISTANT_HOME": str(asst_home),
    }
    res_gw = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=ch_path,
        runner=fake_runner,
        env=base_env,
    )
    assert res_gw["verified_channels"] == ["feishu"]
    gw_script = cmds[-1][cmds[-1].index("--") + 3]
    assert "channel_rc=0" in gw_script
    assert "/api/gateway/status" in gw_script
    if gw_service._is_venv_prefix(Path(sys.prefix)):
        assert str(Path(sys.prefix) / "bin") not in gw_script

    # Default freehand-daemon.service (starts gateway unless --no-gateway) MUST verify channels.
    res_daemon_default = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-daemon.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=ch_path,
        runner=fake_runner,
        env=base_env,
    )
    assert res_daemon_default["verified_channels"] == ["feishu"]
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    res_daemon_exec = gw_service.run_systemd_safe_update(
        [{
            "unit": "freehand-daemon.service",
            "scope": "user",
            "in_same_cgroup": False,
            "exec_start": "/usr/local/bin/ray daemon run",
        }],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=ch_path,
        runner=fake_runner,
        env=base_env,
    )
    assert res_daemon_exec["verified_channels"] == ["feishu"]
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # Non-gateway units (--no-gateway, gateway=False, web --daemon without --gateway/--persistent) skip checks.
    for non_gw_svc in (
        {"unit": "freehand-daemon.service", "scope": "user", "in_same_cgroup": False, "gateway": False},
        {
            "unit": "freehand-daemon.service",
            "scope": "user",
            "in_same_cgroup": False,
            "exec_start": "/usr/local/bin/ray daemon run --no-gateway",
        },
        {
            "unit": "freehand-daemon.service",
            "scope": "user",
            "in_same_cgroup": False,
            "exec_start": "/usr/local/bin/ray web --daemon",
        },
    ):
        res_skip = gw_service.run_systemd_safe_update(
            [non_gw_svc],
            ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
            channels_path=ch_path,
            runner=fake_runner,
            env=base_env,
        )
        assert res_skip["verified_channels"] == []
        assert "channel_rc=0" not in cmds[-1][cmds[-1].index("--") + 3]

    # Gateway-enabled web --persistent and web --daemon --gateway units DO verify channels.
    for web_gw_exec in (
        "/usr/local/bin/ray web --persistent",
        "/usr/local/bin/ray web --daemon --gateway",
    ):
        res_web_gw = gw_service.run_systemd_safe_update(
            [{
                "unit": "freehand-daemon.service",
                "scope": "user",
                "in_same_cgroup": False,
                "exec_start": web_gw_exec,
            }],
            ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
            channels_path=ch_path,
            runner=fake_runner,
            env=base_env,
        )
        assert res_web_gw["verified_channels"] == ["feishu"]
        assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    empty_ch = tmp_path / "empty-channels.json"
    empty_ch.write_text(json.dumps({"adapters": {"local": {"enabled": True}}}), encoding="utf-8")
    res_none = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=empty_ch,
        runner=fake_runner,
        env=base_env,
    )
    assert res_none["verified_channels"] == []
    assert "channel_rc=0" not in cmds[-1][cmds[-1].index("--") + 3]

    # 5. Env-ref channel without explicit `enabled` flag and pure env-only channel setup must both be verified
    #    without forwarding their secret env vars into systemd-run --setenv.
    env_ref_ch = tmp_path / "env-ref-channels.json"
    env_ref_ch.write_text(
        json.dumps({"adapters": {"feishu": {"app_id_env": "MY_FS_ID", "app_secret_env": "MY_FS_SEC"}}}),
        encoding="utf-8",
    )
    res_env_ref = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=env_ref_ch,
        runner=fake_runner,
        env={**base_env, "MY_FS_ID": "cli_fake_env", "MY_FS_SEC": "sec_fake_env_never_forward"},
    )
    assert res_env_ref["verified_channels"] == ["feishu"]
    assert not any("sec_fake_env_never_forward" in arg for arg in cmds[-1])
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    res_env_only = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=tmp_path / "nonexistent-channels.json",
        runner=fake_runner,
        env={**base_env, "FEISHU_APP_ID": "cli_only_env", "FEISHU_APP_SECRET": "sec_only_env_never_forward"},
    )
    assert res_env_only["verified_channels"] == ["feishu"]
    assert not any("sec_only_env_never_forward" in arg for arg in cmds[-1])
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # Explicit enabled=false in channels.json overrides env-only fallback.
    disabled_ch = tmp_path / "disabled-feishu.json"
    disabled_ch.write_text(json.dumps({"adapters": {"feishu": {"enabled": False}}}), encoding="utf-8")
    assert gw_service.enabled_external_channels(
        disabled_ch,
        env={"FEISHU_APP_ID": "cli_only_env", "FEISHU_APP_SECRET": "sec_only_env"},
    ) == []

    # Empty dict entry (e.g. "telegram": {}) must NOT suppress env-only fallback.
    empty_dict_ch = tmp_path / "empty-tg.json"
    empty_dict_ch.write_text(json.dumps({"adapters": {"telegram": {}}}), encoding="utf-8")
    assert gw_service.enabled_external_channels(
        empty_dict_ch,
        env={"TELEGRAM_BOT_TOKEN": "tg_empty_dict_tok"},
    ) == ["telegram"]

    # 9. secrets.env-backed channels (env-only and *_env ref without enabled) are detected by
    #    enabled_external_channels(), update_command(), and run_systemd_safe_update() without
    #    creating missing dirs or forwarding secrets.env values into systemd-run --setenv.
    sec_home = tmp_path / "sec-home"
    sec_home.mkdir()
    (sec_home / "secrets.env").write_text(
        'FEISHU_APP_ID="cli_sec_env"\n'
        'FEISHU_APP_SECRET="sec_from_secrets_env_never_forward"\n',
        encoding="utf-8",
    )
    assert gw_service.enabled_external_channels(sec_home / "channels.json", env={}) == ["feishu"]
    tool_dir = tmp_path / "sec-tool"
    pkg_file = tool_dir / "lib" / "python3.12" / "site-packages" / "freehand" / "__init__.py"
    pkg_file.parent.mkdir(parents=True)
    (tool_dir / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "freehand-ai", directory = "/home/u/ray" }]\n',
        encoding="utf-8",
    )
    assert cli.update_command(tool_dir, pkg_file, channels_path=sec_home / "channels.json") == [
        "uv", "tool", "install", "--force", "--reinstall", "/home/u/ray[all]",
    ]
    res_sec_env = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=sec_home / "channels.json",
        runner=fake_runner,
        env={**base_env, "FREEHAND_ASSISTANT_HOME": str(sec_home)},
    )
    assert res_sec_env["verified_channels"] == ["feishu"]
    assert "sec_from_secrets_env_never_forward" not in " ".join(cmds[-1])
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # *_env reference in channels.json without explicit enabled flag resolved via secrets.env.
    sec_ref_home = tmp_path / "sec-ref-home"
    sec_ref_home.mkdir()
    (sec_ref_home / "secrets.env").write_text(
        'MY_FS_ID="cli_ref_sec"\nMY_FS_SEC="sec_ref_never_forward"\n',
        encoding="utf-8",
    )
    (sec_ref_home / "channels.json").write_text(
        json.dumps({"adapters": {"feishu": {"app_id_env": "MY_FS_ID", "app_secret_env": "MY_FS_SEC"}}}),
        encoding="utf-8",
    )
    assert gw_service.enabled_external_channels(sec_ref_home / "channels.json", env={}) == ["feishu"]

    # Explicit enabled=false in channels.json overrides secrets.env.
    (sec_home / "channels.json").write_text(
        json.dumps({"adapters": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    assert gw_service.enabled_external_channels(sec_home / "channels.json", env={}) == []

    # Quoted ticket/token scrubbing in inline health script and non-leaking ray-status fallback.
    srv_q, url_q, _st_q = _run_status_server([
        {"enabled": True, "adapters": [
            {"platform": "local", "state": "connected"},
            {"platform": "feishu", "state": "error",
             "error": "failed {'ticket': 'secret_q_99', \"token\": \"tok_q_88\"}"},
        ]},
    ])
    try:
        (fh_home / "web.json").write_text(json.dumps({"url": url_q, "token": fake_tok}), encoding="utf-8")
        check_cmd_q = gw_service._build_channel_health_cmd(sys_py, fh_home, ["feishu"], timeout_s=3)
        proc_scrub = subprocess.run(check_cmd_q, capture_output=True, text=True, check=False)
        assert proc_scrub.returncode == 1
        assert "feishu=error" in proc_scrub.stderr
        assert "secret_q_99" not in proc_scrub.stderr and "tok_q_88" not in proc_scrub.stderr
        assert fake_tok not in proc_scrub.stderr and fake_tok not in proc_scrub.stdout
    finally:
        srv_q.shutdown()
        srv_q.server_close()

    fake_ray = tmp_path / "ray"
    fake_ray.write_text(
        "#!/bin/sh\n"
        'printf "Daemon: running\\nGateway: active\\n  - local: connected\\n'
        '  - feishu: error (token=secret_ray_err_77)\\n"\n',
        encoding="utf-8",
    )
    fake_ray.chmod(0o755)
    ray_cmd = gw_service._build_channel_health_cmd(
        None, fh_home, ["feishu", "wecom"], timeout_s=2, ray_bin=str(fake_ray),
    )
    proc_ray = subprocess.run(ray_cmd, capture_output=True, text=True, check=False)
    assert proc_ray.returncode == 1
    assert "feishu=error" in proc_ray.stderr
    assert "secret_ray_err_77" not in proc_ray.stderr and "secret_ray_err_77" not in proc_ray.stdout

    # Unsupported/typo platform names are omitted from run_systemd_safe_update verified_channels
    # (never falsely reported connected), while the inline health script fails closed if asked to track one.
    typo_ch = tmp_path / "typo-channels.json"
    typo_ch.write_text(json.dumps({"adapters": {"wecom": {"enabled": True}}}), encoding="utf-8")
    res_typo = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=typo_ch,
        runner=fake_runner,
        env=base_env,
    )
    assert res_typo["verified_channels"] == []
    assert "channel_rc=0" not in cmds[-1][cmds[-1].index("--") + 3]

    srv_u, url_u, _st_u = _run_status_server([
        {"enabled": True, "adapters": [{"platform": "local", "state": "connected"}]},
    ])
    try:
        (fh_home / "web.json").write_text(json.dumps({"url": url_u, "token": fake_tok}), encoding="utf-8")
        check_cmd_u = gw_service._build_channel_health_cmd(sys_py, fh_home, ["wecom"], timeout_s=1)
        proc_u = subprocess.run(check_cmd_u, capture_output=True, text=True, check=False)
        assert proc_u.returncode == 1
        assert "wecom=missing" in proc_u.stderr
    finally:
        srv_u.shutdown()
        srv_u.server_close()

    # 6. Unit-provided Environment= / EnvironmentFile= channel creds are detected by active-service
    #    discovery (without exposing secret values) and honored by run_systemd_safe_update().
    unit_env_file = tmp_path / "gateway.env"
    unit_env_file.write_text(
        f"FREEHAND_HOME={fh_home}\n"
        f"FREEHAND_ASSISTANT_HOME={asst_home}\n"
        "FEISHU_APP_SECRET=sec_unit_file_never_expose\n",
        encoding="utf-8",
    )
    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1000.slice/session-1.scope\n")
    asst_home_no_ch = tmp_path / "ray-fh-empty"
    asst_home_no_ch.mkdir()
    unit_env_file_clean = tmp_path / "gateway-unit-only.env"
    unit_env_file_clean.write_text(
        f"FREEHAND_HOME={fh_home}\n"
        f"FREEHAND_ASSISTANT_HOME={asst_home_no_ch}\n"
        "TELEGRAM_BOT_TOKEN=tg_unit_file_never_expose\n",
        encoding="utf-8",
    )
    show_unit = (
        _show_output(active_state="active", main_pid=404, env="FEISHU_APP_ID=cli_unit_dir")
        + f"EnvironmentFiles={unit_env_file_clean} (ignore_errors=no)\n"
    )
    monkeypatch_fh = pytest.MonkeyPatch()
    try:
        monkeypatch_fh.setenv("FREEHAND_HOME", str(fh_home))
        monkeypatch_fh.setenv("FREEHAND_ASSISTANT_HOME", str(asst_home_no_ch))
        discovered = gw_service.detect_active_systemd_services(
            runner=lambda cmd, env=None: (
                (0, show_unit, "")
                if ("--user" in cmd and cmd[3] == "freehand-gateway.service")
                else (0, "LoadState=not-found\n", "")
            ),
            proc_root=proc_root,
            platform="linux",
            unit_dirs={"user": [], "system": []},
        )
    finally:
        monkeypatch_fh.undo()
    assert len(discovered) == 1
    assert discovered[0]["enabled_channels"] == ["telegram"]
    assert "tg_unit_file_never_expose" not in json.dumps(discovered)

    res_unit_ch = gw_service.run_systemd_safe_update(
        discovered,
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=tmp_path / "nonexistent-channels.json",
        runner=fake_runner,
        env=base_env,
    )
    assert res_unit_ch["verified_channels"] == ["telegram"]
    assert "tg_unit_file_never_expose" not in " ".join(cmds[-1])
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # Direct Environment=/EnvironmentFiles= passed to run_systemd_safe_update also works without leaking.
    res_unit_direct = gw_service.run_systemd_safe_update(
        [{
            "unit": "freehand-gateway.service",
            "scope": "user",
            "in_same_cgroup": False,
            "environment": "FEISHU_APP_ID=cli_unit_dir",
            "environment_files": f"{unit_env_file} (ignore_errors=no)",
        }],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=tmp_path / "nonexistent-channels.json",
        runner=fake_runner,
        env=base_env,
    )
    assert res_unit_direct["verified_channels"] == ["feishu"]
    assert "sec_unit_file_never_expose" not in " ".join(cmds[-1])
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # 6b. detect_active_systemd_services parses systemd ExecStart= for daemon run vs --no-gateway
    #     and does not leak raw ExecStart onto the service record.
    exec_gw = (
        "{ path=/opt/ray/bin/python ; argv[]=/opt/ray/bin/python -c "
        "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
        "import runpy; mod = sys.argv.pop(1); runpy.run_module(mod, run_name='__main__', alter_sys=True) "
        "freehand daemon run ; ignore_errors=no ; pid=123 }"
    )
    exec_nogw = (
        "{ path=/opt/ray/bin/python ; argv[]=/opt/ray/bin/python -c "
        "import sys; sys.path[:] = [p for p in sys.path if p not in ('', '.')]; "
        "import runpy; mod = sys.argv.pop(1); runpy.run_module(mod, run_name='__main__', alter_sys=True) "
        "freehand daemon run --no-gateway ; ignore_errors=no ; pid=124 }"
    )
    show_daemon_gw = _show_output(
        active_state="active",
        main_pid=501,
        env=f"FREEHAND_HOME={fh_home} FREEHAND_ASSISTANT_HOME={asst_home}",
        exec_start=exec_gw,
    )
    show_daemon_nogw = _show_output(
        active_state="active",
        main_pid=502,
        env=f"FREEHAND_HOME={fh_home} FREEHAND_ASSISTANT_HOME={asst_home}",
        exec_start=exec_nogw,
    )
    mp_exec = pytest.MonkeyPatch()
    try:
        mp_exec.setenv("FREEHAND_HOME", str(fh_home))
        mp_exec.setenv("FREEHAND_ASSISTANT_HOME", str(asst_home))
        found_gw = gw_service.detect_active_systemd_services(
            runner=lambda cmd, env=None: (
                (0, show_daemon_gw, "")
                if ("--user" in cmd and cmd[3] == "freehand-daemon.service")
                else (0, "LoadState=not-found\n", "")
            ),
            proc_root=proc_root,
            platform="linux",
            unit_dirs={"user": [], "system": []},
        )
        found_nogw = gw_service.detect_active_systemd_services(
            runner=lambda cmd, env=None: (
                (0, show_daemon_nogw, "")
                if ("--user" in cmd and cmd[3] == "freehand-daemon.service")
                else (0, "LoadState=not-found\n", "")
            ),
            proc_root=proc_root,
            platform="linux",
            unit_dirs={"user": [], "system": []},
        )
    finally:
        mp_exec.undo()
    assert len(found_gw) == 1
    assert found_gw[0]["gateway"] is True
    assert found_gw[0]["enabled_channels"] == ["feishu"]
    assert "exec_start" not in found_gw[0]
    assert len(found_nogw) == 1
    assert found_nogw[0]["gateway"] is False
    assert found_nogw[0]["enabled_channels"] == []
    assert "exec_start" not in found_nogw[0]

    # 6c. Disabled gateway with expected channels MUST fail closed (never exit 0).
    srv_dis, url_dis, _st_dis = _run_status_server([{"enabled": False, "adapters": []}])
    try:
        (fh_home / "web.json").write_text(
            json.dumps({"url": url_dis, "token": fake_tok, "gateway": False}),
            encoding="utf-8",
        )
        cmd_dis_explicit = gw_service._build_channel_health_cmd(sys_py, fh_home, ["telegram"], timeout_s=3)
        proc_dis_explicit = subprocess.run(cmd_dis_explicit, capture_output=True, text=True, check=False)
        assert proc_dis_explicit.returncode == 1
        assert "gateway is disabled" in proc_dis_explicit.stderr
        assert fake_tok not in proc_dis_explicit.stderr and fake_tok not in proc_dis_explicit.stdout

        (fh_home / "web.json").write_text(
            json.dumps({"url": url_dis, "token": fake_tok}),
            encoding="utf-8",
        )
        cmd_dis_wait = gw_service._build_channel_health_cmd(sys_py, fh_home, ["telegram"], timeout_s=1)
        proc_dis_wait = subprocess.run(cmd_dis_wait, capture_output=True, text=True, check=False)
        assert proc_dis_wait.returncode == 1
        assert "gateway disabled" in proc_dis_wait.stderr
        assert fake_tok not in proc_dis_wait.stderr and fake_tok not in proc_dis_wait.stdout
    finally:
        srv_dis.shutdown()
        srv_dis.server_close()

    # 7. Default health timeouts exceed each adapter's own readiness/connect sequence.
    for plat, exp_timeout in (
        ("email", 160),
        ("feishu", 45),
        ("dingtalk", 45),
        ("slack", 65),
        ("discord", 35),
        ("telegram", 90),
    ):
        plat_ch = tmp_path / f"{plat}-channels.json"
        plat_ch.write_text(json.dumps({"adapters": {plat: {"enabled": True}}}), encoding="utf-8")
        res_plat = gw_service.run_systemd_safe_update(
            [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
            ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
            channels_path=plat_ch,
            runner=fake_runner,
            env=base_env,
        )
        assert res_plat["verified_channels"] == [plat]
        assert f" {exp_timeout} {plat}" in cmds[-1][cmds[-1].index("--") + 3]

    # 8. Missing both non-venv python and non-venv ray fails closed before stopping services.
    mp_no_checker = pytest.MonkeyPatch()
    try:
        mp_no_checker.setattr(gw_service, "_resolve_system_python", lambda env, runner=None: None)
        mp_no_checker.setattr(gw_service, "_resolve_non_venv_binary", lambda name, env: None)
        with pytest.raises(RuntimeError, match="Cannot verify enabled gateway channels"):
            gw_service.run_systemd_safe_update(
                [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False}],
                ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
                channels_path=ch_path,
                runner=lambda cmd, env=None: (_ for _ in ()).throw(AssertionError("must not execute")),
                env=base_env,
            )
    finally:
        mp_no_checker.undo()


def test_detect_active_systemd_services_reads_manager_show_environment(tmp_path):
    import json

    parsed = gw_service._parse_systemd_show_environment(
        "PLAIN=hello\n"
        "SINGLE='val one'\n"
        'DOUBLE="val two"\n'
        "ANSI=$'a\\'b\\\\c'\n"
        "INVALID-KEY=skip\n"
    )
    assert parsed == {
        "PLAIN": "hello",
        "SINGLE": "val one",
        "DOUBLE": "val two",
        "ANSI": "a'b\\c",
    }

    fh_home = tmp_path / "fh-home"
    fh_home.mkdir()
    mgr_asst = tmp_path / "mgr-asst"
    mgr_asst.mkdir()
    (mgr_asst / "channels.json").write_text(
        json.dumps({"adapters": {"feishu": {"enabled": False}}}),
        encoding="utf-8",
    )
    unit_asst = tmp_path / "unit-asst"
    unit_asst.mkdir()
    (unit_asst / "channels.json").write_text(
        json.dumps({"adapters": {"feishu": {"app_id_env": "FS_ID", "app_secret_env": "FS_SEC"}}}),
        encoding="utf-8",
    )
    proc_root = tmp_path / "proc"
    _write_cgroup(proc_root, "self", "0::/user.slice/user-1000.slice/session-1.scope\n")

    show_env_calls: list[list[str]] = []
    tg_secret = "tg_mgr_secret_never_expose"
    fs_secret = "fs_mgr_secret_never_expose"

    def fake_mgr_runner(cmd, env=None):
        if "show-environment" in cmd:
            show_env_calls.append(cmd)
            return (
                0,
                f"TELEGRAM_BOT_TOKEN={tg_secret}\n"
                f"FREEHAND_ASSISTANT_HOME={mgr_asst}\n"
                "FS_ID=cli_from_mgr\n"
                f"FS_SEC='{fs_secret}'\n",
                "",
            )
        if "--user" in cmd and cmd[3] == "freehand-gateway.service":
            return (
                0,
                _show_output(
                    active_state="active",
                    main_pid=701,
                    env=f"FREEHAND_HOME={fh_home} FREEHAND_ASSISTANT_HOME={unit_asst}",
                ),
                "",
            )
        if "--user" in cmd and cmd[3] == "freehand-daemon.service":
            return (
                0,
                _show_output(
                    active_state="active",
                    main_pid=702,
                    env=f"FREEHAND_HOME={fh_home} FREEHAND_ASSISTANT_HOME={unit_asst}",
                ),
                "",
            )
        return 0, "LoadState=not-found\n", ""

    mp = pytest.MonkeyPatch()
    try:
        mp.setenv("FREEHAND_HOME", str(fh_home))
        mp.setenv("FREEHAND_ASSISTANT_HOME", str(unit_asst))
        mp.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        mp.delenv("FS_ID", raising=False)
        mp.delenv("FS_SEC", raising=False)
        # Unimported shell-only token must not leak in when show-environment returned a manager env.
        mp.setenv("DISCORD_BOT_TOKEN", "discord_shell_only_ignore")
        discovered = gw_service.detect_active_systemd_services(
            runner=fake_mgr_runner,
            proc_root=proc_root,
            platform="linux",
            unit_dirs={"user": [], "system": []},
        )
    finally:
        mp.undo()

    # Queried exactly once for the user scope across both active gateway-capable units.
    assert len(show_env_calls) == 1
    by_unit = {svc["unit"]: svc for svc in discovered}
    # Unit Environment= overrides show-environment's mgr_asst (which disables feishu),
    # while FS_ID/FS_SEC/TELEGRAM_BOT_TOKEN still come from show-environment.
    assert by_unit["freehand-gateway.service"]["enabled_channels"] == ["feishu", "telegram"]
    assert by_unit["freehand-daemon.service"]["enabled_channels"] == ["feishu", "telegram"]
    dumped = json.dumps(discovered)
    assert tg_secret not in dumped and fs_secret not in dumped

    cmds: list[list[str]] = []
    res = gw_service.run_systemd_safe_update(
        [by_unit["freehand-gateway.service"]],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=tmp_path / "missing-channels.json",
        runner=lambda cmd, env=None: (cmds.append(cmd) or (0, "ok", "")),
        env={
            "HOME": str(tmp_path),
            "PATH": f"{Path(sys.prefix) / 'bin'}:/usr/bin:/bin",
            "FREEHAND_HOME": str(fh_home),
            "FREEHAND_ASSISTANT_HOME": str(mgr_asst),
        },
    )
    assert res["verified_channels"] == ["feishu", "telegram"]
    joined_cmd = " ".join(cmds[-1])
    assert tg_secret not in joined_cmd and fs_secret not in joined_cmd
    assert "channel_rc=0" in cmds[-1][cmds[-1].index("--") + 3]

    # Per-unit overrides must not retain stale channels from the updater/manager FREEHAND_ASSISTANT_HOME.
    stale_asst = tmp_path / "stale-asst"
    stale_asst.mkdir()
    (stale_asst / "channels.json").write_text(
        json.dumps({"adapters": {"discord": {"enabled": True}}}),
        encoding="utf-8",
    )
    unit_only_asst = tmp_path / "unit-only-asst"
    unit_only_asst.mkdir()
    (unit_only_asst / "channels.json").write_text(
        json.dumps({"adapters": {"feishu": {"enabled": True}}}),
        encoding="utf-8",
    )
    stale_env = {
        "HOME": str(tmp_path),
        "PATH": f"{Path(sys.prefix) / 'bin'}:/usr/bin:/bin",
        "FREEHAND_HOME": str(fh_home),
        "FREEHAND_ASSISTANT_HOME": str(stale_asst),
    }
    res_override = gw_service.run_systemd_safe_update(
        [{
            "unit": "freehand-gateway.service",
            "scope": "user",
            "in_same_cgroup": False,
            "environment": f"FREEHAND_ASSISTANT_HOME={unit_only_asst}",
        }],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=stale_asst / "channels.json",
        runner=lambda cmd, env=None: (cmds.append(cmd) or (0, "ok", "")),
        env=stale_env,
    )
    assert res_override["verified_channels"] == ["feishu"]

    res_precomp = gw_service.run_systemd_safe_update(
        [{
            "unit": "freehand-gateway.service",
            "scope": "user",
            "in_same_cgroup": False,
            "enabled_channels": ["feishu"],
        }],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=stale_asst / "channels.json",
        runner=lambda cmd, env=None: (cmds.append(cmd) or (0, "ok", "")),
        env=stale_env,
    )
    assert res_precomp["verified_channels"] == ["feishu"]

    res_precomp_empty = gw_service.run_systemd_safe_update(
        [{"unit": "freehand-gateway.service", "scope": "user", "in_same_cgroup": False, "enabled_channels": []}],
        ["uv", "tool", "install", "--force", "--reinstall", "/repo[all]"],
        channels_path=stale_asst / "channels.json",
        runner=lambda cmd, env=None: (cmds.append(cmd) or (0, "ok", "")),
        env=stale_env,
    )
    assert res_precomp_empty["verified_channels"] == []
    assert "channel_rc=0" not in cmds[-1][cmds[-1].index("--") + 3]
