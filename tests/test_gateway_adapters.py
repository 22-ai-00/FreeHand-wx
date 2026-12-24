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
    build_markdown_card,
    extract_post_content,
    has_markdown_formatting,
    parse_feishu_event,
)
from freehand.gateway.adapters.telegram import TelegramAdapter, encode_multipart_formdata, parse_telegram_update
from freehand.gateway.types import Attachment, OutboundMessage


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


def test_feishu_adapter_missing_sdk_graceful_error(monkeypatch, caplog):
    import logging

    monkeypatch.setitem(sys.modules, "lark_channel", None)
    adapter = FeishuAdapter({"app_id": "id", "app_secret": "sec"})
    with caplog.at_level(logging.ERROR, logger="freehand.gateway.adapters.feishu"):
        adapter.start(lambda msg: None)
    st = adapter.status()
    assert st["state"] == "error" and "lark-channel-sdk" in (st["error"] or "")
    assert any(
        rec.levelno == logging.ERROR and "lark-channel-sdk" in rec.getMessage()
        for rec in caplog.records
    )


def test_adapter_and_manager_startup_failures_log_error(tmp_path, caplog):
    import logging

    from freehand.gateway.adapters.dingtalk import DingTalkAdapter
    from freehand.gateway.adapters.discord import DiscordAdapter
    from freehand.gateway.adapters.email import EmailAdapter
    from freehand.gateway.adapters.slack import SlackAdapter
    from freehand.gateway.manager import GatewayManager
    from freehand.gateway.security import ChannelStore

    secret_val = "sk-never-log-this-secret-value-12345"

    # Missing credentials on Feishu / Discord / Slack / DingTalk / Telegram / Email emit ERROR logs.
    with caplog.at_level(logging.ERROR):
        FeishuAdapter({}).start(lambda _m: None)
        DiscordAdapter({}).start(lambda _m: None)
        SlackAdapter({}).start(lambda _m: None)
        DingTalkAdapter({}).start(lambda _m: None)
        TelegramAdapter({}).start(lambda _m: None)
        EmailAdapter({}).start(lambda _m: None)
    err_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    for needle in (
        "Feishu adapter requires app_id and app_secret",
        "Discord adapter requires bot_token",
        "Slack adapter requires both app_token",
        "DingTalk adapter requires client_id",
        "Telegram adapter requires bot_token",
        "Email adapter requires imap_host",
    ):
        assert any(needle in msg for msg in err_msgs), needle

    # _ensure_channel() failure logs redacted ERROR.
    caplog.clear()

    def boom_factory(**_kw):
        raise RuntimeError(f"bad init {secret_val}")

    bad_feishu = FeishuAdapter({"app_id": "cli_x", "app_secret": "sec_x"}, channel_factory=boom_factory)
    with caplog.at_level(logging.ERROR, logger="freehand.gateway.adapters.feishu"):
        bad_feishu.start(lambda _m: None)
    assert bad_feishu.status()["state"] == "error"
    assert any(r.levelno == logging.ERROR and "initialization failed" in r.getMessage() for r in caplog.records)
    assert all(secret_val not in r.getMessage() for r in caplog.records)

    # GatewayManager.start() and reload() log ERROR when an adapter raises or enters error state.
    class _RaisingAdapter:
        platform = "feishu"

        def start(self, _on_msg):
            raise RuntimeError(f"boom {secret_val}")

        def stop(self):
            return None

        def status(self):
            return {"platform": "feishu", "state": "error", "error": "boom"}

    class _ErrStateAdapter:
        platform = "discord"

        def start(self, _on_msg):
            return None

        def stop(self):
            return None

        def status(self):
            return {"platform": "discord", "state": "error", "error": f"missing pkg {secret_val}"}

    store = ChannelStore(tmp_path / "channels.json")
    mgr = GatewayManager(SimpleNamespace(), store=store, adapters={
        "feishu": _RaisingAdapter(),
        "discord": _ErrStateAdapter(),
    })
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="freehand.gateway.manager"):
        mgr.start()
    mgr_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("feishu failed to start" in m for m in mgr_msgs)
    assert any("discord entered error state on startup" in m for m in mgr_msgs)
    assert all(secret_val not in m for m in mgr_msgs)


