"""Offline tests for Ray v0.2.4: custom third-party API setup, preset prompts, smart defaults & systemd unit fix."""
from __future__ import annotations

import http.server
import json
import shlex
import stat
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from freehand import RAY_VERSION, __version__, cli
from freehand.assistant import auth_wizard
from freehand.assistant import providers as asst_providers
from freehand.gateway import service as gw_service

REPO_ROOT = Path(__file__).resolve().parents[1]
FAKE_OPENAI_KEY = "demo-custom-key-9a2b"
FAKE_ANTH_KEY = "demo-anth-key-8d1e"
FAKE_PRESET_KEY = "demo-preset-key-4f7c"


class _ModelsServer:
    """Loopback fake `/models` server recording request paths and headers."""

    def __init__(self, models: list[str] | None = None, *, status: int = 200) -> None:
        self.models = models if models is not None else ["alpha-1", "beta-2"]
        self.status = status
        self.requests: list[tuple[str, dict[str, str]]] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((self.path, hdrs))
                if parent.status != 200:
                    body = json.dumps({"error": {"message": "not found"}}).encode("utf-8")
                    self.send_response(parent.status)
                else:
                    body = json.dumps({"data": [{"id": m} for m in parent.models]}).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_fake_status(
    *,
    active_profile: str = "",
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ov = overrides or {}
    base_entries = [
        {"id": "agy-sub", "label": "Antigravity CLI (ACP)", "kind": "subscription", "installed": False,
         "authenticated": False, "active": False, "badge": "✗", "status": "missing", "detail": "missing"},
        {"id": "codex-sub", "label": "Codex CLI (ChatGPT sub)", "kind": "subscription", "installed": False,
         "authenticated": False, "active": False, "badge": "✗", "status": "missing", "detail": "missing"},
        {"id": "openai", "label": "OpenAI API", "kind": "api_key", "installed": True,
         "authenticated": False, "active": False, "badge": "·", "status": "unconfigured", "detail": "Needs key"},
        {"id": "deepseek", "label": "DeepSeek API", "kind": "api_key", "installed": True,
         "authenticated": False, "active": False, "badge": "·", "status": "unconfigured", "detail": "Needs key"},
    ]
    entries = []
    for item in base_entries:
        merged = {**item, **ov.get(item["id"], {})}
        entries.append(merged)
    return {"ok": True, "active_profile": active_profile, "providers": entries}


def test_custom_interactive_openai_chat_discovery_proxy_bypass_and_setup_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RAY_LANG", "en")
    # Force dead proxies to prove `/models` probing bypasses loopback proxies cleanly.
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setattr(urllib.request, "_opener", None)

    srv = _ModelsServer(["relay-fast", "relay-pro"])
    try:
        monkeypatch.setattr(
            auth_wizard,
            "get_auth_status",
            lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(),
        )
        home = tmp_path / "ray-chat"
        logs: list[str] = []
        secrets_seen: list[str] = []

        # 1) Select custom (default when nothing ready: Enter), protocol openai-chat (Enter),
        #    Base URL, pick discovered model #2 ("relay-pro"), profile name Enter ("custom").
        answers = iter(["", "", f"{srv.url}/v1/", "2", ""])
        res = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(answers),
            secret_fn=lambda p: (secrets_seen.append(p) or FAKE_OPENAI_KEY),
            output_fn=logs.append,
        )
        assert res["ok"] is True
        assert secrets_seen and "hidden" in secrets_seen[0].lower()
        assert srv.requests[0][0] == "/v1/models"
        assert srv.requests[0][1].get("authorization") == f"Bearer {FAKE_OPENAI_KEY}"

        prof = res["profile"]
        assert prof["name"] == "custom"
        assert prof["preset"] == "custom"
        assert prof["protocol"] == "openai-chat"
        assert prof["api_base"] == f"{srv.url}/v1"
        assert prof["model"] == "relay-pro"
        assert prof["models"] == ["relay-fast", "relay-pro"]
        assert prof["auth"] == "api_key"
        assert prof["has_api_key"] is True
        assert prof["api_key_masked"] and prof["api_key_masked"] != FAKE_OPENAI_KEY

        p_path = home / "providers.json"
        assert stat.S_IMODE(p_path.stat().st_mode) == 0o600
        raw_disk = json.loads(p_path.read_text(encoding="utf-8"))
        assert raw_disk["profiles"]["custom"]["api_key"] == FAKE_OPENAI_KEY

        # Zero secret leakage in stdout, logs, or return dict.
        cap = capsys.readouterr()
        assert FAKE_OPENAI_KEY not in cap.out
        assert FAKE_OPENAI_KEY not in cap.err
        assert FAKE_OPENAI_KEY not in "\n".join(logs)
        assert FAKE_OPENAI_KEY not in json.dumps(res, ensure_ascii=False)

        # 2) Second custom endpoint chooses "Enter custom model name" option (#3) and gets slug default.
        answers2 = iter(["5", "1", f"{srv.url}/v1", "3", "manual-override-m", ""])
        res2 = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(answers2),
            secret_fn=lambda _p: "",
            output_fn=logs.append,
        )
        assert res2["ok"] is True
        p2 = res2["profile"]
        assert p2["name"] == f"local-{srv.port}"
        assert p2["model"] == "manual-override-m"
        assert p2["auth"] == "none"
        assert p2["has_api_key"] is False
        assert p2["api_key_env"] == ""

        # 3) Seamless `run_setup_wizard("model")` runs live connectivity check right after custom save.
        wiz_home = tmp_path / "ray-wiz"
        wiz_logs: list[str] = []
        wiz_ans = iter(["", "1", f"{srv.url}/v1", "1", "", "y"])
        wiz = auth_wizard.run_setup_wizard(
            "model",
            home_root=wiz_home,
            input_fn=lambda _p: next(wiz_ans),
            secret_fn=lambda _p: FAKE_OPENAI_KEY,
            output_fn=wiz_logs.append,
        )
        assert wiz["ok"] is True
        assert wiz["sections"]["model"]["ok"] is True
        assert wiz["sections"]["model"]["test"]["ok"] is True
        assert "Connectivity check passed for `custom`" in "\n".join(wiz_logs)
        assert FAKE_OPENAI_KEY not in "\n".join(wiz_logs)
        assert FAKE_OPENAI_KEY not in json.dumps(wiz, ensure_ascii=False)
    finally:
        srv.close()


