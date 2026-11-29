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


async def claim_inbox_boundary(
    inbox,
    *,
    run_id: str,
    target: InboxTarget,
    target_state: str | None = None,
) -> tuple[InboxMessage, ...]:
    """Claim the items one turn/step boundary may actually inject.

    The decision applies every gate the inbox already owns:

    * a paused auto-drain gate blocks a queued next-turn claim, while a
      next-step guide still reaches the active step;
    * an item another run has started is never offered again;
    * a live edit lease keeps the item out of the request until the editor
      releases it (ZCode's ``autoDrain`` gate);
    * the durable ``mark_started`` claim is the race boundary between two
      concurrent drainers: only the instance that wins it injects the item.
    """
    if target not in {"next-turn", "next-step"}:
        raise ValueError("target must be 'next-turn' or 'next-step'")
    if target_state not in (None, "", "complete"):
        return ()
    state = await inbox.queue_state()
    step_item = await inbox.peek("next-step")
    turn_item = await inbox.peek("next-turn") if target == "next-turn" else None
    if target == "next-turn" and not state.auto_drain:
        # A paused queue holds its next-turn backlog; guides still steer.
        turn_item = None
    candidates = compose_inbox_batch(
        [step_item] if step_item is not None else [],
        [turn_item] if turn_item is not None else [],
        target=target,
    )
    claimable = [
        item for item in candidates if getattr(item, "started_run_id", None) is None
    ]
    locked = getattr(inbox, "is_edit_locked", None)
    if callable(locked):
        claimable = [item for item in claimable if not locked(item.event_id)]
    claimed: list[InboxMessage] = []
    for item in claimable:
        if await inbox.mark_started(item.event_id, lane=item.lane, run_id=run_id):
            claimed.append(item)
    return tuple(claimed)