def test_feishu_adapter_mocked_send_chunk_react_and_unreact():
    calls = []

    class _FakeChannel:
        async def send(self, to, payload, opts=None):
            action = "reply" if (opts or {}).get("reply_to") else "create"
            calls.append((action, to, payload))
            return SimpleNamespace(success=True, message_id=f"m_{len(calls)}", error=None, raw={"code": 0})

        async def upload_media(self, source, *, kind, file_name=""):
            calls.append(("upload", kind, source.buffer))
            return "ik_1"

        async def add_reaction(self, message_id, emoji_type):
            calls.append(("react", message_id, emoji_type))
            return SimpleNamespace(success=True, raw={"code": 0, "data": {"reaction_id": "rx_1"}})

        async def remove_reaction(self, message_id, reaction_id):
            calls.append(("unreact", message_id, reaction_id))
            return SimpleNamespace(success=True, raw={"code": 0})

    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, channel=_FakeChannel())
    try:
        adapter.max_message_chars = 60
        mid = adapter.send(OutboundMessage(
            chat_id="oc_1",
            text="A" * 130,
            reply_to="om_orig",
            attachments=[Attachment(kind="image", name="x.png", mime="image/png", data=b"\x89PNG")],
        ))
        assert mid is not None
        assert calls[0][0] == "reply"
        assert sum(1 for k, _, _ in calls if k == "create") >= 2
        assert any(k == "upload" for k, _, _ in calls)
        assert adapter.react("oc_1", "om_orig", "THINKING") is True
        assert adapter.unreact("oc_1", "om_orig", "THINKING") is True
        assert ("unreact", "om_orig", "rx_1") in calls
    finally:
        adapter.stop()


def test_feishu_async_sdk_lifecycle_error_formatting_and_restart():
    # 1. Connect failure must NOT report "connected" and must format actionable diagnostics.
    class _FailChannel:
        def on(self, _ev, _fn):
            return lambda: None

        async def connect_until_ready(self, timeout=20.0):
            exc = RuntimeError("event subscription long connection disabled")
            exc.code = 1000040350
            raise exc

        async def stop_background(self):
            return None

    adapter = FeishuAdapter({"app_id": "a", "app_secret": "s"}, channel=_FailChannel())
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

    # 2. Successful connect resolves bot identity, stops fast (<1s), and restarts cleanly.
    connects = []
    disconnects = []

    class _OkChannel:
        def __init__(self):
            self._connected = False
            self.bot_identity = SimpleNamespace(open_id="ou_mock", name="lobe-mock")

        def on(self, _ev, _fn):
            return lambda: None

        async def connect_until_ready(self, timeout=20.0):
            connects.append(1)
            self._connected = True

        async def stop_background(self):
            if self._connected:
                disconnects.append(1)
            self._connected = False

        def connection_snapshot(self):
            return SimpleNamespace(
                state="connected" if self._connected else "idle",
                ready=self._connected,
                reconnect_attempts=0,
                last_error=None,
            )

    adapter2 = FeishuAdapter({"app_id": "a", "app_secret": "s"}, channel=_OkChannel())
    for expected in (1, 2):
        adapter2.start(lambda m: None)
        end2 = time.time() + 5.0
        while time.time() < end2 and adapter2.status()["state"] != "connected":
            time.sleep(0.05)
        st2 = adapter2.status()
        assert st2["state"] == "connected"
        assert st2["bot_name"] == "lobe-mock" and st2["bot_open_id"] == "ou_mock"
        assert len(connects) == expected
        t0 = time.monotonic()
        adapter2.stop()
        assert time.monotonic() - t0 < 1.0
        assert adapter2.status()["state"] == "stopped"
        assert len(disconnects) == expected


