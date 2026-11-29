"""Application-scoped observation for native Computer Use.

This is the platform-neutral adaptation layer ZCode's CUA exposes as
``getState`` / ``getApp`` / ``getAXState`` / ``getScreenshot``:

* :func:`list_applications` groups the driver's visible windows into
  applications (pid + process name), so a caller can bind to an app rather
  than a single HWND;
* :func:`observe_application` resolves the app's focused/largest window,
  captures a screenshot and (optionally) the bounded accessibility tree, and
  issues one :class:`~atlas.cua.observation.Frame` carrying a stable
  ``state_id`` plus semantic/state diffs;
* missing windows and missing OS capture permission fail with explicit stable
  codes (``CUA_NO_WINDOW`` / ``CUA_SCREEN_PERMISSION_REQUIRED``) instead of an
  empty observation that looks like a blank screen.

Drivers stay platform-specific; this module only depends on the documented
driver surface (:meth:`list_windows`, :meth:`screenshot`, :meth:`ax_tree`).
"""

from __future__ import annotations

import ctypes
import sys
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from .errors import (
    CUA_NO_WINDOW,
    CUA_REQUIRES_WINDOWS,
    CUA_SCREEN_PERMISSION_REQUIRED,
    CuaError,
)
from .observation import FrameRegistry


def _window_area(window: Mapping[str, Any]) -> int:
    bounds = window.get("bounds") if isinstance(window.get("bounds"), Mapping) else {}
    try:
        return max(0, int(bounds.get("width") or 0)) * max(0, int(bounds.get("height") or 0))
    except (TypeError, ValueError):
        return 0


def _app_key(window: Mapping[str, Any]) -> tuple[str, str]:
    pid = str(window.get("pid") or "")
    name = str(window.get("process_name") or window.get("app_name") or "").strip()
    return pid, name.casefold()


