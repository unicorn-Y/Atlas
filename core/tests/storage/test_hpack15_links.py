"""HPACK-15: planted-link / path-integrity refusal for the managed state DB.

Every case drives real SQLite files in ``tmp_path``: no mocks, no fake filesystems.
Symlinks/junctions need platform privileges; those cases skip with the OS error that
denied them, never with a silent pass. Hard links need no privilege on NTFS and are
always exercised.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL; a bare ``import sqlite3``
# before it would pin the interpreter's older engine for the WHOLE pytest process (that made
# the WAL-mode parity test fail whenever a storage test file was collected first).
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import hashlib
import os
import shutil
import sqlite3
import stat
import subprocess

import pytest

from atlas.engine.state import atlas_state_dbfile as dbfile
from atlas.engine.state import atlas_state_registry as registry
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit


# ── helpers ────────────────────────────────────────────────────────────────────────────────────

def _valid_db(path):
    """A real SQLite file with a SQLite header (NOT zeroed, so open-time quarantine does not
    move it). Used as an untouched decoy/target: it is never opened as a state store."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (id TEXT PRIMARY KEY)")
        conn.execute("INSERT OR IGNORE INTO probe (id) VALUES ('decoy-row')")
        conn.commit()
    finally:
        conn.close()
    return path


def _write_into(db, session_id: str) -> None:
    """One real session + message write through the live writer connection."""
    db.create_session(session_id, "hpack15-test")
    db.append_message(session_id, "user", content="hello")


def _sha256(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_symlink_or_skip(link, target) -> None:
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"file symlink not permitted on this host ({type(exc).__name__}: {exc})")


