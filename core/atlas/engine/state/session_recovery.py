"""Offline, non-destructive rescue of a damaged Atlas ``state.db`` (transcript salvage).

The damaged source is **never** opened by SQLite and never modified: the main file and its
``-wal`` / ``-shm`` / ``-journal`` sidecars are hashed, copied into a disposable work directory
first, and every probe/read/copy then runs against that private copy.  Salvaged canonical rows are
written into a **new** destination database built from the canonical Atlas schema; derived FTS
tables and indexes are regenerated (the destination's real ``SessionDB`` open rebuilds the FTS
indexes), and runtime/authority ledger tables are inventoried and excluded rather than replayed.

Data-safety invariants (each one is asserted by the storage tests):

* inspect-only leaves the source database **and every sidecar byte-identical** (hashes before and
  after), reports ``wrote=False`` and creates no file next to the source;
* recovery requires a new/empty output path, resolved distinct from the source and from every
  source sidecar, refuses a live source (tracked connection in this process), refuses a canonical
  ``state.db`` output path (a live profile's active state path), and refuses a symlinked output;
* the source hash is compared before/after the copy and again at the end of the run;
* no authority/runtime table is copied; each is reported with the row count the source held;
* rows that cannot be shaped into a session/role belong in the destination's ``lost_and_found``
  table (raw column-preserving JSON payload plus the reason) instead of being dropped silently.

The destination is a *transcript* output, not a runnable clone: it is never swapped into place and
``installed`` is always ``False``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import struct
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from atlas.engine.state.atlas_state_common import (
    DEFERRED_INDEX_SQL, FTS_CJK_STALE_KEY, FTS_REBUILD_DEFERRAL_KEY, FTS_STALE_KEY, SCHEMA_VERSION,
)

logger = logging.getLogger("atlas_state")

__all__ = [
    "CANONICAL_TABLES",
    "RUNTIME_EXCLUDED_TABLES",
    "SessionRecoveryError",
    "SessionRecoverySafetyError",
    "SessionRecoverySourceError",
    "inspect_damaged_state_db",
    "recover_damaged_state_db",
]

SQLITE_HEADER = b"SQLite format 3\x00"
SQLITE_HEADER_BYTES = 100
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_HASH_CHUNK_BYTES = 1024 * 1024

#: Conversation tables copied into a recovered destination, in dependency order.
CANONICAL_TABLES = (
    "system_prompts", "sessions", "messages", "session_model_usage", "session_events",
    "conversation_generations",
)
#: Persisted (non-transcript) configuration copied alongside the conversation, when present.
AUXILIARY_TABLES = ("gateway_routing", "gateway_hygiene_state")
#: Key/value bookkeeping: copied with derived FTS markers and store provenance filtered out.
STATE_META_TABLE = "state_meta"
COPY_TABLES = (*CANONICAL_TABLES, *AUXILIARY_TABLES, STATE_META_TABLE)

#: Durable authority and runtime-ledger tables: a transcript salvage must not replay accepted work.
RUNTIME_EXCLUDED_TABLES = (
    "session_admissions", "worker_executions", "worker_receipts", "compression_locks",
    "session_turn_leases", "gateway_heartbeats", "async_delegations",
)
#: Derived caches/indexes: the destination regenerates these from canonical rows.
DERIVED_EXCLUDED_TABLES = (
    "session_projection_revisions", "session_projcache", "messages_fts", "messages_fts_trigram",
    "messages_fts_cjk", "messages_fts_src", "messages_fts_trigram_src", "messages_fts_cjk_src",
)
_EXCLUDED_CATEGORIES = {
    **{name: "runtime_excluded" for name in RUNTIME_EXCLUDED_TABLES},
    **{name: "derived_excluded" for name in DERIVED_EXCLUDED_TABLES},
}
_TABLE_CATEGORIES = {
    **{name: "canonical" for name in CANONICAL_TABLES},
    **{name: "auxiliary" for name in AUXILIARY_TABLES},
    STATE_META_TABLE: "state_meta",
}

LOST_AND_FOUND_TABLE = "lost_and_found"
_LOST_AND_FOUND_DDL = f"""CREATE TABLE IF NOT EXISTS {LOST_AND_FOUND_TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_table TEXT NOT NULL,
    source_rowid INTEGER,
    source_session_id TEXT,
    payload_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    recovered_at REAL NOT NULL
)"""
_LOST_AND_FOUND_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS idx_lost_and_found_table "
    f"ON {LOST_AND_FOUND_TABLE}(source_table, source_rowid)"
)

#: ``state_meta`` keys the destination regenerates instead of inheriting.
_GENERATED_META_PREFIX = "fts_"
_GENERATED_META_KEYS = frozenset({
    FTS_STALE_KEY, FTS_CJK_STALE_KEY, FTS_REBUILD_DEFERRAL_KEY, "store_instance_id", "store_created_at_utc",
})

#: Roles a message row can carry; anything else is unmappable and goes to ``lost_and_found``.
MESSAGE_ROLES = frozenset({"user", "assistant", "system", "tool"})

DEFAULT_CHUNK_SIZE = 500
_MAX_SALVAGE_QUERIES = 5_000
_MIN_SQLITE_ROWID = -(2 ** 63)
_MAX_SQLITE_ROWID = 2 ** 63 - 1

#: Disk preflight: the disposable copy + the output + a safety reserve must fit before anything is written.
_MINIMUM_SPACE_HEADROOM = 64 * 1024 * 1024
_SPACE_HEADROOM_FRACTION = 0.05

_PLACEHOLDER_TITLE = "[recovered {n}] session metadata was unreadable"


class SessionRecoveryError(RuntimeError):
    """Base class for offline recovery failures (the report/refusal text is the exception message)."""


class SessionRecoverySafetyError(SessionRecoveryError):
    """A data-safety refusal: live source, unsafe output path, existing output, or a changed source."""


class SessionRecoverySourceError(SessionRecoveryError):
    """The source holds nothing this salvage lane can map (canonical schemas unreadable)."""


# ── Small helpers ───────────────────────────────────────────────────────────────────────────────

def _sidecar_path(db_path: Path, suffix: str) -> Path:
    return db_path if not suffix else db_path.with_name(db_path.name + suffix)


def _resolved_output_path(path: Path) -> Path:
    """Resolve a not-yet-created output path without requiring the leaf to exist."""
    expanded = Path(path).expanduser()
    parent = expanded.parent
    if not parent.exists() or not parent.is_dir():
        raise SessionRecoverySafetyError(f"The recovery output directory does not exist: {parent}")
    return parent.resolve() / expanded.name


def _format_bytes(value: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


def _active_state_db_path() -> Optional[Path]:
    """The canonical ``state.db`` path of the active profile, when resolvable."""
    try:
        from atlas.engine.state.atlas_state import _default_db_path

        return Path(_default_db_path()).resolve()
    except Exception:  # health: allow BLE001 -- config/state modules are absent in some embed paths
        return None


def _quote(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _quoted_columns(columns: list[str]) -> tuple[str, str]:
    return ", ".join(_quote(column) for column in columns), ", ".join("?" for _ in columns)


def _json_safe(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes_hex__": value.hex()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ── Hash / header helpers ──────────────────────────────────────────────────────────────────────

def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bundle_hashes(db_path: Path, *, what: str) -> dict[str, dict[str, Any]]:
    """``{member: {path, size, sha256}}`` for the main DB and every present sidecar.

    Raw reads run under ``offline_file_access``: closing a raw descriptor cancels every POSIX
    advisory lock this process holds on the file, so a live connection makes the hash unsafe.
    """
    from atlas.engine.state.sqlite_safe_read import LiveConnectionError, offline_file_access

    hashes: dict[str, dict[str, Any]] = {}
    try:
        with offline_file_access(db_path, what=what):
            for suffix in ("", *SIDECAR_SUFFIXES):
                member = _sidecar_path(db_path, suffix)
                if not member.is_file():
                    continue
                stat = member.stat()
                hashes[suffix or "main"] = {
                    "path": str(member), "size": int(stat.st_size), "sha256": _file_sha256(member),
                }
    except LiveConnectionError as exc:
        raise SessionRecoverySafetyError(str(exc)) from exc
    except OSError as exc:
        raise SessionRecoverySafetyError(f"Cannot read {db_path}: {exc}") from exc
    return hashes


def _bundle_bytes(hashes: dict[str, dict[str, Any]]) -> int:
    return sum(int(member["size"]) for member in hashes.values())


def _free_disk_bytes(path: Path) -> int:
    """Free bytes on the volume holding *path* (patchable in tests: no real exhaustion needed)."""
    return int(shutil.disk_usage(path).free)


def _read_header_preopen(path: Path, *, length: int = SQLITE_HEADER_BYTES) -> Optional[bytes]:
    """First *length* bytes via the sanctioned lock-safe pre-open probe (``None`` when refused/unreadable)."""
    from atlas.engine.state.sqlite_safe_read import read_header_bytes_preopen

    return read_header_bytes_preopen(path, length=length)


def _parse_header(header: Optional[bytes], *, file_size: int) -> dict[str, Any]:
    """Decode the SQLite header fields this lane validates; ``valid`` is the magic check."""
    report: dict[str, Any] = {
        "present": header is not None, "valid": False, "magic_ok": False, "file_size_bytes": int(file_size),
    }
    if not header:
        return report
    report["magic_ok"] = header[:16] == SQLITE_HEADER
    if not report["magic_ok"]:
        report["first_bytes_hex"] = header[:16].hex()
        report["zeroed"] = not any(header)
        return report
    report["valid"] = len(header) >= SQLITE_HEADER_BYTES
    try:
        raw_page_size = struct.unpack(">H", header[16:18])[0]
        page_size = 65536 if raw_page_size == 1 else raw_page_size
        page_count = struct.unpack(">I", header[28:32])[0]
        report.update(
            write_version=int(header[18]), read_version=int(header[19]),
            page_size=int(page_size), page_count=int(page_count),
            logical_size_bytes=int(page_size) * int(page_count),
            change_counter=int.from_bytes(header[24:28], "big"),
        )
    except (struct.error, IndexError, ValueError) as exc:  # pragma: no cover - defensive
        report["error"] = f"cannot decode header: {exc}"
        return report
    report["journal_mode_hint"] = {2: "wal", 1: "delete"}.get(int(header[18]), f"unknown({header[18]})")
    logical = report["logical_size_bytes"]
    if logical:
        report["truncated"] = logical > file_size
        report["trailing_bytes"] = int(file_size) - int(logical)
    return report


def _header_journal_mode(path: Path) -> Optional[str]:
    header = _read_header_preopen(path, length=20)
    if not header or len(header) < 20 or header[:16] != SQLITE_HEADER:
        return None
    return {1: "delete", 2: "wal"}.get(int(header[18]), f"unknown({header[18]})")


# ── Disk preflight ─────────────────────────────────────────────────────────────────────────────

def _disk_preflight(source: Path, hashes: dict[str, dict[str, Any]], work_root: Path,
                    output_parent: Optional[Path]) -> dict[str, Any]:
    """Require room for the disposable bundle, the fresh output, and a safety reserve."""
    bundle = _bundle_bytes(hashes)
    output_allowance = bundle if output_parent is not None else 0
    headroom = max(_MINIMUM_SPACE_HEADROOM, int((bundle + output_allowance) * _SPACE_HEADROOM_FRACTION))
    work_free = _free_disk_bytes(work_root)
    required = bundle + output_allowance + headroom
    report: dict[str, Any] = {
        "source_bundle_bytes": bundle, "estimated_output_bytes": output_allowance,
        "headroom_bytes": headroom, "work_dir": str(work_root), "work_dir_free_bytes": work_free,
        "required_bytes": required,
    }
    if output_parent is not None and work_root.resolve() != output_parent.resolve():
        output_free = _free_disk_bytes(output_parent)
        report.update(output_dir=str(output_parent), output_dir_free_bytes=output_free,
                      output_dir_required_bytes=output_allowance + headroom)
        if work_free < bundle + headroom or output_free < output_allowance + headroom:
            raise SessionRecoverySafetyError(
                "Not enough free disk space for a safe recovery copy: "
                f"{_format_bytes(work_free)} available at {work_root} (needs "
                f"{_format_bytes(bundle + headroom)}), {_format_bytes(output_free)} available at "
                f"{output_parent} (needs {_format_bytes(output_allowance + headroom)})."
            )
        return report
    report["shared_filesystem"] = True
    if work_free < required:
        raise SessionRecoverySafetyError(
            "Not enough free disk space for a safe recovery copy: "
            f"{_format_bytes(work_free)} available at {work_root}, {_format_bytes(required)} required "
            f"({_format_bytes(bundle)} source bundle + {_format_bytes(output_allowance)} output allowance + "
            f"{_format_bytes(headroom)} headroom)."
        )
    return report


# ── Source copy ────────────────────────────────────────────────────────────────────────────────

def _copy_source_bundle(source: Path, snapshot_dir: Path) -> tuple[Path, list[str]]:
    """Copy the source bundle into the disposable work dir while holding the lifecycle lock.

    Checking for a live connection and *then* copying is a check/use race; holding
    ``offline_file_access`` means no connection can appear mid-copy, across the main file and every
    sidecar.  The copy is the only file SQLite ever opens.
    """
    from atlas.engine.state.sqlite_safe_read import LiveConnectionError, offline_file_access

    snapshot = snapshot_dir / source.name
    copied: list[str] = []
    try:
        with offline_file_access(source, what="snapshot"):
            for suffix in ("", *SIDECAR_SUFFIXES):
                member = _sidecar_path(source, suffix)
                if not member.is_file():
                    continue
                target = _sidecar_path(snapshot, suffix)
                shutil.copy2(member, target)
                copied.append(target.name)
    except LiveConnectionError as exc:
        raise SessionRecoverySafetyError(str(exc)) from exc
    except OSError as exc:
        raise SessionRecoverySafetyError(f"Cannot copy {source} for offline recovery: {exc}") from exc
    return snapshot, copied


# ── Schema introspection ──────────────────────────────────────────────────────────────────────

def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        return [str(row[1]) for row in conn.execute(f"PRAGMA table_info({_quote(table)})")]
    except sqlite3.DatabaseError:
        return []


def _count_rows(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])


def _connect(path: Path, *, read_only: bool = False, timeout: float = 1.0) -> sqlite3.Connection:
    """Autocommit connection with a short busy timeout (private copy or fresh output only)."""
    if read_only:
        from atlas.engine.state.atlas_state_holders import read_only_db_uri

        return sqlite3.connect(read_only_db_uri(path), uri=True, timeout=timeout)
    return sqlite3.connect(str(path), isolation_level=None, timeout=timeout)


def _present_tables(conn: sqlite3.Connection) -> dict[str, str]:
    """``{name: type}`` from ``sqlite_master`` (best effort; a malformed master reads as empty)."""
    try:
        rows = conn.execute("SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    except sqlite3.DatabaseError:
        return {}
    return {str(name): str(kind) for name, kind in rows}


def _table_inventory(conn: sqlite3.Connection, table: str, *, category: str, probe_rows: int) -> dict[str, Any]:
    """Presence, columns, row count and a bounded readability probe for one table."""
    result: dict[str, Any] = {
        "category": category, "present": False, "columns": [], "rows": None, "readable": False, "error": None,
    }
    columns = _table_columns(conn, table)
    if not columns:
        return result
    result.update(present=True, columns=columns)
    try:
        result["rows"] = _count_rows(conn, table)
    except sqlite3.DatabaseError as exc:
        result["error"] = f"count: {exc}"
        bounded = max(1, int(probe_rows))
        try:
            probe = conn.execute(f"SELECT 1 FROM {_quote(table)} LIMIT {bounded}").fetchall()
            result["readable_probe_rows"] = len(probe)
            result["readable"] = bool(probe)
        except sqlite3.DatabaseError as probe_exc:
            result["error"] = f"{result['error']}; probe: {probe_exc}"
        return result
    result["readable"] = True
    return result


def _inspect_copy(conn: sqlite3.Connection, *, probe_rows: int) -> dict[str, Any]:
    """Table-level readability report against the private source copy."""
    report: dict[str, Any] = {"tables": {}, "errors": [], "warnings": []}
    try:
        report["journal_mode"] = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    except sqlite3.DatabaseError as exc:
        report["journal_mode"] = None
        report["warnings"].append(f"journal mode: {exc}")
    try:
        master_rows = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        report["sqlite_master"] = {"present": True, "rows": int(master_rows), "error": None}
    except sqlite3.DatabaseError as exc:
        report["sqlite_master"] = {"present": False, "rows": None, "error": str(exc)}
        report["errors"].append(f"sqlite_master is unreadable: {exc}")
    present = _present_tables(conn)

    def _entry(table: str, category: str) -> dict[str, Any]:
        """Every known table is reported, present or not: the inventory must be stable for operators."""
        if table in present:
            return _table_inventory(conn, table, category=category, probe_rows=probe_rows)
        return {"category": category, "present": False, "columns": [], "rows": None, "readable": False,
                "error": None}

    for table, category in _TABLE_CATEGORIES.items():
        report["tables"][table] = _entry(table, category)
    for table in (*RUNTIME_EXCLUDED_TABLES, *DERIVED_EXCLUDED_TABLES):
        report["tables"].setdefault(table, _entry(table, _EXCLUDED_CATEGORIES[table]))
    for table, kind in sorted(present.items()):
        if table in report["tables"] or kind not in ("table", "view"):
            continue
        report["tables"][table] = _table_inventory(conn, table, category="unknown", probe_rows=probe_rows)
    for required in ("sessions", "messages"):
        entry = report["tables"].get(required)
        if not entry or not entry.get("present") or not entry.get("readable"):
            report["errors"].append(f"required table {required} is not readable")
    try:
        report["quick_check"] = [str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()][:20]
    except sqlite3.DatabaseError as exc:
        report["quick_check"] = None
        report["errors"].append(f"quick_check: {exc}")
    try:
        report["integrity_check"] = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()][:20]
    except sqlite3.DatabaseError as exc:
        report["integrity_check"] = None
        report["errors"].append(f"integrity_check: {exc}")
    report["recoverable"] = bool(
        report["tables"].get("sessions", {}).get("readable")
        and report["tables"].get("messages", {}).get("readable")
    )
    report["salvageable_tables"] = sorted(
        table for table, entry in report["tables"].items()
        if entry.get("category") in ("canonical", "auxiliary", "state_meta") and entry.get("readable")
    )
    report["excluded_tables"] = {
        table: {
            "category": entry["category"], "present": entry["present"], "rows": entry["rows"],
            "columns": entry["columns"], "copied": False,
            "reason": ("runtime/authority ledger: never replayed into a transcript salvage"
                       if entry["category"] == "runtime_excluded"
                       else "derived index/cache: regenerated by the destination"),
        }
        for table, entry in report["tables"].items()
        if entry.get("category") in ("runtime_excluded", "derived_excluded")
    }
    return report


def _inspect_snapshot(snapshot: Path, *, probe_rows: int = 1_000) -> dict[str, Any]:
    """Header probe first (works when SQLite cannot open the file), then a table-level probe."""
    try:
        file_size = snapshot.stat().st_size
    except OSError as exc:  # pragma: no cover - the snapshot was just copied
        return {
            "header": {"valid": False, "error": str(exc)}, "sqlite_can_open": False, "open_error": str(exc),
            "tables": {}, "errors": [str(exc)], "warnings": [], "recoverable": False, "sqlite_master": None,
            "integrity_check": None, "quick_check": None, "journal_mode": None, "header_journal_mode": None,
            "salvageable_tables": [], "excluded_tables": {},
        }
    report: dict[str, Any] = {
        "header": _parse_header(_read_header_preopen(snapshot), file_size=file_size),
        "header_journal_mode": _header_journal_mode(snapshot),
        "sqlite_can_open": False, "open_error": None, "tables": {}, "errors": [], "warnings": [],
        "recoverable": False, "sqlite_master": None, "integrity_check": None, "quick_check": None,
        "journal_mode": None, "salvageable_tables": [], "excluded_tables": {},
    }
    try:
        conn = _connect(snapshot, timeout=1.0)
    except sqlite3.DatabaseError as exc:
        report["open_error"] = str(exc)
        report["errors"].append(f"SQLite cannot open the source image: {exc}")
        return report
    try:
        try:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            report["sqlite_can_open"] = True
        except sqlite3.DatabaseError as exc:
            report["open_error"] = str(exc)
            report["errors"].append(f"SQLite cannot open the source image: {exc}")
            return report
        try:
            conn.execute("PRAGMA writable_schema=ON")
        except sqlite3.DatabaseError as exc:  # pragma: no cover - tolerated: probes still run
            report["warnings"].append(f"writable_schema: {exc}")
        report.update(_inspect_copy(conn, probe_rows=max(1, int(probe_rows))))
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
    return report


# ── Row validation ─────────────────────────────────────────────────────────────────────────────

def _validate_message_row(row: tuple, columns: list[str]) -> Optional[str]:
    values = dict(zip(columns, row))
    session_id = values.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return "message row carries no usable session id"
    role = values.get("role")
    if not isinstance(role, str) or role not in MESSAGE_ROLES:
        return f"message role {role!r} is not a mappable role"
    if values.get("timestamp") is None:
        return "message row carries no timestamp"
    message_id = values.get("id")
    if message_id is None or not isinstance(message_id, int):
        return "message row carries no integer id"
    return None


def _validate_session_row(row: tuple, columns: list[str]) -> Optional[str]:
    values = dict(zip(columns, row))
    session_id = values.get("id")
    if not isinstance(session_id, str) or not session_id.strip():
        return "session row carries no id"
    if values.get("source") is None:
        return "session row carries no source"
    if values.get("started_at") is None:
        return "session row carries no started_at"
    return None


# ── Chunked copy / rowid-range salvage ────────────────────────────────────────────────────────

@contextlib.contextmanager
def _immediate_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """``BEGIN IMMEDIATE`` ... ``COMMIT``, rolling back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


