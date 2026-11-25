"""Model-facing ``ralph_task`` tool over the durable Ralph controller.

One tool, seven actions, always a JSON-serializable dict back:

``start``     create a durable task and (unless ``run`` is false) drive it to rest
``status``    one task with budgets, iteration counters, and the last reports
``list``      every task this process knows, optionally filtered by status
``resume``    append budget to a paused task and continue
``pause``     stop after the current round
``cancel``    terminal cancellation
``complete``  terminal manual completion

Expected controller failures (unknown id, illegal transition, missing runner)
come back as ``{"ok": false, "error": {"code", "message"}}`` so a model can route
on the stable code.  Unexpected exceptions -- a runner breaking its own contract
-- are not swallowed.

Nothing is registered here.  :func:`register_ralph_tool` is the opt-in helper;
Atlas's agent surface dispatches by name in ``atlas.agent.tool_node``, so the
integrator adds one branch there instead of calling a registry.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from atlas.ralph.controller import RalphController
from atlas.ralph.registry import get_controller
from atlas.ralph.state import RalphError, RalphValidationError

log = logging.getLogger(__name__)

RALPH_TOOL_NAME = "ralph_task"

RALPH_TOOL_ACTIONS: tuple[str, ...] = (
    "start",
    "status",
    "list",
    "resume",
    "pause",
    "cancel",
    "complete",
)

RALPH_TOOL_SPEC: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": RALPH_TOOL_NAME,
        "description": (
            "Manage a durable, budgeted Ralph long task that survives restarts. "
            "start: declare an immutable objective plus completion promise, iteration "
            "cap, token budget and/or duration budget, then run rounds until the "
            "promise is hit, a budget is exhausted (status paused_budget), the failure "
            "circuit breaker trips (failed), or the operator cancels/completes it. "
            "Every round is persisted atomically, so a later status/start on the same "
            "store resumes from the last completed iteration. Use status/list to "
            "inspect, resume to append budget to a paused task, pause/cancel/complete "
            "to control lifecycle. Prefer the foreground ralph tool for a single "
            "in-process loop; use ralph_task when the work must outlive the call."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(RALPH_TOOL_ACTIONS)},
                "task_id": {
                    "type": "string",
                    "description": "Target task id (required for everything except start).",
                },
                "objective": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Immutable objective for every round (start only).",
                },
                "completion_promise": {
                    "type": "string",
                    "description": (
                        "Termination sentinel. A round whose summary contains this "
                        "phrase completes the task even if the runner did not set "
                        "promise_hit (start only)."
                    ),
                },
                "max_iterations": {"type": "integer", "minimum": 1},
                "max_tokens": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Total token budget; 0 or absent means unlimited.",
                },
                "max_duration_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Total wall-clock budget; 0 or absent means unlimited.",
                },
                "additional_tokens": {"type": "integer", "minimum": 0},
                "additional_duration_seconds": {"type": "number", "minimum": 0},
                "additional_iterations": {"type": "integer", "minimum": 0},
                "run": {
                    "type": "boolean",
                    "description": (
                        "start/resume only: drive rounds to rest inside this call "
                        "(default true)."
                    ),
                },
                "status": {
                    "type": "string",
                    "enum": [
                        "running", "paused", "paused_budget",
                        "completed", "cancelled", "failed",
                    ],
                    "description": "list only: filter by status.",
                },
                "reason": {"type": "string", "description": "pause/cancel/resume note."},
                "summary": {"type": "string", "description": "complete only: final progress."},
                "metadata": {"type": "object"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}


def _optional_text(args: Mapping[str, Any], name: str, default: str | None) -> str | None:
    if name not in args or args[name] is None:
        return default
    value = args[name]
    if not isinstance(value, str):
        raise RalphValidationError(f"Ralph tool argument {name!r} must be a string")
    return value


def _require_text(args: Mapping[str, Any], name: str) -> str:
    value = _optional_text(args, name, None)
    if not value:
        raise RalphValidationError(f"Ralph tool argument {name!r} is required")
    return value


def _optional_int(args: Mapping[str, Any], name: str) -> int | None:
    if name not in args or args[name] is None:
        return None
    value = args[name]
    if isinstance(value, bool) or not isinstance(value, int):
        raise RalphValidationError(f"Ralph tool argument {name!r} must be an integer")
    return value


def _optional_number(args: Mapping[str, Any], name: str) -> float | None:
    if name not in args or args[name] is None:
        return None
    value = args[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RalphValidationError(f"Ralph tool argument {name!r} must be a number")
    return float(value)


def _optional_bool(args: Mapping[str, Any], name: str, default: bool) -> bool:
    if name not in args or args[name] is None:
        return default
    value = args[name]
    if not isinstance(value, bool):
        raise RalphValidationError(f"Ralph tool argument {name!r} must be a boolean")
    return value


def _optional_mapping(args: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    if name not in args or args[name] is None:
        return None
    value = args[name]
    if not isinstance(value, Mapping):
        raise RalphValidationError(f"Ralph tool argument {name!r} must be an object")
    return dict(value)


async def _dispatch(
    controller: RalphController,
    action: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    if action == "start":
        task = await controller.start(
            _require_text(args, "objective"),
            completion_promise=_optional_text(args, "completion_promise", "") or "",
            max_iterations=_optional_int(args, "max_iterations"),
            max_tokens=_optional_int(args, "max_tokens"),
            max_duration_seconds=_optional_number(args, "max_duration_seconds"),
            task_id=_optional_text(args, "task_id", None),
            metadata=_optional_mapping(args, "metadata"),
            run=_optional_bool(args, "run", True),
        )
        return {"task": task.to_view()}
    if action == "status":
        return {"task": controller.status(_require_text(args, "task_id")).to_view()}
    if action == "list":
        tasks = controller.list(status=_optional_text(args, "status", None))
        return {"count": len(tasks), "tasks": [task.to_view() for task in tasks]}
    if action == "resume":
        task = await controller.resume(
            _require_text(args, "task_id"),
            additional_tokens=_optional_int(args, "additional_tokens"),
            additional_duration_seconds=_optional_number(
                args, "additional_duration_seconds"),
            additional_iterations=_optional_int(args, "additional_iterations"),
            reason=_optional_text(args, "reason", "") or "",
        )
        if _optional_bool(args, "run", True):
            task = await controller.run_to_rest(task.id)
        return {"task": task.to_view()}
    if action == "pause":
        task = await controller.pause(
            _require_text(args, "task_id"),
            reason=_optional_text(args, "reason", "") or "",
        )
        return {"task": task.to_view()}
    if action == "cancel":
        task = await controller.cancel(
            _require_text(args, "task_id"),
            reason=_optional_text(args, "reason", "") or "",
        )
        return {"task": task.to_view()}
    if action == "complete":
        task = await controller.complete(
            _require_text(args, "task_id"),
            summary=_optional_text(args, "summary", "") or "",
        )
        return {"task": task.to_view()}
    raise RalphValidationError(
        f"Unknown Ralph action {action!r}; expected one of {', '.join(RALPH_TOOL_ACTIONS)}")


async def tool_ralph(
    arguments: Mapping[str, Any] | None,
    *,
    controller: RalphController | None = None,
) -> dict[str, Any]:
    """Dispatch one ``ralph_task`` call and return a JSON-serializable envelope."""
    if arguments is None:
        args: Mapping[str, Any] = {}
    elif isinstance(arguments, Mapping):
        args = arguments
    else:
        return {
            "ok": False,
            "action": None,
            "error": {
                "code": "RALPH_INVALID_TASK",
                "message": "ralph_task arguments must be a JSON object",
            },
        }
    action = args.get("action")
    ctrl = controller if controller is not None else get_controller()
    try:
        if not isinstance(action, str) or action not in RALPH_TOOL_ACTIONS:
            raise RalphValidationError(
                f"Unknown Ralph action {action!r}; expected one of "
                f"{', '.join(RALPH_TOOL_ACTIONS)}")
        payload = await _dispatch(ctrl, action, args)
    except RalphError as exc:
        log.info("ralph.tool_error action=%s code=%s message=%s", action, exc.code, exc)
        return {
            "ok": False,
            "action": action,
            "error": {"code": exc.code, "message": str(exc)},
        }
    return {"ok": True, "action": action, **payload}


def make_ralph_tool(
    *,
    controller: RalphController | None = None,
) -> Callable[[Mapping[str, Any] | None], Awaitable[dict[str, Any]]]:
    """Bind :func:`tool_ralph` to one controller for a registry handler."""

    async def handler(arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return await tool_ralph(arguments, controller=controller)

    return handler


def register_ralph_tool(registry: Any, *, controller: RalphController | None = None) -> Any:
    """Register the ``ralph_task`` handler on a caller-owned registry.

    The accepted contract is deliberately minimal -- ``registry.register(name,
    spec, handler)`` -- because that is all this module needs.  Nothing is
    registered as an import side effect.
    """
    register = getattr(registry, "register", None)
    if not callable(register):
        raise TypeError(
            "Ralph tool registration needs a registry exposing "
            "register(name, spec, handler)")
    return register(
        RALPH_TOOL_NAME,
        RALPH_TOOL_SPEC,
        make_ralph_tool(controller=controller),
    )
