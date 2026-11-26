"""Read-only FastAPI surface for local observability.

Routes: ``/api/observability/summary``, ``/api/observability/insights`` and
``/api/observability/health``. No authentication dependency lives here — the
dashboard auth middleware gates non-loopback callers for these prefixes, while a
loopback dashboard keeps working without a login.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from atlas.observability.health import health_report
from atlas.observability.insights import generate_insights
from atlas.observability.metrics import (
    MAX_WINDOW_DAYS,
    ObservabilityStoreError,
    snapshot_metrics,
)

router = APIRouter()

#: ``days=0`` means "the whole store"; every positive value is a trailing window.
DaysQuery = Annotated[int, Query(ge=0, le=MAX_WINDOW_DAYS)]


def _resolve_source(request: Request) -> Path:
    """The session database this app reads: explicit app state, then its store."""
    explicit = getattr(request.app.state, "observability_db_path", None)
    if explicit:
        return Path(explicit)
    services = getattr(request.app.state, "services", None)
    memory = getattr(services, "memory", None)
    for attribute in ("db_path", "_db_path"):
        value = getattr(memory, attribute, None)
        if value:
            return Path(value)
    from atlas.config import get_config

    return get_config().db_path


def _window_days(days: int) -> int | None:
    return None if days == 0 else days


def _unavailable(exc: ObservabilityStoreError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"可观测性数据暂不可用: {exc}")


@router.get("/api/observability/summary")
async def observability_summary(request: Request, days: DaysQuery = 7) -> dict[str, Any]:
    """Session, token, cost, latency, tool and trend metrics for the window."""
    try:
        return await asyncio.to_thread(
            snapshot_metrics, _resolve_source(request), window_days=_window_days(days),
        )
    except ObservabilityStoreError as exc:
        raise _unavailable(exc) from exc


@router.get("/api/observability/insights")
async def observability_insights(request: Request, days: DaysQuery = 7) -> dict[str, Any]:
    """Deterministic cost-efficiency insights with numeric evidence."""
    try:
        snapshot = await asyncio.to_thread(
            snapshot_metrics, _resolve_source(request), window_days=_window_days(days),
        )
    except ObservabilityStoreError as exc:
        raise _unavailable(exc) from exc
    return await asyncio.to_thread(generate_insights, snapshot)


@router.get("/api/observability/health")
async def observability_health(request: Request, days: DaysQuery = 7) -> dict[str, Any]:
    """Store, storage, activity and error-rate health for the window."""
    return await asyncio.to_thread(
        health_report, _resolve_source(request), window_days=_window_days(days),
    )


__all__ = ["router"]
