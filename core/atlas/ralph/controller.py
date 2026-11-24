"""Durable Ralph controller: one budgeted round at a time, persisted after each.

This is the long-task counterpart of the foreground loop in
:mod:`atlas.agent.ralph_loop`.  The controller owns no model access: round
execution is an injected callable::

    RoundRunner = Callable[[RalphTask, int], RoundResult | Awaitable[RoundResult]]
    # runner(task_snapshot, iteration) -> RoundResult

A controller built without a runner can still create, inspect, pause, resume,
cancel, and complete tasks; starting a round raises
:class:`~atlas.ralph.state.RalphRunnerUnavailableError`.

Lifecycle
---------
``create`` writes the definition and usage counters, then every ``tick`` runs
exactly one round: pre-check budget, call the runner, fold the round's tokens and
duration into the task, append the round report, decide the outcome (completion
promise -> ``completed``; consecutive signalled failures or runner exceptions ->
``failed``; otherwise an exhausted budget -> ``paused_budget``), and rewrite the
task file atomically.  A runner that raises ``Exception`` therefore counts as a
failed round rather than escaping to the caller; only the controller's own
contract errors propagate as :class:`RalphError`.  A new controller instance over
the same root recovers every task from disk and continues from its last completed
iteration.

Concurrency
-----------
Every mutating operation takes a per-task :class:`asyncio.Lock`, so two ticks for
the same task can never overlap or race on ``iteration``.  Operations on
different tasks proceed independently.  A control operation issued while a round
is in flight takes effect at the next round boundary -- the controller has no way
to interrupt the injected runner, which should observe its own cancel signal if
it needs to abort early.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from atlas.ralph.state import (
    ALL_STATUSES,
    DEFAULT_FAILURE_THRESHOLD,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_REPORTS_KEPT,
    DEFAULT_MAX_TASKS,
    MAX_ERROR_CHARS,
    MAX_ITERATIONS_LIMIT,
    MAX_OBJECTIVE_CHARS,
    MAX_PROMISE_CHARS,
    MAX_SUMMARY_CHARS,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PAUSED_BUDGET,
    STATUS_RUNNING,
    STOP_REASON_CANCEL,
    STOP_REASON_FAILURES,
    STOP_REASON_MANUAL,
    STOP_REASON_PAUSE,
    STOP_REASON_PROMISE,
    RalphNotFoundError,
    RalphRunnerUnavailableError,
    RalphTask,
    RalphValidationError,
    RoundResult,
    bound_text,
    ensure_transition,
    utc_now_iso,
)
from atlas.ralph.store import RalphStore, new_task_id, validate_task_id

log = logging.getLogger(__name__)

RoundRunner = Callable[[RalphTask, int], RoundResult | Awaitable[RoundResult]]


def _resolve_objective(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RalphValidationError("Ralph objective must be a non-empty string")
    objective = value.strip()
    if len(objective) > MAX_OBJECTIVE_CHARS:
        raise RalphValidationError(
            f"Ralph objective must be at most {MAX_OBJECTIVE_CHARS} characters")
    return objective


def _resolve_promise(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise RalphValidationError("Ralph completion_promise must be a string")
    promise = value.strip()
    if len(promise) > MAX_PROMISE_CHARS:
        raise RalphValidationError(
            f"Ralph completion_promise must be at most {MAX_PROMISE_CHARS} characters")
    return promise


def _resolve_max_iterations(value: Any) -> int:
    if value is None:
        return DEFAULT_MAX_ITERATIONS
    if isinstance(value, bool) or not isinstance(value, int):
        raise RalphValidationError("Ralph max_iterations must be a positive integer")
    if not 1 <= value <= MAX_ITERATIONS_LIMIT:
        raise RalphValidationError(
            f"Ralph max_iterations must be between 1 and {MAX_ITERATIONS_LIMIT}")
    return value


def _normalize_tokens(value: Any) -> int | None:
    """Normalize a token budget: ``None`` or ``0`` means unlimited."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise RalphValidationError("Ralph max_tokens must be a non-negative integer or None")
    if value < 0:
        raise RalphValidationError("Ralph max_tokens must be a non-negative integer or None")
    return value or None


