"""HPACK-12: conversation identity, coverage, portability and rewind consistency.

Real temporary SQLite files only: every invariant here is durable (session rows,
message identity, active/inactive flags, the append-only event projection and the
CJK/trigram FTS index), and each test closes and reopens the store to prove it.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import json
from pathlib import Path

import pytest

from atlas.engine.session_sync import (
    capture_portable_session,
    capture_session,
    reconcile_session_transcript,
    restore_session,
    rewind_user_turn as sync_rewind_user_turn,
)
from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_portability import (
    SESSION_PORTABILITY_FORMAT,
    SESSION_PORTABILITY_FORMAT_VERSION,
    SessionPortabilityError,
)
from atlas.engine.state.atlas_state_rewind import RewindCoverageError

pytestmark = pytest.mark.unit


def _active_ids(db: SessionDB, session_id: str) -> list[int]:
    return [int(row[0]) for row in db._read_all(
        "SELECT id FROM messages WHERE session_id = ? AND active = 1 ORDER BY id", (session_id,))]


def _session_row_count(db: SessionDB) -> int:
    return int(db._read_one("SELECT COUNT(*) FROM sessions")[0])


# --------------------------------------------------------------------------- #
# Conversation identity: canonical aliases across the compression lineage
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_conversation_identity_resolves_compression_lineage_aliases(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.create_session("parent-id", "api_server", session_key="agent:main:local",
                          profile_name="default")
        db.append_message("parent-id", "user", content="compacted ask")
        db.end_session("parent-id", "compression")
        db.create_session("child-id", "api_server", parent_session_id="parent-id",
                          session_key="agent:main:local", profile_name="default")
        db.append_message("child-id", "user", content="continuation")
        # A branch child is a NEW conversation, never an alias of its parent.
        db.create_session("branch-id", "api_server", parent_session_id="parent-id",
                          model_config={"_branched_from": "parent-id"}, profile_name="default")

        parent = db.resolve_conversation_identity("parent-id")
        child = db.resolve_conversation_identity("child-id")
        branch = db.resolve_conversation_identity("branch-id")
        assert parent["root_session_id"] == child["root_session_id"] == "parent-id"
        assert parent["tip_session_id"] == child["tip_session_id"] == "child-id"
        assert parent["alias_session_ids"] == child["alias_session_ids"] == ["parent-id", "child-id"]
        assert child["is_compression_child"] is True
        assert parent["is_compression_child"] is False
        assert child["session_key"] == "agent:main:local"
        assert child["profile_name"] == "default"
        assert branch["root_session_id"] == "branch-id"
        assert branch["alias_session_ids"] == ["branch-id"]
        assert db.resolve_conversation_identity("no-such-session") is None
        assert db.resolve_conversation_identity("parent-i")["session_id"] == "parent-id"

    with SessionDB(db_path=db_path) as db:
        child = db.resolve_conversation_identity("child-id")
        assert child["alias_session_ids"] == ["parent-id", "child-id"]
        assert child["profile_name"] == "default"


# --------------------------------------------------------------------------- #
# Coverage: merged user run, retired rows, tail originals; repair is idempotent
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_coverage_report_counts_and_repair_are_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("coverage", "api_server")
        db.append_messages_batch("coverage", [
            {"role": "user", "content": "merged one"},
            {"role": "user", "content": "merged two"},
            {"role": "assistant", "content": "reply"},
        ])
        # A legacy tool turn written before per-occurrence identity existed.
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, tool_calls, timestamp, active, display_order) "
            "VALUES (?, 'assistant', '', ?, 4.0, 1, 4)",
            ("coverage", json.dumps([{"id": "call_legacy1", "type": "function",
                                     "function": {"name": "read_file", "arguments": "{}"}}])))
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, tool_call_id, tool_name, timestamp, "
            "active, display_order) VALUES (?, 'tool', 'legacy result', 'call_legacy1', 'read_file', 5.0, 1, 5)",
            ("coverage",))
        db.append_messages_batch("coverage", [
            {"role": "user", "content": "later"},
            {"role": "assistant", "content": "later reply"},
        ])
        db.rewind_user_turn("coverage", 2)

        report = db.validate_conversation_coverage("coverage")
        assert report["active_rows"] == 5
        assert report["retired_rows"] == 2
        assert report["archived_rows"] == 0
        assert report["active_by_role"] == {"user": 2, "assistant": 2, "tool": 1}
        assert report["merged_user_runs"] == [[1, 2]]
        assert report["uncounted_merged_rows"] == 1
        assert report["orphan_tool_result_ids"] == []
        assert report["unpaired_tool_call_ids"] == []
        assert report["ok"] is True

        first = db.repair_conversation_coverage("coverage")
        assert first["changed"] is True
        assert first["tool_occurrence_uids"]["minted_assistant_uids"] == 1
        assert first["tool_occurrence_uids"]["updated"] == 1
        assert first["after"]["active_rows"] == 5
        assert first["after"]["retired_rows"] == 2
        second = db.repair_conversation_coverage("coverage")
        assert second["changed"] is False
        assert second["tool_occurrence_uids"] == {
            "scanned": 0, "updated": 0, "minted_assistant_uids": 0, "unresolved": 0}
        assert second["deactivated_message_ids"] == []

        rows = db._read_all("SELECT * FROM messages WHERE session_id = ? ORDER BY id", ("coverage",))
        assistant = next(row for row in rows if row["role"] == "assistant" and row["tool_calls"])
        result = next(row for row in rows if row["role"] == "tool")
        assert result["tool_call_uid"] == json.loads(assistant["tool_call_uids"])["call_legacy1"]

    with SessionDB(db_path=db_path) as db:
        report = db.validate_conversation_coverage("coverage")
        assert report["active_rows"] == 5
        assert report["retired_rows"] == 2
        assert report["merged_user_runs"] == [[1, 2]]
        assert report["ok"] is True
        assert db.repair_conversation_coverage("coverage")["changed"] is False


# --------------------------------------------------------------------------- #
# Portability: cross-machine identity/events/flags, CJK FTS, rewind, refusals
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_portable_roundtrip_preserves_identity_lineage_flags_fts_and_rewind(tmp_path: Path) -> None:
    source = tmp_path / "source" / "state.db"
    with SessionDB(db_path=source) as db:
        db.create_session("parent-id", "api_server", session_key="agent:main:local",
                          profile_name="alpha")
        db.append_message("parent-id", "user", content="parent ask")
        db.append_message("parent-id", "assistant", content="parent answer")
        db.end_session("parent-id", "compression")
        db.create_session("child-id", "api_server", parent_session_id="parent-id",
                          session_key="agent:main:local", profile_name="alpha")
        db.set_session_pinned("child-id", True)
        db.append_session_event("child-id", "turn/start", {"turn_id": "turn-1"})
        db.append_messages_batch("child-id", [
            {"role": "user", "content": "你好世界"},
            {"role": "assistant", "content": "收到"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call_cjk", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "content": "工具结果", "tool_call_id": "call_cjk"},
            {"role": "user", "content": "retire this turn"},
            {"role": "assistant", "content": "retire answer"},
        ])
        db.append_session_event("child-id", "session/import-complete",
                                {"source": "restore", "message_count": 6})
        from atlas.engine.state.atlas_state_events import checkpoint_on_db
        checkpoint = checkpoint_on_db(db, "child-id", label="portable")
        checkpoint_id = checkpoint["checkpoint_id"]
        db.rewind_user_turn("child-id", 1)
        parent_env = db.export_portable_session("parent-id")
        child_env = db.export_portable_session("child-id")
        assert child_env["format"] == SESSION_PORTABILITY_FORMAT
        assert child_env["format_version"] == SESSION_PORTABILITY_FORMAT_VERSION
        assert child_env["lineage_session_ids"] == ["parent-id", "child-id"]
        assert [message["active"] for message in child_env["session"]["messages"]] == \
            [1, 1, 1, 1, 0, 0]
        assert child_env["events"]

    target = tmp_path / "target" / "state.db"
    with SessionDB(db_path=target) as db:
        result = db.import_portable_sessions([parent_env, child_env], strict_lineage=True)
        assert result["ok"] is True
        assert result["imported"] == 2
        assert db.get_session("child-id")["parent_session_id"] == "parent-id"
        assert db.get_session("child-id")["pinned"] == 1
        assert db.get_session("child-id")["session_key"] == "agent:main:local"
        assert db.get_session("child-id")["profile_name"] == "alpha"
        assert db.verify_imported_conversation("child-id", child_env["session"])["ok"] is True
        assert db.verify_imported_conversation("parent-id", parent_env["session"])["ok"] is True
        events = db.list_session_events("child-id")
        assert {event["event_type"] for event in events} >= {
            "turn/start", "session/import-complete", "checkpoint/created"}
        rows = db._read_all("SELECT * FROM messages WHERE session_id = ? ORDER BY id", ("child-id",))
        assistant = next(row for row in rows if row["tool_calls"])
        tool_row = next(row for row in rows if row["role"] == "tool")
        assert tool_row["tool_call_uid"] == json.loads(assistant["tool_call_uids"])["call_cjk"]

    with SessionDB(db_path=target) as db:
        from atlas.engine.state.atlas_state_events import restore_checkpoint_on_db
        assert restore_checkpoint_on_db(db, "child-id", checkpoint_id=checkpoint_id)["checkpoint_id"] \
            == checkpoint_id
        assert [row["id"] for row in db.search_sessions(limit=10)] and \
            "child-id" in {row["id"] for row in db.search_sessions(limit=10)}
        assert [hit["session_id"] for hit in db.search_messages("你好世界")] == ["child-id"]
        assert [hit["session_id"] for hit in db.search_messages("工具结果")] == ["child-id"]
        outcome = db.rewind_user_turn("child-id", 0)
        assert outcome.turns_undone == 1
        assert [message["content"] for message in db.get_messages("child-id")] == []
        assert len(db.get_messages("child-id", include_inactive=True)) == 6


@pytest.mark.unit
def test_portable_import_refuses_foreign_and_corrupt_payloads_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("local", "api_server")
        db.append_message("local", "user", content="keep me")
        sessions_before = _session_row_count(db)

        with pytest.raises(SessionPortabilityError) as foreign:
            db.import_portable_sessions([{"format": "another-tool", "session": {"id": "x"}, "events": []}])
        assert foreign.value.code == "foreign_format"
        with pytest.raises(SessionPortabilityError) as newer:
            db.import_portable_sessions([{
                "format": SESSION_PORTABILITY_FORMAT, "format_version": 99,
                "session": {"id": "future", "messages": []}, "events": [],
            }])
        assert newer.value.code == "unsupported_version"
        with pytest.raises(SessionPortabilityError) as corrupt:
            db.import_portable_sessions([{"format": SESSION_PORTABILITY_FORMAT,
                                          "format_version": 1, "session": {"messages": []}}])
        assert corrupt.value.code == "invalid_payload"
        # Atomic: one bad entry in a batch leaves the good entry unwritten too.
        with pytest.raises(SessionPortabilityError):
            db.import_portable_sessions([
                {"id": "would-have-imported", "source": "api_server",
                 "messages": [{"role": "user", "content": "ok"}]},
                {"format": "another-tool", "session": {"id": "bad"}, "events": []},
            ])
        assert db.get_session("would-have-imported") is None
        assert db.get_session("future") is None
        assert _session_row_count(db) == sessions_before
        assert [message["content"] for message in db.get_messages("local")] == ["keep me"]

    with SessionDB(db_path=db_path) as db:
        assert _session_row_count(db) == sessions_before


# --------------------------------------------------------------------------- #
# Rewind: durable coverage validation, retained rows, FTS, event causality
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_rewind_validates_durable_coverage_and_retains_inactive_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("rewind", "api_server")
        db.append_messages_batch("rewind", [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second question"},
            {"role": "assistant", "content": "second answer"},
        ])
        active_before = _active_ids(db, "rewind")
        plan = db.validate_rewind_coverage("rewind", 1)
        assert plan["ok"] is True
        assert plan["target_row_id"] == 3
        assert plan["durable_active_ids"] == active_before

        # A tampered warm history is a typed refusal with NOTHING written.
        warm = db.get_messages_as_conversation("rewind")
        warm[2]["content"] = "tampered warm ask"
        with pytest.raises(RewindCoverageError):
            db.rewind_user_turn("rewind", 1, warm_history=warm)
        assert _active_ids(db, "rewind") == active_before
        assert not [event for event in db.list_session_events("rewind")
                    if event["event_type"] == "messages.deactivated"]

        outcome = db.rewind_user_turn("rewind", 1)
        assert outcome.turns_undone == 1
        assert _active_ids(db, "rewind") == [1, 2]
        inactive = db.get_messages("rewind", include_inactive=True)[2:]
        assert [message["id"] for message in inactive] == [3, 4]
        assert [message["content"] for message in inactive] == ["second question", "second answer"]
        assert [hit["session_id"] for hit in db.search_messages("first answer")] == ["rewind"]
        assert [hit["session_id"] for hit in
                db.search_messages("second answer", include_inactive=True)] == ["rewind"]
        deactivated = [event for event in db.list_session_events("rewind")
                       if event["event_type"] == "messages.deactivated"]
        assert len(deactivated) == 1
        assert deactivated[0]["payload"]["message_ids"] == [3, 4]
        assert deactivated[0]["payload"]["reason"] == "rewind"

    with SessionDB(db_path=db_path) as db:
        assert _active_ids(db, "rewind") == [1, 2]
        assert [message["content"] for message in db.get_messages("rewind")] == \
            ["first question", "first answer"]
        assert [hit["session_id"] for hit in db.search_messages("first question")] == ["rewind"]


@pytest.mark.unit
def test_rewind_refuses_an_unknown_retained_tool_result_gap(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("gap", "api_server")
        db.append_messages_batch("gap", [
            {"role": "user", "content": "ask one"},
            {"role": "assistant", "content": "answer one"},
        ])
        # A result whose call never existed: an unknown gap in the retained prefix.
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, tool_call_id, tool_name, timestamp, "
            "active, display_order) VALUES (?, 'tool', 'ghost result', 'ghost-call', 'read_file', 3.0, 1, 3)",
            ("gap",))
        db.append_messages_batch("gap", [
            {"role": "user", "content": "ask two"},
            {"role": "assistant", "content": "answer two"},
        ])
        active_before = _active_ids(db, "gap")
        assert db.validate_conversation_coverage("gap")["orphan_tool_result_ids"] == [3]
        with pytest.raises(RewindCoverageError) as refused:
            db.rewind_user_turn("gap", 1)
        assert "unknown_tool_result_gap" in str(refused.value)
        assert _active_ids(db, "gap") == active_before

    with SessionDB(db_path=db_path) as db:
        assert _active_ids(db, "gap") == active_before


# --------------------------------------------------------------------------- #
# session_sync: canonical identity/coverage on the normal paths
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_session_sync_portable_capture_restore_and_rewind_use_canonical_functions(tmp_path: Path) -> None:
    source_home = tmp_path / "source-home"
    target_home = tmp_path / "target-home"
    source_home.mkdir()
    with SessionDB(db_path=source_home / "state.db") as db:
        db.ensure_session("sync", "api_server", session_key="agent:main:local")
        db.append_messages_batch("sync", [
            {"role": "user", "content": "sync one"},
            {"role": "assistant", "content": "sync answer one"},
            {"role": "user", "content": "sync two"},
            {"role": "assistant", "content": "sync answer two"},
        ])

    envelope = capture_portable_session(source_home, "sync")
    assert envelope["format"] == SESSION_PORTABILITY_FORMAT
    raw = capture_session(source_home, "sync")
    assert "format" not in raw  # the legacy raw export keeps its exact shape

    restore_session(target_home, envelope)
    with SessionDB(db_path=target_home / "state.db") as db:
        assert db.get_session("sync")["session_key"] == "agent:main:local"
        assert [message["content"] for message in db.get_messages("sync")] == \
            ["sync one", "sync answer one", "sync two", "sync answer two"]
        reconciliation = reconcile_session_transcript(target_home, "sync")
        assert reconciliation["status"] == "consistent"
        assert reconciliation["coverage"]["ok"] is True
        assert reconciliation["coverage"]["active_rows"] == 4

    snapshot = sync_rewind_user_turn(source_home, "sync", 1)
    assert snapshot is not None
    with SessionDB(db_path=source_home / "state.db") as db:
        assert [message["content"] for message in db.get_messages("sync")] == \
            ["sync one", "sync answer one"]
        assert len(db.get_messages("sync", include_inactive=True)) == 4
