"""Tests for startup context clipping (head+tail MEMORY.md) and budget overflow telemetry."""
from __future__ import annotations

import inspect
import json

from freehand import cli
from freehand.assistant import home as assistant_home
from freehand.assistant import reflection


def test_clip_text_head_mode_line_snap_and_telemetry(tmp_path):
    p = tmp_path / "SELF.md"

    # Under budget and exact boundary stay untouched.
    short = "# SELF\n1. Rule one\n2. Rule two"
    assert assistant_home._clip_text(short, 100, p) == short
    assert assistant_home._clip_text(short, len(short), p) == short

    # Empty / whitespace-only text returns empty with clipped=False.
    text, st = assistant_home._clip_text_with_stats("   \n\t  ", 100, p)
    assert text == "" and st["clipped"] is False and st["total_chars"] == 0

    # limit <= 0 on non-empty text marks clipped=True and returns empty.
    text, st = assistant_home._clip_text_with_stats(short, 0, p)
    assert text == "" and st["clipped"] is True and st["omitted_chars"] == len(short)

    # Multi-line overflow snaps cleanly to newline boundary within trailing window.
    lines = [f"{i}. Directive line number {i:02d} — keep things sharp." for i in range(1, 25)]
    full = "\n".join(lines)
    clipped, st = assistant_home._clip_text_with_stats(full, 420, p, mode="head")
    assert st["clipped"] is True
    assert st["mode"] == "head"
    assert st["total_chars"] == len(full)
    assert st["kept_chars"] <= 420
    assert st["omitted_chars"] == len(full) - st["kept_chars"]
    assert "1. Directive line number 01" in clipped
    assert "24. Directive line number 24" not in clipped
    assert f"kept head {st['kept_chars']}/{len(full)} chars ({st['omitted_chars']} omitted)" in clipped
    assert f"full file: {p}" in clipped
    # Snapped to complete line (no partial trailing line before marker).
    before_marker = clipped.split("\n…[truncated:")[0]
    assert before_marker.endswith("keep things sharp.")

    # Single giant unbroken line still clips cleanly without crashing.
    giant = "x" * 300
    clipped_giant, st_giant = assistant_home._clip_text_with_stats(giant, 100, p, mode="head")
    assert st_giant["clipped"] is True and st_giant["kept_chars"] == 100 and st_giant["omitted_chars"] == 200
    assert clipped_giant.startswith("x" * 100 + "\n…[truncated:")


def test_clip_text_head_tail_preserves_pinned_rules_and_newest_entries(tmp_path):
    p = tmp_path / "MEMORY.md"
    top_block = (
        "# MEMORY — Distilled Durable Facts\n\n"
        "## Hard Boundaries\n"
        "- RED_LINE_TOP_RULE: Never bypass review gates.\n"
    )
    middle_entries = [
        f"- 2026-11-{day:02d}: older historical note #{day:03d} with enough padding to grow file."
        for day in range(1, 31)
    ]
    recent_entries = [
        "- 2026-12-24: RECENT_FACT_DEC24 — shipped v0.2.20.",
        "- 2026-12-25: RECENT_FACT_DEC25 — owner hard red line confirmed.",
    ]
    full = top_block + "\n".join(middle_entries + recent_entries)

    clipped, st = assistant_home._clip_text_with_stats(full, 900, p, mode="head_tail", head_ratio=0.35)
    assert st["clipped"] is True
    assert st["mode"] == "head_tail"
    assert st["total_chars"] == len(full)
    assert st["head_chars"] > 0 and st["tail_chars"] > 0
    assert st["kept_chars"] == st["head_chars"] + st["tail_chars"] <= 900
    assert st["omitted_chars"] == len(full) - st["kept_chars"] > 0

    # Both pinned top rule AND newest chronological facts survive!
    assert "RED_LINE_TOP_RULE" in clipped
    assert "RECENT_FACT_DEC24" in clipped
    assert "RECENT_FACT_DEC25" in clipped
    # Older middle entries were elided.
    assert "older historical note #015" not in clipped
    assert (
        f"…[middle truncated: kept head {st['head_chars']} + tail {st['tail_chars']} "
        f"of {len(full)} chars ({st['omitted_chars']} omitted); full file: {p}]"
    ) in clipped

    # Tail snaps cleanly to line start (starts with "- 2026-").
    tail_section = clipped.split(f"full file: {p}]\n\n", 1)[1]
    assert tail_section.startswith("- 2026-")

    # Edge cases: tiny limits and out-of-range head_ratio clamp cleanly without overlap.
    tiny = "A" * 10 + "M" * 20 + "Z" * 10
    clipped_tiny, st_tiny = assistant_home._clip_text_with_stats(tiny, 10, p, mode="head_tail", head_ratio=0.99)
    assert st_tiny["clipped"] is True
    assert st_tiny["kept_chars"] <= 10
    assert clipped_tiny.startswith("A") and clipped_tiny.endswith("Z")

    clipped_one, st_one = assistant_home._clip_text_with_stats(tiny, 1, p, mode="head_tail")
    assert st_one["clipped"] is True and st_one["mode"] == "head" and st_one["kept_chars"] == 1


def test_context_block_healthy_home_emits_no_warning_and_preserves_signature(tmp_path):
    sig = inspect.signature(assistant_home.AssistantHome.context_block)
    assert sig.parameters["max_file_chars"].default == 4000
    assert sig.parameters["max_memory_chars"].default == 8000

    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    ctx = home.context_block()
    assert "## Startup Context Budget Warning" not in ctx
    assert "truncated" not in ctx


