"""Background process registry: spawn, observe, checkpoint and reap.

One registry owns a set of child processes under a root directory::

    <root>/logs/<record_id>/stdout.log
    <root>/logs/<record_id>/stderr.log
    <root>/checkpoints/<record_id>.json
    <root>/identity-ledger.json

Spawned children get their own session (POSIX) or Job Object (Windows), their
identity is recorded in the ``(pid, create_time)`` ledger, and stdout/stderr are
streamed to bounded files so their bytes survive the registry process.  The
records expose an offset-addressable read, prompt detection for interactive
children, and tree termination.
"""

from __future__ import annotations

import codecs
import hashlib
import logging
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from atlas.execution.process_registry import termination
from atlas.execution.process_registry.checkpoint import (
    checkpoint as checkpoint_record,
)
from atlas.execution.process_registry.checkpoint import (
    handoff as handoff_record,
)
from atlas.execution.process_registry.checkpoint import (
    restore_from_checkpoint as restore_record,
)
from atlas.execution.process_registry.env_scope import (
    environment_scope,
    merge_environment,
)
from atlas.execution.process_registry.identity_ledger import (
    SPAWN_TAG_ENV,
    IdentityLedger,
    IdentityMatch,
)
from atlas.execution.process_registry.lifecycle import (
    TERMINAL_STATES,
    LifecycleError,
    ProcessRecord,
    ProcessState,
)
from atlas.execution.process_registry.output_log import (
    DEFAULT_MAX_LOG_BYTES,
    OutputChunk,
    OutputLog,
)

__all__ = ["ProcessRegistry"]

logger = logging.getLogger(__name__)

_READ_CHUNK = 65536
_STREAMS = ("stdout", "stderr")


def _tag_token(value: str) -> str:
    text = str(value or "").replace(":", "-").replace("\n", "-").strip()
    return text[:40] or "-"


def _install_id(root: Path) -> str:
    try:
        canonical = os.path.normcase(os.path.abspath(str(root)))
    except OSError:
        canonical = str(root)
    return hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()[:12]


