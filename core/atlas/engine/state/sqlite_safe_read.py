# ported from hermes-agent@c9e076b hermes_cli/sqlite_safe_read.py (MIT)
"""Lock-safe inspection of SQLite database files.

POSIX advisory locks are cancelled **process-wide** by ``close()`` on *any* fd for that file, so a
bare ``open(db_path, "rb") ... close()`` on a live database drops every lock SQLite holds from this
process (a VACUUM's EXCLUSIVE lock, an in-flight BEGIN IMMEDIATE's RESERVED lock). This module
tracks live connections so raw reads happen only when none exist.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import sqlite3
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Guards BOTH the registry and the lifecycle syscalls it describes. Reentrant
# because connect_tracked -> _canonical_db_path -> ... stays on one thread.
_live_lock = threading.RLock()
# canonical path -> number of live connections opened by this process
_live_connections: dict[str, int] = {}
# Keys whose connection SQLite has closed, queued from wherever that happened (possibly inside a
# garbage collection) and applied under _live_lock by the next registry read. Lock-free on
# purpose: a collection can run while any lock is held, so it must never wait for _live_lock.
# This is the THIRD release path (after ``close()`` and the exception unwind in connect_tracked):
# a connection collected without close() keeps its entry forever without it, and every raw byte
# probe of that database is then refused for the life of the process with no self-heal.
_released: deque[str] = deque()
# Private, randomised name so no caller overloads it by accident (that would free the release
# object early, while the connection is still open and its descriptors still hold POSIX locks).
_RELEASE_FUNCTION = f"_atlas_release_{secrets.token_hex(8)}"


class UntrackableConnectionError(RuntimeError):
    """A connection to a probe-able database could not be tracked. Raised rather than returning an
    untracked connection: on these paths tracking is part of the correctness contract."""


class LiveConnectionError(RuntimeError):
    """A raw file operation was attempted on a database with live connections."""


def _key(path: Path | str) -> str:
    """Canonicalise a *filesystem* path for use as a registry key."""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _canonical_db_path(conn: sqlite3.Connection) -> Optional[str]:
    """The on-disk path of ``main`` as SQLite reports it (immune to ``file:`` URIs, relative paths,
    symlinks). ``None`` for in-memory/unnamed databases, which cannot be byte-probed."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    if not row or len(row) < 3 or not row[2]:
        return None
    return _key(row[2])


def track_connection(path: Path | str) -> None:
    """Record that this process holds a connection to *path* (prefer :func:`connect_tracked`; this
    is for callers managing their own connection objects, and for tests)."""
    with _live_lock:
        _track_key(_key(path))


def _track_key(key: str, delta: int = 1) -> None:
    """Adjust the live count for an already-canonical key (caller holds ``_live_lock``)."""
    remaining = _live_connections.get(key, 0) + delta
    if remaining > 0:
        _live_connections[key] = remaining
    else:
        _live_connections.pop(key, None)


def untrack_connection(path: Path | str) -> None:
    """Record that one connection to *path* has been closed."""
    with _live_lock:
        _track_key(_key(path), -1)


def _apply_releases() -> None:
    """Untrack every connection SQLite has finished closing (caller holds ``_live_lock``).

    Entries are queued by :class:`_ReleaseOnClose.__del__`, which runs only after SQLite freed the
    connection's function table -- i.e. after the database files were closed -- so a decrement here
    can never race a still-open descriptor of the same generation."""
    released = _released
    if released is None:  # interpreter teardown rebound the module global
        return
    while released:
        _track_key(released.popleft(), -1)


