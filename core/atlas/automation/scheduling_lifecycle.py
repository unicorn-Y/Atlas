"""One lifecycle for every *schedule* service (PACK-47).

Atlas grew several schedule-shaped background paths:

* ``automation.schedule_engine.ScheduleEngine`` + ``drive_schedule_engine`` —
  the Wave 6 durable schedule authority; the server started its polling driver
  inline in the lifespan.
* ``atlas.scheduler.AtlasScheduler`` (APScheduler) — the legacy authority. Its
  start component is disabled by default (``scheduler.enabled = false``) but the
  deferred startup component could still create a second writer.
* ``jobs.engine.JobEngine`` — not a scheduler, but the lifespan must start it
  (ledger load + orphan recovery) and stop it, otherwise every restart keeps
  stale ``running`` rows.

This module is the single production seam::

    handle = await start_scheduling_services(services)
    ...
    await stop_scheduling_services(handle)

``ScheduleEngine`` is the only schedule authority.  A legacy scheduler found
running is stopped and unbound from ``services``/``atlas.server``; the legacy
module itself stays importable for embeds and migrations.  Startup is
idempotent (a second call with the same engine returns the same handle and
never creates a second driver) and observable through ``handle.status()``.

The composition root wires this from the server lifespan; see the PACK-47
report for the exact replacement of the inline ``drive_schedule_engine`` task
and the deferred ``scheduler`` component.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger()

DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_STOP_TIMEOUT_SECONDS = 5.0
HANDLE_ATTRIBUTE = "scheduling_services_handle"
DRIVER_TASK_NAME = "atlas-schedule-driver"


@dataclass
class SchedulingServicesHandle:
    """Live schedule/job services owned by one lifespan."""

    services: Any = None
    schedule_engine: Any = None
    job_engine: Any = None
    driver_task: asyncio.Task[None] | None = None
    stop_event: asyncio.Event | None = None
    owns_job_engine: bool = False
    retired_legacy: list[dict[str, Any]] = field(default_factory=list)
    legacy_gate_held: bool = False
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    started_at: float = field(default_factory=time.time)
    stopped: bool = False
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS

    @property
    def active(self) -> bool:
        """True while the handle still owns a running driver."""
        if self.stopped:
            return False
        task = self.driver_task
        return task is None or not task.done()

    def status(self) -> dict[str, Any]:
        task = self.driver_task
        return {
            "source": "scheduling_lifecycle",
            "started": not self.stopped,
            "active": self.active,
            "driver_task": getattr(task, "get_name", lambda: "")() if task else "",
            "driver_done": bool(task.done()) if task is not None else True,
            "schedule_engine": type(self.schedule_engine).__name__
            if self.schedule_engine is not None else "",
            "job_engine": type(self.job_engine).__name__ if self.job_engine is not None else "",
            "job_engine_owned": self.owns_job_engine,
            "retired_legacy": list(self.retired_legacy),
            "legacy_gate_held": self.legacy_gate_held,
            "started_at": self.started_at,
        }


def _value(services: Any, name: str) -> Any:
    if services is None:
        return None
    if isinstance(services, Mapping):
        return services.get(name)
    return getattr(services, name, None)


def _set_value(services: Any, name: str, value: Any) -> None:
    if services is None:
        return
    try:
        if isinstance(services, Mapping):
            services[name] = value  # type: ignore[index]
        else:
            setattr(services, name, value)
    except (AttributeError, TypeError, KeyError):
        log.warning("schedule.services_bind_failed", name=name)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _looks_like_legacy_scheduler(candidate: Any) -> bool:
    """Duck-typed legacy AtlasScheduler check (no import of the legacy module).

    The production path must not import APScheduler just to retire it.  Both
    ``list_tasks`` and ``stop`` are part of the legacy object's public face;
    ``_lease_token``/``dispatch_event`` distinguish it from an arbitrary
    service someone happened to call ``scheduler``.
    """
    if candidate is None:
        return False
    return (
        callable(getattr(candidate, "stop", None))
        and callable(getattr(candidate, "list_tasks", None))
        and (
            hasattr(candidate, "_lease_token")
            or hasattr(candidate, "_started")
            or callable(getattr(candidate, "dispatch_event", None))
        )
    )


async def retire_legacy_scheduler(
    services: Any = None,
    *,
    stop_timeout: float = DEFAULT_STOP_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Stop and unbind any running legacy ``AtlasScheduler``.

    Only *running* instances are stopped; an already-stopped object is still
    unbound so no request path can start writing a second schedule store.
    ``atlas.scheduler`` stays importable — migration helpers and embeds keep
    working — but the production startup path no longer adopts it.
    """
    records: list[dict[str, Any]] = []
    candidates: list[tuple[str, Any]] = [("services.scheduler", _value(services, "scheduler"))]
    try:
        import atlas.server as server_module

        candidates.append(("atlas.server.scheduler", getattr(server_module, "scheduler", None)))
    except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
        pass

    seen: set[int] = set()
    for source, candidate in candidates:
        if not _looks_like_legacy_scheduler(candidate):
            continue
        if id(candidate) not in seen:
            seen.add(id(candidate))
            started = bool(getattr(candidate, "_started", False))
            error = ""
            if started:
                try:
                    await asyncio.wait_for(
                        _maybe_await(candidate.stop()), timeout=max(0.1, float(stop_timeout)),
                    )
                except asyncio.TimeoutError:
                    error = "stop timeout"
                    log.warning("schedule.legacy_scheduler_stop_timeout", source=source)
                except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    log.warning("schedule.legacy_scheduler_stop_failed", source=source, error=error)
            records.append({"source": source, "started": started,
                            "stopped": started and not error, "error": error})
            log.info("schedule.legacy_scheduler_retired", source=source, started=started,
                     error=error)
        # Unbind every alias even when another name already stopped the same
        # object: a request must not reach the retired scheduler through
        # ``atlas.server.scheduler`` after ``services.scheduler`` was cleared.
        if source == "services.scheduler":
            _set_value(services, "scheduler", None)
        else:
            try:
                import atlas.server as server_module

                server_module.scheduler = None
            except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
                pass
    return records


