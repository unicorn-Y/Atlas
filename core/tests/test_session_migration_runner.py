from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from atlas.session_migration import (
    IncompleteMigrationChainError,
    MigrationApplyError,
    PartialSchemaError,
    SchemaMigration,
    UnsupportedSchemaVersionError,
    apply_schema_migrations,
    inspect_schema_version,
)


CURRENT = 32


def _db(path: Path, version: int | None) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, isolation_level=None)
    if version is not None:
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
    return connection


def _steps(fail: bool = False) -> tuple[SchemaMigration, ...]:
    def add_projection(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE session_projection_fixture "
            "(session_id TEXT PRIMARY KEY, rev INTEGER NOT NULL)",
        )
        conn.execute("INSERT INTO session_projection_fixture VALUES ('s1', 1)")
        if fail:
            raise RuntimeError("simulated interrupted conversion")

    def add_checksum(conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE session_projection_fixture ADD COLUMN checksum TEXT")
        conn.execute("UPDATE session_projection_fixture SET checksum='verified'")

    return (
        SchemaMigration("v31-projection", 31, 32, add_projection),
        SchemaMigration("v32-checksum", 32, 33, add_checksum),
    )


def test_old_schema_migration_is_atomic_restartable_and_idempotent(tmp_path: Path):
    database = tmp_path / "old-v31.sqlite"
    connection = _db(database, 31)
    connection.execute("CREATE TABLE retained_data (value TEXT NOT NULL)")
    connection.execute("INSERT INTO retained_data VALUES ('keep')")
    connection.close()

    with sqlite3.connect(database, isolation_level=None) as reopened:
        with pytest.raises(MigrationApplyError, match="rolled back"):
            apply_schema_migrations(
                reopened, supported_version=33, migrations=_steps(fail=True),
            )
        assert reopened.execute("SELECT version FROM schema_version").fetchone()[0] == 31
        assert reopened.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_projection_fixture'",
        ).fetchone() is None
        assert reopened.execute("SELECT value FROM retained_data").fetchone()[0] == "keep"

    # A process restart sees the committed old version and can replay the whole adjacent chain.
    with sqlite3.connect(database, isolation_level=None) as restarted:
        report = apply_schema_migrations(
            restarted, supported_version=33, migrations=_steps(),
            validate=lambda conn, target: (
                target == 33
                and conn.execute(
                    "SELECT checksum FROM session_projection_fixture WHERE session_id='s1'",
                ).fetchone()[0]
                == "verified"
            ),
        )
        assert report.before_version == 31
        assert report.after_version == 33
        assert report.applied == ("v31-projection", "v32-checksum")
        assert report.changed is True

        again = apply_schema_migrations(restarted, supported_version=33, migrations=())
        assert again.changed is False
        assert again.applied == ()


def test_future_schema_is_rejected_before_any_change(tmp_path: Path):
    database = tmp_path / "future-v33.sqlite"
    with _db(database, 33) as connection:
        connection.execute("CREATE TABLE future_payload (value TEXT NOT NULL)")
        connection.execute("INSERT INTO future_payload VALUES ('newer build data')")
        before_schema = connection.execute("PRAGMA schema_version").fetchone()[0]
        before_changes = connection.total_changes
        inspection = inspect_schema_version(connection, supported_version=CURRENT)
        assert inspection.status == "future"
        assert inspection.version == 33
        with pytest.raises(UnsupportedSchemaVersionError, match="newer"):
            apply_schema_migrations(connection, supported_version=CURRENT, migrations=())
        assert connection.total_changes == before_changes
        assert connection.execute("PRAGMA schema_version").fetchone()[0] == before_schema
        assert connection.execute(
            "SELECT value FROM future_payload",
        ).fetchone()[0] == "newer build data"


@pytest.mark.parametrize(
    "kind", ["missing-table", "empty-version", "duplicate-version", "bad-column"],
)
def test_partial_schema_fails_closed_without_mutation(tmp_path: Path, kind: str):
    database = tmp_path / f"partial-{kind}.sqlite"
    connection = sqlite3.connect(database, isolation_level=None)
    if kind == "empty-version":
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    elif kind == "duplicate-version":
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.executemany("INSERT INTO schema_version VALUES (?)", [(31,), (31,)])
    elif kind == "bad-column":
        connection.execute("CREATE TABLE schema_version (version TEXT, note TEXT)")
        connection.execute("INSERT INTO schema_version VALUES ('31', 'partial')")
    before = connection.execute("PRAGMA schema_version").fetchone()[0]

    inspection = inspect_schema_version(connection, supported_version=CURRENT)
    assert inspection.status == "partial"
    with pytest.raises(PartialSchemaError):
        apply_schema_migrations(connection, supported_version=CURRENT, migrations=())
    assert connection.execute("PRAGMA schema_version").fetchone()[0] == before
    connection.close()


def test_incomplete_adjacent_chain_is_rejected_before_transaction(tmp_path: Path):
    with _db(tmp_path / "incomplete.sqlite", 31) as connection:
        before = connection.execute("PRAGMA schema_version").fetchone()[0]
        with pytest.raises(IncompleteMigrationChainError, match="v32->v33"):
            apply_schema_migrations(
                connection, supported_version=33,
                migrations=(_steps()[0],),
            )
        assert connection.execute("SELECT version FROM schema_version").fetchone()[0] == 31
        assert connection.execute("PRAGMA schema_version").fetchone()[0] == before