@contextlib.contextmanager
def _immediate(conn: sqlite3.Connection):
    with _immediate_transaction(conn):
        yield


def _compatible_columns(source: sqlite3.Connection, destination: sqlite3.Connection, table: str) -> list[str]:
    source_columns = _table_columns(source, table)
    return [column for column in _table_columns(destination, table) if column in source_columns]


def _bulk_insert(destination: sqlite3.Connection, table: str, columns: list[str], rows: list[tuple],
                 *, lost_found: Optional[Callable[[tuple, Optional[int], str], None]] = None) -> dict[str, int]:
    """Insert one chunk; a destination rejection falls back to per-row inserts (never aborts a table)."""
    quoted, placeholders = _quoted_columns(columns)
    insert_sql = f"INSERT INTO {_quote(table)} ({quoted}) VALUES ({placeholders})"
    counts = {"copied": 0, "lost_rows": 0, "rejected_rows": 0}
    if not rows:
        return counts
    try:
        with _immediate(destination):
            destination.executemany(insert_sql, rows)
        counts["copied"] = len(rows)
        return counts
    except sqlite3.IntegrityError:
        pass  # one bad row must not discard its readable neighbours
    for row in rows:
        try:
            with _immediate(destination):
                destination.execute(insert_sql, row)
        except sqlite3.IntegrityError as exc:
            counts["rejected_rows"] += 1
            if lost_found is not None:
                lost_found(row, None, f"destination rejected row: {exc}")
    counts["copied"] = len(rows) - counts["rejected_rows"]
    return counts


