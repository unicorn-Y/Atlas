"""SQLite persistence for multi-agent teams (W9-3).

Three tables back the TeamCoordinator: ``teams``, ``tasks`` and ``messages``.
Every operation opens its own short-lived connection so the store is safe to use
from threads and event loops without sharing a sqlite3 handle; WAL keeps readers
from blocking the coordinator's writes. The constructor is inert: no directory,
file or schema is created until the first operation.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.config import get_config

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS teams (
        team_id TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        goal TEXT NOT NULL DEFAULT '',
        workspace TEXT NOT NULL DEFAULT '',
        conversation_id TEXT NOT NULL DEFAULT '',
        members_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        team_id TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        owner TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        result_json TEXT NOT NULL DEFAULT 'null',
        artifacts_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS messages (
        message_id TEXT PRIMARY KEY,
        team_id TEXT NOT NULL,
        from_member TEXT NOT NULL,
        to_member TEXT NOT NULL DEFAULT 'all',
        kind TEXT NOT NULL DEFAULT 'update',
        body TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_tasks_team_id ON tasks(team_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_team_id ON messages(team_id)",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _default_path() -> Path:
    return get_config().db_path.with_name("teams.db")


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _json_field(value: dict[str, Any], name: str, default: Any) -> str:
    """Serialize ``name``; an explicit ``<name>_json`` key is treated as pre-encoded."""
    encoded_name = f"{name}_json"
    if name not in value and encoded_name in value:
        raw = value[encoded_name]
        return raw if isinstance(raw, str) else _dumps(default if raw is None else raw)
    raw = value.get(name)
    return _dumps(default if raw is None else raw)


def _decode_team(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["members"] = _loads(data.pop("members_json", None), [])
    return data


def _decode_task(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["depends_on"] = _loads(data.pop("depends_on_json", None), [])
    data["result"] = _loads(data.pop("result_json", None), None)
    data["artifacts"] = _loads(data.pop("artifacts_json", None), [])
    return data


class TeamStore:
    """Team/task/message persistence with a fresh connection per operation."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else _default_path()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        for statement in _SCHEMA:
            db.execute(statement)
        db.commit()
        return db

    # -- teams --


    def save_team(self, team: dict[str, Any]) -> dict[str, Any]:
        team_id = str(team.get("team_id") or "").strip()
        if not team_id:
            raise ValueError("team_id is required")
        now = _now()
        record = {
            "team_id": team_id,
            "name": str(team.get("name") or ""),
            "goal": str(team.get("goal") or ""),
            "workspace": str(team.get("workspace") or ""),
            "conversation_id": str(team.get("conversation_id") or ""),
            "members_json": _json_field(team, "members", []),
            "created_at": str(team.get("created_at") or now),
            "updated_at": str(team.get("updated_at") or now),
        }
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO teams
                    (team_id, name, goal, workspace, conversation_id, members_json,
                     created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(team_id) DO UPDATE SET
                     name=excluded.name,
                     goal=excluded.goal,
                     workspace=excluded.workspace,
                     conversation_id=excluded.conversation_id,
                     members_json=excluded.members_json,
                     updated_at=excluded.updated_at""",
                (
                    record["team_id"],
                    record["name"],
                    record["goal"],
                    record["workspace"],
                    record["conversation_id"],
                    record["members_json"],
                    record["created_at"],
                    record["updated_at"],
                ),
            )
        return {
            "team_id": record["team_id"],
            "name": record["name"],
            "goal": record["goal"],
            "workspace": record["workspace"],
            "conversation_id": record["conversation_id"],
            "members": _loads(record["members_json"], []),
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }

    def get_team(self, team_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM teams WHERE team_id = ?", (team_id,)).fetchone()
        return None if row is None else _decode_team(row)

    def list_teams(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT * FROM teams ORDER BY created_at, team_id"
            ).fetchall()
        return [_decode_team(row) for row in rows]

    def delete_team(self, team_id: str) -> bool:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM tasks WHERE team_id = ?", (team_id,))
            db.execute("DELETE FROM messages WHERE team_id = ?", (team_id,))
            cursor = db.execute("DELETE FROM teams WHERE team_id = ?", (team_id,))
            return cursor.rowcount > 0

    # -- tasks --


    def upsert_task(self, task: dict[str, Any]) -> dict[str, Any]:
        task_id = str(task.get("task_id") or "").strip()
        team_id = str(task.get("team_id") or "").strip()
        if not task_id or not team_id:
            raise ValueError("task_id and team_id are required")
        now = _now()
        record = {
            "task_id": task_id,
            "team_id": team_id,
            "title": str(task.get("title") or ""),
            "description": str(task.get("description") or ""),
            "owner": None if task.get("owner") is None else str(task.get("owner")),
            "status": str(task.get("status") or "pending"),
            "depends_on_json": _json_field(task, "depends_on", []),
            "result_json": _json_field(task, "result", None),
            "artifacts_json": _json_field(task, "artifacts", []),
            "created_at": str(task.get("created_at") or now),
            "updated_at": str(task.get("updated_at") or now),
        }
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO tasks
                    (task_id, team_id, title, description, owner, status, depends_on_json,
                     result_json, artifacts_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET
                     team_id=excluded.team_id,
                     title=excluded.title,
                     description=excluded.description,
                     owner=excluded.owner,
                     status=excluded.status,
                     depends_on_json=excluded.depends_on_json,
                     result_json=excluded.result_json,
                     artifacts_json=excluded.artifacts_json,
                     updated_at=excluded.updated_at""",
                (
                    record["task_id"],
                    record["team_id"],
                    record["title"],
                    record["description"],
                    record["owner"],
                    record["status"],
                    record["depends_on_json"],
                    record["result_json"],
                    record["artifacts_json"],
                    record["created_at"],
                    record["updated_at"],
                ),
            )
        return {
            "task_id": record["task_id"],
            "team_id": record["team_id"],
            "title": record["title"],
            "description": record["description"],
            "owner": record["owner"],
            "status": record["status"],
            "depends_on": _loads(record["depends_on_json"], []),
            "result": _loads(record["result_json"], None),
            "artifacts": _loads(record["artifacts_json"], []),
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return None if row is None else _decode_task(row)

    def list_tasks(self, team_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE team_id = ? ORDER BY created_at, task_id",
                (team_id,),
            ).fetchall()
        return [_decode_task(row) for row in rows]

    def claim_task(self, team_id: str, task_id: str, owner: str) -> dict[str, Any] | None:
        """Atomically claim one pending task; ``None`` when it is not claimable.

        The single conditional UPDATE is the authority: two concurrent claims
        cannot both report success because SQLite serializes the writers. A
        pending row that is already assigned to ``owner`` is claimable — the
        coordinator validates ownership, and refusing here would strand every
        board row created with a pre-assigned owner.
        """
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                """UPDATE tasks
                   SET status = 'in_progress', owner = ?, updated_at = ?
                   WHERE task_id = ? AND team_id = ? AND status = 'pending'
                     AND (owner IS NULL OR owner = ?)""",
                (owner, _now(), task_id, team_id, owner),
            )
            if cursor.rowcount != 1:
                return None
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return None if row is None else _decode_task(row)

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        columns: dict[str, Any] = {}
        for name, value in fields.items():
            if name == "depends_on":
                columns["depends_on_json"] = _dumps(value if value is not None else [])
            elif name == "result":
                columns["result_json"] = _dumps(value)
            elif name == "artifacts":
                columns["artifacts_json"] = _dumps(value if value is not None else [])
            elif name in {"title", "description", "owner", "status"}:
                columns[name] = value
            else:
                raise ValueError(f"unsupported task field: {name}")
        columns["updated_at"] = _now()
        assignments = ", ".join(f"{column} = ?" for column in columns)
        values = [*columns.values(), task_id]
        with closing(self._connect()) as db, db:
            cursor = db.execute(f"UPDATE tasks SET {assignments} WHERE task_id = ?", values)
            if cursor.rowcount != 1:
                raise KeyError(f"task not found: {task_id}")
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"task not found: {task_id}")
        return _decode_task(row)

    # -- messages --


    def add_message(self, message: dict[str, Any]) -> dict[str, Any]:
        message_id = str(message.get("message_id") or "").strip()
        team_id = str(message.get("team_id") or "").strip()
        if not message_id or not team_id:
            raise ValueError("message_id and team_id are required")
        record = {
            "message_id": message_id,
            "team_id": team_id,
            "from_member": str(message.get("from_member") or ""),
            "to_member": str(message.get("to_member") or "all"),
            "kind": str(message.get("kind") or "update"),
            "body": str(message.get("body") or ""),
            "created_at": str(message.get("created_at") or _now()),
        }
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO messages
                    (message_id, team_id, from_member, to_member, kind, body, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["message_id"],
                    record["team_id"],
                    record["from_member"],
                    record["to_member"],
                    record["kind"],
                    record["body"],
                    record["created_at"],
                ),
            )
        return dict(record)

    def list_messages(self, team_id: str, limit: int = 200) -> list[dict[str, Any]]:
        capped = max(1, min(10_000, int(limit)))
        with closing(self._connect()) as db, db:
            rows = db.execute(
                """SELECT message_id, team_id, from_member, to_member, kind, body, created_at
                   FROM (
                       SELECT messages.*, rowid AS seq FROM messages
                       WHERE team_id = ?
                       ORDER BY created_at DESC, seq DESC
                       LIMIT ?
                   ) ORDER BY created_at ASC, seq ASC""",
                (team_id, capped),
            ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        """No persistent handle is held; kept for lifecycle symmetry."""
