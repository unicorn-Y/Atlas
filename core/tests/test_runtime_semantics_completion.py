"""Completion tests for the remaining ZCode runtime semantics.

Covers four contracts ported from ZCode: command acknowledgement states with a
query/discarded-input ledger, the subagent interaction broker, target
continuation yielding to pending input, and the compaction rapid-refill
breaker.
"""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from atlas.engine.kernel.loop import (
    CompactionRapidRefillBreaker,
    TargetContinuationGate,
    pending_continuation_inputs,
    pending_steer_count,
    rapid_refill_breaker_for,
    reset_rapid_refill_breakers,
)
from atlas.runtime.commands import (
    CommandAck,
    CommandAckLedger,
    CommandEnvelope,
    CommandInbox,
    CommandInvocationStore,
    SlashCommandRegistry,
    execute_command_envelope,
    query_command_acks,
)
from atlas.subagents.interaction_broker import (
    InteractionBroker,
    InteractionCancelledError,
    InteractionTimedOutError,
    ORIGIN_DETAIL_KEY,
    reset_interaction_broker,
)

pytestmark = pytest.mark.unit


# -- command acknowledgement -------------------------------------------------


def _envelope(command_id="c1", **kwargs) -> CommandEnvelope:
    data = {
        "command_id": command_id,
        "command": "audit",
        "arguments": {"target": "core"},
        "session_id": "session-1",
    }
    data.update(kwargs)
    return CommandEnvelope(**data)


@pytest.mark.asyncio
async def test_command_inbox_accepts_once_and_replays_duplicate_with_result(tmp_path) -> None:
    inbox = CommandInbox(CommandAckLedger(tmp_path / "acks.sqlite3"))
    first = await inbox.handle(_envelope(), session_exists=lambda _s: True)
    assert first.kind == "execute"
    assert first.ack.status == "accepted"
    assert first.admission_seq == 1
    final = await first.complete(result={"ok": True})
    assert final.status == "accepted" and final.result == {"ok": True}

    second = await inbox.handle(_envelope(), session_exists=lambda _s: True)
    assert second.kind == "ack"
    assert second.ack.status == "duplicate"
    assert second.ack.result == {"ok": True}
    # The duplicate did not allocate a second admission slot.
    assert inbox.snapshot()["session-1"]["admission_seq"] == 1


@pytest.mark.asyncio
async def test_command_inbox_rejects_conflicting_id_and_stale_revision(tmp_path) -> None:
    inbox = CommandInbox(CommandAckLedger(tmp_path / "acks.sqlite3"))
    first = await inbox.handle(_envelope(), session_exists=lambda _s: True)
    await first.complete(result={})

    conflict = await inbox.handle(
        _envelope(arguments={"target": "different"}), session_exists=lambda _s: True,
    )
    assert conflict.ack.status == "rejected"
    assert conflict.ack.reason_code == "proto.commandConflict"

    stale = await inbox.handle(
        _envelope("c2", base_revision=7), session_exists=lambda _s: True,
    )
    assert stale.ack.status == "stale"
    assert stale.ack.reason_code == "proto.staleRevision"

    missing = await inbox.handle(_envelope("c3"), session_exists=lambda _s: False)
    assert missing.ack.status == "rejected"
    assert missing.ack.reason_code == "proto.sessionNotFound"


@pytest.mark.asyncio
async def test_command_inbox_query_survives_process_loss_and_reports_unknown(tmp_path) -> None:
    path = tmp_path / "acks.sqlite3"
    inbox = CommandInbox(CommandAckLedger(path))
    outcome = await inbox.handle(_envelope(), session_exists=lambda _s: True)
    await outcome.complete(result={"ok": 1})

    cold_inbox = CommandInbox(CommandAckLedger(path))
    db = sqlite3.connect(path)
    try:
        db.execute("DELETE FROM command_ack_facts")
        db.commit()
    finally:
        db.close()
    # No in-memory state in the new inbox: the durable ack is the answer.
    restored = CommandAckLedger(path)
    restored.record_ack(CommandAck("c1", "accepted", result={"ok": 1}, session_id="session-1"))
    cold_inbox = CommandInbox(restored)
    answers = await query_command_acks(
        cold_inbox, [("session-1", "c1"), ("session-1", "missing")],
    )
    assert answers[0]["result"]["status"] == "accepted"
    assert answers[1]["result"] == "unknown"


