"""Interactive OAuth 2.1 authorization-code + PKCE flow for MCP servers.

:mod:`atlas.mcp.oauth` owns the non-interactive half of an MCP OAuth grant:
bearer injection, single-flight refresh, and durability through
:class:`atlas.models.credential_store.LocalCredentialStore` (via
``LocalCredentialSource``).  This module owns the half a human is required for:

1. **Authorization Server Metadata discovery** (RFC 8414): try
   ``/.well-known/oauth-authorization-server`` first, then the OpenID Connect
   ``/.well-known/openid-configuration`` fallbacks.  A metadata document whose
   ``issuer`` does not match the URL it was discovered from is refused.
2. **Dynamic Client Registration** (RFC 7591): POST the client metadata to the
   advertised ``registration_endpoint`` when the operator did not configure a
   static ``client_id``.
3. **PKCE S256** (RFC 7636): a fresh 64-character ``code_verifier`` per attempt;
   the ``code_challenge`` is ``base64url(sha256(verifier))`` without padding.
   A server that advertises only ``plain`` is refused rather than downgraded.
4. **Loopback callback receiver**: a real ``asyncio`` HTTP server bound to
   ``127.0.0.1`` on a random port.  Every query is validated against the
   single ``state`` minted for this attempt; malformed, duplicated, or
   mismatched parameters get a 400 and never settle the flow.  The listener is
   always closed by :meth:`OAuthAuthorizationFlow.authorize`'s ``finally``.
5. **Token exchange and durable commit**: the authorization code plus the
   original verifier is exchanged at the discovered token endpoint and the
   resulting grant is written through :meth:`OAuthCredentialManager.store_tokens`
   — the same ``LocalCredentialStore`` record the refresh path reads.

Security posture (mirrors DSH ``assertOAuthUrl`` / callback validation):

* endpoints and the browser URL must be HTTPS, or HTTP only on a loopback host;
* callback ``state`` comparison uses :func:`secrets.compare_digest`;
* exactly one ``state``/``code``/``error`` parameter is accepted, and ``code``
  plus ``error`` together is a malformed callback;
* token, verifier, and authorization-code values never appear in ``repr``,
  logs, status dictionaries, or exception messages.

The HTTP layer is injectable (``http_get`` / ``http_post``) so tests never need
a network, while the default adapters use ``httpx`` with redirects disabled.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import secrets
import time
import webbrowser
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import structlog

from atlas.mcp.oauth import (
    OAuthConfigError,
    OAuthCredentialManager,
    OAuthError,
    OAuthErrorKind,
    OAuthGrant,
    OAuthTokens,
    _response_payload,
    default_record_key,
    local_credential_source,
)

log = structlog.get_logger()

__all__ = [
    "AuthorizationCodeResult",
    "AuthorizationServerMetadata",
    "LoopbackCallbackReceiver",
    "OAuthAuthorizationDeniedError",
    "OAuthAuthorizationFlow",
    "OAuthCallbackTimeoutError",
    "OAuthDiscoveryError",
    "OAuthPKCEError",
    "OAuthRegistrationError",
    "PKCEParameters",
    "ProtectedResourceMetadata",
    "authorize_mcp_server",
    "build_authorization_url",
    "discover_authorization_server_metadata",
    "discover_protected_resource_metadata",
    "discovery_urls",
    "exchange_authorization_code",
    "protected_resource_discovery_urls",
    "register_client",
    "select_code_challenge_method",
    "validate_oauth_url",
]

#: One GET request: ``(url, headers)`` returns a mapping or an httpx-like
#: response.  Tests inject in-memory objects; production uses ``httpx``.
HttpGet = Callable[[str, dict[str, str]], Awaitable[Any]]
#: One POST request: ``(url, json_or_form, headers)``.  ``json_body=True``
#: selects a JSON body (RFC 7591); otherwise ``application/x-www-form-urlencoded``.
HttpPost = Callable[..., Awaitable[Any]]

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_VERIFIER_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"
_VERIFIER_MIN = 43
_VERIFIER_MAX = 128
_SUPPORTED_CLIENT_AUTH_METHODS = frozenset(
    {"none", "client_secret_basic", "client_secret_post"}
)


class OAuthDiscoveryError(OAuthError):
    """Authorization Server Metadata could not be discovered or validated."""

    permanent = True

    def __init__(self, message: str) -> None:
        super().__init__(OAuthErrorKind.METADATA, message)


class OAuthRegistrationError(OAuthError):
    """RFC 7591 dynamic client registration failed."""

    permanent = True

    def __init__(self, message: str) -> None:
        super().__init__(OAuthErrorKind.REGISTRATION, message)


class OAuthPKCEError(OAuthError):
    """PKCE cannot be used safely (``S256`` unavailable or a bad verifier)."""

    permanent = True

    def __init__(self, message: str) -> None:
        super().__init__(OAuthErrorKind.PKCE, message)


class OAuthCallbackTimeoutError(OAuthError):
    """No valid callback arrived before the attempt deadline."""

    permanent = False

    def __init__(self, message: str = "OAuth callback timed out") -> None:
        super().__init__(OAuthErrorKind.TIMEOUT, message)


class OAuthAuthorizationDeniedError(OAuthError):
    """The authorization server redirected back with an ``error``."""

    permanent = True

    def __init__(self, error: str, description: str | None = None) -> None:
        error = str(error or "access_denied")[:120]
        description = str(description)[:240] if description else None
        detail = f": {description}" if description else ""
        super().__init__(OAuthErrorKind.DENIED, f"authorization was not granted ({error}){detail}")
        self.error = error
        self.description = description


# ---------------------------------------------------------------------------
# URL policy
# ---------------------------------------------------------------------------


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def validate_oauth_url(url: str) -> str:
    """Return ``url`` when it is HTTPS or HTTP on a loopback host.

    This is the same policy DSH's ``assertOAuthUrl`` enforces.  A remote plain
    HTTP authorization or token endpoint would expose codes and tokens to the
    network, so it is refused instead of "best effort".
    """
    if not isinstance(url, str) or not url.strip():
        raise OAuthConfigError("OAuth endpoint URL is empty")
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise OAuthConfigError("OAuth endpoint URL is malformed") from exc
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and _hostname(url) in _LOOPBACK_HOSTS:
        return url
    raise OAuthConfigError("OAuth endpoints require HTTPS except for loopback HTTP")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise OAuthConfigError("OAuth server URL must be absolute")
    return f"{parts.scheme}://{parts.netloc}"


def _normalized_issuer(value: str) -> str:
    parts = urlsplit(value)
    if not parts.scheme or not parts.hostname:
        return ""
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    netloc = f"{host}:{port}" if port is not None else host
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]:{port}" if port is not None else f"[{host}]"
    return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def _challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _valid_verifier(verifier: str) -> bool:
    return (
        isinstance(verifier, str)
        and _VERIFIER_MIN <= len(verifier) <= _VERIFIER_MAX
        and all(character in _VERIFIER_ALPHABET for character in verifier)
    )


@dataclass(frozen=True, slots=True)
class PKCEParameters:
    """One RFC 7636 S256 verifier/challenge pair.

    ``code_verifier`` is ``repr=False``: a traceback or log line built from the
    dataclass must not leak the one value that proves possession of the code.
    """

    code_verifier: str = field(repr=False)
    code_challenge: str

    def __post_init__(self) -> None:
        if not _valid_verifier(self.code_verifier):
            raise OAuthPKCEError(
                f"code_verifier must be {_VERIFIER_MIN}-{_VERIFIER_MAX} unreserved characters",
            )
        if not isinstance(self.code_challenge, str) or not self.code_challenge:
            raise OAuthPKCEError("code_challenge must be a non-empty string")
        if self.code_challenge != _challenge_for(self.code_verifier):
            raise OAuthPKCEError("code_challenge does not match the verifier (S256)")

    @classmethod
    def generate(cls, *, length: int = 64) -> PKCEParameters:
        """Mint a fresh verifier from :mod:`secrets` and derive its challenge."""
        if not _VERIFIER_MIN <= int(length) <= _VERIFIER_MAX:
            raise OAuthPKCEError(
                f"verifier length must be {_VERIFIER_MIN}-{_VERIFIER_MAX}",
            )
        verifier = "".join(secrets.choice(_VERIFIER_ALPHABET) for _ in range(int(length)))
        return cls(code_verifier=verifier, code_challenge=_challenge_for(verifier))

    @classmethod
    def from_verifier(cls, verifier: str) -> PKCEParameters:
        return cls(code_verifier=verifier, code_challenge=_challenge_for(verifier))

    def verify(self, challenge: str) -> bool:
        """Constant-time check that ``challenge`` is this verifier's S256 digest."""
        if not isinstance(challenge, str):
            return False
        return secrets.compare_digest(self.code_challenge, challenge)


