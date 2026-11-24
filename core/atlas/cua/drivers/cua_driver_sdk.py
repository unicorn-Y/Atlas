"""Cua Driver SDK / MCP adapter (single implementation for ``CuaBackend``).

The historical ``atlas.capabilities.computer.cua_backend.CuaBackend`` was a
second, independent driver launcher: it owned its own ``cua_driver`` import,
tool catalog and lifecycle.  It now lives here as :class:`CuaDriverSdk`, exposed
both through the async legacy surface (``connect``/``tools``/``call``/``stop``)
and through the unified :class:`~atlas.cua.drivers.base.CuaDriver` sync surface
used by :class:`~atlas.cua.service.CuaService`.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Coroutine
from typing import Any

from ..errors import CUA_DRIVER_FAILED, CUA_DRIVER_UNSUPPORTED, CuaDriverError
from .base import CuaDriver


class _CompletedAwaitable:
    """Awaitable no-op returned by :meth:`CuaDriverSdk.close`.

    The historical ``CuaBackend.close`` was ``async`` and callers (server
    lifespan, deferred startup) await the result.  Disposal now runs
    synchronously for the shared lease contract, so this lets ``await
    backend.close()`` keep working without a second shutdown path.
    """

    def __await__(self):
        return iter(())


def _run_coroutine(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run a coroutine to completion, even when called from an event-loop thread.

    The unified driver surface is synchronous because Windows input is
    synchronous; MCP SDK calls are async.  Service actions already run in a
    worker thread, so ``asyncio.run`` is normally safe.  If a caller does have
    a running loop in this thread, the coroutine is settled on a short-lived
    worker thread instead of deadlocking the loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="atlas-cua-sdk", daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


class CuaDriverSdk(CuaDriver):
    """Async Cua Driver SDK client plus the unified synchronous driver surface."""

    name = "cua_sdk"

    def __init__(self, backend: Any = None, *, guard=None) -> None:
        super().__init__(guard=guard)
        self._driver: Any = backend
        self._tools: list[dict[str, Any]] | None = None

    # -- legacy async surface -------------------------------------------
    async def connect(self) -> dict[str, Any]:
        if self._driver is None:
            from cua_driver import CuaDriver

            self._driver = CuaDriver.create()
        metadata = await self._driver.metadata()
        available = self._driver.is_available()
        metadata_value = (
            metadata.model_dump(mode="json")
            if hasattr(metadata, "model_dump")
            else {
                name: getattr(metadata, name)
                for name in dir(metadata)
                if not name.startswith("_") and not callable(getattr(metadata, name))
            }
        )
        return {"available": bool(available), "metadata": metadata_value}

    async def tools(self) -> list[dict[str, Any]]:
        if self._driver is None:
            await self.connect()
        if self._tools is None:
            raw = await self._driver.list_tools_json()
            result = json.loads(raw) if isinstance(raw, str) else raw
            self._tools = result if isinstance(result, list) else result.get("tools", [])
        return self._tools

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._driver is None:
            await self.connect()
        tool = next((item for item in await self.tools() if item.get("name") == name), None)
        if tool is None:
            raise ValueError(f"Cua Driver does not expose tool {name!r}")
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        properties = schema.get("properties", {})
        supported = {key: value for key, value in arguments.items() if key in properties}
        missing = set(schema.get("required", [])) - supported.keys()
        if missing:
            raise ValueError(f"Cua Driver tool {name!r} requires {sorted(missing)}")
        result = await self._driver.call_tool(name, json.dumps(supported))
        raw = (
            result.model_dump(mode="json", by_alias=True)
            if hasattr(result, "model_dump")
            else None
        )
        if isinstance(raw, dict):
            text = raw.get("text", "")
            structured_content = raw.get(
                "structuredContent", raw.get("structured_content"),
            )
            if structured_content is None:
                structured_json = raw.get("structured_json")
                if structured_json:
                    try:
                        structured_content = json.loads(structured_json)
                    except (TypeError, ValueError):
                        structured_content = None
            return {
                "text": text,
                "content": raw.get("content", []),
                "is_error": raw.get("isError", raw.get("is_error", False)),
                "structured_content": structured_content,
            }
        structured_json = getattr(result, "structured_json", None)
        try:
            structured_content = json.loads(structured_json) if structured_json else None
        except (TypeError, ValueError):
            structured_content = None
        return {
            "text": getattr(result, "text", str(result)),
            "content": getattr(result, "content", []),
            "is_error": getattr(result, "is_error", False),
            "structured_content": structured_content,
        }

    async def stop(self) -> bool:
        """Use a driver cancellation tool when the installed SDK exposes one."""
        if self._driver is None:
            return False
        names = {"stop", "computer_stop", "cancel", "cancel_action"}
        tool = next((item for item in await self.tools() if item.get("name") in names), None)
        if tool is None:
            return False
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        if schema.get("required"):
            return False
        await self._driver.call_tool(tool["name"], "{}")
        return True

    async def aclose(self) -> None:
        if self._driver is not None:
            await self._driver.shutdown()
            self._driver = None

    def close(self) -> Any:
        """Synchronous disposal for the unified lease lifecycle.

        Returns an awaitable no-op so the historical ``await backend.close()``
        call sites keep working without shutting the driver down twice.
        """
        try:
            _run_coroutine(self.aclose())
        except (OSError, RuntimeError, ValueError):
            pass
        return _CompletedAwaitable()

    # -- unified driver surface -----------------------------------------
    def _call_tool_sync(
        self,
        candidates: tuple[str, ...] | str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        self._check_guard()
        names = (candidates,) if isinstance(candidates, str) else candidates
        available = {item.get("name") for item in _run_coroutine(self.tools())}
        name = next((candidate for candidate in names if candidate in available), None)
        if name is None:
            raise CuaDriverError(
                CUA_DRIVER_UNSUPPORTED,
                f"Cua Driver exposes none of {list(names)}.",
            )
        result = _run_coroutine(self.call(name, arguments))
        self._check_guard()
        if result.get("is_error"):
            raise CuaDriverError(
                CUA_DRIVER_FAILED,
                str(result.get("text") or f"Cua Driver tool {name!r} failed"),
            )
        return result

    def screenshot(
        self,
        *,
        target: str = "desktop",
        monitor_id: int | None = None,
        window_id: int | None = None,
        pid: int | None = None,
        coordinate_space: str = "physical",
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if window_id is not None:
            arguments["window_id"] = window_id
        if pid is not None:
            arguments["pid"] = pid
        return self._call_tool_sync(
            ("get_window_state", "screenshot", "capture"), arguments
        )

    def click(self, *, x: int, y: int, button: str = "left", **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync("click", {"x": x, "y": y, "button": button, **kwargs})

    def double_click(
        self, *, x: int, y: int, button: str = "left", **kwargs: Any
    ) -> dict[str, Any]:
        return self._call_tool_sync(
            ("double_click", "click"), {"x": x, "y": y, "button": button, "count": 2, **kwargs}
        )

    def right_click(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync("click", {"x": x, "y": y, "button": "right", **kwargs})

    def move(self, *, x: int, y: int, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("move", "mouse_move"), {"x": x, "y": y, **kwargs})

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
        return self._call_tool_sync(
            "drag",
            {
                "from_x": from_x,
                "from_y": from_y,
                "to_x": to_x,
                "to_y": to_y,
                "button": button,
                **kwargs,
            },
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
        arguments: dict[str, Any] = {"amount": amount, "horizontal": horizontal, **kwargs}
        if x is not None:
            arguments["x"] = x
        if y is not None:
            arguments["y"] = y
        return self._call_tool_sync(("scroll", "mouse_scroll"), arguments)

    def type_text(self, *, text: str, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("type_text", "type"), {"text": text})

    def hotkey(self, *, keys: list[str] | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("hotkey", "press_keys"), {"keys": list(keys)})

    def key(self, *, action: str, key: str, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("press_key", "key"), {"action": action, "key": key})

    def window_list(self) -> list[dict[str, Any]]:
        result = self._call_tool_sync(("list_windows", "windows", "list_windows_v2"), {})
        structured = result.get("structured_content")
        if isinstance(structured, list):
            return structured
        if isinstance(structured, dict) and isinstance(structured.get("windows"), list):
            return structured["windows"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and isinstance(content[0].get("json"), list):
            return content[0]["json"]
        return []

    def focus_window(self, *, window_id: int) -> dict[str, Any]:
        return self._call_tool_sync(
            ("focus_window", "activate_window"), {"window_id": int(window_id)}
        )

    def window_action(
        self, *, action: str, window_id: int | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"action": action, **kwargs}
        if window_id is not None:
            arguments["window_id"] = int(window_id)
        return self._call_tool_sync(("window_action", "window"), arguments)

    def read_clipboard(self) -> dict[str, Any]:
        return self._call_tool_sync(("read_clipboard", "clipboard_read"), {})

    def write_clipboard(self, *, text: str) -> dict[str, Any]:
        return self._call_tool_sync(("write_clipboard", "clipboard_write"), {"text": text})

    def release_input(self) -> dict[str, Any]:
        released: dict[str, Any] = {"released_keys": [], "released_buttons": []}
        if self._driver is None and self._tools is None:
            return released
        try:
            available = {item.get("name") for item in _run_coroutine(self.tools())}
        except (OSError, RuntimeError, ValueError):
            return released
        candidates = (
            name
            for name in ("release_input", "release_modifiers", "release_keys", "release_buttons")
            if name in available
        )
        for name in candidates:
            try:
                _run_coroutine(self.call(name, {}))
            except (OSError, RuntimeError, ValueError, CuaDriverError):
                continue
            released.setdefault("released_tools", []).append(name)
        return released

    def interrupt(self) -> bool:
        if self._driver is None:
            return False
        try:
            return bool(_run_coroutine(self.stop()))
        except (OSError, RuntimeError, ValueError, CuaDriverError):
            return False

    def capabilities(self) -> dict[str, Any]:
        return {
            **super().capabilities(),
            "driver": self.name,
            "platform": "mcp",
        }


__all__ = ["CuaDriverSdk"]
