"""In-process CUA driver double used by unit tests and the isolated smoke lane.

It implements the same contract as :class:`atlas.cua.drivers.windows.WindowsCuaDriver`
without touching the user's desktop: every action is recorded, held modifiers
and buttons are tracked, and ``guard``/``interrupt`` semantics are identical so
the permission generation checks and emergency release can be tested for real.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .base import CuaDriver


class FakeCuaDriver(CuaDriver):
    name = "fake"

    def __init__(
        self,
        *,
        artifact_dir: Path | None = None,
        guard=None,
        fail_on: set[str] | None = None,
        block_on: str | None = None,
        windows: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(artifact_dir=artifact_dir, guard=guard)
        self.calls: list[dict[str, Any]] = []
        self.held_keys: set[str] = set()
        self.held_buttons: set[str] = set()
        self.release_count = 0
        self.interrupted = False
        self.closed = 0
        self._closed = False
        self._fail_on = set(fail_on or ())
        self._block_on = block_on
        self.entered = threading.Event()
        self.proceed = threading.Event()
        self.windows = windows if windows is not None else [
            {
                "window_id": 101,
                "title": "Fake window",
                "process_name": "fake.exe",
                "pid": 4242,
                "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
                "visible": True,
                "minimized": False,
                "maximized": False,
            }
        ]

    def _record(self, action: str, **payload: Any) -> dict[str, Any]:
        entry = {"action": action, "args": payload}
        self.calls.append(entry)
        return entry

    def _maybe_fail(self, action: str) -> None:
        if action in self._fail_on:
            raise RuntimeError(f"fake driver failed {action}")

    def capabilities(self) -> dict[str, Any]:
        return {**super().capabilities(), "driver": self.name, "fake": True}

    def screenshot(self, **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("screenshot", **kwargs)
        self._maybe_fail("screenshot")
        return {
            "observation_id": "fake-shot",
            "target": kwargs.get("target", "desktop"),
            "image_size": {"width": 800, "height": 600},
            "coordinate_space": "virtual_desktop_physical_pixels",
            "windows": list(self.windows),
            "_image_data_url": "data:image/png;base64,ZmFrZQ==",
        }

    def capture(self, args: dict[str, Any]) -> dict[str, Any]:
        """Legacy observation envelope used by the tool facade."""
        data = self.screenshot(
            target=str(args.get("target", "desktop")),
            monitor_id=args.get("monitor_id"),
            window_id=args.get("window_id"),
            pid=args.get("pid"),
        )
        return {
            "data": data,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "is_error": False,
        }

    def click(self, *, x: int, y: int, button: str = "left", **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("click", x=x, y=y, button=button, **kwargs)
        self.held_buttons.add(button)
        if self._block_on == "click":
            self.entered.set()
            self.proceed.wait(2.0)
        self._check_guard()
        self._maybe_fail("click")
        self.held_buttons.discard(button)
        return {"action": "click", "coordinates": {"x": x, "y": y}, "button": button}

    def double_click(
        self, *, x: int, y: int, button: str = "left", **kwargs: Any
    ) -> dict[str, Any]:
        self._check_guard()
        self._record("double_click", x=x, y=y, button=button, **kwargs)
        self._maybe_fail("double_click")
        return {"action": "double_click", "coordinates": {"x": x, "y": y}}

    def right_click(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("right_click", x=x, y=y, **kwargs)
        self._maybe_fail("right_click")
        return {"action": "right_click", "coordinates": {"x": x, "y": y}}

    def move(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("move", x=x, y=y, **kwargs)
        self._maybe_fail("move")
        return {"action": "move", "coordinates": {"x": x, "y": y}}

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
        self._check_guard()
        self._record(
            "drag", from_x=from_x, from_y=from_y, to_x=to_x, to_y=to_y, button=button, **kwargs
        )
        self._maybe_fail("drag")
        return {"action": "drag", "from": [from_x, from_y], "to": [to_x, to_y]}

    def scroll(
        self,
        *,
        x: int | None = None,
        y: int | None = None,
        amount: int = 0,
        horizontal: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self._check_guard()
        self._record("scroll", x=x, y=y, amount=amount, horizontal=horizontal, **kwargs)
        self._maybe_fail("scroll")
        return {"action": "scroll", "amount": amount}

    def type_text(self, *, text: str, **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("type_text", text=text, length=len(text), **kwargs)
        self._maybe_fail("type_text")
        return {"action": "type", "text_length": len(text)}

    def hotkey(self, *, keys: list[str] | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        names = [str(key).upper() for key in keys]
        self._record("hotkey", keys=names, **kwargs)
        self.held_keys.update(names)
        if self._block_on == "hotkey":
            self.entered.set()
            self.proceed.wait(2.0)
        self._check_guard()
        self._maybe_fail("hotkey")
        self.held_keys.clear()
        return {"action": "hotkey", "keys": names}

    def key(self, *, action: str, key: str, **kwargs: Any) -> dict[str, Any]:
        self._check_guard()
        self._record("key", action=action, key=key, **kwargs)
        self._maybe_fail("key")
        return {"action": action, "key": key}

    def window_list(self) -> list[dict[str, Any]]:
        self._check_guard()
        self._record("window_list")
        return [dict(window) for window in self.windows]

    def window_record(self, window_id: int) -> dict[str, Any]:
        record = next(
            (window for window in self.windows if window.get("window_id") == window_id),
            {
                "window_id": window_id,
                "title": "Fake window",
                "pid": 4242,
                "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
                "visible": True,
                "minimized": False,
                "maximized": False,
            },
        )
        return dict(record)

    def window_show(self, window_id: int, action: str) -> None:
        self._check_guard()
        self._record("window_show", window_id=window_id, action=action)
        self._maybe_fail("window_show")

    def window_geometry(
        self, window_id: int, x: int, y: int, width: int, height: int
    ) -> None:
        self._check_guard()
        self._record(
            "window_geometry", window_id=window_id, x=x, y=y, width=width, height=height
        )
        self._maybe_fail("window_geometry")

    def window_close(self, window_id: int) -> None:
        self._check_guard()
        self._record("window_close", window_id=window_id)
        self._maybe_fail("window_close")

    def focus_window(self, *, window_id: int) -> dict[str, Any]:
        self._check_guard()
        self._record("focus_window", window_id=window_id)
        self._maybe_fail("focus_window")
        return {"action": "focus", "window_id": window_id}

    def window_action(
        self, *, action: str, window_id: int | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self._check_guard()
        self._record("window_action", action=action, window_id=window_id, **kwargs)
        self._maybe_fail("window_action")
        return {"action": action, "window_id": window_id}

    def read_clipboard(self) -> dict[str, Any]:
        self._check_guard()
        self._record("read_clipboard")
        return {"action": "read", "text": ""}

    def write_clipboard(self, *, text: str) -> dict[str, Any]:
        self._check_guard()
        self._record("write_clipboard", text=text)
        return {"action": "write", "characters": len(text)}

    def release_input(self) -> dict[str, Any]:
        keys = sorted(self.held_keys)
        buttons = sorted(self.held_buttons)
        self.held_keys.clear()
        self.held_buttons.clear()
        self.release_count += 1
        self._record("release_input", released_keys=keys, released_buttons=buttons)
        return {"released_keys": keys, "released_buttons": buttons}

    def interrupt(self) -> bool:
        self.interrupted = True
        self.proceed.set()
        try:
            self.release_input()
        except (OSError, RuntimeError, ValueError):
            pass
        return True

    def close(self) -> None:
        if self._closed:
            return
        self.release_input()
        self._closed = True
        self.closed += 1
        self._record("close")


__all__ = ["FakeCuaDriver"]