class _ReleaseOnClose:
    """Registered as a SQL function on each tracked connection, so SQLite holds the only reference.

    SQLite frees a connection's functions after it has closed the database files (btrees first,
    then the function table, in ``sqlite3LeaveMutexAndCloseZombie``; not an API promise, which the
    tests pin), so this object is released only once the descriptors are gone: after ``close()``, or
    when pysqlite closes a connection collected without it, on any thread (#149291). It only queues
    its key; :func:`_apply_releases` turns the queue into decrements under ``_live_lock``.

    Runtime caveat: the anchor is CPython's C-level reference being the ONLY one, so the refcount
    hits zero synchronously at close. On a Python whose ``__del__`` timing is deferred (PyPy) or
    whose SQLite wrapper keeps the callable alive past close, the queue entry may arrive on a later
    collection pass; the registry then reports the database live a while longer (self-healing, never
    a false "nothing is live"). The count is never wrong in the unsafe direction.
    """

    __slots__ = ("armed", "key")

    def __init__(self, key: str) -> None:
        self.key = key
        self.armed = False

    def __call__(self) -> None:
        return None

    def __del__(self) -> None:
        # ``armed`` keeps the rollback/retry window in connect_tracked from ever queueing a
        # decrement for an entry that was never made (or was already taken back).
        if not self.armed:
            return
        try:
            released = _released  # module globals may be cleared during interpreter teardown
            if released is not None:
                released.append(self.key)
        except Exception:  # pragma: no cover - teardown only: never fail a finalizer
            pass


def _arm_gc_release(conn: sqlite3.Connection, key: str) -> _ReleaseOnClose:
    """Register the GC-close release anchor on *conn*, arm it, and hand it back (caller holds
    ``_live_lock``).

    Registration must be verified: an opener/factory that silently drops the callable would leave a
    connection whose close never reaches this module's registry, so on any failure the tracking
    count taken for *key* is rolled back and the open raises instead of keeping an entry nothing can
    release. The callable is registered as a zero-argument SQL function, so registering it never
    runs SQL (a statement would read the schema and wait on locks during open)."""
    release = _ReleaseOnClose(key)
    getrefcount = getattr(sys, "getrefcount", None)
    try:
        if getrefcount is None:  # non-CPython: register, but the retention check is unavailable
            conn.create_function(_RELEASE_FUNCTION, 0, release)
        else:
            before = getrefcount(release)
            conn.create_function(_RELEASE_FUNCTION, 0, release)
            if getrefcount(release) <= before:  # dropped: nothing would ever release the entry
                raise sqlite3.ProgrammingError(
                    "connection factory did not register the release function")
    except Exception:
        _track_key(key, -1)  # the anchor can never fire: take the count back
        raise
    release.armed = True
    return release


def _live_main_key(key: str) -> Optional[str]:
    """The tracked main-database key that makes *key* live, or ``None`` (caller holds ``_live_lock``).

    SQLite locks the main file and its WAL sidecars; a raw ``close()`` of any of those
    inodes cancels this process's POSIX locks, but the registry is keyed by the main path.
    Applying queued releases first is what makes every reader of this registry
    (``has_live_connection`` / ``offline_file_access`` / ``read_header_bytes_preopen``)
    self-heal after a connection was closed by the garbage collector."""
    _apply_releases()
    if key in _live_connections:
        return key
    for suffix in ("-wal", "-shm"):
        if key.endswith(suffix) and key[:-len(suffix)] in _live_connections:
            return key[:-len(suffix)]
    return None


def has_live_connection(path: Path | str) -> bool:
    """Whether this process holds a connection to *path* (or to the database it is a sidecar of).

    Point-in-time answer: a raw open/close right after it returns ``False`` can still race a
    new connection. Hold :func:`offline_file_access` across the I/O whenever possible."""
    with _live_lock:
        return _live_main_key(_key(path)) is not None


def live_connection_count(path: Path | str) -> int:
    """How many live tracked connections this process holds on *path* (or on the database a
    sidecar belongs to). Applies queued GC releases first, so a connection collected without
    ``close()`` is not counted. Diagnostic / test surface for the registry census."""
    with _live_lock:
        key = _key(path)
        main = _live_main_key(key)
        return _live_connections.get(main or key, 0)


