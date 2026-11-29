"""MCP client connection lifecycle, circuit breaker, and approval linkage.

One :class:`MCPClient` owns one MCP server connection. The explicit state
machine is ``disconnected -> connecting -> ready`` with ``reconnecting``
between failed attempts and the terminal ``failed`` / ``closed`` states.
Transports are injected through a factory, the clock/sleep/randomness are
injectable, and OAuth is an optional credential manager: tests therefore run
without a network, subprocess, or real delay.

Beyond the DSH connection supervisor this client adds two Atlas-specific
guards:

* a per-server tool-call circuit breaker that counts consecutive timeouts and
  5xx responses, opens after a threshold, and returns a structured degradation
  result instead of making the agent loop hang; a half-open probe lets a
  recovered server back in;
* an approval gate that maps MCP tool annotations (``readOnlyHint`` /
  ``destructiveHint``) to risk grades and routes destructive calls through
  :class:`atlas.safety.approval_service.ApprovalService` when one is injected.
  The service's audit sink records the ask; without a service the call is
  allowed and the classification is still recorded on the client.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

import structlog

from atlas.mcp import tool_result_meta as _tool_result_meta
from atlas.mcp.oauth import (
    OAuthAuthorizationRequiredError,
    OAuthCredentialManager,
    OAuthError,
    OAuthErrorKind,
)
from atlas.mcp.transport import (
    Transport,
    TransportClosedError,
    TransportConfigError,
    TransportError,
    TransportFactory,
    TransportServerError,
    TransportTimeoutError,
    TransportUnauthorizedError,
)

if TYPE_CHECKING:
    from atlas.safety.approval_service import ApprovalService

log = structlog.get_logger()

#: Protocol Atlas sends when nothing is configured. Older servers that were
#: written for 2025-03-26 tolerate it; newer ones may answer with their own
#: generation and the negotiated value is recorded.
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
#: Newest first. ``auto`` probes ``server/discover`` and otherwise offers the
#: newest entry; an older server may still reply with its own version.
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2026-07-28",
    "2025-11-25",
    DEFAULT_PROTOCOL_VERSION,
    "2025-03-26",
)
AUTO_PROTOCOL_ALIASES = frozenset({"auto", "latest", ""})

__all__ = [
    "AUTO_PROTOCOL_ALIASES",
    "DEFAULT_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "BreakerState",
    "CircuitBreakerPolicy",
    "MCPClient",
    "MCPClientStatus",
    "MCPConnectionState",
    "MCPFailureKind",
    "MCPHealthResult",
    "MCPNotReadyError",
    "MCPServerSpec",
    "MCPToolCallResult",
    "MCPToolInfo",
    "MCPToolRisk",
    "ReconnectPolicy",
    "StateTransition",
    "backoff_delay",
    "classify_failure",
]


class MCPConnectionState(StrEnum):
    """Explicit connection states, in lifecycle order."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    READY = "ready"
    RECONNECTING = "reconnecting"
    FAILED = "failed"
    CLOSED = "closed"


class MCPFailureKind(StrEnum):
    """Whether the supervisor will keep trying on its own."""

    RECOVERABLE = "recoverable"
    PERMANENT = "permanent"


class MCPToolRisk(StrEnum):
    """Risk grade derived from MCP tool annotations.

    Values match ``atlas.safety.approval_service.ApprovalRisk`` without
    importing it, so this module stays import-light and cycle-free.
    """

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class BreakerState(StrEnum):
    """Circuit-breaker states."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


# ---------------------------------------------------------------------------
# Policy + data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReconnectPolicy:
    """Bounded exponential backoff with symmetric jitter.

    ``max_attempts`` counts reconnect attempts after the initial connect
    failure; ``reset_after`` is the uptime after which the outage budget is
    considered fresh again (a recovered server is not a crash loop).
    """

    enabled: bool = True
    initial_delay: float = 0.5
    max_delay: float = 30.0
    factor: float = 2.0
    jitter: float = 0.1
    max_attempts: int = 10
    reset_after: float = 60.0

    def __post_init__(self) -> None:
        if self.initial_delay <= 0:
            raise ValueError("initial_delay must be positive")
        if self.max_delay < self.initial_delay:
            raise ValueError("max_delay must be >= initial_delay")
        if self.factor < 1.0:
            raise ValueError("factor must be >= 1")
        if not 0.0 <= self.jitter <= 1.0:
            raise ValueError("jitter must be within [0, 1]")
        if self.max_attempts < 0:
            raise ValueError("max_attempts must be non-negative")
        if self.reset_after < 0:
            raise ValueError("reset_after must be non-negative")

    def delay(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Delay for one 1-based reconnect attempt, capped at ``max_delay``."""
        return backoff_delay(attempt, self, rng)


def backoff_delay(
    attempt: int,
    policy: ReconnectPolicy,
    rng: Callable[[], float] = random.random,
) -> float:
    """Pure delay calculation shared by tests and the supervisor."""
    step = max(1, int(attempt))
    base = min(policy.max_delay, policy.initial_delay * (policy.factor ** (step - 1)))
    if policy.jitter:
        base *= 1.0 + policy.jitter * (2.0 * float(rng()) - 1.0)
    return max(0.0, min(policy.max_delay, base))


@dataclass(frozen=True, slots=True)
class CircuitBreakerPolicy:
    """Consecutive timeout/5xx threshold plus the half-open probe interval."""

    failure_threshold: int = 3
    reset_timeout: float = 30.0
    half_open_max_probes: int = 1
    history_limit: int = 32

    def __post_init__(self) -> None:
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if self.reset_timeout < 0:
            raise ValueError("reset_timeout must be non-negative")
        if self.half_open_max_probes < 1:
            raise ValueError("half_open_max_probes must be >= 1")
        if self.history_limit < 1:
            raise ValueError("history_limit must be >= 1")


@dataclass(frozen=True, slots=True)
class StateTransition:
    """One recorded state-machine edge."""

    from_state: str | None
    to_state: str
    at: float
    attempt: int = 0
    reason: str | None = None
    failure_kind: str | None = None


@dataclass(frozen=True, slots=True)
class MCPClientStatus:
    """Structured status for logs, the desktop event surface, and tests."""

    server_name: str
    state: str
    failure_kind: str | None = None
    reason: str | None = None
    attempt: int = 0
    max_attempts: int = 0
    next_retry_delay: float | None = None
    next_retry_at: float | None = None
    last_error: str | None = None
    tool_count: int = 0
    connected_at: float | None = None
    breaker_state: str = BreakerState.CLOSED.value
    consecutive_failures: int = 0
    breaker_opened_at: float | None = None
    healthy: bool = False
    degradation_reason: str | None = None
    protocol_version: str | None = None
    negotiated_protocol_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server_name,
            "state": self.state,
            "failure_kind": self.failure_kind,
            "reason": self.reason,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "next_retry_delay": self.next_retry_delay,
            "next_retry_at": self.next_retry_at,
            "last_error": self.last_error,
            "tool_count": self.tool_count,
            "connected_at": self.connected_at,
            "breaker_state": self.breaker_state,
            "consecutive_failures": self.consecutive_failures,
            "breaker_opened_at": self.breaker_opened_at,
            "healthy": self.healthy,
            "degradation_reason": self.degradation_reason,
            "protocol_version": self.protocol_version,
            "negotiated_protocol_version": self.negotiated_protocol_version,
        }


@dataclass(frozen=True, slots=True)
class MCPHealthResult:
    """Outcome of one active health probe."""

    server_name: str
    ok: bool
    state: str
    breaker_state: str
    latency_ms: int = 0
    detail: str | None = None
    degradation_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server_name,
            "ok": self.ok,
            "state": self.state,
            "breaker_state": self.breaker_state,
            "latency_ms": self.latency_ms,
            "detail": self.detail,
            "degradation_reason": self.degradation_reason,
        }


@dataclass(frozen=True, slots=True)
class MCPToolInfo:
    """One MCP tool with its annotation-derived risk grade."""

    name: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    server_name: str = ""
    read_only: bool = False
    destructive: bool = False
    idempotent: bool | None = None
    open_world: bool | None = None
    risk: MCPToolRisk = MCPToolRisk.MEDIUM
    #: Raw ``tools/list`` ``_meta``. MCP Apps declares its static page in
    #: ``_meta.ui.resourceUri``; the manager projects it into the tool's
    #: output contract so it survives into ``tool.completed``.
    meta: Mapping[str, Any] = field(default_factory=dict)

    @property
    def qualified_name(self) -> str:
        """Model-facing name: ``mcp__<server>__<tool>``."""
        return f"mcp__{self.server_name}__{self.name}"

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.qualified_name,
                "description": self.description or "",
                "parameters": dict(self.input_schema),
            },
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "qualified_name": self.qualified_name,
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "server": self.server_name,
            "read_only": self.read_only,
            "destructive": self.destructive,
            "idempotent": self.idempotent,
            "open_world": self.open_world,
            "risk": self.risk.value,
        }


