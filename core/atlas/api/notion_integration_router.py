"""Local Notion connector backed by an integration token in the secrets store.

The router exposes the Settings-panel seam (status/credential/health) and the
three operations the agent needs: search, read a page as markdown, and
append/create content. Responses never include the token; errors are mapped to
a fixed status set so the UI can distinguish "not configured" (503) from a bad
key (502) and a missing page (404).
"""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from atlas.connectors import notion

router = APIRouter(prefix="/api/integrations/notion", tags=["notion"])


class NotionSearchPayload(BaseModel):
    model_config = {"extra": "forbid"}

    query: str = Field(default="", max_length=2000)
    page_size: int = Field(default=20, ge=1, le=100)


class NotionAppendPayload(BaseModel):
    model_config = {"extra": "forbid"}

    markdown: str = Field(min_length=1, max_length=notion.MAX_MARKDOWN_CHARS)


class NotionCreatePayload(BaseModel):
    model_config = {"extra": "forbid"}

    parent_id: str = Field(min_length=1, max_length=128)
    parent_kind: str = Field(default="page_id", max_length=32)
    title: str = Field(min_length=1, max_length=200)
    markdown: str = Field(default="", max_length=notion.MAX_MARKDOWN_CHARS)


def _client() -> notion.NotionClient:
    """The production client; tests replace this function with a fake."""
    return notion.client_from_store()


def _raise(exc: notion.NotionAPIError) -> NoReturn:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": "notion_error", "message": exc.detail},
    ) from exc


@router.get("/status")
async def notion_status() -> dict[str, Any]:
    return notion.credential_status()


@router.get("/health")
async def notion_health() -> dict[str, Any]:
    if not notion.credential_status()["configured"]:
        raise HTTPException(
            status_code=503,
            detail={"code": "not_configured", "message": "Notion 尚未配置 API key。"},
        )
    try:
        return await _client().health()
    except notion.NotionAPIError as exc:
        _raise(exc)


@router.put("/credential")
async def set_notion_credential(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="请求体必须是 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
    token = str(body.get("token") or "").strip()
    if not token or len(token) > 500:
        raise HTTPException(status_code=422, detail="token 不能为空且不超过 500 字符")
    try:
        notion.save_token(token)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="系统凭据库写入失败；Notion API key 未保存。") from exc
    return notion.credential_status()


@router.delete("/credential")
async def delete_notion_credential() -> dict[str, Any]:
    try:
        removed = notion.delete_token()
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="系统凭据库删除失败。") from exc
    return {"removed": removed, **notion.credential_status()}


@router.post("/search")
async def notion_search(payload: NotionSearchPayload) -> dict[str, Any]:
    try:
        return await _client().search(payload.query, page_size=payload.page_size)
    except notion.NotionAPIError as exc:
        _raise(exc)


@router.get("/pages/{page_id}")
async def notion_read_page(page_id: str) -> dict[str, Any]:
    try:
        return await _client().read_page(page_id)
    except notion.NotionAPIError as exc:
        _raise(exc)


@router.post("/pages/{page_id}/append")
async def notion_append_page(page_id: str, payload: NotionAppendPayload) -> dict[str, Any]:
    try:
        return await _client().append_markdown(page_id, payload.markdown)
    except notion.NotionAPIError as exc:
        _raise(exc)


@router.post("/pages")
async def notion_create_page(payload: NotionCreatePayload) -> dict[str, Any]:
    try:
        return await _client().create_page(
            payload.parent_id,
            payload.title,
            payload.markdown,
            parent_kind=payload.parent_kind,
        )
    except notion.NotionAPIError as exc:
        _raise(exc)
