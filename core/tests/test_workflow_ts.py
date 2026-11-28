# SPDX-License-Identifier: Apache-2.0
"""TypeScript dynamic workflows: facade, compiler analysis, runtime and resume.

The tests that need the real compiler are skipped when this machine has no
usable Node + TypeScript compiler API; everything else (facade text, detection,
lowering, schema validation) is plain Python. The tool-level tests use a fake
subagent runner but the real compiler, real emitted JavaScript and the real
controlled Node runtime, so the journal/resume behaviour is exercised end to end.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.engine.kernel import workflow_tool
from atlas.workflow import WorkflowJournal, ts_compiler, ts_facade
from atlas.workflow.types import NodeResult

pytestmark = pytest.mark.unit

_TOOLCHAIN = ts_facade.find_toolchain()
_TS_READY = ts_facade.supports_compiler_api(_TOOLCHAIN)
requires_typescript = pytest.mark.skipif(
    not _TS_READY,
    reason="Node with the TypeScript compiler API is unavailable",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Config:
    @staticmethod
    def get(_key: str, default: Any = None) -> Any:  # noqa: ANN401 - test double
        return default


def _runtime(tmp_path) -> SimpleNamespace:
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


def _agent() -> SimpleNamespace:
    return SimpleNamespace(
        _model_mgr=SimpleNamespace(current_model="test-model"),
        _run_atlas_subtask=None,
    )


def _patch_journal(monkeypatch, tmp_path) -> WorkflowJournal:
    journal = WorkflowJournal(tmp_path / "workflow.db")
    monkeypatch.setattr(workflow_tool, "WorkflowJournal", lambda: journal)
    monkeypatch.setattr("atlas.config.get_config", lambda: _Config())
    return journal


def _patch_runner(monkeypatch, runner_cls) -> None:
    monkeypatch.setattr(workflow_tool, "KernelWorkflowSubagentRunner", runner_cls)


async def _run_snippet(source: str, handler, **kwargs) -> tuple[Any, ts_facade.TsRunResult]:
    """Typecheck, analyze, lower, emit and run one script against a handler."""
    analysis = await asyncio.to_thread(ts_compiler.analyze_typescript, source)
    assert analysis.ok, analysis.rendered()
    lowered = ts_facade.lower_source(source, analysis.sites)
    project = ts_facade.TsProject(lowered)
    try:
        compiled = await project.emit(lowered)
        assert compiled.ok, compiled.error
        result = await ts_facade.run_ts_script(
            project, schemas=analysis.schemas, handler=handler, **kwargs
        )
        return analysis, result
    finally:
        project.cleanup()


# ---------------------------------------------------------------------------
# Facade and detection (no compiler required)
# ---------------------------------------------------------------------------


def test_facade_declares_the_minimal_model_surface():
    facade = ts_facade.FACADE_DTS
    assert "declare function agent(" in facade
    assert "ask<T = string>(prompt: string): Promise<T>" in facade
    for member in ("glob", "read", "write"):
        assert member in facade
    assert "declare const files" in facade
    assert "declare const git" in facade
    assert "declare const world" in facade
    assert "run(" in facade
    assert "declare function report(" in facade
    assert "declare const artifact" in facade
    assert "declare function phase(" in facade
    assert "declare function log(" in facade
    # The lowering hook is declared too, so the lowered source still typechecks.
    assert "declare function __atlas_site(" in facade


def test_script_language_detection_keeps_dsl_as_default():
    assert workflow_tool._resolve_script_language(None, "", 'a = agent("x")') == "dsl"
    assert (
        workflow_tool._resolve_script_language(
            None, "", 'a = parallel([agent("x"), agent("y")])'
        )
        == "dsl"
    )
    assert workflow_tool._resolve_script_language(None, "flow.ts", "") == "typescript"
    assert (
        workflow_tool._resolve_script_language(None, "", 'const a = agent("x");')
        == "typescript"
    )
    assert (
        workflow_tool._resolve_script_language(None, "", "interface V { x: string }")
        == "typescript"
    )
    assert (
        workflow_tool._resolve_script_language(None, "", 'a = agent("x")\nlog("done")')
        == "dsl"
    )


def test_lowering_wraps_sites_without_breaking_nesting():
    source = 'phase(log("hi"));\nconst a = agent("A");'
    inner_start = source.index("log(")
    inner_end = source.index(")", inner_start) + 1
    outer_start = source.index("phase(")
    outer_end = source.splitlines()[0].rindex(")") + 1
    agent_start = source.index("agent(")
    agent_end = source.index(")", agent_start) + 1
    sites = [
        {"id": "phase-site", "start": outer_start, "end": outer_end},
        {"id": "log-site", "start": inner_start, "end": inner_end},
        {"id": "agent-site", "start": agent_start, "end": agent_end},
    ]
    lowered = ts_facade.lower_source(source, sites)
    assert '(__atlas_site("phase-site"), phase((__atlas_site("log-site"), log("hi"))))' in lowered
    assert '(__atlas_site("agent-site"), agent("A"))' in lowered


def test_schema_validation_reports_exact_violations():
    schema = {
        "type": "object",
        "properties": {
            "pass": {"type": "boolean"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["pass", "tags"],
        "additionalProperties": False,
    }
    with pytest.raises(ts_facade.TsHostError) as wrong_type:
        ts_facade.validate_ask_result(schema, '{"pass": "yes", "tags": []}')
    assert wrong_type.value.code == "schema_validation_failed"
    assert "pass" in str(wrong_type.value)
    with pytest.raises(ts_facade.TsHostError) as extra:
        ts_facade.validate_ask_result(schema, '{"pass": true, "tags": [], "extra": 1}')
    assert extra.value.code == "schema_validation_failed"
    with pytest.raises(ts_facade.TsHostError) as invalid:
        ts_facade.validate_ask_result(schema, "not json")
    assert invalid.value.code == "invalid_json"
    # Markdown fences are tolerated: models produce them despite instructions.
    assert ts_facade.validate_ask_result(
        schema, '```json\n{"pass": true, "tags": []}\n```'
    ) == {"pass": True, "tags": []}


# ---------------------------------------------------------------------------
# Compiler: typecheck, sites, schemas, fail-closed types
# ---------------------------------------------------------------------------


@requires_typescript
def test_valid_typescript_typechecks_and_extracts_sites():
    source = """
