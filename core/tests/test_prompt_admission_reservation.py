"""SUP-G08: prompt admission decision, turn reservation ownership and typed rejects."""

from __future__ import annotations

import asyncio

import pytest

from atlas.engine.kernel.inbox import DurableInbox
from atlas.engine.prompt_admission import (
    PromptAdmission,
    ReservationConflict,
    TurnReservationLedger,
    admit_prompt,
)

pytestmark = pytest.mark.unit


def _run(scenario):
    return asyncio.run(scenario())


def test_idle_prompt_is_accepted_with_a_turn_reservation(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-g08")
        service = PromptAdmission()
        decision = await service.admit(
            inbox, session_id="session-g08", mode="queue", content="do it",
            request_id="req-g08", owner="run-1",
        )
        assert decision.action == "accept"
        assert decision.reason == "ready"
        assert decision.reservation is not None
        assert decision.reservation.owner == "run-1"
        assert decision.reservation.revision == 1
        assert decision.accepted and decision.queued
        assert decision.item.lane == "next-turn"

        # A second owner cannot claim the same turn while run-1 holds it.
        rejected = await service.admit(
            inbox, session_id="session-g08", mode="queue", content="second",
            request_id="req-g08-2", owner="run-2",
        )
        assert rejected.action == "reject"
        assert rejected.reason == "reservation_conflict"

        finished = service.reservations.release(
            "session-g08", owner="run-1", outcome="completed",
        )
        assert finished is not None and finished.state == "finished"
        # Releasing again is a no-op: there is no live reservation to own.
        assert service.reservations.release(
            "session-g08", owner="run-1",
        ) is None
        assert service.reservations.release("session-g08", owner="run-2") is None

    _run(scenario)


def test_busy_guide_steers_and_busy_queue_waits(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-busy")
        service = PromptAdmission()
        guide = await service.admit(
            inbox, session_id="session-busy", mode="guide", content="steer",
            request_id="guide-1", busy=True, reserve_when_idle=False,
        )
        assert guide.action == "steer"
        assert guide.reason == "busy_steer"
        assert guide.item.lane == "next-step"
        assert guide.reservation is None

        queued = await service.admit(
            inbox, session_id="session-busy", mode="queue", content="wait",
            request_id="queue-1", busy=True, reserve_when_idle=False,
        )
        assert queued.action == "queue"
        assert queued.reason == "busy_queue"
        assert queued.item.lane == "next-turn"

        await inbox.set_queue_state(auto_drain=False, pause_reason="manual")
        paused = await service.admit(
            inbox, session_id="session-busy", mode="queue", content="held",
            request_id="queue-2", busy=True, reserve_when_idle=False,
        )
        assert paused.action == "queue"
        assert paused.reason == "queue_paused"

    _run(scenario)


def test_invalid_mode_and_blank_content_are_typed_rejections(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-reject")
        bad_mode = await admit_prompt(
            inbox, session_id="session-reject", mode="later", content="x",
        )
        assert bad_mode.action == "reject" and bad_mode.reason == "invalid_mode"
        blank = await admit_prompt(
            inbox, session_id="session-reject", mode="queue", content="   ",
        )
        assert blank.action == "reject" and blank.reason == "empty_content"
        assert await inbox.list_items() == []

    _run(scenario)


def test_ledger_is_monotonic_and_owner_scoped():
    ledger = TurnReservationLedger()
    first = ledger.reserve("s", owner="a", request_id="r1")
    again = ledger.reserve("s", owner="a", request_id="r1")
    assert again is first and ledger.revision("s") == 1
    with pytest.raises(ReservationConflict):
        ledger.reserve("s", owner="b", request_id="r2")
    ledger.release("s", owner="a")
    second = ledger.reserve("s", owner="b", request_id="r2")
    assert second.revision == 2