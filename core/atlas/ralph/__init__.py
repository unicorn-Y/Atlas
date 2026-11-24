"""Durable Ralph long tasks: persisted objective, budget, and lifecycle.

Two layers share the Ralph name and are intentionally different tools:

* :mod:`atlas.agent.ralph_loop` -- the foreground fresh-agent loop behind the
  existing ``ralph`` tool.  One call, one immutable objective, nothing kept
  between calls beyond the workspace itself.
* this package -- the persistent controller behind ``ralph_task`` and
  ``/api/ralph``.  A task definition and its usage counters are written to disk
  atomically after every round, so a restarted process recovers the task and
  continues from the last completed iteration; budgets can be appended with an
  explicit ``resume``; and the four stopping semantics are distinct statuses
  (``completed``, ``paused_budget``, ``cancelled``, ``failed``).

The controller never calls a model.  Round execution is injected as
``runner(task, iteration) -> RoundResult``; wiring the real delegation-backed
runner is the integrator's job, which keeps this package testable with a
deterministic driver.
"""

from __future__ import annotations

from typing import Any

from atlas.ralph.controller import RalphController, RoundRunner
from atlas.ralph.registry import (
    get_controller,
    reset_controller,
    set_controller,
)
from atlas.ralph.state import (
    ALL_STATUSES,
    DEFAULT_FAILURE_THRESHOLD,
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_REPORTS_KEPT,
    DEFAULT_MAX_TASKS,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PAUSED_BUDGET,
    STATUS_RUNNING,
    RalphError,
    RalphNotFoundError,
    RalphRunnerUnavailableError,
    RalphStoreError,
    RalphTask,
    RalphTransitionError,
    RalphValidationError,
    RoundResult,
)
from atlas.ralph.store import RalphStore, new_task_id
from atlas.ralph.tool import (
    RALPH_TOOL_ACTIONS,
    RALPH_TOOL_NAME,
    RALPH_TOOL_SPEC,
    make_ralph_tool,
    register_ralph_tool,
    tool_ralph,
)

__all__ = [
    "ALL_STATUSES",
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_MAX_ITERATIONS",
    "DEFAULT_MAX_REPORTS_KEPT",
    "DEFAULT_MAX_TASKS",
    "RALPH_TOOL_ACTIONS",
    "RALPH_TOOL_NAME",
    "RALPH_TOOL_SPEC",
    "RoundResult",
    "RoundRunner",
    "RalphController",
    "RalphError",
    "RalphNotFoundError",
    "RalphRunnerUnavailableError",
    "RalphStore",
    "RalphStoreError",
    "RalphTask",
    "RalphTransitionError",
    "RalphValidationError",
    "STATUS_CANCELLED",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_PAUSED",
    "STATUS_PAUSED_BUDGET",
    "STATUS_RUNNING",
    "delegation_runner",
    "get_controller",
    "make_ralph_tool",
    "new_task_id",
    "register_ralph_tool",
    "reset_controller",
    "set_controller",
    "tool_ralph",
]


def __getattr__(name: str) -> Any:
    """Lazily expose the delegation bridge.

    ``atlas.ralph.bridge`` imports ``atlas.agent.ralph_loop`` (and therefore the
    agent package), which the HTTP router must not pull in at import time.  The
    public name is still ``from atlas.ralph import delegation_runner``.
    """
    if name == "delegation_runner":
        from atlas.ralph.bridge import delegation_runner

        return delegation_runner
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
