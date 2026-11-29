"""Input strategy selection and application-launch option contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.cua.action_strategy import plan_input_strategy
from atlas.cua.app_launch import ApplicationLaunchPolicy, open_application
from atlas.cua.errors import CUA_APP_LAUNCH_DENIED, CUA_INVALID_ARGUMENT, CuaError

pytestmark = pytest.mark.unit


def test_auto_strategy_prefers_accessibility_only_for_addressed_elements() -> None:
    aimed = plan_input_strategy("click", element_addressed=True, a11y_available=True)
    assert aimed["delivery"] == "a11y-background"
    assert aimed["attempts"] == ["a11y-background", "a11y-foreground", "event"]
    assert aimed["fallback_allowed"] is True

    coordinate = plan_input_strategy("click", element_addressed=False, a11y_available=True)
    assert coordinate["delivery"] == "event"
    assert coordinate["attempts"] == ["event"]

    no_backend = plan_input_strategy("type", element_addressed=True, a11y_available=False)
    assert no_backend["delivery"] == "event"

    explicit_event = plan_input_strategy(
        "type", element_addressed=True, a11y_available=True, requested="event",
    )
    assert explicit_event["attempts"] == ["event"]


def test_a11y_strategy_fails_closed_without_element_or_backend() -> None:
    with pytest.raises(CuaError) as missing_element:
        plan_input_strategy("click", element_addressed=False, a11y_available=True, requested="a11y")
    assert missing_element.value.code == CUA_INVALID_ARGUMENT

    with pytest.raises(CuaError) as missing_backend:
        plan_input_strategy("click", element_addressed=True, a11y_available=False, requested="a11y")
    assert missing_backend.value.code == "CUA_DRIVER_UNSUPPORTED"

    with pytest.raises(CuaError) as unsupported_action:
        plan_input_strategy("hotkey", element_addressed=False, a11y_available=True, requested="a11y")
    assert unsupported_action.value.code == CUA_INVALID_ARGUMENT


def test_invalid_strategy_is_rejected() -> None:
    with pytest.raises(CuaError) as invalid:
        plan_input_strategy("click", element_addressed=True, a11y_available=True, requested="magic")
    assert invalid.value.code == CUA_INVALID_ARGUMENT


class FakeProcess:
    pid = 4242


def _policy() -> ApplicationLaunchPolicy:
    return ApplicationLaunchPolicy(
        platform="nt",
        allowed={"notepad": ("notepad.exe",)},
        which=lambda name: r"C:\Windows\System32\notepad.exe",
        allowed_arg_roots=[Path.cwd()],
    )


def test_open_application_refuses_url_launch_even_with_an_allowed_app() -> None:
    launched: list[object] = []
    with pytest.raises(CuaError) as denied:
        open_application(
            "notepad",
            policy=_policy(),
            launcher=lambda *_: launched.append(True) or FakeProcess(),
            urls=["https://example.test/"],
        )
    assert denied.value.code == CUA_APP_LAUNCH_DENIED
    assert launched == []


def test_open_application_activate_reports_focus_evidence() -> None:
    focused: list[int] = []
    result = open_application(
        "notepad",
        policy=_policy(),
        launcher=lambda *_: FakeProcess(),
        window_resolver=lambda pid: [{
            "window_id": 77, "pid": 4242, "title": "Untitled - Notepad",
            "bounds": {"x": 0, "y": 0, "width": 640, "height": 480},
        }],
        focus_window=focused.append,
        activate=True,
        new_instance=True,
        wait_seconds=0,
    )
    assert result["window_found"] is True
    assert result["activate_requested"] is True
    assert result["activated"] is True
    assert result["focus_error"] == ""
    assert result["new_instance"] is True
    assert focused == [77]


def test_open_application_reports_focus_failure_instead_of_raising() -> None:
    def deny_focus(window_id: int) -> None:
        raise RuntimeError("Windows denied focus activation")

    result = open_application(
        "notepad",
        policy=_policy(),
        launcher=lambda *_: FakeProcess(),
        window_resolver=lambda pid: [{"window_id": 78, "pid": 4242, "title": "x",
                                      "bounds": {"x": 0, "y": 0, "width": 10, "height": 10}}],
        focus_window=deny_focus,
        activate=True,
        wait_seconds=0,
    )
    assert result["activated"] is False
    assert "denied focus" in result["focus_error"]