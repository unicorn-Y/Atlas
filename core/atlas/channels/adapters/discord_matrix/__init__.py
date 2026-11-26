"""Native Discord and Matrix channel adapters (HPACK-21).

Discord speaks the HTTP interactions endpoint plus the REST message API; Matrix
speaks the client-server ``/sync`` + ``/send`` + media endpoints.  Both reuse
the frozen :mod:`atlas.channels.contract` seam, :mod:`atlas.channels.chunking`
for long replies and :mod:`atlas.channels.delivery` for idempotency keys — no
second adapter framework lives here.
"""

from __future__ import annotations

from atlas.channels.adapters.discord_matrix.discord_adapter import DiscordAdapter
from atlas.channels.adapters.discord_matrix.matrix_adapter import MatrixAdapter
from atlas.channels.adapters.discord_matrix.signatures import (
    InteractionDedup,
    interaction_dedup,
    verify_interaction_signature,
)
from atlas.channels.adapters.discord_matrix.sync_store import SyncState, SyncStore

__all__ = [
    "DiscordAdapter",
    "InteractionDedup",
    "MatrixAdapter",
    "SyncState",
    "SyncStore",
    "interaction_dedup",
    "verify_interaction_signature",
]
