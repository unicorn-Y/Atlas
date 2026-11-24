"""Wave 5 F07 parity: SQLite persistence, search, turn paging, projections, attachments.

These tests exercise the real SQLite store and real files. Nothing here mocks
the storage layer: the crash test kills a real child process, the concurrency
test uses real reader connections in threads, and the search tests run the
real FTS5/LIKE routes.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL before the
# stdlib ``sqlite3`` module binds the interpreter's older copy; a bare
# ``import sqlite3`` here (collection order) used to pin the vulnerable 3.49
# engine and made the WAL test fail when this file ran first.
import atlas  # noqa: F401  (side effect: SQLite runtime selection)
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_CORE_ROOT = Path(__file__).resolve().parents[1]


def _seed_tool_turns(db, session_id: str = "turns", turns: int = 6) -> list[int]:
    """One user turn -> assistant tool call -> tool result -> assistant answer."""
    db.ensure_session(session_id, "api_server")
    ids: list[int] = []
    for index in range(1, turns + 1):
        ids.append(db.append_message(session_id, "user", content=f"question {index}"))
        ids.append(db.append_message(
            session_id, "assistant", content="",
            tool_calls=[{"id": f"call{index}", "type": "function",
                         "function": {"name": "local_file", "arguments": "{}"}}],
        ))
        ids.append(db.append_message(
            session_id, "tool", content=f"result {index}",
            tool_call_id=f"call{index}", tool_name="local_file",
        ))
        ids.append(db.append_message(session_id, "assistant", content=f"answer {index}"))
    return ids


# ---------------------------------------------------------------------------
# SQLite: WAL, concurrent readers/writer, crash recovery
# ---------------------------------------------------------------------------


def test_wal_mode_and_concurrent_readers_and_writer(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    db_path = tmp_path / "state.db"
    writer = SessionDB(db_path=db_path)
    try:
        mode = str(writer._conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal", f"state.db opened in {mode!r}, expected WAL"
        writer.ensure_session("live", "api_server")

        stop = threading.Event()
        failures: list[BaseException] = []

        def reader() -> None:
            db = SessionDB(db_path=db_path, read_only=True)
            try:
                while not stop.is_set():
                    db.search_messages("tick", limit=5)
                    db.get_messages("live", latest=True, limit=5)
                    db.get_session("live")
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                failures.append(exc)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(reader) for _ in range(3)]
            for index in range(40):
                writer.append_message("live", "user", content=f"tick {index}")
            stop.set()
            for future in futures:
                future.result(timeout=60)
        assert not failures, failures
    finally:
        writer.close()

    with SessionDB(db_path=db_path) as verifier:
        assert len(verifier.get_messages("live")) == 40
        assert verifier._read_one("PRAGMA integrity_check")[0] == "ok"


_CRASH_CHILD = r"""
import os
import sys
from pathlib import Path

sys.path.insert(0, {core!r})
from atlas.engine.state.atlas_state import SessionDB

