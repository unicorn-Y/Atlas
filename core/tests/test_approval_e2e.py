"""End-to-end approval loop: tool gate -> event -> decide -> audit.

The production seam has four parts that must agree: the tool gate resolves an
ask through :class:`ApprovalService`, the runtime publishes an
``approval_required`` event carrying the service request, the HTTP router
settles that exact request, and the JSONL trail records both ends. These tests
drive that loop with the real functions (no mocked decisions) and then prove
the failure paths leave nothing pending.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.agent.tool_node import _approval_choice
from atlas.api.approval_router import (
    ApprovalDecideRequest,
    approval_history,
    decide_approval,
    list_grants,
    list_pending_approvals,
)
from atlas.safety.approval_audit import ApprovalAuditLog
from atlas.safety.approval_service import (
    ApprovalOutcome,
    ApprovalRisk,
    ApprovalService,
    classify_risk,
    infer_operation,
)

pytestmark = pytest.mark.unit


def _services(service: ApprovalService, log: ApprovalAuditLog, runtime: Any = None):
    return SimpleNamespace(
        approval_service=service, approval_audit=log, plugin_runtime=runtime,
    )


def _context(service: ApprovalService, workspace: Path, **overrides: Any):
    base = {
        "approval_service": service,
        "approval_session_id": "conv-e2e",
        "event_queue": asyncio.Queue(),
        "approval_callback": None,
        "workspace": str(workspace),
        "run_id": "run-e2e",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _next_event(queue: asyncio.Queue, event_type: str, timeout: float = 5.0):
    async def _wait() -> dict[str, Any]:
        while True:
            item = await queue.get()
            if item.get("type") == event_type:
                return item

    return await asyncio.wait_for(_wait(), timeout=timeout)


async def _drain(rounds: int = 5) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_tool_gate_to_api_allow_closes_the_loop_with_audit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    services = _services(service, log)
    ctx = _context(service, workspace)
    target = tmp_path / "outside.txt"

    gate = asyncio.create_task(_approval_choice(
        ctx, "approval:call-1", "write_file",
        {"path": str(target), "content": "x"},
        reason="写入工作区之外",
    ))
    asked = await _next_event(ctx.event_queue, "approval_required")
    assert asked["event_id"] == "approval:call-1"
    assert asked["operation"] == "out_of_bounds_write"
    assert asked["risk"] == "high"
    assert asked["risk_level"] == "high"
    assert asked["allow_session_available"] is True
    assert asked["approval_source"] == "approval_service"

    pending = service.find_pending_by_call_id("approval:call-1")
    assert pending is not None
    assert pending.risk is ApprovalRisk.HIGH

    listed = await list_pending_approvals(services)
    assert listed["count"] == 1
    assert listed["pending"][0]["risk_forces_warning"] is True
    assert listed["pending"][0]["path_prefix"] == str(target)

    decided = await decide_approval(
        pending.id, ApprovalDecideRequest(decision="allow_once", actor="user"), services,
    )
    assert decided["allowed"] is True
    assert decided["outcome"] == ApprovalOutcome.ALLOWED_ONCE.value
    assert await asyncio.wait_for(gate, timeout=5) == "allow"

    responded = await _next_event(ctx.event_queue, "approval_responded")
    assert responded["event_id"] == "approval:call-1"
    assert responded["choice"] == "allow"
    assert service.pending_ids() == ()

    rows = log.read(limit=50)
    events = [row["event"] for row in rows]
    assert "requested" in events
    assert "decided" in events
    decided_row = next(row for row in rows if row["event"] == "decided")
    assert decided_row["outcome"] == "allowed-once"
    assert decided_row["source"] == "http"
    assert decided_row["actor"] == "user"
    assert decided_row["risk"] == "high"
    assert decided_row["operation"] == "out_of_bounds_write"
    assert decided_row["age_ms"] >= 0

    history = await approval_history(services, limit=10)
    assert history["items"]
    assert history["summary"]["records"] >= 2


@pytest.mark.asyncio
async def test_tool_gate_deny_preserves_reason_and_audits_rejection(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    services = _services(service, log)
    ctx = _context(service, workspace)

    gate = asyncio.create_task(_approval_choice(
        ctx, "approval:call-2", "execute_command", {"command": "rm -rf build"},
    ))
    await _next_event(ctx.event_queue, "approval_required")
    pending = service.find_pending_by_call_id("approval:call-2")
    assert pending is not None

    result = await decide_approval(
        pending.id,
        ApprovalDecideRequest(decision="deny", reason="不要删构建目录"),
        services,
    )
    assert result["allowed"] is False
    choice = await asyncio.wait_for(gate, timeout=5)
    assert choice.startswith("deny:")
    assert "不要删构建目录" in choice
    assert service.pending_ids() == ()
    decided = next(row for row in log.read() if row["event"] == "decided")
    assert decided["outcome"] == "rejected"
    assert decided["decision_reason"] == "不要删构建目录"


@pytest.mark.asyncio
async def test_allow_session_grant_is_scoped_to_tool_and_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    services = _services(service, log)
    ctx = _context(service, workspace)
    target = workspace / "notes.txt"

    first = asyncio.create_task(_approval_choice(
        ctx, "approval:scoped-1", "write_file", {"path": str(target)},
    ))
    await _next_event(ctx.event_queue, "approval_required")
    request = service.find_pending_by_call_id("approval:scoped-1")
    assert request is not None
    granted = await decide_approval(
        request.id, ApprovalDecideRequest(decision="allow_session"), services,
    )
    assert granted["allowed"] is True
    assert await asyncio.wait_for(first, timeout=5) == "allow"
    grants = await list_grants(services, session_id="conv-e2e")
    assert len(grants["grants"]) == 1
    assert grants["grants"][0]["tool"] == "write_file"
    assert grants["grants"][0]["path_prefix"] == str(target)

    # Same session + tool + path: answered by the grant, no pending state.
    second = await asyncio.wait_for(
        _approval_choice(ctx, "approval:scoped-2", "write_file", {"path": str(target)}),
        timeout=5,
    )
    assert second == "allow"
    assert service.pending_ids() == ()

    # A different tool is not covered by the grant and still asks.
    third = asyncio.create_task(_approval_choice(
        ctx, "approval:scoped-3", "execute_command", {"command": "git status"},
    ))
    blocked = await _next_event(ctx.event_queue, "approval_required")
    assert blocked["event_id"] == "approval:scoped-3"
    await service.cancel_session("conv-e2e")
    assert (await asyncio.wait_for(third, timeout=5)).startswith("deny:")
    assert service.pending_ids() == ()

    await service.clear_grants("conv-e2e")
    assert service.grants() == ()


@pytest.mark.asyncio
async def test_critical_ask_never_folds_into_a_session_grant(tmp_path: Path) -> None:
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    seen: list[Any] = []
    waiter = asyncio.create_task(service.request(
        tool_name="secrets_set",
        session_id="s1",
        call_id="approval:secret",
        arguments={"name": "OPENAI_API_KEY"},
        on_pending=seen.append,
    ))
    await _drain()
    assert seen and seen[0].risk is ApprovalRisk.CRITICAL
    assert await service.decide(seen[0].id, "allow_session") is ApprovalOutcome.ALLOWED_ONCE
    assert await waiter is ApprovalOutcome.ALLOWED_ONCE
    assert service.grants() == ()
    # The same critical ask must be decided again, not replayed from a grant.
    second_waiter = asyncio.create_task(service.request(
        tool_name="secrets_set", session_id="s1",
        arguments={"name": "OPENAI_API_KEY"}, timeout=0.01,
    ))
    assert await second_waiter is ApprovalOutcome.CANCELLED


@pytest.mark.asyncio
async def test_session_cancel_unblocks_the_tool_gate_and_audits_cancel(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    ctx = _context(service, workspace)

    gate = asyncio.create_task(_approval_choice(
        ctx, "approval:cancel-me", "write_file", {"path": str(workspace / "a.txt")},
    ))
    await _next_event(ctx.event_queue, "approval_required")
    cancelled = await service.cancel_session("conv-e2e")
    assert len(cancelled) == 1
    assert (await asyncio.wait_for(gate, timeout=5)).startswith("deny:")
    assert service.pending_ids() == ()
    row = next(item for item in log.read() if item["event"] == "cancelled")
    assert row["source"] == "session_cancelled"
    assert row["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_service_timeout_cancels_without_leftover_tasks(tmp_path: Path) -> None:
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    baseline = asyncio.all_tasks()

    outcome = await service.request(
        tool_name="write_file", session_id="s1",
        call_id="approval:timeout", arguments={"path": "a.txt"}, timeout=0.01,
    )
    assert outcome is ApprovalOutcome.CANCELLED
    assert service.pending_ids() == ()
    assert asyncio.all_tasks() - baseline == set()
    row = next(item for item in log.read() if item["event"] == "cancelled")
    assert row["source"] == "timeout"
    assert row["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_live_subscriber_receives_request_and_decision(tmp_path: Path) -> None:
    service = ApprovalService()
    queue = service.subscribe()
    try:
        seen: list[Any] = []
        waiter = asyncio.create_task(service.request(
            tool_name="write_file", session_id="s1",
            call_id="approval:stream", arguments={"path": "a.txt"},
            on_pending=seen.append,
        ))
        await _drain()
        assert seen
        await service.decide(seen[0].id, "allow")
        assert await waiter is ApprovalOutcome.ALLOWED_ONCE

        first = await asyncio.wait_for(queue.get(), timeout=2)
        second = await asyncio.wait_for(queue.get(), timeout=2)
        assert first["event"] == "requested"
        assert first["call_id"] == "approval:stream"
        assert second["event"] == "decided"
        assert second["outcome"] == "allowed-once"
    finally:
        service.unsubscribe(queue)


@pytest.mark.asyncio
async def test_ws_call_id_decision_settles_the_same_gate(tmp_path: Path) -> None:
    """The WS transport settles by the call id it was shown, not the service id."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    ctx = _context(service, workspace)

    gate = asyncio.create_task(_approval_choice(
        ctx, "approval:ws-1", "write_file", {"path": str(workspace / "a.txt")},
    ))
    await _next_event(ctx.event_queue, "approval_required")
    assert await service.decide_by_call_id("approval:unknown", "allow") is None
    outcome = await service.decide_by_call_id(
        "approval:ws-1", "allow_once", actor="user", source="ws",
    )
    assert outcome is ApprovalOutcome.ALLOWED_ONCE
    assert await asyncio.wait_for(gate, timeout=5) == "allow"
    assert service.pending_ids() == ()
    row = next(item for item in log.read() if item["event"] == "decided")
    assert row["source"] == "ws"


