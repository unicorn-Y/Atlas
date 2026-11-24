"""Model-facing connector tools over :class:`ConnectorService`.

No registration happens at import time; ``connector_tool_registrations`` is the
explicit wiring seam.  Handlers never return or log plaintext credentials: the
service view carries only ``credential_masked``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from atlas.connectors.archive import (
    ManifestError,
    validate_upstream_manifest,
)
from atlas.connectors.service import ConnectorError, ConnectorService

CONNECTOR_TOOLSET = "connectors"

CONNECTOR_TOOLS = [
    {
        "name": "connector_list",
        "description": "List bound connector accounts (no credential values).",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "connector_status",
        "description": (
            "Report one connector account's binding and whether its credential "
            "currently resolves. The credential is returned masked only."
        ),
        "parameters": {
            "type": "object",
            "properties": {"connector_id": {"type": "string"}},
            "required": ["connector_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "connector_bind",
        "description": (
            "Bind (or replace) one connector account. A supplied secret is written "
            "to the owner-only credential store; only its reference name is kept in "
            "the account record."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "connector_id": {"type": "string"},
                "account_id": {"type": "string"},
                "display_name": {"type": "string"},
                "secret": {"type": "string"},
                "credential_ref": {
                    "type": "string",
                    "description": "Existing env-style reference to use instead of a new secret.",
                },
            },
            "required": ["connector_id", "account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "connector_revoke",
        "description": "Remove a connector account and any credential reference it created.",
        "parameters": {
            "type": "object",
            "properties": {"connector_id": {"type": "string"}},
            "required": ["connector_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "connector_manifest",
        "description": (
            "Build and validate a versioned upstream skill/capability archive manifest "
            "for a bound connector."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "connector_id": {"type": "string"},
                "connector_version": {"type": "string"},
                "skills": {"type": "array", "items": {"type": "object"}},
                "capabilities": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["connector_id", "connector_version"],
            "additionalProperties": False,
        },
    },
]


def _envelope(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = data.get("error") if is_error and isinstance(data, dict) else json.dumps(
        data, ensure_ascii=False, default=str,
    )
    return {
        "_multimodal": True,
        "content": [{"type": "text", "text": str(text)}],
        "data": data,
        "is_error": is_error,
    }


def build_connector_tool_handlers(
    service: ConnectorService,
) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]]:
    """``{tool_name: handler(args, **kwargs)}`` bound to one service."""

    async def list_connectors(
        _args: dict[str, Any] | None = None, **_kwargs: Any,
    ) -> dict[str, Any]:
        views = await asyncio.to_thread(service.list)
        return _envelope({"connectors": [view.to_dict() for view in views]})

    async def status(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            view = await asyncio.to_thread(service.status, str(args.get("connector_id") or ""))
        except (ConnectorError, TypeError, ValueError) as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(view.to_dict())

    async def bind(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            view = await asyncio.to_thread(
                service.bind,
                str(args.get("connector_id") or ""),
                str(args.get("account_id") or ""),
                display_name=str(args.get("display_name") or ""),
                secret=args.get("secret"),
                credential_ref=args.get("credential_ref"),
            )
        except (ConnectorError, TypeError, ValueError) as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(view.to_dict())

    async def revoke(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            removed = await asyncio.to_thread(
                service.revoke, str(args.get("connector_id") or ""),
            )
        except (ConnectorError, TypeError, ValueError) as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope({"connector_id": str(args.get("connector_id") or ""), "revoked": removed})

    async def manifest(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(
                service.build_manifest,
                str(args.get("connector_id") or ""),
                str(args.get("connector_version") or ""),
                skills=args.get("skills") or (),
                capabilities=args.get("capabilities") or (),
            )
        except (ConnectorError, ManifestError, TypeError, ValueError) as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(validate_upstream_manifest(payload).to_dict())

    return {
        "connector_list": list_connectors,
        "connector_status": status,
        "connector_bind": bind,
        "connector_revoke": revoke,
        "connector_manifest": manifest,
    }


def connector_tool_definitions() -> list[dict[str, Any]]:
    return [dict(tool) for tool in CONNECTOR_TOOLS]


def connector_tool_registrations(service: ConnectorService) -> list[dict[str, Any]]:
    """Keyword dicts ready for ``registry.register`` (async handlers)."""
    handlers = build_connector_tool_handlers(service)
    return [
        {
            "name": tool["name"],
            "toolset": CONNECTOR_TOOLSET,
            "schema": tool,
            "handler": handlers[tool["name"]],
            "is_async": True,
            "description": tool.get("description", ""),
        }
        for tool in CONNECTOR_TOOLS
    ]


__all__ = [
    "CONNECTOR_TOOLSET",
    "CONNECTOR_TOOLS",
    "build_connector_tool_handlers",
    "connector_tool_definitions",
    "connector_tool_registrations",
]
