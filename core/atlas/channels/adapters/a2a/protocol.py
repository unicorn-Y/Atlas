"""A2A task model, JSON-RPC 2.0 framing and the shared TaskStore.

Wire shape follows A2A v0.2: a ``Task`` carries ``id``/``contextId``/``status``
(``state`` + ISO timestamp + optional message) plus ``artifacts``; a message is
a list of discriminated ``Part`` objects (text/file/data).  Task state changes
go through :meth:`Task.transition`, which enforces ``_TRANSITIONS`` — an illegal
move (e.g. ``completed`` → ``working``) raises :class:`InvalidTaskTransition`
instead of silently corrupting a peer's view of the task.

:class:`TaskStore` keeps tasks in memory and, when a path is supplied, mirrors
every write into sqlite so tasks survive a restart.  The lock is a re-entrant
threading lock (no awaits inside the critical section) which makes the store
safe for both async handlers and sync callers such as tests.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

# -- JSON-RPC / A2A error codes -------------------------------------------------
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_TASK_NOT_FOUND = -32001
ERR_TASK_NOT_CANCELABLE = -32002
ERR_UNAUTHORIZED = -32000

METHOD_SEND = "message/send"
METHOD_STREAM = "message/stream"
METHOD_TASKS_GET = "tasks/get"
METHOD_TASKS_CANCEL = "tasks/cancel"

ROLE_USER = "user"
ROLE_AGENT = "agent"


class TaskState(StrEnum):
    """A2A task lifecycle states."""

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    CANCELED = "canceled"
    FAILED = "failed"
    UNKNOWN = "unknown"


TERMINAL_STATES = frozenset({TaskState.COMPLETED, TaskState.CANCELED, TaskState.FAILED})
#: Active states a ``tasks/cancel`` request may move to ``canceled``.
CANCELABLE_STATES = frozenset(
    {TaskState.SUBMITTED, TaskState.WORKING, TaskState.INPUT_REQUIRED}
)

#: Legal transitions. ``working -> working`` models progress reports; terminal
#: states never move again (a retry creates a new task, the old one is history).
_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.SUBMITTED: frozenset(
        {
            TaskState.WORKING,
            TaskState.INPUT_REQUIRED,
            TaskState.COMPLETED,
            TaskState.CANCELED,
            TaskState.FAILED,
        }
    ),
    TaskState.WORKING: frozenset(
        {
            TaskState.WORKING,
            TaskState.INPUT_REQUIRED,
            TaskState.COMPLETED,
            TaskState.CANCELED,
            TaskState.FAILED,
        }
    ),
    TaskState.INPUT_REQUIRED: frozenset(
        {
            TaskState.WORKING,
            TaskState.COMPLETED,
            TaskState.CANCELED,
            TaskState.FAILED,
        }
    ),
    TaskState.COMPLETED: frozenset(),
    TaskState.CANCELED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.UNKNOWN: frozenset(),
}


class InvalidTaskTransition(RuntimeError):  # noqa: N818 - name fixed by the A2A contract
    """Raised for a task state change outside :data:`_TRANSITIONS`."""


class TaskNotFound(KeyError):  # noqa: N818 - name fixed by the A2A contract
    """Raised by store lookups that require an existing task."""


def now_iso(timestamp: float | None = None) -> str:
    """ISO-8601 UTC timestamp with millisecond precision."""
    value = time.time() if timestamp is None else float(timestamp)
    return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(value: Any, *, default: float = 0.0) -> float:
    """Parse an ISO-8601 timestamp (or a numeric epoch) into seconds."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return default
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return default


def new_task_id() -> str:
    return "task-" + uuid.uuid4().hex[:16]


def new_context_id() -> str:
    return "ctx-" + uuid.uuid4().hex[:16]


def new_message_id() -> str:
    return uuid.uuid4().hex


def jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}