def select_code_challenge_method(metadata: AuthorizationServerMetadata) -> str:
    """Return ``"S256"`` or refuse a plaintext-only / unknown configuration.

    MCP OAuth 2.1 requires S256.  A server that explicitly advertises only
    ``plain`` is never downgraded: sending a reversible challenge is the exact
    failure mode PKCE exists to prevent.
    """
    advertised = {method.lower() for method in metadata.code_challenge_methods_supported}
    if advertised and "s256" not in advertised:
        raise OAuthPKCEError(
            "authorization server does not advertise S256 PKCE support",
        )
    return "S256"


# ---------------------------------------------------------------------------
# Metadata discovery
# ---------------------------------------------------------------------------


def discovery_urls(authorization_server: str) -> tuple[str, ...]:
    """Ordered RFC 8414 / OIDC discovery candidates for one issuer URL.

    A path-bearing issuer gets the RFC 8414 path-insertion form first, then the
    two OpenID Connect forms; a root issuer gets the root OAuth document then
    the root OpenID document.  This is the same ordering the MCP Python SDK's
    ``build_oauth_authorization_server_metadata_discovery_urls`` produces.
    """
    base = _origin(authorization_server)
    path = urlsplit(authorization_server).path.rstrip("/")
    if path:
        return (
            f"{base}/.well-known/oauth-authorization-server{path}",
            f"{base}/.well-known/openid-configuration{path}",
            f"{base}{path}/.well-known/openid-configuration",
        )
    return (
        f"{base}/.well-known/oauth-authorization-server",
        f"{base}/.well-known/openid-configuration",
    )


