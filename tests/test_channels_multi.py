"""Unit and integration tests for Discord, Slack, DingTalk, Email adapters, fallback notify, and hot-reload."""
from __future__ import annotations

import asyncio
import io
import json
import stat
import threading
import time
from email.message import EmailMessage
from typing import Any

from fake_providers import FakeChat
from freehand import cli, server, session
from freehand.assistant import home as assistant_home
from freehand.gateway.adapters.dingtalk import DingTalkAdapter, parse_dingtalk_message
from freehand.gateway.adapters.discord import DiscordAdapter, parse_discord_message
from freehand.gateway.adapters.email import EmailAdapter, parse_email_bytes
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.adapters.slack import SlackAdapter, parse_slack_event
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage, OutboundMessage, PlatformAdapter


class _FakeResp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.status = status
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self._buf = io.BytesIO(raw)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


class _FakeWS:
    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._q: asyncio.Queue[str] = asyncio.Queue()
        for f in frames:
            self._q.put_nowait(json.dumps(f))
        self.closed = False

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.closed = True

    async def recv(self) -> str:
        return await self._q.get()

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True
        self._q.put_nowait("")


def test_discord_adapter_ws_parsing_rest_and_fast_stop():
    assert parse_discord_message({"author": {"id": "1", "bot": True}, "channel_id": "c1", "content": "hi"}) is None
    assert parse_discord_message(
        {"author": {"id": "u1"}, "channel_id": "g1", "guild_id": "srv1", "content": "hello"},
        bot_user_id="bot1",
        require_mention_in_groups=True,
    ) is None
    grp = parse_discord_message(
        {
            "id": "m1",
            "author": {"id": "u1", "username": "alice"},
            "channel_id": "g1",
            "guild_id": "srv1",
            "content": "<@bot1> check status",
            "mentions": [{"id": "bot1"}],
        },
        bot_user_id="bot1",
        require_mention_in_groups=True,
    )
    assert grp is not None and not grp.is_dm and grp.mentioned_bot and grp.text == "check status"

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_open(req: Any, timeout: float = 10.0) -> _FakeResp:
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((req.get_method(), req.full_url, body))
        return _FakeResp({"id": "out-1"})

    received: list[InboundMessage] = []
    ws_obj = _FakeWS([
        {"op": 10, "d": {"heartbeat_interval": 60000}},
        {"op": 0, "s": 1, "t": "READY", "d": {"user": {"id": "bot-9"}}},
        {
            "op": 0,
            "s": 2,
            "t": "MESSAGE_CREATE",
            "d": {"id": "dm-1", "channel_id": "ch-dm", "author": {"id": "owner"}, "content": "hi ray"},
        },
    ])
    adapter = DiscordAdapter(
        {"bot_token": "fake-discord-token"},
        opener=fake_open,
        ws_factory=lambda _url: ws_obj,
    )
    adapter.start(received.append)
    try:
        deadline = time.time() + 3.0
        while not received and time.time() < deadline:
            time.sleep(0.02)
        assert len(received) == 1 and received[0].is_dm and received[0].text == "hi ray"
        assert ws_obj.sent[0]["op"] == 2  # IDENTIFY
        assert adapter.bot_user_id == "bot-9"
        long_text = "x" * 2500
        mid = adapter.send(OutboundMessage(chat_id="ch-dm", text=long_text, reply_to="dm-1"))
        assert mid == "out-1"
        posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/messages")]
        assert len(posts) == 2 and all(len(c[2]["content"]) <= 2000 for c in posts)
        assert adapter.edit("ch-dm", "out-1", "updated") is True
        assert adapter.react("ch-dm", "dm-1", "OK") is True
        assert adapter.delete("ch-dm", "out-1") is True
    finally:
        t0 = time.monotonic()
        adapter.stop()
        assert time.monotonic() - t0 < 2.0


