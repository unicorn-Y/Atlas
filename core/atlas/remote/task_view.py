"""Mobile task-view projection with epoch/sequence deltas and unread state.

ZCode's mobile task view is owned by the desktop host: it carries an ``epoch``
that changes when the projection is rebuilt, a monotonic ``seq`` for deltas,
and per-task ``unreadAt`` timestamps that can be cleared with an
``expected_unread_at`` compare-and-set. Atlas runs desktop and phone against
one backend, so the projection lives here instead: the task rows already
served by ``GET /api/remote/tasks`` are normalized into the mobile contract and
kept per principal, while run events feed status/unread deltas.

The module is framework-free so it can be unit tested; the HTTP/WS surface
lives in :mod:`atlas.api.remote_router`.
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

UNREAD_EVENTS = frozenset({
    "run.completed",
    "run.failed",
    "run.cancelled",
    "approval.required",
})

STATUS_EVENTS = {
    "run.started": "running",
    "run.resumed": "running",
    "run.paused": "paused",
    "run.completed": "completed",
    "run.failed": "error",
    "run.cancelled": "cancelled",
}

MAX_STATES = 128
MAX_FOLLOWERS_PER_STATE = 16
FOLLOWER_QUEUE = 128


class TaskViewError(ValueError):
    """The task-view request is invalid."""


class TaskViewFollower:
    """One live task-view reader (one phone socket)."""

    __slots__ = ("key", "_loop", "_queue", "_closed", "_on_close")

    def __init__(
        self,
        key: str,
        loop: asyncio.AbstractEventLoop,
        on_close: Callable[[TaskViewFollower], None],
    ) -> None:
        self.key = key
        self._loop = loop
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(FOLLOWER_QUEUE)
        self._closed = False
        self._on_close = on_close

    @property
    def closed(self) -> bool:
        return self._closed

    def offer(self, frame: Mapping[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._loop.call_soon_threadsafe(self._deliver, dict(frame))
        except RuntimeError:  # the reader's loop is gone
            pass

    def _deliver(self, frame: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(frame)
        except asyncio.QueueFull:
            # A slow phone repairs the gap with a fresh GET / snapshot; the
            # bounded queue is per reader, the durable state is per principal.
            pass

    async def get(self, timeout: float | None = None) -> dict[str, Any] | None:
        try:
            if timeout is None:
                return await self._queue.get()
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._on_close(self)


@dataclass(slots=True)
class _TaskViewState:
    epoch: int
    seq: int = 0
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    view: dict[str, Any] | None = None
    updated_at: float = 0.0


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, number)


def _text(value: Any, limit: int = 400) -> str:
    return str(value or "")[:limit]


def normalize_row(
    row: Mapping[str, Any],
    previous: Mapping[str, Any] | None,
    now_ms: int,
) -> dict[str, Any]:
    """One `/api/remote/tasks` row in the mobile task-view shape."""

    task_id = _text(row.get("id") or row.get("task_id"), 256)
    if not task_id:
        raise TaskViewError("任务视图行缺少 id")
    status = _text(row.get("status") or "idle", 32) or "idle"
    visible = {
        "id": task_id,
        "title": _text(row.get("title"), 400) or "无标题",
        "workspace": _text(row.get("workspace"), 1000),
        "workspace_key": _text(row.get("workspace_key"), 200),
        "workspace_identity": _text(row.get("workspace_identity"), 1000),
        "remote_session_id": row.get("remoteSessionId") or row.get("remote_session_id"),
        "generation": row.get("generation"),
        "preview": _text(row.get("preview"), 800),
        "run_id": row.get("run_id") or row.get("runId"),
        "status": status,
        "waiting_for": row.get("waiting_for") or row.get("waitingFor"),
        "pending_approvals": list(
            row.get("pending_approvals") or row.get("pendingApprovals") or []
        ),
    }
    previous_visible = (
        {key: previous.get(key) for key in visible} if previous is not None else None
    )
    changed = previous_visible != visible
    return {
        **visible,
        "unread_at": (previous or {}).get("unread_at"),
        "updated_at": (
            now_ms if changed or previous is None
            else int(previous.get("updated_at") or now_ms)
        ),
    }


class TaskViewStore:
    """Per-principal task projections with epoch/sequence and unread state."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        epoch_factory: Callable[[], int] | None = None,
    ) -> None:
        self.clock = clock
        self._epoch_factory = epoch_factory or (lambda: secrets.randbelow(2**53) + 1)
        self._lock = threading.RLock()
        self._states: dict[str, _TaskViewState] = {}
        self._followers: dict[str, set[TaskViewFollower]] = {}

    # -- reads ----------------------------------------------------------
    def _state_locked(self, key: str, *, create: bool) -> _TaskViewState | None:
        state = self._states.get(key)
        if state is None and create:
            if len(self._states) >= MAX_STATES:
                oldest = min(
                    self._states.items(),
                    key=lambda item: (item[1].updated_at, item[0]),
                )
                self._states.pop(oldest[0], None)
                self._followers.pop(oldest[0], None)
            state = _TaskViewState(epoch=self._epoch_factory(), updated_at=self.clock())
            self._states[key] = state
        return state

    def _snapshot_locked(
        self, state: _TaskViewState, now_ms: int, limit: int | None = None,
    ) -> dict[str, Any]:
        all_tasks = list(state.tasks.values())
        tasks = all_tasks[-limit:] if limit else all_tasks
        return {
            "type": "task-view.snapshot",
            "epoch": state.epoch,
            "seq": state.seq,
            "tasks": tasks,
            "unread_count": sum(1 for task in all_tasks if task.get("unread_at") is not None),
            "view": dict(state.view) if state.view else None,
            "tail_window_rows": len(tasks),
            "total_tasks": len(all_tasks),
            "generated_at": now_ms,
        }

    def snapshot(self, key: str, limit: int | None = None) -> dict[str, Any]:
        now_ms = int(self.clock() * 1000)
        with self._lock:
            state = self._state_locked(key, create=True)
            assert state is not None
            return self._snapshot_locked(state, now_ms, limit)

    def project(self, key: str, rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        """Merge fresh task rows into one principal's projection."""

        now = self.clock()
        now_ms = int(now * 1000)
        changed_rows: list[dict[str, Any]] = []
        removed: list[str] = []
        with self._lock:
            state = self._state_locked(key, create=True)
            assert state is not None
            state.updated_at = now
            incoming: dict[str, dict[str, Any]] = {}
            for row in rows:
                task_id = _text(row.get("id") or row.get("task_id"), 256)
                if not task_id:
                    continue
                incoming[task_id] = normalize_row(
                    row, state.tasks.get(task_id), now_ms,
                )
            for task_id in state.tasks:
                if task_id not in incoming:
                    removed.append(task_id)
            for task_id, task in incoming.items():
                if state.tasks.get(task_id) != task:
                    changed_rows.append(task)
            state.tasks = incoming
            frame: dict[str, Any] | None = None
            if changed_rows or removed:
                state.seq += 1
                frame = {
                    "type": "task-view.update",
                    "epoch": state.epoch,
                    "seq": state.seq,
                    "tasks": changed_rows,
                    "removed": removed,
                    "unread_count": sum(
                        1 for task in incoming.values() if task.get("unread_at") is not None
                    ),
                    "generated_at": now_ms,
                }
            snapshot = self._snapshot_locked(state, now_ms)
        if frame is not None:
            self._broadcast(key, frame)
        return snapshot

    # -- mutations ------------------------------------------------------
    def mark_read(
        self, key: str, updates: Iterable[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Clear unread timestamps with an optional compare-and-set.

        Each update names ``task_id`` and optionally ``expected_unread_at``.
        A mismatch leaves the task unread and reports ``reason="stale"``; a
        repeated mark of an already-read task is a successful no-op.
        """

        now_ms = int(self.clock() * 1000)
        results: list[dict[str, Any]] = []
        changed: list[dict[str, Any]] = []
        with self._lock:
            state = self._state_locked(key, create=True)
            assert state is not None
            for update in updates:
                if not isinstance(update, Mapping):
                    raise TaskViewError("tasks 必须是对象数组")
                task_id = _text(update.get("task_id") or update.get("taskId"), 256)
                if not task_id:
                    raise TaskViewError("task_id 不能为空")
                task = state.tasks.get(task_id)
                if task is None:
                    results.append({"task_id": task_id, "ok": False, "reason": "missing"})
                    continue
                current = _int_or_none(task.get("unread_at"))
                if current is None:
                    results.append({"task_id": task_id, "ok": True, "reason": "already-read"})
                    continue
                expected_present = (
                    "expected_unread_at" in update or "expectedUnreadAt" in update
                )
                expected = _int_or_none(
                    update.get("expected_unread_at", update.get("expectedUnreadAt"))
                )
                if expected_present and expected is not None and expected != current:
                    results.append({
                        "task_id": task_id,
                        "ok": False,
                        "reason": "stale",
                        "current_unread_at": current,
                    })
                    continue
                task["unread_at"] = None
                task["updated_at"] = now_ms
                changed.append(dict(task))
                results.append({"task_id": task_id, "ok": True, "reason": "marked"})
            frame: dict[str, Any] | None = None
            if changed:
                state.seq += 1
                frame = {
                    "type": "task-view.update",
                    "epoch": state.epoch,
                    "seq": state.seq,
                    "tasks": changed,
                    "removed": [],
                    "unread_count": sum(
                        1 for task in state.tasks.values()
                        if task.get("unread_at") is not None
                    ),
                    "generated_at": now_ms,
                }
            snapshot = self._snapshot_locked(state, now_ms)
        if frame is not None:
            self._broadcast(key, frame)
        return {**snapshot, "results": results}

    def set_view(self, key: str, view: Mapping[str, Any] | None) -> dict[str, Any]:
        """Record the task the phone currently has open (suppresses unread)."""

        now_ms = int(self.clock() * 1000)
        with self._lock:
            state = self._state_locked(key, create=True)
            assert state is not None
            if not view:
                updated: dict[str, Any] | None = None
            else:
                task_id = _text(view.get("task_id") or view.get("taskId"), 256)
                if not task_id:
                    raise TaskViewError("task_id 不能为空")
                updated = {
                    "task_id": task_id,
                    "workspace": _text(
                        view.get("workspace") or view.get("workspacePath"), 1000,
                    ),
                    "workspace_identity": _text(
                        view.get("workspace_identity") or view.get("workspaceIdentity"), 1000,
                    ),
                    "updated_at": now_ms,
                }
            if state.view != updated:
                state.view = updated
                state.seq += 1
                state.updated_at = self.clock()
            return self._snapshot_locked(state, now_ms)

    def note_event(
        self,
        conversation_id: str,
        event: str,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        """Apply one runtime event to every projection that contains the task."""

        task_id = _text(conversation_id, 256)
        if not task_id:
            return
        now_ms = int(self.clock() * 1000)
        frames: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            for key, state in self._states.items():
                task = state.tasks.get(task_id)
                if task is None:
                    continue
                changed = False
                status = STATUS_EVENTS.get(event)
                if status is not None and task.get("status") != status:
                    task["status"] = status
                    changed = True
                if event == "approval.required":
                    task["waiting_for"] = "approval"
                    changed = True
                elif event == "approval.responded":
                    task["waiting_for"] = None
                    changed = True
                if event in UNREAD_EVENTS:
                    viewing = bool(
                        state.view and state.view.get("task_id") == task_id
                    )
                    if not viewing:
                        task["unread_at"] = now_ms
                        changed = True
                if not changed:
                    continue
                task["updated_at"] = now_ms
                state.seq += 1
                state.updated_at = self.clock()
                frames.append((key, {
                    "type": "task-view.update",
                    "epoch": state.epoch,
                    "seq": state.seq,
                    "tasks": [dict(task)],
                    "removed": [],
                    "unread_count": sum(
                        1 for item in state.tasks.values()
                        if item.get("unread_at") is not None
                    ),
                    "generated_at": now_ms,
                }))
        for key, frame in frames:
            self._broadcast(key, frame)

    # -- live followers --------------------------------------------------
    def subscribe(self, key: str) -> TaskViewFollower:
        loop = asyncio.get_running_loop()
        follower = TaskViewFollower(key, loop, self._discard)
        with self._lock:
            followers = self._followers.setdefault(key, set())
            if len(followers) >= MAX_FOLLOWERS_PER_STATE:
                followers.pop()
            followers.add(follower)
        return follower

    def _discard(self, follower: TaskViewFollower) -> None:
        with self._lock:
            followers = self._followers.get(follower.key)
            if followers is not None:
                followers.discard(follower)
                if not followers:
                    self._followers.pop(follower.key, None)

    def _broadcast(self, key: str, frame: dict[str, Any]) -> None:
        with self._lock:
            followers = tuple(self._followers.get(key, ()))
        for follower in followers:
            follower.offer(frame)

    # -- test helpers ----------------------------------------------------
    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            self._followers.clear()

    def state(self, key: str) -> dict[str, Any]:
        with self._lock:
            state = self._states.get(key)
            if state is None:
                return {}
            return {
                "epoch": state.epoch,
                "seq": state.seq,
                "tasks": len(state.tasks),
                "unread": sum(
                    1 for task in state.tasks.values()
                    if task.get("unread_at") is not None
                ),
            }


_store = TaskViewStore()


def project(key: str, rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    return _store.project(key, rows)


def snapshot(key: str) -> dict[str, Any]:
    return _store.snapshot(key)


def mark_read(key: str, updates: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    return _store.mark_read(key, updates)


def set_view(key: str, view: Mapping[str, Any] | None) -> dict[str, Any]:
    return _store.set_view(key, view)


def note_event(
    conversation_id: str,
    event: str,
    data: Mapping[str, Any] | None = None,
) -> None:
    _store.note_event(conversation_id, event, data)


def subscribe(key: str) -> TaskViewFollower:
    return _store.subscribe(key)


def reset_for_tests() -> TaskViewStore:
    global _store
    _store = TaskViewStore()
    return _store


def store() -> TaskViewStore:
    return _store


__all__ = [
    "FOLLOWER_QUEUE",
    "MAX_FOLLOWERS_PER_STATE",
    "MAX_STATES",
    "STATUS_EVENTS",
    "TaskViewError",
    "TaskViewFollower",
    "TaskViewStore",
    "UNREAD_EVENTS",
    "mark_read",
    "note_event",
    "normalize_row",
    "project",
    "reset_for_tests",
    "set_view",
    "snapshot",
    "store",
    "subscribe",
]