interface Verdict { pass: boolean; reason: string; score?: number; tags: string[] }
const reviewer = agent("Reviewer", { system: "You review code." });
phase("Review");
const verdict = await reviewer.ask<Verdict>("Review app.ts");
const names = await files.glob("*.ts");
log("looked at " + names.length);
return { verdict, count: names.length };
"""
    check = asyncio.run(ts_facade.typecheck_source(source))
    assert check.ok, [item.render() for item in check.diagnostics]

    analysis = ts_compiler.analyze_typescript(source)
    assert analysis.ok, analysis.rendered()
    kinds = [site["kind"] for site in analysis.sites]
    assert kinds == ["actor", "phase", "ask", "world-read", "log"]
    assert analysis.phases == ["Review"]
    ask = next(site for site in analysis.sites if site["kind"] == "ask")
    assert ask["prompt"] == "Review app.ts"
    assert ask["typeText"] == "Verdict"
    assert str(ask["id"]).startswith("workflow.ts:")
    schema = analysis.schemas[str(ask["id"])]
    assert schema["type"] == "object"
    assert schema["properties"]["pass"] == {"type": "boolean"}
    assert schema["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}
    assert set(schema["required"]) == {"pass", "reason", "tags"}
    assert "score" in schema["properties"] and "score" not in schema["required"]
    # Literal-site ids come from file + byte offset, not a counter alone.
    assert ask["id"] == f"workflow.ts:{analysis.sites[2]['start']}"


@requires_typescript
def test_type_error_maps_back_to_the_authored_line():
    check = asyncio.run(
        ts_facade.typecheck_source('const value: number = "not a number";\nreturn value;')
    )
    assert check.ok is False
    assert check.diagnostics
    diagnostic = check.diagnostics[0]
    assert diagnostic.line == 1
    assert diagnostic.column >= 7
    assert diagnostic.severity == "error"
    assert diagnostic.render().startswith("L1:C")

    analysis = ts_compiler.analyze_typescript(
        'const value: number = "not a number";\nreturn value;'
    )
    assert analysis.ok is False
    assert analysis.diagnostics
    assert analysis.diagnostics[0]["line"] == 1


@requires_typescript
def test_complex_ask_types_fail_closed_as_unsupported_type():
    for result_type in ("Date", "any", "unknown", "{ fn: (x: string) => number }"):
        source = f'const a = agent("A");\nawait a.ask<{result_type}>("go");\nreturn 1;'
        analysis = ts_compiler.analyze_typescript(source)
        assert analysis.ok is False, result_type
        codes = [error.get("code") for error in analysis.errors]
        assert "unsupported_type" in codes, (result_type, analysis.errors)
        assert analysis.schemas == {}
        ask = next(site for site in analysis.sites if site["kind"] == "ask")
        assert ask.get("schema") is None


@requires_typescript
def test_illegal_require_and_import_are_rejected_by_name():
    require_analysis = ts_compiler.analyze_typescript(
        'const fs = require("fs");\nreturn 1;'
    )
    assert require_analysis.ok is False
    assert any(
        error.get("code") == "illegal_capability"
        and "require" in str(error.get("message"))
        for error in require_analysis.errors
    )

    import_analysis = ts_compiler.analyze_typescript('import { x } from "./x";\nreturn 1;')
    assert import_analysis.ok is False
    assert any(
        error.get("code") == "illegal_capability"
        and "imports" in str(error.get("message"))
        for error in import_analysis.errors
    )


@requires_typescript
def test_site_ids_are_stable_across_analyses():
    source = """
