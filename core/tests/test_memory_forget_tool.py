"""The model-visible forget tool exists and stays out of the read-only set."""

from __future__ import annotations

import pytest

from atlas.engine.kernel.tools import READ_ONLY_TOOLS, kernel_tool_schemas

pytestmark = pytest.mark.unit


def _schema(name: str) -> dict:
    for schema in kernel_tool_schemas(include_workflow=True):
        row = schema.get("function") if isinstance(schema, dict) else None
        if isinstance(row, dict) and row.get("name") == name:
            return row
    raise AssertionError(f"{name} is not registered")


def test_memory_forget_schema_is_model_visible() -> None:
    schema = _schema("memory_forget")
    properties = schema["parameters"]["properties"]
    assert "id" in properties and properties["id"]["type"] == "string"
    assert schema["parameters"]["required"] == ["id"]
    assert "memory_forget" not in READ_ONLY_TOOLS


def test_memory_supersede_remains_the_preferred_correction_path() -> None:
    supersede = _schema("memory_supersede")
    assert "quote" in supersede["parameters"]["properties"]