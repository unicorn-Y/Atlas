"""Signal channel adapter package (signal-cli JSON-RPC + SSE)."""

from __future__ import annotations

from atlas.channels.adapters.signal.adapter import SignalAdapter
from atlas.channels.adapters.signal.format import (
    SignalChunk,
    SignalStyle,
    markdown_to_signal,
    split_signal_formatted,
)
from atlas.channels.adapters.signal.jsonrpc import SignalRpcClient, SignalRpcError
from atlas.channels.adapters.signal.rate_limit import AttachmentTokenBucket

__all__ = [
    "AttachmentTokenBucket",
    "SignalAdapter",
    "SignalChunk",
    "SignalRpcClient",
    "SignalRpcError",
    "SignalStyle",
    "markdown_to_signal",
    "split_signal_formatted",
]