def list_applications(
    windows: Iterable[Mapping[str, Any]],
    *,
    focused_window_id: int | None = None,
    application_windows: Iterable[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Group visible windows into application records (deterministic order)."""
    del application_windows  # reserved for a future per-app UIA provider
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for window in windows:
        try:
            pid = int(window.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        key = _app_key(window)
        name = str(window.get("process_name") or window.get("app_name") or "").strip()
        record = grouped.get(key)
        window_id = int(window.get("window_id") or 0)
        if record is None:
            record = {
                "app_id": f"pid:{pid}",
                "pid": pid,
                "name": name or f"pid {pid}",
                "process_name": name,
                "window_count": 0,
                "windows": [],
                "focused_window_id": None,
            }
            grouped[key] = record
        record["window_count"] += 1
        record["windows"].append({
            "window_id": window_id,
            "title": str(window.get("title") or "")[:300],
            "bounds": dict(window.get("bounds") or {}),
            "minimized": bool(window.get("minimized")),
        })
        if window_id == focused_window_id:
            record["focused_window_id"] = window_id
    rows = sorted(grouped.values(), key=lambda item: (item["name"].casefold(), item["pid"]))
    for row in rows:
        if row["focused_window_id"] is None:
            row["focused_window_id"] = row["windows"][0]["window_id"] if row["windows"] else None
        # The focused window is the one a caller should bind to by default.
        row["windows"].sort(key=lambda item: item["window_id"] != row["focused_window_id"])
    return rows


def _screen_recording_granted() -> tuple[bool, bool, str]:
    """Return (required, granted, detail) for the host's capture permission."""
    if sys.platform == "darwin":
        try:
            quartz = ctypes.CDLL(
                "/System/Library/Frameworks/Quartz.framework/Quartz"
            )
            preflight = quartz.CGPreflightScreenCaptureAccess
            preflight.restype = ctypes.c_bool
            granted = bool(preflight())
        except (OSError, AttributeError, TypeError) as exc:
            return True, False, (
                "macOS Screen Recording permission could not be checked "
                f"(CGPreflightScreenCaptureAccess unavailable: {exc})"
            )
        detail = (
            "Screen Recording permission is granted"
            if granted
            else "Screen Recording permission is denied; enable it in "
                 "System Settings > Privacy & Security > Screen & System Audio Recording"
        )
        return True, granted, detail
    if sys.platform.startswith("win"):
        # Windows captures the desktop without a per-application TCC grant.
        return False, True, "Windows does not gate desktop capture per process"
    return False, False, f"Desktop capture observation is unsupported on {sys.platform}"


def screen_capture_permission() -> dict[str, Any]:
    required, granted, detail = _screen_recording_granted()
    return {
        "permission": "screen-recording",
        "required": required,
        "granted": granted,
        "detail": detail,
    }


def require_screen_capture_permission() -> dict[str, Any]:
    permission = screen_capture_permission()
    if permission["required"] and not permission["granted"]:
        raise CuaError(
            CUA_SCREEN_PERMISSION_REQUIRED,
            str(permission["detail"]),
            details={"permission": permission},
        )
    return permission


def _resolve_target(
    windows: list[dict[str, Any]],
    *,
    app_id: str | None = None,
    pid: int | None = None,
    window_id: int | None = None,
    focused_window_id: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Find the application record and its observation window."""
    windows = [
        window for window in windows
        if int(window.get("pid") or 0) > 0 and int(window.get("window_id") or 0) > 0
    ]
    candidate_windows = windows
    target_pid = pid
    if app_id:
        raw = str(app_id).strip().lower()
        if raw.startswith("pid:"):
            try:
                target_pid = int(raw.split(":", 1)[1])
            except ValueError:
                return None
        elif raw.isdigit():
            target_pid = int(raw)
        else:
            candidates = [
                window for window in windows
                if str(window.get("process_name") or "").casefold() == raw
            ]
            if not candidates:
                return None
            candidate_windows = candidates
    if target_pid is not None:
        candidate_windows = [
            window for window in candidate_windows
            if int(window.get("pid") or 0) == int(target_pid)
        ]
    if window_id is not None:
        candidate_windows = [
            window for window in candidate_windows
            if int(window.get("window_id") or 0) == int(window_id)
        ]
    if not candidate_windows:
        return None
    if window_id is not None:
        chosen = candidate_windows[0]
    else:
        focused = [
            window for window in candidate_windows
            if int(window.get("window_id") or 0) == int(focused_window_id or 0)
        ]
        chosen = max(focused or candidate_windows, key=_window_area)
    row = next(
        (
            item for item in list_applications(
                candidate_windows, focused_window_id=chosen.get("window_id"),
            )
            if item["pid"] == int(chosen.get("pid") or 0)
        ),
        None,
    )
    if row is None:
        return None
    return row, chosen


def observe_application(
    driver: Any,
    registry: FrameRegistry,
    *,
    app_id: str | None = None,
    pid: int | None = None,
    window_id: int | None = None,
    focused_window_id: int | None = None,
    include_screenshot: bool = True,
    include_ax_tree: bool = True,
    max_depth: int | None = None,
    max_nodes: int | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Observe one application (ZCode ``getApp``/``getState`` parity).

    Raises ``CUA_NO_WINDOW`` when the app/window cannot be resolved, and
    ``CUA_SCREEN_PERMISSION_REQUIRED`` when the host capture permission is
    absent.  An explicitly requested AX tree stays fail-closed: UIA errors
    propagate with their stable code.
    """
    try:
        windows = [dict(window) for window in (driver.list_windows() or [])]
    except CuaError:
        raise
    except (OSError, RuntimeError, ValueError, AttributeError) as exc:
        raise CuaError(
            CUA_REQUIRES_WINDOWS,
            f"Window enumeration failed: {exc}",
        ) from exc
    resolved = _resolve_target(
        windows, app_id=app_id, pid=pid, window_id=window_id,
        focused_window_id=focused_window_id,
    )
    if resolved is None:
        raise CuaError(
            CUA_NO_WINDOW,
            "No visible application window matches the requested app.",
            details={"app_id": app_id, "pid": pid, "window_id": window_id},
        )
    app, target = resolved
    target_handle = int(target.get("window_id") or 0)
    screenshot: dict[str, Any] | None = None
    ax_tree: dict[str, Any] | None = None
    if include_screenshot:
        permission = require_screen_capture_permission()
        shot = driver.screenshot(target="window", window_id=target_handle)
        data = shot.get("data") if isinstance(shot, Mapping) else None
        screenshot = dict(data) if isinstance(data, Mapping) else {"data": data}
        screenshot.pop("windows", None)
        screenshot["permission"] = permission
    if include_ax_tree:
        ax_tree = driver.ax_tree(
            window_id=target_handle,
            pid=int(target.get("pid") or 0) or None,
            max_depth=max_depth,
            max_nodes=max_nodes,
            timeout_seconds=timeout_seconds,
        )
    state_id = uuid.uuid4().hex
    elements = ax_tree.get("elements") if isinstance(ax_tree, Mapping) else None
    semantic = elements if isinstance(elements, list) else None
    state = {
        "app": app,
        "window": target,
        "has_image": screenshot is not None,
        "has_ax_tree": ax_tree is not None,
        "element_count": len(semantic or []),
        "state_id": state_id,
    }
    bounds = target.get("bounds") if isinstance(target.get("bounds"), Mapping) else {}
    geometry = None
    try:
        geometry = tuple(int(bounds[key]) for key in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        geometry = None
    frame, diff = registry.issue(
        window_id=target_handle, geometry=geometry, semantic=semantic, state=state,
    )
    payload: dict[str, Any] = {
        "ok": True,
        "platform": sys.platform,
        "state_id": state_id,
        "app": app,
        "window": target,
        "windows": app["windows"],
        "has_image": screenshot is not None,
        "has_ax_tree": ax_tree is not None,
        "element_count": len(semantic or []),
        "screenshot": screenshot,
        "ax_tree": ax_tree,
        "frame_id": frame.frame_id,
        "diff": diff,
    }
    return payload


__all__ = [
    "list_applications",
    "observe_application",
    "screen_capture_permission",
    "require_screen_capture_permission",
]