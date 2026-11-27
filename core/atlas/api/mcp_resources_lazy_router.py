"""MCP resource routes with endpoint implementations imported on demand."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.mcp_resource_contract import (
    McpAppToolCallRequest,
    ResourceReadRequest,
    ResourceTemplateReadRequest,
)

router = APIRouter()


@router.get("/api/mcp/resources")
async def list_mcp_resources(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """List resources advertised by live sessions and expose current lifecycle state."""
    from atlas.api.mcp_resources_router import list_mcp_resources as handler

    return await handler(services)


@router.post("/api/mcp/resources/read")
async def read_mcp_resource(
    req: ResourceReadRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Read one URI that the selected connected server currently advertises."""
    from atlas.api.mcp_resources_router import read_mcp_resource as handler

    return await handler(req, services)


@router.get("/api/mcp/resource-templates")
async def list_mcp_resource_templates(
    services: Annotated[AppServices, Depends(get_app_services)],
    server_name: str | None = Query(default=None, max_length=256),
    cursor: str | None = Query(default=None, max_length=4096),
) -> dict[str, Any]:
    """List templates declared by connected MCP servers, one server page at a time."""
    from atlas.api.mcp_resources_router import list_mcp_resource_templates as handler

    return await handler(services, server_name=server_name, cursor=cursor)


@router.post("/api/mcp/resource-templates/read")
async def read_mcp_resource_template(
    req: ResourceTemplateReadRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Expand a declared MCP URI template and return its resource contents."""
    from atlas.api.mcp_resources_router import read_mcp_resource_template as handler

    return await handler(req, services)


@router.post("/api/mcp/apps/tools/call")
async def call_mcp_app_tool(
    req: McpAppToolCallRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Call one MCP server tool on behalf of an explicitly authorized app."""
    manager = getattr(services, "mcp_manager", None)
    if manager is None or not callable(getattr(manager, "call_tool", None)):
        raise HTTPException(status_code=503, detail="MCP runtime is unavailable.")
    try:
        result = await asyncio.wait_for(
            manager.call_tool(req.server_name, req.name, req.arguments), timeout=20.0,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="MCP App tool call timed out.") from exc
    except Exception as exc:  # manager errors are scrubbed by the MCP manager
        status = 404 if "unknown" in type(exc).__name__.lower() else 409
        detail = getattr(exc, "message", None) or str(exc) or "MCP App tool call failed."
        raise HTTPException(status_code=status, detail=str(detail)[:500]) from exc
    return {"server_name": req.server_name, "name": req.name, "result": result}