class _TrackingMixin:
    """Untrack-on-close behaviour, mixable into any Connection subclass.

    The real ``close()`` and the unregister happen together under ``_live_lock`` so a concurrent
    probe can never observe "no live connection" while this descriptor is still open. Unregister
    runs only after the files are closed: through the SQLite-registered :class:`_ReleaseOnClose`
    anchor (freed by ``sqlite3_close`` after the btrees), so a failing close (e.g. cross-thread
    ProgrammingError) keeps the entry while the FD stays open (#75629). The same anchor covers
    connections the garbage collector closes without ``close()`` ever being called (#149291).
    """

    _atlas_tracked_path: str | None = None

    def close(self) -> None:  # type: ignore[misc]
        with _live_lock:
            # Close first; untrack only once the descriptor is actually gone. Untracking before a failing
            # close (e.g. cross-thread ProgrammingError) leaves the FD open while the byte-probe guard
            # thinks nothing is live — see #75629.
            super().close()  # type: ignore[misc]
            self._atlas_tracked_path = None
            # The close freed the connection's function table, so this connection's release anchor
            # has already queued its key; apply it (and any other queued by a collection) now.
            _apply_releases()


class TrackedConnection(_TrackingMixin, sqlite3.Connection):
    """A ``sqlite3.Connection`` that untracks its path exactly once on close (callers close in many
    places, some via ``contextlib.closing``, so counting closes by hand is unreliable)."""


_tracked_factory_cache: dict[type, type] = {}


def _tracking_factory(factory: type) -> type:
    """Return *factory* augmented with untrack-on-close. Callers legitimately pass their own
    ``Connection`` subclasses (tests simulate FTS5-less or pragma-failing runtimes); leaving them
    untracked would quietly unguard the database, so the tracking ``close()`` is mixed in."""
    if factory is sqlite3.Connection:
        return TrackedConnection
    if issubclass(factory, _TrackingMixin):
        return factory
    cached = _tracked_factory_cache.get(factory)
    if cached is None:
        cached = type(f"Tracked{factory.__name__}", (_TrackingMixin, factory), {})
        _tracked_factory_cache[factory] = cached
    return cached


def connect_tracked(
    path: Path | str, *, tracking_path: Path | str | None = None, connect_fn=None, **kwargs,
) -> sqlite3.Connection:
    """``sqlite3.connect`` that registers the connection for the lifetime of the fd (released on
    ``close()``). Use for any database that might be byte-probed (``state.db``, ``kanban.db``).
    Open and registration happen together under ``_live_lock`` so a concurrent
    :func:`read_header_bytes_preopen` cannot slip between them and cancel this connection's locks."""
    opener = connect_fn if connect_fn is not None else sqlite3.connect
    kwargs["factory"] = _tracking_factory(kwargs.get("factory", sqlite3.Connection))

    with _live_lock:
        _apply_releases()  # a collected connection's entry must not pin an unrelated retry
        conn = opener(str(path), **kwargs)
        release: Optional[_ReleaseOnClose] = None
        try:
            resolved = _key(tracking_path) if tracking_path is not None else _canonical_db_path(conn)
            if resolved is None:
                return conn  # in-memory / unnamed: nothing on disk to byte-probe
            if not isinstance(conn, _TrackingMixin):
                # The opener substituted its own factory and discarded ours (test doubles
                # simulating FTS5-less runtimes do this). Retag the instance's class so close()
                # still releases the registry entry rather than silently losing probe safety.
                conn = _retrofit_tracking(conn, resolved)
            _track_key(resolved)
            # Arm the GC-close anchor on BOTH paths: the retrofitted class above must also carry
            # the release registration, or a connection collected without close() would stay
            # counted live forever. On failure the count is taken back and the open fails.
            release = _arm_gc_release(conn, resolved)
            conn._atlas_tracked_path = resolved
            return conn
        except Exception:
            if release is not None:
                release.armed = False  # the entry was rolled back: never queue a late decrement
            try:
                # Close via sqlite3 directly: the tracking entry was either never made or is
                # being unwound here.
                sqlite3.Connection.close(conn)
            except (sqlite3.Error, OSError, TypeError):
                pass
            raise


