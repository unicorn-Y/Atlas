"""DSH team parity: the real team runner and live member mailbox.

The W9 coordinator kept its execution seam injectable on purpose. This module
covers the production seam: tasks run through the canonical native subagent
executor, a running member receives board messages through ``member@team_id``
mailboxes, and dispatch is asynchronous without leaving claimed rows behind.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.agent.mailbox import AgentMailbox
from atlas.team.coordinator import (
    TeamConflictError,
    TeamCoordinator,
)
from atlas.team.runner import TeamAgentRunner, install_team_runner, team_address
from atlas.team.store import TeamStore

pytestmark = pytest.mark.unit


class FakeExecutor:
    """Records the native executor call and can expose a live steer queue."""

    def __init__(self, outcome: dict[str, Any] | None = None) -> None:
        self.outcome = outcome or {"status": "completed", "result": "done", "session_id": "child-1"}
        self.calls: list[dict[str, Any]] = []
        self.observed: list[dict[str, Any]] = []

    async def _run_atlas_subtask(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        queue = kwargs["atlas_options"].get("steer_queue")
        if queue is not None:
            # Let a message sent while the child is running reach this queue.
            try:
                item = await asyncio.wait_for(queue.get(), timeout=0.2)
                self.observed.append(item)
            except TimeoutError:
                pass
        await kwargs["on_progress"]("step one")
        return dict(self.outcome)


@pytest.fixture
def store(tmp_path: Path) -> TeamStore:
    value = TeamStore(tmp_path / "teams.db")
    yield value
    value.close()


@pytest.fixture
def workspace(tmp_path: Path) -> str:
    path = tmp_path / "workspace"
    path.mkdir()
    return str(path)


@pytest.mark.asyncio
async def test_run_task_uses_native_executor_and_records_result(
    store: TeamStore, workspace: str,
) -> None:
    executor = FakeExecutor()
    coordinator = TeamCoordinator(store=store, runner=TeamAgentRunner(executor))
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Write the report")

    result = await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    assert result["status"] == "completed"
    assert result["result"]["summary"] == "done"
    assert result["result"]["session_id"] == "child-1"
    call = executor.calls[0]
    assert call["cwd"] == workspace
    assert call["goal"].startswith("团队任务：Write the report")
    assert call["atlas_options"]["agent_type"] == "team_member"
    assert call["atlas_options"]["agent_role"] == "leaf"
    assert call["atlas_options"]["depth"] == 1
    assert call["subtask_id"].startswith("team_")


@pytest.mark.asyncio
async def test_member_message_reaches_running_child_steer_queue(
    store: TeamStore, workspace: str,
) -> None:
    mailbox = AgentMailbox()
    executor = FakeExecutor()
    coordinator = TeamCoordinator(
        store=store, runner=TeamAgentRunner(executor, mailbox=mailbox), mailbox=mailbox,
    )
    team = coordinator.create_team(
        "Alpha", workspace=workspace, members=["worker", "leader"],
    )
    task = coordinator.upsert_task(team["team_id"], "Long task")

    async def send_when_running() -> None:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if executor.calls:
                coordinator.send_message(
                    team["team_id"], "leader", to_member="worker",
                    kind="update", body="please include numbers",
                )
                return

    sender = asyncio.create_task(send_when_running())
    await coordinator.run_task(team["team_id"], task["task_id"], "worker")
    await sender

    assert executor.observed, "the live child never received the board message"
    item = executor.observed[0]
    assert "[团队消息" in item["content"]
    assert "include numbers" in item["content"]


@pytest.mark.asyncio
async def test_queued_message_is_drained_into_next_task_context(
    store: TeamStore, workspace: str,
) -> None:
    mailbox = AgentMailbox()
    executor = FakeExecutor()
    coordinator = TeamCoordinator(
        store=store, runner=TeamAgentRunner(executor, mailbox=mailbox), mailbox=mailbox,
    )
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker", "leader"])
    coordinator.send_message(
        team["team_id"], "leader", to_member="worker", kind="brief",
        body="context for the next task",
    )
    task = coordinator.upsert_task(team["team_id"], "Next task")

    await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    context = executor.calls[0]["context"]
    assert "你不在线时收到的团队消息" in context
    assert "context for the next task" in context


@pytest.mark.asyncio
async def test_runner_failure_fails_the_task(store: TeamStore, workspace: str) -> None:
    executor = FakeExecutor(outcome={"status": "failed", "result": "boom"})
    coordinator = TeamCoordinator(store=store, runner=TeamAgentRunner(executor))
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Will fail")

    result = await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    assert result["status"] == "failed"
    assert "boom" in str(result["result"])


@pytest.mark.asyncio
async def test_missing_workspace_fails_without_leaving_task_claimed(
    store: TeamStore, tmp_path: Path,
) -> None:
    executor = FakeExecutor()
    coordinator = TeamCoordinator(store=store, runner=TeamAgentRunner(executor))
    team = coordinator.create_team("Alpha", workspace=str(tmp_path / "gone"), members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "No workspace")

    result = await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    assert result["status"] == "failed"
    assert "does not exist" in str(result["result"])
    assert executor.calls == []


@pytest.mark.asyncio
async def test_dispatch_refuses_without_runner(store: TeamStore, workspace: str) -> None:
    coordinator = TeamCoordinator(store=store)
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Pending")

    with pytest.raises(TeamConflictError):
        coordinator.dispatch_task(team["team_id"], task["task_id"], "worker")


@pytest.mark.asyncio
async def test_dispatch_runs_in_background_and_reports_progress(
    store: TeamStore, workspace: str,
) -> None:
    executor = FakeExecutor()
    coordinator = TeamCoordinator(store=store, runner=TeamAgentRunner(executor))
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Background")

    accepted = coordinator.dispatch_task(team["team_id"], task["task_id"], "worker")
    assert accepted["status"] == "dispatched"
    for _ in range(100):
        await asyncio.sleep(0.01)
        row = coordinator.store.get_task(task["task_id"])
        if row and row["status"] == "completed":
            break
    row = coordinator.store.get_task(task["task_id"])
    assert row is not None and row["status"] == "completed"
    assert row["result"]["summary"] == "done"
    await coordinator.cancel_background()


@pytest.mark.asyncio
async def test_install_wires_runner_and_mailbox(store: TeamStore, workspace: str) -> None:
    executor = FakeExecutor()
    mailbox = AgentMailbox()
    orchestrator = SimpleNamespace(_run_atlas_subtask=executor._run_atlas_subtask,
                                   _delegation=SimpleNamespace(mailbox=mailbox))
    coordinator = TeamCoordinator(store=store)
    services = SimpleNamespace(team_coordinator=coordinator, orchestrator=orchestrator)

    install_team_runner(services, coordinator)

    assert coordinator.has_runner is True
    assert coordinator._mailbox is mailbox
    team = coordinator.create_team("Alpha", workspace=workspace, members=["worker"])
    task = coordinator.upsert_task(team["team_id"], "Installed")
    result = await coordinator.run_task(team["team_id"], task["task_id"], "worker")
    assert result["status"] == "completed"


def test_team_address_rejects_names_the_mailbox_cannot_carry() -> None:
    assert team_address("worker", "team-1") == "worker@team-1"
    assert team_address("worker one", "team-1") == "worker_one@team-1"
    assert team_address("研究助手", "team-1") is None
    assert team_address("", "team-1") is None
    assert team_address("worker", "") is None