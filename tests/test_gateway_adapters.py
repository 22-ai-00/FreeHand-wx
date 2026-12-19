"""Unit tests for Feishu WS adapter and pure-stdlib Telegram long-polling adapter (mocked)."""
from __future__ import annotations

import io
import json
import sys
import time
import urllib.error
from types import SimpleNamespace

from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    FeishuApiError,
    extract_post_content,
    parse_feishu_event,
)
from freehand.gateway.adapters.telegram import TelegramAdapter, encode_multipart_formdata, parse_telegram_update
from freehand.gateway.types import Attachment, OutboundMessage
import pytest


def test_feishu_parse_text_post_image_file_mentions_and_filters():
    now = 1_700_000_000.0
    # Text DM
    msg = parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {
                "message_id": "om_1",
                "chat_id": "oc_dm",
                "chat_type": "p2p",
                "message_type": "text",
                "create_time": str(int(now * 1000)),
                "content": json.dumps({"text": "  hello ray  "}),
            },
        }
    }, now=now)
    assert msg is not None and msg.is_dm is True and msg.sender_id == "ou_owner" and msg.text == "hello ray"

    # Bot self-message ignored
    assert parse_feishu_event({
        "event": {
            "sender": {"sender_type": "app", "sender_id": {"open_id": "ou_bot"}},
            "message": {"message_id": "om_2", "chat_id": "oc_dm", "chat_type": "p2p",
                        "message_type": "text", "content": '{"text": "loop"}'},
        }
    }, now=now) is None

    # Stale event dropped
    assert parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {"message_id": "om_old", "chat_id": "oc_dm", "chat_type": "p2p",
                        "message_type": "text", "create_time": str(int((now - 600) * 1000)),
                        "content": '{"text": "old"}'},
        }
    }, now=now, max_age_s=300.0) is None

    # Group requires @mention when configured
    group_no_mention = parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {"message_id": "om_g1", "chat_id": "oc_g", "chat_type": "group",
                        "message_type": "text", "create_time": str(int(now * 1000)),
                        "content": '{"text": "chatting"}'},
        }
    }, now=now, require_mention_in_groups=True)
    assert group_no_mention is None

    group_mentioned = parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {
                "message_id": "om_g2",
                "chat_id": "oc_g",
                "chat_type": "group",
                "message_type": "text",
                "create_time": str(int(now * 1000)),
                "mentions": [{"id": {"open_id": "ou_bot"}}],
                "content": '{"text": "@_user_1 /status"}',
            },
        }
    }, now=now, require_mention_in_groups=True, bot_open_id="ou_bot")
    assert group_mentioned is not None and group_mentioned.is_dm is False and group_mentioned.text == "/status"

    # Rich-text post with code block, link, and image
    text, atts = extract_post_content({
        "zh_cn": {
            "title": "Report",
            "content": [
                [{"tag": "text", "text": "See "}, {"tag": "a", "text": "Docs", "href": "https://example.com"}],
                [{"tag": "code_block", "language": "python", "text": "print(1)"}],
                [{"tag": "img", "image_key": "img_abc"}],
            ],
        }
    })
    assert "# Report" in text and "[Docs](https://example.com)" in text and "```python" in text
    assert len(atts) == 1 and atts[0].kind == "image" and atts[0].url == "img_abc"

    # File message
    fmsg = parse_feishu_event({
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
            "message": {"message_id": "om_f", "chat_id": "oc_dm", "chat_type": "p2p",
                        "message_type": "file", "create_time": str(int(now * 1000)),
                        "content": json.dumps({"file_key": "fk_1", "file_name": "a.pdf"})},
        }
    }, now=now)
    assert fmsg is not None and fmsg.attachments[0].name == "a.pdf" and fmsg.attachments[0].url == "fk_1"


def test_feishu_adapter_missing_sdk_graceful_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "lark_oapi", None)
    adapter = FeishuAdapter({"app_id": "id", "app_secret": "sec"})
    adapter.start(lambda msg: None)
    st = adapter.status()
    assert st["state"] == "error" and "lark-oapi" in (st["error"] or "")


