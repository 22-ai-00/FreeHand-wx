from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from freehand.gateway.adapters.feishu import (
    FeishuAdapter,
    _clean_feishu_quoted_text,
    _extract_merge_forward_items,
    _extract_reply_to_id,
    _flatten_feishu_body_json,
)


def _make_adapter(channel, *, home_root=None):
    adapter = FeishuAdapter(
        {
            "app_id": "cli_test",
            "app_secret": "sec_test",
        },
        home_root=home_root,
    )
    adapter._channel = channel
    received = []
    adapter._on_message = received.append
    return adapter, received


def test_extract_reply_to_id_prefers_sdk_reply_ref_and_nested_raw():
    msg = SimpleNamespace(reply=SimpleNamespace(message_id="om_parent_1"))
    assert _extract_reply_to_id(msg, {}) == "om_parent_1"

    msg_legacy = SimpleNamespace(reply_to_message_id="om_parent_2")
    assert _extract_reply_to_id(msg_legacy, {}) == "om_parent_2"

    msg_nested = SimpleNamespace(reply=None)
    assert _extract_reply_to_id(msg_nested, {"message": {"parent_id": "om_parent_3"}}) == "om_parent_3"
    assert _extract_reply_to_id(msg_nested, {"event": {"message": {"root_id": "om_root_4"}}}) == "om_root_4"
    assert _extract_reply_to_id(msg_nested, {}) is None


def test_on_sdk_message_resolves_reply_ref_and_preserves_multiline():
    long_quote = "标题：周度复盘\n" + ("核心数据行\n" * 60)

    class FakeChannel:
        async def fetch_quoted_context(self, mid: str):
            assert mid == "om_parent_100"
            return SimpleNamespace(text=long_quote, content_type="text")

    adapter, received = _make_adapter(FakeChannel())
    sdk_msg = SimpleNamespace(
        id="om_child_1",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="帮我看下这个",
        reply=SimpleNamespace(message_id="om_parent_100"),
        raw={"message": {"parent_id": "om_parent_100"}},
        resources=[],
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))

    assert len(received) == 1
    in_msg = received[0]
    assert in_msg.reply_to == "om_parent_100"
    assert in_msg.text.startswith("[Quoted]:\n标题：周度复盘\n")
    assert len(in_msg.text) > 260
    assert in_msg.text.endswith("\n\n帮我看下这个")


def test_on_sdk_message_expands_quoted_merge_forward():
    class FakeChannel:
        async def fetch_quoted_context(self, mid: str):
            return SimpleNamespace(text="Merged and Forwarded Message", content_type="merge_forward")

        async def fetch_message(self, mid: str):
            assert mid == "om_mf_1"
            return {
                "code": 0,
                "data": {
                    "items": [
                        {"msg_type": "merge_forward", "body": {"content": "Merged and Forwarded Message"}},
                        {"msg_type": "text", "body": {"content": '{"text": "第一条转发消息"}'}},
                        {"msg_type": "text", "body": {"content": '{"text": "第二条转发消息"}'}},
                    ]
                },
            }

    adapter, received = _make_adapter(FakeChannel())
    sdk_msg = SimpleNamespace(
        id="om_child_2",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="总结一下",
        reply=SimpleNamespace(message_id="om_mf_1"),
        raw={},
        resources=[],
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))

    assert len(received) == 1
    assert "<forwarded_messages>" in received[0].text
    assert "第一条转发消息" in received[0].text
    assert "第二条转发消息" in received[0].text
    assert received[0].text.endswith("\n\n总结一下")


def test_strips_card_upgrade_noise_and_respects_slash_commands():
    noisy = "🟠 华盛通 · 08:35 盘前同步\n请升级至最新版本客户端，以查看内容"
    assert _clean_feishu_quoted_text(noisy) == "🟠 华盛通 · 08:35 盘前同步"

    called = {"n": 0}

    class FakeChannel:
        async def fetch_quoted_context(self, mid: str):
            called["n"] += 1
            return SimpleNamespace(text="should not fetch", content_type="text")

    adapter, received = _make_adapter(FakeChannel())
    sdk_msg = SimpleNamespace(
        id="om_cmd",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="/stop",
        reply=SimpleNamespace(message_id="om_parent_cmd"),
        raw={},
        resources=[],
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))
    assert called["n"] == 0
    assert received[0].text == "/stop"


