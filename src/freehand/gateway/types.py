"""Shared data types and abstract adapter contract for the messaging gateway."""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Attachment:
    kind: str  # "image", "file", "audio", "video"
    name: str
    mime: str = ""
    data: bytes | None = None
    path: str | None = None
    url: str | None = None
    size: int = 0


@dataclass
class InboundMessage:
    platform: str
    chat_id: str
    sender_id: str
    is_dm: bool
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: str | None = None
    message_id: str = ""
    sender_name: str = ""
    chat_name: str = ""
    mentioned_bot: bool = False
    is_bot: bool = False
    timestamp: float = field(default_factory=time.time)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundMessage:
    chat_id: str
    text: str
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: str | None = None
    progress: bool = False
    progress_id: str | None = None
    reaction: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class PlatformAdapter(ABC):
    """Hub-and-spoke adapter implemented by every messaging channel."""

    platform: str = ""
    max_message_chars: int = 3800
    supports_edit: bool = False
    supports_live_turn_card: bool = False
    thinking_emoji: str = "THINKING"

    @abstractmethod
    def start(self, on_message: Callable[[InboundMessage], Any]) -> None:
        """Begin receiving messages and invoke on_message(msg) for each inbound event."""

    @abstractmethod
    def stop(self) -> None:
        """Stop receiving messages and release resources."""

    @abstractmethod
    def send(self, message: OutboundMessage) -> str | None:
        """Deliver an outbound message and return the platform message ID if available."""

    def edit(self, chat_id: str, message_id: str, text: str) -> bool:
        """Update a previously sent progress message in place when supported."""
        return False

    def delete(self, chat_id: str, message_id: str) -> bool:
        """Delete/withdraw a transient message (e.g. progress stub) when supported."""
        return False

    def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        """Add lightweight reaction feedback (e.g. THINKING / OK) when supported."""
        return False

    def unreact(self, chat_id: str, message_id: str, emoji: str = "", reaction_id: str = "") -> bool:
        """Remove a previously added reaction when supported."""
        return False

    async def create_turn_card(
        self,
        chat_id: str,
        initial_text: str = "",
        *,
        reply_to: str = "",
        summary: str = "",
        status_md: str = "",
        process_md: str = "",
        answer_md: str | None = None,
        stop_value: dict[str, Any] | None = None,
        lang: str = "",
        card_style: str = "cot",
    ) -> dict[str, Any] | None:
        """Create a live streaming card for a turn when supported."""
        return None

    async def update_turn_card(
        self,
        handle: dict[str, Any],
        live_markdown: str = "",
        *,
        status_md: str | None = None,
        process_md: str | None = None,
        answer_md: str | None = None,
        card_style: str | None = None,
    ) -> None:
        """Update an in-flight turn card in place when supported."""
        return None

    async def finalize_cot_card(
        self,
        handle: dict[str, Any] | None,
        *,
        title: str,
        process_md: str,
        lang: str = "zh",
    ) -> None:
        """Finalize a separate collapsed CoT card in place (removing stop button, zero recalls)."""
        return None

    async def finalize_turn_card(
        self,
        handle: dict[str, Any] | None,
        *,
        answer_md: str,
        process_panel: dict[str, Any] | None = None,
        footer_text: str = "",
        chat_id: str = "",
        reply_to: str = "",
    ) -> list[str]:
        """Finalize a live turn card in place with the final answer and optional process panel."""
        return []

    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Return a redacted status snapshot suitable for UI and CLI inspection."""
