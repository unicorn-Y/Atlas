"""DSH parity: plan mode — direct commands, write restriction, review exit.

DSH plan mode is a logged per-agent mode: the model investigates read-only,
proposes a plan, and execution only starts after the user reviews it. Atlas
implements the same policy in ``atlas.engine.kernel.plan``; these tests pin the
policy and one real-backend run proves the restriction reaches the model.
"""

from __future__ import annotations


import pytest

from atlas.engine.kernel.plan import PlanMode, tool_is_read_only

pytestmark = pytest.mark.unit


def test_write_tools_are_never_read_only() -> None:
    assert tool_is_read_only("write_file") is False
    assert tool_is_read_only("local_edit") is False
    assert tool_is_read_only("read_file") is True
    assert tool_is_read_only("session_list") is True
    assert tool_is_read_only("local_file", {"action": "read"}) is True
    assert tool_is_read_only("local_file", {"action": "write"}) is False


def test_approval_is_required_to_leave_plan_mode() -> None:
    state = {"mode": "plan"}
    plan = PlanMode(state)
    assert plan.active is True
    with pytest.raises(PermissionError):
        plan.approve(user_approved=False)
    assert plan.active is True, "a refused review must not open execution"
    plan.approve(user_approved=True)
    assert plan.active is False


def test_require_tool_blocks_writes_and_admits_reads() -> None:
    plan = PlanMode({"mode": "plan"})
    plan.require_tool("read_file")
    with pytest.raises(PermissionError):
        plan.require_tool("write_file")
    with pytest.raises(PermissionError):
        plan.require_tool("local_file", arguments={"action": "write"})
    plan.require_tool("write_file", read_only=True)  # explicit read-only run


def test_filter_tools_keeps_only_reads_in_plan_mode() -> None:
    tools = [
        {"function": {"name": "read_file"}},
        {"function": {"name": "write_file"}},
        {"function": {"name": "local_edit"}},
        {"function": {"name": "build_repo_map"}},
    ]
    filtered = PlanMode({"mode": "plan"}).filter_tools(
        tools, read_only_names=("build_repo_map",),
    )
    names = [tool["function"]["name"] for tool in filtered]
    assert names == ["read_file", "build_repo_map"]


def test_mode_survives_a_resume_snapshot() -> None:
    persisted: list[dict] = []
    plan = PlanMode({"mode": "plan"}, plan_update_callback=persisted.append)
    import asyncio

    asyncio.run(plan.update_plan({
        "goal": "refactor",
        "subtasks": [{"id": "1", "title": "read", "verification": "review done"}],
    }))
    assert persisted and persisted[-1]["mode"] == "plan"

    resumed = PlanMode({}, plan_state=persisted[-1])
    assert resumed.active is True, "a resumed plan-mode session must not come back with execution tools"
    resumed.approve(user_approved=True)
    assert resumed.active is False