def test_custom_responses_env_ref_anthropic_probe_keyless_overwrite_and_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(),
    )

    # 1) openai-responses with env:MY_CUSTOM_KEY reference (no literal api_key stored).
    srv_404 = _ModelsServer(status=404)
    srv_anth = _ModelsServer(["claude-sonnet-demo"])
    try:
        home = tmp_path / "ray-modes"
        ans_resp = iter(["5", "2", f"{srv_404.url}/v1", "resp-model-1", "resp-prof"])
        res_resp = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(ans_resp),
            secret_fn=lambda _p: "env:MY_CUSTOM_KEY",
            output_fn=lambda _s: None,
        )
        assert res_resp["ok"] is True
        pr = res_resp["profile"]
        assert pr["name"] == "resp-prof"
        assert pr["protocol"] == "openai-responses"
        assert pr["auth"] == "api_key"
        assert pr["api_key_env"] == "MY_CUSTOM_KEY"
        assert pr["has_api_key"] is False
        assert pr["model"] == "resp-model-1"
        disk_resp = json.loads((home / "providers.json").read_text(encoding="utf-8"))["profiles"]["resp-prof"]
        assert "api_key" not in disk_resp

        # 2) anthropic protocol probes `/v1/models` with `x-api-key` and `anthropic-version`.
        ans_anth = iter(["5", "3", srv_anth.url, "1", "anth-prof"])
        res_anth = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(ans_anth),
            secret_fn=lambda _p: FAKE_ANTH_KEY,
            output_fn=lambda _s: None,
        )
        assert res_anth["ok"] is True
        pa = res_anth["profile"]
        assert pa["protocol"] == "anthropic"
        assert pa["model"] == "claude-sonnet-demo"
        assert srv_anth.requests[-1][0] == "/v1/models"
        assert srv_anth.requests[-1][1].get("x-api-key") == FAKE_ANTH_KEY
        assert srv_anth.requests[-1][1].get("anthropic-version") == "2023-06-01"
        assert FAKE_ANTH_KEY not in json.dumps(res_anth, ensure_ascii=False)

        # Also check Anthropic base URL already ending in `/v1` avoids `/v1/v1/models`.
        assert auth_wizard.probe_endpoint_models(
            f"{srv_anth.url}/v1",
            protocol="anthropic",
            api_key=FAKE_ANTH_KEY,
            timeout=2.0,
        ) == ["claude-sonnet-demo"]
        assert srv_anth.requests[-1][0] == "/v1/models"

        # 3) Overwriting a keyed profile with keyless auth="none" must drop the stale literal key.
        store = asst_providers.ProviderStore(home_root=home)
        store.add_profile(
            "anth-prof",
            preset="custom",
            protocol="anthropic",
            api_base=srv_anth.url,
            model="keyless-m",
            auth="none",
            activate=True,
        )
        disk_after = json.loads((home / "providers.json").read_text(encoding="utf-8"))["profiles"]["anth-prof"]
        assert disk_after["auth"] == "none"
        assert "api_key" not in disk_after

        # 4) Validation errors: bad URL, invalid env var, empty model.
        bad_url_it = iter(["5", "1", "ftp://bad.example/v1"])
        bad_url = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(bad_url_it),
            secret_fn=lambda _p: "",
            output_fn=lambda _s: None,
        )
        assert bad_url["ok"] is False and "Base URL" in bad_url["error"]

        bad_env_it = iter(["5", "1", f"{srv_404.url}/v1"])
        bad_env = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(bad_env_it),
            secret_fn=lambda _p: "env:123BAD",
            output_fn=lambda _s: None,
        )
        assert bad_env["ok"] is False and "env" in bad_env["error"].lower()

        empty_model_it = iter(["5", "1", f"{srv_404.url}/v1", ""])
        empty_model = auth_wizard.run_model_picker(
            home_root=home,
            input_fn=lambda _p: next(empty_model_it),
            secret_fn=lambda _p: "",
            output_fn=lambda _s: None,
        )
        assert empty_model["ok"] is False and "model" in empty_model["error"].lower()

        # 5) Sanitized remote host slug when "custom" already exists.
        store.add_profile(
            "custom",
            preset="custom",
            protocol="openai-chat",
            api_base="https://api.first.example/v1",
            model="m1",
            auth="none",
        )
        assert auth_wizard._suggest_custom_profile_name(store, "https://api.relay.example.com/v1") == (
            "relay.example.com"
        )
        store.add_profile(
            "relay.example.com",
            preset="custom",
            protocol="openai-chat",
            api_base="https://api.relay.example.com/v1",
            model="m2",
            auth="none",
        )
        assert auth_wizard._suggest_custom_profile_name(store, "https://api.relay.example.com/v1") == "custom-2"
    finally:
        srv_404.close()
        srv_anth.close()


