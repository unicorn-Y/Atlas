"""SUP-G02: eleven-category composition, draft preview and recorded query."""

from __future__ import annotations

import pytest

from atlas.engine.agent.context_composition import (
    COARSE_CATEGORIES,
    FINE_CATEGORIES,
    classify_context_composition,
    composition_from_breakdown,
    preview_context_composition,
    query_context_composition,
    record_context_composition,
    recorded_context_composition,
)

pytestmark = pytest.mark.unit


def test_eleven_fine_categories_fold_into_seven_coarse_buckets():
    assert len(FINE_CATEGORIES) == 11
    assert len(COARSE_CATEGORIES) == 7
    result = classify_context_composition({
        "system_prompt": "system text",
        "developer_instructions": "dev text",
        "project_instructions": "project text",
        "user_instructions": "user text",
        "memory": "memory text",
        "environment": "env text",
        "tool_definitions": "tools text",
        "skills": "skills text",
        "file_references": "file text",
        "session_references": "session text",
        "conversation": "conversation text",
    }, model_window=100_000)
    assert [row["id"] for row in result["fine"]] == list(FINE_CATEGORIES)
    assert [row["id"] for row in result["coarse"]] == list(COARSE_CATEGORIES)
    assert result["total_tokens"] == sum(row["tokens"] for row in result["fine"])
    assert result["source"] == "draft-preview"
    assert result["estimated"] is True
    with pytest.raises(ValueError):
        classify_context_composition({"not_a_category": "x"})


def test_preview_and_query_prefer_recorded_then_fall_back_to_draft():
    draft = preview_context_composition(
        system="You are Atlas.", conversation=[{"role": "user", "content": "hello"}],
        model_window=10_000,
    )
    assert draft["source"] == "draft-preview"
    queried = query_context_composition(recorded=None, draft=draft)
    assert queried["recorded"] is False and queried["stale"] is True

    record_context_composition("conv-preview", draft)
    recorded = recorded_context_composition("conv-preview")
    assert recorded is not None
    answered = query_context_composition(recorded=recorded, draft=draft)
    assert answered["recorded"] is True and answered["stale"] is False


def test_breakdown_mapping_keeps_token_attribution_coarse():
    recorded = composition_from_breakdown({
        "context_max": 100_000,
        "context_source": "provider_usage",
        "categories": [
            {"id": "system_prompt", "tokens": 100},
            {"id": "rules", "tokens": 50},
            {"id": "conversation", "tokens": 200},
            {"id": "mcp", "tokens": 25},
        ],
    })
    assert recorded["recorded"] is True
    coarse = {row["id"]: row["tokens"] for row in recorded["coarse"]}
    assert coarse["system"] >= 100
    assert coarse["instructions"] >= 50
    assert coarse["conversation"] >= 200
    assert coarse["tools"] >= 25