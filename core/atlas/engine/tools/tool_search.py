"""Progressive tool disclosure for the Atlas engine.

Deferrable tools are removed from the model-visible array and replaced by three
bridge tools — ``tool_search`` / ``tool_describe`` / ``tool_call``. Search is
BM25 over the existing :mod:`atlas.engine.tools.tool_search_catalog` catalog
(including its rare-token admission gate); describe serves exact schemas; call
resolves one underlying deferred tool, validates its arguments, and dispatches
it through the live registry. The embedded catalog listing degrades with the
token budget: full listing → names only → bare bridge.

The catalog is stateless: it is rebuilt from the live tool defs on every call.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from atlas.engine.tools.registry import tool_error
from atlas.engine.tools.tool_search_catalog import (
    BRIDGE_TOOL_NAMES,
    CHARS_PER_TOKEN,
    TOOL_CALL_NAME,
    TOOL_DESCRIBE_NAME,
    TOOL_SEARCH_NAME,
    CatalogEntry,
    _corpus_stats,
    _fn,
    _registry_entry,
    _registry_toolset,
    build_catalog,
    build_catalog_listing_with_form,
    search_catalog,
)
from atlas.engine.tools.tool_search_validation import (
    normalize_tool_call_entries,
    validate_deferred_call_args,
)

logger = logging.getLogger("atlas.engine.tools.tool_search")

_MAX_QUERIES_PER_CALL = 7
_MAX_DESCRIBE_NAMES_PER_CALL = 10

# Names that never defer: the tools every turn needs directly.
_CORE_TOOL_NAMES = frozenset({
    "read_file", "write_file", "patch", "search_files", "terminal",
    "process_manage", "todo_list", "clarify", "execute_code", "new_context_window",
    "session_search", "delegate_task",
})

# Toolset names whose tools stay direct (never deferred) unless named in ``defer``.
_DIRECT_SURFACE_TOOLSETS: frozenset[str] = frozenset()

_DEFAULT_DEFERRED_TOOLS: frozenset[str] = frozenset()


def _core_tool_names() -> frozenset[str]:
    """Names that never defer by default (kept as a function for the validator import)."""
    return _CORE_TOOL_NAMES


@dataclass(frozen=True)
class ToolSearchConfig:
    """Resolved tool-search configuration for one assembly."""

    enabled: str  # "auto" | "on" | "off"
    threshold_pct: float  # listing budget as % of context; bounds listing, not activation
    search_default_limit: int
    max_search_limit: int
    listing: str = "auto"  # "auto"/"on" embed listing; "off" bare bridge
    listing_max_tokens: int = 4000
    defer_tools: Optional[frozenset] = None

    @property
    def effective_defer_tools(self) -> frozenset:
        return _DEFAULT_DEFERRED_TOOLS if self.defer_tools is None else self.defer_tools

    @classmethod
    def from_raw(cls, raw: Any) -> "ToolSearchConfig":
        """Build from a raw dict / legacy bool / None; every field is clamped."""
        if not isinstance(raw, dict):
            raw = {"enabled": "off" if raw is False else "auto"}
        max_search_limit = _clamped_int(raw.get("max_search_limit"), 25, 1, 50)
        defer_raw = raw.get("defer")
        if defer_raw is not None and not isinstance(defer_raw, (list, tuple, set)):
            logger.warning(
                "tools.tool_search.defer is %r, expected a list of tool names; using the default.",
                defer_raw)
            defer_raw = None
        return cls(
            enabled=_tri_state(raw.get("enabled", "auto")),
            threshold_pct=max(0.0, min(100.0, _safe_float(raw.get("threshold_pct"), 5.0))),
            search_default_limit=_clamped_int(
                raw.get("search_default_limit"), 5, 1, max_search_limit),
            max_search_limit=max_search_limit,
            listing=_tri_state(raw.get("listing", "auto")),
            listing_max_tokens=_clamped_int(raw.get("listing_max_tokens"), 4000, 200, 60000),
            defer_tools=(frozenset(str(n).strip() for n in defer_raw if str(n).strip())
                         if isinstance(defer_raw, (list, tuple, set)) else None),
        )


_TRI_STATE_ALIASES = {"true": "on", "1": "on", "yes": "on", "false": "off", "0": "off", "no": "off"}


def _tri_state(value: Any) -> str:
    text = str(value).strip().lower()
    return _TRI_STATE_ALIASES.get(text, text if text in ("auto", "on", "off") else "auto")


def _clamped_int(value: Any, fallback: int, lo: int, hi: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = fallback
    return max(lo, min(hi, value))


def _safe_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def load_tool_search_config() -> ToolSearchConfig:
    """``tools.tool_search`` from the Atlas TOML config; defaults on any failure."""
    try:
        from atlas.engine.config import load_config

        tools = (load_config() or {}).get("tools")
        raw = tools.get("tool_search") if isinstance(tools, dict) else None
        return ToolSearchConfig.from_raw(raw)
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        logger.debug("Failed to load tool-search config: %s", exc)
        return ToolSearchConfig.from_raw(None)


def is_deferrable_tool_name(name: str, defer_tools: Optional[frozenset] = None) -> bool:
    """True when a tool is eligible for deferral.

    Bridge names never defer; explicit ``defer`` entries always defer; core names
    never defer; every other registered tool defers. Unregistered names never
    defer because the bridge could not dispatch them.
    """
    if name in BRIDGE_TOOL_NAMES:
        return False
    if defer_tools is not None and name in defer_tools:
        return True
    if name in _CORE_TOOL_NAMES:
        return False
    toolset = _registry_toolset(name)
    if toolset is None:
        return False
    return toolset.startswith("mcp-") or toolset not in _DIRECT_SURFACE_TOOLSETS


def _tool_def_names(tool_defs: Iterable[dict[str, Any]]) -> Iterable[str]:
    return (_fn(td).get("name", "") for td in tool_defs)


def session_tool_names(tool_defs: Iterable[dict[str, Any]]) -> frozenset[str]:
    """Every tool name in the session's ``tool_defs``."""
    return frozenset(n for n in _tool_def_names(tool_defs) if n)


