"""Public read-only shared timelines and explicit local conversation import."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.sharing import ConversationShareStore, share_page_url, shared_page_html

router = APIRouter()


class ImportShareRequest(BaseModel):
    share_url: str
    password: str = ""


@router.get("/api/shared/{token}", response_class=HTMLResponse)
async def shared_timeline(token: str) -> HTMLResponse:
    share = ConversationShareStore().read(token, allow_locked=True)
    if share is None:
        raise HTTPException(404, "分享不存在、已撤销或已过期")
    share["token"] = token
    url = share_page_url(share["base_url"], token)
    return HTMLResponse(shared_page_html(url, share), headers={"Cache-Control": "no-store"})


@router.get("/api/shared/{token}/export")
async def public_share_export(
    token: str, turn_ids: str = "", start_turn: int | None = None, end_turn: int | None = None,
) -> JSONResponse:
    return _share_json(token, "", turn_ids=turn_ids, start_turn=start_turn, end_turn=end_turn)


@router.post("/api/shared/{token}/export")
async def protected_share_export(token: str, request: Request) -> JSONResponse:
    body = await request.json()
    password = str(body.get("password") or "") if isinstance(body, dict) else ""
    return _share_json(token, password, turn_ids=str(body.get("turn_ids") or ""),
                       start_turn=body.get("start_turn"), end_turn=body.get("end_turn"))


def _share_json(token: str, password: str, *, turn_ids: str = "",
                start_turn: int | None = None, end_turn: int | None = None) -> JSONResponse:
    try:
        share = ConversationShareStore().read(token, password)
    except PermissionError:
        raise HTTPException(403, "口令不正确") from None
    if share is None:
        raise HTTPException(404, "分享不存在、已撤销或已过期")
    messages = share["messages"]
    if not isinstance(messages, list):
        raise HTTPException(502, "分享内容格式无效")
    turns = _share_turns(messages)
    selected_ids = _parse_turn_ids(turn_ids)
    if start_turn is not None or end_turn is not None:
        first = 1 if start_turn is None else start_turn
        last = len(turns) if end_turn is None else end_turn
        if first < 1 or last < first or last > len(turns):
            raise HTTPException(422, "分享轮次区间无效")
        selected_ids.update(str(index) for index in range(first, last + 1))
    if selected_ids:
        unknown = selected_ids.difference(turns)
        if unknown:
            raise HTTPException(422, "分享轮次不存在")
        messages = [message for turn_id, items in turns.items() if turn_id in selected_ids for message in items]
        messages.sort(key=lambda message: int(message.get("_share_order", 0)))
        for message in messages:
            message.pop("_share_order", None)
    elif not turn_ids and start_turn is None and end_turn is None:
        messages = [dict(message) for message in messages if isinstance(message, dict)]
    else:
        messages = []
    integrity = _share_integrity(messages)
    return JSONResponse({"title": share["title"], "messages": messages, "expires_at": share["expires_at"],
                         "integrity": integrity},
                        headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})


def _share_turns(messages: list[Any]) -> dict[str, list[dict[str, Any]]]:
    """Group the flat transcript into user turns while retaining stable 1-based IDs."""
    turns: dict[str, list[dict[str, Any]]] = {}
    current = 0
    for index, raw in enumerate(messages):
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "assistant")
        explicit = str(raw.get("turn_id") or "").strip()
        if explicit:
            turn_id = explicit
        else:
            if role == "user" or current == 0:
                current += 1
            turn_id = str(current)
        item = dict(raw)
        item["_share_order"] = index
        turns.setdefault(turn_id, []).append(item)
    return turns


def _parse_turn_ids(value: str) -> set[str]:
    ids = {part.strip() for part in str(value or "").split(",") if part.strip()}
    if len(ids) > 500 or any(len(item) > 128 for item in ids):
        raise HTTPException(422, "分享轮次选择无效")
    return ids


def _share_integrity(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Hash every exported transcript item and embedded artifact descriptor."""
    item_digests = []
    artifacts = []
    for index, message in enumerate(messages):
        canonical = json.dumps(message, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        item_digests.append({"index": index, "sha256": hashlib.sha256(canonical).hexdigest()})
        embedded = message.get("artifacts") or message.get("attachments") or []
        if isinstance(embedded, list):
            for artifact in embedded:
                if not isinstance(artifact, dict):
                    continue
                path = str(artifact.get("path") or artifact.get("name") or "")
                _validate_artifact_path(path)
                payload = artifact.get("content", artifact.get("data", ""))
                raw = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
                artifacts.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest()})
    return {"algorithm": "sha256", "messages": item_digests, "artifacts": artifacts}


