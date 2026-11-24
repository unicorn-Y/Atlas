"""Unified connector registry: one registration per external service.

Every connector (Linear, Notion, Upstream Skills, and any future one) registers
the same six facts here — id, display name, auth kind, client builder, health
check and error normalization — so the routers, the model-facing tools and the
integration catalog stop carrying per-provider copies of that logic.

The registry is the *read* seam.  Writes (bind/rotate/erase) belong to
:class:`atlas.credentials.connector_credentials.ConnectorCredentialStore`; the
registry never stores a credential itself and never reads a legacy secret slot.

Error taxonomy
--------------
Provider failures are normalized once, here, into :class:`ConnectorRequestError`
subclasses carrying a stable ``code``, the HTTP ``status_code`` a router should
answer with, and a ``retryable`` flag.  A router therefore maps
``exc.status_code``/``exc.code`` and never re-implements "401 means bad key".

Read entrypoints
----------------
:meth:`ConnectorRegistry.read` dispatches only the operations a connector
declares in :attr:`Connector.READ_OPERATIONS`; a caller cannot reach an arbitrary
client method, URL or path through it.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog

from atlas.connectors.service import (
    DEFAULT_PROFILE,
    ConnectorError,
    normalize_connector_id,
)
from atlas.credentials.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialNotConfigured,
    ConnectorCredentialStore,
    connector_credentials,
)

log = structlog.get_logger()


# --- normalized failures ---------------------------------------------------


class ConnectorRequestError(Exception):
    """One upstream request failed, normalized for every router consumer."""

    code = "connector_error"
    status_code = 502

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool = False,
        connector_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code if status_code is not None else self.status_code)
        self.code = str(code or self.code)
        self.retryable = bool(retryable)
        self.connector_id = connector_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "status": self.status_code,
            "retryable": self.retryable,
            "connector_id": self.connector_id,
        }


class ConnectorAuthError(ConnectorRequestError):
    code = "credential_rejected"
    status_code = 502


class ConnectorNotFoundError(ConnectorRequestError):
    code = "not_found"
    status_code = 404


class ConnectorRateLimitError(ConnectorRequestError):
    code = "rate_limited"
    status_code = 502


class ConnectorTimeoutError(ConnectorRequestError):
    code = "timeout"
    status_code = 504
    retryable = True


class ConnectorTransportError(ConnectorRequestError):
    code = "transport_error"
    status_code = 502
    retryable = True


class ConnectorUpstreamError(ConnectorRequestError):
    code = "upstream_error"
    status_code = 502


class ConnectorRegistrationError(ConnectorError):
    """Two connectors claimed one id, or a registration is malformed."""


class UnknownConnectorError(ConnectorError):
    """No connector is registered under that id."""


def normalize_http_failure(
    service: str, status: int, message: str = "", *, connector_id: str = "",
) -> ConnectorRequestError:
    """Map an upstream HTTP status to the normalized failure type.

    The message never quotes a request header or a body that could contain a
    credential; provider messages are bounded and redacted by the caller.
    """
    detail = str(message or "").strip()[:400]
    if status in {401, 403}:
        return ConnectorAuthError(
            f"{service} 凭据无效或权限不足。", connector_id=connector_id,
        )
    if status == 404:
        return ConnectorNotFoundError(
            detail or f"{service} 未找到请求的资源。", connector_id=connector_id,
        )
    if status == 429:
        return ConnectorRateLimitError(
            f"{service} 请求过于频繁，请稍后重试。", connector_id=connector_id,
        )
    if status >= 500:
        return ConnectorUpstreamError(
            detail or f"{service} 返回 HTTP {status}。",
            connector_id=connector_id,
        )
    return ConnectorUpstreamError(
        detail or f"{service} 返回 HTTP {status}。", connector_id=connector_id,
    )


@dataclass(frozen=True)
class ConnectorHealth:
    """The result of one live health observation (never a credential)."""

    connector_id: str
    ok: bool
    state: str
    detail: str = ""
    checked_at: float = field(default_factory=time.time)
    data: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "ok": self.ok,
            "state": self.state,
            "detail": self.detail,
            "checked_at": self.checked_at,
            "data": dict(self.data),
        }


# --- connector contract ----------------------------------------------------


class Connector:
    """What every connector must declare; subclasses own their protocol."""

    id: str = ""
    display_name: str = ""
    auth_kind: str = "api-key"
    description: str = ""
    capabilities: tuple[str, ...] = ()
    default_endpoint: str = ""
    #: operation name → client attribute.  ``read()`` reaches only these.
    READ_OPERATIONS: Mapping[str, str] = {}
    #: Connector-specific request timeout, in seconds.
    timeout_seconds: float = 15.0

    def build_client(self, credential: str, *, http: Any = None,
                     endpoint: str | None = None) -> Any:
        raise NotImplementedError

    async def verify_credential(self, credential: str, *, http: Any = None,
                                endpoint: str | None = None) -> Mapping[str, Any]:
        """Cheaply prove a candidate credential is accepted; raise on refusal."""
        raise NotImplementedError

    async def health(self, client: Any) -> Mapping[str, Any]:
        """One cheap live call proving the client's credential still works."""
        health = getattr(client, "health", None)
        if health is None:
            raise ConnectorUpstreamError(
                f"{self.display_name or self.id} 不支持健康检查。",
                connector_id=self.id,
            )
        return await health()

    def normalize_error(self, exc: BaseException) -> ConnectorRequestError:
        """Map one provider exception to the normalized taxonomy."""
        if isinstance(exc, ConnectorRequestError):
            return exc
        status = getattr(exc, "status_code", None)
        if isinstance(status, int):
            return normalize_http_failure(
                self.display_name or self.id, status,
                str(getattr(exc, "detail", "") or exc),
                connector_id=self.id,
            )
        return ConnectorUpstreamError(
            f"{self.display_name or self.id} 请求失败：{type(exc).__name__}",
            connector_id=self.id,
        )