def _normalize_duration(value: Any) -> float | None:
    """Normalize a duration budget: ``None`` or ``0`` means unlimited."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RalphValidationError(
            "Ralph max_duration_seconds must be a non-negative number or None")
    if value < 0:
        raise RalphValidationError(
            "Ralph max_duration_seconds must be a non-negative number or None")
    return float(value) or None


def _non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RalphValidationError(f"Ralph {name} must be a non-negative integer")
    return value


def _normalize_metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RalphValidationError("Ralph metadata must be an object")
    try:
        json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise RalphValidationError(f"Ralph metadata must be JSON-serializable: {exc}") from exc
    return dict(value)


class RalphController:
    """Persistent, budget-guarded Ralph task controller."""

    def __init__(
        self,
        store: RalphStore,
        *,
        runner: RoundRunner | None = None,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        max_reports_kept: int = DEFAULT_MAX_REPORTS_KEPT,
        max_tasks: int = DEFAULT_MAX_TASKS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(failure_threshold, int) or isinstance(failure_threshold, bool):
            raise RalphValidationError("Ralph failure_threshold must be a positive integer")
        if failure_threshold < 1:
            raise RalphValidationError("Ralph failure_threshold must be a positive integer")
        if not isinstance(max_reports_kept, int) or isinstance(max_reports_kept, bool):
            raise RalphValidationError("Ralph max_reports_kept must be a positive integer")
        if max_reports_kept < 1:
            raise RalphValidationError("Ralph max_reports_kept must be a positive integer")
        if not isinstance(max_tasks, int) or isinstance(max_tasks, bool) or max_tasks < 1:
            raise RalphValidationError("Ralph max_tasks must be a positive integer")
        if not callable(clock):
            raise RalphValidationError("Ralph clock must be callable")
        self._store = store
        self._runner = runner
        self._failure_threshold = failure_threshold
        self._max_reports_kept = max_reports_kept
        self._max_tasks = max_tasks
        self._clock = clock
        self._tasks: dict[str, RalphTask] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.recover()

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def store(self) -> RalphStore:
        """The backing store."""
        return self._store

    @property
    def runner(self) -> RoundRunner | None:
        """The injected round runner, when one is configured."""
        return self._runner

    def set_runner(self, runner: RoundRunner | None) -> None:
        """Attach or clear the round runner after construction."""
        self._runner = runner

    def recover(self) -> int:
        """Reload every persisted task from disk, replacing the cache.

        This is what makes a restart useful: call it (or simply construct a new
        controller over the same root) and every ``running``/``paused_budget``
        task is back with its iteration and usage counters intact.
        """
        tasks = self._store.load_all()
        self._tasks = {task.id: task for task in tasks}
        if tasks:
            log.info("ralph.recover tasks=%s root=%s", len(tasks), self._store.root)
        return len(self._tasks)

    # ------------------------------------------------------------------
    # Task definition and reads
    # ------------------------------------------------------------------

    def create(
        self,
        objective: str,
        *,
        completion_promise: str = "",
        max_iterations: int | None = None,
        max_tokens: int | None = None,
        max_duration_seconds: float | None = None,
        failure_threshold: int | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RalphTask:
        """Persist a new task in ``running`` state and return a detached copy."""
        objective_text = _resolve_objective(objective)
        promise = _resolve_promise(completion_promise)
        iterations = _resolve_max_iterations(max_iterations)
        tokens = _normalize_tokens(max_tokens)
        duration = _normalize_duration(max_duration_seconds)
        if failure_threshold is None:
            threshold = self._failure_threshold
        else:
            if (
                isinstance(failure_threshold, bool)
                or not isinstance(failure_threshold, int)
                or failure_threshold < 1
            ):
                raise RalphValidationError(
                    "Ralph failure_threshold must be a positive integer")
            threshold = failure_threshold
        identifier = new_task_id() if task_id is None else validate_task_id(task_id)
        if identifier in self._tasks or self._store.load(identifier) is not None:
            raise RalphValidationError(f"Ralph task {identifier!r} already exists")
        active = sum(1 for task in self._tasks.values() if not task.is_terminal)
        if active >= self._max_tasks:
            raise RalphValidationError(
                f"Ralph controller already tracks {active} non-terminal tasks "
                f"(limit {self._max_tasks}); cancel or complete one first")
        task = RalphTask(
            id=identifier,
            objective=objective_text,
            completion_promise=promise,
            max_iterations=iterations,
            max_tokens=tokens,
            max_duration_seconds=duration,
            failure_threshold=threshold,
            metadata=_normalize_metadata(metadata),
        )
        self._persist(task)
        log.info(
            "ralph.create task=%s max_iterations=%s max_tokens=%s max_duration=%s",
            task.id, task.max_iterations, task.max_tokens, task.max_duration_seconds,
        )
        return task.copy()

    def status(self, task_id: str) -> RalphTask:
        """Return a detached copy of one task (disk fallback on cache miss)."""
        return self._load(task_id).copy()

    def list(self, *, status: str | None = None) -> list[RalphTask]:
        """Return detached copies, most recently updated first."""
        if status is not None and status not in ALL_STATUSES:
            raise RalphValidationError(f"Ralph status filter {status!r} is not a known status")
        tasks = [
            task for task in self._tasks.values()
            if status is None or task.status == status
        ]
        tasks.sort(key=lambda task: task.updated_at, reverse=True)
        return [task.copy() for task in tasks]

    # ------------------------------------------------------------------
    # Lifecycle operations
    # ------------------------------------------------------------------

    async def start(
        self,
        objective: str,
        *,
        completion_promise: str = "",
        max_iterations: int | None = None,
        max_tokens: int | None = None,
        max_duration_seconds: float | None = None,
        failure_threshold: int | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        run: bool = True,
    ) -> RalphTask:
        """Create a task and, unless ``run`` is false, drive it to rest."""
        task = self.create(
            objective,
            completion_promise=completion_promise,
            max_iterations=max_iterations,
            max_tokens=max_tokens,
            max_duration_seconds=max_duration_seconds,
            failure_threshold=failure_threshold,
            task_id=task_id,
            metadata=metadata,
        )
        if not run:
            return task
        return await self.run_to_rest(task.id)

    async def tick(self, task_id: str) -> RalphTask:
        """Run exactly one round for ``task_id`` and persist the result.

        A runner that raises ``Exception`` has produced a *failed round*: the
        iteration and duration are still counted, ``last_error`` is set, a
        failure report is appended, and the round counts towards the circuit
        breaker.  ``BaseException`` (``CancelledError``, ``KeyboardInterrupt``)
        is never caught and leaves the task untouched -- a cancelled round did
        not happen.  A runner returning something that is not a
        :class:`RoundResult` is a contract violation, not a round outcome, and
        raises :class:`RalphValidationError` instead.
        """
        async with self._lock_for(task_id):
            task = self._require(task_id)
            ensure_transition("tick", task.status, STATUS_RUNNING)
            reason = task.budget_exhausted()
            if reason is not None:
                ensure_transition("tick", STATUS_RUNNING, STATUS_PAUSED_BUDGET)
                task.status = STATUS_PAUSED_BUDGET
                task.stop_reason = f"budget:{reason}"
                task.stop_detail = ""
                self._persist(task)
                log.info("ralph.budget_paused task=%s reason=%s", task.id, reason)
                return task.copy()

            runner = self._require_runner()
            iteration = task.iteration + 1
            started = self._clock()
            outcome: RoundResult | None = None
            error_type = ""
            failure_text = ""
            try:
                raw: Any = runner(task.copy(), iteration)
                if inspect.isawaitable(raw):
                    raw = await raw
            except Exception as exc:  # noqa: BLE001 — a crashed round is data, not an escape
                error_type = type(exc).__name__
                failure_text = bound_text(f"{error_type}: {exc}", MAX_ERROR_CHARS)
                log.warning(
                    "ralph.runner_error task=%s iteration=%s error=%s",
                    task.id, iteration, failure_text,
                )
            else:
                if not isinstance(raw, RoundResult):
                    raise RalphValidationError(
                        "Ralph runner must return RoundResult, got "
                        f"{type(raw).__name__}")
                outcome = raw
            elapsed = max(0.0, self._clock() - started)

            if outcome is None:
                duration = elapsed
                tokens_used = 0
                summary_text = ""
                progress_text = ""
                failure = failure_text
                promise_hit = False
            else:
                duration = elapsed if outcome.duration_seconds is None else float(
                    outcome.duration_seconds)
                tokens_used = outcome.tokens_used
                summary_text = outcome.summary
                progress_text = outcome.progress
                failure = outcome.failure
                promise_hit = outcome.promise_hit
                if not promise_hit and task.completion_promise:
                    promise_hit = task.completion_promise in summary_text

            bounded_summary = bound_text(summary_text, MAX_SUMMARY_CHARS)
            bounded_failure = bound_text(failure, MAX_ERROR_CHARS)
            task.iteration = iteration
            task.tokens_used += tokens_used
            task.duration_seconds = round(task.duration_seconds + duration, 6)
            if bounded_summary:
                task.progress = bounded_summary
            if bounded_failure:
                task.consecutive_failures += 1
                task.last_error = bounded_failure
            else:
                task.consecutive_failures = 0
                task.last_error = ""
            if outcome is not None and outcome.handoff is not None:
                task.last_handoff = copy.deepcopy(outcome.handoff)
            task.reports.append({
                "iteration": iteration,
                "tokens_used": tokens_used,
                "duration_seconds": round(duration, 6),
                "promise_hit": bool(promise_hit),
                "failure": bounded_failure,
                "summary": bounded_summary,
                "progress": bound_text(progress_text, MAX_SUMMARY_CHARS),
                "error_type": error_type,
                "consecutive_failures": task.consecutive_failures,
                "at": utc_now_iso(),
            })
            if len(task.reports) > self._max_reports_kept:
                del task.reports[: len(task.reports) - self._max_reports_kept]

            if promise_hit:
                task.status = STATUS_COMPLETED
                task.stop_reason = STOP_REASON_PROMISE
                task.stop_detail = ""
            elif task.consecutive_failures >= task.failure_threshold:
                task.status = STATUS_FAILED
                task.stop_reason = STOP_REASON_FAILURES
                task.stop_detail = ""
            else:
                reason = task.budget_exhausted()
                if reason is not None:
                    task.status = STATUS_PAUSED_BUDGET
                    task.stop_reason = f"budget:{reason}"
                    task.stop_detail = ""
            ensure_transition("tick", STATUS_RUNNING, task.status)
            self._persist(task)
            log.info(
                "ralph.round task=%s iteration=%s status=%s tokens=%s failures=%s",
                task.id, task.iteration, task.status, task.tokens_used,
                task.consecutive_failures,
            )
            return task.copy()

    async def run_to_rest(self, task_id: str, *, max_rounds: int | None = None) -> RalphTask:
        """Tick until the task leaves ``running`` or ``max_rounds`` rounds ran.

        Runner exceptions are folded into failed rounds by :meth:`tick`, so this
        loop keeps going until the circuit breaker, a budget, or the promise
        stops it.  Only controller errors (unknown task, store failure) raise.
        """
        if max_rounds is not None:
            max_rounds = _non_negative_int(max_rounds, "max_rounds")
        rounds = 0
        while True:
            task = self.status(task_id)
            if task.status != STATUS_RUNNING:
                return task
            if max_rounds is not None and rounds >= max_rounds:
                return task
            await self.tick(task_id)
            rounds += 1

    async def pause(self, task_id: str, *, reason: str = "") -> RalphTask:
        """Move a running task to ``paused`` (idempotent while paused)."""
        async with self._lock_for(task_id):
            task = self._require(task_id)
            if task.status == STATUS_PAUSED:
                return task.copy()
            ensure_transition("pause", task.status, STATUS_PAUSED)
            task.status = STATUS_PAUSED
            self._set_stop(task, STOP_REASON_PAUSE, reason)
            self._persist(task)
            return task.copy()

    async def resume(
        self,
        task_id: str,
        *,
        additional_tokens: int | None = None,
        additional_duration_seconds: float | None = None,
        additional_iterations: int | None = None,
        reason: str = "",
    ) -> RalphTask:
        """Append budget to a paused task and return it to ``running``.

        A ``paused_budget`` task cannot be resumed without at least one addition
        that actually clears the exhausted dimension; a plain ``paused`` task
        resumes without additions.
        """
        async with self._lock_for(task_id):
            task = self._require(task_id)
            ensure_transition("resume", task.status, STATUS_RUNNING)
            added = self._add_budget(
                task,
                additional_tokens=additional_tokens,
                additional_duration_seconds=additional_duration_seconds,
                additional_iterations=additional_iterations,
            )
            if task.status == STATUS_PAUSED_BUDGET:
                if not added:
                    raise RalphValidationError(
                        "resuming a budget-paused Ralph task requires additional budget "
                        "(additional_tokens, additional_duration_seconds, or "
                        "additional_iterations)")
                still = task.budget_exhausted()
                if still is not None:
                    raise RalphValidationError(
                        f"resume additions did not clear the {still!r} budget; "
                        "add budget for that dimension")
            task.status = STATUS_RUNNING
            task.stop_reason = ""
            task.stop_detail = ""
            task.resume_count += 1
            self._persist(task)
            log.info("ralph.resume task=%s reason=%s resume_count=%s",
                     task.id, reason, task.resume_count)
            return task.copy()

    async def cancel(self, task_id: str, *, reason: str = "") -> RalphTask:
        """Cancel an active task; cancelling a cancelled task is a no-op."""
        async with self._lock_for(task_id):
            task = self._require(task_id)
            if task.status == STATUS_CANCELLED:
                return task.copy()
            ensure_transition("cancel", task.status, STATUS_CANCELLED)
            task.status = STATUS_CANCELLED
            self._set_stop(task, STOP_REASON_CANCEL, reason)
            self._persist(task)
            log.info("ralph.cancel task=%s reason=%s", task.id, reason)
            return task.copy()

    async def complete(self, task_id: str, *, summary: str = "") -> RalphTask:
        """Mark an active task complete; completing a completed task is a no-op."""
        async with self._lock_for(task_id):
            task = self._require(task_id)
            if task.status == STATUS_COMPLETED:
                return task.copy()
            ensure_transition("complete", task.status, STATUS_COMPLETED)
            task.status = STATUS_COMPLETED
            task.stop_reason = STOP_REASON_MANUAL
            task.stop_detail = ""
            if summary:
                task.progress = bound_text(summary, MAX_SUMMARY_CHARS)
            self._persist(task)
            log.info("ralph.complete task=%s manual=True", task.id)
            return task.copy()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _set_stop(task: RalphTask, base: str, detail: str = "") -> None:
        """Set the machine stop token and the optional operator note."""
        task.stop_reason = base
        task.stop_detail = (detail or "").strip()

    def _add_budget(
        self,
        task: RalphTask,
        *,
        additional_tokens: int | None,
        additional_duration_seconds: float | None,
        additional_iterations: int | None,
    ) -> bool:
        added = False
        if additional_tokens is not None:
            value = _non_negative_int(additional_tokens, "additional_tokens")
            if value:
                if task.max_tokens is None:
                    raise RalphValidationError(
                        "Ralph task has no token budget; additional_tokens cannot be applied")
                task.max_tokens += value
                added = True
        if additional_duration_seconds is not None:
            if isinstance(additional_duration_seconds, bool) or not isinstance(
                additional_duration_seconds, (int, float)
            ):
                raise RalphValidationError(
                    "Ralph additional_duration_seconds must be a non-negative number")
            seconds = float(additional_duration_seconds)
            if seconds < 0:
                raise RalphValidationError(
                    "Ralph additional_duration_seconds must be a non-negative number")
            if seconds:
                if task.max_duration_seconds is None:
                    raise RalphValidationError(
                        "Ralph task has no duration budget; "
                        "additional_duration_seconds cannot be applied")
                task.max_duration_seconds = round(task.max_duration_seconds + seconds, 6)
                added = True
        if additional_iterations is not None:
            value = _non_negative_int(additional_iterations, "additional_iterations")
            if value:
                if task.max_iterations + value > MAX_ITERATIONS_LIMIT:
                    raise RalphValidationError(
                        f"Ralph max_iterations must stay below {MAX_ITERATIONS_LIMIT}")
                task.max_iterations += value
                added = True
        return added

    def _require_runner(self) -> RoundRunner:
        if self._runner is None:
            raise RalphRunnerUnavailableError(
                "No Ralph round runner is configured. Inject an async "
                "runner(task, iteration) -> RoundResult(...) before starting rounds; "
                "the durable controller never calls a model itself.")
        return self._runner

    def _lock_for(self, task_id: str) -> asyncio.Lock:
        """One lock per task id; lazily created inside the running loop."""
        lock = self._locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[task_id] = lock
        return lock

    def _load(self, task_id: str) -> RalphTask:
        validate_task_id(task_id)
        task = self._tasks.get(task_id)
        if task is not None:
            return task
        task = self._store.load(task_id)
        if task is None:
            raise RalphNotFoundError(f"Ralph task {task_id!r} was not found")
        self._tasks[task_id] = task
        return task

    def _require(self, task_id: str) -> RalphTask:
        return self._load(task_id)

    def _persist(self, task: RalphTask) -> None:
        self._store.save(task)
        self._tasks[task.id] = task