@dataclass(frozen=True, slots=True)
class MCPToolCallResult:
    """Structured result for one tool call, including degraded outcomes.

    ``code == "ok"`` or ``"tool_error"`` means the server answered. Every
    other code is a local degradation (circuit open, timeout, not ready,
    approval denial, connection loss) with a ``degradation_reason`` the agent
    loop can surface instead of waiting forever.
    """

    server_name: str
    tool_name: str
    qualified_name: str
    content: tuple[dict[str, Any], ...] = ()
    structured_content: Any = None
    #: Result-level MCP ``_meta`` (MCP Apps: ``{"ui": {"resourceUri": ...}}``).
    meta: Any = None
    #: Non-standard result fields kept verbatim (for example ``outputContract``).
    extra: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    code: str = "ok"
    message: str | None = None
    degradation_reason: str | None = None
    risk: str = "unknown"
    approval_outcome: str | None = None
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "server": self.server_name,
            "tool": self.tool_name,
            "qualified_name": self.qualified_name,
            "content": [dict(item) for item in self.content],
            "structured_content": self.structured_content,
            "is_error": self.is_error,
            "code": self.code,
            "message": self.message,
            "degradation_reason": self.degradation_reason,
            "risk": self.risk,
            "approval_outcome": self.approval_outcome,
            "duration_ms": self.duration_ms,
        }
        if self.structured_content is not None:
            # MCP wire spelling; consumers accept either this or the historic
            # snake_case alias above.
            payload["structuredContent"] = self.structured_content
        if self.meta is not None:
            payload["_meta"] = self.meta
        for key, value in self.extra.items():
            payload.setdefault(str(key), value)
        return payload


@dataclass(frozen=True, slots=True)
class MCPServerSpec:
    """Minimal server specification; structurally compatible with the legacy
    :class:`atlas.mcp.legacy_client.MCPServerConfig` (read duck-typed by the
    transport factory), but defined independently so neither module imports
    the other.
    """

    name: str
    transport: str = "stdio"
    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    oauth_scope: str | None = None
    protocol_version: str | None = None

    @classmethod
    def from_mapping(cls, name: str, data: Mapping[str, Any]) -> MCPServerSpec:
        if not isinstance(data, Mapping):
            raise MCPConfigError(f"MCP server {name!r} configuration is not a table")
        raw_args = data.get("args") or ()
        if isinstance(raw_args, str):
            raise MCPConfigError(f"MCP server {name!r} args must be a list")
        if not isinstance(raw_args, Sequence):
            raise MCPConfigError(f"MCP server {name!r} args must be a list")
        return cls(
            name=str(name),
            transport=str(
                data.get(
                    "transport",
                    "streamable_http" if data.get("url") else "stdio",
                )
            ),
            command=str(data.get("command", "") or ""),
            args=tuple(str(argument) for argument in raw_args),
            env={str(key): str(value) for key, value in (data.get("env") or {}).items()},
            cwd=data.get("cwd"),
            url=str(data.get("url", "") or ""),
            headers={str(key): str(value) for key, value in (data.get("headers") or {}).items()},
            oauth_scope=(str(data.get("oauth_scope") or "").strip() or None),
            protocol_version=(
                str(data.get("protocol_version") or data.get("protocolVersion")).strip()
                if (data.get("protocol_version") or data.get("protocolVersion")) else None
            ),
        )

    @classmethod
    def from_config(cls, config: Any) -> MCPServerSpec:
        """Adapt the legacy config object without importing its module."""
        return cls(
            name=str(getattr(config, "name")),
            transport=str(getattr(config, "transport", "stdio")),
            command=str(getattr(config, "command", "") or ""),
            args=tuple(str(argument) for argument in (getattr(config, "args", ()) or ())),
            env={str(key): str(value) for key, value in (getattr(config, "env", {}) or {}).items()},
            cwd=getattr(config, "cwd", None),
            url=str(getattr(config, "url", "") or ""),
            headers={
                str(key): str(value)
                for key, value in (getattr(config, "headers", {}) or {}).items()
            },
            oauth_scope=getattr(config, "oauth_scope", None),
            protocol_version=getattr(config, "protocol_version", None),
        )


class MCPError(Exception):
    """Base class for client-level failures."""


class MCPConfigError(MCPError, ValueError):
    """The server specification or transport factory is unusable."""


class MCPApprovalError(MCPError):
    """The injected approval service could not settle the ask."""

    def __init__(self, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.__cause__ = cause


class MCPAuthorizationRequiredError(MCPError):
    """A configured credential cannot be used; retrying cannot help."""

    permanent = True

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"MCP authorization required: {reason}")


class MCPNotReadyError(MCPError):
    """A request needs a ready connection and the client is not ready."""

    def __init__(self, message: str, state: str) -> None:
        self.state = state
        super().__init__(f"{message} (state: {state})")


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------


def _http_status(exc: BaseException) -> int | None:
    """Best-effort HTTP status from Atlas or SDK exception shapes."""
    for attribute in ("status_code", "status", "http_status"):
        value = getattr(exc, attribute, None)
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    code = getattr(exc, "code", None)
    if isinstance(code, int) and 100 <= code <= 599:
        return code
    return None


def classify_failure(exc: BaseException) -> tuple[bool, str]:
    """Return ``(permanent, reason)`` for one connect failure.

    ``permanent`` means the supervisor must stop automatic attempts: the
    configuration or the credential needs a human. Everything else is
    recoverable and bounded by :class:`ReconnectPolicy`.
    """
    if isinstance(exc, MCPAuthorizationRequiredError):
        return True, f"authorization_required:{exc.reason}"
    if isinstance(exc, TransportUnauthorizedError):
        return True, "authorization_rejected"
    if isinstance(exc, TransportConfigError):
        return True, "config_error"
    if isinstance(exc, MCPConfigError):
        return True, "config_error"
    # A launcher whose file vanished (old absolute path, deleted repo, moved
    # project) or that the OS refuses to execute cannot heal itself. Treat the
    # stdio spawn errors as permanent so startup fails fast instead of six
    # exponential-backoff rounds that block every healthy server behind it.
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return True, "command_not_found"
    if isinstance(exc, PermissionError):
        return True, "permission_denied"
    if isinstance(exc, OAuthError):
        prefix = "oauth_transient" if not exc.permanent else "oauth"
        return exc.permanent, f"{prefix}:{exc.kind.value}"
    status = _http_status(exc)
    if status in (401, 403):
        return True, "authorization_rejected"
    if isinstance(exc, (TransportTimeoutError, TimeoutError)):
        return False, "timeout"
    if status is not None and 500 <= status <= 599:
        return False, f"server_error:{status}"
    if isinstance(exc, (TransportClosedError, ConnectionError, OSError)):
        return False, getattr(exc, "code", "connection_error")
    if isinstance(exc, TransportError):
        return bool(exc.permanent), exc.code
    return False, type(exc).__name__.lower()


def _translate_transport_exception(exc: BaseException) -> TransportError | None:
    """Map an SDK failure shape onto the typed transport vocabulary."""
    if isinstance(exc, TransportError):
        return None
    status = _http_status(exc)
    if status in (401, 403):
        return TransportUnauthorizedError(cause=exc)
    if status is not None and 500 <= status <= 599:
        return TransportServerError(status, cause=exc)
    # The Streamable HTTP adapter turns a non-2xx HTTP response into a
    # JSON-RPC INTERNAL_ERROR, losing the status. A JSON-RPC internal error is
    # still a server-side failure, so it counts against the breaker.
    if getattr(exc, "code", None) == -32603:
        return TransportServerError(
            500,
            "server returned a JSON-RPC internal error",
            cause=exc,
        )
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return TransportTimeoutError(f"request timed out ({type(exc).__name__})", cause=exc)
    return None


def _is_breaker_failure(exc: BaseException) -> bool:
    """Only timeouts and 5xx count against server health."""
    if isinstance(exc, (TransportTimeoutError, TimeoutError)):
        return True
    status = _http_status(exc)
    return status is not None and 500 <= status <= 599


