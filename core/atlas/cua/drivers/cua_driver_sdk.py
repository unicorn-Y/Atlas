"""Cua Driver SDK / MCP adapter (single implementation for ``CuaBackend``).

The historical ``atlas.capabilities.computer.cua_backend.CuaBackend`` was a
second, independent driver launcher: it owned its own ``cua_driver`` import,
tool catalog and lifecycle.  It now lives here as :class:`CuaDriverSdk`, exposed
both through the async legacy surface (``connect``/``tools``/``call``/``stop``)
and through the unified :class:`~atlas.cua.drivers.base.CuaDriver` sync surface
used by :class:`~atlas.cua.service.CuaService`.

Safety contract
---------------
* The native package is imported lazily and only when an action is dispatched;
  constructing the adapter never imports ``cua_driver``.
* If the package is missing, the host platform is unsupported, or the SDK
  reports ``is_available() == False``, every action raises
  ``CuaDriverError(CUA_DRIVER_UNAVAILABLE)``.  There is no silent fallback to
  Windows host input.
* :meth:`CuaDriverSdk.manifest` / :meth:`CuaDriverSdk.probe` return a structured
  :class:`~atlas.cua.drivers.sdk_manifest.SdkManifest` and never leak a raw
  third-party exception.
* ``release_input`` reports exactly what it could release.  Drivers that expose
  no release tool report an empty ``released_tools`` list and
  ``supports_release_input=False`` instead of pretending input was cleared.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Coroutine
from typing import Any

from ..errors import (
    CUA_DRIVER_FAILED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_DRIVER_UNSUPPORTED,
    CuaDriverError,
    CuaError,
)
from . import sdk_manifest
from .base import CuaDriver
from .sdk_manifest import SdkManifest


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


def _create_native_driver() -> Any:
    """Instantiate the in-process SDK runtime (never launches a daemon).

    ``CuaDriver.create`` gained a required ``options`` argument in 0.34; older
    releases were called without it.  Support both shapes so the adapter keeps
    working across the pinned range.
    """
    from cua_driver import CuaDriver as NativeCuaDriver

    try:
        return NativeCuaDriver.create(None)
    except TypeError:
        return NativeCuaDriver.create()


class CuaDriverSdk(CuaDriver):
    """Async Cua Driver SDK client plus the unified synchronous driver surface."""

    name = "cua_sdk"

    def __init__(
        self,
        backend: Any = None,
        *,
        artifact_dir: Any = None,
        guard=None,
    ) -> None:
        super().__init__(artifact_dir=artifact_dir, guard=guard)
        self._driver: Any = backend
        self._tools: list[dict[str, Any]] | None = None
        self._availability: bool | None = None
        self._unavailable_detail: str | None = None
        self._state_lock = threading.RLock()

    # -- legacy async surface -------------------------------------------
    async def connect(self) -> dict[str, Any]:
        """Create/verify the SDK runtime; returns a structured availability payload."""
        if self._driver is None:
            with self._state_lock:
                if self._driver is None and self._unavailable_detail is None:
                    try:
                        self._driver = _create_native_driver()
                    except Exception as exc:  # noqa: BLE001 - third-party startup
                        self._unavailable_detail = (
                            f"cua_driver is unavailable: {exc.__class__.__name__}: {exc}"
                        )
        if self._driver is None:
            return {
                "available": False,
                "metadata": {},
                "detail": self._unavailable_detail or "cua_driver is unavailable.",
            }
        metadata: Any = {}
        available = True
        try:
            metadata_reader = getattr(self._driver, "metadata", None)
            if callable(metadata_reader):
                metadata = await metadata_reader()
            availability_reader = getattr(self._driver, "is_available", None)
            if callable(availability_reader):
                available = bool(availability_reader())
        except Exception as exc:  # noqa: BLE001 - third-party probe
            self._unavailable_detail = (
                f"cua_driver availability probe failed: {exc.__class__.__name__}: {exc}"
            )
            return {"available": False, "metadata": {}, "detail": self._unavailable_detail}
        self._availability = available
        detail = "cua_driver is available"
        if not available:
            detail = "cua_driver reports is_available() == False on this host"
            self._unavailable_detail = detail
        return {
            "available": available,
            "metadata": sdk_manifest.metadata_to_dict(metadata),
            "detail": detail,
        }

    async def _ensure_ready(self) -> None:
        """Fail closed with ``CUA_DRIVER_UNAVAILABLE`` when the runtime is unusable."""
        if self._unavailable_detail is not None:
            raise CuaDriverError(CUA_DRIVER_UNAVAILABLE, self._unavailable_detail)
        if self._driver is None:
            platform = sdk_manifest.current_platform()
            if platform not in sdk_manifest.SUPPORTED_PLATFORMS:
                raise CuaDriverError(
                    CUA_DRIVER_UNAVAILABLE,
                    f"cua_driver does not support platform {platform!r}.",
                )
            payload = await self.connect()
            if not payload.get("available"):
                raise CuaDriverError(
                    CUA_DRIVER_UNAVAILABLE,
                    str(payload.get("detail") or "cua_driver is unavailable."),
                )
        if self._availability is None:
            reader = getattr(self._driver, "is_available", None)
            if callable(reader):
                try:
                    self._availability = bool(reader())
                except Exception as exc:  # noqa: BLE001 - third-party probe
                    self._unavailable_detail = (
                        f"cua_driver availability probe failed: {exc.__class__.__name__}: {exc}"
                    )
                    raise CuaDriverError(
                        CUA_DRIVER_UNAVAILABLE, self._unavailable_detail
                    ) from exc
            else:
                # An injected backend (tests, remote transport) without an
                # availability hook is trusted as-is; the native path always
                # has is_available().
                self._availability = True
        if not self._availability:
            detail = (
                self._unavailable_detail
                or "cua_driver reports is_available() == False on this host"
            )
            self._unavailable_detail = detail
            raise CuaDriverError(CUA_DRIVER_UNAVAILABLE, detail)

    async def tools(self) -> list[dict[str, Any]]:
        await self._ensure_ready()
        if self._tools is None:
            try:
                raw = await self._driver.list_tools_json()
                result = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(result, dict):
                    parsed = result.get("tools", [])
                elif isinstance(result, list):
                    parsed = result
                else:
                    parsed = []
                self._tools = [item for item in parsed if isinstance(item, dict)]
            except CuaDriverError:
                raise
            except Exception as exc:  # noqa: BLE001 - third-party inventory
                raise CuaDriverError(
                    CUA_DRIVER_FAILED,
                    f"cua_driver tool list failed: {exc.__class__.__name__}: {exc}",
                ) from exc
        return self._tools

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        await self._ensure_ready()
        tool = next((item for item in await self.tools() if item.get("name") == name), None)
        if tool is None:
            raise ValueError(f"Cua Driver does not expose tool {name!r}")
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        properties = schema.get("properties", {})
        supported = {key: value for key, value in arguments.items() if key in properties}
        missing = set(schema.get("required", [])) - supported.keys()
        if missing:
            raise ValueError(f"Cua Driver tool {name!r} requires {sorted(missing)}")
        try:
            result = await self._driver.call_tool(name, json.dumps(supported))
        except CuaDriverError:
            raise
        except Exception as exc:  # noqa: BLE001 - third-party transport
            raise CuaDriverError(
                CUA_DRIVER_FAILED,
                f"cua_driver tool {name!r} failed: {exc.__class__.__name__}: {exc}",
            ) from exc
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
        names = set(sdk_manifest.STOP_TOOL_NAMES)
        try:
            tool = next((item for item in await self.tools() if item.get("name") in names), None)
        except CuaError:
            return False
        if tool is None:
            return False
        schema = tool.get("inputSchema", tool.get("input_schema", {}))
        if schema.get("required"):
            return False
        try:
            await self._driver.call_tool(tool["name"], "{}")
        except Exception:  # noqa: BLE001 - best-effort cancellation
            return False
        return True

    async def aclose(self) -> None:
        driver = self._driver
        self._driver = None
        self._tools = None
        self._availability = None
        if driver is not None:
            try:
                await driver.shutdown()
            except Exception:  # noqa: BLE001, S110 - best-effort disposal
                pass

    def close(self) -> Any:
        """Synchronous disposal for the unified lease lifecycle.

        Returns an awaitable no-op so the historical ``await backend.close()``
        call sites keep working without shutting the driver down twice.
        """
        try:
            _run_coroutine(self.aclose())
        except Exception:  # noqa: BLE001, S110 - close must never raise out of a lease
            pass
        return _CompletedAwaitable()

    # -- capability manifest --------------------------------------------
    def manifest(self, *, probe_native: bool = False) -> SdkManifest:
        """Capability snapshot for this adapter; never raises.

        With an attached backend the backend is asked directly.  Without one,
        ``probe_native=False`` only verifies platform + package import;
        ``probe_native=True`` creates the in-process runtime, reads
        ``is_available``/``metadata``/``list_tools_json`` and shuts it down
        again (no daemon, no session).
        """
        return _build_manifest(
            self._driver, self.name, probe_native=probe_native
        )

    @classmethod
    def probe(cls, *, backend: Any = None, probe_native: bool = False) -> SdkManifest:
        """Class-level manifest probe usable before any driver instance exists."""
        return cls(backend=backend).manifest(probe_native=probe_native)

    # -- unified driver surface -----------------------------------------
    def _call_tool_sync(
        self,
        candidates: tuple[str, ...] | str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        self._check_guard()
        if self._unavailable_detail is not None:
            raise CuaDriverError(CUA_DRIVER_UNAVAILABLE, self._unavailable_detail)
        _run_coroutine(self._ensure_ready())
        names = (candidates,) if isinstance(candidates, str) else candidates
        available = {item.get("name") for item in _run_coroutine(self.tools())}
        name = next((candidate for candidate in names if candidate in available), None)
        if name is None:
            raise CuaDriverError(
                CUA_DRIVER_UNSUPPORTED,
                f"Cua Driver exposes none of {list(names)}.",
            )
        try:
            result = _run_coroutine(self.call(name, arguments))
        except CuaError:
            raise
        except Exception as exc:  # noqa: BLE001 - third-party transport/schema
            raise CuaDriverError(
                CUA_DRIVER_FAILED,
                f"Cua Driver tool {name!r} failed: {exc.__class__.__name__}: {exc}",
            ) from exc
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
        direction = (
            ("right" if amount < 0 else "left")
            if horizontal
            else ("down" if amount < 0 else "up")
        )
        arguments: dict[str, Any] = {
            "amount": amount,
            "horizontal": horizontal,
            "direction": direction,
            **kwargs,
        }
        if x is not None:
            arguments["x"] = x
        if y is not None:
            arguments["y"] = y
        return self._call_tool_sync(("scroll", "mouse_scroll"), arguments)

    def type_text(self, *, text: str, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("type_text", "type"), {"text": text, **kwargs})

    def hotkey(self, *, keys: list[str] | tuple[str, ...], **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(("hotkey", "press_keys"), {"keys": list(keys), **kwargs})

    def key(self, *, action: str, key: str, **kwargs: Any) -> dict[str, Any]:
        return self._call_tool_sync(
            ("press_key", "key"), {"action": action, "key": key, **kwargs}
        )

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
            ("focus_window", "activate_window", "bring_to_front"),
            {"window_id": int(window_id)},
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
        """Release held input through every release tool the driver exposes.

        The returned envelope always carries ``released_tools`` and
        ``supports_release_input``.  A driver without a release tool reports an
        empty list and ``False`` -- it must never pretend input was cleared.
        """
        released: dict[str, Any] = {
            "released_keys": [],
            "released_buttons": [],
            "released_tools": [],
            "supports_release_input": False,
        }
        if self._driver is None and self._tools is None:
            return released
        try:
            available = {item.get("name") for item in _run_coroutine(self.tools())}
        except Exception as exc:  # noqa: BLE001 - release must never raise
            released["detail"] = (
                f"cua_driver release probe failed: {exc.__class__.__name__}: {exc}"
            )
            return released
        candidates = [
            name for name in sdk_manifest.RELEASE_TOOL_NAMES if name in available
        ]
        released["supports_release_input"] = bool(candidates)
        for name in candidates:
            try:
                _run_coroutine(self.call(name, {}))
            except Exception:  # noqa: BLE001, S112 - best-effort release
                continue
            released["released_tools"].append(name)
        return released

    def interrupt(self) -> bool:
        if self._driver is None:
            return False
        try:
            return bool(_run_coroutine(self.stop()))
        except Exception:  # noqa: BLE001 - best-effort cancellation
            return False

    def capabilities(self) -> dict[str, Any]:
        tool_names = {item.get("name") for item in (self._tools or [])}
        supports_release = any(
            name in tool_names for name in sdk_manifest.RELEASE_TOOL_NAMES
        )
        return {
            **super().capabilities(),
            "driver": self.name,
            "platform": sdk_manifest.current_platform(),
            "transport": "mcp",
            "supports_release_input": bool(supports_release),
        }


def _build_manifest(
    backend: Any,
    driver_name: str,
    *,
    probe_native: bool,
) -> SdkManifest:
    """Shared manifest implementation for instance/class probes (never raises)."""
    platform = sdk_manifest.current_platform()
    base_metadata: dict[str, Any] = {
        "package": "cua_driver",
        "client": driver_name,
        "supported_platforms": sorted(sdk_manifest.SUPPORTED_PLATFORMS),
    }
    if platform not in sdk_manifest.SUPPORTED_PLATFORMS:
        return SdkManifest.unavailable(
            driver_name,
            f"cua_driver does not support platform {platform!r}.",
            platform=platform,
            metadata=base_metadata,
        )

    transient = None
    if backend is None and probe_native:
        try:
            backend = _create_native_driver()
            transient = backend
        except Exception as exc:  # noqa: BLE001 - third-party startup
            return SdkManifest.unavailable(
                driver_name,
                f"cua_driver runtime failed to start: {exc.__class__.__name__}: {exc}",
                platform=platform,
                metadata=base_metadata,
            )
    try:
        if backend is None:
            try:
                import cua_driver as package
            except Exception as exc:  # noqa: BLE001 - import probe
                return SdkManifest.unavailable(
                    driver_name,
                    f"cua_driver is not installed: {exc.__class__.__name__}: {exc}",
                    platform=platform,
                    metadata={**base_metadata, "import_error": str(exc)},
                )
            return SdkManifest(
                driver=driver_name,
                available=True,
                platform=platform,
                detail=(
                    "cua_driver is importable; runtime availability is verified "
                    "when cua_sdk is selected"
                ),
                metadata={
                    **base_metadata,
                    "version": getattr(package, "__version__", None),
                    "verified": False,
                },
            )
        return _manifest_for_backend(backend, driver_name, platform, base_metadata)
    finally:
        if transient is not None:
            try:
                _run_coroutine(transient.shutdown())
            except Exception:  # noqa: BLE001, S110 - best-effort probe cleanup
                pass


def _manifest_for_backend(
    backend: Any,
    driver_name: str,
    platform: str,
    base_metadata: dict[str, Any],
) -> SdkManifest:
    manifest = SdkManifest(
        driver=driver_name,
        platform=platform,
        metadata={**base_metadata, "verified": True},
    )
    reader = getattr(backend, "is_available", None)
    if callable(reader):
        try:
            manifest.available = bool(reader())
        except Exception as exc:  # noqa: BLE001 - third-party probe
            manifest.detail = (
                f"cua_driver availability probe failed: {exc.__class__.__name__}: {exc}"
            )
            return manifest
    else:
        manifest.available = True

    if not manifest.available:
        manifest.detail = "cua_driver reports is_available() == False on this host"
        return manifest

    tools_error = ""
    try:
        raw = _run_coroutine(backend.list_tools_json())
        manifest.tools = sdk_manifest.tool_names(raw)
    except Exception as exc:  # noqa: BLE001 - third-party inventory
        tools_error = f"{exc.__class__.__name__}: {exc}"
        manifest.tools = []

    manifest.supports_release_input = any(
        name in manifest.tools for name in sdk_manifest.RELEASE_TOOL_NAMES
    )
    manifest.supports_interrupt = any(
        name in manifest.tools for name in sdk_manifest.STOP_TOOL_NAMES
    )

    metadata_reader = getattr(backend, "metadata", None)
    if callable(metadata_reader):
        try:
            manifest.metadata.update(
                sdk_manifest.metadata_to_dict(_run_coroutine(metadata_reader()))
            )
        except Exception as exc:  # noqa: BLE001 - third-party metadata
            manifest.metadata["metadata_error"] = f"{exc.__class__.__name__}: {exc}"

    if tools_error:
        manifest.detail = f"cua_driver tool list is unavailable: {tools_error}"
    elif manifest.tools:
        manifest.detail = "cua_driver is available"
    else:
        manifest.detail = "cua_driver is available but exposes no tools"
    return manifest


__all__ = ["CuaDriverSdk"]