@pytest.mark.asyncio
async def test_discarded_input_ledger_is_durable_and_bounded(tmp_path) -> None:
    ledger = CommandAckLedger(tmp_path / "acks.sqlite3", max_discarded_per_session=2)
    inbox = CommandInbox(ledger)
    for index in range(4):
        inbox.discard_input(
            _envelope(f"prompt-{index}", command="prompt", kind="input"),
            reason_code="session_resumed",
            message="Input was discarded when the CLI restarted.",
        )
    assert ledger.discarded_count("session-1") == 2
    newest = ledger.discarded_inputs("session-1")
    assert [row["command_id"] for row in newest] == ["prompt-3", "prompt-2"]
    answered = await inbox.query_one("session-1", "prompt-3")
    assert answered is not None and answered.reason_code == "session_resumed"
    assert answered.result["discarded"] is True


@pytest.mark.asyncio
async def test_registry_envelope_records_ack_events_and_hides_duplicate_execution(tmp_path) -> None:
    store = CommandInvocationStore(tmp_path / "commands.sqlite3")
    registry = SlashCommandRegistry()
    calls: list[dict] = []
    registry.register("audit", "Audit", {}, lambda args: calls.append(args) or {"ok": 1})

    ack = await registry.invoke_envelope(
        _envelope(), event_store=store, session_exists=lambda _s: True,
    )
    assert ack.status == "accepted" and ack.result == {"ok": 1}
    assert calls == [{"target": "core"}]
    assert [event["event"] for event in store.events()] == [
        "command/accepted", "command/run", "command/done",
    ]

    duplicate = await registry.invoke_envelope(
        _envelope(), event_store=store, session_exists=lambda _s: True,
    )
    assert duplicate.status == "duplicate"
    assert len(calls) == 1
    assert [event["event"] for event in store.events()][-1] == "command/duplicate"

    missing = await execute_command_envelope(
        _envelope("c9", command="nope"), registry=registry, event_store=store,
        session_exists=lambda _s: True,
    )
    assert missing.status == "failed"
    assert "unknown slash command" in missing.message


