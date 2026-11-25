"""HPACK-15 / E-17: the GC-close third release path of the SQLite connection registry.

The decisive evidence runs in a SUBPROCESS: a tracked connection is dropped without close(),
collected, and the process then has to see the database as free, with the descriptor actually
gone (an exclusive rename works on Windows, ``/proc`` shows no fd on Linux). In-process cases
pin the explicit ``close()`` path, the retrofit path, and the liveness/blocks-read invariants.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL; a bare ``import sqlite3``
# before it would pin the interpreter's older engine for the WHOLE pytest process.
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import gc
import os
import sqlite3
import subprocess
import sys
import textwrap

import pytest

from atlas.engine.state import sqlite_safe_read as safe

pytestmark = pytest.mark.unit


def _make_db(path):
    """A real SQLite file with a valid header (not a zero-byte placeholder)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (id TEXT PRIMARY KEY)")
        conn.execute("INSERT OR IGNORE INTO probe (id) VALUES ('row')")
        conn.commit()
    finally:
        conn.close()
    return path


class _PlainConn(sqlite3.Connection):
    """An opener-owned Connection subclass (the shape that reaches ``_retrofit_tracking``)."""


def _discarding_opener(path, **kwargs):
    """Simulates an opener that honours only its own factory and drops the requested one."""
    kwargs.pop("factory", None)
    return _PlainConn(path, **kwargs)


@pytest.fixture(autouse=True)
def _registry_is_clean():
    """Fail the case that leaks a tracked entry, rather than poisoning the next one."""
    yield
    leaked = dict(safe._live_connections)
    with safe._live_lock:
        safe._live_connections.clear()
        safe._released.clear()
    assert leaked == {}, f"test leaked tracked connections: {leaked}"


# ── requirement 6: GC-close evidence in a subprocess ──────────────────────────────────────────

_GC_PROBE = textwrap.dedent(
    """
    import gc
    import os
    import pathlib
    import sys

    import atlas  # noqa: F401  (SQLite runtime selection for this install)
    from atlas.engine.state import sqlite_safe_read as safe

    db = pathlib.Path(sys.argv[1])
    assert db.is_file(), f"missing database: {db}"

    conn = safe.connect_tracked(db)
    assert safe.has_live_connection(db), "connect_tracked did not register the connection"
    assert safe.live_connection_count(db) == 1, safe._live_connections

    del conn
    gc.collect()

    assert not safe.has_live_connection(db), "a GC-closed connection is still counted live"
    assert safe.live_connection_count(db) == 0, safe._live_connections
    with safe.offline_file_access(db, what="probe"):
        pass
    header = safe.read_header_bytes_preopen(db, length=16)
    assert header == b"SQLite format 3\\x00", header

    # The descriptor is really gone. Windows denies an exclusive rename while ANY handle is
    # open, so a successful replace proves the fd was closed before the release was queued.
    moved = db.with_name(db.name + ".moved")
    os.replace(db, moved)
    os.replace(moved, db)

    if os.name != "nt" and os.path.isdir("/proc/self/fd"):
        for entry in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(os.path.join("/proc/self/fd", entry))
            except OSError:
                continue
            assert not target.startswith(str(db)), f"descriptor {entry} still names {target}"

    print("OK")
    """
)


