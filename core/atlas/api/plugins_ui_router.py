"""Plugin UI surface routes.

``GET /api/plugins/ui-surfaces`` projects every installed plugin's
``ui.surfaces`` declaration with an availability verdict (plugin enabled,
entry confined to the plugin root, entry within the HTML size limit) and the
per-surface ``server`` binding the page bridge uses to scope MCP calls.

``GET /api/plugins/ui-surfaces/resolve`` resolves a tool-result
``_meta.ui.resourceUri`` to the surface that should be rendered inline in the
conversation. ``POST /api/plugins/{name}/ui/{surface_id}/instances`` and the
``/api/plugins/ui-surface-instances`` routes implement the
``availability: "session"`` lifecycle: one bounded instance per open tool call
and several instances of the same surface per conversation.

``GET /api/plugins/{name}/ui/{surface_id}`` serves one entry as
``text/html`` with ``no-store`` and a strict CSP. The page is rendered by the
desktop in a sandboxed iframe. This router only serves documents; page-initiated
tool calls are proxied by the host to ``/api/mcp/apps/tools/call`` after the
plugin's declared MCP server is resolved, and never execute inside the frame.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.plugins.storage import PluginStorageError
from atlas.plugins.ui_surfaces import (
    MAX_RESOURCE_URI,
    MAX_SESSION_ID,
    MAX_TOOL_CALL_ID,
    SurfaceError,
    SurfaceInstanceLimitError,
    SurfaceNotFoundError,
    SurfaceOutsideRootError,
    SurfaceSessionError,
    SurfaceSessionRegistry,
    SurfaceTooLargeError,
    extract_tool_result_ui_meta,
    load_manifest,
    match_surface_for_ui_meta,
    parse_ui_surfaces,
    read_surface_html,
    surface_status,
)

router = APIRouter()

#: The page is untrusted plugin content. Inline script/style are the only
#: execution primitives the ZCode page SDKs need; network, frames, forms and
#: base-URL rewriting stay closed. Data/blob URLs cover bundled fonts/images.
SURFACE_CSP = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src data:; "
    "font-src data:; "
    "media-src data:; "
    "connect-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)


def _service(name: str, services: AppServices) -> Any:
    """Resolve an optional service: per-app container first, then the server module."""
    value = getattr(services, name, None)
    if value is None:
        import atlas.server

        value = getattr(atlas.server, name, None)
    return value


def _surface_url(plugin_name: str, surface_id: str) -> str:
    return f"/api/plugins/{plugin_name}/ui/{surface_id}"


def _bound_servers(surface: dict[str, Any]) -> list[str]:
    raw = surface.get("server")
    items = raw if isinstance(raw, list) else [raw]
    return [item.strip() for item in items if isinstance(item, str) and item.strip()]


def _mcp_service(services: AppServices) -> Any:
    return _service("mcp_manager", services) or _service("mcp_client", services)


def _has_mcp_page(surface: dict[str, Any], services: AppServices) -> bool:
    """A ZCode surface can be served by its MCP server instead of a local file."""
    uri = surface.get("resourceUri")
    return (
        isinstance(uri, str)
        and uri.startswith("ui://")
        and bool(_bound_servers(surface))
        and _mcp_service(services) is not None
    )


class SurfaceInstanceRequest(BaseModel):
    """Open one ``availability: "session"`` page instance."""

    session_id: str = Field(min_length=1, max_length=MAX_SESSION_ID)
    tool_call_id: str = Field(default="", max_length=MAX_TOOL_CALL_ID)
    resource_uri: str = Field(default="", max_length=MAX_RESOURCE_URI)


#: Live session page handles are per-app process state, bounded by the
#: registry itself. They hold no content, only ids and timestamps.
_SURFACE_INSTANCES = SurfaceSessionRegistry()


def get_surface_instance_registry() -> SurfaceSessionRegistry:
    """Return the process-wide session-surface registry (tests may reset it)."""
    return _SURFACE_INSTANCES


def reset_surface_instances() -> None:
    _SURFACE_INSTANCES.reset()


def _surface_row(
    plugin: dict[str, Any], status: dict[str, Any], services: AppServices,
) -> dict[str, Any]:
    """Project one parsed surface + availability into the API row shape."""
    name = str(plugin.get("name") or "")
    enabled = bool(plugin.get("enabled"))
    mcp_page = _has_mcp_page(status, services)
    available = enabled and (bool(status.get("available")) or mcp_page)
    if not enabled:
        reason = "插件已停用"
    elif not status.get("available") and not mcp_page:
        reason = str(status.get("reason") or "entry 不可用")
    else:
        reason = ""
    return {
        "plugin": name,
        "plugin_title": str(plugin.get("display_name") or name),
        "enabled": enabled,
        "id": status["id"],
        "title": status["title"],
        "titleI18n": status.get("titleI18n") or {},
        "entry": status["entry"],
        "resourceUri": status["resourceUri"],
        "server": status.get("server") or [],
        "available": available,
        "reason": reason,
        "size": status.get("size"),
        "url": _surface_url(name, str(status["id"])),
        "source": "entry" if status.get("available") else ("mcp" if mcp_page else "none"),
        "availability": status.get("availability") or "",
        "icon": status.get("icon") if isinstance(status.get("icon"), str) else "",
    }


def _plugin_surface_rows(plugin: dict[str, Any], services: AppServices) -> list[dict[str, Any]]:
    name = str(plugin.get("name") or "")
    root = Path(str(plugin.get("path") or ""))
    if not name or not root.is_dir():
        return []
    manifest = load_manifest(root)
    return [
        _surface_row(plugin, surface_status(root, surface), services)
        for surface in parse_ui_surfaces(manifest, name)
    ]


def _find_surface_definition(
    plugins: list[dict[str, Any]], name: str, surface_id: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    plugin = _find_plugin(plugins, name)
    if plugin is None:
        return None
    root = Path(str(plugin.get("path") or ""))
    if not root.is_dir():
        return None
    surface = next(
        (item for item in parse_ui_surfaces(load_manifest(root), name) if item["id"] == surface_id),
        None,
    )
    return (plugin, surface) if surface is not None else None


def _resource_html(payload: Any) -> str:
    """Pick the first HTML text content out of an MCP ``resources/read`` result."""
    if not isinstance(payload, dict):
        return ""
    contents = payload.get("contents")
    if not isinstance(contents, list):
        return ""
    for item in contents:
        if not isinstance(item, dict):
            continue
        mime = str(item.get("mimeType") or item.get("mime_type") or "")
        text = item.get("text")
        if not isinstance(text, str):
            continue
        if mime and not mime.lower().startswith("text/html"):
            continue
        if len(text.encode("utf-8")) > 2 * 1024 * 1024:
            continue
        if not mime and "<html" not in text[:2048].lower():
            continue
        return text
    return ""


async def _read_mcp_surface(services: AppServices, surface: dict[str, Any]) -> str:
    """Read a ``ui://`` page from one of the surface's bound MCP servers."""
    manager = _mcp_service(services)
    uri = surface.get("resourceUri")
    if manager is None or not isinstance(uri, str) or not uri.startswith("ui://"):
        return ""
    reader = getattr(manager, "read_resource", None)
    if not callable(reader):
        return ""
    for server in _bound_servers(surface):
        try:
            payload = reader(server, uri)
            if hasattr(payload, "__await__"):
                payload = await payload
        except Exception:  # noqa: BLE001 - another bound server may still serve the page
            continue
        html = _resource_html(payload)
        if html:
            return html
    return ""


