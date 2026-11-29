"""Projects, project sources and message search surface (``/api/projects, /api/web/extract, /api/search``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

import asyncio
import subprocess
import re
import uuid
from pathlib import Path

import httpx
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import DATA_ROOT, load_user_settings, save_user_settings
from atlas.project_settings import get_project_gateway_key, load_project_config, save_project_config, set_project_gateway_key
from atlas.diagnostic_alerts import record_alert
from atlas.diagnostic_alerts import _read as read_alerts
from atlas.session_projection.cursors import MAX_CURSOR_CHARS, SessionCursorError

router = APIRouter()


@router.get("/api/settings/project-context-budget")
async def get_project_context_budget() -> dict[str, int]:
    value = load_user_settings().get("project_context_token_budget", 1600)
    try: budget = min(12000, max(256, int(value)))
    except (TypeError, ValueError): budget = 1600
    return {"tokens": budget}


@router.put("/api/settings/project-context-budget")
async def put_project_context_budget(req: dict[str, Any]) -> dict[str, int]:
    try: budget = int(req.get("tokens"))
    except (TypeError, ValueError) as exc: raise HTTPException(status_code=422, detail="tokens must be an integer") from exc
    if not 256 <= budget <= 12000:
        raise HTTPException(status_code=422, detail="预算范围为 256 到 12000 tokens")
    settings = load_user_settings(); settings["project_context_token_budget"] = budget; save_user_settings(settings)
    return {"tokens": budget}


@router.get("/api/projects/{project_id}/context-status")
async def get_project_context_status(
    services: Annotated[AppServices, Depends(get_app_services)], project_id: str, root: str = "",
) -> dict[str, Any]:
    projects = services.projects or _server().projects
    data = await projects.get_sources(project_id)
    if data is None: raise HTTPException(status_code=404, detail="找不到这个项目。")
    documents: list[tuple[str, str]] = []
    if data.get("instructions"): documents.append(("项目指令", str(data["instructions"])))
    db = projects._require_db()
    cursor = await db.execute("SELECT s.title,f.path,f.text FROM project_source_fts f JOIN project_sources s ON s.id=f.source_id WHERE f.project_id=?", (project_id,))
    documents.extend((str(row["path"] or row["title"]), str(row["text"] or "")) for row in await cursor.fetchall())
    errors: list[dict[str, str]] = []
    if root and not root.startswith("ssh://"):
        try:
            workspace, _ = _server()._workspace_path(root)
            for rel in (".atlas/NOTES.md", "AGENTS.md", "CLAUDE.md"):
                path = workspace / rel
                if not path.exists(): continue
                try:
                    if path.stat().st_size > 256 * 1024: raise ValueError("文件超过 256 KiB")
                    documents.append((str(path), path.read_text(encoding="utf-8")))
                except (OSError, UnicodeError, ValueError) as exc:
                    errors.append({"file": str(path), "reason": str(exc)})
        except (OSError, ValueError): pass
    claims: dict[str, list[dict[str, str]]] = {}
    for source, content in documents:
        for line in content.splitlines():
            match = re.match(r"^\s*([^:：]{1,48})[:：]\s*(.{1,180})$", line)
            if match:
                key = re.sub(r"\s+", " ", match.group(1)).strip().lower()
                claims.setdefault(key, []).append({"source": source, "value": match.group(2).strip()})
    conflicts = [{"key": key, "claims": values} for key, values in claims.items() if len({item["value"] for item in values}) > 1]
    total = sum(len(source) + len(content) for source, content in documents)
    raw_budget = load_user_settings().get("project_context_token_budget", 1600)
    try: budget = min(12000, max(256, int(raw_budget)))
    except (TypeError, ValueError): budget = 1600
    prior_errors = [{"file": row.get("detail", ""), "reason": row.get("detail", "索引失败")}
                    for row in read_alerts() if row.get("category") == "project-index" and
                    str(row.get("dedupe_key", "")).startswith((f"project-index:{project_id}:", f"project-add:{project_id}:", f"project-refresh:{project_id}:"))]
    errors.extend(prior_errors)
    return {"conflicts": conflicts, "errors": errors, "budget": budget, "total_tokens": (total + 3) // 4,
            "sources": len(documents), "priority": ["项目指令", ".atlas/NOTES.md", "AGENTS.md / CLAUDE.md", "索引资料"]}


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


@router.post("/api/projects/draft-workspaces/{draft_id}")
async def allocate_draft_workspace(draft_id: str) -> dict[str, str]:
    """Idempotently allocate a stable local directory for a blank draft."""
    try:
        stable_id = str(uuid.UUID(draft_id))
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="draft_id must be a UUID") from exc
    path = DATA_ROOT / "draft-workspaces" / f"draft-{stable_id}"
    try:
        path.mkdir(parents=True, exist_ok=True)
        return {"workspace_path": str(path.resolve())}
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not allocate draft workspace") from exc


@router.get("/api/projects")
async def list_projects(
    services: Annotated[AppServices, Depends(get_app_services)],
    status: str | None = None,
    include_conversations: bool = Query(False),
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    items = []
    for project in await projects.list_projects(status):
        item = project.to_dict()
        if include_conversations:
            item["conversation_ids"] = await projects.list_conversations(project.project_id)
        items.append(item)
    return {"projects": items}


@router.get("/api/projects/{project_id}/settings")
async def get_project_settings(
    services: Annotated[AppServices, Depends(get_app_services)], project_id: str,
) -> dict[str, Any]:
    projects = services.projects or _server().projects
    project = await projects.get(project_id) if projects else None
    if project is None:
        raise HTTPException(status_code=404, detail="找不到这个项目。")
    return {
        "config": load_project_config(project_id),
        "api_key_configured": bool(get_project_gateway_key(project_id)),
        "credential_scope": f"project:{project_id}",
    }


@router.put("/api/projects/{project_id}/settings")
async def put_project_settings(
    services: Annotated[AppServices, Depends(get_app_services)], project_id: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    projects = services.projects or _server().projects
    project = await projects.get(project_id) if projects else None
    if project is None:
        raise HTTPException(status_code=404, detail="找不到这个项目。")
    current = load_project_config(project_id)
    if "active_skills" in request:
        active_skills = request["active_skills"]
        if (not isinstance(active_skills, list) or len(active_skills) > 8
                or any(not isinstance(name, str) or not name.strip() for name in active_skills)):
            raise HTTPException(status_code=422,
                                detail="项目技能必须是最多八个非空 Skill 名称")
        active_skills = list(dict.fromkeys(name.strip() for name in active_skills))
        skill_mgr = services.skill_mgr or getattr(_server(), "skill_mgr", None)
        if active_skills and skill_mgr is None:
            raise HTTPException(status_code=503, detail="Skill Manager 尚未就绪，暂时无法保存项目技能")
        missing = [name for name in active_skills if skill_mgr.get_skill(name) is None]
        if missing:
            raise HTTPException(status_code=422, detail=f"找不到项目技能：{'、'.join(missing)}")
        current["active_skills"] = active_skills
    for key in ("default_model", "gateway_base_url"):
        if key not in request:
            continue
        value = request[key]
        if not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{key} 必须是文本")
        if key == "gateway_base_url" and value and not value.strip().startswith(("http://", "https://")):
            raise HTTPException(status_code=422, detail="服务地址必须以 http:// 或 https:// 开头")
        if key == "default_model":
            model_mgr = services.model_mgr or _server().model_mgr
            if value and not any(str(item.get("id")) == value for item in model_mgr.list_models()):
                raise HTTPException(status_code=422, detail="默认模型必须来自已配置的模型列表")
    models = current.setdefault("models", {})
    if "default_model" in request:
        if request["default_model"]:
            models["default"] = request["default_model"]
        else:
            models.pop("default", None)
    if "gateway_base_url" in request:
        gateway = models.setdefault("gateway", {})
        value = request["gateway_base_url"].strip().rstrip("/")
        if value:
            gateway["base_url"] = value
        else:
            gateway.pop("base_url", None)
        if not gateway:
            models.pop("gateway", None)
    try:
        save_project_config(project_id, current)
        if request.get("clear_api_key") is True:
            set_project_gateway_key(project_id, None)
        elif "api_key" in request:
            set_project_gateway_key(project_id, str(request.get("api_key") or ""))
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"项目设置保存失败：{exc}") from exc
    return await get_project_settings(services, project_id)


@router.post("/api/projects", status_code=201)
async def create_project(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    workspace_path = str(req.get("workspace_path", "") or "").strip()
    roots_input = req.get("additional_roots", req.get("workspace_paths", []))
    workspace_paths = _validated_project_roots(roots_input)
    if workspace_path.startswith("ssh://"):
        from atlas.ssh import ssh_workspaces
        try:
            ssh_workspaces.parse_workspace(workspace_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"无效的 SSH 项目目录：{exc}") from exc
    elif workspace_path:
        root = Path(workspace_path).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise HTTPException(status_code=400, detail="workspace_path must be an existing absolute directory")
        workspace_path = str(root.resolve())
    try:
        project = await projects.create_project(
            str(req.get("name", "")),
            workspace_path=workspace_path,
            workspace_paths=workspace_paths,
            repo_url=str(req.get("repo_url", "") or ""),
            current_goal=str(req.get("current_goal", "") or ""),
            color=str(req.get("color", "") or ""),
            default_model=str(req.get("default_model", "") or ""),
            default_preset_id=str(req.get("default_preset_id", "") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return project.to_dict()


@router.post("/api/projects/import", status_code=201)
async def import_project(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Register an existing local directory without copying or changing its files."""
    projects = _service("projects", services)
    assert projects is not None
    raw_path = str(req.get("workspace_path") or "").strip()
    path = Path(raw_path)
    if not raw_path or not path.is_absolute() or not path.is_dir():
        raise HTTPException(status_code=400, detail="workspace_path must be an existing absolute directory")
    path = path.resolve()
    for existing in await projects.list_projects():
        if existing.workspace_path and Path(existing.workspace_path).resolve() == path:
            raise HTTPException(status_code=409, detail="workspace is already registered as a project")

    def origin_url() -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "remote", "get-url", "origin"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3, check=False,
            )
            return result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    try:
        project = await projects.create_project(
            str(req.get("name") or path.name),
            workspace_path=str(path),
            repo_url=await asyncio.to_thread(origin_url),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return project.to_dict()


@router.get("/api/projects/recently-closed")
async def recently_closed_projects(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    projects = _service("projects", services)
    assert projects is not None
    return {"projects": [project.to_dict() for project in await projects.list_projects("archived")]}


@router.get("/api/projects/management")
async def project_management(
    services: Annotated[AppServices, Depends(get_app_services)],
    include_archived: bool = Query(True),
) -> dict[str, Any]:
    """Cross-device project list with usage, missing-directory and idle facts.

    Deliberately a read-only projection: pin/status edits still go through
    ``PUT /api/projects/{id}`` and deletion through the store's own delete path,
    so the management view never becomes a second writer.
    """
    from atlas.projects.management import build_project_management_rows, summarize_management_rows

    projects_service = _service("projects", services)
    assert projects_service is not None
    memory = services.memory or _server().memory
    summaries: dict[str, Any] = {}
    if memory is not None:
        try:
            for conversation in await memory.list_conversations(limit=None):
                conversation_id = str(conversation.get("id") or "")
                if conversation_id:
                    summaries[conversation_id] = conversation
        except (OSError, ValueError, TypeError, RuntimeError):
            summaries = {}
    projects: list[dict[str, Any]] = []
    associations: dict[str, list[str]] = {}
    for project in await projects_service.list_projects():
        row = project.to_dict()
        if not include_archived and row.get("status") == "archived":
            continue
        projects.append(row)
        associations[str(row.get("project_id"))] = list(
            await projects_service.list_conversations(project.project_id)
        )
    rows = build_project_management_rows(projects, associations, summaries)
    return {
        "projects": rows,
        "summary": summarize_management_rows(rows),
        "idle_days": 90,
    }


@router.post("/api/projects/bulk-delete")
async def bulk_delete_projects(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Delete selected projects in one user action; per-id failures are reported."""
    projects_service = _service("projects", services)
    assert projects_service is not None
    raw_ids = req.get("project_ids")
    if not isinstance(raw_ids, list):
        raise HTTPException(status_code=422, detail="project_ids must be a list")
    project_ids = list(dict.fromkeys(str(item).strip() for item in raw_ids if str(item).strip()))
    if not project_ids:
        raise HTTPException(status_code=422, detail="project_ids must not be empty")
    memory_action = str(req.get("memory_action") or "archive")
    if memory_action not in {"delete", "global", "archive"}:
        raise HTTPException(status_code=422, detail="memory_action must be delete, global or archive")
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for project_id in project_ids:
        try:
            if await projects_service.get(project_id) is None:
                failed.append({"project_id": project_id, "error": "not_found"})
                continue
            if await projects_service.delete_project(project_id, memory_action=memory_action):
                deleted.append(project_id)
            else:
                failed.append({"project_id": project_id, "error": "not_deleted"})
        except (OSError, ValueError, TypeError, RuntimeError, KeyError) as exc:
            failed.append({"project_id": project_id, "error": str(exc)[:240]})
    return {"deleted": deleted, "failed": failed}


@router.get("/api/projects/{project_id}")
async def get_project(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str,
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    project = await projects.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    result = project.to_dict()
    result["conversation_ids"] = await projects.list_conversations(project_id)
    return result


@router.put("/api/projects/{project_id}")
async def update_project(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    if any(key in req for key in ("host", "host_id", "host_type", "workspace_host")):
        raise HTTPException(status_code=400, detail="project host identity is immutable")
    existing = await projects.get(project_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if "workspace_path" in req:
        raw_path = str(req.get("workspace_path") or "").strip()
        if raw_path.startswith("ssh://"):
            from atlas.ssh import ssh_workspaces
            try:
                ssh_workspaces.parse_workspace(raw_path)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效的 SSH 项目目录：{exc}") from exc
        elif raw_path:
            path = Path(raw_path).expanduser()
            if not path.is_absolute() or not path.is_dir():
                raise HTTPException(status_code=400, detail="workspace_path must be an existing absolute directory")
            req = {**req, "workspace_path": str(path.resolve())}
    if "additional_roots" in req and "workspace_paths" in req:
        raise HTTPException(status_code=400, detail="provide either additional_roots or workspace_paths, not both")
    if "additional_roots" in req:
        req = {**req, "workspace_paths": _validated_project_roots(req.pop("additional_roots"))}
    elif "workspace_paths" in req:
        req = {**req, "workspace_paths": _validated_project_roots(req.get("workspace_paths"))}
    try:
        project = await projects.update_project(project_id, **req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project.to_dict()


def _validated_project_roots(value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise HTTPException(status_code=400, detail="workspace_paths must be a list of directory paths")
    roots: list[str] = []
    for raw in value:
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith("ssh://"):
            from atlas.ssh import ssh_workspaces
            try:
                ssh_workspaces.parse_workspace(raw)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"无效的 SSH 项目目录：{exc}") from exc
            normalized = raw.rstrip("/")
        else:
            path = Path(raw).expanduser()
            if not path.is_absolute() or not path.is_dir():
                raise HTTPException(status_code=400, detail=f"项目目录必须是已存在的绝对目录：{raw}")
            normalized = str(path.resolve())
        if normalized not in roots:
            roots.append(normalized)
    return roots


@router.post("/api/projects/{project_id}/close")
async def close_project(
    services: Annotated[AppServices, Depends(get_app_services)], project_id: str,
) -> dict[str, Any]:
    projects = _service("projects", services)
    assert projects is not None
    project = await projects.update_project(project_id, status="archived")
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project.to_dict()


@router.post("/api/projects/{project_id}/reopen")
async def reopen_project(
    services: Annotated[AppServices, Depends(get_app_services)], project_id: str,
) -> dict[str, Any]:
    projects = _service("projects", services)
    assert projects is not None
    project = await projects.update_project(project_id, status="active")
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project.to_dict()


@router.delete("/api/projects/{project_id}")
async def delete_project(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str,
    memory_action: str = Query(..., description="delete, global, or archive project memories"),
) -> dict[str, str]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    try:
        deleted = await projects.delete_project(project_id, memory_action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"status": "ok", "project_id": project_id}


@router.get("/api/projects/{project_id}/memories")
async def project_memories(services: Annotated[AppServices, Depends(get_app_services)], project_id: str) -> dict[str, Any]:
    projects = _service("projects", services)
    rows = await projects.list_project_memories(project_id)
    if await projects.get(project_id) is None: raise HTTPException(404, "Project not found")
    return {"memories": rows}

@router.get("/api/projects/memories/global")
async def global_project_memories(services: Annotated[AppServices, Depends(get_app_services)], q: str = "") -> dict[str, Any]:
    projects = _service("projects", services)
    return {"memories": await projects.search_global_memories(q)}


@router.post("/api/projects/{project_id}/memories", status_code=201)
async def add_project_memory(services: Annotated[AppServices, Depends(get_app_services)], project_id: str, req: dict[str, Any]) -> dict[str, Any]:
    projects = _service("projects", services)
    try: return await projects.add_project_memory(project_id, str(req.get("text") or ""))
    except KeyError as exc: raise HTTPException(404, "Project not found") from exc
    except ValueError as exc: raise HTTPException(400, str(exc)) from exc


@router.post("/api/projects/{project_id}/memories/{memory_id}/move")
async def move_project_memory(services: Annotated[AppServices, Depends(get_app_services)], project_id: str, memory_id: str, req: dict[str, Any]) -> dict[str, Any]:
    projects = _service("projects", services)
    if not await projects.move_project_memory(memory_id, req.get("target_project_id")): raise HTTPException(404, "Memory not found")
    return {"status": "ok", "memory_id": memory_id}

@router.post("/api/projects/memories/global/{memory_id}/move/{project_id}")
async def move_global_project_memory(services: Annotated[AppServices, Depends(get_app_services)], memory_id: str, project_id: str) -> dict[str, Any]:
    projects = _service("projects", services)
    try: moved = await projects.move_global_memory(memory_id,project_id)
    except KeyError as exc: raise HTTPException(404,"Project not found") from exc
    if not moved: raise HTTPException(404,"Memory not found")
    return {"status":"ok","memory_id":memory_id}


@router.post("/api/projects/{project_id}/conversations", status_code=201)
async def attach_project_conversation(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, req: dict[str, Any],
) -> dict[str, str]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    conversation_id = str(req.get("conversation_id", ""))
    if not conversation_id:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    try:
        await projects.attach_conversation(project_id, conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "ok", "project_id": project_id, "conversation_id": conversation_id}


@router.delete("/api/projects/{project_id}/conversations/{conversation_id}")
async def detach_project_conversation(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, conversation_id: str,
) -> dict[str, str]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    project = await projects.get(project_id)
    if project and project.memory_scope == "project-only":
        raise HTTPException(status_code=409, detail="This project uses project-only memory; move the project to global memory before detaching conversations")
    if not await projects.detach_conversation(project_id, conversation_id):
        raise HTTPException(status_code=404, detail="Association not found")
    return {"status": "ok"}


@router.get("/api/projects/{project_id}/recall")
async def project_recall(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, query: str, limit: int = 8,
) -> dict[str, Any]:
    """Project-scoped raw session recall: project state + scoped session_search."""
    projects = _service("projects", services)
    assert projects is not None
    memory = _service("memory", services)
    assert memory is not None
    project = await projects.get(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    conversation_ids = await projects.list_conversations(project_id)
    results = await memory.session_search(
        query, limit=limit, conversation_ids=conversation_ids,
    )
    return {
        "project": project.to_dict(),
        "conversation_ids": conversation_ids,
        "results": results,
    }


@router.get("/api/projects/{project_id}/sources")
async def get_project_sources(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str,
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    result = await projects.get_sources(project_id)
    if result is None:
        raise HTTPException(status_code=404, detail="找不到这个项目。")
    return result


@router.put("/api/projects/{project_id}/sources/instructions")
async def put_project_source_instructions(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, req: dict[str, Any],
) -> dict[str, str]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    instructions = req.get("instructions", "")
    if not isinstance(instructions, str):
        raise HTTPException(status_code=400, detail="项目指令必须是文字。")
    try:
        if not await projects.set_source_instructions(project_id, instructions):
            raise HTTPException(status_code=404, detail="找不到这个项目。")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "project_id": project_id}


async def _extract_project_url(
    services: Annotated[AppServices, Depends(get_app_services)],
    url: str,
) -> dict[str, Any]:
    return await _server().extract_web(url)


@router.post("/api/web/extract")
async def extract_web_endpoint(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    url = req.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(status_code=400, detail="请提供网页或视频地址。")
    allow_local = req.get("allow_local", False)
    if not isinstance(allow_local, bool):
        raise HTTPException(status_code=400, detail="本机页面选项无效。")
    try:
        return await _server().extract_web(url, allow_local=allow_local)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="暂时无法读取这个网页。") from exc


@router.post("/api/projects/{project_id}/sources", status_code=201)
async def post_project_source(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    try:
        return await projects.add_source(
            project_id, str(req.get("kind", "")),
            title=str(req.get("title") or ""), path=req.get("path"),
            url=req.get("url"), text=req.get("text"),
            web_extractor=_extract_project_url,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="找不到这个项目。") from exc
    except ValueError as exc:
        record_alert("project-index", "项目资料索引失败", str(exc), target="project-sources", dedupe_key=f"project-add:{project_id}:{req.get('path') or req.get('title')}")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/projects/{project_id}/sources/{source_id}")
async def delete_project_source(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, source_id: str,
) -> dict[str, str]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    if not await projects.delete_source(project_id, source_id):
        raise HTTPException(status_code=404, detail="找不到这条项目资料。")
    return {"status": "deleted", "source_id": source_id}


@router.post("/api/projects/{project_id}/sources/{source_id}/refresh")
async def refresh_project_source(
    services: Annotated[AppServices, Depends(get_app_services)],
    project_id: str, source_id: str,
) -> dict[str, Any]:
    projects = services.projects
    if projects is None:
        from atlas import server as _atlas_server

        projects = _atlas_server.projects
    assert projects is not None
    try:
        result = await projects.refresh_source(
            project_id, source_id, web_extractor=_extract_project_url,
        )
    except ValueError as exc:
        record_alert("project-index", "项目资料重新索引失败", str(exc), target="project-sources", dedupe_key=f"project-refresh:{project_id}:{source_id}")
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="找不到这条项目资料。")
    return result


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

@router.get("/api/search")
async def search_messages(
    services: Annotated[AppServices, Depends(get_app_services)],
    q: str = Query(..., min_length=1, description="Search query"),
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None, max_length=MAX_CURSOR_CHARS),
) -> list[dict[str, Any]] | dict[str, Any]:
    """Full-text search across all messages."""
    memory = services.memory
    if memory is None:
        from atlas import server as _atlas_server

        memory = _atlas_server.memory
    assert memory is not None
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import search_session_message_page, search_session_messages

    home = DATA_ROOT / "engine"
    page = None
    if cursor is None:
        matches = await asyncio.to_thread(search_session_messages, home, q, limit=limit)
    else:
        try:
            page = await asyncio.to_thread(search_session_message_page, home, q, limit=limit, cursor=cursor)
        except SessionCursorError as error:
            status = 409 if error.code == "SESSION_QUERY_STALE_CURSOR" else 400
            raise HTTPException(status_code=status, detail={"code": error.code, "message": str(error)}) from error
        matches = page["items"]
    conversations = {
        str(item["id"]): item for item in await memory.list_conversations(limit=None)
    }
    items = [{
        **item,
        "title": conversations.get(item["conversation_id"], {}).get("title", ""),
        "snippet": item.get("snippet") or item.get("context", ""),
    } for item in matches]
    return {**page, "items": items} if page is not None else items