@dataclass(frozen=True, slots=True)
class ProtectedResourceMetadata:
    """RFC 9728 resource metadata: which authorization server protects it."""

    resource: str
    authorization_servers: tuple[str, ...] = ()
    scopes_supported: tuple[str, ...] = ()

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
        *,
        server_url: str,
    ) -> ProtectedResourceMetadata:
        if not isinstance(payload, Mapping):
            raise OAuthDiscoveryError("protected resource metadata is not an object")
        resource = payload.get("resource")
        if not isinstance(resource, str) or not resource:
            raise OAuthDiscoveryError("protected resource metadata has no resource")
        validate_oauth_url(resource)
        if _normalized_origin(resource) != _normalized_origin(server_url):
            raise OAuthDiscoveryError("protected resource metadata resource mismatch")
        servers = payload.get("authorization_servers")
        parsed: list[str] = []
        if isinstance(servers, (list, tuple)):
            for item in servers:
                if not isinstance(item, str) or not item:
                    raise OAuthDiscoveryError(
                        "protected resource metadata has an invalid authorization server",
                    )
                parsed.append(validate_oauth_url(item))
        return cls(
            resource=resource,
            authorization_servers=tuple(parsed),
            scopes_supported=_string_tuple(payload.get("scopes_supported")),
        )


def _normalized_origin(url: str) -> str:
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return ""
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}" if port is not None else f"{scheme}://{host}"


def protected_resource_discovery_urls(server_url: str) -> tuple[str, ...]:
    """Ordered RFC 9728 candidates: path-aware document first, root second."""
    base = _origin(server_url)
    path = urlsplit(server_url).path.rstrip("/")
    if path:
        return (
            f"{base}/.well-known/oauth-protected-resource{path}",
            f"{base}/.well-known/oauth-protected-resource",
        )
    return (f"{base}/.well-known/oauth-protected-resource",)


async def discover_protected_resource_metadata(
    server_url: str,
    *,
    http_get: HttpGet | None = None,
) -> ProtectedResourceMetadata | None:
    """Discover the MCP resource's authorization server (RFC 9728).

    An absent document (404/410) returns ``None`` so older servers can still
    fall back to the MCP server origin; a present but inconsistent document is
    a hard discovery failure.
    """
    validate_oauth_url(server_url)
    get = http_get or _default_http_get
    for candidate in protected_resource_discovery_urls(server_url):
        try:
            response = await get(candidate, {"Accept": "application/json"})
        except OAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure is transient
            raise OAuthError(
                OAuthErrorKind.UNAVAILABLE,
                f"protected resource metadata request failed: {type(exc).__name__}",
            ) from exc
        status, payload = await _read_json(response)
        if status is not None and status >= 500 or status == 429:
            raise OAuthError(
                OAuthErrorKind.UNAVAILABLE,
                f"protected resource metadata returned HTTP {status}",
            )
        if status == 200 and isinstance(payload, Mapping):
            return ProtectedResourceMetadata.from_payload(payload, server_url=server_url)
        if status in (404, 410) or (status is not None and status >= 400):
            continue
        if status == 200:
            raise OAuthDiscoveryError("protected resource metadata is not a JSON object")
    return None


