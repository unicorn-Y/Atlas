"""Rate-limited heap release for long-lived Atlas processes.

Reference counting returns most freed memory immediately; reference cycles need a full
collection, which walks the whole shared heap with the GIL held. On a busy long-lived
process that pauses every thread, so the busy path only asks the allocator to return
pages that are already free (``collect=False``) and the full collection runs once per
quiet period in :func:`trim_memory_when_idle`.

On Linux/glibc, ``malloc_trim(0)`` hands free pages back to the OS. Every other platform
still runs the rate-limited collection, but the page release is glibc-only and the
function honestly reports ``False`` for it.

Configuration lives under ``runtime.mem_trim`` in ``atlas.toml``:

* ``enabled`` - master switch (default ``True``)
* ``cooldown_seconds`` - minimum gap between collections (default ``60``)
* ``force_floor_seconds`` - floor even a forced trim honours (default ``5``)
"""

from __future__ import annotations

import ctypes
import gc
import logging
import platform
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECONDS = 60.0
# A forced trim is an emergency path (agent-cache pressure). Delegate batches close N
# children back-to-back in the same process, and without a floor they stack N+1 full
# collections. Five seconds coalesces the burst while keeping the final trim effective.
DEFAULT_FORCE_FLOOR_SECONDS = 5.0
IDLE_COLLECT_AFTER_SECONDS = 300.0

_trim_lock = threading.Lock()
_idle_lock = threading.Lock()
_last_trim_monotonic = 0.0
_last_alloc_trim_monotonic = 0.0
_idle_collected_for: float | None = None
_agent_closed_since_idle_collect = False
_probe_done = False
_malloc_trim: Callable[[int], int] | None = None
_last_activity_monotonic = time.monotonic()

_ALLOCATOR_UNSET = object()


def _now(clock: Callable[[], float] | None) -> float:
    return float(clock() if clock is not None else time.monotonic())


def _runtime_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """``runtime.mem_trim`` from an injected mapping or the loaded Atlas config."""
    if config is not None:
        if not isinstance(config, Mapping):
            raw = getattr(config, "raw", None)
            if not isinstance(raw, Mapping):
                return {}
            config = raw
        node: Any = config
        for key in ("runtime", "mem_trim"):
            if not isinstance(node, Mapping):
                return {}
            node = node.get(key, {})
        return dict(node) if isinstance(node, Mapping) else {}
    try:
        from atlas.config import get_config

        runtime = get_config().get("runtime", {})
        section = runtime.get("mem_trim", {}) if isinstance(runtime, Mapping) else {}
        return dict(section) if isinstance(section, Mapping) else {}
    except Exception:  # noqa: BLE001 - the trim path must not depend on config import
        return {}


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _settings(config: Mapping[str, Any] | None) -> tuple[bool, float, float]:
    section = _runtime_settings(config)
    enabled = section.get("enabled", True)
    if not isinstance(enabled, bool):
        enabled = True
    return (
        enabled,
        _coerce_float(section.get("cooldown_seconds"), DEFAULT_COOLDOWN_SECONDS),
        _coerce_float(section.get("force_floor_seconds"), DEFAULT_FORCE_FLOOR_SECONDS),
    )


def _read_proc_status() -> str | None:
    if sys.platform != "linux":
        return None
    try:
        return Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None


def collect_memory_snapshot(history_bytes: int | None = None) -> dict[str, int | None]:
    """Lightweight process-memory telemetry; RSS fields are Linux best effort, psutil-free."""
    snapshot: dict[str, int | None] = {
        "rss_kib": None,
        "rss_anon_kib": None,
        "thread_count": threading.active_count(),
    }
    status = _read_proc_status()
    if status:
        for line in status.splitlines():
            key, separator, raw_value = line.partition(":")
            if not separator or key not in {"VmRSS", "RssAnon"}:
                continue
            value = raw_value.strip().split(maxsplit=1)
            if value and value[0].isdigit():
                snapshot["rss_kib" if key == "VmRSS" else "rss_anon_kib"] = int(value[0])
    if isinstance(history_bytes, int) and history_bytes >= 0:
        snapshot["history_bytes"] = history_bytes
    return snapshot


def _probe_malloc_trim() -> Callable[[int], int] | None:
    """Resolve glibc's ``malloc_trim`` once; ``None`` on musl, macOS and Windows."""
    global _malloc_trim, _probe_done
    if _probe_done:
        return _malloc_trim
    _probe_done = True
    if sys.platform != "linux":
        return None
    try:
        if platform.libc_ver()[0].lower() != "glibc":
            return None
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        _malloc_trim = trim
    except Exception as exc:  # noqa: BLE001 - unsupported allocators are a normal outcome
        logger.debug("malloc_trim unavailable: %s", exc)
    return _malloc_trim


