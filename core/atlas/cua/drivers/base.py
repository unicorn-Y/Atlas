"""Unified CUA driver contract (DSH ``cua`` + ``cua-windows`` parity).

Both the native Windows driver and the Cua Driver SDK/MCP adapter implement the
same surface: screenshot, pointer input, keyboard input, window discovery and
focus, plus an explicit ``release_input``/``interrupt``/``close`` lifecycle.
The coordinator (:mod:`atlas.cua.service`) owns leases and permission checks;
drivers only execute already-authorized steps and re-check the injected
``guard`` between steps so a revoke interrupts a running action.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import CUA_DRIVER_UNSUPPORTED, CuaAbortError, CuaDriverError

Guard = Callable[[], None]


class CuaDriver:
    """Base class for every Computer Use driver (sync execution surface)."""

    name = "base"
    requires_windows = False
    #: Shared backends (an externally owned SDK client) are not closed per lease.
    shared = False

    def __init__(
        self,
        *,
        artifact_dir: Path | None = None,
        guard: Guard | None = None,
    ) -> None:
        self.artifact_dir = artifact_dir
        self.guard = guard
        self._interrupted = threading.Event()

    # -- lifecycle helpers ----------------------------------------------
    def _check_guard(self) -> None:
        if self._interrupted.is_set():
            raise CuaAbortError("CUA_CANCELLED", "Computer Use action was interrupted.")
        if self.guard is not None:
            self.guard()

    def interrupt(self) -> bool:
        """Ask a running action to stop as soon as it re-checks the guard."""
        self._interrupted.set()
        try:
            self.release_input()
        except (OSError, RuntimeError, ValueError):
            pass
        return True

    def release_input(self) -> dict[str, Any]:
        """Release every held modifier/button; safe to call repeatedly."""
        return {"released_keys": [], "released_buttons": []}

    def close(self) -> None:
        """Release input state and handles; must be idempotent."""

    def capabilities(self) -> dict[str, Any]:
        return {
            "driver": self.name,
            "platform": "win32" if self.requires_windows else "unknown",
            "system_pointer": True,
            "methods": [
                "screenshot",
                "click",
                "double_click",
                "right_click",
                "move",
                "drag",
                "scroll",
                "type_text",
                "hotkey",
                "window_list",
                "focus_window",
                "ax_tree",
                "locate_element",
                "open_application",
            ],
            "coordinate_spaces": ["physical", "logical"],
            "features": {
                "ax_tree": False,
                "element_locator": False,
                "open_application": False,
            },
        }

    # -- driver surface ---------------------------------------------------
    def screenshot(
        self,
        *,
        target: str = "desktop",
        monitor_id: int | None = None,
        window_id: int | None = None,
        pid: int | None = None,
        coordinate_space: str = "physical",
    ) -> dict[str, Any]:
        raise self._unsupported("screenshot")

    def click(self, *, x: int, y: int, button: str = "left", **_: Any) -> dict[str, Any]:
        raise self._unsupported("click")

    def double_click(self, *, x: int, y: int, button: str = "left", **_: Any) -> dict[str, Any]:
        raise self._unsupported("double_click")

    def right_click(self, *, x: int, y: int, **_: Any) -> dict[str, Any]:
        raise self._unsupported("right_click")

    def move(self, *, x: int, y: int, **_: Any) -> dict[str, Any]:
        raise self._unsupported("move")

    def drag(
        self,
        *,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        button: str = "left",
        **_: Any,
    ) -> dict[str, Any]:
        raise self._unsupported("drag")

    def scroll(
        self,
        *,
        x: int | None = None,
        y: int | None = None,
        amount: int = 0,
        horizontal: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        raise self._unsupported("scroll")

    def type_text(self, *, text: str, **_: Any) -> dict[str, Any]:
        raise self._unsupported("type_text")

    def hotkey(self, *, keys: list[str] | tuple[str, ...], **_: Any) -> dict[str, Any]:
        raise self._unsupported("hotkey")

    def key(self, *, action: str, key: str, **_: Any) -> dict[str, Any]:
        raise self._unsupported("key")

    def window_list(self) -> list[dict[str, Any]]:
        raise self._unsupported("window_list")

    def focus_window(self, *, window_id: int) -> dict[str, Any]:
        raise self._unsupported("focus_window")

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
        raise self._unsupported("window_action")

    def read_clipboard(self) -> dict[str, Any]:
        raise self._unsupported("read_clipboard")

    def write_clipboard(self, *, text: str) -> dict[str, Any]:
        raise self._unsupported("write_clipboard")

    def ax_tree(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
        timeout_seconds: float | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        raise self._unsupported("ax_tree")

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
        **_: Any,
    ) -> dict[str, Any]:
        raise self._unsupported("locate_element")

    def open_application(
        self,
        *,
        application: str | None = None,
        executable: str | None = None,
        args: list[str] | tuple[str, ...] | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        raise self._unsupported("open_application")

    def _unsupported(self, method: str) -> CuaDriverError:
        return CuaDriverError(
            CUA_DRIVER_UNSUPPORTED,
            f"Driver {self.name!r} does not implement {method}.",
        )


__all__ = ["CuaDriver", "Guard"]
