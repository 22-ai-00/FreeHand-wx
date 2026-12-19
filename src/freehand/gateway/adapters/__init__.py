"""Built-in platform adapters for the FreeHand messaging gateway."""
from freehand.gateway.adapters.feishu import FeishuAdapter
from freehand.gateway.adapters.local import LocalAdapter
from freehand.gateway.adapters.telegram import TelegramAdapter

__all__ = ["FeishuAdapter", "LocalAdapter", "TelegramAdapter"]