@dataclass(slots=True)
class Part:
    """One message part: ``text`` (default), ``file`` or ``data``."""

    kind: str = "text"
    text: str = ""
    url: str = ""
    filename: str = ""
    mime_type: str = ""
    data: Any = None

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "file":
            return {
                "kind": "file",
                "file": {
                    "uri": self.url,
                    "name": self.filename,
                    "mimeType": self.mime_type,
                },
            }
        if self.kind == "data":
            return {"kind": "data", "data": self.data, "mimeType": self.mime_type}
        return {"kind": "text", "text": self.text, "mimeType": self.mime_type or "text/plain"}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Part:
        if not isinstance(payload, dict):
            raise ValueError("part must be a JSON object")
        kind = str(payload.get("kind") or payload.get("type") or "text").lower()
        if kind == "file":
            file = payload.get("file") if isinstance(payload.get("file"), dict) else {}
            return cls(
                kind="file",
                url=str(file.get("uri") or file.get("url") or payload.get("url") or ""),
                filename=str(file.get("name") or file.get("filename") or ""),
                mime_type=str(file.get("mimeType") or payload.get("mimeType") or ""),
            )
        if kind == "data":
            return cls(
                kind="data",
                data=payload.get("data"),
                mime_type=str(payload.get("mimeType") or ""),
            )
        return cls(
            kind="text",
            text=str(payload.get("text") or ""),
            mime_type=str(payload.get("mimeType") or "text/plain"),
        )


@dataclass(slots=True)
class Artifact:
    """A task output artifact (A2A ``Artifact``)."""

    artifact_id: str
    parts: list[Part] = field(default_factory=list)
    name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "artifactId": self.artifact_id,
            "parts": [part.to_dict() for part in self.parts],
        }
        if self.name:
            payload["name"] = self.name
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Artifact:
        if not isinstance(payload, dict):
            raise ValueError("artifact must be a JSON object")
        artifact_id = str(payload.get("artifactId") or payload.get("artifact_id") or "")
        if not artifact_id:
            artifact_id = f"artifact-{uuid.uuid4().hex[:12]}"
        raw_parts = payload.get("parts")
        parts = [Part.from_dict(item) for item in raw_parts or [] if isinstance(item, dict)]
        return cls(
            artifact_id=artifact_id,
            parts=parts,
            name=str(payload.get("name") or ""),
            metadata=dict(payload.get("metadata") or {}),
        )

    @classmethod
    def text(cls, text: str, *, artifact_id: str = "", name: str = "") -> Artifact:
        return cls(
            artifact_id=artifact_id or f"artifact-{uuid.uuid4().hex[:12]}",
            parts=[Part(kind="text", text=text)],
            name=name,
        )

    def text_content(self) -> str:
        return "\n".join(part.text for part in self.parts if part.kind == "text" and part.text)


@dataclass(slots=True)
class TaskStatus:
    state: TaskState = TaskState.SUBMITTED
    timestamp: float = field(default_factory=time.time)
    message: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": self.state.value, "timestamp": now_iso(self.timestamp)}
        if self.message:
            payload["message"] = copy.deepcopy(self.message)
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TaskStatus:
        if not isinstance(payload, dict):
            raise ValueError("task status must be a JSON object")
        try:
            state = TaskState(str(payload.get("state") or TaskState.UNKNOWN.value))
        except ValueError:
            state = TaskState.UNKNOWN
        message = payload.get("message")
        return cls(
            state=state,
            timestamp=parse_iso(payload.get("timestamp"), default=time.time()),
            message=copy.deepcopy(message) if isinstance(message, dict) else None,
        )

    def text(self) -> str:
        return message_text(self.message or {})


