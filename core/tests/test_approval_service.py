"""Unit tests for the local approval seam and its settlement guarantees."""

import asyncio

import pytest

from atlas.safety.approval_service import (
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalRequestId,
    ApprovalRisk,
    ApprovalService,
    InvalidApprovalDecisionError,
    InvalidApprovalPolicyError,
    UnknownApprovalRequestError,
    classify_risk,
    infer_path_prefix,
)


async def _drain(rounds: int = 4) -> None:
    """Yield enough times for freshly created tasks to register."""
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_concurrent_requests_wake_independently() -> None:
    service = ApprovalService()
    asked: dict[str, ApprovalRequestId] = {}

    def capture(request: ApprovalRequest) -> None:
        asked[request.tool_name] = request.id

    first = asyncio.create_task(
        service.request(tool_name="shell", session_id="s1", on_pending=capture),
    )
    second = asyncio.create_task(
        service.request(tool_name="browser", session_id="s1", on_pending=capture),
    )
    await _drain()

    assert service.pending_ids("s1") == (asked["shell"], asked["browser"])
    assert not first.done()
    assert not second.done()

    allowed = await service.decide(asked["shell"], ApprovalDecision.ALLOW)
    assert allowed is ApprovalOutcome.ALLOWED_ONCE
    assert await first is ApprovalOutcome.ALLOWED_ONCE
    # The other request's future was untouched by the first settlement.
    assert not second.done()

    assert await service.decide(asked["browser"], ApprovalDecision.DENY) is ApprovalOutcome.REJECTED
    assert await second is ApprovalOutcome.REJECTED
    assert service.pending_ids() == ()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_duplicate_decide_is_idempotent_and_resolves_once() -> None:
    service = ApprovalService()
    issued: list[ApprovalRequestId] = []
    waiter = asyncio.create_task(service.request(
        tool_name="shell", on_pending=lambda request: issued.append(request.id),
    ))
    await _drain()

    first = await service.decide(issued[0], ApprovalDecision.ALLOW)
    assert first is ApprovalOutcome.ALLOWED_ONCE
    # A conflicting duplicate returns the settlement that already happened and
    # does not resolve the future a second time.
    second = await service.decide(issued[0], ApprovalDecision.DENY)
    assert second is ApprovalOutcome.ALLOWED_ONCE
    assert await waiter is ApprovalOutcome.ALLOWED_ONCE
    assert service.pending_ids() == ()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_timeout_cancels_and_leaves_no_pending_or_dangling_task() -> None:
    service = ApprovalService()
    baseline = asyncio.all_tasks()
    issued: list[ApprovalRequestId] = []

    outcome = await service.request(
        tool_name="slow", session_id="s1", timeout=0.01,
        on_pending=lambda request: issued.append(request.id),
    )
    assert outcome is ApprovalOutcome.CANCELLED
    assert service.pending_ids() == ()
    # asyncio.wait_for's shield wrapper is a Future, not a Task, so the timeout
    # leaves nothing scheduled behind it.
    assert asyncio.all_tasks() - baseline == set()
    # The settled outcome is retained: a late decision replays it.
    assert await service.decide(issued[0], ApprovalDecision.ALLOW) is ApprovalOutcome.CANCELLED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_session_settles_only_its_own_pending_requests() -> None:
    service = ApprovalService()
    asked: dict[str, ApprovalRequestId] = {}

    def capture(request: ApprovalRequest) -> None:
        asked[request.tool_name] = request.id

    doomed_a = asyncio.create_task(
        service.request(tool_name="shell", session_id="s1", on_pending=capture),
    )
    doomed_b = asyncio.create_task(
        service.request(tool_name="files", session_id="s1", on_pending=capture),
    )
    survivor = asyncio.create_task(
        service.request(tool_name="browser", session_id="s2", on_pending=capture),
    )
    await _drain()

    cancelled = await service.cancel_session("s1")
    assert cancelled == (asked["shell"], asked["files"])
    assert await doomed_a is ApprovalOutcome.CANCELLED
    assert await doomed_b is ApprovalOutcome.CANCELLED
    assert not survivor.done()
    assert service.pending_ids("s2") == (asked["browser"],)

    # A decision after cancellation replays the cancelled outcome.
    replay = await service.decide(asked["shell"], ApprovalDecision.ALLOW)
    assert replay is ApprovalOutcome.CANCELLED
    assert await service.decide(asked["browser"], ApprovalDecision.DENY) is ApprovalOutcome.REJECTED
    assert await survivor is ApprovalOutcome.REJECTED
    assert service.pending_ids() == ()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancelled_caller_settles_cancelled_and_leaves_nothing_pending() -> None:
    service = ApprovalService()
    baseline = asyncio.all_tasks()
    issued: list[ApprovalRequestId] = []
    waiter = asyncio.create_task(service.request(
        tool_name="shell", on_pending=lambda request: issued.append(request.id),
    ))
    await _drain()

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert service.pending_ids() == ()
    assert asyncio.all_tasks() - baseline == set()
    assert await service.decide(issued[0], ApprovalDecision.ALLOW) is ApprovalOutcome.CANCELLED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unknown_request_ids_raise_a_typed_error() -> None:
    service = ApprovalService()

    with pytest.raises(UnknownApprovalRequestError) as unknown:
        await service.decide("does-not-exist", ApprovalDecision.ALLOW)
    assert isinstance(unknown.value, LookupError)
    assert unknown.value.request_id == "does-not-exist"

    with pytest.raises(UnknownApprovalRequestError):
        await service.decide("", ApprovalDecision.ALLOW)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_never_policy_rejects_without_registering_a_pending_request() -> None:
    service = ApprovalService(default_policy=ApprovalPolicy.NEVER)
    asked: list[ApprovalRequest] = []

    outcome = await service.request(tool_name="shell", on_pending=asked.append)
    assert outcome is ApprovalOutcome.REJECTED
    assert asked == []
    assert service.pending_ids() == ()

    await service.set_policy("interactive", ApprovalPolicy.ASK)
    assert service.effective_policy("interactive") is ApprovalPolicy.ASK
    assert service.effective_policy("other") is ApprovalPolicy.NEVER