def _salvage_rowid_bounds(source: sqlite3.Connection, table: str) -> dict[str, Any]:
    """Readable rowid edges, with the full domain as a bounded fallback."""
    result: dict[str, Any] = {"errors": []}
    low: Optional[int] = None
    high: Optional[int] = None
    for edge, direction in (("low", "ASC"), ("high", "DESC")):
        try:
            row = source.execute(f"SELECT rowid FROM {_quote(table)} ORDER BY rowid {direction} LIMIT 1").fetchone()
        except sqlite3.DatabaseError as exc:
            result["errors"].append(f"{edge} rowid: {exc}")
            continue
        if row is None:
            continue
        if edge == "low":
            low = int(row[0])
        else:
            high = int(row[0])
    if low is None or high is None:
        try:
            aggregate = source.execute(f"SELECT min(rowid), max(rowid) FROM {_quote(table)}").fetchone()
        except sqlite3.DatabaseError as exc:
            result["errors"].append(f"aggregate rowid bounds: {exc}")
        else:
            if aggregate is not None:
                if low is None and aggregate[0] is not None:
                    low = int(aggregate[0])
                    result.setdefault("aggregate_edges", []).append("low")
                if high is None and aggregate[1] is not None:
                    high = int(aggregate[1])
                    result.setdefault("aggregate_edges", []).append("high")
    result["empty"] = low is None and high is None and not result["errors"]
    result["low"] = _MIN_SQLITE_ROWID if low is None else low
    result["high"] = _MAX_SQLITE_ROWID if high is None else high
    return result


