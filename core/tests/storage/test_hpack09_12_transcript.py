"""HPACK-09: transcript projection, retryable turn details and tool-occurrence identity.

Every test drives the real ``SessionDB`` on a temporary SQLite file and reopens it:
the invariants under test are durable (rows, identity columns, display index and
the append-only event projection), so an in-memory store would prove nothing.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL before the
# interpreter's ``sqlite3`` binds an older engine (see the sibling storage tests).
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import json
from pathlib import Path

import pytest

from atlas.engine.agent.transcript_repair import (
    canonical_display_projection,
    canonical_tool_occurrence_key,
    tool_occurrence_aliases,
)
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit


def _seed(db: SessionDB, session_id: str = "hpack09") -> None:
    db.ensure_session(session_id, "api_server")


def _rows(db: SessionDB, session_id: str):
    return db._read_all("SELECT * FROM messages WHERE session_id = ? ORDER BY id", (session_id,))


def _active_count(db: SessionDB, session_id: str) -> int:
    return int(db._read_one(
        "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1", (session_id,))[0])


def _uids_of(row) -> dict:
    raw = row["tool_call_uids"]
    return json.loads(raw) if isinstance(raw, str) and raw else {}


# --------------------------------------------------------------------------- #
# Tool-id variants: one canonical occurrence across provider spellings
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_tool_id_variants_resolve_to_one_occurrence(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        db.append_messages_batch("hpack09", [
            {"role": "user", "content": "read the file"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_abc123", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]},
            # The provider spelling changed between the call and its result (an Anthropic
            # ``toolu_`` result against an OpenAI ``call_`` call): one occurrence, not two.
            {"role": "tool", "content": "file body", "tool_call_id": "toolu_abc123",
             "tool_name": "read_file"},
        ])
        rows = _rows(db, "hpack09")
        assistant = next(row for row in rows if row["role"] == "assistant")
        result = next(row for row in rows if row["role"] == "tool")
        call_uids = _uids_of(assistant)
        assert list(call_uids) == ["call_abc123"]
        assert result["tool_call_uid"] == call_uids["call_abc123"]
        assert _active_count(db, "hpack09") == 3

    assert canonical_tool_occurrence_key({"id": "call_abc123"}) == \
        canonical_tool_occurrence_key("toolu_abc123") == \
        canonical_tool_occurrence_key({"call_id": "abc123"})
    assert canonical_tool_occurrence_key({"index": 2}) == "index:2"
    assert "index:2" in tool_occurrence_aliases("functions.read_file:2")

    with SessionDB(db_path=db_path) as db:
        rows = _rows(db, "hpack09")
        assistant = next(row for row in rows if row["role"] == "assistant")
        result = next(row for row in rows if row["role"] == "tool")
        assert result["tool_call_uid"] == _uids_of(assistant)["call_abc123"]


@pytest.mark.unit
def test_legacy_rows_gain_durable_occurrence_identity_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, timestamp, active, display_order) "
            "VALUES (?, 'user', 'legacy ask', 1.0, 1, 1)", ("hpack09",))
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, tool_calls, timestamp, active, display_order) "
            "VALUES (?, 'assistant', '', ?, 2.0, 1, 2)",
            ("hpack09", json.dumps([{"id": "call_legacy1", "type": "function",
                                     "function": {"name": "read_file", "arguments": "{}"}}])))
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, tool_call_id, tool_name, timestamp, "
            "active, display_order) VALUES (?, 'tool', 'legacy result', 'toolu_legacy1', 'read_file', 3.0, 1, 3)",
            ("hpack09",))
        before = db.validate_conversation_coverage("hpack09")
        assert before["ok"] is True  # exact ids pair; identity is only not durable yet

        first = db.repair_tool_occurrence_identity("hpack09")
        assert first["minted_assistant_uids"] == 1
        assert first["updated"] == 1
        rows = _rows(db, "hpack09")
        assistant = next(row for row in rows if row["role"] == "assistant")
        result = next(row for row in rows if row["role"] == "tool")
        assert result["tool_call_uid"] == _uids_of(assistant)["call_legacy1"]

        second = db.repair_tool_occurrence_identity("hpack09")
        assert second == {"scanned": 0, "updated": 0, "minted_assistant_uids": 0, "unresolved": 0}

    with SessionDB(db_path=db_path) as db:
        rows = _rows(db, "hpack09")
        assistant = next(row for row in rows if row["role"] == "assistant")
        result = next(row for row in rows if row["role"] == "tool")
        assert result["tool_call_uid"] == _uids_of(assistant)["call_legacy1"]


# --------------------------------------------------------------------------- #
# Retryable turn: a re-handed replay is ONE logical turn; terminal result ONE row
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_retry_rehand_does_not_duplicate_the_logical_turn(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        db.append_messages_batch("hpack09", [
            {"role": "user", "content": "retry me"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_retry", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "content": "result", "tool_call_id": "call_retry"},
        ])
        before = _rows(db, "hpack09")
        assert len(before) == 3

        # The failed-turn replay: a restore projection WITHOUT row ids or CAS snapshots
        # (the shape a wire/handoff strips to) carries the durable marker and message_uid.
        replayed = db.get_messages_as_conversation("hpack09", repair_alternation=False)
        assert all("_row_id" not in message for message in replayed)
        assert all(message.get("message_uid") for message in replayed)
        inserted = db.append_messages_batch("hpack09", replayed)
        assert inserted == 0
        assert _active_count(db, "hpack09") == 3
        assert [row["message_uid"] for row in _rows(db, "hpack09")] == \
            [row["message_uid"] for row in before]

        # A retried turn that truly edited the message is a new payload, never silently
        # dropped: it inserts and the coverage repair resolves it to ONE active row.
        edited = [dict(replayed[0], content="retry me (edited)")]
        assert db.append_messages_batch("hpack09", edited) == 1
        coverage = db.validate_conversation_coverage("hpack09")
        assert coverage["duplicate_active_message_uids"]
        assert "duplicate_active_message_uid" in coverage["gaps"]
        assert coverage["ok"] is False

        repaired = db.repair_conversation_coverage("hpack09")
        assert repaired["changed"] is True
        assert repaired["after"]["ok"] is True
        assert repaired["after"]["active_rows"] == 3
        assert repaired["after"]["retired_rows"] == 1
        second = db.repair_conversation_coverage("hpack09")
        assert second["changed"] is False
        assert second["after"]["retired_rows"] == 1
        events = [event for event in db.list_session_events("hpack09")
                  if event["event_type"] == "messages.deactivated"]
        assert events and events[0]["payload"]["reason"] == "coverage_repair"

    with SessionDB(db_path=db_path) as db:
        assert _active_count(db, "hpack09") == 3
        assert db.validate_conversation_coverage("hpack09")["ok"] is True
        assert [row["id"] for row in db.get_messages("hpack09", include_inactive=True)] == \
            [row["id"] for row in _rows(db, "hpack09")]


@pytest.mark.unit
def test_cas_concurrent_winner_is_adopted_not_overwritten(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        db.append_messages_batch("hpack09", [
            {"role": "user", "content": "ask"},
            {"role": "assistant", "content": "first answer"},
        ])
        live = db.get_messages_as_conversation("hpack09", repair_alternation=True)
        snapshot = live[-1]["_db_row_snapshot"]
        assert isinstance(snapshot, str)
        live[-1]["content"] = "sanitizer rewrite"  # the live dict's own edit, never committed yet

        rows = _rows(db, "hpack09")
        target = next(row for row in rows if row["role"] == "assistant")
        # Another writer wins between the snapshot and our flush.
        db._write_sql("UPDATE messages SET content = ? WHERE id = ?",
                      (db._encode_content("concurrent winner"), int(target["id"])))

        assert db.append_messages_batch("hpack09", live) == 0
        # The rewrite lost the CAS: the flush adopts the concurrent winner instead of writing its
        # own (possibly stale) payload over it. ``append_messages_batch`` exposes the durable row as
        # the canonical-row bookkeeping on the live dict; the agent flush then hands it to the dict.
        assert live[-1]["_canonical_row"]["content"] == "concurrent winner"
        rows = _rows(db, "hpack09")
        assert len([row for row in rows if row["role"] == "assistant"]) == 1
        assert db._decode_content(next(row for row in rows if row["role"] == "assistant")["content"]) == \
            "concurrent winner"

    with SessionDB(db_path=db_path) as db:
        assert [message["content"] for message in db.get_messages("hpack09")] == \
            ["ask", "concurrent winner"]


# --------------------------------------------------------------------------- #
# Display projection: derivation, generation identity and cache revision
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_display_projection_is_stable_across_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        revision_before = db.projection_revision("hpack09")
        db.append_messages_batch("hpack09", [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_display", "type": "function",
                "function": {"name": "task", "arguments": "{}"}}]},
            {"role": "tool", "content": "model-only scaffolding", "tool_call_id": "call_display",
             "display_metadata": {"model_only": True}},
            # A compaction carrier arrives without display_kind: the canonical projection derives the
            # hidden handoff kind, exactly as the compressor's own carriers are stamped.
            {"role": "user", "content": "[CONTEXT SUMMARY]: prior turns",
             "_compressed_summary": True},
        ])
        assert db.projection_revision("hpack09") > revision_before
        rows = _rows(db, "hpack09")
        carrier = next(row for row in rows if row["_compressed_summary"])
        tool_row = next(row for row in rows if row["role"] == "tool")
        assert carrier["display_kind"] == "hidden"
        assert json.loads(tool_row["display_metadata"])["model_only"] is True
        identities = db.display_identities_for_rows(rows)
        assert set(identities) == {int(row["id"]) for row in rows}

        projection = canonical_display_projection({
            "role": "tool", "content": "model-only scaffolding", "tool_call_id": "call_display",
            "display_metadata": {"model_only": True}, "tool_name": None, "tool_calls": None,
            "timestamp": tool_row["timestamp"],
        })
        assert projection["model_only"] is True
        assert projection["display_kind"] is None
        assert projection["compaction_carrier"] is False

        # System-notice rows keep their durable kind, and a non-string typed-ask stamp is dropped
        # rather than rendered as a prompt by a display reader.
        notice = canonical_display_projection({
            "role": "assistant", "content": "the turn failed", "display_kind": "failed_turn",
            "display_metadata": {"typed_ask": {"not": "text"}},
        })
        assert notice["system_notice"] is True
        assert notice["display_kind"] == "failed_turn"
        assert notice["display_metadata"] is None

    with SessionDB(db_path=db_path) as db:
        rows = _rows(db, "hpack09")
        carrier = next(row for row in rows if row["_compressed_summary"])
        tool_row = next(row for row in rows if row["role"] == "tool")
        assert carrier["display_kind"] == "hidden"
        assert db._decode_display_metadata(tool_row["display_metadata"]) == {"model_only": True}
        assert db.display_identities_for_rows(rows) == identities
        projection = db.canonical_display_projection({
            "role": "user", "content": db._decode_content(carrier["content"]),
            "_compressed_summary": True,
        })
        assert projection["compaction_carrier"] is True
        assert projection["display_kind"] == "hidden"


@pytest.mark.unit
def test_retry_turn_event_projection_stays_causal(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        _seed(db)
        db.append_session_event("hpack09", "turn/start", {"turn_id": "turn-1"})
        db.append_messages_batch("hpack09", [
            {"role": "user", "content": "ask one"},
            {"role": "assistant", "content": "answer one"},
            {"role": "user", "content": "ask two"},
            {"role": "assistant", "content": "answer two"},
        ])
        outcome = db.rewind_user_turn("hpack09", 1)
        assert outcome.turns_undone == 1
        events = db.list_session_events("hpack09")
        kinds = [event["event_type"] for event in events]
        assert kinds.index("turn/start") < len(kinds) - 1
        deactivated = [event for event in events if event["event_type"] == "messages.deactivated"]
        assert len(deactivated) == 1
        assert deactivated[0]["payload"]["reason"] == "rewind"
        assert deactivated[0]["payload"]["target_message_id"] == 3
        active = db.get_messages("hpack09")
        assert [message["content"] for message in active] == ["ask one", "answer one"]

    with SessionDB(db_path=db_path) as db:
        assert [message["content"] for message in db.get_messages("hpack09")] == \
            ["ask one", "answer one"]
        assert len(db.get_messages("hpack09", include_inactive=True)) == 4
        reasons = [event["payload"].get("reason") for event in db.list_session_events("hpack09")]
        assert "rewind" in reasons