def test_feishu_event_registration_markdown_cards_fallback_edit_and_zero_recall():
    registered = []
    patched = []
    recalls = []

    class _FakeChannel:
        def on(self, event_name, _fn):
            registered.append(event_name)
            return lambda: None

        async def connect_until_ready(self, timeout=20.0):
            return None

        async def stop_background(self):
            return None

        async def update_card(self, message_id, card):
            patched.append((message_id, card))
            return SimpleNamespace(success=True, message_id=message_id, error=None, raw={"code": 0})

        async def recall_message(self, message_id):
            recalls.append(message_id)
            return SimpleNamespace(success=True)

    ad_reg = FeishuAdapter({"app_id": "a", "app_secret": "s", "bot_open_id": "ou_b"}, channel=_FakeChannel())
    ad_reg.start(lambda m: None)
    time.sleep(0.1)
    ad_reg.stop()
    for ev in ("message", "cardAction", "reconnecting", "reconnected", "error"):
        assert ev in registered

    assert has_markdown_formatting("plain text only") is False
    assert has_markdown_formatting("use `ls -la`") is True
    assert has_markdown_formatting("```py\nprint(1)\n```") is True
    assert has_markdown_formatting("# Heading") is True
    assert has_markdown_formatting("**bold**") is True
    card = build_markdown_card("`hello`")
    assert card["schema"] == "2.0" and card["body"]["elements"][0]["tag"] == "markdown"

    sent = []
    fail_card = [False]

    def _deliver(cid, mtype, content, reply_to):
        if mtype == "interactive" and fail_card[0]:
            raise RuntimeError("card rejected")
        sent.append((cid, mtype, content, reply_to))
        return f"om_{len(sent)}"

    ad = FeishuAdapter({"app_id": "a", "app_secret": "s"}, channel=_FakeChannel())
    ad._deliver_raw = _deliver
    try:
        pid = ad.send(OutboundMessage(chat_id="oc_1", text="Running `bash`…", progress=True))
        assert pid == "om_1" and sent[0][1] == "interactive"
        assert ad.edit("oc_1", pid, "Finished `bash`") is True
        assert len(patched) == 1
        assert patched[0][1]["body"]["elements"][0]["content"] == "Finished `bash`"

        # Final Markdown reply renders as interactive card with ZERO recall/delete calls.
        final_id = ad.send(OutboundMessage(chat_id="oc_1", text="Result: `ok`", reply_to="om_user"))
        assert final_id == "om_2" and sent[1][1] == "interactive"
        assert ad.delete("oc_1", pid) is False
        assert recalls == []

        # When card delivery fails, falls back gracefully to msg_type="text".
        fail_card[0] = True
        fb_id = ad.send(OutboundMessage(chat_id="oc_1", text="Fallback `code`"))
        assert fb_id == "om_3" and sent[2][1] == "text" and sent[2][2]["text"] == "Fallback `code`"
    finally:
        ad.stop()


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


