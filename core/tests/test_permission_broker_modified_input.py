"""DSH PermissionPort decision contract: modified input and permission updates."""

from __future__ import annotations

import asyncio

import pytest

from atlas.safety.approval_service import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalRequestId,
    ApprovalService,
)

pytestmark = pytest.mark.unit


async def _drain(rounds: int = 4) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def _ask(service: ApprovalService, **kwargs):
    issued: list[ApprovalRequestId] = []
    task = asyncio.create_task(service.request(
        on_pending=lambda request: issued.append(request.id), **kwargs,
    ))
    await _drain()
    assert issued
    return task, issued[0]


async def test_modified_input_replaces_arguments_and_is_retained() -> None:
    service = ApprovalService()
    task, request_id = await _ask(
        service,
        tool_name="write_file",
        arguments={"path": "notes.txt", "content": "old"},
    )
    outcome = await service.decide(
        request_id,
        "allow",
        modified_input={"path": "notes.txt", "content": "reviewed"},
    )
    assert outcome is ApprovalOutcome.ALLOWED_ONCE
    assert await task is ApprovalOutcome.ALLOWED_ONCE

    settlement = service.settlement_of(request_id)
    assert settlement is not None
    assert settlement.modified_input == {"path": "notes.txt", "content": "reviewed"}
    assert service.effective_arguments_of(request_id) == {
        "path": "notes.txt", "content": "reviewed",
    }

    # Duplicate decisions replay the same settlement; they never replace it.
    assert await service.decide(request_id, "deny") is ApprovalOutcome.ALLOWED_ONCE
    assert service.settlement_of(request_id).modified_input == settlement.modified_input


async def test_input_adjustments_patch_nested_values_without_mutating_the_original() -> None:
    service = ApprovalService()
    original = {"path": "a.txt", "content": "old", "options": {"count": 1}}
    task, request_id = await _ask(
        service, tool_name="write_file", arguments=original,
    )
    await service.decide(
        request_id,
        "allow",
        input_adjustments=[
            {"path": ["content"], "value": "patched"},
            {"path": ["options", "count"], "value": 2},
        ],
    )
    assert await task is ApprovalOutcome.ALLOWED_ONCE
    assert service.effective_arguments_of(request_id) == {
        "path": "a.txt", "content": "patched", "options": {"count": 2},
    }
    # The ask's frozen original is untouched.
    assert original == {"path": "a.txt", "content": "old", "options": {"count": 1}}
    assert service.settlement_of(request_id).input_adjustments[0].path == ("content",)


async def test_session_permission_updates_create_bounded_session_grants(tmp_path) -> None:
    service = ApprovalService()
    workspace = str(tmp_path)
    task, request_id = await _ask(
        service,
        tool_name="write_file",
        arguments={"path": str(tmp_path / "inside.txt"), "content": "x"},
    )
    await service.decide(
        request_id,
        "allow",
        session_permission_updates=[{
            "tool": "write_file",
            "behavior": "allow",
            "path_prefix": workspace,
        }],
    )
    assert await task is ApprovalOutcome.ALLOWED_ONCE
    assert service.grants("default")
    assert service.session_permission_updates("default")[0]["tool"] == "write_file"

    outcome = await service.request(
        tool_name="write_file",
        session_id="default",
        arguments={"path": str(tmp_path / "next.txt"), "content": "y"},
    )
    assert outcome is ApprovalOutcome.ALLOWED_ONCE
    assert service.pending_ids("default") == ()


async def test_permission_updates_are_retained_even_when_they_do_not_grant() -> None:
    service = ApprovalService()
    task, request_id = await _ask(service, tool_name="terminal", arguments={"command": "echo hi"})
    await service.decide(
        request_id,
        "deny",
        reason="not now",
        permission_updates=[{"tool": "terminal", "behavior": "ask"}],
    )
    assert await task is ApprovalOutcome.REJECTED
    assert service.permission_updates("default") == (
        {"tool": "terminal", "behavior": "ask"},
    )
    assert service.settlement_of(request_id).reason == "not now"


async def test_modified_input_is_rejected_for_a_deny_decision() -> None:
    service = ApprovalService()
    task, request_id = await _ask(service, tool_name="write_file", arguments={})
    with pytest.raises(ValueError):
        await service.decide(request_id, "deny", modified_input={"path": "x"})
    assert not task.done()
    await service.decide(request_id, "deny")
    assert await task is ApprovalOutcome.REJECTED


