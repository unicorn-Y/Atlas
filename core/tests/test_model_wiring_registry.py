"""Provider-registry validation and custom-provider wiring at model selection."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.config import load_user_settings, save_user_settings
from atlas.models import ModelManager
from atlas.models import catalog
from atlas.models import routes as model_routes
from atlas.models.provider_registry import build_registry_snapshot, selection_blockers

pytestmark = pytest.mark.unit


@pytest.fixture
def mgr(tmp_path, monkeypatch) -> ModelManager:
    from atlas import config

    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    return ModelManager(default_model="claude-sonnet-4")


@pytest.fixture
def client(mgr: ModelManager):
    app = FastAPI()
    app.state.services = AppServices(model_mgr=mgr)
    app.include_router(model_routes.models_router)
    return TestClient(app)


def _set_provider_rules(rules: dict) -> None:
    settings = load_user_settings()
    settings["provider_config_rules"] = rules
    save_user_settings(settings)


def test_select_allows_missing_credentials_but_blocks_disabled_provider(mgr: ModelManager) -> None:
    # No provider keys exist in this isolated settings: selection must still work.
    mgr.select("gpt-4o")
    assert mgr.current_model == "gpt-4o"

    _set_provider_rules({
        "providerRules": [{"id": "disable-deepseek", "provider": "deepseek", "enabled": False}],
    })
    with pytest.raises(ValueError, match="模型当前不可选"):
        mgr.select("deepseek-v3")


def test_selection_blockers_ignore_credentials_and_flag_unsupported_api_mode() -> None:
    models = [{"id": "deepseek-v3", "provider": "deepseek", "atlas_provider": "deepseek"}]
    missing = build_registry_snapshot(catalog.PROVIDERS, models=models, provider_configs={})
    assert selection_blockers(missing, provider_id="deepseek", model_id="deepseek-v3") == []

    unsupported = build_registry_snapshot(
        catalog.PROVIDERS, models=models, provider_configs={},
        settings={"provider_config_rules": {
            "providerRules": [{"id": "bad-mode", "provider": "deepseek", "api_mode": "telepathy"}],
        }},
    )
    codes = {item["code"] for item in selection_blockers(
        unsupported, provider_id="deepseek", model_id="deepseek-v3",
    )}
    assert "unsupported-api-mode" in codes


def test_custom_provider_lifecycle_is_registry_visible(mgr: ModelManager) -> None:
    entry = mgr.create_custom_provider({
        "id": "corp-gateway", "label": "公司网关", "api_mode": "openai",
        "default_base_url": "https://llm.corp.example/v1", "template": "custom",
    })
    assert entry["custom"] is True
    assert mgr.provider_entry("corp-gateway")["label"] == "公司网关"
    assert any(item["id"] == "corp-gateway" for item in mgr.list_provider_entries())

    snapshot = mgr.provider_registry_snapshot()
    custom = next(item for item in snapshot["providers"] if item["id"] == "corp-gateway")
    assert custom["base_url"] == "https://llm.corp.example/v1"
    assert custom["executable"] is True

    mgr.add_model({
        "id": "corp-gateway/chat", "name": "Corp Chat", "provider": "corp-gateway",
        "atlas_provider": "corp-gateway", "litellm_model": "openai/corp-chat",
        "native_model": "corp-chat",
    })
    mgr.select("corp-gateway/chat")
    assert mgr.current_model == "corp-gateway/chat"

    with pytest.raises(ValueError, match="仍被模型引用"):
        mgr.delete_custom_provider("corp-gateway")
    mgr.delete_model("corp-gateway/chat")
    mgr.delete_custom_provider("corp-gateway")
    assert mgr.provider_entry("corp-gateway") is None


def test_custom_provider_and_template_endpoints(client: TestClient) -> None:
    templates = client.get("/api/provider-templates")
    assert templates.status_code == 200
    assert any(item["id"] == "anthropic" for item in templates.json())

    created = client.post("/api/providers/custom", json={
        "id": "corp-gateway", "label": "公司网关", "api_mode": "anthropic_messages",
        "default_base_url": "https://llm.corp.example", "template": "anthropic",
    })
    assert created.status_code == 201
    assert created.json()["id"] == "corp-gateway"

    listed = client.get("/api/providers")
    assert listed.status_code == 200
    assert any(item["id"] == "corp-gateway" and item.get("custom") is True for item in listed.json())

    updated = client.put("/api/providers/custom/corp-gateway", json={"label": "公司 Claude"})
    assert updated.status_code == 200
    assert updated.json()["label"] == "公司 Claude"

    invalid = client.post("/api/providers/custom", json={"id": "Bad ID", "label": "x"})
    assert invalid.status_code == 409

    deleted = client.delete("/api/providers/custom/corp-gateway")
    assert deleted.status_code == 204


def test_only_one_provider_account_is_current_and_disconnect_promotes(mgr: ModelManager) -> None:
    mgr.set_provider_account("deepseek", connected=True, entitlement="active")
    mgr.set_provider_account("anthropic", connected=True, entitlement="active")
    assert mgr.provider_account("deepseek")["current"] is False
    assert mgr.provider_account("anthropic")["current"] is True

    mgr.set_provider_account("anthropic", connected=False)
    assert mgr.provider_account("anthropic")["connected"] is False
    assert mgr.provider_account("deepseek")["current"] is True


def test_provider_account_state_round_trips(client: TestClient, mgr: ModelManager) -> None:
    account = client.get("/api/providers/deepseek/account")
    assert account.status_code == 200
    assert account.json()["connected"] is False

    mgr.set_provider_account("deepseek", connected=True, entitlement="active", label="OAuth")
    account = client.get("/api/providers/deepseek/account")
    assert account.json()["connected"] is True
    assert account.json()["entitlement"] == "active"

    disconnected = client.post("/api/providers/deepseek/account/disconnect")
    assert disconnected.status_code == 200
    assert disconnected.json()["connected"] is False
