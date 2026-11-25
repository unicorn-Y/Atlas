"""MCP OAuth credentials: header injection and single-flight refresh.

This module is ``atlas.mcp.oauth.manager``; the package ``__init__`` re-exports
every public name here, so historical ``from atlas.mcp.oauth import ...``
imports are unchanged. The manager owns one grant (access token plus optional
refresh token) for one MCP server endpoint. Tokens live behind an injected
credential source; the default adapter writes to
:class:`atlas.models.credential_store.LocalCredentialStore`,
so no module here ever persists a token in a plaintext side file. Tokens are
never included in logs, ``repr``, status dictionaries, or exception messages.

Refresh concurrency is single-flight: any number of concurrent 401s or expiry
checks share one in-flight refresh task, and a caller whose rejected token was
already replaced by a concurrent refresh returns the newer token without a
second HTTP call. The token HTTP exchange is an injected ``http_post`` callable
so tests never touch the network.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

import structlog

log = structlog.get_logger()

__all__ = [
    "CredentialSource",
    "HttpPost",
    "InMemoryCredentialSource",
    "LocalCredentialSource",
    "OAuthAuthorizationRequiredError",
    "OAuthConfigError",
    "OAuthCredentialManager",
    "OAuthError",
    "OAuthErrorKind",
    "OAuthGrant",
    "OAuthRefreshError",
    "OAuthTokens",
    "bearer_auth_flow",
    "default_credential_ref",
    "default_record_key",
    "local_credential_source",
]

#: Contract for one token endpoint call: ``(url, form_data, headers)`` returns
#: a mapping of the token response or an httpx-like response object.
HttpPost = Callable[[str, dict[str, str], dict[str, str]], Awaitable[Any]]

_REFRESH_FORM = "refresh_token"
_PERMANENT_OAUTH_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_client",
        "unauthorized_client",
        "invalid_request",
        "unsupported_grant_type",
        "access_denied",
    }
)
_REFRESH_TOKEN_MISSING = "the stored grant has no refresh token"


class OAuthErrorKind(StrEnum):
    """Stable kinds surfaced in diagnostics (never token values)."""

    MISSING = "missing"
    EXPIRED = "expired"
    BINDING = "binding"
    REJECTED = "rejected"
    INVALID_RESPONSE = "invalid_response"
    UNAVAILABLE = "unavailable"
    CONFIG = "config"
    STORE_FAILED = "store_failed"
    # Interactive authorization half (``oauth_flow``): discovery, dynamic
    # registration, PKCE, and the loopback callback have distinct stable kinds
    # so diagnostics can say which half of the flow failed without echoing a
    # token, verifier, or authorization code.
    METADATA = "metadata"
    REGISTRATION = "registration"
    PKCE = "pkce"
    CALLBACK = "callback"
    DENIED = "denied"
    TIMEOUT = "timeout"


class OAuthError(Exception):
    """Base OAuth failure; ``permanent`` says whether a retry can help."""

    permanent = True

    def __init__(self, kind: OAuthErrorKind | str, message: str = "") -> None:
        self.kind = OAuthErrorKind(kind) if not isinstance(kind, OAuthErrorKind) else kind
        super().__init__(message or self.kind.value)


class OAuthAuthorizationRequiredError(OAuthError):
    """No usable grant; a human must complete the authorization flow."""

    permanent = True

    def __init__(self, reason: str) -> None:
        super().__init__(reason, f"MCP authorization required: {reason}")
        self.reason = reason


class OAuthRefreshError(OAuthError):
    """A refresh exchange failed; transient failures set ``permanent=False``."""

    def __init__(self, kind: OAuthErrorKind | str, message: str = "", *, permanent: bool) -> None:
        self.permanent = bool(permanent)
        super().__init__(kind, message)


class OAuthConfigError(OAuthError):
    """The manager was constructed with an unusable endpoint or credential key."""

    permanent = True

    def __init__(self, message: str) -> None:
        super().__init__(OAuthErrorKind.CONFIG, message)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OAuthTokens:
    """One token response. Secret fields are excluded from ``repr``."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    token_type: str = "Bearer"
    scope: str | None = None
    expires_in: float | None = None
    expires_at: float | None = None
    issued_at: float | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "access_token": self.access_token,
            "token_type": self.token_type,
        }
        for key in ("refresh_token", "scope", "expires_in", "expires_at", "issued_at"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, now: float) -> OAuthTokens:
        if not isinstance(payload, Mapping):
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "token payload is not an object")
        access_token = payload.get("access_token", payload.get("accessToken"))
        if not isinstance(access_token, str) or not access_token:
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "token payload has no access token")
        refresh_token = payload.get("refresh_token", payload.get("refreshToken"))
        if refresh_token is not None and not isinstance(refresh_token, str):
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "refresh token is not a string")
        token_type = payload.get("token_type", payload.get("tokenType", "Bearer"))
        if not isinstance(token_type, str) or not token_type:
            token_type = "Bearer"
        scope = payload.get("scope")
        if scope is not None and not isinstance(scope, str):
            scope = None
        expires_in = payload.get("expires_in", payload.get("expiresIn"))
        expires_in = _positive_number(expires_in, "expires_in")
        expires_at = payload.get("expires_at", payload.get("expiresAt"))
        expires_at = _positive_number(expires_at, "expires_at")
        issued_at = payload.get("issued_at", payload.get("issuedAt"))
        issued_at = _positive_number(issued_at, "issued_at")
        if expires_at is None and expires_in is not None:
            base = issued_at if issued_at is not None else now
            expires_at = base + expires_in
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type=token_type,
            scope=scope,
            expires_in=expires_in,
            expires_at=expires_at,
            issued_at=issued_at,
        )


