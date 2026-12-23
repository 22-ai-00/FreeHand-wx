"""Offline tests for Ray v0.2.7: CIDR NO_PROXY, bounded failover/gateway retries, Feishu feedback, daemon env."""
from __future__ import annotations

import http.server
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fake_providers import FakeChat
from freehand import control, daemon, net, session
from freehand.assistant import home as assistant_home
from freehand.assistant import providers as asst_providers
from freehand.gateway import service as gw_service
from freehand.gateway.manager import GatewayManager, _DeliveryStream
from freehand.gateway.security import ChannelStore
from freehand.gateway.types import InboundMessage, OutboundMessage, PlatformAdapter
from freehand.runtime import auth, providers as rt_providers, wsclient


# ---- 1. CIDR NO_PROXY + loopback bypass -------------------------------------------------------------------------- #
def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)


def test_proxy_bypass_cidr_rules_and_empty_env_no_fallthrough(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("NO_PROXY", "10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, fd00::/8, .example.com, "
                       "10.20.30.40:8317, [fe80::/10]:9000, http://198.51.100.5/")
    monkeypatch.setenv("no_proxy", "203.0.113.0/24, 198.51.100.9:443")

    # Loopback always bypassed regardless of NO_PROXY.
    for host in ("127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost", "api.localhost", "LOCALHOST.",
                 "::ffff:127.0.0.1"):
        assert auth.proxy_bypass_cidr(host, 8317) is True, host

    # IPv4 CIDRs.
    assert auth.proxy_bypass_cidr("10.20.30.40", 80) is True
    assert auth.proxy_bypass_cidr("172.16.5.4", 443) is True
    assert auth.proxy_bypass_cidr("192.168.1.10", 11434) is True
    assert auth.proxy_bypass_cidr("198.51.100.5", 8080) is True
    assert auth.proxy_bypass_cidr("203.0.113.42", 443) is True
    assert auth.proxy_bypass_cidr("198.51.100.10", 8080) is False
    assert auth.proxy_bypass_cidr("172.32.0.1", 443) is False

    # IPv6 CIDRs and zone suffixes.
    assert auth.proxy_bypass_cidr("fd12:3456::1", 8317) is True
    assert auth.proxy_bypass_cidr("[fd12:3456::1]", 8317) is True
    assert auth.proxy_bypass_cidr("fe80::1%en0", 9000) is True
    assert auth.proxy_bypass_cidr("fe80::1%en0", 9001) is False
    assert auth.proxy_bypass_cidr("2001:db8::1", 443) is False

    # Domain suffixes.
    assert auth.proxy_bypass_cidr("example.com", 443) is True
    assert auth.proxy_bypass_cidr("api.example.com", 443) is True
    assert auth.proxy_bypass_cidr("notexample.com", 443) is False

    # Port-qualified rule matches only the declared port.
    assert auth.proxy_bypass_cidr("198.51.100.9", 443) is True
    assert auth.proxy_bypass_cidr("198.51.100.9", 80) is False
    assert auth.proxy_bypass_cidr("198.51.100.9", None) is False

    # Port-only check without broad CIDR overlap.
    monkeypatch.setenv("NO_PROXY", "10.20.30.40:8317")
    monkeypatch.delenv("no_proxy", raising=False)
    assert auth.proxy_bypass_cidr("10.20.30.40", 8317) is True
    assert auth.proxy_bypass_cidr("10.20.30.40", 8080) is False
    assert auth.proxy_bypass_cidr("10.20.30.40", None) is False

    # Wildcard bypasses everything.
    monkeypatch.setenv("NO_PROXY", "*")
    assert auth.proxy_bypass_cidr("203.0.113.9", 443) is True

    # Explicit empty NO_PROXY="" must NOT fall through to OS urllib.request.proxy_bypass.
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setattr(urllib.request, "proxy_bypass",
                        lambda _h: (_ for _ in ()).throw(AssertionError("should not fall through")))
    assert auth.proxy_bypass_cidr("198.51.100.10", 80) is False
    assert auth.proxy_bypass_cidr("127.0.0.1", 80) is True

    # When neither env var is set, fall back to urllib.request.proxy_bypass.
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda h: h == "bypass.example.test")
    assert auth.proxy_bypass_cidr("bypass.example.test", 443) is True
    assert auth.proxy_bypass_cidr("other.example.test", 443) is False


