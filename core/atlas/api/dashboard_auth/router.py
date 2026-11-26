"""Dashboard auth HTTP surface: setup, login, logout and status.

Routes live under ``/api/dashboard/auth`` and are public at the middleware layer
because they *are* the way a non-loopback caller becomes authenticated. Setup is
loopback-only so the first password can only be chosen at the machine. Login
answers a generic 401 for a wrong password, 429 with ``Retry-After`` when the
per-client limiter trips, and never returns or logs the session token itself.
"""

from __future__ import annotations

import math
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from atlas.api.dashboard_auth.middleware import (
    is_loopback_host,
    session_token_from_headers,
)
from atlas.api.dashboard_auth.service import (
    AuthSetupError,
    DashboardAuthService,
    shared_auth_service,
)

router = APIRouter()

LOGIN_PATH = "/api/dashboard/auth/login"
LOGOUT_PATH = "/api/dashboard/auth/logout"
STATUS_PATH = "/api/dashboard/auth/status"
SETUP_PATH = "/api/dashboard/auth/setup"


class _PasswordBody(BaseModel):
    password: str = Field(min_length=1, max_length=1_024)


def _service(request: Request) -> DashboardAuthService:
    injected = getattr(request.app.state, "dashboard_auth", None)
    if isinstance(injected, DashboardAuthService):
        return injected
    return shared_auth_service()


def _is_loopback(request: Request) -> bool:
    client = request.client
    return is_loopback_host(client.host if client else None)


def _client_key(request: Request) -> str:
    client = request.client
    return str(client.host) if client and client.host else "unknown"


def _cookie_secure(service: DashboardAuthService, loopback: bool) -> bool:
    if service.secure_cookie is not None:
        return bool(service.secure_cookie)
    return not loopback


def _presented_token(request: Request, service: DashboardAuthService) -> str | None:
    return session_token_from_headers(request.headers, service.cookie_name)


@router.post(SETUP_PATH)
async def dashboard_auth_setup(request: Request, body: _PasswordBody) -> dict[str, Any]:
    """Set the first dashboard password; loopback clients only, once per install."""
    service = _service(request)
    if not _is_loopback(request):
        service.audit.record(
            "setup_refused", client_ip=_client_key(request), path=SETUP_PATH,
            reason="non_loopback",
        )
        raise HTTPException(status_code=403, detail="仪表盘初始化只允许在本机回环地址完成")
    try:
        service.setup_password(body.password)
    except AuthSetupError as exc:
        service.audit.record(
            "setup_refused", client_ip=_client_key(request), path=SETUP_PATH, reason=exc.code,
        )
        status_code = 409 if exc.code == "already_configured" else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    service.audit.record(
        "setup_success", client_ip=_client_key(request), path=SETUP_PATH, loopback=True,
    )
    return {"configured": True}


@router.post(LOGIN_PATH)
async def dashboard_auth_login(request: Request, body: _PasswordBody) -> JSONResponse:
    """Exchange the dashboard password for an HttpOnly session cookie."""
    service = _service(request)
    loopback = _is_loopback(request)
    client_key = _client_key(request)
    retry_after = service.retry_after(client_key)
    if retry_after > 0:
        seconds = int(math.ceil(retry_after))
        service.audit.record(
            "login_rate_limited", client_ip=client_key, path=LOGIN_PATH,
            reason="too_many_failures",
        )
        return JSONResponse(
            {"error": "rate_limited", "detail": "登录尝试过于频繁，请稍后再试",
             "retry_after_seconds": seconds},
            status_code=429, headers={"Retry-After": str(seconds), "Cache-Control": "no-store"},
        )
    if not service.configured:
        service.audit.record(
            "login_failure", client_ip=client_key, path=LOGIN_PATH, reason="not_configured",
        )
        raise HTTPException(
            status_code=409,
            detail="尚未设置仪表盘密码，请从本机访问并完成初始化",
        )
    grant = service.authenticate(body.password)
    if grant is None:
        service.record_failure(client_key)
        service.audit.record(
            "login_failure", client_ip=client_key, path=LOGIN_PATH, reason="invalid_credentials",
        )
        raise HTTPException(status_code=401, detail="密码错误")
    service.reset_failures(client_key)
    secure = _cookie_secure(service, loopback)
    response = JSONResponse({
        "authenticated": True,
        "expires_at": grant.claims.expires_at,
        "expires_in": service.ttl_seconds,
        "loopback": loopback,
    }, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        service.cookie_name, grant.token,
        max_age=service.ttl_seconds, path="/", httponly=True, samesite="strict", secure=secure,
    )
    service.audit.record(
        "login_success", client_ip=client_key, path=LOGIN_PATH,
        jti=grant.claims.jti, expires_at=grant.claims.expires_at, loopback=loopback,
    )
    return response


@router.post(LOGOUT_PATH)
async def dashboard_auth_logout(request: Request) -> JSONResponse:
    """Clear the session cookie (idempotent; works for any caller)."""
    service = _service(request)
    loopback = _is_loopback(request)
    secure = _cookie_secure(service, loopback)
    claims = service.verify_session(_presented_token(request, service))
    response = JSONResponse(
        {"authenticated": False}, headers={"Cache-Control": "no-store"},
    )
    response.delete_cookie(
        service.cookie_name, path="/", httponly=True, samesite="strict", secure=secure,
    )
    service.audit.record(
        "logout", client_ip=_client_key(request), path=LOGOUT_PATH,
        jti=claims.jti if claims else "", loopback=loopback,
    )
    return response


@router.get(STATUS_PATH)
async def dashboard_auth_status(request: Request) -> dict[str, Any]:
    """Report cookie validity, install configuration and loopback locality."""
    service = _service(request)
    claims = service.verify_session(_presented_token(request, service))
    return {
        "authenticated": claims is not None,
        "configured": service.configured,
        "loopback": _is_loopback(request),
        "expires_at": claims.expires_at if claims else None,
        "server_time": round(time.time(), 3),
    }


__all__ = ["router"]