def test_slack_adapter_socket_mode_threading_and_fast_stop():
    assert parse_slack_event({"event": {"type": "message", "bot_id": "B1", "channel": "D1", "text": "x"}}) is None
    assert parse_slack_event(
        {"event": {"type": "message", "user": "U1", "channel": "C1", "text": "hi"}},
        bot_user_id="UBOT",
        require_mention_in_groups=True,
    ) is None
    ev = parse_slack_event(
        {"event": {"type": "app_mention", "user": "U1", "channel": "C1", "text": "<@UBOT> ping", "ts": "123.4"}},
        bot_user_id="UBOT",
        require_mention_in_groups=True,
    )
    assert ev is not None and not ev.is_dm and ev.mentioned_bot and ev.text == "ping" and ev.reply_to == "123.4"

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_open(req: Any, timeout: float = 10.0) -> _FakeResp:
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        method = req.full_url.rsplit("/", 1)[-1]
        calls.append((method, body))
        if method == "auth.test":
            return _FakeResp({"ok": True, "user_id": "UBOT"})
        if method == "apps.connections.open":
            return _FakeResp({"ok": True, "url": "wss://slack.example.test/link"})
        return _FakeResp({"ok": True, "ts": "999.1"})

    received: list[InboundMessage] = []
    ws_obj = _FakeWS([
        {
            "envelope_id": "env-1",
            "type": "events_api",
            "payload": {
                "event": {"type": "message", "channel_type": "im", "channel": "D1",
                          "user": "U1", "text": "hello", "ts": "10.1"},
            },
        },
        {"envelope_id": "env-2", "type": "disconnect"},
    ])
    adapter = SlackAdapter(
        {"app_token": "xapp-test", "bot_token": "xoxb-test"},
        opener=fake_open,
        ws_factory=lambda _url: ws_obj,
    )
    adapter.start(received.append)
    try:
        deadline = time.time() + 3.0
        while not received and time.time() < deadline:
            time.sleep(0.02)
        assert len(received) == 1 and received[0].is_dm and received[0].text == "hello"
        assert any(s.get("envelope_id") == "env-1" for s in ws_obj.sent)
        ts = adapter.send(OutboundMessage(chat_id="D1", text="reply", reply_to="10.1"))
        assert ts == "999.1"
        assert any(m == "chat.postMessage" and b.get("thread_ts") == "10.1" for m, b in calls)
        assert adapter.edit("D1", "999.1", "new") is True
        assert adapter.react("D1", "10.1", "OK") is True
        assert adapter.delete("D1", "999.1") is True
    finally:
        t0 = time.monotonic()
        adapter.stop()
        assert time.monotonic() - t0 < 2.0


def test_dingtalk_adapter_stream_ping_callback_webhook_and_openapi_fallback():
    dm = parse_dingtalk_message({
        "conversationType": "1",
        "senderStaffId": "staff-1",
        "senderNick": "Owner",
        "msgId": "dt-1",
        "msgtype": "text",
        "text": {"content": "hello ding"},
    })
    assert dm is not None and dm.is_dm and dm.chat_id == "staff-1" and dm.text == "hello ding"

    grp = parse_dingtalk_message({
        "conversationType": "2",
        "conversationId": "cid-1",
        "senderStaffId": "staff-1",
        "msgtype": "richtext",
        "content": {"richText": [{"text": "part1"}, {"text": "part2"}]},
    })
    assert grp is not None and not grp.is_dm and grp.chat_id == "cid-1" and grp.text == "part1 part2"

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_open(req: Any, timeout: float = 10.0) -> _FakeResp:
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append((req.full_url, body))
        if req.full_url.endswith("/gateway/connections/open"):
            return _FakeResp({"endpoint": "wss://dt.example.test/ws", "ticket": "tk-1"})
        if req.full_url.endswith("/oauth2/accessToken"):
            return _FakeResp({"accessToken": "dt-tok", "expireIn": 7200})
        return _FakeResp({"processQueryKey": "pqk-1"})

    received: list[InboundMessage] = []
    ws_obj = _FakeWS([
        {"type": "SYSTEM", "headers": {"messageId": "p1", "topic": "ping"}, "data": '{"opaque":"1"}'},
        {
            "type": "CALLBACK",
            "headers": {"messageId": "c1", "topic": "/v1.0/im/bot/messages/get"},
            "data": json.dumps({
                "conversationType": "1",
                "senderStaffId": "staff-1",
                "msgId": "m-dt",
                "msgtype": "text",
                "text": {"content": "ping ray"},
                "sessionWebhook": "https://wh.example.test/reply",
            }),
        },
    ])
    adapter = DingTalkAdapter(
        {"client_id": "cid", "client_secret": "csec"},
        opener=fake_open,
        ws_factory=lambda _url: ws_obj,
    )
    adapter.start(received.append)
    try:
        deadline = time.time() + 3.0
        while not received and time.time() < deadline:
            time.sleep(0.02)
        assert len(received) == 1 and received[0].text == "ping ray"
        assert any(s.get("code") == 200 and s["headers"]["messageId"] == "p1" for s in ws_obj.sent)
        assert any(s.get("code") == 200 and s["headers"]["messageId"] == "c1" for s in ws_obj.sent)
        # Reply prefers cached sessionWebhook.
        adapter.send(OutboundMessage(chat_id="staff-1", text="via webhook"))
        assert any(url == "https://wh.example.test/reply" for url, _ in calls)
        # Proactive outbound without webhook falls back to OpenAPI.
        mid = adapter.send(OutboundMessage(chat_id="staff-other", text="proactive"))
        assert mid == "pqk-1"
        assert any("/robot/oToMessages/batchSend" in url for url, _ in calls)
    finally:
        t0 = time.monotonic()
        adapter.stop()
        assert time.monotonic() - t0 < 2.0


