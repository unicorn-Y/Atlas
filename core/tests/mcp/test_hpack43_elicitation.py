"""HPACK-43: elicitation schema parsing, validation, and the fail-closed bridge."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from atlas.mcp.elicitation import (
    ELICITATION_FIELD_KINDS,
    ElicitationBridge,
    ElicitationError,
    ElicitationResult,
    parse_elicitation_schema,
    validate_elicitation_response,
)

PARAMS: dict[str, Any] = {
    "message": "Please provide deployment details",
    "requestedSchema": {
        "type": "object",
        "title": "Deploy",
        "properties": {
            "project": {
                "type": "string",
                "title": "Project",
                "pattern": "^[a-z][a-z0-9-]+$",
            },
            "replicas": {"type": "integer", "minimum": 1, "maximum": 5},
            "ratio": {"type": "number", "minimum": 0, "maximum": 1},
            "notify": {"type": "boolean"},
            "plan": {"enum": ["free", "pro"]},
            "region": {
                "oneOf": [
                    {"const": "eu", "title": "Europe"},
                    {"const": "us", "title": "United States"},
                ]
            },
            "api_key": {"type": "string", "format": "password"},
        },
        "required": ["project"],
    },
}


@pytest.mark.unit
def test_schema_parsing_covers_all_field_kinds() -> None:
    schema = parse_elicitation_schema(PARAMS)
    assert schema.message == "Please provide deployment details"
    assert schema.title == "Deploy"
    assert schema.requested_schema == PARAMS["requestedSchema"]
    fields = {field.name: field for field in schema.fields}
    assert set(fields) == {
        "project", "replicas", "ratio", "notify", "plan", "region", "api_key"
    }
    assert fields["project"].kind == "string"
    assert fields["project"].required is True
    assert fields["project"].pattern == "^[a-z][a-z0-9-]+$"
    assert fields["replicas"].kind == "integer"
    assert fields["replicas"].minimum == 1.0
    assert fields["replicas"].maximum == 5.0
    assert fields["notify"].kind == "boolean"
    assert fields["plan"].kind == "enum"
    assert fields["plan"].choices == ("free", "pro")
    assert fields["region"].choices == ("eu", "us")
    assert fields["api_key"].secret is True
    assert "enum" in ELICITATION_FIELD_KINDS


@pytest.mark.unit
@pytest.mark.parametrize(
    "params",
    [
        {"message": "x", "requestedSchema": {"type": "array"}},
        {"message": "x", "requestedSchema": {"type": "object", "properties": []}},
        {
            "message": "x",
            "requestedSchema": {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["missing"],
            },
        },
        {
            "message": "x",
            "requestedSchema": {"type": "object", "properties": {"a": {"enum": []}}},
        },
        {
            "message": "x",
            "requestedSchema": {"type": "object", "properties": {"a": {"oneOf": []}}},
        },
        {
            "message": "x",
            "requestedSchema": {"type": "object", "properties": {"a": {"type": "array"}}},
        },
        {"message": "x", "requestedSchema": {"type": "object", "properties": {"a": []}}},
        {"requestedSchema": {"type": "object", "properties": {}}},
    ],
)
def test_invalid_schemas_are_rejected(params: dict[str, Any]) -> None:
    with pytest.raises(ElicitationError):
        parse_elicitation_schema(params)


@pytest.mark.unit
def test_response_validation_accepts_and_cleans_values() -> None:
    schema = parse_elicitation_schema(PARAMS)
    cleaned = validate_elicitation_response(
        schema,
        {
            "project": "atlas-api",
            "replicas": 3,
            "ratio": 0.5,
            "notify": True,
            "plan": "pro",
            "region": "eu",
            "api_key": "super-secret-value",
        },
    )
    assert cleaned == {
        "project": "atlas-api",
        "replicas": 3,
        "ratio": 0.5,
        "notify": True,
        "plan": "pro",
        "region": "eu",
        "api_key": "super-secret-value",
    }
    optional_only = validate_elicitation_response(schema, {"project": "atlas-api"})
    assert optional_only == {"project": "atlas-api"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "values",
    [
        {"replicas": 2},
        {"project": "atlas-api", "mystery": "x"},
        {"project": "atlas-api", "replicas": True},
        {"project": "atlas-api", "replicas": 9},
        {"project": "atlas-api", "ratio": 1.5},
        {"project": "atlas-api", "ratio": "0.5"},
        {"project": "atlas-api", "notify": "yes"},
        {"project": "atlas-api", "plan": "enterprise"},
        {"project": "Bad Project!"},
        {"project": "atlas-api", "region": "apac"},
    ],
)
def test_response_validation_rejects_invalid_values(values: dict[str, Any]) -> None:
    schema = parse_elicitation_schema(PARAMS)
    with pytest.raises(ElicitationError):
        validate_elicitation_response(schema, values)


@pytest.mark.unit
def test_required_error_mentions_field_but_not_secret_value() -> None:
    schema = parse_elicitation_schema(PARAMS)
    with pytest.raises(ElicitationError) as caught:
        validate_elicitation_response(schema, {"api_key": "super-secret-value"})
    message = str(caught.value)
    assert "project" in message
    assert "super-secret-value" not in message


@pytest.mark.unit
async def test_bridge_accept_decline_and_cancel() -> None:
    schema_answers = {"project": "atlas-api"}

    async def accepting(schema: Any) -> dict[str, Any]:
        assert schema.message == "Please provide deployment details"
        return schema_answers

    bridge = ElicitationBridge(request_ui=accepting)
    accepted = await bridge.elicit(PARAMS)
    assert accepted == ElicitationResult("accept", {"project": "atlas-api"})

    async def declining(schema: Any) -> None:
        return None

    declined = await ElicitationBridge(request_ui=declining).elicit(PARAMS)
    assert declined.action == "decline"
    assert declined.content == {}

    async def raising_timeout(schema: Any) -> None:
        raise TimeoutError()

    timed_out = await ElicitationBridge(request_ui=raising_timeout).elicit(PARAMS)
    assert timed_out.action == "cancel"

    secret = "ui-internal-secret"

    async def raising_other(schema: Any) -> None:
        raise ValueError(secret)

    failed = await ElicitationBridge(request_ui=raising_other).elicit(PARAMS)
    assert failed.action == "cancel"
    assert secret not in repr(failed)

    async def returning_list(schema: Any) -> Any:
        return ["not", "an", "object"]

    non_object = await ElicitationBridge(request_ui=returning_list).elicit(PARAMS)
    assert non_object.action == "cancel"


@pytest.mark.unit
async def test_bridge_wait_for_timeout_cancels() -> None:
    async def slow_ui(schema: Any) -> dict[str, Any]:
        await asyncio.sleep(0.2)
        return {"project": "ignored"}

    bridge = ElicitationBridge(request_ui=slow_ui, timeout=0.05)
    started = time.monotonic()
    result = await bridge.elicit(PARAMS)
    elapsed = time.monotonic() - started
    assert result.action == "cancel"
    assert elapsed < 1.0


@pytest.mark.unit
async def test_bridge_rejects_invalid_ui_values() -> None:
    async def bad_ui(schema: Any) -> dict[str, Any]:
        return {"project": "Violates Pattern!"}

    with pytest.raises(ElicitationError):
        await ElicitationBridge(request_ui=bad_ui).elicit(PARAMS)


@pytest.mark.unit
def test_bridge_requires_a_ui_callback() -> None:
    with pytest.raises(ValueError):
        ElicitationBridge(request_ui=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ElicitationBridge(request_ui=lambda schema: None, timeout=0)  # type: ignore[arg-type]
