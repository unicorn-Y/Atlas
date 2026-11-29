"""Application-scoped surface observation tests (ZCode getApp/getState parity)."""

from __future__ import annotations

import pytest

from atlas.cua import app_observation
from atlas.cua.errors import (
    CUA_NO_WINDOW,
    CUA_SCREEN_PERMISSION_REQUIRED,
    CuaError,
)
from atlas.cua.observation import FrameRegistry

pytestmark = pytest.mark.unit

WINDOWS = [
    {
        "window_id": 11, "title": "Notes", "process_name": "notepad.exe", "pid": 100,
        "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
    },
    {
        "window_id": 12, "title": "Notes small", "process_name": "notepad.exe", "pid": 100,
        "bounds": {"x": 10, "y": 10, "width": 300, "height": 200},
    },
    {
        "window_id": 21, "title": "Calculator", "process_name": "calc.exe", "pid": 200,
        "bounds": {"x": 100, "y": 100, "width": 400, "height": 500},
    },
]


class FakeDriver:
    def __init__(self, windows=None, elements=None) -> None:
        self.windows = list(WINDOWS if windows is None else windows)
        self.elements = elements if elements is not None else [
            {"name": "File", "role": "MenuItem", "locator": {"automation_id": "file"}},
        ]
        self.screenshot_calls = 0
        self.ax_calls = 0

    def list_windows(self):
        return [dict(window) for window in self.windows]

    def screenshot(self, *, target="desktop", window_id=None, **_):
        self.screenshot_calls += 1
        return {"data": {
            "observation_id": "shot-1",
            "_image_data_url": "data:image/png;base64,AAAA",
            "image_size": {"width": 800, "height": 600},
            "windows": self.list_windows(),
        }}

    def ax_tree(self, *, window_id=None, pid=None, **_):
        self.ax_calls += 1
        return {
            "tree_id": "tree-1", "window_id": window_id, "pid": pid,
            "elements": [dict(item) for item in self.elements],
            "node_count": len(self.elements), "truncated": False,
        }


def test_list_applications_groups_windows_and_puts_focus_first() -> None:
    apps = app_observation.list_applications(WINDOWS, focused_window_id=12)
    assert [app["app_id"] for app in apps] == ["pid:200", "pid:100"]
    notes = next(app for app in apps if app["pid"] == 100)
    assert notes["window_count"] == 2
    assert notes["focused_window_id"] == 12
    assert notes["windows"][0]["window_id"] == 12
    assert notes["name"] == "notepad.exe"


def test_observe_application_binds_by_name_and_builds_frame_diff() -> None:
    driver = FakeDriver()
    registry = FrameRegistry()
    first = app_observation.observe_application(
        driver, registry, app_id="notepad.exe", focused_window_id=12,
    )
    assert first["ok"] is True
    assert first["window"]["window_id"] == 12
    assert first["has_image"] is True
    assert first["has_ax_tree"] is True
    assert first["element_count"] == 1
    assert first["frame_id"] == 1
    assert len(first["state_id"]) == 32
    assert first["diff"]["has_baseline"] is False
    assert driver.screenshot_calls == 1
    assert driver.ax_calls == 1

    driver.elements = [
        {"name": "File", "role": "MenuItem", "locator": {"automation_id": "file"}},
        {"name": "Edit", "role": "MenuItem", "locator": {"automation_id": "edit"}},
    ]
    second = app_observation.observe_application(
        driver, registry, app_id="pid:100", window_id=12,
    )
    assert second["window"]["window_id"] == 12
    assert second["diff"]["has_baseline"] is True
    assert second["diff"]["semantic"]["added"] or second["diff"]["semantic"]["changed"]


def test_observe_application_fails_without_a_matching_window() -> None:
    registry = FrameRegistry()
    with pytest.raises(CuaError) as error:
        app_observation.observe_application(
            FakeDriver(), registry, app_id="missing.exe",
        )
    assert error.value.code == CUA_NO_WINDOW
    with pytest.raises(CuaError) as numeric:
        app_observation.observe_application(FakeDriver(), registry, pid=999)
    assert numeric.value.code == CUA_NO_WINDOW


def test_observe_application_refuses_when_screen_recording_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app_observation, "_screen_recording_granted",
        lambda: (True, False, "Screen Recording permission is denied"),
    )
    driver = FakeDriver()
    with pytest.raises(CuaError) as error:
        app_observation.observe_application(driver, FrameRegistry(), app_id="pid:100")
    assert error.value.code == CUA_SCREEN_PERMISSION_REQUIRED
    assert driver.screenshot_calls == 0


def test_observe_without_ax_tree_still_reports_image() -> None:
    driver = FakeDriver()
    result = app_observation.observe_application(
        driver, FrameRegistry(), app_id="pid:200", include_ax_tree=False,
    )
    assert result["has_image"] is True
    assert result["has_ax_tree"] is False
    assert result["element_count"] == 0
    assert driver.ax_calls == 0