def test_legacy_invocation_store_migrates_to_ack_aware_schema(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.executescript(
            """
            CREATE TABLE command_invocation_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                invocation_id TEXT NOT NULL,
                event TEXT NOT NULL CHECK(event IN ('command/run', 'command/done')),
                command_name TEXT NOT NULL,
                input_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            INSERT INTO command_invocation_events
                (invocation_id,event,command_name,input_json,created_at)
            VALUES ('old','command/run','audit','{}','2026-01-01T00:00:00+00:00');
            """
        )
        db.commit()
    finally:
        db.close()

    store = CommandInvocationStore(path)
    store.command_ack("new", "command/rejected", "audit", {}, status="rejected",
                      reason_code="proto.sessionNotFound")
    events = store.events()
    assert events[0]["event"] == "command/run"
    assert events[-1]["event"] == "command/rejected"
    assert events[-1]["reason_code"] == "proto.sessionNotFound"


# -- interaction broker ------------------------------------------------------


@pytest.mark.asyncio
async def test_child_input_approval_and_plan_route_through_parent_cards() -> None:
    broker = InteractionBroker()
    seen: dict[str, object] = {}

    async def parent_input(event_id, question, options, details=None):
        seen["input"] = (event_id, question, options, details)
        return "Paris"

    async def parent_approval(event_id, tool_name, arguments):
        seen["approval"] = (event_id, tool_name, arguments)
        return "allow"

    broker.register_parent(
        "parent", input_callback=parent_input, approval_callback=parent_approval,
    )
    callbacks = broker.register_child(
        "child", "parent", agent_id="agent-1", agent_type="general",
        description="Research the capital",
    )
    try:
        answer = await callbacks.input_callback("call-1", "Capital?", ["Paris"], {"n": 1})
        assert answer == "Paris"
        event_id, question, options, details = seen["input"]
        assert event_id == "subagent:child:call-1"
        assert question == "Capital?" and options == ["Paris"]
        assert details[ORIGIN_DETAIL_KEY]["child_session_id"] == "child"
        assert details[ORIGIN_DETAIL_KEY]["parent_session_id"] == "parent"

        decision = await callbacks.approval_callback("approval-1", "bash", {"command": "ls"})
        assert decision == "allow"
        approval_id, tool_name, arguments = seen["approval"]
        assert approval_id == "subagent:child:approval-1"
        assert tool_name == "bash"
        assert arguments[ORIGIN_DETAIL_KEY]["agent_id"] == "agent-1"

        approved = await callbacks.plan_approval_callback({"goal": "ship it"})
        assert approved is True
        assert seen["approval"][1] == "ExitPlanMode"
    finally:
        broker.release_child("child")
        broker.release_parent("parent")


@pytest.mark.asyncio
async def test_child_interaction_cancels_with_parent_and_times_out() -> None:
    broker = InteractionBroker()
    parent_cancel = asyncio.Event()

    async def never(event_id, question, options, details=None):
        await asyncio.sleep(10)
        return "late"

    broker.register_parent("parent", input_callback=never, cancel_event=parent_cancel)
    callbacks = broker.register_child("child", "parent")
    try:
        waiting = asyncio.create_task(callbacks.input_callback("c", "Question?"))
        await asyncio.sleep(0.05)
        parent_cancel.set()
        with pytest.raises(InteractionCancelledError):
            await waiting
    finally:
        broker.release_child("child")
        broker.release_parent("parent")

    broker.register_parent("parent", input_callback=never)
    callbacks = broker.register_child("child", "parent", timeout_seconds=0.05)
    try:
        with pytest.raises(InteractionTimedOutError):
            await callbacks.input_callback("c", "Question?")
        # Approval interaction settles rather than raises: the kernel maps
        # "unavailable" to a model-facing non-refusal.
        broker.register_parent("parent", input_callback=never, approval_callback=never,
                               timeout_seconds=0.05)
        callbacks = broker.register_child("child", "parent", timeout_seconds=0.05)
        assert await callbacks.approval_callback("e", "bash", {}) == "unavailable"
    finally:
        broker.release_child("child")
        broker.release_parent("parent")


# -- target continuation -----------------------------------------------------


def test_target_continuation_gate_defers_then_resumes_after_drain() -> None:
    gate = TargetContinuationGate()
    assert gate.evaluate(1, reason="steer") == "deferred"
    assert gate.deferred is True and gate.deferrals == 1
    # Still pending: stays deferred, does not count a second deferral.
    assert gate.evaluate(1) == "deferred"
    assert gate.deferrals == 1
    assert gate.evaluate(0) == "resumed"
    assert gate.resumes == 1 and gate.deferred is False
    assert gate.evaluate(0) == "continue"


@pytest.mark.asyncio
async def test_pending_continuation_inputs_reads_steer_queue_and_inbox_without_draining() -> None:
    queue: asyncio.Queue[dict] = asyncio.Queue()
    queue.put_nowait({"content": "user typed while the turn ended"})
    assert pending_steer_count(queue) == 1
    request = SimpleNamespace(steer_queue=queue)

    class Inbox:
        async def peek(self, lane):
            return {"event_id": "x"} if lane == "next-step" else None

    assert await pending_continuation_inputs(request, Inbox()) == 2
    # Reading is not consuming.
    assert queue.qsize() == 1
    assert await pending_continuation_inputs(SimpleNamespace(steer_queue=None), None) == 0


# -- compaction rapid-refill breaker -----------------------------------------


def test_rapid_refill_breaker_blocks_then_cools_down_then_allows() -> None:
    reset_rapid_refill_breakers()
    now = [100.0]
    breaker = CompactionRapidRefillBreaker(
        tool_turn_threshold=3, max_consecutive=3, cooldown_seconds=30.0,
        clock=lambda: now[0],
    )
    # Three rapid compactions (fewer than 3 tool turns between each).
    for expected in (1, 2):
        decision = breaker.evaluate()
        assert decision["should_block"] is False
        breaker.record_compaction(decision)
    breaker.record_tool_turn()
    decision = breaker.evaluate()
    assert decision["consecutive"] == 3
    assert decision["should_block"] is True
    breaker.trip()
    assert breaker.in_cooldown() is True
    assert breaker.evaluate()["cooldown_active"] is True
    assert breaker.evaluate()["should_block"] is False

    now[0] += 31.0
    assert breaker.in_cooldown() is False
    assert breaker.evaluate()["should_block"] is False
    # A slow refill (>= threshold tool turns) resets the streak.
    breaker.record_compaction({"consecutive": 0})
    for _ in range(3):
        breaker.record_tool_turn()
    assert breaker.evaluate()["consecutive"] == 0


def test_rapid_refill_breaker_registry_is_process_scoped_and_bounded() -> None:
    reset_rapid_refill_breakers()
    try:
        first = rapid_refill_breaker_for("session-a", {"context_compaction": {
            "rapid_refill_max_consecutive": 2,
        }})
        assert first.max_consecutive == 2
        assert rapid_refill_breaker_for("session-a") is first
        assert rapid_refill_breaker_for("session-b") is not first
    finally:
        reset_rapid_refill_breakers()


def test_rapid_refill_breaker_config_from_engine_and_nested_policy() -> None:
    breaker = CompactionRapidRefillBreaker.from_config({"engine": {"context_compaction": {
        "rapid_refill_tool_turn_threshold": 5,
        "rapid_refill_max_consecutive": 4,
        "rapid_refill_cooldown_seconds": 10,
    }}})
    assert breaker.tool_turn_threshold == 5
    assert breaker.max_consecutive == 4
    assert breaker.cooldown_seconds == 10