db = SessionDB(db_path=Path(sys.argv[1]))
db.ensure_session("crash", "api_server")
db.append_message("crash", "user", content="committed-before-crash")
conn = db._conn
conn.execute("BEGIN IMMEDIATE")
conn.execute(
    "INSERT INTO messages(session_id, role, content, timestamp, active, compacted, "
    "_compressed_summary, observed) VALUES(?, ?, ?, ?, 1, 0, 0, 0)",
    ("crash", "user", "uncommitted-must-vanish", 0.0),
)
os._exit(9)
"""


def test_crash_recovery_keeps_committed_messages_and_drops_uncommitted(tmp_path: Path) -> None:
    """A real SIGKILL-equivalent exit mid-transaction: WAL replay keeps the commit,
    rolls back the in-flight insert, and the store remains writable."""
    from atlas.engine.state.atlas_state import SessionDB

    db_path = tmp_path / "state.db"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_CORE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    child = _CRASH_CHILD.format(core=str(_CORE_ROOT))
    result = subprocess.run(
        [sys.executable, "-c", child, str(db_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, env=env,
    )
    assert result.returncode == 9, result.stderr

    with SessionDB(db_path=db_path) as db:
        messages = db.get_messages("crash", include_inactive=True)
        assert [message["content"] for message in messages] == ["committed-before-crash"]
        assert db._read_one("PRAGMA integrity_check")[0] == "ok"
        db.append_message("crash", "assistant", content="recovered-and-writable")
        assert len(db.get_messages("crash")) == 2


# ---------------------------------------------------------------------------
# Projection cache: versioned envelope, checksum, entry-granular rebuild
# ---------------------------------------------------------------------------


def test_projection_cache_checksum_detects_corruption_and_rebuilds(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        db.ensure_session("s", "api_server")
        db.append_message("s", "user", content="hello")
        revision = db.projection_revision("s")
        value = [{"role": "user", "content": "hello"}]
        assert db.write_projection_cache("s", "model_history", 1, revision, value)
        assert db.read_projection_cache("s", "model_history", 1) == value

        raw = db._read_one(
            "SELECT val FROM session_projcache WHERE session_id = ? AND key = ?",
            ("s", "model_history"),
        )[0]
        envelope = json.loads(raw)
        assert envelope["__atlas_projection_cache__"] == 2
        assert len(envelope["sha256"]) == 64

        # A second, healthy key must survive the damaged sibling's removal.
        other = {"kept": True}
        assert db.write_projection_cache("s", "other", 1, revision, other)
        db._write_sql(
            "UPDATE session_projcache SET val = ? WHERE session_id = ? AND key = ?",
            ('{"__atlas_projection_cache__": 1, "sha256": "deadbeef", "value": [1]}', "s", "model_history"),
        )
        assert db.read_projection_cache("s", "model_history", 1) is None
        assert db.read_projection_cache("s", "other", 1) == other

        # Recompute + write-back is the real repair path (same revision still stable).
        assert db.write_projection_cache("s", "model_history", 1, revision, value)
        assert db.read_projection_cache("s", "model_history", 1) == value

        # Legacy plain-JSON rows stay readable and are counted, not dropped.
        db._write_sql(
            "UPDATE session_projcache SET val = ? WHERE session_id = ? AND key = ?",
            (json.dumps({"legacy": True}), "s", "other"),
        )
        assert db.read_projection_cache("s", "other", 1) == {"legacy": True}
        assert db.repair_projection_cache("s") == {"scanned": 2, "repaired": 0, "legacy": 1, "valid": 1}


def test_projection_cache_rejects_a_recreated_session_lifecycle(tmp_path: Path) -> None:
    """Dropping/recreating a session id must not let the old cache row seed the new log."""
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        db.ensure_session("s", "api_server")
        db.append_message("s", "user", content="old life")
        revision = db.projection_revision("s")
        assert db.write_projection_cache("s", "model_history", 1, revision, [{"content": "old life"}])
        assert db.read_projection_cache("s", "model_history", 1) == [{"content": "old life"}]

        db._write_sql("UPDATE sessions SET started_at = started_at + 5000 WHERE id = ?", ("s",))
        assert db.read_projection_cache("s", "model_history", 1) is None


def test_model_history_projection_rebuilds_after_power_loss_corruption(tmp_path: Path) -> None:
    from atlas.engine.session_sync import append_session_message, read_session_model_messages
    from atlas.engine.state.atlas_state import SessionDB

    append_session_message(tmp_path, "conv", "user", "durable question")
    first = read_session_model_messages(tmp_path, "conv")
    assert first[0]["content"] == "durable question"

    with SessionDB(db_path=tmp_path / "state.db") as db:
        assert db.read_projection_cache("conv", "model_history", 1) is not None
        # Simulate the half-written row a crash can leave behind.
        db._write_sql(
            "UPDATE session_projcache SET val = ? WHERE session_id = ?",
            ('{"__atlas_projection_cache__": 1, "sha256": "00", "value": ["truncated', "conv"),
        )

    rebuilt = read_session_model_messages(tmp_path, "conv")
    assert rebuilt[0]["content"] == "durable question"
    with SessionDB(db_path=tmp_path / "state.db") as db:
        row = db._read_one("SELECT val FROM session_projcache WHERE session_id = ?", ("conv",))
        envelope = json.loads(row[0])
        assert envelope["__atlas_projection_cache__"] == 2
        assert len(envelope["sha256"]) == 64
        assert db.repair_projection_cache("conv")["repaired"] == 0


def test_projection_snapshot_carries_version_and_content_checksum() -> None:
    from atlas.session_projections import SessionProjections, _content_checksum

    class Store:
        last = {"id": 7, "role": "assistant", "content": "ready"}

        def get_session(self, session_id: str) -> dict[str, object]:
            return {"id": session_id, "title": "Demo", "message_count": 1}

        def get_messages(self, session_id: str, **kwargs) -> list[dict[str, object]]:
            return [self.last]

    registry = SessionProjections()
    store = Store()
    snapshot = registry.get_snapshot("session.summary", "s1", store)
    assert snapshot["cacheVersion"] == 1
    assert snapshot["contentChecksum"] == _content_checksum(snapshot["data"])

    store.last = {"id": 8, "role": "assistant", "content": "done"}
    registry.invalidate_on("run.completed")
    updated = registry.get_snapshot("session.summary", "s1", store)
    assert updated["stateVersion"] == snapshot["stateVersion"] + 1
    assert updated["contentChecksum"] != snapshot["contentChecksum"]
    assert updated["contentChecksum"] == _content_checksum(updated["data"])


# ---------------------------------------------------------------------------
# Turn-aligned cold history paging
# ---------------------------------------------------------------------------


def test_turn_paging_partitions_all_messages_without_cutting_tool_pairs(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        expected_ids = _seed_tool_turns(db, turns=6)
        pages = []
        cursor = None
        for _ in range(10):
            page = db.get_message_turn_page("turns", limit_turns=2, before_id=cursor)
            pages.append(page)
            cursor = page["next_before_id"]
            if not page["has_more"]:
                break
        assert len(pages) == 3
        assert [len(page["messages"]) for page in pages] == [8, 8, 8]
        assert [page["turn_count"] for page in pages] == [2, 2, 2]

        seen: list[int] = []
        for page in pages:
            messages = page["messages"]
            assert page["starts_at_turn_boundary"] is True
            assert messages[0]["role"] == "user"
            assert [message["id"] for message in messages] == sorted(message["id"] for message in messages)
            # Every assistant tool call in the page keeps its tool result in the same page.
            call_ids = {
                call["id"]
                for message in messages if message.get("tool_calls")
                for call in message["tool_calls"]
            }
            result_ids = {
                message["tool_call_id"] for message in messages
                if message["role"] == "tool" and message.get("tool_call_id")
            }
            assert call_ids <= result_ids, (call_ids, result_ids)
            seen.extend(message["id"] for message in messages)
        assert sorted(seen) == expected_ids
        assert len(set(seen)) == len(seen)

        # Cursor is a real row from the older side and paging past it raises, not restarts.
        with pytest.raises(ValueError):
            db.get_message_turn_page("turns", limit_turns=2, before_id="not-a-message")


def test_turn_paging_from_a_mid_turn_cursor_starts_at_the_turn_boundary(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        ids = _seed_tool_turns(db, turns=3)
        tool_row_id = ids[10]  # second tool result, mid-turn
        page = db.get_message_turn_page("turns", limit_turns=1, before_id=str(tool_row_id))
        assert page["messages"][0]["role"] == "user"
        assert page["messages"][0]["id"] == ids[8]
        # The page ends at the caller's cursor row (inclusive) so the row is not
        # lost, and the assistant tool call still keeps its tool result.
        assert [message["id"] for message in page["messages"]] == ids[8:11]
        assert page["messages"][-1]["id"] == tool_row_id
        assert page["messages"][1]["tool_calls"][0]["id"] == "call3"
        assert page["messages"][2]["tool_call_id"] == "call3"
        assert page["starts_at_turn_boundary"] is True


def test_turn_page_adapter_reads_through_the_atlas_home(tmp_path: Path) -> None:
    from atlas.agent.session_queries import read_turn_page
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        _seed_tool_turns(db, turns=2)
    page = read_turn_page(tmp_path, "turns", limit_turns=1)
    assert page["turn_count"] == 1
    assert page["messages"][0]["role"] == "user"
    assert page["has_more"] is True


# ---------------------------------------------------------------------------
# FTS5 mixed-language search, LIKE fallback, filters, grouped sessions
# ---------------------------------------------------------------------------


def _seed_search_corpus(db) -> None:
    db.ensure_session("ws-a", "api_server", cwd=str(Path("D:/work/atlas")))
    db.ensure_session("ws-b", "api_server", cwd=str(Path("D:/work/other")))
    db.append_message("ws-a", "user", content="The deployment failed in 广西桂林 with needle")
    db.append_message("ws-b", "user", content="ARIA 桂林 needle 部署成功，山水甲天下")
    db.append_message("ws-a", "assistant", content="concatenate")


def test_fts5_mixed_cjk_search_and_filters(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        _seed_search_corpus(db)
        # Chinese query: bigram/trigram/LIKE route must find both scripts.
        assert {row["session_id"] for row in db.search_messages("桂林")} == {"ws-a", "ws-b"}
        assert {row["session_id"] for row in db.search_messages("部署成功")} == {"ws-b"}

        # Workspace path (subtree, separator aware).
        assert [row["session_id"] for row in db.search_messages(
            "needle", cwd_prefix=str(Path("D:/work/atlas")))] == ["ws-a"]
        assert {row["session_id"] for row in db.search_messages(
            "needle", cwd_prefix=str(Path("D:/work")))} == {"ws-a", "ws-b"}
        # LIKE wildcards stay literal and SQL is parameterized (no widening, no injection).
        assert db.search_messages("needle", cwd_prefix="%") == []
        assert db.search_messages("needle", cwd_prefix="D:/work/atlas' OR 1=1 --") == []

        # Explicit session id set.
        assert [row["session_id"] for row in db.search_messages("needle", session_ids=["ws-b"])] == ["ws-b"]

        # Time range on sessions.started_at.
        db._write_sql("UPDATE sessions SET started_at = ? WHERE id = ?", (1000.0, "ws-a"))
        db._write_sql("UPDATE sessions SET started_at = ? WHERE id = ?", (2000.0, "ws-b"))
        assert [row["session_id"] for row in db.search_messages("needle", after_ts=1500)] == ["ws-b"]
        assert [row["session_id"] for row in db.search_messages("needle", before_ts=1500)] == ["ws-a"]

        # Session status flags.
        db._write_sql("UPDATE sessions SET archived = 1 WHERE id = ?", ("ws-b",))
        assert [row["session_id"] for row in db.search_messages(
            "needle", session_status="archived")] == ["ws-b"]
        assert [row["session_id"] for row in db.search_messages(
            "needle", session_status="unarchived")] == ["ws-a"]
        assert [row["session_id"] for row in db.search_messages(
            "needle", session_status=["live", "unarchived"])] == ["ws-a"]
        with pytest.raises(ValueError):
            db.search_messages("needle", session_status="not-a-status")

        # Grouped session view: one row per session with its hit count.
        grouped = db.search_sessions_by_text("needle")
        assert {group["session_id"] for group in grouped} == {"ws-a", "ws-b"}
        assert all(group["match_count"] == 1 for group in grouped)
        assert all(group["best_match"]["snippet"] for group in grouped)


def test_fts5_zero_hit_degrades_to_like_and_fts_less_runtime_still_searches(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        db.ensure_session("s", "api_server")
        db.append_message("s", "assistant", content="concatenate")

        # The token index cannot see a 2-character substring inside one token...
        assert db._read_all(
            'SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?', ('"at"',)) == []
        # ... but the canonical LIKE fallback can.
        assert [row["id"] for row in db.search_messages("at")] == [1]

        # A runtime with FTS unavailable answers from canonical rows instead of silence.
        db._fts_enabled = False
        assert [row["id"] for row in db.search_messages("concatenate")] == [1]

        # Opting out of the fallback restores strict FTS-only behaviour.
        db._fts_enabled = True
        assert db.search_messages("at", like_fallback=False) == []
        assert [row["id"] for row in db.search_messages("at", like_fallback=True)] == [1]


def test_session_search_tool_path_uses_the_like_fallback(tmp_path: Path) -> None:
    """``session_sync.search_session_messages`` is the model-facing ``session_search``
    tool body; the zero-hit fallback must be visible through it, not only on the DB."""
    from atlas.engine.session_sync import search_session_messages
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=tmp_path / "state.db") as db:
        db.ensure_session("s", "api_server")
        db.append_message("s", "assistant", content="concatenate")
    results = search_session_messages(tmp_path, "at", limit=5)
    assert results
    assert results[0]["conversation_id"] == "s"
    assert "concatenate" in results[0]["snippet"]


# ---------------------------------------------------------------------------
# Attachments: content-addressed write, integrity fail-closed, archive boundary
# ---------------------------------------------------------------------------


def _png_bytes() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"wave5-attachment"


def test_attachment_content_addressed_roundtrip_and_integrity(tmp_path: Path) -> None:
    from atlas.engine.session_sync import (
        SessionAttachmentIntegrityError,
        persist_session_attachments,
        resolve_session_attachments,
    )

    payload = _png_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    url = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    stored = persist_session_attachments(
        tmp_path, "conv", [{"type": "image_url", "image_url": {"url": url}}])
    ref = stored[0]["image_url"]["url"]
    assert ref == f"atlas-attachment://{digest}"
    assert (tmp_path / "attachments" / digest[:2] / digest).read_bytes() == payload

    message = {"content": [{"type": "image_url", "image_url": {"url": ref}}]}
    resolved = resolve_session_attachments(tmp_path, "conv", [message])
    data_url = resolved[0]["content"][0]["image_url"]["url"]
    assert base64.b64decode(data_url.split(",", 1)[1]) == payload

    # Corrupted bytes fail closed instead of being served.
    path = tmp_path / "attachments" / digest[:2] / digest
    path.write_bytes(b"tampered")
    with pytest.raises(SessionAttachmentIntegrityError):
        resolve_session_attachments(
            tmp_path, "conv", [{"content": [{"type": "image_url", "image_url": {"url": ref}}]}])
    # Missing bytes fail closed too.
    path.unlink()
    with pytest.raises(SessionAttachmentIntegrityError):
        resolve_session_attachments(
            tmp_path, "conv", [{"content": [{"type": "image_url", "image_url": {"url": ref}}]}])
    # A path-like reference is rejected before any filesystem access.
    with pytest.raises(SessionAttachmentIntegrityError):
        resolve_session_attachments(
            tmp_path, "conv",
            [{"content": [{"type": "image_url", "image_url": {"url": "atlas-attachment://../escape"}}]}])


def test_session_archive_refuses_missing_or_corrupt_attachment_bytes(tmp_path: Path) -> None:
    from atlas.engine.session_sync import append_session_message, persist_session_attachments
    from atlas.session_archive import build_session_archive

    payload = _png_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    url = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    stored = persist_session_attachments(
        tmp_path, "conv", [{"type": "image_url", "image_url": {"url": url}}])
    append_session_message(
        tmp_path, "conv", "user",
        [{"type": "image_url", "image_url": stored[0]["image_url"]}],
    )
    archive = build_session_archive(tmp_path, "conv")
    archive_path = tmp_path / "archive.zip"
    archive_path.write_bytes(archive)
    with zipfile.ZipFile(archive_path) as bundle:
        assert f"attachments/{digest[:2]}/{digest}" in bundle.namelist()

    path = tmp_path / "attachments" / digest[:2] / digest
    path.unlink()
    # Missing bytes abort the export (OSError) rather than producing an archive
    # that silently omits the referenced attachment.
    with pytest.raises((ValueError, OSError)):
        build_session_archive(tmp_path, "conv")


# ---------------------------------------------------------------------------
# Schema guard + damaged-file safe degradation
# ---------------------------------------------------------------------------


def test_schema_version_guard_refuses_newer_store(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB
    from atlas.engine.state.atlas_state_errors import SchemaTooNewError

    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("s", "api_server")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE schema_version SET version = 99999")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(SchemaTooNewError):
        SessionDB(db_path=db_path)


def test_zero_byte_store_is_quarantined_and_replaced_without_raising(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"")
    with SessionDB(db_path=db_path) as db:
        db.ensure_session("fresh", "api_server")
        assert db.get_messages("fresh") == []
    backups = list(tmp_path.glob("state.db.zeroed-*.bak"))
    assert backups, "the damaged file must be preserved for recovery, not deleted"
    assert backups[0].stat().st_size == 0