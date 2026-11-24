"""Unified Agent presets, personas and tool presentation API.

Mounted at ``/api/presets`` by the integration commit. The surface is the only
place a client needs for capability sets: list/read, create/update, delete,
session switch, workspace binding, effective session resolution (model, mode,
tools, permissions, persona) and tool-call presentation.

Mutating endpoints require a trusted local caller: no ``Origin``/``Sec-Fetch-*``
(a local process), an allowed development origin, or the per-launch
``X-Atlas-Api-Token``. A cross-site browser request is rejected with 403 even
though the server is on loopback — presets can carry a permission ceiling and
must not be editable by an arbitrary page.

Error codes are uniform objects: ``{"code", "message", ...}`` with 404/409/422.
"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from atlas.config import get_config
from atlas.origin_guard import TOKEN_HEADER, is_trusted
from atlas.presets.presentation import present_tool_call
from atlas.presets.registry import (
    AgentPresetRegistry,
    PresetConflictError,
    PresetLockedError,
    PresetNotFoundError,
    PresetValidationError,
)

router = APIRouter(prefix="/api/presets", tags=["presets"])

_REGISTRIES: dict[str, AgentPresetRegistry] = {}
_REGISTRY_LOCK = threading.Lock()


def get_preset_registry() -> AgentPresetRegistry:
    """Process-wide registry for the configured data directory."""
    root = str(get_config().db_path.parent)
    with _REGISTRY_LOCK:
        registry = _REGISTRIES.get(root)
        if registry is None:
            registry = AgentPresetRegistry(get_config().db_path.parent)
            _REGISTRIES[root] = registry
        return registry


def require_trusted_local(request: Request) -> None:
    """Reject cross-site browser mutations; allow local processes and Atlas clients."""
    client_host = request.client.host if request.client else None
    if is_trusted(
        request.headers.get("origin"),
        request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
        client_host=client_host,
    ):
        return
    raise HTTPException(
        status_code=403,
        detail={
            "code": "preset_untrusted",
            "message": "presets can only be changed from Atlas or a local process",
        },
    )


def _error(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


class PersonaPayload(BaseModel):
    prefix: str = ""
    suffix: str = ""
    complete: bool = False
    include_runtime_context: bool = True


class PresetPayload(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    name: str = ""
    description: str = ""
    order: float | None = None
    capabilities: dict[str, Any] | None = None
    # Convenience form: capability keys at the top level when ``capabilities`` is absent.
    tools: dict[str, Any] | None = None
    skills: list[str] | None = None
    mcp_servers: list[str] | None = None
    plugins: list[str] | None = None
    model: str | None = None
    mode: str | None = None
    permission_ceiling: str = "full_access"
    persona: PersonaPayload | None = None
    default_model: dict[str, Any] | None = None


class BindSessionPayload(BaseModel):
    preset_id: str
    session_started: bool = False


class BindWorkspacePayload(BaseModel):
    workspace: str
    preset_id: str


class ResolvePayload(BaseModel):
    preset_id: str | None = None
    conversation_id: str | None = None
    session_read_only: bool = False
    session_permission_mode: str | None = None
    session_tool_allow: list[str] | None = None
    session_tool_deny: list[str] | None = None
    explicit_model: str | None = None
    explicit_mode: str | None = None
    mode_explicit: bool = False
    persona_variables: dict[str, Any] | None = None


class PresentationPayload(BaseModel):
    tool: str
    arguments: Any = None
    result: Any = None


def _lookup(registry: AgentPresetRegistry, preset_id: str):
    try:
        return registry.get(preset_id)
    except PresetNotFoundError as exc:
        raise _error(404, "preset_not_found", str(exc), preset_id=preset_id) from exc
    except (ValueError, TypeError) as exc:
        raise _error(422, "preset_invalid", str(exc)) from exc


@router.get("")
async def list_presets(
    registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    presets = registry.list()
    return {
        "default": registry.default_id,
        "count": len(presets),
        "presets": [preset.as_dict() for preset in presets],
    }


@router.get("/sessions/{conversation_id}")
async def get_session_preset(
    conversation_id: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    bound = registry.preset_for_session(conversation_id)
    return {
        "conversation_id": conversation_id,
        "preset_id": bound,
        "effective_preset_id": bound or registry.default_id,
    }


@router.get("/workspaces")
async def get_workspace_preset(
    workspace: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    return {"workspace": workspace, "preset_id": registry.preset_for_workspace(workspace)}


@router.get("/{preset_id}")
async def get_preset(
    preset_id: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    return _lookup(registry, preset_id).as_dict()


@router.post("", dependencies=[Depends(require_trusted_local)])
async def put_preset(
    payload: PresetPayload, response: Response,
    registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    existed = registry.find(payload.id) is not None
    body = payload.model_dump(exclude_none=True)
    if body.get("persona") is not None:
        body["persona"] = PersonaPayload(**body["persona"]).model_dump()
    try:
        preset = registry.put_user_preset(body)
    except PresetConflictError as exc:
        raise _error(409, "preset_conflict", str(exc), preset_id=payload.id) from exc
    except PresetValidationError as exc:
        raise _error(422, "preset_invalid", str(exc), preset_id=payload.id) from exc
    except ValueError as exc:
        raise _error(422, "preset_invalid", str(exc), preset_id=payload.id) from exc
    response.status_code = 200 if existed else 201
    return preset.as_dict()


@router.delete("/{preset_id}", dependencies=[Depends(require_trusted_local)])
async def delete_preset(
    preset_id: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    try:
        deleted = registry.delete_user_preset(preset_id)
    except PresetConflictError as exc:
        raise _error(409, "preset_conflict", str(exc), preset_id=preset_id) from exc
    except ValueError as exc:
        raise _error(422, "preset_invalid", str(exc), preset_id=preset_id) from exc
    if not deleted:
        raise _error(
            404, "preset_not_found", f"unknown agent preset: {preset_id}",
            preset_id=preset_id,
        )
    return {"deleted": True, "preset_id": preset_id}


@router.post("/sessions/{conversation_id}/bind", dependencies=[Depends(require_trusted_local)])
async def bind_session(
    conversation_id: str, payload: BindSessionPayload,
    registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    try:
        bound = registry.bind_session(
            conversation_id, payload.preset_id, session_started=payload.session_started,
        )
    except PresetLockedError as exc:
        raise _error(409, "preset_locked", str(exc), conversation_id=conversation_id) from exc
    except PresetNotFoundError as exc:
        raise _error(404, "preset_not_found", str(exc), preset_id=payload.preset_id) from exc
    except (PresetValidationError, ValueError) as exc:
        raise _error(422, "preset_invalid", str(exc)) from exc
    return {"conversation_id": conversation_id, "preset_id": bound}


@router.delete("/sessions/{conversation_id}/bind", dependencies=[Depends(require_trusted_local)])
async def unbind_session(
    conversation_id: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    return {"conversation_id": conversation_id, "unbound": registry.unbind_session(conversation_id)}


@router.post("/workspaces/bind", dependencies=[Depends(require_trusted_local)])
async def bind_workspace(
    payload: BindWorkspacePayload, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    try:
        bound = registry.bind_workspace(payload.workspace, payload.preset_id)
    except PresetNotFoundError as exc:
        raise _error(404, "preset_not_found", str(exc), preset_id=payload.preset_id) from exc
    except (PresetValidationError, ValueError) as exc:
        raise _error(422, "preset_invalid", str(exc), workspace=payload.workspace) from exc
    return {"workspace": payload.workspace, "preset_id": bound}


@router.delete("/workspaces/bind", dependencies=[Depends(require_trusted_local)])
async def unbind_workspace(
    workspace: str, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    return {"workspace": workspace, "unbound": registry.unbind_workspace(workspace)}


@router.post("/resolve")
async def resolve_session(
    payload: ResolvePayload, registry: AgentPresetRegistry = Depends(get_preset_registry),
) -> dict[str, Any]:
    try:
        resolution = registry.resolve_session(
            payload.preset_id,
            conversation_id=payload.conversation_id,
            session_read_only=payload.session_read_only,
            session_permission_mode=payload.session_permission_mode,
            session_tool_allow=payload.session_tool_allow,
            session_tool_deny=payload.session_tool_deny,
            explicit_model=payload.explicit_model,
            explicit_mode=payload.explicit_mode,
            mode_explicit=payload.mode_explicit,
            persona_variables=payload.persona_variables,
        )
    except PresetNotFoundError as exc:
        raise _error(404, "preset_not_found", str(exc), preset_id=payload.preset_id) from exc
    except (ValueError, TypeError) as exc:
        raise _error(422, "preset_invalid", str(exc)) from exc
    return resolution.as_dict()


@router.post("/tool-presentation")
async def tool_presentation(payload: PresentationPayload) -> dict[str, Any]:
    return present_tool_call(payload.tool, payload.arguments, payload.result)


__all__ = ["router", "get_preset_registry", "require_trusted_local"]