def test_feishu_adapter_mocked_send_chunk_and_react():
    calls = []

    class _Builder:
        def __init__(self, tag):
            self._tag = tag
            self._data = {}

        def __getattr__(self, name):
            def setter(val):
                self._data[name] = val
                return self
            return setter

        def build(self):
            return SimpleNamespace(tag=self._tag, data=self._data)

    def _ok(data=None):
        return SimpleNamespace(success=lambda: True, data=data)

    fake_client = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(
                    reply=lambda req: (calls.append(("reply", req.data)), _ok(SimpleNamespace(message_id="m_r")))[1],
                    create=lambda req: (calls.append(("create", req.data)), _ok(SimpleNamespace(message_id="m_c")))[1],
                ),
                message_reaction=SimpleNamespace(
                    create=lambda req: (calls.append(("react", req.data)), _ok())[1],
                ),
                image=SimpleNamespace(
                    create=lambda req: (calls.append(("img", req.data)), _ok(SimpleNamespace(image_key="ik_1")))[1],
                ),
            )
        )
    )
    fake_lark = SimpleNamespace(
        api=SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
            ReplyMessageRequest=SimpleNamespace(builder=lambda: _Builder("reply")),
            ReplyMessageRequestBody=SimpleNamespace(builder=lambda: _Builder("reply_body")),
            CreateMessageRequest=SimpleNamespace(builder=lambda: _Builder("create")),
            CreateMessageRequestBody=SimpleNamespace(builder=lambda: _Builder("create_body")),
            CreateMessageReactionRequest=SimpleNamespace(builder=lambda: _Builder("react")),
            CreateMessageReactionRequestBody=SimpleNamespace(builder=lambda: _Builder("react_body")),
            Emoji=SimpleNamespace(builder=lambda: _Builder("emoji")),
            CreateImageRequest=SimpleNamespace(builder=lambda: _Builder("img")),
            CreateImageRequestBody=SimpleNamespace(builder=lambda: _Builder("img_body")),
        )))
    )
    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, client=fake_client, lark_module=fake_lark)
    adapter.max_message_chars = 60
    mid = adapter.send(OutboundMessage(
        chat_id="oc_1",
        text="A" * 130,
        reply_to="om_orig",
        attachments=[Attachment(kind="image", name="x.png", mime="image/png", data=b"\x89PNG")],
    ))
    assert mid is not None
    assert calls[0][0] == "reply"
    assert sum(1 for k, _ in calls if k == "create") >= 2
    assert any(k == "img" for k, _ in calls)
    assert adapter.react("oc_1", "om_orig", "THINKING") is True


def test_feishu_token_cache_refresh_errors_and_bot_info():
    calls = []

    def fake_opener(req, timeout=15.0):
        calls.append(req.full_url)
        if req.full_url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            return _FakeResp(json.dumps({
                "code": 0,
                "msg": "ok",
                "tenant_access_token": f"fake-tok-{len(calls)}",
                "expire": 7200,
            }).encode("utf-8"))
        if req.full_url.endswith("/open-apis/bot/v3/info"):
            return _FakeResp(json.dumps({
                "code": 0,
                "msg": "ok",
                "bot": {"app_name": "lobe-test", "open_id": "ou_bot_123", "activate_status": 2},
            }).encode("utf-8"))
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, opener=fake_opener)
    t1 = adapter.get_tenant_access_token()
    t2 = adapter.get_tenant_access_token()
    assert t1 == t2 and len(calls) == 1
    t3 = adapter.get_tenant_access_token(force_refresh=True)
    assert t3 != t1 and len(calls) == 2

    bot = adapter.fetch_bot_info()
    assert bot["app_name"] == "lobe-test"
    assert adapter.bot_open_id == "ou_bot_123"
    st = adapter.status()
    assert st["bot_name"] == "lobe-test" and st["bot_open_id"] == "ou_bot_123"

    # Non-zero code raises FeishuApiError with code attached.
    def err_opener(req, timeout=15.0):
        return _FakeResp(json.dumps({"code": 10014, "msg": "app secret invalid"}).encode("utf-8"))

    bad = FeishuAdapter({"app_id": "a", "app_secret": "bad"}, opener=err_opener)
    with pytest.raises(FeishuApiError) as exc_info:
        bad.get_tenant_access_token()
    assert exc_info.value.code == 10014 and "app secret invalid" in str(exc_info.value)


