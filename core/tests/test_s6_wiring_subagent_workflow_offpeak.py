"""S6 cross-module wiring regression tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from atlas.automation.schedule_engine import ScheduleEngine
from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.types import WorkflowGraph, WorkflowNode


class _Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


class _Dispatch:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, payload: dict) -> dict:
        self.calls.append(payload)
        return {"session_id": "test-session"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_schedule_max_runs_stops_after_reserved_occurrence(tmp_path) -> None:
    clock, dispatch = _Clock(), _Dispatch()
    engine = ScheduleEngine(
        tmp_path / "schedules.json", dispatch=dispatch,
        default_timezone="UTC", clock=clock,
    )
    task = engine.create(
        name="bounded", trigger_type="interval", trigger_args={"minutes": 1},
        action="agent:bounded work", max_runs=1,
    )
    assert task["max_runs"] == 1
    clock.value += timedelta(minutes=1)
    await engine.tick()
    stored = engine.get(task["id"])
    assert len(dispatch.calls) == 1
    assert stored["run_count"] == 1
    assert stored["status"] == "paused"
    assert stored["next_run_at"] == ""


@pytest.mark.unit
def test_agent_memory_summary_is_empty_for_unavailable_scope() -> None:
    from atlas.agent.definitions import memory_summary

    assert memory_summary(None, "explore", "user") == ""


@pytest.mark.unit
def test_idle_queue_persists_execution_only_overrides(tmp_path) -> None:
    from atlas.background_tasks import IdleTaskQueue

    queue = IdleTaskQueue(tmp_path / "idle.sqlite3")
    queued = queue.add(
        "idle-1", "summarize", str(tmp_path), execution_model="fast-model",
        execution_reasoning_effort="low",
    )
    assert queued["execution_model"] == "fast-model"
    assert queued["execution_reasoning_effort"] == "low"
    assert queue.claim_next()["execution_model"] == "fast-model"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_workflow_state_lineage_and_resume_script_hash_are_nonblocking(tmp_path, monkeypatch) -> None:
    import atlas.api.workflow_router as router
    from atlas.api.app_services import AppServices

    journal = WorkflowJournal(tmp_path / "workflow.sqlite3")
    graph = WorkflowGraph(
        "inspect", [WorkflowNode("inspect", "read files", metadata={"subtask_id": "child-1"})],
        str(tmp_path), workflow_id="s6-run", args={"scriptHash": "sha256:expected"},
    )
    journal.ensure_graph(graph)
    graph.nodes[0].status = "pending"
    journal.record_event(graph, {"type": "workflow_paused"}, status="paused")
    monkeypatch.setattr(router, "WorkflowJournal", lambda: journal)

    state = await router.get_run_state("s6-run")
    lineage = await router.get_run_lineage("s6-run")
    resumed: list[tuple[str, str]] = []

    async def resume(orchestrator, saved_graph, workflow_id, script_hash):
        resumed.append((workflow_id, script_hash))

    monkeypatch.setattr(router, "_resume_workflow_in_background", resume)
    accepted = await router.request_run_resume(
        "s6-run", {"scriptHash": "sha256:expected"},
        services=AppServices(orchestrator=object()),
    )
    await asyncio.sleep(0)
    assert state["status"] == "paused"
    assert lineage["nodes"][0]["subtask_id"] == "child-1"
    assert accepted["resume_workflow_id"] == "s6-run"
    assert accepted["running"] is True
    assert resumed == [("s6-run", "sha256:expected")]
    with pytest.raises(router.HTTPException) as mismatch:
        await router.request_run_resume("s6-run", {"scriptHash": "sha256:changed"})
    assert mismatch.value.status_code == 409


@pytest.mark.unit
@pytest.mark.asyncio
async def test_kernel_stream_prefetch_reuses_read_and_cancels_speculation(tmp_path, monkeypatch) -> None:
    """Exercise streamed tool speculation, ordinary batch reuse, and teardown."""
    import asyncio
    from unittest.mock import MagicMock

    from atlas.agent import AgentOrchestrator, AgentRunContext
    from atlas.engine.atlas_runtime import AtlasRuntime
    from atlas.engine.kernel import loop as kernel_loop
    from atlas.engine.kernel.tools import ToolScheduler
    from atlas.tools.local_execution import LocalExecutionRuntime
    from tests.fakes.fake_llm_provider import FakeLLMServer, StallMidStream, Text, ToolCall, write_atlas_home
    from tests.test_engine_model_wiring import _ProviderKeyManager

    execution_count = 0
    prefetched_while_streaming = asyncio.Event()
    original_execute = ToolScheduler._execute
    original_complete = kernel_loop.complete_stream

    async def tracked_execute(self, call):
        nonlocal execution_count
        execution_count += 1
        return await original_execute(self, call)

    async def observe_stream(*args, **kwargs):
        original_on_event = kwargs["on_event"]

        async def on_event(event):
            await original_on_event(event)
            if event.get("type") == "tool_call_delta":
                # Let the speculative task get a turn before this model attempt
                # finishes; the completed tool call is still pending upstream.
                await asyncio.sleep(0)
                if execution_count:
                    prefetched_while_streaming.set()

        kwargs["on_event"] = on_event
        return await original_complete(*args, **kwargs)

    monkeypatch.setattr(ToolScheduler, "_execute", tracked_execute)
    monkeypatch.setattr(kernel_loop, "complete_stream", observe_stream)
    fixture = tmp_path / "prefetch.txt"
    fixture.write_text("speculative read result", encoding="utf-8")
    with FakeLLMServer([
        ToolCall("read_file", {"path": str(fixture)}), Text("read completed"),
    ]) as fake:
        home = tmp_path / "engine-success"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        manager = _ProviderKeyManager(fake.base_url, current="fake-model")
        manager._models = [{"id": "fake-model", "provider": "atlas-fixture",
                            "atlas_provider": "atlas-fixture",
                            "litellm_model": "openai/fake-model", "native_model": "fake-model",
                            "max_output_tokens": 256}]
        manager._find_model = lambda _model: manager._models[0]
        mcp = MagicMock()
        mcp.get_tools_for_llm.return_value = []
        mcp.list_tools.return_value = []
        mcp.tool_count = 0
        local = LocalExecutionRuntime()
        agent = AgentOrchestrator(manager, MagicMock(), mcp_client=mcp, local_execution=local)
        context = AgentRunContext(cancel_event=asyncio.Event(), run_id="s6-prefetch",
                                  conversation_id="s6-prefetch", workspace=str(tmp_path),
                                  permission_mode="full_access")
        runtime = AtlasRuntime(data_dir=tmp_path, model_manager=manager)
        monkeypatch.setattr(runtime, "_ensure_atlas_mcp_registered", lambda: [])
        try:
            events = [event async for event in runtime.run_turn(
                message="read the fixture", conversation_id="s6-prefetch", workspace=str(tmp_path),
                history=[], atlas_agent=agent, atlas_context=context, enabled_toolsets=["file"],
            )]
        finally:
            await runtime.aclose()
            await local.shutdown()

    assert prefetched_while_streaming.is_set()
    assert execution_count == 1, "the read must not dispatch a second time after prefetch"
    tool_results = [event for event in events if event.get("type") == "tool_result"]
    assert len(tool_results) == 1
    assert "speculative read result" in str(tool_results[0].get("content") or "")
    final_event = next(event for event in events if event.get("type") == "atlas.result")
    assert final_event["result"]["final_response"] == "read completed"

    # A second streamed read is held in its speculative executor, then the
    # consumer is cancelled. The kernel must cancel and drain that task.
    started, cancelled = asyncio.Event(), asyncio.Event()
    execution_count = 0

    async def blocked_execute(self, call):
        nonlocal execution_count
        execution_count += 1
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(ToolScheduler, "_execute", blocked_execute)
    prefetched_while_streaming.clear()
    with FakeLLMServer([
        ToolCall("read_file", {"path": str(fixture)}),
        StallMidStream(text="", after_chars=0, seconds=30),
    ]) as fake:
        home = tmp_path / "engine-cancel"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        manager = _ProviderKeyManager(fake.base_url, current="fake-model")
        manager._models = [{"id": "fake-model", "provider": "atlas-fixture",
                            "atlas_provider": "atlas-fixture",
                            "litellm_model": "openai/fake-model", "native_model": "fake-model",
                            "max_output_tokens": 256}]
        manager._find_model = lambda _model: manager._models[0]
        mcp = MagicMock()
        mcp.get_tools_for_llm.return_value = []
        mcp.list_tools.return_value = []
        mcp.tool_count = 0
        local = LocalExecutionRuntime()
        agent = AgentOrchestrator(manager, MagicMock(), mcp_client=mcp, local_execution=local)
        context = AgentRunContext(cancel_event=asyncio.Event(), run_id="s6-prefetch-cancel",
                                  conversation_id="s6-prefetch-cancel", workspace=str(tmp_path),
                                  permission_mode="full_access")
        runtime = AtlasRuntime(data_dir=tmp_path, model_manager=manager)
        monkeypatch.setattr(runtime, "_ensure_atlas_mcp_registered", lambda: [])

        async def consume() -> None:
            async for _event in runtime.run_turn(
                message="read, then cancel", conversation_id="s6-prefetch-cancel",
                workspace=str(tmp_path), history=[], atlas_agent=agent, atlas_context=context,
                enabled_toolsets=["file"],
            ):
                pass

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
            assert cancelled.is_set()
            assert execution_count == 1
        finally:
            if not consumer.done():
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)
            await runtime.aclose()
            await local.shutdown()