def _find_plugin(plugins: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((plugin for plugin in plugins if str(plugin.get("name")) == name), None)


@router.get("/api/plugins/ui-surfaces")
async def list_plugin_ui_surfaces(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """List declared side panels with plugin name, id, title, server binding and availability."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"surfaces": []}
    try:
        plugins = plugin_runtime.discover(workspace)
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    rows: list[dict[str, Any]] = []
    for plugin in plugins:
        if isinstance(plugin, dict):
            rows.extend(_plugin_surface_rows(plugin, services))
    return {"surfaces": rows}


@router.get("/api/plugins/ui-surfaces/resolve")
async def resolve_plugin_ui_surface(
    services: Annotated[AppServices, Depends(get_app_services)],
    resource_uri: str = Query(alias="resourceUri", min_length=1, max_length=MAX_RESOURCE_URI),
    plugin: str | None = Query(default=None),
    server: str | None = Query(default=None),
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """Resolve one tool-result ``_meta.ui.resourceUri`` to a renderable surface.

    The conversation host receives only the resource URI from the tool result.
    This route scans the same manifests as the list route and returns both the
    normalised UI metadata and the matching surface row, so the renderer never
    has to guess which plugin owns a page.
    """
    meta = extract_tool_result_ui_meta({"ui": {"resourceUri": resource_uri}})
    if meta is None:
        raise HTTPException(status_code=422, detail="resourceUri 必须是有效的 ui:// 页面地址")
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        return {"meta": meta, "surface": None}
    try:
        plugins = plugin_runtime.discover(workspace)
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    for candidate in plugins:
        if not isinstance(candidate, dict):
            continue
        name = str(candidate.get("name") or "")
        root = Path(str(candidate.get("path") or ""))
        if not name or not root.is_dir():
            continue
        parsed = parse_ui_surfaces(load_manifest(root), name)
        matched = match_surface_for_ui_meta(
            parsed, meta, plugin=name, server=str(server or ""),
        )
        if matched is None:
            continue
        status = surface_status(root, matched)
        return {
            "meta": meta,
            "surface": _surface_row(candidate, status, services),
        }
    return {"meta": meta, "surface": None}


@router.post("/api/plugins/{name}/ui/{surface_id}/instances")
async def open_plugin_ui_surface_instance(
    name: str,
    surface_id: str,
    payload: Annotated[SurfaceInstanceRequest, Body()],
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> dict[str, Any]:
    """Open one session-scoped page instance for a conversation/tool call."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件运行时不可用")
    try:
        plugins = plugin_runtime.discover(workspace)
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    found = _find_surface_definition(plugins, name, surface_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"插件页面不存在: {surface_id}")
    plugin, surface = found
    if not plugin.get("enabled"):
        raise HTTPException(status_code=409, detail=f"插件已停用: {name}")
    if str(surface.get("availability") or "") != "session":
        raise HTTPException(
            status_code=409,
            detail="该插件页面不是会话级页面（availability 不是 session）",
        )
    try:
        instance = _SURFACE_INSTANCES.open(
            plugin=name,
            surface_id=surface_id,
            session_id=payload.session_id,
            tool_call_id=payload.tool_call_id,
            resource_uri=payload.resource_uri or str(surface.get("resourceUri") or ""),
        )
    except SurfaceInstanceLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except SurfaceSessionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"instance": instance}


