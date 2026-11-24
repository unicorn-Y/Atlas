"""Read-only corpus generation snapshots backed by Atlas SessionDB invariants."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class CorpusGenerationSnapshot:
    """A version of the existing searchable corpus and whether it is cursor-safe."""

    stable: bool
    generation: str | None
    reason: str | None
    message_count: int
    session_count: int
    event_count: int
    event_max_seq: int
    fts_indexes: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_REQUIRED_TABLES = {
    "sessions", "messages", "session_events", "session_projection_revisions", "state_meta",
}
_REQUIRED_TRIGGERS = {
    "session_projection_insert", "session_projection_update", "session_projection_delete",
    "session_events_no_update", "session_events_no_delete",
}
_GENERATION_META_KEYS = (
    "db_file_generation", "fts_storage_version", "fts_stale", "fts_cjk_stale",
    "fts_rebuild_high_water", "fts_rebuild_progress",
    "fts_cjk_rebuild_high_water", "fts_cjk_rebuild_progress",
)


def snapshot_corpus_generation(session_db: Any) -> CorpusGenerationSnapshot:
    """Snapshot search corpus identity through a SessionDB-owned read-only lease.

    The read transaction observes one SQLite snapshot. Message content changes are
    represented by Atlas's per-session revision triggers; session metadata is hashed
    because the existing session table has no generic mutation counter. Session events
    are append-only, so their count/high-water pair is sufficient. Rebuild/stale FTS
    states fail closed for cursor issuance. No schema or sidecar file is changed.
    """
    read_context = getattr(session_db, "_read_ctx", None)
    if not callable(read_context):
        raise TypeError("session_db must provide Atlas SessionDB's read-only _read_ctx()")
    if getattr(session_db, "_conn", None) is None:
        raise RuntimeError("SessionDB must be open before reading a corpus generation")
    with read_context() as conn:
        if not isinstance(conn, sqlite3.Connection):
            raise TypeError("SessionDB read lease did not yield a SQLite connection")
        owned_transaction = not conn.in_transaction
        if owned_transaction:
            conn.execute("BEGIN")
        try:
            snapshot = _snapshot_on_connection(conn)
        finally:
            if owned_transaction and conn.in_transaction:
                conn.rollback()
    return snapshot


def _snapshot_on_connection(conn: sqlite3.Connection) -> CorpusGenerationSnapshot:
    schema_rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')",
    ).fetchall()
    tables = {str(row[1]) for row in schema_rows if row[0] == "table"}
    triggers = {str(row[1]) for row in schema_rows if row[0] == "trigger"}
    missing = sorted(_REQUIRED_TABLES - tables)
    missing_triggers = sorted(_REQUIRED_TRIGGERS - triggers)
    if missing or missing_triggers:
        details = []
        if missing:
            details.append("missing tables: " + ", ".join(missing))
        if missing_triggers:
            details.append("missing revision/append-only triggers: " + ", ".join(missing_triggers))
        return _unstable("; ".join(details))

    meta = {
        str(row[0]): str(row[1]) if row[1] is not None else ""
        for row in conn.execute(
            "SELECT key, value FROM state_meta WHERE key IN "
            f"({','.join('?' for _ in _GENERATION_META_KEYS)})",
            _GENERATION_META_KEYS,
        )
    }
    db_generation = meta.get("db_file_generation", "")
    reasons: list[str] = []
    if not db_generation:
        reasons.append("database file generation is unavailable")
    if not meta.get("fts_storage_version"):
        reasons.append("FTS storage generation is not initialized")

    stale_keys = [key for key in ("fts_stale", "fts_cjk_stale") if _meta_enabled(meta.get(key))]
    if stale_keys:
        reasons.append("FTS indexes are marked stale: " + ", ".join(stale_keys))
    pending = [
        prefix for prefix in ("fts_rebuild", "fts_cjk_rebuild")
        if meta.get(f"{prefix}_high_water") not in (None, "")
    ]
    if pending:
        reasons.append("FTS rebuild is pending: " + ", ".join(pending))

    message_count = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    session_count = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    event_count, event_max_seq = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM session_events",
    ).fetchone()

    orphan_revision = conn.execute(
        "SELECT 1 FROM messages m LEFT JOIN session_projection_revisions r "
        "ON r.session_id = m.session_id WHERE r.session_id IS NULL LIMIT 1",
    ).fetchone()
    if orphan_revision is not None:
        reasons.append("message revision tracking is incomplete")

    revision_digest = _digest_rows(conn.execute(
        "SELECT session_id, revision FROM session_projection_revisions ORDER BY session_id",
    ))
    session_digest = _digest_rows(conn.execute("SELECT * FROM sessions ORDER BY id"))
    fts_indexes = tuple(sorted(
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('messages_fts', 'messages_fts_trigram', 'messages_fts_cjk')",
        )
    ))
    if reasons:
        return CorpusGenerationSnapshot(
            False, None, "; ".join(reasons), message_count, session_count,
            int(event_count), int(event_max_seq), fts_indexes,
        )

    identity = {
        "format": 1,
        "database": db_generation,
        "meta": {key: meta.get(key, "") for key in _GENERATION_META_KEYS},
        "messages": {"count": message_count, "revisions": revision_digest},
        "sessions": {"count": session_count, "digest": session_digest},
        "events": {"count": int(event_count), "max_seq": int(event_max_seq)},
        "fts_indexes": fts_indexes,
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    generation = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return CorpusGenerationSnapshot(
        True, generation, None, message_count, session_count,
        int(event_count), int(event_max_seq), fts_indexes,
    )


def _digest_rows(rows) -> str:
    """Hash a deterministic SQLite row stream without retaining the corpus in memory."""
    digest = hashlib.sha256()
    for row in rows:
        value = []
        for item in row:
            if isinstance(item, bytes):
                value.append({"bytes": item.hex()})
            elif isinstance(item, float) and (
                item != item or item in (float("inf"), float("-inf"))
            ):
                value.append({"float": repr(item)})
            else:
                value.append(item)
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
        )
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded.encode("utf-8"))
    return digest.hexdigest()


def _meta_enabled(value: str | None) -> bool:
    return value is not None and value.strip().lower() not in {"", "0", "false", "off", "no"}


def _unstable(reason: str) -> CorpusGenerationSnapshot:
    return CorpusGenerationSnapshot(False, None, reason, 0, 0, 0, 0, ())


__all__ = ["CorpusGenerationSnapshot", "snapshot_corpus_generation"]