async def _ensure_job_engine_started(job_engine: Any) -> tuple[Any, bool]:
    """Start *job_engine* when needed; returns ``(engine, started_here)``."""
    if job_engine is None:
        return None, False
    if bool(getattr(job_engine, "started", False)):
        return job_engine, False
    starter = getattr(job_engine, "start", None)
    if not callable(starter):
        return job_engine, False
    await _maybe_await(starter())
    return job_engine, bool(getattr(job_engine, "started", True))


async def start_scheduling_services(
    services: Any = None,
    *,
    schedule_engine: Any = None,
    job_engine: Any = None,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    retire_legacy: bool = True,
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
) -> SchedulingServicesHandle:
    """Start the one schedule driver and the job engine; idempotent.

    ``ScheduleEngine`` is resolved from ``services.schedule_engine`` (explicit
    argument wins).  A running legacy scheduler is stopped before the driver
    starts, so a configured-but-misguided legacy start cannot double-fire.
    Calling this twice with the same objects returns the same handle and never
    creates a second ``drive_schedule_engine`` task.
    """
    retire = bool(retire_legacy)
    interval = float(poll_interval_seconds)
    if interval <= 0:
        raise ValueError("poll_interval_seconds must be > 0")

    existing = _value(services, HANDLE_ATTRIBUTE)
    if isinstance(existing, SchedulingServicesHandle) and existing.active:
        same_engine = (
            schedule_engine is None
            or existing.schedule_engine is None
            or existing.schedule_engine is schedule_engine
        )
        if same_engine:
            log.info("schedule.lifecycle_already_started", driver=existing.status()["driver_task"])
            return existing
        await stop_scheduling_services(existing)

    resolved_engine = schedule_engine if schedule_engine is not None else _value(
        services, "schedule_engine",
    )
    resolved_jobs = job_engine if job_engine is not None else _value(services, "job_engine")

    retired: list[dict[str, Any]] = []
    legacy_gate_held = False
    if retire:
        retired = await retire_legacy_scheduler(
            services, stop_timeout=stop_timeout_seconds,
        )
        # Close the race with a deferred ``_start_scheduler`` component that
        # may run after this call: its ``AtlasScheduler.start()`` becomes a
        # logged no-op for as long as the ScheduleEngine lifecycle lives.  A
        # jobs-only lifecycle has no authority to defend, so it leaves the
        # legacy class alone.
        if resolved_engine is not None:
            try:
                from atlas.scheduler import retire_legacy_scheduler_start

                retire_legacy_scheduler_start()
                legacy_gate_held = True
            except (ImportError, OSError, RuntimeError, AttributeError):
                log.warning("schedule.legacy_start_gate_unavailable")

    job_engine, owns_jobs = await _ensure_job_engine_started(resolved_jobs)

    driver_task: asyncio.Task[None] | None = None
    stop_event: asyncio.Event | None = None
    if resolved_engine is not None:
        tick = getattr(resolved_engine, "tick", None)
        if not callable(tick):
            raise TypeError("schedule_engine must expose an async tick() method")
        stop_event = asyncio.Event()
        from atlas.automation.schedule_engine import drive_schedule_engine

        driver_task = asyncio.create_task(
            drive_schedule_engine(
                resolved_engine,
                poll_interval_seconds=interval,
                stop_event=stop_event,
            ),
            name=DRIVER_TASK_NAME,
        )

    handle = SchedulingServicesHandle(
        services=services,
        schedule_engine=resolved_engine,
        job_engine=job_engine,
        driver_task=driver_task,
        stop_event=stop_event,
        owns_job_engine=owns_jobs,
        retired_legacy=retired,
        legacy_gate_held=legacy_gate_held,
        poll_interval_seconds=interval,
        stop_timeout_seconds=stop_timeout_seconds,
    )
    _set_value(services, HANDLE_ATTRIBUTE, handle)
    log.info(
        "schedule.lifecycle_started",
        schedule_engine=type(resolved_engine).__name__ if resolved_engine else "",
        job_engine=type(job_engine).__name__ if job_engine else "",
        owns_job_engine=owns_jobs,
        retired_legacy=len(retired),
        configured_legacy="legacy" if any(row.get("started") for row in retired) else "none",
    )
    return handle