def test_cidr_proxy_handler_api_opener_wsclient_net_and_anthropic(monkeypatch):
    _clear_proxy_env(monkeypatch)
    proxy_hits: list[str] = []

    class DirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"via": "direct"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            proxy_hits.append(self.path)
            body = json.dumps({"via": "proxy"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    direct = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DirectHandler)
    fake_proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    threading.Thread(target=direct.serve_forever, daemon=True).start()
    threading.Thread(target=fake_proxy.serve_forever, daemon=True).start()
    try:
        proxy_url = f"http://127.0.0.1:{fake_proxy.server_port}"
        direct_url = f"http://127.0.0.1:{direct.server_port}/ok"
        public_url = "http://198.51.100.10:8080/ok"
        private_url = "http://10.20.30.40:8317/v1/models"

        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.setenv("http_proxy", proxy_url)
        monkeypatch.setenv("HTTPS_PROXY", proxy_url)
        monkeypatch.setenv("https_proxy", proxy_url)
        monkeypatch.setenv("NO_PROXY", "10.0.0.0/8, 192.0.2.5:8080")
        monkeypatch.setattr(urllib.request, "_opener", None)

        # Direct loopback succeeds even with proxy set.
        with auth.api_opener().open(direct_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "direct"
        assert proxy_hits == []

        # CIDRProxyHandler returns None for private CIDR target and routes public target via proxy.
        handler = auth.CIDRProxyHandler({"http": proxy_url, "https": proxy_url})
        assert handler.proxy_open(urllib.request.Request(private_url), proxy_url, "http") is None
        with auth.api_opener().open(public_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "proxy"
        assert proxy_hits == [public_url]

        # net helpers honor loopback + CIDR NO_PROXY while still proxying public URLs.
        assert net.is_loopback_url("http://sub.localhost:8080/x") is True
        assert net.should_bypass_proxy(direct_url) is True
        assert net.should_bypass_proxy(private_url) is True
        assert net.should_bypass_proxy("http://192.0.2.5:8080/x") is True
        assert net.should_bypass_proxy("http://192.0.2.5:9090/x") is False
        assert net.should_bypass_proxy(public_url) is False
        with net.build_opener_for_url(public_url).open(public_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "proxy"
        with net.urlopen(direct_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "direct"
        assert len(proxy_hits) == 2

        # wsclient._proxy_for respects CIDR, loopback, port rules, and default ports.
        assert wsclient._proxy_for("ws", "127.0.0.1", 8080) is None
        assert wsclient._proxy_for("wss", "10.20.30.40", 8317) is None
        assert wsclient._proxy_for("ws", "192.0.2.5", 8080) is None
        assert wsclient._proxy_for("ws", "192.0.2.5", 9090) == proxy_url
        assert wsclient._proxy_for("wss", "api.example.test") == proxy_url
        monkeypatch.setenv("NO_PROXY", "api.example.test:443")
        assert wsclient._proxy_for("wss", "api.example.test") is None
        assert wsclient._proxy_for("ws", "api.example.test") == proxy_url

        # anthropic_client mounts no-proxy bypass for CIDR-matched private endpoints only.
        monkeypatch.setenv("NO_PROXY", "10.0.0.0/8")
        with rt_providers.anthropic_client("fake", "http://10.20.30.40:8317/v1", timeout=2.0) as client:
            inner = client._client
            url_cls = type(inner.base_url)
            assert inner._transport_for_url(url_cls("http://10.20.30.40:8317/v1/messages")) is inner._transport
            assert inner._transport_for_url(url_cls("https://api.anthropic.com/v1/messages")) is not inner._transport

        # Dead proxy with empty NO_PROXY still bypasses loopback via api_opener and net.urlopen.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "")
        with auth.api_opener().open(direct_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "direct"
        with net.urlopen(direct_url, timeout=3.0) as resp:
            assert json.loads(resp.read())["via"] == "direct"
    finally:
        direct.shutdown()
        direct.server_close()
        fake_proxy.shutdown()
        fake_proxy.server_close()


# ---- 2 & 3. Failover starvation & gateway sole-candidate retry caps ---------------------------------------------- #
@pytest.mark.parametrize("msg", [
    "BrokenPipeError: [Errno 32] Broken pipe",
    "could not reach the service: [Errno 32] Broken pipe",
    "connection reset by peer",
    "connection refused",
    "connection failed",
    "request timed out",
    "stream idle timeout",
    "network unreachable",
    "URLError: tunnel failed",
])
def test_classify_failover_error_matches_connection_and_timeout_failures(msg):
    eligible, reason = asst_providers.classify_failover_error("error", msg)
    assert eligible is True and reason


@pytest.mark.parametrize("msg", [
    "192.0.2.10 answered HTTP 400: unknown provider for model gemini-neon.",
    "HTTP 400: model_not_found",
    "HTTP 400: unknown model foo",
    "HTTP 400: no available channel",
    "HTTP 400: The model bar does not exist",
    "HTTP 400: provider not found",
    "HTTP 400: channel not found",
    "HTTP 400: deployment dep-1 not found",
    "HTTP 400: not authorized for model gpt-x",
    "HTTP 400: invalid_model",
    "HTTP 400: unsupported model alpha",
    "HTTP 400: model beta is deprecated",
    "HTTP 400: no model access",
])
def test_classify_failover_error_http_400_provider_and_model_routing_positive(msg):
    eligible, reason = asst_providers.classify_failover_error("error", msg)
    assert eligible is True and reason


@pytest.mark.parametrize("msg", [
    "HTTP 400: invalid reasoning_effort",
    "HTTP 400: effort parameter is invalid",
    "HTTP 400: malformed request payload",
    "HTTP 400: rejected the compacted conversation",
])
def test_classify_failover_error_http_400_provider_and_model_routing_negative(msg):
    eligible, reason = asst_providers.classify_failover_error("error", msg)
    assert eligible is False and reason == ""


def _make_controller(tmp_path: Path, api_base: str, *, profile_name: str = "") -> control.Controller:
    overrides: dict[str, Any] = {
        "provider": "openai-chat",
        "model": "mock-m",
        "api_base": api_base,
        "auth": "none",
        "unbounded_connection_retries": True,
        "stream_max_retries": 5,
        "retry_budget_s": None,
    }
    if profile_name:
        overrides["profile_name"] = profile_name
    sdir = session.create(tmp_path, interactive=True, overrides=overrides)
    return control.Controller(sdir, tmp_path)


def test_failover_exits_primary_broken_pipe_without_duplicating_user_message(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_FAILOVER_RETRY_BUDGET_S", "1.0")
    fb_srv = FakeChat([{"content": "fallback answered"}])
    store = asst_providers.ProviderStore()
    store.add_profile("primary", protocol="openai-chat", api_base="http://10.20.30.40:8317/v1",
                      model="mock-primary", auth="none", activate=True)
    store.add_profile("backup", protocol="openai-chat", api_base=fb_srv.url,
                      model="mock-backup", auth="none")
    store.set_fallbacks(["backup"], cooldown_seconds=60.0)

    ctrl = _make_controller(tmp_path, "http://10.20.30.40:8317/v1", profile_name="primary")
    ctrl._provider_store_ref = store
    ctrl.agent.cfg.pop("retry_budget_s", None)
    orig_send = ctrl.agent.provider.send
    waits: list[float] = []
    primary_attempts = 0
    events: list[dict[str, Any]] = []
    ctrl.listeners.append(events.append)
    ctrl.agent._sleep = waits.append

    def scripted_send(agent, token, kind):
        nonlocal primary_attempts
        if str(agent.cfg.get("api_base") or "").startswith("http://10.20.30.40"):
            primary_attempts += 1
            raise urllib.error.URLError(BrokenPipeError(32, "Broken pipe"))
        return orig_send(agent, token, kind)

    monkeypatch.setattr(ctrl.agent.provider, "send", scripted_send)
    try:
        started = time.monotonic()
        ctrl._turn_source = "gateway:feishu"
        ok = ctrl.turn("Hello failover", [])
        elapsed = time.monotonic() - started
        assert ok is True
        assert elapsed < 5.0
        assert primary_attempts >= 1 and primary_attempts <= 4
        assert sum(waits) <= 1.0
        assert any(e.get("type") == "model_failover" and e.get("fallback") == "backup" for e in events)
        assert "retry_budget_s" not in ctrl.agent.cfg
        assert ctrl.agent.cfg["unbounded_connection_retries"] is True
        assert ctrl.agent.cfg["stream_max_retries"] == 5
        user_items = [
            it for it in ctrl.agent.items
            if it.get("role") == "user" and not str(it.get("content") or "").startswith("[harness]")
        ]
        assert len(user_items) == 1
        assert "Hello failover" in str(user_items[0].get("content") or "")
        assert len(fb_srv.requests) == 1
    finally:
        ctrl.closed = True
        fb_srv.close()


def test_failover_on_http_400_unknown_provider_without_duplicating_user_message(tmp_path, monkeypatch):
    fb_srv = FakeChat([{"content": "fallback answered"}])
    store = asst_providers.ProviderStore()
    store.add_profile("primary", protocol="openai-chat", api_base="http://192.0.2.10:8317/v1",
                      model="gemini-neon", auth="none", activate=True)
    store.add_profile("backup", protocol="openai-chat", api_base=fb_srv.url,
                      model="mock-backup", auth="none")
    store.set_fallbacks(["backup"], cooldown_seconds=60.0)

    ctrl = _make_controller(tmp_path, "http://192.0.2.10:8317/v1", profile_name="primary")
    ctrl._provider_store_ref = store
    orig_send = ctrl.agent.provider.send
    primary_attempts = 0
    events: list[dict[str, Any]] = []
    ctrl.listeners.append(events.append)

    def scripted_send(agent, token, kind):
        nonlocal primary_attempts
        if str(agent.cfg.get("api_base") or "").startswith("http://192.0.2.10"):
            primary_attempts += 1
            raise rt_providers.HTTPStatusError(
                400,
                '{"error": {"message": "unknown provider for model gemini-neon"}}',
            )
        return orig_send(agent, token, kind)

    monkeypatch.setattr(ctrl.agent.provider, "send", scripted_send)
    try:
        ok = ctrl.turn("Hello HTTP 400 failover", [])
        assert ok is True
        assert primary_attempts == 1
        failover_events = [e for e in events if e.get("type") == "model_failover" and e.get("fallback") == "backup"]
        assert len(failover_events) == 1
        assert "192.0.2.10 answered HTTP 400: unknown provider for model gemini-neon." in str(
            failover_events[0].get("reason") or ""
        )
        assert len(fb_srv.requests) == 1
        user_items = [
            it for it in ctrl.agent.items
            if it.get("role") == "user" and not str(it.get("content") or "").startswith("[harness]")
        ]
        assert len(user_items) == 1
        assert "Hello HTTP 400 failover" in str(user_items[0].get("content") or "")
    finally:
        ctrl.closed = True
        fb_srv.close()


def test_gateway_sole_candidate_caps_retries_and_interactive_stays_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_GATEWAY_RETRY_BUDGET_S", "0.5")
    ctrl = _make_controller(tmp_path, "http://10.20.30.40:8317/v1")
    waits: list[float] = []
    events: list[dict[str, Any]] = []
    ctrl.listeners.append(events.append)
    ctrl.agent._sleep = waits.append
    monkeypatch.setattr(
        ctrl.agent.provider,
        "send",
        lambda *_a, **_kw: (_ for _ in ()).throw(BrokenPipeError(32, "Broken pipe")),
    )
    try:
        ctrl.busy = True
        ctrl._turn_source = "gateway:feishu"
        ok = ctrl.turn("Hello sole gateway", [])
        ctrl.busy = False
        assert ok is False
        assert ctrl.busy is False
        assert sum(waits) <= 0.5
        turn_ends = [e for e in events if e.get("type") == "turn_end"]
        assert turn_ends and turn_ends[-1]["status"] == "error" and turn_ends[-1]["summary"]
        assert ctrl.agent.cfg["unbounded_connection_retries"] is True
        assert ctrl.agent.cfg["retry_budget_s"] is None
        assert ctrl.agent.cfg["stream_max_retries"] == 5

        # assistant.json["gateway_retry_budget_s"] override and explicit "unlimited" opt-out.
        monkeypatch.delenv("FREEHAND_GATEWAY_RETRY_BUDGET_S", raising=False)
        asst_cfg = assistant_home.assistant_home() / "assistant.json"
        asst_cfg.parent.mkdir(parents=True, exist_ok=True)
        asst_cfg.write_text(json.dumps({"gateway_retry_budget_s": 0.4}), encoding="utf-8")
        assert control._gateway_retry_budget_s() == pytest.approx(0.4)
        asst_cfg.write_text(json.dumps({"gateway_retry_budget_s": "unlimited"}), encoding="utf-8")
        assert control._gateway_retry_budget_s() is None

        # Non-gateway sole candidate leaves retry settings completely untouched.
        with ctrl._scoped_retry_policy(is_gateway=False, has_next_candidate=False):
            assert ctrl.agent.cfg["unbounded_connection_retries"] is True
            assert ctrl.agent.cfg["retry_budget_s"] is None
            assert ctrl.agent.cfg["stream_max_retries"] == 5
    finally:
        ctrl.closed = True


# ---- 4. Feishu _DeliveryStream retry/fallback & GatewayManager queued feedback ------------------------------------ #
class _FakeEditAdapter(PlatformAdapter):
    platform = "feishu"
    max_message_chars = 3800
    supports_edit = True

    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []
        self.edited: list[tuple[str, str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str, str]] = []
        self._seq = 0

    def start(self, on_message) -> None:
        return None

    def stop(self) -> None:
        return None

    def send(self, msg: OutboundMessage) -> str:
        self._seq += 1
        mid = f"m-{self._seq}"
        self.sent.append(msg)
        return mid

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        self.edited.append((chat_id, message_id, text))
        return True

    def delete(self, chat_id: str, message_id: str) -> bool:
        self.deleted.append((chat_id, message_id))
        return True

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        self.reactions.append((chat_id, message_id, emoji))
        return True

    def status(self) -> dict[str, Any]:
        return {"platform": self.platform, "state": "connected"}


class _DummyHub:
    def __init__(self, ctrl: Any) -> None:
        self.controllers = {ctrl.dir.name: ctrl}
        self._ctrl = ctrl

    def ensure_assistant_session(self) -> Any:
        return self._ctrl

    def controller(self, _sid: str) -> Any:
        return self._ctrl

    def expand(self, _ctrl: Any, text: str) -> str:
        return text


class _DummyController:
    def __init__(self, sdir: Path) -> None:
        self.dir = sdir
        self.lock = threading.RLock()
        self.listeners: list[Any] = []
        self.busy = True
        self.retry: dict[str, Any] | None = None
        self.asked_at = time.time()
        self.send_outcome = "queued"

    def send(self, *_a, **_kw) -> str:
        return self.send_outcome

    def image_file(self, _path: str):
        raise FileNotFoundError


def _wait_for(pred, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met before timeout")


@pytest.mark.parametrize("lang, retry_kw, fb_kw, err_kw", [
    ("zh", "模型连接重试中", "连接方式已自动切换", "错误："),
    ("en", "Retrying model connection", "Switching transport", "Error: "),
])
def test_delivery_stream_retry_fallback_throttle_redaction_and_error_reply(
    tmp_path, monkeypatch, lang, retry_kw, fb_kw, err_kw
):
    monkeypatch.setenv("RAY_LANG", lang)
    clock = [100.0]
    monkeypatch.setattr("freehand.gateway.manager.time.monotonic", lambda: clock[0])

    ctrl = _DummyController(tmp_path / "sess")
    ctrl.dir.mkdir(parents=True)
    adapter = _FakeEditAdapter()
    mgr = GatewayManager(_DummyHub(ctrl), store=ChannelStore(tmp_path / "channels.json"),
                         adapters={"feishu": adapter})
    stream = _DeliveryStream(mgr, (ctrl.dir.name, "feishu", "oc_1"), ctrl, adapter, "oc_1", "msg-1",
                             progress_interval_s=3.0)
    stream.start()
    try:
        # Attempt 1 short delay sets is_retrying without emitting stub.
        stream.inbox.put({"type": "retry", "attempt": 1, "wait_s": 0.2, "waiting_for_network": False,
                          "reason": "short blip"})
        _wait_for(lambda: stream.is_retrying)
        time.sleep(0.05)
        assert adapter.sent == []

        # Attempt 2 emits one redacted, truncated progress stub with /stop hint.
        raw_reason = ("http://user:pass@proxy.example.com:8118 Bearer secret-token-123456 "
                      "sk-1234567890abcdef " + ("x" * 160))
        stream.inbox.put({"type": "retry", "attempt": 2, "wait_s": 1.0, "reason": raw_reason})
        _wait_for(lambda: len(adapter.sent) == 1)
        stub = adapter.sent[0].text
        assert retry_kw in stub and "/stop" in stub
        assert "user:pass" not in stub and "secret-token-123456" not in stub
        assert "sk-1234567890abcdef" not in stub
        assert len(stub) < 180

        # Throttled within 15s window.
        clock[0] = 105.0
        stream.inbox.put({"type": "retry", "attempt": 3, "wait_s": 5.0, "reason": "still failing"})
        time.sleep(0.05)
        assert len(adapter.sent) == 1 and len(adapter.edited) == 0

        # After 15s, edits the same progress stub in place.
        clock[0] = 116.0
        stream.inbox.put({"type": "retry", "attempt": 4, "waiting_for_network": True, "reason": "broken pipe"})
        _wait_for(lambda: len(adapter.edited) == 1)
        assert adapter.edited[0][1] == "m-1" and retry_kw in adapter.edited[0][2]

        # transport_fallback updates progress after throttle interval.
        clock[0] = 132.0
        stream.inbox.put({"type": "transport_fallback"})
        _wait_for(lambda: len(adapter.edited) == 2)
        assert fb_kw in adapter.edited[1][2]

        # Text/tool_start reset is_retrying.
        stream.inbox.put({"type": "text", "delta": ""})
        _wait_for(lambda: not stream.is_retrying)
        stream.inbox.put({"type": "retry", "attempt": 1, "waiting_for_network": True, "reason": "offline"})
        _wait_for(lambda: stream.is_retrying)
        stream.inbox.put({"type": "tool_start", "name": "bash", "args": {}})
        _wait_for(lambda: not stream.is_retrying)

        # turn_end with error and no prior text delivers clear error reply and deletes progress stub.
        stream.inbox.put({"type": "turn_end", "status": "error", "summary": "upstream broken pipe"})
        _wait_for(lambda: len(adapter.sent) == 2 and len(adapter.deleted) == 1)
        assert err_kw in adapter.sent[1].text and "upstream broken pipe" in adapter.sent[1].text
        assert adapter.deleted[0] == ("oc_1", "m-1")
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)


def test_gateway_handle_inbound_queued_reaction_and_throttled_notices(tmp_path, monkeypatch):
    monkeypatch.setenv("RAY_LANG", "zh")
    clock = [200.0]
    monkeypatch.setattr("freehand.gateway.manager.time.monotonic", lambda: clock[0])

    sdir = tmp_path / "sess"
    sdir.mkdir()
    ctrl = _DummyController(sdir)
    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "owner-1")
    adapter = _FakeEditAdapter()
    mgr = GatewayManager(_DummyHub(ctrl), store=store, adapters={"feishu": adapter})

    key = (sdir.name, "feishu", "oc_dm")
    stream = _DeliveryStream(mgr, key, ctrl, adapter, "oc_dm", "orig-1")
    stream.started_at = 195.0  # only 5s elapsed
    mgr._deliveries[key] = stream

    # Fast normal turn (<20s, not retrying): only THINKING reaction, no text spam.
    res1 = mgr.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_dm", sender_id="owner-1",
        message_id="q-1", is_dm=True, text="hi 1",
    ))
    assert res1["status"] == "queued"
    assert ("oc_dm", "q-1", "THINKING") in adapter.reactions
    assert adapter.sent == []

    # Retrying turn: sends retrying-queued notice, throttled for 15s.
    stream._retrying = True
    mgr.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_dm", sender_id="owner-1",
        message_id="q-2", is_dm=True, text="hi 2",
    ))
    assert len(adapter.sent) == 1 and "重试模型连接" in adapter.sent[0].text and "/stop" in adapter.sent[0].text
    clock[0] = 205.0
    mgr.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_dm", sender_id="owner-1",
        message_id="q-3", is_dm=True, text="hi 3",
    ))
    assert len(adapter.sent) == 1  # throttled

    # Busy >= 20s (not retrying) after throttle expires sends busy-queued notice (en).
    monkeypatch.setenv("RAY_LANG", "en")
    stream._retrying = False
    stream.started_at = 190.0
    clock[0] = 220.0
    mgr.handle_inbound(InboundMessage(
        platform="feishu", chat_id="oc_dm", sender_id="owner-1",
        message_id="q-4", is_dm=True, text="hi 4",
    ))
    assert len(adapter.sent) == 2 and "still running" in adapter.sent[1].text and "/stop" in adapter.sent[1].text


