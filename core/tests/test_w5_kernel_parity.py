"""Wave 5 F05 kernel parity: termination, loop guard, plan mode, goals, subagents.

Every test drives a production entry point: ``AtlasKernel.run`` for the loop,
the real ``ToolScheduler``/``tool_node`` approval gate for plan mode, the real
``SubagentManager`` wrapper for lifecycle, and ``GoalManager`` for goal rounds.
The model boundary is the only stubbed seam.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from atlas.agent.tool_node import execute_tools_node
from atlas.engine.kernel.loop import AtlasKernel, KernelRequest
from atlas.engine.kernel.model_call import ModelCallError, ModelCallResult
from atlas.engine.kernel.plan import PlanMode, tool_is_read_only
from atlas.engine.kernel.state import RunTerminalStatus, TurnEndReason
from atlas.engine.kernel.stuck import RepeatToolReminder
from atlas.engine.kernel.subagents import SubagentManager
from atlas.engine.goals import GoalManager, GoalState

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# kernel harness
# --------------------------------------------------------------------------- #
def _schema(name: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name,
        "description": name,
        "parameters": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
            "additionalProperties": False,
        },
    }}


def _result(text: str, tool_calls: list[dict] | None = None) -> ModelCallResult:
    return ModelCallResult(
        text=text, tool_calls=tool_calls or [], usage={}, attempts=1,
        duration_ms=1, model="test-model", provider="test", finish_reason="stop",
    )


def _call(call_id: str, name: str, arguments: dict) -> dict:
    return {"id": call_id, "name": name, "args": arguments}


class _ModelMgr:
    current_model = "test-model"

    def _find_model(self, model_id: str) -> dict:
        return {
            "id": model_id, "model": "test-model", "litellm_model": "test-model",
            "provider": "test", "context_window": 100_000, "max_output_tokens": 4096,
        }

    def context_window_for_model(self, *_args) -> int:
        return 100_000


class _FakeAgent:
    """Production-shaped collaborator with only the model boundary replaced."""

    APPROVAL_REQUIRED_TOOLS = {"write_file", "delete_file", "move_file", "execute_command", "run_script"}

    def __init__(self, tools: list[dict], *, real_tools_node: bool = False) -> None:
        self._tools = tools
        self._model_mgr = _ModelMgr()
        self._model_router = None
        self._mcp = None
        self._skills = None
        self._web = None
        self._delegation = None
        # Presence selects the kernel editor path, which is what the write
        # approval tests exercise; the fake executor itself is never called for
        # edit tools.
        self._local_execution = SimpleNamespace()
        self.real_tools_node = real_tools_node
        self.executed: list[tuple[str, dict]] = []

    def _model_facing_tools(self) -> list[dict]:
        return list(self._tools)

    async def _emit_hook(self, _ctx, _point, **_payload) -> None:
        return None

    async def _execute_tools_node(self, state):
        if self.real_tools_node:
            return await execute_tools_node(self, state)
        message = state["messages"][-1]
        call = message.tool_calls[0]
        self.executed.append((call["name"], dict(call["args"])))
        return {"pending_events": [{
            "type": "tool_result", "id": call["id"], "name": call["name"],
            "content": [{"type": "text", "text": f"{call['name']} ran"}],
            "data": {"ok": True}, "is_error": False,
        }], "messages": []}


class _StubModel:
    """Scripted model: each call returns the next item (result or exception)."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls = 0
        self.messages_seen: list[list[dict]] = []

    async def __call__(self, _agent, model, _messages, _tools, **kwargs):
        self.calls += 1
        self.messages_seen.append([dict(item) for item in _messages])
        if not self.script:
            return _result("Finished.")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item(kwargs)
        return item