@pytest.mark.asyncio
async def test_ws_envelope_id_resolves_to_the_service_request(tmp_path: Path) -> None:
    """A desktop frame may carry ``run_id:sequence``; the WS route resolves it.

    The desktop approval card is keyed by the runtime envelope id while the
    tool gate registered the ask under ``approval:<call>``. The socket handler
    must map one to the other or the answer settles nothing.
    """
    from fastapi import WebSocketDisconnect

    from atlas.api.runtime_ws_router import ws_chat

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service = ApprovalService()
    ctx = _context(service, workspace)

    class _Run:
        run_id = "run-1"

        def __init__(self) -> None:
            self.status = "waiting"
            self.sequence = 7
            self.waiting_for = "approval"
            self.updated_at = ""
            self.approval_contexts = {"approval:tc-ws": {"approval_service": True}}
            self.approval_futures: dict[str, Any] = {}
            self.events = [{
                "type": "agent_event", "run_id": "run-1", "event_id": "run-1:7",
                "sequence": 7, "timestamp": "2026-01-01T00:00:00Z",
                "event": "approval.required",
                "data": {"approval_id": "approval:tc-ws", "tool": "write_file"},
            }]

        def next_envelope(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
            self.sequence += 1
            env = {
                "type": "agent_event", "run_id": self.run_id,
                "event_id": f"{self.run_id}:{self.sequence}", "sequence": self.sequence,
                "timestamp": "2026-01-01T00:00:00Z", "event": event, "data": data,
            }
            self.events.append(env)
            return env

    run = _Run()

    class _Manager:
        def __init__(self) -> None:
            self.runs = {"run-1": run}
            self.sent: list[dict[str, Any]] = []
            self.conn_runs: dict[str, str] = {}

        async def connect(self, ws: Any, conn_id: str) -> None:
            return None

        def disconnect(self, conn_id: str) -> None:
            return None

        async def send(self, conn_id: str, env: dict[str, Any]) -> None:
            self.sent.append(env)

        async def persist_run(self, run: Any) -> None:
            return None

        async def send_run(self, run: Any, env: dict[str, Any],
                           fallback_conn_id: str | None = None) -> None:
            self.sent.append(env)

    manager = _Manager()
    services = SimpleNamespace(runtime_mgr=manager, approval_service=service)

    class _Socket:
        def __init__(self) -> None:
            self.frames = [json.dumps({
                "type": "approval.response", "event_id": "run-1:7",
                "choice": "allow_once",
            })]

        async def receive_text(self) -> str:
            if not self.frames:
                raise WebSocketDisconnect(code=1000)
            return self.frames.pop(0)

    gate = asyncio.create_task(_approval_choice(
        ctx, "approval:tc-ws", "write_file", {"path": str(workspace / "a.txt")},
    ))
    await _next_event(ctx.event_queue, "approval_required")
    await ws_chat(_Socket(), services)
    assert await asyncio.wait_for(gate, timeout=5) == "allow"
    assert service.pending_ids() == ()
    responded = [env for env in manager.sent if env.get("event") == "approval.responded"]
    assert responded and responded[0]["data"]["approval_id"] == "approval:tc-ws"


@pytest.mark.asyncio
async def test_plugin_build_approval_is_bridged_through_the_service(tmp_path: Path) -> None:
    class _BuildRuntime:
        def __init__(self) -> None:
            self.approved: list[tuple[str, list[str]]] = []

        def pending_builds(self, profile: str | None = None) -> dict[str, Any]:
            return {
                "profile": profile or "default",
                "pendingBuilds": ["@acme/plugin"],
                "approvedBuilds": [],
                "buildScripts": ["postinstall"],
            }

        def approve_builds(self, names: list[str], *, profile: str | None = None):
            self.approved.append((str(profile), list(names)))
            return {"profile": profile, "approvedBuilds": names, "pendingBuilds": []}

    runtime = _BuildRuntime()
    log = ApprovalAuditLog(tmp_path / "approval-audit.jsonl")
    service = ApprovalService(audit=log)
    services = _services(service, log, runtime)

    listed = await list_pending_approvals(services)
    assert listed["count"] == 1
    item = listed["pending"][0]
    assert item["tool"] == "plugin_build"
    assert item["risk"] == "high"
    assert item["risk_forces_warning"] is True
    assert str(item["call_id"]).startswith("build:")

    result = await decide_approval(
        item["call_id"], ApprovalDecideRequest(decision="allow_once"), services,
    )
    assert result["allowed"] is True
    assert runtime.approved == [("default", ["@acme/plugin"])]
    assert service.find_pending_by_call_id(item["call_id"]) is None
    rows = log.read()
    assert any(row["event"] == "decided" and row["tool"] == "plugin_build" for row in rows)


@pytest.mark.asyncio
async def test_audit_masks_credentials_but_keeps_paths(tmp_path: Path) -> None:
    path = tmp_path / "approval-audit.jsonl"
    log = ApprovalAuditLog(path)
    service = ApprovalService(audit=log)
    seen: list[Any] = []
    waiter = asyncio.create_task(service.request(
        tool_name="write_file",
        session_id="s1",
        arguments={
            "path": str(tmp_path / "workspace" / "secret.txt"),
            "api_key": "sk-live-1234567890abcdef",
            "nested": {"token": "Bearer abcdef123456"},
        },
        on_pending=seen.append,
    ))
    await _drain()
    await service.decide(seen[0].id, "allow")
    assert await waiter is ApprovalOutcome.ALLOWED_ONCE

    text = path.read_text(encoding="utf-8")
    assert "sk-live-1234567890abcdef" not in text
    assert "abcdef123456" not in text
    assert "secret.txt" in text
    parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
    requested_rows = [row for row in parsed if row["event"] == "requested"]
    assert requested_rows
    assert requested_rows[0]["session_id"] == "s1"
    assert requested_rows[0]["call_id"] is None
    assert all("arguments" in row for row in requested_rows)


def test_risk_grading_covers_the_required_high_risk_families(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"

    risk, operation = classify_risk(
        "write_file", {"path": str(outside)}, workspace=str(workspace),
    )
    assert risk is ApprovalRisk.HIGH
    assert operation == "out_of_bounds_write"

    assert classify_risk("secrets_set", {"name": "OPENAI_API_KEY"})[0] is ApprovalRisk.CRITICAL
    assert classify_risk(
        "execute_command", {"sandbox_permissions": "danger-full-access"},
    )[0] is ApprovalRisk.CRITICAL
    assert classify_risk(
        "execute_command", {"sandbox_permissions": "read-only"},
    )[0] is ApprovalRisk.HIGH
    assert classify_risk("plugin_install", {"script": "npm"})[0] is ApprovalRisk.HIGH
    assert classify_risk("read_file", {"path": "notes.txt"})[0] is ApprovalRisk.LOW
    assert infer_operation("write_file", {"path": "a.txt"}) == "workspace_write"


def test_high_and_critical_risks_force_the_warning() -> None:
    assert ApprovalRisk.HIGH.forces_warning is True
    assert ApprovalRisk.CRITICAL.forces_warning is True
    assert ApprovalRisk.MEDIUM.forces_warning is False
    assert ApprovalRisk.LOW.forces_warning is False
