"""Unified browser-use runtime, ownership table and driver adapters (PACK-32).

Public surface:

- :class:`BrowserUseRuntime` -- the one runtime the REST router and tools use.
- :func:`get_runtime` / :func:`set_runtime` / :func:`shutdown` -- process-wide
  instance and lifespan hook.
- :class:`SessionResources` / :class:`BrowserOwner` -- DSH-style owner-scoped
  resource table (idle reclamation, idempotent release, cleanup failure keeps
  ownership).
- :func:`normalize_navigation_url` -- fail-closed ``file:``/``javascript:``/
  ``data:``/... rejection used before and after redirects.
- :class:`BrowserSessionError` / ``BROWSER_ERROR_CODES`` -- stable failure codes.
"""

from __future__ import annotations

from atlas.browser_use.drivers import (
    BaseHandle,
    BrowserDriver,
    BrowserHandle,
    CdpDriver,
    ExtensionDriver,
    ExtensionHandle,
    HttpDriver,
    HttpHandle,
    PlaywrightDriver,
    PlaywrightHandle,
)
from atlas.browser_use.errors import (
    BROWSER_ERROR_CODES,
    EXTRA_ERROR_CODES,
    OWNERSHIP_ERROR_CODES,
    BrowserSessionError,
)
from atlas.browser_use.ownership import BrowserOwner, SessionResources
from atlas.browser_use.runtime import (
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    BrowserUseRuntime,
    get_runtime,
    resolve_backend_name,
    set_runtime,
    shutdown,
)
from atlas.browser_use.url_policy import (
    ALLOWED_NAVIGATION_SCHEMES,
    DANGEROUS_SCHEMES,
    is_safe_navigation_url,
    normalize_navigation_url,
)

__all__ = [
    "ALLOWED_NAVIGATION_SCHEMES",
    "BROWSER_ERROR_CODES",
    "DANGEROUS_SCHEMES",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "EXTRA_ERROR_CODES",
    "OWNERSHIP_ERROR_CODES",
    "BaseHandle",
    "BrowserDriver",
    "BrowserHandle",
    "BrowserOwner",
    "BrowserSessionError",
    "BrowserUseRuntime",
    "CdpDriver",
    "ExtensionDriver",
    "ExtensionHandle",
    "HttpDriver",
    "HttpHandle",
    "PlaywrightDriver",
    "PlaywrightHandle",
    "SessionResources",
    "get_runtime",
    "is_safe_navigation_url",
    "normalize_navigation_url",
    "resolve_backend_name",
    "set_runtime",
    "shutdown",
]
