"""Trusted local REST controls for the process emergency stop."""

from fastapi import APIRouter, Body, Depends
from atlas.engine.kernel import estop
from atlas.api.agent_router import _require_trusted_origin

router = APIRouter(
    prefix="/api/estop", tags=["estop"], dependencies=[Depends(_require_trusted_origin)]
)


@router.get("")
def get_estop_state():
    return estop.state()


@router.post("")
def engage_estop(payload: dict = Body(default_factory=dict)):
    return estop.engage(str(payload.get("reason", ""))[:500] or None)


@router.delete("")
def disengage_estop():
    return estop.disengage()
