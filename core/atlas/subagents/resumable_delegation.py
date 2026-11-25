"""Durable resumable delegation records with a real file-backed store.

One JSON document (default ``DATA_ROOT/data/delegation/resumable.json``) holds
one record per subtask. Writes are atomic (temp file + ``os.replace``) and
serialized by a cross-process file lock (``msvcrt.locking`` on Windows,
``fcntl.flock`` elsewhere). A lock that cannot be acquired within the bounded
retry window fails closed with :class:`ResumableLockError`; a write is never
silently dropped. Reads fall back to ``<file>.bak`` when the main document is
corrupt and raise when neither copy parses.

Record fields::

    subtask_id, goal, context, backend, cwd, output_schema_digest,
    resume_mode, status, attempts, max_attempts, created_at, updated_at,
    next_attempt_at, last_error, checkpoint, result, pinned

State machine::

    running -> interrupted | resumable | completed | stopped | superseded | failed
    interrupted | resumable -> running (a resume) -> ... the same terminal set
    completed | stopped | superseded | failed are terminal

``classify`` is the pure status mapping (completed / interrupted / unknown /
timeout / rate_limit / auth / context_overflow and the safe default) that
decides ``(state, resume_mode, next_attempt_at)``. :class:`ResumableDelegator`
owns the lifecycle around an injected ``runner(request)``; the Atlas agent
package is not modified.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.subagents.output_schema import schema_digest

logger = logging.getLogger(__name__)

AUTO_AT = "AUTO_AT"
AUTO_ON_BOOT = "AUTO_ON_BOOT"
ON_FIX = "ON_FIX"
HANDOFF = "HANDOFF"
REPAIR_THEN_CONTINUE = "REPAIR_THEN_CONTINUE"

RESUME_MODES = (AUTO_AT, AUTO_ON_BOOT, ON_FIX, HANDOFF, REPAIR_THEN_CONTINUE)
AUTO_MODES = frozenset({AUTO_AT, AUTO_ON_BOOT})

STATUSES = (
    "running",
    "interrupted",
    "resumable",
    "completed",
    "stopped",
    "superseded",
    "failed",
)
RESUMEABLE_STATUSES = ("interrupted", "resumable")
TERMINAL_STATUSES = frozenset({"completed", "stopped", "superseded", "failed"})

_TRANSITIONS: dict[str, frozenset[str]] = {
    "running": frozenset(
        {"interrupted", "resumable", "completed", "stopped", "superseded", "failed"}
    ),
    "interrupted": frozenset(
        {"running", "resumable", "completed", "stopped", "superseded", "failed"}
    ),
    "resumable": frozenset(
        {"running", "interrupted", "completed", "stopped", "superseded", "failed"}
    ),
    "completed": frozenset(),
    "stopped": frozenset(),
    "superseded": frozenset(),
    "failed": frozenset(),
}

_SUBTASK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")

_TIMEOUT_REASONS = frozenset(
    {"timeout", "timed_out", "time_out", "deadline_exceeded", "iteration_budget"}
)
_RATE_REASONS = frozenset(
    {
        "rate_limit",
        "rate_limited",
        "upstream_rate_limit",
        "server_error",
        "overloaded",
        "session_busy",
        "429",
        "503",
    }
)
_AUTH_REASONS = frozenset(
    {
        "auth",
        "auth_failed",
        "authentication_failed",
        "unauthorized",
        "forbidden",
        "401",
        "403",
        "billing",
        "invalid_api_key",
        "permission_denied",
        "content_policy_blocked",
    }
)
_CONTEXT_REASONS = frozenset(
    {
        "context_overflow",
        "context_length_exceeded",
        "context_window_exceeded",
        "payload_too_large",
        "image_too_large",
    }
)


class ResumableStoreError(RuntimeError):
    """The durable store could not be read or written (fail-closed)."""


class ResumableLockError(ResumableStoreError):
    """The cross-process store lock was held past the bounded retry window."""


class DelegationRunError(RuntimeError):
    """A runner failure carrying the classification inputs explicitly."""

    def __init__(
        self,
        message: str,
        *,
        status: str = "failed",
        exit_reason: str | None = None,
        failure_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.exit_reason = exit_reason
        self.failure_reason = failure_reason


def default_store_path() -> Path:
    """``DATA_ROOT/data/delegation/resumable.json`` resolved lazily."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "data" / "delegation" / "resumable.json"