@pytest.mark.unit
@pytest.mark.asyncio
async def test_policy_overrides_are_per_session_and_defaulted() -> None:
    service = ApprovalService()
    assert service.default_policy is ApprovalPolicy.ASK
    assert service.override_of("prod") is None
    assert service.effective_policy("prod") is ApprovalPolicy.ASK

    assert await service.set_policy("prod", "never") is ApprovalPolicy.NEVER
    assert service.override_of("prod") is ApprovalPolicy.NEVER
    assert service.effective_policy("prod") is ApprovalPolicy.NEVER
    assert service.effective_policy("dev") is ApprovalPolicy.ASK

    # The override governs the next ask for that session only.
    assert await service.request(tool_name="shell", session_id="prod") is ApprovalOutcome.REJECTED
    assert service.pending_ids() == ()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_invalid_policy_and_decision_are_typed_value_errors() -> None:
    service = ApprovalService()

    with pytest.raises(InvalidApprovalPolicyError):
        await service.set_policy("s1", "always")
    with pytest.raises(InvalidApprovalDecisionError):
        await service.decide("irrelevant", "maybe")
    with pytest.raises(ValueError):
        ApprovalService(history_limit=0)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_publication_hook_failure_does_not_leave_the_ask_registered() -> None:
    service = ApprovalService()
    issued: list[ApprovalRequestId] = []

    def explode(request: ApprovalRequest) -> None:
        issued.append(request.id)
        raise RuntimeError("publish failed")

    with pytest.raises(RuntimeError, match="publish failed"):
        await service.request(tool_name="shell", on_pending=explode)
    assert service.pending_ids() == ()
    assert await service.decide(issued[0], ApprovalDecision.ALLOW) is ApprovalOutcome.CANCELLED


@pytest.mark.unit
def test_outcome_vocabulary_matches_the_dsh_wire_values() -> None:
    assert [outcome.value for outcome in ApprovalOutcome] == [
        "allowed-once", "rejected", "cancelled", "unavailable",
    ]
    assert [policy.value for policy in ApprovalPolicy] == ["ask", "never"]
    assert ApprovalDecision.ALLOW.outcome is ApprovalOutcome.ALLOWED_ONCE
    assert ApprovalDecision.DENY.outcome is ApprovalOutcome.REJECTED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_allow_session_grant_is_bounded_by_tool_and_path(tmp_path) -> None:
    service = ApprovalService()
    asked: list[ApprovalRequest] = []
    target = str(tmp_path / "workspace" / "notes.txt")

    first = asyncio.create_task(service.request(
        tool_name="write_file", session_id="s1", arguments={"path": target},
        on_pending=asked.append,
    ))
    await _drain()
    assert asked[0].path_prefix == target
    assert await service.decide(asked[0].id, "allow_session") is ApprovalOutcome.ALLOWED_ONCE
    assert await first is ApprovalOutcome.ALLOWED_ONCE
    grants = service.grants("s1")
    assert len(grants) == 1
    assert grants[0].tool_name == "write_file"
    assert grants[0].path_prefix == target

    # Same tool + exact path is covered without asking.
    assert await service.request(
        tool_name="write_file", session_id="s1", arguments={"path": target},
    ) is ApprovalOutcome.ALLOWED_ONCE
    assert service.pending_ids() == ()

    # A sibling path and a different tool are both outside the grant.
    sibling = asyncio.create_task(service.request(
        tool_name="write_file", session_id="s1",
        arguments={"path": str(tmp_path / "workspace" / "other.txt")},
        timeout=0.01,
    ))
    assert await sibling is ApprovalOutcome.CANCELLED
    other_tool = asyncio.create_task(service.request(
        tool_name="execute_command", session_id="s1",
        arguments={"command": "git status"}, timeout=0.01,
    ))
    assert await other_tool is ApprovalOutcome.CANCELLED

    # Another session never inherits the grant.
    assert await service.request(
        tool_name="write_file", session_id="s2",
        arguments={"path": target}, timeout=0.01,
    ) is ApprovalOutcome.CANCELLED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_critical_risk_never_creates_a_session_grant() -> None:
    service = ApprovalService()
    asked: list[ApprovalRequest] = []
    waiter = asyncio.create_task(service.request(
        tool_name="secrets_set", session_id="s1",
        arguments={"name": "OPENAI_API_KEY", "value": "sk-test"},
        on_pending=asked.append,
    ))
    await _drain()
    assert asked[0].risk is ApprovalRisk.CRITICAL
    assert await service.decide(asked[0].id, "allow_session") is ApprovalOutcome.ALLOWED_ONCE
    assert await waiter is ApprovalOutcome.ALLOWED_ONCE
    assert service.grants() == ()
    assert await service.request(
        tool_name="secrets_set", session_id="s1",
        arguments={"name": "OPENAI_API_KEY"}, timeout=0.01,
    ) is ApprovalOutcome.CANCELLED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_grants_can_be_revoked_individually_and_cleared() -> None:
    service = ApprovalService()
    for index, path in enumerate(("a.txt", "b.txt")):
        asked: list[ApprovalRequest] = []
        waiter = asyncio.create_task(service.request(
            tool_name="write_file", session_id="s1",
            arguments={"path": f"/workspace/{path}"}, on_pending=asked.append,
        ))
        await _drain()
        await service.decide(asked[0].id, "allow_session")
        assert await waiter is ApprovalOutcome.ALLOWED_ONCE
        assert len(service.grants("s1")) == index + 1

    assert await service.revoke_grant("s1", "write_file", "/workspace/a.txt") is True
    assert await service.revoke_grant("s1", "write_file", "/workspace/a.txt") is False
    assert len(service.grants("s1")) == 1
    assert await service.clear_grants("s1") == 1
    assert service.grants() == ()


