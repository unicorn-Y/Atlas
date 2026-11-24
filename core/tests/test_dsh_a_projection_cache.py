"""DSH parity: the session projection cache is durable and invalidates correctly.

DSH ``session-projection-cache`` persists per-session checkpoint records and
falls back to them after a restart. Atlas keeps the same shape in
``session_projcache``: a revision-gated, identity-checked entry per projection
key, with DB triggers bumping the revision and clearing the row whenever the
transcript changes. These tests pin the persistence, the invalidation and the
safe-drop paths (no stale value may ever be served as current history).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine.session_sync import (
    _open_db,
    append_session_message,
    read_session_model_messages,
)

pytestmark = pytest.mark.unit

SENTINEL = [{"role": "assistant", "content": "cached-sentinel", "id": "sentinel-row"}]


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "engine"
    append_session_message(home, "conv-1", "user", "hello")
    append_session_message(home, "conv-1", "assistant", "world")
    return home


def _write_sentinel(home: Path) -> None:
    with _open_db(home) as db:
        revision = db.projection_revision("conv-1")
        assert db.write_projection_cache("conv-1", "model_history", 1, revision, SENTINEL)


def test_cached_value_survives_a_reopen_and_is_served(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _write_sentinel(home)

    # A fresh SessionDB instance is a fresh process's view of the same store.
    reopened = read_session_model_messages(home, "conv-1")
    assert reopened == SENTINEL


def test_appending_a_message_invalidates_the_row_through_the_trigger(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _write_sentinel(home)
    with _open_db(home) as db:
        before = db.projection_revision("conv-1")
        assert db.read_projection_cache("conv-1", "model_history", 1) == SENTINEL

    append_session_message(home, "conv-1", "user", "a new turn")

    with _open_db(home) as db:
        assert db.projection_revision("conv-1") > before
        assert db.read_projection_cache("conv-1", "model_history", 1) is None
    # The projection recomputes from the transcript and now includes the turn.
    history = read_session_model_messages(home, "conv-1")
    assert any(row.get("content") == "a new turn" for row in history)
    assert SENTINEL not in [history]


def test_a_moved_workspace_identity_drops_the_cached_fold(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _write_sentinel(home)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with _open_db(home) as db:
        db.update_session_cwd("conv-1", str(workspace))
        # The row is still revision-current but describes the old cwd identity,
        # so it must be treated as unrelated rather than served.
        assert db.read_projection_cache("conv-1", "model_history", 1) is None

    history = read_session_model_messages(home, "conv-1")
    assert history != SENTINEL


def test_a_corrupt_row_is_dropped_not_served(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _write_sentinel(home)
    with _open_db(home) as db:
        revision = db.projection_revision("conv-1")
        db._write_sql(
            "UPDATE session_projcache SET val = ? WHERE session_id = ? AND key = ?",
            ("{not-json", "conv-1", "model_history"),
        )
        assert db.read_projection_cache("conv-1", "model_history", 1) is None
        # The damaged row is gone after the read that rejected it.
        assert db.repair_projection_cache()["scanned"] == 0
        # A row damaged out-of-band is repaired entry-granularly.
        db._write_sql(
            "INSERT INTO session_projcache(session_id, key, ver, seq, val) VALUES (?, ?, 1, ?, ?)",
            ("conv-1", "model_history", revision, "{still-not-json"),
        )
        stats = db.repair_projection_cache()
        assert stats["repaired"] == 1, stats
        assert db.write_projection_cache("conv-1", "model_history", 1, revision, SENTINEL)
        assert db.read_projection_cache("conv-1", "model_history", 1) == SENTINEL