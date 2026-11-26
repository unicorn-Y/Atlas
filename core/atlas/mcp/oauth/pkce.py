"""RFC 7636 PKCE helpers and the authorization-code token exchange.

The module is deliberately transport-agnostic: every HTTP call is an injected
``http_post`` callable so tests can drive a real loopback server, and the
production default uses ``httpx``. Authorization URLs are restricted to HTTPS,
with loopback HTTP as the single exception required by desktop OAuth clients.
Codes and verifiers never appear in exception messages or logs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from atlas.mcp.oauth.manager import OAuthError, OAuthErrorKind, OAuthTokens

__all__ = [
    "OAuthAuthorizationDenied",
    "OAuthStateMismatch",
    "PkcePair",
    "build_authorization_url",
    "exchange_authorization_code",
    "generate_pkce",
    "parse_callback_url",
    "validate_authorization_url",
]

#: RFC 7636 §4.1: verifier length bounds and the unreserved alphabet.
VERIFIER_MIN_LENGTH = 43
VERIFIER_MAX_LENGTH = 128
VERIFIER_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
_VERIFIER_RE = re.compile(r"[A-Za-z0-9\-._~]+\Z")

#: Hosts for which plain HTTP is acceptable for loopback redirects/endpoints.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: Reserved authorization-request parameters that ``extra`` must not override.
_RESERVED_AUTHORIZATION_PARAMS = frozenset(
    {
        "response_type",
        "client_id",
        "redirect_uri",
        "state",
        "code_challenge",
        "code_challenge_method",
        "scope",
    }
)

#: Token endpoint POST contract: ``(url, form, headers) -> (status, payload)``.
TokenHttpPost = Callable[
    [str, dict[str, str], dict[str, str]], Awaitable[tuple[int, Mapping[str, Any]]]
]


class OAuthStateMismatch(OAuthError):  # noqa: N818 - public name fixed by the API contract
    """The callback ``state`` does not match the value this attempt sent."""

    permanent = True

    def __init__(self) -> None:
        super().__init__(OAuthErrorKind.CALLBACK, "OAuth callback state does not match")


class OAuthAuthorizationDenied(OAuthError):  # noqa: N818 - public name fixed by the API contract
    """The authorization server redirected back with an ``error`` parameter."""

    permanent = True

    def __init__(self, error: str, description: str | None = None) -> None:
        error = str(error or "access_denied")[:120]
        detail = f": {str(description)[:240]}" if description else ""
        super().__init__(OAuthErrorKind.DENIED, f"authorization was not granted ({error}){detail}")
        self.error = error
        self.description = str(description)[:240] if description else None


@dataclass(frozen=True, slots=True)
class PkcePair:
    """One S256 verifier/challenge pair; the verifier is hidden from ``repr``."""

    verifier: str = field(repr=False)
    challenge: str
    method: str = "S256"

    def __post_init__(self) -> None:
        if not isinstance(self.verifier, str) or not _valid_verifier(self.verifier):
            raise OAuthError(
                OAuthErrorKind.PKCE,
                f"code_verifier must be {VERIFIER_MIN_LENGTH}-{VERIFIER_MAX_LENGTH} "
                "RFC 7636 unreserved characters",
            )
        if not isinstance(self.challenge, str) or not self.challenge:
            raise OAuthError(OAuthErrorKind.PKCE, "code_challenge must be a non-empty string")
        if self.method != "S256":
            raise OAuthError(OAuthErrorKind.PKCE, "only the S256 PKCE method is supported")
        if not secrets.compare_digest(self.challenge, challenge_for(self.verifier)):
            raise OAuthError(
                OAuthErrorKind.PKCE,
                "code_challenge does not match the verifier (S256)",
            )

    def verify(self, challenge: str) -> bool:
        """Constant-time check that ``challenge`` is this verifier's S256 digest."""
        if not isinstance(challenge, str):
            return False
        return secrets.compare_digest(self.challenge, challenge)


