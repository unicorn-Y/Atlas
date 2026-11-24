"""DSH parity: ``session_list`` — the read-only paginated conversation listing.

DSH master ``packages/session-query/tool-session-list`` exposes ``list_session``
with limit 1..100 (default 20), non-negative offset, excluded subagent sessions,
archived as an explicit filter, and newest-activity-first ordering. Atlas had
``session_queries`` tools for reading *one* session but no tool that could list
its workspace's conversations.
"""

from __future__ import annotations

import json

import pytest

from atlas.agent.session_queries import (
    QUERY_NAMES,
    SESSION_LIST_DEFAULT_LIMIT,
    SESSION_LIST_MAX_LIMIT,
    dispatch_session_query,
    execute_query,
    query_tools,
)

pytestmark = pytest.mark.unit


def _tool() -> dict:
    return next(item for item in query_tools() if item["function"]["name"] == "session_list")


def _seed(home, workspace, *, extra_root=True):
    from atlas.engine.session_sync import _open_db

    other = workspace.parent / "elsewhere"
    other.mkdir(exist_ok=True)
    with _open_db(home) as db:
        db.create_session("root-old", "desktop")
        db.update_session_cwd("root-old", str(workspace))
        db.touch_session_activity("root-old", 1_700_000_000.0)
        db.create_session("root-new", "desktop")
        db.update_session_cwd("root-new", str(workspace))
        db.touch_session_activity("root-new", 1_700_000_100.0)
        db.create_session("archived-row", "desktop")
        db.update_session_cwd("archived-row", str(workspace))
        db.set_session_archived("archived-row", True)
        db.create_session("kid", "subagent")
        db.update_session_cwd("kid", str(workspace))
        db.update_session_meta("kid", json.dumps({"_delegate_from": "root-new"}))
        if extra_root:
            db.create_session("other-ws", "desktop")
            db.update_session_cwd("other-ws", str(other))


def test_schema_matches_the_dsh_page_contract() -> None:
    parameters = _tool()["function"]["parameters"]
    assert parameters["required"] == []
    assert parameters["additionalProperties"] is False
    assert parameters["properties"]["limit"]["minimum"] == 1
    assert parameters["properties"]["limit"]["maximum"] == SESSION_LIST_MAX_LIMIT == 100
    assert f"Defaults to {SESSION_LIST_DEFAULT_LIMIT}." in parameters["properties"]["limit"]["description"]
    assert parameters["properties"]["offset"]["minimum"] == 0
    assert parameters["properties"]["archived"]["type"] == "boolean"


def test_session_list_is_registered_as_a_query_name() -> None:
    assert "session_list" in QUERY_NAMES
    source = open("atlas/engine/kernel/loop.py", encoding="utf-8").read()
    assert '"session_list"' in source
    legacy = open("atlas/agent/tool_node.py", encoding="utf-8").read()
    assert '"session_list"' in legacy


@pytest.mark.parametrize("arguments", [
    {"limit": 0},
    {"limit": SESSION_LIST_MAX_LIMIT + 1},
    {"limit": "5"},
    {"limit": True},
    {"offset": -1},
    {"offset": 1.5},
    {"archived": "yes"},
])
def test_page_arguments_are_rejected_before_reading_any_row(arguments: dict) -> None:
    class _Db:
        def list_sessions_rich(self, **_kwargs):  # pragma: no cover - must not run
            raise AssertionError("invalid page must not reach the store")

    with pytest.raises(ValueError):
        execute_query(_Db(), "session_list", arguments, workspace="C:/work")


def test_lists_only_current_workspace_conversations_without_children(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "engine"
    _seed(home, workspace)

    page = dispatch_session_query(home, "session_list", {}, workspace=str(workspace))

    assert [row["session_id"] for row in page["sessions"]] == ["root-new", "root-old"]
    assert page["limit"] == SESSION_LIST_DEFAULT_LIMIT
    assert page["offset"] == 0
    first = page["sessions"][0]
    assert set(first) == {
        "session_id", "title", "created_at", "updated_at", "cwd", "source", "message_count",
    }
    assert first["created_at"].endswith("+00:00")
    assert first["updated_at"].endswith("+00:00")


def test_pagination_pages_by_offset(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "engine"
    _seed(home, workspace)

    first = dispatch_session_query(home, "session_list", {"limit": 1}, workspace=str(workspace))
    second = dispatch_session_query(
        home, "session_list", {"limit": 1, "offset": 1}, workspace=str(workspace),
    )

    assert [row["session_id"] for row in first["sessions"]] == ["root-new"]
    assert [row["session_id"] for row in second["sessions"]] == ["root-old"]


def test_archived_is_an_opt_in_filter(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "engine"
    _seed(home, workspace)

    archived = dispatch_session_query(
        home, "session_list", {"archived": True}, workspace=str(workspace),
    )

    assert [row["session_id"] for row in archived["sessions"]] == ["archived-row"]


def test_missing_or_remote_workspace_fails_closed(tmp_path) -> None:
    with pytest.raises(PermissionError):
        execute_query(object(), "session_list", {}, workspace=None)
    with pytest.raises(PermissionError):
        execute_query(object(), "session_list", {}, workspace="ssh://host/w")