interface V { ok: boolean }
const a = agent("A");
const v = await a.ask<V>("check");
return v;
"""
    first = ts_compiler.analyze_typescript(source)
    second = ts_compiler.analyze_typescript(source)
    assert first.ok and second.ok
    assert [site["id"] for site in first.sites] == [site["id"] for site in second.sites]
    assert [site["start"] for site in first.sites] == [site["start"] for site in second.sites]
    lowered = ts_facade.lower_source(source, first.sites)
    for site in first.sites:
        assert f'__atlas_site("{site["id"]}")' in lowered


# ---------------------------------------------------------------------------
# Controlled runtime: timeout, output cap, schema validation
# ---------------------------------------------------------------------------


@requires_typescript
def test_runtime_timeout_is_named():
    source = "const started = Date.now();\nwhile (Date.now() - started < 10000) {}\nreturn 1;"
    analysis = asyncio.run(
        _run_timeout_probe(source)
    )
    assert analysis.status == "failed"
    assert analysis.error_code == "timeout"


async def _run_timeout_probe(source: str) -> ts_facade.TsRunResult:
    project = ts_facade.TsProject(source)
    try:
        check = await project.typecheck()
        assert check.ok, [item.render() for item in check.diagnostics]
        compiled = await project.emit(source)
        assert compiled.ok, compiled.error

        async def handler(_message):
            return None

        return await ts_facade.run_ts_script(
            project, schemas={}, handler=handler, timeout_s=0.4
        )
    finally:
        project.cleanup()


@requires_typescript
def test_runtime_output_cap_is_named():
    source = 'log("x".repeat(20000));\nreturn 1;'
    result = asyncio.run(
        _run_output_cap_probe(source)
    )
    assert result.status == "failed"
    assert result.error_code == "output_limit_exceeded"


async def _run_output_cap_probe(source: str) -> ts_facade.TsRunResult:
    project = ts_facade.TsProject(source)
    try:
        check = await project.typecheck()
        assert check.ok
        compiled = await project.emit(source)
        assert compiled.ok, compiled.error

        async def handler(message):
            return None

        return await ts_facade.run_ts_script(
            project,
            schemas={},
            handler=handler,
            timeout_s=10,
            max_line_bytes=4096,
        )
    finally:
        project.cleanup()


@requires_typescript
def test_runtime_enforces_the_ask_schema():
    source = """
