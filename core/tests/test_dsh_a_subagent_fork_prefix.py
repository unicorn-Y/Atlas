"""DSH in-process FORK subagent parity: a child is seeded with the parent's
completed-turn prefix, never the in-flight delegation turn.

Upstream ``packages/subagent/subagent-fork-in-process`` registers a provider
whose seed is every parent session event up to the last ``turn/end``. Atlas
delivers the same behavior through the delegate call sites: they pass
``parent_conversation_id`` and ``_run_atlas_subtask`` clones the durable
transcript through the previous user turn before the child starts.
"""

from __future__ import annotations

import json

import pytest

from atlas.agent import _fork_subagent_session_prefix
from atlas.engine.session_sync import (
    append_session_message,
    fork_session_through_turn,
    read_session_all_messages,
)
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit


def _session_model_config(home, session_id: str) -> dict:
    with SessionDB(db_path=home / "state.db") as db:
        session = db.get_session(session_id)
        assert session is not None
        raw = session.get("model_config")
    if isinstance(raw, str):
        raw = json.loads(raw)
    return raw if isinstance(raw, dict) else {}


def test_fork_seed_is_the_completed_turn_prefix(tmp_path):
    home = tmp_path / "engine"
    append_session_message(home, "parent", "user", "first request")
    append_session_message(home, "parent", "assistant", "first answer")
    append_session_message(home, "parent", "user", "delegate this while it runs")

    seeded = _fork_subagent_session_prefix(home, "parent", "child")

    parent = read_session_all_messages(home, "parent")
    child = read_session_all_messages(home, "child")
    # The completed turn is inherited; the in-flight delegation request is not.
    assert [row["content"] for row in child] == [
        "first request", "first answer",
    ]
    assert [row["content"] for row in parent] == [
        "first request", "first answer", "delegate this while it runs",
    ]
    assert seeded == len(parent)

    model_config = _session_model_config(home, "child")
    assert model_config.get("_delegate_from") == "parent"
    assert model_config.get("_branched_from") is None

    with SessionDB(db_path=home / "state.db") as db:
        child_row = db.get_session("child")
        events = db.list_session_events("child", after_seq=0, limit=100)
    assert child_row["parent_session_id"] == "parent"
    seed_events = [row["payload"] for row in events if row["event_type"] == "session/end-seed"]
    assert seed_events == [{
        "inherited": True,
        "source_session_id": "parent",
        "source_message_count": len(parent) - 1,
    }]


def test_fork_before_any_completed_turn_starts_the_child_fresh(tmp_path):
    home = tmp_path / "engine"
    append_session_message(home, "parent", "user", "only the active turn")

    seeded = _fork_subagent_session_prefix(home, "parent", "child")

    assert seeded == 1
    assert read_session_all_messages(home, "child") == []
    assert _session_model_config(home, "child").get("_delegate_from") == "parent"
    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_session("child")["parent_session_id"] == "parent"


def test_fork_prefix_refuses_an_unbalanced_tool_tail(tmp_path):
    home = tmp_path / "engine"
    append_session_message(
        home, "parent", "assistant", "calling a tool", {
            "tool_calls": [{"id": "call-1", "name": "local_file",
                            "arguments": {"action": "read", "path": "x"}}],
        },
    )

    with pytest.raises(ValueError, match="open turn"):
        fork_session_through_turn(home, "parent", "child", 1)
    assert read_session_all_messages(home, "child") == []