def test_builtin_api_key_preset_prompts_for_base_url_and_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(),
    )
    home = tmp_path / "ray-preset"
    logs: list[str] = []

    # 1) deepseek (#4) unconfigured: override Base URL + hidden literal API key + Enter for default model.
    ans_ds = iter(["4", "https://proxy.example.com/v1/", ""])
    res_ds = auth_wizard.run_model_picker(
        home_root=home,
        input_fn=lambda _p: next(ans_ds),
        secret_fn=lambda _p: FAKE_PRESET_KEY,
        output_fn=logs.append,
    )
    assert res_ds["ok"] is True
    pds = res_ds["profile"]
    assert pds["name"] == "deepseek"
    assert pds["api_base"] == "https://proxy.example.com/v1"
    assert pds["has_api_key"] is True
    assert FAKE_PRESET_KEY not in json.dumps(res_ds, ensure_ascii=False)
    assert FAKE_PRESET_KEY not in "\n".join(logs)
    assert stat.S_IMODE((home / "providers.json").stat().st_mode) == 0o600

    # 2) openai (#3) unconfigured: Enter for default Base URL + env:CUSTOM_OPENAI_KEY + Enter for model.
    ans_oai = iter(["3", "", ""])
    res_oai = auth_wizard.run_model_picker(
        home_root=home,
        input_fn=lambda _p: next(ans_oai),
        secret_fn=lambda _p: "env:CUSTOM_OPENAI_KEY",
        output_fn=logs.append,
    )
    assert res_oai["ok"] is True
    poai = res_oai["profile"]
    assert poai["api_base"] == "https://api.openai.com/v1"
    assert poai["api_key_env"] == "CUSTOM_OPENAI_KEY"
    assert poai["has_api_key"] is False

    # 3) openai (#3) Enter for both Base URL and API key preserves official Base URL and default env var.
    ans_oai2 = iter(["3", "", ""])
    res_oai2 = auth_wizard.run_model_picker(
        home_root=home,
        input_fn=lambda _p: next(ans_oai2),
        secret_fn=lambda _p: "",
        output_fn=logs.append,
        profile_name="openai-env",
    )
    assert res_oai2["ok"] is True
    assert res_oai2["profile"]["api_base"] == "https://api.openai.com/v1"
    assert res_oai2["profile"]["api_key_env"] == "OPENAI_API_KEY"