def test_feishu_typing_reaction_clears_initial_and_queued_on_turn_end(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from freehand.gateway.adapters.feishu import FeishuAdapter

    monkeypatch.setenv("RAY_LANG", "zh")
    typing_added: list[str] = []
    typing_removed: list[tuple[str, str]] = []
    seq = [0]

    class _TypingChannel:
        async def add_typing_reaction(self, message_id: str) -> str:
            seq[0] += 1
            typing_added.append(message_id)
            return f"typ_{seq[0]}"

        async def remove_typing_reaction(self, message_id: str, reaction_id: str) -> bool:
            typing_removed.append((message_id, reaction_id))
            return True

        async def send(self, _to: str, _payload: dict[str, Any], _opts: dict[str, Any] | None = None):
            return SimpleNamespace(success=True, message_id="om_live", error=None, raw={"code": 0})

        async def update_card(self, message_id: str, _card: dict[str, Any]):
            return SimpleNamespace(success=True, message_id=message_id, error=None, raw={"code": 0})

        async def add_reaction(self, _message_id: str, _emoji_type: str):
            return SimpleNamespace(success=True, raw={"code": 0, "data": {"reaction_id": "ok_1"}})

    sdir = tmp_path / "sess_typ"
    sdir.mkdir()
    ctrl = _DummyController(sdir)
    store = ChannelStore(tmp_path / "channels.json")
    store.allow_owner("feishu", "owner-1")
    adapter = FeishuAdapter({"app_id": "cli_d", "app_secret": "sec_d"}, channel=_TypingChannel(), home_root=tmp_path)
    mgr = GatewayManager(_DummyHub(ctrl), store=store, adapters={"feishu": adapter})
    key = (sdir.name, "feishu", "oc_typ")
    stream = _DeliveryStream(mgr, key, ctrl, adapter, "oc_typ", "om_init")
    mgr._deliveries[key] = stream
    stream.start()
    try:
        stream.inbox.put({"type": "model_call", "turn": 1})
        _wait_for(lambda: "om_init" in typing_added)
        res = mgr.handle_inbound(InboundMessage(
            platform="feishu", chat_id="oc_typ", sender_id="owner-1",
            message_id="om_queued_1", is_dm=True, text="follow up",
        ))
        assert res["status"] == "queued"
        assert typing_added == ["om_init", "om_queued_1"]
        stream.inbox.put({"type": "text", "delta": "Done!"})
        stream.inbox.put({"type": "turn_end", "status": "replied"})
        _wait_for(lambda: len(typing_removed) == 2)
        assert set(typing_removed) == {("om_init", "typ_1"), ("om_queued_1", "typ_2")}
    finally:
        ctrl.busy = False
        stream.inbox.put({"type": "idle"})
        if stream.thread:
            stream.thread.join(2.0)
        adapter.stop()


# ---- 5. Standalone daemon env hygiene ---------------------------------------------------------------------------- #
def test_daemon_env_strips_proxies_and_preserves_tool_bins(monkeypatch):
    fake_home = Path("/home/demo")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)
    monkeypatch.setenv("FREEHAND_ASSISTANT_HOME", "/home/demo/.ray-fh")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, "http://proxy.example.com:8118")
    dirty_path = os.pathsep.join(["/tmp/ephemeral/bin", "/repo/.venv/bin", "/usr/bin"])
    monkeypatch.setenv("PATH", dirty_path)
    monkeypatch.delenv("FREEHAND_DAEMON_KEEP_PROXY", raising=False)

    clean = daemon._daemon_env(persistent=True, start_gateway=True)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert key not in clean
    parts = clean["PATH"].split(os.pathsep)
    assert "/tmp/ephemeral/bin" not in parts and "/repo/.venv/bin" not in parts
    if os.name != "nt":
        assert str(fake_home / ".local" / "bin") in parts
        assert str(fake_home / ".npm-global" / "bin") in parts
        assert str(fake_home / ".ray-fh" / "bin") in parts
        svc_parts = gw_service.build_service_path(dirty_path, platform="linux").split(":")
        assert str(fake_home / ".npm-global" / "bin") in svc_parts
        assert str(fake_home / ".ray-fh" / "bin") in svc_parts

    # Opt-in keeps proxy variables.
    monkeypatch.setenv("FREEHAND_DAEMON_KEEP_PROXY", "1")
    kept = daemon._daemon_env(persistent=True, start_gateway=True)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert kept[key] == "http://proxy.example.com:8118"

    # Non-persistent, non-gateway spawn leaves child_env completely untouched.
    monkeypatch.delenv("FREEHAND_DAEMON_KEEP_PROXY", raising=False)
    plain = daemon._daemon_env(persistent=False, start_gateway=False)
    assert plain["HTTP_PROXY"] == "http://proxy.example.com:8118"
    assert plain["PATH"] == dirty_path
