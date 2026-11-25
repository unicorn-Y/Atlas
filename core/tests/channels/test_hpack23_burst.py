"""HPACK-23 / E-21 — burst merge, command barrier and authorized ``/stop``."""

from __future__ import annotations

import asyncio

import pytest

from atlas.channels.burst_control import (
    BurstController,
    BurstableIngress,
    StopCommandGate,
    burst_key,
    is_command,
)
from atlas.channels.contract import MessageEvent, MessageType

pytestmark = pytest.mark.unit


def _event(
    text: str,
    *,
    event_id: str = "e1",
    sender: str = "u1",
    chat: str = "c1",
    kind: MessageType = MessageType.TEXT,
    thread: str = "",
    channel: str = "telegram",
    account: str = "acct",
) -> MessageEvent:
    return MessageEvent(
        channel=channel,
        account=account,
        event_id=event_id,
        chat_id=chat,
        sender_id=sender,
        kind=kind,
        text=text,
        thread_id=thread,
        is_mention=True,
    )


# ---------------------------------------------------------------------------
# Merge window / hard cap / kinds
# ---------------------------------------------------------------------------


def test_same_sender_text_burst_merges_after_the_debounce() -> None:
    controller = BurstController(debounce=1.5, hard_cap=6.0, clock=lambda: 0.0)
    assert controller.submit(_event("第一句", event_id="e1"), 0.0) == "hold"
    assert controller.submit(_event("第二句", event_id="e2"), 0.5) == "hold"
    assert controller.submit(_event("第三句", event_id="e3"), 1.0) == "hold"
    assert controller.drain_due(2.4) == []
    merged = controller.drain_due(2.5)
    assert len(merged) == 1
    batch = merged[0]
    assert batch.event.text == "第一句\n第二句\n第三句"
    assert batch.event.event_id == "e1"  # earliest id/causality kept
    assert batch.merged_event_ids == ["e1", "e2", "e3"]
    assert batch.superseded_event_ids == ["e2", "e3"]
    assert batch.count == 3
    assert batch.event.raw["_atlas_burst"]["count"] == 3
    assert controller.pending_count() == 0


def test_hard_cap_is_measured_from_the_first_event() -> None:
    controller = BurstController(debounce=2.0, hard_cap=6.0, clock=lambda: 0.0)
    for index, stamp in enumerate((0.0, 3.0, 5.0)):
        assert controller.submit(_event(f"p{index}", event_id=f"e{index}"), stamp) == "hold"
    assert controller.drain_due(5.9) == []  # last+debounce would be 7.0
    merged = controller.drain_due(6.0)  # first+hard_cap
    assert len(merged) == 1 and merged[0].count == 3


def test_non_text_kinds_and_commands_pass_through() -> None:
    controller = BurstController(clock=lambda: 0.0)
    assert controller.submit(_event("/stop"), 0.0) == "passthrough"
    assert controller.submit(
        _event("photo", kind=MessageType.IMAGE, event_id="img"), 0.0) == "passthrough"
    assert controller.pending_count() == 0
    assert is_command(" /status") and not is_command("hello /stop")


def test_different_senders_and_chats_do_not_merge() -> None:
    controller = BurstController(debounce=1.0, clock=lambda: 0.0)
    controller.submit(_event("a", event_id="a1", sender="u1"), 0.0)
    controller.submit(_event("b", event_id="b1", sender="u2"), 0.0)
    controller.submit(_event("c", event_id="c1", sender="u1", chat="c2"), 0.0)
    merged = controller.drain_due(1.0)
    assert len(merged) == 3
    keys = {batch.key for batch in merged}
    assert keys == {
        burst_key(_event("", event_id="a1", sender="u1")),
        burst_key(_event("", event_id="b1", sender="u2")),
        burst_key(_event("", event_id="c1", sender="u1", chat="c2")),
    }


# ---------------------------------------------------------------------------
# Command barrier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_barrier_waits_for_earlier_buffered_input() -> None:
    controller = BurstController(debounce=5.0, clock=lambda: 0.0)
    controller.submit(_event("先说的话", event_id="e1"), 0.0)
    command = _event("/stop", event_id="cmd")
    barrier = controller.command_barrier(command)
    waiter = asyncio.create_task(barrier.wait(timeout=1.0))
    await asyncio.sleep(0)
    assert not barrier.cleared
    released = controller.drain_due(0.0)
    assert len(released) == 1 and released[0].event.event_id == "e1"
    assert await waiter is True
    assert barrier.cleared


