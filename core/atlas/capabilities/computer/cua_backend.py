"""Compatibility alias for the Cua Driver SDK adapter.

The implementation moved to :class:`atlas.cua.drivers.cua_driver_sdk.CuaDriverSdk`
so the SDK/MCP driver and the native Windows driver share one launcher,
lifecycle and permission boundary.  ``CuaBackend`` remains importable for
``atlas.server``, ``atlas.runtime.capability_bus`` and existing tests.
"""

from __future__ import annotations

from atlas.cua.drivers.cua_driver_sdk import CuaDriverSdk as CuaBackend

__all__ = ["CuaBackend"]