@dataclass(frozen=True, slots=True)
class OAuthGrant:
    """A token response bound to one server endpoint and its refresh inputs."""

    server_url: str
    tokens: OAuthTokens = field(repr=False)
    token_endpoint: str = ""
    client_id: str | None = None
    client_secret: str | None = field(default=None, repr=False)
    scope: str | None = None
    resource: str | None = None
    version: int = 1
    type: str = "mcp-oauth-grant"

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "type": self.type,
            "server_url": self.server_url,
            "tokens": self.tokens.to_payload(),
        }
        if self.token_endpoint:
            payload["token_endpoint"] = self.token_endpoint
        for key in ("client_id", "scope", "resource"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        return payload

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, now: float) -> OAuthGrant:
        if not isinstance(payload, Mapping):
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "grant payload is not an object")
        version = payload.get("version", 1)
        if version not in (1, "1"):
            raise OAuthError(OAuthErrorKind.BINDING, "unsupported MCP OAuth grant version")
        record_type = payload.get("type", "mcp-oauth-grant")
        if record_type != "mcp-oauth-grant":
            raise OAuthError(OAuthErrorKind.BINDING, "credential record is not an MCP OAuth grant")
        server_url = payload.get("server_url")
        if not isinstance(server_url, str) or not server_url:
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "grant has no server URL")
        tokens = OAuthTokens.from_payload(
            payload.get("tokens") if isinstance(payload.get("tokens"), Mapping) else {},
            now=now,
        )
        return cls(
            server_url=server_url,
            tokens=tokens,
            token_endpoint=str(payload.get("token_endpoint") or ""),
            client_id=_optional_text(payload.get("client_id")),
            client_secret=_optional_text(payload.get("client_secret")),
            scope=_optional_text(payload.get("scope")),
            resource=_optional_text(payload.get("resource")),
        )


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _positive_number(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, f"token field {name!r} is not a number")
    number = float(value)
    if number < 0:
        raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, f"token field {name!r} is negative")
    return number


# ---------------------------------------------------------------------------
# Credential sources
# ---------------------------------------------------------------------------


