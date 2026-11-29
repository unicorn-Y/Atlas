"""Browser facade for the Node REPL (``agent.browsers``).

The Node REPL runs JavaScript in a child process. Browser control cannot live
inside that child (it would need the Playwright driver and the browser's own
process tree), so the child gets a *bridge*: every ``agent.browsers.*`` call
writes one request line to stdout, the parent executes it against an injected
:class:`BrowserBridge`, and the result returns on stdin. That keeps the REPL
session logic in Python (permissions, URL policy, tab caps) while the model
still writes one JavaScript snippet.

Two implementations ship here:

* :class:`MemoryBrowserBackend` — a deterministic, dependency-free tab store
  used by tests and by local runs without a browser. ``goto`` validates the URL
  and records it; ``evaluate`` returns a structured echo (there is no page JS
  engine locally).
* :class:`LocalBrowserBridge` — the Playwright-shaped facade over an injected
  backend (``MemoryBrowserBackend`` or any object exposing ``sync``/``async``
  methods of the same names). It enforces the tab cap, the fail-closed URL
  policy and a 32 MiB response cap.

A missing/injected-but-broken bridge is fail-closed: the facade raises
:class:`BrowserBridgeError` and the JavaScript promise rejects, so a snippet
never silently believes it drove a browser.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from atlas.browser_use.errors import BrowserSessionError
from atlas.browser_use.url_policy import normalize_navigation_url

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_MAX_TABS",
    "MAX_RESPONSE_BYTES",
    "BrowserBridge",
    "BrowserBridgeError",
    "BrowserFacade",
    "LocalBrowserBridge",
    "MemoryBrowserBackend",
    "NullBrowserBridge",
    "browser_bridge_status",
]

#: ZCode's browser bridge caps one response at 32 MiB; a page snapshot larger
#: than that is a bug (or a runaway loop), not a result the model can use.
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_TABS = 8
_MAX_SCRIPT_CHARS = 200_000


class BrowserBridgeError(RuntimeError):
    """A browser bridge call failed or is unavailable."""

    def __init__(self, message: str, *, code: str = "browser_bridge_error") -> None:
        super().__init__(message)
        self.code = code


@runtime_checkable
class BrowserBridge(Protocol):
    """One call surface shared by the REPL parent and any injected bridge."""

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        """Execute one facade method and return a JSON-serializable result."""


def _json_bytes(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise BrowserBridgeError(f"browser result is not serializable: {exc}") from exc


def _bounded(value: Any, *, method: str) -> Any:
    size = _json_bytes(value)
    if size > MAX_RESPONSE_BYTES:
        raise BrowserBridgeError(
            f"{method} produced {size} bytes, over the {MAX_RESPONSE_BYTES} byte cap",
            code="browser_response_too_large",
        )
    return value


class MemoryBrowserBackend:
    """Deterministic in-memory tab store; no browser process is started.

    It implements the exact backend method names :class:`LocalBrowserBridge`
    dispatches to, so tests inject it without any fake plumbing. ``evaluate``
    cannot execute page JavaScript (there is no engine here); it returns the
    script and a structured note so a test can assert the bridge forwarded it.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tabs: list[dict[str, Any]] = []
        self._next_id = 1

    def _find(self, tab_id: str) -> dict[str, Any]:
        for tab in self._tabs:
            if tab["id"] == tab_id:
                return tab
        raise BrowserBridgeError(f"unknown tab: {tab_id!r}", code="browser_tab_not_found")

    def list_tabs(self) -> dict[str, Any]:
        with self._lock:
            return {"tabs": [dict(tab) for tab in self._tabs]}

    def open_tab(self, url: str | None = None) -> dict[str, Any]:
        # ``None`` asks for a blank tab; an explicit URL goes through the
        # fail-closed navigation policy (about:/javascript:/file: rejected).
        target = "about:blank" if url in (None, "") else normalize_navigation_url(url)
        with self._lock:
            tab = {
                "id": f"tab-{self._next_id}",
                "url": target,
                "title": target,
            }
            self._next_id += 1
            self._tabs.append(tab)
            return {"tab": dict(tab)}

    def close_tab(self, tab_id: str) -> dict[str, Any]:
        with self._lock:
            tab = self._find(tab_id)
            self._tabs.remove(tab)
        return {"closed": tab_id}

    def goto(self, tab_id: str, url: str) -> dict[str, Any]:
        target = normalize_navigation_url(url)
        with self._lock:
            tab = self._find(tab_id)
            tab["url"] = target
            tab["title"] = target
            return {"tab": dict(tab)}

    def evaluate(self, tab_id: str, script: str) -> dict[str, Any]:
        if not isinstance(script, str) or not script.strip():
            raise BrowserBridgeError("evaluate requires a non-empty script")
        if len(script) > _MAX_SCRIPT_CHARS:
            raise BrowserBridgeError("evaluate script exceeds 200000 characters")
        with self._lock:
            tab = self._find(tab_id)
        return {
            "tab_id": tab["id"],
            "url": tab["url"],
            "script": script,
            "note": "memory backend does not execute page JavaScript",
        }

    def screenshot(self, tab_id: str) -> dict[str, Any]:
        with self._lock:
            tab = self._find(tab_id)
        return {"tab_id": tab["id"], "url": tab["url"], "png_base64": ""}


