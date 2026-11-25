"""Capability manifest for the Cua Driver SDK/MCP adapter.

The unified service needs a *typed* answer to "is this driver usable here, and
what can it do?" before it dispatches input.  The Cua Driver SDK exposes that
information through ``is_available()``, ``metadata()`` and ``list_tools_json()``;
this module normalises it into one small, JSON-safe structure:

* :class:`SdkManifest` -- driver name, availability, host platform, tool names,
  input-release/interrupt support, a human ``detail`` and driver metadata.
* :func:`current_platform` -- the single place the platform gate reads
  ``sys.platform`` from (tests can patch it to model an unsupported host).
* :func:`tool_names` / :func:`metadata_to_dict` -- defensive parsing helpers.

Every probe returns a manifest; nothing here raises a raw third-party error.
The safety rule is fail-closed: an unavailable or unknown driver reports
``available=False`` and callers refuse the action instead of silently falling
back to host input control.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any

#: Platforms the Cua Driver SDK publishes native support for.  Any other host
#: is fail-closed even if the Python package happens to import.
SUPPORTED_PLATFORMS = frozenset({"win32", "darwin", "linux"})

#: Tool names the driver may expose to release held modifiers/buttons.
RELEASE_TOOL_NAMES = (
    "release_input",
    "release_modifiers",
    "release_keys",
    "release_buttons",
)

#: Tool names the driver may expose to cancel an in-flight action.
STOP_TOOL_NAMES = ("stop", "computer_stop", "cancel", "cancel_action")


def current_platform() -> str:
    """Host platform identifier used by the fail-closed platform gate."""
    return sys.platform


def _sanitize(value: Any) -> Any:
    """Coerce a third-party metadata value into something JSON serialisable."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()}
    return str(value)


def metadata_to_dict(value: Any) -> dict[str, Any]:
    """Best-effort conversion of ``DriverMetadata`` (or a mapping) to a dict."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()}
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        try:
            data = dumper(mode="json")
        except TypeError:
            data = dumper()
        if isinstance(data, dict):
            return {str(key): _sanitize(item) for key, item in data.items()}
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, dict) and attributes:
        return {
            str(key): _sanitize(item)
            for key, item in attributes.items()
            if not str(key).startswith("_")
        }
    result: dict[str, Any] = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
        except Exception:  # noqa: BLE001, S112 - third-party metadata object
            continue
        if callable(item):
            continue
        result[name] = _sanitize(item)
    return result


def tool_names(raw: Any) -> list[str]:
    """Extract ordered tool names from ``list_tools_json`` output.

    Accepts a JSON string, ``{"tools": [...]}`` or a bare list.  Raises
    ``ValueError``/``TypeError`` for malformed payloads so the caller can record
    a structured "tool list unavailable" manifest instead of guessing.
    """
    payload = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    if isinstance(payload, dict):
        payload = payload.get("tools", [])
    if not isinstance(payload, list):
        raise ValueError("cua_driver tool list is not a list")
    names: list[str] = []
    for item in payload:
        if isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return names


@dataclass
class SdkManifest:
    """One driver's capability snapshot (JSON-safe; never raises to build)."""

    driver: str = "cua_sdk"
    available: bool = False
    platform: str = field(default_factory=lambda: current_platform())
    tools: list[str] = field(default_factory=list)
    supports_release_input: bool = False
    supports_interrupt: bool = False
    detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "driver": self.driver,
            "available": bool(self.available),
            "platform": self.platform,
            "tools": list(self.tools),
            "supports_release_input": bool(self.supports_release_input),
            "supports_interrupt": bool(self.supports_interrupt),
            "detail": self.detail,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def unavailable(
        cls,
        driver: str,
        detail: str,
        *,
        platform: str | None = None,
        metadata: dict[str, Any] | None = None,
        tools: list[str] | None = None,
    ) -> SdkManifest:
        return cls(
            driver=driver,
            available=False,
            platform=platform if platform is not None else current_platform(),
            tools=list(tools or []),
            detail=detail,
            metadata=dict(metadata or {}),
        )

    @classmethod
    def from_mapping(cls, data: dict[str, Any], *, driver: str | None = None) -> SdkManifest:
        """Coerce a driver-provided mapping into a manifest (unknown keys ignored)."""
        tools = data.get("tools")
        return cls(
            driver=str(data.get("driver") or driver or "cua_sdk"),
            available=bool(data.get("available", False)),
            platform=str(data.get("platform") or current_platform()),
            tools=[str(item) for item in tools] if isinstance(tools, (list, tuple)) else [],
            supports_release_input=bool(data.get("supports_release_input", False)),
            supports_interrupt=bool(data.get("supports_interrupt", False)),
            detail=str(data.get("detail") or ""),
            metadata=metadata_to_dict(data.get("metadata")),
        )


__all__ = [
    "RELEASE_TOOL_NAMES",
    "STOP_TOOL_NAMES",
    "SUPPORTED_PLATFORMS",
    "SdkManifest",
    "current_platform",
    "metadata_to_dict",
    "tool_names",
]
