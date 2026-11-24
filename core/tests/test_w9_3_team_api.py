"""W9-3: team REST surface and the team_* kernel tools."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from atlas.api.app_services import AppServices
from atlas.api.team_router import (
    TeamCreateBody,
    TeamMessageBody,
    TeamTaskBody,
    TeamTaskClaimBody,
    claim_team_task,
    create_team,
    list_team_messages,
    send_team_message,
    team_status,
    upsert_team_task,
)
from atlas.engine.kernel.w9_tools import dispatch_w9_tool
from atlas.team.coordinator import (
    TeamConflictError,
    TeamCoordinator,
    reset_coordinator,
    set_coordinator,
)
from atlas.team.store import TeamStore


@pytest.mark.unit
async def test_team_rest_lifecycle(tmp_path: Path) -> None:
    events: list[dict] = []
    coordinator = TeamCoordinator(
        TeamStore(tmp_path / "teams.db"),
        emitter=lambda event, data: events.append({"event": event, "data": data}),
    )
    set_coordinator(coordinator)
    try:
        services = AppServices(team_coordinator=coordinator)
        team = await create_team(services, TeamCreateBody(
            name="writer-pair", goal="ship a report",
            members=["planner", {"name": "writer", "role": "author"}],
            conversation_id="conv-1",
        ))
        team_id = team["team_id"]
        task = await upsert_team_task(services, team_id, TeamTaskBody(
            title="draft", task_id="t1",
        ))
        assert task["status"] == "pending"
        claimed = await claim_team_task(
            services, team_id, "t1", TeamTaskClaimBody(owner="writer"),
        )
        assert claimed["status"] == "in_progress"
        with pytest.raises(HTTPException) as conflict:
            await claim_team_task(services, team_id, "t1", TeamTaskClaimBody(owner="planner"))
        assert conflict.value.status_code == 409
        message = await send_team_message(services, team_id, TeamMessageBody(
            from_member="planner", to_member="writer", kind="handoff", body="please draft",
        ))
        assert message["kind"] == "handoff"
        inbox = await list_team_messages(services, team_id)
        assert inbox["count"] == 1
        status = await team_status(services, team_id)
        assert status["counts"]["in_progress"] == 1
        assert any(item["event"] == "team.updated" for item in events)
    finally:
        reset_coordinator()


@pytest.mark.unit
async def test_team_rest_rejects_cycles_and_unknown_owner(tmp_path: Path) -> None:
    coordinator = TeamCoordinator(TeamStore(tmp_path / "teams.db"))
    set_coordinator(coordinator)
    try:
        services = AppServices(team_coordinator=coordinator)
        team = await create_team(services, TeamCreateBody(name="pair", members=["a", "b"]))
        team_id = team["team_id"]
        await upsert_team_task(services, team_id, TeamTaskBody(title="one", task_id="t1"))
        await upsert_team_task(services, team_id, TeamTaskBody(
            title="two", task_id="t2", depends_on=["t1"],
        ))
        # Closing the graph the other way is a cycle and must be refused.
        with pytest.raises(HTTPException) as cycle:
            await upsert_team_task(services, team_id, TeamTaskBody(
                title="one", task_id="t1", depends_on=["t2"],
            ))
        assert cycle.value.status_code == 409
        with pytest.raises(HTTPException) as missing:
            await upsert_team_task(services, team_id, TeamTaskBody(title="bad", depends_on=["nope"]))
        assert missing.value.status_code == 400
        with pytest.raises(HTTPException) as owner:
            await upsert_team_task(services, team_id, TeamTaskBody(
                title="bad owner", owner="stranger",
            ))
        assert owner.value.status_code == 400
    finally:
        reset_coordinator()


@pytest.mark.unit
async def test_team_kernel_tools(tmp_path: Path) -> None:
    coordinator = TeamCoordinator(TeamStore(tmp_path / "teams.db"))
    set_coordinator(coordinator)
    queue: asyncio.Queue = asyncio.Queue()
    runtime = SimpleNamespace(
        conversation_id="conv-1", run_id="run-1", workspace="",
        tool_allow=None, tool_deny=[], read_only=False, mode="act",
    )
    try:
        created = await dispatch_w9_tool(
            "team_create",
            {"name": "tools-team", "members": ["lead", "worker"]},
            runtime=runtime, event_queue=queue,
        )
        assert created is not None and not created.get("is_error")
        team_id = created["data"]["team_id"]
        task = await dispatch_w9_tool(
            "team_task_upsert",
            {"team_id": team_id, "title": "collect evidence", "task_id": "t1"},
            runtime=runtime, event_queue=queue,
        )
        assert task is not None and task["data"]["status"] == "pending"
        claimed = await dispatch_w9_tool(
            "team_task_claim",
            {"team_id": team_id, "task_id": "t1", "owner": "lead"},
            runtime=runtime, event_queue=queue,
        )
        assert claimed is not None and claimed["data"]["status"] == "in_progress"
        message = await dispatch_w9_tool(
            "team_send_message",
            {"team_id": team_id, "from_member": "lead", "to_member": "worker", "body": "go"},
            runtime=runtime, event_queue=queue,
        )
        assert message is not None and not message.get("is_error")
        status = await dispatch_w9_tool(
            "team_status", {"team_id": team_id}, runtime=runtime, event_queue=queue,
        )
        assert status is not None and status["data"]["counts"]["in_progress"] == 1
        conflict = await dispatch_w9_tool(
            "team_task_claim",
            {"team_id": team_id, "task_id": "t1", "owner": "worker"},
            runtime=runtime, event_queue=queue,
        )
        assert conflict is not None and conflict.get("is_error") is True
    finally:
        reset_coordinator()


@pytest.mark.unit
def test_team_conflict_is_typed() -> None:
    assert TeamConflictError("x", code="task_not_claimable").status_code == 409

@pytest.mark.unit
def test_team_message_is_delivered_to_agent_mailbox(tmp_path) -> None:
    delivered: list[tuple[str, str, str]] = []

    class FakeMailbox:
        def send_nowait(self, sender: str, recipient: str, content: str) -> None:
            delivered.append((sender, recipient, content))

    coordinator = TeamCoordinator(
        TeamStore(tmp_path / "teams.db"), mailbox=FakeMailbox(),
    )
    team = coordinator.create_team("pair", members=["lead", "worker"])
    coordinator.send_message(
        team["team_id"], "lead", to_member="all", kind="brief", body="start",
    )
    # Broadcast order IS contractual: ascending member name. The coordinator
    # delivers from a sorted tuple, so the exact sequence (including the sender,
    # whose name sorts before "worker") must not vary with PYTHONHASHSEED.
    assert delivered == [
        (f"lead@{team['team_id']}", f"lead@{team['team_id']}", "start"),
        (f"lead@{team['team_id']}", f"worker@{team['team_id']}", "start"),
    ]
