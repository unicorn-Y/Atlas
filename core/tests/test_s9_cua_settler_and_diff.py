from __future__ import annotations

import asyncio
import threading

import pytest

from atlas.cua import (
    CUA_CANCELLED,
    CUA_STALE_SNAPSHOT,
    ActionSettler,
    CuaDriver,
    CuaDriverError,
    FrameRegistry,
    LeaseManager,
    WindowsCuaDriver,
)


def test_frame_ids_are_monotonic_and_geometry_fences_old_coordinates():
    registry = FrameRegistry()
    first, diff1 = registry.issue(window_id=42, geometry=(10, 20, 300, 200),
                                  semantic={"button": "Save"}, state={"enabled": True})
    second, diff2 = registry.issue(window_id=42, geometry=(10, 20, 300, 200),
                                   semantic={"button": "Save", "label": "Done"},
                                   state={"enabled": False})
    assert second.frame_id == first.frame_id + 1
    assert diff1["has_baseline"] is False
    assert diff2["has_baseline"] is True
    assert diff2["semantic"]["added"] == ["Done"]
    assert diff2["state"]["changed"] == [{"key": "enabled", "before": True, "after": False}]
    assert registry.validate(second.frame_id, window_id=42,
                             geometry=(10, 20, 300, 200)) == second
    with pytest.raises(CuaDriverError) as exc:
        registry.validate(first.frame_id, window_id=42, geometry=(10, 20, 300, 200))
    assert exc.value.code == CUA_STALE_SNAPSHOT
    assert exc.value.details["possibly_sent"] is False
    with pytest.raises(CuaDriverError):
        registry.validate(second.frame_id, window_id=42, geometry=(11, 20, 300, 200))


def test_frame_registry_rejects_unknown_and_wrong_window_frames():
    registry = FrameRegistry()
    frame, _ = registry.issue(window_id=7, geometry=None)
    with pytest.raises(CuaDriverError):
        registry.validate(frame.frame_id, window_id=8, geometry=None)
    with pytest.raises(CuaDriverError):
        registry.validate(1000, window_id=7, geometry=None)


def test_action_settler_returns_early_after_observation_converges():
    sequence = iter(["changing", "stable", "stable", "stable"])
    settler = ActionSettler(interval=.2, stable_window=.2, timeout=3)
    result = asyncio.run(settler.wait(lambda: next(sequence)))
    assert result["stable"] is True
    assert 200 <= result["elapsed_ms"] < 1500


def test_action_settler_clamps_configuration_to_contract_range():
    settler = ActionSettler(interval=.01, stable_window=10, timeout=10)
    assert settler.interval == .2
    assert settler.stable_window == 3
    assert settler.timeout == 3


def test_windows_driver_watchdog_retries_stuck_input_cleanup():
    driver = WindowsCuaDriver.__new__(WindowsCuaDriver)
    driver._state_lock = threading.RLock()
    driver._held_keys = {17}
    driver._held_buttons = set()
    driver._input_release_timeout = .2
    driver._input_release_timer = None
    released = threading.Event()

    def release_input():
        driver._held_keys.clear()
        released.set()

    driver.release_input = release_input
    driver._schedule_input_release()
    assert released.wait(1)
    assert not driver._held_keys


def test_lease_cleanup_continues_when_driver_release_and_close_raise():
    class BrokenDriver(CuaDriver):
        name = "broken"

        def __init__(self):
            super().__init__()
            self.release_calls = 0
            self.close_calls = 0

        def release_input(self):
            self.release_calls += 1
            raise RuntimeError("release failed")

        def close(self):
            self.close_calls += 1
            raise RuntimeError("close failed")

    driver = BrokenDriver()
    manager = LeaseManager({"broken": lambda: driver})
    manager.acquire("session", "broken")
    assert manager.force_release("session") == 1
    assert manager.active() == []
    assert driver.release_calls == 1
    assert driver.close_calls == 1


def test_paste_clipboard_restore_error_does_not_hide_possibly_sent(monkeypatch):
    driver = WindowsCuaDriver.__new__(WindowsCuaDriver)
    driver._check_guard = lambda: None
    writes = []

    def clipboard(args):
        if args["action"] == "read":
            return {"data": {"text": "original"}}
        writes.append(args["text"])
        if args["text"] == "original":
            raise OSError("clipboard locked")
        return {"data": {}}

    driver.clipboard = clipboard
    original_keyboard = WindowsCuaDriver.keyboard

    def keyboard(args):
        if args["action"] == "hotkey":
            raise OSError("paste dispatch interrupted")
        return original_keyboard(driver, args)

    driver.keyboard = keyboard
    with pytest.raises(CuaDriverError) as exc:
        original_keyboard(driver, {"action": "type", "text": "payload", "method": "paste"})
    assert writes == ["payload", "original"]
    assert exc.value.code == CUA_CANCELLED
    assert exc.value.details["possibly_sent"] is True
    assert exc.value.details["clipboard_restored"] is False
