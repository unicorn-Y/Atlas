"""MoA HTTP entry point; transcript and primary event stream are never touched."""
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from atlas.agent.moa import run_moa
from atlas.agent.moa.completion import until_cancelled, wait_for_disconnect
from atlas.api.agent_router import _require_trusted_origin
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

router = APIRouter(prefix="/api/moa", tags=["moa"], dependencies=[Depends(_require_trusted_origin)])

class MoaRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=100000)
    proposal_models: list[str] = Field(min_length=1, max_length=8)
    reviewer_models: list[str] = Field(default_factory=list, max_length=8)
    synthesis_model: str = Field(min_length=1, max_length=200)
    max_parallel: int = Field(default=4, ge=1, le=8)

@router.post("/run")
async def moa_run(req: MoaRequest, request: Request, services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    manager = services.model_mgr
    if manager is None:
        raise HTTPException(status_code=503, detail="Model service unavailable")
    try:
        return await until_cancelled(
            run_moa(manager.model_router, req.prompt, req.proposal_models, req.reviewer_models,
                    req.synthesis_model, max_parallel=req.max_parallel),
            wait_for_disconnect(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid MoA request") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="MoA provider failed") from exc