const a = agent("A");
const v = await a.ask<{ pass: boolean }>("check");
return v;
"""
    schema = {
        "type": "object",
        "properties": {"pass": {"type": "boolean"}},
        "required": ["pass"],
        "additionalProperties": False,
    }

    async def invalid(message):
        # Same validator the workflow driver uses for a typed ask.
        return ts_facade.validate_ask_result(schema, '{"pass": "not a boolean"}')

    analysis, result = asyncio.run(_run_snippet(source, invalid, timeout_s=10))
    assert analysis.ok
    assert result.status == "failed"
    assert result.error_code == "schema_validation_failed"
    assert "does not match the ask schema" in str(result.error)

    async def valid(message):
        return ts_facade.validate_ask_result(schema, '{"pass": true}')

    _, accepted = asyncio.run(_run_snippet(source, valid, timeout_s=10))
    assert accepted.status == "completed"
    assert accepted.result == {"pass": True}


# ---------------------------------------------------------------------------
# Tool surface: CreateWorkflow TypeScript, EvalWorkflowSnippet, resume
# ---------------------------------------------------------------------------


@requires_typescript
def test_create_workflow_runs_typescript_and_journals_each_instance(monkeypatch, tmp_path):
    journal = _patch_journal(monkeypatch, tmp_path)
    calls: list[str] = []

    class FakeRunner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run(self, *, goal, context, workspace, model):
            calls.append(goal)
            return NodeResult(
                response=json.dumps({"pass": True, "reason": "fine"}),
                metadata={"session_id": "sub-1"},
            )

    _patch_runner(monkeypatch, FakeRunner)
    script = """
interface Verdict { pass: boolean; reason: string }
const reviewer = agent("Reviewer", { system: "You review code." });
phase("Review");
const verdict = await reviewer.ask<Verdict>("Review app.ts");
const names = await files.glob("*.txt");
return { verdict, count: names.length };
"""
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    result = asyncio.run(
        workflow_tool.execute_create_workflow_tool(
            _agent(),
            _runtime(tmp_path),
            {"name": "TS audit", "script": script},
        )
    )

    assert not result.get("is_error")
    assert result["status"] == "completed", result
    assert result["language"] == "typescript"
    assert result["result"] == {"verdict": {"pass": True, "reason": "fine"}, "count": 1}
    assert result["phases"] == ["Review"]
    assert calls == ["Review app.ts"]
    node_ids = [node["id"] for node in result["nodes"]]
    assert node_ids and all("@1" in node_id for node_id in node_ids)
    assert journal.status(result["workflow_id"]) == "completed"
    commits = journal.committed_node_ids(result["workflow_id"])
    assert len(commits) == 2  # one ask + one world read
    # The script is stored in the durable graph so resume is byte-identical.
    saved = journal.load_graph(result["workflow_id"])
    assert saved.kind == "typescript"
    assert saved.args["script"] == script.strip()
    assert saved.args["scriptLanguage"] == "typescript"


@requires_typescript
def test_typescript_resume_adopts_committed_asks(monkeypatch, tmp_path):
    journal = _patch_journal(monkeypatch, tmp_path)
    state = {"calls": [], "fail_on": 2}

    class FakeRunner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run(self, *, goal, context, workspace, model):
            state["calls"].append(goal)
            if state["fail_on"] is not None and len(state["calls"]) == state["fail_on"]:
                raise RuntimeError("model unavailable")
            if "first" in goal:
                return NodeResult(response=json.dumps({"value": "one"}))
            return NodeResult(response=json.dumps({"ok": True}))

    _patch_runner(monkeypatch, FakeRunner)
    script = """
