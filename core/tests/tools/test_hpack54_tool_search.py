"""HPACK-54 progressive disclosure probes over 100 real registry tools."""

from __future__ import annotations

import json
import math

import pytest

pytestmark = pytest.mark.unit

_ALPHA_COUNT = 50
_BETA_COUNT = 50


@pytest.fixture(scope="module")
def fake_tools():
    from atlas.engine.tools.registry import registry

    calls: dict[str, list[dict]] = {}
    registered: list[str] = []

    def add(name: str, toolset: str, description: str) -> None:
        def handler(args, **_kwargs):
            calls.setdefault(name, []).append(dict(args))
            return json.dumps({"ok": True, "tool": name, "title": args.get("title", "")})

        registry.register(
            name=name,
            toolset=toolset,
            schema={
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["title"],
                    "additionalProperties": False,
                },
            },
            handler=handler,
            override=True,
        )
        registered.append(name)

    for index in range(_ALPHA_COUNT):
        add(
            f"mcp__alpha__create_issue_{index}", "mcp-alpha",
            "Create an issue in the alpha tracker with a title, body, labels and assignee metadata "
            "for the engineering team.",
        )
    for index in range(_BETA_COUNT):
        add(
            f"mcp__beta__calendar_event_{index}", "mcp-beta",
            "Create a calendar event in the beta scheduler with attendees, location, reminders and "
            "conference details for the team.",
        )
    try:
        yield {"names": list(registered), "calls": calls}
    finally:
        for name in registered:
            registry.deregister(name)


@pytest.fixture(scope="module")
def bridge_tools():
    from atlas.engine.tools.registry import registry
    from atlas.engine.tools.tool_search_bridge import register_bridge_tools

    names = register_bridge_tools(registry)
    register_bridge_tools(registry)  # idempotent
    yield names
    for name in names:
        registry.deregister(name)


def _tool_defs(names):
    from atlas.engine.tools.registry import registry

    entry_defs = []
    for name in names:
        entry = registry.get_entry(name)
        entry_defs.append({"type": "function", "function": {**entry.schema, "name": name}})
    return entry_defs


def _config():
    from atlas.engine.tools.tool_search import ToolSearchConfig

    return ToolSearchConfig.from_raw({
        "enabled": "on", "listing": "on", "listing_max_tokens": 4000,
        "search_default_limit": 5, "max_search_limit": 25,
    })


def test_classify_and_assemble_three_tiers(fake_tools):
    from atlas.engine.tools.tool_search import (
        BRIDGE_TOOL_NAMES,
        _deferrable_in,
        assemble_tool_defs,
    )
    from atlas.engine.tools.tool_search_catalog import build_catalog_listing_with_form

    defs = _tool_defs(fake_tools["names"])
    config = _config()
    deferrable = _deferrable_in(defs, config)
    assert len(deferrable) == 100

    full_text, full_form = build_catalog_listing_with_form(deferrable, max_tokens=10**9)
    assert full_form == "full"
    full_tokens = math.ceil(len(full_text) / 4)

    full = assemble_tool_defs(defs, budget=10**9, config=config)
    assert full.activated is True
    assert full.tier == 1
    assert full.deferred_count == 100
    assert full.listing_form == "full"
    assert {block["function"]["name"] for block in full.tool_defs} == set(BRIDGE_TOOL_NAMES)

    names_only = assemble_tool_defs(defs, budget=full_tokens - 1, config=config)
    assert names_only.tier == 2
    assert names_only.listing_form in {"names", "mixed", "groups"}
    assert any(
        block["function"]["name"] == "tool_search"
        and "Deferred tool catalog" in block["function"]["description"]
        for block in names_only.tool_defs
    )

    bare = assemble_tool_defs(defs, budget=5, config=config)
    assert bare.tier == 3
    assert bare.listing_form == "none"
    tool_search_block = next(
        block for block in bare.tool_defs if block["function"]["name"] == "tool_search")
    assert "Deferred tool catalog" not in tool_search_block["function"]["description"]

    # Pruner integration: pin the kept pool as visible, defer everything else.
    pinned_name = fake_tools["names"][0]
    pinned = assemble_tool_defs(
        defs, budget=10**9, config=config, visible_names=frozenset({pinned_name}))
    pinned_names = {block["function"]["name"] for block in pinned.tool_defs}
    assert pinned_name in pinned_names
    assert pinned.deferred_count == 99
    assert pinned_names & set(BRIDGE_TOOL_NAMES) == set(BRIDGE_TOOL_NAMES)

    # Idempotent: assembling the same live pool twice yields the same bridge.
    again = assemble_tool_defs(defs, budget=10**9, config=config)
    assert again.activated is True
    assert {b["function"]["name"] for b in again.tool_defs} == set(BRIDGE_TOOL_NAMES)
    assert again.deferred_count == 100


def test_assemble_passthrough_when_disabled(fake_tools):
    from atlas.engine.tools.tool_search import ToolSearchConfig, assemble_tool_defs

    defs = _tool_defs(fake_tools["names"])
    result = assemble_tool_defs(defs, config=ToolSearchConfig.from_raw({"enabled": "off"}))
    assert result.activated is False
    assert len(result.tool_defs) == 100


