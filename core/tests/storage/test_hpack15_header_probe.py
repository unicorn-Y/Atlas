"""HPACK-15: bounded header-probe lifecycle and unchanged quarantine behavior.

The probe cache is POSIX-only by design (a Windows plain read cannot cancel POSIX locks, so
nothing is cached there). The close contract is still exercised on every host with a REAL
descriptor on a REAL SQLite file: ``close_header_probe_if_unchanged`` must close exactly the
descriptor the cache holds for the identity the path still names, and leave every other one
open.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL; a bare ``import sqlite3``
# before it would pin the interpreter's older engine for the WHOLE pytest process.
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import contextlib
import os
import sqlite3

import pytest

from atlas.engine.state import atlas_state_dbfile as dbfile
from atlas.engine.state import atlas_state_registry as registry

pytestmark = pytest.mark.unit


def _valid_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (id TEXT PRIMARY KEY)")
        conn.execute("INSERT OR IGNORE INTO probe (id) VALUES ('row')")
        conn.commit()
    finally:
        conn.close()
    return path


@contextlib.contextmanager
def _probe_entry(path):
    """A cached probe entry for *path* backed by a real descriptor on the real file.

    ``_pread_db_header`` materialises the cache itself on POSIX; on Windows the cache is
    deliberately empty, so the entry is placed here to exercise the (platform-independent)
    close contract with a genuine fd and a genuine ``(st_dev, st_ino)``."""
    entries = dbfile._HEADER_PROBE_FDS
    key = str(path)
    fd = os.open(str(path), os.O_RDONLY)
    st = os.fstat(fd)
    entry = (fd, st.st_dev, st.st_ino)
    with dbfile._HEADER_PROBE_LOCK:
        entries[key] = entry
    try:
        yield key, entry
    finally:
        with dbfile._HEADER_PROBE_LOCK:
            current = entries.get(key)
            if current == entry:
                del entries[key]
        with contextlib.suppress(OSError):
            os.close(fd)


def test_header_probe_read_and_invalid_header_detection_unchanged(tmp_path):
    valid = _valid_db(tmp_path / "valid.db")
    zeroed = tmp_path / "zeroed.db"
    zeroed.write_bytes(b"")
    clobbered = tmp_path / "clobbered.db"
    clobbered.write_bytes(b"not a sqlite header at all" + b"\x00" * 80)

    assert dbfile._pread_db_header(valid, 100).startswith(b"SQLite format 3\x00")
    assert dbfile.has_invalid_sqlite_header_preopen(valid) is False
    assert dbfile.has_invalid_sqlite_header_preopen(zeroed) is True
    assert dbfile.has_invalid_sqlite_header_preopen(clobbered) is True
    assert dbfile.is_zeroed_state_db(zeroed) is True
    assert dbfile.is_zeroed_state_db(valid) is False

    if os.name == "nt":
        # No fd cache on Windows (plain reads cannot cancel POSIX locks): nothing to leak.
        assert dbfile.header_probes_under(tmp_path) == {}
    else:
        # The probe above cached a real descriptor: it must be visible under its root.
        probes = dbfile.header_probes_under(tmp_path)
        assert str(valid) in probes
        assert probes[str(valid)][1:] == (
            os.stat(valid).st_dev, os.stat(valid).st_ino)
        assert dbfile.close_header_probe_if_unchanged(str(valid), probes[str(valid)]) is True
        assert dbfile.header_probes_under(tmp_path) == {}


def test_close_header_probe_if_unchanged_closes_only_the_matching_entry(tmp_path):
    store = _valid_db(tmp_path / "state.db")
    with _probe_entry(store) as (key, entry):
        # A caller handing in a different identity (the generation changed since it looked)
        # must NOT close the descriptor.
        with dbfile._HEADER_PROBE_LOCK:
            dbfile._HEADER_PROBE_FDS[key] = entry
        assert dbfile.close_header_probe_if_unchanged(key, (entry[0], entry[1], entry[2] + 1)) is False
        os.fstat(entry[0])  # still open: a mismatched identity must not close it
        with dbfile._HEADER_PROBE_LOCK:
            assert dbfile._HEADER_PROBE_FDS.get(key) == entry

        assert dbfile.close_header_probe_if_unchanged(key, entry) is True
        with pytest.raises(OSError):
            os.fstat(entry[0])  # closed for real
        with dbfile._HEADER_PROBE_LOCK:
            assert key not in dbfile._HEADER_PROBE_FDS
        # A second close attempt is a no-op refusal, never an EBADF crash.
        assert dbfile.close_header_probe_if_unchanged(key, entry) is False


def test_close_header_probe_refuses_when_path_names_another_file(tmp_path):
    store = _valid_db(tmp_path / "state.db")
    other = _valid_db(tmp_path / "other.db")
    with _probe_entry(store) as (key, entry):
        other_stat = os.stat(other)
        replaced_generation = (entry[0], other_stat.st_dev, other_stat.st_ino)
        with dbfile._HEADER_PROBE_LOCK:
            dbfile._HEADER_PROBE_FDS[key] = replaced_generation
        # The path still maps to the *first* file: closing a probe registered for another identity
        # could cancel locks held on that generation, so the answer is False and the fd stays.
        assert dbfile.close_header_probe_if_unchanged(key, replaced_generation) is False
        os.fstat(entry[0])
        with dbfile._HEADER_PROBE_LOCK:
            assert dbfile._HEADER_PROBE_FDS.get(key) == replaced_generation
            dbfile._HEADER_PROBE_FDS[key] = entry  # restored for the fixture's own cleanup


def test_header_probes_under_is_root_scoped(tmp_path):
    inside = _valid_db(tmp_path / "home" / "state.db")
    outside = _valid_db(tmp_path / "elsewhere" / "state.db")
    with _probe_entry(inside) as (inside_key, inside_entry), _probe_entry(outside) as (outside_key, _):
        snapshot = dbfile.header_probes_under(tmp_path / "home")
        assert snapshot.get(inside_key) == inside_entry
        assert outside_key not in snapshot


def test_inodes_with_other_descriptors_typed_result(tmp_path):
    store = _valid_db(tmp_path / "state.db")
    with _probe_entry(store) as (_key, entry):
        identity = (entry[1], entry[2])
        result = dbfile.inodes_with_other_descriptors({identity})
        if result is None:
            # The typed "unknown" answer (Windows has no fd table): callers close nothing.
            assert os.name == "nt", "descriptor table unreadable on a POSIX host"
        else:
            # Every descriptor on that inode in this test is a probe fd: none counts as "other".
            assert identity not in result


def test_quarantine_behavior_unchanged(tmp_path):
    zeroed = tmp_path / "state.db"
    zeroed.write_bytes(b"")
    quarantined = dbfile.quarantine_invalid_state_db(zeroed)
    assert quarantined is not None
    assert quarantined.name.endswith(".bak")
    assert zeroed.exists() is False
    assert quarantined.read_bytes() == b""  # bytes preserved, not repaired in place

    valid = _valid_db(tmp_path / "healthy" / "state.db")
    assert dbfile.quarantine_invalid_state_db(valid) is None
    assert valid.is_file()


def test_close_all_under_retires_header_probes(tmp_path):
    """The registry's directory sweep is the only bounded retirement of a probe fd: without it one
    descriptor per profile lives until process exit."""
    home = tmp_path / "home"
    store = _valid_db(home / "state.db")
    with _probe_entry(store) as (key, entry):
        registry.close_all_under(home)
        if os.name == "nt":
            # No descriptor table to scan: the sweep must close NOTHING (typing says "unknown").
            assert key in dbfile._HEADER_PROBE_FDS
            os.fstat(entry[0])
        else:
            assert key not in dbfile._HEADER_PROBE_FDS
            with pytest.raises(OSError):
                os.fstat(entry[0])