class ProcessRegistry:
    """Registry of background processes rooted at one directory."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        home: str | None = None,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        ledger: IdentityLedger | None = None,
        inherit_env: bool = True,
    ) -> None:
        self.root = Path(root).expanduser()
        self.home = str(home) if home is not None else str(self.root)
        self.max_log_bytes = int(max_log_bytes)
        self.inherit_env = bool(inherit_env)
        self.logs_dir = self.root / "logs"
        self.checkpoints_dir = self.root / "checkpoints"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = (
            ledger if ledger is not None else IdentityLedger(self.root / "identity-ledger.json")
        )
        self._install_id = _install_id(self.root)
        self._records: dict[str, ProcessRecord] = {}
        # Completion delivery is at-most-once per branch generation. Failed
        # delivery can release a claim for retry; rearming advances the fence.
        self._notification_generations: dict[str, int] = {}
        self._notification_claims: dict[str, set[str]] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._supervisor = None

    # --- introspection -------------------------------------------------

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def records(self) -> list[ProcessRecord]:
        with self._lock:
            return list(self._records.values())

    def get(self, target: str | int | ProcessRecord) -> ProcessRecord:
        """Resolve a record by object, record id or pid."""
        if isinstance(target, ProcessRecord):
            return target
        if isinstance(target, int):
            with self._lock:
                for record in self._records.values():
                    if record.pid == target:
                        return record
            raise KeyError(f"no process record for pid {target}")
        key = str(target)
        with self._lock:
            record = self._records.get(key)
            if record is not None:
                return record
            for candidate in self._records.values():
                if candidate.pid is not None and str(candidate.pid) == key:
                    return candidate
        raise KeyError(f"no process record {key!r}")

    def lookup_identity(self, pid: int) -> IdentityMatch:
        return self.ledger.lookup(pid)

    def refuse_writers(self, home: str | None = None) -> bool:
        """Whether a live registered backend still holds ``home`` (default: this root)."""
        return self.ledger.refuse_writers(self.home if home is None else home)

    def set_notification_generation(self, record_id: str, generation: int) -> bool:
        """Fence notification claims to a record's active branch generation.

        A newer generation clears claims from the old branch. Older or equal
        generations cannot rewind state and contaminate current completions.
        """
        key = str(record_id)
        value = int(generation)
        if value < 0:
            raise ValueError("generation must be non-negative")
        with self._lock:
            current = self._notification_generations.get(key, -1)
            if value <= current:
                return False
            self._notification_generations[key] = value
            self._notification_claims[key] = set()
            return True

    def claim_notification(self, record_id: str, notification_id: str,
                           generation: int) -> bool:
        """Atomically claim one notification, rejecting duplicates/stale branches."""
        key, event_id, value = str(record_id), str(notification_id), int(generation)
        if not event_id:
            raise ValueError("notification_id is required")
        with self._lock:
            if self._notification_generations.get(key) != value:
                return False
            claims = self._notification_claims.setdefault(key, set())
            if event_id in claims:
                return False
            claims.add(event_id)
            return True

    def release_notification(self, record_id: str, notification_id: str,
                             generation: int) -> bool:
        """Release a failed delivery claim, only within its original generation."""
        key, event_id, value = str(record_id), str(notification_id), int(generation)
        with self._lock:
            if self._notification_generations.get(key) != value:
                return False
            claims = self._notification_claims.get(key)
            if claims is None or event_id not in claims:
                return False
            claims.remove(event_id)
            return True

    # --- spawn ---------------------------------------------------------

    def _spawn_tag(self, owner: str, label: str) -> str:
        create = termination.live_create_time(os.getpid())
        create_text = f"{create:.3f}" if create is not None else "-"
        return ":".join(
            (
                "v1",
                self._install_id,
                _tag_token(owner),
                _tag_token(label),
                str(os.getpid()),
                create_text,
            )
        )

    def spawn(
        self,
        argv,
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: dict[str, str] | None = None,
        owner: str = "",
        label: str = "",
        session: str = "",
        agent: str = "",
        stdin: bool = True,
        home: str | None = None,
    ) -> ProcessRecord:
        """Start ``argv`` and return its record (state ``running`` or ``failed``)."""
        if isinstance(argv, (str, bytes)):
            raise TypeError("argv must be a sequence of arguments, not a command string")
        arguments = [os.fspath(item) for item in argv]
        if not arguments:
            raise ValueError("argv must contain at least one argument")
        with self._lock:
            if self._closed:
                raise LifecycleError("registry is closed")
        record_id = f"proc_{secrets.token_hex(6)}"
        working_dir = str(Path(cwd).expanduser()) if cwd is not None else os.getcwd()
        log_dir = self.logs_dir / record_id
        log_dir.mkdir(parents=True, exist_ok=True)
        stdout_log = OutputLog(
            log_dir / "stdout.log", stream="stdout", max_bytes=self.max_log_bytes,
        )
        stderr_log = OutputLog(
            log_dir / "stderr.log", stream="stderr", max_bytes=self.max_log_bytes,
        )
        tag = self._spawn_tag(owner, label)
        merged_env = merge_environment(os.environ if self.inherit_env else None, env)
        merged_env[SPAWN_TAG_ENV] = tag
        record = ProcessRecord(
            record_id=record_id,
            argv=arguments,
            cwd=working_dir,
            label=str(label or ""),
            owner=str(owner or ""),
            session=str(session or ""),
            agent=str(agent or ""),
            root=self.root,
            env_scope=environment_scope(merged_env),
            spawn_tag=tag,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            started_at=time.time(),
        )
        popen_kwargs: dict[str, Any] = {
            "cwd": working_dir,
            "env": merged_env,
            "stdin": subprocess.PIPE if stdin else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(arguments, **popen_kwargs)
        except OSError as exc:
            record.error = str(exc)
            record.transition(ProcessState.FAILED, "spawn_failed")
            with self._lock:
                self._records[record_id] = record
            logger.warning("spawn failed for %s: %s", arguments[0], exc)
            return record
        record.popen = process
        record.pid = int(process.pid)
        record.create_time = termination.live_create_time(record.pid)
        if os.name == "nt":
            try:
                job = termination.JobObject()
                if job.assign(record.pid):
                    record.job = job
                else:
                    job.close()
                    logger.debug("could not assign pid %s to its job object", record.pid)
            except OSError:
                logger.debug("job object unavailable; using tree kill fallback", exc_info=True)
        else:
            supervisor = self._ensure_supervisor()
            if supervisor is not None:
                supervisor.own([record.pid])
        try:
            self.ledger.record_spawn(
                record.pid,
                record.create_time,
                tag,
                home=self.home,
                argv=" ".join(arguments[:10]),
                purpose=str(label or ""),
            )
        except OSError:
            logger.warning(
                "could not record pid %s in the identity ledger", record.pid, exc_info=True,
            )
        record.mark_started("spawned")
        for stream_name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
            thread = threading.Thread(
                target=self._read_stream,
                args=(record, stream_name, pipe),
                name=f"{record_id}-{stream_name}",
                daemon=True,
            )
            record.reader_threads.append(thread)
            thread.start()
        with self._lock:
            self._records[record_id] = record
        return record

    def _ensure_supervisor(self):
        if os.name != "posix":
            return None
        if self._supervisor is None:
            try:
                self._supervisor = termination.OwnedGroupSupervisor()
            except OSError:
                logger.debug("owner-death supervisor unavailable", exc_info=True)
        return self._supervisor

    def _read_stream(self, record: ProcessRecord, stream_name: str, pipe) -> None:
        log = record.stdout_log if stream_name == "stdout" else record.stderr_log
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while True:
                if hasattr(pipe, "read1"):
                    chunk = pipe.read1(_READ_CHUNK)
                else:
                    chunk = pipe.read(_READ_CHUNK)
                if not chunk:
                    break
                log.append(chunk)
                text = decoder.decode(chunk)
                if text:
                    record.mark_output(stream_name, text)
            tail = decoder.decode(b"", final=True)
            if tail:
                record.mark_output(stream_name, tail)
        except (OSError, ValueError):
            logger.debug(
                "output reader for %s/%s stopped", record.record_id, stream_name, exc_info=True,
            )
        finally:
            try:
                pipe.close()
            except Exception:  # noqa: BLE001 - the pipe may already be torn down
                logger.debug("closing output pipe for %s failed", record.record_id, exc_info=True)
            if record.stream_finished():
                self._finalize(record)

    def _finalize(self, record: ProcessRecord) -> None:
        """Both streams hit EOF: collect the exit code (bounded) and publish it."""
        process = record.popen
        if process is None:
            return
        stdin = process.stdin
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
        try:
            code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            code = process.poll()
            if code is None:
                record.mark_lost("exit_unobserved")
                return
        record.finish(int(code), reason="stream_eof")

    # --- observation ---------------------------------------------------

    def refresh(self, target: str | int | ProcessRecord) -> ProcessState:
        return self.get(target).refresh()

    def refresh_all(self) -> list[ProcessState]:
        return [record.refresh() for record in self.records()]

    def read_output(
        self,
        target: str | int | ProcessRecord,
        offset: int = 0,
        limit: int = 4096,
        *,
        stream: str = "stdout",
    ) -> OutputChunk:
        """Read bytes at absolute ``offset`` from one output stream."""
        if stream not in _STREAMS:
            raise ValueError(f"stream must be one of {_STREAMS}")
        record = self.get(target)
        log = record.stdout_log if stream == "stdout" else record.stderr_log
        return log.read(offset, limit)

    def write_stdin(self, target: str | int | ProcessRecord, data: str | bytes) -> int:
        return self.get(target).write_stdin(data)

    # --- checkpoint / handoff -----------------------------------------

    def checkpoint(self, target: str | int | ProcessRecord, *, directory=None) -> dict[str, Any]:
        record = self.get(target)
        return checkpoint_record(record, directory=directory or self.checkpoints_dir)

    def restore_from_checkpoint(self, path: str | os.PathLike[str]) -> ProcessRecord:
        return restore_record(path, registry=self)

    def handoff(
        self, target: str | int | ProcessRecord, new_registry: ProcessRegistry,
    ) -> ProcessRecord:
        return handoff_record(self.get(target), new_registry)

    def adopt_record(self, record: ProcessRecord) -> ProcessRecord:
        """Register an externally restored record (handoff/restore)."""
        with self._lock:
            self._records[record.record_id] = record
        return record

    # --- termination ---------------------------------------------------

    @staticmethod
    def _descendant_pids(record: ProcessRecord) -> list[int]:
        if not record.pid:
            return []
        try:
            import psutil

            process = psutil.Process(record.pid)
            return [child.pid for child in process.children(recursive=True)]
        except Exception:  # noqa: BLE001 - best-effort descendant snapshot
            return []

    def terminate_tree(
        self, target: str | int | ProcessRecord, *, grace: float = 2.0,
    ) -> ProcessState:
        """Kill one record's whole tree after verifying the incarnation."""
        record = self.get(target)
        descendants = self._descendant_pids(record)
        record.note_termination_requested("terminate_tree")
        if record.pid:
            if record.detached or record.popen is None:
                termination.kill_tree(
                    record.pid, record.create_time, ledger=self.ledger, grace=grace,
                )
            elif record.job is not None:
                killed = False
                try:
                    killed = bool(record.job.terminate())
                finally:
                    record.job.close()
                    record.job = None
                if not killed:
                    termination.kill_tree(
                        record.pid, record.create_time, ledger=self.ledger, grace=grace,
                    )
            else:
                if self._supervisor is not None:
                    self._supervisor.release([record.pid])
                termination.kill_tree(
                    record.pid, record.create_time, ledger=self.ledger, grace=grace,
                )
        record.mark_killed("terminate_tree")
        record.survivors = self._await_no_survivors(record, descendants, timeout=5.0)
        for thread in list(record.reader_threads):
            thread.join(timeout=1.0)
        return record.state

    @staticmethod
    def _await_no_survivors(
        record: ProcessRecord, descendants: list[int], *, timeout: float,
    ) -> list[int]:
        def alive() -> list[int]:
            surviving: list[int] = []
            if record.pid and termination.identity_alive(record.pid, record.create_time):
                surviving.append(record.pid)
            for pid in descendants:
                if termination.live_create_time(pid) is not None:
                    surviving.append(pid)
            return surviving

        termination.wait_until(lambda: not alive(), timeout)
        return alive()

    # --- shutdown ------------------------------------------------------

    def close(self) -> None:
        """Terminate what is running, then release every job/supervisor handle."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            records = list(self._records.values())
        for record in records:
            try:
                if record.state not in TERMINAL_STATES:
                    self.terminate_tree(record)
                elif record.job is not None:
                    record.job.close()
                    record.job = None
            except Exception:
                logger.warning(
                    "could not settle process %s at shutdown",
                    record.record_id,
                    exc_info=True,
                )
        if self._supervisor is not None:
            self._supervisor.close()
            self._supervisor = None

    def __enter__(self) -> ProcessRegistry:
        return self

    def __exit__(self, *_exc_info) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"ProcessRegistry(root={str(self.root)!r}, records={len(self._records)})"
