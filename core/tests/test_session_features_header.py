from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from atlas.engine.session_features import (
    STABLE_SESSION_FEATURES,
    activate_session_features,
    current_session_feature_headers,
    deactivate_session_features,
    features_from_tool_result,
    merge_session_features,
    normalize_session_feature,
    read_session_features,
    record_session_features,
    restore_session_features,
    session_feature_headers,
    session_features_header_value,
)
from atlas.engine.session_sync import _open_db, append_session_message


def _seed_session(home: Path, session_id: str) -> None:
    with _open_db(home) as db:
        db.ensure_session(session_id, "api_server")


def test_feature_merge_is_monotonic_and_rejects_unsafe_values():
    merged = merge_session_features(
        ["browser_use", "browser_use"],
        ["computer_use", "not a tag", "sk-secret-value", "BAD_TAG"],
    )
    assert merged == ("browser_use", "computer_use")
    assert normalize_session_feature("browser_use") == "browser_use"
    assert normalize_session_feature("sk-live-secret") is None
    assert normalize_session_feature("tool output with spaces") is None
    assert set(merged).issubset(STABLE_SESSION_FEATURES)


def test_features_from_tool_search_result_maps_stable_capabilities():
    payload = json.dumps(
        {
            "total_available": 3,
            "results": [{"query": "browser", "matches": ["browser_navigate"]}],
            "tools": {
                "computer_click": {"description": "click"},
                "site_deploy": {"description": "deploy"},
            },
        }
    )
    tags = features_from_tool_result("tool_search", payload, tool_search_mode="local")
    assert "tool_search_called" in tags
    assert "tool_search_local" in tags
    assert "browser_use" in tags
    assert "computer_use" in tags
    assert "site_deploy" in tags
    # Raw tool names / output never become tags.
    assert "browser_navigate" not in tags
    assert "computer_click" not in tags


def test_feature_persistence_is_monotonic_and_restores_entry(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed_session(home, "session-a")

    assert record_session_features(home, "session-a", ["browser_use"]) == ("browser_use",)
    assert record_session_features(
        home,
        "session-a",
        ["computer_use", "browser_use"],
    ) == ("browser_use", "computer_use")
    assert read_session_features(home, "session-a") == ("browser_use", "computer_use")
    # A rewrite that omits an existing tag must never shrink the set.
    assert record_session_features(home, "session-a", ["workflow_cmd"]) == (
        "browser_use",
        "computer_use",
        "workflow_cmd",
    )
    assert restore_session_features(home, "session-a", messages=()) == (
        "browser_use",
        "computer_use",
        "workflow_cmd",
    )


def test_restore_rebuilds_legacy_session_from_persisted_messages(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed_session(home, "legacy")
    payload = {"tools": {"browser_navigate": {}, "computer_click": {}}, "results": []}
    append_session_message(
        home,
        "legacy",
        "assistant",
        "",
        {
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "tool_search", "arguments": "{}"},
                }
            ],
        },
    )
    append_session_message(
        home,
        "legacy",
        "tool",
        json.dumps(payload),
        {"tool_name": "tool_search", "tool_call_id": "call-1"},
    )
    assert read_session_features(home, "legacy") == (
        "browser_use",
        "computer_use",
        "tool_search_called",
    )


def test_appending_tool_message_records_features(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed_session(home, "session-b")

    append_session_message(
        home,
        "session-b",
        "tool",
        json.dumps({"tools": {"site_deploy": {}}, "results": []}),
        {"tool_name": "tool_search", "tool_call_id": "call-2"},
    )
    assert read_session_features(home, "session-b") == ("site_deploy", "tool_search_called")


def test_header_value_sorts_dedupes_and_never_leaks_sensitive_text():
    assert (
        session_features_header_value(
            ["computer_use", "browser_use", "browser_use", "x-api-key", "secret=abc"],
        )
        == "browser_use,computer_use"
    )
    headers = session_feature_headers(
        ["browser_use", "computer_use"],
        header_name="x-atlas-session-features",
    )
    assert headers == {"x-atlas-session-features": "browser_use,computer_use"}
    assert set(headers["x-atlas-session-features"].split(",")) <= STABLE_SESSION_FEATURES


def test_active_session_context_builds_request_headers():
    token = activate_session_features("session-c", ["browser_use", "computer_use"])
    try:
        assert current_session_feature_headers() == {
            "x-atlas-session-features": "browser_use,computer_use",
        }
    finally:
        deactivate_session_features(token)
    assert current_session_feature_headers() == {}


def test_router_request_details_carry_feature_header(monkeypatch):
    from atlas.models.router import _request_details

    monkeypatch.delenv("ATLAS_SESSION_FEATURES_HEADER", raising=False)
    token = activate_session_features("session-d", ["browser_use"])
    try:
        route = SimpleNamespace(
            api_mode="openai",
            base_url="https://provider.invalid/v1",
            key="test-key",
            provider="openai",
            wire_model="test-model",
            model="test-model",
            capabilities={},
        )
        url, headers, payload = _request_details(
            route,
            [{"role": "user", "content": "hello"}],
            {},
        )
    finally:
        deactivate_session_features(token)
    assert url.endswith("/chat/completions")
    assert headers["x-atlas-session-features"] == "browser_use"
    assert "test-key" in headers["authorization"]
    assert payload["messages"] == [{"role": "user", "content": "hello"}]


def test_header_name_is_configurable(monkeypatch):
    monkeypatch.setenv("ATLAS_SESSION_FEATURES_HEADER", "x-tenant-capabilities")
    token = activate_session_features("session-e", ["workflow_cmd"])
    try:
        assert current_session_feature_headers() == {"x-tenant-capabilities": "workflow_cmd"}
    finally:
        deactivate_session_features(token)