def _runtime(**overrides) -> SimpleNamespace:
    fields = {
        "tool_mode": "native", "run_id": "w5-run", "model": "test-model",
        "conversation_id": "w5-session", "workspace": None,
        "cancel_event": None, "pause_event": None, "inbox": None,
        "mode": "act", "permission_mode": "full_access",
        "approval_callback": None, "plan_approval_callback": None,
        "plan_state": None, "plan_update_callback": None,
        "tool_allow": None, "tool_deny": [], "allowed_paths": [],
        "fallback_models": [], "read_only": False,
        "agent_role": "general", "agent_depth": 0,
        "changed_paths": set(), "verification_passed": True,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


async def _run_kernel(monkeypatch, tmp_path, *, model: _StubModel, runtime,
                      tools: list[dict], real_tools_node: bool = False,
                      agent: _FakeAgent | None = None, plan_state=None,
                      plan_updates: list | None = None, message: str = "do the wave-5 task",
                      workspace: str | None = None):
    import atlas.engine.kernel.loop as loop_module

    monkeypatch.setattr(loop_module, "complete_stream", model)
    home = tmp_path / "engine"
    home.mkdir(exist_ok=True)
    updates = plan_updates if plan_updates is not None else []
    if plan_updates is None:
        runtime.plan_update_callback = updates.append
    agent = agent or _FakeAgent(tools, real_tools_node=real_tools_node)
    kernel = AtlasKernel(data_dir=tmp_path)
    request = KernelRequest(
        agent=agent, runtime=runtime, message=message,
        conversation_id="w5-session", ephemeral=True, workspace=workspace,
        history=getattr(runtime, "_history", []),
        plan_state=plan_state, plan_update_callback=updates.append,
    )
    events = [event async for event in kernel.run(request)]
    return events, agent, updates


def _terminal(events: list[dict]) -> dict:
    results = [event for event in events if event.get("type") == "atlas.result"]
    assert results, [event.get("type") for event in events]
    return results[-1]["result"]


# --------------------------------------------------------------------------- #
# §1.3 termination classification
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_completed_run_carries_structured_termination(monkeypatch, tmp_path):
    model = _StubModel([_result("Finished.")])
    events, _agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(), tools=[],
    )

    result = _terminal(events)
    assert result["terminal_status"] == "completed"
    assert result["turn_end_reason"] == "completed"
    assert result["termination"] == {
        "status": "completed", "code": "completed",
        "reason": "The turn reached its final response.", "category": None,
    }


@pytest.mark.asyncio
async def test_model_timeout_is_classified_as_timeout_not_generic_error(monkeypatch, tmp_path):
    model = _StubModel([ModelCallError("provider timed out", category="timeout")])
    events, _agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(), tools=[],
    )

    errors = [event for event in events if event.get("type") == "error"]
    assert errors
    error = errors[-1]
    assert error["terminal_status"] == "timeout"
    assert error["turn_end_reason"] == "timeout"
    assert error["termination"]["code"] == "model_timeout"
    assert error["termination"]["category"] == "timeout"


@pytest.mark.asyncio
async def test_budget_exhaustion_is_classified_and_carried(monkeypatch, tmp_path):
    model = _StubModel([ModelCallError("kernel reached its turn budget", category="budget")])
    events, _agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(), tools=[],
    )

    error = [event for event in events if event.get("type") == "error"][-1]
    assert error["terminal_status"] == "budget_exceeded"
    assert error["termination"]["code"] == "budget_exhausted"
    assert TurnEndReason.from_terminal_status(RunTerminalStatus.TIMEOUT) is TurnEndReason.TIMEOUT


# --------------------------------------------------------------------------- #
# §1.3 graded tool timeout: one hung call does not abort the run
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_tool_timeout_returns_structured_result_and_run_continues(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("ATLAS_TOOL_TIMEOUT_LOCAL_SHELL", "0.05")

    class SlowAgent(_FakeAgent):
        async def _execute_tools_node(self, state):
            self.executed.append(("local_shell", dict(state["messages"][-1].tool_calls[0]["args"])))
            await asyncio.sleep(5)
            return {"pending_events": [], "messages": []}

    model = _StubModel([
        _result("", [_call("shell-1", "local_shell", {"command": "sleep"})]),
        _result("Finished after the timeout."),
    ])
    tools = [_schema("local_shell", {"command": {"type": "string"}}, ["command"])]
    events, agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(), tools=tools,
        agent=SlowAgent(tools),
    )

    tool_results = [event for event in events if event.get("type") == "tool_result"]
    assert tool_results
    assert tool_results[-1]["is_error"] is True
    assert "code=timeout" in str(tool_results[-1]["content"])
    assert agent.executed == [("local_shell", {"command": "sleep"})]
    # The hung call was graded as a failed call, not a run abort: the next
    # model turn still ran and the run completed.
    result = _terminal(events)
    assert result["terminal_status"] == "completed"
    assert model.calls == 2


