"""Saved DAG workflow templates and durable run inspection."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from atlas.agent import AgentRunContext
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import get_config
from atlas.task_artifacts import TomlRecordStore
from atlas.workflow.graph import graph_to_dict
from atlas.workflow.journal import WorkflowJournal
from atlas.workflow.saved import (
    SavedWorkflowError,
    delete_saved_workflow,
    list_saved_workflows,
    load_saved_workflow,
    save_saved_workflow,
)

router = APIRouter(prefix="/api/workflows")
log = logging.getLogger(__name__)
_RESUME_TASKS: dict[str, asyncio.Task[Any]] = {}

_BUILTIN_BLUEPRINTS: list[dict[str, Any]] = [
    {"id": "builtin-implementation", "name": "功能实现与交付", "goal": "实现目标并交付可验证结果", "builtin": True,
     "steps": [
         {"id": "inspect", "title": "检查现状与约束", "goal": "检查相关实现、任务要求和现有验证方式", "depends_on": [], "acceptance": ["明确受影响文件和已有行为"]},
         {"id": "implement", "title": "实现变更", "goal": "按要求实现功能并更新相关文档", "depends_on": ["inspect"], "acceptance": ["功能可通过产品入口使用"]},
         {"id": "verify", "title": "验证与交付", "goal": "运行针对性验证并汇总变更与结果", "depends_on": ["implement"], "acceptance": ["验证通过且结果可复查"]},
     ]},
    {"id": "builtin-investigation", "name": "问题调查与修复", "goal": "复现问题、修复根因并验证", "builtin": True,
     "steps": [
         {"id": "reproduce", "title": "复现并收集证据", "goal": "使用可重复的场景复现问题并记录错误", "depends_on": [], "acceptance": ["得到稳定复现步骤和根因线索"]},
         {"id": "fix", "title": "修复根因", "goal": "针对根因实现最小完整修复", "depends_on": ["reproduce"], "acceptance": ["原问题场景不再失败"]},
         {"id": "regression", "title": "回归验证", "goal": "运行针对性回归并检查相关路径", "depends_on": ["fix"], "acceptance": ["回归验证通过"]},
     ]},
]


def _templates() -> TomlRecordStore:
    return TomlRecordStore(get_config().db_path.parent, "workflow-templates")


@router.get("/templates")
async def list_templates() -> dict[str, Any]:
    saved = [_upgrade_blueprint(item) for item in _templates().list()]
    return {"templates": [*_BUILTIN_BLUEPRINTS, *saved]}


@router.post("/templates", status_code=201)
async def create_template(body: dict[str, Any]) -> dict[str, Any]:
    try:
        # Preserve the original name/goal-only API contract for older clients.
        # New callers can provide the full DAG; legacy callers get an editable
        # single-step blueprint just like templates persisted before this schema.
        return {"template": _templates().put(_validate_blueprint(_upgrade_blueprint(body)))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/templates/{template_id}")
async def update_template(template_id: str, body: dict[str, Any]) -> dict[str, Any]:
    store = _templates()
    old = store.get(template_id)
    if old is None:
        raise HTTPException(status_code=404, detail="Workflow template not found")
    try:
        return {"template": store.put(_validate_blueprint({**_upgrade_blueprint(old), **body, "id": template_id}))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/templates/{template_id}")
async def delete_template(template_id: str) -> dict[str, bool]:
    if template_id.startswith("builtin-"):
        raise HTTPException(status_code=422, detail="Built-in blueprints cannot be deleted")
    if not _templates().delete(template_id):
        raise HTTPException(status_code=404, detail="Workflow template not found")
    return {"deleted": True}


def _upgrade_blueprint(value: dict[str, Any]) -> dict[str, Any]:
    """Give legacy name/goal templates a valid editable single-step blueprint."""
    if isinstance(value.get("steps"), list) and value["steps"]:
        return {**value, "builtin": bool(value.get("builtin", False))}
    return {**value, "steps": [{"id": "task", "title": value.get("name", "执行目标"),
                                 "goal": value.get("goal", ""), "depends_on": [], "acceptance": ["完成目标并汇报结果"]}],
            "builtin": bool(value.get("builtin", False))}


def _validate_blueprint(value: dict[str, Any]) -> dict[str, Any]:
    name, goal = str(value.get("name") or "").strip(), str(value.get("goal") or "").strip()
    steps = value.get("steps")
    if not name or not goal or not isinstance(steps, list) or not 1 <= len(steps) <= 30:
        raise ValueError("blueprint requires a name, goal, and 1 to 30 steps")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in steps:
        if not isinstance(raw, dict):
            raise ValueError("each blueprint step must be an object")
        step_id = str(raw.get("id") or "").strip()
        title, task = str(raw.get("title") or "").strip(), str(raw.get("goal") or "").strip()
        depends = raw.get("depends_on", [])
        acceptance = raw.get("acceptance", [])
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", step_id) or step_id in seen or not title or not task:
            raise ValueError("steps need unique IDs and non-empty titles and goals")
        if not isinstance(depends, list) or any(not isinstance(dep, str) or dep not in seen for dep in depends):
            raise ValueError(f"step {step_id} dependencies must refer to earlier steps")
        if not isinstance(acceptance, list) or not acceptance or any(not isinstance(item, str) or not item.strip() for item in acceptance):
            raise ValueError(f"step {step_id} needs at least one acceptance item")
        normalized.append({"id": step_id, "title": title, "goal": task,
                           "depends_on": list(dict.fromkeys(depends)),
                           "acceptance": [item.strip() for item in acceptance]})
        seen.add(step_id)
    return {"id": str(value.get("id") or "") or None, "name": name, "goal": goal, "steps": normalized}


@router.get("/saved")
async def list_saved(workspace_path: str, scope: str | None = None) -> dict[str, Any]:
    """List named ``.dwf.ts`` definitions visible from a workspace."""
    try:
        return await asyncio.to_thread(list_saved_workflows, workspace_path, scope=scope)
    except SavedWorkflowError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/saved/{name}")
async def get_saved(
    name: str, workspace_path: str, scope: str | None = None, args: str | None = None,
) -> dict[str, Any]:
    """Read one definition (with its body) after argument validation."""
    parsed_args: dict[str, Any] | None = None
    if args:
        try:
            parsed_args = json.loads(args)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="args must be valid JSON") from exc
    try:
        return {"workflow": await asyncio.to_thread(
            load_saved_workflow, workspace_path, name, scope=scope, args=parsed_args,
        )}
    except SavedWorkflowError as exc:
        status = 404 if exc.code == "not_found" else 422
        raise HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/saved", status_code=201)
async def create_saved(body: dict[str, Any]) -> dict[str, Any]:
    """Write a definition; the UI saves an already-reviewed run script."""
    try:
        return {"workflow": await asyncio.to_thread(
            save_saved_workflow,
            body.get("workspace_path"),
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            script=str(body.get("script") or ""),
            scope=str(body.get("scope") or ""),
            when_to_use=str(body.get("when_to_use") or body.get("whenToUse") or "") or None,
            args=body.get("args") if isinstance(body.get("args"), dict) else None,
            overwrite=bool(body.get("overwrite", True)),
        )}
    except SavedWorkflowError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": str(exc)}) from exc


@router.delete("/saved/{name}")
async def remove_saved(name: str, workspace_path: str, scope: str = "project") -> dict[str, Any]:
    try:
        return await asyncio.to_thread(delete_saved_workflow, workspace_path, name, scope=scope)
    except SavedWorkflowError as exc:
        status = 404 if exc.code == "not_found" else 422
        raise HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("/runs")
async def list_runs(limit: int = 100) -> dict[str, Any]:
    return {"runs": WorkflowJournal().list_runs(limit=limit)}


@router.get("/runs/{workflow_id}")
async def get_run(workflow_id: str, after_sequence: int = 0) -> dict[str, Any]:
    journal = WorkflowJournal()
    try:
        graph = journal.load_graph(workflow_id)
        status = journal.status(workflow_id)
        latest = journal.latest_sequence(workflow_id)
        events = journal.observe(workflow_id, after_sequence=max(0, int(after_sequence)))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    return {
        "workflow_id": workflow_id,
        "status": status,
        "graph": graph_to_dict(graph),
        "latest_sequence": latest,
        "events": events,
        "node_commits": journal.node_commits(workflow_id),
    }


@router.get("/runs/{workflow_id}/events")
async def get_run_events(workflow_id: str, after_sequence: int = 0) -> dict[str, Any]:
    """Ordered observation read: the durable stream with monotonic sequence numbers.

    A reconnecting observer passes the last sequence it saw and receives exactly
    the events it missed; a paused or restarted run replays from the same stream.
    """
    journal = WorkflowJournal()
    try:
        latest = journal.latest_sequence(workflow_id)
        events = journal.observe(workflow_id, after_sequence=max(0, int(after_sequence)))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    return {
        "workflow_id": workflow_id,
        "latest_sequence": latest,
        "after_sequence": max(0, int(after_sequence)),
        "events": events,
        "has_more": bool(events) and int(events[-1].get("sequence", 0)) < latest,
    }


@router.get("/runs/{workflow_id}/commits")
async def get_run_commits(workflow_id: str) -> dict[str, Any]:
    """Node-level idempotency ledger: which side effects are durably committed."""
    journal = WorkflowJournal()
    try:
        status = journal.status(workflow_id)
        commits = journal.node_commits(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    return {
        "workflow_id": workflow_id,
        "status": status,
        "committed_node_ids": sorted(commits),
        "commits": commits,
    }


@router.get("/runs/{workflow_id}/state")
async def get_run_state(workflow_id: str) -> dict[str, Any]:
    """Return a point-in-time status without waiting for background work."""
    journal = WorkflowJournal()

    def read() -> dict[str, Any]:
        graph = journal.load_graph(workflow_id)
        return {
            "workflow_id": workflow_id,
            "status": journal.status(workflow_id),
            "latest_sequence": journal.latest_sequence(workflow_id),
            "nodes": [{"id": node.id, "title": node.title, "status": node.status,
                       "attempts": node.attempts, "error": node.error}
                      for node in graph.nodes],
        }

    try:
        return await asyncio.to_thread(read)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc


@router.get("/runs/{workflow_id}/lineage")
async def get_run_lineage(workflow_id: str) -> dict[str, Any]:
    """Return the durable node/subtask tree snapshot; never waits on workers."""
    journal = WorkflowJournal()

    def read() -> dict[str, Any]:
        graph = journal.load_graph(workflow_id)
        commits = journal.node_commits(workflow_id)
        return {
            "workflow_id": workflow_id,
            "status": journal.status(workflow_id),
            "nodes": [{
                "id": node.id, "parent_id": node.metadata.get("parent_node_id"),
                "subtask_id": node.metadata.get("subtask_id"),
                "status": node.status, "depends_on": list(node.depends_on),
                "commit": commits.get(node.id),
            } for node in graph.nodes],
        }

    try:
        return await asyncio.to_thread(read)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc


def _epilogue_start(text: str) -> int | None:
    """Where a workflow engine epilogue begins inside a subagent prompt."""

    markers = ("Standard for this result:", "Return ONLY one JSON value", "workflow engine")
    for marker in markers:
        index = text.find(marker)
        if index < 0:
            continue
        boundary = text.rfind("\n---", 0, index)
        if boundary < 0:
            boundary = index
        elif boundary > 0:
            boundary += 1  # keep the newline out of the folded body
        return max(0, boundary)
    return None


@router.get("/runs/{workflow_id}/transcript")
async def get_run_transcript(
    workflow_id: str, node_id: str, max_messages: int = 200,
) -> dict[str, Any]:
    """One subagent's transcript for the run pane.

    The node's durable commit records the child session id. Reading it is
    read-only and bounded; a node that never started returns an empty
    transcript instead of a fault, so the panel can render an honest empty
    state.
    """
    from atlas.config import DATA_ROOT
    from atlas.engine.state.atlas_state import SessionDB

    journal = WorkflowJournal()
    try:
        graph = await asyncio.to_thread(journal.load_graph, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    node = next((item for item in graph.nodes if item.id == node_id), None)
    if node is None:
        raise HTTPException(status_code=404, detail="Workflow node not found")
    metadata = node.metadata if isinstance(node.metadata, dict) else {}
    session_id = str(metadata.get("session_id") or "").strip()
    commit = await asyncio.to_thread(journal.node_commit, workflow_id, node_id)
    if not session_id:
        return {
            "workflow_id": workflow_id, "node_id": node_id, "session_id": None,
            "messages": [], "output": node.output, "commit": commit,
            "available": False, "reason": "This node has not produced a child session.",
        }
    bounded = max(1, min(int(max_messages), 500))

    def read() -> list[dict[str, Any]]:
        with SessionDB(db_path=DATA_ROOT / "engine" / "state.db") as db:
            rows = db.get_messages(session_id, include_inactive=True, include_compacted=True)
        messages: list[dict[str, Any]] = []
        for row in rows[-bounded:]:
            content = row.get("content")
            if not isinstance(content, str):
                try:
                    content = json.dumps(content, ensure_ascii=False)
                except (TypeError, ValueError):
                    content = str(content)
            text = content[:120_000]
            messages.append({
                "role": str(row.get("role") or ""),
                "content": text,
                "timestamp": row.get("timestamp") or row.get("created_at"),
                "message_id": row.get("message_id") or row.get("id"),
                "epilogue_start": _epilogue_start(text),
            })
        return messages

    try:
        messages = await asyncio.to_thread(read)
    except (OSError, ValueError, RuntimeError):
        messages = []
    return {
        "workflow_id": workflow_id,
        "node_id": node_id,
        "session_id": session_id,
        "messages": messages,
        "output": commit.get("output") if isinstance(commit, dict) else node.output,
        "commit": commit,
        "available": True,
        "truncated": len(messages) >= bounded,
    }


@router.post("/runs/{workflow_id}/save", status_code=201)
async def save_run_as_workflow(workflow_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """Save the script of one run as ``<name>.dwf.ts`` (the completion-card shortcut)."""
    journal = WorkflowJournal()
    try:
        graph = await asyncio.to_thread(journal.load_graph, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    script = str(graph.args.get("script") or "")
    if not script:
        raise HTTPException(status_code=422, detail="This run has no stored script to save")
    try:
        return {"workflow": await asyncio.to_thread(
            save_saved_workflow,
            body.get("workspace_path") or str(graph.workspace),
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            script=script,
            scope=str(body.get("scope") or "project"),
            when_to_use=str(body.get("when_to_use") or body.get("whenToUse") or "") or None,
            args=body.get("args") if isinstance(body.get("args"), dict) else None,
            overwrite=bool(body.get("overwrite", True)),
        )}
    except SavedWorkflowError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("/runs/{workflow_id}/amend", status_code=202)
async def request_run_amend(
    workflow_id: str,
    body: dict[str, Any] | None = None,
    services: AppServices = Depends(get_app_services),
) -> dict[str, Any]:
    """Amend a TypeScript run in the background; the tool is the authority."""
    journal = WorkflowJournal()
    try:
        predecessor = await asyncio.to_thread(journal.load_graph, workflow_id)
        status = await asyncio.to_thread(journal.status, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    if str(predecessor.args.get("scriptLanguage") or "").lower() != "typescript":
        raise HTTPException(status_code=422, detail="AmendWorkflow supports TypeScript runs only")
    orchestrator = getattr(services, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="Workflow runtime is not ready")
    payload = dict(body or {})
    payload["run_id"] = workflow_id
    payload["_workflow_confirmed"] = True

    async def run_amend() -> None:
        from atlas.engine.kernel.workflow_tool import execute_amend_workflow_tool

        runtime = AgentRunContext(
            workspace=str(predecessor.workspace), cancel_event=asyncio.Event(),
            pause_event=asyncio.Event(), model=predecessor.model,
        )
        try:
            await execute_amend_workflow_tool(orchestrator, runtime, payload)
        except Exception:  # noqa: BLE001 - background failures stay in the journal/log
            log.exception("workflow.amend_failed", extra={"workflow_id": workflow_id})

    task = asyncio.create_task(run_amend(), name=f"atlas-workflow-amend:{workflow_id}")
    _RESUME_TASKS[workflow_id] = task

    def settled(completed: asyncio.Task[Any]) -> None:
        if _RESUME_TASKS.get(workflow_id) is completed:
            _RESUME_TASKS.pop(workflow_id, None)

    task.add_done_callback(settled)
    return {
        "workflow_id": workflow_id,
        "predecessor_status": status,
        "accepted": True,
        "running": True,
    }


@router.get("/runs/{workflow_id}/analysis")
async def get_run_analysis(workflow_id: str) -> dict[str, Any]:
    """Four static projections (sites/causality/control-flow/hand-off).

    ZCode shows these before and during a run; they are derived from the
    durable graph snapshot so a paused run exposes exactly the same structure.
    """
    from atlas.workflow.analysis import analyze_workflow_graph

    journal = WorkflowJournal()
    try:
        graph = await asyncio.to_thread(journal.load_graph, workflow_id)
        status = await asyncio.to_thread(journal.status, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    return {
        "workflow_id": workflow_id,
        "status": status,
        **analyze_workflow_graph(graph),
    }


@router.post("/runs/{workflow_id}/pause")
async def request_run_pause(workflow_id: str) -> dict[str, Any]:
    """Ask a running workflow to stop at the next node boundary."""
    journal = WorkflowJournal()
    try:
        status = await asyncio.to_thread(journal.status, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    if status in {"completed", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"Workflow run is {status}; it cannot pause")
    await asyncio.to_thread(journal.request_pause, workflow_id)
    return {"workflow_id": workflow_id, "status": status, "pause_requested": True}


@router.post("/runs/{workflow_id}/cancel")
async def request_run_cancel(workflow_id: str) -> dict[str, Any]:
    """Cancel a run and its outstanding nodes; committed nodes stay recorded."""
    journal = WorkflowJournal()
    try:
        status = await asyncio.to_thread(journal.status, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    if status in {"completed", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"Workflow run is already {status}")
    await asyncio.to_thread(journal.request_cancel, workflow_id)
    return {"workflow_id": workflow_id, "status": status, "cancel_requested": True}


async def _resume_workflow_in_background(
    orchestrator: Any, graph: Any, workflow_id: str, script_hash: str,
) -> None:
    """Resume through the same kernel subagent runner used by the workflow tool."""
    from atlas.engine.kernel.workflow_tool import execute_workflow_tool

    runtime = AgentRunContext(
        workspace=str(graph.workspace), cancel_event=asyncio.Event(),
        pause_event=asyncio.Event(), model=graph.model,
    )
    arguments: dict[str, str] = {"resume_workflow_id": workflow_id}
    if script_hash:
        arguments["scriptHash"] = script_hash
    await execute_workflow_tool(orchestrator, runtime, arguments)


@router.post("/runs/{workflow_id}/resume", status_code=202)
async def request_run_resume(
    workflow_id: str,
    body: dict[str, Any] | None = None,
    services: AppServices = Depends(get_app_services),
) -> dict[str, Any]:
    """Validate and enqueue a stopped run without blocking the HTTP request."""
    journal = WorkflowJournal()
    try:
        graph = await asyncio.to_thread(journal.load_graph, workflow_id)
        status = await asyncio.to_thread(journal.status, workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Workflow run not found") from exc
    if status not in {"paused", "stopped"}:
        raise HTTPException(status_code=409, detail=f"Workflow run is {status}, not stopped")
    requested_hash = str((body or {}).get("scriptHash") or "").strip()
    graph_data = graph_to_dict(graph)
    stored_hash = str(graph_data.get("scriptHash") or graph_data.get("script_hash") or
                      (graph.args.get("scriptHash") if isinstance(graph.args, dict) else "") or "").strip()
    if stored_hash and requested_hash != stored_hash:
        raise HTTPException(status_code=409, detail="Workflow scriptHash does not match the saved run")
    orchestrator = getattr(services, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="Workflow runtime is not ready")
    existing = _RESUME_TASKS.get(workflow_id)
    if existing is None or existing.done():
        task = asyncio.create_task(
            _resume_workflow_in_background(orchestrator, graph, workflow_id, stored_hash),
            name=f"atlas-workflow-resume:{workflow_id}",
        )
        _RESUME_TASKS[workflow_id] = task

        def settled(completed: asyncio.Task[Any]) -> None:
            if _RESUME_TASKS.get(workflow_id) is completed:
                _RESUME_TASKS.pop(workflow_id, None)
            try:
                completed.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("workflow.resume_failed", extra={"workflow_id": workflow_id})

        task.add_done_callback(settled)
    return {"workflow_id": workflow_id, "resume_workflow_id": workflow_id,
            "scriptHash": stored_hash, "accepted": True, "running": True}
