"""Process record and its lifecycle state machine.

States and the transitions between them are the only way a record changes:

``starting -> running -> awaiting_input -> running -> exited|failed|killed|lost``

A terminal state is final: late observations from a reader thread or a second
``refresh`` can never overwrite the receipt.  Records are safe to read from any
thread; state changes notify waiters through a condition, so callers wait with a
deadline instead of polling.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from atlas.execution.process_registry.awaiting import AwaitingInputDetector
from atlas.execution.process_registry.termination import identity_alive

__all__ = [
    "LifecycleError",
    "ProcessRecord",
    "ProcessState",
    "StateTransition",
    "TERMINAL_STATES",
]


class ProcessState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    EXITED = "exited"
    FAILED = "failed"
    KILLED = "killed"
    LOST = "lost"


TERMINAL_STATES: frozenset[ProcessState] = frozenset(
    {ProcessState.EXITED, ProcessState.FAILED, ProcessState.KILLED, ProcessState.LOST}
)

_ALLOWED_TRANSITIONS: dict[ProcessState, frozenset[ProcessState]] = {
    ProcessState.STARTING: frozenset(
        {ProcessState.RUNNING, ProcessState.FAILED, ProcessState.KILLED, ProcessState.LOST}
    ),
    ProcessState.RUNNING: frozenset(
        {
            ProcessState.AWAITING_INPUT,
            ProcessState.EXITED,
            ProcessState.FAILED,
            ProcessState.KILLED,
            ProcessState.LOST,
        }
    ),
    ProcessState.AWAITING_INPUT: frozenset(
        {
            ProcessState.RUNNING,
            ProcessState.EXITED,
            ProcessState.FAILED,
            ProcessState.KILLED,
            ProcessState.LOST,
        }
    ),
    ProcessState.EXITED: frozenset(),
    ProcessState.FAILED: frozenset(),
    ProcessState.KILLED: frozenset(),
    ProcessState.LOST: frozenset(),
}


class LifecycleError(RuntimeError):
    """A transition outside the state machine, or an action the record cannot take."""


@dataclass(frozen=True)
class StateTransition:
    """One recorded state change with its wall-clock time and reason."""

    at: float
    state: ProcessState
    reason: str = ""


@dataclass(eq=False)
class ProcessRecord:
    """Everything the registry knows about one spawned or adopted process."""

    record_id: str
    argv: list[str]
    cwd: str
    label: str
    owner: str
    session: str
    agent: str
    root: Path
    env_scope: dict[str, str]
    spawn_tag: str
    stdout_log: Any
    stderr_log: Any
    started_at: float
    state: ProcessState = ProcessState.STARTING
    pid: int | None = None
    create_time: float | None = None
    exit_code: int | None = None
    ended_at: float | None = None
    last_prompt: str | None = None
    termination_reason: str | None = None
    error: str | None = None
    handed_off_to: str | None = None
    detached: bool = False
    popen: Any = field(default=None, repr=False, compare=False)
    job: Any = field(default=None, repr=False, compare=False)
    survivors: list[int] = field(default_factory=list)
    transitions: list[StateTransition] = field(default_factory=list)
    detectors: dict[str, AwaitingInputDetector] = field(
        default_factory=lambda: {
            "stdout": AwaitingInputDetector(),
            "stderr": AwaitingInputDetector(),
        },
        repr=False,
        compare=False,
    )
    _streams_open: int = 2
    _termination_requested: bool = False
    _condition: threading.Condition = field(
        default_factory=lambda: threading.Condition(threading.RLock()),
        repr=False,
        compare=False,
    )
    reader_threads: list[Any] = field(default_factory=list, repr=False, compare=False)

    # --- identity ------------------------------------------------------

    @property
    def id(self) -> str:
        return self.record_id

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def stdout_bytes(self) -> int:
        return self.stdout_log.total_bytes

    @property
    def stderr_bytes(self) -> int:
        return self.stderr_log.total_bytes

    # --- state machine -------------------------------------------------

    def transition(self, state: ProcessState, reason: str = "") -> ProcessState:
        """Move to ``state`` if allowed; terminal records ignore late transitions."""
        target = ProcessState(state)
        with self._condition:
            if self.state in TERMINAL_STATES:
                return self.state
            if target == self.state:
                return self.state
            if target not in _ALLOWED_TRANSITIONS[self.state]:
                raise LifecycleError(
                    f"cannot transition {self.record_id} from {self.state.value} to {target.value}"
                )
            self.state = target
            if target in TERMINAL_STATES and self.ended_at is None:
                self.ended_at = time.time()
            self.transitions.append(StateTransition(time.time(), target, reason))
            self._condition.notify_all()
            return self.state

    def wait_for_state(self, states, timeout: float) -> ProcessState:
        """Block (bounded) until the state is one of ``states`` or the record is terminal."""
        wanted = {ProcessState(value) for value in states}
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            while self.state not in wanted:
                if self.state in TERMINAL_STATES:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(min(remaining, 0.5))
            return self.state

    def mark_output(self, stream: str, text: str) -> ProcessState:
        """Account for newly observed output; enter/leave ``awaiting_input``.

        Each stream keeps its own tail window: a prompt on stdout stays valid
        while stderr logs a status line, and only output on the SAME stream after
        a prompt clears that prompt (the program moved past it).
        """
        if not text:
            return self.state
        with self._condition:
            if self.state in TERMINAL_STATES:
                return self.state
            detector = self.detectors.setdefault(stream, AwaitingInputDetector())
            prompt = detector.feed(text)
            if self.state is ProcessState.STARTING:
                self.transition(ProcessState.RUNNING, "first_output")
            if prompt:
                self.last_prompt = prompt
                if self.state is ProcessState.RUNNING:
                    self.transition(ProcessState.AWAITING_INPUT, f"prompt:{stream}")
            elif self.state is ProcessState.AWAITING_INPUT and not any(
                item.match_tail() for item in self.detectors.values()
            ):
                self.transition(ProcessState.RUNNING, "prompt_cleared")
            return self.state

    def mark_running(self, reason: str = "") -> ProcessState:
        return self.transition(ProcessState.RUNNING, reason)

    def mark_started(self, reason: str = "spawned") -> ProcessState:
        """Enter ``running`` only from ``starting`` (a prompt may already have won)."""
        with self._condition:
            if self.state is ProcessState.STARTING:
                return self.transition(ProcessState.RUNNING, reason)
            return self.state

    def stream_finished(self) -> bool:
        """Account for one closed output pipe; true when both are closed."""
        with self._condition:
            self._streams_open = max(0, self._streams_open - 1)
            return self._streams_open == 0

    def mark_killed(self, reason: str = "terminated") -> ProcessState:
        with self._condition:
            self._termination_requested = True
            self.termination_reason = self.termination_reason or reason
        return self.transition(ProcessState.KILLED, reason)

    def finish(self, exit_code: int | None, *, reason: str = "") -> ProcessState:
        """Record an observed exit (idempotent; the first receipt wins)."""
        with self._condition:
            if self.exit_code is None and exit_code is not None:
                self.exit_code = int(exit_code)
            if self.state in TERMINAL_STATES:
                return self.state
            if self._termination_requested:
                return self.transition(
                    ProcessState.KILLED, self.termination_reason or "terminated",
                )
            if exit_code == 0:
                return self.transition(ProcessState.EXITED, reason or "exit:0")
            return self.transition(ProcessState.FAILED, reason or f"exit:{exit_code}")

    def mark_lost(self, reason: str = "lost") -> ProcessState:
        with self._condition:
            if self.termination_reason is None:
                self.termination_reason = reason
        return self.transition(ProcessState.LOST, reason)

    def note_termination_requested(self, reason: str) -> None:
        with self._condition:
            self._termination_requested = True
            self.termination_reason = self.termination_reason or reason

    # --- observation and input ----------------------------------------

    def refresh(self) -> ProcessState:
        """Reconcile the record with the OS; never blocks on the child."""
        if self.state in TERMINAL_STATES:
            return self.state
        if self.popen is None:
            if identity_alive(self.pid, self.create_time):
                if self.state is ProcessState.STARTING:
                    self.transition(ProcessState.RUNNING, "identity_probe")
                self.rescan_prompt()
            elif self.state is not ProcessState.STARTING:
                self.mark_lost("identity_gone")
            else:
                self.mark_lost("never_started")
            return self.state
        code = self.popen.poll()
        if code is None:
            if self.state is ProcessState.STARTING:
                self.transition(ProcessState.RUNNING, "poll")
            return self.state
        return self.finish(int(code), reason="reader_exit")

    def rescan_prompt(self) -> None:
        """Detached record: re-detect an interactive prompt from each log tail."""
        if not identity_alive(self.pid, self.create_time):
            return
        if self.state in TERMINAL_STATES:
            return
        prompt = None
        for stream, detector in self.detectors.items():
            log = self.stdout_log if stream == "stdout" else self.stderr_log
            found = detector.scan_tail(log.tail_text(4096))
            if found:
                prompt = found
        if prompt and self.state in (ProcessState.RUNNING, ProcessState.STARTING):
            self.last_prompt = prompt
            self.transition(ProcessState.AWAITING_INPUT, "restored_prompt")

    def write_stdin(self, data: str | bytes) -> int:
        """Write to the child's stdin; raises when the record has no writable stdin."""
        stdin = getattr(self.popen, "stdin", None)
        if stdin is None:
            raise LifecycleError(f"{self.record_id} has no writable stdin")
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        stdin.write(payload)
        stdin.flush()
        return len(payload)

    def as_dict(self) -> dict[str, Any]:
        """Diagnostic snapshot (no handles)."""
        return {
            "record_id": self.record_id,
            "pid": self.pid,
            "create_time": self.create_time,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "label": self.label,
            "owner": self.owner,
            "session": self.session,
            "agent": self.agent,
            "state": self.state.value,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "last_prompt": self.last_prompt,
            "termination_reason": self.termination_reason,
            "error": self.error,
            "handed_off_to": self.handed_off_to,
            "detached": self.detached,
            "env_scope": dict(self.env_scope),
            "spawn_tag": self.spawn_tag,
            "stdout_log": str(self.stdout_log.path),
            "stderr_log": str(self.stderr_log.path),
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
        }
