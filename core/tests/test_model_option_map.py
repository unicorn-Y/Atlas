"""SUP-H01 — restricted option-map DSL and merge semantics."""

from __future__ import annotations

import pytest

from atlas.models.option_map import (
    OptionMapError,
    apply_option_map,
    apply_patch,
    compile_option_map,
    evaluate_expression,
    merge_option_maps,
)

pytestmark = pytest.mark.unit


def test_literal_and_expression_map_is_applied_to_request_body() -> None:
    spec = {
        "reasoning_effort": "= reasoningLevel",
        "thinking": {
            "type": "enabled",
            "budget_tokens": "= reasoningLevel == 'max' ? 32000 : 16000",
        },
        "max_tokens": 4096,
    }
    body = apply_option_map(spec, {"reasoningLevel": "max"})
    assert body == {
        "reasoning_effort": "max",
        "thinking": {"type": "enabled", "budget_tokens": 32000},
        "max_tokens": 4096,
    }


def test_template_string_form_and_cel_boolean_operators() -> None:
    spec = {"flag": "${reasoningLevel == 'high' && maxOutputTokens > 1000}"}
    assert apply_option_map(spec, {"reasoningLevel": "high", "maxOutputTokens": 2000}) == {"flag": True}
    assert apply_option_map(spec, {"reasoningLevel": "low", "maxOutputTokens": 2000}) == {"flag": False}


def test_default_helper_handles_missing_variable_value() -> None:
    assert evaluate_expression("default(reasoningLevel, 'medium')", {"reasoningLevel": None}) == "medium"
    assert evaluate_expression("upper(providerName)", {"providerName": "deepseek"}) == "DEEPSEEK"


@pytest.mark.parametrize("expression", [
    "__import__('os').system('echo hi')",
    "open('/etc/passwd')",
    "(lambda: 1)()",
    "reasoningLevel.__class__",
])
def test_unsafe_expressions_are_rejected(expression: str) -> None:
    with pytest.raises(OptionMapError):
        evaluate_expression(expression, {"reasoningLevel": "high"})


def test_unknown_variable_and_bad_syntax_are_rejected() -> None:
    with pytest.raises(OptionMapError):
        evaluate_expression("missingVariable", {})
    with pytest.raises(OptionMapError):
        compile_option_map({"x": "= reasoningLevel ?"})


def test_patch_null_deletes_field() -> None:
    assert apply_patch({"a": 1, "thinking": {"type": "enabled"}}, {"a": None, "thinking": {"budget": 2}}) == {
        "thinking": {"type": "enabled", "budget": 2},
    }


def test_merge_reports_same_and_parent_child_conflicts() -> None:
    merged = merge_option_maps([
        ("first", {"thinking": {"type": "enabled"}}),
        ("second", {"thinking": {"type": "disabled"}}),
    ])
    assert merged.body == {"thinking": {"type": "disabled"}}
    assert merged.conflicts and merged.conflicts[0].path == "thinking.type"

    nested = merge_option_maps([
        ("first", {"thinking": {"type": "enabled"}}),
        ("second", {"thinking": {"budget_tokens": 10}}),
    ])
    assert nested.conflicts == []

    with pytest.raises(OptionMapError):
        merge_option_maps([
            ("first", {"thinking": "enabled"}),
            ("second", {"thinking": {"type": "disabled"}}),
        ], strict=True)


def test_top_level_must_be_object() -> None:
    with pytest.raises(OptionMapError):
        apply_option_map("= reasoningLevel", {"reasoningLevel": "high"})  # type: ignore[arg-type]
