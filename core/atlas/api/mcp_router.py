"""MCP manager management surface (``/api/mcp``).

Wave 6 built the multi-server manager; Wave 7 mounts it in production. These
routes are the operator/UI seam: list configured servers, report per-server
state and counters, start/stop/restart one connection, read the discovered
tool catalog, and read resources/providers that the manager owns.

The legacy ``atlas.tools.mcp_client`` remains the agent's default connect path;
this router only ever addresses ``services.mcp_manager`` so the two surfaces do
not interfere. Every response is JSON-safe and secret-scrubbed by the manager.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.mcp.manager_errors import (
    McpError,
    McpServerNotFoundError,
    McpServerNotRunningError,
)

router = APIRouter()


def _manager(services: AppServices) -> Any:
    manager = getattr(services, "mcp_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="MCP manager 未接线")
    return manager


def _error(exc: McpError) -> HTTPException:
    if isinstance(exc, McpServerNotFoundError):
        return HTTPException(status_code=404, detail=exc.as_dict())
    if isinstance(exc, McpServerNotRunningError):
        return HTTPException(status_code=409, detail=exc.as_dict())
    return HTTPException(status_code=502, detail=exc.as_dict())


@router.get("/api/mcp/manager/servers")
async def list_mcp_servers(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """List every managed server with its state and counters."""
    manager = _manager(services)
    status = manager.status()
    return {
        "count": len(status["servers"]),
        "context": status.get("context"),
        "registry_attached": status.get("registry_attached"),
        "registry_scope": status.get("registry_scope"),
        "servers": status["servers"],
    }


@router.get("/api/mcp/manager/status")
async def mcp_status(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Full manager snapshot: servers, accounts, shared tools, registry state."""
    return _manager(services).status()


@router.get("/api/mcp/manager/health")
async def mcp_health(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Per-server health counters keyed by server name."""
    manager = _manager(services)
    return {"health": manager.health()}


@router.get("/api/mcp/manager/events")
async def mcp_resource_events(
    services: Annotated[AppServices, Depends(get_app_services)],
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Recent server-pushed resource changes held by the startup bridge."""
    manager = _manager(services)
    handler = getattr(manager, "resource_change_handler", None)
    recent = getattr(handler, "recent", None)
    events = recent(limit) if callable(recent) else []
    return {"count": len(events), "events": events}


@router.get("/api/mcp/manager/servers/{name}")
async def get_mcp_server(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return manager.status_for(name)
    except McpError as exc:
        raise _error(exc) from exc


@router.get("/api/mcp/manager/servers/{name}/tools")
async def get_mcp_server_tools(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Discovered/visible/registered tool names for one server."""
    manager = _manager(services)
    try:
        status = manager.status_for(name)
    except McpError as exc:
        raise _error(exc) from exc
    return {
        "server": name,
        "tools": status.get("tools", []),
        "visible_tools": status.get("visible_tools", []),
        "registered_tools": status.get("registered_tools", []),
        "resource_tools": status.get("resource_tools", []),
        "tool_count": status.get("tool_count", 0),
    }


@router.post("/api/mcp/manager/servers/{name}/start")
async def start_mcp_server(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return await manager.start_server(name)
    except McpError as exc:
        raise _error(exc) from exc


@router.post("/api/mcp/manager/servers/{name}/stop")
async def stop_mcp_server(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return await manager.stop_server(name)
    except McpError as exc:
        raise _error(exc) from exc


@router.post("/api/mcp/manager/servers/{name}/restart")
async def restart_mcp_server(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Reconnect one server (the UI's ``重连`` action)."""
    manager = _manager(services)
    try:
        return await manager.restart_server(name)
    except McpError as exc:
        raise _error(exc) from exc


@router.post("/api/mcp/manager/servers/{name}/refresh-tools")
async def refresh_mcp_server_tools(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return await manager.refresh_tools(name)
    except McpError as exc:
        raise _error(exc) from exc


@router.get("/api/mcp/manager/servers/{name}/resources")
async def list_mcp_server_resources(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    cursor: str | None = Query(None),
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return await manager.list_resources(name, cursor=cursor)
    except McpError as exc:
        raise _error(exc) from exc


@router.get("/api/mcp/manager/servers/{name}/resource-templates")
async def list_mcp_server_resource_templates(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    cursor: str | None = Query(None),
) -> dict[str, Any]:
    manager = _manager(services)
    try:
        return await manager.list_resource_templates(name, cursor=cursor)
    except McpError as exc:
        raise _error(exc) from exc
