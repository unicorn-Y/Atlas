"""Bridge a real delegation seam into the durable Ralph controller.

:class:`~atlas.ralph.controller.RalphController` deliberately knows nothing about
models: a round is an injected ``runner(task, iteration)``.  This module supplies
the production runner that turns one round into one *fresh* delegated child,
reusing the foreground loop's own pure helpers instead of duplicating them:

* :func:`atlas.agent.ralph_loop.round_prompt` builds the round prompt (immutable
  objective + bounded previous handoff);
* :data:`atlas.agent.ralph_loop.REPORT_SCHEMA` is the child's output contract;
* :func:`atlas.agent.ralph_loop.validate_report` re-validates the report across
  the delegation boundary.

Only the delegation object is duck-typed (``await delegate_task(prompt, ...)``
returning ``{"result", "schema_valid", ...}``); nothing in ``atlas.agent`` is
modified.  The shared workspace remains the long-term memory: each round gets a
fresh child that receives only the objective and the last structured handoff.

Nothing here is registered as an import side effect.  Wiring is one line at the
call site that owns a delegation service::

    controller.set_runner(delegation_runner(delegation, cwd=workspace,
                                            child_options=child_options))

Expected round failures -- a blocked worker, a malformed child report, a
delegation error -- are returned as ``RoundResult(failure=...)`` so the
controller's consecutive-failure breaker sees them.  ``asyncio.CancelledError``
and other ``BaseException`` still propagate untouched.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from atlas.agent.ralph_loop import (
    MAX_HANDOFF_CHARS,
    REPORT_SCHEMA,
    round_prompt,
    validate_report,
)
from atlas.ralph.controller import RoundRunner
from atlas.ralph.state import RalphTask, RoundResult

log = logging.getLogger(__name__)


def _tokens_used(child: dict[str, Any]) -> int:
    """Best-effort token spend from a delegation result; ``0`` when absent."""
    for key in ("tokens", "total_tokens"):
        value = child.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    usage = child.get("usage")
    if isinstance(usage, dict):
        for key in ("total_tokens", "tokens"):
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        prompt_tokens = usage.get("input_tokens") or usage.get("prompt_tokens")
        completion_tokens = usage.get("output_tokens") or usage.get("completion_tokens")
        if (
            isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool)
            and isinstance(completion_tokens, int)
            and not isinstance(completion_tokens, bool)
            and prompt_tokens >= 0 and completion_tokens >= 0
        ):
            return prompt_tokens + completion_tokens
    return 0


def _duration_seconds(child: dict[str, Any]) -> float | None:
    """The child's own duration when the seam reports it, else ``None``."""
    milliseconds = child.get("duration_ms")
    if isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float)):
        return None
    if milliseconds < 0:
        return None
    return float(milliseconds) / 1000.0


def _extract_report(child: Any, max_handoff_chars: int) -> dict[str, Any]:
    """Decode and re-validate one child's structured round report."""
    if not isinstance(child, dict):
        raise ValueError(
            f"delegation returned {type(child).__name__}, expected an object")
    if child.get("schema_valid") is False:
        errors = child.get("schema_errors")
        detail = f": {errors}" if errors else ""
        raise ValueError(f"child returned no schema-valid report{detail}")
    payload = child.get("result")
    if isinstance(payload, str):
        from atlas.agent.delegation_output_schema import extract_json_candidate

        payload = json.loads(extract_json_candidate(payload))
    return validate_report(payload, max_handoff_chars)


def _failure_from_exception(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def delegation_runner(
    delegation: Any,
    *,
    child_options: dict[str, Any] | None = None,
    cwd: str | None = None,
    max_handoff_chars: int = MAX_HANDOFF_CHARS,
    executor: str = "atlas",
    event_metadata: dict[str, Any] | None = None,
) -> RoundRunner:
    """Build a controller runner that executes each round as a fresh child.

    Args:
        delegation: Any object exposing ``async delegate_task(prompt, context,
            extra, *, executor, background, output_schema, event_metadata,
            atlas_options, cwd)`` -- :class:`atlas.agent.enrichment.
            DelegationService` in production, a recorder in tests.
        child_options: ``atlas_options`` forwarded to every child.
        cwd: Default workspace for the children.  When ``None``, a task's
            ``metadata["cwd"]`` is used, so a durable task can carry its own
            workspace across a restart.
        max_handoff_chars: Bound re-applied by ``validate_report``.
        executor: Delegation executor name.
        event_metadata: Extra/overriding metadata merged into the per-round
            event payload (``kind`` defaults to ``ralph-task`` and should stay).
    """
    options = dict(child_options or {})

    def resolve_cwd(task: RalphTask) -> str | None:
        if cwd is not None:
            return cwd
        candidate = task.metadata.get("cwd")
        return candidate if isinstance(candidate, str) and candidate else None

    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        prompt = round_prompt(
            task.objective,
            iteration,
            task.max_iterations,
            task.last_handoff or None,
        )
        metadata: dict[str, Any] = {
            "agent": "general",
            "role": "leaf",
            "background": False,
            "round": iteration,
            "kind": "ralph-task",
            "task_id": task.id,
        }
        if event_metadata:
            metadata.update(event_metadata)
        try:
            child = await delegation.delegate_task(
                prompt,
                None,
                None,
                executor=executor,
                background=False,
                output_schema=REPORT_SCHEMA,
                event_metadata=metadata,
                atlas_options=options,
                cwd=resolve_cwd(task),
            )
        except Exception as exc:  # noqa: BLE001 - the breaker wants failures as data
            failure = _failure_from_exception(exc)
            log.warning("ralph.delegation_error task=%s iteration=%s error=%s",
                        task.id, iteration, failure)
            return RoundResult(failure=failure)

        try:
            report = _extract_report(child, max_handoff_chars)
        except (ValueError, KeyError, TypeError) as exc:
            failure = f"invalid child report: {_failure_from_exception(exc)}"
            log.warning("ralph.invalid_child_report task=%s iteration=%s error=%s",
                        task.id, iteration, failure)
            return RoundResult(failure=failure, summary="")

        summary = str(report.get("summary") or "")
        progress = " | ".join(str(step) for step in report.get("nextSteps") or [])
        status = report.get("status")
        if status == "complete":
            return RoundResult(
                tokens_used=_tokens_used(child),
                duration_seconds=_duration_seconds(child),
                promise_hit=True,
                summary=summary,
                progress=progress,
                handoff=report,
            )
        if status == "blocked":
            return RoundResult(
                tokens_used=_tokens_used(child),
                duration_seconds=_duration_seconds(child),
                failure=f"blocked: {report.get('blocker') or 'worker reported a blocker'}",
                summary=summary,
                progress=progress,
                handoff=report,
            )
        return RoundResult(
            tokens_used=_tokens_used(child),
            duration_seconds=_duration_seconds(child),
            summary=summary,
            progress=progress,
            handoff=report,
        )

    return runner