_transaction_locks: dict[str, threading.RLock] = {}
_transaction_locks_guard = threading.Lock()


def _thread_lock_for(path: Path) -> threading.RLock:
    """One re-entrant in-process lock per store path (file locks are per handle)."""
    key = os.path.abspath(str(path))
    with _transaction_locks_guard:
        lock = _transaction_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _transaction_locks[key] = lock
        return lock


class _FileLock:
    """Bounded cross-process exclusive lock on a dedicated ``.lock`` file."""

    def __init__(self, path: Path, timeout_s: float = 10.0) -> None:
        self._path = path
        self._timeout_s = max(0.0, float(timeout_s))
        self._handle: Any = None
        self._locked = False

    def __enter__(self) -> _FileLock:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self._path, "a+b")
        except OSError as exc:
            raise ResumableLockError(
                f"无法打开可续跑存储的锁文件：{self._path}（{exc}）"
            ) from exc
        deadline = time.monotonic() + self._timeout_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(self._handle.fileno()).st_size == 0:
                        self._handle.write(b"\0")
                        self._handle.flush()
                    self._handle.seek(0)
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - exercised on POSIX hosts
                    import fcntl

                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._locked = True
                return self
            except OSError as exc:
                if time.monotonic() >= deadline:
                    self._close()
                    raise ResumableLockError(
                        "无法获得可续跑存储的文件锁："
                        f"{self._path}（{self._timeout_s:g} 秒内均被占用）。"
                    ) from exc
                time.sleep(0.02)

    def __exit__(self, *_exc_info: Any) -> None:
        try:
            if self._locked and self._handle is not None:
                if os.name == "nt":
                    import msvcrt

                    self._handle.seek(0)
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover - exercised on POSIX hosts
                    import fcntl

                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._locked = False
            self._close()

    def _close(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:  # pragma: no cover - close rarely fails
                pass
            self._handle = None


class ResumableStore:
    """Atomic JSON records + cross-process lock. Every public write is durable."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        lock_timeout_s: float = 10.0,
        backup: bool = True,
    ) -> None:
        self.path = Path(path) if path is not None else default_store_path()
        self.backup_path = self.path.with_name(self.path.name + ".bak")
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.lock_timeout_s = max(0.0, float(lock_timeout_s))
        self._backup = bool(backup)
        self._thread_lock = _thread_lock_for(self.path)

    @contextmanager
    def locked(self) -> Iterator[ResumableStore]:
        """Hold the in-process and cross-process locks for one transaction."""
        with self._thread_lock:
            with _FileLock(self.lock_path, self.lock_timeout_s):
                yield self

    # -- public records API ----------------------------------------------------
    def load(self) -> dict[str, dict[str, Any]]:
        """Every record by ``subtask_id``; corrupt main falls back to ``.bak``."""
        with self.locked():
            return self._read_locked()

    def save(self, records: dict[str, dict[str, Any]]) -> None:
        """Replace the whole record set atomically (under the store lock)."""
        if not isinstance(records, dict):
            raise TypeError("records 必须是 {subtask_id: record} 形式的对象。")
        with self.locked():
            self._write_locked(self._document(records))

    def mutate(self, mutator: Callable[[dict[str, dict[str, Any]]], Any]) -> Any:
        """Read, apply *mutator*, and write atomically; the mutator return is passed through.

        The whole transaction runs under the file lock, so two processes (or two
        :class:`ResumableDelegator` instances) cannot lose each other's writes.
        A mutator exception aborts the write.
        """
        if not callable(mutator):
            raise TypeError("mutator 必须是可调用对象。")
        with self.locked():
            records = self._read_locked()
            outcome = mutator(records)
            self._write_locked(self._document(records))
            return outcome

    def get(self, subtask_id: str) -> dict[str, Any] | None:
        return self.load().get(str(subtask_id))

    def list_records(self) -> list[dict[str, Any]]:
        return list(self.load().values())

    def upsert(self, record: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(record, dict):
            raise TypeError("record 必须是对象。")
        subtask_id = str(record.get("subtask_id") or "").strip()
        if not _SUBTASK_ID.fullmatch(subtask_id):
            raise ValueError("记录必须包含合法的 subtask_id。")

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            records[subtask_id] = dict(record)
            return dict(record)

        return self.mutate(_do)

    def update(self, subtask_id: str, **fields: Any) -> dict[str, Any]:
        """Merge *fields* into one record under the lock (test/diagnostic helper)."""
        subtask_id = str(subtask_id)

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(subtask_id)
            if record is None:
                raise KeyError(f"未知子任务：{subtask_id}")
            record.update(fields)
            record["updated_at"] = time.time()
            return dict(record)

        return self.mutate(_do)

    def delete(self, subtask_id: str) -> bool:
        subtask_id = str(subtask_id)

        def _do(records: dict[str, dict[str, Any]]) -> bool:
            return records.pop(subtask_id, None) is not None

        return self.mutate(_do)

    # -- internals -------------------------------------------------------------
    def _document(self, records: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": time.time(),
            "records": {
                str(subtask_id): record
                for subtask_id, record in records.items()
                if isinstance(record, dict)
            },
        }

    def _read_locked(self) -> dict[str, dict[str, Any]]:
        main_corrupt = False
        for candidate in (self.path, self.backup_path):
            try:
                text = candidate.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ResumableStoreError(
                    f"读取可续跑记录失败：{candidate}（{exc}）"
                ) from exc
            try:
                document = json.loads(text)
            except ValueError:
                if candidate == self.path:
                    main_corrupt = True
                continue
            records = document.get("records") if isinstance(document, dict) else None
            if not isinstance(records, dict):
                if (
                    isinstance(document, dict)
                    and document
                    and all(isinstance(value, dict) for value in document.values())
                ):
                    records = document  # tolerate a hand-written bare mapping
                else:
                    if candidate == self.path:
                        main_corrupt = True
                    continue
            return {
                str(subtask_id): {
                    **record,
                    "subtask_id": str(record.get("subtask_id") or subtask_id),
                }
                for subtask_id, record in records.items()
                if isinstance(record, dict)
            }
        if main_corrupt:
            raise ResumableStoreError(
                f"可续跑记录 JSON 已损坏，且备份不可用：{self.path}"
            )
        return {}

    def _write_locked(self, document: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            document, ensure_ascii=False, indent=2, sort_keys=True, default=str
        )
        tmp = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if self._backup:
                self._backup_current_locked()
            os.replace(tmp, self.path)
        except OSError as exc:
            raise ResumableStoreError(
                f"写入可续跑记录失败：{self.path}（{exc}）"
            ) from exc
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:  # pragma: no cover - best-effort temp cleanup
                pass

    def _backup_current_locked(self) -> None:
        """Refresh ``.bak`` with the last *valid* main document (never a corrupt one)."""
        if not self.path.exists():
            return
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # keep the previous known-good backup
        bak_tmp = self.backup_path.with_name(
            f"{self.backup_path.name}.{os.getpid()}.tmp"
        )
        try:
            with open(bak_tmp, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(
                    current,
                    handle,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                    default=str,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(bak_tmp, self.backup_path)
        except OSError as exc:
            raise ResumableStoreError(
                f"写入可续跑备份失败：{self.backup_path}（{exc}）"
            ) from exc
        finally:
            try:
                if bak_tmp.exists():
                    bak_tmp.unlink()
            except OSError:  # pragma: no cover - best-effort temp cleanup
                pass


def classify(
    status: Any,
    exit_reason: Any = None,
    failure_reason: Any = None,
    *,
    now: float | None = None,
) -> tuple[str, str | None, float | None]:
    """``(state, resume_mode, next_attempt_at)`` for a stopped child.

    ``state`` is one of ``completed`` / ``interrupted`` / ``resumable`` /
    ``stopped`` / ``superseded``. The listed inputs are covered explicitly:
    completed -> completed; interrupted -> interrupted (AUTO_ON_BOOT); unknown
    -> resumable (AUTO_ON_BOOT); timeout -> resumable in 5 minutes;
    rate_limit -> resumable in 15 minutes; auth -> resumable but HANDOFF (a
    person must fix credentials); context_overflow -> resumable with
    REPAIR_THEN_CONTINUE. Anything else is resumable ON_FIX (manual only).
    """
    moment = time.time() if now is None else float(now)
    status_text = str(status or "unknown").strip().casefold()
    exit_text = str(exit_reason or "").strip().casefold()
    reason_text = str(failure_reason or "").strip().casefold().replace(" ", "_")

    if status_text == "completed" and exit_text in ("", "completed", "ok", "success"):
        return "completed", None, None
    if status_text in ("stopped", "cancelled", "canceled", "user_stopped"):
        return "stopped", None, None
    if status_text == "superseded":
        return "superseded", None, None
    if status_text == "interrupted" or exit_text == "interrupted":
        return "interrupted", AUTO_ON_BOOT, None
    if status_text == "unknown":
        return "resumable", AUTO_ON_BOOT, None

    reason = reason_text or exit_text
    if reason in _TIMEOUT_REASONS:
        return "resumable", AUTO_AT, moment + 300.0
    if reason in _RATE_REASONS:
        return "resumable", AUTO_AT, moment + 900.0
    if reason in _AUTH_REASONS:
        return "resumable", HANDOFF, None
    if reason in _CONTEXT_REASONS:
        return "resumable", REPAIR_THEN_CONTINUE, None
    return "resumable", ON_FIX, None


def _infer_failure_reason(exc: BaseException) -> str:
    declared = getattr(exc, "failure_reason", None)
    if declared:
        return str(declared)
    exit_reason = getattr(exc, "exit_reason", None)
    if exit_reason and str(exit_reason).strip().casefold() not in (
        "completed",
        "ok",
        "success",
    ):
        return str(exit_reason)
    if isinstance(exc, (KeyboardInterrupt, InterruptedError)):
        return "interrupted"
    text = f"{type(exc).__name__}: {exc}".casefold()
    for needle, reason in (
        ("timed out", "timeout"),
        ("timeout", "timeout"),
        ("rate limit", "rate_limit"),
        ("429", "rate_limit"),
        ("authentication", "auth"),
        ("unauthorized", "auth"),
        ("401", "auth"),
        ("403", "auth"),
        ("forbidden", "auth"),
        ("context length", "context_overflow"),
        ("context_overflow", "context_overflow"),
        ("context window", "context_overflow"),
        ("payload too large", "payload_too_large"),
    ):
        if needle in text:
            return reason
    return "unknown"


def _status_for_exception(exc: BaseException) -> str:
    if isinstance(exc, (KeyboardInterrupt, InterruptedError)):
        return "interrupted"
    declared = getattr(exc, "status", None)
    if isinstance(declared, str) and declared.strip().casefold() in STATUSES:
        return declared.strip().casefold()
    return "failed"


def _transition(record: dict[str, Any], status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"未知的可续跑状态：{status}。")
    current = str(record.get("status") or "running")
    if current == status:
        return
    if status not in _TRANSITIONS.get(current, frozenset()):
        raise ValueError(
            "非法的可续跑状态迁移："
            f"{current} -> {status}（子任务 {record.get('subtask_id')}）。"
        )
    record["status"] = status


def _format_ts(value: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "?"


def promise(record: dict[str, Any], now: float | None = None) -> str | None:
    """Chinese sentence for a record an automatic resume will pick up, else ``None``.

    Automatic resume is promised only for a live resumable record in an
    ``AUTO_*`` mode that still has attempts left and is pinned.
    """
    if not isinstance(record, dict):
        return None
    if record.get("status") not in RESUMEABLE_STATUSES:
        return None
    if record.get("resume_mode") not in AUTO_MODES:
        return None
    if record.get("pinned") is False:
        return None
    attempts = int(record.get("attempts") or 0)
    max_attempts = int(record.get("max_attempts") or 3)
    if attempts >= max_attempts:
        return None
    if record.get("resume_mode") == AUTO_AT:
        next_at = record.get("next_attempt_at")
        if isinstance(next_at, bool) or not isinstance(next_at, (int, float)):
            return None
        return (
            f"将在 {_format_ts(next_at)} 自动续跑（第 {attempts + 1}/{max_attempts} 次尝试）；"
            "也可立即手动调用 resume()。"
        )
    return (
        f"将在进程重启后自动续跑（第 {attempts + 1}/{max_attempts} 次尝试）；"
        "也可立即手动调用 resume()。"
    )


def record_next_attempt(record: dict[str, Any], now: float | None = None) -> str:
    """Chinese description of the record's next scheduled attempt."""
    moment = time.time() if now is None else float(now)
    if not isinstance(record, dict):
        return "当前没有安排续跑。"
    mode = record.get("resume_mode")
    next_at = record.get("next_attempt_at")
    if (
        mode == AUTO_AT
        and isinstance(next_at, (int, float))
        and not isinstance(next_at, bool)
    ):
        seconds = max(0.0, float(next_at) - moment)
        minutes = int(math.ceil(seconds / 60.0))
        suffix = f"（约 {minutes} 分钟后）" if minutes > 0 else "（已到期）"
        return f"下次尝试：{_format_ts(next_at)}{suffix}。"
    if mode == AUTO_ON_BOOT:
        return "下次尝试：进程重启后。"
    if mode in (ON_FIX, HANDOFF, REPAIR_THEN_CONTINUE):
        return f"不会自动续跑（模式 {mode}）；需人工处理后手动调用 resume()。"
    return "当前没有安排续跑。"


@dataclass(frozen=True)
class DelegationOutcome:
    """The terminal (or resume-pending) view of one subtask run."""

    status: str
    result: Any = None
    attempts: int = 0
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "result": self.result,
            "attempts": self.attempts,
            "error": self.error,
        }