def _valid_verifier(verifier: str) -> bool:
    return (
        isinstance(verifier, str)
        and VERIFIER_MIN_LENGTH <= len(verifier) <= VERIFIER_MAX_LENGTH
        and _VERIFIER_RE.fullmatch(verifier) is not None
    )


def challenge_for(verifier: str) -> str:
    """RFC 7636 S256 challenge: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_pkce(*, verifier: str | None = None) -> PkcePair:
    """Mint a PKCE pair, or derive the challenge for an explicit verifier."""
    if verifier is None:
        verifier = "".join(secrets.choice(VERIFIER_ALPHABET) for _ in range(64))
    if not isinstance(verifier, str) or not _valid_verifier(verifier):
        raise OAuthError(
            OAuthErrorKind.PKCE,
            f"code_verifier must be {VERIFIER_MIN_LENGTH}-{VERIFIER_MAX_LENGTH} "
            "RFC 7636 unreserved characters",
        )
    return PkcePair(verifier=verifier, challenge=challenge_for(verifier))


def validate_authorization_url(url: str) -> str:
    """Return ``url`` when it is HTTPS, or loopback HTTP as the only exception.

    A remote plain-HTTP authorization endpoint would expose the authorization
    code to the network, so it is refused rather than retried.
    """
    if not isinstance(url, str) or not url.strip():
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization URL is empty")
    if any(character.isspace() or ord(character) < 0x20 for character in url):
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization URL contains whitespace or controls")
    try:
        parts = urlsplit(url)
        hostname = (parts.hostname or "").lower()
        _ = parts.port  # accessing it validates a malformed port
    except ValueError as exc:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization URL is malformed") from exc
    if "@" in parts.netloc:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization URL must not include userinfo")
    if parts.fragment:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization URL must not include a fragment")
    if parts.scheme == "https" and hostname:
        return url
    if parts.scheme == "http" and hostname in LOOPBACK_HOSTS:
        return url
    raise OAuthError(
        OAuthErrorKind.CONFIG,
        "authorization URLs require HTTPS except for loopback HTTP",
    )


def build_authorization_url(
    authorization_endpoint: str,
    *,
    client_id: str,
    redirect_uri: str,
    scopes: str | Sequence[str] | None,
    state: str,
    code_challenge: str,
    extra: Mapping[str, str] | None = None,
) -> str:
    """Build the browser URL for an authorization-code request with S256 PKCE."""
    endpoint = validate_authorization_url(authorization_endpoint)
    validate_authorization_url(redirect_uri)
    if not isinstance(client_id, str) or not client_id:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization requires a client_id")
    if not isinstance(state, str) or not state:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization requires a state value")
    if not isinstance(code_challenge, str) or not code_challenge:
        raise OAuthError(OAuthErrorKind.CONFIG, "authorization requires a code_challenge")
    params: dict[str, str] = {}
    if extra:
        for key, value in extra.items():
            name = str(key)
            if name in _RESERVED_AUTHORIZATION_PARAMS:
                raise OAuthError(
                    OAuthErrorKind.CONFIG,
                    f"extra authorization parameter {name!r} would override a required field",
                )
            params[name] = str(value)
    params.update(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    scope = _scope_text(scopes)
    if scope:
        params["scope"] = scope
    separator = "&" if "?" in endpoint else "?"
    return f"{endpoint}{separator}{urlencode(params)}"


def _scope_text(scopes: str | Sequence[str] | None) -> str:
    if scopes is None:
        return ""
    if isinstance(scopes, str):
        return scopes.strip()
    if isinstance(scopes, Sequence):
        return " ".join(str(item).strip() for item in scopes if str(item).strip())
    raise OAuthError(OAuthErrorKind.CONFIG, "scopes must be a string or a sequence of strings")


def parse_callback_url(url: str, *, expected_state: str) -> str:
    """Validate a redirect callback and return its authorization code.

    Raises :class:`OAuthAuthorizationDenied` when the server reported an error,
    :class:`OAuthStateMismatch` when ``state`` differs from the attempt value,
    and a typed ``OAuthError`` when no code is present.
    """
    if not isinstance(url, str) or not url:
        raise OAuthError(OAuthErrorKind.CALLBACK, "OAuth callback URL is empty")
    if not isinstance(expected_state, str) or not expected_state:
        raise OAuthError(
            OAuthErrorKind.CONFIG,
            "OAuth callback validation requires an expected state",
        )
    try:
        query = urlsplit(url).query
    except ValueError as exc:
        raise OAuthError(OAuthErrorKind.CALLBACK, "OAuth callback URL is malformed") from exc
    params = parse_qs(query, keep_blank_values=True)
    error = (params.get("error") or [""])[0]
    if error:
        description = (params.get("error_description") or [None])[0]
        raise OAuthAuthorizationDenied(error, description)
    state = (params.get("state") or [""])[0]
    if not isinstance(state, str) or not state:
        raise OAuthStateMismatch()
    if not secrets.compare_digest(expected_state, state):
        raise OAuthStateMismatch()
    code = (params.get("code") or [""])[0]
    if not isinstance(code, str) or not code:
        raise OAuthError(OAuthErrorKind.CALLBACK, "OAuth callback did not include a code")
    return code


async def exchange_authorization_code(
    *,
    token_endpoint: str,
    code: str,
    redirect_uri: str,
    client_id: str,
    code_verifier: str,
    http_post: TokenHttpPost,
    timeout: float = 30.0,
) -> OAuthTokens:
    """Exchange an authorization code at the token endpoint (S256 proof included).

    Failures are mapped to typed :class:`OAuthError` subclasses with stable
    kinds; the authorization code and PKCE verifier never appear in the text.
    """
    if not isinstance(code, str) or not code:
        raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "authorization code is empty")
    if not isinstance(code_verifier, str) or not _valid_verifier(code_verifier):
        raise OAuthError(OAuthErrorKind.PKCE, "code_verifier is not a valid RFC 7636 value")
    if not isinstance(token_endpoint, str) or not token_endpoint:
        raise OAuthError(OAuthErrorKind.CONFIG, "token endpoint is empty")
    if timeout <= 0:
        raise OAuthError(OAuthErrorKind.CONFIG, "token exchange timeout must be positive")
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    try:
        status, payload = await asyncio.wait_for(
            http_post(token_endpoint, form, headers), timeout=timeout
        )
    except TimeoutError as exc:
        raise OAuthError(OAuthErrorKind.TIMEOUT, "token endpoint timed out") from exc
    except Exception as exc:  # noqa: BLE001 - always re-raised as a typed OAuth failure
        raise OAuthError(
            OAuthErrorKind.UNAVAILABLE,
            f"token endpoint request failed: {type(exc).__name__}",
        ) from exc
    if not isinstance(status, int) or isinstance(status, bool):
        raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "token endpoint returned no HTTP status")
    if not isinstance(payload, Mapping):
        raise OAuthError(
            OAuthErrorKind.INVALID_RESPONSE,
            "token endpoint returned a non-object body",
        )
    if status >= 500 or status == 429:
        raise OAuthError(
            OAuthErrorKind.UNAVAILABLE,
            f"token endpoint returned HTTP {status}",
        )
    if status >= 400:
        error_code = payload.get("error")
        detail = f" ({str(error_code)[:80]})" if error_code else ""
        raise OAuthError(
            OAuthErrorKind.REJECTED,
            f"token endpoint rejected the authorization code{detail}",
        )
    try:
        tokens = OAuthTokens.from_payload(payload, now=time.time())
    except OAuthError as exc:
        raise OAuthError(
            OAuthErrorKind.INVALID_RESPONSE,
            "token endpoint returned an unusable response",
        ) from exc
    if not isinstance(tokens.token_type, str) or tokens.token_type.lower() != "bearer":
        raise OAuthError(
            OAuthErrorKind.INVALID_RESPONSE,
            "token endpoint did not return a bearer access token",
        )
    if tokens.expires_in is not None and not (
        math.isfinite(tokens.expires_in) and tokens.expires_in > 0
    ):
        raise OAuthError(
            OAuthErrorKind.INVALID_RESPONSE,
            "token endpoint returned an invalid expires_in",
        )
    return tokens
