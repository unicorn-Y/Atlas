"""MCP manager management surface (``/api/mcp``).

Wave 6 built the multi-server manager; Wave 7 mounts it in production. These
routes are the operator/UI seam: list configured servers, report per-server
state and counters, start/stop/restart one connection, read the discovered
tool catalog, and read resources/providers that the manager owns.

The legacy multi-server facade (``atlas.mcp.legacy_client``) is bound as a
read-only view over this manager after startup; this router only ever addresses
``services.mcp_manager`` so the two surfaces do not interfere. Every response
is JSON-safe and secret-scrubbed by the manager.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.mcp.manager_errors import (
    McpError,
    McpServerNotFoundError,
    McpServerNotRunningError,
)

router = APIRouter()


class McpOAuthAuthorizeBody(BaseModel):
    """Request body for one interactive PKCE authorization attempt."""

    model_config = {"extra": "forbid"}

    open_browser: bool = True
    scope: str | None = Field(default=None, max_length=2000)
    timeout_seconds: float = Field(default=300.0, ge=10.0, le=900.0)


class McpWorkspaceTrustBody(BaseModel):
    model_config = {"extra": "forbid"}

    workspace: str = Field(min_length=1, max_length=4096)
    trusted: bool


def _manager(services: AppServices) -> Any:
    manager = getattr(services, "mcp_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="MCP manager 未接线")
    return manager


def _looks_like_auth_failure(exc: BaseException) -> bool:
    from atlas.mcp.auth_hints import looks_like_auth_failure

    payload = exc.as_dict() if isinstance(exc, McpError) else {}
    return looks_like_auth_failure(f"{exc} {payload}")


async def _emit_oauth_required(
    services: AppServices, server_name: str, exc: BaseException,
) -> None:
    """Tell the renderer that this server needs an interactive authorization."""
    if not _looks_like_auth_failure(exc):
        return
    from atlas.api.live_events import broadcast_event
    from atlas.mcp.auth_hints import oauth_paths, scrubbed_detail

    authorize_path, status_path = oauth_paths(server_name)
    await broadcast_event(services, "mcp.oauth.required", {
        "server": server_name,
        "reason": str(getattr(exc, "code", "") or type(exc).__name__),
        "detail": scrubbed_detail(exc),
        "authorize_path": authorize_path,
        "status_path": status_path,
    })


def _error(exc: McpError) -> HTTPException:
    if isinstance(exc, McpServerNotFoundError):
        return HTTPException(status_code=404, detail=exc.as_dict())
    if isinstance(exc, McpServerNotRunningError):
        return HTTPException(status_code=409, detail=exc.as_dict())
    return HTTPException(status_code=502, detail=exc.as_dict())


#: States where the manager has a failure record worth classifying. A running
#: or starting server never carries the diagnostic fields.
_FAILURE_STATES = frozenset(
    {
        "failed",
        "error",
        "unreachable",
        "auth-needed",
        "auth_needed",
        "authorization_required",
        "needs_authorization",
    }
)


def _failure_evidence(server: Mapping[str, Any]) -> Any:
    """Pick the most specific already-scrubbed failure record for one server."""
    error = server.get("error")
    if isinstance(error, Mapping) and error:
        return error
    registration_error = server.get("registration_error")
    if isinstance(registration_error, Mapping) and registration_error:
        return registration_error
    stats = server.get("stats")
    if isinstance(stats, Mapping):
        message = stats.get("last_error")
        if message:
            return {"message": message, "code": stats.get("last_error_code")}
    message = server.get("last_error")
    if message:
        return {"message": message}
    return None


def _with_failure_diagnostics(server: Mapping[str, Any]) -> dict[str, Any]:
    """Add ``failure_kind``/``request_id``/``detail`` only for failed servers.

    The manager keeps only scrubbed error payloads on its records, so this is
    classification over safe data, not over credentials. ``failure_fields``
    applies a second content-based scrub and bounds ``detail`` to 500 chars.
    """
    row = dict(server)
    if str(row.get("state") or "").casefold() not in _FAILURE_STATES:
        return row
    from atlas.mcp.diagnostics import failure_fields

    row.update(failure_fields(_failure_evidence(row)))
    return row


def _status_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a manager status snapshot with per-server diagnostics attached."""
    status = dict(payload)
    servers = status.get("servers")
    if isinstance(servers, list):
        status["servers"] = [
            _with_failure_diagnostics(server) if isinstance(server, Mapping) else server
            for server in servers
        ]
    return status


