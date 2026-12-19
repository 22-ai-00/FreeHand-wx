"""Tests for CLI --attach (HTTP + SSE) and env_overrides() custom OpenAI-compatible provider setup."""
from __future__ import annotations

import io
import threading

from fake_providers import FakeChat
from freehand import attach, cli, server, session
from freehand.assistant import home as assistant_home


def test_env_overrides_configures_custom_openai_compatible_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_API_BASE", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("FREEHAND_API_KEY", "ephemeral-test-key")
    monkeypatch.setenv("FREEHAND_MODEL", "custom-model-35b")

    env = session.env_overrides()
    assert env == {
        "api_base": "http://127.0.0.1:9999/v1",
        "model": "custom-model-35b",
        "api_key_env": "FREEHAND_API_KEY",
        "provider": "openai-chat",
    }
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["provider"] == "openai-chat"
    assert cfg["api_base"] == "http://127.0.0.1:9999/v1"
    assert cfg["model"] == "custom-model-35b"
    assert cfg["api_key_env"] == "FREEHAND_API_KEY"
    # Explicit CLI overrides win over env vars.
    overridden = session.new_config(tmp_path, interactive=True, overrides={"model": "override-model"})
    assert overridden["model"] == "override-model"


def test_attach_one_shot_and_commands_share_live_canonical_session(tmp_path):
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": "echo ATTACH_OK"})]},
        {"content": "First attached answer."},
        {"content": "Follow-up answer."},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        client = attach.HubClient(base, hub.token)
        out1, err1 = io.StringIO(), io.StringIO()
        rc = attach.run("", task="Run attach check", client=client, stdout=out1, stderr=err1, timeout=20.0)
        assert rc == 0
        assert "First attached answer." in out1.getvalue()
        assert "ATTACH_OK" in err1.getvalue() or "bash" in err1.getvalue()
        sid = assistant_home.get_canonical_session_id()
        assert sid is not None

        # Follow-up in interactive pipe mode sees prior history and handles /status, /model, /stop, /quit.
        out2, err2 = io.StringIO(), io.StringIO()
        inp2 = io.StringIO("/status\n/model mock-chat-2\nSecond turn please\n/quit\n")
        rc2 = attach.run("", client=client, stdout=out2, stderr=err2, stdin=inp2, timeout=20.0)
        assert rc2 == 0
        text2 = out2.getvalue()
        assert sid in text2
        assert "First attached answer." in text2
        assert "model set to mock-chat-2" in text2
        assert "Follow-up answer." in text2
        assert hub.controller(sid).state()["model"] == "mock-chat-2"
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_attach_steers_busy_session_without_session_busy(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def slow(body):
        entered.set()
        release.wait(timeout=5.0)
        return {"content": "Slow done."}

    srv = FakeChat([slow, {"content": "Steered done."}])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        c = hub.ensure_assistant_session()
        assert c.send("long running", mode="steer") == "started"
        assert entered.wait(timeout=5.0)

        client = attach.HubClient(base, hub.token)
        out, err = io.StringIO(), io.StringIO()
        holder: dict[str, int] = {}

        def run_attach():
            holder["rc"] = attach.run(c.dir.name, task="steer me", client=client, stdout=out, stderr=err, timeout=20.0)

        t = threading.Thread(target=run_attach, daemon=True)
        t.start()
        import time
        deadline = time.time() + 5.0
        while time.time() < deadline and "steered" not in err.getvalue():
            time.sleep(0.05)
        assert "steered into running turn" in err.getvalue()
        release.set()
        t.join(timeout=15.0)
        assert holder.get("rc") == 0
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_cli_first_message_skips_attach_session_id():
    rest, first = cli.first_message(["--attach", "sess-123", "-p", "hi"], {"web", "daemon", "gateway"})
    assert first is None and "--attach" in rest and "sess-123" in rest
