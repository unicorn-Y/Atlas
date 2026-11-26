"""Wire protocol for the out-of-process plugin host.

One JSON-RPC 2.0 document per line, UTF-8 encoded, ``ensure_ascii=False`` so a
Chinese payload stays readable on the wire. ``PROTOCOL_VERSION`` gates the
handshake: the worker refuses an ``initialize`` that names another version and
the parent refuses a handshake result that names another one.

The module is deliberately I/O free. :func:`encode_message` returns the frame
including its terminating newline and :func:`decode_message` accepts one raw
line, so the worker and the manager can share the codec without sharing file
handles.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = 1
JSONRPC_VERSION = "2.0"

#: A single frame may not exceed one mebibyte (terminating newline excluded).
MAX_MESSAGE_BYTES = 1_048_576

#: JSON-RPC 2.0 reserved error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

#: Plugin-host specific codes (the JSON-RPC reserved range ends at -32000).
HOST_UNAUTHORIZED = -32001
HOST_TIMEOUT = -32002
CAPABILITY_DENIED = -32003
CAPABILITY_FAILED = -32004

#: A capability name is a lowercase identifier; the worker intersects this
#: namespace with what the plugin actually declares in ``CAPABILITIES``.
CAPABILITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
METHOD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
MAX_CAPABILITIES = 128

_HANDSHAKE_REQUEST_FIELDS = frozenset(
    {"token", "package_dir", "capabilities", "protocol", "plugin_name"}
)
_HANDSHAKE_RESULT_FIELDS = frozenset({"ok", "protocol", "plugin", "capabilities", "error"})


class ProtocolError(Exception):
    """A frame cannot be encoded or decoded."""


class MessageTooLarge(ProtocolError):  # noqa: N818 -- protocol-mandated name
    """A frame exceeds :data:`MAX_MESSAGE_BYTES`."""


class MalformedMessage(ProtocolError):  # noqa: N818 -- protocol-mandated name
    """A frame is not a JSON-RPC 2.0 object."""


def is_valid_capability_name(name: Any) -> bool:
    """Whether ``name`` may be used as a plugin capability."""
    return isinstance(name, str) and bool(CAPABILITY_NAME_RE.fullmatch(name))


def _reject_constant(value: str) -> Any:
    """``json.loads`` hook: ``NaN``/``Infinity`` are not valid JSON-RPC payloads."""
    raise ValueError(f"non-finite number {value}")


def encode_message(payload: dict[str, Any]) -> bytes:
    """Serialize one frame, newline included.

    Raises ``TypeError`` when the caller passes something other than a dict and
    :class:`MalformedMessage` when the payload is not JSON serializable or
    contains a raw newline (``json.dumps`` escapes string newlines, so the
    assertion is a tripwire for a future serializer change).
    """
    if not isinstance(payload, dict):
        raise TypeError("a plugin-host frame must be a JSON object")
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MalformedMessage(f"message is not JSON serializable: {exc}") from exc
    data = text.encode("utf-8")
    if b"\n" in data or b"\r" in data:
        raise MalformedMessage("message contains a raw newline")
    if len(data) > MAX_MESSAGE_BYTES:
        raise MessageTooLarge(f"message is {len(data)} bytes; limit is {MAX_MESSAGE_BYTES}")
    return data + b"\n"


def decode_message(line: bytes) -> dict[str, Any] | None:
    """Parse one line; return ``None`` for a blank line.

    Raises :class:`MessageTooLarge` when the line is over the limit and
    :class:`MalformedMessage` for invalid UTF-8, invalid JSON, a non-object
    document, or a document without ``"jsonrpc": "2.0"``.
    """
    if not isinstance(line, (bytes, bytearray, memoryview)):
        raise TypeError("a plugin-host frame must be bytes")
    raw = bytes(line).strip()
    if not raw:
        return None
    if len(raw) > MAX_MESSAGE_BYTES:
        raise MessageTooLarge(f"message is {len(raw)} bytes; limit is {MAX_MESSAGE_BYTES}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MalformedMessage("message is not valid UTF-8") from exc
    try:
        payload = json.loads(text, parse_constant=_reject_constant)
    except ValueError as exc:
        raise MalformedMessage(f"message is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise MalformedMessage("message must be a JSON object")
    if payload.get("jsonrpc") != JSONRPC_VERSION:
        raise MalformedMessage('message requires "jsonrpc": "2.0"')
    return payload


def _require_request_id(value: Any, *, allow_none: bool = False) -> None:
    if allow_none and value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value == "":
        raise TypeError("request id must be an integer or a non-empty string")


def _require_method(method: Any) -> None:
    if not isinstance(method, str) or not METHOD_NAME_RE.fullmatch(method):
        raise TypeError(f"invalid method name: {method!r}")


def make_request(
    request_id: int | str, method: str, params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a request frame; ``params`` is omitted when ``None``."""
    _require_request_id(request_id)
    _require_method(method)
    message: dict[str, Any] = {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "method": method,
    }
    if params is not None:
        if not isinstance(params, dict):
            raise TypeError("params must be a JSON object")
        message["params"] = params
    return message


