"""HMAC-SHA256 signed session tokens for the local dashboard.

Wire format: ``v1.<payload_b64url>.<signature_b64url>`` where the payload is
compact JSON ``{"v", "kind", "sub", "iat", "exp", "jti"}`` and the signature is
HMAC-SHA256 over ``b"v1." + payload_b64url``. Verification tries every supplied
secret (current first, then rotated-out ones), compares signatures with
:func:`hmac.compare_digest`, enforces the expiry and rejects any malformed input.

Tokens are never logged by this module: callers get the string and the claim set
separately and audit systems are expected to record only ``jti``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass

TOKEN_PREFIX = "v1"
TOKEN_KIND = "dashboard_session"
DEFAULT_TTL_SECONDS = 12 * 60 * 60
MIN_TTL_SECONDS = 60
_MAX_TTL_SECONDS = 30 * 24 * 60 * 60
_MAX_TOKEN_LENGTH = 2048
_CLOCK_LEEWAY_SECONDS = 300
_SIGNING_CONTEXT = b"v1."


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """Verified claims of one session token."""

    subject: str
    issued_at: int
    expires_at: int
    jti: str


@dataclass(frozen=True, slots=True)
class SignedToken:
    """A freshly minted token plus the claims it carries."""

    token: str
    claims: TokenClaims


def issue_token(
    secret: bytes,
    *,
    now: float | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    subject: str = "dashboard",
    jti: str | None = None,
) -> SignedToken:
    """Mint one signed session token; *ttl_seconds* is clamped to a sane range."""
    if not secret:
        raise ValueError("signing secret must be non-empty")
    ttl = min(max(int(ttl_seconds), MIN_TTL_SECONDS), _MAX_TTL_SECONDS)
    issued = int(now if now is not None else time.time())
    claims = TokenClaims(
        subject=str(subject),
        issued_at=issued,
        expires_at=issued + ttl,
        jti=jti or secrets.token_urlsafe(16),
    )
    payload = {
        "v": 1,
        "kind": TOKEN_KIND,
        "sub": claims.subject,
        "iat": claims.issued_at,
        "exp": claims.expires_at,
        "jti": claims.jti,
    }
    encoded = _b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"),
    )
    signature = _sign(secret, encoded)
    return SignedToken(token=f"{TOKEN_PREFIX}.{encoded}.{signature}", claims=claims)


def verify_token(
    token: str | None,
    secrets: Sequence[bytes],
    *,
    now: float | None = None,
    leeway_seconds: int = _CLOCK_LEEWAY_SECONDS,
) -> TokenClaims | None:
    """Return the claims of a valid token, else ``None``; never raises on bad input."""
    if not token or not isinstance(token, str) or len(token) > _MAX_TOKEN_LENGTH:
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        return None
    _, encoded, supplied_signature = parts
    candidates = [secret for secret in secrets if secret]
    if not candidates:
        return None
    valid = False
    for secret in candidates:
        expected = _sign(secret, encoded)
        # Constant-time per candidate; verify all candidates so a rotation does
        # not short-circuit into a timing difference between secrets.
        valid = hmac.compare_digest(supplied_signature, expected) or valid
    if not valid:
        return None
    try:
        payload = json.loads(_b64decode(encoded))
    except (ValueError, TypeError, binascii.Error):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != TOKEN_KIND:
        return None
    try:
        issued_at = int(payload["iat"])
        expires_at = int(payload["exp"])
        subject = str(payload.get("sub") or "")
        jti = str(payload.get("jti") or "")
    except (KeyError, TypeError, ValueError):
        return None
    current = int(now if now is not None else time.time())
    if not jti or not subject:
        return None
    if expires_at <= current:
        return None
    if issued_at > current + int(leeway_seconds):
        return None
    return TokenClaims(subject=subject, issued_at=issued_at, expires_at=expires_at, jti=jti)


def _sign(secret: bytes, encoded_payload: str) -> str:
    digest = hmac.new(secret, _SIGNING_CONTEXT + encoded_payload.encode("ascii"),
                      hashlib.sha256).digest()
    return _b64encode(digest)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "TokenClaims",
    "SignedToken",
    "issue_token",
    "verify_token",
]
