"""HPACK-17: cgroup-aware memory-pressure sweeps for the agent cache.

Every cgroup fixture below is a real temporary directory tree with real
``memory.high``/``memory.max``/``memory.limit_in_bytes`` files; every sweep
uses a real dict and a real ``close`` callback that records invocation order.
No production behaviour is mocked.
"""

from __future__ import annotations

import sys

import pytest

from atlas.runtime.cache_pressure import (
    AgentCacheBounds,
    PressureSweep,
    cgroup_memory_limit_bytes,
    entry_size_bytes,
    load_agent_cache_bounds,
    plan_cache_eviction,
    resolve_memory_high_mb,
    sweep_agent_cache,
)

pytestmark = pytest.mark.unit

MB = 1024 * 1024


class _Agent:
    def __init__(self, name: str = "agent", messages: list | None = None) -> None:
        self.name = name
        self.messages = messages if messages is not None else []


def _write(path, value: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def _entry(last_used: float, *, size: int | None = None, agent: _Agent | None = None) -> dict:
    entry = {"agent": agent or _Agent(), "last_used": last_used}
    if size is not None:
        entry["size_bytes"] = size
    return entry


def _getter(**overrides):
    settings = {
        "memory_high_mb": "auto",
        "max_evictions_per_pass": 16,
        "protect_recent": 8,
    }
    settings.update(overrides)

    def get(dotted: str, default=None):
        return settings.get(dotted.rsplit(".", 1)[-1], default)

    return get


# --- cgroup discovery -------------------------------------------------------
def test_cgroup_v2_own_limit_precedes_root_and_v1(tmp_path):
    root = tmp_path / "cgroup"
    _write(root / "memory.high", str(3 * 1024 * MB))
    _write(root / "memory.max", str(4 * 1024 * MB))
    _write(root / "memory" / "memory.limit_in_bytes", str(6 * 1024 * MB))
    own = root / "atlas.slice" / "atlas.service"
    _write(own / "memory.high", str(1 * 1024 * MB))
    _write(own / "memory.max", str(2 * 1024 * MB))

    assert cgroup_memory_limit_bytes(root, own_cgroup="/atlas.slice/atlas.service") == 1024 * MB
    # Without an own-cgroup hit the root v2 files win, and v2 still wins over v1.
    assert cgroup_memory_limit_bytes(root) == 3 * 1024 * MB

    v1_only = tmp_path / "cgroup-v1"
    _write(v1_only / "memory" / "memory.limit_in_bytes", str(5 * 1024 * MB))
    assert cgroup_memory_limit_bytes(v1_only) == 5 * 1024 * MB


def test_cgroup_max_empty_sentinel_and_missing_tree_are_unlimited(tmp_path):
    root = tmp_path / "cgroup-unlimited"
    _write(root / "memory.high", "max")
    _write(root / "memory.max", "")
    _write(root / "memory" / "memory.limit_in_bytes", "9223372036854771712")  # v1 sentinel
    assert cgroup_memory_limit_bytes(root) is None
    assert cgroup_memory_limit_bytes(tmp_path / "does-not-exist") is None

    zero = tmp_path / "cgroup-zero"
    _write(zero / "memory.max", "0")
    assert cgroup_memory_limit_bytes(zero) is None

    if sys.platform != "linux":
        # The real kernel tree is never probed off Linux.
        assert cgroup_memory_limit_bytes() is None


def test_budget_auto_fraction_floor_and_explicit_override(tmp_path):
    four_gib = tmp_path / "four-gib"
    _write(four_gib / "memory.high", str(4 * 1024 * MB))
    assert resolve_memory_high_mb("auto", cgroup_root=four_gib) == int(4 * 1024 * 0.65)

    at_floor = tmp_path / "floor"
    _write(at_floor / "memory.high", str(788 * MB))
    assert resolve_memory_high_mb("auto", cgroup_root=at_floor) == 512

    below_floor = tmp_path / "below-floor"
    _write(below_floor / "memory.high", str(600 * MB))
    assert resolve_memory_high_mb("auto", cgroup_root=below_floor) is None

    # An explicit operator value is literal and bypasses the auto floor.
    assert resolve_memory_high_mb(300, cgroup_root=below_floor) == 300
    assert resolve_memory_high_mb("300", cgroup_root=below_floor) == 300
    for off_word in ("", "off", "NONE", "false", "disabled", False, None):
        assert resolve_memory_high_mb(off_word, cgroup_root=four_gib) is None


# --- bounds -----------------------------------------------------------------
def test_load_bounds_reads_namespaced_keys_and_leaves_legacy_keys_alone(tmp_path):
    requested: list[str] = []

    def getter(dotted: str, default=None):
        requested.append(dotted)
        values = {
            "agent.agent_cache.max_size": 5,
            "agent.agent_cache.idle_ttl_secs": 60,
            "agent.agent_cache.memory_high_mb": 128,
            "agent.agent_cache.max_evictions_per_pass": 3,
            "agent.agent_cache.protect_recent": 0,
        }
        return values.get(dotted, default)

    bounds = load_agent_cache_bounds(getter, cgroup_root=tmp_path)
    assert bounds == AgentCacheBounds(
        max_size=5,
        idle_ttl_secs=60.0,
        memory_high_mb=128,
        max_evictions_per_pass=3,
        protect_recent=0,
    )
    assert all(key.startswith("agent.agent_cache.") for key in requested)
    assert "agent.agent_cache_size" not in requested
    assert "agent.agent_cache_idle_seconds" not in requested

    defaults = load_agent_cache_bounds(
        lambda dotted, default=None: default,
        cgroup_root=tmp_path / "empty-cgroup",
    )
    assert defaults.max_size is None
    assert defaults.idle_ttl_secs is None
    assert defaults.memory_high_mb is None
    assert defaults.max_evictions_per_pass == 16
    assert defaults.protect_recent == 8


# --- planning ---------------------------------------------------------------
def test_plan_evicts_lru_until_budget_reached():
    entries = {
        "e": _entry(5.0, size=100),
        "d": _entry(4.0, size=100),
        "c": _entry(3.0, size=100),
        "b": _entry(2.0, size=100),
        "a": _entry(1.0, size=100),
    }
    plan = plan_cache_eviction(
        entries, resident_bytes=500, budget_bytes=250, max_evictions=10, protect_recent=0,
    )
    assert plan == ["a", "b", "c"]
    assert len(entries) == 5  # planning never mutates the cache


def test_plan_protects_hottest_recent_entries():
    entries = {f"k{i}": _entry(float(i), size=100) for i in range(10)}
    plan = plan_cache_eviction(
        entries, resident_bytes=1000, budget_bytes=100, max_evictions=10, protect_recent=8,
    )
    assert plan == ["k0", "k1"]

    all_protected = plan_cache_eviction(
        entries, resident_bytes=1000, budget_bytes=100, max_evictions=10, protect_recent=99,
    )
    assert all_protected == []


def test_plan_never_evicts_unmeasured_entries():
    unmeasured = {f"k{i}": _entry(float(i)) for i in range(5)}
    assert plan_cache_eviction(
        unmeasured, resident_bytes=5000, budget_bytes=100, max_evictions=10, protect_recent=0,
    ) == []

    mixed = {
        "zero": _entry(1.0),
        "big-1": _entry(2.0, size=500),
        "big-2": _entry(3.0, size=500),
    }
    assert plan_cache_eviction(
        mixed, resident_bytes=1000, budget_bytes=100, max_evictions=10, protect_recent=0,
    ) == ["big-1", "big-2"]


# --- sweeps -----------------------------------------------------------------
def test_sweep_keeps_active_sessions_and_closes_evictions_in_lru_order():
    closed: list[str] = []
    cache = {
        "busy": _entry(1.0, size=MB, agent=_Agent("busy-agent")),
        "old": _entry(2.0, size=MB, agent=_Agent("old-agent")),
        "warm": _entry(3.0, size=MB, agent=_Agent("warm-agent")),
    }
    result = sweep_agent_cache(
        cache,
        close=lambda agent: closed.append(agent.name),
        active={"busy"},
        config_get=_getter(memory_high_mb=1, protect_recent=0),
        rss_bytes=3 * MB,
    )

    assert isinstance(result, PressureSweep)
    assert result.enabled is True
    assert result.budget_bytes == MB
    assert result.evicted == ("old", "warm")
    assert result.evicted_bytes == 2 * MB
    assert closed == ["old-agent", "warm-agent"]
    assert list(cache) == ["busy"]


def test_sweep_caps_evictions_per_pass():
    closed: list[str] = []
    cache = {
        f"k{i:02d}": _entry(float(i), size=MB, agent=_Agent(f"agent{i:02d}"))
        for i in range(20)
    }
    result = sweep_agent_cache(
        cache,
        close=lambda agent: closed.append(agent.name),
        config_get=_getter(memory_high_mb=1, protect_recent=0, max_evictions_per_pass=3),
        rss_bytes=20 * MB,
    )
    assert result.evicted == ("k00", "k01", "k02")
    assert closed == ["agent00", "agent01", "agent02"]
    assert len(cache) == 17
    assert result.remaining == 17


def test_sweep_without_cgroup_is_disabled_and_does_nothing(tmp_path):
    closed: list[str] = []
    cache = {"a": _entry(1.0, size=MB, agent=_Agent("a")), "b": _entry(2.0, size=MB)}
    result = sweep_agent_cache(
        cache,
        close=lambda agent: closed.append(agent.name),
        config_get=_getter(memory_high_mb="auto"),
        cgroup_root=tmp_path / "no-cgroup-here",
    )
    assert result.enabled is False
    assert result.disabled_reason
    assert result.evicted == ()
    assert closed == []
    assert len(cache) == 2


def test_sweep_off_word_disables_even_with_a_valid_cgroup(tmp_path):
    root = tmp_path / "cg"
    _write(root / "memory.high", str(4 * 1024 * MB))
    closed: list[str] = []
    cache = {"a": _entry(1.0, size=MB, agent=_Agent("a"))}
    result = sweep_agent_cache(
        cache,
        close=lambda agent: closed.append(agent.name),
        config_get=_getter(memory_high_mb="off"),
        cgroup_root=root,
        rss_bytes=10 * MB,
    )
    assert result.enabled is False
    assert result.disabled_reason
    assert result.evicted == ()
    assert closed == []
    assert list(cache) == ["a"]


def test_sweep_estimates_transcripts_when_size_is_absent():
    transcript = [{"role": "user", "content": "x" * 2_000_000}]
    cache = {
        "chatty": _entry(1.0, agent=_Agent("chatty", transcript)),
        "empty": _entry(2.0, agent=_Agent("empty")),
    }
    closed: list[str] = []
    assert entry_size_bytes(cache["chatty"]) > 2_000_000
    result = sweep_agent_cache(
        cache,
        close=lambda agent: closed.append(agent.name),
        config_get=_getter(memory_high_mb=1, protect_recent=0),
    )
    assert result.resident_bytes > 2_000_000
    assert result.evicted == ("chatty",)
    assert closed == ["chatty"]
    assert list(cache) == ["empty"]


def test_sweep_close_failure_does_not_stop_the_pass():
    closed: list[str] = []

    def close(agent):
        closed.append(agent.name)
        if agent.name == "explodes":
            raise RuntimeError("close failed for real")

    cache = {
        "a": _entry(1.0, size=MB, agent=_Agent("explodes")),
        "b": _entry(2.0, size=MB, agent=_Agent("fine")),
    }
    result = sweep_agent_cache(
        cache,
        close=close,
        config_get=_getter(memory_high_mb=1, protect_recent=0),
        rss_bytes=3 * MB,
    )
    assert result.evicted == ("a", "b")
    assert closed == ["explodes", "fine"]
    assert cache == {}
