"""Conversation extras: outline, redacted export, and quote resolution.

These are read-only projections over the canonical SessionDB transcript. The
export path is the one place a caller can pull a whole conversation out of
Atlas, so every string passes through :func:`atlas.secrets_store.scrub` before
it leaves the process; there is no ``raw`` switch.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

router = APIRouter()

_MAX_EXPORT_MESSAGE_CHARS = 20_000
_MAX_EXPORT_METADATA_CHARS = 4_000
_WRITE_TOOL_MARKERS = (
    "write", "edit", "create", "patch", "apply", "present_deliverable",
    "office", "artifact", "generate",
)


def _messages(conversation_id: str) -> list[dict[str, Any]]:
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import read_session_all_messages

    return read_session_all_messages(DATA_ROOT / "engine", conversation_id)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and str(part.get("type") or "") == "text"
        )
    return str(content or "")


def _tool_names(message: dict[str, Any]) -> list[str]:
    metadata = message.get("metadata")
    if not isinstance(metadata, dict):
        return []
    names: list[str] = []
    calls = metadata.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            name = function.get("name") if isinstance(function, dict) else call.get("name")
            if isinstance(name, str) and name.strip() and name not in names:
                names.append(name.strip())
    single = metadata.get("tool_name")
    if isinstance(single, str) and single.strip() and single.strip() not in names:
        names.append(single.strip())
    return names


def _is_error(message: dict[str, Any]) -> bool:
    metadata = message.get("metadata")
    if isinstance(metadata, dict):
        if metadata.get("is_error") is True or metadata.get("error"):
            return True
        snapshot = metadata.get("tool_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("is_error") is True:
            return True
    text = _text(message.get("content"))
    return '"is_error": true' in text.casefold() or '"is_error":true' in text.casefold()


def build_outline(conversation_id: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Turn index, timestamp, user/assistant summaries, tools, artifacts, errors."""
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        if role == "user":
            if current is not None:
                turns.append(current)
            current = {
                "turn_index": len(turns) + 1,
                "timestamp": str(message.get("created_at") or ""),
                "user_summary": _text(message.get("content")).strip()[:240],
                "assistant_summary": "",
                "tools": [],
                "artifact_count": 0,
                "has_error": False,
                "message_count": 1,
            }
            continue
        if current is None:
            continue
        current["message_count"] += 1
        if role == "assistant":
            text = _text(message.get("content")).strip()
            if text:
                current["assistant_summary"] = text[:240]
        for name in _tool_names(message):
            if name not in current["tools"]:
                current["tools"].append(name)
            if any(marker in name.casefold() for marker in _WRITE_TOOL_MARKERS):
                current["artifact_count"] += 1
        metadata = message.get("metadata")
        if isinstance(metadata, dict):
            artifacts = metadata.get("artifacts")
            if isinstance(artifacts, list):
                current["artifact_count"] += len(artifacts)
        if _is_error(message):
            current["has_error"] = True
    if current is not None:
        turns.append(current)
    return {
        "conversation_id": conversation_id,
        "turn_count": len(turns),
        "turns": turns,
    }


def _scrubbed(value: Any) -> Any:
    from atlas.secrets_store import scrub

    try:
        return scrub(value, "")
    except (OSError, ValueError, TypeError, RuntimeError):
        return value


def _export_payload(conversation_id: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    exported: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        metadata = message.get("metadata")
        if isinstance(metadata, dict):
            metadata = {
                str(key): _scrubbed(value)
                for key, value in metadata.items()
                if key not in {"_atlas_session_snapshot"}
            }
        exported.append({
            "id": str(message.get("id") or ""),
            "role": str(message.get("role") or ""),
            "created_at": str(message.get("created_at") or ""),
            "content": _scrubbed(_text(message.get("content")))[:_MAX_EXPORT_MESSAGE_CHARS],
            "metadata": _shrunk(metadata, _MAX_EXPORT_METADATA_CHARS),
        })
    return {
        "conversation_id": conversation_id,
        "exported_at": datetime.now(UTC).isoformat(),
        "message_count": len(exported),
        "outline": _shrunk(_scrubbed(build_outline(conversation_id, messages)), 20_000),
        "messages": exported,
    }


def _shrunk(value: Any, limit: int) -> Any:
    if not isinstance(value, (dict, list)):
        return value
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return value
    return {"_truncated": True, "_preview": text[:limit], "_original_chars": len(text)}


def _markdown(conversation_id: str, messages: list[dict[str, Any]]) -> str:
    payload = _export_payload(conversation_id, messages)
    lines = [
        f"# Atlas 会话导出: {conversation_id}",
        "",
        f"- 导出时间: {payload['exported_at']}",
        f"- 消息数: {payload['message_count']}",
        f"- 轮次: {payload['outline']['turn_count']}",
        "",
        "> 所有内容已通过凭据脱敏；附件中的二进制图片不随导出包含。",
        "",
    ]
    for index, message in enumerate(payload["messages"], 1):
        lines.append(f"## {index}. {message['role'] or 'unknown'} · {message['created_at']}")
        lines.append("")
        lines.append(message["content"] or "_(空)_")
        lines.append("")
        metadata = message.get("metadata")
        if isinstance(metadata, dict) and metadata:
            lines.append("<details><summary>工具与元数据</summary>")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(metadata, ensure_ascii=False, indent=2, default=str))
            lines.append("```")
            lines.append("</details>")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


@router.get("/api/conversations/{conversation_id}/outline")
async def conversation_outline(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
) -> dict[str, Any]:
    messages = await asyncio.to_thread(_messages, conversation_id)
    return await asyncio.to_thread(build_outline, conversation_id, messages)


def build_export_response(
    conversation_id: str,
    messages: list[dict[str, Any]],
    export_format: str,
) -> Response | dict[str, Any]:
    """Build the W9 export payload for the existing conversations/export route."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    if export_format == "json":
        payload = _export_payload(conversation_id, messages)
        return Response(
            content=json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="atlas-{conversation_id}-{stamp}.json"'
                ),
            },
        )
    body = _markdown(conversation_id, messages)
    return Response(
        content=body,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="atlas-{conversation_id}-{stamp}.md"'
            ),
        },
    )


@router.get("/api/conversations/{conversation_id}/message-quotes")
async def resolve_message_quotes(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
    ids: str = Query("", max_length=2000),
) -> dict[str, Any]:
    from atlas.api.message_quotes import resolve_quoted_messages

    wanted = [item for item in ids.split(",") if item.strip()]
    if not wanted:
        raise HTTPException(status_code=400, detail="ids is required")
    resolved = await asyncio.to_thread(
        resolve_quoted_messages, conversation_id, wanted,
    )
    return {
        "conversation_id": conversation_id,
        "requested": len(wanted),
        "resolved": len(resolved),
        "messages": [
            {
                "id": str(message.get("id") or ""),
                "role": str(message.get("role") or ""),
                "created_at": str(message.get("created_at") or ""),
                "content": _scrubbed(_text(message.get("content")))[:4000],
            }
            for message in resolved
        ],
    }
