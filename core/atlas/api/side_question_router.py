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
from atlas.engine.session_sync import read_session_messages

router = APIRouter(prefix="/api/conversations", tags=["side-question"], dependencies=[Depends(_require_trusted_origin)])

class SideQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=10000)
    model: str = Field(min_length=1, max_length=200)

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
