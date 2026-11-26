"""Google Chat channel adapter package (Chat REST + HTTP event callbacks)."""

from __future__ import annotations

from atlas.channels.adapters.google_chat.adapter import (
    REPLY_MESSAGE_FALLBACK_REPLY,
    GoogleChatAdapter,
)
from atlas.channels.adapters.google_chat.cards import (
    build_cards_v2,
    format_message,
    markdown_to_chat_dialect,
    strip_invisible,
)
from atlas.channels.adapters.google_chat.thread_store import ThreadStore

__all__ = [
    "GoogleChatAdapter",
    "REPLY_MESSAGE_FALLBACK_REPLY",
    "ThreadStore",
    "build_cards_v2",
    "format_message",
    "markdown_to_chat_dialect",
    "strip_invisible",
]