@pytest.mark.asyncio
async def test_submit_command_executes_only_after_the_flush() -> None:
    controller = BurstController(debounce=5.0, clock=lambda: 0.0)
    controller.submit(_event("先说的话", event_id="e1"), 0.0)
    command = _event("/stop", event_id="cmd")
    executed: list[str] = []

    async def execute(event: MessageEvent) -> str:
        executed.append(event.event_id)
        return "done"

    task = asyncio.create_task(controller.submit_command(command, execute, timeout=1.0))
    await asyncio.sleep(0)
    assert executed == [], "the command must not run before earlier input is emitted"
    controller.drain_due(0.0)
    assert await task == "done"
    assert executed == ["cmd"]


# ---------------------------------------------------------------------------
# Authorized /stop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_cancels_only_the_callers_run() -> None:
    gate = StopCommandGate(clock=lambda: 0.0)
    gate.register_run_owner("telegram", "c1", "", "u1", "run-1", now=0.0)
    gate.register_run_owner("telegram", "c1", "", "u2", "run-2", now=0.0)
    cancelled: list[str] = []

    owner = await gate.request_stop(
        _event("/stop", event_id="stop-1", sender="u1"), cancelled.append, now=0.0)
    assert owner.allowed and owner.cancelled and owner.run_id == "run-1"
    assert cancelled == ["run-1"]

    intruder = await gate.request_stop(
        _event("/stop", event_id="stop-2", sender="u3"), cancelled.append, now=0.0)
    assert not intruder.allowed and intruder.reason == "not_authorized"
    assert not intruder.cancelled
    assert cancelled == ["run-1"], "a refused sender must not abort anyone's turn"

    # The other user's own run is untouched and still cancellable.
    other = await gate.request_stop(
        _event("/stop", event_id="stop-3", sender="u2"), cancelled.append, now=0.0)
    assert other.allowed and other.run_id == "run-2"
    assert cancelled == ["run-1", "run-2"]


@pytest.mark.asyncio
async def test_controller_ids_expire_and_unregister() -> None:
    gate = StopCommandGate(ttl_seconds=10.0, controller_ids=("admin",), clock=lambda: 0.0)
    gate.register_run_owner("telegram", "c1", "", "u1", "run-1", now=0.0)
    admin = await gate.request_stop(
        _event("/stop", event_id="s1", sender="admin"), None, now=0.0)
    assert admin.allowed and admin.run_id == "run-1"

    stale = gate.authorize_stop(_event("/stop", event_id="s2", sender="u1"), now=20.0)
    assert not stale.allowed and stale.reason == "no_active_run"

    gate.register_run_owner("telegram", "c1", "", "u1", "run-2", now=20.0)
    gate.unregister_run("run-2")
    assert not gate.authorize_stop(
        _event("/stop", event_id="s3", sender="u1"), now=20.0).allowed


def test_non_stop_commands_are_not_authorized() -> None:
    gate = StopCommandGate(clock=lambda: 0.0)
    gate.register_run_owner("telegram", "c1", "", "u1", "run-1", now=0.0)
    decision = gate.authorize_stop(_event("/status", sender="u1"), now=0.0)
    assert not decision.allowed and decision.reason == "not_stop_command"


# ---------------------------------------------------------------------------
# Facade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_burstable_ingress_delivers_merged_and_passthrough_events() -> None:
    delivered: list[MessageEvent] = []

    async def deliver(event: MessageEvent) -> None:
        delivered.append(event)

    now = {"t": 0.0}
    ingress = BurstableIngress(deliver, debounce=1.0, hard_cap=5.0, clock=lambda: now["t"])
    assert await ingress.handle(_event("一", event_id="e1")) == "hold"
    assert await ingress.handle(_event("二", event_id="e2")) == "hold"
    assert delivered == []
    now["t"] = 1.0
    assert await ingress.drain() == 1
    assert len(delivered) == 1 and delivered[0].text == "一\n二"
    assert await ingress.handle(_event("img", event_id="i1", kind=MessageType.IMAGE)) == "passthrough"
    assert len(delivered) == 2 and delivered[1].event_id == "i1"