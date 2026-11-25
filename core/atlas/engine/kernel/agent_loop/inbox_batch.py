"""Pure ordering policy for durable next-turn/next-step inbox claims."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol, TypeVar

InboxLane = Literal["next-turn", "next-step"]
InboxTarget = Literal["next-turn", "next-step"]


class InboxMessage(Protocol):
    event_id: str
    lane: InboxLane


MessageT = TypeVar("MessageT", bound=InboxMessage)


def compose_inbox_batch(
    next_step: Sequence[MessageT],
    next_turn: Sequence[MessageT],
    *,
    target: InboxTarget,
) -> tuple[MessageT, ...]:
    """Return the messages claimed at one boundary in DSH's source order.

    Every boundary includes the entire next-step lane. A new turn also claims
    exactly the oldest next-turn message, after next-step messages. The
    operation is a projection only; durable acknowledgement remains the
    caller's responsibility after request acceptance.
    """
    if target not in {"next-turn", "next-step"}:
        raise ValueError("target must be 'next-turn' or 'next-step'")
    if any(item.lane != "next-step" for item in next_step):
        raise ValueError("next_step contains an item from another inbox lane")
    if any(item.lane != "next-turn" for item in next_turn):
        raise ValueError("next_turn contains an item from another inbox lane")

    batch = tuple(next_step)
    if target == "next-turn" and next_turn:
        batch += (next_turn[0],)
    identities = [str(item.event_id or "").strip() for item in batch]
    if any(not identity for identity in identities):
        raise ValueError("claimed inbox items must have an event id")
    if len(set(identities)) != len(identities):
        raise ValueError("claimed inbox batch contains duplicate event ids")
    return batch
