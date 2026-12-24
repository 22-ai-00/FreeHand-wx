"""A resumed session given --model takes the new model's context window, as a new session does."""
from __future__ import annotations

import json
import re

import pytest

from fakes import FakeResponses, call, say
from freehand import cli, session

BIG = "resume-window-big"
SMALL = "resume-window-small"


@pytest.fixture
def two_windows(monkeypatch):
    monkeypatch.setattr(session, "CONTEXT_WINDOWS", {**session.CONTEXT_WINDOWS, BIG: 500_000, SMALL: 272_000})


def test_apply_run_overrides_takes_the_new_models_window(two_windows, isolated_home):
    config = {"model": BIG, "provider": "openai-responses", "context_window": 500_000, "reasoning_effort": "medium",
              "model_defaults": {}, "model_options": {}}
    session.apply_run_overrides(config, {"model": SMALL})
    assert config["model"] == SMALL and config["context_window"] == 272_000


def test_apply_run_overrides_keeps_a_configured_window_for_the_model(two_windows, isolated_home):
    config = {"model": BIG, "provider": "openai-responses", "context_window": 500_000, "reasoning_effort": "medium",
              "model_defaults": {}, "model_options": {SMALL: {"context_window": 120_000}}}
    session.apply_run_overrides(config, {"model": SMALL})
    assert config["context_window"] == 120_000


def test_apply_run_overrides_effort_alone_keeps_the_window(two_windows, isolated_home):
    config = {"model": BIG, "provider": "openai-responses", "context_window": 500_000, "reasoning_effort": "medium",
              "model_defaults": {}, "model_options": {}}
    session.apply_run_overrides(config, {"reasoning_effort": "high"})
    assert config["context_window"] == 500_000 and config["reasoning_effort"] == "high"


def test_effort_only_resume_preserves_an_explicit_level(monkeypatch, isolated_home):
    monkeypatch.setattr(session, "model_efforts", lambda config: ["low", "medium", "high"])
    config = {"model": BIG, "reasoning_effort": "medium", "context_window": 500_000}
    session.apply_run_overrides(config, {"reasoning_effort": "max"})
    assert config == {"model": BIG, "reasoning_effort": "max", "context_window": 500_000}


def test_print_resume_with_model_sends_the_new_models_window(tmp_path, monkeypatch, capsys, two_windows):
    # The harness status note, which carries "context N / WINDOW tokens", follows the bash call of the resumed turn.
    srv = FakeResponses([[call("bash", 1, command="true")], [say("first done")],
                         [call("bash", 2, command="true")], [say("second done")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["--model", BIG, "-p", "first task"]) == 0
        found = session.for_cwd(tmp_path, interactive_only=False)
        assert len(found) == 1
        d = found[0]["path"]
        assert json.loads((d / "config.json").read_text())["context_window"] == 500_000

        assert cli.main(["--resume", d.name, "--model", SMALL, "-p", "second task"]) == 0
    finally:
        srv.close()
    resumed = srv.requests[3]
    assert resumed["model"] == SMALL
    # The note from the first run is still in the transcript; the newest one has the window in use now.
    windows = re.findall(r"/ ([\d,]+) tokens", json.dumps(resumed))
    assert windows[-1] == "272,000" and "500,000" in "".join(windows)


class _Terminal:
    def isatty(self):
        return True


def test_interactive_resume_with_model_takes_the_new_models_window(tmp_path, monkeypatch, two_windows):
    from freehand import ui

    monkeypatch.chdir(tmp_path)
    d = session.create(tmp_path, interactive=True, overrides={"model": BIG})
    seen = {}

    def run(self):
        seen["model"] = self.agent.cfg["model"]
        seen["window"] = self.agent.cfg["context_window"]
        return 0

    monkeypatch.setattr(ui.Interactive, "run", run)
    monkeypatch.setattr("sys.stdin", _Terminal())
    assert cli.main(["--resume", d.name, "--model", SMALL]) == 0
    assert seen == {"model": SMALL, "window": 272_000}
    assert json.loads((d / "config.json").read_text())["model"] == BIG   # for this run only, not saved as the default
