from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.lifecycle import downstream_node_ids, node_cache_fingerprint
from atlas.workflow.scheduler import _run_node, run_workflow
from atlas.workflow.types import NodeResult, WorkflowEdge, WorkflowGraph, WorkflowNode
from atlas.api.automation_router import _materialize_relative_delay

pytestmark = pytest.mark.unit


def test_automation_relative_delay_uses_server_time_and_date_trigger():
    before = datetime.now(UTC)
    result = _materialize_relative_delay({"kind": "date", "at": "", "after_minutes": 2})
    scheduled = datetime.fromisoformat(result["at"])
    assert scheduled.tzinfo is not None
    assert 1.9 <= (scheduled - before).total_seconds() / 60 <= 2.1
    assert "after_minutes" not in result


def test_workflow_cache_is_scoped_by_workspace_and_node_content(tmp_path):
    journal = WorkflowJournal(tmp_path / "workflow.db")
    first = WorkflowGraph(
        "goal", [WorkflowNode("a", "inspect"), WorkflowNode("b", "summarize", depends_on=["a"])],
        str(tmp_path), workflow_id="one",
    )
    node = first.nodes[0]
    key = node_cache_fingerprint(first, node)
    journal.cache_node(first.workspace, key, "observed", {"cacheable": True})
    assert journal.cached_node(first.workspace, key)["output"] == "observed"
    assert journal.cached_node(str(tmp_path / "other"), key) is None

    changed = WorkflowGraph("goal", [WorkflowNode("a", "inspect changed")], str(tmp_path))
    assert node_cache_fingerprint(changed, changed.nodes[0]) != key
    assert downstream_node_ids(first, "a") == {"b"}


def test_workflow_cache_rejects_side_effecting_or_unmarked_nodes(tmp_path):
    journal = WorkflowJournal(tmp_path / "workflow.db")
    journal.cache_node("ws", "unmarked", "x", {})
    journal.cache_node("ws", "write", "x", {"cacheable": True, "workspace_write": True})
    assert journal.cached_node("ws", "unmarked") is None
    assert journal.cached_node("ws", "write") is None


def test_workspace_write_invalidates_cached_descendants(tmp_path):
    journal = WorkflowJournal(tmp_path / "workflow.db")
    graph = WorkflowGraph(
        "g", [WorkflowNode("write", "update files"),
              WorkflowNode("review", "inspect changes", depends_on=["write"])],
        str(tmp_path), workflow_id="run",
    )
    downstream = graph.nodes[1]
    key = node_cache_fingerprint(graph, downstream)
    journal.cache_node(graph.workspace, key, "old", {"cacheable": True})
    journal.invalidate_node_cache(graph.workspace, {key})
    assert journal.cached_node(graph.workspace, key) is None


def test_model_governor_caps_parallel_requests_across_workflow_runs(tmp_path):
    class Runner:
        active = 0
        peak = 0

        async def run(self, **kwargs):
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return NodeResult("ok")

    async def scenario():
        runner = Runner()
        graphs = [
            WorkflowGraph("g", [WorkflowNode(str(i), "task", model="same-model")], str(tmp_path), workflow_id=f"run-{i}")
            for i in range(5)
        ]
        await asyncio.gather(*(
            _run_node(graph, graph.nodes[0], runner)
            for graph in graphs
        ))
        return runner.peak

    assert asyncio.run(scenario()) <= 4


def test_workflow_graph_cache_invalidation_reaches_transitive_successors(tmp_path):
    graph = WorkflowGraph(
        "g",
        [WorkflowNode("a", "write"), WorkflowNode("b", "review", depends_on=["a"]),
         WorkflowNode("c", "publish", depends_on=["b"])],
        str(tmp_path), workflow_id="run",
        edges=[WorkflowEdge("a", "b"), WorkflowEdge("b", "c")],
    )
    assert downstream_node_ids(graph, "a") == {"b", "c"}


def test_run_workflow_reuses_only_cacheable_observation_nodes(tmp_path):
    class Runner:
        calls = 0

        async def run(self, **kwargs):
            self.calls += 1
            return NodeResult("observed", metadata={"cacheable": True})

    async def scenario():
        runner = Runner()
        journal = WorkflowJournal(tmp_path / "workflow.db")
        for workflow_id in ("first", "second"):
            graph = WorkflowGraph(
                "inspect", [WorkflowNode("observe", "read status")],
                str(tmp_path), workflow_id=workflow_id,
            )
            await run_workflow(graph, runner, max_parallel=2, on_event=lambda event: None, journal=journal)
        return runner.calls

    assert asyncio.run(scenario()) == 1
