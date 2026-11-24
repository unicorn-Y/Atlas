"""Best-effort broadcasts for runtime events that are not owned by a run loop.

Most desktop frames are emitted from inside a run: ``run_drive.emit`` has a
:class:`~atlas.api.runtime.RunState` and a connection to address. A few signals
originate outside any single run — an MCP server demanding OAuth, the model
stream layer degrading, a team board changing from a REST handler. They still
belong to the renderer contract, so this module finds the live runs that should
observe them.

Delivery is explicitly best-effort: a closed WebSocket or a run without a
connection must never turn a successful backend operation into a 500. The frame
is still appended to each target run's replay log by ``next_envelope`` before
the send is attempted, so a renderer that reconnects can replay it.
"""

from __future__ import annotations

from typing import Any

import structlog

log = structlog.get_logger()

__all__ = ["broadcast_event", "emit_to_conversation"]


async def broadcast_event(
    services: Any,
    event: str,
    data: dict[str, Any],
    *,
    conversation_id: str | None = None,
) -> int:
    """Send ``event`` to every live (non-ephemeral) run; return frames queued.

    When ``conversation_id`` is given, only runs of that conversation receive
    the frame. Ephemeral runs (subagents, plan probes) are skipped: they have no
    renderer attached and no transcript to replay into.
    """
    runtime = getattr(services, "runtime_mgr", None) if services is not None else None
    runs = getattr(runtime, "runs", None) if runtime is not None else None
    if not isinstance(runs, dict):
        return 0
    wanted = str(conversation_id or "").strip()
    targets = [
        run for run in list(runs.values())
        if not bool(getattr(run, "ephemeral", False))
        and (not wanted or str(getattr(run, "conversation_id", "")) == wanted)
    ]
    sent = 0
    for run in targets:
        try:
            envelope = run.next_envelope(event, data)
            await runtime.send_run(run, envelope, fallback_conn_id="")
            sent += 1
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            log.debug(
                "live_event.broadcast_failed",
                event=event,
                run_id=str(getattr(run, "run_id", "") or ""),
                exc_info=True,
            )
    return sent


async def emit_to_conversation(
    services: Any,
    conversation_id: str,
    event: str,
    data: dict[str, Any],
) -> int:
    """Convenience wrapper that scopes a frame to one conversation."""
    return await broadcast_event(services, event, data, conversation_id=conversation_id)
