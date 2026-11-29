"""Per-application run state and WebSocket connection/runtime persistence."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import structlog
from fastapi import WebSocket, WebSocketDisconnect

from atlas.api.stall_watchdog import (
    STALL_EVENT,
    TERMINAL_RUN_STATUSES,
    StallWatchdog,
    get_stall_watchdog,
)
from atlas.api.ws_backpressure import WSBackpressureHub, get_ws_backpressure
from atlas.config import get_config

log = structlog.get_logger(__name__)

# How many times a single run may be resumed after a restart. A crash that
# repeats would otherwise restart the same work on every boot; after this the
# run stays failed and the user decides.
MAX_RESUME_ATTEMPTS = 3

# Restart recovery only needs active runs plus the recent tail. The old query
# loaded every runtime row ever written into RAM on every boot, so startup cost
# grew with lifetime usage and the sidebar replayed thousands of dead runs.
MAX_STARTUP_RUNS = 200

# Streaming deltas arrive every few dozen milliseconds. Persisting each one
# rewrites runtime_runs and commits while holding the global persist lock, which
# serialises the whole event loop. Key/lifecycle events persist immediately;
# deltas batch up to this many events or this interval, whichever comes first.
_PERSIST_IMMEDIATE_EVENTS = frozenset({
    "run.started", "run.completed", "run.failed", "run.cancelled",
    "run.paused", "run.resumed", "run.status", "run.recovery.notice",
    "run.stalled",
    "approval.required", "approval.responded", "input.required",
    "run.plan.proposed", "rules.loaded", "rules.trust_required",
    "subtask.completed", "subtask.group_completed", "subtask.background_completed",
})
_PERSIST_EVERY_N_EVENTS = 25
_PERSIST_MAX_INTERVAL_S = 2.0

# A cancelled run latches ``cancel_event`` and the WebSocket stop path waits for
# ``run.task`` to drain its rollback events. A worker wedged in an
# uninterruptible await never observes the latch, which used to hang stop
# forever; after this drain window the latch force-cancels the task so stop
# always ends. Cooperative workers finish well inside it and are untouched.
_CANCEL_DRAIN_GRACE_S = 0.5

#: The stall watchdog ticks on this interval in the server lifespan. One notice
#: per stalled episode means the interval only bounds detection latency.
DEFAULT_STALL_TICK_SECONDS = 30.0

#: Feature flag for the bounded per-connection send queue. The queue is opt-in
#: (``enable_backpressure``) so unit tests keep synchronous ``send`` assertions;
#: the production lifespan turns it on and an operator can set this to ``0`` to
#: fall back to a direct ``ws.send_json``.
WS_BACKPRESSURE_ENV = "ATLAS_WS_BACKPRESSURE"
_WS_BACKPRESSURE_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})

#: Terminal run events and the watchdog status each one hands to
#: ``note_terminal`` (the event is authoritative: the run's ``status`` field is
#: assigned just before the envelope is built).
_TERMINAL_EVENT_STATUS = {
    "run.completed": "completed",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
}


class _RunCancelEvent(asyncio.Event):
    """Cancel latch bound to one run.

    ``set()`` behaves exactly like :class:`asyncio.Event`, but also arms a
    bounded drain window after which a still-blocked run task is cancelled.
    """

    __slots__ = ("_run",)

    def __init__(self, run: "RunState") -> None:
        super().__init__()
        self._run = run

    def set(self) -> None:
        super().set()
        run = self._run
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop to schedule on: whoever owns the run is already unwinding.
            return
        loop.call_later(_CANCEL_DRAIN_GRACE_S, run._force_cancel_task)


class RunState:
    """Tracks a single agent run's state for the runtime protocol."""

    __slots__ = (
        "run_id", "conversation_id", "model", "started_at", "sequence",
        "status", "events", "cancel_event", "pause_event",
        "approval_futures", "approval_contexts", "task", "plan_state",
        "event_lock", "steer_queue", "input_futures", "mode", "workspace",
        "remote_session_id", "generation", "scope_key",
        "usage", "workspace_rules", "plan_future", "plan_edits",
        "tool_allow", "tool_deny", "reasoning_effort", "reasoning_effort_applied",
        "ephemeral", "ephemeral_source", "tool_output_dir", "subtasks",
        "read_only", "active_skills", "profile_id", "agent_id", "user_input",
        "permission_mode", "allowed_paths", "trust_future", "trust_event_id",
        "sandbox_mode", "approval_policy", "permission_preset",
        "tool_mode",
        "inbox",
        "executor", "sandbox", "extra_roots",
        "trust_roots",
        "session_env",
        "project_id",
        "task_id",
        "telegram_user_id",
        "updated_at", "waiting_for", "persisted_sequence", "last_persist_at",
        "dynamic_plan_mode", "plan_approval_callback", "plan_mode_callback", "end_conversation_reason",
        "end_conversation_callback",
        "config_override", "ignore_project_config", "ignore_workspace_rules",
        "resume_attempts", "resume_context", "background",
        "bypass_prompt_cache",
    )

    def __init__(self, run_id: str, conversation_id: str, model: str) -> None:
        self.run_id = run_id
        self.conversation_id = conversation_id
        self.model = model
        self.started_at = datetime.now(UTC).isoformat()
        self.updated_at = self.started_at
        self.waiting_for: str | None = None
        self.persisted_sequence = 0
        self.last_persist_at = 0.0
        self.sequence = 0
        self.status = "running"  # running | paused | waiting | completed | failed | cancelled
        self.events: list[dict[str, Any]] = []  # full event log for replay
        self.cancel_event = _RunCancelEvent(self)
        self.pause_event = asyncio.Event()
        self.pause_event.set()  # not paused initially
        self.approval_futures: dict[str, asyncio.Future[str]] = {}
        self.approval_contexts: dict[str, dict[str, Any]] = {}
        self.task: asyncio.Task[None] | None = None
        self.plan_state: dict[str, Any] | None = None
        self.event_lock = asyncio.Lock()
        self.steer_queue: asyncio.Queue[dict[str, str]] = asyncio.Queue()
        self.input_futures: dict[str, asyncio.Future[str]] = {}
        self.mode = "act"
        self.workspace: str | None = None
        self.remote_session_id: str | None = None
        self.generation = 0
        self.scope_key: str | None = None
        self.usage: list[dict[str, Any]] = []
        self.workspace_rules: list[dict[str, Any]] = []
        self.plan_future: asyncio.Future[dict[str, str]] | None = None
        self.plan_edits = ""
        self.tool_allow: list[str] | None = None
        self.tool_deny: list[str] = []
        self.reasoning_effort: str | None = None
        self.reasoning_effort_applied: bool | None = None
        self.ephemeral = False
        self.bypass_prompt_cache = False
        self.ephemeral_source: str | None = None
        self.tool_output_dir: Path | None = None
        self.subtasks: dict[str, dict[str, Any]] = {}
        self.read_only = False
        self.active_skills: list[str] = []
        self.profile_id: str | None = None
        self.agent_id: str | None = None
        self.user_input = ""
        # Auto-resume bookkeeping (restart recovery). ``resume_attempts`` is
        # persisted so a run that keeps getting interrupted is never resumed
        # in an endless loop.
        self.resume_attempts = 0
        self.resume_context: dict[str, Any] = {}
        self.background = False
        self.permission_mode = "full_access"
        self.sandbox_mode: str | None = None
        self.approval_policy: str | None = None
        self.permission_preset: str | None = None
        self.tool_mode = "native"
        self.inbox: Any = None
        self.allowed_paths: list[str] = []
        self.trust_future: asyncio.Future[bool] | None = None
        self.trust_event_id: str | None = None
        self.executor = "atlas"
        self.sandbox: dict[str, Any] | None = None
        self.extra_roots: list[str] = []
        self.trust_roots: list[str] = []
        self.session_env: dict[str, str] = {}
        self.project_id: str | None = None
        self.task_id: str | None = None
        self.telegram_user_id: int | None = None
        self.dynamic_plan_mode = False
        self.plan_approval_callback: Any = None
        self.plan_mode_callback: Any = None
        self.end_conversation_reason = ""
        self.end_conversation_callback: Any = None
        self.config_override: dict[str, Any] | None = None
        self.ignore_project_config = False
        self.ignore_workspace_rules = False

    def _force_cancel_task(self) -> None:
        """Cancel a worker that did not observe the cancel latch in time.

        Called by :class:`_RunCancelEvent` after the drain grace. Cancelling a
        task that already finished is a harmless no-op, so a cooperative run
        that drained normally is never touched. Approval/input waits live inside
        that task (or already watch ``cancel_event``), so cancelling it wakes them.
        """
        task = self.task
        if task is None or task.done():
            return
        log.warning("run.cancel_forced", run_id=self.run_id)
        task.cancel()

    def next_envelope(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
        """Build a Runtime Event envelope and append to log."""
        self.sequence += 1
        envelope = {
            "type": "agent_event",
            "run_id": self.run_id,
            "event_id": f"{self.run_id}:{self.sequence}",
            "sequence": self.sequence,
            "timestamp": datetime.now(UTC).isoformat(),
            "event": event,
            "data": data,
        }
        self.events.append(envelope)
        self.updated_at = envelope["timestamp"]
        if event == "approval.required":
            self.waiting_for = "approval"
        elif event == "input.required":
            self.waiting_for = "input"
        elif event == "run.plan.proposed":
            self.waiting_for = "plan"
        elif event == "rules.trust_required":
            self.waiting_for = "trust"
        elif event in {"run.completed", "run.failed", "run.cancelled", "run.started"}:
            self.waiting_for = None
        return envelope


def _resume_context(run: "RunState") -> dict[str, Any]:
    """The minimum a restart needs to rebuild this run, or an empty dict.

    Only what the execution path cannot re-derive is stored: the original
    request, its workspace/mode/model, and the read-only + ephemeral flags
    that change tool permissions. Rules, skills and trust state are rebuilt
    from the workspace on replay, so persisting them would only let them go
    stale.
    """
    context = {
        "workspace": run.workspace,
        "remote_session_id": run.remote_session_id,
        "generation": run.generation,
        "scope_key": run.scope_key,
        "mode": run.mode,
        "model": run.model,
        "permission_mode": run.permission_mode,
        "sandbox_mode": run.sandbox_mode,
        "approval_policy": run.approval_policy,
        "permission_preset": run.permission_preset,
        "allowed_paths": run.allowed_paths,
        "extra_roots": run.extra_roots,
        "read_only": run.read_only,
        "ephemeral": run.ephemeral,
        "ephemeral_source": run.ephemeral_source,
        "profile_id": run.profile_id,
        "agent_id": run.agent_id,
        "project_id": run.project_id,
        "reasoning_effort": run.reasoning_effort,
        "config_override": run.config_override,
        "ignore_project_config": run.ignore_project_config,
        "ignore_workspace_rules": run.ignore_workspace_rules,
        "background": run.background,
    }
    return {key: value for key, value in context.items() if value not in (None, "", [], False)}


def _backpressure_disabled_by_env() -> bool:
    """True when ``ATLAS_WS_BACKPRESSURE`` explicitly turns the queue off."""
    raw = os.environ.get(WS_BACKPRESSURE_ENV)
    return raw is not None and str(raw).strip().lower() in _WS_BACKPRESSURE_DISABLED_VALUES


def _run_has_pending_inbound(run: "RunState") -> bool:
    """Whether the run has user work it has not applied yet.

    The steer queue is the real signal: a message queued there is outstanding
    until the kernel consumes it. ``RunState`` has no dedicated inbound flag, so
    the documented fallback is the ``waiting`` status. Note that a run waiting
    for an approval/plan answer also reads as pending under that fallback; the
    watchdog still requires the full idle timeout before notifying.
    """
    queue = getattr(run, "steer_queue", None)
    qsize = getattr(queue, "qsize", None)
    if callable(qsize):
        try:
            if qsize() > 0:
                return True
        except (RuntimeError, ValueError, AttributeError, NotImplementedError):
            pass
    return getattr(run, "status", "") == "waiting"


class RuntimeManager:
    """Manages active WebSocket connections and agent runs."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        stall_watchdog: StallWatchdog | None = None,
        backpressure_hub: WSBackpressureHub | None = None,
    ) -> None:
        self.connections: dict[str, WebSocket] = {}  # conn_id → ws
        self.runs: dict[str, RunState] = {}  # run_id → RunState
        self.conn_runs: dict[str, str] = {}  # conn_id → active run_id
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None
        self._persist_lock = asyncio.Lock()
        self.services: Any = None
        # run_ids interrupted by a restart that may be resumed automatically.
        # Populated by init(), consumed once by resume_interrupted_runs().
        self.pending_resumes: list[str] = []
        # Bounded fan-out is opt-in: ``send`` stays a direct ``ws.send_json``
        # until the production lifespan calls ``enable_backpressure``.
        self._backpressure_enabled = False
        self._backpressure_hub: WSBackpressureHub | None = backpressure_hub
        # The watchdog policy is part of the event funnel and is always attached;
        # the production lifespan starts its 30s tick. Without a tick no notice
        # is ever emitted, so unit tests keep their synchronous behaviour.
        self._stall_watchdog: StallWatchdog = (
            stall_watchdog if stall_watchdog is not None else get_stall_watchdog()
        )
        self._stall_run_ids: set[str] = set()
        self._stall_tick_seconds = DEFAULT_STALL_TICK_SECONDS
        self._stall_task: asyncio.Task[None] | None = None

    # -- opt-in stream safeguards -----------------------------------------

    @property
    def backpressure_enabled(self) -> bool:
        """True when ``send`` queues frames instead of awaiting the socket."""
        return self._backpressure_enabled

    @property
    def backpressure_hub(self) -> WSBackpressureHub | None:
        return self._backpressure_hub

    def enable_backpressure(self, hub: WSBackpressureHub | None = None) -> bool:
        """Route ``send`` through a bounded per-connection queue.

        Called by the production server lifespan. Unit tests construct a manager
        without calling this, so ``send`` keeps its synchronous semantics. The
        ``ATLAS_WS_BACKPRESSURE=0`` feature flag disables the queue even when the
        lifespan asks for it. Returns whether backpressure is now active.
        """
        if _backpressure_disabled_by_env():
            self._backpressure_enabled = False
            return False
        self._backpressure_hub = (
            hub if hub is not None
            else (self._backpressure_hub or get_ws_backpressure())
        )
        self._backpressure_enabled = True
        return True

    def disable_backpressure(self) -> None:
        """Stop queueing new frames; existing connections detach on disconnect."""
        self._backpressure_enabled = False

    async def stop_backpressure(self) -> None:
        """Disable the queue and cancel every consumer task before shutdown."""
        self._backpressure_enabled = False
        hub = self._backpressure_hub
        if hub is not None:
            await hub.aclose()

    @property
    def stall_watchdog(self) -> StallWatchdog | None:
        return self._stall_watchdog

    @property
    def stall_tick_task(self) -> asyncio.Task[None] | None:
        return self._stall_task

    def enable_stall_watchdog(
        self, watchdog: StallWatchdog | None = None,
    ) -> StallWatchdog:
        """Attach the watchdog policy to this manager's run-event funnel.

        ``send_run`` then registers ``run.started``, notes activity on every
        other event, and drops terminal runs. The production lifespan also calls
        :meth:`start_stall_watchdog` for the periodic tick; tests may enable the
        policy alone and drive :meth:`check_stalled_runs` with a fake clock.
        """
        if watchdog is not None:
            self._stall_watchdog = watchdog
        elif self._stall_watchdog is None:
            self._stall_watchdog = get_stall_watchdog()
        return self._stall_watchdog

    def start_stall_watchdog(
        self,
        *,
        tick_seconds: float = DEFAULT_STALL_TICK_SECONDS,
        watchdog: StallWatchdog | None = None,
    ) -> asyncio.Task[None] | None:
        """Start the periodic stall tick (no-op without a running loop)."""
        if tick_seconds <= 0:
            raise ValueError("tick_seconds must be positive")
        self.enable_stall_watchdog(watchdog)
        if self._stall_task is not None and not self._stall_task.done():
            return self._stall_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._stall_tick_seconds = float(tick_seconds)
        self._stall_task = loop.create_task(
            self._stall_tick_loop(), name="atlas-stall-watchdog",
        )
        return self._stall_task

    async def stop_stall_watchdog(self) -> None:
        """Cancel and await the tick task, if one is running."""
        task, self._stall_task = self._stall_task, None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _stall_tick_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._stall_tick_seconds)
                try:
                    await self.check_stalled_runs()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - one bad tick must not kill the watchdog
                    log.exception("run.stall_tick_failed")
        except asyncio.CancelledError:
            raise

    async def check_stalled_runs(self, now: float | None = None) -> list[dict[str, Any]]:
        """Advance the stall policy and emit ``run.stalled`` for due episodes.

        Pending inbound is read from the live run state each tick rather than
        latched by events, so a queued steer marks the run pending the moment it
        is enqueued and drains without needing another event.
        """
        watchdog = self._stall_watchdog
        if watchdog is None:
            return []
        for run_id in list(self._stall_run_ids):
            run = self.runs.get(run_id)
            if run is None:
                self._stall_run_ids.discard(run_id)
                watchdog.discard(run_id)
                continue
            if run.status in TERMINAL_RUN_STATUSES:
                self._stall_run_ids.discard(run_id)
                watchdog.note_terminal(run_id, run.status)
                continue
            if not watchdog.is_registered(run_id):
                watchdog.register(run_id)
            watchdog.note_pending_inbound(run_id, _run_has_pending_inbound(run))
        emitted: list[dict[str, Any]] = []
        for notice in watchdog.tick(now):
            if notice.run_id not in self._stall_run_ids:
                # A shared process-wide watchdog may retain a state from an
                # earlier manager/lifespan; this manager never emits for a run
                # it does not track.
                watchdog.discard(notice.run_id)
                continue
            run = self.runs.get(notice.run_id)
            if run is None:
                watchdog.discard(notice.run_id)
                self._stall_run_ids.discard(notice.run_id)
                continue
            payload = notice.as_payload()
            envelope = run.next_envelope(STALL_EVENT, payload)
            await self.send_run(run, envelope, fallback_conn_id="")
            emitted.append(payload)
        return emitted

    # -- websocket connections --------------------------------------------

    async def init(self, db_path: Path | None = None) -> None:
        """Load persisted lifecycle metadata and fail runs interrupted by restart."""
        if db_path is not None:
            self.db_path = db_path
        if self.db_path is None:
            self.db_path = get_config().db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self.db_path))
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_runs (
                run_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                model TEXT NOT NULL,
                status TEXT NOT NULL,
                sequence INTEGER NOT NULL DEFAULT 0,
                recovery_event TEXT,
                plan_state TEXT,
                started_at TEXT,
                updated_at TEXT,
                waiting_for TEXT,
                user_input TEXT,
                resume_context TEXT,
                resume_attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        async with self._db.execute("PRAGMA table_info(runtime_runs)") as cursor:
            columns = {row["name"] for row in await cursor.fetchall()}
        if "plan_state" not in columns:
            await self._db.execute("ALTER TABLE runtime_runs ADD COLUMN plan_state TEXT")
        for name in ("started_at", "updated_at", "waiting_for", "user_input", "resume_context"):
            if name not in columns:
                await self._db.execute(f"ALTER TABLE runtime_runs ADD COLUMN {name} TEXT")
        if "resume_attempts" not in columns:
            await self._db.execute(
                "ALTER TABLE runtime_runs ADD COLUMN resume_attempts INTEGER NOT NULL DEFAULT 0"
            )
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_activity (
                run_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                conversation_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                event TEXT NOT NULL,
                status TEXT NOT NULL,
                waiting_for TEXT,
                detail TEXT,
                PRIMARY KEY (run_id, sequence)
            )
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS runtime_activity_recent
            ON runtime_activity(timestamp DESC)
        """)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_subtasks (
                parent_run_id TEXT NOT NULL,
                subtask_id TEXT NOT NULL,
                status TEXT NOT NULL,
                goal TEXT NOT NULL,
                backend TEXT NOT NULL,
                workspace TEXT NOT NULL,
                model TEXT NOT NULL,
                session_id TEXT NOT NULL DEFAULT '',
                recovery_point TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (parent_run_id, subtask_id)
            )
        """)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_auto_recaps (
                run_id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                message_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        # Workers cannot survive a process restart. Keep their transcripts and
        # expose an interrupted worker as closed so an operator can resume it.
        await self._db.execute(
            "UPDATE runtime_subtasks SET status='closed', updated_at=? WHERE status IN ('running', 'closing')",
            (datetime.now(UTC).isoformat(),),
        )
        await self._db.commit()
        async with self._db.execute(
            """
            SELECT * FROM runtime_runs
            WHERE status IN ('running', 'paused', 'waiting')
               OR run_id IN (
                    SELECT run_id FROM runtime_runs
                    ORDER BY COALESCE(updated_at, started_at) DESC, rowid DESC
                    LIMIT ?
               )
            ORDER BY COALESCE(updated_at, started_at) DESC, rowid DESC
            """,
            (MAX_STARTUP_RUNS,),
        ) as cursor:
            rows = await cursor.fetchall()
        for row in rows:
            run = RunState(row["run_id"], row["conversation_id"], row["model"])
            run.status = row["status"]
            run.sequence = row["sequence"]
            run.persisted_sequence = row["sequence"]
            # Older rows have no timestamp. Keep it unknown rather than making
            # a historical run appear to have started during this boot.
            run.started_at = row["started_at"] or ""
            run.updated_at = row["updated_at"] or ""
            run.waiting_for = row["waiting_for"]
            run.plan_state = json.loads(row["plan_state"]) if row["plan_state"] else None
            run.user_input = row["user_input"] or ""
            run.resume_attempts = row["resume_attempts"] or 0
            run.resume_context = (
                json.loads(row["resume_context"]) if row["resume_context"] else {}
            )
            run.agent_id = run.resume_context.get("agent_id")
            run.background = bool(run.resume_context.get("background"))
            run.remote_session_id = run.resume_context.get("remote_session_id")
            run.generation = int(run.resume_context.get("generation") or 0)
            run.scope_key = run.resume_context.get("scope_key")
            if run.status in ("running", "paused", "waiting"):
                # A restart is an interruption, not a verdict. Runs that were
                # mid-flight become ``failed`` so nothing in the sidebar
                # claims to still be working, but they are queued for an
                # explicit resume (``pending_resumes``) that the server
                # triggers once the rest of startup is wired.
                interrupted_from = run.status
                run.status = "failed"
                run.waiting_for = None
                detail = (
                    "The service restarted while this run was active; "
                    "execution was not resumed."
                )
                recovery = run.next_envelope("run.failed", {
                    "category": "interrupted",
                    "detail": detail,
                    "recoverable": True,
                })
                await self.persist_run(run, recovery_event=recovery)
                if self._resumable(run, interrupted_from):
                    self.pending_resumes.append(run.run_id)
            elif row["recovery_event"]:
                run.events.append(json.loads(row["recovery_event"]))
            self.runs[run.run_id] = run

    @staticmethod
    def _resumable(run: RunState, interrupted_from: str) -> bool:
        """Whether an interrupted run may be continued automatically.

        A run only resumes when nothing external was blocking it: a run that
        was ``waiting`` (approval, plan, input, rule trust) is *not* resumed,
        because continuing it would silently answer a question the user was
        asked. Ephemeral side chats and runs without a stored request are
        skipped for the same reason: there is nothing faithful to replay.
        """
        if interrupted_from != "running":
            return False
        if not (run.user_input or "").strip():
            return False
        if run.ephemeral or run.read_only:
            return False
        return run.resume_attempts < MAX_RESUME_ATTEMPTS
    async def resume_interrupted_runs(
        self, resume: Callable[[RunState], Awaitable[bool]],
    ) -> list[str]:
        """Continue runs interrupted by the previous shutdown.

        ``resume`` performs the actual continuation; it returns True when the
        run was taken over. This method owns the bookkeeping so the caller
        never has to: one attempt is recorded per run *before* handing it
        off, which is what bounds a crash-loop that would otherwise re-run
        the same work on every boot.
        """
        resumed: list[str] = []
        pending, self.pending_resumes = self.pending_resumes, []
        for run_id in pending:
            run = self.runs.get(run_id)
            if run is None:
                continue
            # Only the run that was actually interrupted may continue: a
            # newer turn in the same conversation supersedes it, and
            # continuing would talk over what the user asked for since.
            newer = self._newer_run_in_conversation(run)
            if newer is not None:
                log.info(
                    "run.resume_skipped", run_id=run_id, reason="superseded",
                    newer_run_id=newer,
                )
                continue
            run.resume_attempts += 1
            await self.persist_run(run)
            try:
                taken = await resume(run)
            except Exception:
                log.exception("run.resume_failed", run_id=run_id)
                continue
            if taken:
                resumed.append(run_id)
                log.info("run.resumed_after_restart", run_id=run_id)
        return resumed

    def _newer_run_in_conversation(self, run: RunState) -> str | None:
        """Run id of a newer non-resumed run in the same conversation."""
        latest: tuple[str, str] | None = None
        for other in self.runs.values():
            if other.run_id == run.run_id:
                continue
            if other.conversation_id != run.conversation_id:
                continue
            stamp = other.updated_at or other.started_at or ""
            if latest is None or stamp > latest[1]:
                latest = (other.run_id, stamp)
        if latest is None:
            return None
        mine = run.updated_at or run.started_at or ""
        return latest[0] if latest[1] > mine else None

    async def close(self) -> None:
        await self.stop_stall_watchdog()
        # Drop this manager's episodes from a shared process-wide watchdog.
        watchdog = self._stall_watchdog
        for run_id in self._stall_run_ids:
            watchdog.discard(run_id)
        self._stall_run_ids.clear()
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def persist_run(
        self, run: RunState, recovery_event: dict[str, Any] | None = None,
    ) -> None:
        if run.ephemeral:
            return
        if self._db is None:
            return
        async with self._persist_lock:
            await self._persist_run_locked(run, recovery_event)

    async def _persist_run_locked(
        self, run: RunState, recovery_event: dict[str, Any] | None,
    ) -> None:
        assert self._db is not None
        if run.status != "waiting":
            run.waiting_for = None
        await self._db.execute("""
            INSERT INTO runtime_runs (
                run_id, conversation_id, model, status, sequence, recovery_event,
                plan_state, started_at, updated_at, waiting_for, user_input,
                resume_context, resume_attempts
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                conversation_id=excluded.conversation_id,
                model=excluded.model,
                status=excluded.status,
                sequence=excluded.sequence,
                recovery_event=COALESCE(excluded.recovery_event, runtime_runs.recovery_event),
                plan_state=COALESCE(excluded.plan_state, runtime_runs.plan_state),
                started_at=COALESCE(runtime_runs.started_at, excluded.started_at),
                updated_at=excluded.updated_at,
                waiting_for=excluded.waiting_for,
                -- Resume context is written once, by the turn that owns it.
                -- COALESCE keeps later turns (steering, approvals, retries)
                -- from erasing or rewording the original request.
                user_input=COALESCE(runtime_runs.user_input, excluded.user_input),
                resume_context=COALESCE(runtime_runs.resume_context, excluded.resume_context),
                resume_attempts=excluded.resume_attempts
        """, (
            run.run_id, run.conversation_id, run.model, run.status, run.sequence,
            json.dumps(recovery_event) if recovery_event else None,
            json.dumps(run.plan_state, ensure_ascii=False) if run.plan_state else None,
            run.started_at, run.updated_at, run.waiting_for,
            run.user_input or None,
            json.dumps(_resume_context(run), ensure_ascii=False),
            run.resume_attempts,
        ))
        activity_events = {
            "run.started": "running",
            "approval.required": "waiting", "input.required": "waiting",
            "run.plan.proposed": "waiting", "rules.trust_required": "waiting",
            "run.completed": "completed", "run.failed": "failed",
            "run.cancelled": "cancelled",
        }
        new_events = []
        for envelope in reversed(run.events):
            if envelope.get("sequence", 0) <= run.persisted_sequence:
                break
            new_events.append(envelope)
        for envelope in reversed(new_events):
            sequence = envelope.get("sequence", 0)
            event = envelope.get("event")
            if event not in activity_events:
                continue
            data = envelope.get("data") or {}
            waiting_for = {
                "approval.required": "approval", "input.required": "input",
                "run.plan.proposed": "plan", "rules.trust_required": "trust",
            }.get(event)
            detail = data.get("detail") if event == "run.failed" else None
            await self._db.execute("""
                INSERT OR IGNORE INTO runtime_activity
                (run_id, sequence, conversation_id, timestamp, event, status, waiting_for, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                run.run_id, sequence, run.conversation_id, envelope["timestamp"],
                event, activity_events[event], waiting_for,
                str(detail) if detail is not None else None,
            ))
        await self._db.commit()
        if new_events:
            run.persisted_sequence = new_events[0]["sequence"]

    async def conversation_activity(self, limit: int = 100) -> dict[str, Any]:
        """Return persisted run states and recent lifecycle events for the sidebar."""
        if self._db is None:
            return {"items": [], "events": []}
        async with self._persist_lock:
            async with self._db.execute("""
                SELECT run_id, conversation_id, status, started_at, updated_at, waiting_for
                FROM runtime_runs ORDER BY COALESCE(updated_at, started_at) DESC, rowid DESC
            """) as cursor:
                runs = [dict(row) for row in await cursor.fetchall()]
            async with self._db.execute("""
                SELECT run_id, sequence, conversation_id, timestamp, event, status,
                       waiting_for, detail
                FROM runtime_activity ORDER BY timestamp DESC, run_id DESC, sequence DESC
                LIMIT ?
            """, (limit,)) as cursor:
                events = [dict(row) for row in await cursor.fetchall()]
        by_conversation: dict[str, dict[str, Any]] = {}
        active = {"running", "waiting", "paused"}
        for row in runs:
            conversation_id = row["conversation_id"]
            previous = by_conversation.get(conversation_id)
            if previous and (previous["status"] in active or row["status"] not in active):
                continue
            by_conversation[conversation_id] = {
                "conversation_id": conversation_id,
                "run_id": row["run_id"],
                "status": row["status"],
                "updated_at": row["updated_at"] or row["started_at"],
                "waiting_for": row["waiting_for"] if row["status"] == "waiting" else None,
            }
        return {"items": list(by_conversation.values()), "events": events}

    async def save_subtask(self, record: dict[str, Any]) -> None:
        """Persist the native child identity and minimal restart recovery point."""
        if self._db is None:
            return
        recovery = record.get("recovery_point") or {}
        async with self._persist_lock:
            await self._db.execute("""
                INSERT INTO runtime_subtasks
                (parent_run_id, subtask_id, status, goal, backend, workspace, model,
                 session_id, recovery_point, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(parent_run_id, subtask_id) DO UPDATE SET
                    status=excluded.status, goal=excluded.goal, backend=excluded.backend,
                    workspace=excluded.workspace, model=excluded.model,
                    session_id=CASE WHEN excluded.session_id='' THEN runtime_subtasks.session_id ELSE excluded.session_id END,
                    recovery_point=CASE WHEN excluded.recovery_point='{}' THEN runtime_subtasks.recovery_point ELSE excluded.recovery_point END,
                    updated_at=excluded.updated_at
            """, (
                str(record.get("parent_run_id") or ""), str(record.get("subtask_id") or ""),
                str(record.get("status") or "running"), str(record.get("goal") or ""),
                str(record.get("backend") or "atlas"), str(record.get("workspace") or ""),
                str(record.get("model") or ""), str(record.get("session_id") or ""),
                json.dumps(recovery, ensure_ascii=False), datetime.now(UTC).isoformat(),
            ))
            await self._db.commit()

    async def get_subtask(self, parent_run_id: str, subtask_id: str) -> dict[str, Any] | None:
        if self._db is None:
            return None
        async with self._persist_lock:
            async with self._db.execute(
                "SELECT * FROM runtime_subtasks WHERE parent_run_id=? AND subtask_id=?",
                (parent_run_id, subtask_id),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        item = dict(row)
        item["recovery_point"] = json.loads(item["recovery_point"] or "{}")
        return item

    async def list_subtasks(self, parent_run_id: str) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        async with self._persist_lock:
            async with self._db.execute(
                "SELECT * FROM runtime_subtasks WHERE parent_run_id=? ORDER BY updated_at DESC",
                (parent_run_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["recovery_point"] = json.loads(item["recovery_point"] or "{}")
        return items

    async def list_online_subtasks(self) -> list[dict[str, Any]]:
        """Return every child session whose worker is currently live."""
        if self._db is None:
            return []
        async with self._persist_lock:
            async with self._db.execute(
                "SELECT * FROM runtime_subtasks WHERE status IN ('running', 'closing') ORDER BY updated_at DESC",
            ) as cursor:
                rows = await cursor.fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["recovery_point"] = json.loads(item["recovery_point"] or "{}")
        return items

    async def get_auto_recap(self, run_id: str) -> dict[str, Any] | None:
        if self._db is None:
            return None
        async with self._persist_lock:
            async with self._db.execute(
                "SELECT * FROM runtime_auto_recaps WHERE run_id=?", (run_id,),
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def list_auto_recaps(self, conversation_id: str, limit: int = 5) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        async with self._persist_lock:
            async with self._db.execute(
                "SELECT * FROM runtime_auto_recaps WHERE conversation_id=? ORDER BY created_at DESC LIMIT ?",
                (conversation_id, max(1, min(20, int(limit)))),
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def save_auto_recap(self, record: dict[str, Any]) -> dict[str, Any]:
        if self._db is None:
            raise RuntimeError("Runtime recap store is not initialized")
        values = {
            "run_id": str(record["run_id"]), "conversation_id": str(record["conversation_id"]),
            "summary": str(record["summary"]), "message_id": str(record["message_id"]),
            "created_at": str(record["created_at"]),
        }
        async with self._persist_lock:
            await self._db.execute(
                "INSERT OR IGNORE INTO runtime_auto_recaps(run_id, conversation_id, summary, message_id, created_at) VALUES (?, ?, ?, ?, ?)",
                tuple(values[key] for key in ("run_id", "conversation_id", "summary", "message_id", "created_at")),
            )
            await self._db.commit()
            async with self._db.execute(
                "SELECT * FROM runtime_auto_recaps WHERE run_id=?", (values["run_id"],),
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row)

    async def connect(self, ws: WebSocket, conn_id: str) -> None:
        await ws.accept()
        self.connections[conn_id] = ws

    def disconnect(self, conn_id: str) -> None:
        self.connections.pop(conn_id, None)
        self.conn_runs.pop(conn_id, None)
        hub = self._backpressure_hub
        if hub is not None:
            # Drop the queue and its consumer task; never closes the socket.
            hub.detach(conn_id)

    async def send(self, conn_id: str, data: dict[str, Any]) -> None:
        ws = self.connections.get(conn_id)
        if ws:
            if self._backpressure_enabled:
                hub = self._backpressure_hub or get_ws_backpressure()
                # Never awaits the socket: a slow or half-dead client consumes
                # from its own bounded queue instead of blocking this run's
                # event lock. Preview frames may be dropped; lifecycle frames
                # are never dropped by the hub's policy.
                hub.enqueue(conn_id, ws, data)
            else:
                try:
                    await ws.send_json(data)
                except (OSError, RuntimeError, WebSocketDisconnect):
                    return  # connection may have closed
        self._forward_remote_event(conn_id, data)

    def _forward_remote_event(self, conn_id: str, data: dict[str, Any]) -> None:
        """Fan one run event out to remote-access subscribers of its session.

        The local desktop socket is authoritative and is written first; a
        failure here must never disturb it. Remote policy (per-principal grants,
        revocation) is enforced by ``publish_remote_event`` itself, so this hook
        only names the event's real resource: the conversation the run belongs
        to. Events without an active run on this connection are not forwarded.
        """
        event = data.get("event")
        if not isinstance(event, str) or not event:
            return
        run_id = self.conn_runs.get(conn_id)
        if run_id is None:
            return
        run = self.runs.get(run_id)
        if run is None or not run.conversation_id:
            return
        try:
            from atlas.api.remote_router import publish_remote_event

            payload = data.get("data")
            publish_remote_event(
                event,
                payload if isinstance(payload, dict) else {},
                [{"kind": "session", "id": run.conversation_id}],
            )
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):  # remote fan-out is best-effort; the local stream wins
            log.warning("remote event fan-out failed", event=event, run_id=run_id)

    async def send_run(self, run: RunState, data: dict[str, Any], fallback_conn_id: str) -> None:
        """Send to the most recently attached connection for this run."""
        event = data.get("event")
        watchdog = self._stall_watchdog
        if watchdog is not None and isinstance(event, str) and event:
            # One funnel for every run event: registration, progress, and the
            # terminal drop live here so no emitter has to remember them. The
            # stall notice itself is not progress; counting it would re-arm the
            # latch and let one episode notify every tick.
            if event == STALL_EVENT:
                # The notice is not progress; counting it would re-arm the latch
                # and let one stalled episode notify on every tick.
                pass
            elif event in _TERMINAL_EVENT_STATUS:
                watchdog.note_terminal(run.run_id, _TERMINAL_EVENT_STATUS[event])
                self._stall_run_ids.discard(run.run_id)
            else:
                if run.run_id not in self._stall_run_ids:
                    # Preamble frames (rules.loaded, run.context.sources) can
                    # arrive before run.started, and a restarted run may replay
                    # without re-emitting it; first live event registers either
                    # way.
                    watchdog.register(run.run_id)
                    self._stall_run_ids.add(run.run_id)
                watchdog.note_activity(run.run_id)
        if event == "run.failed":
            try:
                from atlas.diagnostic_alerts import record_alert
                detail = data.get("data", {}).get("detail", "任务运行失败。") if isinstance(data.get("data"), dict) else "任务运行失败。"
                record_alert("model", "模型/任务运行失败", str(detail), target="diagnostics", dedupe_key=f"run-failed:{run.run_id}")
            except OSError:
                log.warning("diagnostic alert persistence failed", run_id=run.run_id)
        conn_id = next(
            (
                conn for conn, active_run_id in reversed(self.conn_runs.items())
                if active_run_id == run.run_id
            ),
            fallback_conn_id,
        )
        now = time.monotonic()
        # Deltas are lossy progress, not state: persisting each one would take the
        # global persist lock and commit a full row per token. Lifecycle events
        # (started/approvals/terminal) still land immediately.
        persist_now = (
            event in _PERSIST_IMMEDIATE_EVENTS
            or run.sequence - run.persisted_sequence >= _PERSIST_EVERY_N_EVENTS
            or now - run.last_persist_at >= _PERSIST_MAX_INTERVAL_S
            or run.status not in {"running", "paused", "waiting"}
        )
        async with run.event_lock:
            if persist_now:
                await self.persist_run(run)
                run.last_persist_at = time.monotonic()
            await self.send(conn_id, data)
