"""DSH ``/goal edit <objective>`` parity on Atlas' persisted same-session goal.

Upstream ``packages/goal/command-goal`` parses ``edit <objective>`` as a
distinct command: it keeps the goal's identity, phase, activation and spent
rounds, and rejects a bare ``edit``. Atlas' renderer already sends
``edit <objective>``; these tests pin the backend grammar and state semantics.
"""

from __future__ import annotations

import pytest

from atlas.engine import goals
from atlas.engine.goal_command import dispatch_goal_command
from atlas.engine.session_sync import goal_command, goal_events

pytestmark = pytest.mark.unit


def _authorize_none() -> None:
    return None


def _dispatch(manager: goals.GoalManager, command: str):
    return dispatch_goal_command(
        manager, command, authorize_gate=_authorize_none, last_user_message="original request",
    )


def test_edit_replaces_objective_without_resetting_progress(tmp_path):
    home = tmp_path / "engine"
    manager = goals.GoalManager("conv-edit", home=home, default_max_turns=9)
    manager.set("original objective", max_turns=7)
    manager.add_subgoal("milestone A")
    manager.add_gate("pytest -q")
    manager.state.turns_used = 3
    manager._save()
    goal_id = manager.state.goal_id
    revision = manager.state.revision

    result = _dispatch(manager, "edit refined objective")

    assert not result.error
    assert result.prompt is None and result.kickoff is False
    state = manager.state
    assert state.goal == "refined objective"
    assert state.goal_id == goal_id
    assert state.revision > revision
    assert (state.turns_used, state.max_turns) == (3, 7)
    assert state.subgoals == ["milestone A"]
    assert [gate.command for gate in state.gates] == ["pytest -q"]
    assert state.status == "active"
    assert manager.is_armed()


def test_bare_edit_and_edit_without_a_goal_are_errors(tmp_path):
    manager = goals.GoalManager("conv-edit-bare", home=tmp_path / "engine")
    manager.set("original objective")
    before = manager.state.to_json()

    result = _dispatch(manager, "edit")

    assert result.error
    assert "replacement objective" in result.output
    assert manager.state.to_json() == before

    empty = goals.GoalManager("conv-edit-empty", home=tmp_path / "engine")
    result = _dispatch(empty, "edit anything")
    assert result.error
    assert "No goal is currently set" in result.output
    assert empty.state is None


def test_edit_contract_replaces_only_when_explicitly_supplied(tmp_path):
    manager = goals.GoalManager("conv-edit-contract", home=tmp_path / "engine")
    manager.set("original objective", contract=goals.GoalContract(outcome="old outcome"))

    _dispatch(manager, "edit refined objective")
    assert manager.state.contract.outcome == "old outcome"

    _dispatch(manager, "edit further objective\nverify: pytest -q")
    assert manager.state.goal == "further objective"
    assert manager.state.contract.verification == "pytest -q"
    assert manager.state.contract.outcome == ""


def test_edit_on_a_done_goal_creates_a_new_goal(tmp_path):
    manager = goals.GoalManager("conv-edit-done", home=tmp_path / "engine", default_max_turns=11)
    manager.set("finished objective", max_turns=4)
    old_goal_id = manager.state.goal_id
    manager.mark_done("verified")

    result = _dispatch(manager, "edit next objective")

    assert not result.error
    assert result.prompt and result.kickoff is True
    state = manager.state
    assert state.goal == "next objective"
    assert state.goal_id != old_goal_id
    assert state.status == "active"
    assert state.max_turns == 11
    assert state.turns_used == 0


def test_goal_command_wrapper_edit_preserves_identity_and_audits_replacement(tmp_path):
    home = tmp_path / "engine"
    created = goal_command(home, "conv-wrapper", "start the long objective")
    assert created["goal"]["status"] == "active"
    goal_id = created["goal"]["goal_id"]
    # Simulate a goal that already spent one round of its budget.
    manager = goals.GoalManager("conv-wrapper", home=home)
    manager.state.turns_used = 1
    manager._save()

    edited = goal_command(home, "conv-wrapper", "edit the revised objective")

    assert edited["error"] is False
    assert edited["goal"]["text"] == "the revised objective"
    assert edited["goal"]["goal_id"] == goal_id
    assert edited["goal"]["turns_used"] == 1
    assert edited["prompt"] is None and edited["kickoff"] is False
    events = goal_events(home, "conv-wrapper")
    assert any(
        event["event"] == "goal.replaced"
        and event["data"].get("goal") == "the revised objective"
        for event in events
    )