async def stop_scheduling_services(
    handle: SchedulingServicesHandle | None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Stop the driver and — when this lifecycle started it — the job engine.

    Idempotent: a second call reports the already stopped state.  Job records
    still running are settled ``cancelled`` by ``JobEngine.stop`` and the
    ledger is persisted before this returns.
    """
    if handle is None:
        return {"source": "scheduling_lifecycle", "started": False, "stopped": False}
    if handle.stopped:
        return handle.status()
    limit = float(timeout if timeout is not None else handle.stop_timeout_seconds)
    handle.stopped = True

    if handle.stop_event is not None:
        handle.stop_event.set()
    task = handle.driver_task
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max(0.1, limit))
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if handle.job_engine is not None and handle.owns_job_engine:
        stopper = getattr(handle.job_engine, "stop", None) or getattr(
            handle.job_engine, "shutdown", None,
        )
        if callable(stopper):
            try:
                await asyncio.wait_for(_maybe_await(stopper()), timeout=max(0.1, limit))
            except asyncio.TimeoutError:
                log.warning("schedule.job_engine_stop_timeout")
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                log.warning("schedule.job_engine_stop_failed", error=str(exc))

    current = _value(handle.services, HANDLE_ATTRIBUTE)
    if current is handle:
        _set_value(handle.services, HANDLE_ATTRIBUTE, None)
    if handle.legacy_gate_held:
        try:
            from atlas.scheduler import allow_legacy_scheduler_start

            allow_legacy_scheduler_start()
        except (ImportError, OSError, RuntimeError, AttributeError):
            pass
        handle.legacy_gate_held = False
    log.info("schedule.lifecycle_stopped", status=handle.status())
    return handle.status()


def scheduling_services_status(services: Any = None) -> dict[str, Any]:
    """Observability helper for health/diagnostics surfaces."""
    handle = _value(services, HANDLE_ATTRIBUTE)
    if isinstance(handle, SchedulingServicesHandle):
        return handle.status()
    engine = _value(services, "schedule_engine")
    return {
        "source": "scheduling_lifecycle",
        "started": False,
        "active": False,
        "schedule_engine": type(engine).__name__ if engine is not None else "",
        "job_engine": "",
        "retired_legacy": [],
    }


__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_STOP_TIMEOUT_SECONDS",
    "HANDLE_ATTRIBUTE",
    "SchedulingServicesHandle",
    "retire_legacy_scheduler",
    "scheduling_services_status",
    "start_scheduling_services",
    "stop_scheduling_services",
]