@dataclass(frozen=True, slots=True)
class AuthorizationServerMetadata:
    """The RFC 8414 fields this client acts on."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    scopes_supported: tuple[str, ...] = ()
    code_challenge_methods_supported: tuple[str, ...] = ()
    token_endpoint_auth_methods_supported: tuple[str, ...] = ()
    response_types_supported: tuple[str, ...] = ()
    grant_types_supported: tuple[str, ...] = ()

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
        *,
        expected_issuer: str,
    ) -> AuthorizationServerMetadata:
        if not isinstance(payload, Mapping):
            raise OAuthDiscoveryError("authorization server metadata is not an object")
        issuer = payload.get("issuer")
        if not isinstance(issuer, str) or not issuer.strip():
            raise OAuthDiscoveryError("authorization server metadata has no issuer")
        issuer = issuer.strip()
        validate_oauth_url(issuer)
        expected = _normalized_issuer(expected_issuer)
        discovered = _normalized_issuer(issuer)
        if not expected or discovered != expected:
            # RFC 8414 §3.3: the issuer in the document must be the URL the
            # document was retrieved for.  A mismatch is how a compromised
            # well-known path redirects a client to someone else's AS.
            raise OAuthDiscoveryError("authorization server metadata issuer mismatch")
        authorization_endpoint = _required_endpoint(payload, "authorization_endpoint")
        token_endpoint = _required_endpoint(payload, "token_endpoint")
        registration_endpoint = payload.get("registration_endpoint")
        if registration_endpoint is not None:
            if not isinstance(registration_endpoint, str) or not registration_endpoint:
                raise OAuthDiscoveryError("registration_endpoint is not a URL string")
            validate_oauth_url(registration_endpoint)
        return cls(
            issuer=issuer,
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            registration_endpoint=registration_endpoint or None,
            scopes_supported=_string_tuple(payload.get("scopes_supported")),
            code_challenge_methods_supported=_string_tuple(
                payload.get("code_challenge_methods_supported"),
            ),
            token_endpoint_auth_methods_supported=_string_tuple(
                payload.get("token_endpoint_auth_methods_supported"),
            ),
            response_types_supported=_string_tuple(payload.get("response_types_supported")),
            grant_types_supported=_string_tuple(payload.get("grant_types_supported")),
        )

    @property
    def supports_s256(self) -> bool:
        return not self.code_challenge_methods_supported or any(
            method.lower() == "s256" for method in self.code_challenge_methods_supported
        )


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str) and item)


def _required_endpoint(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise OAuthDiscoveryError(f"authorization server metadata has no {key}")
    return validate_oauth_url(value.strip())


async def _read_json(response: Any) -> tuple[int | None, Any]:
    """Normalize a mapping or an httpx-like response into ``(status, payload)``."""
    if isinstance(response, Mapping):
        payload = dict(response)
        explicit = payload.pop("_status", None)
        status = int(explicit) if explicit is not None else 200
        return status, payload
    status = getattr(response, "status_code", None)
    json_method = getattr(response, "json", None)
    if not callable(json_method):
        return status, None
    try:
        payload = json_method()
        if inspect.isawaitable(payload):
            payload = await payload
    except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):  # malformed metadata is a discovery failure
        return status, None
    return status, payload


async def discover_authorization_server_metadata(
    authorization_server: str,
    *,
    http_get: HttpGet | None = None,
    headers: Mapping[str, str] | None = None,
) -> AuthorizationServerMetadata:
    """Discover and validate RFC 8414 metadata, with OIDC fallback.

    ``404``/``410`` advance to the next candidate; a 5xx or transport failure
    ends discovery as transient (a struggling AS is not a config error).  The
    returned document is bound to ``authorization_server``: a different
    ``issuer`` is refused even when every endpoint looks plausible.
    """
    validate_oauth_url(authorization_server)
    get = http_get or _default_http_get
    request_headers = {
        "Accept": "application/json",
        **dict(headers or {}),
    }
    last_status: int | None = None
    for candidate in discovery_urls(authorization_server):
        try:
            response = await get(candidate, request_headers)
        except OAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure is transient
            raise OAuthError(
                OAuthErrorKind.UNAVAILABLE,
                f"authorization server metadata request failed: {type(exc).__name__}",
            ) from exc
        status, payload = await _read_json(response)
        last_status = status
        if status is not None and status >= 500 or status == 429:
            raise OAuthError(
                OAuthErrorKind.UNAVAILABLE,
                f"authorization server metadata returned HTTP {status}",
            )
        if status == 200 and isinstance(payload, Mapping):
            return AuthorizationServerMetadata.from_payload(
                payload, expected_issuer=authorization_server,
            )
        if status in (404, 410):
            continue
        if status is not None and status >= 400:
            continue
        # A 200 with a non-object body is a broken document, not a fallback.
        if status == 200:
            raise OAuthDiscoveryError("authorization server metadata is not a JSON object")
    raise OAuthDiscoveryError(
        f"authorization server metadata not found (last HTTP {last_status})",
    )


# ---------------------------------------------------------------------------
# Dynamic client registration (RFC 7591)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OAuthClientInformation:
    """One registered public/confidential client; the secret is never in repr."""

    client_id: str
    client_secret: str | None = field(default=None, repr=False)
    token_endpoint_auth_method: str = "none"


async def register_client(
    metadata: AuthorizationServerMetadata,
    *,
    redirect_uri: str,
    client_name: str = "Atlas",
    scope: str | None = None,
    http_post: HttpPost | None = None,
) -> OAuthClientInformation:
    """Register this client with the authorization server (RFC 7591)."""
    endpoint = metadata.registration_endpoint
    if not endpoint:
        raise OAuthRegistrationError(
            "authorization server advertises no registration_endpoint",
        )
    validate_oauth_url(endpoint)
    validate_oauth_url(redirect_uri)
    body: dict[str, Any] = {
        "client_name": str(client_name or "Atlas"),
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if scope:
        body["scope"] = scope
    post = http_post or _default_http_post_json
    try:
        response = await post(
            endpoint,
            body,
            {"Accept": "application/json", "Content-Type": "application/json"},
        )
    except OAuthError:
        raise
    except Exception as exc:  # noqa: BLE001 - transport failure is transient
        raise OAuthError(
            OAuthErrorKind.UNAVAILABLE,
            f"client registration failed: {type(exc).__name__}",
        ) from exc
    status, payload = await _read_json(response)
    if status is not None and status >= 400:
        raise OAuthRegistrationError(f"client registration was rejected (HTTP {status})")
    if not isinstance(payload, Mapping):
        raise OAuthRegistrationError("client registration response is not a JSON object")
    client_id = payload.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthRegistrationError("client registration response has no client_id")
    method = payload.get("token_endpoint_auth_method", "none")
    if not isinstance(method, str) or method not in _SUPPORTED_CLIENT_AUTH_METHODS:
        raise OAuthRegistrationError("client registration returned an unsupported auth method")
    if (
        metadata.token_endpoint_auth_methods_supported
        and method not in metadata.token_endpoint_auth_methods_supported
    ):
        raise OAuthRegistrationError(
            "client registration method is not advertised by the authorization server",
        )
    secret = payload.get("client_secret")
    if secret is not None and (not isinstance(secret, str) or not secret):
        raise OAuthRegistrationError("client registration returned an unusable secret")
    if method != "none" and not secret:
        raise OAuthRegistrationError(
            "client registration requires a secret but returned none",
        )
    return OAuthClientInformation(
        client_id=client_id,
        client_secret=secret,
        token_endpoint_auth_method=method,
    )


# ---------------------------------------------------------------------------
# Authorization URL and code exchange
# ---------------------------------------------------------------------------


def build_authorization_url(
    metadata: AuthorizationServerMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    pkce: PKCEParameters,
    scope: str | None = None,
    resource: str | None = None,
) -> str:
    """Build the browser authorization URL with S256 PKCE and the attempt state."""
    if not isinstance(client_id, str) or not client_id:
        raise OAuthConfigError("authorization requires a client_id")
    if not isinstance(state, str) or not state:
        raise OAuthConfigError("authorization requires a state value")
    validate_oauth_url(metadata.authorization_endpoint)
    validate_oauth_url(redirect_uri)
    select_code_challenge_method(metadata)
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
    }
    if scope:
        params["scope"] = scope
    if resource:
        params["resource"] = resource
    separator = "&" if "?" in metadata.authorization_endpoint else "?"
    return f"{metadata.authorization_endpoint}{separator}{urlencode(params)}"


async def exchange_authorization_code(
    metadata: AuthorizationServerMetadata,
    *,
    code: str,
    pkce: PKCEParameters,
    client_id: str,
    redirect_uri: str,
    client_secret: str | None = None,
    resource: str | None = None,
    scope: str | None = None,
    http_post: Callable[..., Awaitable[Any]] | None = None,
    clock: Callable[[], float] = time.time,
) -> OAuthTokens:
    """Exchange the code at the discovered token endpoint (PKCE proof included)."""
    if not isinstance(code, str) or not code:
        raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "authorization code is empty")
    validate_oauth_url(metadata.token_endpoint)
    data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": pkce.code_verifier,
    }
    if client_secret:
        data["client_secret"] = client_secret
    if resource:
        data["resource"] = resource
    if scope:
        data["scope"] = scope
    post = http_post or _default_http_post_form
    try:
        response = await post(
            metadata.token_endpoint,
            data,
            {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
    except OAuthError:
        raise
    except Exception as exc:  # noqa: BLE001 - transport failure is transient
        raise OAuthError(
            OAuthErrorKind.UNAVAILABLE,
            f"authorization code exchange failed: {type(exc).__name__}",
        ) from exc
    try:
        payload = await _response_payload(response)
    except OAuthError:
        raise
    return OAuthTokens.from_payload(payload, now=clock())


# ---------------------------------------------------------------------------
# Loopback callback receiver
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AuthorizationCodeResult:
    """One validated callback: a code, or the server's refusal."""

    state: str
    code: str | None = field(default=None, repr=False)
    error: str | None = None
    error_description: str | None = None
    issuer: str | None = None