def classify_tools(tool_defs: list[dict[str, Any]], defer_tools: Optional[frozenset] = None,
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a tool-defs list into (visible, deferrable); bridge tools are dropped."""
    visible: list[dict[str, Any]] = []
    deferrable: list[dict[str, Any]] = []
    for td, name in zip(tool_defs, _tool_def_names(tool_defs)):
        if name not in BRIDGE_TOOL_NAMES:
            (deferrable if is_deferrable_tool_name(name, defer_tools) else visible).append(td)
    return visible, deferrable


def _deferrable_in(tool_defs: list[dict[str, Any]], config: Optional[ToolSearchConfig] = None,
                   ) -> list[dict[str, Any]]:
    config = config or load_tool_search_config()
    return classify_tools(tool_defs, config.effective_defer_tools)[1]


def estimate_tokens_from_schemas(tool_defs: Iterable[dict[str, Any]]) -> int:
    """Token cost via the chars/4 rule (order-of-magnitude precision suffices)."""
    def _chars(td: dict[str, Any]) -> int:
        try:
            return len(json.dumps(td, ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError):
            return len(str(td))
    return math.ceil(sum(map(_chars, tool_defs)) / CHARS_PER_TOKEN)


def should_activate(config: ToolSearchConfig, deferrable_tokens: int,
                    context_length: Optional[int] = None) -> bool:
    """``"off"`` never activates; otherwise any deferrable tool activates the bridge."""
    if config.enabled == "off":
        return False
    return deferrable_tokens > 0


def listing_token_budget(config: ToolSearchConfig, context_length: Optional[int]) -> int:
    """``min(listing_max_tokens, threshold_pct% of context)``; 10K pct leg when unknown."""
    pct_leg = (int(context_length * (config.threshold_pct / 100.0))
               if context_length and context_length > 0 else 10_000)
    return max(0, min(config.listing_max_tokens, pct_leg))


def _bridge_schema(name: str, description: str, properties: dict[str, Any],
                   required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


def _search_description(deferred_count: int, listing: Optional[str], listing_form: str) -> str:
    desc = (
        (f"Search {deferred_count} additional tools that are loaded on demand. "
         if deferred_count else "Search the deferred tool catalog. ")
        + "Send one keyword query per capability you need; returns matching tool names "
        f"and descriptions. Then `{TOOL_DESCRIBE_NAME}` loads schemas and `{TOOL_CALL_NAME}` "
        "invokes. Tools already in your tool list need no search."
    )
    if not listing:
        return desc
    return (
        desc
        + "\n\nEvery tool listed below exists: never call it unavailable, and go straight to "
        f"`{TOOL_DESCRIBE_NAME}` when you see the exact name.\n\n"
        + listing
    )


def bridge_tool_schemas(deferred_count: int, listing: Optional[str] = None,
                        listing_form: str = "") -> list[dict[str, Any]]:
    """The three bridge schemas injected in place of deferred tools."""
    return [
        _bridge_schema(
            TOOL_SEARCH_NAME,
            _search_description(deferred_count, listing, listing_form),
            {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "One query per capability: service + action + object keywords "
                        "(e.g. ['linear create issue']), never a question; every word must "
                        "match tool text. Searched in order."
                    ),
                },
                "limit": {"type": "integer", "description": "Max matches per query (default 5)."},
            },
            ["queries"],
        ),
        _bridge_schema(
            TOOL_DESCRIBE_NAME,
            f"Load the full JSON schemas for tools returned by `{TOOL_SEARCH_NAME}`. "
            f"Required before `{TOOL_CALL_NAME}` if a tool's parameters are unknown. "
            "Batch every schema you need into one call.",
            {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exact tool names (as returned by tool_search). A single string is accepted.",
                },
            },
            ["names"],
        ),
        _bridge_schema(
            TOOL_CALL_NAME,
            "Invoke one deferred tool. Arguments must match the schema from "
            f"`{TOOL_DESCRIBE_NAME}`; approvals and hooks apply as usual.",
            {
                "calls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Exact deferred tool name."},
                            "arguments": {"type": "object", "description": "Arguments matching the tool schema."},
                        },
                        "required": ["name", "arguments"],
                    },
                    "description": "One deferred tool invocation.",
                },
            },
            ["calls"],
        ),
    ]


@dataclass
class AssemblyResult:
    """Outcome of one assembly (tests and observability)."""

    tool_defs: list[dict[str, Any]]
    activated: bool
    deferred_count: int = 0
    deferred_tokens: int = 0
    listing_tokens: int = 0
    # 0 = passthrough; 1 = bridge + full listing; 2 = bridge + names-only listing; 3 = bare bridge.
    tier: int = 0
    listing_form: str = "none"  # "full" | "names" | "groups" | "mixed" | "none"


def assemble_tool_defs(tool_defs: list[dict[str, Any]], budget: Optional[int] = None, *,
                       context_length: Optional[int] = None,
                       config: Optional[ToolSearchConfig] = None,
                       visible_names: Optional[frozenset[str]] = None) -> AssemblyResult:
    """Tool defs the model should see: passthrough when inactive, else deferrable tools
    replaced by the bridge. Idempotent — existing bridge tools are stripped first.

    ``budget`` overrides the listing token budget; the listing degrades
    full → names → bare as it shrinks. ``visible_names`` pins an exact visible
    subset (the pruner's kept pool) and defers everything else instead of using
    the registry-based classification.
    """
    config = config or load_tool_search_config()
    incoming = [td for td, name in zip(tool_defs, _tool_def_names(tool_defs))
                if name not in BRIDGE_TOOL_NAMES]
    if visible_names is None:
        visible, deferrable = classify_tools(incoming, config.effective_defer_tools)
    else:
        visible = []
        deferrable = []
        for td, name in zip(incoming, _tool_def_names(incoming)):
            # Core tools stay visible even when a pinned subset omits them.
            (visible if name in visible_names or name in _CORE_TOOL_NAMES else deferrable).append(td)
    if not deferrable:
        if should_activate(config, 0, context_length):
            return AssemblyResult(
                tool_defs=incoming + bridge_tool_schemas(0), activated=True, tier=3)
        return AssemblyResult(tool_defs=incoming, activated=False)
    deferrable_tokens = estimate_tokens_from_schemas(deferrable)
    if not should_activate(config, deferrable_tokens, context_length):
        return AssemblyResult(
            tool_defs=incoming, activated=False, deferred_count=len(deferrable),
            deferred_tokens=deferrable_tokens, tier=0)
    listing_budget = budget if budget is not None else listing_token_budget(config, context_length)
    listing, listing_form = None, "none"
    if config.listing != "off":
        listing, listing_form = build_catalog_listing_with_form(
            deferrable, max_tokens=max(0, int(listing_budget)))
    if listing and listing_form == "full":
        tier = 1
    elif listing:
        tier = 2
    else:
        tier = 3
    bridge = bridge_tool_schemas(len(deferrable), listing=listing, listing_form=listing_form)
    logger.info(
        "tool_search activated (tier %d): %d visible tools kept, %d deferred (~%d tokens), "
        "listing %s (budget ~%d tokens)",
        tier, len(visible), len(deferrable), deferrable_tokens, listing_form, listing_budget)
    return AssemblyResult(
        tool_defs=visible + bridge, activated=True, deferred_count=len(deferrable),
        deferred_tokens=deferrable_tokens, listing_tokens=int(listing_budget),
        tier=tier, listing_form=listing_form,
    )


def is_bridge_tool(name: str) -> bool:
    return name in BRIDGE_TOOL_NAMES


def _string_list_arg(args: dict[str, Any], key: str, *, dedupe: bool, max_items: int,
                     retry_hint: str) -> tuple[Optional[list[str]], Optional[str]]:
    raw = args.get(key)
    raw = [raw] if isinstance(raw, str) else raw
    if not isinstance(raw, list):
        return None, tool_error(f"{key} is required and must be an array of strings")
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and (not dedupe or text not in out):
            out.append(text)
    if not out:
        return None, tool_error(f"{key} is required and must contain at least one non-empty string")
    if len(out) > max_items:
        return None, tool_error(f"too many {key}: {len(out)} > max {max_items}. {retry_hint}")
    return out, None


def _clip_description(text: str, cap: int = 500) -> str:
    return text if len(text) <= cap else text[:cap] + "…"


def _shared_tool_record(entry: CatalogEntry) -> dict[str, Any]:
    try:
        required = entry.schema["function"]["parameters"]["required"]
    except (TypeError, KeyError, AttributeError):
        required = []
    return {
        "source": entry.source, "source_name": entry.source_name,
        "description": _clip_description(entry.description or ""),
        "required": [r[:64] for r in (required if isinstance(required, list) else [])
                     if isinstance(r, str)][:32],
    }


def dispatch_tool_search(name: str, args: dict[str, Any], tool_defs: list[dict[str, Any]],
                         *, config: Optional[ToolSearchConfig] = None,
                         dispatcher: Optional[Callable[[str, dict[str, Any]], Any]] = None,
                         ) -> str | dict[str, Any]:
    """Dispatch one bridge call by its tool name (``tool_search`` / ``tool_describe`` / ``tool_call``)."""
    if name not in BRIDGE_TOOL_NAMES:
        return tool_error(f"Unknown bridge tool: {name}")
    config = config or load_tool_search_config()
    try:
        if name == TOOL_SEARCH_NAME:
            return _dispatch_search(args, tool_defs, config)
        if name == TOOL_DESCRIBE_NAME:
            return _dispatch_describe(args, tool_defs, config)
        return _dispatch_call(args, tool_defs, config, dispatcher)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError) as exc:
        logger.warning("tool_search bridge %s failed: %s", name, exc)
        return tool_error(f"{name} failed ({type(exc).__name__}): {exc}")


def _dispatch_search(args: dict[str, Any], tool_defs: list[dict[str, Any]],
                     config: ToolSearchConfig) -> str:
    queries, err = _string_list_arg(
        args, "queries", dedupe=False, max_items=_MAX_QUERIES_PER_CALL,
        retry_hint="Retry with fewer, more targeted queries.")
    if err:
        return err
    limit = (config.search_default_limit if args.get("limit") is None
             else _clamped_int(args.get("limit"), config.search_default_limit, 1, config.max_search_limit))
    catalog = build_catalog(_deferrable_in(tool_defs, config))
    stats = _corpus_stats(catalog) if catalog else None
    results: list[dict[str, Any]] = []
    tools_map: dict[str, dict[str, Any]] = {}
    for query in queries:
        hits = search_catalog(catalog, query, limit=limit, corpus_stats=stats)
        for hit in hits:
            tools_map.setdefault(hit.name, _shared_tool_record(hit))
        results.append({"query": query, "matches": [hit.name for hit in hits]})
    payload = {
        "queries": queries,
        "total_available": len(catalog),
        "results": results,
        "tools": tools_map,
    }
    return json.dumps(payload, ensure_ascii=False)


def _dispatch_describe(args: dict[str, Any], tool_defs: list[dict[str, Any]],
                       config: ToolSearchConfig) -> str:
    names, err = _string_list_arg(
        args, "names", dedupe=True, max_items=_MAX_DESCRIBE_NAMES_PER_CALL,
        retry_hint="Retry with fewer names per call.")
    if err:
        return err
    deferrable = _deferrable_in(tool_defs, config)
    by_name = {n: _fn(td) for td, n in zip(deferrable, _tool_def_names(deferrable)) if n}
    tools: dict[str, dict[str, Any]] = {}
    not_found: list[str] = []
    errors: dict[str, str] = {}
    for name in names:
        fn = by_name.get(name)
        if fn is not None:
            tools[name] = {
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {}),
            }
        elif _registry_entry(name) is not None:
            errors[name] = (
                f"'{name}' is a directly-listed tool, not a deferred one; call it directly.")
        else:
            not_found.append(name)
    result: dict[str, Any] = {"tools": tools}
    if not_found:
        result["not_found"] = not_found
        result["hint"] = "Names in not_found are not available. Re-run tool_search to refresh."
    if errors:
        result["errors"] = errors
    return json.dumps(result, ensure_ascii=False)


def _local_batch_error(entries: list[dict[str, Any]]) -> str:
    first = entries[0]
    retry = json.dumps({"calls": [{"name": first["name"], "arguments": first.get("arguments", {})}]},
                       ensure_ascii=False)
    return tool_error(
        f"tool_call accepts exactly one deferred tool per call; you sent {len(entries)}. "
        f"Retry with: {retry}")


def _default_dispatcher(name: str, arguments: dict[str, Any]) -> Any:
    from atlas.engine.tools.registry import registry

    return registry.dispatch(name, arguments)


def _dispatch_call(args: dict[str, Any], tool_defs: list[dict[str, Any]],
                   config: ToolSearchConfig,
                   dispatcher: Optional[Callable[[str, dict[str, Any]], Any]]) -> str | dict[str, Any]:
    entries, err = normalize_tool_call_entries(args)
    if err:
        return err if err.lstrip().startswith("{") else tool_error(err)
    if len(entries) != 1:
        return _local_batch_error(entries)
    deferrable_names = frozenset(_tool_def_names(_deferrable_in(tool_defs, config)))
    underlying, call_args, resolve_error = resolve_underlying_call(
        entries[0]["name"], entries[0]["arguments"], config=config,
        deferrable_names=deferrable_names)
    if resolve_error:
        return resolve_error
    try:
        result = (dispatcher or _default_dispatcher)(underlying, call_args)
    except Exception as exc:  # noqa: BLE001 - a tool failure must stay a tool result
        return tool_error(f"tool_call to '{underlying}' failed: {type(exc).__name__}: {exc}")
    if isinstance(result, (str, dict)):
        return result
    return str(result)


def resolve_underlying_call(name: str, args: dict[str, Any], *,
                            config: Optional[ToolSearchConfig] = None,
                            deferrable_names: Optional[frozenset[str]] = None,
                            ) -> tuple[Optional[str], dict[str, Any], Optional[str]]:
    """Parse a ``tool_call`` invocation into (underlying_name, arguments, error).

    Rejects the bridge tools themselves, direct/core tools, unregistered names,
    and arguments that fail the deferred schema validation.
    """
    if not isinstance(name, str) or not name.strip():
        return None, {}, tool_error("tool_call requires a non-empty tool name")
    name = name.strip()
    if name in BRIDGE_TOOL_NAMES:
        return None, {}, tool_error(
            f"tool_call cannot invoke '{name}' (it is itself a bridge tool)")
    if not isinstance(args, dict):
        return None, {}, tool_error("tool_call arguments must be an object")
    config = config or load_tool_search_config()
    if deferrable_names is not None:
        deferrable = name in deferrable_names
    else:
        deferrable = is_deferrable_tool_name(name, config.effective_defer_tools)
    entry = _registry_entry(name)
    if not deferrable:
        if entry is not None or name in _CORE_TOOL_NAMES:
            return None, {}, tool_error(
                f"'{name}' is a directly-listed tool, not a deferred one. Call it directly "
                "instead of via tool_call.")
        return None, {}, tool_error(
            f"'{name}' is not a known deferred tool. Use tool_search to find the exact name.")
    if entry is None:
        return None, {}, tool_error(
            f"'{name}' is not registered in this session and cannot be invoked through tool_call.")
    validation_error = validate_deferred_call_args(name, dict(args))
    if validation_error:
        return None, {}, validation_error
    return name, dict(args), None


__all__ = [
    "BRIDGE_TOOL_NAMES",
    "TOOL_CALL_NAME",
    "TOOL_DESCRIBE_NAME",
    "TOOL_SEARCH_NAME",
    "AssemblyResult",
    "CatalogEntry",
    "ToolSearchConfig",
    "assemble_tool_defs",
    "bridge_tool_schemas",
    "build_catalog",
    "build_catalog_listing_with_form",
    "classify_tools",
    "dispatch_tool_search",
    "estimate_tokens_from_schemas",
    "is_bridge_tool",
    "is_deferrable_tool_name",
    "listing_token_budget",
    "load_tool_search_config",
    "resolve_underlying_call",
    "search_catalog",
    "session_tool_names",
    "should_activate",
]