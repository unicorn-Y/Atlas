"""Windows desktop tool facade over the unified :mod:`atlas.cua` service.

The historical 1300-line module contained its own ``ctypes`` driver startup,
SendInput implementation, DPI awareness setup, screenshot pipeline and
per-run grant bookkeeping.  That implementation now lives exactly once in
``atlas.cua.drivers.windows.WindowsCuaDriver``; this module keeps the model
facing tool names and the private hooks the existing test-suite exercises, and
delegates every action to :class:`atlas.cua.service.CuaService` (permissions,
session leases, generation-fenced cancellation, audit).
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from atlas.config import get_config
from atlas.cua import (
    COMPUTER_TOOLS,
    CUA_CANCELLED,
    CUA_DISABLED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_PENDING,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_REQUIRES_WINDOWS,
    CUA_WINDOW_SCOPE,
    CuaError,
    CuaPermissionError,
    CuaService,
    WindowsCuaDriver,
)
from atlas.cua.tool_schema import _tool  # noqa: F401 - historical re-export

__all__ = ["COMPUTER_TOOLS", "ComputerUseRuntime"]

_BUSY_MESSAGE = (
    "A Computer Use action is already running for this run; "
    "wait for its result before sending another action."
)


class ComputerUseRuntime:
    """Native Windows computer-use facade; every action is gated by ``atlas.cua``."""

    def __init__(self, artifact_dir: Path | None = None, cua_backend: Any = None) -> None:
        self.permission_mode = get_config().computer_use_permission_mode
        self.cua_backend = cua_backend
        # Path.cwd() is core/ when the desktop app launches the backend, which put screenshots
        # into the source tree (core/data/computer-use); use Atlas' data root instead.
        from atlas.config import DATA_ROOT

        self.artifact_dir = artifact_dir or DATA_ROOT / "data" / "computer-use"
        self._artifacts: list[Path] = []
        self._cua_snapshots: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self._closed = False
        self._run_stops: dict[str, threading.Event] = {}
        self._access_lock = threading.RLock()
        self._thread_state = threading.local()
        self._active_calls: dict[str, asyncio.Task[Any]] = {}
        self._driver: WindowsCuaDriver | None = None
        self._user32: Any = None
        self._kernel32: Any = None
        if os.name == "nt":
            self._driver = self._create_windows_driver()
            self._user32 = self._driver.user32
            self._kernel32 = self._driver.kernel32
        self.cua = CuaService(
            permission_mode=self.permission_mode,
            manual_approval=None,
            reads_require_grant=True,
            artifact_dir=self.artifact_dir,
            driver_factories={"windows": self._ensure_windows_driver},
            stop_grace_seconds=0.5,
        )

    # ------------------------------------------------------------------
    # Driver acquisition (one launcher, shared by facade and service lease)
    # ------------------------------------------------------------------
    def _create_windows_driver(self) -> WindowsCuaDriver:
        return WindowsCuaDriver(artifact_dir=self.artifact_dir, guard=self._check_stop)

    def _ensure_windows_driver(self) -> WindowsCuaDriver:
        driver = self._driver
        if driver is None or getattr(driver, "_closed", False):
            driver = self._create_windows_driver()
            self._driver = driver
            self._user32 = driver.user32
            self._kernel32 = driver.kernel32
        return driver

    # ------------------------------------------------------------------
    # Legacy tool surface
    # ------------------------------------------------------------------
    def get_tools_for_llm(self) -> list[dict[str, Any]]:
        return COMPUTER_TOOLS

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, *, run_id: str | None = None,
    ) -> dict[str, Any]:
        if self._closed:
            return self._error("Computer Use runtime is shutting down.")
        args = arguments or {}
        run_key = str(run_id or "").strip()
        if name == "computer_stop":
            if not run_key:
                return self._error("Computer Use stop requires an active run id.")
            return self._success(await self.stop_run(run_key))
        if name == "computer_request_access":
            if not run_key:
                return self._error("Computer Use access requests require an active run id.")
            return await self._request_access(run_key, args)
        if self.permission_mode != "full_access":
            return self._error(
                f"Computer Use is disabled by permission_mode={self.permission_mode!r}."
            )
        if not run_key:
            return self._error("Computer Use actions require an active run id.")
        if self.cua.permissions.is_latched(run_key):
            return self._error("Computer Use was stopped for this run.")
        grant_id = str(args.get("grant_id", ""))
        try:
            self.cua.precheck(
                run_key,
                grant_id,
                write=True,
                window_id=args.get("window_id"),
            )
        except CuaPermissionError as exc:
            return self._error(self._permission_message(exc, run_key), code=exc.code)
        active_call = self._active_calls.get(run_key)
        if active_call is not None and not active_call.done():
            return self._error(_BUSY_MESSAGE)
        action_task = asyncio.create_task(self._execute_action(run_key, name, args, grant_id))
        self._active_calls[run_key] = action_task
        try:
            return await action_task
        except asyncio.CancelledError:
            return self._error("Computer Use action was stopped.")
        except CuaError as exc:
            if exc.code in {CUA_CANCELLED, CUA_PERMISSION_REVOKED}:
                return self._error("Computer Use action was stopped.", code=exc.code)
            if exc.code == CUA_REQUIRES_WINDOWS:
                return self._error("Computer Use requires the active Windows desktop session.")
            return self._error(f"{name} failed: {exc.message}", code=exc.code)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ) as exc:
            message = f"{name} failed: {exc}"
            lowered = str(exc).lower()
            if name == "computer_observe" and any(
                value in lowered
                for value in (
                    "access is denied",
                    "access denied",
                    "screen capture",
                    "capture permission",
                )
            ):
                message += (
                    ". Windows blocked screen capture. Check Windows Settings → "
                    "Privacy & security → Screen capture/Graphics capture, "
                    "allow desktop-app access, then restart Atlas and retry."
                )
            return self._error(message)
        finally:
            if self._active_calls.get(run_key) is action_task:
                self._active_calls.pop(run_key, None)

    async def _execute_action(
        self, run_id: str, name: str, args: dict[str, Any], grant_id: str = "",
    ) -> dict[str, Any]:
        if self.cua.permissions.is_latched(run_id):
            return self._error("Computer Use was stopped for this run.")
        if self.cua_backend is not None and self._is_target_addressed(name, args):

            async def targeted(guard, _driver):
                return await self._call_targeted(name, args, guard)

            return await self.cua.run_guarded_async(
                run_id,
                grant_id,
                targeted,
                action=name,
                write=True,
                driver_name="windows",
            )
        if os.name != "nt" or self._driver is None or self._user32 is None:
            return self._error("Computer Use requires the active Windows desktop session.")
        actions = {
            "computer_observe": self._observe,
            "computer_window": self._window,
            "computer_mouse": self._mouse,
            "computer_keyboard": self._keyboard,
            "computer_clipboard": self._clipboard,
        }
        action = actions.get(name)
        if action is None:
            return self._error(f"Unknown Computer Use tool: {name}")

        def call(_guard, _driver):
            return self._run_sync(run_id, action, args)

        return await self.cua.run_guarded(
            run_id,
            grant_id,
            call,
            action=name,
            write=True,
            driver_name="windows",
        )

    async def _request_access(self, run_id: str, args: dict[str, Any]) -> dict[str, Any]:
        reason = str(args.get("reason", "")).strip()
        scope = str(args.get("scope", ""))
        window_id = args.get("window_id")
        try:
            result = await self.cua.request_access(
                run_id,
                reason=reason,
                scope=scope,
                window_id=window_id,
                wait_timeout=300,
            )
        except CuaPermissionError as exc:
            return self._error(exc.message, code=exc.code)
        return self._success(result)

    def _permission_message(self, exc: CuaPermissionError, run_id: str) -> str:
        if exc.code in {CUA_PERMISSION_REQUIRED, CUA_PERMISSION_EXPIRED}:
            return "Computer Use requires an approved grant_id for this run."
        if exc.code == CUA_PERMISSION_REVOKED:
            if self.cua.permissions.is_latched(run_id):
                return "Computer Use was stopped for this run."
            return "Computer Use permission was revoked; request access again."
        if exc.code == CUA_PERMISSION_PENDING:
            return "Computer Use access is pending approval for this run."
        if exc.code == CUA_PERMISSION_DENIED:
            return "Computer Use access was denied for this run."
        if exc.code == CUA_WINDOW_SCOPE:
            return "This Computer Use grant is limited to its approved window."
        if exc.code == CUA_DISABLED:
            return exc.message
        return exc.message

    # ------------------------------------------------------------------
    # Stop / approval resolution
    # ------------------------------------------------------------------
    def access_requests(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        if pending_only:
            return self.cua.pending_requests()
        return self.cua.permissions.open_requests(pending_only=False)

    def resolve_access_request(self, request_id: str, approve: bool) -> dict[str, Any] | None:
        return self.cua.resolve_request(request_id, approve)

    async def stop_run(self, run_id: str) -> dict[str, Any]:
        stop = self._run_stops.setdefault(run_id, threading.Event())
        stop.set()
        stopped = await self.cua.stop(run_id, latched=True, reason="run_stop")
        task = self._active_calls.get(run_id)
        cancel_requested = False
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            cancel_requested = True
        return {
            "run_id": run_id,
            "stopped": True,
            "inflight_call_cancel_requested": cancel_requested,
            "driver_stop_supported": bool(stopped.get("driver_stop_supported")),
        }

    # ------------------------------------------------------------------
    # Sync action plumbing (tests call these directly)
    # ------------------------------------------------------------------
    def _run_sync(self, run_id: str, action: Any, args: dict[str, Any]) -> dict[str, Any]:
        state = self._thread_state_or_create()
        stop = self._run_stops.get(run_id)
        if stop is None:
            stop = self._run_stops[run_id] = threading.Event()
        state.run_stop = stop
        try:
            self._check_stop()
            return action(args)
        finally:
            state.run_stop = None

    def _thread_state_or_create(self) -> threading.local:
        """Per-thread stop latch, created lazily.

        Instances built via ``__new__`` (tests, unpickling) have no ``__init__``
        and therefore no ``_thread_state``; a missing latch must mean "not
        stopped", never an AttributeError that masks the real action result.
        """
        state = getattr(self, "_thread_state", None)
        if state is None:
            state = threading.local()
            self._thread_state = state
        return state

    def _check_stop(self) -> None:
        state = getattr(self, "_thread_state", None)
        event = getattr(state, "run_stop", None) if state is not None else None
        if event is not None and event.is_set():
            raise InterruptedError("Computer Use was stopped for this run")

    # ------------------------------------------------------------------
    # Native action delegation
    # ------------------------------------------------------------------
    def _windows(self) -> list[dict[str, Any]]:
        return self._driver.list_windows()  # type: ignore[union-attr]

    def _observe(self, args: dict[str, Any]) -> dict[str, Any]:
        result = self._driver.capture(args)  # type: ignore[union-attr]
        path = result.get("data", {}).get("artifact_path")
        if path:
            self._artifacts.append(Path(path))
            self._cleanup_artifacts()
        return result

    def _window_record(self, hwnd: int) -> dict[str, Any]:
        return self._driver.window_record(hwnd)  # type: ignore[union-attr]

    def _focus_window(self, hwnd: int) -> None:
        self._driver.focus_window(window_id=hwnd)  # type: ignore[union-attr]

    def _mouse(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._driver.mouse(args)  # type: ignore[union-attr]

    def _keyboard(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._driver.keyboard(args)  # type: ignore[union-attr]

    def _clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._driver.clipboard(args)  # type: ignore[union-attr]

    def _cleanup_artifacts(self) -> None:
        while len(self._artifacts) > 8:
            old = self._artifacts.pop(0)
            old.unlink(missing_ok=True)

    def _window(self, args: dict[str, Any]) -> dict[str, Any]:
        # Kept as the thin orchestration layer so existing monkeypatched
        # ``_focus_window``/``_window_record`` hooks keep working.
        self._check_stop()
        action = args["action"]
        if action == "list":
            windows = self._windows()
            foreground = int(self._user32.GetForegroundWindow() or 0)
            return self._success(
                {"action": action, "foreground_window_id": foreground, "windows": windows}
            )
        hwnd = int(args["window_id"])
        if not self._user32.IsWindow(hwnd):
            raise ValueError(f"Unknown window_id {hwnd}")
        before = self._window_record(hwnd)
        driver = getattr(self, "_driver", None)
        show = {"restore": 9, "minimize": 6, "maximize": 3}
        if action in show:
            if driver is not None:
                driver.window_show(hwnd, action)
            else:
                self._user32.ShowWindow(hwnd, show[action])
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
            if driver is not None:
                driver.window_geometry(hwnd, x, y, width, height)
            elif not self._user32.MoveWindow(hwnd, x, y, width, height, True):
                raise OSError(ctypes.get_last_error())  # pragma: no cover - legacy __new__ hook
        elif action == "close":
            if driver is not None:
                driver.window_close(hwnd)
            elif not self._user32.PostMessageW(hwnd, 0x0010, 0, 0):
                raise OSError(ctypes.get_last_error())  # pragma: no cover - legacy __new__ hook
        else:
            raise ValueError(f"Unsupported window action: {action}")
        time.sleep(0.08)
        after = self._window_record(hwnd) if self._user32.IsWindow(hwnd) else None
        return self._success(
            {
                "action": action,
                "window_id": hwnd,
                "before": before,
                "after": after,
                "foreground_window_id": int(self._user32.GetForegroundWindow() or 0),
            }
        )

    # ------------------------------------------------------------------
    # Targeted CUA SDK fallback (legacy path, still permission-gated)
    # ------------------------------------------------------------------
    @staticmethod
    def _is_target_addressed(name: str, args: dict[str, Any]) -> bool:
        targeted = bool(args.get("window_id") or args.get("pid"))
        return targeted and (
            name == "computer_observe"
            or name == "computer_keyboard"
            or name == "computer_mouse" and args.get("action") in {"click", "double_click"}
        )

    def _target_identity(self, args: dict[str, Any]) -> tuple[int, int]:
        window_id = int(args.get("window_id") or 0)
        pid = int(args.get("pid") or 0)
        if window_id and not pid and os.name == "nt" and self._user32 is not None:
            for window in self._windows():
                if window["window_id"] == window_id:
                    pid = int(window["pid"])
                    break
        if not window_id or not pid:
            raise ValueError("Targeted Computer Use requires both pid and window_id")
        return pid, window_id

    async def _call_targeted(
        self, name: str, args: dict[str, Any], guard: Any = None,
    ) -> dict[str, Any]:
        def checkpoint() -> None:
            if guard is not None:
                guard()

        checkpoint()
        pid, window_id = self._target_identity(args)
        target_args: dict[str, Any] = {"pid": pid, "window_id": window_id}
        if args.get("element_token"):
            target_args["element_token"] = str(args["element_token"])
        elif args.get("element_index") is not None:
            if not args.get("snapshot_id"):
                raise ValueError("element_index requires the matching snapshot_id")
            target_args["element_index"] = int(args["element_index"])
            target_args["snapshot_id"] = str(args["snapshot_id"])

        if name == "computer_observe":
            cua_name = "get_window_state"
            cua_args = {"pid": pid, "window_id": window_id}
        elif name == "computer_keyboard":
            action = args.get("action")
            cua_name = (
                "set_value"
                if action == "type" and (
                    args.get("element_token") or args.get("element_index") is not None
                )
                else {"type": "type_text", "press": "press_key", "hotkey": "hotkey"}.get(action, "")
            )
            if not cua_name:
                return await asyncio.to_thread(self._keyboard, args)
            cua_args = {**target_args}
            if cua_name != "set_value":
                cua_args["delivery_mode"] = "background"
            if cua_name == "set_value":
                cua_args["value"] = str(args.get("text", ""))
            elif action == "type":
                cua_args["text"] = str(args.get("text", ""))
            elif action == "press":
                cua_args["key"] = str(args.get("key", "")).lower()
            else:
                cua_args["keys"] = [str(key).lower() for key in args.get("keys", [])]
        else:
            action = args.get("action")
            cua_name = "click" if action == "click" else "double_click"
            cua_args = {
                **target_args,
                "button": args.get("button", "left"),
                "count": 2 if action == "double_click" else 1,
                "delivery_mode": "background",
            }
            for coordinate in ("x", "y"):
                if args.get(coordinate) is not None:
                    cua_args[coordinate] = args[coordinate]

        try:
            checkpoint()
            result = await self.cua_backend.call(cua_name, cua_args)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
            AssertionError,
        ):
            if name == "computer_observe" and os.name == "nt" and self._user32 is not None:
                return await asyncio.to_thread(
                    self._observe, {"target": "window", "window_id": window_id},
                )
            raise
        normalized = self._normalize_cua_result(result)
        if name == "computer_observe" and not normalized["is_error"]:
            elements = normalized["data"].get("elements")
            if isinstance(elements, list):
                self._cua_snapshots[(pid, window_id)] = elements
        if normalized["is_error"] and name == "computer_observe" and os.name == "nt":
            return await asyncio.to_thread(
                self._observe, {"target": "window", "window_id": window_id},
            )
        if (
            normalized["is_error"]
            and args.get("delivery_mode") == "foreground"
            and self._background_unavailable(result)
            and cua_name not in {"get_window_state", "set_value"}
        ):
            retry_args = {**cua_args, "delivery_mode": "foreground"}
            checkpoint()
            normalized = self._normalize_cua_result(
                await self.cua_backend.call(cua_name, retry_args)
            )
        if normalized["is_error"] and name == "computer_keyboard" and cua_name == "set_value":
            element = self._snapshot_element(pid, window_id, args)
            if element and element.get("label") and element.get("role"):
                try:
                    updated = await asyncio.to_thread(
                        self._pywinauto_set_value, pid, window_id, element,
                        str(args.get("text", "")),
                    )
                except (
                    ImportError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                ):
                    updated = False
                if updated:
                    return self._success({
                        "action": "type", "backend": "pywinauto_uia",
                        "pid": pid, "window_id": window_id,
                        "element_token": element.get("element_token"),
                        "text_length": len(str(args.get("text", ""))),
                    })
        checkpoint()
        return normalized

    def _snapshot_element(
        self, pid: int, window_id: int, args: dict[str, Any],
    ) -> dict[str, Any] | None:
        elements = self._cua_snapshots.get((pid, window_id), [])
        token = args.get("element_token")
        if token:
            return next((item for item in elements if item.get("element_token") == token), None)
        index = args.get("element_index")
        return next((
            item for item in elements if index is not None
            and item.get("element_index") == int(index)
        ), None)

    @staticmethod
    def _pywinauto_set_value(
        _pid: int, window_id: int, element: dict[str, Any], value: str,
    ) -> bool:
        from pywinauto import Desktop

        wrapper = Desktop(backend="uia").window(handle=window_id).child_window(
            title=str(element["label"]), control_type=str(element["role"]),
        ).wrapper_object()
        if not wrapper.is_enabled():
            return False
        setter = getattr(wrapper, "set_edit_text", None) or getattr(wrapper, "set_value", None)
        if setter is None:
            return False
        setter(value)
        return True

    @staticmethod
    def _background_unavailable(result: dict[str, Any]) -> bool:
        detail = json.dumps(result, ensure_ascii=False, default=str).casefold()
        return "background_unavailable" in detail or (
            "could not find a uia" in detail and "postmessage" in detail
        ) or "background delivery is unavailable" in detail

    @staticmethod
    def _normalize_cua_result(result: dict[str, Any]) -> dict[str, Any]:
        structured = result.get("structured_content") or result.get("structuredContent")
        text = str(result.get("text", ""))
        content = result.get("content") or []
        if isinstance(structured, dict):
            data = structured
        else:
            data = {"result": structured} if structured else {}
        image_data = None
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image" and block.get("data"):
                image_data = (
                    "data:" + str(block.get("mimeType", "image/png"))
                    + ";base64," + str(block["data"])
                )
                break
        if not image_data and isinstance(data.get("screenshot_base64"), str):
            image_data = "data:image/png;base64," + data["screenshot_base64"]
        if image_data:
            data["_image_data_url"] = image_data
        blocks = [
            dict(block) if isinstance(block, dict) else {"type": "text", "text": str(block)}
            for block in content
        ]
        if not blocks and text:
            blocks = [{"type": "text", "text": text}]
        elif structured and text and not any(block.get("text") == text for block in blocks):
            blocks.append({"type": "text", "text": text})
        if not blocks and structured is not None:
            blocks = [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}]
        return {"data": data, "content": blocks, "is_error": bool(result.get("is_error", False))}

    # ------------------------------------------------------------------
    # Result envelopes
    # ------------------------------------------------------------------
    @staticmethod
    def _error(message: str, *, code: str | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"error": message}
        if code:
            data["code"] = code
        return {
            "data": data,
            "content": [{"type": "text", "text": message}],
            "is_error": True,
        }

    @staticmethod
    def _success(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "data": data,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "is_error": False,
        }

    # ------------------------------------------------------------------
    # Inspection and shutdown
    # ------------------------------------------------------------------
    def cua_status(self) -> dict[str, Any]:
        return self.cua.status()

    @property
    def cua_service(self) -> CuaService:
        return self.cua

    async def shutdown(self) -> None:
        self._closed = True
        self._run_stops.clear()
        await self.cua.close()
        driver = self._driver
        discard = getattr(driver, "discard_artifacts", None)
        if callable(discard):
            discard()
        for path in self._artifacts:
            path.unlink(missing_ok=True)
        self._artifacts.clear()
        self._cua_snapshots.clear()


__all__ = ["COMPUTER_TOOLS", "ComputerUseRuntime"]