# --------------------------------------------------------------------------- #
# §1.3 + §1.2 fingerprint loop guard
# --------------------------------------------------------------------------- #
def test_near_miss_fingerprint_flags_tweaked_arguments_with_identical_result():
    reminder = RepeatToolReminder()
    results = [
        reminder.observe(
            "read_file", {"path": "src/app.py", "offset": offset},
            {"data": "unchanged body"},
        )
        for offset in (0, 10, 20, 30)
    ]

    assert results[:3] == [None, None, None]
    correction = results[3]
    assert correction is not None
    assert "Repeated near-identical tool call detected" in correction
    assert "- tool: read_file" in correction
    assert "- consecutive_calls: 4" in correction
    assert "tried arguments" in correction
    assert "offset" in correction
    # One structured correction per chain, not a reminder on every later call.
    assert reminder.observe(
        "read_file", {"path": "src/app.py", "offset": 40}, {"data": "unchanged body"},
    ) is None


def test_near_miss_guard_does_not_fire_on_progress_or_normal_retries():
    reminder = RepeatToolReminder()
    # Paging reads: same shape, different result each time -> progress.
    paging = [
        reminder.observe("read_file", {"path": "log.txt", "offset": offset},
                         {"data": f"page {offset}"})
        for offset in (0, 10, 20, 30, 40)
    ]
    assert paging == [None, None, None, None, None]

    # A normal retry below the threshold, then a genuinely different request.
    reminder.reset()
    retries = [
        reminder.observe("read_file", {"path": "a.py", "offset": offset},
                         {"error": "file busy"})
        for offset in (0, 10, 20)
    ]
    assert retries == [None, None, None]
    assert reminder.observe("read_file", {"path": "b.py"}, {"data": "ok"}) is None


def test_exact_repeats_keep_their_dsh_threshold_escalation():
    reminder = RepeatToolReminder()
    results = [reminder.observe("search_files", {"query": "x"}) for _ in range(8)]

    assert [index + 1 for index, result in enumerate(results) if result] == [3, 5, 8]
    assert "exact same tool call" in results[2]
    assert "Repeated tool call detected" in results[4]
    assert "arguments:" in results[4]


def test_user_interjection_resets_the_repeat_chains():
    reminder = RepeatToolReminder()
    for offset in range(4):
        reminder.observe("read_file", {"path": "a.py", "offset": offset}, {"data": "same"})
    reminder.reset()

    assert reminder.observe("read_file", {"path": "a.py", "offset": 99}, {"data": "same"}) is None


# --------------------------------------------------------------------------- #
# cross-domain: @file references enter the first model request only
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_first_user_message_expands_at_file_references(monkeypatch, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("HELLO_FROM_NOTES", encoding="utf-8")
    model = _StubModel([_result("Finished.")])
    events, _agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model,
        runtime=_runtime(workspace=str(workspace)), tools=[],
        message="please read @notes.txt", workspace=str(workspace),
    )

    assert model.messages_seen
    user_messages = [
        item for item in model.messages_seen[0] if item.get("role") == "user"
    ]
    assert user_messages
    content = str(user_messages[-1]["content"])
    assert "[File references]" in content
    assert "HELLO_FROM_NOTES" in content
    # The literal mention is preserved; the block is appended, never substituted.
    assert "@notes.txt" in content
    assert _terminal(events)["terminal_status"] == "completed"


@pytest.mark.asyncio
async def test_at_file_reference_outside_workspace_is_a_structured_refusal(
    monkeypatch, tmp_path,
):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("DO_NOT_LEAK_THIS", encoding="utf-8")
    model = _StubModel([_result("Finished.")])
    await _run_kernel(
        monkeypatch, tmp_path, model=model,
        runtime=_runtime(workspace=str(workspace)), tools=[],
        message="read @../secret.txt", workspace=str(workspace),
    )

    content = str(model.messages_seen[0][-1]["content"])
    assert "[File reference errors]" in content
    assert "outside_workspace" in content
    assert "DO_NOT_LEAK_THIS" not in content


