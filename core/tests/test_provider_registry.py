"""provider-registry — layered resolution, executable/selectable flags and selection validation."""

from __future__ import annotations

import pytest

from atlas.models import catalog
from atlas.models.provider_registry import build_registry_snapshot, validate_selection

pytestmark = pytest.mark.unit

DEEPSEEK_KEY_CONFIG = {
    "deepseek": {
        "base_url": None,
        "keys": [{"id": "k_1", "label": "primary"}],
    }
}


def _snapshot(**kwargs):
    return build_registry_snapshot(catalog.PROVIDERS, **kwargs)


def test_catalog_resolves_all_providers_with_layers_and_flags() -> None:
    snapshot = _snapshot(provider_configs=DEEPSEEK_KEY_CONFIG, models=[])
    assert len(snapshot.providers) == len(catalog.PROVIDERS) >= 19
    deepseek = snapshot.provider("deepseek")
    assert deepseek is not None
    assert deepseek.executable is True
    assert deepseek.selectable is True
    assert deepseek.key_count == 1
    assert deepseek.layers == ["builtin"]

    anthropic = snapshot.provider("anthropic")
    assert anthropic is not None
    assert anthropic.executable is False
    assert any(issue.code == "missing-credentials" and issue.severity == "warning" for issue in anthropic.issues)


def test_personal_provider_rule_overlays_label_endpoint_and_mode() -> None:
    snapshot = _snapshot(
        provider_configs={},
        settings={
            "provider_config_rules": {
                "providerRules": [{
                    "id": "corp-deepseek",
                    "provider": "deepseek",
                    "label": "DeepSeek 内网",
                    "base_url": "https://llm.corp.example/v1",
                    "api_mode": "anthropic_messages",
                }]
            }
        },
    )
    provider = snapshot.provider("deepseek")
    assert provider is not None
    assert provider.label == "DeepSeek 内网"
    assert provider.base_url == "https://llm.corp.example/v1"
    assert provider.api_mode == "anthropic_messages"
    assert provider.layers == ["builtin", "personal"]


def test_template_rule_applies_to_declared_provider_ids() -> None:
    snapshot = _snapshot(
        provider_configs={},
        settings={
            "provider_config_rules": {
                "templateRules": [{
                    "id": "corp-template",
                    "template": "anthropic",
                    "providerIds": ["deepseek"],
                    "label": "Corp Claude Gateway",
                    "default_base_url": "https://gateway.corp.example",
                }]
            }
        },
    )
    provider = snapshot.provider("deepseek")
    assert provider is not None
    assert provider.label == "Corp Claude Gateway"
    assert provider.base_url == "https://gateway.corp.example"
    assert "template" in provider.layers


def test_account_entitlement_failure_marks_provider_unselectable() -> None:
    snapshot = _snapshot(
        provider_configs=DEEPSEEK_KEY_CONFIG,
        settings={
            "provider_accounts": {
                "deepseek": {"connected": True, "entitlement": "expired", "current": True},
            }
        },
    )
    provider = snapshot.provider("deepseek")
    assert provider is not None
    assert provider.executable is True
    assert provider.selectable is False
    assert any(issue.code == "account-entitlement-inactive" for issue in provider.issues)


def test_models_are_grouped_ordered_and_keep_capabilities() -> None:
    models = [
        {"id": "plain-model", "name": "Plain", "provider": "deepseek", "capabilities": {"context_window": 64000}},
        {"id": "preferred-model", "name": "Preferred", "provider": "deepseek", "capabilities": {"context_window": 128000}},
        {"id": "anthropic-model", "name": "Claude", "provider": "anthropic"},
    ]
    snapshot = _snapshot(
        provider_configs=DEEPSEEK_KEY_CONFIG,
        models=models,
        settings={"provider_config_rules": {
            "personalModelIds": ["preferred-model"],
            "modelOrder": ["preferred-model", "plain-model"],
        }},
    )
    deepseek = snapshot.provider("deepseek")
    assert deepseek is not None
    assert [model.id for model in deepseek.models] == ["preferred-model", "plain-model"]
    assert deepseek.models[0].capabilities["context_window"] == 128000
    assert snapshot.provider("anthropic").models[0].id == "anthropic-model"


def test_validate_selection_reports_credentials_model_and_reasoning_issues() -> None:
    models = [
        {
            "id": "deepseek-v4", "name": "DeepSeek V4", "provider": "deepseek",
            "capabilities": {"supports_reasoning": True}, "reasoning_efforts": ["low", "high"],
        },
        {
            "id": "plain-chat", "name": "Plain", "provider": "deepseek",
            "capabilities": {"supports_reasoning": False},
        },
    ]
    missing_key = _snapshot(provider_configs={}, models=models)
    result = validate_selection(missing_key, provider_id="deepseek", model_id="deepseek-v4")
    assert result["valid"] is False
    assert {issue["code"] for issue in result["issues"]} >= {"provider-not-selectable"}

    configured = _snapshot(provider_configs=DEEPSEEK_KEY_CONFIG, models=models)
    assert validate_selection(configured, provider_id="deepseek", model_id="deepseek-v4")["valid"] is True
    assert validate_selection(
        configured, provider_id="deepseek", model_id="deepseek-v4", reasoning_level="low",
    )["valid"] is True
    unsupported = validate_selection(
        configured, provider_id="deepseek", model_id="deepseek-v4", reasoning_level="max",
    )
    assert {issue["code"] for issue in unsupported["issues"]} == {"reasoning-level-not-supported"}

    plain = validate_selection(
        configured, provider_id="deepseek", model_id="plain-chat", reasoning_level="high",
    )
    assert {issue["code"] for issue in plain["issues"]} == {"reasoning-level-not-supported"}

    unknown = validate_selection(configured, provider_id="deepseek", model_id="ghost")
    assert {issue["code"] for issue in unknown["issues"]} == {"unknown-model"}


def test_revision_is_stable_and_changes_with_configuration() -> None:
    first = _snapshot(provider_configs={}, settings={"provider_config_rules": {}})
    second = _snapshot(provider_configs={}, settings={"provider_config_rules": {}})
    assert first.revision == second.revision
    changed = _snapshot(provider_configs=DEEPSEEK_KEY_CONFIG, settings={"provider_config_rules": {}})
    assert changed.revision != first.revision