def test_smart_default_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "en")

    # 1) agy-sub missing, openai ready -> Enter selects openai.
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(
            overrides={"openai": {"authenticated": True, "status": "configured"}}
        ),
    )
    out1: list[str] = []
    ans1 = iter(["", ""])
    res1 = auth_wizard.run_model_picker(
        home_root=tmp_path / "d1",
        input_fn=lambda _p: next(ans1),
        secret_fn=lambda _p: "",
        output_fn=out1.append,
    )
    assert res1["ok"] is True and res1["profile"]["name"] == "openai"
    assert any("3. openai" in ln and "[default]" in ln for ln in out1)

    # 2) Nothing ready -> Enter defaults to custom (#5).
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(),
    )
    out2: list[str] = []
    ans2 = iter(["", "1", "https://api.example.com/v1", "m-def", ""])
    res2 = auth_wizard.run_model_picker(
        home_root=tmp_path / "d2",
        input_fn=lambda _p: next(ans2),
        secret_fn=lambda _p: "",
        output_fn=out2.append,
    )
    assert res2["ok"] is True and res2["profile"]["name"] == "custom"
    assert any("5. custom" in ln and "[default]" in ln for ln in out2)

    # 3) Active built-in profile keeps itself as default even when earlier provider is ready.
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(
            active_profile="deepseek",
            overrides={
                "openai": {"authenticated": True, "status": "configured"},
                "deepseek": {"authenticated": True, "active": True, "status": "configured"},
            },
        ),
    )
    out3: list[str] = []
    ans3 = iter(["", ""])
    res3 = auth_wizard.run_model_picker(
        home_root=tmp_path / "d3",
        input_fn=lambda _p: next(ans3),
        secret_fn=lambda _p: "",
        output_fn=out3.append,
    )
    assert res3["ok"] is True and res3["profile"]["name"] == "deepseek"
    assert any("4. deepseek" in ln and "[default]" in ln for ln in out3)

    # 4) Active custom profile keeps custom as default with active marker `*`.
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(active_profile="my-custom"),
    )
    out4: list[str] = []
    ans4 = iter(["", "1", "https://api.example.com/v1", "m-act", "my-custom"])
    res4 = auth_wizard.run_model_picker(
        home_root=tmp_path / "d4",
        input_fn=lambda _p: next(ans4),
        secret_fn=lambda _p: "",
        output_fn=out4.append,
    )
    assert res4["ok"] is True and res4["profile"]["name"] == "my-custom"
    assert any("5. custom" in ln and "*" in ln and "[default]" in ln for ln in out4)


