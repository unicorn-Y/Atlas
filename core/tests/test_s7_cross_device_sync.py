from __future__ import annotations

import asyncio
from types import SimpleNamespace

from atlas.api import settings_export_router as transfer


class _ModelManager:
    def list_models(self):
        return [{"id": "model-a"}]


def test_snapshot_exposes_six_categories_without_credentials(monkeypatch):
    monkeypatch.setattr(transfer, "load_user_settings", lambda: {
        "providers": {"openai": {"keys": [{"id": "key-1", "secret": "DO_NOT_EXPORT"}]}},
        "custom_models": [{"id": "private-model", "name": "Private", "base_url": "https://host/v1", "api_key": "DO_NOT_EXPORT"}],
        "selected_model": "model-a",
    })
    services = SimpleNamespace(model_mgr=_ModelManager(), plugin_runtime=None)
    snapshot = transfer._safe_sync_snapshot(services)

    assert set(snapshot) == set(transfer._SYNC_CATEGORIES)
    assert snapshot["credential_summaries"] == [{
        "id": "openai", "version": "1", "content": {"configured_count": 1},
    }]
    assert snapshot["model_endpoints"] == [{
        "id": "private-model", "version": "1",
        "content": {"name": "Private", "base_url": "https://host/v1"},
    }]
    assert "DO_NOT_EXPORT" not in str(snapshot)
    assert snapshot["preferences"] == [{
        "id": "selected_model", "version": "1", "content": {"value": "model-a"},
    }]


def test_manifest_comparison_distinguishes_new_upgrade_different_and_same():
    assert transfer._item_status({"version": "2", "content": {"x": 1}}, None) == "new"
    assert transfer._item_status({"version": "2", "content": {"x": 1}}, {"version": "1", "content": {"x": 1}}) == "upgrade"
    assert transfer._item_status({"version": "1", "content": {"x": 2}}, {"version": "1", "content": {"x": 1}}) == "different"
    assert transfer._item_status({"version": "1", "content": {"x": 1}}, {"version": "1", "content": {"x": 1}}) == "same"


def test_compare_and_export_are_category_and_item_selective(monkeypatch):
    monkeypatch.setattr(transfer, "load_user_settings", lambda: {
        "selected_model": "model-a", "subagents_enabled": True,
    })
    services = SimpleNamespace(model_mgr=_ModelManager(), plugin_runtime=None)
    target = {"preferences": [
        {"id": "selected_model", "version": "1", "content": {"value": "other-model"}},
    ]}

    compared = asyncio.run(transfer.compare_sync_snapshot(
        transfer.SyncCompareRequest(target=target), services,
    ))
    by_id = {item["id"]: item["status"] for item in compared["changes"]["preferences"]}
    assert by_id == {"selected_model": "different", "subagents_enabled": "new"}

    exported = asyncio.run(transfer.export_sync_selection(
        transfer.SyncExportRequest(categories=["preferences"], item_ids=["preferences:subagents_enabled"]),
        services,
    ))
    assert exported["format"] == "atlas-settings"
    assert exported["settings"] == {"subagents_enabled": True}
