"""The catalog introspection provider.

The catalog is the one place a person (or an agent) can ask "what does Atlas
actually have, and where does each piece live?" without grepping the tree. The
tests pin the two properties that make it trustworthy:

* every section exists even when no application/services are built (a missing
  subsystem must say "unavailable", not silently look empty);
* the static registries (channels, capabilities, commands) feed real rows.
"""

from __future__ import annotations

import json

import pytest

from atlas.introspect import registry

pytestmark = pytest.mark.unit

_EXPECTED_KINDS = [
    "view",
    "settings",
    "shortcut",
    "capability",
    "route",
    "service",
    "tool",
    "event",
    "skill",
    "config",
    "model",
    "channel",
    "command",
    "startup",
    "path",
]


async def _inventory(payload: dict | None = None) -> dict:
    return (await registry.query("catalog", "inventory", payload or {}))["result"]


def test_catalog_is_registered() -> None:
    ids = [provider.id for provider in registry.providers()]
    assert "catalog" in ids
    assert ids.count("catalog") == 1
    # Catalog is the entry point of the introspection surface.
    assert ids[0] == "catalog"


def test_manifest_is_json_serialisable_and_declares_inventory() -> None:
    manifest = registry.describe("catalog")
    assert manifest["id"] == "catalog"
    assert [method["name"] for method in manifest["methods"]] == ["inventory"]
    json.dumps(manifest)


async def test_inventory_lists_every_section_without_a_built_app() -> None:
    result = await _inventory()
    assert result["schema_version"] == 1
    assert result["generated_at"]
    assert [section["kind"] for section in result["sections"]] == _EXPECTED_KINDS

    by_kind = {section["kind"]: section for section in result["sections"]}
    # Static registries are alive even without a FastAPI app or AppServices.
    assert by_kind["capability"]["count"] > 0
    assert by_kind["channel"]["count"] >= 10
    assert by_kind["command"]["count"] >= 50
    assert by_kind["startup"]["count"] >= 10

    # Missing subsystems must report unavailable, not a fake zero.
    assert by_kind["route"]["status"] == "unavailable"
    assert by_kind["service"]["status"] == "unavailable"
    assert by_kind["route"]["note"]

    # Frontend-owned sections carry metadata only until the settings panel
    # fills them from the real navigation/shortcut registries.
    for kind in ("view", "settings", "shortcut"):
        assert by_kind[kind]["status"] == "frontend"
        assert by_kind[kind]["count"] is None

    json.dumps(result)


async def test_inventory_entries_have_the_uniform_shape() -> None:
    result = await _inventory()
    required = {"kind", "name", "group", "description", "location", "status", "meta"}
    assert result["entries"]
    for entry in result["entries"]:
        assert required <= set(entry)
        assert entry["kind"] in _EXPECTED_KINDS
        assert entry["name"], f"空名称的索引项：{entry}"
        assert isinstance(entry["meta"], dict)

    counts = {}
    for entry in result["entries"]:
        counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
    for section in result["sections"]:
        if section["status"] != "frontend":
            assert section["count"] == counts.get(section["kind"], 0)


async def test_inventory_filters_by_kind() -> None:
    result = await _inventory({"kinds": ["capability", "channel"]})
    assert [section["kind"] for section in result["sections"]] == ["capability", "channel"]
    assert {entry["kind"] for entry in result["entries"]} <= {"capability", "channel"}
    assert any(entry["kind"] == "capability" for entry in result["entries"])
    assert any(entry["kind"] == "channel" for entry in result["entries"])


async def test_inventory_filters_by_search() -> None:
    result = await _inventory({"search": "telegram"})
    assert result["entries"]
    assert all(
        "telegram" in json.dumps(entry, ensure_ascii=False).lower()
        for entry in result["entries"]
    )


def test_how_to_add_is_declared_for_every_section() -> None:
    from atlas.introspect.providers import catalog

    for spec in catalog._SECTION_SPECS:
        assert spec.get("how_to_add"), f"{spec['kind']} 缺少新增指引"
        assert spec.get("source"), f"{spec['kind']} 缺少真源路径"