def test_cli_model_custom_noninteractive_and_validation(monkeypatch, capsys):
    monkeypatch.setenv("RAY_LANG", "en")

    # Full custom CLI flags with openai-responses & api_key_env.
    assert cli.main([
        "model", "--provider", "custom",
        "--protocol", "openai-responses",
        "--api-base", "https://relay.example.com/v1/",
        "--api-key-env", "MY_CLI_KEY",
        "--model", "relay-r1",
        "--profile", "cli-custom",
        "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    prof = out["profile"]
    assert prof["name"] == "cli-custom"
    assert prof["protocol"] == "openai-responses"
    assert prof["api_base"] == "https://relay.example.com/v1"
    assert prof["api_key_env"] == "MY_CLI_KEY"
    assert prof["model"] == "relay-r1"
    assert prof["auth"] == "api_key"

    # --base-url alias & anthropic protocol without explicit --provider defaults to custom.
    assert cli.main([
        "model",
        "--protocol", "anthropic",
        "--base-url", "https://anth.example.com",
        "--model", "claude-cli",
        "--profile", "cli-anth",
        "--json",
    ]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True
    assert out2["profile"]["preset"] == "custom"
    assert out2["profile"]["protocol"] == "anthropic"
    assert out2["profile"]["auth"] == "none"

    # Missing --api-base and missing --model return 1 cleanly.
    assert cli.main(["model", "--provider", "custom", "--model", "m1", "--json"]) == 1
    assert "api-base" in json.loads(capsys.readouterr().out)["error"].lower()
    assert cli.main(["model", "--provider", "custom", "--api-base", "https://x.example/v1", "--json"]) == 1
    assert "model" in json.loads(capsys.readouterr().out)["error"].lower()
    assert cli.main([
        "model", "--provider", "custom",
        "--api-base", "https://x.example/v1",
        "--api-key-env", "123BAD",
        "--model", "m1", "--json",
    ]) == 1
    capsys.readouterr()


def test_bilingual_prompts_cli_help_and_version_024(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        auth_wizard,
        "get_auth_status",
        lambda provider=None, home_root=None, timeout=5.0: _make_fake_status(),
    )
    for lang, label_needle, proto_needle, url_needle, key_needle, model_needle, pname_needle in (
        ("zh", "自定义第三方 API", "选择接口协议", "输入 Base URL", "输入 API Key", "输入模型名称", "配置名称"),
        ("en", "Custom third-party API", "Select API protocol", "Enter Base URL",
         "Enter API key", "Enter model name", "Profile name"),
    ):
        monkeypatch.setenv("RAY_LANG", lang)
        prompts: list[str] = []
        outputs: list[str] = []
        sec_prompts: list[str] = []
        ans = iter(["5", "1", "http://127.0.0.1:1/v1", "bi-model", "bi-prof"])
        res = auth_wizard.run_model_picker(
            home_root=tmp_path / f"bi-{lang}",
            input_fn=lambda p: (prompts.append(p) or next(ans)),
            secret_fn=lambda p: (sec_prompts.append(p) or ""),
            output_fn=outputs.append,
        )
        assert res["ok"] is True
        joined_out = "\n".join(outputs)
        joined_in = "\n".join(prompts)
        assert label_needle in joined_out
        assert proto_needle in joined_out
        assert url_needle in joined_in
        assert key_needle in "\n".join(sec_prompts)
        assert model_needle in joined_in
        assert pname_needle in joined_in

        with pytest.raises(SystemExit) as exc:
            cli.main(["model", "--help"])
        assert exc.value.code == 0
        help_txt = capsys.readouterr().out
        assert "--protocol" in help_txt and "--api-base" in help_txt and "--api-key-env" in help_txt

    assert RAY_VERSION == "0.2.17"
    assert __version__ == "0.1.6"
    assert 'version = "0.2.17"' in (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    doc = (REPO_ROOT / "docs" / "ray-assistant.md").read_text(encoding="utf-8")
    assert "v0.2.4" in readme and "custom" in readme
    assert "v0.2.4" in doc and "--api-base" in doc


def test_systemd_unit_single_line_execstart_escaping_and_scope_targets(tmp_path):
    # Default user unit: single-line ExecStart, compilable -c script, no network-online.target.
    user_unit = gw_service.render_systemd_unit(port=18790, cwd=tmp_path, scope="user")
    assert "network-online.target" not in user_unit
    assert "WantedBy=default.target" in user_unit
    exec_lines = [ln for ln in user_unit.splitlines() if ln.startswith("ExecStart=")]
    assert len(exec_lines) == 1
    exec_val = exec_lines[0].split("=", 1)[1]
    assert "\n" not in exec_val and "\r" not in exec_val
    tokens = shlex.split(exec_val)
    c_idx = tokens.index("-c")
    code = compile(tokens[c_idx + 1], "<exec>", "exec")
    assert code is not None

    # Default system unit keeps After= and Wants= network-online.target.
    sys_unit = gw_service.render_systemd_unit(port=18790, cwd=tmp_path, scope="system", user="demo")
    assert "After=network-online.target" in sys_unit
    assert "Wants=network-online.target" in sys_unit
    assert "WantedBy=multi-user.target" in sys_unit

    # Hostile multiline argv and % specifiers in argv & Environment= stay strictly single-line and escaped.
    evil_argv = ["/usr/bin/python3", "-c", "print('a')\nprint('%i')", "arg%h\r\nnext"]
    evil_env = {
        "SAFE_MULTI": "line1\nline2\r\n100%done",
        "BAD\nKEY": "should-be-skipped",
    }
    escaped_unit = gw_service.render_systemd_unit(
        port=18790,
        cwd=tmp_path,
        freehand_argv=evil_argv,
        env=evil_env,
        scope="user",
    )
    esc_exec_lines = [ln for ln in escaped_unit.splitlines() if ln.startswith("ExecStart=")]
    assert len(esc_exec_lines) == 1
    assert "%%i" in esc_exec_lines[0] and "%%h" in esc_exec_lines[0]
    assert "\\n" in esc_exec_lines[0] and "\\r" in esc_exec_lines[0]
    # Check no stray unescaped line created after ExecStart=.
    all_lines = escaped_unit.splitlines()
    ex_i = all_lines.index(esc_exec_lines[0])
    assert all_lines[ex_i + 1].startswith("Environment=")

    safe_env_lines = [ln for ln in all_lines if ln.startswith('Environment="SAFE_MULTI=')]
    assert len(safe_env_lines) == 1
    assert safe_env_lines[0] == 'Environment="SAFE_MULTI=line1\\nline2\\r\\n100%%done"'
    assert "BAD" not in escaped_unit
    assert "should-be-skipped" not in escaped_unit
