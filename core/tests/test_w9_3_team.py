"""W9-3: multi-agent team store and coordinator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from atlas.team import (
    TeamConflictError,
    TeamCoordinator,
    TeamCycleError,
    TeamNotFoundError,
    TeamStore,
    TeamValidationError,
    get_coordinator,
    reset_coordinator,
    set_coordinator,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path: Path) -> TeamStore:
    value = TeamStore(tmp_path / "teams.db")
    yield value
    value.close()


@pytest.fixture
def coordinator(store: TeamStore) -> TeamCoordinator:
    return TeamCoordinator(store=store)


def test_create_list_and_status(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team(
        "Alpha",
        goal="Ship W9-3",
        workspace="C:/work/alpha",
        members=[{"name": "lead", "role": "planner"}, "worker"],
        conversation_id="conv-create",
    )

    assert team["team_id"]
    assert team["name"] == "Alpha"
    assert team["goal"] == "Ship W9-3"
    assert team["workspace"] == "C:/work/alpha"
    assert team["members"] == [
        {"name": "lead", "role": "planner"},
        {"name": "worker", "role": ""},
    ]
    assert team["created_at"] == team["updated_at"]

    listed = coordinator.list_teams()
    assert [item["team_id"] for item in listed] == [team["team_id"]]

    first = coordinator.upsert_task(team["team_id"], "First")
    second = coordinator.upsert_task(
        team["team_id"], "Second", depends_on=[first["task_id"]]
    )
    snapshot = coordinator.status(team["team_id"])

    assert snapshot["team"]["team_id"] == team["team_id"]
    assert snapshot["counts"]["pending"] == 2
    assert snapshot["counts"]["completed"] == 0
    assert snapshot["messages"] == []
    assert snapshot["blocked"] == [second["task_id"]]
    assert [task["task_id"] for task in snapshot["blocked_tasks"]] == [second["task_id"]]

    coordinator.claim_task(team["team_id"], first["task_id"], "lead")
    coordinator.complete_task(team["team_id"], first["task_id"], owner="lead")
    cleared = coordinator.status(team["team_id"])
    assert cleared["blocked"] == []
    assert cleared["counts"]["completed"] == 1
    assert cleared["counts"]["in_progress"] == 0


def test_member_validation(coordinator: TeamCoordinator) -> None:
    with pytest.raises(TeamValidationError):
        coordinator.create_team("Duplicate", members=["alpha", "alpha"])
    with pytest.raises(TeamValidationError):
        coordinator.create_team("Dict duplicate", members=[
            {"name": "alpha"}, {"name": "alpha", "role": "other"},
        ])
    with pytest.raises(TeamValidationError):
        coordinator.create_team("No name", members=[{"role": "planner"}])
    with pytest.raises(TeamValidationError):
        coordinator.create_team("Bad member", members=[42])

    team = coordinator.create_team("Members", members=["alpha", "beta"])
    with pytest.raises(TeamValidationError):
        coordinator.upsert_task(team["team_id"], "Task", owner="ghost")
    with pytest.raises(TeamValidationError):
        coordinator.claim_task(team["team_id"], "missing", owner="ghost")
    with pytest.raises(TeamNotFoundError):
        coordinator.status("missing-team")


def test_dependency_cycle_is_rejected(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Cycles", members=["alpha"])
    task_a = coordinator.upsert_task(team["team_id"], "A", task_id="task-a")
    task_b = coordinator.upsert_task(
        team["team_id"], "B", task_id="task-b", depends_on=[task_a["task_id"]]
    )

    with pytest.raises(TeamCycleError) as excinfo:
        coordinator.upsert_task(
            team["team_id"], "A again", task_id="task-a", depends_on=[task_b["task_id"]]
        )

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "task_cycle"
    stored = coordinator.store.get_task("task-a")
    assert stored is not None
    assert stored["depends_on"] == []


def test_self_dependency_is_rejected(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Self", members=["alpha"])
    with pytest.raises(TeamCycleError):
        coordinator.upsert_task(
            team["team_id"], "Loop", task_id="self-task", depends_on=["self-task"]
        )


def test_claim_is_atomic_and_second_attempt_conflicts(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Claims", members=["alpha", "beta"])
    task = coordinator.upsert_task(team["team_id"], "Work")

    claimed = coordinator.claim_task(team["team_id"], task["task_id"], "alpha")
    assert claimed["status"] == "in_progress"
    assert claimed["owner"] == "alpha"

    with pytest.raises(TeamConflictError) as excinfo:
        coordinator.claim_task(team["team_id"], task["task_id"], "beta")

    assert excinfo.value.code == "task_not_claimable"
    assert excinfo.value.status_code == 409
    assert coordinator.store.get_task(task["task_id"])["owner"] == "alpha"


def test_dependencies_must_exist_in_the_same_team(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Deps", members=["alpha"])
    other = coordinator.create_team("Other", members=["alpha"])
    foreign = coordinator.upsert_task(other["team_id"], "Foreign")

    with pytest.raises(TeamValidationError):
        coordinator.upsert_task(team["team_id"], "Missing dep", depends_on=["nope"])
    with pytest.raises(TeamValidationError):
        coordinator.upsert_task(
            team["team_id"], "Cross team dep", depends_on=[foreign["task_id"]]
        )


def test_complete_and_fail_transitions(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Transitions", members=["alpha", "beta"])
    task = coordinator.upsert_task(team["team_id"], "Work")

    with pytest.raises(TeamConflictError):
        coordinator.complete_task(team["team_id"], task["task_id"], owner="alpha")

    coordinator.claim_task(team["team_id"], task["task_id"], "alpha")
    with pytest.raises(TeamConflictError) as excinfo:
        coordinator.complete_task(team["team_id"], task["task_id"], owner="beta")
    assert excinfo.value.code == "task_owner_mismatch"

    completed = coordinator.complete_task(
        team["team_id"],
        task["task_id"],
        owner="alpha",
        result={"summary": "done"},
        artifacts=["out/report.md"],
    )
    assert completed["status"] == "completed"
    assert completed["result"] == {"summary": "done"}
    assert completed["artifacts"] == ["out/report.md"]
    assert completed["created_at"] == task["created_at"]

    with pytest.raises(TeamConflictError):
        coordinator.complete_task(team["team_id"], task["task_id"], owner="alpha")

    second = coordinator.upsert_task(team["team_id"], "Fail me")
    coordinator.claim_task(team["team_id"], second["task_id"], "beta")
    with pytest.raises(TeamConflictError):
        coordinator.fail_task(team["team_id"], second["task_id"], owner="alpha")
    failed = coordinator.fail_task(
        team["team_id"], second["task_id"], owner="beta", error="provider down"
    )
    assert failed["status"] == "failed"
    assert failed["result"] == {"error": "provider down"}

    with pytest.raises(TeamConflictError):
        coordinator.fail_task(team["team_id"], second["task_id"], owner="beta")


def test_send_message_kinds_and_recipients(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Messages", members=["alpha", "beta"])

    for kind in ("brief", "update", "question", "handoff", "verdict"):
        message = coordinator.send_message(
            team["team_id"], "alpha", to_member="all", kind=kind, body=f"{kind} body"
        )
        assert message["kind"] == kind
        assert message["team_id"] == team["team_id"]
        assert message["from_member"] == "alpha"
        assert message["to_member"] == "all"

    direct = coordinator.send_message(
        team["team_id"], "alpha", to_member="beta", body="Handoff", kind="handoff"
    )
    assert direct["to_member"] == "beta"

    with pytest.raises(TeamValidationError):
        coordinator.send_message(team["team_id"], "alpha", kind="invalid", body="x")
    with pytest.raises(TeamValidationError):
        coordinator.send_message(team["team_id"], "alpha", to_member="ghost", body="x")
    with pytest.raises(TeamValidationError):
        coordinator.send_message(team["team_id"], "ghost", body="x")
    with pytest.raises(TeamValidationError):
        coordinator.send_message(team["team_id"], "alpha", body="   ")
    with pytest.raises(TeamValidationError):
        coordinator.send_message(team["team_id"], "alpha", body="x" * 20_001)

    snapshot = coordinator.status(team["team_id"])
    assert len(snapshot["messages"]) == 6
    assert snapshot["messages"][-1]["body"] == "Handoff"


async def test_runner_success_completes_task(store: TeamStore) -> None:
    calls: list[tuple[str, str]] = []

    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        calls.append((team["team_id"], task["task_id"]))
        assert task["status"] == "in_progress"
        return {"result": "finished", "artifacts": ["out/result.txt"]}

    coordinator = TeamCoordinator(store=store, runner=runner)
    team = coordinator.create_team("Runner", members=["alpha"])
    task = coordinator.upsert_task(team["team_id"], "Execute")

    completed = await coordinator.run_task(team["team_id"], task["task_id"], "alpha")

    assert calls == [(team["team_id"], task["task_id"])]
    assert completed["status"] == "completed"
    assert completed["result"] == "finished"
    assert completed["artifacts"] == ["out/result.txt"]
    snapshot = coordinator.status(team["team_id"])
    assert snapshot["counts"]["completed"] == 1


async def test_runner_runtime_error_marks_task_failed(store: TeamStore) -> None:
    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("model unavailable")

    coordinator = TeamCoordinator(store=store, runner=runner)
    team = coordinator.create_team("Failures", members=["alpha"])
    task = coordinator.upsert_task(team["team_id"], "Execute")

    failed = await coordinator.run_task(team["team_id"], task["task_id"], "alpha")

    assert failed["status"] == "failed"
    assert failed["result"] == {"error": "model unavailable"}
    snapshot = coordinator.status(team["team_id"])
    assert snapshot["counts"]["failed"] == 1
    assert snapshot["tasks"][0]["result"] == {"error": "model unavailable"}


async def test_runner_not_configured_does_not_fake_success(store: TeamStore) -> None:
    coordinator = TeamCoordinator(store=store)
    team = coordinator.create_team("No runner", members=["alpha"])
    task = coordinator.upsert_task(team["team_id"], "Execute")

    outcome = await coordinator.run_task(team["team_id"], task["task_id"], "alpha")

    assert outcome["status"] == "error"
    assert outcome["error"] == "runner_not_configured"
    assert outcome["task"]["status"] == "in_progress"
    assert outcome["counts"]["in_progress"] == 1


def test_emitter_receives_team_updated_payload(store: TeamStore) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    def emitter(event: str, data: dict[str, Any]) -> None:
        events.append((event, data))

    coordinator = TeamCoordinator(store=store, emitter=emitter)
    team = coordinator.create_team("Events", members=["alpha"], conversation_id="conv-events")
    task = coordinator.upsert_task(team["team_id"], "Work")
    coordinator.claim_task(team["team_id"], task["task_id"], "alpha")
    coordinator.complete_task(team["team_id"], task["task_id"], owner="alpha")

    assert events
    assert {event for event, _ in events} == {"team.updated"}
    payload = next(data for _, data in events if data["action"] == "task_completed")
    assert set(payload) == {
        "team_id", "conversation_id", "team_status", "task_id", "task_status", "action",
    }
    assert payload["team_id"] == team["team_id"]
    assert payload["conversation_id"] == "conv-events"
    assert payload["team_status"] == "active"
    assert payload["task_id"] == task["task_id"]
    assert payload["task_status"] == "completed"


def test_emitter_failures_are_swallowed(store: TeamStore) -> None:
    def emitter(event: str, data: dict[str, Any]) -> None:
        raise RuntimeError("listener gone")

    coordinator = TeamCoordinator(store=store, emitter=emitter)
    team = coordinator.create_team("Broken emitter", members=["alpha"])
    assert team["team_id"]


async def test_async_emitter_is_awaited(store: TeamStore) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emitter(event: str, data: dict[str, Any]) -> None:
        events.append((event, data))

    coordinator = TeamCoordinator(store=store, emitter=emitter)
    team = coordinator.create_team(
        "Async emitter", members=["alpha"], conversation_id="conv-async"
    )

    assert events
    assert events[0][0] == "team.updated"
    assert events[0][1]["team_id"] == team["team_id"]
    assert events[0][1]["conversation_id"] == "conv-async"


def test_persistence_across_store_reopen(tmp_path: Path) -> None:
    path = tmp_path / "teams.db"
    store = TeamStore(path)
    coordinator = TeamCoordinator(store=store)
    team = coordinator.create_team(
        "Persistent", members=["alpha"], conversation_id="conv-persist"
    )
    task = coordinator.upsert_task(team["team_id"], "Survive", owner="alpha")
    coordinator.send_message(team["team_id"], "alpha", body="still here")
    store.close()

    reopened = TeamStore(path)
    try:
        restored = reopened.get_team(team["team_id"])
        assert restored is not None
        assert restored["conversation_id"] == "conv-persist"
        assert restored["members"] == [{"name": "alpha", "role": ""}]

        restarted = TeamCoordinator(store=reopened)
        listed = restarted.list_teams()
        assert [item["team_id"] for item in listed] == [team["team_id"]]
        snapshot = restarted.status(team["team_id"])
        assert snapshot["team"]["conversation_id"] == "conv-persist"
        assert [item["task_id"] for item in snapshot["tasks"]] == [task["task_id"]]
        assert [item["body"] for item in snapshot["messages"]] == ["still here"]
    finally:
        reopened.close()


def test_conversation_id_round_trips(coordinator: TeamCoordinator) -> None:
    team = coordinator.create_team("Conversation", conversation_id="conv-round-trip")
    assert team["conversation_id"] == "conv-round-trip"
    assert coordinator.store.get_team(team["team_id"])["conversation_id"] == (
        "conv-round-trip"
    )
    assert coordinator.list_teams()[0]["conversation_id"] == "conv-round-trip"
    assert coordinator.status(team["team_id"])["team"]["conversation_id"] == (
        "conv-round-trip"
    )


def test_coordinator_singleton_lifecycle(store: TeamStore) -> None:
    reset_coordinator()
    custom = TeamCoordinator(store=store)
    set_coordinator(custom)
    assert get_coordinator() is custom

    reset_coordinator()
    fresh = get_coordinator()
    assert fresh is not custom
    try:
        reset_coordinator()
    finally:
        set_coordinator(None)