class _MethodRouter:
    """Dispatch one facade method name to backend callables with arity checks."""

    def __init__(self, backend: Any, *, max_tabs: int) -> None:
        if backend is None:
            raise BrowserBridgeError("browser bridge has no backend", code="browser_bridge_unavailable")
        self.backend = backend
        self.max_tabs = max(1, int(max_tabs))

    def _method(self, name: str) -> Callable[..., Any]:
        candidate = getattr(self.backend, name, None)
        if not callable(candidate):
            raise BrowserBridgeError(
                f"browser backend does not implement {name}()",
                code="browser_unsupported_action",
            )
        return candidate

    def invoke(self, name: str, args: tuple[Any, ...]) -> Any:
        method = self._method(name)
        try:
            result = method(*args)
        except BrowserBridgeError:
            raise
        except BrowserSessionError as exc:
            raise BrowserBridgeError(
                str(exc), code=str(getattr(exc, "code", "browser_bridge_error"))
            ) from exc
        except (TypeError, ValueError, KeyError) as exc:
            raise BrowserBridgeError(f"{name} failed: {exc}") from exc
        if inspect.isawaitable(result):
            result = _run_awaitable(result)
        return result


def _run_awaitable(awaitable: Any) -> Any:
    """Run a backend coroutine from the REPL's worker thread.

    The manager evaluates snippets in ``asyncio.to_thread`` workers, where no
    event loop is running, so ``asyncio.run`` is the correct driver. When a loop
    *is* running in this thread (a caller that awaits the manager directly), a
    private loop in a helper thread keeps the call synchronous, which the
    child's line protocol requires.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    box: dict[str, Any] = {}
    done = threading.Event()

    def drive() -> None:
        try:
            box["value"] = asyncio.run(awaitable)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=drive, name="atlas-browser-bridge", daemon=True)
    thread.start()
    done.wait(timeout=60.0)
    if not done.is_set():
        raise BrowserBridgeError("browser backend call timed out", code="browser_bridge_timeout")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class LocalBrowserBridge:
    """Playwright-shaped facade over an injectable local backend.

    Supported methods (the ``agent.browsers`` surface):

    * ``listTabs`` / ``openTab`` / ``closeTab`` / ``goto`` / ``evaluate`` /
      ``screenshot``.

    Tabs are capped, navigation URLs are normalized by the shared fail-closed
    policy (``javascript:``/``file:``/``data:`` are refused), and no response may
    exceed :data:`MAX_RESPONSE_BYTES`.
    """

    _ARITY: dict[str, int] = {
        "listTabs": 0,
        "openTab": 1,
        "closeTab": 1,
        "goto": 2,
        "evaluate": 2,
        "screenshot": 1,
    }
    _BACKEND: dict[str, str] = {
        "listTabs": "list_tabs",
        "openTab": "open_tab",
        "closeTab": "close_tab",
        "goto": "goto",
        "evaluate": "evaluate",
        "screenshot": "screenshot",
    }

    def __init__(self, backend: Any = None, *, max_tabs: int = DEFAULT_MAX_TABS) -> None:
        self._router = _MethodRouter(backend, max_tabs=max_tabs)
        self._lock = threading.RLock()
        self._open_tabs = 0

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        name = str(method or "").strip()
        if name not in self._ARITY:
            raise BrowserBridgeError(
                f"unknown browser method: {name!r}", code="browser_unsupported_action"
            )
        values = params or {}
        if not isinstance(values, Mapping):
            raise BrowserBridgeError("browser parameters must be an object")
        if name == "listTabs":
            result = self._router.invoke("list_tabs", ())
            return _bounded(result, method=name)
        if name == "openTab":
            raw_url = values.get("url")
            url = None if raw_url in (None, "") else str(raw_url)
            with self._lock:
                current = self._router.invoke("list_tabs", ())
                tabs = current.get("tabs") if isinstance(current, Mapping) else None
                if isinstance(tabs, list) and len(tabs) >= self._router.max_tabs:
                    raise BrowserBridgeError(
                        f"browser tab limit reached ({self._router.max_tabs})",
                        code="browser_tab_limit",
                    )
                result = self._router.invoke("open_tab", (url,))
            return _bounded(result, method=name)
        if name == "closeTab":
            tab_id = str(values.get("tabId") or values.get("tab_id") or "")
            if not tab_id:
                raise BrowserBridgeError("closeTab requires tabId")
            return _bounded(self._router.invoke("close_tab", (tab_id,)), method=name)
        if name == "goto":
            tab_id = str(values.get("tabId") or values.get("tab_id") or "")
            if not tab_id:
                raise BrowserBridgeError("goto requires tabId")
            return _bounded(
                self._router.invoke("goto", (tab_id, str(values.get("url") or ""))),
                method=name,
            )
        if name == "evaluate":
            tab_id = str(values.get("tabId") or values.get("tab_id") or "")
            script = values.get("script")
            if not tab_id or not isinstance(script, str):
                raise BrowserBridgeError("evaluate requires tabId and a script string")
            return _bounded(
                self._router.invoke("evaluate", (tab_id, script)), method=name
            )
        tab_id = str(values.get("tabId") or values.get("tab_id") or "")
        if not tab_id:
            raise BrowserBridgeError("screenshot requires tabId")
        return _bounded(self._router.invoke("screenshot", (tab_id,)), method=name)


class NullBrowserBridge:
    """Fail-closed bridge: every call rejects with a stable error code."""

    def __init__(self, reason: str = "no browser bridge is configured for this REPL") -> None:
        self.reason = reason

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        raise BrowserBridgeError(self.reason, code="browser_bridge_unavailable")


class BrowserFacade:
    """The manager-side holder; swapping the bridge is an atomic reference change."""

    def __init__(self, bridge: Any = None) -> None:
        self._lock = threading.RLock()
        self._bridge = bridge if bridge is not None else NullBrowserBridge()

    def call(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        with self._lock:
            bridge = self._bridge
        try:
            result = bridge.call(method, params)
        except BrowserBridgeError:
            raise
        except (TypeError, ValueError, KeyError, RuntimeError, OSError) as exc:
            raise BrowserBridgeError(f"browser bridge failed: {exc}") from exc
        if inspect.isawaitable(result):
            result = _run_awaitable(result)
        return result

    def attach(self, bridge: Any) -> None:
        with self._lock:
            self._bridge = bridge if bridge is not None else NullBrowserBridge()

    @property
    def attached(self) -> bool:
        with self._lock:
            return not isinstance(self._bridge, NullBrowserBridge)


def browser_bridge_status(bridge: Any) -> dict[str, Any]:
    """Diagnostics row for the REPL tool's ``list`` action."""
    if bridge is None:
        return {"attached": False, "backend": None}
    backend = getattr(getattr(bridge, "_router", None), "backend", None)
    return {
        "attached": not isinstance(bridge, NullBrowserBridge),
        "backend": type(backend).__name__ if backend is not None else type(bridge).__name__,
    }