def test_email_adapter_pure_stdlib_imap_smtp_threading_and_filters():
    msg = EmailMessage()
    msg["From"] = "Owner <OWNER@Example.com>"
    msg["To"] = "bot@example.com"
    msg["Subject"] = "Daily check"
    msg["Message-ID"] = "<orig-1@example.com>"
    msg.set_content("Please check status.")
    parsed = parse_email_bytes(msg.as_bytes(), own_address="bot@example.com")
    assert parsed is not None and parsed.sender_id == "owner@example.com" and parsed.is_dm
    assert "[Subject: Daily check]" in parsed.text

    # Own emails and auto-submitted replies are ignored.
    own = EmailMessage()
    own["From"] = "bot@example.com"
    own["Subject"] = "Loop"
    own.set_content("ignore")
    assert parse_email_bytes(own.as_bytes(), own_address="bot@example.com") is None

    auto = EmailMessage()
    auto["From"] = "noreply@example.com"
    auto["Auto-Submitted"] = "auto-replied"
    auto.set_content("OOO")
    assert parse_email_bytes(auto.as_bytes(), own_address="bot@example.com") is None

    sent_emails: list[EmailMessage] = []

    class _FakeIMAP:
        def login(self, _u: str, _p: str) -> None:
            return None

        def select(self, _f: str) -> tuple[str, list[bytes]]:
            return "OK", [b"1"]

        def search(self, _cs: Any, _q: str) -> tuple[str, list[bytes]]:
            return "OK", [b"1"]

        def fetch(self, _uid: bytes, _spec: str) -> tuple[str, list[Any]]:
            return "OK", [(b"1 (RFC822)", msg.as_bytes())]

        def logout(self) -> None:
            return None

    class _FakeSMTP:
        def login(self, _u: str, _p: str) -> None:
            return None

        def send_message(self, em: EmailMessage) -> None:
            sent_emails.append(em)

        def quit(self) -> None:
            return None

    got: list[InboundMessage] = []
    adapter = EmailAdapter(
        {
            "imap_host": "imap.test",
            "smtp_host": "smtp.test",
            "address": "bot@example.com",
            "password": "secret-password",
        },
        imap_factory=lambda _h, _p: _FakeIMAP(),
        smtp_factory=lambda _h, _p: _FakeSMTP(),
    )
    adapter._on_message = got.append
    assert adapter.poll_once() == 1
    assert got[0].sender_id == "owner@example.com"
    adapter.send(OutboundMessage(chat_id="owner@example.com", text="All green."))
    assert len(sent_emails) == 1
    assert sent_emails[0]["Subject"] == "Re: Daily check"
    assert sent_emails[0]["In-Reply-To"] == "<orig-1@example.com>"
    assert "<orig-1@example.com>" in sent_emails[0]["References"]

    adapter.send(OutboundMessage(chat_id="owner@example.com", text="Digest", metadata={"subject": "Weekly Digest"}))
    assert sent_emails[1]["Subject"] == "Weekly Digest"


