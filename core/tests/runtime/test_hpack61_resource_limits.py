"""HPACK-61: best-effort POSIX/glibc resource limits, with pure-function planning.

The POSIX/glibc syscalls do not exist on Windows, so the intent is verified through the
pure planner and a faithful fake ``resource`` module that records real ``setrlimit``
calls; the live platform path (Windows skip with an explicit reason) is probed directly.
"""

from __future__ import annotations

import sys

import pytest

from atlas.runtime.resource_limits import (
    DEFAULT_MALLOC_ARENA_MAX,
    DEFAULT_NOFILE_SOFT_LIMIT,
    apply_resource_limits,
    current_limits,
    plan_resource_limits,
)

pytestmark = pytest.mark.unit


class FakeResource:
    RLIMIT_NOFILE = 7
    RLIM_INFINITY = -1

    def __init__(self, soft: int, hard: int) -> None:
        self.soft, self.hard = soft, hard
        self.calls: list[tuple[int, int]] = []

    def getrlimit(self, _which: int) -> tuple[int, int]:
        return (self.soft, self.hard)

    def setrlimit(self, _which: int, limits: tuple[int, int]) -> None:
        if limits[0] > (self.hard if self.hard != -1 else float("inf")):
            raise ValueError("soft limit exceeds hard limit")
        self.calls.append(limits)
        self.soft, self.hard = limits


class FakeLibc:
    def __init__(self, result: int = 1) -> None:
        self.result = result
        self.calls: list[tuple[int, int]] = []

    def mallopt(self, param: int, value: int) -> int:
        self.calls.append((param, value))
        return self.result


def test_default_targets_are_atlas_native_constants():
    assert DEFAULT_NOFILE_SOFT_LIMIT > 0
    assert DEFAULT_MALLOC_ARENA_MAX > 0
    plan = plan_resource_limits()
    assert plan.nofile_target == DEFAULT_NOFILE_SOFT_LIMIT
    assert plan.malloc_arena_target == DEFAULT_MALLOC_ARENA_MAX


@pytest.mark.skipif(sys.platform != "win32", reason="Windows skip behaviour is the probe")
def test_windows_plan_skips_both_knobs_with_explicit_reasons():
    plan = plan_resource_limits()
    assert plan.nofile_action == "skip"
    assert plan.malloc_arena_action == "skip"
    assert "resource module" in plan.nofile_reason
    assert "glibc" in plan.malloc_arena_reason
    assert plan.skipped == ("nofile_soft_limit", "malloc_arena_max")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows skip behaviour is the probe")
def test_windows_apply_never_raises_and_reports_the_skips():
    report = apply_resource_limits()
    assert report.platform == "win32"
    assert report.nofile_soft_limit is None
    assert report.malloc_arena_max is None
    assert report.nofile_changed is False
    assert report.malloc_arena_changed is False
    assert "resource module" in report.nofile_reason
    assert "glibc" in report.malloc_arena_reason
    assert set(report.skipped) == {"nofile_soft_limit", "malloc_arena_max"}
    assert report.as_dict()["platform"] == "win32"


def test_posix_plan_raises_soft_limit_to_the_hard_cap():
    fake = FakeResource(soft=1024, hard=2048)
    plan = plan_resource_limits(
        nofile_soft_limit=4096, resource_module=fake, libc=None
    )
    assert plan.nofile_action == "raise"
    assert "2048" in plan.nofile_reason


def test_posix_apply_calls_setrlimit_and_reports_the_new_value():
    fake = FakeResource(soft=1024, hard=2048)
    report = apply_resource_limits(
        nofile_soft_limit=4096, resource_module=fake, libc=None
    )
    assert fake.calls == [(2048, 2048)]
    assert report.nofile_changed is True
    assert report.nofile_soft_limit == 2048
    assert report.nofile_hard_limit == 2048


def test_soft_limit_already_above_target_is_left_alone():
    fake = FakeResource(soft=8192, hard=16384)
    plan = plan_resource_limits(nofile_soft_limit=4096, resource_module=fake, libc=None)
    assert plan.nofile_action == "keep"
    report = apply_resource_limits(nofile_soft_limit=4096, resource_module=fake, libc=None)
    assert fake.calls == []
    assert report.nofile_changed is False


def test_infinite_hard_limit_is_never_replaced_with_a_finite_value():
    fake = FakeResource(soft=1024, hard=-1)
    report = apply_resource_limits(nofile_soft_limit=4096, resource_module=fake, libc=None)
    assert fake.calls == [(4096, -1)]
    assert report.nofile_changed is True
    # An infinite soft limit keeps its meaning and is reported as None (no finite value).
    infinite = FakeResource(soft=-1, hard=-1)
    keep = apply_resource_limits(nofile_soft_limit=4096, resource_module=infinite, libc=None)
    assert infinite.calls == []
    assert keep.nofile_soft_limit is None


def test_glibc_arena_cap_goes_through_mallopt():
    libc = FakeLibc(result=1)
    report = apply_resource_limits(malloc_arena_max=2, resource_module=None, libc=libc)
    assert libc.calls == [(-8, 2)]
    assert report.malloc_arena_changed is True
    assert report.malloc_arena_max == 2


def test_refused_mallopt_is_reported_not_raised():
    libc = FakeLibc(result=0)
    report = apply_resource_limits(malloc_arena_max=2, resource_module=None, libc=libc)
    assert report.malloc_arena_changed is False
    assert "refusal" in report.malloc_arena_reason


def test_config_zero_and_false_disable_the_knobs():
    config = {"runtime": {"nofile_soft_limit": 0, "malloc_arena_max": False}}
    plan = plan_resource_limits(config=config, resource_module=FakeResource(1024, 4096), libc=None)
    assert plan.nofile_action == "keep"
    assert "disabled" in plan.nofile_reason
    assert plan.malloc_arena_action == "keep"
    assert "disabled" in plan.malloc_arena_reason


def test_current_limits_reads_back_the_live_process():
    limits = current_limits()
    assert limits["platform"] == sys.platform
    assert isinstance(limits["resource_available"], bool)
    assert isinstance(limits["glibc_malloc_available"], bool)
    if sys.platform == "win32":
        assert limits["nofile_soft_limit"] is None
        assert limits["resource_available"] is False
