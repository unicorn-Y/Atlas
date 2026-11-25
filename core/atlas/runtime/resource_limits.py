"""Best-effort process resource-limit adjustments for long-lived Atlas services.

Two knobs, both configured under ``runtime`` in ``atlas.toml``:

* ``nofile_soft_limit`` - raise this process's ``RLIMIT_NOFILE`` soft limit (POSIX).
* ``malloc_arena_max`` - cap glibc's per-thread malloc arena count via
  ``mallopt(M_ARENA_MAX)`` (Linux/glibc).

Every adjustment is best effort: a missing ``resource`` module (Windows), a non-glibc
allocator, a denied ``setrlimit`` or a malformed config must never prevent a server from
starting. :func:`plan_resource_limits` is a pure function so the intent is testable on
platforms where the syscalls do not exist; :func:`apply_resource_limits` executes it and
reports exactly what happened and why anything was skipped.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

try:  # ``resource`` is POSIX-only.
    import resource as _resource
except (ImportError, ModuleNotFoundError):  # pragma: no cover - Windows only
    _resource = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_NOFILE_SOFT_LIMIT = 4096
DEFAULT_MALLOC_ARENA_MAX = 4
_M_ARENA_MAX = -8  # glibc <malloc.h> mallopt parameter
_MISSING = object()


@dataclass(frozen=True)
class ResourceLimitPlan:
    """What :func:`apply_resource_limits` intends to do, before touching the process."""

    nofile_target: int
    nofile_action: str  # "raise" | "keep" | "skip"
    nofile_reason: str
    malloc_arena_target: int
    malloc_arena_action: str  # "set" | "keep" | "skip"
    malloc_arena_reason: str
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResourceLimitReport:
    """Observed outcome; ``*_changed`` is True only when this call moved the value."""

    platform: str
    nofile_soft_limit: int | None
    nofile_hard_limit: int | None
    nofile_changed: bool
    nofile_reason: str
    malloc_arena_max: int | None
    malloc_arena_changed: bool
    malloc_arena_reason: str
    skipped: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "nofile_soft_limit": self.nofile_soft_limit,
            "nofile_hard_limit": self.nofile_hard_limit,
            "nofile_changed": self.nofile_changed,
            "nofile_reason": self.nofile_reason,
            "malloc_arena_max": self.malloc_arena_max,
            "malloc_arena_changed": self.malloc_arena_changed,
            "malloc_arena_reason": self.malloc_arena_reason,
            "skipped": list(self.skipped),
        }


def _runtime_int(config: Mapping[str, Any] | None, key: str, default: int) -> int | None:
    """Positive int ``runtime.<key>``, or ``None`` when the setting disables the knob.

    An explicit ``0``/``false``/``null`` disables; other non-int or negative values fall
    back to the default (fail open rather than misconfigure a server).
    """
    if config is not None:
        if not isinstance(config, Mapping):
            raw = getattr(config, "raw", None)
            config = raw if isinstance(raw, Mapping) else None
        runtime = config.get("runtime", _MISSING) if isinstance(config, Mapping) else _MISSING
    else:
        try:
            from atlas.config import get_config

            runtime = get_config().get("runtime", _MISSING)
        except Exception:  # noqa: BLE001 - config must never block startup
            return default
    if runtime is _MISSING:
        return default
    if not isinstance(runtime, Mapping):
        return None
    node = runtime.get(key, _MISSING)
    if node is _MISSING:
        return default
    if isinstance(node, bool) or not isinstance(node, int) or node <= 0:
        return None
    return node


def _glibc_malloc() -> Any | None:
    """This process's libc when it is glibc with ``mallopt``, else ``None``."""
    if sys.platform != "linux":
        return None
    try:
        libc = ctypes.CDLL(None)
    except (OSError, TypeError):
        return None
    return libc if hasattr(libc, "gnu_get_libc_version") and hasattr(libc, "mallopt") else None


def _resolve_resource_module(resource_module: Any) -> Any | None:
    if resource_module is _MISSING:
        return _resource
    return resource_module