def _salvage_by_rowid(source: sqlite3.Connection, table: str, columns: list[str], *, chunk_size: int,
                      handle: Callable[[tuple, Optional[int]], str]) -> dict[str, Any]:
    """Best-effort rowid-range copy that continues past damaged source pages."""
    quoted, _ = _quoted_columns(columns)
    result: dict[str, Any] = {
        "mode": "rowid_range_salvage", "copied_rows": 0, "lost_rows": 0, "rejected_rows": 0,
        "skipped_rowid_ranges": [], "queries": 0, "status": None, "error": None,
    }
    bounds = _salvage_rowid_bounds(source, table)
    result["rowid_bounds"] = bounds
    if bounds.get("empty"):
        result["status"] = "complete"
        return result
    pending: list[tuple[int, int]] = [(int(bounds["low"]), int(bounds["high"]))]
    select_sql = f"SELECT rowid, {quoted} FROM {_quote(table)} WHERE rowid BETWEEN ? AND ? ORDER BY rowid"
    exact_sql = f"SELECT {quoted} FROM {_quote(table)} WHERE rowid = ?"

    def _account(outcome: str) -> None:
        if outcome == "copied":
            result["copied_rows"] += 1
        elif outcome == "lost":
            result["lost_rows"] += 1
        else:
            result["rejected_rows"] += 1

    while pending:
        low, high = pending.pop()
        if low > high:
            continue
        if result["queries"] >= _MAX_SALVAGE_QUERIES:
            result["skipped_rowid_ranges"].append(
                {"low": low, "high": high, "error": "salvage query limit reached"})
            continue
        result["queries"] += 1
        last_rowid: Optional[int] = None
        try:
            cursor = source.execute(select_sql, (low, high))
            while True:
                fetched = cursor.fetchmany(chunk_size)
                if not fetched:
                    break
                for raw in fetched:
                    _account(handle(tuple(raw[1:]), int(raw[0])))
                last_rowid = int(fetched[-1][0])
        except sqlite3.DatabaseError as exc:
            retry_low = (last_rowid + 1) if last_rowid is not None else low
            if retry_low > high:
                continue
            if retry_low == high:  # a singleton's trailing cursor advance can trip on the next bad page
                try:
                    row = source.execute(exact_sql, (retry_low,)).fetchone()
                except sqlite3.DatabaseError:
                    row = None
                if row is not None:
                    _account(handle(tuple(row), retry_low))
                else:
                    result["skipped_rowid_ranges"].append(
                        {"low": retry_low, "high": high, "error": str(exc)})
                continue
            midpoint = retry_low + (high - retry_low) // 2
            pending.append((midpoint + 1, high))
            pending.append((retry_low, midpoint))
    skipped = result["skipped_rowid_ranges"]
    result["skipped_rowid_span"] = sum(int(item["high"]) - int(item["low"]) + 1 for item in skipped)
    if skipped:
        result["status"] = "partial" if (result["copied_rows"] or result["lost_rows"]) else "failed"
        result["error"] = f"{len(skipped)} rowid range(s) skipped"
    else:
        result["status"] = "complete"
    return result


def _copy_table(source: sqlite3.Connection, destination: sqlite3.Connection, table: str, *, chunk_size: int,
                lost_found: Optional[Callable[[tuple, Optional[int], str], None]] = None,
                validate: Optional[Callable[[tuple, list[str]], Optional[str]]] = None,
                where: Optional[tuple[str, list]] = None,
                source_rows: Optional[int]) -> dict[str, Any]:
    """Copy one table in chunks; damaged pages fall back to rowid-range salvage."""
    result: dict[str, Any] = {
        "source_rows": source_rows, "copied_rows": 0, "lost_rows": 0, "rejected_rows": 0,
        "source_columns": [], "columns": [], "status": None, "error": None,
    }
    source_columns = _table_columns(source, table)
    result["source_columns"] = source_columns
    if not source_columns:
        result["status"] = "missing"
        return result
    columns = _compatible_columns(source, destination, table)
    result["columns"] = columns
    if not columns:
        result["status"] = "failed"
        result["error"] = "source and destination have no compatible columns"
        return result
    quoted, _ = _quoted_columns(columns)
    clause = f" WHERE {where[0]}" if where else ""
    params = list(where[1]) if where else []
    counts = {"copied": 0, "lost_rows": 0, "rejected_rows": 0}

    def _reason_for(row: tuple) -> Optional[str]:
        return validate(row, columns) if validate is not None else None

    failure: Optional[sqlite3.DatabaseError] = None
    try:
        cursor = source.execute(f"SELECT {quoted} FROM {_quote(table)}{clause}", params)
        while True:
            fetched = cursor.fetchmany(chunk_size)
            if not fetched:
                break
            rows = [tuple(row) for row in fetched]
            kept: list[tuple] = []
            for row in rows:
                reason = _reason_for(row)
                if reason is None:
                    kept.append(row)
                    continue
                if lost_found is not None:
                    lost_found(row, None, reason)
                    counts["lost_rows"] += 1
                else:
                    counts["rejected_rows"] += 1
            inserted = _bulk_insert(destination, table, columns, kept, lost_found=lost_found)
            counts["copied"] += inserted["copied"]
            counts["rejected_rows"] += inserted["rejected_rows"]
    except sqlite3.DatabaseError as exc:
        failure = exc
    if failure is None:
        result.update(copied_rows=counts["copied"], lost_rows=counts["lost_rows"],
                      rejected_rows=counts["rejected_rows"])
        total = result["copied_rows"] + result["lost_rows"] + result["rejected_rows"]
        if source_rows is None or total == source_rows:
            result["status"] = "complete"
        else:
            result["status"] = "partial"
            result["error"] = f"handled {total} of {source_rows} source rows"
        return result
    # Damaged b-tree: restart this table from empty with the rowid-range lane (no double copies).
    result["straight_copy_error"] = str(failure)
    try:
        with _immediate(destination):
            destination.execute(f"DELETE FROM {_quote(table)}")
    except sqlite3.DatabaseError:  # pragma: no cover - a fresh destination table is always deletable
        pass
    insert_quoted, insert_placeholders = _quoted_columns(columns)
    insert_sql = f"INSERT INTO {_quote(table)} ({insert_quoted}) VALUES ({insert_placeholders})"

    def _handle(row: tuple, rowid: Optional[int]) -> str:
        reason = _reason_for(row)
        if reason is not None:
            if lost_found is not None:
                lost_found(row, rowid, reason)
                return "lost"
            return "rejected"
        try:
            with _immediate(destination):
                destination.execute(insert_sql, row)
        except sqlite3.IntegrityError as exc:
            if lost_found is not None:
                lost_found(row, rowid, f"destination rejected row: {exc}")
                return "rejected"
            return "rejected"
        return "copied"

    salvage = _salvage_by_rowid(source, table, columns, chunk_size=chunk_size, handle=_handle)
    if where:  # ranged salvage cannot bind the filter; drop rows the predicate rejects
        with contextlib.suppress(sqlite3.DatabaseError):
            with _immediate(destination):
                destination.execute(f"DELETE FROM {_quote(table)} WHERE NOT ({where[0]})", params)
    result.update(salvage)
    result["source_rows"] = source_rows
    return result


