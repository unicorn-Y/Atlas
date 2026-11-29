"""Saved .dwf.ts workflows, amend, confirmation and /dwf coverage."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from atlas.workflow import saved as saved_module
from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.preview import build_workflow_preview
from atlas.workflow.saved import (
    SavedWorkflowError,
    list_saved_workflows,
    load_saved_workflow,
    save_saved_workflow,
    validate_saved_arguments,
)
from atlas.workflow.types import WorkflowGraph, WorkflowNode, WorkflowPhase

TS_SCRIPT = "const reviewer = agent(\"Reviewer\");\nreturn await reviewer.ask<string>(\"check\");\n"


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def test_saved_workflow_roundtrip_and_scope_hiding(workspace, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(saved_module, "default_global_workflows_root", lambda: tmp_path / "global")
    project = save_saved_workflow(
        workspace, name="release-check", description="Release audit", script=TS_SCRIPT,
        scope="project", when_to_use="before shipping",
        args={"target": {"type": "string", "required": True}, "skip": {"type": "boolean", "default": False}},
    )
    assert project["path"].endswith("release-check.dwf.ts")
    assert project["overwritten"] is False
    body = open(project["path"], encoding="utf-8").read()
    assert body.startswith("/* zcode-workflow")
    assert "description: Release audit" in body
    assert "const reviewer" in body

    global_copy = save_saved_workflow(
        workspace, name="release-check", description="Global copy", script=TS_SCRIPT,
        scope="global",
    )
    assert global_copy["shadowing"] == "hidden_by_project"
    listing = list_saved_workflows(workspace)
    assert [row["scope"] for row in listing["workflows"]] == ["project"]
    assert listing["workflows"][0]["description"] == "Release audit"
    directed = list_saved_workflows(workspace, scope="global")
    assert directed["workflows"][0]["scope"] == "global"

    loaded = load_saved_workflow(workspace, "release-check", args={"target": "core"})
    assert loaded["args"] == {"target": "core", "skip": False}
    assert loaded["script"] == TS_SCRIPT
    with pytest.raises(SavedWorkflowError) as excinfo:
        load_saved_workflow(workspace, "release-check", args={})
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(SavedWorkflowError) as excinfo:
        load_saved_workflow(workspace, "release-check", args={"target": "core", "extra": 1})
    assert "unknown argument" in str(excinfo.value)


def test_saved_workflow_rejects_traversal_and_unknown_metadata(workspace, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(saved_module, "default_global_workflows_root", lambda: tmp_path / "global")
    with pytest.raises(SavedWorkflowError):
        save_saved_workflow(workspace, name="../escape", description="x", script=TS_SCRIPT, scope="project")
    with pytest.raises(SavedWorkflowError) as excinfo:
        validate_saved_arguments({"x": {"type": "number"}}, {"x": float("inf")})
    assert "must be of type number" in str(excinfo.value)


def test_preview_exposes_phase_timeline_and_script() -> None:
    dsl = 'phase("Inspect")\na = agent("look")\nphase("Build")\nb = agent("write")\n'
    preview = build_workflow_preview(name="Audit", source=dsl, language="dsl")
    assert preview["name"] == "Audit"
    assert preview["phaseCount"] == 2
    assert [phase["title"] for phase in preview["phases"]] == ["Inspect", "Build"]
    assert preview["phases"][0]["nodes"] == ["agent-1"]
    assert preview["script"] == dsl
    assert preview["valid"] is True

    ts = build_workflow_preview(name="TS", source=TS_SCRIPT, language="typescript")
    assert ts["phases"] == []
    assert ts["steps"][0]["title"] == "Reviewer"
    assert ts["asks"] == 1


@pytest.mark.asyncio
async def test_create_workflow_confirmation_refines_with_feedback(workspace) -> None:
    from atlas.engine.kernel import workflow_tool

    calls: list[dict] = []

    async def approval(event_id: str, tool: str, args: dict):
        calls.append({"event_id": event_id, "tool": tool, "args": args})
        return {"outcome": "rejected", "reason": "make the second phase read-only"}

    runtime = SimpleNamespace(
        workspace=str(workspace), tool_allow=None, tool_deny=(), mode="act",
        read_only=False, permission_mode="full_access", approval_callback=approval,
        model="test-model",
    )
    result = await workflow_tool.execute_create_workflow_tool(
        None, runtime, {"name": "Audit", "script": 'phase("Inspect")\na = agent("x")\n'},
    )
    assert result["is_error"] is True
    assert result["status"] == "rejected"
    assert "make the second phase read-only" in result["content"]
    assert calls[0]["tool"] == "CreateWorkflow"
    assert calls[0]["args"]["_approval_force"] is True
    assert calls[0]["args"]["workflow_preview"]["phaseCount"] == 1


@pytest.mark.asyncio
async def test_amend_workflow_stops_predecessor_and_links_new_run(workspace, tmp_path, monkeypatch) -> None:
    from atlas.engine.kernel import workflow_tool

    journal = WorkflowJournal(tmp_path / "workflow.db")
    predecessor = WorkflowGraph(
        goal="audit", workspace=str(workspace), workflow_id="run-old", kind="typescript",
        phases=[WorkflowPhase(title="Inspect")],
        nodes=[WorkflowNode("agent-1", "check", status="running")],
        args={"script": TS_SCRIPT, "scriptLanguage": "typescript"},
    )
    journal.ensure_graph(predecessor, resume=False)
    journal.record_event(predecessor, {"type": "workflow_started"}, status="running")
    monkeypatch.setattr(workflow_tool, "WorkflowJournal", lambda: journal)
    captured: dict = {}

    async def fake_execute(**kwargs):
        captured.update(kwargs)
        return {"content": "ok", "outcome": "completed", "status": "backgrounded"}

    monkeypatch.setattr(workflow_tool, "_execute_typescript_workflow", fake_execute)
    runtime = SimpleNamespace(
        workspace=str(workspace), tool_allow=None, tool_deny=(), mode="act",
        read_only=False, permission_mode="full_access",
        conversation_id="conv-1", cancel_event=None, pause_event=None,
        exec_manager=None, workflow_confirmation_bypass=True,
    )
    result = await workflow_tool.execute_amend_workflow_tool(
        None, runtime, {"run_id": "run-old", "name": "audit v2"},
    )
    assert result["outcome"] == "completed"
    assert captured["source"] == TS_SCRIPT
    assert captured["goal"] == "audit v2"
    assert captured["extra_args"]["_predecessor"]["run_id"] == "run-old"
    assert captured["extra_args"]["_predecessor"]["script_inherited"] is True
    assert journal.cancel_requested("run-old") is True


@pytest.mark.asyncio
async def test_transcript_route_reads_child_session(workspace, tmp_path, monkeypatch) -> None:
    import atlas.engine.state.atlas_state as state_module
    import atlas.api.workflow_router as router

    journal = WorkflowJournal(tmp_path / "workflow.db")
    graph = WorkflowGraph(
        goal="audit", workspace=str(workspace), workflow_id="run-1", kind="typescript",
        nodes=[WorkflowNode("agent-1", "check", status="completed",
                            metadata={"session_id": "child-1"})],
    )
    journal.ensure_graph(graph)
    journal.record_event(
        graph, {"type": "node_completed"},
        node_commit={"node_id": "agent-1", "output": "all good", "metadata": {}},
    )
    monkeypatch.setattr(router, "WorkflowJournal", lambda: journal)

    class FakeSessionDB:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def get_messages(self, session_id, **_kwargs):
            assert session_id == "child-1"
            return [
                {"role": "user", "content": "Check things\n---\nStandard for this result:\nbe honest"},
                {"role": "assistant", "content": "all good"},
            ]

    monkeypatch.setattr(state_module, "SessionDB", FakeSessionDB)
    body = await router.get_run_transcript("run-1", node_id="agent-1")
    assert body["available"] is True
    assert body["session_id"] == "child-1"
    assert [message["role"] for message in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["epilogue_start"] is not None
    assert body["output"] == "all good"


@pytest.mark.asyncio
async def test_tui_dwf_lists_cancels_and_resumes(workspace) -> None:
    from atlas.tui.slash import SlashContext, handle_dwf
    from atlas.tui.state import TuiSessionState

    class Writer:
        def __init__(self):
            self.lines: list[str] = []

        def line(self, text=""):
            self.lines.append(str(text))

        def dim(self, text):
            return str(text)

        def style(self, text, _name):
            return str(text)

    writer = Writer()
    cancelled: list[str] = []
    resumed: list[str] = []
    rows = [{
        "workflow_id": "run-1", "status": "paused", "updated_at": "2026-01-01T00:00:00Z",
        "created_at": "", "sequence": 1,
        "graph": {"goal": "Nightly audit", "args": {}},
    }]
    context = SlashContext(
        session=TuiSessionState(conversation_id="conv-1", workspace=workspace),
        writer=writer, request_exit=lambda _reason: None,
        workflow_run_lister=lambda _conversation, _limit: rows,
        workflow_cancel=lambda run_id: cancelled.append(run_id),
        workflow_resume=lambda run_id: resumed.append(run_id) or {"status": "completed"},
    )
    assert await handle_dwf(context, "") is True
    assert any("Nightly audit" in line for line in writer.lines)
    assert any("可恢复" in line for line in writer.lines)

    writer.lines.clear()
    assert await handle_dwf(context, "cancel run-1") is True
    assert cancelled == ["run-1"]
    assert "已请求取消" in writer.lines[0]

    writer.lines.clear()
    assert await handle_dwf(context, "resume run-1") is True
    assert resumed == ["run-1"]
    assert "已请求恢复" in writer.lines[0]


@pytest.mark.asyncio
async def test_saved_api_lists_and_deletes(workspace, tmp_path, monkeypatch) -> None:
    import atlas.api.workflow_router as router

    monkeypatch.setattr(saved_module, "default_global_workflows_root", lambda: tmp_path / "global")
    created = await router.create_saved({
        "workspace_path": str(workspace), "name": "nightly",
        "description": "Nightly audit", "scope": "project", "script": TS_SCRIPT,
    })
    assert created["workflow"]["name"] == "nightly"
    listing = await router.list_saved(str(workspace))
    assert listing["workflows"][0]["name"] == "nightly"
    loaded = await router.get_saved("nightly", str(workspace))
    assert loaded["workflow"]["script"] == TS_SCRIPT
    deleted = await router.remove_saved("nightly", str(workspace), scope="project")
    assert deleted["deleted"] is True
    with pytest.raises(router.HTTPException) as excinfo:
        await router.get_saved("nightly", str(workspace))
    assert excinfo.value.status_code == 404