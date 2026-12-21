"""Tests for AssistantHome bootstrap, local Git versioning, secret .gitignore, 1-turn /veto, and skill discovery."""
from __future__ import annotations

import json
import subprocess
import threading

from fake_providers import FakeChat
from freehand import cli, server, session, usercommands
from freehand.assistant import home as assistant_home
from freehand.gateway.manager import GatewayManager
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.security import ChannelStore


def _tracked_files(home: assistant_home.AssistantHome) -> list[str]:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "ls-files"],
        cwd=home.root,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(line.strip() for line in proc.stdout.splitlines() if line.strip())


def test_bootstrap_idempotent_and_gitignore_excludes_secrets(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    first = home.bootstrap()
    assert first["git_initialized"] is True
    assert first["bootstrap_commit"]
    for name in ("SELF.md", "USER.md", "MEMORY.md", "AUTOBIOGRAPHY.md", "MAP.md", ".gitignore"):
        assert (home.root / name).is_file()
    assert (home.bin_dir / ".gitkeep").is_file()
    assert (home.topics_dir / ".gitkeep").is_file()
    for skill_name in ("problem-solving", "browser-control", "desktop-control", "skill-learning", "self-config"):
        assert (home.skills_dir / skill_name / "SKILL.md").is_file()

    # Customize files; re-bootstrap must not overwrite them.
    home.memory_path.write_text("# MEMORY\n- 2026-12-19: keep me\n", encoding="utf-8")
    second = home.bootstrap()
    assert second["git_initialized"] is False
    assert second["created"] == []
    assert "keep me" in home.memory_path.read_text(encoding="utf-8")

    # Drop secret/runtime files that must NEVER be committed.
    forbidden = (
        "channels.json",
        "daemon.json",
        "web.json",
        "assistant.json",
        "auth_token.txt",
        "my-secret.txt",
        ".env",
        "prod.env",
        "episodes.sqlite",
        "episodes.sqlite-wal",
        "episodes.sqlite-shm",
        "cache.db",
        "state.lock",
        "attachments/a.bin",
        "logs/run.log",
        "sessions/s1/session.json",
        "epochs/epoch-0001.json",
        "workspace/tmp.txt",
    )
    for rel in forbidden:
        target = home.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SECRET_SHOULD_NOT_BE_COMMITTED\n", encoding="utf-8")

    # Also add a real tracked change to trigger a commit.
    skill_md = home.skills_dir / "greet" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("---\nname: greet\ndescription: Say hello\n---\n# Greet\n", encoding="utf-8")
    script = home.bin_dir / "hello.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

    res = home.commit_turn(session_id="sess-1", turn_index=1, timestamp=1_700_000_000.0)
    assert res["committed"] is True
    assert "MEMORY.md" in res["files"]
    assert "skills/greet/SKILL.md" in res["files"]
    assert "bin/hello.sh" in res["files"]

    tracked = _tracked_files(home)
    for rel in forbidden:
        assert rel not in tracked, f"secret/runtime file leaked into git: {rel}"

    # Clean tree produces no duplicate commit.
    clean = home.commit_turn(session_id="sess-1", turn_index=2)
    assert clean["committed"] is False and clean["reason"] == "clean"


def test_unstage_forbidden_blocks_forced_secret_file(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    # Even if .gitignore were edited by hand to drop channels.json, defense-in-depth blocks it.
    home.gitignore_path.write_text("# emptied\n", encoding="utf-8")
    (home.root / "channels.json").write_text('{"token":"nope"}\n', encoding="utf-8")
    (home.root / "my_token_file").write_text("nope\n", encoding="utf-8")
    res = home.commit_turn(session_id="sess-x", turn_index=1)
    assert res["committed"] is True
    assert "channels.json" not in _tracked_files(home)
    assert "my_token_file" not in _tracked_files(home)


def test_veto_dry_run_rollback_and_bootstrap_guard(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    orig_self = home.self_path.read_text(encoding="utf-8")
    orig_mem = home.memory_path.read_text(encoding="utf-8")

    # Initial bootstrap commit cannot be vetoed.
    refused = home.veto_last_turn()
    assert refused["ok"] is False and refused["refused"] is True
    assert refused["reason"] == "initial_commit"

    # Turn 1: modify MEMORY.md, add a file under bin/.
    home.memory_path.write_text(orig_mem + "- 2026-12-19: turn1\n", encoding="utf-8")
    (home.bin_dir / "t1.sh").write_text("#!/bin/sh\necho 1\n", encoding="utf-8")
    c1 = home.commit_turn(session_id="s1", turn_index=1)
    assert c1["committed"] is True

    # Also write an ignored runtime file; veto must leave it untouched.
    secret = home.root / "channels.json"
    secret.write_text('{"owners": {"local": ["u1"]}}\n', encoding="utf-8")

    # Turn 2: modify SELF.md, modify MEMORY.md, add a skill, delete bin/t1.sh.
    home.self_path.write_text(orig_self + "\n# unwanted edit\n", encoding="utf-8")
    home.memory_path.write_text(orig_mem + "- 2026-12-19: unwanted\n", encoding="utf-8")
    bad_skill = home.skills_dir / "bad" / "SKILL.md"
    bad_skill.parent.mkdir(parents=True, exist_ok=True)
    bad_skill.write_text("---\nname: bad\ndescription: bad\n---\n", encoding="utf-8")
    (home.bin_dir / "t1.sh").unlink()
    c2 = home.commit_turn(session_id="s1", turn_index=2)
    assert c2["committed"] is True

    # Dry-run reports the commit & files without altering anything.
    dry = home.veto_last_turn(dry_run=True)
    assert dry["ok"] is True and dry["dry_run"] is True
    assert dry["reverted_commit"] == c2["commit"]
    assert "SELF.md" in dry["files"]
    assert "unwanted edit" in home.self_path.read_text(encoding="utf-8")
    assert bad_skill.exists()

    # Real veto rolls back Turn 2 cleanly and leaves channels.json intact.
    veto1 = home.veto_last_turn()
    assert veto1["ok"] is True and veto1["dry_run"] is False
    assert veto1["target_commit"] == c1["commit"]
    assert home.self_path.read_text(encoding="utf-8") == orig_self
    assert "turn1" in home.memory_path.read_text(encoding="utf-8")
    assert not bad_skill.exists()
    assert (home.bin_dir / "t1.sh").is_file()
    assert secret.is_file() and "u1" in secret.read_text(encoding="utf-8")

    # Second veto rolls back Turn 1 to bootstrap commit.
    veto2 = home.veto_last_turn()
    assert veto2["ok"] is True
    assert home.memory_path.read_text(encoding="utf-8") == orig_mem
    assert not (home.bin_dir / "t1.sh").exists()

    # Third veto refuses to revert the initial bootstrap commit.
    refused2 = home.veto_last_turn()
    assert refused2["ok"] is False and refused2["refused"] is True
    assert refused2["reason"] == "initial_commit"


def test_assistant_skills_discovered_only_when_present(tmp_path):
    # Before assistant home is bootstrapped, skill_dirs does not create or include it.
    assert assistant_home.existing_assistant_skills_dir() is None
    assert not assistant_home._resolve_home_path().exists()
    plain_block = session.context_block(tmp_path, project=False)
    assert "<assistant-context" not in plain_block
    assert "<skills>" not in plain_block

    home = assistant_home.AssistantHome()
    home.bootstrap()
    skill_file = home.skills_dir / "wenyao-notes" / "SKILL.md"
    skill_file.parent.mkdir(parents=True, exist_ok=True)
    skill_file.write_text(
        "---\nname: wenyao-notes\ndescription: Organize Ray field notes\n---\n# Body\n",
        encoding="utf-8",
    )

    found = session.skills(tmp_path, project=False)
    by_name = {s["name"]: s for s in found}
    assert {"problem-solving", "browser-control", "desktop-control", "skill-learning",
            "self-config", "wenyao-notes"} <= set(by_name)
    assert by_name["wenyao-notes"]["path"] == str(skill_file)
    ctx = session.context_block(tmp_path, project=False)
    assert "wenyao-notes: Organize Ray field notes" in ctx
    assert "wenyao-notes" in [c["name"] for c in usercommands.available(tmp_path, project=False)]


def test_cli_history_veto_and_gateway_veto_and_context_injection(tmp_path, capsys):
    mem_cmd = f"echo '- 2026-12-19: fact-alpha' >> '{assistant_home.assistant_home()}/MEMORY.md'"
    srv = FakeChat([
        {"tool_calls": [("bash", {"command": mem_cmd})]},
        {"content": "Saved fact-alpha."},
        {"content": "Follow-up reply."},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    gw = GatewayManager(hub, store=store, adapters={"local": local})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        res1 = local.submit({"text": "Please save fact-alpha", "chat_id": "dm-1", "sender_id": "owner-1"},
                            wait=True, timeout=20)
        assert res1["result"]["status"] == "started"
        # First message carried <assistant-context> inside <context>.
        first_user_msg = srv.requests[0]["messages"][1]["content"]
        assert "<context>" in first_user_msg and "<assistant-context" in first_user_msg
        assert "memory search" in first_user_msg

        # Memory edit was auto-committed to assistant home Git.
        home = assistant_home.AssistantHome()
        assert "fact-alpha" in home.memory_path.read_text(encoding="utf-8")
        hist = home.history(limit=10)
        assert len(hist) >= 2 and hist[0]["files"] == ["MEMORY.md"]

        # Prompt-cache stability: Turn 2 does NOT inject <assistant-context> again or mutate Turn 1 prefix.
        prefix_after_turn1 = json.loads(json.dumps(srv.requests[1]["messages"]))
        res2 = local.submit({"text": "Second question", "chat_id": "dm-1", "sender_id": "owner-1"},
                            wait=True, timeout=20)
        assert res2["result"]["status"] == "started"
        turn2_msgs = srv.requests[2]["messages"]
        assert turn2_msgs[:len(prefix_after_turn1)] == prefix_after_turn1
        assert turn2_msgs[-1]["content"].count("<assistant-context") == 0

        # CLI memory history --json & veto --dry-run --json.
        assert cli.main(["memory", "history", "--limit", "5", "--json"]) == 0
        h_out = json.loads(capsys.readouterr().out)
        assert h_out["count"] >= 2
        assert cli.main(["memory", "veto", "--dry-run", "--json"]) == 0
        d_out = json.loads(capsys.readouterr().out)
        assert d_out["ok"] is True and d_out["dry_run"] is True
        assert "fact-alpha" in home.memory_path.read_text(encoding="utf-8")

        # Gateway /veto reverts the MEMORY.md edit cleanly without calling the LLM.
        before_calls = len(srv.requests)
        v_res = local.submit({"text": "/veto", "chat_id": "dm-1", "sender_id": "owner-1"}, wait=True, timeout=10)
        assert v_res["result"]["status"] == "command"
        assert any(t in v_res["outbox"][-1]["text"] for t in ("Reverted commit", "已回滚提交"))
        assert len(srv.requests) == before_calls
        assert "fact-alpha" not in home.memory_path.read_text(encoding="utf-8")
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_assistant_info_is_strictly_read_only(tmp_path):
    # Calling assistant_info before bootstrap must NOT create episodes.sqlite or .git.
    info = assistant_home.assistant_info(None)
    assert info["memory"]["episodes"] == 0
    assert info["memory"]["git_initialized"] is False
    assert info["memory"]["db_exists"] is False
    root = assistant_home._resolve_home_path()
    assert not (root / ".git").exists()
    assert not (root / "episodes.sqlite").exists()


def test_memory_cli_command_works_under_login_bash():
    cmd = f"{assistant_home.memory_cli_command()} stats --json"
    proc = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"cmd failed ({cmd}): {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert "episodes" in payload