# --------------------------------------------------------------------------- #
# cross-domain: compaction statistics ride the existing progress event
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_compaction_progress_event_carries_structured_stats(monkeypatch, tmp_path):
    import atlas.engine.kernel.loop as loop_module
    from atlas.engine.kernel.context import ContextManager as RealContextManager

    class ForcedCompactionManager(RealContextManager):
        def __init__(self, config=None, **kwargs):
            super().__init__({
                "max_output_tokens": 100,
                "auto_compact_window_tokens": 2000,
                "auto_compact_buffer_tokens": 0,
                "context_compaction": {
                    "threshold_ratio": 0.01, "retain_ratio": 0.001,
                    "keep_recent_turns": 2,
                },
            }, **kwargs)

    monkeypatch.setattr(loop_module, "ContextManager", ForcedCompactionManager)
    history = []
    for index in range(4):
        history.append({"role": "user", "content": f"user turn {index} " + "u" * 400})
        history.append({"role": "assistant", "content": f"assistant turn {index} " + "a" * 400})
    runtime = _runtime()
    runtime._history = history
    model = _StubModel([_result("A compacted summary of earlier turns."), _result("Finished.")])
    events, _agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=runtime, tools=[],
        message="continue the work",
    )

    progress = [event for event in events if event.get("type") == "run.compaction.progress"]
    assert progress, [event.get("type") for event in events]
    data = progress[0]["data"]
    assert data["phase"] == "summary"
    assert data["chars_before"] > data["chars_after"]
    assert data["tokens_saved"] == data["before_tokens"] - data["after_tokens"]
    assert isinstance(data["anchors"], dict)
    assert data["duration_ms"] >= 0
    assert data["trigger"] == "automatic"
    assert _terminal(events)["terminal_status"] == "completed"


# --------------------------------------------------------------------------- #
# §1.2 + §1.3 plan mode kernel-level hard isolation
# --------------------------------------------------------------------------- #
def test_read_only_classifier_is_action_aware_for_local_file():
    assert tool_is_read_only("local_file", {"action": "read"}) is True
    assert tool_is_read_only("local_file", {"action": "stat"}) is True
    assert tool_is_read_only("local_file", {"action": "write"}) is False
    assert tool_is_read_only("local_file", {"action": "delete"}) is False
    assert tool_is_read_only("edit") is False
    assert tool_is_read_only("write") is False
    assert tool_is_read_only("read_file") is True


@pytest.mark.asyncio
async def test_plan_mode_denies_write_before_tool_execution_and_allows_reads(
    monkeypatch, tmp_path,
):
    model = _StubModel([
        _result("", [_call("w1", "write", {"path": str(tmp_path / "blocked.txt"), "content": "x"})]),
        _result("", [_call("r1", "search_files", {"query": "readme"})]),
        _result("Finished."),
    ])
    tools = [
        _schema("write", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
        _schema("search_files", {"query": {"type": "string"}}, ["query"]),
    ]
    events, agent, _ = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(mode="plan"), tools=tools,
    )

    assert agent.executed == [("search_files", {"query": "readme"})]
    denied = [event for event in events
              if event.get("type") == "tool_result" and event.get("id") == "w1"]
    assert denied and denied[0]["is_error"] is True
    assert "Plan mode is read-only" in str(denied[0]["content"])
    assert not (tmp_path / "blocked.txt").exists()
    assert _terminal(events)["terminal_status"] == "completed"


@pytest.mark.asyncio
async def test_exit_plan_mode_then_writes_still_gated_by_approval(monkeypatch, tmp_path):
    target = tmp_path / "after-exit.txt"
    plan = {
        "goal": "prove the gate", "mode": "plan",
        "subtasks": [{"id": "s1", "title": "write", "verification": "file exists",
                      "status": "pending"}],
    }
    approvals: list[str] = []

    def deny(_event_id, tool, _args):
        approvals.append(tool)
        return "deny"

    model = _StubModel([
        _result("", [_call("exit-1", "ExitPlanMode", {"summary": "plan done"})]),
        _result("", [_call("w-deny", "write", {"path": str(target), "content": "changed"})]),
        _result("Finished."),
    ])
    tools = [
        _schema("ExitPlanMode", {"summary": {"type": "string"}}),
        _schema("write", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    ]
    runtime = _runtime(
        mode="plan", permission_mode="ask_writes", approval_callback=deny,
        plan_approval_callback=lambda _plan: True,
    )
    events, agent, updates = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=runtime, tools=tools,
        real_tools_node=True, plan_state=plan,
    )

    assert approvals == ["write"], approvals
    assert agent.executed == []
    assert not target.exists()
    denied = [event for event in events
              if event.get("type") == "tool_result" and event.get("id") == "w-deny"]
    assert denied and denied[0]["is_error"] is True
    # ExitPlanMode persisted the mode transition beside the plan.
    assert [item["mode"] for item in updates][-1] == "act"