def _retrofit_tracking(conn: sqlite3.Connection, resolved: str) -> sqlite3.Connection:
    """Give an already-open connection untrack-on-close semantics by swapping ``__class__`` for
    one mixing in the tracking ``close()`` (used when an opener ignored the factory we asked for).

    Callers must (re-)register the GC-close anchor afterwards: the swap only fixes ``close()``,
    and a connection collected without close() still needs the SQLite-held release object."""
    cls = type(conn)
    try:
        conn.__class__ = _tracking_factory(cls)  # type: ignore[assignment]
        return conn
    except TypeError as exc:
        raise UntrackableConnectionError(
            f"connection to {resolved} uses factory {cls.__name__}, which "
            "cannot release its tracking entry on close; byte-probe safety "
            "for this database would be silently lost"
        ) from exc


def page_count_bytes(conn: sqlite3.Connection) -> Optional[int]:
    """Logical database size in bytes (``page_count * page_size``, the header field at offset 28)
    read via PRAGMA over *conn* so no new fd is opened. ``None`` when the pragmas cannot be read."""
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        return int(page_count) * int(page_size)
    except (sqlite3.Error, TypeError, IndexError, ValueError) as exc:
        logger.debug("page_count/page_size unavailable: %s", exc)
        return None


def file_length_matches_header(conn: sqlite3.Connection) -> Optional[bool]:
    """Whether the file on disk is at least as long as the header claims ("torn extend" check),
    without opening the file (PRAGMA over *conn* + ``stat()``). Advisory in WAL mode: a freshly
    committed page may still live in ``-wal`` so the main file legitimately lags."""
    path_str = _canonical_db_path(conn)
    if path_str is None:
        return None
    logical = page_count_bytes(conn)
    if not logical:
        return None
    try:
        return os.path.getsize(path_str) >= logical
    except OSError:
        return None


def read_header_bytes_preopen(path: Path | str, *, length: int = 100, force: bool = False) -> Optional[bytes]:
    """Read the first *length* bytes of *path* -- only when no connection is live. The ONLY
    sanctioned byte-level read of a database file, for first-open validation (real SQLite? zeroed?
    overwritten?). Check and open/read/close run together under ``_live_lock`` so a connection
    cannot be opened between deciding "nothing is live" and closing this descriptor."""
    with _live_lock:
        if not force and _live_main_key(_key(path)) is not None:
            logger.debug(
                "refusing byte-level read of %s: a live connection exists in "
                "this process and close() would cancel its POSIX locks",
                path)
            return None
        try:
            with open(path, "rb") as handle:
                return handle.read(length)
        except OSError:
            return None


@contextlib.contextmanager
def offline_file_access(path: Path | str, *, what: str = "read"):
    """Hold the connection-lifecycle lock across a raw read of a database file: checking
    :func:`has_live_connection` and *then* doing raw I/O is a check/use race (a connection opened
    in between loses its POSIX locks to the raw ``close()``). Held only for the raw I/O."""
    with _live_lock:
        main = _live_main_key(_key(path))
        if main is not None:
            subject = "it" if main == _key(path) else f"its main database {main}"
            raise LiveConnectionError(
                f"Refusing to {what} {path}: a connection to {subject} is still open "
                "in this process, and raw file access would cancel that "
                "connection's POSIX advisory locks. Close all database "
                "handles (stop the gateway/dashboard) and retry.")
        yield


def is_zeroed_sqlite_file(path: Path, *, probe_bytes: int = 100, force: bool = False) -> bool:
    """True when *path* is empty or contains only NUL bytes instead of a SQLite header."""
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    if not force and has_live_connection(path):
        return False

    head = read_header_bytes_preopen(path, length=max(16, probe_bytes), force=force)
    return head is not None and not head.startswith(b"SQLite format 3") and not any(head)