interface First { value: string }
const a = agent("A");
const one = await a.ask<First>("first task");
const two = await a.ask<{ ok: boolean }>("second task");
return { one, two };
"""
    first = asyncio.run(
        workflow_tool.execute_create_workflow_tool(
            _agent(), _runtime(tmp_path), {"name": "resume", "script": script}
        )
    )
    assert first["status"] == "failed"
    assert len(state["calls"]) == 2
    workflow_id = first["workflow_id"]
    first_commits = journal.committed_node_ids(workflow_id)
    assert len(first_commits) == 1

    state["calls"].clear()
    state["fail_on"] = None
    resumed = asyncio.run(
        workflow_tool.execute_create_workflow_tool(
            _agent(), _runtime(tmp_path), {"resume_workflow_id": workflow_id}
        )
    )
    assert resumed["status"] == "completed", resumed
    assert resumed["result"] == {"one": {"value": "one"}, "two": {"ok": True}}
    # The first ask was adopted from the journal; only the second ran.
    assert state["calls"] == ["second task"]
    assert len(journal.committed_node_ids(workflow_id)) == 2


@requires_typescript
def test_create_workflow_detects_a_ts_script_path(monkeypatch, tmp_path):
    _patch_journal(monkeypatch, tmp_path)
    calls: list[str] = []

    class FakeRunner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run(self, *, goal, context, workspace, model):
            calls.append(goal)
            return NodeResult(response=json.dumps({"ok": True}))

    _patch_runner(monkeypatch, FakeRunner)
    (tmp_path / "flow.ts").write_text(
        'const a = agent("A");\nconst v = await a.ask<{ ok: boolean }>("check");\nreturn v;\n',
        encoding="utf-8",
    )
    result = asyncio.run(
        workflow_tool.execute_create_workflow_tool(
            _agent(), _runtime(tmp_path), {"name": "path run", "script_path": "flow.ts"}
        )
    )
    assert result["status"] == "completed", result
    assert result["language"] == "typescript"
    assert result["result"] == {"ok": True}
    assert calls == ["check"]


@requires_typescript
def test_create_workflow_rejects_unsupported_types_before_running(monkeypatch, tmp_path):
    _patch_journal(monkeypatch, tmp_path)
    calls: list[str] = []

    class FakeRunner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run(self, *, goal, context, workspace, model):
            calls.append(goal)
            return NodeResult(response="{}")

    _patch_runner(monkeypatch, FakeRunner)
    result = asyncio.run(
        workflow_tool.execute_create_workflow_tool(
            _agent(),
            _runtime(tmp_path),
            {
                "name": "bad type",
                "script": 'const a = agent("A");\nawait a.ask<Date>("now");\nreturn 1;',
            },
        )
    )
    assert result["is_error"] is True
    assert any(error.get("code") == "unsupported_type" for error in result["errors"])
    assert calls == []


@requires_typescript
def test_eval_workflow_snippet_typescript_never_executes(monkeypatch, tmp_path):
    forbidden: list[str] = []

    class ForbiddenJournal:
        def __init__(self, *_args, **_kwargs):
            forbidden.append("journal")
            raise AssertionError("EvalWorkflowSnippet must not open a journal")

    class ForbiddenRunner:
        def __init__(self, *_args, **_kwargs):
            forbidden.append("runner")
            raise AssertionError("EvalWorkflowSnippet must not create a runner")

    monkeypatch.setattr(workflow_tool, "WorkflowJournal", ForbiddenJournal)
    monkeypatch.setattr(workflow_tool, "KernelWorkflowSubagentRunner", ForbiddenRunner)

    snippet = tmp_path / "snippet.ts"
    snippet.write_text(
        'interface V { ok: boolean }\n'
        'const a = agent("A");\n'
        'const v = await a.ask<V>("check");\n'
        'return v;\n',
        encoding="utf-8",
    )
    result = asyncio.run(
        workflow_tool.execute_eval_workflow_snippet_tool(
            _agent(), _runtime(tmp_path), {"path": "snippet.ts"}
        )
    )
    assert result["ok"] is True, result
    assert result["language"] == "typescript"
    assert result["nodes"] == []
    assert result["edges"] == []
    assert result["sites"]
    assert result["schemas"]
    assert "Nothing was executed" in result["response"]
    assert forbidden == []

    bad = asyncio.run(
        workflow_tool.execute_eval_workflow_snippet_tool(
            None,
            _runtime(tmp_path),
            {"code": 'const a = agent("A");\nawait a.ask<Date>("now");'},
        )
    )
    assert bad["ok"] is False
    assert any(error.get("code") == "unsupported_type" for error in bad["errors"])


@requires_typescript
def test_eval_workflow_snippet_keeps_dsl_behaviour(monkeypatch, tmp_path):
    forbidden: list[str] = []

    class ForbiddenJournal:
        def __init__(self, *_args, **_kwargs):
            forbidden.append("journal")
            raise AssertionError("EvalWorkflowSnippet must not open a journal")

    monkeypatch.setattr(workflow_tool, "WorkflowJournal", ForbiddenJournal)
    result = asyncio.run(
        workflow_tool.execute_eval_workflow_snippet_tool(
            None,
            _runtime(tmp_path),
            {"code": 'a = agent("collect")\nb = after(a, agent("decide"))'},
        )
    )
    assert result["ok"] is True
    assert [node["goal"] for node in result["nodes"]] == ["collect", "decide"]
    assert result["edges"] == [
        {"from": result["nodes"][0]["id"], "to": result["nodes"][1]["id"]}
    ]

    invalid = asyncio.run(
        workflow_tool.execute_eval_workflow_snippet_tool(
            None, _runtime(tmp_path), {"code": "import os"}
        )
    )
    assert invalid["ok"] is False
    assert invalid["errors"][0]["code"] == "script_error"
    assert forbidden == []


@requires_typescript
def test_typescript_unavailable_returns_a_named_error(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise ts_facade.TsUnavailable("no Node on this machine")

    monkeypatch.setattr(workflow_tool.ts_compiler, "analyze_typescript", unavailable)
    result = asyncio.run(
        workflow_tool.execute_eval_workflow_snippet_tool(
            None, None, {"code": 'const a = agent("A");', "script_language": "typescript"}
        )
    )
    assert result["ok"] is False
    assert result["errors"][0]["code"] == "node_unavailable"
    assert "no Node" in result["response"]


def test_create_workflow_spec_advertises_typescript_and_keeps_dsl_compatibility():
    spec = workflow_tool.CREATE_WORKFLOW_TOOL_SPEC
    properties = spec["parameters"]["properties"]
    assert properties["script_language"]["enum"] == ["dsl", "typescript"]
    assert "script_path" in properties
    assert "typescript" in spec["description"].lower()
    assert "restricted script DSL" in spec["description"]
    assert "not TypeScript" in spec["description"]
    assert workflow_tool.normalize_create_workflow_arguments(
        {"name": "x", "script": 'a = agent("y")'}
    ) == {"script": 'a = agent("y")', "goal": "x"}


# ---------------------------------------------------------------------------
# A last guard: the runtime must not expose host capabilities
# ---------------------------------------------------------------------------


@requires_typescript
def test_runtime_context_exposes_only_the_facade():
    source = """
const probes = {
  process: typeof (globalThis as any).process,
  require: typeof (globalThis as any).require,
  fs: typeof (globalThis as any).fs,
  child: typeof (globalThis as any).child_process,
};
return probes;
"""

    async def handler(_message):
        return None

    _, result = asyncio.run(_run_snippet(source, handler, timeout_s=10))
    assert result.status == "completed", result.error
    assert result.result == {
        "process": "undefined",
        "require": "undefined",
        "fs": "undefined",
        "child": "undefined",
    }
