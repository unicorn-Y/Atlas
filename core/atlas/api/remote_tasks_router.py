"""Local control surface for self-hosted SSH jobs and returned Git patches."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from atlas.api.wsl_policy_router import parse_managed_workspace, probe_managed_workspace
from atlas.remote.workspace import workspace_scope
from atlas.remote_tasks import RemoteTaskStore

router = APIRouter(prefix="/api/remote-tasks", tags=["remote-tasks"])
_store = RemoteTaskStore()


async def _workspace_identity(workspace: str, *, verify_online: bool) -> dict[str, Any]:
    resolver = getattr(_store.ssh, "workspace_identity", None)
    if callable(resolver):
        return await resolver(workspace, verify_online=verify_online)
    # Lightweight test doubles and third-party SSH adapters may expose only
    # parse_workspace. Preserve a typed identity while still routing all work
    # through their remote methods; never reinterpret this path locally.
    host, path = _store.ssh.parse_workspace(workspace)
    return {"workspaceKey": {"host_type": "ssh", "host_id": host}, "workspacePath": path}


def _offline_error(exc: BaseException) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "code": "remote-workspace/offline", "message": str(exc), "retryable": True,
    })


def _task_scope(workspace: str, body: dict[str, Any]) -> dict[str, Any]:
    """Optional remoteSessionId/generation for a task's workspace address."""

    try:
        return workspace_scope(
            workspace,
            remote_session_id=body.get("remote_session_id") or body.get("remoteSessionId"),
            generation=body.get("generation", 0),
        ).as_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def start_remote_tasks() -> None:
    _store.start()


async def stop_remote_tasks() -> None:
    await _store.close()


@router.post("/workspaces/test")
async def test_managed_workspace(body: dict[str, Any]) -> dict[str, Any]:
    """Probe a WSL/Docker workspace through its own CLI transport."""
    workspace = str(body.get("workspace") or "").strip()
    try:
        identity = parse_managed_workspace(workspace)
        result = await probe_managed_workspace(workspace)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (ConnectionError, OSError, RuntimeError) as exc:
        raise _offline_error(exc) from exc
    return {**result, "workspaceIdentity": {
        "workspaceKey": {"host_type": identity["kind"], "host_id": identity["authority"]},
        "workspacePath": identity["path"],
    }}


@router.get("/environments")
async def environments(q: str = "") -> dict[str, Any]:
    result = await _store.environments(q)
    for item in result:
        try:
            item["workspaceIdentity"] = await _workspace_identity(
                str(item.get("workspace") or ""), verify_online=False,
            ) if item.get("workspace") else None
        except (ValueError, OSError, RuntimeError) as exc:
            item["workspaceIdentity"] = None
            item["identity_error"] = str(exc)[:240]
    return {"environments": result}


@router.put("/environments")
async def save_environment(body: dict[str, Any]) -> dict[str, Any]:
    try:
        item = await _store.save_environment(body)
        item["workspaceIdentity"] = await _workspace_identity(
            str(item["workspace"]), verify_online=False,
        )
        return {"environment": item}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/environments/{alias}/test")
async def test_environment(alias: str) -> dict[str, Any]:
    environment = next((item for item in await _store.environments() if item["alias"] == alias), None)
    if environment is None:
        raise HTTPException(status_code=404, detail="SSH Host 别名不存在")
    try:
        identity = await _workspace_identity(str(environment.get("workspace") or ""), verify_online=True)
    except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
        raise _offline_error(exc) from exc
    result = await _store.ssh.test(alias)
    return {
        **result, "workspaceIdentity": identity,
        "transport": {"mode": "ssh-direct", "detached_fallback": False,
                      "fallback_reason": None},
    }


@router.post("")
async def create_task(body: dict[str, Any]) -> dict[str, Any]:
    try:
        environment = next((item for item in await _store.environments()
                            if item["alias"] == body.get("environment")), None)
        if environment and environment.get("workspace"):
            try:
                identity = await _workspace_identity(str(environment["workspace"]), verify_online=True)
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                raise _offline_error(exc) from exc
            scope = _task_scope(str(environment["workspace"]), body)
            identity = {
                **(identity or {}),
                "remoteSessionId": scope["remoteSessionId"],
                "generation": scope["generation"],
                "scopeKey": scope["scopeKey"],
            }
        else:
            identity = None
        return {
            "task": await _store.create_task(body),
            "workspaceIdentity": identity,
            "workspaceScope": scope if environment and environment.get("workspace") else None,
        }
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("")
async def list_tasks(environment: str = "") -> dict[str, Any]:
    return {"tasks": await _store.list_tasks(environment)}


@router.get("/snapshots")
async def list_snapshots() -> dict[str, Any]:
    return {"snapshots": await _store.list_snapshots()}


@router.get("/{task_id}")
async def get_task(task_id: str) -> dict[str, Any]:
    task = await _store.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="远端任务不存在")
    return {"task": task}


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str) -> dict[str, Any]:
    task = await _store.cancel(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="远端任务不存在")
    return {"task": task}


@router.post("/{task_id}/retry")
async def retry_task(task_id: str) -> dict[str, Any]:
    task = await _store.retry(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="远端任务不存在")
    return {"task": task}


@router.post("/{task_id}/attempts/{attempt_id}/apply")
async def apply_attempt(task_id: str, attempt_id: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        return await _store.apply_attempt(task_id, attempt_id, str(body.get("workspace", "")))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/snapshots")
async def create_snapshot(body: dict[str, Any], request: Request) -> dict[str, Any]:
    try:
        environment = next((item for item in await _store.environments()
                            if item["alias"] == body.get("environment")), None)
        identity = None
        if environment and environment.get("workspace"):
            try:
                identity = await _workspace_identity(str(environment["workspace"]), verify_online=True)
            except (ConnectionError, OSError, RuntimeError, ValueError) as exc:
                raise _offline_error(exc) from exc
        return {"snapshot": await _store.snapshot(body, request.app.state.services),
                "workspaceIdentity": identity}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


