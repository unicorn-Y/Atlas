"""Agent capability registry and external backend sessions surface (``/api/agent, /api/agents``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import get_config
from atlas.runtime.external_agents import external_agent_status

log = structlog.get_logger()

router = APIRouter()

# A healthy ACP handshake finishes in seconds. This bound only exists so a stuck
# external CLI turns into a clear failure instead of an open request.
_SESSION_START_TIMEOUT = 60.0


class AgentSessionStartRequest(BaseModel):
    cwd: str | None = None


class AgentPromptRequest(BaseModel):
    prompt: str


class AgentTaskRequest(BaseModel):
    prompt: str
    cwd: str | None = None


def _task_store(host: Any) -> dict[str, dict[str, Any]]:
    """Keep task state beside the app-owned backend host, never globally."""
    tasks = getattr(host, "_atlas_external_tasks", None)
    if tasks is None:
        tasks = {}
        setattr(host, "_atlas_external_tasks", tasks)
    return tasks


async def _consume_agent_task(host: Any, task: dict[str, Any]) -> None:
    parts: list[str] = []
    events: list[dict[str, Any]] = []
    try:
        async for event in host.events(task["session_id"]):
            payload = {"type": event.type, **event.data}
            if len(events) < 1000:
                events.append(payload)
            text = payload.get("text")
            if isinstance(text, str):
                parts.append(text)
            if event.type == "error":
                task["status"] = "failed"
                task["error"] = str(payload.get("detail") or "External agent failed")
        if task.get("status") not in {"failed", "cancelled"}:
            task["status"] = "completed"
    except asyncio.CancelledError:
        task["status"] = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001 - persist a public task failure
        task["status"] = "failed"
        task["error"] = str(exc) or type(exc).__name__
    finally:
        task["events"] = events
        task["result"] = "".join(parts)
        task["updated_at"] = time.time()
        try:
            await host.close(task["session_id"])
        except (KeyError, RuntimeError):
            pass


def _server() -> Any:
    """Late-bound atlas.server: its module globals stay the seam tests patch."""
    import atlas.server

    return atlas.server


def _service(name: str, services: AppServices) -> Any:
    """Resolve an optional service: per-app container first, then the server module."""
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


@router.get("/api/agent/capabilities")
async def list_agent_capabilities(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Return the capabilities registered for the agent."""
    orchestrator = services.orchestrator
    if orchestrator is None:
        from atlas import server as _atlas_server

        orchestrator = _atlas_server.orchestrator
    assert orchestrator is not None
    capabilities = orchestrator.discover_capabilities()
    return {"count": len(capabilities), "capabilities": capabilities}


@router.post("/api/agent/capabilities/{name}/invoke")
async def invoke_agent_capability(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    inputs: dict[str, Any] | None = Body(default=None),
) -> dict[str, Any]:
    """Invoke a registered capability through the agent capability registry."""
    orchestrator = services.orchestrator
    if orchestrator is None:
        from atlas import server as _atlas_server

        orchestrator = _atlas_server.orchestrator
    assert orchestrator is not None
    try:
        result = await orchestrator.invoke_capability(name, inputs or {})
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Capability not found: {name}") from None
    return {"name": name, "result": result}