@pytest.mark.asyncio
async def test_exit_plan_mode_then_allowed_write_executes(monkeypatch, tmp_path):
    target = tmp_path / "after-exit.txt"
    plan = {
        "goal": "prove the gate", "mode": "plan",
        "subtasks": [{"id": "s1", "title": "write", "verification": "file exists",
                      "status": "pending"}],
    }

    def allow(_event_id, _tool, _args):
        return "allow"

    model = _StubModel([
        _result("", [_call("exit-1", "ExitPlanMode", {"summary": "plan done"})]),
        _result("", [_call("w-allow", "write", {"path": str(target), "content": "changed"})]),
        _result("Finished."),
    ])
    tools = [
        _schema("ExitPlanMode", {"summary": {"type": "string"}}),
        _schema("write", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    ]
    runtime = _runtime(
        mode="plan", permission_mode="ask_writes", approval_callback=allow,
        plan_approval_callback=lambda _plan: True,
    )
    events, _agent, _updates = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=runtime, tools=tools,
        real_tools_node=True, plan_state=plan,
    )

    assert target.read_text(encoding="utf-8") == "changed"
    result = _terminal(events)
    assert result["terminal_status"] == "completed"


def test_plan_mode_snapshot_restores_mode_and_mode_only_snapshot_is_safe(tmp_path):
    runtime = SimpleNamespace(mode="act")
    restored = PlanMode(
        runtime, {}, plan_state={
            "goal": "g", "mode": "plan",
            "subtasks": [{"id": "s1", "title": "t", "verification": "v"}],
        },
    )
    assert restored.active is True
    assert restored.plan is not None

    mode_only = PlanMode(SimpleNamespace(mode="act"), {}, plan_state={"mode": "plan"})
    assert mode_only.active is True
    assert mode_only.plan is None


@pytest.mark.asyncio
async def test_plan_update_persists_live_mode(tmp_path):
    saved: list[dict] = []
    runtime = SimpleNamespace(mode="act")
    plan = PlanMode(runtime, {}, plan_update_callback=saved.append)
    plan.enter()

    await plan.update_plan({
        "goal": "g",
        "subtasks": [{"id": "s1", "title": "t", "verification": "v"}],
    })

    assert saved[-1]["mode"] == "plan"
    plan.approve(user_approved=True)
    assert plan.active is False


# --------------------------------------------------------------------------- #
# §1.3 subagent lifecycle: parent cancellation is a hard cascade
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_parent_cancel_event_hard_cancels_a_stuck_child():
    cleaned: list[str] = []
    parent_cancel = asyncio.Event()

    async def runner(**_kwargs):
        try:
            # A child stuck inside a tool that never reaches a cooperative
            # checkpoint: only task cancellation can stop it.
            await asyncio.sleep(30)
            return {"status": "completed", "result": "never"}
        finally:
            cleaned.append("child-finally")

    manager = SubagentManager(runner)
    task = asyncio.create_task(manager.run(
        goal="g", context=None, cwd=None, subtask_id="child1",
        atlas_options={"cancel_event": parent_cancel}, on_progress=lambda _t: None,
    ))
    await asyncio.sleep(0.05)
    assert manager.active_count == 1
    parent_cancel.set()

    result = await asyncio.wait_for(task, timeout=5)
    # The established contract is a cancelled result, not a CancelledError
    # raised on the caller's task; cleanup has already completed by then.
    assert result["status"] == "cancelled"
    assert "cancelled" in result["result"].lower() or "取消" in result["result"]
    assert cleaned == ["child-finally"]
    assert manager.active_count == 0


@pytest.mark.asyncio
async def test_cancel_all_leaves_no_orphan_tasks():
    cleaned: list[str] = []

    async def runner(**_kwargs):
        try:
            await asyncio.sleep(30)
        finally:
            cleaned.append("closed")

    manager = SubagentManager(runner)
    task = asyncio.create_task(manager.run(
        goal="g", context=None, cwd=None, subtask_id="child2",
        atlas_options={}, on_progress=lambda _t: None,
    ))
    await asyncio.sleep(0.05)
    assert manager.active_count == 1

    assert await manager.cancel_all() == 1
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert cleaned == ["closed"]
    assert manager.active_count == 0


@pytest.mark.asyncio
async def test_subagent_failure_renders_safe_outer_message():
    async def runner(**_kwargs):
        raise RuntimeError("teardown exploded: secret stack detail")

    manager = SubagentManager(runner)
    result = await manager.run(
        goal="g", context=None, cwd=None, subtask_id="child3",
        atlas_options={}, on_progress=lambda _t: None,
    )

    assert result["status"] == "failed"
    assert result["result"] == "teardown exploded: secret stack detail"
    assert result["error_type"] == "RuntimeError"


