"""Read-only legacy surface over a live :class:`McpManager`.

Wave 8 retired the automatic legacy multi-server ``MCPClient`` connection:
one process now spawns each configured MCP server once, through the manager.
Several shipped HTTP routes and the agent composition still read the legacy
shape (``services.mcp_client``): ``/api/tools``, ``/api/mcp/servers``,
``/api/mcp/resources*``, diagnostics and capability snapshots. This module is
the adapter that keeps those readers working without giving the manager a
second owner.

Design rules:

* **The view owns nothing.** Every read is derived from the manager's server
  records; every mutation is delegated to ``start_server``/``stop_server``/
  ``restart_server``/``add_server``. ``stop()``/``shutdown()`` are no-ops, so a
  lifespan that closes ``services.mcp_client`` cannot tear down the manager's
  connections twice.
* **The legacy object is preserved.** ``legacy_client`` keeps the object that
  was bound before this view (the deferred proxy or a real ``MCPClient``), so
  an explicit ``start(connect_configured=True)`` path still has its owner.
* **Result shapes match what the readers already parse.** Tool objects are the
  real :class:`atlas.mcp.legacy_client.ToolInfo` instances; server configs are the
  real ``MCPServerConfig`` instances (imported lazily so this module stays
  import-light); resource calls are exposed through a session proxy that
  returns SDK-shaped objects (attributes, not dicts) because
  ``mcp_resources_router`` uses ``getattr(result, "resources")`` /
  ``getattr(item, "uri")``.
* **Secrets stay out of diagnostics.** ``get_server_config`` is the one method
  that carries env/header values, exactly like the legacy method it replaces,
  and it is only called by the reconnect/remove fallback. Everything else is
  counts, names, and already-public status.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import structlog

from atlas.mcp.manager import McpManager, McpServerSpec, McpToolDescriptor

log = structlog.get_logger()

__all__ = [
    "LegacyServerConfig",
    "LegacyServerHandle",
    "McpManagerLegacyView",
    "McpManagerSessionProxy",
    "bind_manager_legacy_view",
    "legacy_config_to_spec",
]

_NODE_COMMANDS = frozenset({"node", "npm", "npx"})


def _field(source: Any, name: str, default: Any = None) -> Any:
    """Read a config field from a mapping or a legacy dataclass."""
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _callable(value: Any) -> bool:
    return callable(value)


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): str(item) for key, item in value.items()}


# ---------------------------------------------------------------------------
# Legacy data shapes
# ---------------------------------------------------------------------------


@dataclass
class LegacyServerConfig:
    """Fallback equivalent of :class:`atlas.mcp.legacy_client.MCPServerConfig`.

    The view normally returns the real legacy class (lazy import); this
    dataclass is used only when that module cannot be imported, and it is what
    ``_connect_server`` accepts from callers either way.
    """

    name: str
    transport: str = "stdio"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    cwd: str | None = None
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    oauth_scope: str | None = None
    enabled: bool = True
    tool_allow: list[str] | None = None
    tool_deny: list[str] = field(default_factory=list)
    blocking_reason: str | None = None


@dataclass
class LegacyServerHandle:
    """The subset of ``MCPServerHandle`` the routers/diagnostics touch."""

    name: str
    transport: str = "stdio"
    session: Any = None
    tools: list[Any] = field(default_factory=list)
    instructions: str = ""


def _legacy_types() -> tuple[Any, Any] | None:
    try:
        from atlas.mcp.legacy_client import MCPServerConfig, ToolInfo

        return MCPServerConfig, ToolInfo
    except (ImportError, OSError, ValueError, TypeError, AttributeError, RuntimeError):
        log.warning("mcp.legacy_view_legacy_module_unavailable")
        return None


def _make_tool(server: str, descriptor: McpToolDescriptor) -> Any:
    types = _legacy_types()
    if types is not None:
        tool_info = types[1]
        return tool_info(
            name=descriptor.name,
            description=descriptor.description,
            input_schema=dict(descriptor.input_schema),
            server_name=server,
            read_only=bool(descriptor.read_only),
            meta=dict(descriptor.meta),
        )
    return SimpleNamespace(
        name=descriptor.name,
        description=descriptor.description,
        input_schema=dict(descriptor.input_schema),
        server_name=server,
        read_only=bool(descriptor.read_only),
        meta=dict(descriptor.meta),
        qualified_name=f"{server}__{descriptor.name}",
        to_openai_tool=lambda: {
            "type": "function",
            "function": {
                "name": f"{server}__{descriptor.name}",
                "description": descriptor.description or "",
                "parameters": dict(descriptor.input_schema),
            },
        },
    )


def legacy_config_to_spec(
    config: Any,
    *,
    existing: McpServerSpec | None = None,
) -> McpServerSpec:
    """Translate a legacy config into a validated manager spec.

    Fields the legacy shape cannot express (owner/profile/workspace/account,
    tool cache policy) are inherited from ``existing`` when the manager already
    knows this server, so an explicit reconnect never drops its ownership.
    """
    name = str(_field(config, "name", "") or "").strip()
    if not name:
        raise ValueError("MCP server config requires a name")
    fallback_transport = "streamable_http" if _field(config, "url") else "stdio"
    transport = str(
        _field(config, "transport", "") or fallback_transport,
    ).strip()
    url = str(_field(config, "url", "") or "")
    command = str(_field(config, "command", "") or "")
    args = _string_list(_field(config, "args", []))
    env = _string_map(_field(config, "env", {}))
    headers = _string_map(_field(config, "headers", {}))
    cwd = _field(config, "cwd", None)
    allow_raw = _field(config, "tool_allow", None)
    allowed = None if allow_raw is None else tuple(_string_list(allow_raw))
    denied = tuple(_string_list(_field(config, "tool_deny", [])))
    enabled = bool(_field(config, "enabled", True))
    values: dict[str, Any] = {
        "name": name,
        "transport": transport,
        "command": command,
        "args": tuple(args),
        "env": env,
        "cwd": str(cwd) if cwd else None,
        "url": url,
        "headers": headers,
        "allowed_tools": allowed,
        "denied_tools": denied,
        "enabled": enabled,
    }
    if existing is not None:
        inherited = (
            "owner", "profile", "workspace", "account",
            "startup_timeout", "max_tools", "on_collision",
        )
        for key in inherited:
            current = getattr(existing, key, None)
            if current is not None:
                values.setdefault(key, current)
    return McpServerSpec(**values)


# ---------------------------------------------------------------------------
# SDK-shaped session proxy
# ---------------------------------------------------------------------------


def _cursor_from(params: Any, explicit: Any) -> str | None:
    if explicit is not None:
        return str(explicit)
    if params is None:
        return None
    if isinstance(params, Mapping):
        cursor = params.get("cursor")
    else:
        cursor = getattr(params, "cursor", None)
    return str(cursor) if cursor else None


def _attribute_mapping(item: Mapping[str, Any]) -> dict[str, Any]:
    """Rename manager snake_case fields to the SDK attribute names routers read."""
    renamed = {"mime_type": "mimeType", "next_cursor": "nextCursor"}
    return {
        renamed.get(str(key), str(key)): value
        for key, value in item.items()
        if renamed.get(str(key), str(key)).isidentifier()
    }


def _resource_item(item: Any) -> Any:
    if isinstance(item, Mapping):
        return SimpleNamespace(**_attribute_mapping(item))
    return item


def _resource_page(result: Any) -> Any:
    """Normalize a mapping/list/manager page into an object with attributes."""
    if result is None:
        return SimpleNamespace(resources=[], nextCursor=None)
    if isinstance(result, Mapping):
        resources = result.get("resources") or []
        if isinstance(resources, (list, tuple)):
            resources = [_resource_item(item) for item in resources]
        return SimpleNamespace(
            resources=list(resources),
            nextCursor=result.get("nextCursor", result.get("next_cursor")),
        )
    if isinstance(result, (list, tuple)):
        return SimpleNamespace(resources=[_resource_item(item) for item in result], nextCursor=None)
    if hasattr(result, "resources"):
        return result
    return SimpleNamespace(resources=[], nextCursor=None)


def _content_item(item: Any, uri: str) -> Any:
    if isinstance(item, Mapping):
        values = _attribute_mapping(item)
        # Only set attributes that the source really carried: the router uses
        # ``hasattr(item, "text")`` to choose text vs blob, so an explicit
        # ``text=None`` would misclassify a binary resource.
        values = {key: value for key, value in values.items() if value is not None}
        values.setdefault("uri", uri)
        return SimpleNamespace(**values)
    return item


def _read_result(result: Any, uri: str) -> Any:
    if result is None:
        return SimpleNamespace(contents=[])
    if isinstance(result, Mapping):
        contents = result.get("contents") or []
        if isinstance(contents, (list, tuple)):
            contents = [_content_item(item, uri) for item in contents]
        return SimpleNamespace(contents=list(contents))
    if hasattr(result, "contents"):
        return result
    return SimpleNamespace(contents=[])


class McpManagerSessionProxy:
    """SDK-shaped session facade over one manager client.

    The routers call ``session.list_resources(params=...)``,
    ``session.list_resource_templates(params=...)`` and
    ``session.read_resource(uri)`` and then read attributes. The manager client
    speaks the same operations but returns plain dicts, so this proxy adapts
    both directions without owning a connection.
    """

    def __init__(self, manager: McpManager, server: str, client: Any) -> None:
        self._manager = manager
        self.server_name = server
        self._client = client

    @property
    def _spec(self) -> McpServerSpec | None:
        return self._manager.get_server(self.server_name)

    @property
    def server_capabilities(self) -> Any:
        """Synthesize the capability gate used by ``mcp_resources_router``.

        The manager client does not expose the SDK session's capability object.
        A running server whose spec allows resources gets a non-None marker so
        the router attempts the call; a server that really lacks the method
        answers METHOD_NOT_FOUND and the router maps that to a 409. A spec with
        ``expose_resources=False`` keeps the gate closed.
        """
        spec = self._spec
        if spec is None or not spec.expose_resources:
            return None
        try:
            state = self._manager.status_for(self.server_name).get("state")
        except (KeyError, RuntimeError, ValueError, TypeError, AttributeError):
            return None
        return SimpleNamespace(resources=SimpleNamespace()) if state == "running" else None

    async def _client_call(self, method: str, *args: Any) -> Any:
        target = getattr(self._client, method, None)
        if _callable(target):
            return await _maybe_await(target(*args))
        fallback = getattr(self._manager, method, None)
        if _callable(fallback):
            return await _maybe_await(fallback(self.server_name, *args))
        raise AttributeError(f"MCP client has no {method}()")

    async def list_resources(self, params: Any = None, *, cursor: str | None = None) -> Any:
        result = await self._client_call("list_resources", _cursor_from(params, cursor))
        return _resource_page(result)

    async def list_resource_templates(
        self, params: Any = None, *, cursor: str | None = None,
    ) -> Any:
        result = await self._client_call(
            "list_resource_templates", _cursor_from(params, cursor),
        )
        if isinstance(result, Mapping):
            templates = result.get("resourceTemplates", result.get("resource_templates")) or []
            if isinstance(templates, (list, tuple)):
                templates = [_resource_item(item) for item in templates]
            return SimpleNamespace(
                resourceTemplates=list(templates),
                nextCursor=result.get("nextCursor", result.get("next_cursor")),
            )
        return result

    async def read_resource(self, uri: str) -> Any:
        return _read_result(await self._client_call("read_resource", uri), uri)


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------


class McpManagerLegacyView:
    """The legacy ``services.mcp_client`` read surface, backed by the manager.

    Set ``legacy_client`` to the object this view displaced; it is kept only as
    an explicit escape hatch and is never consulted by the methods below.
    """

    def __init__(self, manager: McpManager, *, legacy_client: Any = None) -> None:
        if not isinstance(manager, McpManager):
            raise TypeError("McpManagerLegacyView requires an McpManager")
        self._manager = manager
        self.legacy_client = legacy_client

    @property
    def manager(self) -> McpManager:
        return self._manager

    def __repr__(self) -> str:  # never echo configs or credentials
        return f"McpManagerLegacyView(servers={len(self._manager.list_servers())})"

    # -- lifecycle -----------------------------------------------------------

    async def start(self, *, connect_configured: bool | None = None) -> None:
        """No-op: the manager already owns every configured connection."""
        log.debug("mcp.legacy_view_start_ignored", servers=len(self._manager.list_servers()))

    async def stop(self) -> None:
        """No-op: closing the view must not close the manager's connections."""
        log.debug("mcp.legacy_view_stop_ignored")

    async def shutdown(self) -> None:
        """Alias for :meth:`stop`; ownership stays with the manager lifecycle."""
        await self.stop()

    # -- server/tool reads ---------------------------------------------------

    def _running_names(self) -> list[str]:
        names: list[str] = []
        for name in self._manager.list_servers():
            try:
                if self._manager.status_for(name).get("state") == "running":
                    names.append(name)
            except (KeyError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                log.debug(
                    "mcp.legacy_view_status_missing",
                    server=name,
                    error_type=type(exc).__name__,
                )
                continue
        return names

    def get_server_names(self) -> list[str]:
        return self._running_names()

    def get_configured_server_names(self) -> list[str]:
        return list(self._manager.list_servers())

    @property
    def connected(self) -> bool:
        return bool(self._running_names())

    def get_server_tools(self, server_name: str) -> list[Any]:
        if server_name not in self._manager.list_servers():
            return []
        try:
            state = self._manager.status_for(server_name).get("state")
        except (KeyError, RuntimeError, ValueError, TypeError, AttributeError):
            return []
        if state != "running":
            return []
        descriptors = self._manager.visible_tools_for(server_name)
        return [
            _make_tool(server_name, descriptor)
            for _, descriptor in sorted(descriptors.items())
        ]

    def list_tools(self) -> list[Any]:
        tools: list[Any] = []
        for name in self._running_names():
            tools.extend(self.get_server_tools(name))
        return tools

    @property
    def tool_count(self) -> int:
        return len(self.list_tools())

    def get_tools_for_llm(self) -> list[dict[str, Any]]:
        return [tool.to_openai_tool() for tool in self.list_tools()]

    def get_tool(self, qualified_name: str) -> Any | None:
        for tool in self.list_tools():
            if tool.qualified_name == qualified_name:
                return tool
        return None

    def get_server_instructions(self) -> list[tuple[str, str]]:
        """Legacy shape; the manager client does not publish server instructions."""
        return []

    @property
    def _servers(self) -> dict[str, LegacyServerHandle]:
        handles: dict[str, LegacyServerHandle] = {}
        for name in self._running_names():
            client = self._manager.client_for(name)
            handles[name] = LegacyServerHandle(
                name=name,
                transport=str(
                    getattr(
                        self._manager.get_server(name),
                        "transport",
                        "stdio",
                    ),
                ),
                session=McpManagerSessionProxy(self._manager, name, client),
                tools=self.get_server_tools(name),
            )
        return handles

    # -- status/config -------------------------------------------------------

    def get_runtime_status(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        node_required = False
        for name in self._manager.list_servers():
            spec = self._manager.get_server(name)
            if spec is None:
                continue
            try:
                status = self._manager.status_for(name)
            except (KeyError, RuntimeError, ValueError, TypeError, AttributeError):
                status = {}
            state = str(status.get("state") or "not_started")
            connected = state == "running"
            visible = self._manager.visible_tools_for(name)
            blocking = self._blocking_reason(status, state)
            if state == "failed":
                failed.append({"name": name, "blocking_reason": blocking})
            if spec.transport == "stdio" and (
                Path(spec.command).name.lower().removesuffix(".cmd") in _NODE_COMMANDS
            ):
                node_required = True
            rows.append({
                "name": name,
                "configured": True,
                "enabled": bool(status.get("enabled", spec.enabled)),
                "transport": str(status.get("transport") or spec.transport),
                "connected": connected,
                "state": state,
                "tool_discovery": (
                    "complete" if connected
                    else "pending" if state == "starting"
                    else "not_started"
                ),
                "tool_count": len(visible) if connected else 0,
                "blocking_reason": blocking,
            })
        node_blocker = None
        if node_required:
            try:
                from atlas.tools.node_runtime import get_node_runtime_status

                node_status = get_node_runtime_status()
                if not node_status.get("available"):
                    node_blocker = str(
                        node_status.get("blocking_reason") or "Node.js runtime is unavailable",
                    )
            except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                node_blocker = None
        return {
            "available": not failed and node_blocker is None,
            "node_required": node_required,
            "blocking_reason": node_blocker or (failed[0]["blocking_reason"] if failed else None),
            "servers": rows,
            "startup_progress": [],
        }

    @staticmethod
    def _blocking_reason(status: Mapping[str, Any], state: str) -> str | None:
        error = status.get("error")
        if isinstance(error, Mapping):
            message = error.get("message")
            if message:
                return str(message)[:500]
        last_error = status.get("last_error")
        if last_error:
            return str(last_error)[:500]
        if state == "disabled":
            return "server is disabled"
        if state in {"stopped", "stopping"}:
            return "server is stopped"
        return None

    def get_server_config(self, server_name: str) -> Any | None:
        """Map ``McpServerSpec.public_config()`` to the legacy config object.

        ``public_config`` supplies the shape and the non-secret summary; the
        actual command/args/env/headers/url come from the spec because this
        method exists for the disconnect/reconnect fallback, which needs a
        usable config. It is never serialized into a response body.
        """
        spec = self._manager.get_server(server_name)
        if spec is None:
            return None
        summary = spec.public_config()
        try:
            status = self._manager.status_for(server_name)
        except (KeyError, RuntimeError, ValueError, TypeError, AttributeError):
            status = {}
        values = {
            "name": server_name,
            "transport": str(summary.get("transport") or spec.transport),
            "command": str(summary.get("command") or ""),
            "args": list(spec.args),
            "env": dict(spec.env),
            "cwd": summary.get("cwd"),
            "url": spec.url,
            "headers": dict(spec.headers),
            "enabled": bool(summary.get("enabled", spec.enabled)),
            "tool_allow": summary.get("allowed_tools"),
            "tool_deny": list(summary.get("denied_tools") or []),
            "blocking_reason": self._blocking_reason(status, str(status.get("state") or "")),
        }
        types = _legacy_types()
        if types is not None:
            return types[0](**values)
        return LegacyServerConfig(**values)

    # -- delegated mutations -------------------------------------------------

    async def disconnect_server(self, server_name: str) -> None:
        """Stop one server through the manager; the manager record stays configured."""
        if server_name not in self._manager.list_servers():
            return
        await self._manager.stop_server(server_name)

    async def restart_server(self, server_name: str) -> None:
        if server_name not in self._manager.list_servers():
            raise ValueError(f"No stored config for server: {server_name}")
        await self._manager.restart_server(server_name)

    async def _connect_server(self, config: Any) -> None:
        """Explicit legacy connect: add/replace the spec, then start it once."""
        name = str(_field(config, "name", "") or "")
        if not name:
            raise ValueError("MCP server config requires a name")
        existing = self._manager.get_server(name)
        spec = legacy_config_to_spec(config, existing=existing)
        if existing is not None:
            state = self._manager.status_for(name).get("state")
            if state in {"starting", "running", "stopping"}:
                await self._manager.stop_server(name)
            self._manager.add_server(spec, replace_existing=True)
        else:
            self._manager.add_server(spec)
        await self._manager.start_server(name)

    async def connect_server(self, config: Any) -> Any:
        """Public alias for the explicit compatibility path."""
        await self._connect_server(config)
        return self.get_server_config(str(_field(config, "name", "")))


def bind_manager_legacy_view(services: Any, manager: McpManager) -> McpManagerLegacyView:
    """Bind a view to ``services.mcp_client``, preserving the displaced object.

    Idempotent: rebinding an existing view reuses it. A ``services`` object that
    refuses attribute assignment (test doubles with ``__slots__``) still gets
    the view returned; the caller decides what to do with it.
    """
    if not isinstance(manager, McpManager):
        raise TypeError("bind_manager_legacy_view requires an McpManager")
    previous = getattr(services, "mcp_client", None)
    if isinstance(previous, McpManagerLegacyView):
        if previous.manager is manager:
            return previous
        previous = previous.legacy_client
    view = McpManagerLegacyView(manager, legacy_client=previous)
    try:
        services.mcp_client = view
    except (AttributeError, TypeError):
        log.warning("mcp.legacy_view_bind_failed")
    return view
