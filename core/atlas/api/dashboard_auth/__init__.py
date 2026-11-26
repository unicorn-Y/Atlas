"""Dashboard authentication for non-loopback access.

Public surface:

* :class:`DashboardAuthMiddleware` — the ASGI gate for ``/dashboard``,
  ``/api/dashboard`` and ``/api/observability`` on non-loopback callers.
* :data:`router` — ``/api/dashboard/auth/{setup,login,logout,status}``.
* :func:`create_auth_service` — build the file-backed service for a data root.
* :func:`hash_password` / :func:`verify_password` — PBKDF2 helpers.

Importing the package creates no files and opens no store.
"""

from __future__ import annotations

from atlas.api.dashboard_auth.middleware import (
    DashboardAuthMiddleware,
    session_token_from_headers,
)
from atlas.api.dashboard_auth.passwords import (
    DEFAULT_ITERATIONS,
    MIN_PASSWORD_LENGTH,
    WeakPasswordError,
    hash_password,
    password_strength_error,
    verify_password,
)
from atlas.api.dashboard_auth.router import router
from atlas.api.dashboard_auth.service import (
    COOKIE_NAME,
    DEFAULT_SESSION_TTL_SECONDS,
    AuthSetupError,
    DashboardAuthService,
    create_auth_service,
    set_shared_auth_service,
    shared_auth_service,
)

__all__ = [
    "AuthSetupError",
    "COOKIE_NAME",
    "DEFAULT_ITERATIONS",
    "DEFAULT_SESSION_TTL_SECONDS",
    "DashboardAuthMiddleware",
    "DashboardAuthService",
    "MIN_PASSWORD_LENGTH",
    "WeakPasswordError",
    "create_auth_service",
    "hash_password",
    "password_strength_error",
    "router",
    "session_token_from_headers",
    "set_shared_auth_service",
    "shared_auth_service",
    "verify_password",
]
