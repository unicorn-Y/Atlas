"""Driver adapters behind the unified browser runtime.

Three real backends, one interface:

- ``PlaywrightDriver`` launches an isolated Chromium for one owner.
- ``CdpDriver`` attaches Playwright's CDP client to an externally owned browser
  (``live_chrome`` / configured ``cdp_url``); closing disconnects and never
  kills the user's browser.
- ``ExtensionDriver`` drives the user's browser through the single authenticated
  MV3 extension connection in :mod:`atlas.engine.tools.browser_extension_bridge`.
  It never opens a second websocket: the bridge owns that connection.

``HttpDriver`` is the deterministic, browser-free adapter used for health checks
and the local smoke test; it performs a real HTTP request through the same URL
policy (including every redirect hop) without launching a process.

Every handle is bound to one :class:`BrowserOwner`; the runtime owns lifecycle
policy (``SessionResources``), the driver owns only the backend mechanics.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urljoin

from atlas.browser_use.errors import BrowserSessionError
from atlas.browser_use.ownership import BrowserOwner
from atlas.browser_use.url_policy import normalize_navigation_url

_MAX_SNAPSHOT_CHARS = 12_000
_MAX_HTTP_BYTES = 2_000_000
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_SPACE_RE = re.compile(r"\s+")


def _result(**data: Any) -> dict[str, Any]:
    return {"success": True, **data}


def _driver_unavailable(
    driver: str, exc: BaseException | str, *, code: str = "BROWSER_DRIVER_UNAVAILABLE"
) -> BrowserSessionError:
    message = str(exc)
    if "Executable doesn't exist" in message or "executablePath" in message:
        message += " (Playwright 浏览器二进制未安装：运行 `playwright install chromium`）"
    return BrowserSessionError(
        f"浏览器驱动 {driver} 不可用：{message}",
        code,
        driver=driver,
        cause=exc if isinstance(exc, BaseException) else None,
    )


def _text_from_html(html: str) -> str:
    text = _SCRIPT_RE.sub(" ", html)
    text = _TAG_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text[:_MAX_SNAPSHOT_CHARS]


def _title_from_html(html: str) -> str:
    match = _TITLE_RE.search(html)
    return _SPACE_RE.sub(" ", match.group(1)).strip()[:300] if match else ""


def _looks_coroutine(value: Any) -> bool:
    return asyncio.isfuture(value) or asyncio.iscoroutine(value)


@runtime_checkable
class BrowserHandle(Protocol):
    """The operations a driver handle must expose (all owner-checked by the runtime)."""

    owner: BrowserOwner
    driver_name: str
    closed: bool

    async def navigate(self, url: str) -> dict[str, Any]: ...

    async def snapshot(self) -> dict[str, Any]: ...

    async def click(self, ref: str) -> dict[str, Any]: ...

    async def type(self, ref: str, text: str) -> dict[str, Any]: ...

    async def close(self) -> None: ...


@runtime_checkable
class BrowserDriver(Protocol):
    """Backend factory: opens at most one handle per owner."""

    name: str

    async def open(self, owner: BrowserOwner, *, options: Mapping[str, Any]) -> BrowserHandle: ...


class BaseHandle:
    """Owner binding, closed-state checks and idempotent shutdown."""

    driver_name = "base"

    def __init__(self, owner: BrowserOwner) -> None:
        self.owner = owner
        self.closed = False
        self._closing = False

    def verify_owner(self, owner: BrowserOwner) -> None:
        if owner != self.owner:
            raise BrowserSessionError(
                f"{self.driver_name}: browser belongs to another session/run",
                "BROWSER_FOREIGN_SESSION",
                expected=self.owner.as_dict(),
                actual=owner.as_dict(),
            )

    def _ensure_open(self) -> None:
        if self.closed or self._closing:
            raise BrowserSessionError(
                f"{self.driver_name}: browser session is closed",
                "BROWSER_CLOSED",
                **self.owner.as_dict(),
            )

    async def navigate(self, url: str) -> dict[str, Any]:  # pragma: no cover - abstract
        raise BrowserSessionError(
            "driver does not implement navigate", "BROWSER_UNSUPPORTED_ACTION"
        )

    async def snapshot(self) -> dict[str, Any]:  # pragma: no cover - abstract
        raise BrowserSessionError(
            "driver does not implement snapshot", "BROWSER_UNSUPPORTED_ACTION"
        )

    async def click(self, ref: str) -> dict[str, Any]:  # pragma: no cover - abstract
        raise BrowserSessionError("driver does not implement click", "BROWSER_UNSUPPORTED_ACTION")

    async def type(self, ref: str, text: str) -> dict[str, Any]:  # pragma: no cover - abstract
        raise BrowserSessionError("driver does not implement type", "BROWSER_UNSUPPORTED_ACTION")

    async def _shutdown(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def close(self) -> None:
        """Idempotent: the first successful call releases the backend once."""
        if self.closed:
            return
        if self._closing:
            raise BrowserSessionError(
                f"{self.driver_name}: browser is already closing",
                "BROWSER_CLOSED",
            )
        self._closing = True
        try:
            await self._shutdown()
        except BrowserSessionError:
            self._closing = False
            raise
        except BaseException as exc:  # noqa: BLE001 - stable cleanup code
            self._closing = False
            raise BrowserSessionError(
                f"{self.driver_name}: browser cleanup failed: {exc}",
                "BROWSER_CLEANUP_FAILED",
                driver=self.driver_name,
                cause=exc,
            ) from exc
        self.closed = True
        self._closing = False


# ---------------------------------------------------------------------------
# Extension bridge driver
# ---------------------------------------------------------------------------
def _bridge_call(
    action: str, args: dict[str, Any], *, task_id: str | None = None
) -> dict[str, Any]:
    from atlas.engine.tools.browser_extension_bridge import call_extension

    return call_extension(action, args, task_id=task_id)


def _bridge_status() -> dict[str, Any]:
    from atlas.engine.tools.browser_extension_bridge import connection_status

    return connection_status()


class ExtensionHandle(BaseHandle):
    """One logical browser session over the single paired extension connection."""

    driver_name = "extension"

    def __init__(
        self,
        owner: BrowserOwner,
        *,
        generation: int,
        call: Callable[..., Any],
        status: Callable[[], Any],
    ) -> None:
        super().__init__(owner)
        self._generation = generation
        self._call = call
        self._status = status

    async def _ensure_connection(self) -> None:
        self._ensure_open()
        status = self._status()
        if _looks_coroutine(status):
            status = await status
        if not isinstance(status, Mapping) or not status.get("connected"):
            raise BrowserSessionError(
                "Atlas browser extension disconnected during the session",
                "BROWSER_CLOSED",
                driver=self.driver_name,
                **self.owner.as_dict(),
            )
        if int(status.get("generation") or 0) != self._generation:
            # A different extension connection now owns the bridge: never route
            # this owner's commands onto someone else's browser.
            raise BrowserSessionError(
                "Atlas browser extension reconnected; the previous session lost ownership",
                "BROWSER_CLOSED",
                driver=self.driver_name,
                **self.owner.as_dict(),
            )

    async def _invoke(self, action: str, args: Mapping[str, Any]) -> dict[str, Any]:
        await self._ensure_connection()
        call_args = dict(args)
        callback = self._call
        # The production bridge call is blocking (it waits on a Future), so it
        # always runs in a worker thread.  An async callback (tests / a future
        # in-process bridge) returns an awaitable from that thread which is
        # awaited here; the callback itself is never invoked twice.
        result = await asyncio.to_thread(
            callback,
            action,
            call_args,
            task_id=self.owner.effective_task_id,
        )
        if _looks_coroutine(result):
            result = await result
        if not isinstance(result, Mapping):
            raise BrowserSessionError(
                f"extension returned a non-object result for {action}",
                "BROWSER_ACTION_FAILED",
                driver=self.driver_name,
                action=action,
            )
        if result.get("success") is False or result.get("error"):
            raise BrowserSessionError(
                str(result.get("error") or f"extension rejected {action}"),
                "BROWSER_ACTION_FAILED",
                driver=self.driver_name,
                action=action,
            )
        payload = result.get("data") if isinstance(result.get("data"), Mapping) else {}
        return _result(**dict(payload))

    async def navigate(self, url: str) -> dict[str, Any]:
        data = await self._invoke("browser_navigate", {"url": url})
        return {
            **data,
            "url": str(data.get("url") or url),
            "final_url": str(data.get("url") or url),
        }

    async def snapshot(self) -> dict[str, Any]:
        return await self._invoke("browser_snapshot", {})

    async def click(self, ref: str) -> dict[str, Any]:
        return await self._invoke("browser_click", {"ref": ref})

    async def type(self, ref: str, text: str) -> dict[str, Any]:
        return await self._invoke("browser_type", {"ref": ref, "text": text})

    async def _shutdown(self) -> None:
        # The websocket belongs to the bridge, not this logical session. Dropping
        # the handle is the release; the bridge disconnects only when the user
        # explicitly disconnects the extension.
        return None


class ExtensionDriver:
    """Open logical sessions on the already-authenticated extension bridge."""

    name = "extension"

    def __init__(
        self,
        *,
        call: Callable[..., Any] | None = None,
        status: Callable[[], Any] | None = None,
    ) -> None:
        self._call = call or _bridge_call
        self._status = status or _bridge_status

    async def open(self, owner: BrowserOwner, *, options: Mapping[str, Any]) -> BrowserHandle:
        status = self._status()
        if _looks_coroutine(status):
            status = await status
        if not isinstance(status, Mapping) or not status.get("connected"):
            raise BrowserSessionError(
                "Atlas browser extension is selected but disconnected; pair it in 设置 → 浏览器",
                "BROWSER_DRIVER_UNAVAILABLE",
                driver=self.name,
            )
        return ExtensionHandle(
            owner,
            generation=int(status.get("generation") or 0),
            call=self._call,
            status=self._status,
        )


# ---------------------------------------------------------------------------
# Playwright / CDP drivers
# ---------------------------------------------------------------------------
class PlaywrightHandle(BaseHandle):
    driver_name = "playwright"

    def __init__(
        self,
        owner: BrowserOwner,
        *,
        page: Any,
        browser: Any,
        playwright: Any,
        owned_context: Any,
        owns_browser: bool,
        timeout_ms: int,
        driver_name: str,
    ) -> None:
        super().__init__(owner)
        self.driver_name = driver_name
        self._page = page
        self._browser = browser
        self._playwright = playwright
        self._owned_context = owned_context
        self._owns_browser = owns_browser
        self._timeout_ms = timeout_ms

    async def _title_and_text(self) -> tuple[str, str]:
        title = ""
        text = ""
        try:
            title = str(await self._page.title())
        except Exception:  # noqa: BLE001 - best-effort page metadata
            title = ""
        try:
            text = str(await self._page.locator("body").inner_text(timeout=self._timeout_ms))
        except Exception:  # noqa: BLE001 - pages without a body (e.g. PDF)
            text = ""
        return title, text[:_MAX_SNAPSHOT_CHARS]

    async def navigate(self, url: str) -> dict[str, Any]:
        self._ensure_open()
        try:
            await self._page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        except Exception as exc:  # noqa: BLE001 - driver failures are stable codes
            raise _driver_unavailable(self.driver_name, exc, code="BROWSER_ACTION_FAILED") from exc
        title, text = await self._title_and_text()
        return _result(url=self._page.url, final_url=self._page.url, title=title, snapshot=text)

    async def snapshot(self) -> dict[str, Any]:
        self._ensure_open()
        title, text = await self._title_and_text()
        return _result(url=self._page.url, final_url=self._page.url, title=title, snapshot=text)

    async def click(self, ref: str) -> dict[str, Any]:
        self._ensure_open()
        selector = str(ref or "")
        if not selector or selector.startswith("@"):
            raise BrowserSessionError(
                "Playwright driver needs a CSS selector "
                "(accessibility refs belong to the X2 snapshot)",
                "BROWSER_UNSUPPORTED_ACTION",
                driver=self.driver_name,
            )
        try:
            await self._page.click(selector, timeout=self._timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise _driver_unavailable(self.driver_name, exc, code="BROWSER_ACTION_FAILED") from exc
        return _result(url=self._page.url, clicked=selector)

    async def type(self, ref: str, text: str) -> dict[str, Any]:
        self._ensure_open()
        selector = str(ref or "")
        if not selector or selector.startswith("@"):
            raise BrowserSessionError(
                "Playwright driver needs a CSS selector "
                "(accessibility refs belong to the X2 snapshot)",
                "BROWSER_UNSUPPORTED_ACTION",
                driver=self.driver_name,
            )
        try:
            await self._page.fill(selector, str(text), timeout=self._timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise _driver_unavailable(self.driver_name, exc, code="BROWSER_ACTION_FAILED") from exc
        return _result(url=self._page.url, typed=selector)

    async def _shutdown(self) -> None:
        with contextlib.suppress(Exception):
            await self._page.close()
        if self._owned_context is not None:
            with contextlib.suppress(Exception):
                await self._owned_context.close()
        if self._owns_browser:
            with contextlib.suppress(Exception):
                await self._browser.close()
        with contextlib.suppress(Exception):
            await self._playwright.stop()


class PlaywrightDriver:
    """Launch (or attach to) Chromium for one owner through Playwright."""

    name = "playwright"

    def __init__(
        self,
        *,
        endpoint: str = "",
        headless: bool = True,
        executable_path: str | None = None,
        timeout_ms: int = 15_000,
        driver_name: str = "",
    ) -> None:
        self.endpoint = endpoint
        self.headless = headless
        self.executable_path = executable_path
        self.timeout_ms = timeout_ms
        if driver_name:
            self.name = driver_name

    async def open(self, owner: BrowserOwner, *, options: Mapping[str, Any]) -> BrowserHandle:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise _driver_unavailable(self.name, exc) from exc
        playwright = None
        browser = None
        owned_context = None
        try:
            playwright = await async_playwright().start()
            endpoint = str(options.get("endpoint") or self.endpoint or "")
            if endpoint:
                browser = await playwright.chromium.connect_over_cdp(endpoint)
                owns_browser = False
                contexts = list(getattr(browser, "contexts", []) or [])
                if contexts:
                    context = contexts[0]
                else:
                    context = await browser.new_context()
                    owned_context = context
            else:
                launch_kwargs: dict[str, Any] = {
                    "headless": bool(options.get("headless", self.headless)),
                }
                executable = options.get("executable_path") or self.executable_path
                if executable:
                    launch_kwargs["executable_path"] = str(executable)
                browser = await playwright.chromium.launch(**launch_kwargs)
                owns_browser = True
                context = await browser.new_context()
                owned_context = context
            page = await context.new_page()
        except BaseException as exc:  # noqa: BLE001 - never leak a half-open driver
            if browser is not None:
                with contextlib.suppress(Exception):
                    await browser.close()
            if playwright is not None:
                with contextlib.suppress(Exception):
                    await playwright.stop()
            if isinstance(exc, BrowserSessionError):
                raise
            raise _driver_unavailable(self.name, exc) from exc
        return PlaywrightHandle(
            owner,
            page=page,
            browser=browser,
            playwright=playwright,
            owned_context=owned_context,
            owns_browser=owns_browser,
            timeout_ms=self.timeout_ms,
            driver_name=self.name,
        )


class CdpDriver(PlaywrightDriver):
    """Attach to an externally owned Chromium; closing disconnects only."""

    name = "cdp"

    def __init__(self, *, endpoint: str, **kwargs: Any) -> None:
        if not str(endpoint or "").strip():
            raise BrowserSessionError(
                "CDP driver requires an http(s)/ws(s) debugging endpoint",
                "BROWSER_DRIVER_UNAVAILABLE",
                driver="cdp",
            )
        super().__init__(endpoint=str(endpoint).strip(), driver_name="cdp", **kwargs)


# ---------------------------------------------------------------------------
# Browser-free HTTP driver (health checks and deterministic smoke)
# ---------------------------------------------------------------------------
class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect hop before it is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urljoin(req.full_url, str(newurl))
        normalize_navigation_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


class HttpHandle(BaseHandle):
    driver_name = "http"

    def __init__(self, owner: BrowserOwner, *, timeout: float = 10.0) -> None:
        super().__init__(owner)
        self._timeout = timeout
        # Loopback browsing must not be routed through an operator HTTP proxy:
        # the proxy answers 502 for local pages and would break the health
        # check/smoke before the URL policy ever sees the page.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _SafeRedirectHandler(),
        )
        self._last_url = ""
        self._last_title = ""
        self._last_text = ""

    def _fetch(self, url: str) -> dict[str, Any]:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Atlas-Browser-Use/1.0 (+local health check)",
                "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
            },
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                final_url = str(response.geturl() or url)
                # Validate the landed URL before reading a single byte of the body.
                normalize_navigation_url(final_url)
                charset = response.headers.get_content_charset() or "utf-8"
                raw = response.read(_MAX_HTTP_BYTES)
                content_type = str(response.headers.get_content_type() or "")
        except BrowserSessionError:
            raise
        except urllib.error.HTTPError as exc:
            # urllib refuses non-http(s) redirect targets before following them;
            # surface that policy decision as BROWSER_URL_REJECTED (the same code
            # the runtime uses for a dangerous final URL) instead of a generic
            # driver failure.
            location = ""
            with contextlib.suppress(AttributeError, TypeError, KeyError):
                location = str((exc.headers or {}).get("Location") or "")
            if location and 300 <= int(exc.code or 0) < 400:
                target = urljoin(url, location)
                try:
                    normalize_navigation_url(target)
                except BrowserSessionError as rejected:
                    raise rejected from exc
            raise BrowserSessionError(
                f"浏览器 HTTP 驱动无法打开 {url}：{exc}",
                "BROWSER_DRIVER_UNAVAILABLE",
                driver=self.driver_name,
                url=url,
                cause=exc,
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise BrowserSessionError(
                f"浏览器 HTTP 驱动无法打开 {url}：{exc}",
                "BROWSER_DRIVER_UNAVAILABLE",
                driver=self.driver_name,
                url=url,
                cause=exc,
            ) from exc
        if "html" in content_type:
            html = raw.decode(charset, errors="replace")
            title = _title_from_html(html)
            text = _text_from_html(html)
        else:
            title = ""
            text = raw.decode(charset, errors="replace")[:_MAX_SNAPSHOT_CHARS]
        self._last_url, self._last_title, self._last_text = final_url, title, text
        return _result(url=final_url, final_url=final_url, title=title, snapshot=text)

    async def navigate(self, url: str) -> dict[str, Any]:
        self._ensure_open()
        return await asyncio.to_thread(self._fetch, url)

    async def snapshot(self) -> dict[str, Any]:
        self._ensure_open()
        return _result(
            url=self._last_url,
            final_url=self._last_url,
            title=self._last_title,
            snapshot=self._last_text,
        )

    async def _shutdown(self) -> None:
        return None


class HttpDriver:
    """A real HTTP GET without a browser process (no JavaScript execution)."""

    name = "http"

    def __init__(self, *, timeout: float = 10.0) -> None:
        self.timeout = timeout

    async def open(self, owner: BrowserOwner, *, options: Mapping[str, Any]) -> BrowserHandle:
        return HttpHandle(owner, timeout=float(options.get("timeout", self.timeout)))


__all__ = [
    "BaseHandle",
    "BrowserDriver",
    "BrowserHandle",
    "CdpDriver",
    "ExtensionDriver",
    "ExtensionHandle",
    "HttpDriver",
    "HttpHandle",
    "PlaywrightDriver",
    "PlaywrightHandle",
    "_result",
]
