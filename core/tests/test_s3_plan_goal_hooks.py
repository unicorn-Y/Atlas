from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from atlas.automation.goal_judge import GoalCycleRunner
from atlas.engine.kernel.plan import PlanMode
from atlas.runtime.hooks import _json_decision


@pytest.mark.unit
def test_plan_model_and_effort_overrides_are_explicit_and_readonly() -> None:
    plan = PlanMode(
        {"mode": "plan"},
        {"engine": {"planning_model": "planner-x", "planning_reasoning_effort": "high"}},
    )
    assert plan.model_settings("default", "low") == ("planner-x", "high")
    with pytest.raises(PermissionError):
        plan.require_tool("write_file")
    plan.require_tool("read_file")


@pytest.mark.unit
def test_plan_empty_overrides_fall_back_to_reasoning_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    import atlas.models.reasoning_stages as stages

    monkeypatch.setattr(stages, "effort_for_phase", lambda _stages, phase: "low" if phase == "planning" else None)
    plan = PlanMode({"mode": "plan"}, {"engine": {"planning_model": "  ", "planning_reasoning_effort": ""}, "reasoning_stages": {}})
    assert plan.model_settings("selected", "high") == ("selected", "low")


@pytest.mark.unit
def test_goal_cycle_returns_structured_verification_and_respects_terminal_status() -> None:
    class Api:
        home = Path(".")

        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        def goal_state(self, _session: str):
            return {"status": "active", "goal": "finish"}

        def evaluate(self, _session: str, _response: str, _judge):
            return {
                "verdict": "continue", "reason": "already completed by state manager",
                "status": "done", "should_continue": True,
            }

        def mutate(self, *_args, **_kwargs):
            raise AssertionError("terminal verification must not mutate the goal")

        def record(self, _session: str, event: str, data=None, run_id=None):
            self.events.append((event, dict(data or {})))
            return {}

    turns: list[str] = []

    async def run_turn(request):
        turns.append(request.prompt)
        return "result"

    api = Api()
    runner = GoalCycleRunner(turn_runner=run_turn, judge=lambda *_: ("continue", ""), goal_api=api)
    result = asyncio.run(runner.run(task_id="task", trigger="manual"))
    assert len(turns) == 1
    assert result["status"] == "done" and result["verdict"] == "done"
    assert result["verification"] == {
        "verdict": "done", "judge_verdict": "continue",
        "reason": "already completed by state manager", "status": "done", "should_continue": False,
    }
    evaluated = next(data for event, data in api.events if event == "goal.evaluated")
    assert evaluated["status"] == "done" and evaluated["verdict"] == "done"


@pytest.mark.unit
def test_hook_stop_payload_keeps_reason_in_normalized_result() -> None:
    result = _json_decision("TaskCompleted", {"continue": False, "reason": "paused by caller"})
    assert result["continue"] is False
    assert result["stop_reason"] == "paused by caller"
    assert result["blocked"] is True
    assert result["reason"] == "paused by caller"
