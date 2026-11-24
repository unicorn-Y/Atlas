"""MCP resource providers, change subscriptions, and registry tool bridge.

Resources belong to a live MCP connection, so this module is transport-free: a
connection registers itself as an :class:`McpResourceProvider`; the hub
normalizes ``resources/list``, ``resources/templates/list`` and
``resources/read`` results, fans server notifications out to subscribers, and
offers model-facing tool definitions.

Tool names always live under the server namespace:
``mcp__<server>__list_resources``, ``mcp__<server>__list_resource_templates``,
and ``mcp__<server>__read_resource``.  The DSH-style shared tools
(``list_mcp_resources``, ...) are also available; both families are opt-in
helpers and nothing is registered at import time.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .manager_errors import (
    McpResourceError,
    McpResourceUnavailableError,
    McpToolConflictError,
)

__all__ = [
    "McpResourceChange",
    "McpResourceHub",
    "McpResourceProvider",
    "McpResourceTool",
    "register_resource_tools",
    "register_shared_resource_tools",
    "resource_tools",
    "shared_resource_tools",
    "unregister_tool_names",
    "json_safe",
]

_MAX_JSON_DEPTH = 24


@runtime_checkable
class McpResourceProvider(Protocol):
    """One connection's resource operations.

    Every method is optional at the protocol level: a hub reports a structured
    ``mcp.resource_unavailable`` refusal when the connection does not implement
    the requested operation.  Methods return mappings or SDK objects shaped like
    ``{"resources": [...], "nextCursor": ...}``,
    ``{"resourceTemplates": [...], "nextCursor": ...}``, or
    ``{"contents": [...]}``.
    """

    async def list_resources(self, cursor: str | None = None) -> Any: ...

    async def list_resource_templates(self, cursor: str | None = None) -> Any: ...

    async def read_resource(self, uri: str) -> Any: ...


@dataclass(frozen=True)
class McpResourceChange:
    """One delivered change notification."""

    server: str
    uri: str | None
    payload: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {"server": self.server, "uri": self.uri, "payload": _json_safe(self.payload)}


@dataclass(frozen=True)
class McpResourceTool:
    """A model-facing tool definition owned by the manager/resources layer."""

    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[..., Awaitable[str]]


@dataclass
class _ProviderSlot:
    server: str
    context: str
    provider: Any
    subscriptions: dict[str | None, list[Callable[[McpResourceChange], Any]]] = field(
        default_factory=dict,
    )


def _get(source: Any, *names: str, default: Any = None) -> Any:
    """Read the first present field from a mapping or an SDK object."""
    if source is None:
        return default
    if isinstance(source, Mapping):
        for name in names:
            if name in source:
                return source[name]
        return default
    for name in names:
        if hasattr(source, name):
            return getattr(source, name)
    return default


def _json_safe(value: Any, _depth: int = 0) -> Any:
    """Convert SDK values into JSON-serializable data without inventing fields."""
    if _depth > _MAX_JSON_DEPTH:
        return "[depth-limited]"
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item, _depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_json_safe(item, _depth + 1) for item in items]
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        return _json_safe(dumper(), _depth + 1)
    as_dict = getattr(value, "to_dict", None)
    if callable(as_dict):
        return _json_safe(as_dict(), _depth + 1)
    slots = getattr(value, "__dict__", None)
    if isinstance(slots, dict) and slots:
        return {
            str(key): _json_safe(item, _depth + 1)
            for key, item in slots.items()
            if not str(key).startswith("_")
        }
    return str(value)


def json_safe(value: Any) -> Any:
    """Public wrapper around the SDK-to-JSON normalizer used by tool handlers."""
    return _json_safe(value)


def _unwrap_server_result(result: Any, server: str) -> Any:
    """Unwrap ``{server: {...}}`` responses from clients that model one fleet."""
    if isinstance(result, Mapping):
        inner = result.get(server)
        if isinstance(inner, Mapping) and (
            "resources" in inner or "resourceTemplates" in inner or "contents" in inner
        ):
            return inner
    return result


def _normalise_resource(item: Any) -> dict[str, Any]:
    return {
        "uri": str(_get(item, "uri", default="") or ""),
        "name": str(_get(item, "name", default="") or ""),
        "title": _get(item, "title", default=None),
        "description": _get(item, "description", default=None),
        "mimeType": _get(item, "mimeType", "mime_type", default=None),
    }


def _normalise_template(item: Any) -> dict[str, Any]:
    return {
        "uriTemplate": str(_get(item, "uriTemplate", "uri_template", default="") or ""),
        "name": str(_get(item, "name", default="") or ""),
        "title": _get(item, "title", default=None),
        "description": _get(item, "description", default=None),
        "mimeType": _get(item, "mimeType", "mime_type", default=None),
    }


def _normalise_content(item: Any) -> dict[str, Any]:
    content: dict[str, Any] = {
        "uri": str(_get(item, "uri", default="") or ""),
        "mimeType": _get(item, "mimeType", "mime_type", default=None),
    }
    text = _get(item, "text", default=None)
    blob = _get(item, "blob", default=None)
    if text is not None:
        content["text"] = str(text)
    elif blob is not None:
        content["blob"] = (
            base64.b64encode(blob).decode("ascii") if isinstance(blob, bytes) else str(blob)
        )
    else:
        content["data"] = _json_safe(_get(item, "data", default=None))
    return content


async def _invoke(provider: Any, method: str, **kwargs: Any) -> Any:
    target = getattr(provider, method, None)
    if not callable(target):
        raise McpResourceUnavailableError(
            f'resource operation "{method}" is not supported by this server',
            operation=method,
            reason="unsupported",
        )
    result = target(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


class McpResourceHub:
    """A context-scoped provider registry and subscription fan-out.

    Providers and subscribers are keyed by ``(context, server)``; sharing one
    hub between two owner contexts therefore cannot expose one context's server
    to the other.
    """

    def __init__(self, *, context: str = "default") -> None:
        if not isinstance(context, str) or not context:
            raise ValueError("resource hub context must be a non-empty string")
        self._context = context
        self._providers: dict[tuple[str, str], _ProviderSlot] = {}
        self._pending: set[asyncio.Future[Any]] = set()

    @property
    def context(self) -> str:
        return self._context

    def register(
        self, server: str, provider: Any, *, context: str | None = None
    ) -> Callable[[], None]:
        """Register one server's provider; returns an idempotent disposer."""
        if not isinstance(server, str) or not server:
            raise McpResourceError(
                "resource server name must be a non-empty string", server=str(server)
            )
        owner = self._context if context is None else context
        key = (owner, server)
        if key in self._providers:
            raise McpResourceError(
                f'resource server "{server}" is already registered in this context',
                server=server,
                context=owner,
                reason="duplicate",
            )
        slot = _ProviderSlot(server=server, context=owner, provider=provider)
        self._providers[key] = slot
        disposed = False

        def dispose() -> None:
            nonlocal disposed
            if disposed:
                return
            disposed = True
            self._remove(key, slot)

        return dispose

    def _remove(self, key: tuple[str, str], slot: _ProviderSlot) -> None:
        if self._providers.get(key) is slot:
            self._providers.pop(key, None)

    def unregister(self, server: str, *, context: str | None = None) -> bool:
        """Remove a provider and every subscription it owned; idempotent."""
        owner = self._context if context is None else context
        slot = self._providers.pop((owner, server), None)
        return slot is not None

    def servers(self, *, context: str | None = None) -> list[str]:
        owner = self._context if context is None else context
        return sorted(server for (ctx, server) in self._providers if ctx == owner)

    def _slot(self, server: str, *, context: str | None = None) -> _ProviderSlot:
        owner = self._context if context is None else context
        slot = self._providers.get((owner, server))
        if slot is None:
            raise McpResourceUnavailableError(
                f'no resource provider is registered for server "{server}"',
                server=server,
                context=owner,
            )
        return slot

    # ---- reads ------------------------------------------------------------

    async def list_resources(self, server: str, cursor: str | None = None) -> dict[str, Any]:
        slot = self._slot(server)
        try:
            result = await _invoke(slot.provider, "list_resources", cursor=cursor)
        except McpResourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - third-party transport boundary
            raise McpResourceError(
                f'listing resources for "{server}" failed',
                server=server,
                operation="list_resources",
                cause_type=type(exc).__name__,
            ) from exc
        result = _unwrap_server_result(result, server)
        if _get(result, "is_error", "isError", default=False):
            raise McpResourceError(
                f'listing resources for "{server}" returned an error',
                server=server,
                operation="list_resources",
            )
        resources = _get(result, "resources", default=None)
        if resources is None and isinstance(result, (list, tuple)):
            resources = result
        normalised = [_normalise_resource(item) for item in (resources or [])]
        return {
            "server": server,
            "resources": normalised,
            "nextCursor": _get(result, "nextCursor", "next_cursor", default=None),
        }

    async def list_resource_templates(
        self,
        server: str,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        slot = self._slot(server)
        try:
            result = await _invoke(slot.provider, "list_resource_templates", cursor=cursor)
        except McpResourceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise McpResourceError(
                f'listing resource templates for "{server}" failed',
                server=server,
                operation="list_resource_templates",
                cause_type=type(exc).__name__,
            ) from exc
        result = _unwrap_server_result(result, server)
        if _get(result, "is_error", "isError", default=False):
            raise McpResourceError(
                f'listing resource templates for "{server}" returned an error',
                server=server,
                operation="list_resource_templates",
            )
        templates = _get(result, "resourceTemplates", "resource_templates", default=None)
        normalised = [_normalise_template(item) for item in (templates or [])]
        return {
            "server": server,
            "resourceTemplates": normalised,
            "nextCursor": _get(result, "nextCursor", "next_cursor", default=None),
        }

    async def read_resource(self, server: str, uri: str) -> dict[str, Any]:
        if not isinstance(uri, str) or not uri.strip():
            raise McpResourceError(
                "resource uri must be a non-empty string",
                server=server,
                operation="read_resource",
            )
        slot = self._slot(server)
        try:
            result = await _invoke(slot.provider, "read_resource", uri=uri)
        except McpResourceError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise McpResourceError(
                f'reading resource "{uri}" from "{server}" failed',
                server=server,
                uri=uri,
                operation="read_resource",
                cause_type=type(exc).__name__,
            ) from exc
        result = _unwrap_server_result(result, server)
        if _get(result, "is_error", "isError", default=False):
            raise McpResourceError(
                f'reading resource "{uri}" from "{server}" returned an error',
                server=server,
                uri=uri,
                operation="read_resource",
            )
        contents = _get(result, "contents", default=None)
        return {
            "server": server,
            "uri": uri,
            "contents": [_normalise_content(item) for item in (contents or [])],
        }

    # ---- subscriptions ----------------------------------------------------

    def subscribe(
        self,
        server: str,
        uri: str | None,
        callback: Callable[[McpResourceChange], Any],
        *,
        context: str | None = None,
    ) -> Callable[[], None]:
        """Subscribe to one URI (or ``None`` for list-changed) on a live server."""
        if uri is not None and (not isinstance(uri, str) or not uri):
            raise McpResourceError(
                "subscription uri must be a non-empty string or None",
                server=server,
                operation="subscribe",
            )
        if not callable(callback):
            raise TypeError("resource subscription callback must be callable")
        owner = self._context if context is None else context
        slot = self._slot(server, context=owner)
        listeners = slot.subscriptions.setdefault(uri, [])
        listeners.append(callback)
        disposed = False

        def dispose() -> None:
            nonlocal disposed
            if disposed:
                return
            disposed = True
            current = slot.subscriptions.get(uri)
            if current is None:
                return
            try:
                current.remove(callback)
            except ValueError:
                pass
            if not current:
                slot.subscriptions.pop(uri, None)

        return dispose

    def listener_count(
        self, server: str, uri: str | None = None, *, context: str | None = None
    ) -> int:
        """Number of callbacks that would receive one notification."""
        owner = self._context if context is None else context
        slot = self._providers.get((owner, server))
        if slot is None:
            return 0
        count = len(slot.subscriptions.get(uri, ()))
        if uri is not None:
            count += len(slot.subscriptions.get(None, ()))
        return count

    async def notify_change(
        self,
        server: str,
        uri: str | None = None,
        *,
        payload: Any = None,
        context: str | None = None,
    ) -> int:
        """Deliver a change notification; returns the number of callbacks run.

        A callback failure is contained so one subscriber cannot suppress the
        remaining deliveries; the server is still notified (the live connection
        is authoritative), so unknown servers simply deliver zero.
        """
        owner = self._context if context is None else context
        slot = self._providers.get((owner, server))
        if slot is None:
            return 0
        change = McpResourceChange(server=server, uri=uri, payload=payload)
        listeners = self._listeners(slot, uri)
        delivered = 0
        for callback in listeners:
            try:
                result = callback(change)
                if inspect.isawaitable(result):
                    await result
                delivered += 1
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):  # callback ownership boundary
                continue
        return delivered

    def notify_change_nowait(
        self,
        server: str,
        uri: str | None = None,
        *,
        payload: Any = None,
        context: str | None = None,
    ) -> int:
        """Synchronous fan-out for a client notification callback.

        Synchronous subscribers run before this returns; coroutine results are
        scheduled on the running loop and tracked by
        :meth:`wait_for_notifications`.  Outside a running loop an async
        subscriber is skipped (there is nothing safe to schedule on).
        """
        owner = self._context if context is None else context
        slot = self._providers.get((owner, server))
        if slot is None:
            return 0
        change = McpResourceChange(server=server, uri=uri, payload=payload)
        delivered = 0
        for callback in self._listeners(slot, uri):
            try:
                result = callback(change)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError):  # callback ownership boundary
                continue
            if inspect.isawaitable(result):
                try:
                    task = asyncio.ensure_future(result)
                except (RuntimeError, TypeError):
                    closer = getattr(result, "close", None)
                    if callable(closer):
                        closer()
                    continue
                self._pending.add(task)
                task.add_done_callback(self._settle)
            delivered += 1
        return delivered

    def _settle(self, task: asyncio.Future[Any]) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            task.exception()  # retrieve a subscriber failure instead of warning at GC

    @staticmethod
    def _listeners(
        slot: _ProviderSlot, uri: str | None
    ) -> list[Callable[[McpResourceChange], Any]]:
        listeners = list(slot.subscriptions.get(uri, ()))
        if uri is not None:
            listeners.extend(slot.subscriptions.get(None, ()))
        return listeners

    async def wait_for_notifications(self) -> None:
        """Drain coroutine subscribers scheduled by :meth:`notify_change_nowait`."""
        while self._pending:
            pending = list(self._pending)
            await asyncio.gather(*pending, return_exceptions=True)


