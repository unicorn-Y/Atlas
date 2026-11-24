"""Bridge team-coordinator state changes onto the desktop runtime stream.

The coordinator is synchronous and is called from tools, REST handlers and
tests. Its emitter contract must therefore stay synchronous: queue a task on
the application loop and return ``None``. Returning a coroutine/future would
make the coordinator spin a helper thread and await it, which is both wasteful
and unsafe for WebSocket objects owned by the main loop.

This is also the team subsystem's single app-wiring seam: the server hands it
``services`` and the coordinator it created, and the native runner plus the
live member mailbox are installed here. Without that install,
``/api/teams/{id}/tasks/{task}/run`` answers ``runner_not_configured`` no matter
how many tasks the board holds.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog

log = structlog.get_logger()

__all__ = ["install_team_event_emitter"]


def install_team_event_emitter(
    services: Any,
    coordinator: Any,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Install a thread-safe ``team.updated`` broadcaster on ``coordinator``."""
    target = loop or asyncio.get_running_loop()

    def emitter(_event: str, data: dict[str, Any]) -> None:
        from atlas.api.live_events import broadcast_event

        conversation_id = str(data.get("conversation_id") or "") or None

        def start() -> None:
            task = target.create_task(
                broadcast_event(
                    services, "team.updated", dict(data), conversation_id=conversation_id,
                )
            )
            task.add_done_callback(_consume)

        try:
            target.call_soon_threadsafe(start)
        except RuntimeError:
            log.debug("team.event_loop_closed")

    setter = getattr(coordinator, "set_emitter", None)
    if callable(setter):
        setter(emitter)
    else:
        coordinator.emitter = emitter
    _install_runner(services, coordinator)


def _install_runner(services: Any, coordinator: Any) -> None:
    """Bind the native executor seam; a missing orchestrator resolves later."""
    try:
        from atlas.team.runner import install_team_runner

        install_team_runner(services, coordinator)
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, AttributeError):
        log.warning("team.runner_install_failed", exc_info=True)


def _consume(task: asyncio.Task[Any]) -> None:
    try:
        task.exception()
    except asyncio.CancelledError:
        return
