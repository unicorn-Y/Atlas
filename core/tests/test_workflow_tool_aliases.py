"""ZCode's model-facing workflow names, backed by Atlas's restricted DSL.

ZCode exposes ``CreateWorkflow`` and ``EvalWorkflowSnippet``. Atlas keeps its own
executor and its own script language: ``CreateWorkflow`` maps onto the existing
``workflow`` executor, and ``EvalWorkflowSnippet`` only parses the restricted DSL.
Neither alias may run nodes through the subagent runner by accident.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from atlas.engine.kernel import workflow_tool
from atlas.engine.kernel.workflow_tool import (
    CREATE_WORKFLOW_TOOL_SPEC,
    EVAL_WORKFLOW_SNIPPET_MAX_BYTES,
    EVAL_WORKFLOW_SNIPPET_TOOL_SPEC,
    WORKFLOW_TOOL_EXECUTORS,
    execute_create_workflow_tool,
    execute_eval_workflow_snippet_tool,
    normalize_create_workflow_arguments,
    workflow_alias_tool_schemas,
)
from atlas.workflow import WorkflowResult

pytestmark = pytest.mark.unit


def _runtime(tmp_path):
    return SimpleNamespace(
        tool_allow=None,
        tool_deny=(),
        read_only=False,
        mode="act",
        workspace=str(tmp_path),
        model="test-model",
        cancel_event=None,
        pause_event=None,
        exec_manager=None,
        conversation_id="",
    )


def _agent(calls: list[dict] | None = None):
    def run_subtask(*args, **kwargs):
        if calls is not None:
            calls.append({"args": args, "kwargs": kwargs})
        return None

    return SimpleNamespace(
        _model_mgr=SimpleNamespace(current_model="test-model"),
        _run_atlas_subtask=run_subtask,
    )


def test_create_workflow_spec_uses_zcode_names_and_states_the_dsl_is_not_typescript():
    assert CREATE_WORKFLOW_TOOL_SPEC["name"] == "CreateWorkflow"
    properties = CREATE_WORKFLOW_TOOL_SPEC["parameters"]["properties"]
    assert {"goal", "name", "script", "resume_workflow_id"} <= set(properties)
    description = CREATE_WORKFLOW_TOOL_SPEC["description"]
    assert "restricted script DSL" in description
    assert "not TypeScript" in description
    assert "agent(" in properties["script"]["description"]


def test_create_workflow_maps_zcode_name_to_goal_without_overriding_an_explicit_goal():
    mapped = normalize_create_workflow_arguments({
        "name": "Release audit",
        "script": 'a = agent("check")',
    })
    assert mapped == {"goal": "Release audit", "script": 'a = agent("check")'}

    explicit = normalize_create_workflow_arguments({
        "goal": "Full goal",
        "name": "Short label",
        "resume_workflow_id": "wf-1",
    })
    assert explicit == {"goal": "Full goal", "resume_workflow_id": "wf-1"}


@pytest.mark.asyncio
async def test_create_workflow_runs_through_the_existing_workflow_executor(
    tmp_path, monkeypatch,
):
    captured: dict = {}

    class Config:
        @staticmethod
        def get(_key, default=None):
            return default

    async def run_workflow(graph, runner, *, on_event=None, **_kwargs):
        captured["graph"] = graph
        captured["runner"] = runner
        return WorkflowResult(
            workflow_id=graph.workflow_id, status="completed", graph=graph,
        )

    async def no_group_completion(*_args, **_kwargs):
        return None

    monkeypatch.setattr("atlas.config.get_config", lambda: Config())
    monkeypatch.setattr(workflow_tool, "run_workflow", run_workflow)
    monkeypatch.setattr(workflow_tool, "_complete_workflow_group", no_group_completion)

    result = await execute_create_workflow_tool(
        _agent(),
        _runtime(tmp_path),
        {"name": "Release audit", "script": 'a = agent("check")'},
    )

    graph = captured["graph"]
    assert result["status"] == "completed"
    assert result["workflow_id"] == graph.workflow_id
    assert graph.goal == "Release audit"
    assert [node.goal for node in graph.nodes] == ["check"]
    assert result["nodes"][0]["goal"] == "check"


@pytest.mark.asyncio
async def test_create_workflow_inherits_the_workflow_deny_rule(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.tool_deny = ("workflow",)
    with pytest.raises(PermissionError):
        await execute_create_workflow_tool(
            _agent(), runtime, {"goal": "test", "script": 'a = agent("x")'},
        )


@pytest.mark.asyncio
async def test_eval_workflow_snippet_returns_the_graph_and_calls_no_agent(
    tmp_path, monkeypatch,
):
    calls: list[dict] = []
    forbidden: list[str] = []

    class ForbiddenJournal:
        def __init__(self, *_args, **_kwargs):
            forbidden.append("journal")
            raise AssertionError("EvalWorkflowSnippet must not open a journal")

    async def forbidden_run(*_args, **_kwargs):
        forbidden.append("run")
        raise AssertionError("EvalWorkflowSnippet must not run a workflow")

    monkeypatch.setattr(workflow_tool, "WorkflowJournal", ForbiddenJournal)
    monkeypatch.setattr(workflow_tool, "run_workflow", forbidden_run)

    result = await execute_eval_workflow_snippet_tool(
        _agent(calls),
        _runtime(tmp_path),
        {"code": 'a = agent("collect")\nb = after(a, agent("decide"))'},
    )

    assert result["ok"] is True
    assert result["errors"] == []
    assert [node["goal"] for node in result["nodes"]] == ["collect", "decide"]
    first, second = result["nodes"]
    assert result["edges"] == [{"from": first["id"], "to": second["id"]}]
    assert calls == []
    assert forbidden == []


@pytest.mark.asyncio
async def test_eval_workflow_snippet_reports_invalid_scripts_as_errors(tmp_path):
    calls: list[dict] = []
    result = await execute_eval_workflow_snippet_tool(
        _agent(calls), _runtime(tmp_path), {"code": "import os"},
    )

    assert result["ok"] is False
    assert result["nodes"] == []
    assert result["edges"] == []
    assert result["errors"][0]["code"] == "script_error"
    assert "unsupported statement" in result["errors"][0]["message"]
    assert calls == []

    syntax = await execute_eval_workflow_snippet_tool(
        None, None, {"code": "a = agent("},
    )
    assert syntax["ok"] is False
    assert syntax["errors"][0]["code"] == "script_error"
    assert syntax["errors"][0]["line"] == 1

    missing = await execute_eval_workflow_snippet_tool(None, None, {})
    assert missing["ok"] is False
    assert missing["errors"][0]["code"] == "source_missing"


@pytest.mark.asyncio
async def test_eval_workflow_snippet_enforces_size_and_timeout(tmp_path, monkeypatch):
    oversized = 'a = agent("' + "x" * EVAL_WORKFLOW_SNIPPET_MAX_BYTES + '")'
    too_large = await execute_eval_workflow_snippet_tool(
        None, _runtime(tmp_path), {"code": oversized},
    )
    assert too_large["ok"] is False
    assert too_large["errors"][0]["code"] == "source_too_large"

    def slow_parse(*_args, **_kwargs):
        time.sleep(0.25)
        raise AssertionError("the timeout must fire before parsing returns")

    monkeypatch.setattr(workflow_tool, "parse_script", slow_parse)
    timed_out = await execute_eval_workflow_snippet_tool(
        None,
        _runtime(tmp_path),
        {"code": 'a = agent("x")', "timeoutMs": 50},
    )
    assert timed_out["ok"] is False
    assert timed_out["errors"][0]["code"] == "timeout"


def test_alias_specs_are_exposed_for_registration():
    schemas = {
        item["function"]["name"]: item["function"]
        for item in workflow_alias_tool_schemas()
    }
    assert set(schemas) == {
        "CreateWorkflow", "AmendWorkflow", "SaveWorkflow",
        "ListSavedWorkflows", "EvalWorkflowSnippet",
    }
    assert schemas["EvalWorkflowSnippet"]["parameters"]["properties"]["timeoutMs"][
        "maximum"
    ] == workflow_tool.EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS
    assert EVAL_WORKFLOW_SNIPPET_TOOL_SPEC["name"] == "EvalWorkflowSnippet"
    assert WORKFLOW_TOOL_EXECUTORS["CreateWorkflow"] is execute_create_workflow_tool
    assert WORKFLOW_TOOL_EXECUTORS["AmendWorkflow"] is workflow_tool.execute_amend_workflow_tool
    assert WORKFLOW_TOOL_EXECUTORS["SaveWorkflow"] is workflow_tool.execute_save_workflow_tool
    assert (
        WORKFLOW_TOOL_EXECUTORS["EvalWorkflowSnippet"]
        is execute_eval_workflow_snippet_tool
    )