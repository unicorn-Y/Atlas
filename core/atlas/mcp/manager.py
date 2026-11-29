"""Multi-server MCP manager with owner-context and account isolation.

The manager owns *specifications*, not transports: a caller injects
``client_factory`` and the returned object must satisfy :class:`McpClientProtocol`
(duck-typed; ``atlas.mcp.client`` is deliberately **not** imported here).  The
factory receives one :class:`McpConnection` containing the validated spec, the
owner context, and the resolved plaintext environment/headers.  Account
credentials are resolved immediately before connecting so a switch takes effect
on the next connection generation.

Invariants enforced here:

* lifecycle operations are serialized and idempotent (``start``/``stop``/
  ``restart``/``reload``);
* a server name is unique inside one manager/owner context; two managers with
  different contexts share no specs, accounts, subscriptions, or registration
  ledgers;
* every registry name is ``mcp__<server>__<tool>``; a collision is refused
  (default) or suffixed and reported as a structured collision, never
  overwritten;
* allow/deny filters are applied at discovery *and* at call time, deny wins;
* a visible-tool cap refuses third-party tool floods;
* stopping a server restores exactly the registry entries this manager
  registered (identity-checked) and removes its resource provider;
* status is JSON serializable and masked: env/header values never appear.

Nothing registers tools at import time.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import inspect
import json
import math
import os
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import structlog

from atlas.engine.atlas_constants import normalize_scope

from .account import McpAccountBinding, McpAccountRegistry, expand_credentials
from .manager_errors import (
    McpAccountError,
    McpCallError,
    McpError,
    McpResourceError,
    McpServerExistsError,
    McpServerNotFoundError,
    McpServerNotRunningError,
    McpServerStartError,
    McpSpecError,
    McpToolConflictError,
    McpToolDeniedError,
    McpToolFloodError,
    McpToolUnknownError,
)
from .resources import (
    McpResourceChange,
    McpResourceHub,
    json_safe,
    resource_tools,
    shared_resource_tools,
)
from .tool_result_meta import normalize_meta as _normalize_result_meta

log = structlog.get_logger()

__all__ = [
    "ClientFactory",
    "McpClientProtocol",
    "McpConnection",
    "McpManager",
    "McpOwnerContext",
    "McpServerSpec",
    "McpServerStats",
    "McpToolDescriptor",
    "McpTransport",
    "default_path_owned_by_manager",
    "register_all",
    "unregister_server",
]

_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")
_SENSITIVE_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "x-auth-token",
    }
)
_ALLOWED_COLLISION = frozenset({"refuse", "suffix"})
_OK_STATES = frozenset({"running"})

#: Managers that have claimed the process-wide default MCP startup path. The
#: legacy multi-server facade auto-connect consults this so the same
#: configured server is not spawned twice. A claim is dropped by
#: :meth:`McpManager.shutdown`, so a stopped manager never suppresses an
#: explicit legacy start in a later process phase.
_DEFAULT_PATH_OWNERS: weakref.WeakSet[Any] = weakref.WeakSet()


def default_path_owned_by_manager() -> bool:
    """True while a live manager owns the default MCP startup path."""
    for manager in list(_DEFAULT_PATH_OWNERS):
        if getattr(manager, "_default_path_claimed", False):
            return True
    return False


class McpTransport(StrEnum):
    """The transports this manager accepts."""

    STDIO = "stdio"
    SSE = "sse"
    HTTP = "http"


_TRANSPORT_ALIASES = {
    "stdio": McpTransport.STDIO,
    "sse": McpTransport.SSE,
    "http": McpTransport.HTTP,
    "streamable-http": McpTransport.HTTP,
    "streamable_http": McpTransport.HTTP,
    "streamablehttp": McpTransport.HTTP,
}


def _norm_context_part(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    looks_like_path = bool(re.match(r"^[A-Za-z]:", text)) or "/" in text or "\\" in text
    if looks_like_path:
        expanded = os.path.abspath(os.path.expanduser(text))
        return os.path.normcase(os.path.normpath(expanded))
    return text


@dataclass(frozen=True)
class McpOwnerContext:
    """The profile/workspace/owner identity a manager instance acts for.

    Two managers with different contexts are independent even when they use the
    same server name.  ``key`` is a collision-free JSON encoding used for
    credential record hashing and resource-hub namespacing.
    """

    owner: str = "local"
    profile: str | None = None
    workspace: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner.strip():
            raise McpSpecError("MCP owner context needs a non-empty owner", field="owner")
        if _CONTROL_PATTERN.search(self.owner):
            raise McpSpecError("MCP owner must not contain control characters", field="owner")
        for name in ("profile", "workspace"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise McpSpecError(
                    f"MCP owner {name} must be a non-empty string or None",
                    field=name,
                )
            if isinstance(value, str) and _CONTROL_PATTERN.search(value):
                raise McpSpecError(
                    f"MCP owner {name} must not contain control characters",
                    field=name,
                )

    @property
    def key(self) -> str:
        return json.dumps(
            [
                _norm_context_part(self.owner),
                _norm_context_part(self.profile),
                _norm_context_part(self.workspace),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def as_dict(self) -> dict[str, Any]:
        return {"owner": self.owner, "profile": self.profile, "workspace": self.workspace}

    def matches(self, other: McpOwnerContext) -> bool:
        return (
            _norm_context_part(self.owner) == _norm_context_part(other.owner)
            and _norm_context_part(self.profile) == _norm_context_part(other.profile)
            and _norm_context_part(self.workspace) == _norm_context_part(other.workspace)
        )


def _string_tuple(value: Iterable[str] | str | None, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = (value,)
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise McpSpecError(f"{field_name} must be a sequence of strings", field=field_name)
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise McpSpecError(f"{field_name} entries must be non-empty strings", field=field_name)
        result.append(item.strip())
    return tuple(result)


def _string_map(value: Mapping[str, str] | None, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise McpSpecError(f"{field_name} must be a mapping", field=field_name)
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            raise McpSpecError(f"{field_name} keys must be non-empty strings", field=field_name)
        if not isinstance(item, str):
            raise McpSpecError(
                f"{field_name} values must be strings",
                field=field_name,
                name=key,
            )
        result[key] = item
    return result


def _default_input_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}}


@dataclass
class McpServerSpec:
    """One managed MCP server.

    Exactly one transport family is valid: stdio uses ``command``/``args``/
    ``env``/``cwd``; sse/http use ``url``/``headers``.  ``allowed_tools=None``
    means "no allowlist" (every discovered tool not denied); an empty tuple is a
    deliberate deny-all.  ``denied_tools`` always wins.  ``max_tools=0`` disables
    the manager's flood cap for this server; ``None`` inherits it.
    """

    name: str
    transport: str = "stdio"
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict, repr=False)
    cwd: str | None = None
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    allowed_tools: tuple[str, ...] | None = None
    denied_tools: tuple[str, ...] = ()
    enabled: bool = True
    owner: str | None = None
    profile: str | None = None
    workspace: str | None = None
    account: str | None = None
    startup_timeout: float = 30.0
    max_tools: int | None = None
    on_collision: str = "refuse"
    expose_resources: bool = True
    #: Keep this server's tools resident in every model-facing catalog instead
    #: of letting them age out of the pruned tool set. This is ZCode's
    #: ``alwaysLoad`` semantics: the operator asserts the toolset is core.
    always_load: bool = False
    #: Optional MCP protocol version pin (``"2025-06-18"``, ``"2026-07-28"``,
    #: ...). ``None`` keeps the client default; a configured value is sent in
    #: ``initialize`` and is the only generation negotiation Atlas performs
    #: without a probe.
    protocol_version: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME_PATTERN.fullmatch(self.name):
            raise McpSpecError(
                "MCP server name must match [A-Za-z0-9][A-Za-z0-9_-]* (max 64 chars)",
                field="name",
                value=repr(self.name),
            )
        if "__" in self.name:
            raise McpSpecError(
                'MCP server name must not contain "__": it would make the '
                "mcp__<server>__<tool> namespace ambiguous",
                field="name",
                value=self.name,
            )
        normalized = _TRANSPORT_ALIASES.get(str(self.transport).strip().lower())
        if normalized is None:
            raise McpSpecError(
                'transport must be "stdio", "sse", or "http"',
                field="transport",
                value=str(self.transport),
            )
        self.transport = normalized.value

        if not isinstance(self.command, str):
            raise McpSpecError("command must be a string", field="command")
        if not isinstance(self.url, str):
            raise McpSpecError("url must be a string", field="url")
        if self.cwd is not None and not isinstance(self.cwd, str):
            raise McpSpecError("cwd must be a string or None", field="cwd")
        if self.args is None:
            self.args = ()
        elif isinstance(self.args, str) or not isinstance(self.args, (list, tuple, set, frozenset)):
            raise McpSpecError("args must be a sequence of strings", field="args")
        self.args = tuple(self.args)
        if any(not isinstance(item, str) for item in self.args):
            raise McpSpecError("args entries must be strings", field="args")
        self.env = _string_map(self.env, "env")
        self.headers = _string_map(self.headers, "headers")
        self.allowed_tools = (
            None
            if self.allowed_tools is None
            else _string_tuple(self.allowed_tools, "allowed_tools")
        )
        self.denied_tools = _string_tuple(self.denied_tools, "denied_tools")

        if normalized is McpTransport.STDIO:
            if not self.command.strip():
                raise McpSpecError('a stdio server requires "command"', field="command")
            if self.url:
                raise McpSpecError('"url" is not a stdio field', field="url")
            if self.headers:
                raise McpSpecError('"headers" is not a stdio field', field="headers")
        else:
            if not self.url.strip():
                raise McpSpecError(f'a {normalized.value} server requires "url"', field="url")
            parsed = urlsplit(self.url)
            try:
                parsed.port
            except ValueError as exc:
                raise McpSpecError("url has an invalid port", field="url", value=self.url) from exc
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise McpSpecError(
                    "url must be an absolute http(s) URL",
                    field="url",
                    value=self.url,
                )
            if self.command:
                raise McpSpecError(
                    f'"command" is not a {normalized.value} field',
                    field="command",
                )
            if self.args:
                raise McpSpecError(f'"args" is not a {normalized.value} field', field="args")
            if self.env:
                raise McpSpecError(f'"env" is not a {normalized.value} field', field="env")
            if self.cwd:
                raise McpSpecError(f'"cwd" is not a {normalized.value} field', field="cwd")

        if not isinstance(self.enabled, bool):
            raise McpSpecError("enabled must be a boolean", field="enabled")
        if not isinstance(self.expose_resources, bool):
            raise McpSpecError("expose_resources must be a boolean", field="expose_resources")
        if not isinstance(self.always_load, bool):
            raise McpSpecError("always_load must be a boolean", field="always_load")
        for name in ("owner", "profile", "workspace", "account", "protocol_version"):
            value = getattr(self, name)
            if value is not None and (
                not isinstance(value, str) or not value.strip() or _CONTROL_PATTERN.search(value)
            ):
                raise McpSpecError(
                    f"{name} must be a non-empty control-free string or None",
                    field=name,
                )
        if self.protocol_version is not None:
            self.protocol_version = self.protocol_version.strip()
            if len(self.protocol_version) > 64:
                raise McpSpecError(
                    "protocol_version must be at most 64 characters", field="protocol_version",
                )
        if (
            isinstance(self.startup_timeout, bool)
            or not isinstance(self.startup_timeout, (int, float))
            or not math.isfinite(float(self.startup_timeout))
            or float(self.startup_timeout) <= 0
        ):
            raise McpSpecError(
                "startup_timeout must be a positive finite number", field="startup_timeout"
            )
        self.startup_timeout = float(self.startup_timeout)
        if self.max_tools is not None:
            if (
                isinstance(self.max_tools, bool)
                or not isinstance(self.max_tools, int)
                or self.max_tools < 0
            ):
                raise McpSpecError(
                    "max_tools must be a non-negative integer or None", field="max_tools"
                )
        self.on_collision = str(self.on_collision).strip().lower()
        if self.on_collision not in _ALLOWED_COLLISION:
            raise McpSpecError('on_collision must be "refuse" or "suffix"', field="on_collision")

    def __repr__(self) -> str:  # never echo env/header values
        return (
            f"McpServerSpec(name={self.name!r}, transport={self.transport!r}, "
            f"enabled={self.enabled!r})"
        )

    def effective_max_tools(self, default: int) -> int:
        if self.max_tools is None:
            return default
        return self.max_tools

    @property
    def tool_allow(self) -> tuple[str, ...] | None:
        """DSH-compatible alias for :attr:`allowed_tools`."""
        return self.allowed_tools

    @property
    def tool_deny(self) -> tuple[str, ...]:
        """DSH-compatible alias for :attr:`denied_tools`."""
        return self.denied_tools

    def public_config(self) -> dict[str, Any]:
        """Safe configuration summary: values of env/headers are omitted."""
        url = ""
        if self.url:
            parsed = urlsplit(self.url)
            try:
                port_number = parsed.port
            except ValueError:
                port_number = None
            host = parsed.hostname or ""
            port = f":{port_number}" if port_number else ""
            url = f"{parsed.scheme}://{host}{port}" if parsed.scheme else "[configured]"
        return {
            "transport": self.transport,
            "command": self.command,
            "args_count": len(self.args),
            "cwd": self.cwd,
            "url": url,
            "env_keys": sorted(self.env),
            "header_keys": sorted(self.headers),
            "allowed_tools": None if self.allowed_tools is None else list(self.allowed_tools),
            "denied_tools": list(self.denied_tools),
            "enabled": self.enabled,
            "profile": self.profile,
            "workspace": self.workspace,
            "account": self.account,
            "startup_timeout": self.startup_timeout,
            "max_tools": self.max_tools,
            "on_collision": self.on_collision,
            "expose_resources": self.expose_resources,
            "always_load": self.always_load,
            "protocol_version": self.protocol_version,
        }


@dataclass(frozen=True)
class McpToolDescriptor:
    """A discovered MCP tool, normalized without losing its raw name."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=_default_input_schema)
    read_only: bool = False
    #: Raw ``tools/list`` ``_meta``. MCP Apps tools declare their static page
    #: in ``_meta.ui.resourceUri``; registration projects this into the
    #: output contract so ``tool.completed`` carries
    #: ``output_contract.presentation_meta``.
    meta: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "read_only": self.read_only,
            "parameters": self.input_schema,
            **({"_meta": dict(self.meta)} if self.meta else {}),
        }