@router.get("/api/plugins/ui-surface-instances")
async def list_plugin_ui_surface_instances(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str = Query(min_length=1, max_length=MAX_SESSION_ID),
) -> dict[str, Any]:
    """List live session-scoped page instances for one conversation."""
    del services  # The registry is process state; plugin availability was checked at open.
    try:
        instances = _SURFACE_INSTANCES.list(session_id)
    except SurfaceSessionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"instances": instances}


@router.post("/api/plugins/ui-surface-instances/{instance_id}/touch")
async def touch_plugin_ui_surface_instance(
    instance_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str = Query(min_length=1, max_length=MAX_SESSION_ID),
) -> dict[str, Any]:
    """Keep one live page instance alive while its pane remains mounted."""
    del services
    try:
        instance = _SURFACE_INSTANCES.touch(instance_id, session_id)
    except SurfaceSessionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"instance": instance}


@router.delete("/api/plugins/ui-surface-instances/{instance_id}")
async def close_plugin_ui_surface_instance(
    instance_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str = Query(min_length=1, max_length=MAX_SESSION_ID),
) -> dict[str, Any]:
    """Close one session-scoped page instance (idempotent)."""
    del services
    try:
        closed = _SURFACE_INSTANCES.close(instance_id, session_id)
    except SurfaceSessionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"closed": closed}


@router.delete("/api/plugins/ui-surface-instances")
async def close_plugin_ui_session_instances(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str = Query(min_length=1, max_length=MAX_SESSION_ID),
) -> dict[str, Any]:
    """Close every session-scoped page instance when its conversation closes."""
    del services
    try:
        closed = _SURFACE_INSTANCES.close_session(session_id)
    except SurfaceSessionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"closed": closed}


@router.get("/api/plugins/{name}/ui/{surface_id}")
async def get_plugin_ui_surface(
    name: str,
    surface_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = Query(default=None),
) -> Response:
    """Serve one manifest surface as a sandbox-ready HTML document."""
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件运行时不可用")
    try:
        plugins = plugin_runtime.discover(workspace)
    except PluginStorageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    plugin = _find_plugin(plugins, name)
    if plugin is None:
        raise HTTPException(status_code=404, detail=f"插件不存在: {name}")
    if not plugin.get("enabled"):
        raise HTTPException(status_code=409, detail=f"插件已停用: {name}")

    root = Path(str(plugin.get("path") or ""))
    surfaces = parse_ui_surfaces(load_manifest(root), name)
    surface = next((item for item in surfaces if item["id"] == surface_id), None)
    if surface is None:
        raise HTTPException(status_code=404, detail=f"插件页面不存在: {surface_id}")

    try:
        html = read_surface_html(root, str(surface.get("entry") or ""))
    except SurfaceNotFoundError:
        # ZCode UI pages normally live in the plugin's MCP server as a
        # ``ui://`` resource, not on disk. Fall back to the declared server
        # before declaring the surface missing.
        html = await _read_mcp_surface(services, surface)
        if not html:
            raise HTTPException(
                status_code=404,
                detail=f"插件页面既没有本地入口，也无法从 MCP 服务器读取: {surface_id}",
            )
    except SurfaceOutsideRootError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SurfaceTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except SurfaceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return Response(
        content=html,
        media_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": SURFACE_CSP,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


__all__ = [
    "SURFACE_CSP",
    "SurfaceInstanceRequest",
    "get_surface_instance_registry",
    "reset_surface_instances",
    "router",
]