_CALLBACK_RECEIVED = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>Atlas</title></head>"
    "<body><p>已收到授权，可以关闭此页并回到 Atlas。</p>"
    "<p>Authorization received. You may close this page and return to Atlas.</p>"
    "</body></html>"
)
_CALLBACK_INCOMPLETE = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>Atlas</title></head>"
    "<body><p>授权未完成，请回到 Atlas 重试。</p>"
    "<p>Authorization was not completed. Return to Atlas and retry.</p>"
    "</body></html>"
)


class LoopbackCallbackReceiver:
    """A one-shot HTTP listener on ``127.0.0.1:<random port>``.

    The listener accepts exactly one valid callback.  Invalid attempts (wrong
    path, missing/duplicated/mismatched ``state``, ``code`` and ``error``
    together) get a 400 and leave the flow waiting for the real redirect; a
    second valid callback after the first gets a 410.
    """

    def __init__(
        self,
        *,
        state: str,
        path: str = "/mcp/oauth/callback",
        timeout: float = 300.0,
        host: str = "127.0.0.1",
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            # Requirement, not style: a wildcard/non-loopback bind would let a
            # remote page race the browser to our authorization code.
            raise OAuthConfigError("the OAuth callback listener must bind a loopback host")
        if not isinstance(state, str) or not state:
            raise OAuthConfigError("the OAuth callback receiver requires a state")
        if not path.startswith("/"):
            raise OAuthConfigError("the OAuth callback path must start with /")
        self.state = state
        self.path = path
        self.timeout = max(0.05, float(timeout))
        self.host = host
        self._server: asyncio.AbstractServer | None = None
        self._port: int | None = None
        self._result: asyncio.Future[AuthorizationCodeResult] | None = None
        self._consumed = False
        self._closed = False

    async def start(self) -> LoopbackCallbackReceiver:
        if self._server is not None:
            return self
        loop = asyncio.get_running_loop()
        self._result = loop.create_future()
        try:
            self._server = await asyncio.start_server(
                self._handle_connection, host="127.0.0.1", port=0,
            )
        except OSError as exc:
            raise OAuthError(
                OAuthErrorKind.CALLBACK,
                f"OAuth callback listener could not bind: {type(exc).__name__}",
            ) from exc
        sockets = self._server.sockets or ()
        if not sockets:
            await self.close()
            raise OAuthError(OAuthErrorKind.CALLBACK, "OAuth callback listener has no socket")
        self._port = int(sockets[0].getsockname()[1])
        return self

    @property
    def port(self) -> int:
        if self._port is None:
            raise OAuthConfigError("the OAuth callback listener has not started")
        return self._port

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.path}"

    async def wait(self, timeout: float | None = None) -> AuthorizationCodeResult:
        if self._result is None:
            raise OAuthConfigError("the OAuth callback listener has not started")
        deadline = self.timeout if timeout is None else max(0.05, float(timeout))
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), deadline)
        except TimeoutError as exc:
            raise OAuthCallbackTimeoutError(
                f"no OAuth callback arrived within {deadline:.1f}s",
            ) from exc

    async def close(self) -> None:
        """Stop listening and release the socket; safe to call repeatedly."""
        if self._closed:
            return
        self._closed = True
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except (OSError, RuntimeError, TimeoutError, ConnectionError) as exc:  # closing a dead listener is not a flow failure
                log.debug("mcp.oauth_callback_close_failed", error_type=type(exc).__name__)
        future = self._result
        if future is not None and not future.done():
            future.cancel()

    async def __aenter__(self) -> LoopbackCallbackReceiver:
        return await self.start()

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.close()

    # -- request handling ---------------------------------------------------

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            request_line = raw.split(b"\r\n", 1)[0].decode("ascii", "replace")
            parts = request_line.split(" ")
            if len(parts) != 3 or parts[0] != "GET":
                await _respond(writer, 405, _CALLBACK_INCOMPLETE)
                return
            target = parts[1]
            split = urlsplit(target)
            if split.path != self.path:
                await _respond(writer, 404, _CALLBACK_INCOMPLETE)
                return
            query = parse_qs(split.query, keep_blank_values=True)
            states = query.get("state", [])
            if len(states) != 1 or not secrets.compare_digest(states[0], self.state):
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            codes = query.get("code", [])
            errors = query.get("error", [])
            if (
                len(codes) > 1
                or len(errors) > 1
                or (codes and errors)
                or (not codes and not errors)
            ):
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            if codes and not codes[0]:
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            if errors and not errors[0]:
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            issuers = query.get("iss", [])
            if len(issuers) > 1:
                await _respond(writer, 400, _CALLBACK_INCOMPLETE)
                return
            if self._consumed or (self._result is not None and self._result.done()):
                await _respond(writer, 410, _CALLBACK_INCOMPLETE)
                return
            self._consumed = True
            result = AuthorizationCodeResult(
                state=states[0],
                code=codes[0] if codes else None,
                error=errors[0] if errors else None,
                error_description=(query.get("error_description") or [None])[0],
                issuer=issuers[0] if issuers else None,
            )
            if self._result is not None:
                self._result.set_result(result)
            await _respond(writer, 200, _CALLBACK_RECEIVED)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError):  # a broken client must not kill the listener
            with _Suppress():
                await _respond(writer, 500, _CALLBACK_INCOMPLETE)
        finally:
            with _Suppress():
                writer.close()
                await writer.wait_closed()


