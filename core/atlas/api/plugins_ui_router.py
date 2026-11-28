"""Plugin UI surface routes.

``GET /api/plugins/ui-surfaces`` projects every installed plugin's
``ui.surfaces`` declaration with an availability verdict (plugin enabled,
entry confined to the plugin root, entry within the HTML size limit) and the
per-surface ``server`` binding the page bridge uses to scope MCP calls.

``GET /api/plugins/{name}/ui/{surface_id}`` serves one entry as
``text/html`` with ``no-store`` and a strict CSP. The page is rendered by the
desktop in a sandboxed iframe. This router only serves documents; page-initiated
tool calls are proxied by the host to ``/api/mcp/apps/tools/call`` after the
plugin's declared MCP server is resolved, and never execute inside the frame.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.plugins.storage import PluginStorageError
from atlas.plugins.ui_surfaces import (
    SurfaceError,
    SurfaceNotFoundError,
    SurfaceOutsideRootError,
    SurfaceTooLargeError,
    load_manifest,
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
        if not isinstance(plugin, dict):
            continue
        name = str(plugin.get("name") or "")
        root = Path(str(plugin.get("path") or ""))
        if not name or not root.is_dir():
            continue
        manifest = load_manifest(root)
        enabled = bool(plugin.get("enabled"))
        for surface in parse_ui_surfaces(manifest, name):
            status = surface_status(root, surface)
            mcp_page = _has_mcp_page(surface, services)
            available = enabled and (bool(status.get("available")) or mcp_page)
            if not enabled:
                reason = "插件已停用"
            elif not status.get("available") and not mcp_page:
                reason = str(status.get("reason") or "entry 不可用")
            else:
                reason = ""
            rows.append({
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
                "availability": surface.get("availability") or "",
                "icon": surface.get("icon") if isinstance(surface.get("icon"), str) else "",
            })
    return {"surfaces": rows}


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


__all__ = ["SURFACE_CSP", "router"]