# ── Lost and found ────────────────────────────────────────────────────────────────────────────

class _LostAndFound:
    """Destination-only salvage table for rows with no mappable session/role shape."""

    def __init__(self, destination: sqlite3.Connection, *, enabled: bool) -> None:
        self.destination = destination
        self.enabled = bool(enabled)
        self.rows = 0
        if self.enabled:
            destination.execute(_LOST_AND_FOUND_DDL)
            destination.execute(_LOST_AND_FOUND_INDEX_SQL)

    def record(self, table: str, row: tuple, columns: Optional[list[str]], reason: str,
               rowid: Optional[int] = None) -> None:
        if not self.enabled:
            return
        if columns:
            payload = {column: _json_safe(value) for column, value in zip(columns, row)}
        else:
            payload = {"values": [_json_safe(value) for value in row]}
        session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
        try:
            with _immediate(self.destination):
                self.destination.execute(
                    f"INSERT INTO {LOST_AND_FOUND_TABLE}"
                    " (source_table, source_rowid, source_session_id, payload_json, reason, recovered_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (table, rowid, session_id, json.dumps(payload, ensure_ascii=False, default=str),
                     reason, time.time()),
                )
        except sqlite3.DatabaseError as exc:  # pragma: no cover - the table was just created
            logger.warning("Could not record a %s row in %s: %s", table, LOST_AND_FOUND_TABLE, exc)
            return
        self.rows += 1


# ── Destination creation / reconciliation ────────────────────────────────────────────────────