def message_text(message: dict[str, Any]) -> str:
    """Concatenated text of a message's text parts (file/data parts summarized)."""
    parts = message.get("parts") if isinstance(message, dict) else None
    chunks: list[str] = []
    for raw in parts or []:
        if not isinstance(raw, dict):
            continue
        part = Part.from_dict(raw)
        if part.kind == "text" and part.text:
            chunks.append(part.text)
        elif part.kind == "file":
            label = part.filename or "file"
            chunks.append(f"[file: {label}] {part.url}".strip())
        elif part.kind == "data" and part.data is not None:
            try:
                chunks.append(json.dumps(part.data, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                chunks.append(str(part.data))
    return "\n".join(chunks)


def text_message(role: str, text: str, *, context_id: str = "") -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": role,
        "parts": [{"kind": "text", "text": text, "mimeType": "text/plain"}],
        "messageId": new_message_id(),
    }
    if context_id:
        message["contextId"] = context_id
    return message


def extract_text(params: dict[str, Any]) -> str:
    """Text of ``params["message"]`` (tolerates a bare message payload)."""
    message = params.get("message") if isinstance(params, dict) else None
    if not isinstance(message, dict):
        message = params if isinstance(params, dict) else {}
    return message_text(message)


@dataclass(slots=True)
class Task:
    """One A2A task with its status history and artifacts."""

    id: str
    context_id: str
    status: TaskStatus = field(default_factory=TaskStatus)
    history: list[TaskStatus] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def state(self) -> TaskState:
        return self.status.state

    @property
    def is_terminal(self) -> bool:
        return self.status.state in TERMINAL_STATES

    def transition(
        self, state: TaskState, *, message: dict[str, Any] | None = None, now: float | None = None
    ) -> Task:
        """Move to *state*, enforcing :data:`_TRANSITIONS`."""
        target = TaskState(state)
        if target not in _TRANSITIONS.get(self.status.state, frozenset()):
            raise InvalidTaskTransition(
                f"illegal task transition {self.status.state.value!r} -> {target.value!r}"
            )
        self.history.append(
            TaskStatus(state=self.status.state, timestamp=self.status.timestamp,
                       message=copy.deepcopy(self.status.message))
        )
        self.status = TaskStatus(
            state=target,
            timestamp=time.time() if now is None else float(now),
            message=copy.deepcopy(message) if message else None,
        )
        return self

    def set_artifacts(self, artifacts: list[Artifact]) -> Task:
        self.artifacts = list(artifacts)
        return self

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "contextId": self.context_id,
            "status": self.status.to_dict(),
            "history": [item.to_dict() for item in self.history],
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
        }
        if self.metadata:
            payload["metadata"] = copy.deepcopy(self.metadata)
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Task:
        if not isinstance(payload, dict):
            raise ValueError("task must be a JSON object")
        task_id = str(payload.get("id") or "")
        if not task_id:
            raise ValueError("task.id is required")
        context_id = str(payload.get("contextId") or payload.get("context_id") or "")
        return cls(
            id=task_id,
            context_id=context_id,
            status=TaskStatus.from_dict(payload.get("status") or {}),
            history=[TaskStatus.from_dict(item) for item in payload.get("history") or []
                     if isinstance(item, dict)],
            artifacts=[Artifact.from_dict(item) for item in payload.get("artifacts") or []
                       if isinstance(item, dict)],
            metadata=dict(payload.get("metadata") or {}),
        )

    def result_text(self) -> str:
        """Best reply text: status message first, then artifact text parts."""
        status_text = self.status.text()
        if status_text:
            return status_text
        return "\n".join(
            text for text in (artifact.text_content() for artifact in self.artifacts) if text
        )


