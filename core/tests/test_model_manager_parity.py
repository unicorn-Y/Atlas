"""ModelManager parity wiring — config rules, registry snapshot, modalities, structured output."""

from __future__ import annotations

import pytest

from atlas.models import ModelManager

pytestmark = pytest.mark.unit


@pytest.fixture
def mgr(tmp_path, monkeypatch) -> ModelManager:
    from atlas import config

    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    return ModelManager(default_model="claude-sonnet-4")


def test_set_model_config_rules_persists_and_extends_capabilities(mgr: ModelManager) -> None:
    saved = mgr.set_model_config_rules({
        "personalProviderModelRules": [{
            "id": "claude-pdf",
            "provider": "anthropic",
            "modelMatch": "claude-sonnet",
            "properties": {
                "inputFormat": ["text", "image", "pdf"],
                "supportsJsonSchemaOutput": True,
                "optionSpecs": {
                    "reasoningLevel": {
                        "values": ["low", "high"],
                        "map": {"reasoning_effort": {"expr": "reasoningLevel"}},
                    }
                },
            },
        }]
    })
    assert saved["rules"]["personalProviderModelRules"]

    model = next(item for item in mgr.list_models() if item["id"] == "claude-sonnet-4")
    capabilities = model["capabilities"]
    assert capabilities["input_modalities"] == ["text", "image", "pdf"]
    assert capabilities["supports_pdf"] is True
    assert capabilities["supports_json_schema_output"] is True

    config = mgr.model_configuration("claude-sonnet-4")
    assert config["properties"]["input_format"] == ["text", "image", "pdf"]
    assert "claude-pdf" in config["applied_rules"]

    modalities = mgr.model_modalities("claude-sonnet-4")
    assert modalities["input"] == ["text", "image", "pdf"]
    decision = mgr.structured_output_kwargs("claude-sonnet-4", {"type": "object"})
    assert decision["mode"] == "json_schema"


def test_set_model_config_rules_rejects_invalid_document(mgr: ModelManager) -> None:
    with pytest.raises(ValueError, match="模型配置规则无效"):
        mgr.set_model_config_rules({
            "personalProviderModelRules": [{"id": "bad", "modelMatch": "([", "properties": {}}]
        })


def test_provider_registry_snapshot_and_validation_are_model_manager_owned(mgr: ModelManager) -> None:
    snapshot = mgr.provider_registry_snapshot()
    assert snapshot["stats"]["providers"] >= 19
    validation = mgr.validate_model_selection("claude-sonnet-4")
    # No provider key is configured in the isolated settings; the model is not executable.
    assert validation["valid"] is False
    assert any(issue["code"] == "provider-not-selectable" for issue in validation["issues"])
