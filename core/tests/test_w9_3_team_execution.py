"""W9-3 follow-up: team board execution through a real agent run + mailbox."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from atlas.agent.mailbox import AgentMailbox
from atlas.team import TeamCoordinator, TeamStore
from atlas.team.execution import build_agent_runner, build_task_prompt, wire_team_execution

pytestmark = pytest.mark.unit


class _FakeOrchestrator:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.calls: list[dict[str, Any]] = []

    async def run(self, message: str, conversation_id: str, **kwargs: Any):
        self.calls.append({"message": message, "conversation_id": conversation_id, **kwargs})
        for event in self.events:
            yield event


def _team() -> dict[str, Any]:
    return {
        "team_id": "team-1", "name": "Alpha", "goal": "Ship the board loop",
        "workspace": "C:/work/alpha", "conversation_id": "conv-1",
        "members": [{"name": "lead", "role": "planner"}, {"name": "worker", "role": ""}],
    }


def _task() -> dict[str, Any]:
    return {
        "task_id": "task-1", "title": "Summarize the workspace",
        "description": "Read it and report.", "owner": "worker",
    }


def test_task_prompt_carries_team_and_task_context() -> None:
    prompt = build_task_prompt(_team(), _task())
    assert "Alpha" in prompt
    assert "Ship the board loop" in prompt
    assert "Summarize the workspace" in prompt
    assert "Read it and report." in prompt
    assert "lead, worker" in prompt


@pytest.mark.asyncio
async def test_runner_executes_one_agent_turn_and_broadcasts_structured_result() -> None:
    orchestrator = _FakeOrchestrator([
        {"type": "chunk", "content": "Found "},
        {"type": "chunk", "content": "one readme."},
        {"type": "tool_call", "name": "read_file", "arguments": {"path": "README.md"}},
        {"type": "tool_call", "name": "read_file", "arguments": {"path": "README.md"}},
        {"type": "tool_result", "id": "call-1", "is_error": True},
        {"type": "atlas.result", "result": {"final_response": "unused fallback"}},
    ])
    sent: list[dict[str, Any]] = []

    def send_message(team_id: str, from_member: str, **kwargs: Any) -> dict[str, Any]:
        sent.append({"team_id": team_id, "from_member": from_member, **kwargs})
        return {}

    runner = build_agent_runner(
        orchestrator, coordinator=SimpleNamespace(send_message=send_message),
    )
    outcome = await runner(_team(), _task())

    assert len(orchestrator.calls) == 1
    call = orchestrator.calls[0]
    assert call["conversation_id"] == "conv-1"
    assert call["workspace"] == "C:/work/alpha"
    assert call["run_id"].startswith("team-team-1-task-1")
    assert outcome["result"] == {
        "team_id": "team-1", "task_id": "task-1", "owner": "worker",
        "summary": "Found one readme.", "tool_calls": ["read_file"],
        "tool_errors": 1, "run_id": "team-team-1-task-1",
    }
    assert sent == [{
        "team_id": "team-1", "from_member": "worker", "to_member": "all",
        "kind": "verdict", "body": sent[0]["body"],
    }]
    payload = json.loads(sent[0]["body"])
    assert payload["type"] == "team.task.result"
    assert payload["summary"] == "Found one readme."
    assert payload["tool_calls"] == ["read_file"]


@pytest.mark.asyncio
async def test_wired_coordinator_completes_task_and_delivers_live_mailbox_message(
    tmp_path,
) -> None:
    orchestrator = _FakeOrchestrator([
        {"type": "chunk", "content": "Board task finished."},
    ])
    store = TeamStore(tmp_path / "teams.db")
    coordinator = TeamCoordinator(store=store)
    services = SimpleNamespace(
        orchestrator=orchestrator, team_coordinator=coordinator, team_mailbox=None,
    )
    receipt = wire_team_execution(services)
    assert receipt["wired"] is True
    assert receipt["mailbox_source"] == "app"
    mailbox = services.team_mailbox
    assert isinstance(mailbox, AgentMailbox)

    team = coordinator.create_team(
        "Alpha", goal="Ship the board loop", workspace="C:/work/alpha",
        members=["lead", "worker"], conversation_id="conv-1",
    )
    task = coordinator.upsert_task(team["team_id"], "Summarize the workspace")

    outcome = await coordinator.run_task(team["team_id"], task["task_id"], "worker")

    assert outcome["status"] == "completed"
    stored = store.list_tasks(team["team_id"])[0]
    assert stored["status"] == "completed"
    assert stored["result"]["summary"] == "Board task finished."
    messages = await mailbox.receive(f"worker@{team['team_id']}", limit=10)
    assert len(messages) == 1
    payload = json.loads(messages[0].content)
    assert payload["task_id"] == task["task_id"]
    assert payload["summary"] == "Board task finished."
    assert mailbox.pending(f"lead@{team['team_id']}") == 1
    board = coordinator.store.list_messages(team["team_id"], limit=10)
    assert board and board[0]["kind"] == "verdict"
    store.close()


def test_wire_reuses_the_delegation_mailbox_and_reports_missing_services(
    tmp_path,
) -> None:
    mailbox = AgentMailbox()
    orchestrator = _FakeOrchestrator([])
    orchestrator._delegation = SimpleNamespace(mailbox=mailbox)  # type: ignore[attr-defined]
    coordinator = TeamCoordinator(store=TeamStore(tmp_path / "teams.db"))
    services = SimpleNamespace(
        orchestrator=orchestrator, team_coordinator=coordinator, team_mailbox=None,
    )
    receipt = wire_team_execution(services)
    assert receipt["wired"] is True
    assert receipt["mailbox_source"] == "delegation"
    assert coordinator._mailbox is mailbox
    assert services.team_mailbox is None

    assert wire_team_execution(SimpleNamespace(orchestrator=orchestrator)) == {
        "wired": False, "reason": "team_coordinator_missing",
    }
    assert wire_team_execution(SimpleNamespace(team_coordinator=coordinator)) == {
        "wired": False, "reason": "orchestrator_missing",
    }
    coordinator.store.close()