# ---------------------------------------------------------------------------
# Annotation parsing
# ---------------------------------------------------------------------------


def _annotation(
    annotations: Any,
    camel: str,
    snake: str,
) -> Any:
    if annotations is None:
        return None
    if isinstance(annotations, Mapping):
        if camel in annotations:
            return annotations.get(camel)
        return annotations.get(snake)
    value = getattr(annotations, camel, None)
    if value is None:
        value = getattr(annotations, snake, None)
    return value


def tool_from_payload(server_name: str, payload: Any) -> MCPToolInfo | None:
    """Parse one ``tools/list`` entry; malformed entries are skipped."""
    if not isinstance(payload, Mapping):
        return None
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        return None
    description = payload.get("description")
    if not isinstance(description, str):
        description = ""
    raw_schema = payload.get("inputSchema", payload.get("input_schema"))
    input_schema = dict(raw_schema) if isinstance(raw_schema, Mapping) else {}
    annotations = payload.get("annotations")
    read_only = _annotation(annotations, "readOnlyHint", "read_only_hint") is True
    destructive = _annotation(annotations, "destructiveHint", "destructive_hint") is True
    idempotent_raw = _annotation(annotations, "idempotentHint", "idempotent_hint")
    open_world_raw = _annotation(annotations, "openWorldHint", "open_world_hint")
    meta = _tool_result_meta.normalize_meta(payload.get("_meta", payload.get("meta"))) or {}
    if destructive:
        risk = MCPToolRisk.HIGH
    elif read_only:
        risk = MCPToolRisk.LOW
    else:
        risk = MCPToolRisk.MEDIUM
    return MCPToolInfo(
        name=name,
        description=description,
        input_schema=input_schema,
        server_name=server_name,
        read_only=read_only,
        destructive=destructive,
        idempotent=idempotent_raw if isinstance(idempotent_raw, bool) else None,
        open_world=open_world_raw if isinstance(open_world_raw, bool) else None,
        risk=risk,
        meta=meta,
    )


def _parse_tools(server_name: str, payload: Any) -> tuple[MCPToolInfo, ...]:
    if isinstance(payload, Mapping):
        entries = payload.get("tools")
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        entries = payload
    else:
        entries = ()
    tools: list[MCPToolInfo] = []
    if isinstance(entries, Sequence):
        for entry in entries:
            tool = tool_from_payload(server_name, entry)
            if tool is not None:
                tools.append(tool)
    return tuple(tools)


def _cursor_params(cursor: Any) -> dict[str, Any]:
    if cursor is None:
        return {}
    if not isinstance(cursor, str) or not cursor:
        raise MCPConfigError("cursor must be a non-empty string")
    return {"cursor": cursor}


def _notification_method(message: Any) -> tuple[str | None, Any]:
    """Return ``(method, params)`` from an SDK notification, dict, or wrapper.

    The MCP SDK hands the message handler either a concrete notification
    (``ResourceUpdatedNotification`` with ``.method``/``.params``) or a
    mapping in tests. Older releases wrapped it in ``ServerNotification``
    (``.root``), so both shapes are accepted without importing SDK types.
    """
    if isinstance(message, Mapping):
        return (
            message.get("method") if isinstance(message.get("method"), str) else None,
            message.get("params"),
        )
    root = getattr(message, "root", message)
    method = getattr(root, "method", None)
    params = getattr(root, "params", None)
    if method is None and isinstance(root, Mapping):
        method = root.get("method")
        params = root.get("params")
    return (method if isinstance(method, str) else None), params


