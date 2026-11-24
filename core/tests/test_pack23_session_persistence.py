"""PACK-23: append-only session truth, reader-side repair and fail-closed checkpoints.

Every test drives the real ``SessionDB`` on an isolated SQLite file. The
contracts under test mirror DeepSeek-Harness:

* ``session-persistence`` — events are append-only, a torn tail is never
  returned, and one shared writer serves the whole process.
* ``core/session/src/repair.ts`` — deterministic synthetic closers for an
  interrupted tail, without rewriting the durable transcript.
* ``core/session/src/fork.ts`` — a fork cut inside an open turn is refused
  unless the explicit repair policy is requested.
* ``session-checkpoint-policy`` — checkpoint failures fail closed and leave
  nothing half-written.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL; a bare
# ``import sqlite3`` first would pin the interpreter's older engine (the WAL /
# data-version behavior later tests rely on).
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.engine.session_handle import open_session_handle
from atlas.engine.session_sync import (
    SessionForkOpenTurnError,
    append_session_event,
    append_session_message,
    capture_session,
    create_session_checkpoint,
    fork_session_through_turn,
    migrate_legacy_sessions,
    read_session_event_page,
    read_session_event_tail,
    read_session_events,
    read_session_model_messages,
    reconcile_session_transcript,
    restore_session_checkpoint,
    restore_session,
    rewind_user_turn,
)
from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_events import (
    EVENT_CHECKPOINT_CREATED,
    EVENT_IMPORT_COMPLETE,
    SYNTHETIC_MESSAGE_UID_PREFIX,
    SessionCheckpointError,
)

pytestmark = pytest.mark.unit


def _owner(tag: str) -> str:
    from atlas.engine.state.atlas_state_pidns import holder_namespace_token

    return f"pid={os.getpid()}{holder_namespace_token()}:pack23={tag}"


def _append(db: SessionDB, session_id: str, role: str, content: object = "",
            **metadata: object) -> int:
    return db.append_message(session_id, role, content=content, **metadata)


def _checkpoint_event_count(home: Path, session_id: str) -> int:
    with SessionDB(db_path=home / "state.db") as db:
        row = db._read_one(
            "SELECT COUNT(*) FROM session_events WHERE session_id = ? AND event_type = ?",
            (session_id, EVENT_CHECKPOINT_CREATED),
        )
        return int(row[0])


# --------------------------------------------------------------------------- #
# B4: migration targets the right store and maps the right columns
# --------------------------------------------------------------------------- #
class _LegacyStore:
    """Minimal MemoryStore surface used by ``migrate_legacy_sessions``."""

    async def list_conversation_ids(self) -> set[str]:
        return {"legacy-conv"}

    async def list_conversations(self, limit=None) -> list[dict]:
        return [{
            "id": "legacy-conv", "title": "旧会话", "source": "atlas_legacy",
            "created_at": "2024-01-01T00:00:00Z",
        }]

    async def get_messages_with_rowid(self, conversation_id: str) -> list[dict]:
        assert conversation_id == "legacy-conv"
        return [
            {
                "id": "legacy-user-1", "role": "user", "content": "旧问题",
                "created_at": "2024-01-01T00:00:00Z", "metadata": "{}",
            },
            {
                "id": "legacy-assistant-2", "role": "assistant", "content": "",
                "created_at": "2024-01-01T00:01:00Z",
                "metadata": json.dumps({
                    "tool_calls": [{
                        "id": "legacy-call-1", "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }],
                }),
            },
            {
                "id": "legacy-tool-3", "role": "tool", "content": "工具结果",
                "created_at": "2024-01-01T00:02:00Z",
                "metadata": json.dumps({
                    "tool_name": "read_file", "tool_call_id": "legacy-call-1",
                }),
            },
        ]


@pytest.mark.unit
def test_b4_migration_backs_up_legacy_store_and_maps_every_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_db = tmp_path / "legacy" / "atlas.sqlite3"
    legacy_db.parent.mkdir()
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute("CREATE TABLE legacy_only(value TEXT)")
        conn.execute("INSERT INTO legacy_only VALUES ('legacy-bytes')")
        conn.commit()
    legacy_bytes = legacy_db.read_bytes()
    monkeypatch.setattr(
        "atlas.config.get_config", lambda: SimpleNamespace(db_path=legacy_db))

    home = tmp_path / "engine"
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("preexisting", "api_server")

    report = asyncio.run(migrate_legacy_sessions(
        home, _LegacyStore(), backup_root=tmp_path / "backups",
    ))
    assert report.status == "ready", report.error
    assert (report.imported_sessions, report.imported_messages) == (1, 3)

    backup_dirs = list((tmp_path / "backups").iterdir())
    assert len(backup_dirs) == 1
    backup = backup_dirs[0]
    # B4: the atlas.sqlite3 backup is the LEGACY store, never a copy of state.db.
    assert (backup / "atlas.sqlite3").read_bytes() == legacy_bytes
    assert (backup / "atlas.sqlite3").read_bytes() != (backup / "state.db").read_bytes()

    payload = capture_session(home, "legacy-conv")
    assert payload is not None
    assert [item["role"] for item in payload["messages"]] == ["user", "assistant", "tool"]
    assert payload["messages"][0]["message_uid"] == "legacy-user-1"
    assert payload["messages"][1]["tool_calls"][0]["id"] == "legacy-call-1"
    assert payload["messages"][2]["tool_call_id"] == "legacy-call-1"
    assert payload["messages"][2]["tool_name"] == "read_file"

    reconciliation = reconcile_session_transcript(home, "legacy-conv")
    assert reconciliation["status"] == "consistent"
    assert reconciliation["seeded"] is True
    with SessionDB(db_path=home / "state.db") as db:
        assert db.list_session_events("legacy-conv")[-1]["event_type"] == EVENT_IMPORT_COMPLETE


@pytest.mark.unit
def test_b4_migration_refuses_a_legacy_store_that_is_the_session_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "engine"
    home.mkdir()
    same_path = home / "state.db"
    monkeypatch.setattr(
        "atlas.config.get_config", lambda: SimpleNamespace(db_path=same_path))

    report = asyncio.run(migrate_legacy_sessions(home, _LegacyStore()))
    assert report.status == "failed"
    assert "同一个数据库" in (report.error or "")
    # Nothing was created or imported by a refused self-migration.
    assert not same_path.exists()


# --------------------------------------------------------------------------- #
# One shared writer + one transaction per append (write amplification)
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_one_shared_writer_and_one_transaction_per_message_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.engine.state.atlas_state_registry as registry

    home = tmp_path / "engine"
    constructions = 0
    real_open = registry._open_session_db

    def counting_open(path: Path) -> SessionDB:
        nonlocal constructions
        constructions += 1
        return real_open(path)

    monkeypatch.setattr(registry, "_open_session_db", counting_open)
    # Warm the registry once so construction is no longer part of the measurement.
    append_session_message(home, "amp", "user", "warm-up")
    assert constructions == 1

    writes = 0
    real_execute = SessionDB._execute_write

    def counting_execute(self, fn, patience_s=None, **kwargs):
        nonlocal writes
        writes += 1
        return real_execute(self, fn, patience_s, **kwargs)

    monkeypatch.setattr(SessionDB, "_execute_write", counting_execute)
    first_uid = append_session_message(home, "amp", "assistant", "one transaction")
    assert first_uid
    assert writes == 1
    assert constructions == 1

    writes = 0
    append_session_message(home, "amp", "user", "still one transaction")
    assert writes == 1
    assert constructions == 1  # never a second SessionDB writer


# --------------------------------------------------------------------------- #
# Append-only handle
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_append_only_handle_batches_events_and_fences_checkpoint(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    with open_session_handle(home, "handle", _owner("events")) as handle:
        handle.append_message("user", "hello")
        seqs = handle.append_events([
            ("test/first", {"index": 0}),
            ("test/second", {"index": 1}),
        ])
        assert len(seqs) == 2 and seqs[1] == seqs[0] + 1
        assert [event["event_type"] for event in handle.read_events()][-2:] == [
            "test/first", "test/second",
        ]
        checkpoint = handle.checkpoint("before-model-request")
        assert checkpoint["event_watermark"] == seqs[-1]
        assert checkpoint["message_rows"] == 1

    # The event log refuses rewrite and deletion, at the SQLite level.
    with SessionDB(db_path=home / "state.db") as db:
        for statement in (
            "UPDATE session_events SET event_type = 'tampered' WHERE seq = ?",
            "DELETE FROM session_events WHERE seq = ?",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db._conn.execute(statement, (seqs[0],))
        db._conn.rollback()

    restored = restore_session_checkpoint(
        home, "handle", checkpoint_id=checkpoint["checkpoint_id"],
    )
    assert restored["label"] == "before-model-request"


# --------------------------------------------------------------------------- #
# Reader-side repair of the event tail
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_event_reader_repairs_open_turn_idempotently_without_rewriting_messages(
    tmp_path: Path,
) -> None:
    home = tmp_path / "engine"
    append_session_event(home, "turns", "turn/start", {"turn_id": "turn-1"})

    pure_first = read_session_event_tail(home, "turns")
    pure_second = read_session_event_tail(home, "turns")
    assert pure_first == pure_second
    assert pure_first["open_turn_ids"] == ["turn-1"]
    assert len(pure_first["synthetic_closers"]) == 1
    closer = pure_first["synthetic_closers"][0]
    assert closer["event_type"] == "turn/end"
    assert closer["payload"]["synthetic"] is True
    assert closer["payload"]["reason"] == "interrupted"
    assert int(closer["seq"]) == int(pure_first["events"][-1]["seq"]) + 1

    first = read_session_events(home, "turns")
    second = read_session_events(home, "turns")
    assert first == second
    assert first[-1]["event_type"] == "turn/end"
    assert first[-1]["payload"]["synthetic"] is True
    assert read_session_event_tail(home, "turns")["open_turn_ids"] == []
    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_messages("turns", limit=10) == []


@pytest.mark.unit
def test_event_reader_skips_truncated_tail_rows_and_pages_losslessly(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_event(home, "torn", "test/first", {"index": 0})
    with SessionDB(db_path=home / "state.db") as db:
        # A crash can leave a row whose payload never finished decoding. The
        # append-only triggers allow INSERT; UPDATE/DELETE stay forbidden.
        db._write_sql(
            "INSERT INTO session_events(session_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("torn", "test/truncated", '{"index": 1, "unterminated', "2024-01-01T00:00:00+00:00"),
        )
    append_session_event(home, "torn", "test/third", {"index": 2})

    events = read_session_events(home, "torn")
    assert [event["payload"]["index"] for event in events] == [0, 2]
    tail = read_session_event_tail(home, "torn")
    assert len(tail["truncated_seqs"]) == 1

    page = read_session_event_page(home, "torn", after_seq=0, limit=1)
    assert [event["payload"]["index"] for event in page["events"]] == [0]
    assert page["has_more"] is True
    rest = read_session_event_page(home, "torn", after_seq=page["next_cursor"], limit=10)
    assert [event["payload"]["index"] for event in rest["events"]] == [2]
    assert rest["has_more"] is False


# --------------------------------------------------------------------------- #
# Reader-side repair of the model-history projection
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_truncated_message_content_reads_as_raw_instead_of_raising(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "torn-message", "user", "durable question")
    with SessionDB(db_path=home / "state.db") as db:
        # The reserved structured-content marker with an unterminated JSON body is
        # the shape a torn write leaves behind. Concrete truncation is repaired by
        # existing decoding (raw string), and the projection must stay usable.
        db._write_sql(
            "UPDATE messages SET content = ? WHERE session_id = ? AND role = 'user'",
            ("\x00json:{\"type\": \"text\", \"text\": \"truncated", "torn-message"),
        )
    history = read_session_model_messages(home, "torn-message")
    assert [message["role"] for message in history] == ["user"]
    assert isinstance(history[0]["content"], str)
    assert "truncated" in history[0]["content"]
    assert reconcile_session_transcript(home, "torn-message")["status"] == "consistent"


@pytest.mark.unit
def test_model_history_synthesizes_missing_tool_results_for_open_calls(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "open-call", "user", "run both tools")
    append_session_message(home, "open-call", "assistant", "", {
        "tool_calls": [
            {"id": "call-a", "type": "function", "function": {"name": "first", "arguments": "{}"}},
            {"id": "call-b", "type": "function", "function": {"name": "second", "arguments": "{}"}},
        ],
        "_atlas_session_snapshot": {"state": {"open_tool_call_ids": ["call-b"]}},
    })
    append_session_message(home, "open-call", "tool", "first result", {
        "tool_call_id": "call-a", "tool_name": "first",
    })
    with SessionDB(db_path=home / "state.db") as db:
        before_rows = db.get_messages("open-call", include_inactive=True)
        before_hits = db.search_messages("Do not retry blindly", limit=10)

    first = read_session_model_messages(home, "open-call")
    second = read_session_model_messages(home, "open-call")
    assert first == second  # idempotent projection
    assert [message["role"] for message in first] == ["user", "assistant", "tool", "tool"]
    synthetic = first[-1]
    assert synthetic["tool_call_id"] == "call-b"
    assert synthetic["tool_name"] == "second"
    assert synthetic["message_uid"] == SYNTHETIC_MESSAGE_UID_PREFIX + "call-b"
    assert synthetic["display_metadata"]["synthetic"] is True
    # The compaction snapshot proves the call had started -> unknown-outcome wording.
    assert "outcome is unknown" in synthetic["content"]

    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_messages("open-call", include_inactive=True) == before_rows
        assert db.search_messages("Do not retry blindly", limit=10) == before_hits
    # A later real result replaces the synthetic row on the next read.
    append_session_message(home, "open-call", "tool", "second result", {
        "tool_call_id": "call-b", "tool_name": "second",
    })
    repaired = read_session_model_messages(home, "open-call")
    assert [message["role"] for message in repaired] == ["user", "assistant", "tool", "tool"]
    assert [message["content"] for message in repaired if message["role"] == "tool"] == [
        "first result", "second result",
    ]
    assert all(
        not str(message.get("message_uid") or "").startswith(SYNTHETIC_MESSAGE_UID_PREFIX)
        for message in repaired
    )

    # Rewind's redo snapshot is the raw transcript: the read-side repair never
    # became a durable row and therefore cannot reappear in a rewind.
    snapshot = rewind_user_turn(home, "open-call", 0)
    assert snapshot is not None
    assert all(
        not str(item.get("message_uid") or "").startswith(SYNTHETIC_MESSAGE_UID_PREFIX)
        for item in (snapshot.get("messages") or [])
    )


@pytest.mark.unit
def test_reader_repair_stays_out_of_the_way_of_a_live_in_process_run(tmp_path: Path) -> None:
    from atlas.engine.session_sync import mark_session_turn_active

    home = tmp_path / "engine"
    append_session_message(home, "live", "user", "run a tool")
    append_session_message(home, "live", "assistant", "", {
        "tool_calls": [{"id": "call-live", "type": "function",
                        "function": {"name": "slow", "arguments": "{}"}}],
    })
    append_session_event(home, "live", "turn/start", {"turn_id": "run-live"})
    mark_session_turn_active("live", "run-live", True)
    try:
        # The owning run's kernel recovery must see the raw unpaired call so it
        # can append its durable receipt; the reader must not mask it.
        projection = read_session_model_messages(home, "live")
        assert [message["role"] for message in projection] == ["user", "assistant"]
    finally:
        mark_session_turn_active("live", "run-live", False)

    # Once the owning run is gone, the same transcript is repaired on read.
    projection = read_session_model_messages(home, "live")
    assert [message["role"] for message in projection] == ["user", "assistant", "tool"]
    assert projection[-1]["tool_call_id"] == "call-live"


# --------------------------------------------------------------------------- #
# Fail-closed checkpoints and same-source reconciliation
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_checkpoint_create_restore_and_missing_are_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "cp", "user", "hello")
    append_session_message(home, "cp", "assistant", "hi")

    assert reconcile_session_transcript(home, "cp")["status"] == "consistent"
    checkpoint = create_session_checkpoint(home, "cp", label="pre-dispatch")
    assert checkpoint["projection"]["status"] == "consistent"
    assert checkpoint["message_rows"] == 2
    assert restore_session_checkpoint(home, "cp")["checkpoint_id"] == checkpoint["checkpoint_id"]

    with pytest.raises(SessionCheckpointError) as missing:
        restore_session_checkpoint(home, "cp", checkpoint_id="no-such-checkpoint")
    assert missing.value.code == SessionCheckpointError.NOT_FOUND

    with SessionDB(db_path=home / "state.db") as db:
        corrupted = {
            "schema_version": 1, "checkpoint_id": "forged", "label": "",
            "created_at": "2024-01-01T00:00:00+00:00", "event_watermark": 0,
            "message_rows": 2, "message_tail_uid": None, "projection": {},
            "digest": "0" * 64,
        }
        db._write_sql(
            "INSERT INTO session_events(session_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("cp", EVENT_CHECKPOINT_CREATED, json.dumps(corrupted),
             "2024-01-01T00:00:00+00:00"),
        )
    with pytest.raises(SessionCheckpointError) as forged:
        restore_session_checkpoint(home, "cp", checkpoint_id=checkpoint["checkpoint_id"])
    assert forged.value.code == SessionCheckpointError.RESTORE_FAILED


@pytest.mark.unit
def test_checkpoint_rejects_projection_divergence_and_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "diverge", "user", "durable")
    with SessionDB(db_path=home / "state.db") as db:
        # A message row with no ``message/append`` event is exactly the lost
        # double write reconciliation exists to catch.
        db._write_sql(
            "INSERT INTO messages(session_id, role, content, timestamp, active, display_order) "
            "VALUES (?, 'assistant', 'lost write', ?, 1, 99)",
            ("diverge", 1.0),
        )
    reconciliation = reconcile_session_transcript(home, "diverge")
    assert reconciliation["status"] == "inconsistent"
    assert reconciliation["missing_event_message_ids"]

    with pytest.raises(SessionCheckpointError) as rejected:
        create_session_checkpoint(home, "diverge")
    assert rejected.value.code == SessionCheckpointError.RECONCILE_FAILED
    assert _checkpoint_event_count(home, "diverge") == 0


@pytest.mark.unit
def test_checkpoint_write_failure_rolls_back_and_reports_create_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "rollback", "user", "durable")

    def explode(self, cursor, session_id, event_type, payload):
        raise sqlite3.OperationalError("simulated disk failure")

    monkeypatch.setattr(SessionDB, "append_session_event_with_cursor", explode)
    with pytest.raises(SessionCheckpointError) as failed:
        create_session_checkpoint(home, "rollback")
    assert failed.value.code == SessionCheckpointError.CREATE_FAILED
    assert isinstance(failed.value.cause, sqlite3.OperationalError)
    assert _checkpoint_event_count(home, "rollback") == 0


@pytest.mark.unit
def test_reconcile_detects_duplicate_and_orphan_message_events(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    append_session_message(home, "dupes", "user", "one")
    with SessionDB(db_path=home / "state.db") as db:
        row = db._read_one(
            "SELECT payload_json FROM session_events WHERE session_id = ? AND event_type = ?",
            ("dupes", "message/append"),
        )
        payload = json.loads(row[0])
        db._write_sql(
            "INSERT INTO session_events(session_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("dupes", "message/append", json.dumps(payload), "2024-01-01T00:00:00+00:00"),
        )
        orphan = {**payload, "message_id": 987654}
        db._write_sql(
            "INSERT INTO session_events(session_id, event_type, payload_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("dupes", "message/append", json.dumps(orphan), "2024-01-01T00:00:00+00:00"),
        )
    reconciliation = reconcile_session_transcript(home, "dupes")
    assert reconciliation["status"] == "inconsistent"
    assert reconciliation["duplicate_event_message_ids"]
    assert reconciliation["orphan_event_message_ids"] == [987654]
    with pytest.raises(SessionCheckpointError):
        create_session_checkpoint(home, "dupes")


# --------------------------------------------------------------------------- #
# Fork open-turn guard (fail-closed or explicit repair policy)
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_fork_refuses_an_open_turn_with_a_code_and_no_partial_branch(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("source-open", "api_server")
        _append(db, "source-open", "user", "run it")
        _append(db, "source-open", "assistant", "", tool_calls=[{
            "id": "call-open", "type": "function",
            "function": {"name": "write_file", "arguments": "{}"},
        }])

    with pytest.raises(SessionForkOpenTurnError) as refused:
        fork_session_through_turn(home, "source-open", "fork-open", 1)
    assert refused.value.code == "SESSION_FORK_OPEN_TURN"
    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_session("fork-open") is None
        assert len(db.get_messages("source-open", include_inactive=True)) == 2


@pytest.mark.unit
def test_fork_repair_policy_closes_only_the_clone_tail(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("source-repair", "api_server")
        _append(db, "source-repair", "user", "run it")
        _append(db, "source-repair", "assistant", "", tool_calls=[{
            "id": "call-repair", "type": "function",
            "function": {"name": "write_file", "arguments": "{}"},
        }])

    fork_session_through_turn(
        home, "source-repair", "fork-repair", 1, repair_open_turn=True,
    )
    with SessionDB(db_path=home / "state.db") as db:
        source = db.get_messages("source-repair", include_inactive=True)
        clone = db.get_messages("fork-repair", include_inactive=True)
        seed = db.list_session_events("fork-repair")[0]
    assert [item["role"] for item in source] == ["user", "assistant"]
    assert [item["role"] for item in clone] == ["user", "assistant", "tool"]
    assert clone[-1]["tool_call_id"] == "call-repair"
    assert "may have executed it after the fork point" in clone[-1]["content"]
    assert seed["event_type"] == "session/end-seed"
    assert seed["payload"]["repaired_open_turn"] is True
    assert seed["payload"]["synthetic_tool_results"] == ["call-repair"]

    # The repaired branch is immediately resumable: a new turn appends cleanly
    # and its own model history needs no further synthesis.
    append_session_message(home, "fork-repair", "user", "continue the branch")
    append_session_message(home, "fork-repair", "assistant", "continued")
    projection = read_session_model_messages(home, "fork-repair")
    assert [message["role"] for message in projection] == [
        "user", "assistant", "tool", "user", "assistant",
    ]
    # Exactly one (durable, clone-owned) closure result: a second reader-side
    # synthesis would add another tool row before the new user turn.
    assert [message["tool_call_id"] for message in projection if message["role"] == "tool"] == [
        "call-repair",
    ]


# --------------------------------------------------------------------------- #
# Real isolated SQLite smoke: old store -> crash tail -> reopen -> continue
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_isolated_sqlite_smoke_reopen_repair_continue_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "engine"
    # A store written by an older build: transcript rows exist, no turn events
    # for the interrupted tail, and the assistant's tool call never got a result.
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("smoke", "api_server")
        _append(db, "smoke", "user", "旧库问题")
        _append(db, "smoke", "assistant", "", tool_calls=[{
            "id": "smoke-call", "type": "function",
            "function": {"name": "snapshot", "arguments": "{}"},
        }])
        raw_rows = db.get_messages("smoke", include_inactive=True)

    # Reopen in a fresh SessionDB instance (a real restart, not the same handle).
    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_messages("smoke", include_inactive=True) == raw_rows
    repaired = read_session_model_messages(home, "smoke")
    assert [message["role"] for message in repaired] == ["user", "assistant", "tool"]
    assert repaired[-1]["tool_call_id"] == "smoke-call"
    assert repaired[-1]["message_uid"] == SYNTHETIC_MESSAGE_UID_PREFIX + "smoke-call"

    # The repaired session continues normally and checkpoints without the
    # synthetic row ever entering the durable transcript.
    append_session_message(home, "smoke", "tool", "real smoke result", {
        "tool_call_id": "smoke-call", "tool_name": "snapshot",
    })
    append_session_message(home, "smoke", "user", "恢复后的新问题")
    append_session_message(home, "smoke", "assistant", "恢复后的回答")
    checkpoint = create_session_checkpoint(home, "smoke", label="smoke")
    assert checkpoint["projection"]["status"] == "consistent"
    payload = capture_session(home, "smoke")
    assert not [
        item for item in payload["messages"]
        if str(item.get("message_uid") or "").startswith(SYNTHETIC_MESSAGE_UID_PREFIX)
    ]

    # A checkpoint write failure is fail-closed and leaves no marker behind.
    before = _checkpoint_event_count(home, "smoke")

    def explode(self, cursor, session_id, event_type, payload):
        raise sqlite3.OperationalError("simulated crash before checkpoint commit")

    monkeypatch.setattr(SessionDB, "append_session_event_with_cursor", explode)
    with pytest.raises(SessionCheckpointError) as failed:
        create_session_checkpoint(home, "smoke")
    assert failed.value.code == SessionCheckpointError.CREATE_FAILED
    assert _checkpoint_event_count(home, "smoke") == before
    monkeypatch.undo()

    # Restore of the durable checkpoint still works after the failed attempt.
    assert restore_session_checkpoint(
        home, "smoke", checkpoint_id=checkpoint["checkpoint_id"],
    )["checkpoint_id"] == checkpoint["checkpoint_id"]

    # The open-turn guard still refuses a half branch from the original tail.
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("smoke-open", "api_server")
        _append(db, "smoke-open", "user", "开一个分支")
        _append(db, "smoke-open", "assistant", "", tool_calls=[{
            "id": "branch-call", "type": "function",
            "function": {"name": "edit", "arguments": "{}"},
        }])
    with pytest.raises(SessionForkOpenTurnError):
        fork_session_through_turn(home, "smoke-open", "smoke-fork", 1)
    with SessionDB(db_path=home / "state.db") as db:
        assert db.get_session("smoke-fork") is None

    # Export/import keeps the repaired transcript replayable (import marker
    # makes the projection seeded instead of flagging a lost double write).
    restore_session(home, payload)
    assert reconcile_session_transcript(home, "smoke")["status"] == "consistent"