def test_telegram_and_email_wait_for_first_poll_before_connected():
    import threading
    from freehand.gateway.adapters.email import EmailAdapter

    # Telegram: initial auth error must not set connected.
    tg_states: list[str] = []
    tg_stop = threading.Event()
    tg_fail = TelegramAdapter({"bot_token": "tok"})

    def fail_poll(*, timeout=None):
        assert timeout == 0
        raise RuntimeError("unauthorized")

    tg_fail.poll_once = fail_poll
    try:
        tg_fail._run_poll(tg_stop, tg_states.append)
        raise AssertionError("expected RuntimeError")
    except RuntimeError:
        pass
    assert tg_states == []

    # Telegram: first poll uses timeout=0, sets connected only after returning, then uses timeout=None.
    tg_calls: list[int | None] = []
    tg_states.clear()
    tg_stop.clear()
    tg_ok = TelegramAdapter({"bot_token": "tok"})

    def ok_tg_poll(*, timeout=None):
        tg_calls.append(timeout)
        assert ("connected" in tg_states) is (len(tg_calls) >= 2)
        if len(tg_calls) >= 2:
            tg_stop.set()
        return 0

    tg_ok.poll_once = ok_tg_poll
    tg_ok._run_poll(tg_stop, tg_states.append)
    assert tg_calls == [0, None]
    assert tg_states == ["connected"]

    # Email: initial poll failure must not set connected; success sets connected only after returning.
    em_states: list[str] = []
    em_stop = threading.Event()
    em_fail = EmailAdapter({
        "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test",
        "address": "a@example.test",
        "password": "pw",
    })

    def fail_em_poll():
        raise RuntimeError("imap auth failed")

    em_fail.poll_once = fail_em_poll
    try:
        em_fail._run_poll(em_stop, em_states.append)
        raise AssertionError("expected RuntimeError")
    except RuntimeError:
        pass
    assert em_states == []

    em_states.clear()
    em_stop.clear()
    em_ok = EmailAdapter({
        "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test",
        "address": "a@example.test",
        "password": "pw",
        "poll_interval_s": 0.0,
    })

    def ok_em_poll():
        assert em_states == []
        em_stop.set()
        return 0

    em_ok.poll_once = ok_em_poll
    em_ok._run_poll(em_stop, em_states.append)
    assert em_states == ["connected"]

    # Telegram: marks connected right after getUpdates succeeds (before _on_message),
    # and stays non-connected while retrying an initial HTTP 429.
    import io

    tg_retry_states: list[str] = []
    tg_retry_events: list[str] = []
    tg_retry_stop = threading.Event()
    tg_retry_calls = [0]

    def tg_retry_opener(_req, timeout=0):
        tg_retry_calls[0] += 1
        if tg_retry_calls[0] == 1:
            tg_retry_events.append("429")
            err = urllib.error.HTTPError(
                "https://api.telegram.org/botx/getUpdates",
                429,
                "Too Many Requests",
                {},
                io.BytesIO(json.dumps({"parameters": {"retry_after": 0.01}}).encode()),
            )
            raise err
        tg_retry_events.append("getUpdates_ok")
        assert tg_retry_states == []
        return _FakeResp(json.dumps({
            "ok": True,
            "result": [{"update_id": 1, "message": {
                "message_id": 10,
                "chat": {"id": 99, "type": "private"},
                "from": {"id": 99},
                "text": "hi",
            }}],
        }).encode())

    orig_wait = tg_retry_stop.wait
    tg_retry_stop.wait = lambda _t: False if tg_retry_calls[0] == 1 else orig_wait(0)
    tg_retry = TelegramAdapter({"bot_token": "tok"}, opener=tg_retry_opener)
    tg_retry._on_message = lambda _m: (
        tg_retry_events.append(f"on_message:{tg_retry_states[-1] if tg_retry_states else 'none'}"),
        tg_retry_stop.set(),
    )
    tg_retry._run_poll(tg_retry_stop, lambda st: (tg_retry_states.append(st), tg_retry_events.append(f"state:{st}")))
    assert tg_retry_states == ["connected"]
    assert tg_retry_events == ["429", "getUpdates_ok", "state:connected", "on_message:connected"]

    # Email: marks connected right after connect/login/select/search (before fetch, _on_message, logout).
    em_seq_events: list[str] = []
    em_seq_states: list[str] = []
    em_seq_stop = threading.Event()
    raw_mail = b"From: u@example.test\r\nTo: a@example.test\r\nSubject: Hi\r\nMessage-ID: <1@example.test>\r\n\r\nhello"

    class _FakeImap:
        def login(self, _u, _p):
            em_seq_events.append("login")

        def select(self, _f):
            em_seq_events.append("select")

        def search(self, *_a):
            em_seq_events.append("search")
            assert em_seq_states == []
            return "OK", [b"1"]

        def fetch(self, _uid, _spec):
            em_seq_events.append(f"fetch:{em_seq_states[-1] if em_seq_states else 'none'}")
            return "OK", [(b"1 (RFC822)", raw_mail)]

        def logout(self):
            em_seq_events.append(f"logout:{em_seq_states[-1] if em_seq_states else 'none'}")

    em_seq = EmailAdapter(
        {
            "imap_host": "imap.example.test",
            "smtp_host": "smtp.example.test",
            "address": "a@example.test",
            "password": "pw",
            "poll_interval_s": 0.0,
        },
        imap_factory=lambda _h, _p: _FakeImap(),
    )
    em_seq._on_message = lambda _m: (
        em_seq_events.append(f"on_message:{em_seq_states[-1] if em_seq_states else 'none'}"),
        em_seq_stop.set(),
    )
    em_seq._run_poll(em_seq_stop, lambda st: (em_seq_states.append(st), em_seq_events.append(f"state:{st}")))
    assert em_seq_states == ["connected"]
    assert em_seq_events == [
        "login",
        "select",
        "search",
        "state:connected",
        "fetch:connected",
        "on_message:connected",
        "logout:connected",
    ]


def test_dingtalk_and_reconnect_loop_redact_tickets(caplog):
    import logging
    from freehand.gateway.adapters.dingtalk import DingTalkAdapter
    from freehand.gateway.base import ReconnectLoop

    fake_ticket = "dt_secret_ticket_never_log_8821"
    adapter = DingTalkAdapter({"client_id": "cid", "client_secret": "csec"})
    adapter._post_json = lambda *_a, **_kw: {"endpoint": "", "ticket": fake_ticket, "code": "err"}
    try:
        adapter.open_stream_endpoint()
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert fake_ticket not in str(exc)
        assert "<redacted>" in str(exc)

    def boom_worker(_stop_event, _set_state):
        raise RuntimeError(f"failed with {{'ticket': '{fake_ticket}'}} and ?ticket={fake_ticket}&a=1")

    loop = ReconnectLoop("dingtalk", boom_worker, base_delay_s=0.05)
    orig_set_state = loop.set_state

    def stop_on_reconnect(state, error=None):
        orig_set_state(state, error)
        if state == "reconnecting":
            loop.stop_event.set()

    loop.set_state = stop_on_reconnect
    with caplog.at_level(logging.ERROR, logger="freehand.gateway.base"):
        loop._run()
    err_logs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert err_logs and all(fake_ticket not in m for m in err_logs)
    assert all("<redacted>" in m for m in err_logs)
    assert err_logs[0].count("<redacted>") == 2
