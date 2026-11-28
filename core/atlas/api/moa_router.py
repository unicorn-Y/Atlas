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
    # Empty lists mean "use the configured catalog": the desktop command should
    # not have to know the provider registry to run one mixture.
    proposal_models: list[str] = Field(default_factory=list, max_length=8)
    reviewer_models: list[str] = Field(default_factory=list, max_length=8)
    synthesis_model: str = Field(default="", max_length=200)
    max_parallel: int = Field(default=4, ge=1, le=8)


def _resolve_moa_models(manager: Any, req: MoaRequest) -> tuple[list[str], str]:
    current = str(getattr(manager, "current_model", "") or "")
    proposals = [name.strip() for name in req.proposal_models if name.strip()]
    if not proposals:
        catalog: list[Any] = []
        lister = getattr(manager, "list_models", None)
        if callable(lister):
            try:
                catalog = list(lister())
            except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
                catalog = []
        ids = [
            str(item.get("id"))
            for item in catalog
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id")
        ]
        proposals = [name for name in [current, *[item for item in ids if item != current]] if name][:3]
    proposals = list(dict.fromkeys(proposals))
    synthesis = req.synthesis_model.strip() or current or (proposals[0] if proposals else "")
    if not proposals or not synthesis:
        raise ValueError("No model is configured for MoA")
    return proposals, synthesis


@router.post("/run")
async def moa_run(req: MoaRequest, request: Request, services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    manager = services.model_mgr
    if manager is None:
        raise HTTPException(status_code=503, detail="Model service unavailable")
    try:
        proposals, synthesis = _resolve_moa_models(manager, req)
        return await until_cancelled(
            run_moa(manager.model_router, req.prompt, proposals, req.reviewer_models,
                    synthesis, max_parallel=req.max_parallel),
            wait_for_disconnect(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid MoA request") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="MoA provider failed") from exc