@router.get("/api/mcp/manager/servers")
async def list_mcp_servers(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """List every managed server with its state and counters."""
    manager = _manager(services)
    status = _status_payload(manager.status())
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
    return _status_payload(_manager(services).status())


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
        return _with_failure_diagnostics(manager.status_for(name))
    except McpError as exc:
        raise _error(exc) from exc


@router.get("/api/mcp/manager/servers/{name}/workspace-trust")
async def get_mcp_workspace_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    workspace: str = Query(..., min_length=1, max_length=4096),
) -> dict[str, Any]:
    """Return the project's informational trust decision for this server."""
    manager = _manager(services)
    _server_spec(manager, name)
    from atlas.api.workspace_trust_settings_router import get_workspace_mcp_trust

    return await get_workspace_mcp_trust(root=workspace, server_key=name)


@router.put("/api/mcp/manager/servers/{name}/workspace-trust")
async def set_mcp_workspace_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    body: McpWorkspaceTrustBody,
) -> dict[str, Any]:
    """Record per-workspace consent without starting or blocking the server."""
    manager = _manager(services)
    _server_spec(manager, name)
    from atlas.api.workspace_trust_settings_router import set_workspace_mcp_trust

    return await set_workspace_mcp_trust(
        root=body.workspace, server_key=name, trusted=body.trusted,
    )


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
        await _emit_oauth_required(services, name, exc)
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
        await _emit_oauth_required(services, name, exc)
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


# ---------------------------------------------------------------------------
# W9-1: interactive OAuth 2.1 / PKCE management
# ---------------------------------------------------------------------------


def _server_spec(manager: Any, name: str) -> Any:
    getter = getattr(manager, "get_server", None)
    spec = getter(name) if callable(getter) else None
    if spec is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "mcp.server_not_found", "message": f"未知 MCP server: {name}"},
        )
    return spec


@router.post("/api/mcp/servers/{name}/oauth/authorize")
async def authorize_mcp_server_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    body: McpOAuthAuthorizeBody | None = None,
) -> dict[str, Any]:
    """Start the PKCE loopback flow and return the authorization URL.

    The route returns while the browser handshake is still pending; poll
    ``GET .../oauth/status`` for the outcome. Tokens are written only to the
    local credential store and never appear in this response.
    """
    manager = _manager(services)
    spec = _server_spec(manager, name)
    payload = body or McpOAuthAuthorizeBody()
    from atlas.mcp.oauth_service import McpOAuthError, authorize_server

    try:
        return await authorize_server(
            name,
            str(getattr(spec, "url", "") or ""),
            scope=payload.scope or getattr(spec, "oauth_scope", None),
            open_browser=payload.open_browser,
            timeout=payload.timeout_seconds,
        )
    except McpOAuthError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.detail},
        ) from exc


@router.get("/api/mcp/servers/{name}/oauth/status")
async def mcp_oauth_status_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Authorization state. Never returns token material."""
    manager = _manager(services)
    _server_spec(manager, name)
    from atlas.mcp.oauth_service import oauth_status

    return oauth_status(name)


@router.delete("/api/mcp/servers/{name}/oauth/token")
async def revoke_mcp_oauth_token_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Delete the local grant record so the next connect requires reauth."""
    manager = _manager(services)
    _server_spec(manager, name)
    from atlas.mcp.oauth_service import revoke_tokens

    return {"server": name, "revoked": revoke_tokens(name)}


@router.delete("/api/mcp/servers/{name}/oauth/pending")
async def cancel_mcp_oauth_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    """Cancel the loopback authorization that is awaiting a browser callback."""
    _server_spec(_manager(services), name)
    from atlas.mcp.oauth_service import cancel_pending

    return {"server": name, "cancelled": await cancel_pending(name)}
