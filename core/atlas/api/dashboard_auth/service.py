"""Dashboard auth service: password state, session tokens, limiter and audit sink.

One instance owns the files under a data root. It verifies a password against the
persisted hash, mints HMAC-signed session tokens, verifies presented tokens
(current or rotated-out secret), and exposes the shared failed-login limiter.
Import has no side effects; a secret is created only on first successful login
(or an explicit rotation).
"""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from atlas.api.dashboard_auth import passwords, tokens
from atlas.api.dashboard_auth.audit import AuthAuditLog
from atlas.api.dashboard_auth.limiter import LoginRateLimiter
from atlas.api.dashboard_auth.state import AuthState, AuthStateError

COOKIE_NAME = "atlas_dashboard_session"
DEFAULT_SESSION_TTL_SECONDS = tokens.DEFAULT_TTL_SECONDS


class AuthSetupError(RuntimeError):
    """First-run setup refused; ``code`` is ``already_configured`` or ``weak_password``."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class DashboardAuthService:
    """The single authority the middleware and auth router consult."""

    def __init__(
        self,
        state: AuthState,
        *,
        ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
        limiter: LoginRateLimiter | None = None,
        cookie_name: str = COOKIE_NAME,
        secure_cookie: bool | None = None,
    ) -> None:
        self.state = state
        self.ttl_seconds = int(ttl_seconds)
        self.limiter = limiter or LoginRateLimiter()
        self.cookie_name = cookie_name
        # ``None`` defers to the request: non-loopback responses always get Secure.
        self.secure_cookie = secure_cookie
        self.audit = AuthAuditLog(state.audit_path)

    @property
    def configured(self) -> bool:
        return self.state.configured

    def setup_password(self, password: str) -> None:
        """Set the first password; only meaningful on an unconfigured install."""
        if self.configured:
            raise AuthSetupError("仪表盘密码已设置，如需重设请删除密码文件后重启",
                                 code="already_configured")
        try:
            self.state.set_password(password)
        except passwords.WeakPasswordError as exc:
            raise AuthSetupError(str(exc), code="weak_password") from exc

    def authenticate(self, password: str, *, now: float | None = None) -> tokens.SignedToken | None:
        """Verify *password* and mint a session; ``None`` on any rejection."""
        if not self.configured:
            # Same derivation cost as a real reject: no "not configured" oracle.
            self.state.verify_password(password)
            return None
        if not self.state.verify_password(password):
            return None
        try:
            secret = self.state.set_signature_secret()
        except AuthStateError:
            return None
        return tokens.issue_token(secret, now=now, ttl_seconds=self.ttl_seconds)

    def verify_session(
        self, token: str | None, *, now: float | None = None,
    ) -> tokens.TokenClaims | None:
        """Verify a presented token; corrupt state or a bad token yields ``None``."""
        if not token:
            return None
        try:
            secrets = self.state.read_signature_secrets()
        except AuthStateError:
            return None
        return tokens.verify_token(token, secrets, now=now)

    def rotate_secret(self) -> None:
        """Install a new signing secret while accepting the previous one until restart."""
        self.state.rotate_signature_secret()

    def retry_after(self, client_key: str) -> float:
        return self.limiter.retry_after(client_key)

    def record_failure(self, client_key: str) -> None:
        self.limiter.record_failure(client_key)

    def reset_failures(self, client_key: str) -> None:
        self.limiter.reset(client_key)


def create_auth_service(
    data_root: str | Path | None = None,
    *,
    ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    password_iterations: int = passwords.DEFAULT_ITERATIONS,
    limiter: LoginRateLimiter | None = None,
    cookie_name: str = COOKIE_NAME,
    secure_cookie: bool | None = None,
    state: AuthState | None = None,
) -> DashboardAuthService:
    """Build the service for *data_root* (default: ``ATLAS_DATA_DIR``)."""
    resolved = state or AuthState(data_root, password_iterations=password_iterations)
    return DashboardAuthService(
        resolved,
        ttl_seconds=ttl_seconds,
        limiter=limiter,
        cookie_name=cookie_name,
        secure_cookie=secure_cookie,
    )


_default_service: DashboardAuthService | None = None
_default_lock = Lock()


def shared_auth_service() -> DashboardAuthService:
    """The process-wide default service for the configured data root (lazy)."""
    global _default_service
    with _default_lock:
        if _default_service is None:
            _default_service = create_auth_service()
        return _default_service


def set_shared_auth_service(service: DashboardAuthService | None) -> None:
    """Install the app-constructed service as the process default.

    The application factory calls this so the middleware, the auth router's
    fallback and any companion guard helper all verify against one instance.
    """
    global _default_service
    with _default_lock:
        _default_service = service


__all__ = [
    "AuthSetupError",
    "COOKIE_NAME",
    "DEFAULT_SESSION_TTL_SECONDS",
    "DashboardAuthService",
    "create_auth_service",
    "set_shared_auth_service",
    "shared_auth_service",
]