def test_feishu_async_ws_lifecycle_error_formatting_and_restart():
    import asyncio

    # 1. Connect failure must NOT report "connected" and must format actionable diagnostics.
    class _FakeWsFail:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            exc = RuntimeError("event subscription long connection disabled")
            exc.code = 1000040350
            raise exc

        async def _disconnect(self):
            self._conn = None

    def _bot_ok(req, timeout=15.0):
        if req.full_url.endswith("/tenant_access_token/internal"):
            return _FakeResp(json.dumps({"code": 0, "tenant_access_token": "tok", "expire": 7200}).encode())
        return _FakeResp(json.dumps({
            "code": 0,
            "bot": {"app_name": "lobe-mock", "open_id": "ou_mock", "activate_status": 2},
        }).encode())

    def _make_mock_lark(ws_cls):
        ws_client_mod = SimpleNamespace(loop=None)
        return SimpleNamespace(
            FEISHU_DOMAIN="https://open.feishu.cn",
            Client=SimpleNamespace(builder=lambda: SimpleNamespace(
                app_id=lambda v: SimpleNamespace(
                    app_secret=lambda v: SimpleNamespace(
                        domain=lambda v: SimpleNamespace(build=lambda: SimpleNamespace())
                    )
                )
            )),
            EventDispatcherHandler=SimpleNamespace(builder=lambda a, b: SimpleNamespace(
                register_p2_im_message_receive_v1=lambda fn: SimpleNamespace(build=lambda: object())
            )),
            ws=SimpleNamespace(Client=ws_cls, client=ws_client_mod),
        )

    fail_lark = _make_mock_lark(_FakeWsFail)
    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, lark_module=fail_lark, opener=_bot_ok)
    adapter.start(lambda m: None)
    end = time.time() + 5.0
    while time.time() < end and not adapter.status().get("error"):
        time.sleep(0.05)
    st = adapter.status()
    assert st["state"] == "reconnecting"
    assert "1000040350" in (st["error"] or "")
    assert "Long Connection" in (st["error"] or "")
    adapter.stop()
    assert adapter.status()["state"] == "stopped"

    # 2. Successful connect transitions to connected, stops fast, and restarts cleanly.
    connects = []
    disconnects = []

    class _FakeWsOk:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            connects.append(1)
            self._conn = object()

        async def _ping_loop(self):
            while True:
                await asyncio.sleep(0.05)

        async def _disconnect(self):
            if self._conn is not None:
                disconnects.append(1)
            self._conn = None

    ok_lark = _make_mock_lark(_FakeWsOk)
    adapter2 = FeishuAdapter({"app_id": "a", "app_secret": "s"}, lark_module=ok_lark, opener=_bot_ok)
    for expected in (1, 2):
        adapter2.start(lambda m: None)
        end2 = time.time() + 5.0
        while time.time() < end2 and adapter2.status()["state"] != "connected":
            time.sleep(0.05)
        assert adapter2.status()["state"] == "connected"
        assert len(connects) == expected
        t0 = time.monotonic()
        adapter2.stop()
        assert time.monotonic() - t0 < 2.0
        assert adapter2.status()["state"] == "stopped"
        assert len(disconnects) == expected


