"""Unit tests for Feishu Card JSON 2.0 rendering, table-aware chunking, image uploads, and fallback."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from freehand.gateway.adapters import feishu as feishu_mod
from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    build_markdown_card,
    build_safe_markdown_card,
    has_markdown_formatting,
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


class _ReqBuilder:
    def __init__(self, kind: str = "") -> None:
        self._kind = kind
        self._data: dict[str, object] = {}

    def __getattr__(self, name: str):
        def _set(val: object) -> _ReqBuilder:
            self._data[name] = val
            return self

        return _set

    def build(self) -> SimpleNamespace:
        return SimpleNamespace(_kind=self._kind, **self._data)


def _make_fake_lark() -> SimpleNamespace:
    v1 = SimpleNamespace(
        ReplyMessageRequest=SimpleNamespace(builder=lambda: _ReqBuilder("reply")),
        ReplyMessageRequestBody=SimpleNamespace(builder=lambda: _ReqBuilder("reply_body")),
        CreateMessageRequest=SimpleNamespace(builder=lambda: _ReqBuilder("create")),
        CreateMessageRequestBody=SimpleNamespace(builder=lambda: _ReqBuilder("create_body")),
        CreateImageRequest=SimpleNamespace(builder=lambda: _ReqBuilder("img")),
        CreateImageRequestBody=SimpleNamespace(builder=lambda: _ReqBuilder("img_body")),
    )
    return SimpleNamespace(api=SimpleNamespace(im=SimpleNamespace(v1=v1)))


def _make_fake_client(
    *,
    create_results: list[tuple[bool, int, str, str]] | None = None,
    reply_results: list[tuple[bool, int, str, str]] | None = None,
    image_fail: bool = False,
):
    sent: list[tuple[str, str, dict[str, object], str | None]] = []
    uploads: list[bytes] = []
    c_queue = list(create_results or [])
    r_queue = list(reply_results or [])

    def _msg_resp(action: str, req: SimpleNamespace):
        body = req.request_body
        msg_type = str(body.msg_type)
        content = json.loads(str(body.content))
        reply_to = str(getattr(req, "message_id", "") or "") or None
        sent.append((action, msg_type, content, reply_to))
        queue = r_queue if action == "reply" else c_queue
        if queue:
            ok, code, msg, mid = queue.pop(0)
        else:
            ok, code, msg, mid = (True, 0, "ok", f"om_{len(sent)}")
        data = SimpleNamespace(message_id=mid) if ok else None
        return SimpleNamespace(success=lambda: ok, code=code, msg=msg, data=data)

    def _img_resp(req: SimpleNamespace):
        payload = req.request_body.image.read()
        uploads.append(payload)
        if image_fail:
            return SimpleNamespace(success=lambda: False, code=234001, msg="upload rejected", data=None)
        digest = hashlib.sha256(payload).hexdigest()[:8]
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(image_key=f"img_v3_{digest}"),
        )

    client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(
                    create=lambda req: _msg_resp("create", req),
                    reply=lambda req: _msg_resp("reply", req),
                ),
                image=SimpleNamespace(create=_img_resp),
            )
        )
    )
    return client, sent, uploads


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

    client, sent, uploads = _make_fake_client()
    adapter = FeishuAdapter(
        {"app_id": "test_id", "app_secret": "test_secret", "resolve_dirs": [str(tmp_path)]},
        client=client,
        lark_module=_make_fake_lark(),
    )
    mid = adapter.send(
        OutboundMessage(
            chat_id="oc_demo",
            text=text,
            reply_to="om_user",
            attachments=[Attachment(kind="image", name="01-hook.png", mime="image/png", data=first_bytes)],
        )
    )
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
    client2, sent2, _ = _make_fake_client(
        create_results=[
            (False, 230099, "invalid card element", ""),
            (True, 0, "ok", "om_tier2"),
        ]
    )
    ad2 = FeishuAdapter(
        {"app_id": "test_id", "app_secret": secret_marker},
        client=client2,
        lark_module=_make_fake_lark(),
    )
    with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
        mid2 = ad2.send(OutboundMessage(chat_id="oc_1", text=md))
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
    client3, sent3, _ = _make_fake_client(
        create_results=[
            (False, 230099, "tier1 fail", ""),
            (False, 230099, "tier2 fail", ""),
            (True, 0, "ok", "om_tier3"),
        ]
    )
    ad3 = FeishuAdapter(
        {"app_id": "test_id", "app_secret": secret_marker},
        client=client3,
        lark_module=_make_fake_lark(),
    )
    with caplog.at_level(logging.WARNING, logger="freehand.gateway.adapters.feishu"):
        mid3 = ad3.send(OutboundMessage(chat_id="oc_1", text=md))
    assert mid3 == "om_tier3"
    assert [mtype for _, mtype, _, _ in sent3] == ["interactive", "interactive", "text"]
    assert sent3[2][2] == {"text": md}
    assert len([r for r in caplog.records if "message.create failed" in r.message]) == 2