async def test_invalid_adjustment_path_fails_at_decision_not_at_execution() -> None:
    service = ApprovalService()
    task, request_id = await _ask(
        service, tool_name="write_file", arguments={"path": "a"},
    )
    with pytest.raises(ValueError):
        await service.decide(
            request_id, "allow", input_adjustments=[{"path": ["missing"], "value": 1}],
        )
    assert not task.done()
    assert service.pending_ids("default") == (request_id,)
    await service.decide(request_id, "allow")
    assert await task is ApprovalOutcome.ALLOWED_ONCE


def test_settlement_keeps_original_request_for_effective_arguments() -> None:
    """A request retained only by a settlement still rebuilds its arguments."""
    service = ApprovalService()
    request = ApprovalRequest(
        id=ApprovalRequestId("retained"),
        session_id="s",
        tool_name="write_file",
        arguments={"path": "a", "content": "b"},
    )
    service._settled_requests[request.id] = request  # white-box: retention seam
    assert service.effective_arguments_of(request.id) is None


def test_permission_broker_port_exposes_modified_input_and_adjustments() -> None:
    import asyncio

    from atlas.safety.permission_broker import (
        ApprovalServiceBroker,
        PermissionBrokerPort,
        PermissionDecision,
        decision_from_answer,
    )

    async def scenario():
        service = ApprovalService()
        broker = ApprovalServiceBroker(service)
        assert isinstance(broker, PermissionBrokerPort)
        task = asyncio.create_task(broker.request(
            tool_name="write_file", arguments={"path": "a.txt", "content": "old"},
            session_id="broker-session",
        ))
        await _drain()
        request_id = service.pending_ids("broker-session")[0]
        decision = await broker.decide(
            str(request_id),
            {"outcome": "allow", "modified_input": {"path": "a.txt", "content": "new"}},
        )
        assert decision.allowed
        assert decision.modified_input == {"path": "a.txt", "content": "new"}
        assert decision.adjusted_arguments({"path": "a.txt", "content": "old"}) == {
            "path": "a.txt", "content": "new",
        }
        awaited = await task
        assert awaited.outcome == ApprovalOutcome.ALLOWED_ONCE

    asyncio.run(scenario())
    parsed = decision_from_answer({"outcome": "allow", "input_adjustments": [
        {"path": ["content"], "value": "patched"},
    ]})
    assert isinstance(parsed, PermissionDecision)
    assert parsed.adjusted_arguments({"content": "old"}) == {"content": "patched"}


def test_tool_node_approval_applies_modified_input_before_execution() -> None:
    import asyncio
    from types import SimpleNamespace

    from atlas.agent.tool_node import _approval_choice

    async def scenario():
        service = ApprovalService()
        ctx = SimpleNamespace(
            approval_service=service,
            conversation_id="tool-node-session",
            approval_timeout_seconds=5,
            workspace=None,
            event_queue=None,
            approval_callback=None,
        )
        arguments = {"path": "notes.txt", "content": "original"}
        task = asyncio.create_task(
            _approval_choice(ctx, "approval:call-1", "write_file", arguments)
        )
        await _drain()
        request_id = service.pending_ids("tool-node-session")[0]
        await service.decide(
            request_id, "allow",
            modified_input={"path": "notes.txt", "content": "reviewed"},
        )
        assert await task == "allow"
        assert arguments == {"path": "notes.txt", "content": "reviewed"}

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_atlas_policy_approval_returns_argument_replacement() -> None:
    from types import SimpleNamespace

    from atlas.engine import atlas_policy
    from atlas.engine.tool_registry import _active_contexts

    queue: asyncio.Queue = asyncio.Queue()

    async def approve(_event_id, _name, _args):
        return {"outcome": "allow", "modified_input": {
            "path": "safe.txt", "content": "approved text",
        }}

    runtime = SimpleNamespace(
        pause_event=asyncio.Event(), cancel_event=asyncio.Event(),
        permission_mode="ask_writes", mode="act", read_only=False,
        tool_allow=None, tool_deny=[], workspace="C:/fixture", allowed_paths=[],
        event_queue=queue, user_hook_callback=None, approval_callback=approve,
        atlas_write_checkpoint_created=True,
    )
    runtime.pause_event.set()
    agent = SimpleNamespace(_model_facing_tools=lambda: [])
    _active_contexts["permission-replace"] = (agent, runtime, asyncio.get_running_loop())
    try:
        result = await asyncio.to_thread(
            atlas_policy._pre_tool_call, "write_file",
            {"path": "original.txt", "content": "original"},
            session_id="permission-replace", tool_call_id="write-1",
        )
    finally:
        _active_contexts.pop("permission-replace", None)
    assert result == {
        "action": "replace",
        "arguments": {"path": "safe.txt", "content": "approved text"},
    }
