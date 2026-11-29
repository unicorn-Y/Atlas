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
    CUA_DRIVER_FAILED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_DRIVER_UNSUPPORTED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_PENDING,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_REQUIRES_WINDOWS,
    CUA_WINDOW_SCOPE,
    ActionSettler,
    CuaDriverError,
    CuaError,
    CuaPermissionError,
    CuaService,
    FrameRegistry,
    WindowsCuaDriver,
    cua_capabilities,
)
from atlas.cua.tool_schema import _tool  # noqa: F401 - historical re-export

__all__ = ["COMPUTER_TOOLS", "ComputerUseRuntime"]

_BUSY_MESSAGE = (
    "A Computer Use action is already running for this run; "
    "wait for its result before sending another action."
)

#: Drivers selectable through the tool facade.  Anything else is refused --
#: adding a driver requires a factory and an explicit dispatch branch here.
_SELECTABLE_DRIVERS = frozenset({"windows", "cua_sdk"})

#: Window actions understood by the SDK/MCP adapter's window-action tool.
_SDK_WINDOW_ACTIONS = frozenset({"restore", "minimize", "maximize", "move", "resize", "close"})

#: Legacy tool arguments that the SDK adapter can forward as tool properties.
_SDK_TARGET_KEYS = ("window_id", "pid", "monitor_id")
_SDK_ELEMENT_KEYS = ("snapshot_id", "element_token", "element_index", "delivery_mode")

#: Internal tool aliases that map onto the same permission-gated native
#: driver actions.  They are not added to the model-visible schema (the
#: existing ``computer_observe`` / ``computer_window`` surfaces expose the same
#: capabilities via ``include_ax_tree`` and ``action="ax_tree"/"open_app"``).
_AX_TOOL_NAMES = frozenset({"computer_ax_tree"})
_OPEN_APP_TOOL_NAMES = frozenset({"computer_open_app"})


