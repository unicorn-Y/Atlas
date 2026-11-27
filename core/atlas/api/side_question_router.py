"""Detached side-question endpoint: snapshot in, isolated result out."""
from typing import Any
import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from atlas.agent.moa.completion import until_cancelled, wait_for_disconnect
from atlas.agent.side_question import answer_side_question, side_question_lease
from atlas.api.agent_router import _require_trusted_origin
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import DATA_ROOT
from atlas.engine.session_sync import read_session_all_messages, read_session_messages

router = APIRouter(prefix="/api/conversations", tags=["side-question"], dependencies=[Depends(_require_trusted_origin)])

class SideQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=10000)
    model: str = Field(min_length=1, max_length=200)


class HandoffSummaryRequest(BaseModel):
    target_task: str = Field(min_length=1, max_length=500)
    max_chars: int = Field(default=6000, ge=500, le=12000)

@router.post("/{conversation_id}/side-question")
async def side_question(conversation_id: str, req: SideQuestionRequest, request: Request,
                        services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    memory = services.memory
    if memory is None:
        raise HTTPException(status_code=503, detail="Conversation service unavailable")
    if not await memory.get_conversation(conversation_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    manager = services.model_mgr
    if manager is None:
        raise HTTPException(status_code=503, detail="Model service unavailable")

    async def answer():
        async with side_question_lease(conversation_id):
            messages = await asyncio.to_thread(
                read_session_messages, DATA_ROOT / "engine", conversation_id,
                limit=80, include_compacted=False,
            )
            return await answer_side_question(manager.model_router, req.question, messages, req.model)

    try:
        return await until_cancelled(answer(), wait_for_disconnect(request))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid side question") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Side question provider failed") from exc


@router.post("/{conversation_id}/handoff-summary")
async def handoff_summary(conversation_id: str, req: HandoffSummaryRequest,
                          services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    """Return a compact, bounded transcript handoff for a new task/session."""
    memory = services.memory
    if memory is None:
        raise HTTPException(status_code=503, detail="Conversation service unavailable")
    conversation = await memory.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    messages = await asyncio.to_thread(read_session_all_messages, DATA_ROOT / "engine", conversation_id)
    # Keep the newest useful turns while retaining user/assistant context; tool
    # payloads and internal messages are intentionally omitted from handoffs.
    useful = [m for m in messages if isinstance(m, dict) and m.get("role") in {"user", "assistant"}]
    selected = useful[-12:]
    task = req.target_task.strip()
    body: list[str] = [f"目标任务：{task}", f"来源会话：{conversation_id}"]
    for item in selected:
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        text = str(content or "").strip()
        if not text:
            continue
        role = "用户" if item.get("role") == "user" else "助手"
        body.append(f"{role}：{text}")
    summary = "\n\n".join(body)
    if len(summary) > req.max_chars:
        summary = summary[:req.max_chars - 1].rstrip() + "…"
    return {"conversation_id": conversation_id, "target_task": task, "summary": summary,
            "message_count": len(selected)}