@router.get("/api/agent/backends")
async def list_agent_backends(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    agent_backend_host = _service("agent_backend_host", services)
    """List external Agent adapters without starting their processes."""
    return {"backends": agent_backend_host.names() if agent_backend_host else []}


@router.get("/api/agents/external")
async def list_external_agents(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return external_agent_status(_server().external_agent_status_cache)


@router.get("/api/agents/types")
async def list_agent_types(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str | None = Query(default=None),
    q: str | None = Query(default=None, description="Search name, description, source or tools"),
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List built-in and imported sub-agent definitions for a workspace.

    The directory can outgrow the initial viewport, so callers get an explicit
    total plus a stable offset/limit window. ``q`` filters before pagination;
    it matches the fields a user sees in the subagent directory instead of
    forcing the client to download every definition first.
    """
    from atlas.agent.definitions import list_agent_types as load_types

    workspace = Path(root).expanduser().resolve() if root else None
    trusted = bool(workspace and _server()._workspace_trust().get(str(workspace), False))
    # Plugin agents join the same discovery layer — no second child runtime.
    types = load_types(
        get_config().db_path.parent, workspace, trusted,
        plugin_agent_dirs=_server()._plugin_agent_dirs(),
    )
    if q and q.strip():
        needle = q.strip().lower()

        def matches(item: dict[str, Any]) -> bool:
            values = (
                item.get("name"), item.get("description"), item.get("source"),
                " ".join(str(tool) for tool in item.get("tools") or ()),
            )
            return any(needle in str(value).lower() for value in values if value is not None)

        types = [item for item in types if matches(item)]
    total = len(types)
    return {"types": types[offset:offset + limit], "total": total, "limit": limit, "offset": offset}


@router.post("/api/agent/backends/{name}/sessions")
async def start_agent_backend_session(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: AgentSessionStartRequest,
) -> dict[str, Any]:
    agent_backend_host = _service("agent_backend_host", services)
    if agent_backend_host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        # An external CLI that never finishes its ACP handshake would otherwise hold
        # the request open forever. A configured-but-unusable agent is a 504 with the
        # reason, so the caller learns "this agent is stuck" instead of hanging.
        session = await asyncio.wait_for(
            agent_backend_host.start(name, req.cwd), timeout=_SESSION_START_TIMEOUT,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Agent backend not found: {name}") from None
    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail=(
                f"{name} did not finish its handshake within {_SESSION_START_TIMEOUT:.0f}s. "
                "It is probably missing provider configuration or waiting on a prompt it cannot show."
            ),
        ) from None
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Agent backend failed to start: {type(exc).__name__}",
        ) from None
    return {"backend": name, "session_id": session.id, "cwd": session.cwd}


@router.post("/api/agent/backends/{name}/sessions/{session_id}/resume")
async def resume_agent_backend_session(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, session_id: str, req: AgentSessionStartRequest,
) -> dict[str, Any]:
    agent_backend_host = _service("agent_backend_host", services)
    if agent_backend_host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        session = await agent_backend_host.resume(name, session_id, req.cwd)
    except (KeyError, NotImplementedError):
        raise HTTPException(
            status_code=404, detail="Agent backend session cannot be resumed",
        ) from None
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503, detail=f"Agent backend resume failed: {type(exc).__name__}",
        ) from None
    return {"backend": name, "session_id": session.id, "cwd": session.cwd}


@router.post("/api/agent/sessions/{session_id}/prompt")
async def prompt_agent_backend(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str, req: AgentPromptRequest,
) -> StreamingResponse:
    agent_backend_host = _service("agent_backend_host", services)
    if agent_backend_host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        await agent_backend_host.send(session_id, req.prompt)
    except KeyError:
        raise HTTPException(status_code=404, detail="Agent session not found") from None

    async def stream_events() -> AsyncIterator[str]:
        async for event in agent_backend_host.events(session_id):
            payload = {"type": event.type, **event.data}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/agent/backends/{name}/tasks", status_code=202)
async def create_agent_backend_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str, req: AgentTaskRequest,
) -> dict[str, Any]:
    """Start an external-agent turn and return a pollable task identifier."""
    host = _service("agent_backend_host", services)
    if host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        session = await asyncio.wait_for(host.start(name, req.cwd), timeout=_SESSION_START_TIMEOUT)
        await host.send(session.id, req.prompt)
    except KeyError:
        raise HTTPException(
            status_code=404, detail=f"Agent backend or session not found: {name}"
        ) from None
    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Agent task failed to start: {type(exc).__name__}",
        ) from None
    task_id = f"agt_{uuid.uuid4().hex}"
    task = {
        "id": task_id, "backend": name, "session_id": session.id,
        "status": "running", "created_at": time.time(), "updated_at": time.time(),
        "result": "", "events": [], "error": None,
    }
    _task_store(host)[task_id] = task
    task["worker"] = asyncio.create_task(_consume_agent_task(host, task))
    return {key: task[key] for key in ("id", "backend", "session_id", "status", "created_at")}


@router.get("/api/agent/tasks")
async def list_agent_backend_tasks(
    services: Annotated[AppServices, Depends(get_app_services)],
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List recent external-agent tasks for the task monitor.

    ``result`` and event bodies stay out of the list; fetch the result endpoint
    for the settled payload. Tasks are newest-first and bounded.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    if status is not None and status not in {"running", "completed", "failed", "cancelled"}:
        raise HTTPException(
            status_code=422, detail="status must be running, completed, failed, or cancelled",
        )
    host = _service("agent_backend_host", services)
    tasks = list(_task_store(host).values()) if host is not None else []
    rows = [
        {key: task[key] for key in (
            "id", "backend", "session_id", "status", "created_at", "updated_at", "error",
        )}
        for task in tasks
        if status is None or task.get("status") == status
    ]
    rows.sort(key=lambda row: float(row.get("created_at") or 0), reverse=True)
    return {"count": len(rows), "tasks": rows[:limit]}


@router.get("/api/agent/tasks/{task_id}")
async def get_agent_backend_task(
    services: Annotated[AppServices, Depends(get_app_services)], task_id: str,
) -> dict[str, Any]:
    host = _service("agent_backend_host", services)
    task = _task_store(host).get(task_id) if host is not None else None
    if task is None:
        raise HTTPException(status_code=404, detail="Agent task not found")
    return {
        key: value for key, value in task.items()
        if key != "worker" and key not in {"result", "events"}
    }


@router.get("/api/agent/tasks/{task_id}/result")
async def get_agent_backend_task_result(
    services: Annotated[AppServices, Depends(get_app_services)], task_id: str,
) -> dict[str, Any]:
    host = _service("agent_backend_host", services)
    task = _task_store(host).get(task_id) if host is not None else None
    if task is None:
        raise HTTPException(status_code=404, detail="Agent task not found")
    if task["status"] == "running":
        raise HTTPException(status_code=409, detail="Agent task is still running")
    return {key: task[key] for key in ("id", "status", "result", "events", "error")}


@router.post("/api/agent/tasks/{task_id}/cancel")
async def cancel_agent_backend_task(
    services: Annotated[AppServices, Depends(get_app_services)], task_id: str,
) -> dict[str, Any]:
    host = _service("agent_backend_host", services)
    task = _task_store(host).get(task_id) if host is not None else None
    if task is None:
        raise HTTPException(status_code=404, detail="Agent task not found")
    if task["status"] != "running":
        return {"id": task_id, "status": task["status"]}
    try:
        await host.cancel(task["session_id"])
    except KeyError:
        raise HTTPException(status_code=404, detail="Agent session not found") from None
    task["status"] = "cancelled"
    task["updated_at"] = time.time()
    return {"id": task_id, "status": task["status"]}


@router.post("/api/agent/sessions/{session_id}/cancel")
async def cancel_agent_backend_session(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str,
) -> dict[str, str]:
    agent_backend_host = _service("agent_backend_host", services)
    if agent_backend_host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        await agent_backend_host.cancel(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Agent session not found") from None
    return {"status": "cancelled", "session_id": session_id}


@router.delete("/api/agent/sessions/{session_id}")
async def close_agent_backend_session(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str,
) -> dict[str, str]:
    agent_backend_host = _service("agent_backend_host", services)
    if agent_backend_host is None:
        raise HTTPException(status_code=503, detail="Agent backend host is unavailable")
    try:
        await agent_backend_host.close(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Agent session not found") from None
    return {"status": "closed", "session_id": session_id}
