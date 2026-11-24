"""HTTP surface for DeepSeek chat export import (``deepseek_data-*.zip``).

Entries:

* ``GET  /api/import/deepseek/limits`` -- upload bound the client checks first.
* ``POST /api/import/deepseek``       -- multipart ``file`` plus optional
  ``workspace`` (a directory) and ``project_id`` (attach every imported session
  to that project).

One import runs at a time per process: a second concurrent upload is refused
with HTTP 409 instead of interleaving SessionDB writes for the same target.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

log = logging.getLogger("atlas.api.deepseek_import")

router = APIRouter()

_IMPORT_LOCK = asyncio.Lock()


def _session_home() -> Path:
    from atlas.config import DATA_ROOT

    return DATA_ROOT / "engine"


def _limits() -> Any:
    from atlas.runtime.deepseek_export_import import ImportLimits

    try:
        from atlas.config import get_config

        raw = get_config().raw
    except (ImportError, OSError, ValueError):
        raw = {}
    section = raw.get("imports", {}).get("deepseek") if isinstance(raw, dict) else None
    return ImportLimits.from_config(section if isinstance(section, dict) else {})


@router.get("/api/import/deepseek/limits")
async def deepseek_import_limits() -> dict[str, Any]:
    """The limits this server enforces, so the client never uploads a doomed file."""
    limits = _limits()
    return {
        "maxUploadBytes": limits.max_upload_bytes,
        "maxSessions": limits.max_sessions,
        "maxEntryBytes": limits.max_entry_bytes,
        "maxTitleBytes": limits.max_title_bytes,
    }


async def _workspace_path(
    services: AppServices, workspace: str | None, project_id: str | None,
) -> Path | None:
    """Resolve the target directory from an explicit path or a project record."""
    if project_id:
        projects = getattr(services, "projects", None)
        if projects is None:
            raise HTTPException(status_code=503, detail="Projects service unavailable")
        getter = getattr(projects, "get", None)
        project = await getter(project_id) if callable(getter) else None
        path = getattr(project, "path", None) if project is not None else None
        if not path:
            raise HTTPException(status_code=404, detail="workspace-not-found")
        return Path(str(path)).expanduser().resolve()
    if workspace:
        path = Path(workspace).expanduser()
        if not path.is_dir():
            raise HTTPException(status_code=404, detail="workspace-not-found")
        return path.resolve()
    return None


async def _register_conversations(services: AppServices, sessions: list[dict[str, Any]]) -> None:
    """Create the sidebar metadata row for every imported SessionDB session.

    The transcript lives in SessionDB, but ``/api/conversations`` lists
    ``memory.conversations`` rows; without this mirror an imported session is
    readable only by id and never appears in the sidebar.
    """
    if not sessions:
        return
    memory = getattr(services, "memory", None)
    if memory is None:
        from atlas import server as _atlas_server

        memory = getattr(_atlas_server, "memory", None)
    if memory is None:
        log.warning("deepseek_import.memory_unbound")
        return
    for item in sessions:
        session_id = str(item.get("id") or "")
        if not session_id:
            continue
        title = str(item.get("title") or "DeepSeek 导入会话")
        workspace = item.get("workspace")
        try:
            await memory.save_conversation_metadata(session_id, title_hint=title)
            await memory.update_conversation(
                session_id, title=title,
                workspace=str(workspace) if workspace else None,
                source="deepseek-chat-export",
            )
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            log.warning("deepseek_import.metadata_failed", session=session_id, error=str(exc))


async def _attach(services: AppServices, project_id: str | None, session_ids: list[str]) -> None:
    if not project_id or not session_ids:
        return
    projects = getattr(services, "projects", None)
    attach = getattr(projects, "attach_conversation", None) if projects is not None else None
    if not callable(attach):
        return
    for session_id in session_ids:
        try:
            await attach(project_id, session_id)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            log.warning("deepseek_import.attach_failed", project=project_id, error=str(exc))


@router.post("/api/import/deepseek")
async def import_deepseek_export_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    file: Annotated[UploadFile, File()],
    workspace: Annotated[str | None, Form()] = None,
    project_id: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """Import one exported DeepSeek chat archive into Atlas sessions."""
    from atlas.runtime.deepseek_export_import import (
        ExportSourceError,
        import_deepseek_export,
    )

    limits = _limits()
    target = await _workspace_path(services, workspace, project_id)
    if _IMPORT_LOCK.locked():
        raise HTTPException(status_code=409, detail="busy")

    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        total = 0
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limits.max_upload_bytes:
                raise HTTPException(status_code=413, detail="too-large")
            spool.write(chunk)
        spool.seek(0)
        async with _IMPORT_LOCK:
            try:
                result = await asyncio.to_thread(
                    import_deepseek_export, spool,
                    home=_session_home(), workspace=target, limits=limits,
                )
            except ExportSourceError as exc:
                status = {
                    "too-large": 413,
                    "unreadable-archive": 400,
                    "workspace-not-found": 404,
                }.get(exc.reason, 422)
                raise HTTPException(status_code=status, detail=exc.reason) from exc
        await _register_conversations(services, result.get("sessions") or [])
        await _attach(services, project_id, result.get("sessionIds") or [])
        return result
    finally:
        spool.close()
        await file.close()