def test_tool_search_hits_target_with_rare_token_gate(fake_tools):
    from atlas.engine.tools.tool_search import dispatch_tool_search

    defs = _tool_defs(fake_tools["names"])
    raw = dispatch_tool_search(
        "tool_search", {"queries": ["alpha create issue"], "limit": 5}, defs, config=_config())
    payload = json.loads(raw)

    assert payload["total_available"] == 100
    matches = payload["results"][0]["matches"]
    assert "mcp__alpha__create_issue_0" in matches
    assert all(name.startswith("mcp__alpha__") for name in matches)
    record = payload["tools"]["mcp__alpha__create_issue_0"]
    assert record["source"] == "mcp"
    assert record["source_name"] == "mcp-alpha"
    assert record["required"] == ["title"]

    # A query whose intent word no tool carries admits nothing.
    empty = json.loads(dispatch_tool_search(
        "tool_search", {"queries": ["zzzunfindable"]}, defs, config=_config()))
    assert empty["results"][0]["matches"] == []


def test_tool_describe_returns_exact_schema(fake_tools):
    from atlas.engine.tools.tool_search import dispatch_tool_search

    defs = _tool_defs(fake_tools["names"])
    name = "mcp__beta__calendar_event_7"
    payload = json.loads(dispatch_tool_search(
        "tool_describe", {"names": [name, "mcp__missing__tool"]}, defs, config=_config()))

    described = payload["tools"][name]
    assert described["parameters"]["required"] == ["title"]
    assert "calendar event" in described["description"].lower()
    assert payload["not_found"] == ["mcp__missing__tool"]


def test_tool_call_dispatches_real_handler(fake_tools):
    from atlas.engine.tools.tool_search import dispatch_tool_search

    defs = _tool_defs(fake_tools["names"])
    name = "mcp__alpha__create_issue_3"
    raw = dispatch_tool_search(
        "tool_call",
        {"calls": [{"name": name, "arguments": {"title": "Crash on launch", "body": "trace"}}]},
        defs, config=_config())

    assert isinstance(raw, str)
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["tool"] == name
    assert fake_tools["calls"][name][-1] == {"title": "Crash on launch", "body": "trace"}


def test_tool_call_argument_validation_and_scope_rejections(fake_tools):
    from atlas.engine.tools.tool_search import dispatch_tool_search, resolve_underlying_call

    defs = _tool_defs(fake_tools["names"])
    config = _config()
    name = "mcp__alpha__create_issue_4"

    missing = json.loads(dispatch_tool_search(
        "tool_call", {"calls": [{"name": name, "arguments": {}}]}, defs, config=config))
    assert "missing required" in missing["error"]
    assert name not in fake_tools["calls"]

    bridge, _, error = resolve_underlying_call("tool_search", {"queries": ["x"]}, config=config)
    assert bridge is None and "bridge tool" in error

    underlying, args, error = resolve_underlying_call("read_file", {"path": "x"}, config=config)
    assert underlying is None and "directly-listed" in error

    unknown, _, error = resolve_underlying_call("mcp__nope__tool", {}, config=config)
    assert unknown is None and "not a known deferred tool" in error

    resolved, arguments, error = resolve_underlying_call(
        name, {"title": "ok"}, config=config,
        deferrable_names=frozenset(fake_tools["names"]))
    assert error is None and resolved == name and arguments == {"title": "ok"}


def test_bridge_registration_and_registry_dispatch(fake_tools, bridge_tools):
    from atlas.engine.tools.registry import registry
    from atlas.engine.tools.tool_search import BRIDGE_TOOL_NAMES

    assert set(bridge_tools) == set(BRIDGE_TOOL_NAMES)
    for name in BRIDGE_TOOL_NAMES:
        entry = registry.get_entry(name)
        assert entry is not None and entry.toolset == "atlas"
    definitions = registry.get_definitions(set(BRIDGE_TOOL_NAMES))
    assert {item["function"]["name"] for item in definitions} == set(BRIDGE_TOOL_NAMES)

    raw = registry.dispatch("tool_search", {"queries": ["beta calendar event"], "limit": 3})
    payload = json.loads(raw)
    assert payload["results"][0]["matches"]
    assert all(name.startswith("mcp__beta__") for name in payload["results"][0]["matches"])

    underlying = "mcp__beta__calendar_event_9"
    raw = registry.dispatch(
        "tool_call",
        {"calls": [{"name": underlying, "arguments": {"title": "Standup"}}]},
    )
    assert json.loads(raw)["ok"] is True
    assert fake_tools["calls"][underlying][-1] == {"title": "Standup"}


def test_config_from_raw_clamps_values():
    from atlas.engine.tools.tool_search import ToolSearchConfig, listing_token_budget

    config = ToolSearchConfig.from_raw({
        "enabled": "YES", "threshold_pct": -5, "search_default_limit": 99,
        "max_search_limit": 3, "listing_max_tokens": 1, "defer": "not-a-list",
    })
    assert config.enabled == "on"
    assert config.threshold_pct == 0.0
    assert config.search_default_limit == 3  # clamped to max_search_limit
    assert config.max_search_limit == 3
    assert config.listing_max_tokens == 200
    assert config.effective_defer_tools == frozenset()
    assert listing_token_budget(config, 100_000) == 0  # 0% of context
    assert listing_token_budget(config, None) == 200  # unknown context uses the 10K leg
    normal = ToolSearchConfig.from_raw({"threshold_pct": 5, "listing_max_tokens": 200})
    assert listing_token_budget(normal, 100_000) == 200
    assert listing_token_budget(normal, None) == 200