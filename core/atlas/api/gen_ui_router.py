"""HTTP surface for in-conversation Gen UI / Visualize documents.

The renderer resolves a ``::visualize`` reference through this router, receives
a CSP-wrapped sandbox document plus the page's saved widget state, and later
persists state / requests a standalone export.  Route handlers are sync so the
filesystem work runs in FastAPI's threadpool (the normal pattern in Atlas).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from atlas.genui.assets import (
    VisualizeAssetError,
    asset_file,
    asset_manifest,
    assets_available,
)
from atlas.genui.contract import (
    GEN_UI_INLINE_DEFAULT_HEIGHT,
    GEN_UI_INLINE_MAX_HEIGHT,
    GEN_UI_STATE_MAX_BYTES,
    GenUiError,
    GenUiReference,
    validate_reference_payload,
)
from atlas.genui.runtime import GenUiRuntime, get_gen_ui_runtime

router = APIRouter(tags=["gen-ui"])


def register_gen_ui_router(app: Any) -> None:
    """One-line hookup for ``application.py``.

    ``application.py`` composes routers explicitly; add
    ``app.include_router(gen_ui_router)`` to the router tuple (and import this
    module), or call this helper from a startup extension.
    """

    app.include_router(router)

_WORKSPACE = Field(min_length=1, max_length=4096)
_SESSION = Field(min_length=1, max_length=512)


class GenUiReferencePayload(BaseModel):
    path: str
    title: str | None = None
    mode: str | None = None


class ResolveRequest(BaseModel):
    workspace_path: str = _WORKSPACE
    session_id: str = _SESSION
    workspace_identity: str | None = Field(default=None, max_length=4096)
    reference: GenUiReferencePayload
    dark: bool = False


class ResolvePathRequest(BaseModel):
    workspace_path: str = _WORKSPACE
    session_id: str = _SESSION
    workspace_identity: str | None = Field(default=None, max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    title: str | None = None
    mode: str | None = None
    dark: bool = False


class StatePutRequest(BaseModel):
    workspace_path: str = _WORKSPACE
    session_id: str = _SESSION
    workspace_identity: str | None = Field(default=None, max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    state: Any = None


class ProjectRequest(BaseModel):
    text: str = Field(max_length=2_000_000)
    completed: bool = True


class ExportRequest(BaseModel):
    workspace_path: str = _WORKSPACE
    path: str = Field(min_length=1, max_length=4096)
    title: str | None = None


class ContextRequest(BaseModel):
    workspace_path: str = _WORKSPACE
    session_id: str = _SESSION
    workspace_identity: str | None = Field(default=None, max_length=4096)


def _runtime() -> GenUiRuntime:
    return get_gen_ui_runtime()


def _reference(payload: GenUiReferencePayload | ResolvePathRequest) -> GenUiReference:
    return validate_reference_payload(
        {
            "path": payload.path,
            "title": payload.title,
            "mode": payload.mode,
        }
    )


def _raise(exc: GenUiError) -> None:
    raise HTTPException(status_code=getattr(exc, "status_code", 400), detail=str(exc))


@router.post("/api/gen-ui/resolve")
def resolve_document(payload: ResolveRequest | ResolvePathRequest) -> dict[str, Any]:
    try:
        reference = _reference(
            payload.reference if isinstance(payload, ResolveRequest) else payload
        )
        return _runtime().resolve(
            payload.workspace_path,
            payload.session_id,
            reference,
            payload.workspace_identity,
            payload.dark,
        )
    except GenUiError as exc:
        _raise(exc)
        raise  # unreachable; keeps type checkers honest


@router.get("/api/gen-ui/state")
def get_state(
    workspace_path: str = Query(min_length=1, max_length=4096),
    session_id: str = Query(min_length=1, max_length=512),
    path: str = Query(min_length=1, max_length=4096),
    workspace_identity: str | None = Query(default=None, max_length=4096),
) -> dict[str, Any]:
    try:
        state = _runtime().get_state(workspace_path, session_id, path, workspace_identity)
    except GenUiError as exc:
        _raise(exc)
        raise
    return {
        "path": path,
        "state": state
        if state is not None
        else {"modelContent": None, "privateContent": None},
    }


@router.get("/api/gen-ui/states")
def list_states(
    workspace_path: str = Query(min_length=1, max_length=4096),
    session_id: str = Query(min_length=1, max_length=512),
    workspace_identity: str | None = Query(default=None, max_length=4096),
) -> dict[str, Any]:
    try:
        entries = _runtime().list_states(workspace_path, session_id, workspace_identity)
    except GenUiError as exc:
        _raise(exc)
        raise
    return {"entries": entries}


@router.put("/api/gen-ui/state")
def put_state(payload: StatePutRequest) -> dict[str, Any]:
    try:
        state = _runtime().set_state(
            payload.workspace_path,
            payload.session_id,
            payload.path,
            payload.state,
            payload.workspace_identity,
        )
    except GenUiError as exc:
        _raise(exc)
        raise
    return {"path": payload.path, "state": state}


@router.post("/api/gen-ui/context")
def model_context(payload: ContextRequest) -> dict[str, Any]:
    try:
        entries = _runtime().model_context(
            payload.workspace_path,
            payload.session_id,
            payload.workspace_identity,
        )
    except GenUiError as exc:
        _raise(exc)
        raise
    return {"entries": entries}


@router.post("/api/gen-ui/project")
def project(payload: ProjectRequest) -> dict[str, Any]:
    """Expose the exact reference projection used by message rendering."""

    return {"parts": _runtime().project(payload.text, payload.completed)}


@router.post("/api/gen-ui/export")
def export_document(payload: ExportRequest) -> dict[str, Any]:
    try:
        reference = validate_reference_payload({"path": payload.path, "title": payload.title})
        return _runtime().export(payload.workspace_path, reference)
    except GenUiError as exc:
        _raise(exc)
        raise


@router.get("/api/gen-ui/assets")
def assets() -> dict[str, Any]:
    """List the bundled visualisation runtime and its pinned vendor builds."""

    return asset_manifest()


@router.get("/api/gen-ui/assets/{name}")
def asset(name: str) -> FileResponse:
    """Serve one bundled top-level asset (exact name, no traversal)."""

    try:
        path = asset_file(name)
    except VisualizeAssetError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    media = "text/html" if path.suffix == ".html" else (
        "text/css" if path.suffix == ".css" else "text/javascript"
    )
    return FileResponse(path, media_type=media, filename=path.name)


@router.get("/api/gen-ui/config")
def config() -> dict[str, Any]:
    """Small capability probe so non-desktop clients can feature-detect."""

    return {
        "supported": True,
        "stateMaxBytes": GEN_UI_STATE_MAX_BYTES,
        "height": {
            "default": GEN_UI_INLINE_DEFAULT_HEIGHT,
            "max": GEN_UI_INLINE_MAX_HEIGHT,
        },
        "modes": ["inline", "expanded", "wide"],
        "offlineAssets": assets_available(),
    }
