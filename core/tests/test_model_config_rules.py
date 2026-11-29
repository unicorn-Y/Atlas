"""model-config-rules — layered model property rules and personal overrides."""

from __future__ import annotations

import pytest

from atlas.models.config_rules import (
    ModelProperties,
    normalize_properties,
    reasoning_option_patch,
    resolve_model_config,
    validate_rule_document,
)

pytestmark = pytest.mark.unit


def test_normalize_properties_accepts_zcode_camel_case_and_modalities() -> None:
    properties, issues = normalize_properties({
        "contextWindow": 128000,
        "maxOutputTokens": 8192,
        "inputFormat": {"supportsText": True, "supportsImage": True, "supportsPdf": False},
        "outputFormat": {"supportsText": True},
        "supportsToolCall": True,
        "supportsJsonSchemaOutput": False,
    })
    assert issues == []
    assert properties.context_window == 128000
    assert properties.max_output_tokens == 8192
    assert properties.input_format == frozenset({"text", "image"})
    caps = properties.capabilities()
    assert caps["input_modalities"] == ["text", "image"]
    assert caps["supports_vision"] is True
    assert "supports_pdf" not in caps
    assert caps["supports_json_schema_output"] is False


def test_invalid_rule_fields_are_reported() -> None:
    _properties, issues = normalize_properties({"contextWindow": -2, "madeUp": True, "inputFormat": ["hologram"]})
    codes = {issue.code for issue in issues}
    assert {"invalid-value", "unknown-field"} <= codes


def test_personal_provider_model_rule_overrides_builtin_defaults() -> None:
    settings = {
        "model_config_rules": {
            "personalProviderModelRules": [{
                "id": "deepseek-v4-reasoning",
                "provider": "deepseek",
                "modelMatch": r"^deepseek-v4",
                "properties": {
                    "supportsReasoning": True,
                    "inputFormat": ["text", "pdf"],
                    "optionSpecs": {
                        "reasoningLevel": {
                            "values": ["low", "high"],
                            "map": {"reasoning_effort": {"expr": "reasoningLevel"}},
                        }
                    },
                },
            }]
        }
    }
    resolved = resolve_model_config("deepseek", "deepseek-v4.1-flash", settings=settings)
    assert "deepseek-v4-reasoning" in resolved.applied_rules
    assert resolved.properties.supports_reasoning is True
    assert resolved.properties.input_format == frozenset({"text", "pdf"})
    patch, issues = reasoning_option_patch(resolved, "high")
    assert patch == {"reasoning_effort": "high"}
    assert issues == []
    _patch, bad_issues = reasoning_option_patch(resolved, "max")
    assert bad_issues and "reasoning-level-not-supported" in bad_issues[0]


def test_manual_rule_clear_removes_inherited_property() -> None:
    base = ModelProperties(supports_json_schema_output=True, context_window=1000)
    settings = {
        "model_config_rules": {
            "manualProviderModelRules": [{
                "id": "clear-json-schema",
                "provider": "openai",
                "modelMatch": "gpt-test",
                "clear": ["supportsJsonSchemaOutput"],
                "properties": {"contextWindow": 2000},
            }]
        }
    }
    resolved = resolve_model_config("openai", "gpt-test", settings=settings, base=base)
    assert resolved.properties.supports_json_schema_output is None
    assert resolved.properties.context_window == 2000


def test_rule_matching_requires_all_declared_criteria() -> None:
    settings = {
        "model_config_rules": {
            "modelRules": [{
                "id": "api-specific",
                "apiType": "^anthropic_messages$",
                "modelMatch": "claude",
                "properties": {"supportsJsonSchemaOutput": True},
            }]
        }
    }
    matching = resolve_model_config("anthropic", "claude-x", api_mode="anthropic_messages", settings=settings)
    non_matching = resolve_model_config("anthropic", "claude-x", api_mode="openai", settings=settings)
    assert matching.properties.supports_json_schema_output is True
    assert non_matching.properties.supports_json_schema_output is None


def test_validate_rule_document_rejects_bad_regex_and_keeps_valid_rows() -> None:
    normalized, issues = validate_rule_document({
        "personalProviderModelRules": [
            {"id": "good", "provider": "deepseek", "modelMatch": "^v4", "properties": {"supportsReasoning": True}},
            {"id": "bad", "modelMatch": "([", "properties": {}},
        ]
    })
    assert issues and "invalid-pattern" in issues[0]["code"]
    assert [row["id"] for row in normalized["personalProviderModelRules"]] == ["good"]


def test_builtin_option_map_uses_declared_reasoning_levels() -> None:
    resolved = resolve_model_config("anthropic", "claude-sonnet-5-5", api_mode="anthropic_messages")
    assert "builtin-api-anthropic-thinking" in resolved.applied_rules
    patch, issues = reasoning_option_patch(resolved, "max")
    assert issues == []
    assert patch["thinking"]["budget_tokens"] == 32000