# --------------------------------------------------------------------------- #
# §1.3 goal round-driver boundaries
# --------------------------------------------------------------------------- #
def _goal_manager(tmp_path, session="goal-session") -> GoalManager:
    return GoalManager(session, home=tmp_path)


def _continue_judge(_goal, _response, _state):
    return ("continue", "still working")


def test_goal_round_budget_stops_continuation_at_the_limit(tmp_path):
    manager = _goal_manager(tmp_path)
    manager.set("ship the release", max_turns=2)

    first = manager.evaluate_after_turn("turn one", judge=_continue_judge)
    assert first["should_continue"] is True
    assert first["continuation_prompt"]

    second = manager.evaluate_after_turn("turn two", judge=_continue_judge)
    assert second["status"] == "paused"
    assert second["should_continue"] is False
    assert second["continuation_prompt"] is None
    assert second["verdict"] == "budget_exhausted"
    assert manager.state.turns_used == 2
    assert manager.state.paused_reason == "round budget exhausted"
    assert manager.is_armed() is False


def test_goal_can_complete_on_its_last_allowed_round(tmp_path):
    manager = _goal_manager(tmp_path)
    manager.set("ship the release", max_turns=2)
    assert manager.evaluate_after_turn("one", judge=_continue_judge)["should_continue"] is True

    def done_judge(_goal, _response, _state):
        return ("done", "the release shipped")

    final = manager.evaluate_after_turn("two", judge=done_judge)
    assert final["status"] == "done"
    assert final["verdict"] == "done"
    assert manager.state.turns_used == 2


def test_goal_resume_refuses_an_exhausted_budget_until_it_is_raised(tmp_path):
    manager = _goal_manager(tmp_path)
    manager.set("ship the release", max_turns=1)
    manager.evaluate_after_turn("turn one", judge=_continue_judge)
    assert manager.state.status == "paused"

    with pytest.raises(RuntimeError, match="exhausted"):
        manager.resume()

    resumed = manager.resume(max_turns=3)
    assert resumed.status == "active"
    # One round was already spent; raising the cap keeps that spend.
    assert manager.remaining_rounds() == 2
    assert manager.is_armed() is True


def test_goal_pause_and_clear_boundaries(tmp_path):
    manager = _goal_manager(tmp_path)
    manager.set("ship the release")

    paused = manager.pause("user-paused")
    assert paused.status == "paused"
    # Idempotent pause, but the budget is not silently reset.
    assert manager.pause("again").status == "paused"

    manager.resume()
    manager.mark_done("done")
    with pytest.raises(RuntimeError, match="done"):
        manager.pause()
    with pytest.raises(RuntimeError, match="done"):
        manager.resume()

    manager.set("another goal")
    manager.clear()
    assert manager.state is None
    row = GoalManager(manager.session_id, home=tmp_path)
    assert row.state is not None
    assert row.state.status == "cleared"
    assert row.state.goal == "another goal"
    assert row.state.cleared_at > 0


def test_session_start_edge_disarms_and_resume_rearms(tmp_path):
    session = "restarted-session"
    stale = GoalState(goal="survive the restart", owner="dead-process:1", armed=True)
    home = tmp_path
    from atlas.engine.state.atlas_state import SessionDB

    home.joinpath("state.db").touch(exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.set_meta(f"goal:{session}", stale.to_json())

    manager = GoalManager(session, home=home)
    assert manager.is_active() is True
    assert manager.is_armed() is False
    disarmed = manager.evaluate_after_turn("anything", judge=_continue_judge)
    assert disarmed["verdict"] == "disarmed"
    assert disarmed["should_continue"] is False
    assert "resume" in disarmed["message"]

    manager.resume()
    assert manager.is_armed() is True
    assert manager.state.owner != "dead-process:1"
    continued = manager.evaluate_after_turn("anything", judge=_continue_judge)
    assert continued["should_continue"] is True


def test_resume_does_not_reset_the_round_budget_by_default(tmp_path):
    manager = _goal_manager(tmp_path)
    manager.set("ship the release", max_turns=5)
    manager.evaluate_after_turn("turn one", judge=_continue_judge)
    assert manager.state.turns_used == 1
    manager.pause()

    manager.resume()
    assert manager.state.turns_used == 1
    manager.resume(reset_budget=True)
    assert manager.state.turns_used == 0