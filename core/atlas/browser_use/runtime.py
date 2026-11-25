"""One browser runtime for the HTTP surface, the tool lane and the drivers.

PACK-32's contract (mirroring DSH's ``browser-use-runtime``):

1. **One runtime.**  ``PlaywrightDriver``, ``CdpDriver`` and ``ExtensionDriver``
   are selected here; no router, tool or module starts a browser or a bridge
   websocket on its own.
2. **One owner per browser.**  Every handle is acquired through
   :class:`~atlas.browser_use.ownership.SessionResources` for an exact
   ``session_id``/``run_id``; a second owner cannot use or steal it.
3. **Deterministic release.**  Ending a run/session, cancelling, idling past the
   timeout, or a failed navigation closes every tab/handle exactly once, and
   the ownership table proves it is empty.
4. **Fail-closed navigation.**  Every URL and every redirect target passes
   :mod:`atlas.browser_use.url_policy`; a dangerous final URL tears the session
   down instead of leaving the page reachable.

The REST surface mounts this runtime through :func:`get_runtime`; tests replace
it with :func:`set_runtime`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from atlas.browser_use.drivers import (
    BrowserDriver,
    BrowserHandle,
    ExtensionDriver,
    HttpDriver,
    PlaywrightDriver,
)
from atlas.browser_use.errors import BrowserSessionError
from atlas.browser_use.ownership import BrowserOwner, SessionResources
from atlas.browser_use.url_policy import normalize_navigation_url

log = logging.getLogger(__name__)

# frontend/Atlas mode spelling -> default backend family
_MODE_BACKENDS = {
    "auto": "auto",
    "standalone": "playwright",
    "builtin": "playwright",
    "local": "playwright",
    "real_profile": "playwright",
    "copied-profile": "playwright",
    "copied_profile": "playwright",
    "real-profile": "playwright",
    "cdp": "cdp",
    "live_chrome": "cdp",
    "extension": "extension",
}

DEFAULT_IDLE_TIMEOUT_SECONDS = 600.0


def _default_settings() -> dict[str, Any]:
    try:
        from atlas.tools.x2.browser import get_browser_settings

        return dict(get_browser_settings())
    except Exception:  # noqa: BLE001 - settings are optional for a direct driver choice
        return {}


def resolve_backend_name(
    requested: str | None,
    settings: Mapping[str, Any],
    *,
    extension_connected: bool,
) -> str:
    """Map a requested/takeover mode to one of the driver names."""
    mode = str(requested or settings.get("mode") or "auto").strip().lower()
    if mode in {"extension", "cdp", "playwright", "http"}:
        return mode
    family = _MODE_BACKENDS.get(mode, "auto")
    if family == "extension":
        return "extension"
    if family == "cdp":
        return "cdp"
    if family == "auto":
        if extension_connected:
            return "extension"
        if str(settings.get("cdp_url") or "").strip():
            return "cdp"
        return "playwright"
    return "playwright"


class BrowserUseRuntime:
    """Unified browser runtime with owner-scoped resources and idle reclamation."""

    def __init__(
        self,
        *,
        drivers: Mapping[str, BrowserDriver] | None = None,
        settings_provider: Callable[[], Mapping[str, Any]] = _default_settings,
        idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SECONDS,
        cleanup_timeout: float = 5.0,
        reaper: bool = True,
        backend_probe: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self._settings_provider = settings_provider
        self._drivers: dict[str, BrowserDriver] = dict(drivers or {})
        self._backend_probe = backend_probe
        self._resources: SessionResources[BrowserHandle] = SessionResources(
            self._open_handle,
            label="browser-use",
            exclusive=False,
            idle_timeout=idle_timeout,
            cleanup_timeout=cleanup_timeout,
        )
        self._requested: dict[tuple[str, str], tuple[str | None, dict[str, Any]]] = {}
        self._lock = threading.RLock()
        self._provider: str | None = None
        self._reaper_enabled = reaper
        self._reaper_task: asyncio.Task[None] | None = None
        self._reaper_loop: asyncio.AbstractEventLoop | None = None

    # -- provider registration (DSH BrowserUseRegistry) --------------------
    def register_provider(self, name: str) -> None:
        """Reserve the sole provider slot until :meth:`unregister_provider`."""
        provider = str(name or "").strip()
        if not provider:
            raise BrowserSessionError(
                "browser provider name cannot be empty", "BROWSER_OWNER_NOT_LIVE"
            )
        with self._lock:
            if self._provider is not None:
                raise BrowserSessionError(
                    f"browser provider {self._provider!r} is already registered",
                    "BROWSER_LOCKED",
                    provider=self._provider,
                )
            self._provider = provider

    def unregister_provider(self, name: str | None = None) -> bool:
        with self._lock:
            if self._provider is None:
                return False
            if name is not None and name != self._provider:
                return False
            self._provider = None
            return True

    @property
    def provider_name(self) -> str | None:
        with self._lock:
            return self._provider

    # -- settings / drivers ------------------------------------------------
    def _settings(self) -> dict[str, Any]:
        try:
            value = self._settings_provider()
        except Exception as exc:  # noqa: BLE001 - a broken settings file must not kill the runtime
            log.warning("browser_use.settings_failed", extra={"error": str(exc)})
            return {}
        if isinstance(value, Mapping):
            return dict(value)
        return {}

    def _bridge_status(self) -> dict[str, Any]:
        if self._backend_probe is not None:
            try:
                return dict(self._backend_probe())
            except Exception as exc:  # noqa: BLE001
                return {"connected": False, "generation": 0, "error": str(exc)}
        try:
            from atlas.engine.tools.browser_extension_bridge import connection_status

            return dict(connection_status())
        except Exception:  # noqa: BLE001 - offline bridge module / settings absent
            return {"connected": False, "generation": 0}

    def _driver_for(
        self, name: str, options: Mapping[str, Any], settings: Mapping[str, Any]
    ) -> BrowserDriver:
        driver = self._drivers.get(name)
        if driver is not None:
            return driver
        if name == "extension" and "extension" not in self._drivers:
            self._drivers["extension"] = ExtensionDriver()
            return self._drivers["extension"]
        if name == "playwright" and "playwright" not in self._drivers:
            self._drivers["playwright"] = PlaywrightDriver()
            return self._drivers["playwright"]
        if name == "http" and "http" not in self._drivers:
            self._drivers["http"] = HttpDriver()
            return self._drivers["http"]
        if name == "cdp":
            endpoint = str(options.get("endpoint") or settings.get("cdp_url") or "").strip()
            if not endpoint:
                raise BrowserSessionError(
                    "CDP 浏览器未配置：请在 设置 → 浏览器 填写 cdp_url",
                    "BROWSER_DRIVER_UNAVAILABLE",
                    driver="cdp",
                )
            probe = self._drivers.get("cdp")
            if probe is not None and getattr(probe, "endpoint", "") == endpoint:
                return probe
            driver = PlaywrightDriver(endpoint=endpoint, driver_name="cdp")
            self._drivers["cdp"] = driver
            return driver
        raise BrowserSessionError(
            f"未注册的浏览器驱动：{name!r}（可选 extension / playwright / cdp / http）",
            "BROWSER_DRIVER_UNAVAILABLE",
            driver=name,
        )

    async def _open_handle(self, owner: BrowserOwner) -> BrowserHandle:
        with self._lock:
            requested, options = self._requested.get(owner.key, (None, {}))
        settings = self._settings()
        bridge = self._bridge_status()
        # An explicitly requested driver that the runtime (or a test) registered
        # wins over settings-based selection; unknown names fall through to the
        # normal mode resolution and then fail with a clear driver code.
        name = (
            requested
            if requested and requested in self._drivers
            else resolve_backend_name(
                requested,
                settings,
                extension_connected=bool(bridge.get("connected")),
            )
        )
        driver = self._driver_for(name, options, settings)
        try:
            handle = await driver.open(owner, options=options)
        except BrowserSessionError:
            raise
        except Exception as exc:  # noqa: BLE001 - driver boundary
            raise BrowserSessionError(
                f"浏览器驱动 {name} 打开失败：{exc}",
                "BROWSER_DRIVER_UNAVAILABLE",
                driver=name,
                cause=exc,
            ) from exc
        handle.verify_owner(owner)
        return handle

    def _remember(
        self, owner: BrowserOwner, backend: str | None, options: Mapping[str, Any]
    ) -> None:
        with self._lock:
            self._requested[owner.key] = (backend, dict(options))

    def _forget(self, owner: BrowserOwner) -> None:
        with self._lock:
            self._requested.pop(owner.key, None)

    # -- idle reaper -------------------------------------------------------
    def _spawn_reaper(self) -> None:
        if not self._reaper_enabled or self._resources.idle_timeout is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if (
            self._reaper_task is not None
            and not self._reaper_task.done()
            and self._reaper_loop is loop
        ):
            return
        self._reaper_loop = loop
        self._reaper_task = loop.create_task(self._reap_forever())

    async def _reap_forever(self) -> None:
        interval = max(0.01, min(float(self._resources.idle_timeout or 1.0) / 3.0, 1.0))
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    reclaimed = await self._resources.reap_idle()
                except BrowserSessionError as exc:
                    log.warning("browser_use.reaper_cleanup_failed", extra={"error": str(exc)})
                    continue
                if reclaimed:
                    log.info(
                        "browser_use.idle_reclaimed",
                        extra={
                            "owners": [owner.as_dict() for owner in reclaimed],
                        },
                    )
        except asyncio.CancelledError:  # pragma: no cover - shutdown path
            return

    async def reap_idle(
        self, *, now: float | None = None, timeout: float | None = None
    ) -> list[BrowserOwner]:
        """Reclaim idle owners now (the background loop calls this automatically)."""
        return await self._resources.reap_idle(now=now, timeout=timeout)

    # -- operations --------------------------------------------------------
    async def open(
        self,
        owner: BrowserOwner,
        *,
        url: str | None = None,
        backend: str | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acquire the owner's browser (once) and optionally navigate."""
        self._spawn_reaper()
        self._remember(owner, backend, options or {})
        try:
            handle = await self._resources.acquire(owner)
            if url is None:
                return {"owner": owner.as_dict(), "driver": handle.driver_name, "opened": True}
            result = await self.navigate(owner, url)
            return {**result, "driver": handle.driver_name}
        finally:
            self._forget(owner)

    async def navigate(self, owner: BrowserOwner, url: str) -> dict[str, Any]:
        target = normalize_navigation_url(url)
        self._spawn_reaper()

        async def operation(handle: BrowserHandle) -> dict[str, Any]:
            result = await handle.navigate(target)
            final = result.get("final_url") or result.get("url")
            try:
                # Redirects are validated on the URL the browser actually landed
                # on, not merely on the requested one.
                final_url = normalize_navigation_url(final)
            except BrowserSessionError as exc:
                raise BrowserSessionError(
                    f"重定向后的地址不安全，已关闭该浏览器会话：{exc}",
                    "BROWSER_URL_REJECTED",
                    requested=target,
                    final_url=str(final or ""),
                ) from exc
            return {**result, "url": final_url, "final_url": final_url, "requested_url": target}

        try:
            return await self._resources.run(owner, operation)
        except BrowserSessionError as exc:
            if exc.code == "BROWSER_URL_REJECTED":
                # Fail closed: never leave an unsafe document reachable by later
                # snapshot/click calls on this owner.
                await self._resources.close(owner)
            raise

    async def snapshot(self, owner: BrowserOwner) -> dict[str, Any]:
        self._spawn_reaper()
        return await self._resources.run(owner, lambda handle: handle.snapshot())

    async def click(self, owner: BrowserOwner, ref: str) -> dict[str, Any]:
        self._spawn_reaper()
        return await self._resources.run(owner, lambda handle: handle.click(str(ref)))

    async def type(self, owner: BrowserOwner, ref: str, text: str) -> dict[str, Any]:
        self._spawn_reaper()
        return await self._resources.run(owner, lambda handle: handle.type(str(ref), str(text)))

    # -- release -----------------------------------------------------------
    async def close(self, owner: BrowserOwner) -> bool:
        self._forget(owner)
        return await self._resources.close(owner)

    async def cancel(self, owner: BrowserOwner) -> bool:
        self._forget(owner)
        return await self._resources.cancel(owner)

    async def release_run(self, run_id: str) -> int:
        with self._lock:
            for key in [key for key in self._requested if key[1] == run_id]:
                self._requested.pop(key, None)
        return await self._resources.release_run(run_id)

    async def release_session(self, session_id: str) -> int:
        with self._lock:
            for key in [key for key in self._requested if key[0] == session_id]:
                self._requested.pop(key, None)
        return await self._resources.release_session(session_id)

    async def disconnect_extension(self) -> dict[str, Any]:
        """Release extension-owned sessions, then close the single bridge socket."""
        released = 0
        for owner in self._resources.owners():
            handle = self._resources.resource_for(owner)
            if handle is not None and getattr(handle, "driver_name", "") == "extension":
                if await self._resources.close(owner, reason="BROWSER_CLOSED"):
                    released += 1
        try:
            from atlas.engine.tools.browser_extension_bridge import disconnect

            await asyncio.to_thread(disconnect)
        except Exception as exc:  # noqa: BLE001 - disconnect is best effort
            log.warning("browser_use.extension_disconnect_failed", extra={"error": str(exc)})
        return {"released": released}

    async def shutdown(self) -> None:
        """Reclaim every owner and stop the idle reaper (server lifespan hook)."""
        task = self._reaper_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._reaper_task = None
        await self._resources.dispose()

    # -- status ------------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            provider = self._provider
        return {
            "provider": provider,
            "resources": self._resources.stats(),
            "bridge": self._bridge_status(),
            "drivers": {
                "extension": True,
                "playwright": importlib.util.find_spec("playwright") is not None,
                "cdp": True,
                "http": True,
            },
        }

    def ownership(self) -> list[dict[str, Any]]:
        snapshot = self._resources.snapshot()
        for item in snapshot:
            owner = BrowserOwner(
                str(item["session_id"]),
                str(item["run_id"]),
                str(item["task_id"]),
            )
            handle = self._resources.resource_for(owner)
            item["driver"] = getattr(handle, "driver_name", None)
            item["handle_closed"] = bool(getattr(handle, "closed", False))
        return snapshot

    def extension_info(self, *, start: bool = False) -> dict[str, Any]:
        from atlas.engine.tools.browser_extension_bridge import connection_info

        return connection_info(start=start)

    async def probe_cdp(self) -> tuple[str | None, str | None]:
        """Resolve the live-Chrome CDP endpoint through the one probe path."""

        def probe() -> tuple[str | None, str | None]:
            from atlas.engine.tools.browser_tool_real_profile import live_chrome_cdp

            return live_chrome_cdp()

        try:
            return await asyncio.to_thread(probe)
        except Exception as exc:  # noqa: BLE001 - probe failure is reported, not raised
            return None, f"浏览器连接检查失败：{exc}"


# ---------------------------------------------------------------------------
# Process-wide runtime for the HTTP router (tests replace it)
# ---------------------------------------------------------------------------
_runtime: BrowserUseRuntime | None = None
_runtime_lock = threading.RLock()


def get_runtime() -> BrowserUseRuntime:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = BrowserUseRuntime()
        return _runtime


def set_runtime(runtime: BrowserUseRuntime | None) -> None:
    global _runtime
    with _runtime_lock:
        _runtime = runtime


async def shutdown() -> None:
    """Server-lifespan shutdown hook; safe when no runtime was ever built."""
    global _runtime
    with _runtime_lock:
        runtime, _runtime = _runtime, None
    if runtime is not None:
        await runtime.shutdown()


__all__ = [
    "BrowserUseRuntime",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "get_runtime",
    "resolve_backend_name",
    "set_runtime",
    "shutdown",
]