def _configured_driver(config: Any) -> str | None:
    """Soft-read an optional ``computer_use.driver`` selection from config."""
    value = getattr(config, "computer_use_driver", None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter("computer_use.driver", None)
        except (KeyError, TypeError, ValueError):
            value = None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _default_driver(config: Any, explicit: str | None) -> str:
    requested = explicit if explicit not in (None, "") else _configured_driver(config)
    if requested in (None, ""):
        return "windows"
    return str(requested).strip().lower()


class ComputerUseRuntime:
    """Native Windows computer-use facade; every action is gated by ``atlas.cua``."""

    def __init__(
        self,
        artifact_dir: Path | None = None,
        cua_backend: Any = None,
        cua_driver: str | None = None,
    ) -> None:
        config = get_config()
        self.permission_mode = config.computer_use_permission_mode
        self.cua_backend = cua_backend
        # Explicit selection: constructor/config default, overridable per call
        # through ``args["driver"]``.  Unknown names fail closed at dispatch.
        self.driver_name = _default_driver(config, cua_driver)
        # Path.cwd() is core/ when the desktop app launches the backend, which put screenshots
        # into the source tree (core/data/computer-use); use Atlas' data root instead.
        from atlas.config import DATA_ROOT

        self.artifact_dir = artifact_dir or DATA_ROOT / "data" / "computer-use"
        self._artifacts: list[Path] = []
        self._cua_snapshots: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self._frame_registry = FrameRegistry()
        self._action_settler = ActionSettler()
        self._closed = False
        self._run_stops: dict[str, threading.Event] = {}
        self._access_lock = threading.RLock()
        self._thread_state = threading.local()
        self._active_calls: dict[str, asyncio.Task[Any]] = {}
        self._driver: WindowsCuaDriver | None = None
        self._user32: Any = None
        self._kernel32: Any = None
        # The Windows driver stays the default path; only an explicit SDK
        # selection skips its eager construction.
        if os.name == "nt" and self.driver_name != "cua_sdk":
            self._driver = self._create_windows_driver()
            self._user32 = self._driver.user32
            self._kernel32 = self._driver.kernel32
        self.cua = CuaService(
            permission_mode=self.permission_mode,
            manual_approval=None,
            reads_require_grant=True,
            artifact_dir=self.artifact_dir,
            driver_factories={
                "windows": self._ensure_windows_driver,
                "cua_sdk": self._create_cua_sdk_driver,
            },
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

    def _create_cua_sdk_driver(self) -> Any:
        """Lazy SDK driver factory: no native import until an SDK action runs."""
        from atlas.cua.drivers.cua_driver_sdk import CuaDriverSdk

        return CuaDriverSdk(artifact_dir=self.artifact_dir)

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
            if exc.code == CUA_DRIVER_UNAVAILABLE:
                # Fail closed: a requested SDK driver is never replaced by
                # Windows host input control.
                return self._error(
                    f"Computer Use driver is unavailable: {exc.message}",
                    code=exc.code,
                )
            if exc.code == CUA_DRIVER_UNSUPPORTED:
                return self._error(
                    f"{name} is unsupported by the selected Computer Use driver: {exc.message}",
                    code=exc.code,
                )
            return self._error(f"{name} failed: {exc.message}", code=exc.code,
                               details=exc.details)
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
        try:
            driver_name = self._requested_driver(args)
        except CuaError as exc:
            return self._error(exc.message, code=exc.code)
        if driver_name == "cua_sdk":
            # Explicit SDK selection: fail closed inside the driver when the
            # package/platform/host is unavailable; never fall back to Windows.
            if name in _AX_TOOL_NAMES or name in _OPEN_APP_TOOL_NAMES:
                return self._error(
                    f"{name} requires the native Windows UIA driver; the selected "
                    "cua_sdk driver does not publish accessibility-tree or "
                    "application-launch tools.",
                    code=CUA_DRIVER_UNSUPPORTED,
                )
            return await self._execute_sdk(run_id, name, args, grant_id)
        if os.name != "nt" or self._driver is None or self._user32 is None:
            return self._error("Computer Use requires the active Windows desktop session.")
        if name in _AX_TOOL_NAMES:
            return await self.cua.run_guarded(
                run_id,
                grant_id,
                lambda _guard, _driver: self._success(
                    self._run_sync(run_id, self._ax_tree, args)
                ),
                action="ax_tree",
                write=False,
                driver_name="windows",
            )
        if name in _OPEN_APP_TOOL_NAMES:
            return await self.cua.run_guarded(
                run_id,
                grant_id,
                lambda _guard, _driver: self._success(
                    self._run_sync(run_id, self._open_app, args)
                ),
                action="open_application",
                write=True,
                driver_name="windows",
            )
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

    def _requested_driver(self, args: dict[str, Any]) -> str:
        value = args.get("driver")
        if value in (None, ""):
            value = getattr(self, "driver_name", "windows")
        name = str(value).strip().lower()
        if name not in _SELECTABLE_DRIVERS:
            raise CuaError(
                CUA_DRIVER_UNSUPPORTED,
                f"Unknown Computer Use driver {name!r}; selectable drivers: "
                + ", ".join(sorted(_SELECTABLE_DRIVERS))
                + ".",
            )
        return name

    async def _execute_sdk(
        self, run_id: str, name: str, args: dict[str, Any], grant_id: str,
    ) -> dict[str, Any]:
        """Run a legacy tool name on the SDK driver under the unified fence."""

        async def call(guard, driver):
            # The SDK adapter is synchronous internally; the thread hop keeps
            # the event loop responsive while MCP I/O is pending.
            return await asyncio.to_thread(self._call_sdk_action, driver, guard, name, args)

        return await self.cua.run_guarded_async(
            run_id,
            grant_id,
            call,
            action=name,
            write=True,
            driver_name="cua_sdk",
        )

    def _call_sdk_action(
        self, driver: Any, guard: Any, name: str, args: dict[str, Any],
    ) -> dict[str, Any]:
        """Translate one legacy tool call onto the unified SDK driver surface."""
        checkpoint = guard if callable(guard) else (lambda: None)
        checkpoint()
        extra = {
            key: args[key]
            for key in (*_SDK_ELEMENT_KEYS, "window_id", "pid")
            if args.get(key) is not None
        }

        if name == "computer_observe":
            options = {"target": str(args.get("target") or "desktop")}
            for key in _SDK_TARGET_KEYS:
                if args.get(key) is not None:
                    options[key] = int(args[key])
            normalized = self._normalize_cua_result(driver.screenshot(**options))
            checkpoint()
            if normalized["is_error"]:
                message = next(
                    (
                        str(block.get("text"))
                        for block in normalized.get("content", [])
                        if isinstance(block, dict) and block.get("text")
                    ),
                    "cua_sdk screenshot failed",
                )
                raise CuaDriverError(CUA_DRIVER_FAILED, message)
            return normalized

        if name == "computer_window":
            action = str(args.get("action") or "list")
            if action == "list":
                data: Any = {"action": action, "windows": driver.window_list()}
            elif action == "focus":
                data = driver.focus_window(window_id=self._sdk_window_id(args))
            elif action in _SDK_WINDOW_ACTIONS:
                geometry = {
                    key: int(args[key])
                    for key in ("x", "y", "width", "height")
                    if args.get(key) is not None
                }
                data = driver.window_action(
                    action=action,
                    window_id=self._sdk_window_id(args),
                    **geometry,
                )
            else:
                raise CuaError(
                    CUA_DRIVER_UNSUPPORTED,
                    f"cua_sdk does not support window action {action!r}.",
                )
            checkpoint()
            return self._success(data if isinstance(data, dict) else {"windows": data})

        if name == "computer_mouse":
            action = str(args.get("action") or "")
            button = str(args.get("button") or "left")
            if action in {"click", "double_click"}:
                x, y = self._sdk_xy(args)
                method = driver.click if action == "click" else driver.double_click
                data = method(x=x, y=y, button=button, **extra)
            elif action == "move":
                x, y = self._sdk_xy(args)
                data = driver.move(x=x, y=y, **extra)
            elif action == "drag":
                x, y = self._sdk_xy(args)
                data = driver.drag(
                    from_x=int(args.get("from_x", x)),
                    from_y=int(args.get("from_y", y)),
                    to_x=x,
                    to_y=y,
                    button=button,
                    **extra,
                )
            elif action == "scroll":
                scroll_args: dict[str, Any] = {}
                for key in ("x", "y"):
                    if args.get(key) is not None:
                        scroll_args[key] = int(args[key])
                data = driver.scroll(
                    amount=int(args.get("amount", 0)),
                    horizontal=bool(args.get("horizontal", False)),
                    **scroll_args,
                    **extra,
                )
            else:
                raise CuaError(
                    CUA_DRIVER_UNSUPPORTED,
                    f"cua_sdk does not support mouse action {action!r} "
                    "(mouse_down/mouse_up/move_relative need a driver-specific tool).",
                )
            checkpoint()
            return self._success(data if isinstance(data, dict) else {"result": data})

        if name == "computer_keyboard":
            action = str(args.get("action") or "")
            element = {
                key: args[key]
                for key in (*_SDK_ELEMENT_KEYS, "window_id", "pid")
                if args.get(key) is not None
            }
            if action == "type":
                data = driver.type_text(text=str(args.get("text", "")), **element)
            elif action == "press":
                if not args.get("key"):
                    raise ValueError("computer_keyboard action='press' requires key")
                data = driver.key(action="press", key=str(args["key"]), **element)
            elif action == "hotkey":
                keys = [str(key) for key in (args.get("keys") or [])]
                if not keys:
                    raise ValueError("computer_keyboard action='hotkey' requires keys")
                data = driver.hotkey(keys=keys, **element)
            else:
                raise CuaError(
                    CUA_DRIVER_UNSUPPORTED,
                    f"cua_sdk does not support keyboard action {action!r}.",
                )
            checkpoint()
            return self._success(data if isinstance(data, dict) else {"result": data})

        if name == "computer_clipboard":
            action = str(args.get("action") or "")
            if action == "read":
                data = driver.read_clipboard()
            elif action == "write":
                data = driver.write_clipboard(text=str(args.get("text", "")))
            else:
                raise CuaError(
                    CUA_DRIVER_UNSUPPORTED,
                    f"cua_sdk does not support clipboard action {action!r}.",
                )
            checkpoint()
            return self._success(data if isinstance(data, dict) else {"result": data})

        raise CuaError(CUA_DRIVER_UNSUPPORTED, f"Unknown Computer Use tool: {name}")

    @staticmethod
    def _sdk_xy(args: dict[str, Any]) -> tuple[int, int]:
        if args.get("x") is None or args.get("y") is None:
            raise ValueError("Computer Use mouse actions require integer x and y")
        return int(args["x"]), int(args["y"])

    @staticmethod
    def _sdk_window_id(args: dict[str, Any]) -> int:
        if args.get("window_id") is None:
            raise ValueError("Computer Use window actions require window_id")
        return int(args["window_id"])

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
            result = action(args)
            if action in {self._mouse, self._keyboard}:
                # Capture-based polling gives the native UI a short convergence
                # window; ActionSettler returns early as soon as frames stabilize.
                settled = self._action_settler.wait_sync(
                    lambda: self._driver.capture({"target": "desktop"})
                    .get("data", {}).get("_image_data_url")
                )
                if isinstance(result, dict) and isinstance(result.get("data"), dict):
                    result["data"]["settled"] = settled
            return result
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
        data = result.get("data") if isinstance(result, dict) else None
        if isinstance(data, dict) and args.get("include_ax_tree"):
            # An explicitly requested AX tree is fail-closed: if UIA is
            # unavailable the observation itself fails instead of silently
            # looking like a screenshot with no controls.
            ax_window = int(args.get("window_id") or data.get("foreground_window_id") or 0)
            data["ax_tree"] = self._driver.ax_tree(  # type: ignore[union-attr]
                window_id=ax_window or None,
                pid=args.get("pid"),
                max_depth=args.get("ax_max_depth"),
                max_nodes=args.get("ax_max_nodes"),
                timeout_seconds=args.get("ax_timeout_seconds"),
            )
        if isinstance(data, dict):
            window_id = int(args.get("window_id") or 0) or None
            geometry = None
            if window_id:
                try:
                    record = self._window_record(window_id)
                    bounds = record.get("bounds") or {}
                    geometry = tuple(int(bounds[k]) for k in ("x", "y", "width", "height"))
                except (OSError, ValueError, KeyError, TypeError):
                    geometry = None
            semantic = data.get("elements") if isinstance(data.get("elements"), list) else None
            state = {k: v for k, v in data.items()
                     if k not in {"_image_data_url", "artifact_path", "observation_id"}}
            frame, diff = self._frame_registry.issue(
                window_id=window_id, geometry=geometry, semantic=semantic, state=state
            )
            data["frame_id"] = frame.frame_id
            data["diff"] = diff
            content = result.get("content")
            if isinstance(content, list) and content and isinstance(content[0], dict):
                content[0]["text"] = json.dumps(
                    {k: v for k, v in data.items() if k != "_image_data_url"},
                    ensure_ascii=False,
                )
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
        args = dict(args)
        if args.get("frame_id") is not None:
            window_id = int(args.get("window_id") or 0) or None
            geometry = None
            if window_id:
                record = self._window_record(window_id)
                bounds = record.get("bounds") or {}
                geometry = tuple(int(bounds[k]) for k in ("x", "y", "width", "height"))
            self._frame_registry.validate(
                int(args["frame_id"]), window_id=window_id, geometry=geometry
            )
            args.pop("frame_id", None)
        return self._driver.mouse(args)  # type: ignore[union-attr]

    def _keyboard(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._driver.keyboard(args)  # type: ignore[union-attr]

    def _clipboard(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._driver.clipboard(args)  # type: ignore[union-attr]

    def _ax_tree(self, args: dict[str, Any]) -> dict[str, Any]:
        """Bounded UIA tree for the requested window/pid (read-only)."""
        window_id = args.get("window_id")
        pid = args.get("pid")
        if window_id is not None:
            try:
                window_id = int(window_id)
            except (TypeError, ValueError):
                raise ValueError("window_id must be an integer")
        if pid is not None:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                raise ValueError("pid must be an integer")
        return self._driver.ax_tree(  # type: ignore[union-attr]
            window_id=window_id,
            pid=pid,
            max_depth=args.get("max_depth", args.get("ax_max_depth")),
            max_nodes=args.get("max_nodes", args.get("ax_max_nodes")),
            timeout_seconds=args.get(
                "timeout_seconds", args.get("ax_timeout_seconds")
            ),
        )

    def _locate_element(self, args: dict[str, Any]) -> dict[str, Any]:
        """Resolve a stable locator (automationId / name+role / path)."""
        path = args.get("element_path", args.get("path"))
        if path is not None and not isinstance(path, (list, tuple)):
            raise ValueError("element_path must be an array of child indices")
        return self._driver.locate_element(  # type: ignore[union-attr]
            window_id=args.get("window_id"),
            pid=args.get("pid"),
            locator=args.get("locator"),
            automation_id=args.get("automation_id"),
            name=args.get("name"),
            role=args.get("role"),
            path=list(path) if path is not None else None,
            max_depth=args.get("max_depth", args.get("ax_max_depth")),
            max_nodes=args.get("max_nodes", args.get("ax_max_nodes")),
            timeout_seconds=args.get(
                "timeout_seconds", args.get("ax_timeout_seconds")
            ),
        )

    def _open_app(self, args: dict[str, Any]) -> dict[str, Any]:
        """Launch an allowlisted application without a shell."""
        application = args.get("application")
        if application is not None:
            application = str(application).strip()
        raw_args = args.get("application_args", args.get("args"))
        if raw_args is not None and not isinstance(raw_args, (list, tuple)):
            raise ValueError("application_args must be an array of strings")
        return self._driver.open_application(  # type: ignore[union-attr]
            application=application or None,
            executable=args.get("executable"),
            args=list(raw_args) if raw_args is not None else None,
            activate=bool(args.get("activate", False)),
            new_instance=bool(args.get("new_instance", False)),
            urls=args.get("urls"),
        )

    def _cleanup_artifacts(self) -> None:
        while len(self._artifacts) > 8:
            old = self._artifacts.pop(0)
            old.unlink(missing_ok=True)

    def _window(self, args: dict[str, Any]) -> dict[str, Any]:
        # Kept as the thin orchestration layer so existing monkeypatched
        # ``_focus_window``/``_window_record`` hooks keep working.
        self._check_stop()
        action = args["action"]
        if action == "ax_tree":
            return self._success(self._ax_tree(args))
        if action == "locate_element":
            return self._success(self._locate_element(args))
        if action == "open_app":
            return self._success(self._open_app(args))
        if action == "list_apps":
            from atlas.cua.app_observation import list_applications

            foreground = int(self._user32.GetForegroundWindow() or 0)
            apps = list_applications(self._windows(), focused_window_id=foreground)
            return self._success({"action": action, "foreground_window_id": foreground, "applications": apps})
        if action == "observe_app":
            from atlas.cua.app_observation import observe_application

            foreground = int(self._user32.GetForegroundWindow() or 0)
            return self._success(observe_application(
                self._driver,
                self._frame_registry,
                app_id=args.get("app_id"),
                pid=args.get("pid"),
                window_id=args.get("window_id"),
                focused_window_id=foreground,
                include_screenshot=args.get("include_screenshot", True),
                include_ax_tree=args.get("include_ax_tree", True),
                max_depth=args.get("max_depth"),
                max_nodes=args.get("max_nodes"),
                timeout_seconds=args.get("timeout_seconds"),
            ))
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

        plan: dict[str, Any] | None = None
        if name in {"computer_keyboard", "computer_mouse"} and args.get("strategy") is not None:
            from atlas.cua.action_strategy import plan_input_strategy

            action = str(args.get("action") or "")
            element_addressed = bool(args.get("element_token")) or args.get("element_index") is not None
            # An explicit strategy opts into the new planner.  Without it the
            # historical targeted/background path is preserved for compatibility.
            plan = plan_input_strategy(
                action,
                element_addressed=element_addressed,
                a11y_available=self.cua_backend is not None,
                requested=args.get("strategy"),
            )
            if plan["delivery"] == "event":
                checkpoint()
                return await asyncio.to_thread(
                    self._keyboard if name == "computer_keyboard" else self._mouse, args,
                )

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
                        "dispatch_status": "sent",
                        "possibly_sent": True,
                    })
        if (
            normalized["is_error"]
            and plan is not None
            and "event" in plan["attempts"]
            and self._should_fall_back_to_events(normalized)
        ):
            # Accessibility delivery failed for a non-authorization reason;
            # auto mode may use real input events.  a11y-only requests never
            # reach this branch because their attempts exclude "event".
            checkpoint()
            return await asyncio.to_thread(
                self._keyboard if name == "computer_keyboard" else self._mouse, args,
            )
        checkpoint()
        return normalized

    @staticmethod
    def _should_fall_back_to_events(result: dict[str, Any]) -> bool:
        detail = json.dumps(result, ensure_ascii=False, default=str).casefold()
        denied_markers = (
            "permission", "unauthorized", "denied", "revoked", "expired",
            "cancelled", "canceled", "stopped",
        )
        return not any(marker in detail for marker in denied_markers)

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
    def _error(message: str, *, code: str | None = None,
               details: dict[str, Any] | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {"error": message}
        if code:
            data["code"] = code
        if details:
            data.update(details)
        return {
            "data": data,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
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

    def capabilities(self) -> dict[str, Any]:
        """AX / open-application / broker capability advertisement."""
        return cua_capabilities(service=self.cua)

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