def test_telegram_parse_updates_and_multipart():
    # Private DM with photo (picks highest resolution)
    dm = parse_telegram_update({
        "update_id": 10,
        "message": {
            "message_id": 55,
            "date": int(time.time()),
            "from": {"id": 42, "is_bot": False, "first_name": "Alice"},
            "chat": {"id": 42, "type": "private"},
            "caption": "look at this",
            "photo": [
                {"file_id": "small", "width": 100, "height": 100, "file_size": 1000},
                {"file_id": "large", "width": 800, "height": 600, "file_size": 50000},
            ],
        },
    })
    assert dm is not None and dm.is_dm is True and dm.sender_id == "42" and dm.text == "look at this"
    assert dm.attachments[0].url == "large"

    # Bot message ignored
    assert parse_telegram_update({
        "update_id": 11,
        "message": {"message_id": 56, "from": {"id": 1, "is_bot": True},
                    "chat": {"id": 1, "type": "private"}, "text": "hi"},
    }) is None

    # Group @bot mention stripped
    grp = parse_telegram_update({
        "update_id": 12,
        "message": {
            "message_id": 57,
            "from": {"id": 42, "is_bot": False},
            "chat": {"id": -1001, "type": "supergroup", "title": "Team"},
            "text": "@RayBot /status",
        },
    }, bot_username="RayBot", require_mention_in_groups=True)
    assert grp is not None and grp.is_dm is False and grp.mentioned_bot is True and grp.text == "/status"

    # Document extraction
    doc_msg = parse_telegram_update({
        "update_id": 13,
        "message": {
            "message_id": 58,
            "from": {"id": 42, "is_bot": False},
            "chat": {"id": 42, "type": "private"},
            "document": {"file_id": "doc_99", "file_name": "report.pdf", "mime_type": "application/pdf"},
        },
    })
    assert doc_msg is not None and doc_msg.attachments[0].kind == "file" and doc_msg.attachments[0].name == "report.pdf"

    body, ctype = encode_multipart_formdata({"chat_id": "42"}, {"document": ("a.txt", b"hello", "text/plain")})
    assert "multipart/form-data; boundary=" in ctype
    assert b'filename="a.txt"' in body and b"hello" in body


class _FakeResp:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_telegram_adapter_poll_download_chunk_edit_and_upload():
    seen_calls = []
    received = []
    next_msg_id = [100]

    def fake_opener(req, timeout=30.0):
        url = req.full_url
        data = req.data or b""
        seen_calls.append((url, data))
        if url.endswith("/getUpdates"):
            return _FakeResp(json.dumps({"ok": True, "result": [{
                "update_id": 7,
                "message": {
                    "message_id": 1,
                    "from": {"id": 99, "is_bot": False, "first_name": "Owner"},
                    "chat": {"id": 99, "type": "private"},
                    "text": "hi",
                    "document": {"file_id": "f1", "file_name": "note.txt", "mime_type": "text/plain"},
                },
            }]}).encode())
        if url.endswith("/getFile"):
            return _FakeResp(json.dumps({"ok": True, "result": {"file_path": "docs/note.txt"}}).encode())
        if "/file/bot" in url:
            return _FakeResp(b"file-bytes")
        if url.endswith("/sendMessage"):
            next_msg_id[0] += 1
            return _FakeResp(json.dumps({"ok": True, "result": {"message_id": next_msg_id[0]}}).encode())
        if url.endswith("/editMessageText") or url.endswith("/sendPhoto") or url.endswith("/sendDocument"):
            next_msg_id[0] += 1
            return _FakeResp(json.dumps({"ok": True, "result": {"message_id": next_msg_id[0]}}).encode())
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)

    adapter = TelegramAdapter({"bot_token": "tok123"}, opener=fake_opener)
    adapter._on_message = received.append
    adapter.max_message_chars = 50
    assert adapter.poll_once(timeout=0) == 1
    assert adapter._offset == 8
    assert len(received) == 1 and received[0].attachments[0].data == b"file-bytes"

    mid = adapter.send(OutboundMessage(
        chat_id="99",
        text="X" * 120,
        reply_to="1",
        attachments=[
            Attachment(kind="image", name="p.png", mime="image/png", data=b"\x89PNG"),
            Attachment(kind="file", name="d.txt", mime="text/plain", data=b"doc"),
        ],
    ))
    assert mid is not None
    assert sum(1 for u, _ in seen_calls if u.endswith("/sendMessage")) >= 3
    assert any(u.endswith("/sendPhoto") for u, _ in seen_calls)
    assert any(u.endswith("/sendDocument") for u, _ in seen_calls)
    assert adapter.edit("99", "101", "updated progress") is True
    assert any(u.endswith("/editMessageText") for u, _ in seen_calls)