def _validate_artifact_path(value: str) -> None:
    from pathlib import PurePosixPath, PureWindowsPath
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    if not value or posix.is_absolute() or windows.is_absolute() or windows.drive or any(part in {"..", ""} for part in value.replace("\\", "/").split("/")):
        raise HTTPException(422, "分享产物路径无效")


def _verify_share_integrity(data: dict[str, Any]) -> None:
    integrity = data.get("integrity")
    if integrity is None:  # legacy share snapshots remain importable
        return
    if not isinstance(integrity, dict) or integrity.get("algorithm") != "sha256":
        raise HTTPException(502, "分享完整性清单无效")
    messages = data.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(502, "分享内容格式无效")
    expected = integrity.get("messages")
    actual = _share_integrity([item for item in messages if isinstance(item, dict)])
    if not isinstance(expected, list) or len(expected) != len(messages):
        raise HTTPException(502, "分享内容完整性校验失败")
    for index, digest in enumerate(expected):
        if not isinstance(digest, dict) or digest.get("index") != index or digest.get("sha256") != actual["messages"][index]["sha256"]:
            raise HTTPException(502, "分享内容完整性校验失败")
    if integrity.get("artifacts", []) != actual["artifacts"]:
        raise HTTPException(502, "分享产物完整性校验失败")


@router.get("/api/shares")
async def list_shares(conversation_id: str | None = None) -> dict[str, Any]:
    return {"shares": ConversationShareStore().list(conversation_id=conversation_id)}


@router.delete("/api/shares/{share_id}")
async def revoke_share(share_id: str) -> dict[str, bool]:
    if not ConversationShareStore().revoke(share_id):
        raise HTTPException(404, "分享不存在或已经撤销")
    return {"revoked": True}


@router.post("/api/shared/import")
async def import_shared_conversation(
    body: ImportShareRequest, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    parsed = urlsplit(body.share_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(422, "分享链接必须是 HTTP(S) 地址")
    match = re.fullmatch(r"/api/shared/([A-Za-z0-9_-]{20,128})", parsed.path.rstrip("/"))
    if not match:
        raise HTTPException(422, "链接不是 Atlas 分享页地址")
    export_url = body.share_url.rstrip("/") + "/export"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.post(export_url, json={"password": body.password})
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"分享服务连接失败：{type(exc).__name__}") from None
    if response.status_code == 403:
        raise HTTPException(403, "分享口令不正确")
    if response.status_code == 404:
        raise HTTPException(404, "分享不存在、已撤销或已过期")
    if response.status_code != 200:
        raise HTTPException(502, f"分享服务返回 HTTP {response.status_code}")
    try:
        data = response.json()
        if isinstance(data, dict):
            _verify_share_integrity(data)
        messages = data["messages"]
        title = str(data.get("title") or "分享会话")
        if not isinstance(messages, list) or not messages:
            raise ValueError("empty transcript")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "分享内容格式无效") from None
    memory = services.memory
    if memory is None:
        from atlas.server import memory as _memory
        memory = _memory
    conversation_id = await memory.create_conversation(f"分享：{title}"[:120])
    await memory.update_conversation(conversation_id, source="shared-import")
    transcript: list[dict[str, Any]] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "assistant")
        if role == "function":
            role = "tool"
        if role not in {"user", "assistant", "tool"}:
            continue
        content = str(item.get("content") or "")
        if not content:
            continue
        transcript.append({"role": role, "content": content, "display_metadata": {
            "imported_from_share": True, "source_created_at": str(item.get("created_at") or ""),
        }})
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import append_session_messages
    await asyncio.to_thread(append_session_messages, DATA_ROOT / "engine", conversation_id, transcript)
    return {"conversation_id": conversation_id, "title": f"分享：{title}"[:120], "messages": len(transcript)}
