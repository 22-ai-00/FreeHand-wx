"""Hermes-style multi-platform messaging gateway for FreeHand-wx."""
from freehand.gateway.chunking import chunk_markdown
from freehand.gateway.dedup import DedupCache
from freehand.gateway.manager import GatewayManager
from freehand.gateway.security import AuthDecision, ChannelStore
from freehand.gateway.types import Attachment, InboundMessage, OutboundMessage, PlatformAdapter

__all__ = [
    "Attachment",
    "AuthDecision",
    "ChannelStore",
    "DedupCache",
    "GatewayManager",
    "InboundMessage",
    "OutboundMessage",
    "PlatformAdapter",
    "chunk_markdown",
]
