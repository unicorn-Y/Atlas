"""The one lifecycle every subagent provider implements.

A provider turns one :class:`SubagentCreateRequest` into a
:class:`SubagentHandle`:

``create`` (provider)
    Establish the run. Failure before publication leaves nothing behind.
``message`` / ``wait`` / ``cancel`` / ``dispose`` (handle)
    Deliver input, collect the terminal result, stop work, and release every
    resource. ``dispose`` is idempotent: a second call is a no-op, and the
    handle's child process, worktree binding, queues and reader tasks are gone
    when it returns.

The request carries a resolved :class:`~atlas.subagents.permissions.PermissionScope` rather
than loose settings, so a provider cannot accidentally construct a wider child
than the parent it was given. Provider-specific knobs travel in ``options``, and
a host that needs a concrete command line injects ``argv`` (tests rely on this;
production providers build it from their own builder).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from atlas.subagents.events import SubagentEvent
from atlas.subagents.permissions import PermissionScope

__all__ = [
    "ProviderCapabilities",
    "RESULT_STATUSES",
    "SubagentCreateRequest",
    "SubagentHandle",
    "SubagentProvider",
    "SubagentResult",
]

SUBTASK_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
RESULT_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True)
class ProviderCapabilities:
    """What one provider can actually do, checked before a start is accepted."""

    streaming: bool = True
    cancel: bool = True
    #: Supports an isolated directory owned by the child.
    worktree: bool = True
    #: The child is seeded with the parent's completed-turn prefix.
    fork_context: bool = False
    #: The child is a separate OS process the host must reap.
    external_process: bool = False
    #: ``SubagentHandle.message`` accepts input after creation.
    message: bool = False
    #: Honours a structured-output request.
    output_schema: bool = False
    #: Honours an absolute delegation-depth cap.
    depth_limit: bool = True

    def as_dict(self) -> dict[str, bool]:
        return {
            "streaming": self.streaming,
            "cancel": self.cancel,
            "worktree": self.worktree,
            "fork_context": self.fork_context,
            "external_process": self.external_process,
            "message": self.message,
            "output_schema": self.output_schema,
            "depth_limit": self.depth_limit,
        }


@dataclass(frozen=True)
class SubagentCreateRequest:
    """One child activation, already narrowed to its effective authority."""

    goal: str
    subtask_id: str
    permission: PermissionScope
    context: str | None = None
    cwd: str | None = None
    #: Explicit command line for external providers; empty selects their builder.
    argv: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    #: Wall-clock ceiling for the whole run; ``None`` waits indefinitely.
    timeout_s: float | None = None
    #: Provider-specific extras (wire profile knobs, seeds, model overrides).
    options: Mapping[str, Any] = field(default_factory=dict)
    label: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.goal, str) or not self.goal.strip():
            raise ValueError("subagent goal is required")
        if not isinstance(self.subtask_id, str) or not SUBTASK_ID_PATTERN.fullmatch(
            self.subtask_id
        ):
            raise ValueError("Invalid subtask_id")
        if not isinstance(self.permission, PermissionScope):
            raise ValueError("subagent request requires a resolved PermissionScope")
        if self.argv and not all(isinstance(item, str) and item for item in self.argv):
            raise ValueError("argv entries must be non-empty strings")
        if self.timeout_s is not None and (
            type(self.timeout_s) not in (int, float) or self.timeout_s <= 0
        ):
            raise ValueError("timeout_s must be positive")

    @property
    def scope_id(self) -> str:
        return self.permission.scope_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "subtask_id": self.subtask_id,
            "context": self.context,
            "cwd": self.cwd,
            "argv": list(self.argv),
            "timeout_s": self.timeout_s,
            "label": self.label,
            "permission": self.permission.as_dict(),
        }


@dataclass(frozen=True)
class SubagentResult:
    """The terminal outcome of one child, identical for every provider."""

    status: str
    output: str = ""
    events: tuple[SubagentEvent, ...] = ()
    exit_code: int | None = None
    error: str | None = None
    duration_ms: int = 0
    session_id: str | None = None
    cancelled: bool = False
    scope_id: str | None = None

    def __post_init__(self) -> None:
        if self.status not in RESULT_STATUSES:
            raise ValueError(f"invalid subagent result status: {self.status}")

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "result": self.output,
            "events": [event.as_dict() for event in self.events],
            "exit_code": self.exit_code,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "session_id": self.session_id,
            "cancelled": self.cancelled,
            "scope_id": self.scope_id,
        }


@runtime_checkable
class SubagentHandle(Protocol):
    """One live child. ``dispose`` is the only method callers must always run."""

    provider_id: str
    subtask_id: str

    def poll(self) -> int | None:
        """Terminal exit code when the child is gone, else ``None``."""

    async def message(self, text: str) -> None:
        """Deliver input to a running child."""

    async def wait(self) -> SubagentResult:
        """Await the terminal result (never raises for a child-level failure)."""

    async def cancel(self, reason: str = "") -> None:
        """Stop remaining work without releasing resources."""

    async def dispose(self) -> None:
        """Cancel, reach quiescence, and release every owned resource."""


@runtime_checkable
class SubagentProvider(Protocol):
    """A registered transport that creates a :class:`SubagentHandle`."""

    provider_id: str
    capabilities: ProviderCapabilities

    async def create(self, request: SubagentCreateRequest) -> SubagentHandle:
        """Establish one run; a failure leaves no unpublished resource behind."""
