"""Production auto-mount for the Wave 6 MCP manager.

The manager owns server specs, but nothing in the Wave 6 lifespan read the
operator's configuration. This module is the one seam that:

* loads ``[tools.servers.*]`` (the legacy multi-server facade config
  shape, including ``tools.auto_start`` and empty-credential skipping) plus the
  ``[mcp.servers.*]`` alias into validated :class:`McpServerSpec` objects;
* reuses an already-constructed ``services.mcp_manager`` or builds one with the
  Wave 6 client, then starts every configured server and registers its tools
  into the shared :mod:`atlas.engine.tools.registry`;
* installs the manager-wide resource-change sink so server-pushed
  ``resources/updated`` / ``resources/list_changed`` notifications reach the
  Atlas event stream and an in-process ring the management API can read;
* binds a read-only legacy view (``atlas.mcp.legacy_view``) to
  ``services.mcp_client`` after the manager owns the connections, so the
  shipped ``/api/tools`` / ``/api/mcp/servers`` / ``/api/mcp/resources*``
  readers keep working without a second spawn.

A failure is recorded, never raised into the lifespan: one broken third-party
server must not stop Atlas from starting. Nothing here connects at import time.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from atlas.mcp.manager import McpConnection, McpManager, McpOwnerContext, McpServerSpec
from atlas.mcp.manager_errors import McpError
from atlas.mcp.resources import McpResourceChange, json_safe

log = structlog.get_logger()

__all__ = [
    "LoadedMcpServers",
    "MCP_RESOURCE_EVENT",
    "MCP_RESOURCE_LEGACY_EVENT",
    "McpResourceEventBridge",
    "McpStartupReport",
    "autostart_mcp_manager",
    "build_manager_for_services",
    "install_resource_event_bridge",
    "load_server_specs",
    "manager_autostart_enabled",
]

#: Dedicated wire event for a server-pushed resource change (W8-2). It is
#: registered in ``atlas.api.event_names`` and in both frontend contract files.
MCP_RESOURCE_EVENT = "mcp.resource.updated"

#: Pre-Wave-8 wire name for the same change. Renderers shipped before the
#: dedicated event only know this one (``timeline.ts`` renders it), so the
#: bridge double-sends. The frames carry distinct ``event_id`` values so an
#: id-keyed event store cannot swallow the legacy frame as a duplicate; both
#: carry the canonical ``data.event.event_id`` for consumer-side de-duplication.
MCP_RESOURCE_LEGACY_EVENT = "mcp.startup.progress"

_CREDENTIAL_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")


def _config_value(config: Any, key: str, default: Any = None) -> Any:
    if isinstance(config, Mapping):
        value: Any = config
        for part in key.split("."):
            if not isinstance(value, Mapping):
                return default
            value = value.get(part)
            if value is None:
                return default
        return value
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter(key, default)
        except TypeError:
            value = getter(key)
        return default if value is None else value
    return default


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): os.path.expandvars(str(item)) for key, item in value.items()}


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return []
    return [str(item) for item in value]


def _missing_credentials(env: Mapping[str, str]) -> list[str]:
    missing: list[str] = []
    for key, value in env.items():
        name = key.upper()
        if name.endswith(_CREDENTIAL_SUFFIXES) and not str(value).strip():
            if not os.environ.get(key, "").strip():
                missing.append(key)
    return missing


@dataclass
class LoadedMcpServers:
    """Validated specs plus the per-server reasons they were not started."""

    specs: list[McpServerSpec] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    source: str = "tools.servers"
    #: ``zcode-cua`` policy status/decisions for the management API.
    cua: dict[str, Any] = field(default_factory=dict)


def _server_table(config: Any) -> tuple[Mapping[str, Any], list[str], str]:
    """Merge the legacy table with the ``mcp.servers`` alias.

    ``tools.servers`` wins on a duplicate name: it is the table the shipped
    legacy client actually connects, so a manager divergence would be the bug.
    """
    legacy = _config_value(config, "tools.servers", {}) or {}
    alias = _config_value(config, "mcp.servers", {}) or {}
    auto_start = _string_list(_config_value(config, "tools.auto_start", []) or [])
    if not isinstance(legacy, Mapping):
        legacy = {}
    if not isinstance(alias, Mapping):
        alias = {}
    merged: dict[str, Any] = {}
    if isinstance(alias, Mapping):
        merged.update(alias)
    if isinstance(legacy, Mapping):
        merged.update(legacy)
    return merged, auto_start, "tools.servers" if legacy else "mcp.servers"


def load_server_specs(
    config: Any = None,
    *,
    context: McpOwnerContext | None = None,
) -> LoadedMcpServers:
    """Read configured servers into validated specs without connecting.

    Compatible with the legacy ``[tools.servers.*]`` table:
    ``transport``/``command``/``args``/``env``/``cwd``/``url``/``headers``/
    ``enabled``/``tool_allow``/``tool_deny`` and ``[tools.auto_start]``. A
    server excluded by ``auto_start`` or missing a credential-looking env
    value is kept as a disabled spec with a skip reason, exactly like the
    legacy client's ``blocking_reason``.
    """
    if config is None:
        from atlas.config import get_config

        config = get_config()
    servers, auto_start, source = _server_table(config)
    loaded = LoadedMcpServers(source=source)
    for name, raw in servers.items():
        if not isinstance(raw, Mapping):
            loaded.skipped[str(name)] = "invalid: server entry must be a table"
            continue
        try:
            url = str(raw.get("url", "") or "")
            transport = str(
                raw.get("transport")
                or raw.get("type")
                or ("streamable_http" if url else "stdio")
            )
            args = [
                os.path.expanduser(os.path.expandvars(arg))
                for arg in _string_list(raw.get("args", []))
            ]
            env = _string_map(raw.get("env", {}) or {})
            headers = _string_map(raw.get("headers", {}) or {})
            enabled = bool(raw.get("enabled", True))
            reason = ""
            if auto_start and str(name) not in auto_start:
                enabled = False
                reason = "not_in_auto_start"
            missing = _missing_credentials(env)
            if enabled and missing:
                enabled = False
                reason = "missing_credentials:" + ",".join(missing)
            allow_raw = raw.get("tool_allow", None)
            allowed_tools = (
                None
                if "tool_allow" not in raw or allow_raw is None
                else tuple(_string_list(allow_raw))
            )
            spec = McpServerSpec(
                name=str(name),
                transport=transport,
                command=str(raw.get("command", "") or ""),
                args=tuple(args),
                env=env,
                cwd=(str(raw["cwd"]) if raw.get("cwd") else None),
                url=url,
                headers=headers,
                allowed_tools=allowed_tools,
                denied_tools=tuple(_string_list(raw.get("tool_deny", []))),
                enabled=enabled,
                owner=str(raw["owner"]) if raw.get("owner") else None,
                profile=str(raw["profile"]) if raw.get("profile") else None,
                workspace=str(raw["workspace"]) if raw.get("workspace") else None,
                account=str(raw["account"]) if raw.get("account") else None,
                startup_timeout=float(raw.get("startup_timeout", 30.0) or 30.0),
                max_tools=(int(raw["max_tools"]) if raw.get("max_tools") is not None else None),
                on_collision=str(raw.get("on_collision", "refuse") or "refuse"),
                expose_resources=bool(raw.get("expose_resources", True)),
                always_load=bool(raw.get("always_load", raw.get("alwaysLoad", False))),
                protocol_version=(
                    str(raw.get("protocol_version") or raw.get("protocolVersion")).strip()
                    if (raw.get("protocol_version") or raw.get("protocolVersion")) else None
                ),
            )
        except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:  # noqa: BLE001 - one bad table must not stop startup
            loaded.skipped[str(name)] = f"invalid: {type(exc).__name__}: {exc}"
            continue
        loaded.specs.append(spec)
        if reason:
            loaded.skipped[spec.name] = reason
    # Official servers are configured in their own section and are registered
    # through the same specs list. A name already present in ``tools.servers``
    # wins; a server missing credentials/entitlement is skipped with a typed
    # reason instead of connecting half-configured.
    try:
        from atlas.mcp.official import configured_official_specs

        official_specs, official_skipped = configured_official_specs(config)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        official_specs, official_skipped = [], {}
    known = {spec.name for spec in loaded.specs}
    for entry in official_specs:
        name = str(entry.get("name") or "")
        if not name or name in known:
            continue
        try:
            loaded.specs.append(McpServerSpec(
                name=name,
                transport="http",
                url=str(entry.get("url") or ""),
                headers=dict(entry.get("headers") or {}),
                owner="official",
                protocol_version=str(entry.get("protocol_version") or "auto"),
                enabled=True,
            ))
            known.add(name)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            loaded.skipped[name] = f"invalid: {type(exc).__name__}: {exc}"
    for name, reason in official_skipped.items():
        if name not in known:
            loaded.skipped[name] = reason
    # Computer Use MCP: recognise zcode-cua, inject the broker environment only
    # into the trusted official node_repl host, and retire duplicates. A missing
    # [mcp.cua] section disables every zcode-cua spec (fail closed) instead of
    # launching an unauthenticated helper client.
    try:
        from atlas.mcp.cua_auth import (
            apply_cua_mcp_policy,
            cua_mcp_status,
            is_cua_mcp_spec,
            load_cua_mcp_policy,
            register_official_cua_server,
        )

        policy = load_cua_mcp_policy(config)
        register_official_cua_server(loaded.specs, policy)
        cua_skipped, decisions = apply_cua_mcp_policy(loaded.specs, policy)
        for name, reason in cua_skipped.items():
            loaded.skipped[name] = reason
        loaded.cua = cua_mcp_status(
            policy,
            decisions,
            registered=[
                spec.name for spec in loaded.specs
                if is_cua_mcp_spec(spec) and bool(getattr(spec, "enabled", False))
            ],
        )
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:  # noqa: BLE001 - policy failure must not stop startup
        loaded.cua = {"configured": False, "error": f"{type(exc).__name__}: {exc}"}
    return loaded


def manager_autostart_enabled(config: Any = None) -> bool:
    """Whether the lifespan should auto-mount configured MCP servers.

    Defaults to on (Wave 7 closes the Wave 6 gap). ``mcp.manager.enabled`` or
    ``mcp.manager.autostart`` set to false is an explicit operator opt-out; the
    environment switch lets tests and safe-mode boots stay hermetic.
    """
    if os.environ.get("ATLAS_MCP_MANAGER") == "0":
        return False
    if os.environ.get("ATLAS_SAFE_MODE") == "1":
        # Safe mode promises that MCP/plugin/skill autostarts are skipped; the
        # new manager follows the same promise as the legacy client.
        return False
    if config is None:
        from atlas.config import get_config

        config = get_config()
    enabled = _config_value(config, "mcp.manager.enabled", True)
    autostart = _config_value(config, "mcp.manager.autostart", True)
    return bool(enabled) and bool(autostart)


@dataclass
class McpStartupReport:
    """Result of one auto-mount attempt; JSON safe and log friendly."""

    enabled: bool = True
    specs: int = 0
    started: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    diagnostics: dict[str, dict[str, Any]] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    registered: dict[str, list[str]] = field(default_factory=dict)
    bridge_installed: bool = False
    legacy_view_bound: bool = False
    error: str | None = None
    duration_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "specs": self.specs,
            "started": {
                name: {
                    "state": payload.get("state"),
                    "tool_count": payload.get("tool_count"),
                    "registered_count": payload.get("registered_count"),
                }
                for name, payload in self.started.items()
            },
            "failed": dict(self.failed),
            "diagnostics": {name: dict(value) for name, value in self.diagnostics.items()},
            "skipped": dict(self.skipped),
            "registered": {name: list(names) for name, names in self.registered.items()},
            "bridge_installed": self.bridge_installed,
            "legacy_view_bound": self.legacy_view_bound,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


def build_manager_for_services(
    services: Any,
    *,
    context: McpOwnerContext | None = None,
    client_factory: Callable[[McpConnection], Any] | None = None,
) -> tuple[McpManager, bool]:
    """Reuse ``services.mcp_manager`` or build and bind one.

    Returns ``(manager, created_here)``. An existing manager is never replaced:
    the lifespan and a test that pre-populated the field must see the same
    instance, and the original constructor keeps its approval seam.
    """
    existing = getattr(services, "mcp_manager", None)
    if existing is not None:
        return existing, False
    if client_factory is not None:
        manager = McpManager(client_factory, context=context or McpOwnerContext(owner="local"))
    else:
        from atlas.mcp.integration import build_manager

        manager = build_manager(
            context=context or McpOwnerContext(owner="local"),
            approval_service=getattr(services, "approval_service", None),
        )
    if services is not None:
        try:
            services.mcp_manager = manager
        except (AttributeError, TypeError):
            pass
    return manager, True


class McpResourceEventBridge:
    """Manager-wide resource sink → Atlas event stream + a queryable ring.

    The bridge is a plain callable so :meth:`McpManager.set_resource_change_handler`
    can install it directly. It never raises into the MCP client: a WebSocket
    send failure is swallowed (the connection may be gone) and the ring keeps
    the event for the management API.
    """

    def __init__(self, services: Any = None, *, limit: int = 200) -> None:
        self.services = services
        self._events: deque[dict[str, Any]] = deque(maxlen=max(1, int(limit)))
        self._sequence = 0
        self._tasks: set[asyncio.Task[Any]] = set()

    def __call__(self, change: McpResourceChange) -> Any:
        payload = change.as_dict() if hasattr(change, "as_dict") else dict(change)
        uri = payload.get("uri")
        server = str(payload.get("server") or "")
        self._sequence += 1
        event = {
            "event_id": f"mcp-resource:{self._sequence}",
            "at": datetime.now(UTC).isoformat(),
            "server": server,
            "uri": uri,
            "kind": "resource_changed",
            "payload": json_safe(payload.get("payload")),
        }
        self._events.append(event)
        runtime = getattr(self.services, "runtime_mgr", None)
        connections = getattr(runtime, "connections", None)
        if not connections:
            return None
        return self._broadcast(runtime, event)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        count = max(0, int(limit))
        if count == 0:
            return []
        return [dict(item) for item in list(self._events)[-count:][::-1]]

    async def _broadcast(self, runtime: Any, event: Mapping[str, Any]) -> None:
        uri = event.get("uri")
        server = event.get("server") or "MCP"
        message = (
            f"资源已更新：{uri}" if uri else "资源列表已更新"
        )
        data = {
            "server": server,
            "state": "ready",
            "message": message,
            "kind": "resource_changed",
            "uri": uri,
            "event": dict(event),
        }
        send = getattr(runtime, "send", None)
        if not callable(send):
            return
        # Dedicated frame first, then the legacy name for renderers shipped
        # before it. Distinct envelope ids keep an id-keyed store from dropping
        # the legacy frame; the canonical event id stays in ``data.event``.
        for wire_event in (MCP_RESOURCE_EVENT, MCP_RESOURCE_LEGACY_EVENT):
            envelope = {
                "type": "agent_event",
                "run_id": "mcp",
                "event_id": (
                    f"mcp:{event.get('event_id')}"
                    if wire_event == MCP_RESOURCE_EVENT
                    else f"mcp:{event.get('event_id')}:legacy"
                ),
                "sequence": self._sequence,
                "timestamp": event.get("at"),
                "event": wire_event,
                "data": data,
            }
            for conn_id in list(getattr(runtime, "connections", {})):
                try:
                    await send(conn_id, envelope)
                except (OSError, RuntimeError, TimeoutError) as exc:  # noqa: BLE001 - a dead socket is not a startup bug
                    log.debug(
                        "mcp.resource_broadcast_failed",
                        conn_id=conn_id,
                        event=wire_event,
                        error_type=type(exc).__name__,
                    )
                    continue

    async def wait_for_pending(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def install_resource_event_bridge(
    manager: McpManager,
    services: Any = None,
) -> McpResourceEventBridge:
    """Install one bridge on a manager and return it (idempotent by caller)."""
    bridge = McpResourceEventBridge(services)
    manager.set_resource_change_handler(bridge)
    return bridge


async def _emit_oauth_required_events(services: Any, report: McpStartupReport) -> None:
    """Broadcast one ``mcp.oauth.required`` frame per server that needs reauth.

    The manager reports a failed connection as ``Type: message`` text; OAuth
    failures are the subset whose text names authorization/401/403. This is a
    classification for the UI hint only — the connection is still reported
    through the normal startup report, and this helper never raises.
    """
    if services is None or not report.failed:
        return
    from atlas.api.live_events import broadcast_event
    from atlas.mcp.auth_hints import looks_like_auth_failure, oauth_paths, scrubbed_detail

    for name, failure in report.failed.items():
        if not looks_like_auth_failure(failure):
            continue
        authorize_path, status_path = oauth_paths(name)
        try:
            await broadcast_event(services, "mcp.oauth.required", {
                "server": name,
                "reason": "startup_authorization_failed",
                "detail": scrubbed_detail(failure),
                "authorize_path": authorize_path,
                "status_path": status_path,
            })
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            log.debug("mcp.oauth_required_broadcast_failed", server=name, exc_info=True)


async def autostart_mcp_manager(
    services: Any,
    *,
    config: Any = None,
    registry: Any = None,
    context: McpOwnerContext | None = None,
    client_factory: Callable[[McpConnection], Any] | None = None,
    install_bridge: bool = True,
    timeout: float | None = None,
) -> McpStartupReport:
    """Load config, start every server, register tools, and bridge resources.

    Every failure is recorded in the report; the caller (lifespan) logs it and
    continues. ``timeout`` bounds the whole mount (the per-server connect
    timeout still applies inside the manager).
    """
    started_at = time.monotonic()
    report = McpStartupReport(enabled=manager_autostart_enabled(config))
    if not report.enabled:
        report.error = "disabled_by_config"
        report.duration_ms = int((time.monotonic() - started_at) * 1000)
        return report

    manager, created = build_manager_for_services(
        services, context=context, client_factory=client_factory,
    )
    manager_context = getattr(manager, "context", None) or context or McpOwnerContext()
    loaded = load_server_specs(config, context=manager_context)
    report.specs = len(loaded.specs)
    report.skipped.update(loaded.skipped)
    if not loaded.specs:
        report.bridge_installed = bool(getattr(manager, "resource_change_handler", None))
        report.duration_ms = int((time.monotonic() - started_at) * 1000)
        return report

    # W8-2: this manager now owns the configured ``tools.servers`` table. The
    # legacy multi-server facade (started by deferred startup) checks
    # this claim and skips its own auto-connect, so each configured server is
    # spawned once by one owner. Explicit legacy connects remain available.
    claim = getattr(manager, "claim_default_path", None)
    if callable(claim):
        claim()

    for spec in loaded.specs:
        try:
            live = manager.get_server(spec.name)
            if live is not None and getattr(manager, "status_for", None) is not None:
                state = manager.status_for(spec.name).get("state")
                if state in {"running", "starting", "stopping"}:
                    report.skipped[spec.name] = f"already_{state}"
                    continue
            manager.add_server(spec, replace_existing=True)
        except (McpError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:  # noqa: BLE001 - one spec, one row
            report.failed[spec.name] = f"{type(exc).__name__}: {exc}"

    async def start_one(name: str) -> None:
        try:
            status = await manager.start_server(name)
        except asyncio.CancelledError:
            raise
        except (McpError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:  # noqa: BLE001 - a broken server degrades
            report.failed[name] = f"{type(exc).__name__}: {exc}"
            # Keep machine-readable state/reason beside the concise startup
            # error so diagnostics surfaces can explain auth/config/transport
            # failures without parsing exception prose.
            try:
                status = manager.status_for(name)
                report.diagnostics[name] = {
                    "state": status.get("state"),
                    "client_state": status.get("client_state"),
                    "error": status.get("error"),
                    "last_error": status.get("last_error"),
                    "last_error_code": (status.get("stats") or {}).get("last_error_code"),
                }
            except (McpError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                report.diagnostics[name] = {"state": "failed", "error": "status_unavailable"}
            return
        report.started[name] = status

    try:
        limit = int(_config_value(config, "mcp.manager.startup_concurrency", 8) or 8)
    except (TypeError, ValueError):
        limit = 8
    semaphore = asyncio.Semaphore(max(1, min(32, limit)))

    async def start_all() -> None:
        # Servers are independent processes. A stdio server that is missing or
        # slow must not add its full connect timeout to every server after it,
        # so the whole table starts under one bounded fan-out. The per-server
        # timeout inside the manager still bounds each connect attempt.
        pending = [
            spec.name
            for spec in loaded.specs
            if spec.name not in report.skipped and spec.name not in report.failed
        ]

        async def bounded(name: str) -> None:
            async with semaphore:
                await start_one(name)

        results = await asyncio.gather(*(bounded(name) for name in pending), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                report.error = report.error or f"{type(result).__name__}: {result}"

    try:
        if timeout is None:
            await start_all()
        else:
            await asyncio.wait_for(start_all(), timeout=max(0.1, float(timeout)))
    except TimeoutError:
        report.error = "startup_timeout"
    except (McpError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError) as exc:  # noqa: BLE001 - never block the lifespan
        report.error = f"{type(exc).__name__}: {exc}"

    if registry is None:
        from atlas.engine.tools.registry import registry as registry_singleton

        registry = registry_singleton
    try:
        report.registered = manager.register_all(registry)
    except (McpError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError) as exc:  # noqa: BLE001 - tool registration is auxiliary
        report.error = report.error or f"register_failed: {type(exc).__name__}: {exc}"

    if install_bridge and getattr(manager, "resource_change_handler", None) is None:
        install_resource_event_bridge(manager, services)
    report.bridge_installed = (
        getattr(manager, "resource_change_handler", None) is not None
    )

    # W8-2 follow-up: the manager owns every connection, but shipped readers
    # (``/api/tools``, ``/api/mcp/servers``, ``/api/mcp/resources*``) still read
    # the legacy ``services.mcp_client`` shape. Bind a read-only view over the
    # manager so retiring the legacy auto-connect does not empty those routes.
    # ``services.mcp_client``'s previous object is preserved on the view for the
    # explicit ``connect_configured=True`` compatibility path.
    if services is not None:
        try:
            from atlas.mcp.legacy_view import bind_manager_legacy_view

            bind_manager_legacy_view(services, manager)
            report.legacy_view_bound = True
        except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError) as exc:  # noqa: BLE001 - a view failure must not stop MCP
            log.warning(
                "mcp.legacy_view_bind_failed",
                error_type=type(exc).__name__,
            )

    report.duration_ms = int((time.monotonic() - started_at) * 1000)
    await _emit_oauth_required_events(services, report)
    log.info(
        "mcp.manager_autostart",
        created=created,
        specs=report.specs,
        started=len(report.started),
        failed=len(report.failed),
        skipped=len(report.skipped),
        registered=sum(len(names) for names in report.registered.values()),
        bridge=report.bridge_installed,
        duration_ms=report.duration_ms,
    )
    return report
