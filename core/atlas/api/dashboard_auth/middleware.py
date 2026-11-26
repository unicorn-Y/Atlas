"""ASGI gate that requires a dashboard session for non-loopback callers.

Loopback callers (``127.0.0.1``/``::1``/``localhost`` and Starlette's in-process
``testclient`` peer) keep their current unfettered access. A non-loopback caller
touching ``/dashboard``, ``/api/dashboard`` or ``/api/observability`` must present
a valid session cookie or ``Authorization: Bearer`` session token; otherwise the
request is rejected with a stable 401 JSON body before the route sees it.

Public paths (login/logout/status/setup and ``/api/health``) and CORS preflights
pass through untouched. ``X-Forwarded-For`` is ignored unless the deployment sets
``trusted_proxy_headers=True`` explicitly — a spoofable header must never be what
decides "this request is loopback".

Ordering note: this middleware is installed last (outermost) so an unauthenticated
non-loopback request gets this gate's 401 rather than the origin guard's 403, and
the CORS/origin chain keeps handling everything it already handles.
"""

from __future__ import annotations

import ipaddress
from http.cookies import CookieError, SimpleCookie

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from atlas.api.dashboard_auth.service import (
    COOKIE_NAME,
    DashboardAuthService,
    shared_auth_service,
)

PROTECTED_PREFIXES: tuple[str, ...] = ("/dashboard", "/api/dashboard", "/api/observability")
PUBLIC_PATHS: frozenset[str] = frozenset({
    "/api/health",
    "/api/dashboard/auth/login",
    "/api/dashboard/auth/logout",
    "/api/dashboard/auth/status",
    "/api/dashboard/auth/setup",
})
AUTH_REQUIRED_BODY = {
    "error": "dashboard_auth_required",
    "detail": "非回环访问需要先登录 Atlas 控制台",
    "authenticated": False,
}
_LOOPBACK_NAMES = frozenset({"localhost", "testclient"})


def is_loopback_host(host: str | None) -> bool:
    """True for a loopback IP, the local name, the in-process test peer, or no peer."""
    if host is None:
        return True
    text = str(host).strip().lower()
    if not text or text in _LOOPBACK_NAMES:
        return True
    try:
        candidate = ipaddress.ip_address(text)
    except ValueError:
        return False
    mapped = getattr(candidate, "ipv4_mapped", None)
    return candidate.is_loopback or bool(mapped is not None and mapped.is_loopback)


def path_is_protected(path: str, prefixes: tuple[str, ...] = PROTECTED_PREFIXES) -> bool:
    """Prefix match on a segment boundary: ``/dashboard`` matches ``/dashboard/x``."""
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


class DashboardAuthMiddleware:
    """Cookie/bearer session gate for protected non-loopback requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        service: DashboardAuthService | None = None,
        protected_prefixes: tuple[str, ...] = PROTECTED_PREFIXES,
        public_paths: frozenset[str] = PUBLIC_PATHS,
        cookie_name: str = COOKIE_NAME,
        trusted_proxy_headers: bool = False,
    ) -> None:
        self.app = app
        self._service = service
        self._protected_prefixes = protected_prefixes
        self._public_paths = public_paths
        self._cookie_name = cookie_name
        self._trusted_proxy_headers = trusted_proxy_headers

    @property
    def service(self) -> DashboardAuthService:
        if self._service is None:
            self._service = shared_auth_service()
        return self._service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not path_is_protected(path, self._protected_prefixes) or path in self._public_paths:
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method") or "").upper()
        if scope["type"] == "http" and method == "OPTIONS":
            # CORS preflight: no data, no side effects; CORSMiddleware decides.
            await self.app(scope, receive, send)
            return
        loopback = is_loopback_host(_client_host(scope, self._trusted_proxy_headers))
        claims = self.service.verify_session(self._presented_token(scope))
        _stamp_scope(scope, loopback=loopback, claims=claims)
        if loopback or claims is not None:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await receive()
            await send({
                "type": "websocket.close", "code": 1008,
                "reason": "dashboard auth required",
            })
            return
        response = JSONResponse(AUTH_REQUIRED_BODY, status_code=401, headers={
            "Cache-Control": "no-store",
            "Vary": "Cookie",
        })
        await response(scope, receive, send)

    def _presented_token(self, scope: Scope) -> str | None:
        return session_token_from_headers(Headers(scope=scope), self._cookie_name)


def session_token_from_headers(
    headers: Headers, cookie_name: str = COOKIE_NAME,
) -> str | None:
    """Session token a request presents: ``Authorization: Bearer`` first, then the cookie."""
    bearer = _bearer_token(headers)
    if bearer:
        return bearer
    return _cookie_token(headers.get("cookie"), cookie_name)


def _client_host(scope: Scope, trusted_proxy_headers: bool) -> str | None:
    if trusted_proxy_headers:
        forwarded = Headers(scope=scope).get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",", 1)[0].strip()
            if first:
                return first
    client = scope.get("client")
    if client:
        return str(client[0])
    return None


def _bearer_token(headers: Headers) -> str | None:
    raw = headers.get("authorization") or ""
    scheme, _, value = raw.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = value.strip()
    return token or None


def _cookie_token(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None and morsel.value else None


def _stamp_scope(scope: Scope, *, loopback: bool, claims: object | None) -> None:
    state = scope.get("state")
    if not isinstance(state, dict):
        state = {}
        scope["state"] = state
    state["dashboard_auth_loopback"] = loopback
    if claims is not None:
        state["dashboard_auth_authenticated"] = True
        state["dashboard_auth_jti"] = getattr(claims, "jti", "")
        state["dashboard_auth_expires_at"] = getattr(claims, "expires_at", None)


__all__ = [
    "AUTH_REQUIRED_BODY",
    "DashboardAuthMiddleware",
    "PROTECTED_PREFIXES",
    "PUBLIC_PATHS",
    "is_loopback_host",
    "path_is_protected",
    "session_token_from_headers",
]