def test_extract_merge_forward_items_strips_card_noise():
    raw = {
        "data": {
            "items": [
                {"msg_type": "merge_forward", "body": {"content": "Merged and Forwarded Message"}},
                {
                    "msg_type": "interactive",
                    "body": {
                        "content": '{"title":"战报标题","elements":[[{"tag":"text","text":"请升级至最新版本客户端，以查看内容"}]]}'
                    },
                },
            ]
        }
    }
    out = _extract_merge_forward_items(raw)
    assert "战报标题" in out
    assert "请升级至最新版本客户端" not in out


def test_on_sdk_message_single_message_fallback_without_forwarded_wrapper():
    class FakeChannel:
        async def fetch_quoted_context(self, mid: str):
            assert mid == "om_single_1"
            return SimpleNamespace(text="", content_type="text")

        async def fetch_message(self, mid: str):
            assert mid == "om_single_1"
            return {
                "code": 0,
                "data": {
                    "items": [
                        {"msg_type": "text", "body": {"content": '{"text": "单条原始消息正文"}'}},
                    ]
                },
            }

    adapter, received = _make_adapter(FakeChannel())
    sdk_msg = SimpleNamespace(
        id="om_child_single",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="回复一下",
        reply=SimpleNamespace(message_id="om_single_1"),
        raw={},
        resources=[],
    )
    asyncio.run(adapter._on_sdk_message(sdk_msg))

    assert len(received) == 1
    assert received[0].text == "[Quoted]: 单条原始消息正文\n\n回复一下"
    assert "<forwarded_messages>" not in received[0].text
    assert "- 单条原始消息正文" not in received[0].text


def test_flatten_and_extract_post_and_card_v2_containers():
    post_payload = {
        "zh_cn": {
            "title": "发布说明",
            "content": [
                [
                    {"tag": "text", "text": "已完成"},
                    {"tag": "a", "text": "回归验证", "href": "https://example.com"},
                ]
            ],
        },
        "en_us": {
            "title": "Release Notes",
            "content": [[{"tag": "text", "text": "Completed"}]],
        },
    }
    post_flat = _flatten_feishu_body_json(post_payload)
    assert "发布说明" in post_flat
    assert "已完成" in post_flat
    assert "回归验证" in post_flat
    assert "Release Notes" not in post_flat

    post_resp = {
        "data": {"items": [{"msg_type": "post", "body": {"content": json.dumps(post_payload)}}]}
    }
    post_out = _extract_merge_forward_items(post_resp)
    assert "发布说明" in post_out
    assert "已完成" in post_out
    assert "[post]" not in post_out
    assert "<forwarded_messages>" not in post_out

    card_payload = {
        "schema": "2.0",
        "header": {
            "title": {"tag": "plain_text", "content": "Card 2.0 标题"},
            "subtitle": {"tag": "plain_text", "content": "副标题信息"},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "正文核心指标"},
                {"tag": "markdown", "content": "请升级至最新版本客户端，以查看内容"},
            ]
        },
    }
    card_resp = {
        "data": {"items": [{"msg_type": "interactive", "body": {"content": json.dumps(card_payload)}}]}
    }
    card_out = _extract_merge_forward_items(card_resp)
    assert card_out.index("Card 2.0 标题") < card_out.index("正文核心指标")
    assert "副标题信息" in card_out
    assert "请升级至最新版本客户端" not in card_out
    assert "[interactive]" not in card_out
    assert "<forwarded_messages>" not in card_out


def test_on_sdk_message_empty_event_skips_quote_but_resource_keeps_quote(tmp_path):
    called: list[str] = []

    class FakeChannel:
        async def fetch_quoted_context(self, mid: str):
            called.append(mid)
            return SimpleNamespace(text="被引用上下文", content_type="text")

    adapter, received = _make_adapter(FakeChannel(), home_root=tmp_path)
    empty_msg = SimpleNamespace(
        id="om_empty",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="",
        reply=SimpleNamespace(message_id="om_parent_empty"),
        raw={},
        resources=[],
    )
    asyncio.run(adapter._on_sdk_message(empty_msg))
    assert called == []
    assert received == []

    img_msg = SimpleNamespace(
        id="om_img",
        chat_id="oc_chat",
        chat_type="p2p",
        sender_id="ou_user",
        sender_type="user",
        body_text="",
        reply=SimpleNamespace(message_id="om_parent_img"),
        raw={},
        resources=[SimpleNamespace(file_key="img_v3_001", type="image", file_name="chart.png")],
    )
    asyncio.run(adapter._on_sdk_message(img_msg))
    assert called == ["om_parent_img"]
    assert len(received) == 1
    assert received[0].text == "[Quoted]: 被引用上下文"
    assert len(received[0].attachments) == 1
    assert received[0].attachments[0].url == "img_v3_001"
