"""Native Windows CUA driver: Win32 input, window discovery, DPI-aware capture.

This is the single implementation of the Windows driver launcher.  The old
``atlas.tools.computer_use`` runtime and ``atlas.capabilities.computer`` shims
delegate here instead of carrying their own ``ctypes``/DPI/SendInput startup
paths.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..app_launch import (
    ApplicationLaunchPolicy,
    open_application_capabilities,
)
from ..app_launch import (
    open_application as launch_application,
)
from ..ax_tree import (
    AxLimits,
    ax_tree_capabilities,
    build_ax_tree,
    create_windows_uia_provider,
)
from ..ax_tree import (
    locate_element as locate_ax_element,
)
from ..coordinates import Monitor, MonitorTopology, PhysicalRect, ScreenshotMapping
from ..errors import (
    CUA_AX_UNAVAILABLE,
    CUA_CANCELLED,
    CUA_REQUIRES_WINDOWS,
    CuaDriverError,
    CuaError,
)
from .base import CuaDriver


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
        ("szDevice", ctypes.c_wchar * 32),
    ]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("flags", ctypes.c_ulong),
        ("hwndActive", ctypes.c_void_p),
        ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p),
        ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p),
        ("hwndCaret", ctypes.c_void_p),
        ("rcCaret", _RECT),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUTUNION)]


_KEYS = {
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "CONTROL": 0x11,
    "ALT": 0x12,
    "PAUSE": 0x13,
    "CAPSLOCK": 0x14,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "WIN": 0x5B,
    "LWIN": 0x5B,
    "RWIN": 0x5C,
}
_KEYS.update({f"F{i}": 0x6F + i for i in range(1, 25)})
_KEYS.update({str(i): ord(str(i)) for i in range(10)})
_KEYS.update({chr(i): i for i in range(ord("A"), ord("Z") + 1)})

_BUTTON_FLAGS = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}
_UP_FLAGS = {0x0004: "left", 0x0010: "right", 0x0040: "middle"}
_DOWN_FLAGS = {0x0002: "left", 0x0008: "right", 0x0020: "middle"}
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_MONITORENUMPROC = _WINFUNCTYPE(
    ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_RECT), ctypes.c_void_p
)


def pywinauto_list_windows() -> list[dict[str, Any]]:
    """Read-only UIA window listing (the old ``uia_backend`` implementation)."""
    from pywinauto import Desktop

    return [
        {"title": window.window_text(), "handle": window.handle, "class_name": window.class_name()}
        for window in Desktop(backend="uia").windows()
        if window.is_visible() and window.window_text()
    ]


class WindowsCuaDriver(CuaDriver):
    """Native Windows desktop driver with a strict input/lifecycle contract."""

    name = "windows"
    requires_windows = True

    def __init__(
        self,
        *,
        artifact_dir: Path | None = None,
        guard=None,
        input_release_timeout_seconds: float = 2.0,
        ax_provider=None,
        launch_policy: ApplicationLaunchPolicy | None = None,
    ) -> None:
        super().__init__(
            artifact_dir=artifact_dir or Path("data") / "computer-use",
            guard=guard,
        )
        self._ax_provider = ax_provider
        self._launch_policy = launch_policy
        self._artifacts: list[Path] = []
        self._closed = False
        self._state_lock = threading.RLock()
        self._held_keys: set[int] = set()
        self._held_buttons: set[str] = set()
        self._input_release_timeout = min(10.0, max(.2, float(input_release_timeout_seconds)))
        self._input_release_timer: threading.Timer | None = None
        self._topology: MonitorTopology | None = None
        self._shcore: Any = None
        self.user32: Any = None
        self.kernel32: Any = None
        if os.name != "nt":
            return
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user32.GetForegroundWindow.restype = ctypes.c_void_p
        self.user32.EnumWindows.restype = ctypes.c_bool
        hwnd = ctypes.c_void_p
        self.user32.IsWindow.argtypes = [hwnd]
        self.user32.IsWindowVisible.argtypes = [hwnd]
        self.user32.IsIconic.argtypes = [hwnd]
        self.user32.IsZoomed.argtypes = [hwnd]
        self.user32.GetWindowTextLengthW.argtypes = [hwnd]
        self.user32.GetWindowTextW.argtypes = [hwnd, ctypes.c_wchar_p, ctypes.c_int]
        self.user32.GetWindowRect.argtypes = [hwnd, ctypes.POINTER(_RECT)]
        self.user32.GetWindowThreadProcessId.argtypes = [hwnd, ctypes.POINTER(ctypes.c_ulong)]
        self.user32.ShowWindow.argtypes = [hwnd, ctypes.c_int]
        self.user32.SetForegroundWindow.argtypes = [hwnd]
        self.user32.BringWindowToTop.argtypes = [hwnd]
        self.user32.SetActiveWindow.argtypes = [hwnd]
        self.user32.SetWindowPos.argtypes = [
            hwnd,
            hwnd,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        self.user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
        self.user32.MoveWindow.argtypes = [
            hwnd,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_bool,
        ]
        self.user32.PostMessageW.argtypes = [hwnd, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        self.user32.SendMessageW.argtypes = self.user32.PostMessageW.argtypes
        self.user32.SendMessageW.restype = ctypes.c_ssize_t
        self.user32.GetGUIThreadInfo.argtypes = [ctypes.c_ulong, ctypes.POINTER(_GUITHREADINFO)]
        self.user32.GetGUIThreadInfo.restype = ctypes.c_bool
        self.user32.WindowFromPoint.argtypes = [_POINT]
        self.user32.WindowFromPoint.restype = hwnd
        self.user32.GetClassNameW.argtypes = [hwnd, ctypes.c_wchar_p, ctypes.c_int]
        self.user32.GetAncestor.argtypes = [hwnd, ctypes.c_uint]
        self.user32.GetAncestor.restype = hwnd
        self.user32.ScreenToClient.argtypes = [hwnd, ctypes.POINTER(_POINT)]
        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        self.user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
        self.user32.EnumWindows.argtypes = [
            ctypes.WINFUNCTYPE(ctypes.c_bool, hwnd, ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        self.user32.OpenClipboard.argtypes = [hwnd]
        self.user32.GetClipboardData.restype = ctypes.c_void_p
        self.user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        self.user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
        self.user32.MapVirtualKeyW.restype = ctypes.c_uint
        self.user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFOEXW)]
        self.user32.GetMonitorInfoW.restype = ctypes.c_bool
        self.user32.EnumDisplayMonitors.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            _MONITORENUMPROC,
            ctypes.c_void_p,
        ]
        self.user32.EnumDisplayMonitors.restype = ctypes.c_bool
        self.kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        self.kernel32.OpenProcess.restype = ctypes.c_void_p
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        self.kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        self.kernel32.GlobalAlloc.restype = ctypes.c_void_p
        self.kernel32.GlobalLock.restype = ctypes.c_void_p
        self.kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        self.kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        self.kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
        try:
            ctypes.WinDLL("shcore", use_last_error=True).SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            try:
                self.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except (AttributeError, OSError):
                pass
        try:
            shcore = ctypes.WinDLL("shcore", use_last_error=True)
            shcore.GetDpiForMonitor.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_uint),
                ctypes.POINTER(ctypes.c_uint),
            ]
            shcore.GetDpiForMonitor.restype = ctypes.c_long
            self._shcore = shcore
        except (AttributeError, OSError):
            self._shcore = None

    # ------------------------------------------------------------------
    # Capabilities and display topology
    # ------------------------------------------------------------------
    def capabilities(self) -> dict[str, Any]:
        try:
            topology = self.monitor_topology()
            displays = topology.as_dict()
        except (OSError, ValueError, CuaError):
            displays = {"virtual_physical_bounds": {}, "monitors": []}
        base = super().capabilities()
        base["features"] = {
            "ax_tree": bool(os.name == "nt"),
            "element_locator": bool(os.name == "nt"),
            "open_application": bool(os.name == "nt"),
            "helper_broker": True,
        }
        return {
            **base,
            "driver": self.name,
            "displays": displays,
            "ax_tree": ax_tree_capabilities(),
            "open_application": open_application_capabilities(self._launch_policy),
        }

    def logical_to_physical(self, x: float, y: float) -> tuple[int, int]:
        """Convert a DIP point to the physical pixel the driver injects."""
        return self.monitor_topology().logical_to_physical(x, y)

    def physical_to_logical(self, x: float, y: float) -> tuple[float, float]:
        """Convert a physical pixel to logical DIP units for its monitor."""
        return self.monitor_topology().physical_to_logical(x, y)

    def monitor_topology(self) -> MonitorTopology:
        """Enumerate physical monitors and their effective DPI scale (cached)."""
        with self._state_lock:
            if self._topology is not None:
                return self._topology
        if os.name != "nt" or self.user32 is None:
            raise CuaError(
                CUA_REQUIRES_WINDOWS, "Computer Use requires the active Windows desktop session."
            )
        monitors: list[Monitor] = []
        callback_type = _MONITORENUMPROC

        def visit(hmonitor: int, _hdc: int, _rect: Any, _param: int) -> bool:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if not self.user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                return True
            rect = info.rcMonitor
            scale = self._monitor_scale(hmonitor)
            monitors.append(
                Monitor(
                    monitor_id=len(monitors) + 1,
                    physical=PhysicalRect(
                        x=int(rect.left),
                        y=int(rect.top),
                        width=int(rect.right - rect.left),
                        height=int(rect.bottom - rect.top),
                    ),
                    scale=scale,
                    device=str(info.szDevice),
                )
            )
            return True

        if not self.user32.EnumDisplayMonitors(None, None, callback_type(visit), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not monitors:
            monitors.append(self._fallback_monitor())
        topology = MonitorTopology.from_monitors(monitors)
        with self._state_lock:
            self._topology = topology
        return topology

    def _monitor_scale(self, hmonitor: int) -> float:
        if self._shcore is None:
            return 1.0
        try:
            dpi_x = ctypes.c_uint()
            dpi_y = ctypes.c_uint()
            result = self._shcore.GetDpiForMonitor(
                hmonitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
            )
            if result == 0 and dpi_x.value > 0:
                return dpi_x.value / 96.0
        except (OSError, ValueError):
            pass
        return 1.0

    def _fallback_monitor(self) -> Monitor:
        vx, vy = self.user32.GetSystemMetrics(76), self.user32.GetSystemMetrics(77)
        vw, vh = self.user32.GetSystemMetrics(78), self.user32.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            raise CuaError(CUA_REQUIRES_WINDOWS, "Windows reported no screenshot-capable monitors.")
        return Monitor(
            monitor_id=1,
            physical=PhysicalRect(x=int(vx), y=int(vy), width=int(vw), height=int(vh)),
            scale=1.0,
            device="virtual-desktop",
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def release_input(self) -> dict[str, Any]:
        if os.name != "nt" or self.user32 is None:
            return {"released_keys": [], "released_buttons": []}
        with self._state_lock:
            timer, self._input_release_timer = self._input_release_timer, None
            keys = sorted(self._held_keys)
            buttons = sorted(self._held_buttons)
        if timer is not None and timer is not threading.current_thread():
            timer.cancel()
        failed_keys: list[int] = []
        if keys:
            try:
                self._send_key_events([(key, 0x0002, 0) for key in keys], check=False)
            except (OSError, RuntimeError, ValueError):
                failed_keys = keys
        failed_buttons: list[str] = []
        for button in buttons:
            up = _BUTTON_FLAGS[button][1]
            try:
                self._send_mouse_events([(up, 0, 0, 0)], check=False)
            except (OSError, RuntimeError, ValueError):
                failed_buttons.append(button)
        if failed_keys or failed_buttons:
            with self._state_lock:
                self._held_keys.update(failed_keys)
                self._held_buttons.update(failed_buttons)
            self._schedule_input_release()
        return {
            "released_keys": [key for key in keys if key not in failed_keys],
            "released_buttons": [button for button in buttons if button not in failed_buttons],
        }

    def _schedule_input_release(self) -> None:
        """Last-resort release watchdog if action cleanup itself is interrupted."""
        with self._state_lock:
            if not self._held_keys and not self._held_buttons:
                timer, self._input_release_timer = self._input_release_timer, None
                if timer is not None:
                    timer.cancel()
                return
            timer = self._input_release_timer
            if timer is not None:
                timer.cancel()
            timer = threading.Timer(self._input_release_timeout, self.release_input)
            timer.daemon = True
            self._input_release_timer = timer
            timer.start()

    def interrupt(self) -> bool:
        super().interrupt()
        return True

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.release_input()
        except (OSError, RuntimeError, ValueError):
            pass
        with self._state_lock:
            timer, self._input_release_timer = self._input_release_timer, None
        if timer is not None:
            timer.cancel()

    # ------------------------------------------------------------------
    # Unified driver surface
    # ------------------------------------------------------------------
    def screenshot(
        self,
        *,
        target: str = "desktop",
        monitor_id: int | None = None,
        window_id: int | None = None,
        pid: int | None = None,
        coordinate_space: str = "physical",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"target": target, "coordinate_space": coordinate_space}
        if monitor_id is not None:
            args["monitor_id"] = monitor_id
        if window_id is not None:
            args["window_id"] = window_id
        if pid is not None:
            args["pid"] = pid
        return self.capture(args)

    def capture(self, args: dict[str, Any]) -> dict[str, Any]:
        """Capture desktop/monitor/window and return the legacy observation payload."""
        self._check_guard()
        if os.name != "nt" or self.user32 is None:
            raise CuaError(
                CUA_REQUIRES_WINDOWS, "Computer Use requires the active Windows desktop session."
            )
        import mss
        import mss.tools

        target = args.get("target", "desktop")
        with mss.MSS() as capture:
            monitors = [dict(m) for m in capture.monitors[1:]]
            if not monitors:
                raise RuntimeError("Windows reported no screenshot-capable monitors")
            if target == "desktop":
                monitor = dict(capture.monitors[0])
            elif target == "monitor":
                index = int(args.get("monitor_id", 1))
                if index < 1 or index >= len(capture.monitors):
                    raise ValueError(
                        f"monitor_id must be between 1 and {len(capture.monitors) - 1}"
                    )
                monitor = dict(capture.monitors[index])
            else:
                hwnd_value = (
                    args["window_id"] if target == "window" else self.user32.GetForegroundWindow()
                )
                hwnd = int(hwnd_value or 0)
                if not hwnd or not self.user32.IsWindow(hwnd):
                    raise ValueError("No valid target window is available")
                rect = _RECT()
                if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    raise ctypes.WinError(ctypes.get_last_error())
                monitor = {
                    "left": rect.left,
                    "top": rect.top,
                    "width": rect.right - rect.left,
                    "height": rect.bottom - rect.top,
                }
                if monitor["width"] <= 0 or monitor["height"] <= 0:
                    raise ValueError("Target window has no drawable bounds")
            shot = capture.grab(monitor)
            png = mss.tools.to_png(shot.rgb, shot.size)
        self._check_guard()
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        image_id = str(uuid.uuid4())
        image_path = self.artifact_dir / f"{image_id}.png"
        image_path.write_bytes(png)
        self._artifacts.append(image_path)
        self._cleanup_artifacts()
        cursor = _POINT()
        if not self.user32.GetCursorPos(ctypes.byref(cursor)):
            raise ctypes.WinError(ctypes.get_last_error())
        foreground = int(self.user32.GetForegroundWindow() or 0)
        try:
            topology = self.monitor_topology()
            dpi_payload = topology.as_dict()
            monitor_entry = topology.monitor_at_physical(monitor["left"], monitor["top"])
            scale = monitor_entry.scale if monitor_entry else 1.0
        except (OSError, ValueError, CuaError):
            dpi_payload = {}
            scale = 1.0
        mapping = ScreenshotMapping(
            physical=PhysicalRect(
                x=int(monitor["left"]),
                y=int(monitor["top"]),
                width=int(monitor["width"]),
                height=int(monitor["height"]),
            ),
            image_width=int(shot.width),
            image_height=int(shot.height),
            scale=scale,
        )
        observation = {
            "observation_id": image_id,
            "target": target,
            "monitor": monitor,
            "monitors": monitors,
            "coordinate_space": "virtual_desktop_physical_pixels",
            "screenshot_mapping": mapping.as_dict(),
            "dpi": dpi_payload,
            "cursor": {"x": cursor.x, "y": cursor.y},
            "foreground_window_id": foreground,
            "windows": self.list_windows(),
            "artifact_path": str(image_path),
            "image_size": {"width": shot.width, "height": shot.height},
        }
        data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        return {
            "data": {**observation, "_image_data_url": data_url},
            "content": [{"type": "text", "text": json.dumps(observation, ensure_ascii=False)}],
            "is_error": False,
        }

    def click(self, *, x: int, y: int, button: str = "left", **kwargs: Any) -> dict[str, Any]:
        return self.mouse({"action": "click", "x": x, "y": y, "button": button, **kwargs})

    def double_click(
        self, *, x: int, y: int, button: str = "left", **kwargs: Any
    ) -> dict[str, Any]:
        return self.mouse({"action": "double_click", "x": x, "y": y, "button": button, **kwargs})

    def right_click(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        return self.mouse({"action": "click", "x": x, "y": y, "button": "right", **kwargs})

    def move(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        return self.mouse({"action": "move", "x": x, "y": y, **kwargs})

    def drag(
        self,
        *,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        button: str = "left",
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self.mouse(
            {
                "action": "drag",
                "from_x": from_x,
                "from_y": from_y,
                "x": to_x,
                "y": to_y,
                "button": button,
                **kwargs,
            }
        )

    def scroll(
        self,
        *,
        x: int | None = None,
        y: int | None = None,
        amount: int = 0,
        horizontal: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "action": "scroll",
            "amount": amount,
            "horizontal": horizontal,
            **kwargs,
        }
        if x is not None:
            args["x"] = x
        if y is not None:
            args["y"] = y
        return self.mouse(args)

    def type_text(self, *, text: str, **kwargs: Any) -> dict[str, Any]:
        return self.keyboard({"action": "type", "text": text})

    def hotkey(self, *, keys: list[str] | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
        return self.keyboard({"action": "hotkey", "keys": list(keys)})

    def key(self, *, action: str, key: str, **kwargs: Any) -> dict[str, Any]:
        return self.keyboard({"action": action, "key": key})

    def window_list(self) -> list[dict[str, Any]]:
        self._check_guard()
        return self._windows()

    def focus_window(self, *, window_id: int) -> dict[str, Any]:
        self._focus_window(int(window_id))
        return {"action": "focus", "window_id": int(window_id)}

    def window_action(
        self,
        *,
        action: str,
        window_id: int | None = None,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"action": action}
        if window_id is not None:
            args["window_id"] = window_id
        for name, value in (("x", x), ("y", y), ("width", width), ("height", height)):
            if value is not None:
                args[name] = value
        return self.window(args)

    def read_clipboard(self) -> dict[str, Any]:
        return self.clipboard({"action": "read"})

    def write_clipboard(self, *, text: str) -> dict[str, Any]:
        return self.clipboard({"action": "write", "text": text})

    # ------------------------------------------------------------------
    # Windows
    # ------------------------------------------------------------------
    def list_windows(self) -> list[dict[str, Any]]:
        return self._windows()

    def _windows(self) -> list[dict[str, Any]]:
        windows: list[dict[str, Any]] = []
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def visit(hwnd: int, _param: int) -> bool:
            if not self.user32.IsWindowVisible(hwnd):
                return True
            title_len = self.user32.GetWindowTextLengthW(hwnd)
            title_buf = ctypes.create_unicode_buffer(max(title_len + 1, 2))
            self.user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
            rect = _RECT()
            if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            pid = ctypes.c_ulong()
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process_name = ""
            handle = self.kernel32.OpenProcess(0x1000, False, pid.value)
            if handle:
                try:
                    image_buf = ctypes.create_unicode_buffer(32768)
                    size = ctypes.c_ulong(len(image_buf))
                    if self.kernel32.QueryFullProcessImageNameW(
                        handle, 0, image_buf, ctypes.byref(size)
                    ):
                        process_name = Path(image_buf.value).name
                finally:
                    self.kernel32.CloseHandle(handle)
            bounds = {
                "x": rect.left,
                "y": rect.top,
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
            }
            if bounds["width"] > 0 and bounds["height"] > 0:
                windows.append(
                    {
                        "window_id": int(hwnd),
                        "title": title_buf.value,
                        "process_name": process_name,
                        "pid": pid.value,
                        "bounds": bounds,
                        "visible": True,
                        "minimized": bool(self.user32.IsIconic(hwnd)),
                        "maximized": bool(self.user32.IsZoomed(hwnd)),
                    }
                )
            return True

        if not self.user32.EnumWindows(callback_type(visit), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return windows

    def window_record(self, hwnd: int) -> dict[str, Any]:
        rect = _RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        title = ctypes.create_unicode_buffer(max(self.user32.GetWindowTextLengthW(hwnd) + 1, 2))
        self.user32.GetWindowTextW(hwnd, title, len(title))
        pid = ctypes.c_ulong()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return {
            "window_id": hwnd,
            "title": title.value,
            "pid": pid.value,
            "bounds": {
                "x": rect.left,
                "y": rect.top,
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
            },
            "visible": bool(self.user32.IsWindowVisible(hwnd)),
            "minimized": bool(self.user32.IsIconic(hwnd)),
            "maximized": bool(self.user32.IsZoomed(hwnd)),
        }

    def window_show(self, hwnd: int, action: str) -> None:
        self._check_guard()
        show = {"restore": 9, "minimize": 6, "maximize": 3}
        if action not in show:
            raise ValueError(f"Unsupported window action: {action}")
        self.user32.ShowWindow(hwnd, show[action])

    def window_geometry(self, hwnd: int, x: int, y: int, width: int, height: int) -> None:
        self._check_guard()
        if not self.user32.MoveWindow(hwnd, x, y, width, height, True):
            raise ctypes.WinError(ctypes.get_last_error())

    def window_close(self, hwnd: int) -> None:
        self._check_guard()
        if not self.user32.PostMessageW(hwnd, 0x0010, 0, 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def window(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_guard()
        action = args["action"]
        if action == "list":
            windows = self._windows()
            foreground = int(self.user32.GetForegroundWindow() or 0)
            return self._success(
                {"action": action, "foreground_window_id": foreground, "windows": windows}
            )
        hwnd = int(args["window_id"])
        if not self.user32.IsWindow(hwnd):
            raise ValueError(f"Unknown window_id {hwnd}")
        before = self.window_record(hwnd)
        if action in {"restore", "minimize", "maximize"}:
            self.window_show(hwnd, action)
        elif action == "focus":
            self._focus_window(hwnd)
        elif action in {"move", "resize"}:
            rect = before["bounds"]
            x = int(args.get("x", rect["x"]))
            y = int(args.get("y", rect["y"]))
            width = int(args.get("width", rect["width"])) if action == "resize" else rect["width"]
            height = (
                int(args.get("height", rect["height"])) if action == "resize" else rect["height"]
            )
            self.window_geometry(hwnd, x, y, width, height)
        elif action == "close":
            self.window_close(hwnd)
        else:
            raise ValueError(f"Unsupported window action: {action}")
        time.sleep(0.08)
        after = self.window_record(hwnd) if self.user32.IsWindow(hwnd) else None
        return self._success(
            {
                "action": action,
                "window_id": hwnd,
                "before": before,
                "after": after,
                "foreground_window_id": int(self.user32.GetForegroundWindow() or 0),
            }
        )

    def _focus_window(self, hwnd: int) -> None:
        self._check_guard()
        self.user32.ShowWindow(hwnd, 9)
        foreground = self.user32.GetForegroundWindow()
        if foreground == hwnd:
            return
        foreground_thread = (
            self.user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        )
        current_thread = self.kernel32.GetCurrentThreadId()
        attached = bool(
            foreground_thread
            and self.user32.AttachThreadInput(current_thread, foreground_thread, True)
        )
        try:
            self.user32.BringWindowToTop(hwnd)
            self.user32.SetForegroundWindow(hwnd)
            self.user32.SetActiveWindow(hwnd)
            if self.user32.GetForegroundWindow() != hwnd:
                self._send_key(0x12, 0)
                self._send_key(0x12, 0x0002)
                self.user32.SetForegroundWindow(hwnd)
            if self.user32.GetForegroundWindow() != hwnd:
                self.user32.SetWindowPos(
                    hwnd, ctypes.c_void_p(0), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040
                )
                self.user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                self.user32.AttachThreadInput(current_thread, foreground_thread, False)
        if self.user32.GetForegroundWindow() != hwnd:
            raise RuntimeError(f"Windows denied focus activation for window {hwnd}")

    # ------------------------------------------------------------------
    # Mouse
    # ------------------------------------------------------------------
    def mouse(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_guard()
        action = args["action"]
        pos = _POINT()
        self.user32.GetCursorPos(ctypes.byref(pos))
        x, y = int(args.get("x", pos.x)), int(args.get("y", pos.y))
        x, y = self._resolve_point(x, y, args)
        if action == "move_relative":
            x, y = pos.x + int(args.get("dx", 0)), pos.y + int(args.get("dy", 0))
            self._move_mouse(x, y)
        elif action == "move":
            self._move_mouse(x, y)
        elif action in {"click", "double_click", "mouse_down", "mouse_up", "drag"}:
            button = args.get("button", "left")
            if button not in _BUTTON_FLAGS:
                raise ValueError(f"Unsupported mouse button: {button}")
            down, up = _BUTTON_FLAGS[button]
            self._move_mouse(x, y)
            if action == "mouse_down":
                self._send_mouse(down)
            elif action == "mouse_up":
                self._send_mouse(up)
            elif action == "click":
                self._send_mouse(down)
                self._send_mouse(up)
            elif action == "double_click":
                for _ in range(2):
                    self._send_mouse(down)
                    self._send_mouse(up)
                    time.sleep(0.05)
            else:
                start_x, start_y = int(args.get("from_x", pos.x)), int(args.get("from_y", pos.y))
                start_x, start_y = self._resolve_point(start_x, start_y, args)
                self._move_mouse(start_x, start_y)
                self._send_mouse(down)
                self._move_mouse(x, y)
                self._send_mouse(up)
        elif action == "scroll":
            amount = int(args.get("amount", 0))
            if not amount:
                raise ValueError("scroll amount must be nonzero")
            self._move_mouse(x, y)
            horizontal = bool(args.get("horizontal", False))
            self._send_mouse(0x1000 if horizontal else 0x0800, mouse_data=amount)
        else:
            raise ValueError(f"Unsupported mouse action: {action}")
        final = _POINT()
        self.user32.GetCursorPos(ctypes.byref(final))
        return self._success(
            {
                "action": action,
                "coordinates": {"x": final.x, "y": final.y},
                "foreground_window_id": int(self.user32.GetForegroundWindow() or 0),
                "dispatch_status": "sent",
                "possibly_sent": True,
            }
        )

    def _resolve_point(self, x: int, y: int, args: dict[str, Any]) -> tuple[int, int]:
        if str(args.get("coordinate_space") or "physical") != "logical":
            return x, y
        topology = self.monitor_topology()
        return topology.logical_to_physical(x, y)

    def _move_mouse(self, x: int, y: int) -> None:
        self._check_guard()
        vx, vy = self.user32.GetSystemMetrics(76), self.user32.GetSystemMetrics(77)
        vw, vh = self.user32.GetSystemMetrics(78), self.user32.GetSystemMetrics(79)
        if vw <= 1 or vh <= 1 or not (vx <= x < vx + vw and vy <= y < vy + vh):
            raise ValueError(
                f"Coordinates ({x}, {y}) are outside virtual desktop bounds "
                f"({vx}, {vy}, {vw}, {vh})"
            )
        ax = round((x - vx) * 65535 / (vw - 1))
        ay = round((y - vy) * 65535 / (vh - 1))
        self._send_mouse(0x0001 | 0x4000 | 0x8000, ax, ay)

    def _send_mouse(self, flags: int, x: int = 0, y: int = 0, mouse_data: int = 0) -> None:
        self._send_mouse_events([(flags, x, y, mouse_data)])

    def _send_mouse_events(
        self,
        events: list[tuple[int, int, int] | tuple[int, int, int, int]],
        *,
        check: bool = True,
    ) -> None:
        if check:
            self._check_guard()
        inputs_list = []
        for event in events:
            flags, x, y = event[:3]
            mouse_data = event[3] if len(event) == 4 else 0
            with self._state_lock:
                button = _DOWN_FLAGS.get(flags)
                if button is not None:
                    self._held_buttons.add(button)
                up_button = _UP_FLAGS.get(flags)
                if up_button is not None:
                    self._held_buttons.discard(up_button)
            inputs_list.append(_INPUT(type=0, mi=_MOUSEINPUT(x, y, mouse_data, flags, 0, None)))
        self._schedule_input_release()
        inputs = (_INPUT * len(inputs_list))(*inputs_list)
        if self.user32.SendInput(len(inputs), inputs, ctypes.sizeof(_INPUT)) != len(inputs):
            raise ctypes.WinError(ctypes.get_last_error())

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------
    def keyboard(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_guard()
        action = args["action"]
        if action == "type":
            text = str(args.get("text", ""))
            if str(args.get("method", "keys")).lower() == "paste":
                original = self.clipboard({"action": "read"}).get("data", {}).get("text", "")
                sent = False
                paste_error: BaseException | None = None
                try:
                    self.clipboard({"action": "write", "text": text})
                    self._check_guard()
                    sent = True
                    self.keyboard({"action": "hotkey", "keys": ["CTRL", "V"]})
                except Exception as exc:  # noqa: BLE001 - preserve delivery evidence
                    if sent:
                        paste_error = CuaDriverError(
                            CUA_CANCELLED,
                            "Paste was interrupted after dispatch; inspect the target before "
                            "retrying.",
                            details={"possibly_sent": True},
                        )
                        paste_error.__cause__ = exc
                    else:
                        paste_error = exc
                try:
                    # Always return the user's text clipboard to its prior value.
                    self.clipboard({"action": "write", "text": original})
                except Exception as restore_error:  # noqa: BLE001 - report restore failure
                    if paste_error is None:
                        paste_error = CuaDriverError(
                            CUA_CANCELLED,
                            "Paste completed, but the original clipboard could not be restored.",
                            details={"possibly_sent": sent, "clipboard_restored": False},
                        )
                        paste_error.__cause__ = restore_error
                    elif isinstance(paste_error, CuaError):
                        paste_error.details["clipboard_restored"] = False
                        paste_error.details["clipboard_restore_error"] = str(restore_error)
                    else:
                        wrapped = CuaDriverError(
                            CUA_CANCELLED,
                            f"Text input failed and clipboard restoration failed: {paste_error}",
                            details={"possibly_sent": sent, "clipboard_restored": False,
                                     "clipboard_restore_error": str(restore_error)},
                        )
                        wrapped.__cause__ = paste_error
                        paste_error = wrapped
                if paste_error is not None:
                    raise paste_error
                return self._success({"action": "type", "method": "paste",
                                      "text_length": len(text), "clipboard_restored": True,
                                      "possibly_sent": False})
            sent = False
            try:
                for char in text:
                    codepoint = ord(char)
                    units = (
                        [codepoint]
                        if codepoint <= 0xFFFF
                        else [
                            0xD800 + ((codepoint - 0x10000) >> 10),
                            0xDC00 + ((codepoint - 0x10000) & 0x3FF),
                        ]
                    )
                    for unit in units:
                        sent = True
                        self._send_key(0, 0x0004, unit)
                        self._send_key(0, 0x0006, unit)
            except BaseException as exc:
                if sent:
                    raise CuaDriverError(
                        CUA_CANCELLED,
                        "Text input was interrupted after dispatch; inspect the target before "
                        "retrying.",
                        details={"possibly_sent": True},
                    ) from exc
                raise
        elif action in {"press", "down", "up"}:
            key = str(args.get("key", "")).upper()
            vk = self._key_code(key)
            try:
                hold_seconds = float(args.get("hold_seconds") or 0)
            except (TypeError, ValueError):
                hold_seconds = 0.0
            hold_seconds = max(0.0, min(10.0, hold_seconds))
            if action in {"press", "down"}:
                self._send_key_events([(vk, 0, 0)])
                if hold_seconds:
                    self._check_guard()
                    time.sleep(hold_seconds)
            target = self._focused_window()
            if not target:
                raise RuntimeError("No focused window is available for the requested key")
            if action in {"press", "down"}:
                self._post_key(target, vk, key_up=False)
            if action in {"press", "up"}:
                self._send_key_events([(vk, 0x0002, 0)])
                self._post_key(target, vk, key_up=True)
        elif action == "hotkey":
            keys = [str(key).upper() for key in args.get("keys", [])]
            if not keys:
                raise ValueError("hotkey requires keys")
            codes = [self._key_code(key) for key in keys]
            for code in codes:
                self._send_key(code, 0)
                time.sleep(0.01)
            for code in reversed(codes):
                self._send_key(code, 0x0002)
                time.sleep(0.01)
            self._post_hotkey(codes)
        else:
            raise ValueError(f"Unsupported keyboard action: {action}")
        return self._success(
            {
                "action": action,
                "foreground_window_id": int(self.user32.GetForegroundWindow() or 0),
                "text_length": len(str(args.get("text", ""))) if action == "type" else None,
                "hold_seconds": (
                    max(0.0, min(10.0, float(args.get("hold_seconds") or 0)))
                    if action in {"press", "down"} else 0
                ),
                "dispatch_status": "sent",
                "possibly_sent": True,
            }
        )

    @staticmethod
    def _key_code(key: str) -> int:
        if key not in _KEYS:
            raise ValueError(f"Unsupported key name: {key}")
        return _KEYS[key]

    def _send_key(self, vk: int, flags: int, scan: int = 0) -> None:
        self._send_key_events([(vk, flags, scan)])

    def _send_key_events(
        self,
        events: list[tuple[int, int, int]],
        *,
        check: bool = True,
    ) -> None:
        if check:
            self._check_guard()
        for vk, flags, _scan in events:
            if flags & 0x0004 or vk <= 0:
                continue
            with self._state_lock:
                if flags & 0x0002:
                    self._held_keys.discard(vk)
                else:
                    self._held_keys.add(vk)
        self._schedule_input_release()
        inputs = (_INPUT * len(events))(
            *[
                _INPUT(type=1, ki=_KEYBDINPUT(vk, scan, flags, 0, None))
                for vk, flags, scan in events
            ]
        )
        if self.user32.SendInput(len(inputs), inputs, ctypes.sizeof(_INPUT)) != len(inputs):
            raise ctypes.WinError(ctypes.get_last_error())

    def _post_hotkey(self, codes: list[int]) -> None:
        target = self._focused_window()
        if not target:
            raise RuntimeError("No focused window is available for the requested hotkey")
        for code in codes:
            self._post_key(target, code, key_up=False)
        for code in reversed(codes):
            self._post_key(target, code, key_up=True)

    def _focused_window(self) -> int:
        foreground = self.user32.GetForegroundWindow()
        if not foreground:
            return 0
        thread_id = self.user32.GetWindowThreadProcessId(foreground, None)
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not self.user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
            return int(foreground)
        return int(info.hwndFocus or info.hwndActive or foreground)

    def _post_key(self, target: int, vk: int, *, key_up: bool) -> None:
        self._check_guard()
        scan = self.user32.MapVirtualKeyW(vk, 0)
        lparam = 1 | (scan << 16)
        if vk in {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}:
            lparam |= 1 << 24
        message = 0x0101 if key_up else 0x0100
        if key_up:
            lparam |= (1 << 30) | (1 << 31)
        self.user32.SendMessageW(target, message, vk, lparam)

    # ------------------------------------------------------------------
    # Clipboard
    # ------------------------------------------------------------------
    def clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_guard()
        action = args["action"]
        if action == "write":
            text = str(args.get("text", ""))
            if not self.user32.OpenClipboard(None):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                self.user32.EmptyClipboard()
                payload = (text + "\0").encode("utf-16-le")
                memory = self.kernel32.GlobalAlloc(0x0002, len(payload))
                if not memory:
                    raise ctypes.WinError(ctypes.get_last_error())
                pointer = self.kernel32.GlobalLock(memory)
                if not pointer:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    ctypes.memmove(pointer, payload, len(payload))
                finally:
                    self.kernel32.GlobalUnlock(memory)
                if not self.user32.SetClipboardData(13, memory):
                    self.kernel32.GlobalFree(memory)
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self.user32.CloseClipboard()
            return self._success({"action": action, "characters": len(text)})
        if action == "read":
            for _ in range(10):
                if self.user32.OpenClipboard(None):
                    break
                time.sleep(0.02)
            else:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                handle = self.user32.GetClipboardData(13)
                if not handle:
                    return self._success({"action": action, "text": ""})
                pointer = self.kernel32.GlobalLock(handle)
                if not pointer:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    text = ctypes.wstring_at(pointer)
                finally:
                    self.kernel32.GlobalUnlock(handle)
            finally:
                self.user32.CloseClipboard()
            return self._success({"action": action, "text": text})
        raise ValueError(f"Unsupported clipboard action: {action}")

    # ------------------------------------------------------------------
    # Accessibility tree / element resolution
    # ------------------------------------------------------------------
    def ax_tree(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        timeout_seconds: float | None = None,
        max_children_per_node: int | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Walk the complete UIA tree for a window/pid under hard limits."""
        self._check_guard()
        if os.name != "nt" or self.user32 is None:
            raise CuaError(
                CUA_REQUIRES_WINDOWS,
                "The full accessibility tree requires the active Windows desktop session.",
            )
        target_window = int(window_id) if window_id is not None else None
        target_pid = int(pid) if pid is not None else None
        if target_window is None and target_pid is None:
            target_window = int(self.user32.GetForegroundWindow() or 0)
            if not target_window:
                raise CuaError(
                    CUA_AX_UNAVAILABLE,
                    "No foreground window is available for the accessibility tree.",
                )
        provider = self._ax_provider
        if provider is None:
            provider = create_windows_uia_provider()
            self._ax_provider = provider
        limits = AxLimits.from_values(
            max_depth=max_depth,
            max_nodes=max_nodes,
            timeout_seconds=timeout_seconds,
            max_children_per_node=max_children_per_node,
        )
        result = build_ax_tree(
            provider,
            window_id=target_window,
            pid=target_pid,
            limits=limits,
            guard=self._check_guard,
        )
        self._check_guard()
        result["driver"] = self.name
        return result

    def locate_element(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        locator: Any = None,
        automation_id: str | None = None,
        name: str | None = None,
        role: str | None = None,
        path: list[int] | tuple[int, ...] | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        timeout_seconds: float | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Resolve a stable locator against a fresh bounded AX tree."""
        tree = self.ax_tree(
            window_id=window_id,
            pid=pid,
            max_depth=max_depth,
            max_nodes=max_nodes,
            timeout_seconds=timeout_seconds,
        )
        node = locate_ax_element(
            tree,
            locator,
            automation_id=automation_id,
            name=name,
            role=role,
            path=list(path) if path is not None else None,
        )
        return {
            "ok": True,
            "driver": self.name,
            "platform": os.name,
            "tree_id": tree.get("tree_id"),
            "node_id": node.get("node_id"),
            "locator": node.get("locator"),
            "element": node,
            "node_count": tree.get("node_count"),
            "truncated": tree.get("truncated"),
        }

    # ------------------------------------------------------------------
    # Allowlisted application launch
    # ------------------------------------------------------------------
    def open_application(
        self,
        *,
        application: str | None = None,
        executable: str | None = None,
        args: list[str] | tuple[str, ...] | None = None,
        activate: bool = False,
        new_instance: bool = False,
        urls: list[str] | tuple[str, ...] | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Launch an allowlisted executable without a shell."""
        self._check_guard()
        if os.name != "nt" or self.user32 is None:
            raise CuaError(
                CUA_REQUIRES_WINDOWS,
                "Opening desktop applications requires the active Windows session.",
            )
        policy = self._launch_policy or ApplicationLaunchPolicy()
        result = launch_application(
            application,
            executable=executable,
            args=args,
            policy=policy,
            guard=self._check_guard,
            window_resolver=self._windows_for_pid,
            focus_window=self._focus_window,
            activate=bool(activate),
            new_instance=bool(new_instance),
            urls=urls,
        )
        self._check_guard()
        result["driver"] = self.name
        return result

    def _windows_for_pid(self, pid: int) -> list[dict[str, Any]]:
        return [window for window in self._windows() if int(window.get("pid") or 0) == int(pid)]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _cleanup_artifacts(self) -> None:
        while len(self._artifacts) > 8:
            old = self._artifacts.pop(0)
            old.unlink(missing_ok=True)

    def discard_artifacts(self) -> None:
        for path in self._artifacts:
            path.unlink(missing_ok=True)
        self._artifacts.clear()

    @staticmethod
    def _success(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "data": data,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "is_error": False,
        }

    @staticmethod
    def error(message: str) -> dict[str, Any]:
        return {
            "data": {"error": message},
            "content": [{"type": "text", "text": message}],
            "is_error": True,
        }


__all__ = ["WindowsCuaDriver", "pywinauto_list_windows"]