class ResumableDelegator:
    """Record, run and resume one subtask through an injected ``runner(request)``.

    ``runner`` receives a plain dict::

        {"subtask_id", "goal", "context", "backend", "cwd", "output_schema",
         "output_schema_digest", "checkpoint", "attempt", "resume"}

    It returns a JSON-serializable result (stored under ``result``) or raises.
    The initial run is attempt 1; every resume spends one attempt before the
    runner is called, so a resume that kills the process still counts.
    """

    def __init__(
        self,
        store: ResumableStore,
        runner: Callable[[dict[str, Any]], Any],
        max_attempts: int = 3,
        ttl_hours: float = 48.0,
    ) -> None:
        if not isinstance(store, ResumableStore):
            raise TypeError("store 必须是 ResumableStore。")
        if not callable(runner):
            raise TypeError("runner 必须是可调用对象。")
        if isinstance(max_attempts, bool) or int(max_attempts) < 1:
            raise ValueError("max_attempts 必须是大于 0 的整数。")
        if float(ttl_hours) < 0:
            raise ValueError("ttl_hours 不能为负数。")
        self.store = store
        self.runner = runner
        self.max_attempts = int(max_attempts)
        self.ttl_hours = float(ttl_hours)

    # -- lifecycle -------------------------------------------------------------
    def start(
        self,
        goal: str,
        context: str = "",
        backend: str = "atlas",
        cwd: str | None = None,
        output_schema: Any = None,
        *,
        subtask_id: str | None = None,
        checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a running record and call the runner once."""
        goal_text = str(goal or "").strip()
        if not goal_text:
            raise ValueError("子任务目标（goal）不能为空。")
        schema_obj, error = _coerce_schema(output_schema)
        if error:
            raise ValueError(error)
        sid = str(subtask_id or f"sub_{uuid.uuid4().hex[:12]}")
        if not _SUBTASK_ID.fullmatch(sid):
            raise ValueError(
                "subtask_id 只能包含字母、数字、下划线和连字符，最长 128 个字符。"
            )
        now = time.time()
        record: dict[str, Any] = {
            "subtask_id": sid,
            "goal": goal_text,
            "context": str(context or ""),
            "backend": str(backend or "atlas"),
            "cwd": str(cwd) if cwd is not None else None,
            "output_schema_digest": schema_digest(schema_obj),
            "resume_mode": None,
            "status": "running",
            "attempts": 1,
            "max_attempts": self.max_attempts,
            "created_at": now,
            "updated_at": now,
            "next_attempt_at": None,
            "last_error": None,
            "checkpoint": dict(checkpoint or {}),
            "result": None,
            "pinned": False,
        }

        def _insert(records: dict[str, dict[str, Any]]) -> None:
            if sid in records:
                raise ValueError(f"子任务编号已存在：{sid}。")
            records[sid] = dict(record)

        self.store.mutate(_insert)
        request = self._build_request(
            record, attempt=1, resume=False, output_schema=schema_obj
        )
        return self._execute(sid, request, runner=self.runner)

    def checkpoint(self, subtask_id: str, **fields: Any) -> dict[str, Any]:
        """Persist progress (or route fields) on a live record before a resume."""
        sid = str(subtask_id)
        protected = {
            "subtask_id",
            "status",
            "attempts",
            "max_attempts",
            "created_at",
            "updated_at",
            "pinned",
            "resume_mode",
            "next_attempt_at",
        }
        blocked = protected.intersection(fields)
        if blocked:
            raise ValueError(
                "checkpoint 不允许修改受保护字段：" + "、".join(sorted(blocked)) + "。"
            )
        if not fields:
            return self._require(sid)

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            if record.get("status") in TERMINAL_STATUSES:
                raise ValueError(
                    f"终态子任务不能更新检查点：{record.get('status')}。"
                )
            for key, value in fields.items():
                if key == "checkpoint" and isinstance(value, dict):
                    merged = dict(record.get("checkpoint") or {})
                    merged.update(value)
                    record["checkpoint"] = merged
                else:
                    record[key] = value
            record["updated_at"] = time.time()
            return dict(record)

        return self.store.mutate(_do)

    def resume(
        self,
        subtask_id: str,
        runner: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        """Rebuild the request from the record/checkpoint and run it again.

        Refuses (returns the record with ``resumed=False`` and a Chinese
        ``error``) when the record is not resumable, its attempts are exhausted
        or its TTL passed; exhausted/expired records transition to ``failed``.
        """
        sid = str(subtask_id)
        runner = runner or self.runner
        moment = time.time()

        def _claim(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            status = str(record.get("status") or "")
            if status not in RESUMEABLE_STATUSES:
                return {
                    "resumed": False,
                    "record": dict(record),
                    "error": f"当前状态不可续跑：{status}。",
                }
            attempts = int(record.get("attempts") or 0)
            max_attempts = int(record.get("max_attempts") or self.max_attempts)
            if attempts >= max_attempts:
                _transition(record, "failed")
                record.update(
                    {
                        "resume_mode": None,
                        "next_attempt_at": None,
                        "pinned": False,
                        "last_error": f"已达最大尝试次数（{max_attempts} 次），无法续跑。",
                        "updated_at": moment,
                    }
                )
                return {
                    "resumed": False,
                    "record": dict(record),
                    "error": record["last_error"],
                }
            expires_at = float(record.get("created_at") or moment) + self.ttl_hours * 3600.0
            if moment >= expires_at:
                _transition(record, "failed")
                record.update(
                    {
                        "resume_mode": None,
                        "next_attempt_at": None,
                        "pinned": False,
                        "last_error": (
                            f"已超过可续跑有效期（{self.ttl_hours:g} 小时），无法续跑。"
                        ),
                        "updated_at": moment,
                    }
                )
                return {
                    "resumed": False,
                    "record": dict(record),
                    "error": record["last_error"],
                }
            _transition(record, "running")
            record.update(
                {
                    "attempts": attempts + 1,
                    "last_error": None,
                    "resume_mode": None,
                    "next_attempt_at": None,
                    "pinned": True,
                    "updated_at": moment,
                }
            )
            return {"resumed": True, "record": dict(record)}

        claimed = self.store.mutate(_claim)
        record = claimed["record"]
        if not claimed.get("resumed"):
            return {**record, "resumed": False, "error": claimed.get("error")}
        request = self._build_request(
            record, attempt=int(record.get("attempts") or 2), resume=True
        )
        return self._execute(sid, request, runner=runner)

    def auto_resume(self, now: float | None = None) -> dict[str, Any]:
        """Resume every due ``AUTO_AT``/``AUTO_ON_BOOT`` record.

        Returns ``{"attempted", "resumed", "failed", "skipped", "results"}``;
        only records that are resumable, pinned, under their attempt cap and
        due by their mode are attempted.
        """
        moment = time.time() if now is None else float(now)
        attempted: list[str] = []
        skipped: list[dict[str, Any]] = []
        results: dict[str, dict[str, Any]] = {}
        for record in self.store.list_records():
            sid = str(record.get("subtask_id") or "")
            if not sid or record.get("status") not in RESUMEABLE_STATUSES:
                continue
            mode = record.get("resume_mode")
            if mode not in AUTO_MODES:
                continue
            if record.get("pinned") is False:
                skipped.append({"subtask_id": sid, "reason": "记录未固定（pinned=false）。"})
                continue
            max_attempts = int(record.get("max_attempts") or self.max_attempts)
            if int(record.get("attempts") or 0) >= max_attempts:
                skipped.append(
                    {"subtask_id": sid, "reason": "已达最大尝试次数，需人工续跑。"}
                )
                continue
            if mode == AUTO_AT:
                next_at = record.get("next_attempt_at")
                if (
                    isinstance(next_at, bool)
                    or not isinstance(next_at, (int, float))
                    or float(next_at) > moment
                ):
                    skipped.append(
                        {"subtask_id": sid, "reason": "尚未到下次尝试时间。"}
                    )
                    continue
            attempted.append(sid)
            try:
                results[sid] = self.resume(sid)
            except Exception as exc:  # one record's failure must not stop the sweep
                logger.warning("自动续跑 %s 失败", sid, exc_info=True)
                results[sid] = {
                    "subtask_id": sid,
                    "status": "failed",
                    "resumed": False,
                    "error": str(exc),
                }
        resumed = [
            sid for sid, result in results.items() if result.get("status") == "completed"
        ]
        failed = [
            sid
            for sid, result in results.items()
            if result.get("status") == "failed" and not result.get("resumed")
        ]
        pending = [
            sid
            for sid, result in results.items()
            if result.get("status") in RESUMEABLE_STATUSES
        ]
        return {
            "attempted": attempted,
            "resumed": resumed,
            "failed": failed,
            "pending": pending,
            "skipped": skipped,
            "results": results,
        }

    def stop(self, subtask_id: str, reason: str = "") -> dict[str, Any]:
        """Mark a record ``stopped`` and unpin it; a terminal record is left as-is."""
        sid = str(subtask_id)

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            if record.get("status") in TERMINAL_STATUSES:
                return dict(record)
            _transition(record, "stopped")
            record.update(
                {
                    "pinned": False,
                    "resume_mode": None,
                    "next_attempt_at": None,
                    "stop_reason": str(reason or ""),
                    "updated_at": time.time(),
                }
            )
            return dict(record)

        return self.store.mutate(_do)

    def supersede(self, subtask_id: str, reason: str = "") -> dict[str, Any]:
        """Mark a record ``superseded`` and unpin it (the parent moved on)."""
        sid = str(subtask_id)

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            if record.get("status") in TERMINAL_STATUSES:
                return dict(record)
            _transition(record, "superseded")
            record.update(
                {
                    "pinned": False,
                    "resume_mode": None,
                    "next_attempt_at": None,
                    "supersede_reason": str(reason or ""),
                    "updated_at": time.time(),
                }
            )
            return dict(record)

        return self.store.mutate(_do)

    def outcome(self, subtask_id: str) -> DelegationOutcome:
        """The record as a :class:`DelegationOutcome`."""
        record = self._require(str(subtask_id))
        return DelegationOutcome(
            status=str(record.get("status") or "unknown"),
            result=record.get("result"),
            attempts=int(record.get("attempts") or 0),
            error=record.get("last_error"),
        )

    # -- execution -------------------------------------------------------------
    def _build_request(
        self,
        record: dict[str, Any],
        *,
        attempt: int,
        resume: bool,
        output_schema: Any = None,
    ) -> dict[str, Any]:
        return {
            "subtask_id": record.get("subtask_id"),
            "goal": record.get("goal"),
            "context": record.get("context") or "",
            "backend": record.get("backend") or "atlas",
            "cwd": record.get("cwd"),
            "output_schema": output_schema,
            "output_schema_digest": record.get("output_schema_digest") or "",
            "checkpoint": dict(record.get("checkpoint") or {}),
            "attempt": int(attempt),
            "resume": bool(resume),
        }

    def _execute(
        self,
        sid: str,
        request: dict[str, Any],
        *,
        runner: Callable[[dict[str, Any]], Any],
    ) -> dict[str, Any]:
        try:
            raw = runner(request)
        except KeyboardInterrupt as exc:  # persist the interrupt before unwinding
            self._record_failure(sid, exc)
            raise
        except Exception as exc:  # noqa: BLE001 - one run's failure is recorded, not raised
            return self._record_failure(sid, exc)
        if isinstance(raw, DelegationOutcome):
            if raw.status == "completed":
                return self._record_success(sid, raw.result)
            return self._record_failure(
                sid,
                DelegationRunError(
                    raw.error or "子任务未完成。",
                    status=raw.status if raw.status in STATUSES else "failed",
                    failure_reason=None if raw.status == "completed" else raw.status,
                ),
            )
        return self._record_success(sid, raw)

    def _record_success(self, sid: str, result: Any) -> dict[str, Any]:
        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            if record.get("status") in TERMINAL_STATUSES:
                return dict(record)  # a stop/supersede decision wins over a late result
            _transition(record, "completed")
            record.update(
                {
                    "result": result,
                    "last_error": None,
                    "resume_mode": None,
                    "next_attempt_at": None,
                    "pinned": False,
                    "updated_at": time.time(),
                }
            )
            return dict(record)

        return self.store.mutate(_do)

    def _record_failure(self, sid: str, exc: BaseException) -> dict[str, Any]:
        status = _status_for_exception(exc)
        exit_reason = getattr(exc, "exit_reason", None)
        failure_reason = _infer_failure_reason(exc)
        state, mode, next_at = classify(
            status, exit_reason=exit_reason, failure_reason=failure_reason
        )
        error_text = f"{type(exc).__name__}: {exc}"[:2000]

        def _do(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
            record = records.get(sid)
            if record is None:
                raise KeyError(f"未知子任务：{sid}")
            if record.get("status") in TERMINAL_STATUSES:
                return dict(record)
            attempts = int(record.get("attempts") or 1)
            max_attempts = int(record.get("max_attempts") or self.max_attempts)
            final_state, final_mode, final_next = state, mode, next_at
            error = error_text
            if attempts >= max_attempts and state not in ("completed", "stopped"):
                final_state, final_mode, final_next = "failed", None, None
                error = f"{error_text}（已达最大尝试次数 {max_attempts}）"
            _transition(record, final_state)
            record.update(
                {
                    "resume_mode": final_mode,
                    "next_attempt_at": final_next,
                    "last_error": error,
                    "pinned": final_state in RESUMEABLE_STATUSES,
                    "updated_at": time.time(),
                }
            )
            return dict(record)

        return self.store.mutate(_do)

    def _require(self, sid: str) -> dict[str, Any]:
        record = self.store.get(sid)
        if record is None:
            raise KeyError(f"未知子任务：{sid}")
        return record


def _coerce_schema(schema: Any) -> tuple[Any, str | None]:
    """Validate through the one coercion owner, imported lazily for a clean module edge."""
    from atlas.agent.delegation_output_schema import coerce_output_schema

    return coerce_output_schema(schema)


__all__ = [
    "AUTO_AT",
    "AUTO_MODES",
    "AUTO_ON_BOOT",
    "HANDOFF",
    "ON_FIX",
    "REPAIR_THEN_CONTINUE",
    "RESUMEABLE_STATUSES",
    "RESUME_MODES",
    "STATUSES",
    "TERMINAL_STATUSES",
    "DelegationOutcome",
    "DelegationRunError",
    "ResumableDelegator",
    "ResumableLockError",
    "ResumableStore",
    "ResumableStoreError",
    "classify",
    "default_store_path",
    "promise",
    "record_next_attempt",
]
