#!/usr/bin/env python3
"""SQLite schema gate for the Atlas SessionDB.

The runtime schema lives in ``core/atlas/engine/state/atlas_state_common.py`` as
plain SQL constants. Importing that module pulls the Atlas runtime dependency
tree, which is unnecessary for a schema contract check, so this script extracts
the DDL constants with :mod:`ast` and applies them to an in-memory SQLite
database instead.

Checks performed:
  * ``SCHEMA_VERSION`` and ``SESSION_EVENTS_SCHEMA_VERSION`` are integers and agree.
  * The canonical schema applies cleanly twice (idempotent ``IF NOT EXISTS`` DDL).
  * Core tables and the append-only ``session_events`` triggers exist.
  * ``session_events`` rejects UPDATE and DELETE.

Exit codes: 0 = pass, 1 = schema contract violation, 2 = cannot run.
"""

from __future__ import annotations

import argparse
import ast
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_SOURCE = REPO_ROOT / "core" / "atlas" / "engine" / "state" / "atlas_state_common.py"

REQUIRED_CONSTANTS = (
    "_BASE_SCHEMA_SQL",
    "SESSION_EVENTS_V32_DDL",
    "SCHEMA_VERSION",
    "SESSION_EVENTS_SCHEMA_VERSION",
)
REQUIRED_TABLES = (
    "schema_version",
    "sessions",
    "messages",
    "session_events",
    "session_model_usage",
)
REQUIRED_TRIGGERS = ("session_events_no_update", "session_events_no_delete")
REQUIRED_COLUMNS = {
    "sessions": ("id", "source", "started_at", "message_count"),
    "messages": ("id", "session_id", "role", "content", "timestamp"),
    "session_events": ("seq", "session_id", "event_type", "payload_json", "created_at"),
}


class SchemaError(RuntimeError):
    """The schema contract is not satisfied."""


def extract_constants(path: Path) -> dict[str, Any]:
    """Read module-level literal assignments without importing the module."""
    if not path.is_file():
        raise SchemaError(f"schema source not found: {path}")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    values: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id not in REQUIRED_CONSTANTS:
            continue
        try:
            values[target.id] = ast.literal_eval(node.value)
        except (ValueError, SyntaxError) as exc:
            raise SchemaError(f"{target.id} is not a literal constant: {exc}") from exc
    missing = [name for name in REQUIRED_CONSTANTS if name not in values]
    if missing:
        raise SchemaError(f"missing schema constants in {path}: {', '.join(missing)}")
    return values


def build_schema_sql(values: dict[str, Any]) -> str:
    base = values["_BASE_SCHEMA_SQL"]
    events = values["SESSION_EVENTS_V32_DDL"]
    if not isinstance(base, str):
        raise SchemaError("_BASE_SCHEMA_SQL must be a string")
    if not isinstance(events, tuple) or not all(isinstance(item, str) for item in events):
        raise SchemaError("SESSION_EVENTS_V32_DDL must be a tuple of SQL strings")
    # Mirrors ``SCHEMA_SQL = _BASE_SCHEMA_SQL + ";\n".join(SESSION_EVENTS_V32_DDL) + ";\n"``.
    return base + ";\n".join(events) + ";\n"


def check_schema(values: dict[str, Any]) -> dict[str, Any]:
    schema_version = values["SCHEMA_VERSION"]
    events_version = values["SESSION_EVENTS_SCHEMA_VERSION"]
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        raise SchemaError("SCHEMA_VERSION must be an integer")
    if not isinstance(events_version, int) or isinstance(events_version, bool):
        raise SchemaError("SESSION_EVENTS_SCHEMA_VERSION must be an integer")
    if schema_version != events_version:
        raise SchemaError(
            "SCHEMA_VERSION and SESSION_EVENTS_SCHEMA_VERSION disagree: "
            f"{schema_version} != {events_version}"
        )

    schema_sql = build_schema_sql(values)
    conn = sqlite3.connect(":memory:")
    try:
        # Twice: every statement is IF NOT EXISTS, so a second application must be a no-op.
        conn.executescript(schema_sql)
        conn.executescript(schema_sql)

        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        missing_tables = [name for name in REQUIRED_TABLES if name not in tables]
        if missing_tables:
            raise SchemaError(f"missing required tables: {', '.join(missing_tables)}")

        triggers = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        missing_triggers = [name for name in REQUIRED_TRIGGERS if name not in triggers]
        if missing_triggers:
            raise SchemaError(f"missing append-only triggers: {', '.join(missing_triggers)}")

        for table, expected_columns in REQUIRED_COLUMNS.items():
            actual = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
            missing = [name for name in expected_columns if name not in actual]
            if missing:
                raise SchemaError(f"{table} is missing columns: {', '.join(missing)}")

        # The append-only contract must be enforced by the database, not by callers.
        conn.execute(
            "INSERT INTO sessions (id, source, started_at) VALUES ('schema-gate', 'gate', 0)"
        )
        conn.execute(
            "INSERT INTO session_events (session_id, event_type, payload_json, created_at) "
            "VALUES ('schema-gate', 'gate', '{}', '1970-01-01T00:00:00Z')"
        )
        for statement, verb in (
            ("UPDATE session_events SET event_type = 'tampered'", "UPDATE"),
            ("DELETE FROM session_events", "DELETE"),
        ):
            try:
                conn.execute(statement)
            except sqlite3.DatabaseError as exc:
                if "append-only" not in str(exc):
                    raise SchemaError(
                        f"session_events {verb} failed for an unexpected reason: {exc}"
                    ) from exc
            else:
                raise SchemaError(f"session_events accepted {verb}; append-only triggers are inert")
    finally:
        conn.close()

    return {
        "schema_version": schema_version,
        "session_events_schema_version": events_version,
        "tables": len(tables),
        "triggers": len(triggers),
        "source": str(SCHEMA_SOURCE.relative_to(REPO_ROOT)).replace("\\", "/"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check_sqlite_schema", description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    try:
        values = extract_constants(SCHEMA_SOURCE)
        result = check_schema(values)
    except SchemaError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"sqlite schema check: FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, SyntaxError, sqlite3.Error) as exc:
        print(f"sqlite schema check: cannot run: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"ok": True, **result}, indent=2))
    else:
        print(
            "sqlite schema check: OK "
            f"(version {result['schema_version']}, {result['tables']} tables, "
            f"{result['triggers']} triggers, append-only enforced)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
