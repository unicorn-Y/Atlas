from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.session_projection import (
    SessionCursorError,
    decode_cursor,
    encode_cursor,
    snapshot_corpus_generation,
)


def test_sessiondb_corpus_generation_replays_across_reopen_and_rejects_stale_cursor(tmp_path: Path):
    database = tmp_path / "fixture-project" / "state.db"
    request = {"query": "fixture", "role": ["user"], "limit": 10}

    with SessionDB(database) as db:
        db.ensure_session("fixture-session", "test")
        db.append_message("fixture-session", "user", content="fixture first message")
        schema_version_before = int(db._conn.execute("PRAGMA schema_version").fetchone()[0])
        bootstrap = snapshot_corpus_generation(db)
        schema_version_after = int(db._conn.execute("PRAGMA schema_version").fetchone()[0])
        assert bootstrap.stable is False
        assert bootstrap.generation is None
        assert "FTS storage generation is not initialized" in (bootstrap.reason or "")
        assert schema_version_after == schema_version_before

    with SessionDB(database) as db:
        first = snapshot_corpus_generation(db)
        assert first.stable is True
        assert first.generation
        assert first.message_count == 1
        assert first.session_count == 1
        token = encode_cursor(
            instance="fixture-search", scope="messages", request=request,
            generation=first.generation, offset=10,
        )
        assert decode_cursor(
            token, instance="fixture-search", scope="messages", request=request,
            generation=first.generation,
        ) == 10

    with SessionDB(database) as reopened:
        replayed = snapshot_corpus_generation(reopened)
        assert replayed.stable is True
        assert replayed.generation == first.generation
        assert decode_cursor(
            token, instance="fixture-search", scope="messages", request=request,
            generation=replayed.generation or "",
        ) == 10

        reopened.append_message("fixture-session", "assistant", content="fixture second message")
        changed = snapshot_corpus_generation(reopened)
        assert changed.generation != replayed.generation
        with pytest.raises(SessionCursorError) as stale:
            decode_cursor(
                token, instance="fixture-search", scope="messages", request=request,
                generation=changed.generation or "",
            )
        assert stale.value.code == "SESSION_QUERY_STALE_CURSOR"


def test_sessiondb_corpus_generation_fails_closed_during_fts_rebuild(tmp_path: Path):
    database = tmp_path / "pending" / "state.db"
    with SessionDB(database) as db:
        db.ensure_session("pending-session", "test")
        db.append_message("pending-session", "user", content="pending rebuild marker")

    with SessionDB(database) as db:
        db.set_meta("fts_rebuild_high_water", "100")
        db.set_meta("fts_rebuild_progress", "25")

        snapshot = snapshot_corpus_generation(db)

        assert snapshot.stable is False
        assert snapshot.generation is None
        assert "FTS rebuild is pending" in (snapshot.reason or "")


def test_corpus_adapter_requires_an_open_sessiondb_without_writing_schema(tmp_path: Path):
    path = tmp_path / "closed" / "state.db"
    db = SessionDB(path)
    db.ensure_session("closed-session", "test")
    db.close()

    with pytest.raises(RuntimeError, match="must be open"):
        snapshot_corpus_generation(db)

    # The closed handle remains closed and the adapter does not reopen/write it.
    probe = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        assert probe.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        probe.close()
