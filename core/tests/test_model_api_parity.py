"""Provider/model settings API parity endpoints (registry, rules, model config)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.models_settings_router import router
from atlas.models import ModelManager

pytestmark = pytest.mark.unit


@pytest.fixture
def client(tmp_path, monkeypatch):
    from atlas import config

    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    mgr = ModelManager(default_model="claude-sonnet-4")
    app = FastAPI()
    app.state.services = AppServices(model_mgr=mgr)
    app.include_router(router)
    return TestClient(app), mgr


def test_provider_registry_endpoint_exposes_revision_and_flags(client) -> None:
    http, _mgr = client
    response = http.get("/api/providers/registry")
    assert response.status_code == 200
    payload = response.json()
    assert payload["revision"]
    assert payload["stats"]["providers"] >= 19
    deepseek = next(item for item in payload["providers"] if item["id"] == "deepseek")
    assert deepseek["executable"] is False
    assert any(issue["code"] == "missing-credentials" for issue in deepseek["issues"])


def test_validate_selection_endpoint_reports_unknown_model(client) -> None:
    http, _mgr = client
    response = http.post("/api/providers/registry/validate-selection", json={
        "provider_id": "deepseek", "model_id": "ghost-model",
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["valid"] is False
    assert {issue["code"] for issue in payload["issues"]} == {"unknown-model"}


def test_model_config_rules_endpoint_round_trips_personal_rule(client) -> None:
    http, _mgr = client
    initial = http.get("/api/models/config-rules")
    assert initial.status_code == 200
    assert initial.json()["builtin_rule_count"] >= 3

    saved = http.put("/api/models/config-rules", json={
        "personalProviderModelRules": [{
            "id": "claude-pdf",
            "provider": "anthropic",
            "modelMatch": "claude-sonnet",
            "properties": {"inputFormat": ["text", "image", "pdf"]},
        }]
    })
    assert saved.status_code == 200
    rules = saved.json()["rules"]["personalProviderModelRules"]
    assert rules[0]["id"] == "claude-pdf"

    configuration = http.get("/api/models/configuration/claude-sonnet-4")
    assert configuration.status_code == 200
    assert configuration.json()["properties"]["input_format"] == ["text", "image", "pdf"]

    invalid = http.put("/api/models/config-rules", json={
        "personalProviderModelRules": [{"id": "bad", "modelMatch": "([", "properties": {}}],
    })
    assert invalid.status_code == 422


def test_model_configuration_endpoint_rejects_unknown_model(client) -> None:
    http, _mgr = client
    assert http.get("/api/models/configuration/ghost").status_code == 404