def _parse_call_result(
    payload: Any,
) -> tuple[
    tuple[dict[str, Any], ...],
    Any,
    bool,
    dict[str, Any] | None,
    dict[str, Any],
]:
    """Split one ``tools/call`` result into content plus preserved metadata.

    Transport adapters hand back plain ``model_dump(by_alias=True)`` data, so
    ``_meta``, per-block ``_meta``, ``structuredContent`` and unknown fields
    are available even though Atlas models only a subset. Result-level
    ``_meta`` is also promoted onto the content blocks because the timeline
    exposes content blocks (not the full result object) to the UI.
    """
    mapping = _tool_result_meta.object_mapping(payload)
    if mapping is None:
        return (), None, False, None, {}
    raw_content = mapping.get("content")
    content: list[dict[str, Any]] = []
    if isinstance(raw_content, Sequence) and not isinstance(raw_content, (str, bytes, bytearray)):
        for block in raw_content:
            block_mapping = _tool_result_meta.object_mapping(block)
            if block_mapping is not None:
                content.append(dict(block_mapping))
            else:
                content.append({"type": "text", "text": str(block)})
    structured = _tool_result_meta.result_structured_content(mapping)
    is_error = mapping.get("isError", mapping.get("is_error", False)) is True
    meta = _tool_result_meta.result_meta(mapping)
    extra = _tool_result_meta.result_extra_fields(mapping)
    content = _tool_result_meta.merge_content_meta(
        content, meta, fallback=_tool_result_meta.presentation_meta_from_fields(extra),
    )
    return tuple(content), structured, is_error, meta, extra


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _CircuitBreaker:
    policy: CircuitBreakerPolicy
    clock: Callable[[], float]
    history: deque[str] = field(init=False)
    state: BreakerState = BreakerState.CLOSED
    consecutive_failures: int = 0
    opened_at: float | None = None
    probes_in_flight: int = 0

    def __post_init__(self) -> None:
        self.history = deque([BreakerState.CLOSED.value], maxlen=self.policy.history_limit)

    def _set_state(self, state: BreakerState) -> None:
        if self.state is state:
            return
        self.state = state
        self.history.append(state.value)

    def allow(self) -> tuple[bool, str | None]:
        """Decide whether a call may execute; a half-open permit must be released."""
        now = self.clock()
        if self.state is BreakerState.CLOSED:
            return True, None
        if self.state is BreakerState.OPEN:
            opened_at = self.opened_at if self.opened_at is not None else now
            if now - opened_at < self.policy.reset_timeout:
                return False, "circuit_open"
            self._set_state(BreakerState.HALF_OPEN)
        if self.probes_in_flight >= self.policy.half_open_max_probes:
            return False, "circuit_half_open_probe_in_flight"
        self.probes_in_flight += 1
        return True, None

    def release_probe(self) -> None:
        self.probes_in_flight = max(0, self.probes_in_flight - 1)

    def record_success(self) -> None:
        self.probes_in_flight = 0
        self.consecutive_failures = 0
        self.opened_at = None
        self._set_state(BreakerState.CLOSED)

    def record_failure(self) -> None:
        self.probes_in_flight = 0
        now = self.clock()
        if self.state is BreakerState.HALF_OPEN:
            self.opened_at = now
            self._set_state(BreakerState.OPEN)
            return
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.policy.failure_threshold:
            self.opened_at = now
            self._set_state(BreakerState.OPEN)

    def reset(self) -> None:
        """A new connection starts with a clean breaker."""
        self.probes_in_flight = 0
        self.consecutive_failures = 0
        self.opened_at = None
        self._set_state(BreakerState.CLOSED)

    @property
    def status(self) -> tuple[str, int, float | None]:
        return self.state.value, self.consecutive_failures, self.opened_at


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class MCPClient:
    """One supervised MCP server connection with deterministic injectables."""

    def __init__(
        self,
        server_name: str,
        transport_factory: TransportFactory,
        *,
        spec: MCPServerSpec | Any | None = None,
        reconnect: ReconnectPolicy | None = None,
        breaker: CircuitBreakerPolicy | None = None,
        auth: OAuthCredentialManager | None = None,
        approval_service: ApprovalService | None = None,
        approval_session_id: str = "default",
        approval_timeout: float | None = None,
        connect_timeout: float | None = 30.0,
        tool_timeout: float | None = 30.0,
        probe_timeout: float | None = 10.0,
        close_timeout: float | None = 10.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        history_limit: int = 64,
        risk_history_limit: int = 128,
        schema_cache: Any | None = None,
    ) -> None:
        if not isinstance(server_name, str) or not server_name:
            raise MCPConfigError("MCP client requires a server name")
        if not callable(transport_factory):
            raise MCPConfigError("transport_factory must be callable")
        if history_limit < 1 or risk_history_limit < 1:
            raise MCPConfigError("history limits must be positive")
        if spec is not None:
            spec_name = (
                spec.get("name") if isinstance(spec, Mapping) else getattr(spec, "name", None)
            )
            if spec_name and str(spec_name) != server_name:
                raise MCPConfigError(
                    f"server_name {server_name!r} does not match spec name {str(spec_name)!r}",
                )
        self.server_name = server_name
        self.spec = spec
        configured_protocol = (
            spec.get("protocol_version") if isinstance(spec, Mapping)
            else getattr(spec, "protocol_version", None)
        )
        self._protocol_version = (
            str(configured_protocol).strip()
            if isinstance(configured_protocol, str) and configured_protocol.strip()
            else DEFAULT_PROTOCOL_VERSION
        )
        #: ``auto``/``latest`` probes ``server/discover`` and otherwise falls
        #: back to the newest protocol Atlas understands. A concrete value is a
        #: pin and is sent verbatim.
        self._protocol_auto = self._protocol_version.casefold() in AUTO_PROTOCOL_ALIASES
        if self._protocol_auto:
            self._protocol_version = DEFAULT_PROTOCOL_VERSION
        self._discovered_protocol_versions: tuple[str, ...] = ()
        self._negotiated_protocol_version: str | None = None
        self._transport_factory = transport_factory
        self._reconnect = reconnect or ReconnectPolicy()
        self._breaker_policy = breaker or CircuitBreakerPolicy()
        self._auth = auth
        self._approval_service = approval_service
        self._approval_session_id = approval_session_id or "default"
        self._approval_timeout = approval_timeout
        self._connect_timeout = connect_timeout
        self._tool_timeout = tool_timeout
        self._probe_timeout = probe_timeout
        self._close_timeout = close_timeout
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep
        self._rng = rng
        self._state = MCPConnectionState.DISCONNECTED
        self._history: deque[StateTransition] = deque(maxlen=history_limit)
        self._state_event = asyncio.Event()
        self._connect_lock = asyncio.Lock()
        self._transport: Transport | None = None
        self._tools: tuple[MCPToolInfo, ...] = ()
        #: Persisted last-known catalog. It is projected while a reconnect is
        #: in flight so the server's tools do not flap to zero, and written
        #: after every successful ``tools/list`` off the connect path.
        self._schema_cache = schema_cache
        self._cached_tool_rows: list[dict[str, Any]] | None = None
        self._cache_task: asyncio.Task[Any] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._closed = False
        self._attempt = 0
        self._outage_attempts = 0
        self._last_error: str | None = None
        self._failure_kind: MCPFailureKind | None = None
        self._failure_reason: str | None = None
        self._next_retry_delay: float | None = None
        self._next_retry_at: float | None = None
        self._connected_at: float | None = None
        self._last_cleanup_error: str | None = None
        self._breaker = _CircuitBreaker(self._breaker_policy, clock)
        self._risk_events: deque[dict[str, Any]] = deque(maxlen=risk_history_limit)
        # Resource notification bridge: the server pushes
        # ``notifications/resources/updated`` (or list-changed); the manager
        # installs one handler per connection generation and fans the URI out
        # through McpResourceHub / the Atlas event stream.
        self._resource_change_handler: Callable[[str | None], Any] | None = None
        self._tool_change_handler: Callable[[], Any] | None = None
        self._notification_bridge_installed = False
        self._previous_message_handler: Any | None = None
        self._notification_bridge_tasks: set[asyncio.Task[Any]] = set()

    # -- read-only views ----------------------------------------------------

    @property
    def state(self) -> str:
        return self._state.value

    @property
    def state_history(self) -> tuple[StateTransition, ...]:
        return tuple(self._history)

    @property
    def tools(self) -> tuple[MCPToolInfo, ...]:
        return self._tools

    @property
    def breaker_state(self) -> str:
        return self._breaker.state.value

    @property
    def breaker_history(self) -> tuple[str, ...]:
        return tuple(self._breaker.history)

    @property
    def risk_events(self) -> tuple[dict[str, Any], ...]:
        """Annotation-derived risk classifications, for observability."""
        return tuple(dict(event) for event in self._risk_events)

    @property
    def last_cleanup_error(self) -> str | None:
        return self._last_cleanup_error

    @property
    def status(self) -> MCPClientStatus:
        breaker_state, failures, opened_at = self._breaker.status
        ready = self._state is MCPConnectionState.READY
        if ready:
            degradation = (
                None
                if breaker_state == BreakerState.CLOSED.value
                else (
                    "circuit_open"
                    if breaker_state == BreakerState.OPEN.value
                    else "circuit_half_open"
                )
            )
        else:
            degradation = self._failure_reason or self._state.value
        return MCPClientStatus(
            server_name=self.server_name,
            state=self._state.value,
            failure_kind=self._failure_kind.value if self._failure_kind else None,
            reason=self._failure_reason,
            attempt=self._attempt,
            max_attempts=self._reconnect.max_attempts,
            next_retry_delay=self._next_retry_delay,
            next_retry_at=self._next_retry_at,
            last_error=self._last_error,
            tool_count=len(self._tools) if ready else 0,
            connected_at=self._connected_at,
            breaker_state=breaker_state,
            consecutive_failures=failures,
            breaker_opened_at=opened_at,
            healthy=ready and breaker_state == BreakerState.CLOSED.value,
            degradation_reason=degradation,
            protocol_version=self._protocol_version,
            negotiated_protocol_version=self._negotiated_protocol_version,
        )

    def get_tool(self, name: str) -> MCPToolInfo | None:
        """Resolve a raw, qualified, or legacy ``server__tool`` name."""
        if not isinstance(name, str):
            return None
        for tool in self._tools:
            if name in (tool.qualified_name, tool.name, f"{tool.server_name}__{tool.name}"):
                return tool
        return None

    async def list_tools(self) -> dict[str, Any]:
        """Return the discovered catalog in the manager's expected shape.

        The manager calls this once after ``connect``; no extra round trip is
        made. Entries expose both the MCP spelling (``inputSchema`` /
        ``annotations.readOnlyHint``) and the Atlas-derived risk grade.
        """
        return {
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": dict(tool.input_schema),
                    "annotations": {
                        "readOnlyHint": tool.read_only,
                        "destructiveHint": tool.destructive,
                    },
                }
                for tool in self._tools
            ],
        }

    # -- persistent tool catalog ------------------------------------------
    @staticmethod
    def _cache_rows(tools: tuple[MCPToolInfo, ...]) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": dict(tool.input_schema),
                "annotations": {
                    "readOnlyHint": tool.read_only,
                    "destructiveHint": tool.destructive,
                },
                **({"meta": dict(tool.meta)} if tool.meta else {}),
            }
            for tool in tools
        ]

    def _tool_cache(self) -> Any | None:
        if self._schema_cache is not None:
            return self._schema_cache
        try:
            from pathlib import Path

            from atlas.config import DATA_ROOT
            from atlas.mcp.schema_cache import SchemaCache

            self._schema_cache = SchemaCache(
                Path(DATA_ROOT).expanduser() / "mcp-schema-cache",
            )
        except (ImportError, OSError, RuntimeError, ValueError, TypeError):
            return None
        return self._schema_cache

    def cached_tools(self) -> list[dict[str, Any]]:
        """Last persisted ``tools/list`` catalog for this server.

        Empty when no cache exists or the entry expired; never raises, because
        a broken cache must not make a server look permanently broken.
        """

        if self._cached_tool_rows is not None:
            return list(self._cached_tool_rows)
        cache = self._tool_cache()
        if cache is None:
            return []
        try:
            entry = cache.latest(self.server_name)
        except (OSError, ValueError, TypeError, RuntimeError):
            return []
        rows = entry.get("tools") if isinstance(entry, Mapping) else None
        self._cached_tool_rows = [dict(row) for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []
        return list(self._cached_tool_rows)

    def _schedule_cache_write(self, tools: tuple[MCPToolInfo, ...]) -> None:
        """Persist the catalog without delaying the connection becoming ready."""
        rows = self._cache_rows(tools)
        self._cached_tool_rows = rows
        cache = self._tool_cache()
        if cache is None:
            return

        def write() -> None:
            try:
                cache.put(self.server_name, rows, endpoint=self.server_name)
            except (OSError, ValueError, TypeError, RuntimeError):
                log.debug("mcp.schema_cache_write_failed", server=self.server_name)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            write()
            return
        self._cache_task = asyncio.create_task(
            asyncio.to_thread(write),
            name=f"mcp-schema-cache:{self.server_name}",
        )

        def settled(completed: asyncio.Task[Any]) -> None:
            try:
                completed.result()
            except (asyncio.CancelledError, Exception):
                pass

        self._cache_task.add_done_callback(settled)

    async def list_resources(self, cursor: str | None = None) -> Any:
        """``resources/list`` for one server; a per-server client takes no name."""
        self._require_ready("resources/list")
        return await self._request(
            "resources/list",
            _cursor_params(cursor),
            self._tool_timeout,
        )

    async def list_resource_templates(self, cursor: str | None = None) -> Any:
        """``resources/templates/list`` for one server."""
        self._require_ready("resources/templates/list")
        return await self._request(
            "resources/templates/list",
            _cursor_params(cursor),
            self._tool_timeout,
        )

    async def read_resource(self, uri: str) -> Any:
        """``resources/read`` for one server."""
        self._require_ready("resources/read")
        if not isinstance(uri, str) or not uri.strip():
            raise MCPConfigError("resources/read requires a URI")
        return await self._request("resources/read", {"uri": uri}, self._tool_timeout)

    # -- server-pushed resource notifications -------------------------------

    @property
    def resource_change_handler(self) -> Callable[[str | None], Any] | None:
        """The installed resource-notification callback, if any."""
        return self._resource_change_handler

    @property
    def resource_change_handler_installed(self) -> bool:
        """True when the live transport accepted the notification hook."""
        return self._notification_bridge_installed

    def set_resource_change_handler(
        self,
        handler: Callable[[str | None], Any] | None,
    ) -> None:
        """Install (or clear) the callback for server resource notifications.

        The callback receives the changed URI, or ``None`` for a
        ``resources/list_changed`` notification. This is deliberately
        synchronous: the manager binds it immediately after ``connect`` and
        never depends on an async setup round trip. If the transport exposes
        ``set_notification_handler`` (the fake transports and any future SDK
        adapter), that hook is preferred; the SDK session otherwise gets a
        wrapped ``message_handler`` so this client can observe notifications
        without modifying the transport layer.
        """
        if handler is not None and not callable(handler):
            raise MCPConfigError("resource change handler must be callable")
        self._resource_change_handler = handler
        if handler is not None:
            self._install_notification_bridge()
        else:
            self._notification_bridge_installed = False

    #: Manager-compatible alias (``on_resource_change``).
    on_resource_change = set_resource_change_handler

    def set_tool_change_handler(self, handler: Callable[[], Any] | None) -> None:
        """Install the ``notifications/tools/list_changed`` callback.

        Binding it also installs the same notification bridge the resource
        handler uses, so one transport hook serves both announcement kinds.
        """

        if handler is not None and not callable(handler):
            raise MCPConfigError("tool change handler must be callable")
        self._tool_change_handler = handler
        if handler is not None:
            self._install_notification_bridge()

    def _install_notification_bridge(self, transport: Transport | None = None) -> bool:
        if self._resource_change_handler is None and self._tool_change_handler is None:
            return False
        target = self._transport if transport is None else transport
        if target is None:
            return False
        setter = getattr(target, "set_notification_handler", None)
        if callable(setter):
            try:
                result = setter(self._dispatch_server_notification)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
                ImportError,
                AssertionError,
            ):
                log.warning(
                    "mcp.notification_hook_failed",
                    server=self.server_name,
                    error_type="setter_raised",
                )
                result = None
            else:
                if hasattr(result, "__await__"):
                    try:
                        task = asyncio.ensure_future(result)
                    except (RuntimeError, TypeError):
                        closer = getattr(result, "close", None)
                        if callable(closer):
                            closer()
                        return False
                    self._track_bridge_task(task)
                self._notification_bridge_installed = True
                return True
        session = getattr(target, "_session", None)
        if session is not None:
            previous = getattr(session, "_message_handler", None)
            if previous is not self._session_notification_handler:
                self._previous_message_handler = previous
                try:
                    session._message_handler = self._session_notification_handler
                except (AttributeError, TypeError, RuntimeError):
                    return False
            self._notification_bridge_installed = True
            return True
        return False

    async def _session_notification_handler(self, message: Any, *args: Any, **kwargs: Any) -> Any:
        self._dispatch_server_notification(message)
        previous = self._previous_message_handler
        if previous is not None:
            result = previous(message, *args, **kwargs)
            if hasattr(result, "__await__"):
                return await result
            return result
        return None

    def _dispatch_server_notification(self, message: Any) -> None:
        """Route one MCP server notification to the resource or tool handler."""
        method, params = _notification_method(message)
        if method in {"notifications/tools/list_changed", "notifications/tools/changed"}:
            tool_handler = self._tool_change_handler
            if tool_handler is None:
                return
            try:
                result = tool_handler()
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
                ImportError,
                AssertionError,
            ) as exc:
                log.warning(
                    "mcp.tool_notification_handler_failed",
                    server=self.server_name,
                    error_type=type(exc).__name__,
                )
                return
            if hasattr(result, "__await__"):
                try:
                    task = asyncio.ensure_future(result)
                except (RuntimeError, TypeError):
                    closer = getattr(result, "close", None)
                    if callable(closer):
                        closer()
                    return
                self._track_bridge_task(task)
            return
        handler = self._resource_change_handler
        if handler is None:
            return
        if method == "notifications/resources/updated":
            uri = params.get("uri") if isinstance(params, Mapping) else getattr(params, "uri", None)
            if not isinstance(uri, str) or not uri.strip():
                return
        elif method == "notifications/resources/list_changed":
            uri = None
        else:
            return
        try:
            result = handler(uri)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            log.warning(
                "mcp.resource_notification_handler_failed",
                server=self.server_name,
                error_type=type(exc).__name__,
            )
            return
        if hasattr(result, "__await__"):
            try:
                task = asyncio.ensure_future(result)
            except (RuntimeError, TypeError):
                closer = getattr(result, "close", None)
                if callable(closer):
                    closer()
                return
            self._track_bridge_task(task)

    def _track_bridge_task(self, task: asyncio.Task[Any]) -> None:
        self._notification_bridge_tasks.add(task)

        def settle(done: asyncio.Task[Any]) -> None:
            self._notification_bridge_tasks.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(settle)

    def _require_ready(self, operation: str) -> None:
        if self._state is not MCPConnectionState.READY or self._transport is None:
            raise MCPNotReadyError(f"{operation} requires a ready connection", self._state.value)

    # -- state machine ------------------------------------------------------

    def _transition(
        self,
        to: MCPConnectionState,
        *,
        reason: str | None = None,
        attempt: int | None = None,
        failure_kind: MCPFailureKind | None = None,
    ) -> None:
        if self._closed and to is not MCPConnectionState.CLOSED:
            return
        from_state = self._state
        self._state = to
        if attempt is not None:
            self._attempt = attempt
        if failure_kind is not None:
            self._failure_kind = failure_kind
        if reason is not None:
            self._failure_reason = reason
        if to is MCPConnectionState.READY:
            self._failure_kind = None
            self._failure_reason = None
        entry = StateTransition(
            from_state=from_state.value,
            to_state=to.value,
            at=self._wall_clock(),
            attempt=self._attempt,
            reason=reason,
            failure_kind=self._failure_kind.value if self._failure_kind else None,
        )
        self._history.append(entry)
        # Replace the event so a waiter that captured the old one cannot miss
        # this edge: the old event is resolved, the new one starts clear.
        event, self._state_event = self._state_event, asyncio.Event()
        event.set()
        log.info(
            "mcp.client_state",
            server=self.server_name,
            state=to.value,
            attempt=entry.attempt,
            reason=reason,
        )

    def _notify_state(self) -> None:
        """Publish a status-only change (retry delay) without a new history edge."""
        event, self._state_event = self._state_event, asyncio.Event()
        event.set()

    async def _wait_for_states(
        self,
        targets: frozenset[MCPConnectionState],
        timeout: float | None = None,
    ) -> bool:
        async def wait() -> bool:
            while self._state not in targets:
                event = self._state_event
                if self._state in targets:
                    return True
                await event.wait()
            return self._state is MCPConnectionState.READY

        if timeout is None:
            return await wait()
        return await asyncio.wait_for(wait(), timeout)

    async def wait_ready(self, timeout: float | None = None) -> bool:
        """Wait until ``ready``, ``failed``, or ``closed``; True only when ready."""
        return await self._wait_for_states(
            frozenset(
                {
                    MCPConnectionState.READY,
                    MCPConnectionState.FAILED,
                    MCPConnectionState.CLOSED,
                }
            ),
            timeout,
        )

    async def wait_for_state(
        self,
        *states: MCPConnectionState | str,
        timeout: float | None = None,
    ) -> bool:
        """Wait for one of the named states; returns whether it was observed."""
        targets = frozenset(MCPConnectionState(str(state)) for state in states)
        return await self._wait_for_states(targets, timeout)

    # -- connect / reconnect ------------------------------------------------

    async def connect(self) -> bool:
        """Run the first connection attempt and arm bounded reconnection.

        Returns immediately after the first attempt: ``True`` when the client
        is ready, ``False`` when it failed and either gave up or scheduled
        background reconnects. Use :meth:`wait_ready` to wait for a terminal
        happy/degraded outcome.
        """
        if self._closed:
            return False
        if self._state is MCPConnectionState.READY:
            return True
        async with self._connect_lock:
            if self._closed:
                return False
            if self._state is MCPConnectionState.READY:
                return True
            if self._reconnect_task is not None and not self._reconnect_task.done():
                pass  # Another supervisor is already running; wait below.
            else:
                ok, permanent, reason = await self._attempt_connect_locked(attempt=0)
                if ok:
                    return True
                if permanent:
                    self._fail(reason, MCPFailureKind.PERMANENT)
                    return False
                if not self._reconnect.enabled:
                    self._fail("reconnect_disabled", MCPFailureKind.RECOVERABLE)
                    return False
                if self._reconnect.max_attempts <= 0:
                    self._fail("retries_exhausted", MCPFailureKind.RECOVERABLE)
                    return False
                self._outage_attempts = 0
                self._transition(
                    MCPConnectionState.RECONNECTING,
                    reason=reason,
                    attempt=1,
                )
                self._ensure_reconnect_task()
                return False
        return await self.wait_ready()

    async def _attempt_connect(self, attempt: int) -> tuple[bool, bool, str]:
        async with self._connect_lock:
            if self._closed:
                return False, True, "closed"
            if self._state is MCPConnectionState.READY:
                return True, False, "already_ready"
            return await self._attempt_connect_locked(attempt)

    async def _attempt_connect_locked(self, attempt: int) -> tuple[bool, bool, str]:
        """One transport open + initialize + tools/list attempt (lock held)."""
        self._transition(
            MCPConnectionState.CONNECTING,
            attempt=attempt,
            reason="connect" if attempt == 0 else "reconnect",
        )
        transport: Transport | None = None
        auth_snapshot = self._auth.auth_rejection_count if self._auth is not None else 0
        try:
            headers = await self._authorization_headers()
            transport = self._transport_factory(headers)
            await self._start_transport(transport)
            negotiated_candidate = await self._negotiate_protocol(transport)
            initialize_result = await self._request_direct(
                transport,
                "initialize",
                self._initialize_params(negotiated_candidate),
                self._connect_timeout,
            )
            if isinstance(initialize_result, Mapping):
                negotiated = initialize_result.get("protocolVersion")
                if isinstance(negotiated, str) and negotiated.strip():
                    self._negotiated_protocol_version = negotiated.strip()
            listing = await self._request_direct(transport, "tools/list", {}, self._connect_timeout)
            tools = _parse_tools(self.server_name, listing)
            self._schedule_cache_write(tools)
            if self._closed:
                await self._close_transport(transport)
                return False, True, "closed"
            self._transport = transport
            self._tools = tools
            # The transport is live: attach resource notifications before the
            # connection is advertised READY so a fast server cannot push a
            # resource change into an unbound generation.
            self._install_notification_bridge(transport)
            self._connected_at = self._wall_clock()
            self._attempt = 0
            self._next_retry_delay = None
            self._next_retry_at = None
            self._last_error = None
            self._breaker.reset()
            self._transition(MCPConnectionState.READY, attempt=0)
            log.info(
                "mcp.client_ready",
                server=self.server_name,
                tool_count=len(tools),
            )
            return True, False, "ready"
        except asyncio.CancelledError:
            if transport is not None:
                await self._close_transport(transport)
            raise
        except (
            TransportError,
            OAuthError,
            MCPError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            if transport is not None:
                await self._close_transport(transport)
            exc = self._auth_rejection_from_transport(exc, auth_snapshot)
            permanent, reason = classify_failure(exc)
            self._last_error = self._safe_error(exc)
            if not self._closed:
                self._failure_kind = (
                    MCPFailureKind.PERMANENT if permanent else MCPFailureKind.RECOVERABLE
                )
            log.warning(
                "mcp.client_connect_failed",
                server=self.server_name,
                error_type=type(exc).__name__,
                permanent=permanent,
                reason=reason,
            )
            return False, permanent, reason

    def _initialize_params(self, protocol_version: str | None = None) -> dict[str, Any]:
        return {
            "protocolVersion": protocol_version or self._protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "atlas-mcp-client", "version": "0.1.0"},
        }

    async def _negotiate_protocol(self, transport: Transport) -> str:
        """Resolve the protocol generation for this connection.

        A pin is returned untouched. ``auto``/``latest`` first probes the
        optional ``server/discover`` method (ZCode's generation negotiation),
        then offers the newest protocol Atlas supports; whatever the server
        answers in ``initialize`` is recorded as the negotiated generation.
        Probe failures are expected on older servers and never fail the connect.
        """

        if not self._protocol_auto:
            return self._protocol_version
        offered = SUPPORTED_PROTOCOL_VERSIONS[0]
        try:
            discovered = await self._request_direct(
                transport, "server/discover", {}, self._probe_timeout,
            )
        except (
            MCPError,
            TransportError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
        ):
            return offered
        if not isinstance(discovered, Mapping):
            return offered
        versions = discovered.get("protocolVersions") or discovered.get("protocol_versions")
        chosen = discovered.get("protocolVersion") or discovered.get("protocol_version")
        supported = {version.casefold(): version for version in SUPPORTED_PROTOCOL_VERSIONS}
        ordered: list[str] = []
        if isinstance(versions, (list, tuple)):
            ordered.extend(str(item).strip() for item in versions if isinstance(item, str))
        if isinstance(chosen, str) and chosen.strip():
            ordered.insert(0, chosen.strip())
        self._discovered_protocol_versions = tuple(dict.fromkeys(item for item in ordered if item))
        for version in self._discovered_protocol_versions:
            known = supported.get(version.casefold())
            if known:
                return known
        return offered

    async def _authorization_headers(self) -> dict[str, str]:
        if self._auth is None:
            return {}
        try:
            return await self._auth.authorization_headers_async()
        except OAuthAuthorizationRequiredError as exc:
            raise MCPAuthorizationRequiredError(exc.reason) from exc
        except OAuthError as exc:
            if exc.permanent:
                raise MCPAuthorizationRequiredError(exc.kind.value) from exc
            raise

    def _ensure_reconnect_task(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._reconnect_loop(),
            name=f"mcp-reconnect:{self.server_name}",
        )

    async def _reconnect_loop(self) -> None:
        try:
            while not self._closed:
                attempt = self._outage_attempts + 1
                if attempt > self._reconnect.max_attempts:
                    self._fail("retries_exhausted", MCPFailureKind.RECOVERABLE)
                    return
                delay = self._reconnect.delay(attempt, self._rng)
                self._attempt = attempt
                self._next_retry_delay = delay
                self._next_retry_at = self._clock() + delay
                if self._state is not MCPConnectionState.RECONNECTING:
                    self._transition(
                        MCPConnectionState.RECONNECTING,
                        reason=self._failure_reason or "connection_lost",
                        attempt=attempt,
                    )
                else:
                    self._notify_state()
                log.warning(
                    "mcp.client_reconnect_scheduled",
                    server=self.server_name,
                    attempt=attempt,
                    max_attempts=self._reconnect.max_attempts,
                    delay=delay,
                )
                try:
                    await self._sleep(delay)
                except asyncio.CancelledError:
                    return
                if self._closed:
                    return
                ok, permanent, reason = await self._attempt_connect(attempt)
                if ok:
                    return
                self._outage_attempts = attempt
                if permanent:
                    self._fail(reason, MCPFailureKind.PERMANENT)
                    return
                if attempt >= self._reconnect.max_attempts:
                    self._fail("retries_exhausted", MCPFailureKind.RECOVERABLE)
                    return
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    def _fail(self, reason: str, kind: MCPFailureKind) -> None:
        if self._closed:
            return
        self._next_retry_delay = None
        self._next_retry_at = None
        self._failure_reason = reason
        self._transition(
            MCPConnectionState.FAILED,
            reason=reason,
            attempt=self._attempt,
            failure_kind=kind,
        )
        log.error(
            "mcp.client_failed",
            server=self.server_name,
            reason=reason,
            failure_kind=kind.value,
            attempt=self._attempt,
        )

    async def _connection_lost(self, reason: str) -> None:
        if self._closed or self._state in (MCPConnectionState.FAILED, MCPConnectionState.CLOSED):
            return
        await self._discard_transport()
        if not self._reconnect.enabled:
            self._fail("reconnect_disabled", MCPFailureKind.RECOVERABLE)
            return
        if self._connected_at is not None and (
            self._clock() - self._connected_at >= self._reconnect.reset_after
        ):
            # A connection that stayed up past the stability window is not part
            # of the previous crash loop; the next outage gets a fresh budget.
            self._outage_attempts = 0
        self._failure_reason = reason
        self._failure_kind = MCPFailureKind.RECOVERABLE
        if self._state is not MCPConnectionState.RECONNECTING:
            self._transition(
                MCPConnectionState.RECONNECTING,
                reason=reason,
                attempt=self._outage_attempts + 1,
            )
        self._ensure_reconnect_task()

    # -- transport calls ----------------------------------------------------

    async def _start_transport(self, transport: Transport) -> None:
        try:
            if self._connect_timeout is None:
                await transport.start()
            else:
                await asyncio.wait_for(transport.start(), self._connect_timeout)
        except asyncio.CancelledError:
            raise
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - translated when possible
            translated = _translate_transport_exception(exc)
            if translated is not None:
                raise translated from exc
            raise

    async def _request_direct(
        self,
        transport: Transport,
        method: str,
        params: Mapping[str, Any] | None,
        timeout: float | None,
    ) -> Any:
        try:
            if timeout is None:
                return await transport.request(method, params)
            return await asyncio.wait_for(transport.request(method, params), timeout)
        except asyncio.CancelledError:
            raise
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - translated when possible
            translated = _translate_transport_exception(exc)
            if translated is not None:
                raise translated from exc
            raise

    def _auth_rejection_from_transport(self, exc: Exception, snapshot: int) -> Exception:
        """Recover an authorization failure the SDK hid behind a generic error.

        The MCP Streamable HTTP adapter turns a 401 into a JSON-RPC internal
        error, so the HTTP status never reaches this client. The httpx auth
        flow records every authoritative rejection on the manager; a counter
        change during one request means the failure was really a 401.
        """
        auth = self._auth
        if auth is None or not isinstance(exc, TransportServerError):
            return exc
        if auth.auth_rejection_count <= snapshot:
            return exc
        reason = auth.last_auth_rejection_reason or OAuthErrorKind.REJECTED.value
        if auth.last_auth_rejection_permanent:
            return MCPAuthorizationRequiredError(reason)
        return TransportUnauthorizedError(
            "server rejected the credential",
            token_used=auth.cached_token(),
        )

    async def _request_once(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        timeout: float | None,
    ) -> Any:
        transport = self._transport
        if transport is None:
            raise TransportClosedError("MCP client has no open transport")
        auth_snapshot = self._auth.auth_rejection_count if self._auth is not None else 0
        try:
            return await self._request_direct(transport, method, params, timeout)
        except TransportServerError as exc:
            converted = self._auth_rejection_from_transport(exc, auth_snapshot)
            if converted is not exc:
                raise converted from exc
            raise
        except OAuthAuthorizationRequiredError as exc:
            raise MCPAuthorizationRequiredError(exc.reason) from exc
        except OAuthError as exc:
            if exc.permanent:
                raise MCPAuthorizationRequiredError(exc.kind.value) from exc
            raise

    async def _request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """One request with at most one automatic refresh-and-retry on 401."""
        try:
            return await self._request_once(method, params, timeout)
        except TransportUnauthorizedError as exc:
            if self._auth is None:
                raise
            try:
                new_token = await self._auth.handle_unauthorized(exc.token_used)
            except OAuthAuthorizationRequiredError as auth_exc:
                raise MCPAuthorizationRequiredError(auth_exc.reason) from auth_exc
            except OAuthError as auth_exc:
                raise MCPAuthorizationRequiredError(auth_exc.kind.value) from auth_exc
            current = self._auth.cached_token()
            if not new_token or (exc.token_used is not None and current == exc.token_used):
                raise
            log.info(
                "mcp.client_retry_after_auth_refresh",
                server=self.server_name,
                method=method,
            )
            return await self._request_once(method, params, timeout)

    # -- tool calls ---------------------------------------------------------

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        session_id: str | None = None,
        call_id: str | None = None,
    ) -> MCPToolCallResult:
        """Call one tool with approval, breaker, and structured degradation.

        The returned result never hangs the caller for a broken server: an
        open breaker, an approval denial, a timeout, a 5xx, or a dropped
        connection all become ``is_error=True`` with a machine ``code`` and a
        ``degradation_reason``.
        """
        started = self._wall_clock()
        tool = self.get_tool(name)
        if tool is None:
            return self._degraded(
                server=self.server_name,
                tool_name=str(name),
                qualified_name=str(name),
                code="unknown_tool",
                message=f"unknown MCP tool {name!r} on server {self.server_name!r}",
                degradation_reason="unknown_tool",
                started=started,
            )
        if not isinstance(arguments, Mapping):
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="invalid_arguments",
                message="MCP tool arguments must be an object",
                degradation_reason="invalid_arguments",
                started=started,
            )
        call_arguments = dict(arguments or {})
        if self._state is not MCPConnectionState.READY or self._transport is None:
            self._record_risk(tool, approval_required=False)
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="not_ready",
                message=f"MCP server {self.server_name!r} is {self._state.value}",
                degradation_reason=f"state:{self._state.value}",
                started=started,
            )

        allowed, blocked_reason = self._breaker.allow()
        if not allowed:
            self._record_risk(tool, approval_required=False)
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="circuit_open",
                message=(
                    f"MCP server {self.server_name!r} circuit breaker is "
                    f"{self._breaker.state.value}"
                ),
                degradation_reason=blocked_reason or "circuit_open",
                started=started,
            )

        approval_required = bool(tool.destructive and self._approval_service is not None)
        risk_event = self._record_risk(tool, approval_required=approval_required)
        approval_outcome: str | None = None
        if tool.destructive and self._approval_service is not None:
            try:
                approval_outcome = await self._request_approval(
                    tool,
                    call_arguments,
                    session_id=session_id,
                    call_id=call_id,
                )
            except asyncio.CancelledError:
                self._breaker.release_probe()
                raise
            except MCPApprovalError as exc:
                self._breaker.release_probe()
                risk_event["approval_outcome"] = "error"
                return self._degraded(
                    server=self.server_name,
                    tool=tool,
                    code="approval_error",
                    message=str(exc),
                    degradation_reason="approval_error",
                    started=started,
                )
            risk_event["approval_outcome"] = approval_outcome
            if approval_outcome != "allowed-once":
                self._breaker.release_probe()
                return self._degraded(
                    server=self.server_name,
                    tool=tool,
                    code="approval_rejected",
                    message=(
                        f"MCP tool {tool.qualified_name} was not approved "
                        f"(outcome: {approval_outcome})"
                    ),
                    degradation_reason=f"approval_{approval_outcome or 'cancelled'}",
                    started=started,
                    approval_outcome=approval_outcome,
                )

        effective_timeout = self._tool_timeout if timeout is None else timeout
        try:
            response = await self._request(
                "tools/call",
                {"name": tool.name, "arguments": call_arguments},
                effective_timeout,
            )
        except asyncio.CancelledError:
            self._breaker.release_probe()
            raise
        except TransportUnauthorizedError as exc:
            self._breaker.release_probe()
            await self._discard_transport()
            self._fail("authorization_rejected", MCPFailureKind.PERMANENT)
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="auth_failed",
                message=self._safe_error(exc),
                degradation_reason="authorization_rejected",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except MCPAuthorizationRequiredError as exc:
            self._breaker.release_probe()
            await self._discard_transport()
            self._fail(f"authorization_required:{exc.reason}", MCPFailureKind.PERMANENT)
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="auth_failed",
                message=str(exc),
                degradation_reason="authorization_required",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except (TransportTimeoutError, TimeoutError) as exc:
            self._breaker.record_failure()
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="timeout",
                message=self._safe_error(exc),
                degradation_reason="timeout",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except TransportServerError as exc:
            if exc.status >= 500:
                self._breaker.record_failure()
                return self._degraded(
                    server=self.server_name,
                    tool=tool,
                    code="server_error",
                    message=self._safe_error(exc),
                    degradation_reason=f"server_error:{exc.status}",
                    started=started,
                    approval_outcome=approval_outcome,
                    risk=tool.risk.value,
                )
            self._breaker.record_success()
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="http_error",
                message=self._safe_error(exc),
                degradation_reason=f"http_error:{exc.status}",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except (TransportClosedError, ConnectionError, OSError) as exc:
            self._breaker.release_probe()
            await self._connection_lost("connection_lost")
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="connection_lost",
                message=self._safe_error(exc),
                degradation_reason="connection_lost",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except MCPError as exc:
            self._breaker.release_probe()
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="client_error",
                message=self._safe_error(exc),
                degradation_reason="client_error",
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )
        except (
            TransportError,
            OAuthError,
            MCPError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            if _is_breaker_failure(exc):
                self._breaker.record_failure()
                _, reason = classify_failure(exc)
                return self._degraded(
                    server=self.server_name,
                    tool=tool,
                    code="server_error",
                    message=self._safe_error(exc),
                    degradation_reason=reason,
                    started=started,
                    approval_outcome=approval_outcome,
                    risk=tool.risk.value,
                )
            self._breaker.release_probe()
            permanent, reason = classify_failure(exc)
            if permanent:
                self._fail(reason, MCPFailureKind.PERMANENT)
                code = "auth_failed" if "authorization" in reason else "client_error"
                return self._degraded(
                    server=self.server_name,
                    tool=tool,
                    code=code,
                    message=self._safe_error(exc),
                    degradation_reason=reason,
                    started=started,
                    approval_outcome=approval_outcome,
                    risk=tool.risk.value,
                )
            return self._degraded(
                server=self.server_name,
                tool=tool,
                code="transport_error",
                message=self._safe_error(exc),
                degradation_reason=reason,
                started=started,
                approval_outcome=approval_outcome,
                risk=tool.risk.value,
            )

        self._breaker.record_success()
        content, structured, is_error, meta, extra = _parse_call_result(response)
        return MCPToolCallResult(
            server_name=self.server_name,
            tool_name=tool.name,
            qualified_name=tool.qualified_name,
            content=content,
            structured_content=structured,
            meta=meta,
            extra=extra,
            is_error=is_error,
            code="tool_error" if is_error else "ok",
            message=None if not is_error else "MCP server reported a tool error",
            risk=tool.risk.value,
            approval_outcome=approval_outcome,
            duration_ms=self._duration_ms(started),
        )

    async def _request_approval(
        self,
        tool: MCPToolInfo,
        arguments: Mapping[str, Any],
        *,
        session_id: str | None,
        call_id: str | None,
    ) -> str:
        service = self._approval_service
        if service is None:  # pragma: no cover - callers guard this
            return "allowed-once"
        try:
            outcome = await service.request(
                tool_name=tool.qualified_name,
                session_id=session_id or self._approval_session_id,
                call_id=call_id,
                reason=(
                    f"MCP tool {tool.name!r} on server {self.server_name!r} "
                    "advertises destructiveHint"
                ),
                operation="mcp_tool_call",
                risk=tool.risk.value,
                arguments=dict(arguments),
                timeout=self._approval_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            raise MCPApprovalError(
                f"approval service failed: {type(exc).__name__}",
                cause=exc,
            ) from exc
        return str(getattr(outcome, "value", outcome))

    # -- health -------------------------------------------------------------

    async def health_probe(self, *, timeout: float | None = None) -> MCPHealthResult:
        """Ping the server; a successful probe closes an open breaker."""
        started = self._wall_clock()
        if self._state is not MCPConnectionState.READY or self._transport is None:
            return MCPHealthResult(
                server_name=self.server_name,
                ok=False,
                state=self._state.value,
                breaker_state=self._breaker.state.value,
                detail=f"server is {self._state.value}",
                degradation_reason=f"state:{self._state.value}",
            )
        effective_timeout = self._probe_timeout if timeout is None else timeout
        try:
            await self._request("ping", {}, effective_timeout)
        except asyncio.CancelledError:
            raise
        except (
            TransportError,
            OAuthError,
            MCPError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            if _is_breaker_failure(exc):
                self._breaker.record_failure()
            else:
                self._breaker.release_probe()
                if isinstance(exc, (TransportClosedError, ConnectionError, OSError)):
                    await self._connection_lost("health_probe_failed")
            _, reason = classify_failure(exc)
            return MCPHealthResult(
                server_name=self.server_name,
                ok=False,
                state=self._state.value,
                breaker_state=self._breaker.state.value,
                latency_ms=self._duration_ms(started),
                detail=self._safe_error(exc),
                degradation_reason=reason,
            )
        self._breaker.record_success()
        return MCPHealthResult(
            server_name=self.server_name,
            ok=True,
            state=self._state.value,
            breaker_state=self._breaker.state.value,
            latency_ms=self._duration_ms(started),
        )

    # -- teardown -----------------------------------------------------------

    async def close(self) -> None:
        """Stop reconnection and release the transport. Idempotent."""
        if self._closed:
            return
        self._closed = True
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        transport, self._transport = self._transport, None
        if transport is not None:
            await self._close_transport(transport)
        self._transition(MCPConnectionState.CLOSED, reason="closed")
        log.info("mcp.client_closed", server=self.server_name)

    async def _discard_transport(self) -> None:
        """Detach and close the current transport without changing the state."""
        transport, self._transport = self._transport, None
        self._notification_bridge_installed = False
        if transport is not None:
            await self._close_transport(transport)

    async def _close_transport(self, transport: Transport) -> None:
        try:
            if self._close_timeout is None:
                await transport.close()
            else:
                await asyncio.wait_for(transport.close(), self._close_timeout)
        except asyncio.CancelledError:
            raise
        except (TransportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            self._last_cleanup_error = self._safe_error(exc)
            log.warning(
                "mcp.client_transport_close_failed",
                server=self.server_name,
                error_type=type(exc).__name__,
            )

    async def __aenter__(self) -> MCPClient:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.close()

    # -- helpers ------------------------------------------------------------

    def _record_risk(self, tool: MCPToolInfo, *, approval_required: bool) -> dict[str, Any]:
        event = {
            "server": self.server_name,
            "tool": tool.qualified_name,
            "risk": tool.risk.value,
            "read_only": tool.read_only,
            "destructive": tool.destructive,
            "approval_required": approval_required,
            "approval_outcome": None,
            "at": self._wall_clock(),
        }
        self._risk_events.append(event)
        log.info(
            "mcp.tool_risk_classified",
            server=self.server_name,
            tool=tool.qualified_name,
            risk=tool.risk.value,
            approval_required=approval_required,
        )
        return event

    def _degraded(
        self,
        *,
        server: str,
        code: str,
        message: str,
        degradation_reason: str,
        started: float,
        tool: MCPToolInfo | None = None,
        tool_name: str | None = None,
        qualified_name: str | None = None,
        approval_outcome: str | None = None,
        risk: str | None = None,
    ) -> MCPToolCallResult:
        resolved_tool = tool.name if tool is not None else (tool_name or "")
        resolved_qualified = (
            tool.qualified_name if tool is not None else (qualified_name or resolved_tool)
        )
        return MCPToolCallResult(
            server_name=server,
            tool_name=resolved_tool,
            qualified_name=resolved_qualified,
            content=({"type": "text", "text": message},),
            is_error=True,
            code=code,
            message=message,
            degradation_reason=degradation_reason,
            risk=risk if risk is not None else (tool.risk.value if tool else "unknown"),
            approval_outcome=approval_outcome,
            duration_ms=self._duration_ms(started),
        )

    def _duration_ms(self, started: float) -> int:
        return max(0, int((self._wall_clock() - started) * 1000))

    def _safe_error(self, exc: BaseException) -> str:
        status = _http_status(exc)
        text = f"{type(exc).__name__}: {exc}"
        if status is not None:
            text = f"{type(exc).__name__} (HTTP {status})"
        return self._sanitize_text(text)

    def _sanitize_text(self, text: str) -> str:
        if not text:
            return ""
        if self._auth is not None:
            secrets = sorted(self._auth.secret_values(), key=len, reverse=True)
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "[redacted]")
        try:
            from atlas.secrets_store import scrub_bare_tokens

            text = scrub_bare_tokens(text)
        except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError) as exc:
            log.debug("mcp.redaction_unavailable", error_type=type(exc).__name__)
        return text[:1000]