def _create_destination(output: Path) -> None:
    """Create a fresh canonical Atlas state DB at *output* (no FTS: the SessionDB open builds it)."""
    from atlas.engine.state.atlas_state_schema import reconcile_state_schema

    conn = sqlite3.connect(str(output), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA foreign_keys=OFF")
        reconcile_state_schema(conn)
        conn.execute(
            "INSERT INTO schema_version(version) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM schema_version)",
            (SCHEMA_VERSION,),
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.executemany(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            [("store_instance_id", str(uuid.uuid4())), ("store_created_at_utc", now_iso)],
        )
    finally:
        conn.close()


def _regenerate_derived_indexes(destination: sqlite3.Connection) -> list[str]:
    """Recreate the deferred indexes/triggers a fresh schema leaves out until first open."""
    before = {str(row[0]) for row in destination.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    destination.executescript(DEFERRED_INDEX_SQL)
    after = {str(row[0]) for row in destination.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    destination.execute(
        "INSERT INTO schema_version(version) SELECT ? WHERE NOT EXISTS (SELECT 1 FROM schema_version)",
        (SCHEMA_VERSION,),
    )
    return sorted(after - before)


def _reconcile_references(destination: sqlite3.Connection) -> dict[str, int]:
    """Clear references the salvage could not keep (dangling parents / prompt hashes)."""
    counts = {
        "sessions_parent_cleared": 0, "session_prompt_refs_cleared": 0, "sessions_tool_pins_cleared": 0,
        "system_prompts_removed": 0, "orphan_messages_removed": 0, "session_model_usage_removed": 0,
    }

    def _reconcile(table: str, where: str, mutation: str) -> int:
        count = int(destination.execute(f"SELECT COUNT(*) FROM {_quote(table)} WHERE {where}").fetchone()[0])
        if count:
            destination.execute(f"{mutation} WHERE {where}")
        return count

    with _immediate(destination):
        counts["sessions_parent_cleared"] = _reconcile(
            "sessions",
            "parent_session_id IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM sessions AS parent WHERE parent.id = sessions.parent_session_id)",
            "UPDATE sessions SET parent_session_id = NULL",
        )
        counts["session_prompt_refs_cleared"] = _reconcile(
            "sessions",
            "system_prompt_hash IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM system_prompts WHERE system_prompts.hash = sessions.system_prompt_hash)",
            "UPDATE sessions SET system_prompt_hash = NULL",
        )
        counts["sessions_tool_pins_cleared"] = _reconcile(
            "sessions",
            "length(tool_names) = 64 AND NOT EXISTS ("
            "SELECT 1 FROM system_prompts WHERE system_prompts.hash = sessions.tool_names)",
            "UPDATE sessions SET tool_names = NULL",
        )
        counts["system_prompts_removed"] = _reconcile(
            "system_prompts",
            "NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.system_prompt_hash = system_prompts.hash) "
            "AND NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.tool_names = system_prompts.hash)",
            "DELETE FROM system_prompts",
        )
        counts["orphan_messages_removed"] = _reconcile(
            "messages",
            "NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.id = messages.session_id)",
            "DELETE FROM messages",
        )
        if _table_columns(destination, "session_model_usage"):
            # A partially salvaged sessions b-tree leaves usage rows without a parent: the FK check
            # would flag the whole destination, so reconcile them like messages.
            counts["session_model_usage_removed"] = _reconcile(
                "session_model_usage",
                "NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.id = session_model_usage.session_id)",
                "DELETE FROM session_model_usage",
            )
    return counts


def _generated_meta_filter() -> tuple[str, list]:
    """SQL predicate + params selecting ``state_meta`` rows the destination must own itself."""
    params: list = sorted(_GENERATED_META_KEYS)
    clauses = [f"key NOT IN ({', '.join('?' for _ in params)})"]
    params.append(_GENERATED_META_PREFIX.replace("_", "\\_") + "%")
    clauses.append("key NOT LIKE ? ESCAPE '\\'")
    return " AND ".join(clauses), params


# ── Verification ─────────────────────────────────────────────────────────────────────────────

def _checkpoint_truncate(db_path: Path) -> None:
    """Fold the WAL into the main file so the recorded output hash is stable."""
    from atlas.engine.state.sqlite_safe_read import connect_tracked

    try:
        conn = connect_tracked(db_path, tracking_path=db_path, timeout=5.0, isolation_level=None)
    except (sqlite3.Error, OSError):
        return
    try:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.close()


def _open_destination_fts(output: Path) -> dict[str, Any]:
    """Let the destination's real ``SessionDB`` open rebuild the FTS indexes; report the outcome."""
    from atlas.engine.state.atlas_state import SessionDB

    result: dict[str, Any] = {
        "opened": False, "enabled": False, "trigram": False, "cjk": False, "storage_version": None,
        "docsize_rows": None, "index_probe": None, "error": None,
    }
    try:
        with SessionDB(db_path=Path(output)) as db:
            result["opened"] = True
            result["enabled"] = bool(getattr(db, "_fts_enabled", False))
            result["trigram"] = bool(getattr(db, "_trigram_available", False))
            result["cjk"] = bool(getattr(db, "_fts_cjk_available", False))
            result["storage_version"] = db.get_meta("fts_storage_version")
            conn = getattr(db, "_conn", None)
            if conn is not None and result["enabled"]:
                try:
                    result["docsize_rows"] = int(
                        conn.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0])
                    conn.execute('SELECT 1 FROM messages_fts WHERE messages_fts MATCH ? LIMIT 1', ('""',)).fetchone()
                    result["index_probe"] = "ok"
                except sqlite3.DatabaseError as exc:
                    result["index_probe"] = f"failed: {exc}"
                    result["error"] = str(exc)
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def _verify_destination(output: Path, *, expected: dict[str, Optional[int]],
                        copy_report: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Reopen the recovered file read-only and check integrity, foreign keys and canonical counts."""
    verification: dict[str, Any] = {
        "errors": [], "warnings": [], "integrity_check": None, "foreign_key_check": None,
        "table_counts": {}, "healthy": False, "complete": False, "loss_detected": False,
    }
    try:
        conn = _connect(output, read_only=True, timeout=5.0)
    except sqlite3.Error as exc:
        verification["errors"].append(f"cannot reopen the recovered output: {exc}")
        return verification
    try:
        try:
            verification["integrity_check"] = [
                str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()
            ][:20]
        except sqlite3.DatabaseError as exc:
            verification["errors"].append(f"integrity_check: {exc}")
        try:
            verification["foreign_key_check"] = [
                list(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()
            ][:20]
        except sqlite3.DatabaseError as exc:
            verification["errors"].append(f"foreign_key_check: {exc}")
        if verification["integrity_check"] != ["ok"]:
            verification["errors"].append("PRAGMA integrity_check did not return exactly 'ok'")
        if verification["foreign_key_check"]:
            verification["errors"].append("foreign key violations remain")
        for table in (*CANONICAL_TABLES, *AUXILIARY_TABLES):
            if not _table_columns(conn, table):
                continue
            try:
                verification["table_counts"][table] = _count_rows(conn, table)
            except sqlite3.DatabaseError as exc:
                verification["errors"].append(f"{table} count: {exc}")
        for table, expected_rows in expected.items():
            actual = verification["table_counts"].get(table)
            if expected_rows is None or actual is None:
                continue
            if actual != expected_rows:
                verification["loss_detected"] = True
                verification["warnings"].append(f"{table} count is {actual}, expected {expected_rows}")
        for table, entry in copy_report.items():
            if entry.get("status") in ("failed", "partial"):
                verification["loss_detected"] = True
                verification["warnings"].append(f"{table} copy status is {entry.get('status')}")
        # The authority/runtime ledger must never carry salvaged rows: the canonical schema may
        # define some of these tables, so they must exist empty (or not at all).
        excluded_runtime: dict[str, dict[str, Any]] = {}
        for table in RUNTIME_EXCLUDED_TABLES:
            if not _table_columns(conn, table):
                excluded_runtime[table] = {"present": False, "rows": 0}
                continue
            try:
                rows = _count_rows(conn, table)
            except sqlite3.DatabaseError as exc:
                excluded_runtime[table] = {"present": True, "rows": None, "error": str(exc)}
                verification["errors"].append(f"excluded runtime table {table} is unreadable: {exc}")
                continue
            excluded_runtime[table] = {"present": True, "rows": rows}
            if rows:
                verification["errors"].append(
                    f"excluded runtime table {table} holds {rows} salvaged row(s)")
        verification["excluded_runtime_tables"] = excluded_runtime
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
    verification["healthy"] = not verification["errors"]
    verification["complete"] = bool(verification["healthy"] and not verification["loss_detected"])
    return verification


# ── Public API ──────────────────────────────────────────────────────────────────────────────

def _validate_source(source_path: Path) -> Path:
    try:
        source = Path(source_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SessionRecoverySafetyError(f"The recovery source does not exist: {source_path} ({exc})") from exc
    if not source.is_file():
        raise SessionRecoverySafetyError(f"The recovery source is not a file: {source}")
    return source


def _source_holder_check(source: Path) -> dict[str, Any]:
    """Foreign holders of the source (the reference lane refuses a live store; inspection records it).

    ``offline_file_access`` covers connections this process holds; this covers every other process.
    A concrete pid is a refusal for recovery; an incomplete scan is reported, never read as quiet.
    """
    entries: list[dict[str, Any]] = []
    scan_error: Optional[str] = None
    try:
        from atlas.engine.state.atlas_state_holders import foreign_state_db_holders

        for pid, target in foreign_state_db_holders(source):
            entries.append({"pid": int(pid), "target": str(target), "unknown": int(pid) <= 0})
    except Exception as exc:  # health: allow BLE001 -- the holder scan fails closed on its own
        scan_error = f"{type(exc).__name__}: {exc}"
        entries.append({"pid": 0, "target": scan_error, "unknown": True})
    return {
        "holders": entries,
        "concrete": [entry for entry in entries if not entry["unknown"]],
        "scan_incomplete": any(entry["unknown"] for entry in entries),
        "scan_error": scan_error,
        "quiet": not entries,
    }


def _validate_output(output_path: Path, source: Path) -> Path:
    output = _resolved_output_path(Path(output_path))
    protected = {_sidecar_path(source, suffix).resolve() for suffix in ("", *SIDECAR_SUFFIXES)}
    if output in protected:
        raise SessionRecoverySafetyError(
            "The recovery output must not be the source database or one of its journal sidecars."
        )
    if output.name.lower() == "state.db":
        raise SessionRecoverySafetyError(
            "The recovery output must not be a canonical state.db path: recovery publishes a separate "
            "transcript database, never the active profile's live store."
        )
    active = _active_state_db_path()
    if active is not None and output == active:
        raise SessionRecoverySafetyError(
            f"The recovery output resolves to the active profile's live state.db: {active}")
    if os.path.lexists(output):
        if os.path.islink(output):
            raise SessionRecoverySafetyError(f"Refusing to write the recovery output through a symlink: {output}")
        if not output.is_file():
            raise SessionRecoverySafetyError(f"The recovery output is not a regular file: {output}")
        try:
            size = output.stat().st_size
        except OSError as exc:
            raise SessionRecoverySafetyError(f"Cannot inspect the recovery output {output}: {exc}") from exc
        if size > 0:
            raise SessionRecoverySafetyError(
                f"Refusing to overwrite the existing recovery output ({size} bytes): {output}. "
                "Choose a new or empty output path."
            )
    for suffix in SIDECAR_SUFFIXES:
        candidate = _sidecar_path(output, suffix)
        if os.path.lexists(candidate):
            raise SessionRecoverySafetyError(
                f"Refusing to write next to a stale recovery sidecar: {candidate}")
    return output


def inspect_damaged_state_db(source, *, probe_rows: int = 1_000,
                             work_dir: Optional[Path] = None) -> dict[str, Any]:
    """Inspect a damaged state DB **without** opening or modifying the source.

    Hashes the main file and every sidecar before and after, copies the bundle into a disposable
    work directory, and reports the header verdict (works even when SQLite refuses the file), the
    per-canonical-table readable row counts, and which tables are salvageable or excluded.  Never
    writes to the source and never leaves a file beside it.
    """
    started = time.monotonic()
    source_path = _validate_source(Path(source))
    hashes_before = _bundle_hashes(source_path, what="inspect the source database")
    work_root = Path(work_dir).expanduser().resolve() if work_dir is not None else source_path.parent
    if not work_root.is_dir():
        raise SessionRecoverySafetyError(f"The inspection work directory is not a directory: {work_root}")
    disk_space = _disk_preflight(source_path, hashes_before, work_root, None)
    snapshot_dir = Path(tempfile.mkdtemp(prefix="atlas-state-inspect-", dir=str(work_root)))
    try:
        snapshot, copied = _copy_source_bundle(source_path, snapshot_dir)
        hashes_during = _bundle_hashes(source_path, what="verify the source database")
        report = _inspect_snapshot(snapshot, probe_rows=int(probe_rows))
        report.update(
            operation="inspect", wrote=False, source=str(source_path),
            source_size_bytes=int(hashes_before.get("main", {}).get("size", 0)),
            source_hashes=hashes_before,
            source_hashes_after=_bundle_hashes(source_path, what="verify the source database"),
            source_bundle=copied, probe_rows=int(probe_rows), disk_space=disk_space,
            source_holders=_source_holder_check(source_path),
        )
        report["source_unchanged"] = hashes_during == hashes_before == report["source_hashes_after"]
        if not report["source_unchanged"]:
            report.setdefault("errors", []).append("the source database bundle changed during inspection")
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        return report
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)


def _copy_messages(source: sqlite3.Connection, destination: sqlite3.Connection, *, chunk_size: int,
                   lost_found: _LostAndFound, report: dict[str, Any],
                   inspection: dict[str, Any]) -> dict[str, Any]:
    """Copy messages with row validation; unmappable rows land in ``lost_and_found``."""
    try:
        source_rows: Optional[int] = _count_rows(source, "messages")
    except sqlite3.DatabaseError:
        source_rows = inspection.get("tables", {}).get("messages", {}).get("rows")
    columns = _compatible_columns(source, destination, "messages")
    result: dict[str, Any] = {
        "source_rows": source_rows, "copied_rows": 0, "lost_rows": 0, "rejected_rows": 0,
        "source_columns": _table_columns(source, "messages"), "columns": columns,
        "status": None, "error": None, "reconstructed_sessions": [], "orphan_sessions": {},
    }
    report["messages"] = result
    if not columns:
        result["status"] = "missing"
        return result
    quoted, placeholders = _quoted_columns(columns)
    insert_sql = f"INSERT INTO {_quote('messages')} ({quoted}) VALUES ({placeholders})"
    known_sessions = {str(row[0]) for row in destination.execute("SELECT id FROM sessions").fetchall()}
    orphans: dict[str, list[Any]] = {}

    def _note_orphan(session_id: str, timestamp: Any) -> None:
        record = orphans.setdefault(session_id, [timestamp, 0])
        if record[0] is None and timestamp is not None:
            record[0] = timestamp
        record[1] += 1

    def _ensure_session(session_id: str) -> bool:
        if session_id in known_sessions:
            return True
        record = orphans.get(session_id) or [None, 1]
        sequence = len(result["reconstructed_sessions"]) + 1
        try:
            _placeholder_session(destination, session_id, first_timestamp=record[0],
                                 message_count=int(record[1]), sequence=sequence)
        except sqlite3.DatabaseError as exc:
            lost_found.record("messages", (), None,
                              f"no placeholder session could be rebuilt for {session_id!r}: {exc}")
            return False
        known_sessions.add(session_id)
        result["reconstructed_sessions"].append(session_id)
        return True

    def _handle(row: tuple, rowid: Optional[int]) -> str:
        values = dict(zip(columns, row))
        reason = _validate_message_row(row, columns)
        if reason is not None:
            lost_found.record("messages", row, columns, reason, rowid=rowid)
            return "lost"
        session_id = values["session_id"]
        if session_id not in known_sessions:
            _note_orphan(session_id, values.get("timestamp"))
            if not _ensure_session(session_id):
                lost_found.record("messages", row, columns,
                                  f"no session row for {session_id!r} and no placeholder could be created",
                                  rowid=rowid)
                return "lost"
        try:
            with _immediate(destination):
                destination.execute(insert_sql, row)
        except sqlite3.IntegrityError as exc:
            lost_found.record("messages", row, columns, f"destination rejected row: {exc}", rowid=rowid)
            return "rejected"
        return "copied"

    failure: Optional[sqlite3.DatabaseError] = None
    try:
        cursor = source.execute(f"SELECT {quoted} FROM {_quote('messages')}")
        while True:
            fetched = cursor.fetchmany(chunk_size)
            if not fetched:
                break
            rows = [tuple(row) for row in fetched]
            batch: list[tuple] = []
            for row in rows:
                values = dict(zip(columns, row))
                reason = _validate_message_row(row, columns)
                if reason is not None:
                    lost_found.record("messages", row, columns, reason)
                    result["lost_rows"] += 1
                    continue
                session_id = values["session_id"]
                if session_id not in known_sessions:
                    _note_orphan(session_id, values.get("timestamp"))
                    if not _ensure_session(session_id):
                        lost_found.record("messages", row, columns,
                                          f"no session row for {session_id!r} and no placeholder could be created")
                        result["lost_rows"] += 1
                        continue
                batch.append(row)
            inserted = _bulk_insert(
                destination, "messages", columns, batch,
                lost_found=lambda row, _rowid, reason: lost_found.record("messages", row, columns, reason),
            )
            result["copied_rows"] += inserted["copied"]
            result["rejected_rows"] += inserted["rejected_rows"]
    except sqlite3.DatabaseError as exc:
        failure = exc
    if failure is None:
        total = result["copied_rows"] + result["lost_rows"] + result["rejected_rows"]
        if source_rows is None or total == source_rows:
            result["status"] = "complete"
        else:
            result["status"] = "partial"
            result["error"] = f"handled {total} of {source_rows} source rows"
    else:
        # Damaged messages b-tree: rowid-range salvage for whatever remains readable.
        result["straight_copy_error"] = str(failure)
        try:
            with _immediate(destination):
                destination.execute(f"DELETE FROM {_quote('messages')}")
        except sqlite3.DatabaseError:  # pragma: no cover
            pass
        result["copied_rows"] = result["lost_rows"] = result["rejected_rows"] = 0
        salvage = _salvage_by_rowid(source, "messages", columns, chunk_size=chunk_size, handle=_handle)
        result.update(salvage)
        result["status"] = salvage.get("status")
        result["error"] = salvage.get("error")
    result["orphan_sessions"] = {
        session_id: {"first_timestamp": record[0], "message_rows": int(record[1])}
        for session_id, record in orphans.items()
    }
    # Placeholder rows were inserted when the first orphan message arrived; settle their counters.
    for session_id in result["reconstructed_sessions"]:
        try:
            actual = int(destination.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0])
            with _immediate(destination):
                destination.execute("UPDATE sessions SET message_count = ? WHERE id = ?", (actual, session_id))
        except sqlite3.DatabaseError as exc:  # pragma: no cover - defensive
            logger.warning("Could not settle the message count of recovered session %s: %s", session_id, exc)
    return result


def _placeholder_session(destination: sqlite3.Connection, session_id: str, *, first_timestamp: Optional[float],
                         message_count: int, sequence: int) -> None:
    """Insert a minimal placeholder session so orphaned messages keep a parent row."""
    columns = set(_table_columns(destination, "sessions"))
    values: dict[str, Any] = {
        "id": session_id,
        "source": "recovered",
        "started_at": float(first_timestamp) if first_timestamp is not None else 0.0,
        "title": _PLACEHOLDER_TITLE.format(n=sequence),
        "message_count": int(message_count),
    }
    usable = [column for column in values if column in columns]
    quoted, placeholders = _quoted_columns(usable)
    with _immediate(destination):
        destination.execute(
            f"INSERT INTO {_quote('sessions')} ({quoted}) VALUES ({placeholders})",
            [values[column] for column in usable],
        )


def recover_damaged_state_db(source, output, *, inspect_only: bool = False,
                             include_lost_and_found: bool = True, work_dir: Optional[Path] = None,
                             chunk_size: int = DEFAULT_CHUNK_SIZE, probe_rows: int = 1_000) -> dict[str, Any]:
    """Salvage the canonical conversation of a damaged state DB into the **new** file *output*.

    ``inspect_only`` returns :func:`inspect_damaged_state_db`'s report and writes nothing.  Otherwise
    the source bundle is snapshotted into a disposable work directory (the source is never opened by
    SQLite), canonical tables are copied in validated chunks into a fresh canonical destination,
    runtime/authority tables are inventoried and excluded, rows with no session/role shape land in
    the destination's ``lost_and_found`` table (when ``include_lost_and_found``), the destination's
    real ``SessionDB`` open rebuilds the FTS indexes, and the result is verified.
    """
    if inspect_only:
        report = inspect_damaged_state_db(source, probe_rows=probe_rows, work_dir=work_dir)
        report["operation"] = "recover-inspect"
        return report
    if int(chunk_size) <= 0:
        raise SessionRecoverySafetyError("chunk_size must be greater than zero")
    started = time.monotonic()
    source_path = _validate_source(Path(source))
    output_path = _validate_output(Path(output), source_path)
    holder_state = _source_holder_check(source_path)
    if holder_state["concrete"]:
        details = ", ".join(f"pid {entry['pid']} ({entry['target']})" for entry in holder_state["concrete"][:5])
        raise SessionRecoverySafetyError(
            f"Refusing to recover from a live database: it is still open by {details}. Stop every process "
            "using this store (gateway, desktop, cron) and retry, or point --source at a snapshot copy.")
    hashes_before = _bundle_hashes(source_path, what="inspect the source database")
    work_root = Path(work_dir).expanduser().resolve() if work_dir is not None else output_path.parent
    if not work_root.is_dir():
        raise SessionRecoverySafetyError(f"The recovery work directory is not a directory: {work_root}")
    disk_space = _disk_preflight(source_path, hashes_before, work_root, output_path.parent)
    snapshot_dir = Path(tempfile.mkdtemp(prefix="atlas-state-recovery-", dir=str(work_root)))
    destination_conn: Optional[sqlite3.Connection] = None
    source_conn: Optional[sqlite3.Connection] = None
    try:
        snapshot, copied = _copy_source_bundle(source_path, snapshot_dir)
        hashes_during = _bundle_hashes(source_path, what="verify the source database")
        if hashes_during != hashes_before:
            raise SessionRecoverySafetyError(
                "The source database bundle changed while it was being copied. Stop every process using "
                "this store and retry, or point --source at an immutable snapshot copy."
            )
        source_conn = _connect(snapshot, timeout=1.0)
        inspection = _inspect_snapshot(snapshot, probe_rows=int(probe_rows))
        if not inspection.get("recoverable"):
            reasons = "; ".join(inspection.get("errors") or ["unknown source error"])
            raise SessionRecoverySourceError(
                f"The canonical conversation tables are not readable ({reasons}). Inspect-only still "
                "reports what survives; nothing was written."
            )
        source_conn.execute("PRAGMA writable_schema=ON")
        _create_destination(output_path)
        destination_conn = sqlite3.connect(str(output_path), isolation_level=None, timeout=5.0)
        destination_conn.execute("PRAGMA foreign_keys=OFF")
        lost_found = _LostAndFound(destination_conn, enabled=bool(include_lost_and_found))
        copy_report: dict[str, dict[str, Any]] = {}
        source_counts: dict[str, Optional[int]] = {
            table: inspection["tables"].get(table, {}).get("rows") for table in COPY_TABLES
        }
        for table in COPY_TABLES:
            if table == "messages":
                _copy_messages(source_conn, destination_conn, chunk_size=int(chunk_size),
                               lost_found=lost_found, report=copy_report, inspection=inspection)
                continue
            where = None
            rows = source_counts.get(table)
            if table == STATE_META_TABLE:
                where = _generated_meta_filter()
                try:
                    rows = int(source_conn.execute(
                        f"SELECT COUNT(*) FROM {_quote(table)} WHERE {where[0]}", where[1]).fetchone()[0])
                except sqlite3.DatabaseError:
                    rows = None
            copy_report[table] = _copy_table(
                source_conn, destination_conn, table, chunk_size=int(chunk_size),
                lost_found=(lambda row, rowid, reason: lost_found.record(table, row, None, reason, rowid=rowid)),
                validate=_validate_session_row if table == "sessions" else None,
                where=where, source_rows=rows,
            )
        routed_rows = int(copy_report.get("sessions", {}).get("lost_rows") or 0) + int(
            copy_report.get("sessions", {}).get("rejected_rows") or 0)
        regenerated = _regenerate_derived_indexes(destination_conn)
        reconciliation = _reconcile_references(destination_conn)
        destination_conn.close()
        destination_conn = None
        source_conn.close()
        source_conn = None
        fts_rebuild = _open_destination_fts(output_path)
        _checkpoint_truncate(output_path)
        output_hashes = _bundle_hashes(output_path, what="hash the recovered output")
        expected: dict[str, Optional[int]] = {}
        reconstructed = list(copy_report["messages"].get("reconstructed_sessions") or [])
        for table in CANONICAL_TABLES:
            entry = copy_report.get(table, {})
            if table == "messages":
                routed = int(entry.get("lost_rows") or 0) + int(entry.get("rejected_rows") or 0)
                expected[table] = None if routed or entry.get("status") != "complete" else source_counts.get(table)
                continue
            if entry.get("status") != "complete":
                expected[table] = None
                continue
            base = source_counts.get(table)
            expected[table] = (base + len(reconstructed)) if (table == "sessions" and base is not None) else base
        verification = _verify_destination(output_path, expected=expected, copy_report=copy_report)
        source_hashes_after = _bundle_hashes(source_path, what="verify the source database")
        source_unchanged = hashes_before == source_hashes_after
        if not source_unchanged:
            verification["errors"].append("the source database bundle changed during recovery")
            verification["healthy"] = verification["complete"] = False
        if fts_rebuild.get("index_probe") not in (None, "ok"):
            verification["errors"].append(f"FTS index probe failed: {fts_rebuild.get('index_probe')}")
            verification["healthy"] = verification["complete"] = False
        lost_and_found_rows = 0
        if include_lost_and_found:
            with contextlib.suppress(sqlite3.Error, OSError):
                with contextlib.closing(_connect(output_path, read_only=True, timeout=5.0)) as probe_conn:
                    lost_and_found_rows = _count_rows(probe_conn, LOST_AND_FOUND_TABLE)
        output_main = output_hashes.get("main", {})
        runtime_state = {
            "policy": "transcript-only; runtime/authority ledger excluded; never installed over a live store",
            "excluded_tables": {
                table: {
                    "present": bool(inspection["tables"].get(table, {}).get("present", False)),
                    "rows": inspection["tables"].get(table, {}).get("rows"),
                    "copied": False,
                    "category": _EXCLUDED_CATEGORIES[table],
                }
                for table in (*RUNTIME_EXCLUDED_TABLES, *DERIVED_EXCLUDED_TABLES)
            },
        }
        return {
            "operation": "recover",
            "source": str(source_path),
            "output": str(output_path),
            "wrote": True,
            "installed": False,
            "source_size_bytes": int(hashes_before.get("main", {}).get("size", 0)),
            "source_hashes_before": hashes_before,
            "source_hashes_after": source_hashes_after,
            "source_unchanged": source_unchanged,
            "source_bundle": copied,
            "source_holders": holder_state,
            "header": inspection.get("header"),
            "inspection": {
                "journal_mode": inspection.get("journal_mode"),
                "sqlite_master": inspection.get("sqlite_master"),
                "tables": inspection.get("tables", {}),
                "integrity_check": inspection.get("integrity_check"),
                "quick_check": inspection.get("quick_check"),
                "errors": inspection.get("errors", []),
                "warnings": inspection.get("warnings", []),
                "salvageable_tables": inspection.get("salvageable_tables", []),
            },
            "disk_space": disk_space,
            "copy": copy_report,
            "excluded_tables": inspection.get("excluded_tables", {}),
            "runtime_state": runtime_state,
            "lost_and_found": {
                "enabled": bool(include_lost_and_found), "table": LOST_AND_FOUND_TABLE,
                "rows": int(lost_and_found_rows), "routed_rows": int(routed_rows),
            },
            "reconciliation": reconciliation,
            "derived": {
                "regenerated_indexes": regenerated,
                "fts_tables": ["messages_fts", "messages_fts_trigram"],
            },
            "fts_rebuild": fts_rebuild,
            "verification": verification,
            "output_sha256": output_main.get("sha256"),
            "output_size_bytes": int(output_main.get("size", 0)),
            "output_hashes": output_hashes,
            "verified": bool(verification.get("healthy") and source_unchanged),
            "complete": bool(verification.get("complete") and source_unchanged),
            "partial": bool(verification.get("loss_detected")),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        if destination_conn is not None:
            with contextlib.suppress(sqlite3.Error):
                destination_conn.close()
        if source_conn is not None:
            with contextlib.suppress(sqlite3.Error):
                source_conn.close()
        shutil.rmtree(snapshot_dir, ignore_errors=True)
