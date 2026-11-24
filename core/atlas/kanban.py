# Atlas adaptation informed by NousResearch/hermes-agent tools/kanban_tools.py
# and tools/kanban_tools_schemas.py at 330d9d6df9c7bffe125ba0ae64a0abc488a7d2c3 (MIT).
"""Persistent Atlas task boards and dependency-aware task cards."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

STATUSES = {"todo", "running", "blocked", "review", "done"}
_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_DATABASES: set[str] = set()

_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS kanban_boards (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS kanban_tasks (
        id TEXT PRIMARY KEY, board_id TEXT NOT NULL REFERENCES kanban_boards(id) ON DELETE CASCADE,
        title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', assignee TEXT NOT NULL DEFAULT '',
        dependencies TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'todo',
        output TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
        timeout_seconds INTEGER NOT NULL DEFAULT 1800,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX IF NOT EXISTS kanban_tasks_board_status ON kanban_tasks(board_id, status);
"""


class KanbanStore:
    def __init__(self, database: Path, *, legacy_database: Path | None = None) -> None:
        self.database = Path(database).resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        # Schema creation + legacy import are deferred to the first connection,
        # which every read/write enters from its worker thread. Constructing a
        # store must never block the event loop while another connection holds
        # the database lock.
        self._legacy_database = (
            Path(legacy_database).resolve() if legacy_database is not None else None
        )

    def _ensure_initialized(self, db: sqlite3.Connection) -> None:
        """Create the schema and import legacy boards exactly once per database."""
        key = str(self.database).casefold()
        with _SCHEMA_LOCK:
            if key in _INITIALIZED_DATABASES:
                return
            db.executescript(_SCHEMA_SQL)
            columns = {row[1] for row in db.execute("PRAGMA table_info(kanban_tasks)")}
            if "attempts" not in columns:
                db.execute("ALTER TABLE kanban_tasks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "max_attempts" not in columns:
                db.execute("ALTER TABLE kanban_tasks ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 3")
            if "timeout_seconds" not in columns:
                db.execute("ALTER TABLE kanban_tasks ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 1800")
            if "revision" not in columns:
                db.execute("ALTER TABLE kanban_tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            db.execute("CREATE TABLE IF NOT EXISTS kanban_task_runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL, output TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS atlas_migrations (id TEXT PRIMARY KEY)")
            migrated = db.execute(
                "SELECT 1 FROM atlas_migrations WHERE id='kanban-from-atlas-db-v1'"
            ).fetchone()
            legacy = self._legacy_database
            if not migrated and legacy is not None and legacy != self.database:
                if legacy.exists():
                    with sqlite3.connect(legacy, timeout=15) as source:
                        tables = {row[0] for row in source.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )}
                        if {"kanban_boards", "kanban_tasks"} <= tables:
                            db.executemany(
                                "INSERT OR IGNORE INTO kanban_boards(id,name,created_at) VALUES(?,?,?)",
                                source.execute("SELECT id,name,created_at FROM kanban_boards"),
                            )
                            db.executemany(
                                "INSERT OR IGNORE INTO kanban_tasks "
                                "(id,board_id,title,description,assignee,dependencies,status,output,"
                                "run_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                source.execute(
                                    "SELECT id,board_id,title,description,assignee,dependencies,"
                                    "status,output,run_id,created_at,updated_at FROM kanban_tasks"
                                ),
                            )
                db.execute("INSERT INTO atlas_migrations(id) VALUES('kanban-from-atlas-db-v1')")
                db.commit()
            _INITIALIZED_DATABASES.add(key)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=15)
        db.execute("PRAGMA busy_timeout=15000")
        self._ensure_initialized(db)
        return db

    def boards(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM kanban_boards ORDER BY created_at")]

    def create_board(self, name: str, board_id: str | None = None) -> dict[str, Any]:
        name = name.strip()
        if not name or len(name) > 120:
            raise ValueError("board name must be 1 to 120 characters")
        identifier = board_id or re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or uuid.uuid4().hex
        with self._connect() as db:
            db.execute("INSERT INTO kanban_boards(id,name) VALUES (?,?)", (identifier, name))
        return {"id": identifier, "name": name}

    def tasks(self, board_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM kanban_tasks WHERE board_id=? ORDER BY created_at", (board_id,))
            return [{**dict(row), "dependencies": json.loads(row["dependencies"])} for row in rows]

    def create_task(self, board_id: str, value: dict[str, Any]) -> dict[str, Any]:
        title = value.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 500:
            raise ValueError("title must be a non-empty string up to 500 characters")
        dependencies = value.get("dependencies", [])
        if not isinstance(dependencies, list) or any(not isinstance(dep, str) for dep in dependencies):
            raise ValueError("dependencies must be a list of task ids")
        task_id = str(value.get("id") or uuid.uuid4().hex)
        status = str(value.get("status", "todo"))
        if status not in STATUSES:
            raise ValueError("invalid task status")
        max_attempts = int(value.get("max_attempts", 3))
        timeout_seconds = int(value.get("timeout_seconds", 1800))
        if not 1 <= max_attempts <= 10 or not 1 <= timeout_seconds <= 86400:
            raise ValueError("max_attempts must be 1..10 and timeout_seconds 1..86400")
        with self._connect() as db:
            if db.execute("SELECT 1 FROM kanban_boards WHERE id=?", (board_id,)).fetchone() is None:
                raise KeyError("board not found")
            for dep in dependencies:
                if db.execute("SELECT 1 FROM kanban_tasks WHERE id=? AND board_id=?", (dep, board_id)).fetchone() is None:
                    raise ValueError(f"unknown dependency: {dep}")
            db.execute("INSERT INTO kanban_tasks(id,board_id,title,description,assignee,dependencies,status,run_id,max_attempts,timeout_seconds) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (task_id, board_id, title.strip(), str(value.get("description", "")),
                        str(value.get("assignee", "")), json.dumps(dependencies), status,
                        str(value.get("run_id", "")), max_attempts, timeout_seconds))
        return next(task for task in self.tasks(board_id) if task["id"] == task_id)
    def update_task(self, board_id: str, task_id: str, changes: dict[str, Any],
                    expected_revision: int | None = None) -> dict[str, Any]:
        """CAS one authorized task mutation against its per-mutation revision.

        ``expected_revision`` is the caller's last-read revision: a mismatch
        raises instead of overwriting newer work (Agent Teams task DAG parity).
        Every committed mutation bumps the revision.
        """
        allowed = {"title", "description", "assignee", "dependencies", "status", "output", "run_id", "max_attempts", "timeout_seconds"}
        if set(changes) - allowed:
            raise ValueError("unsupported task fields")
        if expected_revision is not None and (
            not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
        ):
            raise ValueError("expected_revision must be an integer")
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM kanban_tasks WHERE id=? AND board_id=?", (task_id, board_id),
            ).fetchone()
            if row is None:
                raise KeyError("task not found")
            current = {**dict(row), "dependencies": json.loads(row["dependencies"])}
            if expected_revision is not None and int(current["revision"]) != int(expected_revision):
                raise ValueError(
                    f"task revision conflict: expected revision {expected_revision}, "
                    f"current revision {current['revision']}; re-read the task and retry")
            merged = {**current, **changes}
            if merged["status"] not in STATUSES:
                raise ValueError("invalid task status")
            if not 1 <= int(merged.get("max_attempts", 3)) <= 10 or not 1 <= int(merged.get("timeout_seconds", 1800)) <= 86400:
                raise ValueError("max_attempts must be 1..10 and timeout_seconds 1..86400")
            deps = merged.get("dependencies", [])
            if not isinstance(deps, list) or task_id in deps:
                raise ValueError("invalid or self-referential dependencies")
            by_id = {
                task_id_: {**dict(task_row), "dependencies": json.loads(task_row["dependencies"])}
                for task_id_, task_row in (
                    (r["id"], r) for r in db.execute(
                        "SELECT * FROM kanban_tasks WHERE board_id=?", (board_id,)).fetchall())
            }
            visiting: set[str] = set()
            visited: set[str] = set()

            def visit(node: str) -> None:
                if node in visiting:
                    raise ValueError("dependency cycle")
                if node in visited:
                    return
                visiting.add(node)
                dependencies_for_node = deps if node == task_id else by_id.get(node, {}).get("dependencies", [])
                for dependency in dependencies_for_node:
                    if dependency == task_id or dependency not in by_id:
                        raise ValueError(f"invalid dependency: {dependency}")
                    visit(dependency)
                visiting.remove(node)
                visited.add(node)

            visit(task_id)
            if merged["status"] == "running" and any(
                by_id.get(dep, {}).get("status") != "done" for dep in deps
            ):
                raise ValueError("dependencies must be done before a task can run")
            db.execute("UPDATE kanban_tasks SET title=?,description=?,assignee=?,dependencies=?,status=?,output=?,run_id=?,max_attempts=?,timeout_seconds=?,revision=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND board_id=?",
                       (merged["title"], merged["description"], merged["assignee"], json.dumps(deps),
                        merged["status"], merged["output"], merged["run_id"], merged["max_attempts"],
                        merged["timeout_seconds"], int(current["revision"]) + 1, task_id, board_id))
            if merged["status"] != current["status"] or ("output" in changes and merged["output"] != current["output"]):
                db.execute("INSERT INTO kanban_task_runs(id,task_id,status,output,finished_at) VALUES(?,?,?,?,?)",
                           (str(uuid.uuid4()), task_id, merged["status"], str(merged["output"])[-20000:],
                            None if merged["status"] == "running" else __import__("datetime").datetime.now().isoformat()))
        return next(task for task in self.tasks(board_id) if task["id"] == task_id)

    def delete_task(self, board_id: str, task_id: str) -> None:
        """Remove a newly-created task when its TaskCreated hook blocks creation."""
        with self._connect() as db:
            db.execute("DELETE FROM kanban_tasks WHERE board_id=? AND id=?", (board_id, task_id))

    def dispatch_ready(self, board_id: str, *, concurrency: int = 3) -> list[dict[str, Any]]:
        """Atomically claim dependency-ready tasks up to the board's concurrency limit."""
        if not 1 <= concurrency <= 32:
            raise ValueError("concurrency must be 1..32")
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("SELECT COUNT(*) FROM kanban_tasks WHERE board_id=? AND status='running'", (board_id,)).fetchone()[0]
            slots = max(0, concurrency - int(active))
            if not slots:
                return []
            rows = db.execute("SELECT * FROM kanban_tasks WHERE board_id=? AND status='todo' ORDER BY created_at", (board_id,)).fetchall()
            claimed = []
            for row in rows:
                if len(claimed) >= slots:
                    break
                deps = json.loads(row["dependencies"])
                if any(db.execute("SELECT status FROM kanban_tasks WHERE id=?", (dep,)).fetchone()[0] != "done" for dep in deps):
                    continue
                db.execute("UPDATE kanban_tasks SET status='running',attempts=attempts+1,revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
                db.execute("INSERT INTO kanban_task_runs(id,task_id,status,output) VALUES(?,?,?,?)",
                           (str(uuid.uuid4()), row["id"], "running", ""))
                claimed.append(row["id"])
            return [dict(db.execute("SELECT * FROM kanban_tasks WHERE id=?", (task_id,)).fetchone()) for task_id in claimed]

    def record_failure(self, board_id: str, task_id: str, detail: str) -> dict[str, Any]:
        current = next((item for item in self.tasks(board_id) if item["id"] == task_id), None)
        if current is None: raise KeyError("task not found")
        next_status = "todo" if int(current["attempts"]) < int(current["max_attempts"]) else "blocked"
        return self.update_task(board_id, task_id, {"status": next_status, "output": detail[-20000:]})

    def run_history(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM kanban_task_runs WHERE task_id=? ORDER BY started_at DESC", (task_id,))]


def available_role_profiles() -> list[str]:
    """Return profile ids only; descriptions, credentials and profile settings stay private."""
    from atlas.config import get_config
    from atlas.task_artifacts import TomlRecordStore, seed_profiles
    store = TomlRecordStore(get_config().db_path.parent, "profiles")
    seed_profiles(store)
    return sorted(str(profile["id"]) for profile in store.list() if profile.get("id"))


def atlas_kanban_store() -> KanbanStore:
    """Use a dedicated SQLite file so live run/session writes cannot block board updates.

    Construction is deliberately inert: the schema and the one-time legacy
    import happen on the first connection, which every operation opens from its
    caller's worker thread. A synchronous factory here used to run DDL against
    a possibly locked database directly on the event loop.
    """
    from atlas.config import get_config

    legacy_database = Path(get_config().db_path).resolve()
    database = legacy_database.with_name("kanban.db")
    return KanbanStore(
        database,
        legacy_database=None if database == legacy_database else legacy_database,
    )