def trim_memory(
    *,
    force: bool = False,
    reason: str = "",
    cooldown_seconds: float | None = None,
    collect: bool = True,
    clock: Callable[[], float] | None = None,
    config: Mapping[str, Any] | None = None,
    allocator: Callable[[], bool] | object = _ALLOCATOR_UNSET,
) -> bool:
    """Collect cycles and ask glibc to release free heap pages.

    Returns ``True`` only when ``malloc_trim(0)`` ran and reported success. Unsupported
    allocators, the kill switch, cooldown suppression and every runtime error return
    ``False`` without changing the caller's behaviour.

    ``collect=False`` skips the full collection and only asks the allocator to return
    already-free pages: that is the shape every busy path uses. Cycle collection is
    allocator-independent, so a full collection still happens on non-glibc platforms;
    only the page release is lost there.
    """
    try:
        enabled, configured_cooldown, force_floor = _settings(config)
    except Exception:  # noqa: BLE001 - a broken config must not disturb the caller
        return False
    if not enabled:
        return False

    global _last_trim_monotonic, _last_alloc_trim_monotonic
    with _trim_lock:
        injected = allocator is not _ALLOCATOR_UNSET
        trim = _probe_malloc_trim() if not injected else allocator
        try:
            now = _now(clock)
        except Exception:  # noqa: BLE001 - an injected clock must not break the caller
            return False
        cooldown = configured_cooldown if cooldown_seconds is None else _coerce_float(
            cooldown_seconds, configured_cooldown
        )
        last = _last_trim_monotonic if collect else max(
            _last_trim_monotonic, _last_alloc_trim_monotonic
        )
        if last and now - last < (force_floor if force else cooldown):
            return False
        # Stamp the attempt before touching libc: a repeatedly failing allocator must
        # not turn every turn boundary into an expensive full collection.
        _last_alloc_trim_monotonic = now
        if collect:
            _last_trim_monotonic = now
        try:
            started = time.perf_counter()
            if collect:
                gc.collect()
            if trim is None:
                return False
            released = bool(trim()) if injected else bool(trim(0))
            logger.debug(
                "memory trim: reason=%s malloc_trim=%s collected=%s duration_ms=%.1f",
                reason or "cleanup",
                released,
                collect,
                (time.perf_counter() - started) * 1000,
            )
            return released
        except Exception as exc:  # noqa: BLE001 - a trim must never disturb its caller
            logger.warning(
                "memory trim failed after %s: %s: %s",
                reason or "cleanup",
                type(exc).__name__,
                exc,
            )
            return False


def mark_activity(clock: Callable[[], float] | None = None) -> None:
    """Record that this process did work; the idle lane measures quiet from here."""
    global _last_activity_monotonic
    _last_activity_monotonic = _now(clock)


def _default_quiet_state(clock: Callable[[], float] | None = None) -> tuple[float, float | None]:
    now = _now(clock)
    return max(0.0, now - _last_activity_monotonic), _last_activity_monotonic


def note_agent_closed() -> None:
    """A closed agent may leave reference cycles: re-arm the idle collection.

    Reference counting cannot reclaim cycles, so without this a process that closes an
    agent inside an already-covered quiet period would keep those cycles forever.
    """
    global _agent_closed_since_idle_collect
    _agent_closed_since_idle_collect = True


def trim_memory_when_idle(
    *,
    reason: str,
    quiet_state_provider: Callable[[], tuple[float, float | None]] | None = None,
    idle_after: float = IDLE_COLLECT_AFTER_SECONDS,
    clock: Callable[[], float] | None = None,
    config: Mapping[str, Any] | None = None,
    allocator: Callable[[], bool] | object = _ALLOCATOR_UNSET,
) -> bool:
    """Allocator-only trim, plus ONE full collection per quiet period.

    ``quiet_state_provider`` returns ``(quiet_for, quiet_since)``; ``quiet_since`` is the
    stamp of the quiet period, so a new period (or an agent close inside the current
    one) earns one more full collection. The default provider measures from the last
    :func:`mark_activity` call.
    """
    global _idle_collected_for, _agent_closed_since_idle_collect
    provider = quiet_state_provider or _default_quiet_state
    quiet_for, quiet_since = provider()
    due = False
    if quiet_since is not None and quiet_for >= idle_after:
        with _idle_lock:
            due = quiet_since != _idle_collected_for or _agent_closed_since_idle_collect
            if due:
                _idle_collected_for = quiet_since
                _agent_closed_since_idle_collect = False
    try:
        enabled = _settings(config)[0]
    except Exception:  # noqa: BLE001 - a broken config must not disturb the caller
        return False
    if not due or not enabled:
        return trim_memory(
            reason=reason, collect=False, clock=clock, config=config, allocator=allocator
        )
    try:
        started = time.perf_counter()
        unreachable = gc.collect()
        logger.info(
            "idle full collection: reason=%s quiet_s=%d unreachable=%d duration_ms=%.1f",
            reason,
            quiet_for,
            unreachable,
            (time.perf_counter() - started) * 1000,
        )
    except Exception as exc:  # noqa: BLE001 - idle housekeeping is fail-open
        logger.warning("idle full collection failed: %s: %s", type(exc).__name__, exc)
    return trim_memory(
        force=True,
        reason=f"{reason} after idle collection",
        collect=False,
        clock=clock,
        config=config,
        allocator=allocator,
    )


def _reset_state_for_tests() -> None:
    """Restore module state between tests (stamps, probe cache, idle bookkeeping)."""
    global _last_trim_monotonic, _last_alloc_trim_monotonic, _idle_collected_for
    global _agent_closed_since_idle_collect, _probe_done, _malloc_trim, _last_activity_monotonic
    with _trim_lock:
        _last_trim_monotonic = 0.0
        _last_alloc_trim_monotonic = 0.0
        _probe_done = False
        _malloc_trim = None
    with _idle_lock:
        _idle_collected_for = None
        _agent_closed_since_idle_collect = False
    _last_activity_monotonic = time.monotonic()


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_FORCE_FLOOR_SECONDS",
    "IDLE_COLLECT_AFTER_SECONDS",
    "collect_memory_snapshot",
    "mark_activity",
    "note_agent_closed",
    "trim_memory",
    "trim_memory_when_idle",
]