@dataclass
class McpServerStats:
    """Per-server health counters; every field is JSON serializable."""

    calls: int = 0
    failures: int = 0
    denied_calls: int = 0
    connect_failures: int = 0
    registrations: int = 0
    resource_calls: int = 0
    resource_failures: int = 0
    last_error: str | None = None
    last_error_code: str | None = None
    last_call_at: float | None = None
    last_error_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "failures": self.failures,
            "denied_calls": self.denied_calls,
            "connect_failures": self.connect_failures,
            "registrations": self.registrations,
            "resource_calls": self.resource_calls,
            "resource_failures": self.resource_failures,
            "last_error": self.last_error,
            "last_error_code": self.last_error_code,
            "last_call_at": self.last_call_at,
            "last_error_at": self.last_error_at,
        }


@dataclass(frozen=True)
class McpConnection:
    """Everything a client factory needs for one connection generation.

    ``env`` and ``headers`` are plaintext and excluded from ``repr``.  ``secrets``
    is the exact set the manager scrubs from diagnostics for this generation.
    """

    server: McpServerSpec
    context: McpOwnerContext
    env: Mapping[str, str] = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    account: McpAccountBinding | None = None
    secrets: frozenset[str] = field(default=frozenset(), repr=False)

    @property
    def name(self) -> str:
        return self.server.name

    @property
    def transport(self) -> str:
        return self.server.transport

    def as_dict(self) -> dict[str, Any]:
        return {
            "server": self.server.name,
            "transport": self.server.transport,
            "context": self.context.as_dict(),
            "account": None if self.account is None else self.account.account,
            "env_keys": sorted(self.env),
            "header_keys": sorted(self.headers),
        }


@runtime_checkable
class McpClientProtocol(Protocol):
    """The duck-typed contract between this manager and a live MCP connection.

    Canonical methods (W6-1's ``atlas.mcp.client.MCPClient`` should expose them):

    ``async connect()``
        Establish the transport/session.  The manager also accepts ``start()``.
    ``async close()`` / ``stop()``
        Release the transport.  Must be safe to call once after a failed connect.
    ``async list_tools()``
        Return a list/``{"tools": [...]}``/object with ``tools`` whose entries
        expose ``name``, ``description``, and ``inputSchema`` (or
        ``input_schema``/``parameters``); ``annotations.readOnlyHint`` is honored.
    ``async call_tool(name, arguments)``
        Invoke a bare MCP tool name with a mapping of arguments.
    ``async list_resources(cursor=None)``
    ``async list_resource_templates(cursor=None)``
    ``async read_resource(uri)``
        Resource operations for the per-server resource tools.  A client created
        for one server need not accept a server argument; clients shaped like
        the legacy fleet-shaped ``MCPClient`` (``server_name`` first) are adapted.
    ``set_resource_change_handler(callback)`` (optional)
        Install a callback invoked as ``callback(uri_or_None)`` when the server
        reports ``notifications/resources/updated`` (or list-changed with
        ``None``).  ``on_resource_change`` is accepted as an alias.

    Any method may be a normal function returning an awaitable or a plain value;
    the manager awaits only awaitables.  No import of ``atlas.mcp.client`` is
    performed by this module, so W6-1 can land concurrently.
    """

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def list_tools(self) -> Any: ...

    async def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any: ...

    async def list_resources(self, cursor: str | None = None) -> Any: ...

    async def list_resource_templates(self, cursor: str | None = None) -> Any: ...

    async def read_resource(self, uri: str) -> Any: ...


ClientFactory = Callable[[McpConnection], "McpClientProtocol | Awaitable[McpClientProtocol]"]


@dataclass
class _ServerRecord:
    spec: McpServerSpec
    state: str = "stopped"
    client: Any | None = None
    connection: McpConnection | None = None
    tools: dict[str, McpToolDescriptor] = field(default_factory=dict)
    visible: dict[str, McpToolDescriptor] = field(default_factory=dict)
    registered: dict[str, Any] = field(default_factory=dict)
    registered_raw: dict[str, str] = field(default_factory=dict)
    resource_registered: dict[str, Any] = field(default_factory=dict)
    stats: McpServerStats = field(default_factory=McpServerStats)
    collisions: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    registration_error: dict[str, Any] | None = None
    denied_count: int = 0
    invalid_tools: int = 0
    generation: int = 0
    secrets: frozenset[str] = field(default=frozenset(), repr=False)
    resource_handler_bound: bool = False


def _rule_matches(rule: str, server: str, tool: str) -> bool:
    """Match one allow/deny rule without interpreting unexpected syntax.

    Supported forms: ``*``, ``<server>``, ``<server>__*``, ``<server>__<tool>``,
    a raw tool glob (``read_*``), and a qualified glob.
    """
    rule = rule.strip()
    if not rule:
        return False
    if rule == "*" or rule == server or rule == f"{server}__*":
        return True
    if rule == f"{server}__{tool}" or rule == tool:
        return True
    if any(char in rule for char in "*?["):
        return fnmatch.fnmatchcase(tool, rule) or fnmatch.fnmatchcase(f"{server}__{tool}", rule)
    return False