def make_notification(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a notification frame (no id)."""
    _require_method(method)
    message: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if params is not None:
        if not isinstance(params, dict):
            raise TypeError("params must be a JSON object")
        message["params"] = params
    return message


def make_result(request_id: int | str, result: Any) -> dict[str, Any]:
    """Build a successful response frame."""
    _require_request_id(request_id)
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def make_error(
    request_id: int | str | None, code: int, message: str, data: Any = None,
) -> dict[str, Any]:
    """Build an error response frame; ``request_id`` is ``None`` for parse errors."""
    _require_request_id(request_id, allow_none=True)
    if isinstance(code, bool) or not isinstance(code, int):
        raise TypeError("error code must be an integer")
    if not isinstance(message, str):
        raise TypeError("error message must be a string")
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def _capabilities_from(value: Any, *, known: Collection[str] | None) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("capabilities must be an array of strings")
    names: list[str] = []
    for item in value:
        if not is_valid_capability_name(item):
            raise ValueError(f"unknown capability name: {item!r}")
        if item in names:
            raise ValueError(f"duplicate capability name: {item!r}")
        if known is not None and item not in known:
            raise ValueError(f"unknown capability name: {item!r}")
        names.append(item)
    if len(names) > MAX_CAPABILITIES:
        raise ValueError(f"too many capabilities (limit is {MAX_CAPABILITIES})")
    return tuple(names)


@dataclass(frozen=True)
class HandshakeRequest:
    """``initialize`` params: the parent's token, package and explicit grants."""

    token: str
    package_dir: str
    capabilities: tuple[str, ...]
    protocol: int = PROTOCOL_VERSION
    plugin_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Wire form (the token is included; transport is the child's stdin only)."""
        return {
            "token": self.token,
            "package_dir": self.package_dir,
            "capabilities": list(self.capabilities),
            "protocol": self.protocol,
            "plugin_name": self.plugin_name,
        }

    @classmethod
    def from_dict(
        cls, payload: Any, *, known: Collection[str] | None = None,
    ) -> HandshakeRequest:
        """Strictly parse handshake params.

        Unknown fields, a non-absolute package path, a malformed or duplicated
        capability name, and (when ``known`` is supplied) a capability the caller
        does not recognize all raise ``ValueError``.
        """
        if not isinstance(payload, dict):
            raise ValueError("handshake params must be a JSON object")
        unknown = sorted(set(payload) - _HANDSHAKE_REQUEST_FIELDS)
        if unknown:
            raise ValueError(f"unknown handshake field(s): {', '.join(unknown)}")
        token = payload.get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("handshake token must be a non-empty string")
        package_dir = payload.get("package_dir")
        if not isinstance(package_dir, str) or not package_dir:
            raise ValueError("package_dir must be a non-empty path string")
        if "\x00" in package_dir or not os.path.isabs(package_dir):
            raise ValueError("package_dir must be an absolute path")
        protocol_version = payload.get("protocol", PROTOCOL_VERSION)
        if isinstance(protocol_version, bool) or not isinstance(protocol_version, int):
            raise ValueError("protocol must be an integer")
        capabilities = _capabilities_from(payload.get("capabilities", []), known=known)
        plugin_name = payload.get("plugin_name", "")
        if not isinstance(plugin_name, str) or len(plugin_name) > 200:
            raise ValueError("plugin_name must be a string of at most 200 characters")
        return cls(
            token=token,
            package_dir=package_dir,
            capabilities=capabilities,
            protocol=protocol_version,
            plugin_name=plugin_name,
        )


@dataclass(frozen=True)
class HandshakeResult:
    """``initialize`` response: what the worker actually loaded and granted."""

    ok: bool
    protocol: int
    plugin: str
    capabilities: tuple[str, ...]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "protocol": self.protocol,
            "plugin": self.plugin,
            "capabilities": list(self.capabilities),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> HandshakeResult:
        """Strictly parse a handshake result; unknown fields raise ``ValueError``."""
        if not isinstance(payload, dict):
            raise ValueError("handshake result must be a JSON object")
        unknown = sorted(set(payload) - _HANDSHAKE_RESULT_FIELDS)
        if unknown:
            raise ValueError(f"unknown handshake result field(s): {', '.join(unknown)}")
        for field in ("ok", "protocol", "plugin", "capabilities"):
            if field not in payload:
                raise ValueError(f"handshake result is missing {field!r}")
        ok = payload["ok"]
        if not isinstance(ok, bool):
            raise ValueError("handshake result ok must be a boolean")
        protocol_version = payload["protocol"]
        if isinstance(protocol_version, bool) or not isinstance(protocol_version, int):
            raise ValueError("handshake result protocol must be an integer")
        plugin = payload["plugin"]
        if not isinstance(plugin, str):
            raise ValueError("handshake result plugin must be a string")
        capabilities = _capabilities_from(payload["capabilities"], known=None)
        error = payload.get("error")
        if error is not None and not isinstance(error, str):
            raise ValueError("handshake result error must be a string or null")
        return cls(
            ok=ok,
            protocol=protocol_version,
            plugin=plugin,
            capabilities=capabilities,
            error=error,
        )


__all__ = [
    "CAPABILITY_DENIED",
    "CAPABILITY_FAILED",
    "CAPABILITY_NAME_RE",
    "HOST_TIMEOUT",
    "HOST_UNAUTHORIZED",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "MAX_CAPABILITIES",
    "MAX_MESSAGE_BYTES",
    "METHOD_NAME_RE",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSION",
    "HandshakeRequest",
    "HandshakeResult",
    "MalformedMessage",
    "MessageTooLarge",
    "ProtocolError",
    "decode_message",
    "encode_message",
    "is_valid_capability_name",
    "make_error",
    "make_notification",
    "make_request",
    "make_result",
]
