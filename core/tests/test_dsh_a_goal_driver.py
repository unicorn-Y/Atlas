"""DSH parity: goal round driver — CAS competition guard and stop conditions.

DSH's goal-round driver serializes same-session rounds and stops on its budget.
Atlas writes each goal as ``state_meta['goal:<session>']`` with a revision; the
round driver must never let two writers advance the same revision, must count
rounds, and must stop (pause) instead of silently granting unlimited rounds.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine import goals
from atlas.engine.goals import GoalManager, GoalRevisionConflict

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path: Path) -> Path:
    value = tmp_path / "engine"
    value.mkdir()
    return value


def test_stale_writer_is_rejected_and_resyncs(home: Path) -> None:
    first = GoalManager("conv-goal", home=home)
    first.set("ship the feature", max_turns=3)
    second = GoalManager("conv-goal", home=home)  # same revision loaded

    first.set_contract(first.state.contract)
    with pytest.raises(GoalRevisionConflict):
        second.set_contract(second.state.contract)

    assert second.state.revision == first.state.revision
    second.set_contract(second.state.contract)  # retry against the fresh revision
    assert second.state.revision == first.state.revision + 1


def test_round_budget_pauses_and_disarms(home: Path) -> None:
    manager = GoalManager("conv-budget", home=home)
    manager.set("write the report", max_turns=2)

    first = manager.evaluate_after_turn("draft 1", judge=lambda *_a: ("continue", "progress"))
    assert first["should_continue"] is True
    assert manager.state.turns_used == 1

    second = manager.evaluate_after_turn("draft 2", judge=lambda *_a: ("continue", "progress"))
    assert second["should_continue"] is False
    assert second["verdict"] == "budget_exhausted"
    assert manager.state.status == "paused"
    assert manager.state.paused_reason == "round budget exhausted"
    assert manager.is_armed() is False
    assert manager.next_continuation_prompt() is None

    with pytest.raises(RuntimeError):
        manager.resume()  # exhausted budget is a hard boundary

    manager.resume(reset_budget=True)
    assert manager.state.turns_used == 0
    assert manager.is_armed() is True


def test_done_verdict_stops_immediately(home: Path) -> None:
    manager = GoalManager("conv-done", home=home)
    manager.set("finish the task", max_turns=10)

    decision = manager.evaluate_after_turn("done!", judge=lambda *_a: ("done", "verified"))

    assert decision["status"] == "done"
    assert decision["should_continue"] is False
    assert manager.state.status == "done"
    assert manager.is_armed() is False
    assert manager.next_continuation_prompt() is None


def test_restart_does_not_inherit_continuation_authority(home: Path) -> None:
    manager = GoalManager("conv-restart", home=home)
    manager.set("keep going", max_turns=5)
    manager.evaluate_after_turn("partial", judge=lambda *_a: ("continue", "more"))

    original = goals._PROCESS_OWNER
    try:
        goals._PROCESS_OWNER = "a-different-process"
        restarted = GoalManager("conv-restart", home=home)
        decision = restarted.evaluate_after_turn("after restart")
        assert decision["verdict"] == "disarmed"
        assert decision["should_continue"] is False
        assert restarted.state.turns_used == 1, "a disarmed row must not spend a round"

        restarted.resume()
        resumed = restarted.evaluate_after_turn("resumed", judge=lambda *_a: ("continue", "more"))
        assert resumed["status"] == "active"
        assert restarted.state.turns_used == 2
    finally:
        goals._PROCESS_OWNER = original


def test_blocked_verdict_pauses_and_keeps_state(home: Path) -> None:
    manager = GoalManager("conv-blocked", home=home)
    manager.set("needs a credential", max_turns=5)

    decision = manager.evaluate_after_turn(
        "cannot proceed", judge=lambda *_a: ("blocked", "missing API credential"),
    )

    assert decision["status"] == "paused"
    assert decision["reason"] == "missing API credential"
    assert manager.is_armed() is False
    assert manager.state.goal == "needs a credential"