# ---- model-facing tools ----------------------------------------------------


def _schema(properties: Mapping[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": dict(properties),
        "additionalProperties": False,
    }
    required_names = list(required)
    if required_names:
        schema["required"] = required_names
    return schema


def _definition(description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {"description": description, "parameters": parameters}


def _tool(
    name: str,
    description: str,
    parameters: dict[str, Any],
    handler: Callable[..., Awaitable[str]],
) -> McpResourceTool:
    return McpResourceTool(
        name=name,
        description=description,
        schema=_definition(description, parameters),
        handler=handler,
    )


def resource_tools(
    hub: McpResourceHub,
    server: str,
) -> tuple[McpResourceTool, ...]:
    """Namespaced resource tools for one server (``mcp__<server>__...``)."""
    prefix = f"mcp__{server}__"

    async def list_resources(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        cursor = args.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise McpResourceError("cursor must be a string", server=server, field="cursor")
        payload = await hub.list_resources(server, cursor=cursor)
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    async def list_templates(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        cursor = args.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise McpResourceError("cursor must be a string", server=server, field="cursor")
        payload = await hub.list_resource_templates(server, cursor=cursor)
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    async def read(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        uri = args.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            raise McpResourceError("uri is required", server=server, field="uri")
        payload = await hub.read_resource(server, uri)
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    return (
        _tool(
            f"{prefix}list_resources",
            f"List resources exposed by the MCP server {server}.",
            _schema(
                {
                    "cursor": {
                        "type": "string",
                        "description": "Continuation cursor returned by this server.",
                    }
                }
            ),
            list_resources,
        ),
        _tool(
            f"{prefix}list_resource_templates",
            f"List parameterized resource URI templates exposed by the MCP server {server}.",
            _schema(
                {
                    "cursor": {
                        "type": "string",
                        "description": "Continuation cursor returned by this server.",
                    }
                }
            ),
            list_templates,
        ),
        _tool(
            f"{prefix}read_resource",
            f"Read one resource by URI from the MCP server {server}.",
            _schema(
                {"uri": {"type": "string", "description": "Resource URI to read."}},
                required=["uri"],
            ),
            read,
        ),
    )


def shared_resource_tools(
    hub: McpResourceHub,
) -> tuple[McpResourceTool, ...]:
    """DSH-style shared tools: one tool family for every registered server."""
    server_property = {
        "type": "string",
        "description": "Configured MCP server name.",
    }

    def require_server(arguments: Mapping[str, Any]) -> str:
        server = arguments.get("server")
        if not isinstance(server, str) or not server:
            raise McpResourceError("server is required", field="server")
        return server

    async def list_resources(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        server = require_server(args)
        payload = await hub.list_resources(server, cursor=args.get("cursor"))
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    async def list_templates(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        server = require_server(args)
        payload = await hub.list_resource_templates(server, cursor=args.get("cursor"))
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    async def read(arguments: Mapping[str, Any] | None = None, **_kwargs: Any) -> str:
        args = dict(arguments or {})
        server = require_server(args)
        uri = args.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            raise McpResourceError("uri is required", server=server, field="uri")
        payload = await hub.read_resource(server, uri)
        return json.dumps(_json_safe(payload), ensure_ascii=False)

    return (
        _tool(
            "list_mcp_resources",
            "List resources available from an MCP server.",
            _schema(
                {
                    "server": server_property,
                    "cursor": {
                        "type": "string",
                        "description": "Continuation cursor returned by this server.",
                    },
                },
                required=["server"],
            ),
            list_resources,
        ),
        _tool(
            "list_mcp_resource_templates",
            "List parameterized resource URI templates from an MCP server.",
            _schema(
                {
                    "server": server_property,
                    "cursor": {
                        "type": "string",
                        "description": "Continuation cursor returned by this server.",
                    },
                },
                required=["server"],
            ),
            list_templates,
        ),
        _tool(
            "read_mcp_resource",
            "Read an MCP resource by URI from the named server.",
            _schema(
                {
                    "server": server_property,
                    "uri": {"type": "string", "description": "Resource URI to read."},
                },
                required=["server", "uri"],
            ),
            read,
        ),
    )


# ---- registry helpers ------------------------------------------------------


def _local_entry(registry: Any, name: str, *, scope: str | None) -> Any | None:
    snapshot = getattr(registry, "snapshot_registration", None)
    if callable(snapshot):
        return snapshot(name, scope=scope)
    getter = getattr(registry, "get_entry", None)
    return getter(name, scope=scope) if callable(getter) else None


def _visible_entry(registry: Any, name: str, *, scope: str | None) -> Any | None:
    getter = getattr(registry, "get_entry", None)
    return (
        getter(name, scope=scope) if callable(getter) else _local_entry(registry, name, scope=scope)
    )


def _allocate(name: str, taken: set[str], on_collision: str) -> str:
    if name not in taken:
        return name
    if on_collision == "suffix":
        index = 2
        while f"{name}__{index}" in taken:
            index += 1
        return f"{name}__{index}"
    if on_collision == "refuse":
        raise McpToolConflictError(
            f'tool "{name}" is already registered; refusing to overwrite it',
            tool=name,
            reason="name_taken",
        )
    raise ValueError('on_collision must be "refuse" or "suffix"')


def _register_definitions(
    registry: Any,
    definitions: Iterable[McpResourceTool],
    *,
    toolset: str,
    scope: str | None,
    on_collision: str,
) -> list[str]:
    prepared: list[tuple[str, McpResourceTool]] = []
    rolled_back: list[tuple[str, Any]] = []
    taken = {
        definition.name
        for definition in definitions
        if _visible_entry(registry, definition.name, scope=scope) is not None
    }
    for definition in definitions:
        chosen = _allocate(definition.name, taken, on_collision)
        taken.add(chosen)
        prepared.append((chosen, definition))

    registered: list[str] = []
    for chosen, definition in prepared:
        registry.register(
            chosen,
            toolset,
            definition.schema,
            definition.handler,
            is_async=True,
            description=definition.description,
            scope=scope,
        )
        entry = _local_entry(registry, chosen, scope=scope)
        if entry is None or getattr(entry, "handler", None) is not definition.handler:
            _rollback(registry, rolled_back, scope=scope)
            raise McpToolConflictError(
                f'tool "{chosen}" could not be registered; another owner kept the slot',
                tool=chosen,
                reason="registration_refused",
            )
        rolled_back.append((chosen, entry))
        registered.append(chosen)
    return registered


def _rollback(registry: Any, registered: list[tuple[str, Any]], *, scope: str | None) -> None:
    restore = getattr(registry, "restore_registration", None)
    for name, entry in reversed(registered):
        if callable(restore):
            restore(name, entry, None, scope=scope)
        else:
            registry.deregister(name, scope=scope)


def register_resource_tools(
    registry: Any,
    hub: McpResourceHub,
    server: str,
    *,
    scope: str | None = None,
    toolset: str | None = None,
    on_collision: str = "refuse",
) -> list[str]:
    """Register the three namespaced resource tools for one server.

    Collisions never overwrite: ``refuse`` raises
    :class:`~atlas.mcp.manager_errors.McpToolConflictError`; ``suffix`` records
    the secondary name instead (the caller reads the returned names).
    """
    return _register_definitions(
        registry,
        resource_tools(hub, server),
        toolset=toolset or f"mcp-{server}",
        scope=scope,
        on_collision=on_collision,
    )


def register_shared_resource_tools(
    registry: Any,
    hub: McpResourceHub,
    *,
    scope: str | None = None,
    toolset: str = "mcp-resources",
    on_collision: str = "refuse",
) -> list[str]:
    """Register the three DSH-style shared resource tools (opt-in helper)."""
    return _register_definitions(
        registry,
        shared_resource_tools(hub),
        toolset=toolset,
        scope=scope,
        on_collision=on_collision,
    )


def unregister_tool_names(
    registry: Any,
    names: Iterable[str],
    *,
    scope: str | None = None,
    entries: Mapping[str, Any] | None = None,
) -> list[str]:
    """Remove only registrations this layer still owns; returns removed names.

    With ``entries`` supplied, an entry is removed only while the registry's
    local slot still holds that exact object, so a later owner's replacement is
    preserved.
    """
    restore = getattr(registry, "restore_registration", None)
    removed: list[str] = []
    for name in names:
        current = _local_entry(registry, name, scope=scope)
        if current is None:
            continue
        expected = None if entries is None else entries.get(name)
        if entries is not None and current is not expected:
            continue
        if callable(restore):
            if restore(name, current, None, scope=scope):
                removed.append(name)
        else:
            registry.deregister(name, scope=scope)
            removed.append(name)
    return removed
