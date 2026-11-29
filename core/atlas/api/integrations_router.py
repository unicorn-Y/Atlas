"""Integrations, notifications, telegram and hub surface (``/api/integrations, /api/notifications, /api/channels/telegram, /api/hub``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services, get_optional_app_services
from atlas.config import get_config
from atlas.connectors.authorization_flows import TRANSPORT, authorize_connector
from atlas.connectors.registry import (
    ConnectorRequestError,
    default_registry,
)
from atlas.credentials.authorization import AuthorizationError
from atlas.credentials.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialNotConfigured,
    connector_credentials,
)
from atlas.origin_guard import TOKEN_HEADER, is_trusted
from atlas.runtime import hub_control
from atlas.ssh import ssh_workspaces

router = APIRouter()


async def google_connector_search(source: str, query: str) -> dict[str, Any]:
    """Run the concrete read-only Google adapter used by the model-facing tool."""
    from atlas.api.cloud_documents_router import google_items
    if source not in {"drive", "gmail"} or len(query) > 500:
        raise ValueError("Google connector 参数无效。")
    return await google_items(source=source, q=query[:200])


def _catalog_entry(status: dict[str, Any]) -> dict[str, Any]:
    """One connector-catalog row built from the registry's local status."""
    return {
        "id": status["id"],
        "name": status["name"],
        "version": "1",
        "description": status["description"],
        "authorization": "secret-handle",
        "installed": bool(status["installed"]),
        "configured": bool(status["configured"]),
        "connected": bool(status["connected"]),
        "account": status["account"],
        "capabilities": list(status["capabilities"]),
        "state": status["state"],
    }


@router.get("/api/connectors")
async def list_connectors() -> dict[str, Any]:
    """Return the user-facing connector catalog with live local authorization state.

    The Google entry keeps its own OAuth surface; every secret-handle connector
    is described by the registry, which resolves its state from the single
    credential store (a legacy slot is adopted there, never read here).
    """
    from atlas.api.cloud_documents_router import google_status
    google = await google_status()
    connectors = [
        {"id": "google-workspace", "name": "Google Drive 与 Gmail", "version": "1",
         "description": "本机 OAuth 授权；只读搜索并导入用户选中的内容。",
         "authorization": "oauth-localhost", "installed": True,
         "configured": bool(google["configured"]), "connected": bool(google["connected"]),
         "account": google["account"], "capabilities": ["drive.search", "gmail.search"]},
    ]
    registry = default_registry()
    for connector in registry.list():
        connectors.append(_catalog_entry(registry.status(connector.id)))
    return {"connectors": connectors, "count": len(connectors)}


@router.get("/api/busy")
async def get_busy_status() -> dict[str, Any]:
    from atlas.notifications.busy import status
    return status()


@router.post("/api/busy")
async def update_busy_status(req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)]) -> dict[str, Any]:
    from atlas.notifications.busy import set_busy, take_summary
    seconds = req.get("seconds")
    if seconds is not None and (not isinstance(seconds, (int, float)) or seconds < 0 or seconds > 30 * 86400):
        raise HTTPException(status_code=422, detail="seconds must be between 0 and 30 days, or null")
    result = set_busy(float(seconds) if seconds else None)
    if not result["busy"]:
        summary = take_summary()
        notifications = services.notifications
        if summary and notifications is not None:
            await notifications.notify("Atlas busy summary", summary)
    return result


def _require_trusted_origin(request: Request) -> None:
    """Mirror of the app-level OriginGuard rule for standalone mounts.

    Idle-task mutation also exists behind the composed app middleware; this
    keeps a router-only mount from becoming an unauthenticated local actuator.
    """
    trusted = is_trusted(
        request.headers.get("origin"),
        request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
    )
    if not trusted:
        raise HTTPException(status_code=403, detail="Requests from this origin are not allowed")


def _idle_queue():
    from atlas.background_tasks import IdleTaskQueue
    return IdleTaskQueue(get_config().db_path.parent / "idle-tasks.db")


def _idle_task(queue, task_id: str):
    task = queue.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="idle task not found")
    return task


