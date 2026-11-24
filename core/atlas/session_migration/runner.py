"""Fail-closed, restartable SQLite schema migration primitives.

These helpers do not define Atlas schema changes or open user databases. Callers
provide adjacent migration steps on an already-open SQLite connection. All steps
and version advancement commit in one transaction, so an interrupted or failed
run is replayable from the last committed schema version.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION_TABLE = "schema_version"


class SchemaMigrationError(RuntimeError):
    """Base error for schema inspection and migration planning failures."""

    code = "SCHEMA_MIGRATION_ERROR"


class PartialSchemaError(SchemaMigrationError):
    code = "SCHEMA_PARTIAL"


class UnsupportedSchemaVersionError(SchemaMigrationError):
    code = "SCHEMA_TOO_NEW"


class IncompleteMigrationChainError(SchemaMigrationError):
    code = "SCHEMA_MIGRATION_CHAIN_INCOMPLETE"


class MigrationApplyError(SchemaMigrationError):
    code = "SCHEMA_MIGRATION_APPLY_FAILED"


@dataclass(frozen=True)
class SchemaInspection:
    status: str
    version: int | None
    detail: str | None = None


@dataclass(frozen=True)
class SchemaMigration:
    name: str
    from_version: int
    to_version: int
    apply: Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class MigrationReport:
    before_version: int
    after_version: int
    applied: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return self.before_version != self.after_version


def inspect_schema_version(
    connection: sqlite3.Connection,
    *,
    supported_version: int,
) -> SchemaInspection:
    """Read the existing Atlas ``schema_version`` marker without modifying SQLite."""
    _positive_or_zero(supported_version, "supported_version")
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (SCHEMA_VERSION_TABLE,),
    ).fetchone()
    if table is None:
        return SchemaInspection("partial", None, "schema_version table is missing")
    columns = connection.execute("PRAGMA table_info(schema_version)").fetchall()
    if len(columns) != 1 or str(columns[0][1]) != "version":
        return SchemaInspection(
            "partial", None, "schema_version must contain exactly one version column",
        )
    rows = connection.execute("SELECT version FROM schema_version").fetchall()
    if len(rows) != 1:
        return SchemaInspection(
            "partial", None, f"schema_version must contain exactly one row (found {len(rows)})",
        )
    raw = rows[0][0]
    try:
        version = int(raw)
    except (TypeError, ValueError, OverflowError):
        return SchemaInspection("partial", None, "schema_version value is not an integer")
    if isinstance(raw, bool) or version < 0 or str(version) != str(raw).strip():
        return SchemaInspection(
            "partial", None, "schema_version value is not a non-negative integer",
        )
    if version > supported_version:
        return SchemaInspection(
            "future", version,
            f"schema version {version} is newer than supported version {supported_version}",
        )
    return SchemaInspection("current" if version == supported_version else "legacy", version)


def validate_migration_chain(
    migrations: Iterable[SchemaMigration], *, from_version: int, to_version: int,
) -> tuple[SchemaMigration, ...]:
    """Validate a complete, unique adjacent chain for the requested version range."""
    _positive_or_zero(from_version, "from_version")
    _positive_or_zero(to_version, "to_version")
    if to_version < from_version:
        raise UnsupportedSchemaVersionError("schema downgrade is not supported")
    by_from: dict[int, SchemaMigration] = {}
    names: set[str] = set()
    for migration in migrations:
        if not isinstance(migration.name, str) or not migration.name.strip():
            raise IncompleteMigrationChainError("migration names must be non-empty text")
        if migration.name in names:
            raise IncompleteMigrationChainError(f"duplicate migration name: {migration.name}")
        names.add(migration.name)
        if migration.to_version != migration.from_version + 1:
            raise IncompleteMigrationChainError(
                f"{migration.name} must migrate exactly one adjacent version",
            )
        if migration.from_version in by_from:
            raise IncompleteMigrationChainError(
                f"duplicate migration from schema version {migration.from_version}",
            )
        by_from[migration.from_version] = migration
    chain: list[SchemaMigration] = []
    for version in range(from_version, to_version):
        migration = by_from.get(version)
        if (
            migration is None or migration.to_version != version + 1
            or not callable(migration.apply)
        ):
            raise IncompleteMigrationChainError(
                f"schema migration v{version}->v{version + 1} is missing or invalid",
            )
        chain.append(migration)
    extras = [version for version in by_from if version < from_version or version >= to_version]
    if extras:
        raise IncompleteMigrationChainError(
            f"migration chain contains steps outside requested range: {sorted(extras)}",
        )
    return tuple(chain)


def apply_schema_migrations(
    connection: sqlite3.Connection,
    *,
    supported_version: int,
    migrations: Iterable[SchemaMigration],
    validate: Callable[[sqlite3.Connection, int], Any] | None = None,
) -> MigrationReport:
    """Apply an adjacent chain atomically and leave the connection untouched on failure.

    The function refuses an existing transaction because committing or rolling it
    back would take ownership away from its caller. Migration callbacks must use
    parameterized ``execute`` calls and must not commit or run ``executescript``.
    """
    _positive_or_zero(supported_version, "supported_version")
    if connection.in_transaction:
        raise SchemaMigrationError("schema migration requires an idle SQLite connection")
    inspection = inspect_schema_version(connection, supported_version=supported_version)
    if inspection.status == "partial" or inspection.version is None:
        raise PartialSchemaError(inspection.detail or "schema version is incomplete")
    if inspection.status == "future":
        raise UnsupportedSchemaVersionError(inspection.detail or "database schema is newer")
    before = inspection.version
    if before == supported_version:
        return MigrationReport(before, before, ())
    chain = validate_migration_chain(
        migrations, from_version=before, to_version=supported_version,
    )
    applied: list[str] = []
    connection.execute("BEGIN IMMEDIATE")
    try:
        for migration in chain:
            actual = _read_version(connection)
            if actual != migration.from_version:
                raise PartialSchemaError(
                    f"migration {migration.name} expected v{migration.from_version}, "
                    f"found v{actual}",
                )
            migration.apply(connection)
            if _read_version(connection) != actual:
                raise PartialSchemaError(
                    f"migration {migration.name} changed schema_version outside the runner",
                )
            cursor = connection.execute(
                "UPDATE schema_version SET version=? WHERE version=?",
                (migration.to_version, migration.from_version),
            )
            if cursor.rowcount != 1:
                raise PartialSchemaError("schema_version changed while the migration lock was held")
            applied.append(migration.name)
        if validate is not None and validate(connection, supported_version) is False:
            raise PartialSchemaError("post-migration validation returned false")
        connection.commit()
    except BaseException as exc:
        if connection.in_transaction:
            connection.rollback()
        if isinstance(exc, SchemaMigrationError):
            raise
        failing_step = (
            chain[len(applied)].name if len(applied) < len(chain)
            else "post-migration validation"
        )
        raise MigrationApplyError(
            f"migration failed at {failing_step}; all changes were rolled back",
        ) from exc
    return MigrationReport(before, supported_version, tuple(applied))


def _read_version(connection: sqlite3.Connection) -> int:
    rows = connection.execute("SELECT version FROM schema_version").fetchall()
    if len(rows) != 1:
        raise PartialSchemaError("schema_version row changed during migration")
    try:
        return int(rows[0][0])
    except (TypeError, ValueError, OverflowError) as exc:
        raise PartialSchemaError("schema_version value changed to a non-integer") from exc


def _positive_or_zero(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


__all__ = [
    "IncompleteMigrationChainError", "MigrationApplyError", "MigrationReport",
    "PartialSchemaError", "SchemaInspection", "SchemaMigration", "SchemaMigrationError",
    "UnsupportedSchemaVersionError", "apply_schema_migrations", "inspect_schema_version",
    "validate_migration_chain",
]
