"""CDN official-catalog parsing and sync conflict semantics."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from atlas.api import settings_export_router as transfer
from atlas.plugins.official_catalog import (
    OFFICIAL_PLUGIN_SEEDS,
    official_catalog,
    parse_cdn_manifest,
)


def _manifest(**overrides):
    payload = {
        "format": "atlas-official-plugin-catalog",
        "version": 1,
        "cdnUrl": "https://cdn.example.com/official/catalog.json",
        "seeds": [
            {
                "name": "reports",
                "displayName": "Reports",
                "version": "2.0.0",
                "description": "Quarterly report generator",
                "defaultEnabled": True,
                "skills": ["reports"],
                "mcpServers": [],
                "requiredSeedPaths": ["skills/reports/SKILL.md"],
            },
        ],
    }
    payload.update(overrides)
    return payload


def test_cdn_manifest_parses_and_marks_unverified():
    parsed = parse_cdn_manifest(_manifest())
    assert parsed["verified"] is False
    assert parsed["cdnUrl"].startswith("https://")
    assert [seed["name"] for seed in parsed["seeds"]] == ["reports"]
    assert parsed["seeds"][0]["defaultSource"] == "cdn"


@pytest.mark.parametrize("bad", [
    {**_manifest(), "format": "nope"},
    {**_manifest(), "version": 2},
    {**_manifest(), "cdnUrl": "http://cdn.example.com/catalog.json"},
    {**_manifest(), "seeds": []},
    {**_manifest(), "seeds": [{"name": "../escape", "requiredSeedPaths": ["skills/x/SKILL.md"]}]},
    {**_manifest(), "seeds": [{"name": "ok", "requiredSeedPaths": ["../outside"]}]},
])
def test_cdn_manifest_fails_closed(bad):
    with pytest.raises(ValueError):
        parse_cdn_manifest(bad)


def test_origin_mismatch_is_rejected():
    with pytest.raises(ValueError):
        parse_cdn_manifest(_manifest(), expected_origin="https://other.example.com")


def test_catalog_merges_cdn_seed_without_claiming_official_status():
    parsed = parse_cdn_manifest(_manifest())
    catalog = official_catalog(None, cdn_manifest=parsed)
    by_name = {plugin["name"]: plugin for plugin in catalog["plugins"]}
    assert catalog["cdnApplied"] is True
    assert catalog["cdnVerified"] is False
    assert catalog["counts"]["seeds"] == len(OFFICIAL_PLUGIN_SEEDS) + 1
    assert by_name["reports"]["installed"] is False
    assert by_name["reports"]["verified"] is False
    assert by_name["reports"]["source"] == "cdn"
    assert by_name["documents"]["source"] == "bundled"


def test_sync_compare_marks_divergent_items_as_conflicts(monkeypatch):
    monkeypatch.setattr(transfer, "_safe_sync_snapshot", lambda services: {
        category: [] for category in transfer._SYNC_CATEGORIES
    } | {
        "preferences": [
            {"id": "selected_model", "version": "1", "content": {"value": "model-a"}},
            {"id": "subagents_enabled", "version": "2", "content": {"value": True}},
            {"id": "reasoning_stages", "version": "1", "content": {"enabled": True}},
        ],
    })
    services = SimpleNamespace(model_mgr=None, plugin_runtime=None)
    target = {"preferences": [
        {"id": "selected_model", "version": "1", "content": {"value": "model-b"}},
        {"id": "subagents_enabled", "version": "1", "content": {"value": True}},
    ]}

    result = asyncio.run(transfer.compare_sync_snapshot(
        transfer.SyncCompareRequest(target=target), services,
    ))
    rows = {row["id"]: row for row in result["changes"]["preferences"]}
    assert rows["selected_model"]["status"] == "different"
    assert rows["selected_model"]["conflict"] is True
    assert rows["subagents_enabled"]["status"] == "upgrade"
    assert rows["subagents_enabled"]["conflict"] is False
    assert rows["reasoning_stages"]["status"] == "new"
    assert rows["reasoning_stages"]["conflict"] is False
    assert rows["subagents_enabled"]["targetVersion"] == "1"