def _idle_transition_error(exc: Exception) -> HTTPException:
    from atlas.background_tasks import IdleTaskNotFoundError, IdleTaskTransitionError
    if isinstance(exc, IdleTaskNotFoundError):
        return HTTPException(status_code=404, detail="idle task not found")
    if isinstance(exc, IdleTaskTransitionError):
        return HTTPException(
            status_code=409,
            detail=f"任务当前状态为 {exc.current}，不能转为 {exc.target}",
        )
    return HTTPException(status_code=409, detail=str(exc))


def _idle_manager(services: AppServices):
    manager = getattr(services, "runtime_mgr", None)
    if manager is None or not hasattr(manager, "runs"):
        raise HTTPException(status_code=503, detail="runtime manager is not available")
    return manager


# Keep strong references to resume tasks so the loop cannot collect them
# mid-flight (RUF006); each task drops itself on completion.
_IDLE_RESUME_TASKS: set[asyncio.Task[Any]] = set()


async def _resume_idle_run(queue, task_id: str, manager: Any, run: Any) -> None:
    """Continue a paused task's original run after a service restart."""
    from atlas.background_tasks import IdleTaskNotFoundError, IdleTaskTransitionError
    from atlas.api.run_drive import resume_run_after_restart

    taken = False
    try:
        taken = await resume_run_after_restart(run, manager)
    except asyncio.CancelledError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError,
            ImportError, LookupError, TimeoutError, sqlite3.Error):
        taken = False
    if taken:
        try:
            queue.mark_resume_pending(task_id, False)
        except (IdleTaskNotFoundError, IdleTaskTransitionError):
            return
        return
    try:
        run.status = "failed"
        queue.finish(
            task_id, "failed",
            "无法从原运行恢复：缺少可重放的请求上下文，或工作区规则需要重新确认信任",
        )
    except (IdleTaskNotFoundError, IdleTaskTransitionError):
        return


@router.get("/api/idle-tasks")
async def list_idle_tasks() -> dict[str, Any]:
    tasks = _idle_queue().list()
    return {
        "tasks": tasks,
        "counts": {
            status: sum(1 for task in tasks if task.get("status") == status)
            for status in ("queued", "running", "paused", "failed")
        },
        "resident": sum(1 for task in tasks if task.get("resident")),
    }


@router.get("/api/idle-tasks/templates")
async def list_idle_templates() -> dict[str, Any]:
    from atlas.background_tasks import idle_task_templates

    templates = idle_task_templates()
    return {"templates": templates, "count": len(templates)}