def _directory_link_or_skip(link, target) -> str:
    """Create a directory junction on Windows (``mklink /J``, needs no privilege) or a directory
    symlink elsewhere. Returns the link kind created so the test can assert the reported kind."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, timeout=60,
        )
        if completed.returncode != 0:
            pytest.skip(
                "directory junction not permitted on this host "
                f"(mklink /J rc={completed.returncode}: "
                f"{completed.stderr.strip() or completed.stdout.strip()})"
            )
        return "junction"
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink not permitted on this host ({type(exc).__name__}: {exc})")
    return "symlink"


@pytest.fixture(autouse=True)
def _no_shared_generations_left():
    """The registry is process-global: close_all() is its shutdown sweep, and a generation this
    test published must not survive it (a leak would poison later cases)."""
    yield
    registry.close_all()
    assert registry.stats() == {
        "live_generations": 0, "retired_generations": 0, "total_refcounts": 0,
    }


# ── 1. normal opens (no false positives) ───────────────────────────────────────────────────────

def test_plain_store_opens_through_sessiondb_and_registry(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    store = home / "state.db"

    dbfile.refuse_planted_state_db_link(store)  # absent store: nothing to plant, allowed
    assert dbfile.describe_state_db_link(store) is None

    db = SessionDB(db_path=store)
    try:
        _write_into(db, "hpack15-normal")
    finally:
        db.close()
    assert stat.S_ISREG(os.lstat(store).st_mode)
    assert dbfile.describe_state_db_link(store) is None

    shared = registry.acquire(store)
    assert registry.release(shared) is True
    # Path-scoped: another module's leaked generation (outside this tmp tree) must not decide
    # whether THIS store was released.
    assert registry.other_generations_for_path(store) == []


def test_unicode_space_and_apostrophe_path_opens(tmp_path):
    home = tmp_path / "o'brien profile ünïcode with space"
    home.mkdir()
    store = home / "state.db"

    dbfile.refuse_planted_state_db_link(store, root=home)
    db = SessionDB(db_path=store)
    try:
        _write_into(db, "hpack15-unicode")
    finally:
        db.close()
    assert store.is_file()
    assert dbfile.describe_state_db_link(store) is None


def test_plain_tree_under_explicit_root_passes(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    store = home / "profiles" / "p1" / "state.db"

    dbfile.refuse_planted_state_db_link(store, root=home)  # absent store: allowed
    assert dbfile.describe_state_db_link(store, root=home) is None

    db = SessionDB(db_path=store)
    try:
        _write_into(db, "hpack15-tree")
    finally:
        db.close()
    dbfile.refuse_planted_state_db_link(store, root=home)


# ── 2. symlink at the store path ───────────────────────────────────────────────────────────────

def test_symlinked_store_refused_and_decoy_untouched(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    decoy = _valid_db(home / "decoy.db")
    before = _sha256(decoy)
    link = home / "state.db"
    _file_symlink_or_skip(link, decoy)

    with pytest.raises(dbfile.PlantedStateDbLinkError) as raised:
        dbfile.refuse_planted_state_db_link(link)
    assert raised.value.link_kind == "symlink"
    assert raised.value.path == os.path.abspath(link)

    info = dbfile.describe_state_db_link(link)
    assert info is not None
    assert info.link_kind == "symlink"
    assert info.target == str(decoy)
    assert info.resolved == os.path.realpath(decoy)
    if os.name != "nt":
        # Ownership-based diagnostic only exists where per-file uids do.
        assert dbfile.is_operator_store_link(link) is True

    with pytest.raises(dbfile.PlantedStateDbLinkError):
        SessionDB(db_path=link)
    with pytest.raises(dbfile.PlantedStateDbLinkError):
        registry.acquire(link)

    assert _sha256(decoy) == before, "the refusal must not write the link target"
    assert os.path.islink(link)


# ── 3. junction / directory reparse point ──────────────────────────────────────────────────────

def test_junction_at_store_path_refused(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    store = home / "state.db"
    kind = _directory_link_or_skip(store, target_dir)

    with pytest.raises(dbfile.PlantedStateDbLinkError) as raised:
        dbfile.refuse_planted_state_db_link(store)
    assert raised.value.link_kind == kind
    assert raised.value.target is not None
    assert raised.value.resolved == os.path.realpath(target_dir)

    with pytest.raises(dbfile.PlantedStateDbLinkError):
        SessionDB(db_path=store)
    with pytest.raises(dbfile.PlantedStateDbLinkError):
        registry.acquire(store)

    assert list(target_dir.iterdir()) == [], "the refusal must not create a store in the target"


def test_junction_inside_explicit_managed_root_refused(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    profiles = home / "profiles"
    _directory_link_or_skip(profiles, outside)
    store = profiles / "p1" / "state.db"

    with pytest.raises(dbfile.PlantedStateDbLinkError) as raised:
        dbfile.refuse_planted_state_db_link(store, root=home)
    assert raised.value.path == os.path.abspath(profiles)
    assert "inside the managed state root" in raised.value.reason
    info = dbfile.describe_state_db_link(store, root=home)
    assert info is not None
    assert info.path == os.path.abspath(profiles)
    assert info.link_kind in ("junction", "symlink")

    # A connect through the guarded opener refuses before SQLite touches the redirected path.
    with pytest.raises(dbfile.PlantedStateDbLinkError):
        dbfile.open_state_db_guarded(store, root=home)
    assert not (outside / "p1").exists()


# ── 4. hard link vs. an ordinary copy ─────────────────────────────────────────────────────────

def test_hardlinked_managed_store_refused_and_copy_allowed(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    decoy = _valid_db(home / "decoy.db")
    before = _sha256(decoy)
    store = home / "state.db"
    try:
        os.link(str(decoy), str(store))
    except OSError as exc:
        pytest.skip(f"hard link not permitted on this host ({type(exc).__name__}: {exc})")
    assert os.stat(store).st_nlink == 2

    with pytest.raises(dbfile.PlantedStateDbLinkError) as raised:
        dbfile.refuse_planted_state_db_link(store)
    assert raised.value.link_kind == "hardlink"
    info = dbfile.describe_state_db_link(store)
    assert info is not None and info.link_kind == "hardlink" and info.hardlink_count == 2
    assert dbfile.is_operator_store_link(store) is False

    with pytest.raises(dbfile.PlantedStateDbLinkError):
        SessionDB(db_path=store)
    with pytest.raises(dbfile.PlantedStateDbLinkError):
        registry.acquire(store)
    assert _sha256(decoy) == before

    # A backup is a COPY (separate inode), not a second name for the managed store: allowed.
    origin = tmp_path / "origin" / "state.db"
    origin.parent.mkdir()
    created = SessionDB(db_path=origin)
    try:
        _write_into(created, "hpack15-origin")
    finally:
        created.close()
    backup = tmp_path / "backup" / "state.db"
    backup.parent.mkdir()
    shutil.copyfile(origin, backup)
    assert os.stat(backup).st_nlink == 1
    dbfile.refuse_planted_state_db_link(backup, root=backup.parent)
    db = SessionDB(db_path=backup)
    try:
        _write_into(db, "hpack15-backup")
    finally:
        db.close()


def test_plain_file_is_not_an_operator_store_link(tmp_path):
    store = _valid_db(tmp_path / "state.db")
    assert dbfile.is_operator_store_link(store) is False
    assert dbfile.describe_state_db_link(store) is None
    assert dbfile.describe_state_db_link(tmp_path / "absent.db") is None