"""Managed child CLI processes that speak NDJSON on stdout.

Every external provider (Claude Code, Codex, ACP) is *the same* lifecycle with a
different frame dialect and command line. This module owns that lifecycle so a
provider only supplies:

* ``argv`` — an explicit, already-tokenized command line. It is passed to
  :func:`asyncio.create_subprocess_exec`, never to a shell, so a goal containing
  quotes or ``&&`` cannot become shell syntax.
* a wire profile name understood by :mod:`atlas.subagents.events`.

Lifecycle guarantees, each covered by a real-subprocess test:

* stdout is drained line by line while the child runs, so a chatty child cannot
  block on a full pipe;
* ``cancel`` escalates terminate → bounded wait → kill, then waits for the exit
  to settle, so no orphan survives it;
* ``dispose`` is idempotent, ends the reader tasks, closes stdin and the
  transport, and releases the child's worktree binding;
* ``wait`` always returns a :class:`~atlas.subagents.protocol.SubagentResult` — a
  child-level failure is a value, not an exception.

POSIX-only signalling is deliberately avoided: ``terminate()`` is SIGTERM there
and TerminateProcess on Windows, and the final ``kill()`` is the portable
fallback. Nothing here sends a signal to a process group.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import structlog

from atlas.subagents.errors import SubagentLifecycleError
from atlas.subagents.events import (
    EVENT_ASSISTANT_TEXT,
    EVENT_ERROR,
    EVENT_PROGRESS,
    EVENT_RESULT,
    MAX_EVENT_TEXT,
    SubagentEvent,
    clip_text,
    normalize_wire_event,
    parse_ndjson_line,
)
from atlas.subagents.protocol import SubagentResult
from atlas.subagents.worktree import WorktreeBinding

log = structlog.get_logger()

__all__ = ["ExternalCliProcess", "spawn_cli"]

#: Default escalation grace between terminate and kill.
DEFAULT_GRACE_S = 2.0
#: Hard ceiling on one stdout line accepted from a child.
MAX_LINE_BYTES = 1_000_000
#: Hard ceiling on the kill path so dispose can never hang a shutdown.
KILL_SETTLE_S = 5.0
#: stderr lines retained for the failure diagnostic.
MAX_STDERR_LINES = 200


class ExternalCliProcess:
    """One child CLI process, exposing the shared :class:`SubagentHandle` shape."""

    def __init__(
        self,
        *,
        provider_id: str,
        wire_profile: str,
        argv: Sequence[str],
        subtask_id: str = "cli",
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        grace_s: float = DEFAULT_GRACE_S,
        timeout_s: float | None = None,
        worktree: WorktreeBinding | None = None,
        scope_id: str | None = None,
        emit_stderr: bool = False,
    ) -> None:
        if not provider_id or not str(provider_id).strip():
            raise SubagentLifecycleError("provider_id is required", code="provider_id_invalid")
        commands = [str(item) for item in argv]
        if not commands or not commands[0].strip():
            raise SubagentLifecycleError(
                "an external subagent needs an explicit argv", code="argv_required",
            )
        if type(grace_s) not in (int, float) or grace_s <= 0:
            raise SubagentLifecycleError("grace_s must be positive", code="grace_invalid")
        self.provider_id = str(provider_id)
        self.wire_profile = wire_profile
        self.subtask_id = subtask_id
        self.argv = tuple(commands)
        self.cwd = cwd
        self._env = dict(env or {})
        self.grace_s = float(grace_s)
        self.timeout_s = timeout_s
        self._worktree = worktree
        self.scope_id = scope_id
        self._emit_stderr = bool(emit_stderr)

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[Any] | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self._wait_task: asyncio.Task[SubagentResult] | None = None
        self._write_lock: asyncio.Lock | None = None
        self._events: list[SubagentEvent] = []
        self._stderr: list[str] = []
        self._terminal: SubagentEvent | None = None
        self._failure: SubagentEvent | None = None
        self._result: SubagentResult | None = None
        self._started_at: float | None = None
        self._cancelled = False
        self._cancel_reason = ""
        self._disposed = False

    # -- introspection --

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        """The underlying asyncio process, for host supervision and tests."""
        return self._proc

    @property
    def returncode(self) -> int | None:
        return None if self._proc is None else self._proc.returncode

    @property
    def events(self) -> tuple[SubagentEvent, ...]:
        return tuple(self._events)

    @property
    def stderr_tail(self) -> tuple[str, ...]:
        return tuple(self._stderr)

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def disposed(self) -> bool:
        return self._disposed

    def poll(self) -> int | None:
        """Terminal exit code when the child is gone, else ``None``."""
        code = self.returncode
        return None if code is None else int(code)

    # -- lifecycle --

    async def start(self) -> ExternalCliProcess:
        """Spawn the child. Failure leaves no process behind."""
        if self._proc is not None:
            raise SubagentLifecycleError(
                "this handle was already started", code="already_started",
            )
        if self._disposed:
            raise SubagentLifecycleError("this handle was disposed", code="already_disposed")
        environment = {**os.environ, **self._env} if self._env else None
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.argv,
                cwd=self.cwd if self.cwd else None,
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE_BYTES,
            )
        except (OSError, ValueError) as exc:
            raise SubagentLifecycleError(
                f"failed to spawn {self.provider_id} child: {exc}", code="spawn_failed",
            ) from exc
        self._started_at = time.monotonic()
        self._write_lock = asyncio.Lock()
        self._stdout_task = asyncio.create_task(
            self._pump_stdout(), name=f"subagent-stdout:{self.provider_id}:{self.subtask_id}",
        )
        self._stderr_task = asyncio.create_task(
            self._pump_stderr(), name=f"subagent-stderr:{self.provider_id}:{self.subtask_id}",
        )
        return self

    async def message(self, text: str) -> None:
        """Write one line of input to the child's stdin."""
        if self._proc is None:
            raise SubagentLifecycleError("child is not started", code="not_started")
        if self._proc.returncode is not None:
            raise SubagentLifecycleError("child has already exited", code="child_exited")
        stdin = self._proc.stdin
        if stdin is None:
            raise SubagentLifecycleError("child has no stdin pipe", code="stdin_unavailable")
        body = str(text or "")
        if not body.strip():
            raise SubagentLifecycleError("message body is required", code="message_empty")
        payload = (body.rstrip("\n") + "\n").encode("utf-8")
        lock = self._write_lock or asyncio.Lock()
        self._write_lock = lock
        async with lock:
            try:
                stdin.write(payload)
                await stdin.drain()
            except (BrokenPipeError, ConnectionResetError, RuntimeError, OSError) as exc:
                raise SubagentLifecycleError(
                    f"child stdin is closed: {exc}", code="stdin_closed",
                ) from exc

    async def wait(self) -> SubagentResult:
        """Await the terminal result; never raises for a child-level failure."""
        if self._result is not None:
            return self._result
        if self._proc is None:
            raise SubagentLifecycleError("child is not started", code="not_started")
        if self._wait_task is None:
            self._wait_task = asyncio.create_task(
                self._settle(), name=f"subagent-wait:{self.provider_id}:{self.subtask_id}",
            )
        return await self._wait_task

    async def cancel(self, reason: str = "") -> None:
        """Stop the child: terminate, wait for the grace, then kill."""
        self._cancelled = True
        self._cancel_reason = str(reason or "")
        if self._proc is None or self._proc.returncode is not None:
            return
        await self._terminate(self.grace_s)

    async def dispose(self) -> None:
        """Idempotently cancel, reap and release everything this handle owns."""
        if self._disposed:
            return
        self._disposed = True
        try:
            if self._proc is not None and self._proc.returncode is None:
                await self.cancel("dispose")
            await self._reap()
        except asyncio.CancelledError:
            # A cancelled teardown still owes the host a dead child.
            await self._reap()
            raise
        finally:
            await self._close_pumps()
            for task in (self._wait_task, self._stdout_task, self._stderr_task):
                if task is not None and not task.done():
                    task.cancel()
            pending = [task for task in (self._stdout_task, self._stderr_task)
                       if task is not None]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._close_stdin()
            if self._worktree is not None:
                self._worktree.release()

    async def __aenter__(self) -> ExternalCliProcess:
        return await self.start()

    async def __aexit__(self, *_exc: Any) -> None:
        await self.dispose()

    # -- internals --

    async def _pump_stdout(self) -> None:
        stream = self._proc.stdout if self._proc is not None else None
        if stream is None:  # pragma: no cover - PIPE always provides stdout
            return
        while True:
            try:
                line = await stream.readline()
            except ValueError:
                # A frame larger than MAX_LINE_BYTES. Discard a chunk so the
                # child can make progress, then resume scanning for a newline;
                # the bounded read keeps a hostile child from growing memory.
                self._append(SubagentEvent(EVENT_PROGRESS, {
                    "text": "child emitted a line larger than the frame limit",
                    "stream": "stdout",
                }))
                try:
                    await stream.read(65_536)
                except (OSError, RuntimeError):
                    return
                continue
            except OSError:
                return
            if not line:
                return
            self._ingest(line.decode("utf-8", "replace"))

    async def _pump_stderr(self) -> None:
        stream = self._proc.stderr if self._proc is not None else None
        if stream is None:  # pragma: no cover - PIPE always provides stderr
            return
        while True:
            try:
                line = await stream.readline()
            except (ValueError, OSError):
                return
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if not text:
                continue
            self._stderr.append(text[:4_000])
            if len(self._stderr) > MAX_STDERR_LINES:
                del self._stderr[: len(self._stderr) - MAX_STDERR_LINES]
            if self._emit_stderr:
                self._append(SubagentEvent(EVENT_PROGRESS, {
                    "text": text[:MAX_EVENT_TEXT], "stream": "stderr",
                }))

    def _ingest(self, text: str) -> None:
        record = parse_ndjson_line(text)
        if record is None:
            stripped = text.strip()
            if stripped:
                self._append(SubagentEvent(EVENT_PROGRESS, {
                    "text": stripped[:MAX_EVENT_TEXT], "stream": "stdout",
                }))
            return
        try:
            normalized = normalize_wire_event(self.wire_profile, record)
        except ValueError:
            self._append(SubagentEvent(EVENT_PROGRESS, {
                "text": f"unmapped {self.wire_profile} frame", "stream": "stdout",
            }))
            return
        for event in normalized:
            self._append(event)

    def _append(self, event: SubagentEvent) -> None:
        stored = dataclasses.replace(event, seq=len(self._events))
        self._events.append(stored)
        if stored.kind == EVENT_RESULT:
            self._terminal = stored
        elif stored.kind == EVENT_ERROR:
            self._failure = stored

    async def _settle(self) -> SubagentResult:
        started = self._started_at if self._started_at is not None else time.monotonic()
        proc = self._proc
        code: int | None = None
        timed_out = False
        try:
            # The stdout/stderr pumps already drain concurrently, so waiting on
            # the child here cannot deadlock on a full pipe. Waiting FIRST is
            # what lets ``timeout_s`` cover the whole run: awaiting the drain to
            # EOF first would make the deadline start only after the child
            # finished, i.e. never.
            assert proc is not None
            if self.timeout_s is None:
                code = await proc.wait()
            else:
                remaining = max(0.05, self.timeout_s - (time.monotonic() - started))
                try:
                    code = await asyncio.wait_for(proc.wait(), timeout=remaining)
                except TimeoutError:
                    timed_out = True
                    self._cancelled = True
                    self._cancel_reason = self._cancel_reason or "timeout"
                    await self._terminate(self.grace_s)
                    code = proc.returncode
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            self._failure = self._failure or SubagentEvent(
                EVENT_ERROR, {"message": clip_text(exc) or "child process failure"},
            )
        finally:
            # The child is gone (or its fate is known): collect the remaining
            # frames and let both pumps observe EOF.
            pending = [task for task in (self._stdout_task, self._stderr_task)
                       if task is not None]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if code is None and proc is not None:
            code = proc.returncode
        result = self._compose_result(code, timed_out)
        self._result = result
        return result

    def _compose_result(self, code: int | None, timed_out: bool) -> SubagentResult:
        texts = [event.text for event in self._events
                 if event.kind == EVENT_ASSISTANT_TEXT and event.text]
        output = self._terminal.text if self._terminal is not None and self._terminal.text else ""
        if not output:
            output = "\n".join(texts)
        duration = 0
        if self._started_at is not None:
            duration = int((time.monotonic() - self._started_at) * 1000)
        stderr = "\n".join(self._stderr[-20:])
        if self._cancelled:
            status, error = "cancelled", self._cancel_reason or "cancelled"
        elif self._failure is not None:
            status, error = "failed", str(self._failure.data.get("message") or "child error")
        elif self._terminal is not None:
            status, error = "completed", None
        elif code == 0 and output:
            status, error = "completed", None
        elif code == 0:
            status = "failed"
            error = "child exited without a result"
        else:
            status = "failed"
            error = f"child exited with code {code}" + (f": {stderr}" if stderr else "")
        if timed_out and status == "cancelled":
            error = f"timed out after {self.timeout_s}s"
        return SubagentResult(
            status=status,
            output=output,
            events=tuple(self._events),
            exit_code=code,
            error=error,
            duration_ms=duration,
            session_id=None,
            cancelled=self._cancelled,
            scope_id=self.scope_id,
        )

    async def _terminate(self, grace: float) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
        except (ProcessLookupError, OSError):
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
            return
        except TimeoutError:
            pass
        try:
            proc.kill()
        except (ProcessLookupError, OSError):  # pragma: no cover - already gone
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=KILL_SETTLE_S)
        except TimeoutError:  # pragma: no cover - the OS did not reap the child
            log.warning(
                "subagent.child_kill_unsettled",
                provider=self.provider_id, subtask_id=self.subtask_id, pid=proc.pid,
            )

    async def _reap(self) -> None:
        """Guarantee ``returncode`` is set once dispose returns."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.kill()
        except (ProcessLookupError, OSError):  # pragma: no cover - already gone
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=KILL_SETTLE_S)
        except TimeoutError:  # pragma: no cover - the OS did not reap the child
            log.warning(
                "subagent.child_unreaped",
                provider=self.provider_id, subtask_id=self.subtask_id, pid=proc.pid,
            )

    async def _close_pumps(self) -> None:
        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()

    def _close_stdin(self) -> None:
        stdin = self._proc.stdin if self._proc is not None else None
        if stdin is None or stdin.is_closing():
            return
        try:
            stdin.close()
        except (RuntimeError, OSError):  # pragma: no cover - transport already torn down
            log.debug("subagent.stdin_close_failed", provider=self.provider_id)

    def describe(self) -> dict[str, Any]:
        """Small, model-safe description of this run for events and audits."""
        return {
            "provider_id": self.provider_id,
            "wire_profile": self.wire_profile,
            "subtask_id": self.subtask_id,
            "command": Path(self.argv[0]).name,
            "argc": len(self.argv),
            "cwd": self.cwd,
            "pid": None if self._proc is None else self._proc.pid,
            "cancelled": self._cancelled,
        }


async def spawn_cli(
    *,
    provider_id: str,
    wire_profile: str,
    argv: Sequence[str],
    **kwargs: Any,
) -> ExternalCliProcess:
    """Create and start one managed CLI process in a single await."""
    return await ExternalCliProcess(
        provider_id=provider_id, wire_profile=wire_profile, argv=argv, **kwargs,
    ).start()
