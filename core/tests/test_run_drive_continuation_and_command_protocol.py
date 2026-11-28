"""Runtime protocol surfaces: goal continuation yielding and command acks.

Two contracts are pinned here:

* ``run_drive`` must not synthesize a cross-run goal continuation while the
  steer queue or durable inbox still holds user input. A deferral persists the
  finished answer and emits ``run.recovery.notice`` with ``reason=pending_input``
  before a drain turn runs; the same gate reports ``resumed`` afterwards.
* ``/api/commands/invoke`` runs the durable envelope (accepted / duplicate /
  stale / rejected), exposes ``/api/commands/query`` and
  ``/api/commands/discarded``, and keeps the legacy ``invocation_id``/``result``
  fields an old client reads.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from atlas import server
from atlas.api import run_drive, usage_router
from atlas.api.runtime import RunState
from atlas.engine.kernel.loop import TargetContinuationGate
from atlas.runtime.commands import CommandInvocationStore, SlashCommandRegistry

pytestmark = pytest.mark.unit


# -- goal continuation gate --------------------------------------------------


class _FakeInbox:
    """The two-lane peek surface ``pending_continuation_inputs`` reads."""

    def __init__(self, *, next_step: list[dict] | None = None,
                 next_turn: list[dict] | None = None) -> None:
        self.items = {
            "next-step": list(next_step or []),
            "next-turn": list(next_turn or []),
        }
        self.restore_calls = 0

    async def restore(self) -> None:
        self.restore_calls += 1

    async def peek(self, lane: str):
        items = self.items.get(lane) or []
        return items[0] if items else None


class _FakeManager:
    def __init__(self) -> None:
        self.persisted = 0

    async def persist_run(self, run: RunState) -> None:
        self.persisted += 1


@pytest.mark.asyncio
async def test_goal_continuation_defers_on_pending_then_resumes_after_drain(
    monkeypatch,
) -> None:
    run = RunState("run-gate", "conv-gate", "test-model")
    run.user_input = "original request"
    run.inbox = _FakeInbox(next_step=[{"event_id": "inbox-1"}])
    run.steer_queue.put_nowait({"content": "user steer", "event_id": "steer-1"})

    gate = TargetContinuationGate()
    goal_decision = {
        "should_continue": True,
        "continuation_prompt": "continue the goal",
        "status": "active",
        "reason": "goal is not finished",
    }
    emitted: list[tuple[str, dict]] = []
    executed: list[dict] = []
    persisted: list[tuple[str, str]] = []

    async def fake_emit(event: str, data: dict) -> None:
        emitted.append((event, data))

    async def fake_execute(*args, **kwargs) -> None:
        executed.append({"args": args, "kwargs": kwargs})
        # Emulate the kernel turn boundary: the drain turn consumes both
        # sources of pending input.
        while not run.steer_queue.empty():
            run.steer_queue.get_nowait()
        run.inbox.items["next-step"].clear()

    async def fake_persist_answer(target: RunState, answer: str) -> None:
        persisted.append((target.run_id, answer))

    monkeypatch.setattr(run_drive, "_execute_run", fake_execute)
    monkeypatch.setattr(run_drive, "_persist_deferred_goal_answer", fake_persist_answer)
    manager = _FakeManager()

    handled = await run_drive._maybe_run_goal_continuation(
        conn_id="conn-gate", run=run, full_response="turn answer",
        goal_decision=goal_decision, continuation_gate=gate,
        model_id=None, image_attachments=None, active_skill_instructions=None,
        workspace=None, workspace_rules=None, manager=manager,
        emit=fake_emit, inbox=run.inbox,
    )

    assert handled is True
    assert gate.deferred is True and gate.deferrals == 1
    assert persisted == [("run-gate", "turn answer")]
    assert manager.persisted == 1
    notice = next(data for event, data in emitted if event == "run.recovery.notice")
    assert notice["reason"] == "pending_input"
    assert notice["target_continuation"] == "deferred"
    assert notice["pending_inputs"] == 2
    assert "goal.continuation" not in [event for event, _ in emitted]
    assert len(executed) == 1
    # The drain turn carries the original prompt; pending input is delivered
    # by the kernel's own turn boundary rather than a synthesized goal prompt.
    assert executed[0]["args"][2] == "original request"

    # Second decision point: the queue/inbox drained during the drain turn.
    handled = await run_drive._maybe_run_goal_continuation(
        conn_id="conn-gate", run=run, full_response="drained answer",
        goal_decision=goal_decision, continuation_gate=gate,
        model_id=None, image_attachments=None, active_skill_instructions=None,
        workspace=None, workspace_rules=None, manager=manager,
        emit=fake_emit, inbox=run.inbox,
    )

    assert handled is True
    assert gate.deferred is False and gate.resumes == 1
    resumed = [data for event, data in emitted
               if event == "run.recovery.notice" and data.get("target_continuation") == "resumed"]
    assert resumed and resumed[0]["reason"] == "pending_input"
    assert [event for event, _ in emitted].count("goal.continuation") == 1
    assert len(executed) == 2
    assert executed[1]["args"][2] == "continue the goal"
    assert executed[1]["kwargs"]["continuation"] is True
    assert executed[1]["kwargs"]["continuation_gate"] is gate


@pytest.mark.asyncio
async def test_goal_continuation_without_pending_emits_goal_continuation(
    monkeypatch,
) -> None:
    run = RunState("run-clear", "conv-clear", "test-model")
    run.inbox = _FakeInbox()
    emitted: list[str] = []
    executed: list[dict] = []

    async def fake_emit(event: str, data: dict) -> None:
        emitted.append(event)

    async def fake_execute(*args, **kwargs) -> None:
        executed.append({"args": args, "kwargs": kwargs})

    async def no_answer(target: RunState, answer: str) -> None:
        return None

    monkeypatch.setattr(run_drive, "_execute_run", fake_execute)
    monkeypatch.setattr(run_drive, "_persist_deferred_goal_answer", no_answer)

    handled = await run_drive._maybe_run_goal_continuation(
        conn_id="conn-clear", run=run, full_response="done",
        goal_decision={"should_continue": True, "continuation_prompt": "next step"},
        continuation_gate=TargetContinuationGate(), model_id=None,
        image_attachments=None, active_skill_instructions=None,
        workspace=None, workspace_rules=None, manager=_FakeManager(),
        emit=fake_emit, inbox=run.inbox,
    )

    assert handled is True
    assert "run.recovery.notice" not in emitted
    assert emitted == ["goal.continuation"]
    assert len(executed) == 1


@pytest.mark.asyncio
async def test_goal_continuation_ignores_inactive_goal(monkeypatch) -> None:
    run = RunState("run-inactive", "conv-inactive", "test-model")

    async def fake_execute(*args, **kwargs) -> None:
        raise AssertionError("inactive goals must not start a continuation")

    monkeypatch.setattr(run_drive, "_execute_run", fake_execute)
    handled = await run_drive._maybe_run_goal_continuation(
        conn_id="conn", run=run, full_response="",
        goal_decision={"should_continue": False, "continuation_prompt": None},
        continuation_gate=TargetContinuationGate(), model_id=None,
        image_attachments=None, active_skill_instructions=None,
        workspace=None, workspace_rules=None, manager=_FakeManager(),
        emit=lambda *_: None, inbox=_FakeInbox(),
    )
    assert handled is False


# -- command protocol --------------------------------------------------------


@pytest.fixture
def command_registry(tmp_path, monkeypatch):
    registry = SlashCommandRegistry()
    calls: list[dict] = []
    registry.register(
        "audit", "Audit a target", {},
        lambda args: calls.append(dict(args)) or {"audited": args.get("target")},
    )
    services = server.app.state.services
    previous = services.slash_command_registry
    services.slash_command_registry = registry
    store = CommandInvocationStore(tmp_path / "command-invocations.sqlite3")
    monkeypatch.setattr(usage_router, "_command_event_store", lambda: store)
    try:
        yield registry, store, calls
    finally:
        services.slash_command_registry = previous


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=server.app), base_url="http://test")


@pytest.mark.asyncio
async def test_command_invoke_accept_duplicate_stale_and_rejected(command_registry) -> None:
    _registry, store, calls = command_registry
    async with await _client() as client:
        accepted = await client.post("/api/commands/invoke", json={
            "command_id": "cmd-accepted",
            "command": "audit",
            "arguments": {"target": "core"},
            "session_id": "session-1",
        })
        duplicate = await client.post("/api/commands/invoke", json={
            "command_id": "cmd-accepted",
            "command": "audit",
            "arguments": {"target": "core"},
            "session_id": "session-1",
        })
        stale = await client.post("/api/commands/invoke", json={
            "command_id": "cmd-stale",
            "command": "audit",
            "arguments": {"target": "core"},
            "session_id": "session-1",
            "base_revision": 9,
        })
        rejected = await client.post("/api/commands/invoke", json={
            "command_id": "cmd-rejected",
            "command": "audit",
            "arguments": {},
            "priority": "urgent",
        })

    first = accepted.json()
    assert accepted.status_code == 200
    assert first["status"] == "accepted"
    assert first["reason_code"] == ""
    assert first["admission_seq"] == 1
    assert first["result"] == {"audited": "core"}
    assert first["ack"]["status"] == "accepted"
    assert first["invocation_id"]
    # Old clients still read run/done through the returned invocation id.
    assert [event["event"] for event in store.events(first["invocation_id"])] == [
        "command/run", "command/done",
    ]
    # Ack facts live in the existing command event table, keyed by command_id.
    assert any(event["event"] == "command/accepted"
               for event in store.events("cmd-accepted"))

    second = duplicate.json()
    assert second["status"] == "duplicate"
    assert second["result"] == {"audited": "core"}
    assert second["admission_seq"] == first["admission_seq"]
    assert len(calls) == 1

    stale_body = stale.json()
    assert stale_body["status"] == "stale"
    assert stale_body["reason_code"] == "proto.staleRevision"

    rejected_body = rejected.json()
    assert rejected_body["status"] == "rejected"
    assert rejected_body["reason_code"] == "proto.invalidPayload"


@pytest.mark.asyncio
async def test_command_invoke_legacy_shape_stays_compatible(command_registry) -> None:
    _registry, _store, _calls = command_registry
    async with await _client() as client:
        invoked = await client.post("/api/commands/invoke", json={
            "id": "plugin-handler:audit",
            "arguments": {"target": "legacy"},
        })
    body = invoked.json()
    assert invoked.status_code == 200
    assert body["result"] == {"audited": "legacy"}
    assert body["invocation_id"]
    assert body["status"] == "accepted"


@pytest.mark.asyncio
async def test_command_query_reports_ack_and_unknown(command_registry) -> None:
    _registry, _store, _calls = command_registry
    async with await _client() as client:
        await client.post("/api/commands/invoke", json={
            "command_id": "cmd-query",
            "command": "audit",
            "arguments": {"target": "query"},
            "session_id": "session-query",
        })
        found = await client.get("/api/commands/query", params={
            "command_id": "cmd-query", "session_id": "session-query",
        })
        missing = await client.get("/api/commands/query", params={
            "command_id": "cmd-missing", "session_id": "session-query",
        })

    found_body = found.json()
    assert found_body["status"] == "accepted"
    assert found_body["result"]["status"] == "accepted"
    assert found_body["execution_result"] == {"audited": "query"}
    assert found_body["ack"]["command_id"] == "cmd-query"

    missing_body = missing.json()
    assert missing_body["status"] == "unknown"
    assert missing_body["result"] == "unknown"


@pytest.mark.asyncio
async def test_command_discarded_lists_dropped_input(command_registry) -> None:
    _registry, _store, _calls = command_registry
    async with await _client() as client:
        dropped = await client.post("/api/commands/invoke", json={
            "command_id": "input-dropped",
            "command": "audit",
            "arguments": {"prompt": "please inspect"},
            "session_id": "session-input",
            "kind": "input",
            "base_revision": 4,
        })
        listed = await client.get("/api/commands/discarded", params={
            "session_id": "session-input",
        })

    assert dropped.json()["status"] == "stale"
    body = listed.json()
    assert body["count"] == 1
    row = body["discarded"][0]
    assert row["command_id"] == "input-dropped"
    assert row["reason_code"] == "proto.staleRevision"
    assert row["input"] == {"prompt": "please inspect"}
