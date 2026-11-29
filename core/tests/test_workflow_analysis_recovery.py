"""Four-graph analysis and pause/cancel recovery routes for dynamic workflows."""

from __future__ import annotations

import asyncio

import pytest

from atlas.workflow.analysis import analyze_workflow_graph
from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.types import WorkflowEdge, WorkflowGraph, WorkflowNode, WorkflowPhase


def _graph(tmp_path) -> WorkflowGraph:
    return WorkflowGraph(
        goal="ship it",
        workspace=str(tmp_path),
        workflow_id="dwf-run-1",
        kind="dag",
        phases=[WorkflowPhase(title="inspect"), WorkflowPhase(title="build")],
        nodes=[
            WorkflowNode("inspect", "read", title="Inspect", phase="inspect", status="completed"),
            WorkflowNode("build", "write", title="Build", phase="build", depends_on=["inspect"], status="active"),
            WorkflowNode("child", "sub", title="Child", phase="build",
                         metadata={"parent_node_id": "build", "subtask_id": "sub-1"}),
        ],
        edges=[WorkflowEdge("inspect", "build")],
    )


def test_analysis_projects_sites_causality_control_flow_and_handoffs(tmp_path) -> None:
    analysis = analyze_workflow_graph(_graph(tmp_path))
    graph = analysis["graph"]
    assert {site["node_id"] for site in graph["sites"]["sites"]} == {"inspect", "build", "child"}
    assert graph["sites"]["phases"][0]["sites"] == ["inspect"]
    assert graph["causality"]["edges"][0] == {
        "id": "cause:inspect->build", "from": "inspect", "to": "build",
        "kind": "dependency", "cross_phase": True,
    }
    assert graph["controlFlow"]["terminal_nodes"] == ["build", "child"]
    assert graph["controlFlow"]["phases"][1]["nodes"] == ["build", "child"]
    assert graph["handOff"]["edges"] == [{
        "id": "handoff:build->child", "from": "build", "to": "child",
        "kind": "subagent", "subtask_id": "sub-1",
    }]
    assert analysis["siteIndex"]["site:child"] == "child"


@pytest.mark.asyncio
async def test_pause_and_cancel_routes_record_intent(tmp_path, monkeypatch) -> None:
    import atlas.api.workflow_router as router

    journal = WorkflowJournal(tmp_path / "workflow.sqlite3")
    graph = _graph(tmp_path)
    journal.ensure_graph(graph)
    journal.record_event(graph, {"type": "workflow_started"}, status="running")
    monkeypatch.setattr(router, "WorkflowJournal", lambda: journal)

    paused = await router.request_run_pause("dwf-run-1")
    assert paused["pause_requested"] is True
    assert journal.pause_requested("dwf-run-1") is True

    cancelled = await router.request_run_cancel("dwf-run-1")
    assert cancelled["cancel_requested"] is True
    assert journal.cancel_requested("dwf-run-1") is True

    analysis = await router.get_run_analysis("dwf-run-1")
    assert analysis["workflow_id"] == "dwf-run-1"
    assert set(analysis["graph"]) == {"sites", "causality", "controlFlow", "handOff"}


@pytest.mark.asyncio
async def test_terminal_runs_reject_pause_and_cancel(tmp_path, monkeypatch) -> None:
    import atlas.api.workflow_router as router

    journal = WorkflowJournal(tmp_path / "workflow.sqlite3")
    graph = _graph(tmp_path)
    journal.ensure_graph(graph)
    journal.record_event(graph, {"type": "workflow_completed"}, status="completed")
    monkeypatch.setattr(router, "WorkflowJournal", lambda: journal)

    for call in (router.request_run_pause, router.request_run_cancel):
        with pytest.raises(router.HTTPException) as excinfo:
            await call("dwf-run-1")
        assert excinfo.value.status_code == 409