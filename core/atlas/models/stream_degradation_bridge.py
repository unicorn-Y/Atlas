"""Bridge stream-resilience degradation markers onto the desktop event stream.

:mod:`atlas.models.stream_resilience` already records one structured
:class:`~atlas.models.stream_resilience.StreamDegradation` whenever the
streaming channel falls back to a non-stream call. Until W9 that marker only
reached the process log, so the GUI could show a stalled reply with no reason.

The resilience manager notifies observers from the worker thread that drives
the provider request. This bridge captures the application event loop at
installation time and schedules the broadcast thread-safely; the payload is
scrubbed before it leaves the process.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog

from atlas.models.stream_resilience import (
    StreamDegradation,
    get_stream_resilience_manager,
)

log = structlog.get_logger()

__all__ = ["install_stream_degradation_bridge"]


def _schedule(loop: asyncio.AbstractEventLoop, coroutine: Any) -> None:
    """Hand a coroutine to the app loop from an arbitrary thread."""

    def start() -> None:
        task = loop.create_task(coroutine)
        task.add_done_callback(_consume)

    try:
        loop.call_soon_threadsafe(start)
    except RuntimeError:
        # A closed loop means shutdown; the marker is already logged.
        coroutine.close()


def _consume(task: asyncio.Task[Any]) -> None:
    try:
        task.exception()
    except asyncio.CancelledError:
        return


def _payload(marker: StreamDegradation) -> dict[str, Any]:
    from atlas.secrets_store import scrub

    payload = marker.as_dict()
    payload["event"] = "model.stream.degraded"
    scrubbed = scrub(payload, "model.stream")
    return scrubbed if isinstance(scrubbed, dict) else payload


def install_stream_degradation_bridge(
    services: Any,
    *,
    manager: Any | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> Any:
    """Attach the broadcast observer and return its removal callable.

    A second install replaces the first (the manager stores observers in a
    list); the caller receives a disposer that removes exactly this observer.
    """
    runtime = getattr(services, "runtime_mgr", None) if services is not None else None
    if runtime is None:
        return lambda: None
    target_loop = loop or asyncio.get_running_loop()
    resilience = manager or get_stream_resilience_manager()

    def observer(marker: StreamDegradation) -> None:
        from atlas.api.live_events import broadcast_event

        _schedule(
            target_loop,
            broadcast_event(services, "model.stream.degraded", _payload(marker)),
        )

    remove = resilience.add_observer(observer)
    log.info("stream.degradation_bridge_installed")
    return remove
