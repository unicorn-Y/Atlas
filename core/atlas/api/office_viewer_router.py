"""HTTP surface for the workspace document session / viewer service.

Mounted under ``/api/office/viewer`` by :mod:`atlas.api.office_router`. The
router is transport only: every operation is a thin call into
:mod:`atlas.office.document_service` so tests can drive the service directly.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import APIRouter, HTTPException

from atlas.office import document_service

router = APIRouter(prefix="/viewer", tags=["office-viewer"])


def _call(function: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return function(*args, **kwargs)
    except document_service.DocumentServiceError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


def _required(body: dict[str, Any], key: str, kind: type = str) -> Any:
    value = body.get(key)
    if not isinstance(value, kind) or (isinstance(value, str) and not value.strip()):
        raise HTTPException(status_code=422, detail=f"{key} is required")
    return value


@router.post("/open")
async def open_document(body: dict[str, Any]) -> dict[str, Any]:
    """Open (or reuse) a workspace document session and return its outline."""
    root = _required(body, "root")
    path = _required(body, "path")
    viewer_id = body.get("viewer_id", "default")
    if not isinstance(viewer_id, str) or not viewer_id.strip():
        raise HTTPException(status_code=422, detail="viewer_id must be a non-empty string")
    return _call(document_service.open_document, root, path, viewer_id)


@router.post("/read")
async def read_document(body: dict[str, Any]) -> dict[str, Any]:
    """Read one base64 chunk (at most 4 MiB) with a continuation token."""
    document_id = body.get("document_id")
    token = body.get("token")
    if not isinstance(document_id, (str, type(None))) or not isinstance(token, (str, type(None))):
        raise HTTPException(status_code=422, detail="document_id and token must be strings")
    offset = body.get("offset", 0)
    max_bytes = body.get("max_bytes", document_service.CHUNK_BYTES)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise HTTPException(status_code=422, detail="offset must be a non-negative integer")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise HTTPException(status_code=422, detail="max_bytes must be a positive integer")
    return _call(document_service.read_chunk, document_id, offset=offset, max_bytes=max_bytes, token=token)


@router.post("/text")
async def read_text(body: dict[str, Any]) -> dict[str, Any]:
    """Read the 24 KiB text window beginning at an anchor."""
    document_id = _required(body, "document_id")
    anchor = body.get("anchor")
    if anchor is not None and not isinstance(anchor, str):
        raise HTTPException(status_code=422, detail="anchor must be a string")
    max_chars = body.get("max_chars", document_service.TEXT_BUDGET_CHARS)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise HTTPException(status_code=422, detail="max_chars must be an integer")
    return _call(document_service.read_text, document_id, anchor=anchor, max_chars=max_chars)


@router.post("/search")
async def search_document(body: dict[str, Any]) -> dict[str, Any]:
    """Search parsed text and return anchor-tagged snippets."""
    document_id = _required(body, "document_id")
    query = _required(body, "query")
    limit = body.get("limit", 20)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise HTTPException(status_code=422, detail="limit must be an integer")
    return _call(document_service.search_document, document_id, query, limit=limit)


@router.post("/show")
async def show_in_viewer(body: dict[str, Any]) -> dict[str, Any]:
    """Point a viewer session at an anchor and return the view state."""
    document_id = _required(body, "document_id")
    viewer_id = body.get("viewer_id", "default")
    anchor = body.get("anchor")
    revision = body.get("revision")
    for name, value in (("viewer_id", viewer_id), ("anchor", anchor), ("revision", revision)):
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{name} must be a string")
    return _call(document_service.show_in_viewer, viewer_id, document_id, anchor=anchor, revision=revision)


@router.get("/view")
async def get_view(viewer_id: str = "default", document_id: str | None = None) -> dict[str, Any]:
    """Return the current viewer state (optionally check it belongs to a document)."""
    return _call(document_service.get_view, viewer_id, document_id)


@router.post("/report")
async def report_view(body: dict[str, Any]) -> dict[str, Any]:
    """Record the user's current anchor/page/selection from the viewer panel."""
    document_id = _required(body, "document_id")
    viewer_id = body.get("viewer_id", "default")
    anchor = body.get("anchor")
    selection = body.get("selection")
    page = body.get("page")
    for name, value in (("viewer_id", viewer_id), ("anchor", anchor), ("selection", selection)):
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=422, detail=f"{name} must be a string")
    if page is not None and (isinstance(page, bool) or not isinstance(page, int) or page <= 0):
        raise HTTPException(status_code=422, detail="page must be a positive integer")
    return _call(document_service.report_view, viewer_id, document_id, anchor=anchor, page=page, selection=selection)


@router.post("/check")
async def check_document(body: dict[str, Any]) -> dict[str, Any]:
    """Detect external modification of an open document."""
    document_id = _required(body, "document_id")
    return _call(document_service.check_document, document_id)


@router.post("/save")
async def save_document(body: dict[str, Any]) -> dict[str, Any]:
    """Save binary document bytes with base-revision conflict detection."""
    root = _required(body, "root")
    path = _required(body, "path")
    encoded = _required(body, "data_base64")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail="data_base64 is not valid base64") from exc
    base_revision = body.get("base_revision")
    if base_revision is not None and not isinstance(base_revision, str):
        raise HTTPException(status_code=422, detail="base_revision must be a string")
    return _call(document_service.save_document, root, path, data, base_revision=base_revision,
                 create=bool(body.get("create", False)))


@router.get("/documents")
async def list_documents(viewer_id: str = "default") -> dict[str, Any]:
    """List parsed document sessions in this process."""
    return _call(document_service.list_documents, viewer_id)
