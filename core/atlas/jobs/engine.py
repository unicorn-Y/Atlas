"""Atlas background job engine.

One engine owns a directory: an atomically rewritten JSON ledger plus the
bounded stdout/stderr tails of every job.  The lifecycle is the task-book state
machine::

    queued -> running -> succeeded | failed | cancelled
                       (a new process loads a non-terminal record as interrupted)

Design points that matter operationally:

* ``submit`` returns at once with a ``queued`` job; a semaphore caps how many
  jobs run at the same time, so extra work waits instead of piling up.
* Output is captured into per-stream byte rings (default 64 KiB each).  The
  ledger keeps the same bounded tails, so ``atlas.jobs.engine.JobEngine`` can
  be re-created in a new process and still answer ``output`` for old jobs.
* Every transition and every bounded output snapshot is written through
  :mod:`atlas.atomic_io` (temp file, fsync, replace).  The ledger never holds
  anything but JSON-safe values.
* ``cancel`` for a subprocess job calls
  :func:`atlas.engine.agent.deadline.kill_process_tree` before cancelling the
  asyncio task, so children do not outlive the record.
* Per-job ``max_runtime`` wraps execution in ``asyncio.wait_for``; a timeout
  kills the process tree and settles ``failed`` with a stable message.
* The process launcher is injectable, so unit tests drive fake processes with
  a pid and in-memory streams and never spawn a real child.
* Wave 8: the ledger read-modify-write and the startup recovery hold a
  cross-process advisory lock (:mod:`atlas.automation.file_lock`), and a
  leftover child is killed only after :mod:`atlas.jobs.orphan` confirms the
  recorded ``pid`` + ``pid_start_time`` + ``command_fingerprint`` still belong
  to this job.  A reused PID is reported as ``orphaned`` and left running;
  the decision is recorded in ``orphan_recovery``.

One engine per ledger directory is the supported topology.  A second engine
opened over the same directory treats every non-terminal record it loads as an
orphan of the previous process, marks it ``interrupted`` and — when the
fingerprint confirms it — terminates the leftover child tree.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import structlog

if TYPE_CHECKING:
    from atlas.safety.sandbox_policy import SandboxExecutionPolicy

from atlas import atomic_io
from atlas.engine.agent.deadline import kill_process_tree
from atlas.jobs.orphan import (
    command_fingerprint,
    process_start_time,
    terminate_verified_orphan,
)


def _advisory_lock(target: Path, timeout: float | None):
    """Lazy import so ``atlas.jobs`` stays importable without ``atlas.automation``.

    The lock module itself is standard-library only, but ``atlas.automation``'s
    package ``__init__`` pulls the DBOS engine; a jobs-only CLI must not pay that
    on import. The first ledger operation imports it inside a worker thread.
    """
    from atlas.automation.file_lock import advisory_lock

    return advisory_lock(target, timeout=timeout)


def _lock_path_for(target: Path) -> Path:
    from atlas.automation.file_lock import lock_path_for

    return lock_path_for(target)

log = structlog.get_logger()

LEDGER_VERSION = 1
LEDGER_FILENAME = "jobs.json"
DEFAULT_OUTPUT_LIMIT_BYTES = 64 * 1024
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_RECORDS = 200
#: Coalescing window for output snapshots.  State transitions always flush.
OUTPUT_FLUSH_SECONDS = 0.05
MAX_ERROR_CHARS = 2000

_KIND_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
#: Mirrors :data:`atlas.automation.file_lock.DEFAULT_LOCK_TIMEOUT_SECONDS`; the
#: W8 acceptance test asserts the two stay equal (jobs imports it lazily).
DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATES = frozenset({
    JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.INTERRUPTED,
})


class JobEngineError(RuntimeError):
    """A job operation was rejected by the engine."""


class JobNotFoundError(JobEngineError, KeyError):
    """The requested job id is unknown to this engine."""


def _now() -> float:
    return time.time()


def _clean_error(value: object) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", str(value or ""))
    return text.strip()[:MAX_ERROR_CHARS]


def _normalize_kind(kind: object) -> str:
    value = re.sub(r"[^a-z0-9-]+", "-", str(kind or "task").strip().casefold()).strip("-")
    if not value:
        value = "task"
    if not value[0].isalpha():
        value = f"task-{value}"
    value = value[:32].rstrip("-")
    if not _KIND_RE.fullmatch(value):
        raise JobEngineError(f"invalid job kind: {kind!r}")
    return value


def _record_is_terminal(record: Mapping[str, Any]) -> bool:
    """Ledger-side terminal check that tolerates an unknown/corrupt state."""
    try:
        state = JobState(str(record.get("state") or "").casefold())
    except ValueError:
        return False
    return state in TERMINAL_STATES


def _orphan_error(verdict: Mapping[str, Any]) -> str:
    """Stable error text for a recovered record; always names ``interrupted``."""
    decision = str(verdict.get("decision") or "")
    detail = str(verdict.get("detail") or "")
    if decision == "killed":
        return (
            "interrupted: previous engine process exited; the leftover child "
            f"tree was terminated ({detail})"
        )
    if decision in {"already_dead", "no_process"}:
        return "interrupted: previous engine process exited before the job settled"
    if decision == "kill_failed":
        return (
            "interrupted: previous engine process exited; the recorded pid could "
            f"not be terminated ({detail})"
        )
    return (
        "interrupted: previous engine process exited; the recorded pid was left "
        f"running (orphaned: {decision}: {detail})"
    )


class BoundedOutput:
    """A byte ring that keeps the tail and remembers how much it dropped."""

    def __init__(self, limit_bytes: int = DEFAULT_OUTPUT_LIMIT_BYTES) -> None:
        if not isinstance(limit_bytes, int) or limit_bytes <= 0:
            raise ValueError("output limit must be a positive integer")
        self.limit_bytes = limit_bytes
        self.total_bytes = 0
        self.dropped_bytes = 0
        self._buffer = bytearray()

    def append(self, data: bytes | str) -> None:
        chunk = data.encode("utf-8", errors="replace") if isinstance(data, str) else bytes(data)
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self._buffer.extend(chunk)
        overflow = len(self._buffer) - self.limit_bytes
        if overflow > 0:
            del self._buffer[:overflow]
            self.dropped_bytes += overflow

    @property
    def text(self) -> str:
        return bytes(self._buffer).decode("utf-8", errors="replace")

    @property
    def retained_bytes(self) -> int:
        return len(self._buffer)

    def restore(self, text: str, *, total_bytes: int | None = None,
                dropped_bytes: int | None = None) -> None:
        """Load a persisted tail without pretending it was just produced."""
        raw = str(text or "").encode("utf-8", errors="replace")
        kept = raw[-self.limit_bytes:]
        self._buffer = bytearray(kept)
        self.total_bytes = int(total_bytes if total_bytes is not None else len(raw))
        self.dropped_bytes = int(
            dropped_bytes if dropped_bytes is not None
            else max(0, self.total_bytes - len(kept))
        )


@dataclass(frozen=True)
class JobView:
    """Immutable, JSON-serialisable view of one job."""

    id: str
    kind: str
    label: str
    state: JobState
    submitted_at: float
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    pid: int | None = None
    error: str | None = None
    cancel_requested: bool = False
    max_runtime: float | None = None
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_dropped_bytes: int = 0
    stderr_dropped_bytes: int = 0

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "state": self.state.value,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "pid": self.pid,
            "error": self.error,
            "cancel_requested": self.cancel_requested,
            "max_runtime": self.max_runtime,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "stdout_dropped_bytes": self.stdout_dropped_bytes,
            "stderr_dropped_bytes": self.stderr_dropped_bytes,
        }


@dataclass(frozen=True)
class JobOutput:
    """Bounded stdout/stderr tails plus the accounting for what was dropped."""

    id: str
    state: JobState
    stdout: str
    stderr: str
    stdout_bytes: int
    stderr_bytes: int
    stdout_dropped_bytes: int
    stderr_dropped_bytes: int
    exit_code: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state.value,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "stdout_dropped_bytes": self.stdout_dropped_bytes,
            "stderr_dropped_bytes": self.stderr_dropped_bytes,
            "exit_code": self.exit_code,
            "error": self.error,
        }


@dataclass(frozen=True)
class JobResult:
    """Optional producer result; a non-zero ``exit_code`` settles ``failed``."""

    exit_code: int | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ProcessSpec:
    """Everything the launcher may use; no shell, no implicit environment."""

    argv: tuple[str, ...]
    cwd: str | None = None
    env: dict[str, str] | None = None


class ProcessLike(Protocol):
    """The subset of ``asyncio.subprocess.Process`` the engine relies on."""

    pid: int
    returncode: int | None
    stdout: Any
    stderr: Any

    async def wait(self) -> int: ...


ProcessLauncher = Callable[[ProcessSpec], Awaitable[ProcessLike]]
RunCallable = Callable[["JobContext"], Awaitable[Any]]
KillTree = Callable[[int], Any]


async def launch_subprocess(spec: ProcessSpec) -> Any:
    """Default launcher: a real child with piped stdout/stderr."""
    return await asyncio.create_subprocess_exec(
        *spec.argv,
        cwd=spec.cwd,
        env=spec.env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


class JobContext:
    """Producer face for async jobs: job id, output writers, cancellation flag."""

    def __init__(self, engine: JobEngine, job_id: str) -> None:
        self._engine = engine
        self.job_id = job_id

    @property
    def cancelled(self) -> bool:
        job = self._engine._jobs.get(self.job_id)
        return bool(job and job.cancel_requested)

    def write_stdout(self, data: bytes | str) -> None:
        self._engine.append_stdout(self.job_id, data)

    def write_stderr(self, data: bytes | str) -> None:
        self._engine.append_stderr(self.job_id, data)


@dataclass
class _JobSpec:
    kind: str
    label: str
    runner: RunCallable | None
    command: tuple[str, ...] | None
    cwd: str | None
    env: dict[str, str] | None
    max_runtime: float | None
    sandbox_policy: SandboxExecutionPolicy | None = None


@dataclass
class _TrackedJob:
    id: str
    kind: str
    label: str
    state: JobState
    submitted_at: float
    stdout: BoundedOutput
    stderr: BoundedOutput
    spec: _JobSpec
    started_at: float | None = None
    finished_at: float | None = None
    exit_code: int | None = None
    pid: int | None = None
    error: str | None = None
    cancel_requested: bool = False
    # Process identity witnesses captured at spawn; see atlas.jobs.orphan.
    pid_start_time: float | None = None
    command_fingerprint: str = ""
    orphan_recovery: dict[str, Any] | None = None
    process: ProcessLike | None = None
    task: asyncio.Task[None] | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def view(self) -> JobView:
        return JobView(
            id=self.id, kind=self.kind, label=self.label, state=self.state,
            submitted_at=self.submitted_at, started_at=self.started_at,
            finished_at=self.finished_at, exit_code=self.exit_code, pid=self.pid,
            error=self.error, cancel_requested=self.cancel_requested,
            max_runtime=self.spec.max_runtime,
            stdout_bytes=self.stdout.total_bytes, stderr_bytes=self.stderr.total_bytes,
            stdout_dropped_bytes=self.stdout.dropped_bytes,
            stderr_dropped_bytes=self.stderr.dropped_bytes,
        )

    def record(self) -> dict[str, Any]:
        return {
            **self.view().to_dict(),
            "stdout": self.stdout.text,
            "stderr": self.stderr.text,
            "pid_start_time": self.pid_start_time,
            "command_fingerprint": self.command_fingerprint,
            "orphan_recovery": self.orphan_recovery,
            "version": LEDGER_VERSION,
        }


class JobLedger:
    """Atomic JSON ledger over one directory.

    ``load``, ``save`` and ``mutate`` hold ``<ledger>.lock`` (a cross-process
    advisory lock) so a second process cannot interleave a read-modify-write.

    A malformed ledger is never fatal: it is reported and treated as empty so a
    damaged file cannot stop the desktop backend from starting.
    """

    def __init__(
        self, root: str | Path, *, lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT_SECONDS
    ) -> None:
        self.root = Path(root)
        self.path = self.root / LEDGER_FILENAME
        self.lock_path = _lock_path_for(self.path)
        self.lock_timeout = lock_timeout

    def _read_unlocked(self) -> list[dict[str, Any]]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            log.warning("jobs.ledger_read_failed", path=str(self.path), error=str(exc))
            return []
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("jobs.ledger_corrupt", path=str(self.path), error=str(exc))
            return []
        if not isinstance(payload, dict) or payload.get("version") != LEDGER_VERSION:
            log.warning(
                "jobs.ledger_version_unsupported",
                path=str(self.path), version=(payload or {}).get("version")
                if isinstance(payload, dict) else None,
            )
            return []
        records = payload.get("jobs")
        if not isinstance(records, list):
            return []
        return [record for record in records if isinstance(record, dict)]

    def _write_unlocked(self, records: Sequence[dict[str, Any]]) -> None:
        payload = {
            "version": LEDGER_VERSION,
            "saved_at": _now(),
            "jobs": list(records),
        }
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        atomic_io.atomic_write_text(
            self.path, text, mode=0o600, create_parents=True,
        )

    def load(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        with _advisory_lock(self.path, self.lock_timeout):
            return self._read_unlocked()

    def save(self, records: Sequence[dict[str, Any]]) -> None:
        with _advisory_lock(self.path, self.lock_timeout):
            self._write_unlocked(records)

    def mutate(self, callback: Callable[[list[dict[str, Any]]], Any]) -> Any:
        """Read-modify-write the ledger under the cross-process advisory lock.

        Startup recovery uses this so two processes opening the same ledger
        cannot each load the old document and let the later save drop the other
        one's orphan markers.
        """
        with _advisory_lock(self.path, self.lock_timeout):
            records = self._read_unlocked()
            result = callback(records)
            self._write_unlocked(records)
            return result


class JobEngine:
    """Submit, observe, cancel and recover background jobs.

    ``root`` receives ``jobs.json``; the directory is created on the first
    write.  ``launcher`` handles subprocess jobs and ``kill_tree`` defaults to
    :func:`atlas.engine.agent.deadline.kill_process_tree`; both are injectable
    for tests.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_runtime: float | None = None,
        output_limit_bytes: int = DEFAULT_OUTPUT_LIMIT_BYTES,
        max_records: int = DEFAULT_MAX_RECORDS,
        launcher: ProcessLauncher | None = None,
        kill_tree: KillTree | None = None,
        clock: Callable[[], float] = _now,
    ) -> None:
        if not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")
        if max_runtime is not None and (
            not isinstance(max_runtime, (int, float)) or max_runtime <= 0
        ):
            raise ValueError("max_runtime must be a positive number or None")
        if not isinstance(output_limit_bytes, int) or output_limit_bytes <= 0:
            raise ValueError("output_limit_bytes must be a positive integer")
        if not isinstance(max_records, int) or max_records < 1:
            raise ValueError("max_records must be a positive integer")
        self.root = Path(root)
        self.ledger = JobLedger(self.root)
        self.max_concurrency = max_concurrency
        self.max_runtime = float(max_runtime) if max_runtime is not None else None
        self.output_limit_bytes = output_limit_bytes
        self.max_records = max_records
        self._launcher = launcher or launch_subprocess
        self._kill_tree = kill_tree or kill_process_tree
        self._clock = clock
        self._jobs: dict[str, _TrackedJob] = {}
        self._semaphore: asyncio.Semaphore | None = None
        self._persist_lock: asyncio.Lock | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._started = False
        self._closing = False

    # --- lifecycle ---------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> JobEngine:
        """Create loop primitives, load the ledger and interrupt orphan jobs.

        A non-terminal record is a leftover of a previous engine process.  Its
        recorded child is killed only after :mod:`atlas.jobs.orphan` confirms
        the pid still belongs to this job (start_time + argv fingerprint); a
        reused PID or an unverifiable legacy record is left running and marked
        ``interrupted`` with the decision recorded under ``orphan_recovery``.
        """
        if self._closing:
            raise JobEngineError("job engine was shut down")
        if self._started:
            return self
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._persist_lock = asyncio.Lock()
        self._jobs = {}
        try:
            records = await asyncio.to_thread(self.ledger.load)
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning(
                "jobs.ledger_lock_unavailable", path=str(self.ledger.path), error=str(exc),
            )
            records = self.ledger._read_unlocked()  # atomic replace keeps this consistent
        pending = [record for record in records if not _record_is_terminal(record)]
        if pending:
            decisions = await asyncio.to_thread(self._recover_orphan_processes, pending)
            try:
                records = await asyncio.to_thread(
                    self.ledger.mutate,
                    lambda items: self._mark_interrupted(items, decisions),
                )
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning(
                    "jobs.orphan_recovery_persist_failed",
                    path=str(self.ledger.path), error=str(exc),
                )
                records = self._mark_interrupted(records, decisions)
            log.info("jobs.orphans_interrupted", path=str(self.ledger.path))
        for record in records:
            job = self._job_from_record(record)
            if job is None:
                continue
            if job.state in TERMINAL_STATES:
                job.done.set()
            self._jobs[job.id] = job
        self._started = True
        return self

    def _recover_orphan_processes(
        self, records: Sequence[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Verify and (only when confirmed) terminate recorded child trees."""
        decisions: dict[str, dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            job_id = str(record.get("id") or "")
            if not job_id:
                continue
            verdict = terminate_verified_orphan(record, killer=self._kill_tree)
            decisions[job_id] = verdict.to_dict()
            log.info(
                "jobs.orphan_recovery",
                job_id=job_id,
                pid=record.get("pid"),
                decision=verdict.decision,
            )
        return decisions

    def _mark_interrupted(
        self,
        records: list[dict[str, Any]],
        decisions: Mapping[str, dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Mark every still-non-terminal record ``interrupted`` (pure state edit)."""
        for record in records:
            if not isinstance(record, dict) or _record_is_terminal(record):
                continue
            job_id = str(record.get("id") or "")
            if not job_id:
                continue
            verdict = decisions.get(job_id) or {
                "decision": "no_process",
                "detail": "record has no child pid",
                "pid": None,
            }
            record["state"] = JobState.INTERRUPTED.value
            record["finished_at"] = self._clock()
            record["error"] = _orphan_error(verdict)
            record["orphan_recovery"] = verdict
        return records

    async def __aenter__(self) -> JobEngine:
        return await self.start()

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.stop()

    async def stop(self) -> None:
        """Canonical stop: kill every live child, settle active jobs, persist.

        Records still running are settled ``cancelled`` (the caller asked the
        engine to stop).  A process that dies with the engine is recovered as
        ``interrupted`` by the next engine instance.  Idempotent; the engine
        stays closed afterwards and a later ``submit`` is rejected.
        """
        if not self._started:
            return
        self._closing = True
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._flush_task
            self._flush_task = None
        tasks: list[asyncio.Task[None]] = []
        for job in list(self._jobs.values()):
            if job.state in TERMINAL_STATES:
                continue
            job.cancel_requested = True
            await self._kill_process(job)
            if job.task is not None and not job.task.done():
                job.task.cancel()
                tasks.append(job.task)
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        # A producer may have raced the cancellation; settle anything left.
        for job in list(self._jobs.values()):
            if job.state not in TERMINAL_STATES:
                await self._settle(
                    job, JobState.CANCELLED, error="engine shutdown before the job settled",
                )
        try:
            await self._persist()
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("jobs.persist_failed", path=str(self.ledger.path), error=str(exc))
        # Stays closed: a shutdown engine must not accept or resurrect work.
        # ``started`` is the lifecycle predicate callers (and health surfaces)
        # read; leaving it True after stop made a stopped engine look live.
        self._started = False

    async def shutdown(self) -> None:
        """Backward-compatible alias for :meth:`stop` (PACK-47 canonical name)."""
        await self.stop()

    # --- submission --------------------------------------------------------

    async def submit(
        self,
        kind: str = "task",
        *,
        label: str = "",
        runner: RunCallable | None = None,
        command: Sequence[str] | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        max_runtime: float | None = None,
        sandbox_policy: SandboxExecutionPolicy | None = None,
    ) -> JobView:
        """Register a job and return its ``queued`` view immediately.

        Exactly one producer is required: an async ``runner`` (in-process work)
        or a ``command`` argv (subprocess work).  ``max_runtime`` overrides the
        engine default; a non-positive value is rejected.
        """
        await self.start()
        if self._closing:
            raise JobEngineError("job engine is shutting down")
        if (runner is None) == (command is None):
            raise JobEngineError("exactly one of runner or command is required")
        normalized_kind = _normalize_kind(kind)
        if command is not None:
            argv = tuple(str(item) for item in command)
            if not argv or any(not item for item in argv):
                raise JobEngineError("command must be a non-empty argv of non-empty strings")
            cwd_value = str(cwd) if cwd is not None else None
            command_spec: tuple[str, ...] | None = argv
        else:
            cwd_value = str(cwd) if cwd is not None else None
            command_spec = None
        limit = self.max_runtime if max_runtime is None else float(max_runtime)
        if limit is not None and limit <= 0:
            raise JobEngineError("max_runtime must be a positive number")
        if not isinstance(label, str):
            label = str(label)
        job_id = f"{normalized_kind}-{uuid.uuid4().hex[:10]}"
        while job_id in self._jobs:
            job_id = f"{normalized_kind}-{uuid.uuid4().hex[:10]}"
        job = _TrackedJob(
            id=job_id, kind=normalized_kind, label=label.strip()[:500],
            state=JobState.QUEUED, submitted_at=self._clock(),
            stdout=BoundedOutput(self.output_limit_bytes),
            stderr=BoundedOutput(self.output_limit_bytes),
            spec=_JobSpec(
                kind=normalized_kind, label=label.strip()[:500], runner=runner,
                command=command_spec, cwd=cwd_value, env=dict(env) if env else None,
                max_runtime=limit,
                sandbox_policy=sandbox_policy,
            ),
        )
        self._jobs[job.id] = job
        await self._persist()
        job.task = asyncio.create_task(self._run_job(job), name=f"atlas-job-{job.id}")
        return job.view()

    # --- producer execution ------------------------------------------------

    async def _run_job(self, job: _TrackedJob) -> None:
        acquired = False
        try:
            if job.cancel_requested:
                await self._settle(job, JobState.CANCELLED)
                return
            assert self._semaphore is not None
            await self._semaphore.acquire()
            acquired = True
            if job.cancel_requested:
                await self._settle(job, JobState.CANCELLED)
                return
            job.state = JobState.RUNNING
            job.started_at = self._clock()
            await self._persist()
            try:
                if job.spec.max_runtime:
                    result = await asyncio.wait_for(
                        self._execute(job), timeout=job.spec.max_runtime,
                    )
                else:
                    result = await self._execute(job)
            except TimeoutError:
                await self._kill_process(job)
                await self._settle(
                    job, JobState.FAILED,
                    error=f"job exceeded max runtime of {job.spec.max_runtime:g}s",
                )
                return
            except asyncio.CancelledError:
                if not job.cancel_requested:
                    await self._settle(
                        job, JobState.INTERRUPTED, error="job task was cancelled",
                    )
                else:
                    await self._settle(job, JobState.CANCELLED)
                return
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
                ImportError,
                AssertionError,
            ) as exc:
                await self._kill_process(job)
                await self._settle(
                    job, JobState.FAILED, error=f"{type(exc).__name__}: {exc}",
                )
                return
            outcome = _coerce_result(result)
            if job.cancel_requested:
                await self._settle(job, JobState.CANCELLED, exit_code=outcome.exit_code)
            elif outcome.exit_code not in (None, 0):
                await self._settle(
                    job, JobState.FAILED, exit_code=outcome.exit_code,
                    error=outcome.detail or f"exit code {outcome.exit_code}",
                )
            else:
                await self._settle(
                    job, JobState.SUCCEEDED, exit_code=outcome.exit_code,
                    error=outcome.detail,
                )
        except asyncio.CancelledError:
            if job.state not in TERMINAL_STATES:
                await self._settle(
                    job,
                    JobState.CANCELLED if job.cancel_requested else JobState.INTERRUPTED,
                    error=None if job.cancel_requested else "job task was cancelled",
                )
        finally:
            if acquired and self._semaphore is not None:
                self._semaphore.release()

    async def _execute(self, job: _TrackedJob) -> Any:
        if job.spec.command is not None:
            return await self._execute_process(job)
        assert job.spec.runner is not None
        context = JobContext(self, job.id)
        return await job.spec.runner(context)

    async def _execute_process(self, job: _TrackedJob) -> JobResult:
        from atlas.engine.tools.child_process_env import child_process_env

        # Never hand the daemon's full environment to a background command:
        # child_process_env applies the configured inherit/scrub policy and
        # removes model-provider credentials, while caller overrides survive.
        argv = job.spec.command or ()
        env = child_process_env(job.spec.env, strict_inheritance=True)
        policy = job.spec.sandbox_policy
        if policy is not None and policy.mode != "danger-full-access":
            from atlas.safety.sandbox_provider import core_pythonpath, resolve_sandbox_provider

            provider = resolve_sandbox_provider(policy)
            confined = await provider.confine(argv, policy)
            if confined.enforcement != "full":
                raise JobEngineError(f"Cannot enforce {policy.mode} for the background process.")
            argv = confined.argv
            if core := core_pythonpath():
                env["PYTHONPATH"] = core
        spec = ProcessSpec(argv=argv, cwd=job.spec.cwd, env=env)
        process = await self._launcher(spec)
        job.process = process
        job.pid = int(getattr(process, "pid", 0) or 0) or None
        job.command_fingerprint = command_fingerprint(spec.argv)
        if job.pid:
            # Capture the creation time right after spawn: it is the strongest
            # witness against a later PID reuse ("is this still my child?").
            job.pid_start_time = await asyncio.to_thread(process_start_time, int(job.pid))
        await self._persist()
        drains = [
            asyncio.create_task(self._drain(job, process.stdout, job.stdout)),
            asyncio.create_task(self._drain(job, process.stderr, job.stderr)),
        ]
        try:
            returncode = await process.wait()
        except asyncio.CancelledError:
            for drain in drains:
                drain.cancel()
            for drain in drains:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await drain
            raise
        for drain in drains:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await drain
        code = int(returncode) if returncode is not None else getattr(process, "returncode", None)
        return JobResult(exit_code=int(code) if code is not None else None)

    async def _drain(self, job: _TrackedJob, stream: Any, sink: BoundedOutput) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(8192)
            if not chunk:
                break
            sink.append(chunk)
            self._schedule_persist()
        await self._persist()

    def _schedule_persist(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self) -> None:
        try:
            await asyncio.sleep(OUTPUT_FLUSH_SECONDS)
            await self._persist()
        except asyncio.CancelledError:
            return
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("jobs.persist_failed", error=str(exc))

    # --- output + controls -------------------------------------------------

    def append_stdout(self, job_id: str, data: bytes | str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.state in TERMINAL_STATES:
            return
        job.stdout.append(data)
        self._schedule_persist()

    def append_stderr(self, job_id: str, data: bytes | str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.state in TERMINAL_STATES:
            return
        job.stderr.append(data)
        self._schedule_persist()

    def get(self, job_id: str) -> JobView | None:
        job = self._jobs.get(job_id)
        return job.view() if job is not None else None

    def require(self, job_id: str) -> JobView:
        view = self.get(job_id)
        if view is None:
            raise JobNotFoundError(f"unknown job: {job_id}")
        return view

    def list(self) -> list[JobView]:
        return [job.view() for job in sorted(
            self._jobs.values(), key=lambda item: (item.submitted_at, item.id),
        )]

    def output(self, job_id: str) -> JobOutput:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"unknown job: {job_id}")
        return JobOutput(
            id=job.id, state=job.state, stdout=job.stdout.text, stderr=job.stderr.text,
            stdout_bytes=job.stdout.total_bytes, stderr_bytes=job.stderr.total_bytes,
            stdout_dropped_bytes=job.stdout.dropped_bytes,
            stderr_dropped_bytes=job.stderr.dropped_bytes,
            exit_code=job.exit_code, error=job.error,
        )

    async def wait(self, job_id: str, timeout: float | None = None) -> JobView:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"unknown job: {job_id}")
        if timeout is None:
            await job.done.wait()
        else:
            await asyncio.wait_for(job.done.wait(), timeout)
        return job.view()

    async def cancel(self, job_id: str) -> bool:
        """Request termination; returns whether this call changed the record.

        For a running subprocess the process tree is terminated first and the
        waiting task is cancelled afterwards, so the engine never depends on a
        cooperative producer.
        """
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"unknown job: {job_id}")
        if job.state in TERMINAL_STATES:
            return False
        job.cancel_requested = True
        await self._persist()
        if job.process is not None:
            await self._kill_process(job)
        if job.task is not None and not job.task.done():
            job.task.cancel()
        await job.done.wait()
        return job.state == JobState.CANCELLED

    # --- internals ---------------------------------------------------------

    async def _kill_process(self, job: _TrackedJob) -> None:
        pid = job.pid
        if not pid:
            return
        try:
            await asyncio.to_thread(self._kill_tree, int(pid))
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
            log.warning("jobs.kill_tree_failed", job_id=job.id, pid=pid, error=str(exc))

    async def _settle(self, job: _TrackedJob, state: JobState, *,
                      exit_code: int | None = None, error: str | None = None) -> None:
        if job.state in TERMINAL_STATES:
            return
        job.state = state
        if exit_code is not None:
            job.exit_code = int(exit_code)
        if error:
            job.error = _clean_error(error)
        job.finished_at = self._clock()
        try:
            await self._persist()
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("jobs.persist_failed", job_id=job.id, error=str(exc))
        finally:
            job.done.set()

    async def _persist(self) -> None:
        if self._persist_lock is None:
            return
        async with self._persist_lock:
            records = self._records_for_ledger()
            await asyncio.to_thread(self.ledger.save, records)

    def _records_for_ledger(self) -> list[dict[str, Any]]:
        jobs = sorted(self._jobs.values(), key=lambda item: (item.submitted_at, item.id))
        if len(jobs) <= self.max_records:
            return [job.record() for job in jobs]
        active = [job for job in jobs if job.state not in TERMINAL_STATES]
        settled = [job for job in jobs if job.state in TERMINAL_STATES]
        keep_settled = max(0, self.max_records - len(active))
        retained = active + settled[-keep_settled:] if keep_settled else active
        return [job.record() for job in sorted(
            retained, key=lambda item: (item.submitted_at, item.id),
        )]

    def _job_from_record(self, record: dict[str, Any]) -> _TrackedJob | None:
        value = record.get("id")
        if not isinstance(value, str) or not value:
            return None
        try:
            state = JobState(str(record.get("state") or "").casefold())
        except ValueError:
            state = JobState.INTERRUPTED
        try:
            submitted_at = float(record.get("submitted_at") or 0.0)
        except (TypeError, ValueError):
            submitted_at = 0.0
        limit = self.output_limit_bytes
        stdout = BoundedOutput(limit)
        stderr = BoundedOutput(limit)
        stdout.restore(
            str(record.get("stdout") or ""),
            total_bytes=_int_or_none(record.get("stdout_bytes")),
            dropped_bytes=_int_or_none(record.get("stdout_dropped_bytes")),
        )
        stderr.restore(
            str(record.get("stderr") or ""),
            total_bytes=_int_or_none(record.get("stderr_bytes")),
            dropped_bytes=_int_or_none(record.get("stderr_dropped_bytes")),
        )
        max_runtime = _float_or_none(record.get("max_runtime"))
        kind = str(record.get("kind") or "task")
        label = str(record.get("label") or "")
        return _TrackedJob(
            id=value, kind=kind, label=label, state=state, submitted_at=submitted_at,
            stdout=stdout, stderr=stderr,
            spec=_JobSpec(
                kind=kind, label=label, runner=None, command=None,
                cwd=None, env=None, max_runtime=max_runtime,
            ),
            started_at=_float_or_none(record.get("started_at")),
            finished_at=_float_or_none(record.get("finished_at")),
            exit_code=_int_or_none(record.get("exit_code")),
            pid=_int_or_none(record.get("pid")),
            error=str(record.get("error") or "") or None,
            cancel_requested=bool(record.get("cancel_requested")),
            pid_start_time=_float_or_none(record.get("pid_start_time")),
            command_fingerprint=str(record.get("command_fingerprint") or ""),
            orphan_recovery=(
                dict(record["orphan_recovery"])
                if isinstance(record.get("orphan_recovery"), dict)
                else None
            ),
        )


def _coerce_result(value: Any) -> JobResult:
    if value is None:
        return JobResult()
    if isinstance(value, JobResult):
        return value
    if isinstance(value, bool):
        return JobResult(exit_code=0 if value else 1)
    if isinstance(value, int):
        return JobResult(exit_code=value)
    raise TypeError(f"job runner returned unsupported type: {type(value).__name__}")


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


__all__ = [
    "BoundedOutput",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_OUTPUT_LIMIT_BYTES",
    "JobContext",
    "JobEngine",
    "JobEngineError",
    "JobLedger",
    "JobNotFoundError",
    "JobOutput",
    "JobResult",
    "JobState",
    "JobView",
    "LEDGER_VERSION",
    "ProcessLauncher",
    "ProcessLike",
    "ProcessSpec",
    "RunCallable",
    "TERMINAL_STATES",
    "launch_subprocess",
]
