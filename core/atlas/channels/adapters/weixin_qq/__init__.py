"""Weixin (WeChat) and QQBot channel adapters sharing dedupe/chunking helpers."""

from __future__ import annotations

from atlas.channels.adapters.weixin_qq.common import (
    BoundedDedup,
    extract_mentions,
    sha1_signature,
    split_utf8_chunks,
    strip_at_mention,
    utf8_len,
)
from atlas.channels.adapters.weixin_qq.qqbot_adapter import QQBotAdapter
from atlas.channels.adapters.weixin_qq.weixin_adapter import WeixinAdapter

__all__ = [
    "BoundedDedup",
    "QQBotAdapter",
    "WeixinAdapter",
    "extract_mentions",
    "sha1_signature",
    "split_utf8_chunks",
    "strip_at_mention",
    "utf8_len",
]