def _tool_allowed(spec: McpServerSpec, tool: str) -> tuple[bool, str | None]:
    """Apply deny-first filtering; the second element names the refusal reason."""
    for rule in spec.denied_tools:
        if _rule_matches(rule, spec.name, tool):
            return False, "deny_rule"
    if spec.allowed_tools is None:
        return True, None
    for rule in spec.allowed_tools:
        if _rule_matches(rule, spec.name, tool):
            return True, None
    return False, "not_allowed"


async def _await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _params_of(method: Callable[..., Any]) -> Mapping[str, inspect.Parameter] | None:
    try:
        return inspect.signature(method).parameters
    except (TypeError, ValueError):
        return None


def _takes_any(params: Mapping[str, inspect.Parameter] | None) -> bool:
    if not params:
        return False
    return any(
        parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in params.values()
    )


def _descriptor_from(item: Any) -> McpToolDescriptor | None:
    name = item.get("name") if isinstance(item, Mapping) else getattr(item, "name", None)
    if not isinstance(name, str) or not name.strip():
        return None
    if isinstance(item, Mapping):
        description = item.get("description", "")
        schema = item.get("inputSchema", item.get("input_schema", item.get("parameters")))
        annotations = item.get("annotations")
        meta = item.get("_meta", item.get("meta"))
    else:
        description = getattr(item, "description", "")
        schema = getattr(item, "input_schema", None)
        if schema is None:
            schema = getattr(item, "inputSchema", None)
        if schema is None:
            schema = getattr(item, "parameters", None)
        annotations = getattr(item, "annotations", None)
        meta = getattr(item, "meta", None)
        if meta is None:
            meta = getattr(item, "_meta", None)
    if not isinstance(schema, Mapping):
        schema = _default_input_schema()
    else:
        schema = dict(schema)
        if "type" not in schema and isinstance(schema.get("parameters"), Mapping):
            schema = dict(schema["parameters"])
    read_only = False
    if isinstance(annotations, Mapping):
        read_only = annotations.get("readOnlyHint") is True
    elif annotations is not None:
        read_only = getattr(annotations, "readOnlyHint", False) is True
    elif getattr(item, "read_only", False) is True:
        read_only = True
    return McpToolDescriptor(
        name=name,
        description=str(description or ""),
        input_schema=schema,
        read_only=read_only,
        meta=_normalize_result_meta(meta) or {},
    )


def _scrub(text: str, secrets: Iterable[str]) -> str:
    scrubbed = str(text)
    for secret in sorted(
        {item for item in secrets if isinstance(item, str) and item}, key=len, reverse=True
    ):
        scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed[:800]


