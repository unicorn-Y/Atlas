"""DeepSeek account surface: browser sign-in, account reads, logout.

Every route returns the same sanitized shapes as
:mod:`atlas.credentials.deepseek_account`; no route ever returns the grant token
or the PKCE verifier. The service lives in ``AppServices.deepseek_account`` and
is built in the server lifespan, so an app mounted without that lifespan answers
503 rather than minting a second account session.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.credentials.deepseek_account import PlatformAuthError

router = APIRouter()


def _service(services: AppServices) -> Any:
    service = getattr(services, "deepseek_account", None)
    if service is None:
        raise HTTPException(status_code=503, detail="DeepSeek account service unavailable")
    return service


@router.get("/api/account/deepseek")
async def deepseek_account_state(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return _service(services).get_state()


@router.post("/api/account/deepseek/sign-in", status_code=202)
async def deepseek_account_sign_in(
    services: Annotated[AppServices, Depends(get_app_services)],
    request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start (or join) the browser authorization; returns the authorize URL."""
    body = request if isinstance(request, dict) else {}
    locale = str(body.get("locale") or "zh")[:16]
    login_source = str(body.get("loginSource") or "desktop")[:32]
    service = _service(services)
    try:
        return await service.start_sign_in(locale=locale, login_source=login_source)
    except PlatformAuthError as exc:
        raise HTTPException(status_code=502, detail=f"account: {exc.code}") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail="account: start failed") from exc


@router.post("/api/account/deepseek/sign-in/{attempt_id}/cancel")
async def deepseek_account_cancel(
    attempt_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return await _service(services).cancel_sign_in(attempt_id)


@router.post("/api/account/deepseek/logout")
async def deepseek_account_logout(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return await _service(services).logout()


@router.get("/api/account/deepseek/profile")
async def deepseek_account_profile(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"profile": await _service(services).get_profile()}


@router.get("/api/account/deepseek/balance")
async def deepseek_account_balance(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"balance": await _service(services).get_balance()}


@router.get("/api/account/deepseek/notifications")
async def deepseek_account_notifications(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"notifications": await _service(services).get_notifications()}


@router.get("/api/account/deepseek/notifications/{notification_id}")
async def deepseek_account_notification_content(
    notification_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"notification": await _service(services).get_notification_content(notification_id)}


@router.post("/api/account/deepseek/notifications/{notification_id}/events")
async def deepseek_account_notification_event(
    notification_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body = request if isinstance(request, dict) else {}
    event = str(body.get("type") or "")
    if event not in {"displayed", "cta_clicked", "dismissed"}:
        raise HTTPException(status_code=422, detail="type must be displayed, cta_clicked or dismissed")
    accepted = await _service(services).report_notification_event(notification_id, event)
    return {"accepted": bool(accepted)}