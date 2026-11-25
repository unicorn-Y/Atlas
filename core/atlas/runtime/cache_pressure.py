"""Memory-pressure bounds for Atlas' per-conversation agent cache.

Each cached session agent pins its live transcript (tens of MB on a tool-heavy
session).  The runtime's LRU cap counts *entries*, not bytes, and the idle TTL
defers eviction for busy sessions, so neither sees actual memory use.  This
module supplies the missing signal: a budget derived from the cgroup memory
limit and an LRU planning pass that sheds the least-recently-used evictable
sessions until the measured usage fits.

The module is pure apart from reading cgroup files, opening git-free sysconf
state, and the caller-supplied ``close`` callback.  It deliberately does not
import ``atlas.engine.atlas_runtime``: the runtime imports this module, and the
dependency must stay one-way.

Safety posture:

* No readable cgroup limit (including every non-Linux host) disables pressure
  eviction outright.  A pass with ``enabled=False`` never evicts and never
  calls ``close``.
* Active sessions are filtered before planning and are never evicted.
* Only *measured* bytes count toward the budget.  An entry whose size cannot be
  measured (``0`` bytes) is skipped as an eviction candidate: shedding it would
  remove a warm agent without reducing the measured shortfall, which is exactly
  the "false benefit" eviction this module must not perform.  ``max_evictions``
  is therefore a cap, not a quota, and a pass may legitimately evict nothing.
* Sessions are shed in ``last_used`` order; the hottest ``protect_recent``
  entries are kept even when the budget is still exceeded (their prompt cache
  is worth more than the memory they pin).

Config lives under ``agent.agent_cache.*``; the existing ``agent.agent_cache_size``
and ``agent.agent_cache_idle_seconds`` keys keep their current meaning and are
not reinterpreted here.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Shed well under the limit: once cgroup ``memory.high`` throttling kicks in
# (swap full) a graceful shutdown cannot finish inside a supervisor's stop
# timeout.
_AUTO_BUDGET_FRACTION = 0.65
# Below this an auto-derived budget is noise: small containers would evict every
# pass and never keep a warm prompt prefix.  An explicit operator value bypasses
# the floor.
_AUTO_BUDGET_FLOOR_MB = 512
_DEFAULT_MAX_EVICTIONS_PER_PASS = 16
# Never shed the hottest sessions: their prompt cache is worth the most, and
# evicting them just moves the cost to the next turn.
_DEFAULT_PROTECT_RECENT = 8
_BYTES_PER_MB = 1024 * 1024
_DEFAULT_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_OFF_WORDS = frozenset({"", "off", "none", "false", "disabled"})

__all__ = [
    "AgentCacheBounds",
    "PressureSweep",
    "cgroup_memory_limit_bytes",
    "entry_size_bytes",
    "load_agent_cache_bounds",
    "plan_cache_eviction",
    "resolve_memory_high_mb",
    "sweep_agent_cache",
]


@dataclass(frozen=True)
class AgentCacheBounds:
    """Operator-facing cache bounds.

    ``max_size`` and ``idle_ttl_secs`` are ``None`` when unset, so callers keep
    their existing defaults (``agent.agent_cache_size`` and
    ``agent.agent_cache_idle_seconds``).  ``memory_high_mb`` is the absolute
    pressure budget in MB; ``None`` means pressure eviction is off.
    """

    max_size: int | None = None
    idle_ttl_secs: float | None = None
    memory_high_mb: int | None = None
    max_evictions_per_pass: int = _DEFAULT_MAX_EVICTIONS_PER_PASS
    protect_recent: int = _DEFAULT_PROTECT_RECENT


@dataclass(frozen=True)
class PressureSweep:
    """Outcome of one pressure pass.

    ``disabled_reason`` is non-empty exactly when the pass did no work because
    no usable budget was available.  ``evicted`` preserves LRU order.
    """

    enabled: bool
    disabled_reason: str | None = None
    budget_bytes: int | None = None
    resident_bytes: int = 0
    evicted: tuple[str, ...] = ()
    evicted_bytes: int = 0
    remaining: int = 0


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _positive_int(value: Any) -> int | None:
    """``int(value)`` for a positive number, rejecting bools and junk."""
    if _is_int(value):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        parsed = int(text)
        return parsed if parsed > 0 else None
    return None


def _positive_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _safe_len(value: Any) -> int:
    try:
        return len(value)
    except TypeError:
        return 0


# ---------------------------------------------------------------------------
# cgroup discovery
# ---------------------------------------------------------------------------


def _own_cgroup_path() -> str | None:
    """cgroup v2 path for this process from ``/proc/self/cgroup``, if any."""
    try:
        text = _PROC_SELF_CGROUP.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^0::(.+)$", text, re.MULTILINE)
    if match is None:
        return None
    path = match.group(1).strip()
    return path or None


def _own_cgroup_dir(root: Path, own_cgroup: str | None) -> Path | None:
    """Resolve an absolute cgroup path under ``root`` without escaping it."""
    if not own_cgroup:
        return None
    relative = Path(str(own_cgroup).strip().lstrip("/"))
    if not relative.parts or any(part in {"..", "."} for part in relative.parts):
        return None
    return root / relative


def _finite_limit(path: Path) -> int | None:
    """A cgroup limit file's value when it is a real cap.

    ``max``, empty files, unreadable paths, and the cgroup v1 near-2^63
    sentinel all mean "unlimited" and resolve to ``None``.
    """
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    if not raw or not raw.isdigit():
        return None
    try:
        limit = int(raw)
    except ValueError:  # pragma: no cover - guarded by isdigit
        return None
    return limit if 0 < limit < (1 << 62) else None


def cgroup_memory_limit_bytes(
    cgroup_root: Path | str = _DEFAULT_CGROUP_ROOT,
    own_cgroup: str | None = None,
) -> int | None:
    """Memory limit this process runs under, if a cgroup actually caps it.

    Order matches the kernel's precedence: cgroup v2 ``memory.high`` (the
    throttling point) before ``memory.max``, then the v1
    ``memory.limit_in_bytes``.  The process's own cgroup is probed before the
    root cgroup, because a systemd unit's ``MemoryHigh=``/``MemoryMax=`` lands
    on the unit path while the root usually reads ``max``.

    ``None`` means unlimited or unknown: unreadable file, empty value, ``max``,
    or the v1 near-2^63 sentinel.  On non-Linux hosts the real
    ``/sys/fs/cgroup`` tree is never probed; an explicitly supplied
    ``cgroup_root`` (tests, diagnostics, alternate mounts) is read as given.
    """
    root = Path(cgroup_root)
    try:
        if root == _DEFAULT_CGROUP_ROOT and sys.platform != "linux":
            return None
    except (OSError, ValueError):
        return None

    own = own_cgroup if own_cgroup is not None else _own_cgroup_path()
    candidates: list[Path] = []
    own_dir = _own_cgroup_dir(root, own)
    if own_dir is not None:
        candidates.extend((own_dir / "memory.high", own_dir / "memory.max"))
    candidates.extend((root / "memory.high", root / "memory.max"))
    candidates.append(root / "memory" / "memory.limit_in_bytes")

    for candidate in candidates:
        limit = _finite_limit(candidate)
        if limit is not None:
            return limit
    return None


def _auto_budget(
    cgroup_root: Path | str | None, own_cgroup: str | None,
) -> tuple[int | None, str | None]:
    root = cgroup_root if cgroup_root is not None else _DEFAULT_CGROUP_ROOT
    limit = cgroup_memory_limit_bytes(cgroup_root=root, own_cgroup=own_cgroup)
    if limit is None:
        return None, "no readable cgroup memory limit; pressure eviction disabled"
    budget = int(limit * _AUTO_BUDGET_FRACTION / _BYTES_PER_MB)
    if budget < _AUTO_BUDGET_FLOOR_MB:
        return None, (
            f"cgroup-derived budget {budget}MB is below the "
            f"{_AUTO_BUDGET_FLOOR_MB}MB floor; pressure eviction disabled"
        )
    return budget, None


def _resolve_budget(
    setting: Any,
    cgroup_root: Path | str | None,
    own_cgroup: str | None = None,
) -> tuple[int | None, str | None]:
    """``(budget_mb, disabled_reason)`` for one ``memory_high_mb`` setting."""
    if setting is None or setting is False:
        return None, "memory pressure eviction is disabled by configuration"
    if setting is True:
        return _auto_budget(cgroup_root, own_cgroup)
    if isinstance(setting, str):
        normalized = setting.strip().lower()
        if normalized in _OFF_WORDS:
            return None, "memory pressure eviction is disabled by configuration"
        if normalized == "auto":
            return _auto_budget(cgroup_root, own_cgroup)
        value = _positive_int(normalized)
        if value is None:
            return None, "memory_high_mb is not a positive number; pressure eviction disabled"
        return value, None
    value = _positive_int(setting)
    if value is None:
        return None, "memory_high_mb is not a positive number; pressure eviction disabled"
    return value, None


def resolve_memory_high_mb(
    setting: Any,
    *,
    cgroup_root: Path | str | None = None,
    own_cgroup: str | None = None,
) -> int | None:
    """Absolute MB budget for a ``memory_high_mb`` value.

    ``"auto"`` (and ``True``) derives ``0.65 x cgroup limit``; a positive number
    is literal; ``""``/``off``/``none``/``false``/``disabled``/``False``/``None``
    disable the pass.  Auto budgets below the 512MB floor are treated as noise
    and disable the pass rather than evicting on every sweep.
    """
    return _resolve_budget(setting, cgroup_root, own_cgroup)[0]


# ---------------------------------------------------------------------------
# bounds loading
# ---------------------------------------------------------------------------


def _agent_cache_setting(
    config_get: Callable[[str, Any], Any] | None, name: str, default: Any,
) -> Any:
    dotted = f"agent.agent_cache.{name}"
    if config_get is None:
        try:
            from atlas.config import get_config

            return get_config().get(dotted, default)
        except Exception:  # noqa: BLE001 - config must never break a sweep
            logger.debug("agent cache setting unavailable: %s", dotted, exc_info=True)
            return default
    try:
        return config_get(dotted, default)
    except Exception:  # noqa: BLE001 - injected getter is untrusted
        logger.debug("agent cache setting getter failed: %s", dotted, exc_info=True)
        return default


def _parse_protect_recent(value: Any) -> int:
    """``protect_recent`` parser: ``0`` is meaningful ("shed anything")."""
    parsed = _positive_int(value)
    if parsed is None and _is_int(value) and value == 0:
        return 0
    return _DEFAULT_PROTECT_RECENT if parsed is None else parsed


def load_agent_cache_bounds(
    config_get: Callable[[str, Any], Any] | None = None,
    *,
    cgroup_root: Path | str | None = None,
    own_cgroup: str | None = None,
) -> AgentCacheBounds:
    """Read ``agent.agent_cache`` bounds.

    Only the new namespaced keys are read.  The legacy
    ``agent.agent_cache_size``/``agent.agent_cache_idle_seconds`` keys keep
    their existing runtime semantics and are intentionally not mirrored here.
    ``cgroup_root``/``own_cgroup`` are test and diagnostics seams for resolving
    ``memory_high_mb = "auto"`` against a specific cgroup tree.
    """
    memory_setting = _agent_cache_setting(config_get, "memory_high_mb", "auto")
    budget_mb, _ = _resolve_budget(memory_setting, cgroup_root, own_cgroup)
    return AgentCacheBounds(
        max_size=_positive_int(_agent_cache_setting(config_get, "max_size", None)),
        idle_ttl_secs=_positive_float(_agent_cache_setting(config_get, "idle_ttl_secs", None)),
        memory_high_mb=budget_mb,
        max_evictions_per_pass=(
            _positive_int(_agent_cache_setting(config_get, "max_evictions_per_pass", None))
            or _DEFAULT_MAX_EVICTIONS_PER_PASS
        ),
        protect_recent=_parse_protect_recent(
            _agent_cache_setting(config_get, "protect_recent", _DEFAULT_PROTECT_RECENT),
        ),
    )


# ---------------------------------------------------------------------------
# size estimation and LRU planning
# ---------------------------------------------------------------------------


def _entry_field(entry: Any, name: str) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(name)
    return getattr(entry, name, None)


def entry_size_bytes(entry: Any) -> int:
    """Best-effort resident size of one cache entry.

    ``entry["size_bytes"]`` wins when present.  Otherwise the attached agent's
    ``messages``/``_session_messages``/``transcript`` sequence is serialized as
    a rough UTF-8 JSON length, which over-counts structure but is stable and
    dependency-free.  Anything unmeasurable is ``0``; a zero-size entry is never
    selected by :func:`plan_cache_eviction` because shedding it would not move
    the measured budget.
    """
    declared = _entry_field(entry, "size_bytes")
    if _is_int(declared) and declared >= 0:
        return declared
    agent = _entry_field(entry, "agent")
    for attribute in ("messages", "_session_messages", "transcript", "history"):
        value = getattr(agent, attribute, None)
        if isinstance(value, (list, tuple, dict)) and value:
            try:
                return len(json.dumps(value, default=str, ensure_ascii=False).encode("utf-8"))
            except (TypeError, ValueError):
                return 0
    return 0


def _last_used(entry: Any, default: float) -> float:
    value = _entry_field(entry, "last_used")
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _ordered_lru(
    entries: Mapping[str, Any] | Iterable[tuple[str, Any]],
    *,
    fallback: float = float("inf"),
) -> list[tuple[str, Any]]:
    if isinstance(entries, Mapping):
        items = list(entries.items())
    else:
        items = list(entries)
    return sorted(items, key=lambda item: (_last_used(item[1], fallback), str(item[0])))


def plan_cache_eviction(
    entries: Mapping[str, Any] | Iterable[tuple[str, Any]],
    *,
    resident_bytes: int,
    budget_bytes: int,
    max_evictions: int,
    protect_recent: int = 0,
) -> list[str]:
    """Pick keys to shed, least-recently-used first.

    ``entries`` may be the runtime's ``dict`` or any ``(key, entry)`` iterable.
    Ordering is by ``last_used`` ascending; entries without a usable timestamp
    sort as most recent (fail-safe: unknown age is not treated as stale).

    The hottest ``protect_recent`` entries are kept.  ``max_evictions`` caps a
    single pass.  Selection stops as soon as the *measured* bytes of the
    selected entries cover the shortfall; entries measuring ``0`` bytes are
    skipped because evicting them cannot reduce measured usage.  Consequently a
    pass may return fewer than ``max_evictions`` keys, including none at all.
    """
    ordered = _ordered_lru(entries)
    if not ordered:
        return []
    try:
        cap = int(max_evictions)
        resident = int(resident_bytes)
        budget = int(budget_bytes)
        protect = max(0, int(protect_recent))
    except (TypeError, ValueError):
        return []
    if cap <= 0 or resident <= budget:
        return []
    if protect:
        ordered = ordered[:-protect] if protect < len(ordered) else []
    plan: list[str] = []
    remaining = resident
    for key, entry in ordered:
        if len(plan) >= cap or remaining <= budget:
            break
        size = entry_size_bytes(entry)
        if size <= 0:
            continue
        plan.append(key)
        remaining -= size
    return plan


# ---------------------------------------------------------------------------
# sweep
# ---------------------------------------------------------------------------


def _entry_agent(entry: Any) -> Any:
    return _entry_field(entry, "agent")


def _sweep_impl(
    cache: MutableMapping[str, Any],
    *,
    close: Callable[[Any], Any],
    active: Iterable[str],
    config_get: Callable[[str, Any], Any] | None,
    now: float | None,
    rss_bytes: int | None,
    cgroup_root: Path | str | None,
) -> PressureSweep:
    total = _safe_len(cache)
    memory_setting = _agent_cache_setting(config_get, "memory_high_mb", "auto")
    budget_mb, reason = _resolve_budget(memory_setting, cgroup_root)
    if budget_mb is None:
        return PressureSweep(
            enabled=False,
            disabled_reason=reason or "memory pressure eviction is disabled",
            resident_bytes=max(0, int(rss_bytes)) if rss_bytes is not None else 0,
            remaining=total,
        )

    budget_bytes = budget_mb * _BYTES_PER_MB
    active_keys = {str(key) for key in (active or ())}
    candidates = {
        key: entry for key, entry in list(cache.items()) if str(key) not in active_keys
    }
    estimated = {key: entry_size_bytes(entry) for key, entry in candidates.items()}
    if rss_bytes is not None:
        resident = max(0, int(rss_bytes))
    else:
        resident = sum(estimated.values())

    max_evictions = (
        _positive_int(_agent_cache_setting(config_get, "max_evictions_per_pass", None))
        or _DEFAULT_MAX_EVICTIONS_PER_PASS
    )
    protect_recent = _parse_protect_recent(
        _agent_cache_setting(config_get, "protect_recent", _DEFAULT_PROTECT_RECENT),
    )
    fallback = time.monotonic() if now is None else float(now)
    ordered = _ordered_lru(candidates, fallback=fallback)
    plan = plan_cache_eviction(
        ordered,
        resident_bytes=resident,
        budget_bytes=budget_bytes,
        max_evictions=max_evictions,
        protect_recent=protect_recent,
    )

    evicted: list[str] = []
    evicted_bytes = 0
    for key in plan:
        entry = cache.pop(key, None)
        if entry is None:
            continue
        evicted.append(key)
        evicted_bytes += estimated.get(key, entry_size_bytes(entry))
        try:
            close(_entry_agent(entry))
        except Exception:  # noqa: BLE001 - one failed close must not stop the pass
            logger.warning("closing an evicted cached agent failed", exc_info=True)

    return PressureSweep(
        enabled=True,
        budget_bytes=budget_bytes,
        resident_bytes=resident,
        evicted=tuple(evicted),
        evicted_bytes=evicted_bytes,
        remaining=_safe_len(cache),
    )


def sweep_agent_cache(
    cache: MutableMapping[str, Any],
    *,
    close: Callable[[Any], Any],
    active: Iterable[str] = (),
    config_get: Callable[[str, Any], Any] | None = None,
    now: float | None = None,
    rss_bytes: int | None = None,
    cgroup_root: Path | str | None = None,
) -> PressureSweep:
    """Shed LRU agents from ``cache`` until measured usage fits the budget.

    ``cache`` is mutated in place (evicted keys are popped) and ``close(agent)``
    is invoked for each eviction.  ``close`` must be non-blocking: the Atlas
    runtime passes ``_close_agent_background``, which schedules the real close
    off the event loop.  ``active`` holds conversation ids with a turn in
    flight; they are never evicted.  ``rss_bytes`` lets the caller supply a
    process-level measurement (for example ``read_anon_rss_mb() * 1024**2``);
    otherwise the sum of :func:`entry_size_bytes` is used.  ``now`` is the
    fallback timestamp for entries without a usable ``last_used``.

    Returns a :class:`PressureSweep`; a disabled pass has a non-empty
    ``disabled_reason``, evicts nothing, and never calls ``close``.  Any
    unexpected failure is swallowed into a disabled result so a maintenance
    pass can never break a turn.
    """
    try:
        return _sweep_impl(
            cache,
            close=close,
            active=active,
            config_get=config_get,
            now=now,
            rss_bytes=rss_bytes,
            cgroup_root=cgroup_root,
        )
    except Exception as exc:  # noqa: BLE001 - pressure maintenance is best-effort
        logger.warning("agent cache pressure sweep failed", exc_info=True)
        return PressureSweep(
            enabled=False,
            disabled_reason=f"pressure sweep failed: {type(exc).__name__}",
            remaining=_safe_len(cache),
        )
