"""Unit tests for Feishu Card JSON 2.0 rendering, table-aware chunking, image uploads, and fallback."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from freehand.gateway import feishu_card as feishu_card_mod
from freehand.gateway.adapters import feishu as feishu_mod
from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    PROCESS_ELEMENT_ID,
    STATUS_ELEMENT_ID,
    STREAM_ELEMENT_ID,
    build_collapsible_process_panel,
    build_cot_card_spec,
    build_cot_timeline_markdown,
    build_final_turn_card,
    build_live_patch_card,
    build_live_process_markdown,
    build_live_turn_card_spec,
    build_markdown_card,
    build_safe_markdown_card,
    build_streaming_card_spec,
    clean_card_summary,
    format_cot_card_title,
    format_live_status_markdown,
    has_markdown_formatting,
    protect_markdown_urls,
)
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.types import Attachment, OutboundMessage

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XkAAAAASUVORK5CYII="
)


def _make_png(path: Path, tag: bytes) -> bytes:
    """Create a tiny valid-looking PNG file with unique trailing bytes for distinct hashes."""
    data = _PNG_1X1 + tag
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _make_fake_channel(
    *,
    create_results: list[tuple[bool, int, str, str]] | None = None,
    reply_results: list[tuple[bool, int, str, str]] | None = None,
    image_fail: bool = False,
):
    sent: list[tuple[str, str, dict[str, object], str | None]] = []
    uploads: list[bytes] = []
    c_queue = list(create_results or [])
    r_queue = list(reply_results or [])

    class _FakeChannel:
        async def send(self, _to: str, payload: dict[str, object], opts: dict[str, object] | None = None):
            reply_to = str((opts or {}).get("reply_to") or "") or None
            action = "reply" if reply_to else "create"
            if "card" in payload:
                msg_type = "interactive"
                content = payload["card"]
            elif "text" in payload:
                msg_type = "text"
                content = {"text": payload["text"]}
            elif "image" in payload:
                msg_type = "image"
                content = {"image_key": payload["image"]["source"]}
            else:
                msg_type = "file"
                content = payload
            sent.append((action, msg_type, content, reply_to))
            queue = r_queue if action == "reply" else c_queue
            if queue:
                ok, code, msg, mid = queue.pop(0)
            else:
                ok, code, msg, mid = (True, 0, "ok", f"om_{len(sent)}")
            if ok:
                return SimpleNamespace(success=True, message_id=mid, error=None, raw={"code": 0, "msg": msg})
            return SimpleNamespace(
                success=False,
                message_id=None,
                error=SimpleNamespace(raw_code=code, hint=msg, code="format_error"),
                raw={"code": code, "msg": msg},
            )

        async def upload_media(self, source, *, kind: str, file_name: str = ""):
            payload = source.buffer
            uploads.append(payload)
            if image_fail:
                raise RuntimeError("upload rejected")
            digest = hashlib.sha256(payload).hexdigest()[:8]
            return f"img_v3_{digest}"

    return _FakeChannel(), sent, uploads


def test_screenshot_like_table_uploads_dedups_and_avoids_plain_fallback(tmp_path):
    names = [
        ("钩子封面", "hook", "01-hook.png"),
        ("痛点对比", "pain", "02-pain.png"),
        ("方案流程", "flow", "03-flow.png"),
        ("效果截图", "demo", "04-demo.png"),
        ("数据结果", "stats", "05-stats.png"),
        ("行动引导", "cta", "06-cta.png"),
    ]
    paths: list[Path] = []
    first_bytes = b""
    for idx, (_, _, fname) in enumerate(names):
        p = tmp_path / "shots" / fname
        blob = _make_png(p, f"img-{idx}".encode())
        paths.append(p)
        if idx == 0:
            first_bytes = blob

    rows = [
        f"| **{label}** | ![{alt}]({p}) | {idx + 1} | `{fname}` |"
        for idx, ((label, alt, fname), p) in enumerate(zip(names, paths))
    ]
    # Duplicate reference to 01-hook.png must be deduplicated (uploaded once, emitted once).
    rows.append(f"| 复核封面 | ![hook]({paths[0]}) | 7 | `01-hook.png` |")
    text = (
        "**工具**: `playwright`\n\n"
        "| 环节 | 预览 | 序号 | 文件 |\n"
        "|---|:---:|---:|---|\n"
        + "\n".join(rows)
    )

    # Table-only and image-only detection.
    assert has_markdown_formatting("| A | B |\n|---|---|\n| 1 | 2 |") is True
    assert has_markdown_formatting(f"![hook]({paths[0]})") is True
    assert has_markdown_formatting("plain text | not a table") is False

    channel, sent, uploads = _make_fake_channel()
    adapter = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret", "resolve_dirs": [str(tmp_path)]},
        channel=channel,
    )
    try:
        mid = adapter.send(
            OutboundMessage(
                chat_id="oc_demo",
                text=text,
                reply_to="om_user",
                attachments=[Attachment(kind="image", name="01-hook.png", mime="image/png", data=first_bytes)],
            )
        )
    finally:
        adapter.stop()
    assert mid == "om_1"
    # Zero fallback to plain text and zero duplicate standalone image message for already-embedded PNG.
    assert len(sent) == 1
    action, msg_type, card, reply_to = sent[0]
    assert action == "reply" and msg_type == "interactive" and reply_to == "om_user"
    assert len(uploads) == 6
    assert card["schema"] == "2.0"

    serialized = json.dumps(card, ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert "01-hook.png" not in serialized or "`01-hook.png`" in serialized

    elements = card["body"]["elements"]
    assert elements[0]["tag"] == "markdown"
    assert "**工具**" in elements[0]["content"] and "`playwright`" in elements[0]["content"]

    tables = [el for el in elements if el["tag"] == "table"]
    assert len(tables) == 1
    table = tables[0]
    assert table["page_size"] == 7
    assert [c["horizontal_align"] for c in table["columns"]] == ["left", "center", "right", "left"]
    assert [c["display_name"] for c in table["columns"]] == ["环节", "预览", "序号", "文件"]
    assert table["rows"][0]["col_1"] == "🖼️ hook"
    assert table["rows"][6]["col_1"] == "🖼️ hook"
    for row in table["rows"]:
        assert str(tmp_path) not in json.dumps(row, ensure_ascii=False)

    imgs = [el for el in elements if el["tag"] == "img"]
    assert len(imgs) == 6
    for (label, alt, _), img_el in zip(names, imgs):
        assert img_el["img_key"].startswith("img_v3_")
        assert img_el["preview"] is True
        assert img_el["mode"] == "fit_horizontal"
        assert img_el["title"] == {"tag": "plain_text", "content": f"{label} · {alt}"}


def test_image_edge_cases_sanitization_security_and_cap(tmp_path, monkeypatch):
    valid_dir = tmp_path / "workspace"
    valid_png = valid_dir / "nested" / "dir (1)" / "my shot.png"
    _make_png(valid_png, b"space-png")
    rel_png = valid_dir / "rel.jpg"
    _make_png(rel_png, b"rel-jpg")
    outside_png = tmp_path / "escape.png"
    _make_png(outside_png, b"outside")
    empty_png = valid_dir / "empty.png"
    empty_png.write_bytes(b"")
    text_file = valid_dir / "notes.txt"
    text_file.write_text("not an image", encoding="utf-8")
    big_png = valid_dir / "big.png"
    _make_png(big_png, b"x" * 2048)
    subdir = valid_dir / "folder.png"
    subdir.mkdir()

    monkeypatch.setattr(feishu_mod, "MAX_IMAGE_BYTES", 512)

    seen_uploads: list[bytes] = []

    def uploader(data: bytes) -> str | None:
        seen_uploads.append(data)
        return f"img_v3_u{len(seen_uploads)}"

    file_uri = f"file://{quote(str(valid_png))}"
    md = "\n".join([
        f"![missing]({valid_dir / 'missing.png'})",
        f"![folder]({subdir})",
        f"![txt]({text_file})",
        f"![empty]({empty_png})",
        f"![big]({big_png})",
        "![escape](../escape.png)",
        "![remote](https://example.com/pic.png)",
        "![existing](img_v3_already_uploaded)",
        f"![space](<{valid_png}>)",
        f"![uri]({file_uri})",
        "![rel](rel.jpg)",
        "inline `![code](/tmp/literal.png)` stays literal",
    ])
    card = build_markdown_card(md, image_uploader=uploader, resolve_dirs=[valid_dir], max_images=12)
    serialized = json.dumps(card, ensure_ascii=False)
    assert str(valid_dir) not in serialized
    assert str(outside_png) not in serialized

    assert "[图片: missing]" in serialized
    assert "[图片: folder]" in serialized
    assert "[图片: txt]" in serialized
    assert "[图片: empty]" in serialized
    assert "[图片: big]" in serialized
    assert "[图片: escape]" in serialized
    assert "[remote](https://example.com/pic.png)" in serialized
    assert "`![code](/tmp/literal.png)`" in serialized

    # Only valid_png (deduped between angle-bracket path and file:// URI) and rel_png upload.
    assert len(seen_uploads) == 2
    img_keys = [el["img_key"] for el in card["body"]["elements"] if el["tag"] == "img"]
    assert img_keys == ["img_v3_already_uploaded", "img_v3_u1", "img_v3_u2"]

    # Safe degraded card sanitizes even existing img_v3 keys and keeps single markdown element.
    safe_card = build_safe_markdown_card(md)
    assert len(safe_card["body"]["elements"]) == 1
    assert safe_card["body"]["elements"][0]["tag"] == "markdown"
    assert "[图片: existing]" in safe_card["body"]["elements"][0]["content"]
    assert str(valid_dir) not in json.dumps(safe_card, ensure_ascii=False)

    # max_images cap limits uploaded native image elements.
    cap_uploads: list[bytes] = []
    cap_imgs = [valid_dir / f"c{i}.png" for i in range(4)]
    for i, p in enumerate(cap_imgs):
        _make_png(p, f"cap-{i}".encode())
    cap_md = "\n".join(f"![c{i}]({p})" for i, p in enumerate(cap_imgs))
    cap_card = build_markdown_card(
        cap_md,
        image_uploader=lambda d: (cap_uploads.append(d), f"img_v3_c{len(cap_uploads)}")[1],
        max_images=2,
    )
    assert len(cap_uploads) == 2
    assert sum(1 for el in cap_card["body"]["elements"] if el["tag"] == "img") == 2
    cap_ser = json.dumps(cap_card, ensure_ascii=False)
    assert "[图片: c2]" in cap_ser and "[图片: c3]" in cap_ser


def test_uploader_exception_and_missing_read_sanitize_cleanly(tmp_path):
    p = tmp_path / "shot.png"
    _make_png(p, b"fail")

    def boom(_data: bytes) -> str | None:
        raise RuntimeError("boom")

    card = build_markdown_card(f"![shot]({p})", image_uploader=boom)
    ser = json.dumps(card, ensure_ascii=False)
    assert str(tmp_path) not in ser
    assert "[图片: shot]" in ser


def test_table_limits_escaped_pipes_and_optional_outer_pipes():
    # Optional outer pipes and escaped pipe inside cell.
    md = "Key | Value\n---|---\nfoo \\| bar | baz"
    card = build_markdown_card(md)
    tables = [el for el in card["body"]["elements"] if el["tag"] == "table"]
    assert len(tables) == 1
    assert tables[0]["rows"][0] == {"col_0": "foo | bar", "col_1": "baz"}

    # >5 tables: first 5 are native, tables 6-7 convert cleanly to bullet lists.
    many_tables = "\n\n".join(
        f"## T{i}\n| ColA | ColB |\n|---|---|\n| a{i} | b{i} |"
        for i in range(1, 8)
    )
    many_card = build_markdown_card(many_tables)
    native = [el for el in many_card["body"]["elements"] if el["tag"] == "table"]
    assert len(native) == 5
    full_ser = json.dumps(many_card, ensure_ascii=False)
    assert "|---|" not in full_ser
    assert "- **ColA**: a6 · **ColB**: b6" in full_ser
    assert "- **ColA**: a7 · **ColB**: b7" in full_ser

    # >50 columns: converts cleanly to bullet list with zero raw table pipes.
    cols = [f"C{i}" for i in range(52)]
    wide_md = "| " + " | ".join(cols) + " |\n|" + "---|" * 52 + "\n| " + " | ".join(f"v{i}" for i in range(52)) + " |"
    wide_card = build_markdown_card(wide_md)
    assert not any(el["tag"] == "table" for el in wide_card["body"]["elements"])
    wide_ser = json.dumps(wide_card, ensure_ascii=False)
    assert "|---|" not in wide_ser
    assert "**C0**: v0" in wide_ser and "**C51**: v51" in wide_ser


def test_fenced_code_blocks_headings_and_rules(tmp_path):
    p = tmp_path / "inside.png"
    _make_png(p, b"code")
    uploaded: list[bytes] = []
    md = "\n".join([
        "# Main Title",
        "## Sub Title",
        "### Third Title",
        "---",
        "```markdown",
        "# Not Heading",
        "---",
        "| A | B |",
        "|---|---|",
        f"| 1 | ![img]({p}) |",
        "```",
        "***",
        "~~~text",
        "## Also Code",
        f"![tilde]({p})",
        "~~~",
        "___",
    ])
    card = build_markdown_card(md, image_uploader=lambda d: (uploaded.append(d), "img_v3_x")[1])
    assert uploaded == []
    elems = card["body"]["elements"]
    headings = [el for el in elems if el.get("text_size", "").startswith("heading-")]
    assert [(el["text_size"], el["content"]) for el in headings] == [
        ("heading-1", "**Main Title**"),
        ("heading-2", "**Sub Title**"),
        ("heading-3", "**Third Title**"),
    ]
    assert sum(1 for el in elems if el["tag"] == "hr") == 3
    assert not any(el["tag"] in ("table", "img") for el in elems)
    md_text = "\n".join(el["content"] for el in elems if el["tag"] == "markdown" and "text_size" not in el)
    assert f"![img]({p})" in md_text
    assert f"![tilde]({p})" in md_text
    assert "|---|---|" in md_text
    assert "# Not Heading" in md_text
    assert "## Also Code" in md_text


def test_table_aware_chunking_keeps_tables_intact_and_repeats_header_when_huge():
    small_table = "| Name | Value |\n|---|---|\n| alpha | 1 |\n| beta | 2 |\n| gamma | 3 |"
    text = ("intro sentence\n" * 4) + small_table + "\noutro line"
    chunks = chunk_markdown(text, limit=95)
    assert all(len(c) <= 95 for c in chunks)
    assert any(small_table in c for c in chunks)

    # Huge table exceeding limit keeps header+separator intact and repeats them on continuation chunks.
    huge_rows = [f"| row_{i:02d} | value_{i:02d} |" for i in range(12)]
    huge_table = "| Name | Value |\n|---|---|\n" + "\n".join(huge_rows)
    huge_chunks = chunk_markdown(huge_table, limit=95)
    assert len(huge_chunks) >= 2
    assert all(len(c) <= 95 for c in huge_chunks)
    for chunk in huge_chunks:
        assert chunk.startswith("| Name | Value |\n|---|---|")

    # Inline triple-backtick code span must not open a fenced block around a table.
    inline_then_table = "Use ```inline``` here\n\n" + small_table
    inline_chunks = chunk_markdown(inline_then_table, limit=95)
    assert all(len(c) <= 95 for c in inline_chunks)
    assert any(small_table in c for c in inline_chunks)


def test_diagnostics_and_three_tier_fallback(tmp_path, caplog):
    p = tmp_path / "shot.png"
    _make_png(p, b"fb")
    md = f"**Title**\n\n| 环节 | 预览 |\n|---|---|\n| 钩子 | ![hook]({p}) |"
    secret_marker = "super-secret-value-not-logged"

    # Tier 1 fails -> Tier 2 safe degraded card succeeds with warning logged and no secret/body leak.
    channel2, sent2, _ = _make_fake_channel(
        create_results=[
            (False, 230099, "invalid card element", ""),
            (True, 0, "ok", "om_tier2"),
        ]
    )
    ad2 = FeishuAdapter(
        {"app_id": "test_id", "app_secret": secret_marker},
        channel=channel2,
    )
    try:
        with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
            mid2 = ad2.send(OutboundMessage(chat_id="oc_1", text=md))
    finally:
        ad2.stop()
    assert mid2 == "om_tier2"
    assert [mtype for _, mtype, _, _ in sent2] == ["interactive", "interactive"]
    tier2_card = sent2[1][2]
    assert tier2_card["schema"] == "2.0"
    assert len(tier2_card["body"]["elements"]) == 1
    assert tier2_card["body"]["elements"][0]["tag"] == "markdown"
    tier2_text = tier2_card["body"]["elements"][0]["content"]
    assert "|---|" not in tier2_text
    assert str(tmp_path) not in tier2_text
    assert "[图片: hook]" in tier2_text
    assert "- **环节**: 钩子 · **预览**: [图片: hook]" in tier2_text
    assert any("230099" in r.message and "invalid card element" in r.message for r in caplog.records)
    assert all(secret_marker not in r.message and "钩子" not in r.message for r in caplog.records)

    # Tier 1 + Tier 2 fail -> Tier 3 plain text succeeds.
    caplog.clear()
    channel3, sent3, _ = _make_fake_channel(
        create_results=[
            (False, 230099, "tier1 fail", ""),
            (False, 230099, "tier2 fail", ""),
            (True, 0, "ok", "om_tier3"),
        ]
    )
    ad3 = FeishuAdapter(
        {"app_id": "test_id", "app_secret": secret_marker},
        channel=channel3,
    )
    try:
        with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
            mid3 = ad3.send(OutboundMessage(chat_id="oc_1", text=md))
    finally:
        ad3.stop()
    assert mid3 == "om_tier3"
    assert [mtype for _, mtype, _, _ in sent3] == ["interactive", "interactive", "text"]
    assert sent3[2][2] == {"text": md}
    assert len([r for r in caplog.records if "message.create failed" in r.message]) == 2


def test_protect_markdown_urls_wraps_bare_underscore_urls_and_preserves_safe_constructs():
    assert feishu_card_mod.protect_markdown_urls is protect_markdown_urls
    oauth = "https://accounts.feishu.cn/accounts/page/global/device/verify?flow_id=abc_123&user_code=XYZ-789"
    # Bare URLs with underscores wrapped cleanly, preserving surrounding prose and punctuation.
    assert protect_markdown_urls(oauth) == f"[{oauth}]({oauth})"
    assert protect_markdown_urls(f"请打开{oauth}。") == f"请打开[{oauth}]({oauth})。"
    assert protect_markdown_urls(f"See ({oauth}).") == f"See ([{oauth}]({oauth}))."
    assert protect_markdown_urls(f"（{oauth}），完成授权") == f"（[{oauth}]({oauth})），完成授权"
    assert protect_markdown_urls(f"**{oauth}**") == f"**[{oauth}]({oauth})**"
    assert (
        protect_markdown_urls("查看 https://example.com/my_page 和 foo_bar")
        == "查看 [https://example.com/my_page](https://example.com/my_page) 和 foo_bar"
    )

    # Balanced parentheses inside URL are preserved and percent-encoded in Markdown destination.
    wiki = "https://en.wikipedia.org/wiki/Foo_(bar_baz)"
    assert (
        protect_markdown_urls(f"Ref: {wiki}.")
        == f"Ref: [{wiki}](https://en.wikipedia.org/wiki/Foo_%28bar_baz%29)."
    )

    # Square brackets inside URL are escaped in label and idempotent on re-run.
    bracket_url = "https://example.com/api?filter[a_b]=1"
    protected_bracket = protect_markdown_urls(bracket_url)
    assert protected_bracket == r"[https://example.com/api?filter\[a_b\]=1](https://example.com/api?filter[a_b]=1)"
    assert protect_markdown_urls(protected_bracket) == protected_bracket

    # URLs without underscores remain untouched.
    plain_url = "https://example.com/auth?flow=abc&code=123"
    assert protect_markdown_urls(f"Open {plain_url}.") == f"Open {plain_url}."

    # Existing Markdown links, images, code spans, fences, autolinks, HTML tags, ref defs, and prefixes stay verbatim.
    preserved_cases = [
        f"[点击打开授权页面]({oauth})",
        f"[{oauth}]({oauth})",
        f"[![img](https://example.com/a_b.png)]({oauth})",
        "![alt](https://example.com/a_b.png)",
        f"`{oauth}`",
        f"``code with {oauth} inside``",
        f"<{oauth}>",
        f'<a href="{oauth}">授权</a>',
        f"[oauth]: {oauth}",
        f"foo{oauth}",
        "git+https://github.com/org/my_repo.git",
        f"```text\n{oauth}\n```",
        f"~~~\n{oauth}\n~~~",
    ]
    for case in preserved_cases:
        assert protect_markdown_urls(case) == case

    # Idempotency across mixed multi-line Markdown.
    mixed = "\n".join([
        f"- 裸链接：{oauth}",
        f"- 已包裹：[授权]({oauth})",
        "```text",
        oauth,
        "```",
    ])
    once = protect_markdown_urls(mixed)
    assert once == "\n".join([
        f"- 裸链接：[{oauth}]({oauth})",
        f"- 已包裹：[授权]({oauth})",
        "```text",
        oauth,
        "```",
    ])
    assert protect_markdown_urls(once) == once


def test_feishu_cards_and_adapter_protect_bare_underscore_urls():
    oauth = "https://accounts.feishu.cn/accounts/page/global/device/verify?flow_id=abc_123&user_code=XYZ-789"
    md = "\n".join([
        f"# 授权 {oauth}",
        f"**请点击**：{oauth}。",
        f"参考：`{oauth}`",
        "",
        "| 项 | 链接 |",
        "|---|---|",
        f"| 设备授权 | {oauth}<br>备用 https://example.com/a_b |",
        "",
        "```text",
        oauth,
        "```",
    ])

    card = build_markdown_card(md)
    elems = card["body"]["elements"]
    heading = next(el for el in elems if el.get("text_size") == "heading-1")
    assert heading["content"] == f"**授权 [{oauth}]({oauth})**"

    body_mds = [el["content"] for el in elems if el["tag"] == "markdown" and "text_size" not in el]
    joined_body = "\n".join(body_mds)
    assert f"**请点击**：[{oauth}]({oauth})。" in joined_body
    assert f"参考：`{oauth}`" in joined_body
    assert f"```text\n{oauth}\n```" in joined_body

    table = next(el for el in elems if el["tag"] == "table")
    assert table["rows"][0]["col_1"] == (
        f"[{oauth}]({oauth})\n备用 [https://example.com/a_b](https://example.com/a_b)"
    )

    # Safe degraded card (Tier 2) also protects bare underscore URLs while keeping fenced code untouched.
    safe_card = build_safe_markdown_card(md)
    safe_content = safe_card["body"]["elements"][0]["content"]
    assert f"**请点击**：[{oauth}]({oauth})。" in safe_content
    assert f"```text\n{oauth}\n```" in safe_content

    # Plain-text messages (no Markdown) stay msg_type=text without injecting Markdown link syntax.
    channel_plain, sent_plain, _ = _make_fake_channel()
    adapter_plain = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret"},
        channel=channel_plain,
    )
    plain_text = f"请打开授权链接：{oauth}"
    try:
        assert adapter_plain.send(OutboundMessage(chat_id="oc_1", text=plain_text)) == "om_1"
    finally:
        adapter_plain.stop()
    assert sent_plain[0][1] == "text"
    assert sent_plain[0][2] == {"text": plain_text}

    # Markdown messages use interactive card with protected URL; Tier 3 fallback keeps raw chunk.
    channel_fb, sent_fb, _ = _make_fake_channel(
        create_results=[
            (False, 230099, "tier1 fail", ""),
            (False, 230099, "tier2 fail", ""),
            (True, 0, "ok", "om_tier3"),
        ]
    )
    adapter_fb = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret"},
        channel=channel_fb,
    )
    md_msg = f"**授权链接**：{oauth}"
    try:
        assert adapter_fb.send(OutboundMessage(chat_id="oc_1", text=md_msg)) == "om_tier3"
    finally:
        adapter_fb.stop()
    assert sent_fb[0][1] == "interactive"
    assert f"[{oauth}]({oauth})" in sent_fb[0][2]["body"]["elements"][0]["content"]
    assert sent_fb[1][1] == "interactive"
    assert f"[{oauth}]({oauth})" in sent_fb[1][2]["body"]["elements"][0]["content"]
    assert sent_fb[2][1] == "text"
    assert sent_fb[2][2] == {"text": md_msg}

    # Progress card PATCH (edit) also protects bare underscore URLs via update_card.
    patched: list[tuple[str, dict[str, object]]] = []

    class _PatchChannel:
        async def update_card(self, message_id: str, card_payload: dict[str, object]):
            patched.append((message_id, card_payload))
            return SimpleNamespace(success=True, code=0, msg="ok")

    adapter_patch = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret"},
        channel=_PatchChannel(),
    )
    try:
        assert adapter_patch.edit("oc_1", "om_prog", f"正在等待授权：{oauth}") is True
    finally:
        adapter_patch.stop()
    assert len(patched) == 1
    assert patched[0][0] == "om_prog"
    assert f"[{oauth}]({oauth})" in patched[0][1]["body"]["elements"][0]["content"]


def test_feishu_streaming_and_turn_cards_protect_bare_underscore_urls():
    oauth = "https://accounts.feishu.cn/accounts/page/global/device/verify?flow_id=abc_123&user_code=XYZ-789"
    bracket_url = "https://example.com/api?filter[a_b]=1"

    # Streaming CardKit spec & live PATCH card protect body while keeping clean plain summary.
    spec = build_streaming_card_spec(f"请打开 {bracket_url}")
    assert spec["body"]["elements"][0]["content"] == (
        r"请打开 [https://example.com/api?filter\[a_b\]=1](https://example.com/api?filter[a_b]=1)"
    )
    assert spec["config"]["summary"]["content"] == f"请打开 {bracket_url}"

    patch_card = build_live_patch_card(f"授权链接：{oauth}")
    assert patch_card["body"]["elements"][0]["content"] == f"授权链接：[{oauth}]({oauth})"
    assert patch_card["config"]["summary"]["content"] == f"授权链接：{oauth}"

    # Collapsible process panel protects bare underscore URLs in reasoning/steps.
    panel = build_collapsible_process_panel(
        steps=[{"name": "auth", "summary": f"open {oauth}", "status": "done"}],
        reasoning_text="check https://example.com/a_b_c",
        elapsed_s=1.2,
    )
    panel_md = panel["elements"][0]["content"]
    assert "[https://example.com/a_b_c](https://example.com/a_b_c)" in panel_md

    # build_final_turn_card protects card elements while keeping raw chunks for Tier-3 fallback.
    raw_answer = f"**请授权**：{oauth}"
    cards, chunks = build_final_turn_card(raw_answer, process_panel=panel, footer_text="已完成")
    assert chunks == [raw_answer]
    md_elems = [el["content"] for el in cards[0]["body"]["elements"] if el.get("tag") == "markdown"]
    assert any(f"**请授权**：[{oauth}]({oauth})" in content for content in md_elems)

    # Adapter streaming lifecycle (create_turn_card -> update_turn_card -> finalize_turn_card) protects URLs.
    stream_events: list[tuple[str, object]] = []

    class _StreamingChannel:
        async def create_card_instance(self, spec_payload: dict[str, object]) -> str:
            stream_events.append(("create_card", spec_payload))
            return "card_1"

        async def send_card_by_reference(self, _chat_id: str, card_id: str, **_kwargs):
            stream_events.append(("send_ref", card_id))
            return SimpleNamespace(success=True, message_id="om_stream_1", error=None, raw={"code": 0})

        async def update_card_element_content(self, card_id: str, element_id: str, content: str, seq: int):
            stream_events.append(("stream_elem", (card_id, element_id, content, seq)))
            return SimpleNamespace(success=True, error=None, raw={"code": 0})

        async def finish_streaming_card(self, card_id: str, seq: int):
            stream_events.append(("finish", (card_id, seq)))
            return SimpleNamespace(success=True, error=None, raw={"code": 0})

        async def update_card(self, message_id: str, card_payload: dict[str, object]):
            stream_events.append(("update_card", (message_id, card_payload)))
            return SimpleNamespace(success=True, error=None, raw={"code": 0})

    adapter = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret"},
        channel=_StreamingChannel(),
    )
    try:
        handle = adapter.run_async(adapter.create_turn_card("oc_1", f"等待授权：{oauth}", card_style="live"))
        assert handle is not None and handle["mode"] == "cardkit"
        adapter.run_async(adapter.update_turn_card(handle, f"请点击：{oauth}"))
        delivered = adapter.run_async(
            adapter.finalize_turn_card(handle, answer_md=raw_answer, chat_id="oc_1")
        )
    finally:
        adapter.stop()

    assert delivered == ["om_stream_1"]
    create_payload = next(val for kind, val in stream_events if kind == "create_card")
    stream_el = next(el for el in create_payload["body"]["elements"] if el.get("element_id") == STREAM_ELEMENT_ID)
    assert stream_el["content"] == f"等待授权：[{oauth}]({oauth})"
    elem_update = next(val for kind, val in stream_events if kind == "stream_elem")
    assert elem_update[1] == STREAM_ELEMENT_ID
    assert elem_update[2] == f"请点击：[{oauth}]({oauth})"
    final_mid, final_card = next(val for kind, val in stream_events if kind == "update_card")
    assert final_mid == "om_stream_1"
    assert final_card["body"]["elements"][0]["content"] == f"**请授权**：[{oauth}]({oauth})"

    # Compact live turn card helpers protect bare underscore URLs and strip <font> tags from summary.
    status_zh = format_live_status_markdown(tool_count=2, running_tool="bash", lang="zh")
    assert "<font color='grey'>" in status_zh and "🛠 已调用 2 次工具 · 正在执行 bash" in status_zh
    status_en = format_live_status_markdown(tool_count=1, lang="en")
    assert "🛠 1 tool called" in status_en
    status_url = format_live_status_markdown(retry_text=f"retry {oauth}", lang="zh")
    proc_md = build_live_process_markdown(
        tool_steps=[{"name": "auth", "summary": f"open {oauth}", "status": "done"}],
        reasoning_text=f"check {oauth}",
        lang="zh",
    )
    assert f"[{oauth}]({oauth})" in proc_md
    live_spec = build_live_turn_card_spec(
        streaming=True,
        status_text=status_url,
        process_md=proc_md,
        answer_md=f"正打开 {oauth}",
        stop_value={"ray_action": "stop_turn", "chat_id": "oc_1", "turn_token": "tok_1"},
        lang="zh",
    )
    assert live_spec["schema"] == "2.0" and live_spec["config"]["streaming_mode"] is True
    assert "<font" not in live_spec["config"]["summary"]["content"]
    row1, row2, row3 = live_spec["body"]["elements"]
    assert row1["tag"] == "column_set" and row1["flex_mode"] == "none"
    panel_el = row1["columns"][0]["elements"][0]
    assert panel_el["tag"] == "collapsible_panel" and panel_el["expanded"] is False
    assert "border" not in panel_el
    assert panel_el["header"]["title"]["content"] == "执行中"
    assert panel_el["header"]["icon_position"] == "follow_text"
    assert panel_el["elements"][0]["element_id"] == PROCESS_ELEMENT_ID
    assert f"[{oauth}]({oauth})" in panel_el["elements"][0]["content"]
    btn_el = row1["columns"][1]["elements"][0]
    assert btn_el["tag"] == "button" and btn_el["value"]["ray_action"] == "stop_turn"
    assert btn_el["behaviors"] == [{"type": "callback", "value": btn_el["value"]}]
    assert btn_el["icon"]["token"] == "stop-circle_outlined"
    assert row2["element_id"] == STATUS_ELEMENT_ID and f"[{oauth}]({oauth})" in row2["content"]
    assert row3["element_id"] == STREAM_ELEMENT_ID and f"[{oauth}]({oauth})" in row3["content"]
    assert clean_card_summary("<font color='grey'>💭 **思考中…**</font>") == "💭 思考中…"

    # clean_card_summary preserves underscores inside URLs while still stripping surrounding emphasis.
    assert (
        clean_card_summary("**授权** _请打开_ https://example.com/_a_/?flow_id=1_2 __ok__")
        == "授权 请打开 https://example.com/_a_/?flow_id=1_2 ok"
    )

    # PATCH-mode live update and Tier-3 plain-text fallback in finalize_turn_card.
    patch_updates: list[tuple[str, dict[str, object]]] = []
    fallback_sent: list[dict[str, object]] = []

    class _PatchFallbackChannel:
        async def update_card(self, message_id: str, card_payload: dict[str, object]):
            patch_updates.append((message_id, card_payload))
            if message_id == "om_fail_final":
                return SimpleNamespace(success=False, error=SimpleNamespace(raw_code=230099, hint="fail"), raw={"code": 230099, "msg": "fail"})
            return SimpleNamespace(success=True, error=None, raw={"code": 0})

        async def send(self, _to: str, payload: dict[str, object], _opts=None):
            fallback_sent.append(payload)
            return SimpleNamespace(success=True, message_id="om_fb_text", error=None, raw={"code": 0})

    adapter_patch = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret"},
        channel=_PatchFallbackChannel(),
    )
    try:
        adapter_patch.run_async(
            adapter_patch.update_turn_card(
                {"mode": "patch", "card_id": None, "message_id": "om_live_patch", "sequence": 0, "chat_id": "oc_1"},
                f"实时链接：{oauth}",
            )
        )
        fb_ids = adapter_patch.run_async(
            adapter_patch.finalize_turn_card(
                {"mode": "patch", "card_id": None, "message_id": "om_fail_final", "sequence": 0, "chat_id": "oc_1"},
                answer_md=raw_answer,
                chat_id="oc_1",
            )
        )
    finally:
        adapter_patch.stop()

    assert patch_updates[0][0] == "om_live_patch"
    assert patch_updates[0][1]["body"]["elements"][0]["content"] == f"实时链接：[{oauth}]({oauth})"
    assert fb_ids == ["om_fb_text"]
    assert fallback_sent == [{"text": raw_answer}]


def test_cot_card_spec_title_timeline_and_adapter_lifecycle():
    # Title formatting across all states and languages.
    assert format_cot_card_title(status="running", lang="zh") == "思考中"
    assert format_cot_card_title(status="running", lang="en") == "Thinking"
    assert format_cot_card_title(status="replied", tool_count=3, elapsed_s=4.2, lang="zh") == "已思考（3 次工具 · 4.2s）"
    assert format_cot_card_title(status="replied", tool_count=3, elapsed_s=4.2, lang="en") == "Thought (3 tools · 4.2s)"
    assert format_cot_card_title(status="done", tool_count=1, elapsed_s=0.0, lang="en") == "Thought (1 tool)"
    assert format_cot_card_title(status="done", tool_count=0, elapsed_s=2.1, lang="zh") == "已思考（2.1s）"
    assert format_cot_card_title(status="done", tool_count=0, elapsed_s=2.1, lang="en") == "Thought (2.1s)"
    assert format_cot_card_title(status="done", tool_count=0, elapsed_s=0.0, lang="zh") == "已思考"
    assert format_cot_card_title(status="done", tool_count=0, elapsed_s=0.0, lang="en") == "Thought"
    assert format_cot_card_title(status="aborted", lang="zh") == "已停止"
    assert format_cot_card_title(status="interrupted", lang="en") == "Stopped"
    assert format_cot_card_title(status="error", lang="zh") == "执行出错"
    assert format_cot_card_title(status="failed", lang="en") == "Error"
    assert format_cot_card_title(status="refused", lang="zh") == "已拒绝"

    # Interleaved timeline rendering with redaction, exit codes, URL protection, and byte cap.
    oauth = "https://accounts.example.test/verify?flow_id=abc_123&user_code=XYZ"
    long_reason = "分析第一段 " + ("细节" * 700) + "\n\n分析第二段 http://u:p@host.test Bearer tok-secret-999 " + oauth
    timeline = [
        {"kind": "reasoning", "text": long_reason},
        {"kind": "note", "text": "先检查仓库状态"},
        {
            "kind": "tool_group",
            "steps": [
                {
                    "name": "bash",
                    "summary": "git status",
                    "status": "done",
                    "exit_status": "0.1s",
                    "elapsed_ms": 120,
                    "output_summary": "clean tree",
                },
                {
                    "name": "bash",
                    "summary": "pytest -q",
                    "status": "error",
                    "exit_status": "exit 1 · 2.3s",
                    "elapsed_ms": 2300,
                    "output_summary": "1 failed token=sk-secret-1234567890abcdef",
                },
                {
                    "name": "read",
                    "summary": "README.md",
                    "status": "running",
                },
            ],
        },
        {"kind": "reasoning", "text": "准备汇总结果"},
    ]
    md_zh = build_cot_timeline_markdown(
        timeline,
        retry_notes=["重试 1 http://a:b@proxy.test"],
        lang="zh",
    )
    assert len(md_zh.encode("utf-8")) <= 12000
    assert "分析第一段" in md_zh and "分析第二段" in md_zh
    assert "u:p" not in md_zh and "tok-secret-999" not in md_zh and "a:b@proxy" not in md_zh
    assert "sk-secret-1234567890abcdef" not in md_zh
    assert f"[{oauth}]({oauth})" in md_zh
    idx_r1 = md_zh.index("分析第一段")
    idx_note = md_zh.index("先检查仓库状态")
    idx_tools = md_zh.index("🛠 已调用 3 次工具")
    idx_r2 = md_zh.index("准备汇总结果")
    idx_retry = md_zh.index("**重试记录**")
    assert idx_r1 < idx_note < idx_tools < idx_r2 < idx_retry
    assert "退出码 0 · 120ms" in md_zh and "clean tree" in md_zh
    assert "退出码 1 · 2.3s" in md_zh and "1 failed" in md_zh
    assert "执行中" in md_zh

    # English timeline + >20 steps cap + byte truncation.
    many_steps = [{"name": "bash", "summary": f"step {i}", "status": "done", "exit_status": 0} for i in range(25)]
    md_en = build_cot_timeline_markdown([{"kind": "tool_group", "steps": many_steps}], lang="en")
    assert "🛠 25 tools called" in md_en
    assert "… +5 earlier steps" in md_en
    assert "exit 0" in md_en
    capped = build_cot_timeline_markdown([{"kind": "reasoning", "text": "中" * 3000}], lang="zh", max_bytes=600)
    assert len(capped.encode("utf-8")) <= 600 and capped.startswith("…(已省略较早内容)\n")
    assert "(已截断)" not in capped

    # Live-verified Card JSON 2.0 structure (running vs finalized).
    stop_val = {"ray_action": "stop_turn", "chat_id": "oc_1", "turn_token": "tok_1"}
    running_card = build_cot_card_spec(
        title="思考中",
        process_md=f"查看 {oauth}",
        streaming=True,
        stop_value=stop_val,
        lang="zh",
    )
    assert running_card["schema"] == "2.0"
    assert running_card["config"]["streaming_mode"] is True
    assert running_card["config"]["update_multi"] is True
    assert running_card["config"]["wide_screen_mode"] is True
    assert running_card["config"]["summary"]["content"] == "思考中"
    assert len(running_card["body"]["elements"]) == 1
    row = running_card["body"]["elements"][0]
    assert row["tag"] == "column_set"
    assert row["flex_mode"] == "none"
    assert row["horizontal_spacing"] == "8px"
    assert row["horizontal_align"] == "left"
    assert len(row["columns"]) == 2
    panel = row["columns"][0]["elements"][0]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert "border" not in panel
    assert panel["header"]["title"] == {"tag": "plain_text", "content": "思考中"}
    assert panel["header"]["padding"] == "2px 0px 2px 0px"
    assert panel["header"]["icon"] == {
        "tag": "standard_icon",
        "token": "right-small-ccm_outlined",
        "size": "16px 16px",
    }
    assert panel["header"]["icon_position"] == "follow_text"
    assert panel["header"]["icon_expanded_angle"] == 90
    proc_el = panel["elements"][0]
    assert proc_el["element_id"] == PROCESS_ELEMENT_ID
    assert proc_el["text_size"] == "notation"
    assert proc_el["content"] == f"查看 [{oauth}]({oauth})"
    btn = row["columns"][1]["elements"][0]
    assert btn == {
        "tag": "button",
        "name": "ray_stop_turn_btn",
        "type": "text",
        "size": "tiny",
        "icon": {"tag": "standard_icon", "token": "stop-circle_outlined"},
        "value": stop_val,
        "behaviors": [{"type": "callback", "value": stop_val}],
    }
    assert "text" not in btn
    assert STATUS_ELEMENT_ID not in json.dumps(running_card)
    assert STREAM_ELEMENT_ID not in json.dumps(running_card)

    done_card = build_cot_card_spec(
        title="已思考（2 次工具 · 3.1s）",
        process_md=md_zh,
        streaming=False,
        stop_value=None,
        lang="zh",
    )
    assert "streaming_mode" not in done_card["config"]
    assert len(done_card["body"]["elements"][0]["columns"]) == 1
    assert done_card["body"]["elements"][0]["columns"][0]["elements"][0]["expanded"] is False

    # Oversized direct process_md input keeps the tail and stays safely below Feishu 30KB limit.
    big_card = build_cot_card_spec(
        title="思考中",
        process_md=("甲" * 15000) + "\nLATEST_TAIL_MARKER",
        streaming=False,
        lang="zh",
    )
    assert len(json.dumps(big_card, ensure_ascii=False).encode("utf-8")) < 28000
    big_content = big_card["body"]["elements"][0]["columns"][0]["elements"][0]["elements"][0]["content"]
    assert big_content.startswith("…(已省略较早内容)\n")
    assert big_content.endswith("LATEST_TAIL_MARKER")
    assert "(已截断)" not in big_content

    # FeishuAdapter CoT lifecycle (CardKit & PATCH) protects URLs, deduplicates updates, zero recalls.
    events: list[tuple[str, object]] = []

    class _CoTChannel:
        async def create_card_instance(self, spec_payload: dict[str, object]) -> str:
            events.append(("create", spec_payload))
            return "card_cot_1"

        async def send_card_by_reference(self, _chat_id: str, card_id: str, **_kwargs):
            events.append(("send_ref", card_id))
            return SimpleNamespace(success=True, message_id="om_cot_1", error=None, raw={"code": 0})

        async def update_card_element_content(self, card_id: str, element_id: str, content: str, seq: int):
            events.append(("elem", (card_id, element_id, content, seq)))

        async def finish_streaming_card(self, card_id: str, seq: int):
            events.append(("finish", (card_id, seq)))

        async def update_card(self, message_id: str, card_payload: dict[str, object]):
            events.append(("update", (message_id, card_payload)))
            return SimpleNamespace(success=True, error=None, raw={"code": 0})

    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=_CoTChannel())
    try:
        h = adapter.run_async(
            adapter.create_turn_card(
                "oc_1",
                process_md=f"init {oauth}",
                reply_to="om_u1",
                stop_value=stop_val,
                lang="zh",
                card_style="cot",
            )
        )
        assert h is not None and h["mode"] == "cardkit" and h["card_style"] == "cot"
        # Duplicate content skipped; changed content increments sequence on PROCESS_ELEMENT_ID.
        adapter.run_async(adapter.update_turn_card(h, process_md=f"init {oauth}"))
        assert not any(k == "elem" for k, _ in events)
        adapter.run_async(adapter.update_turn_card(h, process_md=f"step {oauth}"))
        adapter.run_async(
            adapter.finalize_cot_card(h, title="已思考（1 次工具 · 1.2s）", process_md=f"done {oauth}", lang="zh")
        )
    finally:
        adapter.stop()

    elem_evs = [v for k, v in events if k == "elem"]
    assert elem_evs == [("card_cot_1", PROCESS_ELEMENT_ID, f"step [{oauth}]({oauth})", 1)]
    finish_evs = [v for k, v in events if k == "finish"]
    assert finish_evs == [("card_cot_1", 2)]
    upd_mid, upd_card = next(v for k, v in events if k == "update")
    assert upd_mid == "om_cot_1"
    assert len(upd_card["body"]["elements"][0]["columns"]) == 1
    assert upd_card["body"]["elements"][0]["columns"][0]["elements"][0]["expanded"] is False
    assert f"done [{oauth}]({oauth})" in json.dumps(upd_card, ensure_ascii=False)


def test_generic_custom_card_action_sink_owner_and_unauthorized(tmp_path, monkeypatch):
    import json
    from freehand.gateway.adapters.feishu import FeishuAdapter

    inbox = tmp_path / "custom-card-actions.jsonl"
    monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(inbox))

    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter._lock = __import__("threading").RLock()
    adapter._secret_nonces = {}
    adapter._on_stop_turn = None
    adapter._home_root = None
    adapter._is_authorized_owner = lambda op_id: op_id == "ou_owner_1"

    event = {
        "operator": {"open_id": "ou_owner_1"},
        "context": {"open_chat_id": "oc_chat_1", "open_message_id": "om_msg_1"},
        "action": {
            "value": {
                "ray_action": "custom_approval",
                "item_id": "item-42",
                "decision": "approve",
                "toast": "Approved item-42",
                "toast_type": "success",
            },
            "form_value": {"note": "looks good"},
        },
    }
    resp = adapter.handle_card_action_dict(event, now=1700000000.0)
    assert resp == {"toast": {"type": "success", "content": "Approved item-42"}}
    lines = inbox.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["status"] == "pending"
    assert rec["action"] == "custom_approval"
    assert rec["value"]["item_id"] == "item-42"
    assert rec["form_value"] == {"note": "looks good"}
    assert rec["operator_id"] == "ou_owner_1"
    assert rec["chat_id"] == "oc_chat_1"
    assert rec["message_id"] == "om_msg_1"

    # Unauthorized operator must be rejected and must not append
    unauth_event = {**event, "operator": {"open_id": "ou_stranger"}}
    resp_unauth = adapter.handle_card_action_dict(unauth_event, now=1700000001.0)
    assert resp_unauth["toast"]["type"] == "error"
    assert len(inbox.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_generic_custom_card_action_disabled_when_env_unset(monkeypatch):
    from freehand.gateway.adapters.feishu import FeishuAdapter

    monkeypatch.delenv("FREEHAND_FEISHU_CARD_ACTION_LOG", raising=False)
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter._lock = __import__("threading").RLock()
    adapter._secret_nonces = {}
    adapter._on_stop_turn = None
    adapter._home_root = None
    adapter._is_authorized_owner = lambda op_id: True

    event = {
        "operator": {"open_id": "ou_owner_1"},
        "context": {"open_chat_id": "oc_chat_1", "open_message_id": "om_msg_1"},
        "action": {"value": {"ray_action": "custom_approval"}},
    }
    resp = adapter.handle_card_action_dict(event)
    assert resp["toast"]["type"] == "error"


def _make_custom_card_adapter():
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    adapter._lock = __import__("threading").RLock()
    adapter._secret_nonces = {}
    adapter._on_stop_turn = None
    adapter._home_root = None
    adapter._is_authorized_owner = lambda op_id: op_id == "ou_owner_1"
    return adapter


def test_custom_card_action_redacts_sensitive_keys_recursively(tmp_path, monkeypatch):
    inbox = tmp_path / "custom-card-actions.jsonl"
    monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(inbox))
    adapter = _make_custom_card_adapter()

    synthetic_secrets = [
        "synth-api-key-val",
        "synth-token-val",
        "synth-secret-val",
        "synth-password-val",
        "synth-auth-header-val",
        "synth-passwd-val",
        "synth-credential-val",
        "synth-cookie-val",
        "synth-passphrase-val",
        "synth-trade-pin-val",
        "synth-pin-val",
        "synth-access-key-val",
        "synth-signing-key-val",
        "synth-session-id-val",
        "synth-nested-secret-val",
        "synth-tuple-token-val",
        "synth-form-auth-val",
        "sk-syntheticTestKey123456",
    ]
    event = {
        "operator": {"open_id": "ou_owner_1"},
        "context": {"open_chat_id": "oc_chat_1", "open_message_id": "om_msg_1"},
        "action": {
            "value": {
                "ray_action": "custom_approval",
                "item_id": "item-42",
                "decision": "approve",
                "toast": "Approved item-42",
                "toast_type": "success",
                "api_key": "synth-api-key-val",
                "token": "synth-token-val",
                "secret": "synth-secret-val",
                "password": "synth-password-val",
                "authorization": "synth-auth-header-val",
                "passwd": "synth-passwd-val",
                "credential": "synth-credential-val",
                "cookie": "synth-cookie-val",
                "passphrase": "synth-passphrase-val",
                "trade_pin": "synth-trade-pin-val",
                "pin": "synth-pin-val",
                "access_key": "synth-access-key-val",
                "signing_key": "synth-signing-key-val",
                "session_id": "synth-session-id-val",
                "empty_secret": "",
                "none_token": None,
                "api_key_env": "MY_CUSTOM_API_KEY",
                "leaked_token_env": "sk-syntheticTestKey123456",
                "nested": {
                    "safe": "kept",
                    "auth_header": "synth-nested-secret-val",
                    "items": ({"token": "synth-tuple-token-val", "label": "ok"},),
                },
            },
            "form_value": {
                "note": "looks good",
                "token_env": "MY_FORM_TOKEN_ENV",
                "api_key": "synth-api-key-val",
                "secret": "synth-secret-val",
                "password": "synth-password-val",
                "nested_list": [{"authorization": "synth-form-auth-val", "keep": 7}],
            },
        },
    }
    snapshot = copy.deepcopy(event)

    resp = adapter.handle_card_action_dict(event, now=1700000000.0)
    assert event == snapshot
    assert resp == {"toast": {"type": "success", "content": "Approved item-42"}}

    raw_text = inbox.read_text(encoding="utf-8")
    for leaked in synthetic_secrets:
        assert leaked not in raw_text

    rec = json.loads(raw_text.strip())
    val = rec["value"]
    form = rec["form_value"]
    for key in (
        "api_key",
        "token",
        "secret",
        "password",
        "authorization",
        "passwd",
        "credential",
        "cookie",
        "passphrase",
        "trade_pin",
        "pin",
        "access_key",
        "signing_key",
        "session_id",
        "leaked_token_env",
    ):
        assert val[key] == "[REDACTED]"
    assert val["empty_secret"] == ""
    assert val["none_token"] is None
    assert val["api_key_env"] == "MY_CUSTOM_API_KEY"
    assert val["item_id"] == "item-42"
    assert val["decision"] == "approve"
    assert val["toast"] == "Approved item-42"
    assert val["nested"]["safe"] == "kept"
    assert val["nested"]["auth_header"] == "[REDACTED]"
    assert val["nested"]["items"] == [{"token": "[REDACTED]", "label": "ok"}]

    assert form["note"] == "looks good"
    assert form["token_env"] == "MY_FORM_TOKEN_ENV"
    assert form["api_key"] == "[REDACTED]"
    assert form["secret"] == "[REDACTED]"
    assert form["password"] == "[REDACTED]"
    assert form["nested_list"] == [{"authorization": "[REDACTED]", "keep": 7}]


def test_custom_card_action_scrubs_credential_substrings_and_preserves_newlines(tmp_path, monkeypatch):
    inbox = tmp_path / "custom-card-actions.jsonl"
    monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(inbox))
    adapter = _make_custom_card_adapter()

    pem_body = "SYNTHETIC_KEY_BODY"
    secrets_in_text = [
        "synthetic_bearer_token_1234",
        "sk-syntheticTestKey123456",
        "ghp_SyntheticTestToken123456",
        "github_pat_synthetic_test_token_1234567890",
        "AKIA000000000000TEST",
        "alice:s3cr3t",
        pem_body,
        "BEGIN PRIVATE KEY",
    ]
    note = "\n".join([
        "line one",
        "Bearer synthetic_bearer_token_1234",
        "sk-syntheticTestKey123456",
        "ghp_SyntheticTestToken123456",
        "github_pat_synthetic_test_token_1234567890",
        "AKIA000000000000TEST",
        "https://alice:s3cr3t@proxy.example/x",
        "-----BEGIN PRIVATE KEY-----",
        pem_body,
        "-----END PRIVATE KEY-----",
        "final line",
    ])
    event = {
        "operator": {"open_id": "ou_owner_1"},
        "context": {"open_chat_id": "oc_chat_1", "open_message_id": "om_msg_1"},
        "action": {
            "value": {
                "ray_action": "custom_note",
                "toast": "Saved Bearer synthetic_bearer_token_1234 and sk-syntheticTestKey123456",
                "toast_type": "info",
            },
            "form_value": {"note": note},
        },
    }

    resp = adapter.handle_card_action_dict(event, now=1700000000.0)
    raw_text = inbox.read_text(encoding="utf-8")
    for leaked in secrets_in_text:
        assert leaked not in raw_text
        assert leaked not in resp["toast"]["content"]

    rec = json.loads(raw_text.strip())
    scrubbed_note = rec["form_value"]["note"]
    assert "\n" in scrubbed_note
    assert scrubbed_note.startswith("line one\n")
    assert scrubbed_note.endswith("\nfinal line")
    assert "https://[REDACTED]@proxy.example/x" in scrubbed_note


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and O_NOFOLLOW semantics")
def test_custom_card_action_posix_0600_permissions_and_symlink_rejection(tmp_path, monkeypatch, caplog):
    adapter = _make_custom_card_adapter()
    event = {
        "operator": {"open_id": "ou_owner_1"},
        "context": {"open_chat_id": "oc_chat_1", "open_message_id": "om_msg_1"},
        "action": {
            "value": {"ray_action": "custom_perm_check", "toast": "ok", "toast_type": "success"},
            "form_value": {"note": "hello"},
        },
    }

    old_umask = os.umask(0o022)
    try:
        # Newly created directory, inbox, and lock files under umask 0022.
        nested_inbox = tmp_path / "nested_sink" / "custom-card-actions.jsonl"
        nested_lock = nested_inbox.with_suffix(nested_inbox.suffix + ".lock")
        monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(nested_inbox))
        resp = adapter.handle_card_action_dict(event, now=1700000000.0)
        assert resp["toast"]["type"] == "success"
        assert stat.S_IMODE(nested_inbox.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(nested_inbox.stat().st_mode) == 0o600
        assert stat.S_IMODE(nested_lock.stat().st_mode) == 0o600

        # Pre-existing 0644 inbox file is tightened to 0600 on append.
        existing_inbox = tmp_path / "existing.jsonl"
        existing_inbox.write_text('{"status":"existing"}\n', encoding="utf-8")
        os.chmod(existing_inbox, 0o644)
        assert stat.S_IMODE(existing_inbox.stat().st_mode) == 0o644
        monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(existing_inbox))
        resp2 = adapter.handle_card_action_dict(event, now=1700000001.0)
        assert resp2["toast"]["type"] == "success"
        assert stat.S_IMODE(existing_inbox.stat().st_mode) == 0o600
        assert len(existing_inbox.read_text(encoding="utf-8").strip().splitlines()) == 2

        # Symlink at inbox is refused and target remains unmodified.
        target = tmp_path / "target.txt"
        target.write_text("sentinel\n", encoding="utf-8")
        link = tmp_path / "symlink-inbox.jsonl"
        link.symlink_to(target)
        monkeypatch.setenv("FREEHAND_FEISHU_CARD_ACTION_LOG", str(link))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
            resp3 = adapter.handle_card_action_dict(event, now=1700000002.0)
        assert resp3["toast"]["type"] == "error"
        assert target.read_text(encoding="utf-8") == "sentinel\n"
        assert any("OSError" in r.message for r in caplog.records)
        assert all(str(link) not in r.message for r in caplog.records)
    finally:
        os.umask(old_umask)


def test_truncate_utf8_tail_and_head_preservation():
    # _truncate_utf8 remains intact for its existing head-truncation callers.
    head = feishu_card_mod._truncate_utf8("中" * 200, 100)
    assert len(head.encode("utf-8")) <= 100 and head.endswith("\n…(已截断)")

    # _truncate_utf8_tail preserves trailing bytes cleanly across 1-, 3-, and 4-byte UTF-8 boundaries.
    for lang, marker in (("zh", "…(已省略较早内容)\n"), ("en", "…(earlier content omitted)\n")):
        short = "hello 世界 🚀"
        assert feishu_card_mod._truncate_utf8_tail(short, 100, lang=lang) == short
        assert feishu_card_mod._truncate_utf8_tail(short, 0, lang=lang) == ""
        tiny = feishu_card_mod._truncate_utf8_tail("中" * 50, 10, lang=lang)
        assert len(tiny.encode("utf-8")) <= 10

        sample_cjk = ("旧" * 120) + "最新结尾"
        sample_emoji = ("🚀" * 80) + "END"
        for limit in (60, 61, 62, 63, 64, 65):
            out_cjk = feishu_card_mod._truncate_utf8_tail(sample_cjk, limit, lang=lang)
            assert len(out_cjk.encode("utf-8")) <= limit
            assert out_cjk.startswith(marker)
            assert out_cjk.endswith("最新结尾")

            out_emoji = feishu_card_mod._truncate_utf8_tail(sample_emoji, limit, lang=lang)
            assert len(out_emoji.encode("utf-8")) <= limit
            assert out_emoji.startswith(marker)
            assert out_emoji.endswith("END")


def test_cot_timeline_overflow_interleaved_blocks_tail_window_no_freeze():
    timeline: list[dict[str, object]] = []
    for idx in range(6):
        timeline.append({"kind": "note", "text": f"阶段说明 {idx}：" + ("甲" * 40)})
        timeline.append({
            "kind": "tool_group",
            "steps": [
                {
                    "name": "bash",
                    "summary": f"cmd_{idx}_a " + ("x" * 40),
                    "status": "done",
                    "exit_status": 0,
                },
                {
                    "name": "bash",
                    "summary": f"cmd_{idx}_b " + ("y" * 40),
                    "status": "done",
                    "exit_status": 0,
                },
            ],
        })

    out_zh_1 = build_cot_timeline_markdown(timeline, lang="zh", max_bytes=700)
    assert len(out_zh_1.encode("utf-8")) <= 700
    assert out_zh_1.startswith("… 已省略较早的 ")
    assert "段记录" in out_zh_1.splitlines()[0]
    assert "cmd_5_b" in out_zh_1
    assert "阶段说明 0" not in out_zh_1
    assert "(已截断)" not in out_zh_1

    # Appending another step to the latest tool_group must update the rendered tail (no freeze).
    timeline[-1]["steps"].append({
        "name": "bash",
        "summary": "cmd_5_c_latest_step",
        "status": "running",
    })
    out_zh_2 = build_cot_timeline_markdown(timeline, lang="zh", max_bytes=700)
    assert len(out_zh_2.encode("utf-8")) <= 700
    assert out_zh_2 != out_zh_1
    assert "cmd_5_c_latest_step" in out_zh_2

    # Appending a new note + tool_group also updates the rendered tail in English mode.
    timeline.append({"kind": "note", "text": "Phase 6 final check"})
    timeline.append({
        "kind": "tool_group",
        "steps": [{"name": "bash", "summary": "final_verify_cmd", "status": "done", "exit_status": 0}],
    })
    out_en = build_cot_timeline_markdown(timeline, lang="en", max_bytes=700)
    assert len(out_en.encode("utf-8")) <= 700
    assert out_en.startswith("… ") and "earlier blocks omitted" in out_en.splitlines()[0]
    assert "Phase 6 final check" in out_en and "final_verify_cmd" in out_en
    assert "cmd_0_a" not in out_en

    # Retry notes alongside an oversized active tool_group never freeze updates.
    big_steps = [
        {"name": "bash", "summary": f"retry_step_{i} " + ("z" * 40), "status": "done", "exit_status": 0}
        for i in range(12)
    ]
    retry_tl = [
        {"kind": "note", "text": "earlier note"},
        {"kind": "tool_group", "steps": big_steps},
    ]
    r1 = build_cot_timeline_markdown(retry_tl, retry_notes=["Retry 1: transient timeout"], lang="en", max_bytes=600)
    assert len(r1.encode("utf-8")) <= 600
    assert "retry_step_11" in r1 and "**Retries**" in r1
    big_steps.append({"name": "bash", "summary": "retry_step_12_new", "status": "running"})
    r2 = build_cot_timeline_markdown(retry_tl, retry_notes=["Retry 1: transient timeout"], lang="en", max_bytes=600)
    assert len(r2.encode("utf-8")) <= 600
    assert r2 != r1 and "retry_step_12_new" in r2 and "**Retries**" in r2


def test_cot_timeline_single_oversized_tool_group_and_reasoning_blocks():
    # Single oversized tool_group (both <=20 and >20 steps) preserves header + omission count + latest steps.
    steps_zh = [
        {
            "name": "bash",
            "summary": f"步骤_{i}_执行_" + ("汉" * 18),
            "status": "done",
            "exit_status": 0,
        }
        for i in range(24)
    ]
    tg_zh_1 = build_cot_timeline_markdown([{"kind": "tool_group", "steps": steps_zh}], lang="zh", max_bytes=450)
    assert len(tg_zh_1.encode("utf-8")) <= 450
    tg_lines = tg_zh_1.splitlines()
    assert tg_lines[0] == "🛠 已调用 24 次工具"
    assert tg_lines[1].startswith("… 前略 ") and tg_lines[1].endswith(" 步")
    omitted_zh = int(tg_lines[1].split()[2])
    shown_zh = len(tg_lines) - 2
    assert omitted_zh + shown_zh == 24
    assert "步骤_23_执行_" in tg_zh_1
    assert "步骤_0_执行_" not in tg_zh_1

    steps_zh.append({"name": "bash", "summary": "步骤_24_最新", "status": "running"})
    tg_zh_2 = build_cot_timeline_markdown([{"kind": "tool_group", "steps": steps_zh}], lang="zh", max_bytes=450)
    assert len(tg_zh_2.encode("utf-8")) <= 450
    assert tg_zh_2 != tg_zh_1
    assert tg_zh_2.splitlines()[0] == "🛠 已调用 25 次工具"
    assert "步骤_24_最新" in tg_zh_2

    # Single oversized tool_group in English mode.
    steps_en = [
        {"name": "bash", "summary": f"step_{i}_" + ("a" * 50), "status": "done", "exit_status": 0}
        for i in range(10)
    ]
    tg_en = build_cot_timeline_markdown([{"kind": "tool_group", "steps": steps_en}], lang="en", max_bytes=350)
    assert len(tg_en.encode("utf-8")) <= 350
    en_lines = tg_en.splitlines()
    assert en_lines[0] == "🛠 10 tools called"
    assert en_lines[1].startswith("… +") and en_lines[1].endswith(" earlier steps")
    assert "step_9_" in tg_en

    # Single tool_group with one oversized step line still stays within minimum 256-byte budget.
    huge_step = {
        "name": "bash",
        "summary": "超长命令_" + ("测" * 110),
        "status": "done",
        "exit_status": 0,
        "output_summary": "超长输出_" + ("结" * 150),
    }
    tg_single = build_cot_timeline_markdown([{"kind": "tool_group", "steps": [huge_step]}], lang="zh", max_bytes=256)
    assert len(tg_single.encode("utf-8")) <= 256
    assert tg_single.splitlines()[0] == "🛠 已调用 1 次工具"
    assert tg_single.splitlines()[1].startswith("- ✓ `bash` ")

    # Single oversized reasoning block keeps trailing UTF-8 cleanly and updates as text grows.
    r_zh_1 = build_cot_timeline_markdown(
        [{"kind": "reasoning", "text": ("前文思考" * 300) + "尾部进展_ONE"}],
        lang="zh",
        max_bytes=400,
    )
    assert len(r_zh_1.encode("utf-8")) <= 400
    assert r_zh_1.startswith("…(已省略较早内容)\n")
    assert r_zh_1.endswith("尾部进展_ONE")

    r_zh_2 = build_cot_timeline_markdown(
        [{"kind": "reasoning", "text": ("前文思考" * 300) + "尾部进展_ONE 尾部进展_TWO"}],
        lang="zh",
        max_bytes=400,
    )
    assert len(r_zh_2.encode("utf-8")) <= 400
    assert r_zh_2 != r_zh_1 and r_zh_2.endswith("尾部进展_TWO")

    r_en = build_cot_timeline_markdown(
        [{"kind": "reasoning", "text": ("earlier thought " * 200) + "LATEST_REASONING_TAIL"}],
        lang="en",
        max_bytes=400,
    )
    assert len(r_en.encode("utf-8")) <= 400
    assert r_en.startswith("…(earlier content omitted)\n")
    assert r_en.endswith("LATEST_REASONING_TAIL")


def test_cot_clipping_with_bare_underscore_urls_is_idempotent_and_within_budget():
    # 1. Tail-clipped reasoning & retry blocks with bare underscore URLs stay <= max_bytes and idempotent.
    urls = " ".join(f"https://example.com/foo_bar_baz/path_{i}" for i in range(1, 25))
    for max_b in (256, 270, 300, 350):
        clipped_reason = build_cot_timeline_markdown(
            [{"kind": "reasoning", "text": "Checking " + urls}],
            lang="zh",
            max_bytes=max_b,
        )
        assert len(clipped_reason.encode("utf-8")) <= max_b
        assert protect_markdown_urls(clipped_reason) == clipped_reason
        assert "]([" not in clipped_reason and "[[" not in clipped_reason

        clipped_retry = build_cot_timeline_markdown(
            [],
            retry_notes=[f"Retry {i}: https://example.com/retry_url_{i}_detail" for i in range(1, 15)],
            lang="en",
            max_bytes=max_b,
        )
        assert len(clipped_retry.encode("utf-8")) <= max_b
        assert protect_markdown_urls(clipped_retry) == clipped_retry
        assert "]([" not in clipped_retry and "[[" not in clipped_retry

    # 1b. Raw text <= max_bytes that overflows max_bytes only after bare-URL protection.
    short_raw_urls = " ".join(f"https://example.com/foo_bar_{i}" for i in range(1, 8))
    assert len(short_raw_urls.encode("utf-8")) <= 256
    assert len(protect_markdown_urls(short_raw_urls).encode("utf-8")) > 256
    clipped_short = build_cot_timeline_markdown(
        [{"kind": "reasoning", "text": short_raw_urls}],
        lang="zh",
        max_bytes=256,
    )
    assert len(clipped_short.encode("utf-8")) <= 256
    assert protect_markdown_urls(clipped_short) == clipped_short
    assert "]([" not in clipped_short and "[[" not in clipped_short
    assert "foo_bar_7" in clipped_short

    # 2. Clipped single oversized tool_group step line with bare underscore URL stays <= max_bytes and idempotent.
    url_step = {
        "name": "bash",
        "summary": "see https://docs.example.com/api_v1_very_long_endpoint_name_with_underscores_123456",
        "status": "done",
        "exit_status": 0,
        "output_summary": "ref https://docs.example.com/output_result_with_underscores_9876543210_extra_long",
    }
    for max_b in (256, 280, 320):
        clipped_tg = build_cot_timeline_markdown(
            [{"kind": "tool_group", "steps": [url_step]}],
            lang="en",
            max_bytes=max_b,
        )
        assert len(clipped_tg.encode("utf-8")) <= max_b
        assert protect_markdown_urls(clipped_tg) == clipped_tg
        assert clipped_tg.splitlines()[0] == "🛠 1 tool called"
        assert "[[" not in clipped_tg and "]([" not in clipped_tg

    # 3. build_cot_card_spec >24KB raw process_md with bare underscore URLs stays <= 24000 bytes and idempotent.
    huge_url_md = "\n".join(
        f"step {i}: https://example.com/some_long_path_with_underscores_{i:06d}" for i in range(500)
    )
    assert len(huge_url_md.encode("utf-8")) > 24000
    card = build_cot_card_spec(title="思考中", process_md=huge_url_md, streaming=False, lang="zh")
    proc_content = card["body"]["elements"][0]["columns"][0]["elements"][0]["elements"][0]["content"]
    assert len(proc_content.encode("utf-8")) <= 24000
    assert proc_content.startswith("…(已省略较早内容)\n")
    assert protect_markdown_urls(proc_content) == proc_content
    assert "]([" not in proc_content and "[[" not in proc_content
    assert "some_long_path_with_underscores_000499" in proc_content