@dataclass(slots=True)
class ExecutionOutcome:
    """What an executor callback reports back for one task turn."""

    text: str = ""
    state: TaskState = TaskState.COMPLETED
    artifacts: list[Artifact] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class TaskStore:
    """Thread-safe task registry with optional sqlite persistence.

    ``max_tasks`` bounds the in-memory map: when exceeded, the oldest terminal
    tasks are dropped (sqlite rows are kept, so ``get`` can still reload them).
    """

    _SCHEMA = (
        "CREATE TABLE IF NOT EXISTS a2a_tasks ("
        " task_id TEXT PRIMARY KEY,"
        " context_id TEXT NOT NULL,"
        " state TEXT NOT NULL,"
        " payload TEXT NOT NULL,"
        " updated_at REAL NOT NULL)"
    )

    def __init__(self, path: str | Path | None = None, *, max_tasks: int = 500) -> None:
        self._lock = threading.RLock()
        self._tasks: OrderedDict[str, Task] = OrderedDict()
        self.max_tasks = max(1, int(max_tasks))
        self._db: sqlite3.Connection | None = None
        if path:
            self._db = self._open(path)

    def _open(self, path: str | Path) -> sqlite3.Connection:
        db_path = str(path)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(db_path, check_same_thread=False)
        db.execute(self._SCHEMA)
        db.commit()
        rows = db.execute(
            "SELECT payload FROM a2a_tasks ORDER BY updated_at ASC"
        ).fetchall()
        for (payload,) in rows:
            try:
                task = Task.from_dict(json.loads(payload))
            except (ValueError, TypeError, KeyError):
                continue
            self._tasks[task.id] = task
        return db

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()

    # -- writes --------------------------------------------------------------

    def create(
        self,
        context_id: str,
        *,
        task_id: str = "",
        metadata: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> Task:
        task = Task(
            id=task_id or new_task_id(),
            context_id=str(context_id or "").strip() or new_context_id(),
            status=TaskStatus(
                state=TaskState.SUBMITTED,
                timestamp=time.time() if now is None else now,
            ),
            metadata=dict(metadata or {}),
        )
        return self.save(task)

    def save(self, task: Task) -> Task:
        with self._lock:
            self._tasks[task.id] = task
            self._tasks.move_to_end(task.id)
            self._persist_locked(task)
            self._trim_locked()
        return copy.deepcopy(task)

    def delete(self, task_id: str) -> bool:
        with self._lock:
            removed = self._tasks.pop(task_id, None) is not None
            if self._db is not None:
                self._db.execute("DELETE FROM a2a_tasks WHERE task_id = ?", (task_id,))
                self._db.commit()
            return removed

    def _persist_locked(self, task: Task) -> None:
        if self._db is None:
            return
        payload = json.dumps(task.to_dict(), ensure_ascii=False)
        self._db.execute(
            "INSERT INTO a2a_tasks (task_id, context_id, state, payload, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(task_id) DO UPDATE SET"
            " context_id=excluded.context_id, state=excluded.state,"
            " payload=excluded.payload, updated_at=excluded.updated_at",
            (task.id, task.context_id, task.status.state.value, payload, time.time()),
        )
        self._db.commit()

    def _trim_locked(self) -> None:
        if len(self._tasks) <= self.max_tasks:
            return
        terminal = [task_id for task_id, task in self._tasks.items() if task.is_terminal]
        overflow = len(self._tasks) - self.max_tasks
        for task_id in terminal[:overflow]:
            self._tasks.pop(task_id, None)

    # -- reads ---------------------------------------------------------------

    def get(self, task_id: str) -> Task | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                return copy.deepcopy(task)
            if self._db is None:
                return None
            row = self._db.execute(
                "SELECT payload FROM a2a_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            return Task.from_dict(json.loads(row[0]))
        except (ValueError, TypeError, KeyError):
            return None

    def require(self, task_id: str) -> Task:
        task = self.get(task_id)
        if task is None:
            raise TaskNotFound(task_id)
        return task

    def find_by_message_id(self, message_id: str) -> Task | None:
        """Task whose last inbound message carried *message_id* (idempotent retry)."""
        if not message_id:
            return None
        with self._lock:
            candidates = list(self._tasks.values())
        for task in reversed(candidates):
            if str(task.metadata.get("last_message_id") or "") == message_id:
                return copy.deepcopy(task)
        return None

    def list_for_context(self, context_id: str) -> list[Task]:
        with self._lock:
            return [
                copy.deepcopy(task)
                for task in self._tasks.values()
                if task.context_id == context_id
            ]

    def count(self) -> int:
        with self._lock:
            return len(self._tasks)


__all__ = [
    "Artifact",
    "CANCELABLE_STATES",
    "ERR_INVALID_PARAMS",
    "ERR_INVALID_REQUEST",
    "ERR_METHOD_NOT_FOUND",
    "ERR_PARSE",
    "ERR_TASK_NOT_CANCELABLE",
    "ERR_TASK_NOT_FOUND",
    "ERR_UNAUTHORIZED",
    "ExecutionOutcome",
    "METHOD_SEND",
    "METHOD_STREAM",
    "METHOD_TASKS_CANCEL",
    "METHOD_TASKS_GET",
    "Part",
    "ROLE_AGENT",
    "ROLE_USER",
    "TERMINAL_STATES",
    "Task",
    "TaskNotFound",
    "TaskState",
    "TaskStatus",
    "TaskStore",
    "InvalidTaskTransition",
    "_TRANSITIONS",
    "extract_text",
    "jsonrpc_error",
    "jsonrpc_result",
    "message_text",
    "new_context_id",
    "new_message_id",
    "new_task_id",
    "now_iso",
    "parse_iso",
    "text_message",
]