def _scrub_payload(payload: Any, secrets: Iterable[str]) -> Any:
    secret_set = tuple(secrets)
    if isinstance(payload, str):
        return _scrub(payload, secret_set)
    if isinstance(payload, Mapping):
        return {str(key): _scrub_payload(value, secret_set) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [_scrub_payload(value, secret_set) for value in payload]
    return payload


class McpManager:
    """Owns N server specifications and their live connection generations.

    Construction is synchronous; lifecycle methods are async and serialized by
    one lock.  One manager acts for exactly one :class:`McpOwnerContext`.
    """

    def __init__(
        self,
        client_factory: ClientFactory,
        *,
        context: McpOwnerContext | None = None,
        account_registry: McpAccountRegistry | None = None,
        credential_store: Any | None = None,
        credential_resolver: Callable[[str], Any] | None = None,
        max_tools: int = 256,
        strict_credentials: bool = True,
    ) -> None:
        if not callable(client_factory):
            raise McpSpecError("client_factory must be callable", field="client_factory")
        if isinstance(max_tools, bool) or not isinstance(max_tools, int) or max_tools < 0:
            raise McpSpecError(
                "max_tools must be a non-negative integer (0 disables the cap)",
                field="max_tools",
            )
        self._context = context or McpOwnerContext()
        if account_registry is not None:
            self._assert_account_context(account_registry)
        if (
            account_registry is None
            and credential_store is not None
            and all(
                callable(getattr(credential_store, method, None))
                for method in ("read_record", "modify_record", "delete_record", "list_records")
            )
        ):
            account_registry = McpAccountRegistry(
                credential_store,
                context=self._context.key,
            )
        self._accounts = account_registry
        self._client_factory = client_factory
        self._max_tools = max_tools
        self._strict_credentials = bool(strict_credentials)
        if credential_resolver is None and account_registry is not None:
            credential_resolver = account_registry.resolve_reference
        if credential_resolver is None and credential_store is not None:
            resolver = getattr(credential_store, "resolve", None)
            if callable(resolver):
                credential_resolver = resolver
        self._credential_resolver = credential_resolver
        self._servers: dict[str, _ServerRecord] = {}
        # One lock per server, not one manager-wide lock: start_all() connects
        # independent servers concurrently, and a slow/absent third-party server
        # must not serialize every healthy one behind it. Operations that touch
        # a single record (start/stop/restart/reload/refresh/account) only need
        # that record's lock; the shared registry mutations they perform are
        # synchronous, so the event loop interleaves them atomically.
        self._server_locks: dict[str, asyncio.Lock] = {}
        self.resources = McpResourceHub(context=self._context.key)
        self._registry: Any | None = None
        self._registry_scope: str | None = None
        self._shared_resources_enabled = False
        self._shared_entries: dict[str, Any] = {}
        self._shared_error: dict[str, Any] | None = None
        # Manager-wide notification sink. Per-server subscribers stay on the
        # resource hub; this callback receives every change so the production
        # startup can forward MCP pushes into the Atlas event stream without
        # subscribing to each server/URI pair.
        self._resource_change_handler: Callable[[McpResourceChange], Any] | None = None
        self._resource_handler_tasks: set[asyncio.Task[Any]] = set()
        # W8-2: set by ``atlas.mcp.startup`` once this manager owns the
        # configured ``tools.servers`` table, so the legacy client's default
        # auto-connect does not spawn every server a second time.
        self._default_path_claimed = False

    # ---- immutable surface ------------------------------------------------

    @property
    def context(self) -> McpOwnerContext:
        return self._context

    @property
    def accounts(self) -> McpAccountRegistry | None:
        return self._accounts

    def _assert_account_context(self, registry: McpAccountRegistry) -> None:
        default_manager = self._context == McpOwnerContext()
        if registry.context != self._context.key and not (
            default_manager and registry.context == "default"
        ):
            raise McpAccountError(
                "account registry context does not match this manager context",
                manager_context=self._context.key,
                registry_context=registry.context,
            )

    def attach_account_registry(
        self,
        registry: McpAccountRegistry,
    ) -> McpAccountRegistry:
        """Attach an account registry after construction (idempotent).

        Returns the same registry; a different registry on an already-attached
        manager is refused instead of silently replacing the credential source.
        """
        if not isinstance(registry, McpAccountRegistry):
            raise McpAccountError(
                "attach_account_registry requires an McpAccountRegistry",
                reason="invalid_registry",
            )
        self._assert_account_context(registry)
        if self._accounts is not None and self._accounts is not registry:
            raise McpAccountError(
                "an account registry is already attached",
                manager_context=self._context.key,
            )
        self._accounts = registry
        if self._credential_resolver is None:
            self._credential_resolver = registry.resolve_reference
        return registry

    def attach_credential_store(self, store: Any) -> McpAccountRegistry:
        """Create and attach an account registry over ``store`` for this context."""
        registry = McpAccountRegistry(store, context=self._context.key)
        return self.attach_account_registry(registry)

    # ---- specifications ---------------------------------------------------

    def _check_spec_context(self, spec: McpServerSpec) -> None:
        for name in ("owner", "profile", "workspace"):
            value = getattr(spec, name)
            if value is None:
                continue
            if _norm_context_part(value) != _norm_context_part(getattr(self._context, name)):
                raise McpSpecError(
                    f'server "{spec.name}" belongs to a different owner context',
                    field=name,
                    server=spec.name,
                    value=value,
                    manager_context=self._context.key,
                )

    def add_server(self, spec: McpServerSpec, *, replace_existing: bool = False) -> McpServerSpec:
        """Validate and add a spec without connecting.

        A live record cannot be replaced synchronously; use
        :meth:`reload_server` for that.
        """
        if not isinstance(spec, McpServerSpec):
            raise McpSpecError("spec must be an McpServerSpec", field="spec")
        self._check_spec_context(spec)
        existing = self._servers.get(spec.name)
        if existing is not None:
            if not replace_existing:
                raise McpServerExistsError(
                    f'MCP server "{spec.name}" already exists in this manager',
                    server=spec.name,
                )
            if existing.state in {"starting", "running", "stopping"}:
                raise McpSpecError(
                    f'server "{spec.name}" is live; reload_server() is required',
                    server=spec.name,
                    state=existing.state,
                )
        record = _ServerRecord(spec=spec, state="disabled" if not spec.enabled else "stopped")
        self._servers[spec.name] = record
        return spec

    def get_server(self, name: str) -> McpServerSpec | None:
        record = self._servers.get(name)
        return None if record is None else record.spec

    def client_for(self, name: str) -> Any | None:
        """The live client of one server, or ``None`` when it is not connected.

        Read-only accessor for compatibility projections (the legacy HTTP
        surface) that must forward resource calls without owning a connection.
        """
        record = self._servers.get(name)
        return None if record is None else record.client

    def visible_tools_for(self, name: str) -> dict[str, McpToolDescriptor]:
        """Tools this server exposes after allow/deny filtering, by raw name."""
        record = self._servers.get(name)
        if record is None:
            return {}
        return dict(record.visible)

    def list_servers(self) -> tuple[str, ...]:
        return tuple(self._servers)

    # ---- default-path ownership ------------------------------------------

    def claim_default_path(self) -> None:
        """Declare that this manager owns the configured ``tools.servers``.

        Called by the production auto-mount before it connects anything. From
        this point the legacy multi-server facade skips its own
        auto-connect (explicit ``connect_server``/``start(connect_configured=
        True)`` still works), which is what removes the double child-process
        startup.
        """
        self._default_path_claimed = True
        _DEFAULT_PATH_OWNERS.add(self)

    @property
    def default_path_claimed(self) -> bool:
        return bool(self._default_path_claimed)

    def release_default_path(self) -> None:
        """Give the default path back (shutdown already does this)."""
        self._default_path_claimed = False
        _DEFAULT_PATH_OWNERS.discard(self)

    def _require(self, name: str) -> _ServerRecord:
        record = self._servers.get(name)
        if record is None:
            raise McpServerNotFoundError(f'unknown MCP server "{name}"', server=name)
        return record

    def _require_running(self, name: str) -> _ServerRecord:
        record = self._require(name)
        if record.state != "running" or record.client is None:
            raise McpServerNotRunningError(
                f'MCP server "{name}" is not running',
                server=name,
                state=record.state,
            )
        return record

    # ---- connection construction ------------------------------------------

    def _connection(self, record: _ServerRecord) -> McpConnection:
        spec = record.spec
        resolver = self._credential_resolver
        env, env_secrets = expand_credentials(
            spec.env,
            resolver,
            strict=self._strict_credentials,
        )
        headers, header_secrets = expand_credentials(
            spec.headers,
            resolver,
            strict=self._strict_credentials,
        )
        secrets: set[str] = set(env_secrets) | set(header_secrets)
        for key, value in env.items():
            if _SENSITIVE_ENV.search(key) and value:
                secrets.add(value)
        for key, value in headers.items():
            if (key.lower() in _SENSITIVE_HEADERS or _SENSITIVE_ENV.search(key)) and value:
                secrets.add(value)
                # "Authorization: Bearer <token>" must also scrub the bare token.
                parts = value.split()
                if len(parts) > 1 and parts[-1]:
                    secrets.add(parts[-1])

        binding: McpAccountBinding | None = None
        if self._accounts is not None:
            binding = self._accounts.active(spec.name)
            if spec.account is not None:
                if binding is None:
                    raise McpAccountError(
                        f'server "{spec.name}" requires account "{spec.account}" but none is bound',
                        server=spec.name,
                        account=spec.account,
                    )
                if binding.account != spec.account:
                    raise McpAccountError(
                        f'server "{spec.name}" is bound to a different account',
                        server=spec.name,
                        expected=spec.account,
                        active=binding.account,
                    )
            account_env = self._accounts.resolve_env(spec.name)
            for key, value in account_env.items():
                env[key] = value
                if value:
                    secrets.add(value)
            account_headers = self._accounts.resolve_headers(spec.name)
            if account_headers and spec.transport == "stdio":
                raise McpAccountError(
                    f'server "{spec.name}" binds an HTTP credential header but uses stdio',
                    server=spec.name,
                    header=sorted(account_headers)[0],
                )
            for key, value in account_headers.items():
                headers[key] = value
                if value:
                    secrets.add(value)
                    parts = value.split()
                    if len(parts) > 1 and parts[-1]:
                        secrets.add(parts[-1])
        elif spec.account is not None:
            raise McpAccountError(
                f'server "{spec.name}" declares account "{spec.account}" but '
                "no account registry is attached",
                server=spec.name,
                account=spec.account,
            )

        resolved = copy.copy(spec)
        # The Wave 6 client reads stdio `env` from the spec object it receives.
        # Hand it the expanded copy, never the manager's template-bearing spec.
        resolved.env = dict(env) if spec.transport == "stdio" else {}
        resolved.headers = dict(headers)
        return McpConnection(
            server=resolved,
            context=self._context,
            env=env,
            headers=headers,
            account=binding,
            secrets=frozenset(secrets),
        )

    # ---- lifecycle ---------------------------------------------------------

    def _lock_for(self, name: str) -> asyncio.Lock:
        """Return the lifecycle lock for one server (created on first use)."""
        lock = self._server_locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._server_locks[name] = lock
        return lock

    async def start_server(self, name: str) -> dict[str, Any]:
        """Connect, discover, filter, and register one server.

        Idempotent for a running server; a disabled server reports ``disabled``
        without connecting.
        """
        async with self._lock_for(name):
            return await self._start_locked(self._require(name))

    async def start_all(self, *, max_concurrency: int = 8) -> dict[str, dict[str, Any]]:
        """Start every configured server concurrently, bounded by *max_concurrency*.

        A failing server no longer prevents the servers after it from starting;
        the first failure is re-raised after every attempt has settled, which
        keeps the previous fail-loud contract without the serial head-of-line
        blocking.
        """
        names = list(self._servers)
        if not names:
            return {}
        try:
            limit = int(max_concurrency)
        except (TypeError, ValueError):
            limit = 8
        limit = max(1, min(32, limit))
        semaphore = asyncio.Semaphore(limit)

        async def start_one(name: str) -> dict[str, Any]:
            async with semaphore:
                return await self.start_server(name)

        gates = await asyncio.gather(
            *(start_one(name) for name in names), return_exceptions=True,
        )
        result: dict[str, dict[str, Any]] = {}
        first_error: BaseException | None = None
        for name, gate in zip(names, gates):
            if isinstance(gate, BaseException):
                if isinstance(gate, asyncio.CancelledError):
                    raise gate
                if first_error is None:
                    first_error = gate
                continue
            result[name] = gate
        if first_error is not None:
            raise first_error
        return result

    async def start(self, name: str) -> dict[str, Any]:
        """Alias for :meth:`start_server`."""
        return await self.start_server(name)

    async def stop(self, name: str) -> dict[str, Any]:
        """Alias for :meth:`stop_server`."""
        return await self.stop_server(name)

    async def restart(self, name: str) -> dict[str, Any]:
        """Alias for :meth:`restart_server`."""
        return await self.restart_server(name)

    async def reload(
        self,
        name: str,
        spec: McpServerSpec | None = None,
    ) -> dict[str, Any]:
        """Alias for :meth:`reload_server`."""
        return await self.reload_server(name, spec)

    async def _start_locked(self, record: _ServerRecord) -> dict[str, Any]:
        spec = record.spec
        if not spec.enabled:
            if record.client is not None:
                return await self._stop_locked(record)
            record.state = "disabled"
            self._unregister_record(record)
            self.resources.unregister(spec.name, context=self._context.key)
            self._sync_shared_tools()
            return self._status_for(record)
        if record.state == "running" and record.client is not None:
            if (
                self._registry is not None
                and not record.registered
                and not record.resource_registered
            ):
                self._register_record(record)
                self._sync_shared_tools()
            return self._status_for(record)
        if record.client is not None:
            await self._stop_client_locked(record)
        record.state = "starting"
        record.error = None
        record.registration_error = None
        record.collisions = []
        record.denied_count = 0
        record.invalid_tools = 0
        try:
            connection = self._connection(record)
            record.connection = connection
            record.secrets = connection.secrets
            client = await _await(self._client_factory(connection))
            record.client = client
            await self._connect_client(client)
            await self._bind_resource_handler(record, client)
            await self._bind_tool_change_handler(record, client)
            tools, invalid = await self._discover_tools(spec.name, client)
            record.tools = tools
            record.invalid_tools = invalid
            visible: dict[str, McpToolDescriptor] = {}
            denied = 0
            for tool_name, descriptor in tools.items():
                allowed, _reason = _tool_allowed(spec, tool_name)
                if allowed:
                    visible[tool_name] = descriptor
                else:
                    denied += 1
            limit = spec.effective_max_tools(self._max_tools)
            if limit and len(visible) > limit:
                raise McpToolFloodError(
                    f'MCP server "{spec.name}" exposes too many tools',
                    server=spec.name,
                    visible=len(visible),
                    limit=limit,
                )
            record.visible = visible
            record.denied_count = denied
            self.resources.unregister(spec.name, context=self._context.key)
            self.resources.register(
                spec.name,
                _ResourceProviderAdapter(self, spec.name, client),
                context=self._context.key,
            )
            record.generation += 1
            if self._registry is not None:
                self._register_record(record)
            record.state = "running"
            record.stats.registrations += 1
            self._sync_shared_tools()
            return self._status_for(record)
        except Exception as exc:
            record.stats.connect_failures += 1
            record.state = "failed"
            wrapped = self._wrap_start_error(spec.name, exc)
            record.error = self._error_payload(record, wrapped)
            self._unregister_record(record)
            self.resources.unregister(spec.name, context=self._context.key)
            await self._stop_client_locked(record)
            record.state = "failed"
            record.secrets = frozenset()
            self._sync_shared_tools()
            if wrapped is exc:
                raise
            raise wrapped from exc

    async def stop_server(self, name: str) -> dict[str, Any]:
        """Disconnect one server and remove its tools/providers; idempotent."""
        async with self._lock_for(name):
            return await self._stop_locked(self._require(name))

    async def _stop_locked(self, record: _ServerRecord) -> dict[str, Any]:
        spec = record.spec
        if record.client is None and record.state in {"stopped", "disabled", "failed"}:
            record.state = "disabled" if not spec.enabled else "stopped"
            record.error = None
            record.registration_error = None
            self._unregister_record(record)
            self.resources.unregister(spec.name, context=self._context.key)
            self._sync_shared_tools()
            return self._status_for(record)
        record.state = "stopping"
        self._unregister_record(record)
        self.resources.unregister(spec.name, context=self._context.key)
        cleanup_error = await self._stop_client_locked(record)
        record.tools.clear()
        record.visible.clear()
        record.denied_count = 0
        record.invalid_tools = 0
        record.secrets = frozenset()
        record.state = "disabled" if not spec.enabled else "stopped"
        if cleanup_error is not None:
            record.error = {"code": "mcp.cleanup_failed", "message": cleanup_error}
            record.stats.last_error = cleanup_error
            record.stats.last_error_code = "mcp.cleanup_failed"
        else:
            record.error = None
        self._sync_shared_tools()
        return self._status_for(record)

    async def _stop_client_locked(self, record: _ServerRecord) -> str | None:
        client = record.client
        if client is None:
            record.connection = None
            return None
        try:
            method = getattr(client, "close", None) or getattr(client, "stop", None)
            if not callable(method):
                raise RuntimeError("client has no close()/stop() method")
            await _await(method())
            return None
        except (McpError, OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:  # third-party cleanup boundary
            return self._safe_error(record, exc)
        finally:
            record.client = None
            record.connection = None
            record.resource_handler_bound = False

    async def restart_server(self, name: str) -> dict[str, Any]:
        """Stop (if live) and start one server from its current spec."""
        async with self._lock_for(name):
            record = self._require(name)
            await self._stop_locked(record)
            return await self._start_locked(record)

    async def reload_server(
        self,
        name: str,
        spec: McpServerSpec | None = None,
    ) -> dict[str, Any]:
        """Hot-reload one server: replace the spec, then reconnect if it was live."""
        async with self._lock_for(name):
            record = self._require(name)
            next_spec = record.spec if spec is None else spec
            if not isinstance(next_spec, McpServerSpec):
                raise McpSpecError("spec must be an McpServerSpec", field="spec")
            if next_spec.name != name:
                raise McpSpecError(
                    "reload spec name must match the server being reloaded",
                    server=name,
                    spec_name=next_spec.name,
                )
            self._check_spec_context(next_spec)
            was_live = record.state in {"running", "starting", "failed"}
            was_disabled = record.state == "disabled"
            await self._stop_locked(record)
            record.spec = next_spec
            record.collisions = []
            record.registration_error = None
            if next_spec.enabled and (was_live or was_disabled):
                return await self._start_locked(record)
            record.state = "disabled" if not next_spec.enabled else "stopped"
            return self._status_for(record)

    async def remove_server(self, name: str) -> McpServerSpec:
        """Stop and forget a server; its tools and resources are unregistered."""
        async with self._lock_for(name):
            record = self._require(name)
            await self._stop_locked(record)
            self._servers.pop(name, None)
            return record.spec

    async def stop_all(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for name in list(self._servers):
            result[name] = await self.stop_server(name)
        return result

    async def shutdown(self) -> None:
        """Stop every server; safe to call more than once."""
        self.release_default_path()
        await self.stop_all()

    async def refresh_tools(self, name: str) -> dict[str, Any]:
        """Re-discover one running server's tools and rebuild its registrations."""
        async with self._lock_for(name):
            record = self._require_running(name)
            tools, invalid = await self._discover_tools(name, record.client)
            visible: dict[str, McpToolDescriptor] = {}
            denied = 0
            for tool_name, descriptor in tools.items():
                allowed, _reason = _tool_allowed(record.spec, tool_name)
                if allowed:
                    visible[tool_name] = descriptor
                else:
                    denied += 1
            limit = record.spec.effective_max_tools(self._max_tools)
            if limit and len(visible) > limit:
                raise McpToolFloodError(
                    f'MCP server "{name}" exposes too many tools',
                    server=name,
                    visible=len(visible),
                    limit=limit,
                )
            record.tools = tools
            record.visible = visible
            record.denied_count = denied
            record.invalid_tools = invalid
            record.collisions = []
            if self._registry is not None:
                self._register_record(record)
                record.stats.registrations += 1
            self._sync_shared_tools()
            return self._status_for(record)

    # ---- client adaptation -------------------------------------------------

    async def _connect_client(self, client: Any) -> None:
        method = getattr(client, "connect", None) or getattr(client, "start", None)
        if not callable(method):
            raise RuntimeError("client has no connect()/start() method")
        await _await(method())

    async def _discover_tools(
        self,
        server: str,
        client: Any,
    ) -> tuple[dict[str, McpToolDescriptor], int]:
        method = getattr(client, "list_tools", None)
        if not callable(method):
            raise RuntimeError("client has no list_tools() method")
        result = await _await(method())
        if isinstance(result, Mapping):
            candidate = result.get("tools")
            raw = candidate if isinstance(candidate, (list, tuple)) else []
        elif isinstance(result, (list, tuple)):
            raw = result
        else:
            raw = getattr(result, "tools", [])
        if raw is None:
            raw = []
        if not isinstance(raw, (list, tuple)):
            raw = list(raw)
        tools: dict[str, McpToolDescriptor] = {}
        invalid = 0
        for item in raw:
            descriptor = _descriptor_from(item)
            if descriptor is None:
                invalid += 1
                continue
            if any(char.isspace() for char in descriptor.name) or _CONTROL_PATTERN.search(
                descriptor.name
            ):
                invalid += 1
                continue
            if descriptor.name in tools:
                invalid += 1
                continue
            tools[descriptor.name] = descriptor
        return tools, invalid

    async def _client_call(self, client: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        method = getattr(client, "call_tool", None)
        if not callable(method):
            raise RuntimeError("client has no call_tool() method")
        return await _await(method(tool, dict(arguments)))

    async def _client_list_resources(
        self,
        client: Any,
        server: str,
        cursor: str | None,
    ) -> Any:
        method = getattr(client, "list_resources", None)
        if not callable(method):
            raise RuntimeError("client has no list_resources() method")
        params = _params_of(method)
        has_server = bool(params and ({"server_name", "server"} & set(params)))
        accepts_cursor = bool(params and "cursor" in params) or _takes_any(params)
        kwargs: dict[str, Any] = {}
        args: list[Any] = [server] if has_server else []
        if cursor is not None and accepts_cursor:
            kwargs["cursor"] = cursor
        return await _await(method(*args, **kwargs))

    async def _client_list_templates(
        self,
        client: Any,
        server: str,
        cursor: str | None,
    ) -> Any:
        method = getattr(client, "list_resource_templates", None)
        if not callable(method):
            raise RuntimeError("client has no list_resource_templates() method")
        params = _params_of(method)
        has_server = bool(params and ({"server_name", "server"} & set(params)))
        accepts_cursor = bool(params and "cursor" in params) or _takes_any(params)
        kwargs: dict[str, Any] = {}
        args: list[Any] = [server] if has_server else []
        if cursor is not None and accepts_cursor:
            kwargs["cursor"] = cursor
        return await _await(method(*args, **kwargs))

    async def _client_read_resource(self, client: Any, server: str, uri: str) -> Any:
        method = getattr(client, "read_resource", None)
        if not callable(method):
            raise RuntimeError("client has no read_resource() method")
        params = _params_of(method)
        has_server = bool(params and ({"server_name", "server"} & set(params)))
        args: list[Any] = [server, uri] if has_server else [uri]
        return await _await(method(*args))

    async def _bind_resource_handler(self, record: _ServerRecord, client: Any) -> None:
        setters = [client]
        # The production adapter wraps MCPClient and intentionally exposes only
        # the call surface; the notification hook lives on the inner client.
        inner = getattr(client, "client", None)
        if inner is not None:
            setters.append(inner)
        setter = None
        for candidate in setters:
            setter = getattr(candidate, "set_resource_change_handler", None)
            if not callable(setter):
                setter = getattr(candidate, "on_resource_change", None)
            if callable(setter):
                break
        if not callable(setter):
            return
        server = record.spec.name

        def changed(*args: Any) -> None:
            candidate = args[-1] if args else None
            self._on_client_resource_change(
                server, candidate if isinstance(candidate, str) else None
            )

        try:
            await _await(setter(changed))
            record.resource_handler_bound = True
        except (AttributeError, TypeError, RuntimeError, ValueError, OSError, ImportError):  # optional notification hook
            record.resource_handler_bound = False

    async def _bind_tool_change_handler(self, record: _ServerRecord, client: Any) -> None:
        """Refresh this server's catalog after ``tools/list_changed``.

        The callback returns immediately: the actual re-discovery runs as a
        background task so a chatty server cannot stall its notification
        channel. Re-entrancy is serialised by the per-server lock in
        :meth:`refresh_tools`.
        """
        setters = [client]
        inner = getattr(client, "client", None)
        if inner is not None:
            setters.append(inner)
        setter = None
        for candidate in setters:
            setter = getattr(candidate, "set_tool_change_handler", None)
            if callable(setter):
                break
        if not callable(setter):
            return
        server = record.spec.name

        def changed() -> None:
            async def refresh() -> None:
                try:
                    await self.refresh_tools(server)
                except (McpError, OSError, ValueError, RuntimeError) as exc:
                    log.warning(
                        "mcp.tool_list_changed_refresh_failed",
                        server=server,
                        error_type=type(exc).__name__,
                    )

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            asyncio.ensure_future(refresh())

        try:
            await _await(setter(changed))
        except (AttributeError, TypeError, RuntimeError, ValueError, OSError, ImportError):  # optional hook
            pass

    # ---- filtering and registration ---------------------------------------

    @staticmethod
    def _entry_snapshot(registry: Any, name: str, scope: str | None) -> Any | None:
        snapshot = getattr(registry, "snapshot_registration", None)
        if callable(snapshot):
            return snapshot(name, scope=scope)
        getter = getattr(registry, "get_entry", None)
        return getter(name, scope=scope) if callable(getter) else None

    @staticmethod
    def _entry_visible(registry: Any, name: str, scope: str | None) -> Any | None:
        getter = getattr(registry, "get_entry", None)
        if callable(getter):
            return getter(name, scope=scope)
        return McpManager._entry_snapshot(registry, name, scope)

    def _name_available(self, registry: Any, scope: str | None, name: str) -> bool:
        return (
            self._entry_visible(registry, name, scope) is None
            and self._entry_snapshot(registry, name, scope) is None
        )

    def _allocate_name(
        self,
        registry: Any,
        scope: str | None,
        base: str,
        reserved: set[str],
        policy: str,
        *,
        kind: str,
        server: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        if base not in reserved and self._name_available(registry, scope, base):
            reserved.add(base)
            return base, None
        if policy == "refuse":
            existing = self._entry_visible(registry, scope, base)
            raise McpToolConflictError(
                f'tool "{base}" is already registered by another owner; refusing to overwrite it',
                tool=base,
                server=server,
                kind=kind,
                reason="name_taken",
                existing_toolset=getattr(existing, "toolset", None),
            )
        index = 2
        while f"{base}__{index}" in reserved or not self._name_available(
            registry,
            scope,
            f"{base}__{index}",
        ):
            index += 1
        chosen = f"{base}__{index}"
        reserved.add(chosen)
        return chosen, {
            "kind": kind,
            "requested": base,
            "registered": chosen,
            "reason": "name_taken",
        }

    def _tool_handler(self, server: str, raw_tool: str) -> Callable[..., Awaitable[Any]]:
        async def handler(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> Any:
            result = await self.call_tool(server, raw_tool, arguments)
            if isinstance(result, str):
                return result
            if (
                isinstance(result, Mapping)
                and result.get("_multimodal") is True
                and isinstance(result.get("content"), list)
            ):
                return dict(result)
            return json.dumps(json_safe(result), ensure_ascii=False)

        return handler

    def _resource_tool_handler(
        self,
        server: str,
        operation: str,
    ) -> Callable[..., Awaitable[str]]:
        async def handler(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
            args = dict(arguments or {})
            if operation == "list_resources":
                payload = await self.list_resources(server, cursor=args.get("cursor"))
            elif operation == "list_resource_templates":
                payload = await self.list_resource_templates(server, cursor=args.get("cursor"))
            elif operation == "read_resource":
                uri = args.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    raise McpResourceError(
                        "uri is required",
                        server=server,
                        field="uri",
                    )
                payload = await self.read_resource(server, uri)
            else:  # pragma: no cover - closed operation set
                raise McpResourceError("unknown resource operation", operation=operation)
            return json.dumps(json_safe(payload), ensure_ascii=False)

        return handler

    def _shared_tool_handler(self, name: str) -> Callable[..., Awaitable[str]]:
        async def handler(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
            args = dict(arguments or {})
            server = args.get("server")
            if not isinstance(server, str) or not server:
                raise McpResourceError("server is required", field="server")
            if name == "list_mcp_resources":
                payload = await self.list_resources(server, cursor=args.get("cursor"))
            elif name == "list_mcp_resource_templates":
                payload = await self.list_resource_templates(server, cursor=args.get("cursor"))
            elif name == "read_mcp_resource":
                uri = args.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    raise McpResourceError("uri is required", server=server, field="uri")
                payload = await self.read_resource(server, uri)
            else:  # pragma: no cover - closed tool set
                raise McpResourceError("unknown shared resource tool", tool=name)
            return json.dumps(json_safe(payload), ensure_ascii=False)

        return handler

    def _register_record(self, record: _ServerRecord) -> list[str]:
        registry = self._registry
        scope = self._registry_scope
        if registry is None:
            return []
        if record.registered and self._tracked_current(registry, scope, record.registered):
            return sorted(record.registered) + sorted(record.resource_registered)
        self._unregister_record(record)
        spec = record.spec
        reserved: set[str] = set()
        prepared: list[tuple[str, str, McpToolDescriptor, Callable[..., Any]]] = []
        for raw_name, descriptor in record.visible.items():
            base = f"mcp__{spec.name}__{raw_name}"
            chosen, collision = self._allocate_name(
                registry,
                scope,
                base,
                reserved,
                spec.on_collision,
                kind="tool",
                server=spec.name,
            )
            if collision is not None:
                record.collisions.append(collision)
            handler = self._tool_handler(spec.name, raw_name)
            prepared.append((chosen, raw_name, descriptor, handler))

        entries: dict[str, Any] = {}
        try:
            for chosen, raw_name, descriptor, handler in prepared:
                schema = {
                    "description": descriptor.description,
                    "parameters": descriptor.input_schema,
                }
                registry.register(
                    chosen,
                    f"mcp-{spec.name}",
                    schema,
                    handler,
                    is_async=True,
                    description=descriptor.description,
                    scope=scope,
                    presentation_meta=dict(descriptor.meta) or None,
                )
                entry = self._entry_snapshot(registry, chosen, scope)
                if entry is None or getattr(entry, "handler", None) is not handler:
                    raise McpToolConflictError(
                        f'tool "{chosen}" could not be registered; another owner kept the slot',
                        tool=chosen,
                        reason="registration_refused",
                    )
                entries[chosen] = entry
        except Exception:
            self._restore_entries(registry, scope, entries)
            raise

        record.registered = entries
        record.registered_raw = {
            chosen: raw_name for (chosen, raw_name, _descriptor, _handler) in prepared
        }
        if spec.expose_resources:
            self._register_resource_record(record, reserved, registry, scope)
        return sorted(record.registered) + sorted(record.resource_registered)

    def _register_resource_record(
        self,
        record: _ServerRecord,
        reserved: set[str],
        registry: Any,
        scope: str | None,
    ) -> None:
        spec = record.spec
        definitions = resource_tools(self.resources, spec.name)
        operations = ("list_resources", "list_resource_templates", "read_resource")
        entries: dict[str, Any] = {}
        for definition, operation in zip(definitions, operations):
            try:
                chosen, collision = self._allocate_name(
                    registry,
                    scope,
                    definition.name,
                    reserved,
                    spec.on_collision,
                    kind="resource",
                    server=spec.name,
                )
            except McpToolConflictError as exc:
                # Resource tools are auxiliary: an actual MCP tool may legitimately
                # occupy the same name.  Report it and keep the server's tools.
                record.collisions.append(
                    {
                        "kind": "resource",
                        "requested": definition.name,
                        "reason": "name_taken",
                        "skipped": True,
                        "error": exc.as_dict(),
                    }
                )
                continue
            if collision is not None:
                record.collisions.append(collision)
            handler = self._resource_tool_handler(spec.name, operation)
            schema = {
                "description": definition.description,
                "parameters": definition.schema["parameters"],
            }
            try:
                registry.register(
                    chosen,
                    f"mcp-{spec.name}",
                    schema,
                    handler,
                    is_async=True,
                    description=definition.description,
                    scope=scope,
                )
                entry = self._entry_snapshot(registry, chosen, scope)
                if entry is None or getattr(entry, "handler", None) is not handler:
                    raise McpToolConflictError(
                        f'tool "{chosen}" could not be registered; another owner kept the slot',
                        tool=chosen,
                        reason="registration_refused",
                    )
            except McpToolConflictError as exc:
                self._restore_entries(registry, scope, entries)
                entries.clear()
                record.collisions.append(
                    {
                        "kind": "resource",
                        "requested": definition.name,
                        "reason": "registration_refused",
                        "skipped": True,
                        "error": exc.as_dict(),
                    }
                )
                continue
            entries[chosen] = entry
        record.resource_registered = entries

    def _tracked_current(
        self, registry: Any, scope: str | None, entries: Mapping[str, Any]
    ) -> bool:
        for name, entry in entries.items():
            if self._entry_snapshot(registry, name, scope) is not entry:
                return False
        return True

    def _restore_entries(
        self,
        registry: Any,
        scope: str | None,
        entries: Mapping[str, Any],
    ) -> list[str]:
        removed: list[str] = []
        restore = getattr(registry, "restore_registration", None)
        for name, entry in entries.items():
            if self._entry_snapshot(registry, name, scope) is not entry:
                continue
            if callable(restore):
                if restore(name, entry, None, scope=scope):
                    removed.append(name)
            else:
                deregister = getattr(registry, "deregister", None)
                if callable(deregister):
                    deregister(name, scope=scope)
                    removed.append(name)
        return removed

    def _unregister_record(
        self,
        record: _ServerRecord,
        *,
        registry: Any | None = None,
        scope: str | None = None,
    ) -> list[str]:
        target = self._registry if registry is None else registry
        resolved_scope = (
            self._registry_scope if (scope is None and target is self._registry) else scope
        )
        if target is None:
            record.registered.clear()
            record.registered_raw.clear()
            record.resource_registered.clear()
            return []
        entries = {**record.registered, **record.resource_registered}
        removed = self._restore_entries(target, resolved_scope, entries)
        if target is self._registry:
            record.registered.clear()
            record.registered_raw.clear()
            record.resource_registered.clear()
        return sorted(removed)

    # ---- registry helpers --------------------------------------------------

    def register_all(
        self,
        registry: Any,
        *,
        scope: str | None = None,
        include_shared_resources: bool = True,
    ) -> dict[str, list[str]]:
        """Register every running server's tools/resources into ``registry``.

        ``scope`` defaults to the manager's workspace/profile path, so two
        managers acting for different profiles register the same server name in
        separate registry overlays without a caller-supplied scope.  A manager
        with neither workspace nor profile uses the global slot.

        Future successful starts also register automatically.  A conflict raises
        :class:`McpToolConflictError` (or another structured error) and leaves
        earlier registrations in this call tracked and removable.
        """
        if not hasattr(registry, "register"):
            raise McpSpecError("registry must expose register()", field="registry")
        effective_scope = (
            scope if scope is not None else (self._context.workspace or self._context.profile)
        )
        if self._registry is not None and (
            registry is not self._registry
            or normalize_scope(effective_scope) != self._registry_scope
        ):
            for record in self._servers.values():
                self._unregister_record(
                    record,
                    registry=self._registry,
                    scope=self._registry_scope,
                )
            if self._shared_entries:
                self._restore_entries(self._registry, self._registry_scope, self._shared_entries)
            self._shared_entries = {}
            self._shared_error = None
        self._registry = registry
        self._registry_scope = normalize_scope(effective_scope)
        self._shared_resources_enabled = bool(include_shared_resources)
        result: dict[str, list[str]] = {}
        for name, record in self._servers.items():
            if record.state != "running":
                continue
            try:
                result[name] = self._register_record(record)
                record.registration_error = None
            except McpError as exc:
                record.registration_error = _scrub_payload(exc.as_dict(), record.secrets)
                record.stats.last_error = self._safe_error(record, exc)
                record.stats.last_error_code = exc.code
                self._sync_shared_tools()
                raise
        self._sync_shared_tools()
        return result

    def unregister_server(
        self,
        registry: Any,
        name: str,
        *,
        scope: str | None = None,
    ) -> list[str]:
        """Remove this manager's registrations for one server; no connection change."""
        record = self._require(name)
        if scope is None and registry is self._registry:
            resolved_scope = self._registry_scope
        else:
            resolved_scope = normalize_scope(scope)
        removed = self._unregister_record(record, registry=registry, scope=resolved_scope)
        if registry is self._registry and resolved_scope == self._registry_scope:
            self._sync_shared_tools()
        return removed

    def unregister_all(
        self,
        registry: Any,
        *,
        scope: str | None = None,
    ) -> dict[str, list[str]]:
        return {
            name: self.unregister_server(registry, name, scope=scope)
            for name in list(self._servers)
        }

    def _sync_shared_tools(self) -> None:
        registry = self._registry
        scope = self._registry_scope
        running_resource_servers = [
            record
            for record in self._servers.values()
            if record.state == "running" and record.spec.expose_resources
        ]
        should_exist = (
            registry is not None
            and self._shared_resources_enabled
            and bool(running_resource_servers)
        )
        if not should_exist:
            if registry is not None and self._shared_entries:
                self._restore_entries(registry, scope, self._shared_entries)
            self._shared_entries = {}
            if registry is None or not self._shared_resources_enabled:
                self._shared_error = None
            return
        if self._shared_entries and self._tracked_current(registry, scope, self._shared_entries):
            return
        if self._shared_entries:
            self._restore_entries(registry, scope, self._shared_entries)
            self._shared_entries = {}
        reserved: set[str] = set()
        entries: dict[str, Any] = {}
        try:
            for definition in shared_resource_tools(self.resources):
                chosen, _collision = self._allocate_name(
                    registry,
                    scope,
                    definition.name,
                    reserved,
                    "refuse",
                    kind="shared",
                )
                handler = self._shared_tool_handler(definition.name)
                schema = {
                    "description": definition.description,
                    "parameters": definition.schema["parameters"],
                }
                registry.register(
                    chosen,
                    "mcp-resources",
                    schema,
                    handler,
                    is_async=True,
                    description=definition.description,
                    scope=scope,
                )
                entry = self._entry_snapshot(registry, chosen, scope)
                if entry is None or getattr(entry, "handler", None) is not handler:
                    raise McpToolConflictError(
                        f'tool "{chosen}" could not be registered; another owner kept the slot',
                        tool=chosen,
                        reason="registration_refused",
                    )
                entries[chosen] = entry
        except (McpError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError) as exc:  # shared tools are auxiliary
            self._restore_entries(registry, scope, entries)
            self._shared_entries = {}
            wrapped = (
                exc
                if isinstance(exc, McpError)
                else McpToolConflictError(
                    "shared MCP resource tools could not be registered",
                    reason="registration_failed",
                    cause_type=type(exc).__name__,
                )
            )
            self._shared_error = wrapped.as_dict()
            return
        self._shared_entries = entries
        self._shared_error = None

    # ---- calls and resources ----------------------------------------------

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> Any:
        """Call one discovered tool after re-checking the server's filter.

        The registry handler uses this path, so a tool denied after discovery is
        still refused here.  A transport failure becomes a structured
        :class:`McpCallError`; no exception text is echoed (it may contain a
        credential the third-party server knows).
        """
        record = self._require_running(server)
        if not isinstance(tool, str) or not tool:
            raise McpToolUnknownError("tool name must be a non-empty string", server=server)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, Mapping):
            raise McpCallError(
                f'tool "{tool}" arguments must be a mapping',
                server=server,
                tool=tool,
                reason="invalid_arguments",
            )
        descriptor = record.tools.get(tool)
        if descriptor is None:
            raise McpToolUnknownError(
                f'MCP server "{server}" has no tool "{tool}"',
                server=server,
                tool=tool,
            )
        allowed, reason = _tool_allowed(record.spec, tool)
        if not allowed:
            record.stats.denied_calls += 1
            raise McpToolDeniedError(
                f'tool "{server}__{tool}" is filtered out by this server\'s rules',
                server=server,
                tool=tool,
                reason=reason or "filtered",
            )
        record.stats.calls += 1
        record.stats.last_call_at = time.time()
        try:
            result = await self._client_call(record.client, tool, dict(arguments))
        except Exception as exc:  # noqa: BLE001 - third-party call boundary
            message = self._safe_error(record, exc)
            record.stats.failures += 1
            record.stats.last_error = message
            record.stats.last_error_code = "mcp.call_failed"
            record.stats.last_error_at = time.time()
            raise McpCallError(
                f'tool "{server}__{tool}" failed',
                server=server,
                tool=tool,
                cause_type=type(exc).__name__,
            ) from exc
        error_flag = False
        if isinstance(result, Mapping):
            error_flag = bool(result.get("is_error") or result.get("isError"))
        else:
            error_flag = bool(
                getattr(result, "is_error", False) or getattr(result, "isError", False)
            )
        if error_flag:
            record.stats.failures += 1
            record.stats.last_error_code = "mcp.tool_result_error"
            record.stats.last_error_at = time.time()
            record.stats.last_error = _scrub(
                f'tool "{server}__{tool}" returned is_error',
                record.secrets,
            )
        return result

    async def _resource_call(
        self,
        record: _ServerRecord,
        operation: str,
        call: Callable[[], Awaitable[Any]],
    ) -> Any:
        record.stats.resource_calls += 1
        try:
            return await call()
        except Exception as exc:
            record.stats.resource_failures += 1
            wrapped = (
                exc
                if isinstance(exc, McpError)
                else McpResourceError(
                    f'resource operation "{operation}" failed on server "{record.spec.name}"',
                    server=record.spec.name,
                    operation=operation,
                    cause_type=type(exc).__name__,
                )
            )
            message = self._safe_error(record, wrapped)
            record.stats.last_error = message
            record.stats.last_error_code = getattr(wrapped, "code", "mcp.resource_failed")
            record.stats.last_error_at = time.time()
            if wrapped is exc:
                raise
            raise wrapped from exc

    async def list_resources(self, server: str, cursor: str | None = None) -> dict[str, Any]:
        record = self._require_running(server)
        if cursor is not None and not isinstance(cursor, str):
            raise McpResourceError("cursor must be a string", server=server, field="cursor")
        return await self._resource_call(
            record,
            "list_resources",
            lambda: self.resources.list_resources(server, cursor=cursor),
        )

    async def list_resource_templates(
        self,
        server: str,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        record = self._require_running(server)
        if cursor is not None and not isinstance(cursor, str):
            raise McpResourceError("cursor must be a string", server=server, field="cursor")
        return await self._resource_call(
            record,
            "list_resource_templates",
            lambda: self.resources.list_resource_templates(server, cursor=cursor),
        )

    async def read_resource(self, server: str, uri: str) -> dict[str, Any]:
        record = self._require_running(server)
        if not isinstance(uri, str) or not uri.strip():
            raise McpResourceError("uri is required", server=server, field="uri")
        return await self._resource_call(
            record,
            "read_resource",
            lambda: self.resources.read_resource(server, uri),
        )

    def subscribe_resource(
        self,
        server: str,
        uri: str | None,
        callback: Callable[[McpResourceChange], Any],
    ) -> Callable[[], None]:
        """Subscribe to server resource changes; returns an idempotent disposer."""
        self._require_running(server)
        return self.resources.subscribe(server, uri, callback, context=self._context.key)

    @property
    def resource_change_handler(self) -> Callable[[McpResourceChange], Any] | None:
        return self._resource_change_handler

    def set_resource_change_handler(
        self,
        handler: Callable[[McpResourceChange], Any] | None,
    ) -> Callable[[McpResourceChange], Any] | None:
        """Install the manager-wide resource change sink.

        The callback is invoked for every server push after per-URI hub
        subscribers, and may be sync or async. Passing ``None`` clears it.
        This complements :meth:`subscribe_resource`: the startup composition
        root uses it to bridge all servers into the Atlas event stream, while
        UI/tests keep using per-URI subscriptions.
        """
        if handler is not None and not callable(handler):
            raise TypeError("resource change handler must be callable")
        self._resource_change_handler = handler
        return handler

    async def notify_resource_changed(
        self,
        server: str,
        uri: str | None = None,
        payload: Any = None,
    ) -> int:
        """Deliver one change notification to subscribers; returns delivery count."""
        return await self.resources.notify_change(
            server,
            uri,
            payload=payload,
            context=self._context.key,
        )

    def _on_client_resource_change(self, server: str, uri: str | None) -> None:
        record = self._servers.get(server)
        if record is None or record.state != "running":
            return
        handler = self._resource_change_handler
        if handler is not None:
            change = McpResourceChange(server=server, uri=uri)
            try:
                result = handler(change)
            except (McpError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):  # sink ownership boundary
                log.warning(
                    "mcp.resource_change_handler_failed",
                    server=server,
                    error_type="callback_raised",
                )
            else:
                if inspect.isawaitable(result):
                    try:
                        task = asyncio.ensure_future(result)
                    except (RuntimeError, TypeError):
                        closer = getattr(result, "close", None)
                        if callable(closer):
                            closer()
                    else:
                        self._resource_handler_tasks.add(task)
                        task.add_done_callback(self._settle_resource_task)
        self.resources.notify_change_nowait(server, uri, context=self._context.key)

    def _settle_resource_task(self, task: asyncio.Task[Any]) -> None:
        self._resource_handler_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def wait_for_resource_handlers(self) -> None:
        """Await async manager-level sink callbacks (deterministic tests)."""
        while self._resource_handler_tasks:
            await asyncio.gather(*list(self._resource_handler_tasks), return_exceptions=True)

    async def wait_for_resource_notifications(self) -> None:
        """Drain notifications scheduled by client callbacks (deterministic tests)."""
        await self.resources.wait_for_notifications()

    # ---- accounts ----------------------------------------------------------

    async def bind_account(
        self,
        server: str,
        account: str,
        *,
        env: Mapping[str, str] | None = None,
        api_key: str | None = None,
        api_key_env: str | None = None,
        api_key_header: str | None = None,
        label: str = "",
        profile: str | None = None,
        workspace: str | None = None,
    ) -> McpAccountBinding:
        """Bind/switch an account, then reconnect a live server with the new set."""
        if self._accounts is None:
            raise McpAccountError(
                "no account registry is attached to this manager",
                server=server,
            )
        async with self._lock_for(server):
            record = self._require(server)
            if record.spec.account is not None and record.spec.account != account:
                raise McpAccountError(
                    f'server "{server}" declares account "{record.spec.account}"',
                    server=server,
                    requested=account,
                    declared=record.spec.account,
                )
            binding = self._accounts.bind(
                server,
                account,
                env=env,
                api_key=api_key,
                api_key_env=api_key_env,
                api_key_header=api_key_header,
                label=label,
                profile=profile if profile is not None else record.spec.profile,
                workspace=workspace if workspace is not None else record.spec.workspace,
            )
            if record.state == "running":
                await self._stop_locked(record)
                await self._start_locked(record)
            return binding

    async def switch_account(self, server: str, account: str, **kwargs: Any) -> McpAccountBinding:
        return await self.bind_account(server, account, **kwargs)

    async def revoke_account(
        self,
        server: str,
        *,
        account: str | None = None,
    ) -> McpAccountBinding | None:
        """Revoke a binding/credential set and restart a live server without it.

        A restart refusal is recorded in the server status rather than raised:
        revocation itself must remain possible even when the account was the only
        thing the spec could connect with.
        """
        if self._accounts is None:
            raise McpAccountError(
                "no account registry is attached to this manager",
                server=server,
            )
        async with self._lock_for(server):
            record = self._require(server)
            binding = self._accounts.revoke(server, account=account)
            if record.state == "running" and binding is not None:
                await self._stop_locked(record)
                try:
                    await self._start_locked(record)
                except (McpError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError):  # status retains the refusal
                    pass
            return binding

    # ---- status ------------------------------------------------------------

    def status_for(self, name: str) -> dict[str, Any]:
        return self._status_for(self._require(name))

    @staticmethod
    def _cached_tool_names(record: _ServerRecord) -> list[str]:
        """Names from the client's persisted catalog, live during an outage.

        The manager never invents tools: this only surfaces what the client
        already read from its schema cache, so a reconnecting server keeps its
        tool list visible instead of flapping to zero.
        """

        client = record.client
        if client is None:
            return []
        getter = getattr(client, "cached_tools", None)
        if not callable(getter):
            inner = getattr(client, "client", None)
            getter = getattr(inner, "cached_tools", None)
        if not callable(getter):
            return []
        try:
            rows = getter()
        except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
            return []
        names: list[str] = []
        if isinstance(rows, Mapping):
            rows = rows.get("tools", [])
        for item in rows if isinstance(rows, (list, tuple)) else []:
            name = item.get("name") if isinstance(item, Mapping) else getattr(item, "name", None)
            if isinstance(name, str) and name.strip():
                names.append(name)
        return sorted(dict.fromkeys(names))

    def _status_for(self, record: _ServerRecord) -> dict[str, Any]:
        spec = record.spec
        account: dict[str, Any] | None = None
        if self._accounts is not None:
            try:
                account = self._accounts.describe(spec.name)
            except (McpError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:  # status must stay renderable
                account = {
                    "server": spec.name,
                    "bound": False,
                    "context": self._context.key,
                    "error": "account_unavailable",
                    "cause_type": type(exc).__name__,
                }
        stats = record.stats.as_dict()
        client_state = None
        negotiated_protocol = None
        if record.client is not None:
            reported = getattr(record.client, "state", None)
            if not isinstance(reported, str):
                inner = getattr(record.client, "client", None)
                reported = getattr(inner, "state", None)
            if isinstance(reported, str):
                client_state = reported
            inner_client = getattr(record.client, "client", record.client)
            client_status = getattr(inner_client, "status", None)
            negotiated = getattr(client_status, "negotiated_protocol_version", None)
            if isinstance(negotiated, str) and negotiated:
                negotiated_protocol = negotiated
        stats["registered"] = len(record.registered)
        stats["registered_count"] = stats["registered"]
        stats["resource_registered"] = len(record.resource_registered)
        stats["tool_count"] = len(record.tools)
        stats["visible"] = len(record.visible)
        return {
            "name": spec.name,
            "state": record.state,
            "client_state": client_state,
            "enabled": spec.enabled,
            "transport": spec.transport,
            "context": self._context.as_dict(),
            "generation": record.generation,
            "tools": sorted(record.tools),
            "visible_tools": sorted(record.visible),
            "registered_tools": sorted(record.registered_raw),
            "resource_tools": sorted(record.resource_registered),
            "always_load": spec.always_load,
            "protocol_version": spec.protocol_version,
            "negotiated_protocol_version": negotiated_protocol,
            "tool_details": [
                {
                    "name": tool,
                    "qualified_name": f"mcp__{spec.name}__{tool}",
                    "always_load": spec.always_load,
                    "read_only": bool(getattr(record.tools.get(tool), "read_only", False)),
                    "description": str(getattr(record.tools.get(tool), "description", "") or "")[:500],
                }
                for tool in sorted(record.tools)
            ],
            "cached_tools": self._cached_tool_names(record),
            "tool_count": len(record.tools),
            "visible_count": len(record.visible),
            "registered_count": len(record.registered),
            "resource_registered_count": len(record.resource_registered),
            "denied_count": record.denied_count,
            "invalid_tool_count": record.invalid_tools,
            "collisions": list(record.collisions),
            "stats": stats,
            "account": account,
            "error": record.error,
            "registration_error": record.registration_error,
            "last_error": None if record.error is None else record.error.get("message"),
            "resource_change_handler": record.resource_handler_bound,
            "config": spec.public_config(),
        }

    def status(self) -> dict[str, Any]:
        """JSON-serializable snapshot for the API layer (no plaintext secrets)."""
        accounts: list[dict[str, Any]] = []
        if self._accounts is not None:
            try:
                accounts = self._accounts.describe_all()
            except (McpError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):  # status must stay serializable
                accounts = []
        return {
            "context": self._context.as_dict(),
            "servers": [self._status_for(record) for record in self._servers.values()],
            "accounts": accounts,
            "shared_resource_tools": sorted(self._shared_entries),
            "shared_resource_error": self._shared_error,
            "registry_attached": self._registry is not None,
            "registry_scope": self._registry_scope,
        }

    def health(self) -> dict[str, dict[str, Any]]:
        """Per-server registration/call counters, keyed by server name."""
        return {name: self._status_for(record)["stats"] for name, record in self._servers.items()}

    # ---- diagnostics -------------------------------------------------------

    def _safe_error(self, record: _ServerRecord, exc: BaseException) -> str:
        return _scrub(f"{type(exc).__name__}: {exc}", record.secrets)

    def _wrap_start_error(self, server: str, exc: Exception) -> Exception:
        if isinstance(exc, McpError):
            return exc
        return McpServerStartError(
            f'MCP server "{server}" failed to start',
            server=server,
            cause_type=type(exc).__name__,
        )

    def _error_payload(
        self,
        record: _ServerRecord,
        exc: Exception,
    ) -> dict[str, Any]:
        if isinstance(exc, McpError):
            payload: dict[str, Any] = exc.as_dict()
        else:
            payload = self._wrap_start_error(record.spec.name, exc).as_dict()
        payload = _scrub_payload(payload, record.secrets)
        record.stats.last_error = str(payload.get("message") or "")
        record.stats.last_error_code = str(payload.get("code") or "mcp.error")
        record.stats.last_error_at = time.time()
        return payload


def register_all(
    manager: McpManager,
    registry: Any,
    *,
    scope: str | None = None,
    include_shared_resources: bool = True,
) -> dict[str, list[str]]:
    """Module-level form of :meth:`McpManager.register_all`."""
    return manager.register_all(
        registry,
        scope=scope,
        include_shared_resources=include_shared_resources,
    )


def unregister_server(
    manager: McpManager,
    registry: Any,
    name: str,
    *,
    scope: str | None = None,
) -> list[str]:
    """Module-level form of :meth:`McpManager.unregister_server`."""
    return manager.unregister_server(registry, name, scope=scope)


class _ResourceProviderAdapter:
    """Binds one live client to its server name for the resource hub.

    A client created for one server may omit the server argument entirely; a
    fleet-shaped legacy client expects it first.
    :meth:`McpManager._client_*` detects and supplies it.
    """

    __slots__ = ("_manager", "_server", "_client")

    def __init__(self, manager: McpManager, server: str, client: Any) -> None:
        self._manager = manager
        self._server = server
        self._client = client

    async def list_resources(self, cursor: str | None = None) -> Any:
        return await self._manager._client_list_resources(self._client, self._server, cursor)

    async def list_resource_templates(self, cursor: str | None = None) -> Any:
        return await self._manager._client_list_templates(self._client, self._server, cursor)

    async def read_resource(self, uri: str) -> Any:
        return await self._manager._client_read_resource(self._client, self._server, uri)
