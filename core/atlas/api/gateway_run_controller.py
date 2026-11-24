"""The single run-lifecycle controller behind every control surface.

The run WebSocket (:mod:`atlas.api.runtime_ws_router`) and the cluster
operations API (``POST /api/cluster/operations``) used to carry two parallel
copies of the same pause/resume/background/cancel state machine. Two copies
meant two answers for the same question — one applied the cancel latch before
draining ``run.task``, the other cancelled the task straight away and could
lose the rollback events the client needs.

Every surface now calls this module. A command either reports the exact
envelope the caller should observe or names why the run cannot accept it, so a
stale UI card gets an answer instead of being silently ignored.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from atlas.api.runtime import RunState, RuntimeManager

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
TERMINAL_EVENTS = frozenset({"run.completed", "run.failed", "run.cancelled"})


@dataclass(frozen=True, slots=True)
class ControlOutcome:
    """Result of one control attempt; ``error`` is None on success."""

    error: str | None = None
    reason: str | None = None


def run_for(manager: RuntimeManager | None, run_id: object) -> RunState | None:
    """The live run named by *run_id*, or ``None`` when it is not active."""
    if manager is None or not isinstance(run_id, str) or not run_id:
        return None
    return manager.runs.get(run_id)


def _not_active(message: str, reason: str) -> ControlOutcome:
    return ControlOutcome(error=message, reason=reason)


async def _deliver(
    manager: RuntimeManager, run: RunState, env: dict[str, Any], conn_id: str | None,
) -> None:
    # A WebSocket command answers the socket that asked. A cluster command has
    # no local socket, so it addresses the most recent connection following the
    # run (``send_run``'s fallback keeps the desktop client's view correct).
    if conn_id is None:
        await manager.send_run(run, env, "")
    else:
        await manager.send(conn_id, env)


async def pause(
    manager: RuntimeManager | None, run_id: object, *, conn_id: str | None = None,
) -> ControlOutcome:
    run = run_for(manager, run_id)
    if run is None:
        return _not_active(f"run.pause: run {run_id!r} is not active", "run_not_active")
    if run.status != "running":
        return _not_active(
            f"run.pause: run {run.run_id!r} is {run.status}, not running", "run_not_running",
        )
    run.pause_event.clear()
    run.status = "paused"
    env = run.next_envelope("run.paused", {"status": "paused"})
    assert manager is not None
    await manager.persist_run(run)
    await _deliver(manager, run, env, conn_id)
    return ControlOutcome()


async def resume(
    manager: RuntimeManager | None, run_id: object, *, conn_id: str | None = None,
) -> ControlOutcome:
    run = run_for(manager, run_id)
    if run is None:
        return _not_active(f"run.resume: run {run_id!r} is not active", "run_not_active")
    if run.status != "paused":
        return _not_active(
            f"run.resume: run {run.run_id!r} is {run.status}, not paused", "run_not_paused",
        )
    run.pause_event.set()
    run.status = "running"
    env = run.next_envelope("run.resumed", {"status": "running"})
    assert manager is not None
    await manager.persist_run(run)
    await _deliver(manager, run, env, conn_id)
    return ControlOutcome()


async def set_background(
    manager: RuntimeManager | None, run_id: object, background: bool, *,
    conn_id: str | None = None,
) -> ControlOutcome:
    command = "run.background" if background else "run.foreground"
    run = run_for(manager, run_id)
    if run is None:
        return _not_active(f"{command}: run {run_id!r} is not active", "run_not_active")
    if run.status in TERMINAL_STATUSES:
        return _not_active(
            f"{command}: run {run.run_id!r} already finished ({run.status})", "run_terminal",
        )
    run.background = bool(background)
    env = run.next_envelope("run.background", {"background": run.background})
    assert manager is not None
    await manager.persist_run(run)
    await _deliver(manager, run, env, conn_id)
    return ControlOutcome()


async def cancel(
    manager: RuntimeManager | None, run_id: object, *, conn_id: str | None = None,
) -> ControlOutcome:
    """Stop a run the way the desktop socket always has.

    Cancel latches ``cancel_event`` and lets the run's own pump cancel the
    worker and drain rollback events; only when the run produced no terminal
    envelope does this function emit ``run.cancelled`` itself. A completed run
    is a no-op: stop is idempotent and must not close an already-finished card
    with a second terminal event.
    """

    run = run_for(manager, run_id)
    if run is None or run.status in TERMINAL_STATUSES:
        return ControlOutcome()
    run.cancel_event.set()
    if run.trust_future is not None and not run.trust_future.done():
        run.trust_future.set_result(False)
    if run.task is not None:
        await asyncio.gather(run.task, return_exceptions=True)
    if not any(event.get("event") in TERMINAL_EVENTS for event in run.events):
        run.status = "cancelled"
        assert manager is not None
        await _deliver(manager, run, run.next_envelope("run.cancelled", {}), conn_id)
    return ControlOutcome()


__all__ = [
    "ControlOutcome",
    "TERMINAL_STATUSES",
    "cancel",
    "pause",
    "resume",
    "run_for",
    "set_background",
]
