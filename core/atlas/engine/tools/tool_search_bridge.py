"""Registration and handler binding for the progressive-disclosure bridge tools.

The three bridge tools delegate to :mod:`atlas.engine.tools.tool_search` and are
registered idempotently into the live Atlas ``ToolRegistry``. Callers that keep
their own model-facing pool (for example the kernel pruner) can install a
provider instead of being re-read from the registry::

    configure_bridge(tool_defs_provider=pool.snapshot, dispatcher=executor)

Both hooks are optional; the defaults read the live registry and dispatch
through ``registry.dispatch``.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Callable, Optional

from atlas.engine.tools import tool_search as _search
from atlas.engine.tools.registry import registry as _default_registry

logger = logging.getLogger("atlas.engine.tools.tool_search_bridge")

ToolDefsProvider = Callable[[], list[dict[str, Any]]]
ToolDispatcher = Callable[[str, dict[str, Any]], Any]

# Per-task binding: a multiplexed process serves several sessions, so the tool
# pool must follow the current task rather than a module global.
_tool_defs_provider: ContextVar[Optional[ToolDefsProvider]] = ContextVar(
    "_atlas_bridge_tool_defs_provider", default=None)
_dispatcher: ContextVar[Optional[ToolDispatcher]] = ContextVar(
    "_atlas_bridge_dispatcher", default=None)


def configure_bridge(*, tool_defs_provider: Optional[ToolDefsProvider] = None,
                     dispatcher: Optional[ToolDispatcher] = None) -> None:
    """Install the current task's tool-defs provider and dispatcher."""
    _tool_defs_provider.set(tool_defs_provider)
    _dispatcher.set(dispatcher)


def _registry_tool_defs(reg: Any = None) -> list[dict[str, Any]]:
    """The live registry as OpenAI-style tool defs (bridge tools included; they are stripped).

    ``get_definitions`` is used so tools whose ``check_fn`` fails are not exposed
    through the bridge (the bridge must not surface an uncallable tool), and
    runtime schema overrides stay in sync with the model-facing list.
    """
    live = reg or _default_registry
    names = {entry.name for entry in live.get_all_entries()}
    return live.get_definitions(names) if names else []


def _resolve_tool_defs() -> list[dict[str, Any]]:
    provider = _tool_defs_provider.get()
    if provider is None:
        return _registry_tool_defs()
    try:
        value = provider()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        logger.warning("bridge tool-defs provider failed: %s", exc)
        return _registry_tool_defs()
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else _registry_tool_defs()


def _default_dispatch(name: str, arguments: dict[str, Any]) -> Any:
    return _default_registry.dispatch(name, arguments)


def dispatch_bridge_tool(name: str, args: dict[str, Any]) -> str | dict[str, Any]:
    """Dispatch one bridge call against the current task's pool (kernel/engine callers)."""
    return _search.dispatch_tool_search(
        name, args, _resolve_tool_defs(),
        dispatcher=_dispatcher.get() or _default_dispatch)


def _bridge_handler(bridge_name: str) -> Callable[..., Any]:
    def handler(args: dict[str, Any], **kwargs: Any) -> Any:
        dispatcher = _dispatcher.get()
        if dispatcher is None:
            forwarded = {key: kwargs[key] for key in ("session_id", "task_id", "user_task")
                         if key in kwargs}

            def dispatcher(name: str, arguments: dict[str, Any]) -> Any:
                return _default_registry.dispatch(name, arguments, **forwarded)

        return _search.dispatch_tool_search(
            bridge_name, args, _resolve_tool_defs(), dispatcher=dispatcher)

    handler.__name__ = f"{bridge_name}_bridge_handler"
    return handler


def _flattened_schema(schema: dict[str, Any]) -> dict[str, Any]:
    fn = schema.get("function") if isinstance(schema, dict) else None
    if not isinstance(fn, dict):
        raise ValueError("bridge schema is malformed")
    return {
        "name": str(fn.get("name") or ""),
        "description": str(fn.get("description") or ""),
        "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
    }


def register_bridge_tools(reg: Any = None) -> list[str]:
    """Register ``tool_search`` / ``tool_describe`` / ``tool_call`` (idempotent).

    Returns the names that are present after the call. An existing registration
    is left untouched, so repeated startup wiring cannot duplicate or replace a
    tool another component bound first.
    """
    live = reg or _default_registry
    registered: list[str] = []
    for schema in _search.bridge_tool_schemas(0):
        flattened = _flattened_schema(schema)
        name = flattened["name"]
        if not name:
            continue
        if live.get_entry(name) is not None:
            registered.append(name)
            continue
        live.register(
            name=name,
            toolset="atlas",
            schema=flattened,
            handler=_bridge_handler(name),
            is_async=False,
            description=flattened["description"],
            override=True,
        )
        registered.append(name)
    return registered


__all__ = ["configure_bridge", "dispatch_bridge_tool", "register_bridge_tools"]