"""Physical admin for one Atlas ``state.db``: atomic backup/restore, journal governance, VACUUM blockers.

Everything here operates on **one** state database and never invents a second store:

* :func:`backup_state_db` takes a consistent snapshot with SQLite's online backup API (committed WAL
  frames are folded into the image, no sidecar is published), normalizes the image to a single
  self-contained file, verifies it, fsyncs it, and publishes it with one atomic ``os.replace``.  The
  destination must be new unless an explicit rotation retention is requested.
* :func:`verify_state_backup` is a read-only verdict: header magic, ``PRAGMA integrity_check``,
  canonical table presence and row counts.  It never mutates the artifact.
* :func:`restore_state_db` verifies the artifact first, requires a provably quiet target (no tracked
  connection in this process, no in-process store generation, no foreign holder), keeps a
  pre-restore snapshot of the target, retires stale ``-wal``/``-shm``/``-journal`` with that
  snapshot, and publishes the new file with one atomic ``os.replace``: the target is either the old
  complete file or the new complete file, never a partial one.  It then reopens the target and
  validates the canonical schema (and rolls the pre-restore image back if validation fails).
* :func:`vacuum_blockers` explains why a VACUUM cannot run (holders, journal mode, sidecars, disk
  headroom, write locks) without rewriting anything; :func:`optimize_state_db` refuses with those
  blockers instead of failing halfway through a rewrite.
* :func:`journal_mode_governance` reports the on-disk mode against the Atlas WAL policy and
  :func:`set_journal_mode` performs one explicit, offline conversion between the only two allowed
  modes (``wal`` / ``delete``), restoring the WAL companions afterwards.

Crash-safety and data-safety invariants are asserted by ``tests/storage/test_hpack13_14_*.py`` on
real SQLite files (disk-headroom checks are patched at the helper boundary, never by exhausting a
volume).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("atlas_state")

__all__ = [
    "StateAdminRefusedError",
    "StateBackupError",
    "StateBackupSafetyError",
    "StateBackupVerifyError",
    "StateRestoreRefusedError",
    "backup_state_db",
    "journal_mode_governance",
    "optimize_state_db",
    "restore_state_db",
    "set_journal_mode",
    "vacuum_blockers",
    "verify_state_backup",
]

SQLITE_HEADER = b"SQLite format 3\x00"
SQLITE_HEADER_BYTES = 100
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

_HASH_CHUNK_BYTES = 1024 * 1024
_CANONICAL_TABLES = (
    "sessions", "messages", "system_prompts", "session_model_usage", "session_events", "state_meta",
    "schema_version",
)
_REQUIRED_TABLES = ("sessions", "messages")
_ALLOWED_JOURNAL_MODES = ("wal", "delete")
JOURNAL_MODE_POLICY = "database.journal_mode (config; default wal)"

# Above this size ``PRAGMA integrity_check`` (a full b-tree walk) is replaced by a bounded structural
# probe: verifying a multi-GB backup must not peg a CPU for minutes.
DEFAULT_INTEGRITY_CHECK_MAX_BYTES = 2 << 30

#: VACUUM rewrites every page through a temporary image: require the copy plus a reserve.
_VACUUM_SPACE_FACTOR = 2
_MIN_VACUUM_HEADROOM_BYTES = 32 * 1024 * 1024
_MIN_VACUUM_HEADROOM_FRACTION = 0.05

_RESTORE_STAGING_PREFIX = ".restore-staging-"
_PRE_RESTORE_MARKER = ".pre-restore-"


class StateBackupError(RuntimeError):
    """Base class for physical admin failures (the message is the operator-facing reason)."""


class StateBackupSafetyError(StateBackupError):
    """A path/rotation refusal: the destination is not a safe, new publish target."""


class StateBackupVerifyError(StateBackupError):
    """The produced or supplied backup artifact did not verify."""


class StateRestoreRefusedError(StateBackupError):
    """A restore refusal; :attr:`reason` names the class (``live_db``/``invalid_backup``/``same_path``/...)."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class StateAdminRefusedError(StateBackupError):
    """A journal-mode or optimize refusal; :attr:`reason` names the class."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


# ── Small path/IO helpers ─────────────────────────────────────────────────────────────────────

def _sidecar_path(db_path: Path, suffix: str) -> Path:
    return db_path if not suffix else db_path.with_name(db_path.name + suffix)


def _resolved_path(path: Path) -> Path:
    """Resolve a not-yet-created path without requiring the leaf to exist."""
    expanded = Path(path).expanduser()
    parent = expanded.parent
    if not parent.exists() or not parent.is_dir():
        raise StateBackupSafetyError(f"The target directory does not exist: {parent}")
    return parent.resolve() / expanded.name


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_if_offline(path: Path) -> Optional[str]:
    """sha256 of *path*, or ``None`` when this process holds a live connection to it (raw reads are unsafe)."""
    from atlas.engine.state.sqlite_safe_read import LiveConnectionError, offline_file_access

    try:
        with offline_file_access(path, what="hash the backup artifact"):
            return _file_sha256(path)
    except (LiveConnectionError, OSError):
        return None


def _free_disk_bytes(path: Path) -> int:
    """Free bytes on the volume holding *path* (patchable in tests: no real exhaustion needed)."""
    return int(shutil.disk_usage(path).free)


def _fsync_file(path: Path) -> None:
    """Flush one file we own to stable storage (never used on a live database)."""
    try:
        with open(path, "rb+") as handle:
            os.fsync(handle.fileno())
    except OSError as exc:  # pragma: no cover - fsync support varies by filesystem
        logger.debug("Could not fsync %s: %s", path, exc)


def _fsync_dir(path: Path) -> bool:
    """Best-effort directory fsync (POSIX only; Windows has no directory descriptor to flush)."""
    if os.name == "nt":
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        os.fsync(fd)
        return True
    finally:
        os.close(fd)


def _raw_header(path: Path, *, length: int = SQLITE_HEADER_BYTES) -> Optional[bytes]:
    """Lock-safe pre-open header read; ``None`` when this process holds a live connection (never forced)."""
    from atlas.engine.state.sqlite_safe_read import read_header_bytes_preopen

    return read_header_bytes_preopen(path, length=length)


def _header_journal_mode(path: Path) -> Optional[str]:
    """Journal mode straight from the file header (bytes 18/19), no connection."""
    header = _raw_header(path, length=20)
    if not header or len(header) < 20 or header[:16] != SQLITE_HEADER:
        return None
    return {1: "delete", 2: "wal"}.get(int(header[18]), f"unknown({header[18]})")


def _header_valid(path: Path) -> tuple[bool, Optional[bytes]]:
    header = _raw_header(path)
    return (bool(header) and header[:16] == SQLITE_HEADER), header


def _connect_read_only(path: Path, *, timeout: float = 5.0) -> sqlite3.Connection:
    """Tracked ``mode=ro`` connection (never creates, migrates or repairs the file)."""
    from atlas.engine.state.atlas_state_holders import read_only_db_uri
    from atlas.engine.state.sqlite_safe_read import connect_tracked

    return connect_tracked(read_only_db_uri(path), uri=True, timeout=timeout, tracking_path=path)


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]
    except sqlite3.DatabaseError:
        return []


def _count_rows(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def _canonical_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in _CANONICAL_TABLES:
        if not _table_columns(conn, table):
            continue
        try:
            counts[table] = _count_rows(conn, table)
        except sqlite3.DatabaseError:
            continue
    return counts


def _readonly_journal_mode(path: Path) -> Optional[str]:
    """On-disk journal mode through one short-lived read-only connection; ``None`` when unreadable."""
    try:
        with contextlib.closing(_connect_read_only(path, timeout=2.0)) as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
    except (sqlite3.Error, OSError):
        return None
    return str(row[0]).strip().lower() if row and row[0] is not None else None


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")


# ── Backup verification ──────────────────────────────────────────────────────────────────────

def verify_state_backup(path, *, max_bytes: int = DEFAULT_INTEGRITY_CHECK_MAX_BYTES) -> dict[str, Any]:
    """Read-only verdict on one backup artifact: header, ``integrity_check``, canonical tables, counts.

    Never mutates the file (so its sha256 is stable across calls).  A file larger than *max_bytes*
    gets the bounded structural probe instead of the full b-tree walk.
    """
    backup = Path(path).expanduser()
    result: dict[str, Any] = {
        "path": str(backup), "exists": False, "size_bytes": 0, "sha256": None, "header": None,
        "valid": False, "journal_mode": None, "integrity_check": None, "tables": {}, "counts": {},
        "required_tables_present": False, "errors": [], "mutated": False,
        "integrity_probe": "integrity_check",
    }
    try:
        stat = backup.stat()
    except OSError as exc:
        result["errors"].append(f"not found: {backup} ({exc})")
        return result
    if not backup.is_file():
        result["errors"].append(f"not a regular file: {backup}")
        return result
    result["exists"], result["size_bytes"] = True, int(stat.st_size)
    if stat.st_size < SQLITE_HEADER_BYTES:
        result["errors"].append(f"too small ({stat.st_size} bytes) to be a SQLite database")
        return result
    valid_header, header = _header_valid(backup)
    result["header"] = {"magic_ok": valid_header}
    if not valid_header:
        result["errors"].append("missing the SQLite header magic")
        result["sha256"] = _hash_if_offline(backup)
        return result
    result["sha256"] = _hash_if_offline(backup)
    result["journal_mode"] = _header_journal_mode(backup)
    try:
        conn = _connect_read_only(backup, timeout=5.0)
    except (sqlite3.Error, OSError) as exc:
        result["errors"].append(f"cannot open the backup read-only: {exc}")
        return result
    try:
        try:
            conn.execute("PRAGMA schema_version").fetchone()
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        except sqlite3.DatabaseError as exc:
            result["errors"].append(f"schema probe failed: {exc}")
            return result
        if max_bytes > 0 and stat.st_size > max_bytes:
            result["integrity_probe"] = "structural_probe"
            try:
                result["integrity_check"] = [
                    str(row[0]) for row in conn.execute("PRAGMA quick_check(1)").fetchall()][:5]
            except sqlite3.DatabaseError as exc:
                result["integrity_check"] = None
                result["errors"].append(f"quick_check: {exc}")
        else:
            try:
                result["integrity_check"] = [
                    str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()][:20]
            except sqlite3.DatabaseError as exc:
                result["integrity_check"] = None
                result["errors"].append(f"integrity_check: {exc}")
        if result["integrity_check"] != ["ok"] and result["integrity_probe"] == "integrity_check":
            result["errors"].append("PRAGMA integrity_check did not return exactly 'ok'")
        for table in _CANONICAL_TABLES:
            present = bool(_table_columns(conn, table))
            result["tables"][table] = present
            if present:
                try:
                    result["counts"][table] = _count_rows(conn, table)
                except sqlite3.DatabaseError as exc:
                    result["errors"].append(f"{table} count: {exc}")
                    result["tables"][table] = False
        result["required_tables_present"] = all(result["tables"].get(name) for name in _REQUIRED_TABLES)
        if not result["required_tables_present"]:
            result["errors"].append(
                "required canonical tables are missing: "
                + ", ".join(name for name in _REQUIRED_TABLES if not result["tables"].get(name)))
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
    result["valid"] = not result["errors"]
    return result


# ── Backup ──────────────────────────────────────────────────────────────────────────────────

def _source_identity(source: Path) -> dict[str, Any]:
    """Best-effort identity/generation of the live source (no bytes are read from the DB itself)."""
    identity: dict[str, Any] = {"path": str(source)}
    try:
        stat = source.stat()
        identity.update(size_bytes=int(stat.st_size), mtime_ns=int(stat.st_mtime_ns),
                        device=int(getattr(stat, "st_dev", 0) or 0), inode=int(getattr(stat, "st_ino", 0) or 0))
    except OSError as exc:
        identity["error"] = str(exc)
    identity["journal_mode"] = _header_journal_mode(source)
    sidecars = []
    for suffix in SIDECAR_SUFFIXES:
        member = _sidecar_path(source, suffix)
        with contextlib.suppress(OSError):
            if member.is_file():
                sidecars.append({"suffix": suffix, "size_bytes": int(member.stat().st_size)})
    identity["sidecars"] = sidecars
    return identity


def _snapshot_to_staging(source: Path, staging: Path, *, timeout_seconds: float) -> None:
    """One consistent copy through the state store's shared online-backup snapshot helper.

    ``snapshot_state_db`` opens the source **read-only** (a backup never takes a write lock or replays
    a hot journal on the live file) and folds committed WAL frames into the staging image.
    """
    from atlas.engine.state.atlas_state_repair import snapshot_state_db

    try:
        snapshot_state_db(source, staging, timeout_seconds=timeout_seconds)
    except (sqlite3.Error, OSError, TimeoutError, RuntimeError) as exc:
        raise StateBackupError(f"Could not take a consistent snapshot of {source}: {exc}") from exc


def _normalize_snapshot_journal(staging: Path) -> dict[str, Any]:
    """Make the snapshot a single self-contained rollback-journal file (no -wal/-shm published)."""
    result: dict[str, Any] = {"before": None, "after": None, "sidecars_removed": []}
    try:
        conn = sqlite3.connect(str(staging), isolation_level=None, timeout=5.0)
    except sqlite3.Error as exc:  # pragma: no cover - the snapshot was just written
        result["error"] = str(exc)
        return result
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        result["before"] = str(row[0]).strip().lower() if row and row[0] is not None else None
        if result["before"] != "delete":
            row = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
            result["after"] = str(row[0]).strip().lower() if row and row[0] is not None else None
        else:
            result["after"] = result["before"]
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        result["error"] = str(exc)
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(staging) + suffix)
        with contextlib.suppress(OSError):
            if sidecar.exists():
                sidecar.unlink()
                result["sidecars_removed"].append(sidecar.name)
    return result


def _rotation_paths(destination: Path) -> list[Path]:
    pattern = f"{destination.name}.*.bak"
    try:
        members = [candidate for candidate in destination.parent.glob(pattern) if candidate.is_file()]
    except OSError:
        return []
    return sorted(members, key=lambda candidate: candidate.name, reverse=True)


def _rotate_destination(destination: Path, *, keep: int) -> Optional[Path]:
    """Move an existing destination aside under a timestamped ``.bak`` name; prune older rotations."""
    retained = destination.with_name(f"{destination.name}.{_now_stamp()}.bak")
    sequence = 0
    while retained.exists():
        sequence += 1
        retained = destination.with_name(f"{destination.name}.{_now_stamp()}-{sequence}.bak")
    try:
        os.replace(destination, retained)
    except OSError as exc:
        raise StateBackupSafetyError(f"Could not rotate the existing backup {destination}: {exc}") from exc
    for stale in _rotation_paths(destination)[max(1, int(keep)):]:
        with contextlib.suppress(OSError):
            stale.unlink()
    return retained


def backup_state_db(db_path, dest, *, verify: bool = True, rotate_keep: int = 0,
                    timeout_seconds: float = 10.0) -> dict[str, Any]:
    """Publish one consistent snapshot of ``db_path`` at the **new** path *dest*.

    Main DB only: SQLite's online backup API folds committed WAL frames into the image and nothing
    is copied from ``-wal``/``-shm``; the image is then normalized to ``journal_mode=delete`` so the
    artifact is one self-contained file (a replayed hot rollback journal is applied by SQLite itself
    when the source is read).  The staging file is fsynced and verified (``PRAGMA integrity_check``
    on a fresh read-only connection) before one atomic ``os.replace`` publishes it, so a crash
    leaves either no destination or a complete one.  An existing destination is refused unless
    ``rotate_keep >= 1``, which rotates it aside and retains that many rotations.
    """
    started = time.monotonic()
    try:
        source = Path(db_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StateBackupSafetyError(f"The backup source does not exist: {db_path} ({exc})") from exc
    if not source.is_file():
        raise StateBackupSafetyError(f"The backup source is not a file: {source}")
    destination = _resolved_path(Path(dest))
    protected = {_sidecar_path(source, suffix).resolve() for suffix in ("", *SIDECAR_SUFFIXES)}
    if destination in protected:
        raise StateBackupSafetyError(
            "The backup destination must not be the source database or one of its journal sidecars.")
    protected_dest = {_sidecar_path(destination, suffix).resolve() for suffix in ("", *SIDECAR_SUFFIXES)}
    if source.resolve() in protected_dest or any(
            _sidecar_path(source, suffix).resolve() in protected_dest for suffix in SIDECAR_SUFFIXES):
        raise StateBackupSafetyError("The backup source and destination overlap.")
    if os.path.islink(destination):
        raise StateBackupSafetyError(f"Refusing to publish the backup through a symlink: {destination}")
    rotated: Optional[Path] = None
    if os.path.lexists(destination):
        if destination.is_dir():
            raise StateBackupSafetyError(f"The backup destination is a directory: {destination}")
        if int(rotate_keep) <= 0:
            raise StateBackupSafetyError(
                f"Refusing to overwrite the existing backup: {destination}. "
                "Pass rotate_keep >= 1 to rotate it aside with retention.")
        rotated = _rotate_destination(destination, keep=int(rotate_keep))
    source_identity = _source_identity(source)
    staging = destination.with_name(f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        if os.path.lexists(staging):  # pragma: no cover - uuid makes this practically impossible
            raise StateBackupSafetyError(f"Refusing to reuse an existing staging file: {staging}")
        _snapshot_to_staging(source, staging, timeout_seconds=timeout_seconds)
        journal_normalization = _normalize_snapshot_journal(staging)
        _fsync_file(staging)  # durable only after the last write to the staging image
        verify_report: Optional[dict[str, Any]] = None
        if verify:
            verify_report = verify_state_backup(staging)
            if not verify_report["valid"]:
                raise StateBackupVerifyError(
                    "The produced backup did not verify: " + "; ".join(verify_report["errors"]))
            if verify_report["sha256"] is None:
                _fsync_file(staging)
                verify_report["sha256"] = _file_sha256(staging)
        os.replace(staging, destination)
        fsynced = _fsync_dir(destination.parent)
        counts = (verify_report or {}).get("counts") or _counts_from_artifact(destination)
        manifest = {
            "operation": "backup",
            "source": str(source),
            "destination": str(destination),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_identity": source_identity,
            "size_bytes": int(destination.stat().st_size),
            "sha256": _hash_if_offline(destination) or _file_sha256(destination),
            "journal_mode": _header_journal_mode(destination),
            "journal_normalization": journal_normalization,
            "integrity_check": (verify_report or {}).get("integrity_check"),
            "integrity_probe": (verify_report or {}).get("integrity_probe"),
            "table_counts": counts,
            "rotated_previous": str(rotated) if rotated is not None else None,
            "verified": bool(verify_report is None or verify_report.get("valid")),
            "sidecars_published": [],
            "fsynced_directory": fsynced,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
        return manifest
    finally:
        with contextlib.suppress(OSError):
            if staging.exists():
                staging.unlink()
        for suffix in SIDECAR_SUFFIXES:
            with contextlib.suppress(OSError):
                _sidecar_path(staging, suffix).unlink(missing_ok=True)


def _counts_from_artifact(path: Path) -> dict[str, int]:
    try:
        with contextlib.closing(_connect_read_only(path)) as conn:
            return _canonical_counts(conn)
    except (sqlite3.Error, OSError):
        return {}


# ── Restore ─────────────────────────────────────────────────────────────────────────────────

def _holder_summary(db_path: Path) -> dict[str, Any]:
    """Every holder that makes an offline rewrite unsafe (in-process, in-process generation, foreign)."""
    from atlas.engine.state.atlas_state_holders import (
        foreign_state_db_holders, in_process_state_db_holders,
    )
    from atlas.engine.state.sqlite_safe_read import has_live_connection

    summary: dict[str, Any] = {
        "in_process_tracked_connection": bool(has_live_connection(db_path)),
        "in_process_generations": [],
        "foreign": [],
        "scan_incomplete": False,
    }
    with contextlib.suppress(Exception):
        summary["in_process_generations"] = [
            {"pid": int(pid), "detail": str(detail)}
            for pid, detail in in_process_state_db_holders(db_path)
        ]
    with contextlib.suppress(Exception):
        for pid, target in foreign_state_db_holders(db_path):
            if int(pid) <= 0:
                summary["scan_incomplete"] = True
                summary["foreign"].append({"pid": 0, "target": str(target), "unknown": True})
            else:
                summary["foreign"].append({"pid": int(pid), "target": str(target), "unknown": False})
    summary["any"] = bool(
        summary["in_process_tracked_connection"] or summary["in_process_generations"] or summary["foreign"])
    return summary


def _holder_refusal_text(db_path: Path, holders: dict[str, Any]) -> str:
    parts = [f"Refusing an offline rewrite of {db_path}: the database is still in use."]
    if holders.get("in_process_tracked_connection"):
        parts.append("  this process holds an open connection to it (close every SessionDB handle)")
    for entry in holders.get("in_process_generations") or []:
        parts.append(f"  this process still hosts a store generation: {entry.get('detail')}")
    for entry in holders.get("foreign") or []:
        if entry.get("unknown"):
            parts.append(f"  the holder scan could not prove the store is quiet: {entry.get('target')}")
        else:
            parts.append(f"  pid {entry.get('pid')} holds {entry.get('target')}")
    parts.append("Stop the gateway/desktop/cron writers, then retry.")
    return "\n".join(parts)


def _pre_restore_snapshot(target: Path) -> dict[str, Any]:
    """Copy the current target bundle aside (evidence for the rollback path)."""
    base = target.with_name(f"{target.name}{_PRE_RESTORE_MARKER}{_now_stamp()}")
    sequence = 0
    while os.path.lexists(base):
        sequence += 1
        base = target.with_name(f"{target.name}{_PRE_RESTORE_MARKER}{_now_stamp()}-{sequence}")
    members: list[dict[str, Any]] = []
    try:
        for suffix in ("", *SIDECAR_SUFFIXES):
            member = _sidecar_path(target, suffix)
            if not member.is_file():
                continue
            copy_target = _sidecar_path(base, suffix)
            shutil.copy2(member, copy_target)
            _fsync_file(copy_target)
            members.append({"suffix": suffix or "main", "path": str(copy_target),
                            "size_bytes": int(copy_target.stat().st_size)})
    except OSError as exc:
        for member in members:
            with contextlib.suppress(OSError):
                Path(member["path"]).unlink()
        raise StateRestoreRefusedError(
            f"Could not take a pre-restore snapshot of {target}: {exc}", reason="snapshot_failed") from exc
    _fsync_dir(base.parent)
    return {"path": str(base), "members": members}


def _retire_target_sidecars(target: Path, snapshot_base: Optional[Path]) -> tuple[list[str], Optional[str]]:
    """Retire every stale sidecar before a fresh main image is published over the target.

    With a pre-restore snapshot the sidecar is **copied into the snapshot** and only then removed from
    the target (copy+unlink rather than a rename, so a filesystem that refuses the replace does not cost
    the evidence).  A sidecar that cannot be retired makes the restore refuse: publishing a new main
    file beside a stale ``-wal`` would let SQLite replay a foreign generation over it.
    """
    retired: list[str] = []
    for suffix in SIDECAR_SUFFIXES:
        sidecar = _sidecar_path(target, suffix)
        if not os.path.lexists(sidecar):
            continue
        if snapshot_base is None:
            try:
                sidecar.unlink()
            except OSError as exc:
                return retired, f"could not remove stale sidecar {sidecar}: {exc}"
            retired.append(f"removed:{sidecar.name}")
            continue
        destination = _sidecar_path(snapshot_base, suffix)
        try:
            shutil.copy2(sidecar, destination)
            _fsync_file(destination)
            sidecar.unlink()
        except OSError as exc:
            return retired, f"could not retire stale sidecar {sidecar} into the pre-restore snapshot: {exc}"
        retired.append(f"retired:{sidecar.name}")
    return retired, None


def _exclusive_open_probe(db_path: Path) -> Optional[str]:
    """Prove no opener (even an untracked raw connection) holds the file; returns a reason or ``None``.

    The registry only knows connections opened through ``connect_tracked``, and on Windows the foreign
    holder scan cannot report this very process, so an untracked raw handle would otherwise surface as
    an opaque ``WinError 5`` from the publish step. ``locking_mode=EXCLUSIVE`` + ``BEGIN EXCLUSIVE`` on a
    zero-timeout connection detects such an opener up front; the rolled-back transaction writes nothing.
    """
    from atlas.engine.state.atlas_state_errors import is_sqlite_lock_error
    from atlas.engine.state.sqlite_safe_read import connect_tracked

    if not db_path.exists():
        return None
    try:
        conn = connect_tracked(db_path, tracking_path=db_path, timeout=0.0, isolation_level=None)
    except (sqlite3.Error, OSError) as exc:
        return f"cannot open it exclusively: {exc}"
    try:
        try:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("ROLLBACK")
            return None
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock_error(exc):
                return "another connection in this process still holds a lock on it"
            return f"exclusive probe failed: {exc}"
        except sqlite3.DatabaseError:
            return None  # unreadable with no holder is not a liveness signal
    finally:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.execute("PRAGMA locking_mode=NORMAL")
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.close()


def _restore_retired_sidecars(target: Path, snapshot: dict[str, Any], retired: list[str]) -> None:
    """Put sidecars this call successfully retired from the target back beside the still-old target."""
    for member in snapshot.get("members", []):
        if member["suffix"] == "main":
            continue
        if f"retired:{target.name}{member['suffix']}" not in retired:
            continue
        with contextlib.suppress(OSError):
            shutil.copy2(member["path"], _sidecar_path(target, member["suffix"]))


def _validate_restored(target: Path) -> dict[str, Any]:
    """Reopen the published target read-only and validate the canonical schema."""
    verification: dict[str, Any] = {
        "errors": [], "integrity_check": None, "schema_probe": None, "table_counts": {},
        "journal_mode": None, "schema_version": None, "canonical_schema": True,
    }
    try:
        conn = _connect_read_only(target, timeout=5.0)
    except (sqlite3.Error, OSError) as exc:
        verification["errors"].append(f"cannot reopen the restored target: {exc}")
        return verification
    try:
        try:
            verification["integrity_check"] = [
                str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()][:20]
        except sqlite3.DatabaseError as exc:
            verification["errors"].append(f"integrity_check: {exc}")
        if verification["integrity_check"] != ["ok"]:
            verification["errors"].append("PRAGMA integrity_check did not return exactly 'ok'")
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        verification["schema_version"] = int(row[0]) if row else None
        try:
            from atlas.engine.state.atlas_state_schema import schema_read_probe_statements

            for statement in schema_read_probe_statements():
                conn.execute(statement)
            verification["schema_probe"] = "ok"
        except sqlite3.DatabaseError as exc:
            verification["schema_probe"] = str(exc)
            verification["canonical_schema"] = False
            verification["errors"].append(f"canonical schema probe failed: {exc}")
        verification["table_counts"] = _canonical_counts(conn)
        verification["journal_mode"] = _readonly_journal_mode(target)
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
    verification["healthy"] = not verification["errors"]
    return verification


def _rollback_to_snapshot(target: Path, snapshot: dict[str, Any]) -> bool:
    """Republish the pre-restore main image (and its sidecars) after a failed validation."""
    main_member = next((member for member in snapshot.get("members", []) if member["suffix"] == "main"), None)
    if main_member is None:  # pragma: no cover - a snapshot always holds main
        return False
    staging = target.with_name(f"{target.name}{_RESTORE_STAGING_PREFIX}rollback-{uuid.uuid4().hex[:8]}")
    try:
        shutil.copy2(main_member["path"], staging)
        _fsync_file(staging)
        for suffix in SIDECAR_SUFFIXES:
            with contextlib.suppress(OSError):
                _sidecar_path(target, suffix).unlink(missing_ok=True)
        os.replace(staging, target)
        for member in snapshot["members"]:
            if member["suffix"] == "main":
                continue
            sidecar = _sidecar_path(target, member["suffix"])
            with contextlib.suppress(OSError):
                shutil.copy2(member["path"], sidecar)
        _fsync_dir(target.parent)
        return True
    except OSError as exc:
        logger.error("Could not roll %s back to %s: %s", target, snapshot["path"], exc)
        return False
    finally:
        with contextlib.suppress(OSError):
            if staging.exists():
                staging.unlink()


def restore_state_db(backup, db_path, *, force: bool = False) -> dict[str, Any]:
    """Restore one verified backup over ``db_path`` with atomic publication.

    Refuses (typed) a same-path restore, an invalid backup, and any target that is still in use:
    a tracked connection or store generation in this process, or a foreign holder.  ``force`` waives
    only an *incomplete* holder scan, never a holder the scan actually found.  When the target
    exists a pre-restore snapshot is always kept; stale sidecars are retired into it before the new
    file is published with one ``os.replace``.  The published target is reopened and validated
    against the canonical schema; a failed validation rolls the pre-restore snapshot back.
    """
    started = time.monotonic()
    try:
        artifact = Path(backup).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StateRestoreRefusedError(
            f"The backup to restore does not exist: {backup} ({exc})", reason="invalid_backup") from exc
    if not artifact.is_file():
        raise StateRestoreRefusedError(f"The backup is not a file: {artifact}", reason="invalid_backup")
    target = _resolved_path(Path(db_path))
    if target == artifact or target in {_sidecar_path(artifact, suffix).resolve() for suffix in SIDECAR_SUFFIXES}:
        raise StateRestoreRefusedError(
            "The restore target must be distinct from the backup artifact.", reason="same_path")
    verify_report = verify_state_backup(artifact)
    if not verify_report["valid"]:
        raise StateRestoreRefusedError(
            "The backup did not verify, so nothing was restored: " + "; ".join(verify_report["errors"]),
            reason="invalid_backup")
    holders = _holder_summary(target)
    foreign = holders.get("foreign") or []
    concrete = [entry for entry in foreign if not entry.get("unknown")]
    unknown = [entry for entry in foreign if entry.get("unknown")]
    blocked = bool(
        holders.get("in_process_tracked_connection") or holders.get("in_process_generations")
        or concrete or (unknown and not force)
    )
    if blocked:
        raise StateRestoreRefusedError(_holder_refusal_text(target, holders), reason="live_db")
    target_existed = bool(os.path.lexists(target))
    if target_existed:
        probe_error = _exclusive_open_probe(target)
        if probe_error is not None:
            raise StateRestoreRefusedError(
                f"Refusing to restore over {target}: {probe_error}. Close every connection to it and retry.",
                reason="live_db")
    pre_restore = _pre_restore_snapshot(target) if target_existed else None
    staging = target.with_name(f"{target.name}{_RESTORE_STAGING_PREFIX}{uuid.uuid4().hex[:8]}")
    try:
        if os.path.lexists(staging):  # pragma: no cover
            raise StateRestoreRefusedError(
                f"Refusing to reuse an existing restore staging file: {staging}", reason="staging_exists")
        try:
            shutil.copy2(artifact, staging)
            _fsync_file(staging)
        except OSError as exc:
            raise StateBackupError(f"Could not stage the restore of {artifact}: {exc}") from exc
        expected_sha = verify_report.get("sha256")
        if expected_sha is not None and _file_sha256(staging) != expected_sha:
            raise StateRestoreRefusedError(
                f"The backup artifact changed between verification and staging ({staging}); nothing was "
                "replaced.", reason="invalid_backup")
        retired, retirement_error = _retire_target_sidecars(
            target, Path(pre_restore["path"]) if pre_restore else None)
        if retirement_error is not None:
            if pre_restore is not None:
                _restore_retired_sidecars(target, pre_restore, retired)
            raise StateRestoreRefusedError(
                f"Refusing to restore over {target}: {retirement_error}. Nothing was replaced.",
                reason="sidecar_retirement")
        try:
            os.replace(staging, target)
        except PermissionError as exc:
            # Windows refuses the replace while ANY handle still owns the file, including a raw
            # connection the registry cannot see. The old main file is untouched: put the sidecars back.
            if pre_restore is not None:
                _restore_retired_sidecars(target, pre_restore, retired)
            raise StateRestoreRefusedError(
                f"Could not publish the restored database at {target}: {exc}. The target is either still "
                "open by a process this scan could not inspect, or protected by the filesystem; nothing "
                "was replaced.", reason="live_db") from exc
        except OSError as exc:
            if pre_restore is not None:
                _restore_retired_sidecars(target, pre_restore, retired)
            raise StateBackupError(f"Could not publish the restored database at {target}: {exc}") from exc
        fsynced = _fsync_dir(target.parent)
        verification = _validate_restored(target)
        rolled_back = False
        if not verification.get("healthy"):
            rolled_back = bool(pre_restore and _rollback_to_snapshot(target, pre_restore))
            raise StateRestoreRefusedError(
                "The restored database failed its reopen validation"
                + ("; the pre-restore snapshot was rolled back." if rolled_back else ".")
                + " " + "; ".join(verification["errors"]),
                reason="post_restore_validation",
            )
        return {
            "operation": "restore",
            "restored": True,
            "backup": str(artifact),
            "target": str(target),
            "backup_sha256": verify_report.get("sha256"),
            "target_sha256": _hash_if_offline(target),
            "pre_restore_snapshot": pre_restore,
            "retired_sidecars": retired,
            "fsynced_directory": fsynced,
            "verification": verification,
            "verified": bool(verification.get("healthy")),
            "force": bool(force),
            "rolled_back": rolled_back,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    finally:
        with contextlib.suppress(OSError):
            if staging.exists():
                staging.unlink()


# ── VACUUM blockers / optimize ──────────────────────────────────────────────────────────────

def _sidecar_report(db_path: Path) -> dict[str, Any]:
    members: dict[str, Any] = {}
    for suffix in SIDECAR_SUFFIXES:
        member = _sidecar_path(db_path, suffix)
        try:
            if member.is_file():
                members[suffix] = int(member.stat().st_size)
        except OSError:
            continue
    return members


def _write_lock_blocked(db_path: Path) -> Optional[bool]:
    """Best-effort zero-timeout ``BEGIN IMMEDIATE`` probe: True when another writer holds the store."""
    from atlas.engine.state.atlas_state_errors import is_sqlite_lock_error
    from atlas.engine.state.sqlite_safe_read import connect_tracked

    try:
        conn = connect_tracked(db_path, tracking_path=db_path, timeout=0.0, isolation_level=None)
    except (sqlite3.Error, OSError):
        return None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        return bool(is_sqlite_lock_error(exc))
    except sqlite3.DatabaseError:
        return None
    finally:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.close()


def vacuum_blockers(db_path, *, probe_checkpoint: bool = False) -> dict[str, Any]:
    """Structured reasons VACUUM cannot safely run now (read-only diagnosis; no rewrite happens).

    ``probe_checkpoint=True`` additionally asks SQLite for a PASSIVE checkpoint to detect a long-running
    read snapshot that would hold the WAL read-mark during the rewrite.  A PASSIVE checkpoint only folds
    already-committed frames (it cannot fail the caller), so it is opt-in rather than the default.
    """
    path = Path(db_path).expanduser()
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return {
            "db_path": str(Path(db_path).expanduser()), "exists": False, "can_vacuum": False,
            "blockers": [{"kind": "missing_file", "detail": f"{db_path} does not exist"}],
            "holders": {"any": False}, "sidecars": {}, "journal_mode": None, "header_journal_mode": None,
            "disk": {}, "freelist_ratio": None, "logical_size_bytes": None, "reclaimable_bytes": None,
            "open_transactions": {"write_lock_blocked": None}, "recommendations": ["Nothing to vacuum."],
            "long_running_read_snapshot": None, "checkpoint_probe": None,
        }
    holders = _holder_summary(path)
    blockers: list[dict[str, Any]] = []
    recommendations: list[str] = []
    if holders.get("in_process_tracked_connection"):
        blockers.append({"kind": "in_process_connection",
                         "detail": "this process holds an open connection to the database"})
        recommendations.append("Close every SessionDB handle for this path before an offline rewrite.")
    for entry in holders.get("in_process_generations") or []:
        blockers.append({"kind": "in_process_generation", "detail": str(entry.get("detail"))})
        recommendations.append("Release the other in-process store generation for this path.")
    for entry in holders.get("foreign") or []:
        if entry.get("unknown"):
            blockers.append({"kind": "holder_scan_incomplete", "detail": str(entry.get("target"))})
            recommendations.append("The holder scan was incomplete; prove the store is quiet before rewriting it.")
        else:
            blockers.append({"kind": "foreign_holder",
                             "detail": f"pid {entry.get('pid')} holds {entry.get('target')}"})
            recommendations.append(
                "Stop the gateway/desktop/cron writers that hold the store, then retry.")
    sidecars = _sidecar_report(path)
    header_mode = _header_journal_mode(path)
    if holders.get("in_process_tracked_connection"):
        journal_mode = _readonly_journal_mode(path)
    else:
        journal_mode = header_mode or _readonly_journal_mode(path)
    write_lock_blocked: Optional[bool] = None
    if not blockers:
        write_lock_blocked = _write_lock_blocked(path)
        if write_lock_blocked:
            blockers.append({"kind": "write_lock_held",
                             "detail": "a zero-timeout BEGIN IMMEDIATE did not acquire the write lock"})
            recommendations.append("Wait for the active transaction to finish, then retry.")
    long_running_read_snapshot: Optional[bool] = None
    checkpoint_probe: Optional[dict[str, Any]] = None
    if probe_checkpoint and not blockers and journal_mode == "wal":
        try:
            from atlas.engine.state.sqlite_safe_read import connect_tracked as _connect_tracked

            probe_conn = _connect_tracked(path, tracking_path=path, timeout=0.0, isolation_level=None)
        except (sqlite3.Error, OSError):
            probe_conn = None
        if probe_conn is not None:
            try:
                row = probe_conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                busy = int(row[0]) if row and row[0] is not None else None
                checkpoint_probe = {
                    "busy": busy,
                    "log_frames": int(row[1]) if row and len(row) > 1 and row[1] is not None else None,
                    "checkpointed_frames": int(row[2]) if row and len(row) > 2 and row[2] is not None else None,
                }
                long_running_read_snapshot = bool(busy)
            except sqlite3.OperationalError as exc:
                checkpoint_probe = {"error": str(exc)}
            finally:
                with contextlib.suppress(sqlite3.Error, OSError):
                    probe_conn.close()
        if long_running_read_snapshot:
            blockers.append({
                "kind": "read_snapshot",
                "detail": "a long-running read snapshot holds the WAL read-mark (checkpoint reported busy)",
            })
            recommendations.append("Close the long-running reader (TUI/dashboard) before vacuuming.")
    try:
        main_size = int(path.stat().st_size)
    except OSError:
        main_size = 0
    free_bytes = _free_disk_bytes(path.parent)
    headroom = max(_MIN_VACUUM_HEADROOM_BYTES, int(main_size * _MIN_VACUUM_HEADROOM_FRACTION))
    required = (_VACUUM_SPACE_FACTOR * main_size) + headroom
    disk = {
        "main_size_bytes": main_size, "sidecar_bytes": sum(int(v) for v in sidecars.values()),
        "free_bytes": free_bytes, "headroom_bytes": headroom, "required_bytes": required,
        "headroom_ok": free_bytes >= required,
    }
    if not disk["headroom_ok"]:
        blockers.append({"kind": "disk_headroom",
                         "detail": f"{free_bytes} free, {required} required for the VACUUM rewrite"})
        recommendations.append("Free disk space before vacuuming (VACUUM needs a temporary full copy).")
    page_count = page_size = freelist = None
    try:
        with contextlib.closing(_connect_read_only(path, timeout=2.0)) as conn:
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
            freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        blockers.append({"kind": "unreadable_page_stats", "detail": str(exc)})
    logical = (page_count * page_size) if page_count and page_size else None
    ratio = (freelist / page_count) if page_count else None
    if ratio is not None and ratio < 0.01 and not blockers:
        recommendations.append("Only a negligible fraction of pages is free; VACUUM would rewrite the file for little gain.")
    return {
        "db_path": str(path),
        "exists": True,
        "can_vacuum": not blockers,
        "blockers": blockers,
        "recommendations": recommendations,
        "holders": holders,
        "journal_mode": journal_mode,
        "header_journal_mode": header_mode,
        "wal_present": bool(sidecars.get("-wal")),
        "shm_present": bool(sidecars.get("-shm")),
        "sidecars": sidecars,
        "open_transactions": {
            "write_lock_blocked": write_lock_blocked,
            "probe": "zero-timeout BEGIN IMMEDIATE (best effort)",
        },
        "long_running_read_snapshot": long_running_read_snapshot,
        "checkpoint_probe": checkpoint_probe,
        "disk": disk,
        "page_count": page_count,
        "page_size": page_size,
        "freelist_count": freelist,
        "freelist_ratio": ratio,
        "logical_size_bytes": logical,
        "reclaimable_bytes": (freelist * page_size) if (freelist is not None and page_size) else None,
    }


def optimize_state_db(db_path, *, vacuum: bool = True, fts_optimize: bool = True) -> dict[str, Any]:
    """Optimize one quiet store: FTS segment merge plus an optional VACUUM, or refuse with blockers."""
    path = Path(db_path).expanduser()
    blockers = vacuum_blockers(path)
    if not blockers["exists"]:
        return {"ok": False, "refused": True, "vacuumed": False,
                "blockers": blockers["blockers"], "recommendations": blockers["recommendations"],
                "report": blockers}
    if blockers["blockers"]:
        return {"ok": False, "refused": True, "vacuumed": False,
                "blockers": blockers["blockers"], "recommendations": blockers["recommendations"],
                "report": blockers}
    started = time.monotonic()
    from atlas.engine.state.atlas_state import SessionDB

    optimized = 0
    vacuumed = False
    size_before = ratio_before = size_after = ratio_after = None
    try:
        with SessionDB(db_path=Path(blockers["db_path"])) as db:
            size_before = db.logical_size_bytes()
            ratio_before = db._freelist_ratio()
            if vacuum:
                optimized = int(db.vacuum() or 0)
                vacuumed = True
            elif fts_optimize:
                optimized = int(db.optimize_fts() or 0)
            size_after = db.logical_size_bytes()
            ratio_after = db._freelist_ratio()
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "refused": False, "vacuumed": vacuumed, "error": f"{type(exc).__name__}: {exc}",
                "fts_optimized": optimized, "blockers": [], "recommendations": [],
                "size_before_bytes": size_before, "size_after_bytes": size_after}
    verification = _validate_restored(Path(blockers["db_path"]))
    integrity_ok = verification.get("integrity_check") == ["ok"]
    return {
        "ok": bool(integrity_ok),
        "refused": False,
        "vacuumed": vacuumed,
        "fts_optimized": optimized,
        "integrity_check": verification.get("integrity_check"),
        "integrity_ok": bool(integrity_ok),
        "size_before_bytes": size_before,
        "size_after_bytes": size_after,
        "freelist_ratio_before": ratio_before,
        "freelist_ratio_after": ratio_after,
        "blockers": [],
        "recommendations": [],
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


# ── Journal-mode governance ─────────────────────────────────────────────────────────────────

def journal_mode_governance(db_path) -> dict[str, Any]:
    """Report the on-disk journal mode against the Atlas WAL policy; never switches anything."""
    from atlas.engine.state.atlas_state_wal import is_sqlite_wal_reset_vulnerable, resolve_journal_mode

    path = Path(db_path).expanduser()
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return {"db_path": str(Path(db_path).expanduser()), "exists": False, "desired_mode": resolve_journal_mode(),
                "on_disk_mode": None, "header_mode": None, "matches_policy": False, "live": False,
                "holders": {"any": False}, "sidecars": {}, "wal_reset_vulnerable": bool(is_sqlite_wal_reset_vulnerable()),
                "policy": JOURNAL_MODE_POLICY, "recommendations": ["The database does not exist yet."]}
    holders = _holder_summary(path)
    header_mode = _header_journal_mode(path)
    on_disk = header_mode or _readonly_journal_mode(path)
    desired = resolve_journal_mode()
    vulnerable = bool(is_sqlite_wal_reset_vulnerable())
    recommendations: list[str] = []
    if vulnerable and desired == "wal":
        recommendations.append(
            "The linked SQLite carries the WAL-reset bug: new/opened databases stay in DELETE until the "
            "runtime is upgraded (3.51.3+ or the documented backports).")
    if on_disk is not None and on_disk != desired:
        recommendations.append(f"Run set_journal_mode(path, {desired!r}) while the store is offline.")
    if holders["any"]:
        recommendations.append("A live holder exists: an offline journal-mode switch is refused until it closes.")
    return {
        "db_path": str(path),
        "exists": True,
        "policy": JOURNAL_MODE_POLICY,
        "desired_mode": desired,
        "on_disk_mode": on_disk,
        "header_mode": header_mode,
        "matches_policy": bool(on_disk == desired),
        "live": bool(holders["any"]),
        "holders": holders,
        "sidecars": _sidecar_report(path),
        "wal_reset_vulnerable": vulnerable,
        "allowed_modes": list(_ALLOWED_JOURNAL_MODES),
        "recommendations": recommendations,
    }


def set_journal_mode(db_path, mode: str, *, force: bool = False) -> dict[str, Any]:
    """Convert one offline store between ``wal`` and ``delete``; refuses a live database.

    Only the two Atlas-allowed modes are accepted.  Enabling WAL is refused on a runtime with the
    WAL-reset bug and on cross-VM filesystems; the switch itself runs without waiting so a
    concurrent opener makes the pragma fail instead of silently flipping a live store, and the WAL
    companions are re-applied afterwards.
    """
    from atlas.engine.state.atlas_state_wal import (
        _apply_wal_companions, _apply_wal_size_limit, _set_journal_mode_no_wait,
        is_sqlite_wal_reset_vulnerable,
    )

    target_mode = str(mode or "").strip().lower()
    if target_mode not in _ALLOWED_JOURNAL_MODES:
        raise StateAdminRefusedError(
            f"journal_mode {mode!r} is not allowed; Atlas only switches between {', '.join(_ALLOWED_JOURNAL_MODES)}.",
            reason="unsupported_mode")
    path = Path(db_path).expanduser()
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StateAdminRefusedError(f"No database at {db_path} (nothing to convert).", reason="missing_file") from exc
    holders = _holder_summary(path)
    if holders.get("in_process_tracked_connection") or holders.get("in_process_generations"):
        raise StateAdminRefusedError(_holder_refusal_text(path, holders), reason="live_db")
    concrete = [entry for entry in holders.get("foreign") or [] if not entry.get("unknown")]
    if concrete or (holders.get("scan_incomplete") and not force):
        raise StateAdminRefusedError(_holder_refusal_text(path, holders), reason="live_db")
    current = _header_journal_mode(path) or _readonly_journal_mode(path)
    if current == target_mode:
        return {"changed": False, "db_path": str(path), "before": current, "after": current,
                "reported": current, "wal_companions_applied": False}
    if current is None:
        raise StateAdminRefusedError(
            f"Cannot read the journal mode of {path}; refusing to convert an unreadable database.",
            reason="unreadable_mode")
    if target_mode == "wal":
        if is_sqlite_wal_reset_vulnerable():
            raise StateAdminRefusedError(
                "Refusing to enable WAL: the linked SQLite carries the WAL-reset bug "
                "(https://sqlite.org/wal.html#walresetbug).", reason="wal_reset_bug")
        from atlas.engine.state.atlas_state_wal import _path_on_cross_vm_fs

        if _path_on_cross_vm_fs(str(path)):
            raise StateAdminRefusedError(
                "Refusing to enable WAL on a cross-VM filesystem (virtiofs/9p).", reason="cross_vm_fs")
    from atlas.engine.state.sqlite_safe_read import connect_tracked

    try:
        conn = connect_tracked(path, tracking_path=path, timeout=0.0, isolation_level=None)
    except (sqlite3.Error, OSError) as exc:
        raise StateAdminRefusedError(f"Cannot open {path}: {exc}", reason="cannot_open") from exc
    try:
        try:
            reported = _set_journal_mode_no_wait(conn, target_mode.upper())
        except sqlite3.OperationalError as exc:
            raise StateAdminRefusedError(
                f"journal_mode={target_mode.upper()} refused: {exc} (another opener appeared; nothing was changed)",
                reason="not_exclusively_owned") from exc
    finally:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.close()
    after = _header_journal_mode(path) or _readonly_journal_mode(path)
    if after != target_mode:
        raise StateAdminRefusedError(
            f"SQLite reported journal_mode={reported or '?'} but the file header reads {after}; not converted.",
            reason="not_converted")
    companions_applied = False
    if target_mode == "wal":
        try:
            companions = connect_tracked(path, tracking_path=path, timeout=1.0, isolation_level=None)
        except (sqlite3.Error, OSError):
            companions = None
        if companions is not None:
            try:
                _apply_wal_companions(companions)
                _apply_wal_size_limit(companions)
                companions_applied = True
            finally:
                with contextlib.suppress(sqlite3.Error, OSError):
                    companions.close()
    return {
        "changed": True,
        "db_path": str(path),
        "before": current,
        "after": after,
        "reported": reported,
        "wal_companions_applied": companions_applied,
        "force": bool(force),
    }
