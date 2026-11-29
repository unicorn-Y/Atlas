"""SUP-H04 — Anthropic first-party strict tool-schema eligibility and folding."""

from __future__ import annotations

import pytest

from atlas.models import anthropic_wire as wire
from atlas.models.strict_tool_schema import (
    fold_strict_schema,
    is_anthropic_first_party,
    prepare_anthropic_tool,
)

pytestmark = pytest.mark.unit


def test_first_party_detection() -> None:
    assert is_anthropic_first_party("anthropic", None) is True
    assert is_anthropic_first_party("anthropic", "https://api.anthropic.com") is True
    assert is_anthropic_first_party("anthropic", "https://relay.example.com") is False
    assert is_anthropic_first_party("minimax", "https://api.anthropic.com") is False


def test_fold_schema_keeps_supported_keywords_and_reports_others() -> None:
    folded, notes = fold_strict_schema({
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 3, "pattern": "^[a-z]+$"},
        },
        "required": ["query"],
        "additionalProperties": False,
        "oneOf": [{"type": "object"}],
    })
    assert folded["type"] == "object"
    assert folded["properties"]["query"] == {"type": "string"}
    assert folded["additionalProperties"] is False
    assert "oneOf" not in folded
    keywords = {(note["path"], note["keyword"]) for note in notes}
    assert ("input.query", "minLength") in keywords
    assert ("input.query", "pattern") in keywords
    assert ("input", "oneOf") in keywords


def test_prepare_tool_sets_strict_and_folds_description_for_first_party() -> None:
    entry = {
        "name": "search",
        "description": "Search the web",
        "input_schema": {
            "type": "object",
            "properties": {"q": {"type": "string", "maxLength": 100}},
            "required": ["q"],
            "additionalProperties": False,
        },
    }
    result = prepare_anthropic_tool(entry, provider="anthropic")
    assert result["strict"] is True
    assert result["input_schema"]["properties"]["q"] == {"type": "string"}
    assert "maxLength" in result["description"]
    assert "Search the web" in result["description"]


def test_third_party_tool_is_unchanged() -> None:
    entry = {
        "name": "search",
        "description": "Search",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string", "maxLength": 100}}},
    }
    assert prepare_anthropic_tool(entry, provider="custom", base_url="https://relay.example") == entry


def test_anthropic_wire_payload_marks_first_party_tools_strict() -> None:
    tools = [{
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "Look up a record",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    }]
    payload = wire.build_anthropic_payload(
        "claude-sonnet-4", [{"role": "user", "content": "hi"}], tools=tools, provider="anthropic",
    )
    assert payload["tools"][0]["strict"] is True
    assert payload["tools"][0]["input_schema"]["additionalProperties"] is False

    third_party = wire.build_anthropic_payload(
        "claude-sonnet-4", [{"role": "user", "content": "hi"}], tools=tools,
        provider="minimax", kwargs={"base_url": "https://api.minimax.io/anthropic"},
    )
    assert "strict" not in third_party["tools"][0]