class _Suppress:
    """Tiny context manager: ignore connection-teardown errors only."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> bool:
        return True


_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    410: "Gone",
    500: "Internal Server Error",
}


async def _respond(
    writer: asyncio.StreamWriter,
    status: int,
    body: str,
) -> None:
    reason = _REASONS.get(status, "OK")
    encoded = body.encode("utf-8")
    writer.write(
        (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "Cache-Control: no-store\r\n"
            "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\n"
            f"Content-Length: {len(encoded)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        + encoded
    )
    await writer.drain()


# ---------------------------------------------------------------------------
# Interactive flow
# ---------------------------------------------------------------------------


class OAuthAuthorizationFlow:
    """One explicit browser authorization attempt ending in a stored grant.

    Call :meth:`authorize`; it owns the listener, the state, the PKCE pair, and
    the cleanup.  The flow never refreshes or uses a grant; it only produces one
    for :class:`OAuthCredentialManager` to persist and reuse.
    """

    def __init__(
        self,
        *,
        server_url: str,
        credentials: OAuthCredentialManager,
        client_name: str = "Atlas",
        redirect_path: str = "/mcp/oauth/callback",
        http_get: HttpGet | None = None,
        http_post: HttpPost | None = None,
        opener: Callable[[str], Any] | None = None,
        timeout: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(credentials, OAuthCredentialManager):
            raise OAuthConfigError("OAuthAuthorizationFlow requires an OAuthCredentialManager")
        if not isinstance(server_url, str) or not server_url:
            raise OAuthConfigError("OAuthAuthorizationFlow requires a server URL")
        validate_oauth_url(server_url)
        if not redirect_path.startswith("/"):
            raise OAuthConfigError("redirect_path must start with /")
        self.server_url = server_url
        self.credentials = credentials
        self.client_name = str(client_name or "Atlas")
        self.redirect_path = redirect_path
        self.http_get = http_get
        self.http_post = http_post
        self.opener = opener
        self.timeout = max(0.1, float(timeout))
        self.clock = clock

    async def authorize(
        self,
        *,
        authorization_server: str | None = None,
        scope: str | None = None,
        resource: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        use_dynamic_registration: bool = True,
        timeout: float | None = None,
    ) -> OAuthGrant:
        """Run discovery → registration → browser → callback → token → store."""
        if authorization_server:
            issuer_url = authorization_server
        else:
            # RFC 9728 first: the MCP resource may name a different
            # authorization server than its own origin. Absent metadata falls
            # back to the origin, preserving older MCP deployments.
            resource_metadata = await discover_protected_resource_metadata(
                self.server_url, http_get=self.http_get,
            )
            if resource_metadata and resource_metadata.authorization_servers:
                issuer_url = resource_metadata.authorization_servers[0]
            else:
                issuer_url = _origin(self.server_url)
        metadata = await discover_authorization_server_metadata(
            issuer_url, http_get=self.http_get,
        )
        select_code_challenge_method(metadata)
        effective_scope = scope or self.credentials.scope
        effective_resource = resource or self.credentials.resource
        pkce = PKCEParameters.generate()
        state = secrets.token_urlsafe(32)

        chosen_client_id = client_id or self.credentials.client_id
        chosen_secret = client_secret or self.credentials.client_secret
        explicit_secret = client_secret

        receiver = LoopbackCallbackReceiver(
            state=state, path=self.redirect_path, timeout=self.timeout,
        )
        try:
            await receiver.start()
            redirect_uri = receiver.redirect_uri
            if not chosen_client_id:
                if not use_dynamic_registration:
                    raise OAuthRegistrationError(
                        "no client_id configured and dynamic registration is disabled",
                    )
                registered = await register_client(
                    metadata,
                    redirect_uri=redirect_uri,
                    client_name=self.client_name,
                    scope=effective_scope,
                    http_post=self.http_post,
                )
                chosen_client_id = registered.client_id
                if explicit_secret is None:
                    chosen_secret = registered.client_secret
            self.credentials.configure_authorization(
                token_endpoint=metadata.token_endpoint,
                client_id=chosen_client_id,
                client_secret=chosen_secret,
                scope=effective_scope,
                resource=effective_resource,
            )
            url = build_authorization_url(
                metadata,
                client_id=chosen_client_id,
                redirect_uri=redirect_uri,
                state=state,
                pkce=pkce,
                scope=effective_scope,
                resource=effective_resource,
            )
            await self._open(url)
            outcome = await receiver.wait(timeout or self.timeout)
        finally:
            await receiver.close()

        if outcome.error:
            raise OAuthAuthorizationDeniedError(outcome.error, outcome.error_description)
        if outcome.issuer and _normalized_issuer(outcome.issuer) != _normalized_issuer(
            metadata.issuer,
        ):
            # RFC 9207: a callback carrying ``iss`` must name the issuer this
            # attempt actually started at, otherwise a mix-up attack is being
            # attempted and the code must not be exchanged.
            raise OAuthError(
                OAuthErrorKind.CALLBACK,
                "authorization response issuer mismatch",
            )
        if not outcome.code:
            raise OAuthError(OAuthErrorKind.CALLBACK, "authorization callback carried no code")
        tokens = await exchange_authorization_code(
            metadata,
            code=outcome.code,
            pkce=pkce,
            client_id=chosen_client_id,
            redirect_uri=redirect_uri,
            client_secret=chosen_secret,
            resource=effective_resource,
            scope=effective_scope,
            http_post=self.http_post,
            clock=self.clock,
        )
        grant = self.credentials.store_tokens(tokens)
        log.info(
            "mcp.oauth_authorized",
            server=self.credentials.server_name or self.credentials.server_url,
            issuer=metadata.issuer,
            has_refresh_token=bool(tokens.refresh_token),
            expires_at=tokens.expires_at,
        )
        return grant

    async def _open(self, url: str) -> None:
        validate_oauth_url(url)
        opener = self.opener or (lambda target: webbrowser.open(target))
        if inspect.iscoroutinefunction(opener):
            await opener(url)
            return
        result = await asyncio.to_thread(opener, url)
        if inspect.isawaitable(result):
            await result


# ---------------------------------------------------------------------------
# One-call production entry point
# ---------------------------------------------------------------------------


async def authorize_mcp_server(
    *,
    server_name: str,
    server_url: str,
    store: Any | None = None,
    authorization_server: str | None = None,
    scope: str | None = None,
    resource: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    client_name: str = "Atlas",
    opener: Callable[[str], Any] | None = None,
    http_get: HttpGet | None = None,
    http_post: HttpPost | None = None,
    timeout: float = 300.0,
) -> OAuthGrant:
    """Authorize one configured MCP server and persist the grant.

    This is the production entry point the management surface can call: it
    builds the same :class:`OAuthCredentialManager` the connection path uses
    (``LocalCredentialSource`` over :class:`LocalCredentialStore`) and runs the
    full interactive flow, so the refresh path later reads the record this call
    wrote — there is no second credential store or plaintext side file.
    """
    source = local_credential_source(server_name, store=store)
    manager = OAuthCredentialManager(
        server_url=server_url,
        credential_source=source,
        record_key=default_record_key(server_name),
        server_name=server_name,
        scope=scope,
        resource=resource,
        client_id=client_id,
        client_secret=client_secret,
    )
    flow = OAuthAuthorizationFlow(
        server_url=server_url,
        credentials=manager,
        client_name=client_name,
        http_get=http_get,
        http_post=http_post,
        opener=opener,
        timeout=timeout,
    )
    return await flow.authorize(
        authorization_server=authorization_server,
        scope=scope,
        resource=resource,
        client_id=client_id,
        client_secret=client_secret,
    )


# ---------------------------------------------------------------------------
# Default HTTP adapters
# ---------------------------------------------------------------------------


async def _default_http_get(url: str, headers: dict[str, str]) -> Any:
    import httpx

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
        return await client.get(url, headers=headers)


async def _default_http_post_form(
    url: str,
    data: dict[str, str],
    headers: dict[str, str],
) -> Any:
    import httpx

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
        return await client.post(url, data=data, headers=headers)


async def _default_http_post_json(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> Any:
    import httpx

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False, trust_env=False) as client:
        return await client.post(url, content=json.dumps(body), headers=headers)