@runtime_checkable
class CredentialSource(Protocol):
    """Sync storage seam; implementations must not perform network calls."""

    def resolve_ref(self, ref: str) -> str | None:
        """Resolve an environment-style credential reference."""

    def load_tokens(self, record_key: str) -> Mapping[str, Any] | None:
        """Read one opaque grant payload by credential record key."""

    def save_tokens(self, record_key: str, payload: Mapping[str, Any]) -> None:
        """Replace one grant payload. The store owns durability and locking."""


class InMemoryCredentialSource:
    """Deterministic credential source for tests and embedded probes."""

    def __init__(
        self,
        refs: Mapping[str, str] | None = None,
        records: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self.refs = dict(refs or {})
        self.records = {key: dict(value) for key, value in (records or {}).items()}
        self.save_count = 0

    def resolve_ref(self, ref: str) -> str | None:
        return self.refs.get(ref)

    def load_tokens(self, record_key: str) -> Mapping[str, Any] | None:
        record = self.records.get(record_key)
        return dict(record) if record is not None else None

    def save_tokens(self, record_key: str, payload: Mapping[str, Any]) -> None:
        self.records[record_key] = dict(payload)
        self.save_count += 1


class LocalCredentialSource:
    """Adapter over :class:`atlas.models.credential_store.LocalCredentialStore`.

    Tokens are written as a ``GrantRecord`` under ``record_key``; static bearer
    values configured by environment are resolved through ``resolve_ref``.
    """

    def __init__(
        self,
        store: Any,
        *,
        record_key: str,
        ref: str | None = None,
    ) -> None:
        from atlas.models.credential_grammar import credential_ref, parse_credential_key

        try:
            self.record_key = parse_credential_key(record_key)
            self.ref = credential_ref(ref) if ref is not None else None
        except (TypeError, ValueError) as exc:
            raise OAuthConfigError(str(exc)) from exc
        self.store = store

    def resolve_ref(self, ref: str) -> str | None:
        resolved = self.store.resolve(ref)
        return resolved.value if resolved is not None else None

    def load_tokens(self, record_key: str) -> Mapping[str, Any] | None:
        from atlas.models.credential_store import GrantRecord

        try:
            record = self.store.read_record(record_key)
        except Exception as exc:  # noqa: BLE001 - a broken store is a config failure
            raise OAuthConfigError(f"credential store read failed: {type(exc).__name__}") from exc
        if record is None:
            return None
        if not isinstance(record, GrantRecord):
            raise OAuthError(OAuthErrorKind.BINDING, "credential record is not a grant")
        payload = record.payload
        return dict(payload) if isinstance(payload, Mapping) else None

    def save_tokens(self, record_key: str, payload: Mapping[str, Any]) -> None:
        from atlas.models.credential_store import GrantRecord

        def mutate(current: Any) -> Any:
            return GrantRecord(payload=dict(payload))

        try:
            self.store.modify_record(record_key, mutate)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed OAuth failure
            raise OAuthError(
                OAuthErrorKind.STORE_FAILED,
                f"credential store write failed: {type(exc).__name__}",
            ) from exc


def default_record_key(server_name: str) -> str:
    """A valid ``<scope>/<id>`` credential key for one server name."""
    slug = re.sub(r"[^a-z0-9-]+", "-", str(server_name or "").strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug or not slug[0].isalpha():
        slug = f"server-{slug}" if slug else "server"
    return f"mcp-oauth/{slug}"


def default_credential_ref(server_name: str) -> str:
    """An environment-style reference for a static bearer token."""
    name = re.sub(r"[^A-Za-z0-9]+", "_", str(server_name or "").strip()).strip("_").upper()
    if not name or not name[0].isalpha():
        name = f"SERVER_{name}" if name else "SERVER"
    return f"ATLAS_MCP_OAUTH_{name}"


def local_credential_source(
    server_name: str,
    *,
    store: Any | None = None,
    record_key: str | None = None,
    ref: str | None = None,
) -> LocalCredentialSource:
    """Build the default credential source for one server.

    ``store=None`` constructs a default :class:`LocalCredentialStore` (the
    sanitized ``ATLAS_DATA_DIR`` path in tests). Production wiring passes the
    process-wide store instead.
    """
    if store is None:
        from atlas.models.credential_store import LocalCredentialStore

        store = LocalCredentialStore()
    return LocalCredentialSource(
        store,
        record_key=record_key or default_record_key(server_name),
        ref=ref,
    )


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class OAuthCredentialManager:
    """Own one MCP OAuth grant and serialize its refresh.

    ``credential_ref`` is optional: when set and no token record exists, a
    static bearer token is read from the credential store (environment layer
    included). Such a token has no refresh token, so a 401 is a permanent
    authorization failure rather than an infinite retry.
    """

    def __init__(
        self,
        *,
        server_url: str,
        credential_source: CredentialSource,
        token_endpoint: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        scope: str | None = None,
        resource: str | None = None,
        record_key: str = "",
        credential_ref: str | None = None,
        server_name: str = "",
        http_post: HttpPost | None = None,
        clock: Callable[[], float] = time.time,
        refresh_leeway: float = 60.0,
    ) -> None:
        if not isinstance(server_url, str) or not server_url:
            raise OAuthConfigError("OAuth credential manager requires a server URL")
        if not isinstance(credential_source, CredentialSource):
            raise OAuthConfigError("credential_source does not implement the credential contract")
        if refresh_leeway < 0:
            raise OAuthConfigError("refresh_leeway must be non-negative")
        self.server_url = server_url
        self.credential_source = credential_source
        self.token_endpoint = str(token_endpoint or "")
        self.client_id = client_id
        self.client_secret = client_secret
        self.scope = scope
        self.resource = resource
        self.record_key = record_key or default_record_key(server_name)
        self.credential_ref = credential_ref
        self.server_name = server_name
        self.clock = clock
        self.refresh_leeway = float(refresh_leeway)
        self._http_post = http_post
        self._grant: OAuthGrant | None = None
        self._loaded = False
        self._source_kind = "none"
        self._last_error: str | None = None
        self._refresh_task: asyncio.Task[OAuthGrant] | None = None
        self._refresh_lock = asyncio.Lock()
        self._auth_rejections = 0
        self._last_rejection_permanent = True
        self._last_rejection_reason: str | None = None

    # -- read-only views ----------------------------------------------------

    @property
    def tokens(self) -> OAuthTokens | None:
        """The cached token set, or ``None`` before a load."""
        return self._grant.tokens if self._grant is not None else None

    @property
    def has_refresh_token(self) -> bool:
        tokens = self.tokens
        return bool(tokens is not None and tokens.refresh_token)

    @property
    def can_refresh(self) -> bool:
        """Whether a 401 can be repaired without human authorization."""
        return self.has_refresh_token

    def cached_token(self) -> str | None:
        """The access token currently in memory, without loading or refreshing."""
        return self._grant.tokens.access_token if self._grant is not None else None

    def secret_values(self) -> tuple[str, ...]:
        """Known secrets, for redaction in caller diagnostics."""
        tokens = self.tokens
        if tokens is None:
            return ()
        values = [tokens.access_token]
        if tokens.refresh_token:
            values.append(tokens.refresh_token)
        return tuple(value for value in values if value)

    @property
    def auth_rejection_count(self) -> int:
        """How many authoritative 401 rejections the HTTP auth flow observed.

        The MCP SDK converts an HTTP 401 into a generic JSON-RPC internal
        error, losing the status. This counter lets the client recover the
        authorization classification without inspecting SDK internals.
        """
        return self._auth_rejections

    @property
    def last_auth_rejection_permanent(self) -> bool:
        """Whether the most recent 401 can be repaired by another refresh."""
        return self._last_rejection_permanent

    @property
    def last_auth_rejection_reason(self) -> str | None:
        return self._last_rejection_reason

    def note_auth_rejected(self, *, permanent: bool = True, reason: str = "rejected") -> None:
        """Record that a request reached the server and was rejected."""
        self._auth_rejections += 1
        self._last_rejection_permanent = bool(permanent)
        self._last_rejection_reason = reason
        self._last_error = reason

    def status(self) -> dict[str, Any]:
        """Structured credential facts with no token material."""
        tokens = self.tokens
        now = self.clock()
        expired: bool | None = None
        if tokens is not None and tokens.expires_at is not None:
            expired = tokens.expires_at <= now
        return {
            "server": self.server_name,
            "server_url": self.server_url,
            "configured": tokens is not None,
            "source": self._source_kind,
            "has_access_token": bool(tokens and tokens.access_token),
            "has_refresh_token": bool(tokens and tokens.refresh_token),
            "token_type": tokens.token_type if tokens else None,
            "scope": tokens.scope if tokens else self.scope,
            "expires_at": tokens.expires_at if tokens else None,
            "expired": expired,
            "refreshable": self.has_refresh_token,
            "last_error": self._last_error,
        }

    @staticmethod
    def format_header(token: str) -> str:
        """Build a header value, refusing values that could split the header."""
        if not isinstance(token, str) or not token:
            raise OAuthAuthorizationRequiredError("missing")
        if any(character in token for character in ("\r", "\n", "\x00")):
            raise OAuthError(OAuthErrorKind.INVALID_RESPONSE, "access token is not header-safe")
        return f"Bearer {token}"

    def authorization_header(self) -> str | None:
        """The cached bearer header, or ``None`` when no grant is loaded yet."""
        token = self.cached_token()
        return self.format_header(token) if token else None

    def authorization_headers(self) -> dict[str, str]:
        """The cached bearer header as a header mapping (never logs it)."""
        header = self.authorization_header()
        return {"Authorization": header} if header else {}

    # -- loading and storing ------------------------------------------------

    def load(self) -> OAuthGrant | None:
        """Read the grant once; a malformed record is a binding failure."""
        if self._loaded:
            return self._grant
        payload = self.credential_source.load_tokens(self.record_key)
        if payload is not None:
            try:
                grant = OAuthGrant.from_payload(payload, now=self.clock())
            except OAuthError as exc:
                self._last_error = exc.kind.value
                raise OAuthAuthorizationRequiredError(OAuthErrorKind.BINDING.value) from exc
            if grant.server_url != self.server_url:
                self._last_error = OAuthErrorKind.BINDING.value
                raise OAuthAuthorizationRequiredError(OAuthErrorKind.BINDING.value)
            self._grant = grant
            self._source_kind = "record"
        elif self.credential_ref:
            value = self.credential_source.resolve_ref(self.credential_ref)
            if value:
                self._grant = OAuthGrant(
                    server_url=self.server_url,
                    tokens=OAuthTokens(access_token=value),
                    token_endpoint=self.token_endpoint,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    scope=self.scope,
                    resource=self.resource,
                )
                self._source_kind = "ref"
        self._loaded = True
        return self._grant

    def configure_authorization(
        self,
        *,
        token_endpoint: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        scope: str | None = None,
        resource: str | None = None,
    ) -> None:
        """Adopt endpoints and client registration discovered interactively.

        The authorization-code flow learns all four after construction (RFC
        8414 metadata plus RFC 7591 registration), and :meth:`store_tokens`
        persists whatever this manager currently holds. ``None`` leaves a
        field untouched so a configured value is never erased by discovery.
        """
        if token_endpoint is not None:
            text = str(token_endpoint).strip()
            if not text:
                raise OAuthConfigError("token_endpoint must be a non-empty URL")
            self.token_endpoint = text
        if client_id is not None:
            self.client_id = str(client_id) or None
        if client_secret is not None:
            self.client_secret = str(client_secret) or None
        if scope is not None:
            self.scope = str(scope) or None
        if resource is not None:
            self.resource = str(resource) or None

    def store_tokens(self, tokens: OAuthTokens) -> OAuthGrant:
        """Persist a token response and make it the active grant."""
        grant = OAuthGrant(
            server_url=self.server_url,
            tokens=tokens,
            token_endpoint=self.token_endpoint,
            client_id=self.client_id,
            client_secret=self.client_secret,
            scope=self.scope or tokens.scope,
            resource=self.resource,
        )
        self._grant = grant
        self._source_kind = "record"
        self._loaded = True
        self.credential_source.save_tokens(self.record_key, grant.to_payload())
        return grant

    # -- token acquisition ---------------------------------------------------

    async def ensure_token(self) -> str:
        """Return a usable access token, refreshing once when near expiry."""
        grant = self._grant if self._loaded else self.load()
        if grant is None:
            raise OAuthAuthorizationRequiredError(OAuthErrorKind.MISSING.value)
        tokens = grant.tokens
        if self._is_expired(tokens):
            if not tokens.refresh_token:
                raise OAuthAuthorizationRequiredError(OAuthErrorKind.EXPIRED.value)
            grant = await self.refresh(rejected_token=tokens.access_token)
        return grant.tokens.access_token

    async def authorization_headers_async(self) -> dict[str, str]:
        """Ensure a token then return the injected header mapping."""
        token = await self.ensure_token()
        return {"Authorization": self.format_header(token)}

    async def handle_unauthorized(self, rejected_token: str | None = None) -> str:
        """Repair one 401 by refreshing; concurrent callers share one exchange."""
        grant = await self.refresh(rejected_token=rejected_token)
        return grant.tokens.access_token

    def _is_expired(self, tokens: OAuthTokens) -> bool:
        if tokens.expires_at is None:
            return False
        return tokens.expires_at <= self.clock() + self.refresh_leeway

    async def refresh(self, *, rejected_token: str | None = None) -> OAuthGrant:
        """Refresh the grant with single-flight semantics.

        The lock protects only task creation. Callers that arrive after the
        exchange finished but carry the old token return the new grant without
        another HTTP call; callers arriving mid-flight await the same task.
        """
        async with self._refresh_lock:
            grant = self._grant if self._loaded else self.load()
            if grant is None:
                raise OAuthAuthorizationRequiredError(OAuthErrorKind.MISSING.value)
            if rejected_token is not None and grant.tokens.access_token != rejected_token:
                # A concurrent caller already installed a newer access token.
                return grant
            if self._refresh_task is None:
                task = asyncio.create_task(self._refresh_once(grant))
                self._refresh_task = task
                task.add_done_callback(self._refresh_finished)
            task = self._refresh_task
        return await asyncio.shield(task)

    def _refresh_finished(self, task: asyncio.Task[OAuthGrant]) -> None:
        if self._refresh_task is task:
            self._refresh_task = None
        # Retrieve the outcome so a failed background exchange is not reported
        # as "exception was never retrieved" after every waiter went away.
        if not task.cancelled():
            task.exception()

    async def _refresh_once(self, grant: OAuthGrant) -> OAuthGrant:
        tokens = grant.tokens
        if not tokens.refresh_token:
            self._last_error = OAuthErrorKind.EXPIRED.value
            raise OAuthAuthorizationRequiredError(OAuthErrorKind.EXPIRED.value)
        endpoint = self.token_endpoint or grant.token_endpoint
        if not endpoint:
            self._last_error = OAuthErrorKind.CONFIG.value
            raise OAuthConfigError("refresh requires a token endpoint")
        data: dict[str, str] = {
            "grant_type": _REFRESH_FORM,
            "refresh_token": tokens.refresh_token,
        }
        client_id = self.client_id or grant.client_id
        if client_id:
            data["client_id"] = client_id
        client_secret = self.client_secret or grant.client_secret
        if client_secret:
            data["client_secret"] = client_secret
        scope = self.scope or grant.scope
        if scope:
            data["scope"] = scope
        if self.resource or grant.resource:
            data["resource"] = self.resource or grant.resource  # type: ignore[assignment]
        post = self._http_post or _default_http_post
        try:
            response = await post(
                endpoint,
                data,
                {
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            payload = await _response_payload(response)
        except OAuthError as exc:
            self._last_error = exc.kind.value
            raise
        except Exception as exc:  # noqa: BLE001 - transport failures are transient
            self._last_error = OAuthErrorKind.UNAVAILABLE.value
            raise OAuthRefreshError(
                OAuthErrorKind.UNAVAILABLE,
                f"token refresh failed: {type(exc).__name__}",
                permanent=False,
            ) from exc
        error_code = payload.get("error")
        if error_code:
            error_code = str(error_code)
            permanent = error_code in _PERMANENT_OAUTH_ERRORS
            self._last_error = OAuthErrorKind.REJECTED.value
            raise OAuthRefreshError(
                OAuthErrorKind.REJECTED,
                f"token endpoint rejected the refresh ({error_code})",
                permanent=permanent,
            )
        try:
            new_tokens = OAuthTokens.from_payload(payload, now=self.clock())
        except OAuthError as exc:
            self._last_error = exc.kind.value
            raise OAuthRefreshError(
                exc.kind,
                "token endpoint returned an unusable response",
                permanent=True,
            ) from exc
        if new_tokens.refresh_token is None:
            new_tokens = dataclasses.replace(new_tokens, refresh_token=tokens.refresh_token)
        if new_tokens.scope is None:
            new_tokens = dataclasses.replace(new_tokens, scope=tokens.scope)
        if new_tokens.expires_at is None and tokens.expires_at is not None:
            # No lifetime was advertised; keep the previous absolute deadline
            # only when the server did not rotate the token. Otherwise relying
            # on a 401 is the honest state.
            if new_tokens.access_token == tokens.access_token:
                new_tokens = dataclasses.replace(new_tokens, expires_at=tokens.expires_at)
        new_grant = dataclasses.replace(grant, tokens=new_tokens)
        try:
            self.credential_source.save_tokens(self.record_key, new_grant.to_payload())
        except OAuthError as exc:
            # The token is valid in memory; a durable-write failure must not
            # destroy the working session, but it is visible in status.
            self._last_error = exc.kind.value
            log.warning(
                "mcp.oauth_grant_persist_failed",
                server=self.server_name,
                error=exc.kind.value,
            )
        self._grant = new_grant
        self._source_kind = "record"
        self._loaded = True
        self._last_error = None
        log.info(
            "mcp.oauth_token_refreshed",
            server=self.server_name,
            has_refresh_token=bool(new_grant.tokens.refresh_token),
            expires_at=new_grant.tokens.expires_at,
        )
        return new_grant

    # -- httpx integration ---------------------------------------------------

    def build_httpx_auth(self, http_module: Any | None = None) -> Any:
        """Return an httpx ``Auth`` that injects the bearer header.

        The flow adds the header before sending and retries once after a 401
        using the single-flight manager. ``http_module`` is injectable for
        tests; production uses ``httpx2`` (the SDK's HTTP stack) with ``httpx``
        as a fallback.
        """
        if http_module is None:
            try:
                import httpx2 as http_module  # type: ignore[no-redef]
            except ImportError:  # pragma: no cover - older deployments
                import httpx as http_module  # type: ignore[no-redef]
        manager = self

        class _BearerAuth(http_module.Auth):  # type: ignore[misc, valid-type]
            requires_request_body = False

            async def async_auth_flow(self, request: Any) -> Any:
                flow = bearer_auth_flow(manager, request)
                step = await flow.__anext__()
                while True:
                    response = yield step
                    try:
                        step = await flow.asend(response)
                    except StopAsyncIteration:
                        return

        return _BearerAuth()


async def bearer_auth_flow(manager: OAuthCredentialManager, request: Any) -> Any:
    """httpx auth flow: inject the bearer header, then refresh once on a 401.

    Yields request objects and receives responses, exactly like
    ``httpx.Auth.async_auth_flow``. A failed refresh ends the flow so the
    caller observes the server's 401 rather than an unhandled OAuth error.
    """
    token = await manager.ensure_token()
    request.headers["Authorization"] = manager.format_header(token)
    response = yield request
    if getattr(response, "status_code", None) != 401:
        return
    try:
        new_token = await manager.handle_unauthorized(token)
    except OAuthAuthorizationRequiredError as exc:
        manager.note_auth_rejected(permanent=True, reason=exc.reason)
        return
    except OAuthError as exc:
        manager.note_auth_rejected(permanent=exc.permanent, reason=exc.kind.value)
        return
    if new_token and new_token != token:
        request.headers["Authorization"] = manager.format_header(new_token)
        retry_response = yield request
        if getattr(retry_response, "status_code", None) == 401:
            # The refresh succeeded but the server rejected the new token too.
            manager.note_auth_rejected(permanent=True, reason="rejected")
        return
    manager.note_auth_rejected(permanent=True, reason="rejected")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


async def _default_http_post(
    url: str,
    data: dict[str, str],
    headers: dict[str, str],
) -> Any:
    """Default token endpoint POST; tests always inject their own callable."""
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover - httpx is a project dependency
        raise OAuthRefreshError(
            OAuthErrorKind.UNAVAILABLE,
            "httpx is unavailable",
            permanent=False,
        ) from exc
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        return await client.post(url, data=data, headers=headers)


async def _response_payload(response: Any) -> Mapping[str, Any]:
    """Normalize a mapping or httpx-like response into a token payload."""
    status: int | None = getattr(response, "status_code", None)
    if isinstance(response, Mapping):
        payload = dict(response)
        explicit = payload.pop("_status", None)
        if explicit is not None:
            status = int(explicit)
    else:
        if status is not None and (status >= 500 or status == 429):
            # Judge a struggling authorization server before parsing its body:
            # a 5xx HTML page must stay transient, not become invalid JSON.
            raise OAuthRefreshError(
                OAuthErrorKind.UNAVAILABLE,
                f"token endpoint returned HTTP {status}",
                permanent=False,
            )
        json_method = getattr(response, "json", None)
        if not callable(json_method):
            raise OAuthRefreshError(
                OAuthErrorKind.INVALID_RESPONSE,
                "token endpoint response is neither a mapping nor a response object",
                permanent=True,
            )
        try:
            payload = json_method()
            if inspect.isawaitable(payload):
                payload = await payload
        except Exception as exc:  # noqa: BLE001 - malformed JSON is permanent
            raise OAuthRefreshError(
                OAuthErrorKind.INVALID_RESPONSE,
                f"token endpoint returned invalid JSON ({type(exc).__name__})",
                permanent=True,
            ) from exc
        if not isinstance(payload, Mapping):
            raise OAuthRefreshError(
                OAuthErrorKind.INVALID_RESPONSE,
                "token endpoint returned a non-object JSON value",
                permanent=True,
            )
        payload = dict(payload)
    if status is not None and (status >= 500 or status == 429):
        # A struggling authorization server is a transient failure, not a
        # reason to send the user through authorization again.
        raise OAuthRefreshError(
            OAuthErrorKind.UNAVAILABLE,
            f"token endpoint returned HTTP {status}",
            permanent=False,
        )
    if status is not None and status >= 400:
        code = payload.get("error")
        detail = f" (HTTP {status}" + (f", {code})" if code else ")")
        raise OAuthRefreshError(
            OAuthErrorKind.REJECTED,
            "token endpoint request failed" + detail,
            permanent=True,
        )
    return payload