@pytest.mark.unit
def test_risk_grading_marks_high_risk_operations() -> None:
    assert classify_risk("secrets_set", {"name": "x"})[0] is ApprovalRisk.CRITICAL
    assert classify_risk(
        "execute_command", {"sandbox_permissions": "danger-full-access"},
    )[0] is ApprovalRisk.CRITICAL
    assert classify_risk(
        "execute_command", {"sandbox_permissions": "workspace-write"},
    )[0] is ApprovalRisk.HIGH
    assert classify_risk("plugin_install", {"script": "postinstall"})[0] is ApprovalRisk.HIGH
    assert classify_risk(
        "write_file", {"path": "/outside/file.txt"}, workspace="/workspace",
    )[0] is ApprovalRisk.HIGH
    assert classify_risk("read_file", {"path": "/workspace/file.txt"})[0] is ApprovalRisk.LOW
    assert classify_risk("some_unknown_tool", {"value": 1})[0] is ApprovalRisk.MEDIUM
    # An explicit grade may raise the automatic one, never lower it.
    assert classify_risk(
        "secrets_set", {"name": "x"}, explicit="low",
    )[0] is ApprovalRisk.CRITICAL


@pytest.mark.unit
def test_path_prefix_inference_keeps_file_scope_exact(tmp_path) -> None:
    target = str(tmp_path / "workspace" / "notes.txt")
    assert infer_path_prefix("write_file", {"path": target}) == target
    directory = str(tmp_path / "workspace")
    assert infer_path_prefix("execute_command", {"cwd": directory}) == directory
    assert infer_path_prefix("write_file", {"content": "x"}) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_decision_reason_is_retained_and_replayed() -> None:
    service = ApprovalService()
    asked: list[ApprovalRequest] = []
    waiter = asyncio.create_task(service.request(
        tool_name="write_file", session_id="s1",
        arguments={"path": "/workspace/x.txt"}, on_pending=asked.append,
    ))
    await _drain()
    await service.decide(asked[0].id, "deny", reason="不要覆盖这个文件")
    assert await waiter is ApprovalOutcome.REJECTED
    assert service.reason_of(asked[0].id) == "不要覆盖这个文件"
    # A duplicate decision replays the first outcome and keeps the reason.
    assert await service.decide(asked[0].id, "allow") is ApprovalOutcome.REJECTED
    assert service.reason_of(asked[0].id) == "不要覆盖这个文件"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_external_requests_are_visible_and_settle_their_hook() -> None:
    service = ApprovalService()
    settled: list[ApprovalOutcome] = []
    request = await service.register_external(
        tool_name="plugin_build", session_id="plugin-build:default",
        call_id="build:default:pkg", operation="install_script",
        arguments={"build": "pkg"},
        on_settled=settled.append,
    )
    assert service.find_pending_by_call_id("build:default:pkg") == request
    assert service.pending_requests("plugin-build:default") == (request,)
    assert await service.decide(request.id, "allow") is ApprovalOutcome.ALLOWED_ONCE
    assert settled == [ApprovalOutcome.ALLOWED_ONCE]
    assert service.pending_ids() == ()