class _StubChannelAdapter(PlatformAdapter):
    def __init__(self, platform: str, *, state: str = "connected", fail_send: bool = False) -> None:
        self.platform = platform
        self._state = state
        self.fail_send = fail_send
        self.sent: list[OutboundMessage] = []
        self._on_message = None

    def start(self, on_message: Any) -> None:
        self._on_message = on_message

    def stop(self) -> None:
        self._state = "stopped"

    def send(self, message: OutboundMessage) -> str | None:
        if self.fail_send:
            raise RuntimeError(f"{self.platform} send failed")
        self.sent.append(message)
        return f"{self.platform}-out-{len(self.sent)}"

    def status(self) -> dict[str, Any]:
        return {"platform": self.platform, "state": self._state, "error": None, "reconnects": 0}


def test_cross_channel_unified_identity_fallback_broadcast_and_hot_reload(tmp_path, capsys):
    srv = FakeChat([
        {"content": "Reply to local"},
        {"content": "Reply to email"},
    ])
    httpd, hub = server.make_server(tmp_path, 0, persistent=True)
    local = LocalAdapter()
    failing_dc = _StubChannelAdapter("discord", state="connected", fail_send=True)
    healthy_sl = _StubChannelAdapter("slack", state="connected", fail_send=False)
    store = ChannelStore()
    store.allow_owner("local", "owner-1")
    store.allow_owner("email", "Owner@Example.com")
    store.allow_owner("discord", "dc-owner")
    store.allow_owner("slack", "sl-owner")
    gw = GatewayManager(hub, store=store, adapters={"local": local, "discord": failing_dc, "slack": healthy_sl})
    hub.gateway = gw
    gw.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "mock-chat")
        session.save_setting("api_base", srv.url)

        # Case-insensitive email owner allowlist.
        assert store.is_owner("email", "owner@example.com") is True

        # Canonical session shared across local and discord.
        r1 = local.submit({"text": "Hello from local", "chat_id": "local-dm", "sender_id": "owner-1"},
                          wait=True, timeout=20)
        sid1 = r1["result"]["session_id"]
        canon = hub.ensure_assistant_session()
        deadline = time.time() + 10
        while canon.busy and time.time() < deadline:
            time.sleep(0.02)

        store.record_owner_dm("slack", "sl-dm", user_id="sl-owner")
        dc_res = gw.handle_inbound(InboundMessage(
            platform="discord", chat_id="dc-dm", sender_id="dc-owner", is_dm=True, text="Hello from discord",
            message_id="dc-m1",
        ))
        assert dc_res["session_id"] == sid1
        deadline = time.time() + 10
        while canon.busy and time.time() < deadline:
            time.sleep(0.02)

        # Primary owner DM is now discord (which fails send); auto notify falls back to slack!
        auto_res = gw.notify_owner("Fallback alert", channel="auto")
        assert auto_res["delivered"] is True
        assert auto_res["platform"] == "slack"
        assert auto_res["fallback_used"] is True
        assert len(healthy_sl.sent) == 1 and healthy_sl.sent[0].text == "Fallback alert"

        # Broadcast sends to all healthy connected paired channels.
        all_res = gw.notify_owner("Broadcast alert", channel="all")
        assert all_res["delivered"] is True and all_res["channel"] == "all"
        assert any(r["platform"] == "slack" and r["delivered"] for r in all_res["results"])

        # CLI add-channel writes 0600, redacts secret, and hot-reloads without dropping canonical session!
        assert cli.main([
            "gateway", "add-channel", "email",
            "--set", "imap_host=imap.example.test",
            "--set", "smtp_host=smtp.example.test",
            "--set", "address=bot@example.test",
            "--env-ref", "password=TEST_EMAIL_PW",
            "--disable",
            "--reload",
            "--json",
        ]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True and out["reload"]["ok"] is True
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        assert assistant_home.get_canonical_session_id() == sid1

        # Remove channel + reload cleanly.
        assert cli.main(["gateway", "remove-channel", "email", "--reload", "--json"]) == 0
        rm_out = json.loads(capsys.readouterr().out)
        assert rm_out["removed"] is True and rm_out["reload"]["ok"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