# --- registry --------------------------------------------------------------


class ConnectorRegistry:
    """The process's connector catalog; ids are unique and stable."""

    def __init__(
        self,
        connectors: Any = (),
        *,
        credentials: ConnectorCredentialStore | None = None,
        clock: Any = time.time,
    ) -> None:
        self._connectors: dict[str, Connector] = {}
        self._credentials = credentials
        self._clock = clock
        for connector in connectors:
            self.register(connector)

    # --- registration -----------------------------------------------------

    def register(self, connector: Connector) -> None:
        """Offer one connector; a duplicate or malformed id is refused."""
        if not isinstance(connector, Connector):
            raise ConnectorRegistrationError("a connector must subclass Connector")
        try:
            connector_id = normalize_connector_id(connector.id)
        except ConnectorError as exc:
            raise ConnectorRegistrationError(str(exc)) from None
        if connector_id != connector.id:
            raise ConnectorRegistrationError(
                f"connector id {connector.id!r} must already be normalized",
            )
        if connector_id in self._connectors:
            raise ConnectorRegistrationError(
                f"connector {connector_id!r} is already registered",
            )
        if not connector.display_name:
            raise ConnectorRegistrationError(
                f"connector {connector_id!r} needs a display name",
            )
        self._connectors[connector_id] = connector

    def unregister(self, connector_id: str) -> bool:
        return self._connectors.pop(str(connector_id), None) is not None

    # --- reads ------------------------------------------------------------

    @property
    def credentials(self) -> ConnectorCredentialStore:
        if self._credentials is None:
            self._credentials = connector_credentials()
        return self._credentials

    def get(self, connector_id: str) -> Connector:
        connector = self._connectors.get(str(connector_id))
        if connector is None:
            raise UnknownConnectorError(f"unknown connector {connector_id!r}")
        return connector

    def ids(self) -> list[str]:
        return list(self._connectors)

    def list(self) -> list[Connector]:
        return list(self._connectors.values())

    def status(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> dict[str, Any]:
        """Local authorization state — never a network call."""
        connector = self.get(connector_id)
        view: dict[str, Any] = {
            "id": connector.id,
            "name": connector.display_name,
            "display_name": connector.display_name,
            "auth_kind": connector.auth_kind,
            "description": connector.description,
            "capabilities": list(connector.capabilities),
            "endpoint": connector.default_endpoint,
            "installed": True,
            "configured": False,
            "connected": False,
            "state": "unbound",
            "account": None,
            "credential_masked": None,
            "scopes": [],
            "issued_at": None,
            "expires_at": None,
            "last_refresh_at": None,
            "health": {},
            "workspace": workspace,
            "profile": profile,
        }
        try:
            binding = self.credentials.describe(
                connector.id, workspace=workspace, profile=profile,
            )
        except ConnectorCredentialError as exc:
            view["error"] = str(exc)
            return view
        if binding is None:
            return view
        account = binding.account
        view.update({
            "configured": binding.configured,
            "connected": binding.state in {"connected", "refresh_due"},
            "state": binding.state,
            "account": None if account.account_identity is None
            else dict(account.account_identity),
            "credential_masked": binding.masked,
            "scopes": list(account.scopes),
            "issued_at": account.issued_at,
            "expires_at": account.expires_at,
            "last_refresh_at": account.last_refresh_at,
            "health": dict(account.health),
        })
        return view

    def statuses(self) -> list[dict[str, Any]]:
        return [self.status(connector_id) for connector_id in self._connectors]

    async def health(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        http: Any = None,
        endpoint: str | None = None,
        persist: bool = True,
    ) -> ConnectorHealth:
        """Resolve the credential, run one live check, and record the outcome."""
        connector = self.get(connector_id)
        checked_at = float(self._clock())
        try:
            secret = self.credentials.require(
                connector.id, workspace=workspace, profile=profile,
            )
        except ConnectorCredentialNotConfigured as exc:
            return ConnectorHealth(
                connector_id=connector.id, ok=False, state="missing_credentials",
                detail=str(exc), checked_at=checked_at,
            )
        client = connector.build_client(
            secret, http=http, endpoint=endpoint or connector.default_endpoint,
        )
        try:
            data = dict(await connector.health(client) or {})
            health = ConnectorHealth(
                connector_id=connector.id, ok=True, state="connected",
                checked_at=checked_at, data=data,
            )
        except BaseException as exc:  # noqa: BLE001 - normalized immediately
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            failure = connector.normalize_error(exc)
            health = ConnectorHealth(
                connector_id=connector.id,
                ok=False,
                state="credential_rejected" if isinstance(failure, ConnectorAuthError)
                else "degraded",
                detail=str(failure),
                checked_at=checked_at,
                data={"code": failure.code},
            )
        if persist:
            try:
                self.credentials.record_health(
                    connector.id,
                    {
                        "ok": health.ok,
                        "state": health.state,
                        "detail": health.detail[:400],
                        "checked_at": health.checked_at,
                    },
                    workspace=workspace,
                    profile=profile,
                )
            except ConnectorCredentialError as exc:
                log.warning(
                    "connector.health_not_recorded",
                    connector=connector.id, error=type(exc).__name__,
                )
        return health

    async def read(
        self,
        connector_id: str,
        operation: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        http: Any = None,
        endpoint: str | None = None,
        **params: Any,
    ) -> Any:
        """Run one allow-listed read operation through the bound credential."""
        connector = self.get(connector_id)
        return await read_operation(
            connector,
            self.credentials,
            operation,
            workspace=workspace,
            profile=profile,
            http=http,
            endpoint=endpoint,
            **params,
        )


async def read_operation(
    connector: Connector,
    credentials: ConnectorCredentialStore,
    operation: str,
    **params: Any,
) -> Any:
    """Dispatch one declared read operation; nothing else is reachable.

    Shared with the routers, which need the same allowlist for a single
    connector instance rather than a registry lookup.
    """
    handler_name = connector.READ_OPERATIONS.get(str(operation))
    if handler_name is None:
        raise ConnectorRequestError(
            f"{connector.display_name or connector.id} 不支持读取操作 {operation!r}；"
            f"可用操作：{', '.join(sorted(connector.READ_OPERATIONS)) or '无'}",
            status_code=422,
            code="unsupported_operation",
            connector_id=connector.id,
        )
    workspace = params.pop("workspace", "")
    profile = params.pop("profile", DEFAULT_PROFILE)
    http = params.pop("http", None)
    endpoint = params.pop("endpoint", None)
    secret = credentials.require(connector.id, workspace=workspace, profile=profile)
    client = connector.build_client(
        secret, http=http, endpoint=endpoint or connector.default_endpoint,
    )
    handler = getattr(client, handler_name, None)
    if handler is None:  # pragma: no cover - READ_OPERATIONS is code-owned
        raise ConnectorRequestError(
            f"{connector.id} client has no {handler_name}",
            status_code=500, code="connector_misconfigured", connector_id=connector.id,
        )
    try:
        return await handler(**params)
    except ConnectorRequestError:
        raise
    except TypeError as exc:
        raise ConnectorRequestError(
            f"{connector.display_name or connector.id} 读取参数无效：{exc}",
            status_code=422, code="invalid_parameters", connector_id=connector.id,
        ) from None
    except BaseException as exc:  # noqa: BLE001 - normalized immediately
        if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
            raise
        raise connector.normalize_error(exc) from None


# --- the default catalog ---------------------------------------------------

_default_registry: ConnectorRegistry | None = None


def default_registry() -> ConnectorRegistry:
    """The process-wide registry: Linear, Notion and Upstream Skills."""
    global _default_registry
    if _default_registry is None:
        from atlas.connectors.linear import LinearConnector
        from atlas.connectors.notion import NotionConnector
        from atlas.connectors.upstream_skills import UpstreamSkillsConnector

        _default_registry = ConnectorRegistry([
            LinearConnector(),
            NotionConnector(),
            UpstreamSkillsConnector(),
        ])
    return _default_registry


def set_default_registry(registry: ConnectorRegistry | None) -> None:
    """Install an explicit catalog (tests, smoke, or a composed app)."""
    global _default_registry
    _default_registry = registry


__all__ = [
    "Connector",
    "ConnectorAuthError",
    "ConnectorHealth",
    "ConnectorNotFoundError",
    "ConnectorRateLimitError",
    "ConnectorRegistrationError",
    "ConnectorRegistry",
    "ConnectorRequestError",
    "ConnectorTimeoutError",
    "ConnectorTransportError",
    "ConnectorUpstreamError",
    "UnknownConnectorError",
    "default_registry",
    "normalize_http_failure",
    "read_operation",
    "set_default_registry",
]
