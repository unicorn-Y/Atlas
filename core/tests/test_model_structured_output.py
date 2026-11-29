"""model-reasoning — structured-output decision logic gating."""

from __future__ import annotations

import pytest

from atlas.models.structured_output import build_response_format, resolve_structured_output

pytestmark = pytest.mark.unit

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def test_explicit_json_schema_support_emits_strict_response_format() -> None:
    decision = resolve_structured_output({"supports_json_schema_output": True}, SCHEMA)
    assert decision.supported is True
    assert decision.mode == "json_schema"
    assert decision.kwargs["response_format"]["type"] == "json_schema"
    assert decision.kwargs["response_format"]["json_schema"]["schema"] == SCHEMA
    assert decision.kwargs["response_format"]["json_schema"]["strict"] is True


def test_response_json_schema_alias_is_accepted() -> None:
    decision = resolve_structured_output(
        {"supports_json_schema_output": True}, response_json_schema=SCHEMA,
    )
    assert decision.supported is True
    assert decision.mode == "json_schema"


def test_explicit_false_support_fails_closed() -> None:
    decision = resolve_structured_output({"supports_json_schema_output": False}, SCHEMA)
    assert decision.supported is False
    assert decision.mode == "none"
    assert decision.kwargs == {}
    assert decision.issues[0]["code"] == "json-schema-not-supported"


def test_unknown_support_falls_back_to_json_object_with_warning() -> None:
    decision = resolve_structured_output({}, SCHEMA)
    assert decision.supported is True
    assert decision.mode == "json_object"
    assert decision.kwargs == {"response_format": {"type": "json_object"}}
    assert decision.issues[0]["code"] == "json-schema-unverified"


def test_missing_schema_and_invalid_mode() -> None:
    explicit = resolve_structured_output({"supports_json_schema_output": True})
    assert explicit.supported is False
    assert explicit.issues[0]["code"] == "missing-schema"

    invalid = resolve_structured_output({"supports_json_schema_output": True}, SCHEMA, mode="yaml")
    assert invalid.supported is False
    assert invalid.issues[0]["code"] == "invalid-mode"


def test_json_object_mode_honours_explicit_false() -> None:
    assert resolve_structured_output({"supports_json_schema_output": True}, mode="json_object").mode == "json_object"
    assert resolve_structured_output({}, mode="json_object").mode == "json_object"
    assert resolve_structured_output({"supports_json_schema_output": False}, mode="json_object").supported is False


def test_build_response_format_validation() -> None:
    assert build_response_format(None) == {"type": "json_object"}
    with pytest.raises(ValueError):
        build_response_format(["not", "an", "object"])  # type: ignore[arg-type]