def test_gc_closed_connection_releases_registry_and_descriptor(tmp_path):
    worktree_core = str(__import__("pathlib").Path(atlas.__file__).resolve().parents[1])
    db = _make_db(tmp_path / "state.db")
    script = tmp_path / "e17_gc_probe.py"
    script.write_text(_GC_PROBE, encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = worktree_core + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    completed = subprocess.run(
        [sys.executable, str(script), str(db)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, (
        f"GC probe failed (rc={completed.returncode})\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    assert completed.stdout.strip().splitlines()[-1] == "OK", completed.stdout
    assert db.is_file(), "the probe must rename the database back"


# ── explicit close() path ─────────────────────────────────────────────────────────────────────

def test_explicit_close_releases_the_registry_entry(tmp_path):
    db = _make_db(tmp_path / "state.db")
    conn = safe.connect_tracked(db)
    try:
        assert safe.live_connection_count(db) == 1
        assert safe.has_live_connection(db) is True
        with pytest.raises(safe.LiveConnectionError):
            with safe.offline_file_access(db):
                pass
    finally:
        conn.close()

    assert safe.live_connection_count(db) == 0
    assert safe.has_live_connection(db) is False
    with safe.offline_file_access(db):
        pass
    assert safe.read_header_bytes_preopen(db, length=16) == b"SQLite format 3\x00"


def test_double_close_does_not_release_another_connection(tmp_path):
    db = _make_db(tmp_path / "state.db")
    first = safe.connect_tracked(db)
    second = safe.connect_tracked(db)
    assert safe.live_connection_count(db) == 2
    first.close()
    assert safe.live_connection_count(db) == 1
    first.close()  # idempotent: must not decrement the second connection's entry
    assert safe.live_connection_count(db) == 1
    second.close()
    assert safe.live_connection_count(db) == 0


# ── retrofit path (opener discarded the requested factory) ────────────────────────────────────

def test_retrofit_tracking_releases_on_close(tmp_path):
    db = _make_db(tmp_path / "state.db")
    conn = safe.connect_tracked(db, connect_fn=_discarding_opener)
    assert isinstance(conn, safe._TrackingMixin), "retrofit did not mix in the tracking close()"
    assert safe.live_connection_count(db) == 1
    conn.close()
    assert safe.live_connection_count(db) == 0
    assert safe.has_live_connection(db) is False


def test_retrofit_tracking_arms_gc_release(tmp_path):
    db = _make_db(tmp_path / "state.db")
    conn = safe.connect_tracked(db, connect_fn=_discarding_opener)
    assert safe.live_connection_count(db) == 1
    del conn
    gc.collect()
    assert safe.live_connection_count(db) == 0, safe._live_connections
    assert safe.has_live_connection(db) is False
    with safe.offline_file_access(db):
        pass


class _RefusingRegistrationConn(sqlite3.Connection):
    """A REAL connection (real file, real descriptor) whose function registration refuses: the one
    shape that can leave an entry nothing would ever release, so the open must fail closed."""

    def create_function(self, *args, **kwargs):
        raise sqlite3.ProgrammingError("function registration refused by this factory")


def _refusing_opener(path, **kwargs):
    kwargs.pop("factory", None)
    return _RefusingRegistrationConn(path, **kwargs)


def test_failed_release_registration_rolls_the_tracking_count_back(tmp_path):
    db = _make_db(tmp_path / "state.db")
    with pytest.raises(sqlite3.ProgrammingError):
        safe.connect_tracked(db, connect_fn=_refusing_opener)
    # No phantom "live" entry for a connection that could never release it.
    assert safe.live_connection_count(db) == 0
    assert safe.has_live_connection(db) is False
    with safe.offline_file_access(db):
        pass
    assert safe.read_header_bytes_preopen(db, length=16) == b"SQLite format 3\x00"


# ── requirement 8: sequential counts follow GC then close ─────────────────────────────────────

def test_two_connections_gc_one_then_close_the_other(tmp_path):
    db = _make_db(tmp_path / "state.db")
    first = safe.connect_tracked(db)
    second = safe.connect_tracked(db)
    assert safe.live_connection_count(db) == 2
    del first
    gc.collect()
    assert safe.live_connection_count(db) == 1
    assert safe.has_live_connection(db) is True
    second.close()
    assert safe.live_connection_count(db) == 0
    assert safe.has_live_connection(db) is False


# ── requirement 7: regression invariants around the live guard ────────────────────────────────

def test_is_zeroed_sqlite_file_unchanged(tmp_path):
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    valid = _make_db(tmp_path / "valid.db")
    assert safe.is_zeroed_sqlite_file(empty) is True
    assert safe.is_zeroed_sqlite_file(valid) is False


def test_in_memory_connection_is_not_tracked():
    conn = safe.connect_tracked(":memory:")
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()
    assert safe.live_connection_count(":memory:") == 0


def test_release_queue_is_applied_once(tmp_path):
    db = _make_db(tmp_path / "state.db")
    conn = safe.connect_tracked(db)
    conn.close()
    assert safe.live_connection_count(db) == 0
    with safe._live_lock:
        safe._apply_releases()  # a second drain must not touch any surviving count
    assert safe.live_connection_count(db) == 0
    assert safe._live_connections == {}