def test_context_block_overflow_uses_head_tail_for_memory_and_emits_warning(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()

    # Overflow SELF.md (head-only) and MEMORY.md (head+tail); keep USER.md and MAP.md small.
    home.self_path.write_text(
        "# SELF\n1. TOP_SELF_RULE\n" + ("self filler line\n" * 60) + "10. TAIL_SELF_DROPPED\n",
        encoding="utf-8",
    )
    home.user_path.write_text("# USER\nConcise owner profile.\n", encoding="utf-8")
    home.map_path.write_text("# MAP\n- [[alpha]]\n", encoding="utf-8")
    home.memory_path.write_text(
        "# MEMORY\n## Hard Boundaries\n- PINNED_BOUNDARY_A\n"
        + "".join(f"- 2026-10-{i:02d}: middle history entry {i:03d} filler text.\n" for i in range(1, 31))
        + "- 2026-12-25: LATEST_DEC25_FACT\n",
        encoding="utf-8",
    )

    ctx = home.context_block(max_file_chars=300, max_memory_chars=600)
    assert "## Startup Context Budget Warning" in ctx
    # Overflowing files listed with their exact clip modes; healthy files omitted from warning.
    warning_block = ctx.split("## Startup Context Budget Warning", 1)[1].split("## SELF.md", 1)[0]
    assert "`SELF.md`:" in warning_block and "head-only" in warning_block
    assert "`MEMORY.md`:" in warning_block and "head+tail" in warning_block
    assert "`USER.md`:" not in warning_block
    assert "`MAP.md`:" not in warning_block

    # SELF.md clipped head-only; MEMORY.md clipped head+tail keeping both top pin and latest fact.
    assert "TOP_SELF_RULE" in ctx
    assert "TAIL_SELF_DROPPED" not in ctx
    assert "PINNED_BOUNDARY_A" in ctx
    assert "LATEST_DEC25_FACT" in ctx
    assert "middle history entry 015" not in ctx


def test_context_budget_status_readonly_and_accurate(tmp_path):
    missing_root = tmp_path / "does-not-exist"
    missing_home = assistant_home.AssistantHome(missing_root)
    status_missing = missing_home.context_budget_status()
    assert not missing_root.exists()  # strictly read-only
    assert status_missing["any_clipped"] is False
    assert status_missing["clipped_files"] == []
    assert all(info["exists"] is False for info in status_missing["files"].values())

    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    home.self_path.write_text("S" * 180, encoding="utf-8")      # 90% of 200 -> near_limit
    home.user_path.write_text("U" * 50, encoding="utf-8")       # 25% of 200 -> healthy
    home.map_path.write_text("M" * 260, encoding="utf-8")       # > 200 -> clipped
    home.memory_path.write_text("R" * 550, encoding="utf-8")    # > 400 -> clipped

    st = home.context_budget_status(max_file_chars=200, max_memory_chars=400, warn_ratio=0.85)
    assert st["any_clipped"] is True
    assert st["clipped_files"] == ["MAP.md", "MEMORY.md"]
    assert st["near_limit_files"] == ["SELF.md"]
    assert st["files"]["MAP.md"]["overflow_chars"] == 60
    assert st["files"]["MAP.md"]["clip_mode"] == "head"
    assert st["files"]["MEMORY.md"]["overflow_chars"] == 150
    assert st["files"]["MEMORY.md"]["clip_mode"] == "head_tail"
    assert st["files"]["SELF.md"]["near_limit"] is True and st["files"]["SELF.md"]["clipped"] is False
    assert st["files"]["USER.md"]["near_limit"] is False and st["files"]["USER.md"]["clipped"] is False


def test_reflection_prompt_includes_budget_rule_and_dynamic_overflow_alert(tmp_path):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    ctx = {"date": "2026-12-25", "week": "2026-W52", "episodes": [], "workers": [], "journals": [], "ideas": []}

    zh_ok = reflection.build_reflection_prompt("daily", home, ctx, lang="zh")
    en_ok = reflection.build_reflection_prompt("daily", home, ctx, lang="en")
    assert "4000" in zh_ok and "8000" in zh_ok
    assert "启动上下文超限告警" not in zh_ok
    assert "4000" in en_ok and "8000" in en_ok
    assert "Startup context overflow alert" not in en_ok

    # Now overflow MEMORY.md beyond default 8000 chars.
    home.memory_path.write_text("# MEMORY\n" + ("- 2026-12-25: durable fact padding line.\n" * 260), encoding="utf-8")
    zh_over = reflection.build_reflection_prompt("daily", home, ctx, lang="zh")
    en_over = reflection.build_reflection_prompt("daily", home, ctx, lang="en")
    assert "启动上下文超限告警" in zh_over and "`MEMORY.md`" in zh_over
    assert "Startup context overflow alert" in en_over and "`MEMORY.md`" in en_over


def test_cli_memory_stats_reports_startup_context_telemetry(tmp_path, capsys):
    home = assistant_home.AssistantHome(tmp_path / "ray-home")
    home.bootstrap()
    home.memory_path.write_text("# MEMORY\n" + ("- 2026-12-25: overflowing entry line.\n" * 260), encoding="utf-8")

    rc = cli.main(["memory", "--home", str(home.root), "stats", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    sc = payload["startup_context"]
    assert sc["any_clipped"] is True
    assert sc["clipped_files"] == ["MEMORY.md"]
    assert sc["files"]["MEMORY.md"]["clip_mode"] == "head_tail"
    assert sc["files"]["MEMORY.md"]["overflow_chars"] > 0

    rc2 = cli.main(["memory", "--home", str(home.root), "stats"])
    assert rc2 == 0
    text_out = capsys.readouterr().out
    assert "Startup context:" in text_out
    assert "MEMORY.md" in text_out and "[CLIPPED]" in text_out
    assert "Warning: startup context clipped" in text_out