@router.get("/api/idle-tasks/history")
async def list_idle_history(limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
    """Terminal idle tasks for the History tab (newest first)."""
    rows = _idle_queue().history(limit=limit)
    return {"tasks": rows, "count": len(rows)}


@router.delete("/api/idle-tasks/history/{task_id}",
               dependencies=[Depends(_require_trusted_origin)])
async def delete_idle_history(task_id: str) -> dict[str, Any]:
    """Delete one terminal task; active/running work is refused."""
    return {"deleted": _idle_queue().delete_history(task_id), "id": task_id}


@router.delete("/api/idle-tasks/history",
               dependencies=[Depends(_require_trusted_origin)])
async def clear_idle_history() -> dict[str, Any]:
    return {"deleted": _idle_queue().clear_history()}


@router.post("/api/idle-tasks", status_code=201,
             dependencies=[Depends(_require_trusted_origin)])
async def add_idle_task(req: dict[str, Any]) -> dict[str, Any]:
    import uuid

    try:
        return _idle_queue().add(
            str(req.get("id") or uuid.uuid4().hex), str(req.get("prompt") or ""),
            str(req.get("workspace") or ""),
            execution_model=str(req.get("execution_model") or ""),
            execution_reasoning_effort=str(req.get("execution_reasoning_effort") or ""),
            title=str(req.get("title") or ""),
            permission_preset=str(req.get("permission_preset") or "ask"),
            conversation_id=str(req.get("conversation_id") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/api/idle-tasks/order",
            dependencies=[Depends(_require_trusted_origin)])
async def reorder_idle_tasks(req: dict[str, Any]) -> dict[str, Any]:
    try:
        _idle_queue().reorder(req.get("ids", []))
        return {"tasks": _idle_queue().list()}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/api/idle-tasks/{task_id}",
               dependencies=[Depends(_require_trusted_origin)])
async def remove_idle_task(
    task_id: str,
    services: Annotated[AppServices | None, Depends(get_optional_app_services)],
) -> dict[str, Any]:
    """Delete a task; a live idle run is cancelled first, never orphaned."""
    queue = _idle_queue()
    task = queue.get(task_id)
    if task is None:
        return {"deleted": False}
    if task.get("status") in {"running", "paused"}:
        manager = getattr(services, "runtime_mgr", None) if services is not None else None
        if manager is None:
            raise HTTPException(status_code=503, detail="runtime manager is not available")
        run_id = str(task.get("run_id") or "")
        run = manager.runs.get(run_id) if run_id else None
        if run is not None and str(getattr(run, "status", "")) not in {
            "completed", "failed", "cancelled",
        }:
            from atlas.api import gateway_run_controller
            outcome = await gateway_run_controller.cancel(manager, run_id)
            if outcome.error:
                raise HTTPException(status_code=409, detail=outcome.error)
    queue.remove(task_id)
    return {"deleted": True}


@router.post("/api/idle-tasks/{task_id}/run-now",
             dependencies=[Depends(_require_trusted_origin)])
async def run_idle_task_now(task_id: str) -> dict[str, Any]:
    if not _idle_queue().request_run_now(task_id):
        raise HTTPException(status_code=404, detail="queued task not found")
    return {"queued": True}


@router.post("/api/idle-tasks/{task_id}/pause",
             dependencies=[Depends(_require_trusted_origin)])
async def pause_idle_task(
    task_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Pause a running idle task and its live run, retaining run/overlay."""
    from atlas.api import gateway_run_controller

    queue = _idle_queue()
    task = _idle_task(queue, task_id)
    if task["status"] == "paused":
        return {"task": task, "already": True}
    if task["status"] != "running":
        raise HTTPException(
            status_code=409, detail=f"任务当前状态为 {task['status']}，不能暂停",
        )
    run_id = str(task.get("run_id") or "")
    if not run_id:
        raise HTTPException(status_code=409, detail="任务还没有绑定运行，无法暂停")
    manager = _idle_manager(services)
    outcome = await gateway_run_controller.pause(manager, run_id)
    if outcome.error:
        raise HTTPException(status_code=409, detail=outcome.error)
    try:
        row = queue.mark_paused(task_id, run_id)
    except (ValueError, LookupError) as exc:
        raise _idle_transition_error(exc) from exc
    return {"task": row}


@router.post("/api/idle-tasks/{task_id}/resume",
             dependencies=[Depends(_require_trusted_origin)])
async def resume_idle_task(
    task_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Continue the original run: live pause, or replay after a restart."""
    from atlas.api import gateway_run_controller

    queue = _idle_queue()
    task = _idle_task(queue, task_id)
    if task["status"] == "running":
        return {"task": task, "already": True}
    if task["status"] != "paused":
        raise HTTPException(
            status_code=409, detail=f"任务当前状态为 {task['status']}，不能续跑",
        )
    run_id = str(task.get("run_id") or "")
    if not run_id:
        raise HTTPException(status_code=409, detail="任务没有原始运行记录，无法续跑；请重试")
    manager = _idle_manager(services)
    run = manager.runs.get(run_id)
    if run is None:
        raise HTTPException(
            status_code=409,
            detail="原运行已不在运行时内存中，无法从原 run 续跑；请使用重试重新排队。",
        )
    run_status = str(getattr(run, "status", "") or "")
    if run_status == "paused":
        outcome = await gateway_run_controller.resume(manager, run_id)
        if outcome.error:
            raise HTTPException(status_code=409, detail=outcome.error)
        try:
            row = queue.mark_running(task_id, run_id, reset_timer=False)
        except (ValueError, LookupError) as exc:
            raise _idle_transition_error(exc) from exc
        return {"task": row, "resumed_from_run": run_id}
    if run_status == "running":
        # The run was restarted outside the queue loop; adopt it again.
        try:
            row = queue.mark_running(task_id, run_id, reset_timer=False)
        except (ValueError, LookupError) as exc:
            raise _idle_transition_error(exc) from exc
        return {"task": row, "already": True}
    if run_status != "failed":
        raise HTTPException(
            status_code=409,
            detail=f"原运行状态为 {run_status}，无法从原 run 续跑；请使用重试重新排队。",
        )
    if not str(getattr(run, "conversation_id", "") or "").strip():
        raise HTTPException(status_code=409, detail="原运行缺少会话上下文，无法续跑；请重试")
    if str(getattr(run, "executor", "atlas") or "atlas") != "atlas":
        raise HTTPException(status_code=409, detail="原运行由外部执行器驱动，无法在这里续跑；请重试")
    if not str(getattr(run, "user_input", "") or "").strip():
        raise HTTPException(status_code=409, detail="原运行没有可重放的原始请求，无法续跑；请重试")
    # Prevent the queue loop from treating the restart-recovered run as a
    # terminal failure while resume_run_after_restart rebuilds its context.
    run.status = "running"
    try:
        row = queue.mark_running(task_id, run_id, resume_pending=True)
    except (ValueError, LookupError) as exc:
        run.status = "failed"
        raise _idle_transition_error(exc) from exc
    resume_task = asyncio.create_task(
        _resume_idle_run(queue, task_id, manager, run),
        name=f"atlas-idle-resume-{run_id}",
    )
    _IDLE_RESUME_TASKS.add(resume_task)
    resume_task.add_done_callback(_IDLE_RESUME_TASKS.discard)
    return {"task": row, "resumed_from_run": run_id}


@router.post("/api/idle-tasks/{task_id}/retry",
             dependencies=[Depends(_require_trusted_origin)])
async def retry_idle_task(
    task_id: str,
    services: Annotated[AppServices | None, Depends(get_optional_app_services)],
) -> dict[str, Any]:
    """Re-queue a failed/cancelled task at its existing queue position."""
    from atlas.background_tasks import IDLE_TASK_RETRYABLE_STATUSES

    queue = _idle_queue()
    task = _idle_task(queue, task_id)
    if task["status"] not in IDLE_TASK_RETRYABLE_STATUSES:
        raise HTTPException(
            status_code=409, detail=f"任务当前状态为 {task['status']}，不能重试",
        )
    run_id = str(task.get("run_id") or "")
    manager = getattr(services, "runtime_mgr", None) if services is not None else None
    run = manager.runs.get(run_id) if manager is not None and run_id else None
    if run is not None and str(getattr(run, "status", "")) in {"running", "paused", "waiting"}:
        raise HTTPException(
            status_code=409, detail="原运行仍在进行；请先暂停或取消原运行再重试。",
        )
    try:
        row = queue.retry(task_id)
    except (ValueError, LookupError) as exc:
        raise _idle_transition_error(exc) from exc
    return {"task": row}


@router.get("/api/mail-trigger")
async def get_mail_trigger() -> dict[str, Any]:
    from atlas.background_tasks import mail_trigger_config
    return mail_trigger_config()


@router.put("/api/mail-trigger")
async def put_mail_trigger(req: dict[str, Any]) -> dict[str, Any]:
    from atlas.background_tasks import save_mail_trigger_config
    try:
        return save_mail_trigger_config(req, str(req.get("password")) if req.get("password") else None)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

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



@router.get("/api/integrations")
async def list_integrations(
    services: Annotated[AppServices, Depends(get_app_services)],
    refresh: bool = Query(False),
) -> dict[str, Any]:
    capability_bus = _service("capability_bus", services)
    mcp_client = _service("mcp_client", services)
    agent_backend_host = _service("agent_backend_host", services)
    browser_use = _service("browser_use", services)
    """Return the shared upstream capability registry."""
    if capability_bus is None:
        return {"count": 0, "ready": 0, "degraded": 0, "capabilities": []}
    result = await asyncio.to_thread(capability_bus.status, refresh)
    runtime = mcp_client.get_runtime_status() if mcp_client else {"servers": []}
    server_states = {item["name"]: item for item in runtime.get("servers", [])}
    server_ids = {"playwright": "mcp.playwright", "chrome-devtools": "mcp.chrome_devtools"}
    for record in result["capabilities"]:
        server_name = next(
            (name for name, item_id in server_ids.items() if item_id == record["id"]), None,
        )
        if server_name and server_name in server_states:
            server = server_states[server_name]
            record["connected"] = bool(server.get("connected"))
            if not server.get("connected") and server.get("blocking_reason"):
                record["last_error"] = server["blocking_reason"]
        if record["id"].startswith("agent.") and agent_backend_host:
            backend_name = record["id"].split(".", 1)[1]
            record["connected"] = backend_name in agent_backend_host.connected_names()
            record["smoke_verified"] = backend_name in agent_backend_host.smoke_verified
            record["status"] = (
                "ready" if record["smoke_verified"] else
                "misconfigured"
                if record["authenticated"] is False or record["configured"] is False
                else "degraded"
            )
        if record["id"] == "browser.browser_use" and browser_use:
            record["connected"] = bool(browser_use._sessions)
            record["authenticated"] = browser_use.authenticated
            record["smoke_verified"] = browser_use.smoke_verified
            if browser_use.last_error:
                record["last_error"] = browser_use.last_error
            record["status"] = (
                "misconfigured" if browser_use.authenticated is False else
                "ready" if browser_use.smoke_verified else "degraded"
            )
    return result


@router.get("/api/notifications/status")
async def notification_status(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    notifications = services.notifications
    if notifications is None:
        from atlas import server as _atlas_server

        notifications = _atlas_server.notifications
    assert notifications is not None
    return notifications.status()


@router.get("/api/channels/telegram")
async def get_telegram_channel(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    telegram_service = _service("telegram_service", services)
    if telegram_service is None:
        raise HTTPException(status_code=503, detail="Telegram 通道尚未就绪。")
    return telegram_service.settings()


@router.put("/api/channels/telegram")
async def put_telegram_channel(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    telegram_service = _service("telegram_service", services)
    if telegram_service is None:
        raise HTTPException(status_code=503, detail="Telegram 通道尚未就绪。")
    workspace = req.get("default_workspace")
    if workspace:
        try:
            if workspace.startswith("ssh://"):
                ssh_workspaces.parse_workspace(workspace)
            elif not Path(workspace).is_absolute():
                raise ValueError("工作目录必须是绝对路径或 SSH 地址。")
        except (AttributeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        return telegram_service.update_settings(req)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/channels/telegram/test")
async def test_telegram_channel(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, str]:
    telegram_service = _service("telegram_service", services)
    if telegram_service is None:
        raise HTTPException(status_code=503, detail="Telegram 通道尚未就绪。")
    try:
        return await telegram_service.test_token()
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/hub/status")
async def hub_status(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Report the background Hub's running state and scheduler summary."""
    return await hub_control.status()


@router.post("/api/hub/start")
async def hub_start(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Start the detached background Hub (no-op when already running)."""
    return await hub_control.start()


@router.post("/api/hub/stop")
async def hub_stop(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Gracefully stop the background Hub."""
    return await hub_control.stop()


@router.get("/api/hub/tasks")
async def hub_tasks(
    services: Annotated[AppServices, Depends(get_app_services)],
    response: Response,
) -> dict[str, Any]:
    response.headers["Deprecation"] = "true"
    from atlas.api.schedule_compat import list_tasks

    return {"tasks": list_tasks(services)}


@router.post("/api/hub/tasks")
async def hub_create_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any], response: Response,
) -> dict[str, Any]:
    response.headers["Deprecation"] = "true"
    from atlas.api.schedule_compat import ScheduleCompatError, create_task

    try:
        return await create_task(services, dict(req or {}))
    except ScheduleCompatError as exc:
        raise HTTPException(status_code=exc.status_code, detail={
            "code": exc.code, "message": exc.detail,
        }) from exc


@router.post("/api/hub/tasks/{task_id}/run")
async def hub_run_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str, response: Response,
) -> dict[str, Any]:
    response.headers["Deprecation"] = "true"
    from atlas.api.schedule_compat import run_task_now

    if not await run_task_now(services, task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "triggered", "task_id": task_id}


@router.delete("/api/hub/tasks/{task_id}")
async def hub_delete_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str, response: Response,
) -> dict[str, Any]:
    response.headers["Deprecation"] = "true"
    from atlas.api.schedule_compat import delete_task

    if not await delete_task(services, task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "ok", "task_id": task_id}


@router.post("/api/notifications/test")
async def notification_test(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Send a test notification to every configured target."""
    notifications = services.notifications
    if notifications is None:
        from atlas import server as _atlas_server

        notifications = _atlas_server.notifications
    assert notifications is not None
    return await notifications.notify(
        "Atlas notification test", "If you can read this, notifications work.",
    )


@router.get("/api/notifications/urls")
async def get_notification_urls(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    notifications = services.notifications
    if notifications is None:
        from atlas import server as _atlas_server

        notifications = _atlas_server.notifications
    assert notifications is not None
    return {"urls": notifications.urls}


@router.put("/api/notifications/urls")
async def set_notification_urls(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Persist notification target URLs (Apprise) and apply them immediately."""
    notifications = services.notifications
    if notifications is None:
        from atlas import server as _atlas_server

        notifications = _atlas_server.notifications
    assert notifications is not None
    urls = req.get("urls")
    if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
        raise HTTPException(status_code=400, detail="urls must be a list of strings")
    notifications.set_urls([u.strip() for u in urls if u.strip()])
    path = get_config().db_path.parent / "notification-urls.json"
    path.write_text(json.dumps({"urls": notifications.urls}, ensure_ascii=False, indent=2),
                    encoding="utf-8")


class IntegrationToggleRequest(BaseModel):
    enabled: bool


@router.patch("/api/integrations/{capability_id}/enabled")
async def set_integration_enabled(
    services: Annotated[AppServices, Depends(get_app_services)],
    capability_id: str, req: IntegrationToggleRequest,
) -> dict[str, Any]:
    """Enable or disable an optional integration for this runtime."""
    capability_bus = _service("capability_bus", services)
    mcp_client = _service("mcp_client", services)
    if capability_bus is None or not await asyncio.to_thread(
        capability_bus.set_enabled, capability_id, req.enabled,
    ):
        raise HTTPException(status_code=404, detail=f"Integration not found: {capability_id}")
    server_names = {"mcp.playwright": "playwright", "mcp.chrome_devtools": "chrome-devtools"}
    server_name = server_names.get(capability_id)
    if server_name and mcp_client:
        configured = mcp_client.get_server_config(server_name)
        if configured is not None:
            if req.enabled:
                await mcp_client.restart_server(server_name)
            else:
                await mcp_client.disconnect_server(server_name)
    return next(
        item for item in (await list_integrations())["capabilities"]
        if item["id"] == capability_id
    )


# ---------------------------------------------------------------------------
# MCP Server Management
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Upstream Skills connector + unified connector credential surface
# ---------------------------------------------------------------------------

UPSTREAM_SKILLS_ID = "upstream-skills"


def _raise_connector_failure(exc: ConnectorRequestError) -> Any:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": str(exc)},
    ) from exc


def _raise_credential_failure(exc: BaseException) -> Any:
    if isinstance(exc, ConnectorCredentialNotConfigured):
        raise HTTPException(
            status_code=409,
            detail={"code": "not_configured", "message": str(exc)},
        ) from exc
    if isinstance(exc, AuthorizationError):
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    raise HTTPException(
        status_code=503,
        detail={"code": "credential_store_error", "message": str(exc)[:300]},
    ) from exc


def _transport_target() -> dict[str, Any]:
    """The one transport seam shared by every connector read on this route."""
    return {
        "http": TRANSPORT.http,
        "endpoint": TRANSPORT.endpoint_for(UPSTREAM_SKILLS_ID),
    }


@router.get("/api/integrations/credentials")
async def list_connector_credentials(
    connector_id: str | None = None,
) -> dict[str, Any]:
    """Every connector binding with its lifecycle state — masked, never a secret.

    This is the one enumeration of workspace/profile-scoped connectors, so a
    surface can show what the user authorized without a provider round trip.
    """
    try:
        bindings = connector_credentials().bindings(connector_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    rows = [binding.to_dict() for binding in bindings]
    return {"count": len(rows), "credentials": rows}


@router.get("/api/integrations/upstream-skills/status")
async def upstream_skills_status(
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """Local authorization and lifecycle state for the catalog connector."""
    return default_registry().status(
        UPSTREAM_SKILLS_ID, workspace=workspace, profile=profile,
    )


@router.get("/api/integrations/upstream-skills/health")
async def upstream_skills_health(
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """One live catalog call proving the stored token is still accepted."""
    target = _transport_target()
    health = await default_registry().health(
        UPSTREAM_SKILLS_ID,
        workspace=workspace,
        profile=profile,
        http=target["http"],
        endpoint=target["endpoint"],
    )
    if not health.ok and health.state == "missing_credentials":
        raise HTTPException(
            status_code=503,
            detail={"code": "not_configured", "message": "尚未连接上游技能目录。"},
        )
    return health.to_dict()


@router.put("/api/integrations/upstream-skills/credential")
async def save_upstream_skills_credential(request: Request) -> dict[str, Any]:
    """Verify, then bind one catalog token through the authorization flow."""
    try:
        body = await request.json()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="请求体必须是 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
    token = str(body.get("token") or "").strip()
    if not token or len(token) > 1024:
        raise HTTPException(status_code=422, detail="token 不能为空且不超过 1024 字符")
    workspace = str(body.get("workspace") or "")
    profile = str(body.get("profile") or "default")
    try:
        outcome = await authorize_connector(
            UPSTREAM_SKILLS_ID, token, workspace=workspace, profile=profile,
        )
    except ConnectorRequestError as exc:
        _raise_connector_failure(exc)
    except (AuthorizationError, ConnectorCredentialError) as exc:
        _raise_credential_failure(exc)
    if not outcome.authorized:
        raise HTTPException(status_code=422, detail="上游技能目录 token 未通过验证。")
    return {
        "configured": True,
        "status": outcome.to_dict(),
        **default_registry().status(
            UPSTREAM_SKILLS_ID, workspace=workspace, profile=profile,
        ),
    }


@router.delete("/api/integrations/upstream-skills/credential")
async def delete_upstream_skills_credential(
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """Erase the catalog token from disk and memory; the report proves it."""
    try:
        report = connector_credentials().disconnect(
            UPSTREAM_SKILLS_ID, workspace=workspace, profile=profile,
        )
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="系统凭据库删除失败。") from exc
    return {"ok": True, "configured": False, **report.to_dict()}


@router.get("/api/integrations/upstream-skills/catalog")
async def upstream_skills_catalog(
    page_size: int = 50, workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """List the catalog's skills through the allow-listed read operation."""
    target = _transport_target()
    try:
        return await default_registry().read(
            UPSTREAM_SKILLS_ID, "catalog",
            workspace=workspace, profile=profile,
            http=target["http"], endpoint=target["endpoint"],
            page_size=max(1, min(200, int(page_size))),
        )
    except ConnectorCredentialNotConfigured as exc:
        _raise_credential_failure(exc)
    except ConnectorRequestError as exc:
        _raise_connector_failure(exc)


@router.get("/api/integrations/upstream-skills/skills/{name}")
async def upstream_skills_read(
    name: str, workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """Read one skill by validated name (never by path)."""
    target = _transport_target()
    try:
        return await default_registry().read(
            UPSTREAM_SKILLS_ID, "skill",
            workspace=workspace, profile=profile,
            http=target["http"], endpoint=target["endpoint"],
            name=name,
        )
    except ConnectorCredentialNotConfigured as exc:
        _raise_credential_failure(exc)
    except ConnectorRequestError as exc:
        _raise_connector_failure(exc)