def plan_resource_limits(
    *,
    nofile_soft_limit: int | None = None,
    malloc_arena_max: int | None = None,
    config: Mapping[str, Any] | None = None,
    resource_module: Any = _MISSING,
    libc: Any = _MISSING,
) -> ResourceLimitPlan:
    """Pure decision: targets, actions and reasons, with no side effects."""
    target_nofile = (
        nofile_soft_limit
        if nofile_soft_limit is not None
        else _runtime_int(config, "nofile_soft_limit", DEFAULT_NOFILE_SOFT_LIMIT)
    )
    target_arena = (
        malloc_arena_max
        if malloc_arena_max is not None
        else _runtime_int(config, "malloc_arena_max", DEFAULT_MALLOC_ARENA_MAX)
    )
    nofile_target = target_nofile or 0
    arena_target = target_arena or 0
    skipped: list[str] = []

    module = _resolve_resource_module(resource_module)
    if target_nofile is None:
        nofile_action, nofile_reason = "keep", "disabled by runtime.nofile_soft_limit"
    elif module is None:
        nofile_action, nofile_reason = "skip", "resource module unavailable on this platform"
    else:
        try:
            soft, hard = module.getrlimit(module.RLIMIT_NOFILE)
        except Exception as exc:  # noqa: BLE001 - read failure is a skip, never a crash
            nofile_action, nofile_reason = "skip", f"getrlimit failed: {type(exc).__name__}"
        else:
            infinity = getattr(module, "RLIM_INFINITY", object())
            if soft == infinity:
                nofile_action, nofile_reason = "keep", "soft limit is RLIM_INFINITY"
            elif soft >= target_nofile:
                nofile_action, nofile_reason = "keep", f"soft limit {soft} already >= target"
            else:
                new_soft = target_nofile if hard == infinity else min(target_nofile, hard)
                if new_soft <= soft:
                    nofile_action, nofile_reason = (
                        "keep",
                        f"hard limit {hard} does not allow more than {soft}",
                    )
                else:
                    nofile_action, nofile_reason = (
                        "raise",
                        f"soft limit {soft} -> {new_soft} (hard {hard})",
                    )
    if nofile_action == "skip":
        skipped.append("nofile_soft_limit")

    glibc = _glibc_malloc() if libc is _MISSING else libc
    if target_arena is None:
        arena_action, arena_reason = "keep", "disabled by runtime.malloc_arena_max"
    elif glibc is None:
        arena_action, arena_reason = "skip", "glibc mallopt unavailable on this platform"
    elif target_arena > 2**31 - 1:
        arena_action, arena_reason = "skip", "malloc_arena_max exceeds a C int"
    else:
        arena_action, arena_reason = "set", f"mallopt(M_ARENA_MAX, {target_arena})"
    if arena_action == "skip":
        skipped.append("malloc_arena_max")

    return ResourceLimitPlan(
        nofile_target=nofile_target,
        nofile_action=nofile_action,
        nofile_reason=nofile_reason,
        malloc_arena_target=arena_target,
        malloc_arena_action=arena_action,
        malloc_arena_reason=arena_reason,
        skipped=tuple(skipped),
    )


def _read_nofile(module: Any) -> tuple[int | None, int | None]:
    if module is None:
        return None, None
    try:
        soft, hard = module.getrlimit(module.RLIMIT_NOFILE)
    except Exception:  # noqa: BLE001
        return None, None
    infinity = getattr(module, "RLIM_INFINITY", object())
    return (None if soft == infinity else int(soft), None if hard == infinity else int(hard))


def apply_resource_limits(
    *,
    nofile_soft_limit: int | None = None,
    malloc_arena_max: int | None = None,
    config: Mapping[str, Any] | None = None,
    resource_module: Any = _MISSING,
    libc: Any = _MISSING,
) -> ResourceLimitReport:
    """Apply the plan; never raises and reports every skip with its reason."""
    module = _resolve_resource_module(resource_module)
    glibc = _glibc_malloc() if libc is _MISSING else libc
    plan = plan_resource_limits(
        nofile_soft_limit=nofile_soft_limit,
        malloc_arena_max=malloc_arena_max,
        config=config,
        resource_module=module if resource_module is not _MISSING else _MISSING,
        libc=glibc,
    )
    nofile_changed = False
    nofile_reason = plan.nofile_reason
    if plan.nofile_action == "raise" and module is not None:
        try:
            _soft, hard = module.getrlimit(module.RLIMIT_NOFILE)
            infinity = getattr(module, "RLIM_INFINITY", object())
            new_soft = plan.nofile_target if hard == infinity else min(
                plan.nofile_target, hard
            )
            module.setrlimit(module.RLIMIT_NOFILE, (new_soft, hard))
            nofile_changed = True
        except Exception as exc:  # noqa: BLE001 - denied limits must not block startup
            nofile_reason = f"setrlimit failed: {type(exc).__name__}: {exc}"
            logger.debug("Could not raise RLIMIT_NOFILE: %s", exc)

    arena_changed = False
    arena_reason = plan.malloc_arena_reason
    arena_value: int | None = None
    if plan.malloc_arena_action == "set" and glibc is not None:
        try:
            arena_changed = bool(glibc.mallopt(_M_ARENA_MAX, plan.malloc_arena_target))
            if not arena_changed:
                arena_reason = "mallopt reported refusal"
        except Exception as exc:  # noqa: BLE001
            arena_reason = f"mallopt failed: {type(exc).__name__}: {exc}"
            logger.debug("Could not cap malloc arenas: %s", exc)
    if arena_changed:
        arena_value = plan.malloc_arena_target

    soft, hard = _read_nofile(module)
    return ResourceLimitReport(
        platform=sys.platform,
        nofile_soft_limit=soft,
        nofile_hard_limit=hard,
        nofile_changed=nofile_changed,
        nofile_reason=nofile_reason,
        malloc_arena_max=arena_value,
        malloc_arena_changed=arena_changed,
        malloc_arena_reason=arena_reason,
        skipped=plan.skipped,
    )


def current_limits(*, resource_module: Any = _MISSING) -> dict[str, Any]:
    """Read back what the process currently holds (``None`` where the platform lacks it)."""
    module = _resolve_resource_module(resource_module)
    soft, hard = _read_nofile(module)
    glibc = _glibc_malloc()
    return {
        "platform": sys.platform,
        "resource_available": module is not None,
        "glibc_malloc_available": glibc is not None,
        "nofile_soft_limit": soft,
        "nofile_hard_limit": hard,
        "process_id": os.getpid(),
    }


__all__ = [
    "DEFAULT_MALLOC_ARENA_MAX",
    "DEFAULT_NOFILE_SOFT_LIMIT",
    "ResourceLimitPlan",
    "ResourceLimitReport",
    "apply_resource_limits",
    "current_limits",
    "plan_resource_limits",
]
