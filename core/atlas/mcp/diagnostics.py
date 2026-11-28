"""Stable failure diagnostics for MCP connections.

A failed connection attempt passes through several layers (transport,
``initialize``, ``tools/list``) and each layer reports a different shape:
typed :class:`atlas.mcp.transport.TransportError` subclasses, SDK errors,
HTTP status codes, JSON-RPC error objects, or the manager's already-scrubbed
``error`` payload. The settings panel needs one vocabulary regardless of the
source, so this module normalizes a failure into:

``failure_kind``
    One of ``transport``, ``auth``, ``protocol``, ``tool_list``, ``timeout``,
    ``permission``, ``unknown``. Unknown shapes fail closed to ``unknown``.
``request_id``
    The JSON-RPC id carried by the failed request, when one is recoverable.
    Never invented from an arbitrary ``id`` attribute.
``detail``
    A secret-scrubbed, truncation-bounded human message (500 characters).

Every public function is pure and total: a malformed input (``None``, a
recursive exception chain, an object whose ``__str__`` raises) produces
``unknown`` diagnostics instead of propagating an error. That matters because
these functions run inside status/health handlers, which must stay renderable
even when a third-party server is broken.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DETAIL_LIMIT",
    "FAILURE_KINDS",
    "McpFailureDiagnostics",
    "classify_failure_kind",
    "diagnose_failure",
    "extract_request_id",
    "failure_detail",
    "failure_fields",
]

#: The closed vocabulary the settings UI and API contract agree on.
FAILURE_KINDS = frozenset(
    {
        "transport",
        "auth",
        "protocol",
        "tool_list",
        "timeout",
        "permission",
        "unknown",
    }
)

#: ``detail`` is bounded so a 10 MB HTML error page cannot become a status frame.
DETAIL_LIMIT = 500

#: Status codes only as standalone tokens, never as a substring of a port/id.
_AUTH_STATUS = re.compile(r"\b(401|403)\b")

_PERMISSION_MARKERS = (
    "permission denied",
    "permissionerror",
    "operation not permitted",
    "access is denied",
    "access denied",
    "eacces",
    "eperm",
)

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "time out",
    "deadline exceeded",
    "etimedout",
)

_TOOL_LIST_MARKERS = (
    "tools/list",
    "tools list",
    "list_tools",
    "tool_flood",
    "tool flood",
    "too many tools",
    "invalid tool",
)

_PROTOCOL_MARKERS = (
    "json-rpc",
    "jsonrpc",
    "json rpc",
    "protocol error",
    "protocol violation",
    "malformed",
    "invalid json",
    "parse error",
    "unexpected token",
    "unexpected end of",
    "schema",
    "validation error",
    "missing field",
    "invalid response",
    "not a json object",
    "method not found",
)

_TRANSPORT_MARKERS = (
    "connection refused",
    "connection reset",
    "connection closed",
    "connection aborted",
    "broken pipe",
    "econnrefused",
    "econnreset",
    "epipe",
    "network error",
    "network is unreachable",
    "fetch failed",
    "connect failed",
    "failed to connect",
    "refused",
    "socket",
    "transport",
    "eof",
)

_PROTOCOL_CODES = frozenset(
    {
        "protocol_error",
        "protocol_violation",
        "parse_error",
        "invalid_request",
        "invalid_response",
        "invalid_json",
        "method_not_found",
        "json_rpc_error",
    }
)

_TRANSPORT_CODES = frozenset(
    {
        "connection_error",
        "connection_closed",
        "connection_refused",
        "connection_reset",
        "config_error",
        "server_error",
        "transport_error",
        "econnrefused",
        "econnreset",
    }
)

_ID_ATTRIBUTES = (
    "request_id",
    "requestId",
    "requestID",
    "rpc_id",
    "rpcId",
    "jsonrpc_id",
    "jsonRpcId",
)

#: Conservative prose extraction: the label must say request/jsonrpc/rpc.
_REQUEST_ID_TEXT = re.compile(
    r"(?i)\b(?:request|jsonrpc|json-rpc|rpc)[ _-]?id\s*[:=#]?\s*[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._:/-]{0,127})"
)

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")

_JSONRPC_CODE_RANGE = range(-32768, -31999)

_MAX_CAUSE_DEPTH = 4


@dataclass(frozen=True)
class McpFailureDiagnostics:
    """Normalized view of one failed MCP request/connection."""

    failure_kind: str = "unknown"
    request_id: str | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "failure_kind": self.failure_kind,
            "request_id": self.request_id,
            "detail": self.detail,
        }


class _Signals:
    """Everything classification may inspect, flattened without side effects."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.type_names: list[str] = []
        self.statuses: list[int] = []
        self.errnos: list[int] = []
        self.codes: list[Any] = []
        self.mappings: list[Mapping[str, Any]] = []
        self.connection_error = False
        self.permission_error = False
        self.timeout_error = False
        self.decode_error = False

    def add_text(self, value: Any) -> None:
        if isinstance(value, str):
            self.texts.append(value)

    @property
    def corpus(self) -> str:
        return " \n ".join(self.texts).casefold()


def _type_names(value: Any) -> list[str]:
    names: list[str] = []
    cls = type(value)
    for base in getattr(cls, "__mro__", ()):
        name = str(getattr(base, "__name__", "") or "")
        if name:
            names.append(name.casefold())
    return names


def _status_of(value: Any) -> int | None:
    for attribute in ("status_code", "status", "http_status"):
        status = getattr(value, attribute, None)
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            return status
    code = getattr(value, "code", None)
    if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
        return code
    return None


def _collect(
    value: Any,
    signals: _Signals,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> None:
    if value is None or depth > _MAX_CAUSE_DEPTH:
        return
    if seen is None:
        seen = set()
    marker = id(value)
    if marker in seen:
        return
    seen.add(marker)

    if isinstance(value, Mapping):
        signals.mappings.append(value)
        for key in (
            "message",
            "detail",
            "error_description",
            "reason",
            "description",
            "cause_type",
        ):
            signals.add_text(value.get(key))
        cause_type = value.get("cause_type") or value.get("exception_type")
        if isinstance(cause_type, str) and cause_type.strip():
            signals.type_names.append(cause_type.casefold())
        code = value.get("code")
        if code is not None:
            signals.codes.append(code)
            if isinstance(code, int) and not isinstance(code, bool):
                if code in _JSONRPC_CODE_RANGE:
                    signals.codes.append("json_rpc_error")
                elif 100 <= code <= 599:
                    signals.statuses.append(code)
        status = value.get("status_code") or value.get("status")
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            signals.statuses.append(status)
        # JSON-RPC envelopes may nest the failure under ``error``.
        nested_error = value.get("error")
        if isinstance(nested_error, Mapping):
            _collect(nested_error, signals, depth=depth + 1, seen=seen)
        elif nested_error is not None:
            signals.add_text(nested_error)
            signals.codes.append("invalid_response")
        nested_data = value.get("data")
        if isinstance(nested_data, Mapping):
            _collect(nested_data, signals, depth=depth + 1, seen=seen)
        # A JSON-RPC response must carry exactly one of result/error.
        if "result" in value and "error" in value:
            signals.codes.append("protocol_error")
        if "jsonrpc" in value and value.get("jsonrpc") not in ("2.0", None):
            signals.codes.append("protocol_error")
        return

    if isinstance(value, BaseException):
        signals.type_names.extend(_type_names(value))
        try:
            signals.add_text(str(value))
            signals.add_text(repr(value))
        except Exception:  # noqa: BLE001 - a broken __str__ must not break status
            signals.add_text(type(value).__name__)
        status = _status_of(value)
        if status is not None:
            signals.statuses.append(status)
        errno = getattr(value, "errno", None)
        if isinstance(errno, int) and not isinstance(errno, bool):
            signals.errnos.append(errno)
        code = getattr(value, "code", None)
        if code is not None and not isinstance(code, bool):
            signals.codes.append(code)
        signals.connection_error = signals.connection_error or isinstance(
            value, (ConnectionError, OSError),
        )
        signals.permission_error = signals.permission_error or isinstance(value, PermissionError)
        signals.timeout_error = signals.timeout_error or isinstance(
            value, (TimeoutError, asyncio.TimeoutError),
        )
        signals.decode_error = signals.decode_error or isinstance(
            value, (json.JSONDecodeError, UnicodeDecodeError),
        )
        for attribute in ("error", "data", "details"):
            nested = getattr(value, attribute, None)
            if isinstance(nested, Mapping):
                _collect(nested, signals, depth=depth + 1, seen=seen)
        # Follow explicit chains; implicit context is followed only one hop so
        # ``raise ... from`` is enough and unrelated ambient exceptions are not.
        cause = getattr(value, "__cause__", None)
        if cause is not None:
            _collect(cause, signals, depth=depth + 1, seen=seen)
        elif depth == 0:
            context = getattr(value, "__context__", None)
            if context is not None:
                _collect(context, signals, depth=depth + 1, seen=seen)
        return

    if isinstance(value, str):
        signals.add_text(value)
        return

    # Last resort for JSON-safe scalars/containers (a payload may be a plain
    # dict-like object instead of a Mapping).
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in list(value)[:20]:
            _collect(item, signals, depth=depth + 1, seen=seen)
        return
    text = getattr(value, "message", None)
    if text is not None:
        signals.add_text(text)
    signals.type_names.extend(_type_names(value))


def _contains_any(corpus: str, markers: tuple[str, ...]) -> bool:
    return any(marker in corpus for marker in markers)


def _is_auth(signals: _Signals) -> bool:
    if any(status in (401, 403) for status in signals.statuses):
        return True
    try:
        from atlas.mcp.auth_hints import looks_like_auth_failure
    except (ImportError, RuntimeError, TypeError, ValueError):  # local module is always present
        looks_like_auth_failure = None  # type: ignore[assignment]
    if looks_like_auth_failure is not None and looks_like_auth_failure(signals.corpus):
        return True
    return any(
        marker in signals.corpus
        for marker in ("unauthorized", "invalid_token", "invalid token", "oauth")
    ) or any("unauthorized" in name for name in signals.type_names) or any(
        str(code).casefold() in {"unauthorized", "authorization_rejected", "invalid_token"}
        for code in signals.codes
    )


def _is_permission(signals: _Signals) -> bool:
    if signals.permission_error:
        return True
    if any(errno in (1, 13) for errno in signals.errnos):
        return True
    return _contains_any(signals.corpus, _PERMISSION_MARKERS)


def _is_timeout(signals: _Signals) -> bool:
    if signals.timeout_error:
        return True
    if any("timeout" in name for name in signals.type_names):
        return True
    return _contains_any(signals.corpus, _TIMEOUT_MARKERS)


def _is_tool_list(signals: _Signals, phase: str | None) -> bool:
    normalized = (phase or "").strip().casefold()
    if normalized in {"tools/list", "tools-list", "tool_list", "tools_list"}:
        return True
    if any(str(code).casefold() == "mcp.tool_flood" for code in signals.codes):
        return True
    if any("toolflood" in name for name in signals.type_names):
        return True
    return _contains_any(signals.corpus, _TOOL_LIST_MARKERS)


def _is_protocol(signals: _Signals) -> bool:
    if signals.decode_error:
        return True
    if any(
        isinstance(code, int) and not isinstance(code, bool) and code in _JSONRPC_CODE_RANGE
        for code in signals.codes
    ):
        return True
    if any(str(code).casefold() in _PROTOCOL_CODES for code in signals.codes):
        return True
    if any(
        token in name for name in signals.type_names for token in ("jsonrpc", "protocolerror")
    ):
        return True
    for mapping in signals.mappings:
        if "jsonrpc" in mapping and mapping.get("jsonrpc") not in ("2.0", None):
            return True
        if "result" in mapping and "error" in mapping:
            return True
        if "error" in mapping and not isinstance(mapping.get("error"), (Mapping, type(None))):
            return True
    return _contains_any(signals.corpus, _PROTOCOL_MARKERS)


def _is_transport(signals: _Signals) -> bool:
    if signals.connection_error:
        return True
    if any(500 <= status <= 599 for status in signals.statuses):
        return True
    # OSError covers ConnectionRefused/Reset/BrokenPipe; PermissionError was
    # already classified above and must not be re-read as a generic transport.
    if any(
        token in name
        for name in signals.type_names
        for token in (
            "connection",
            "transporterror",
            "transportclosed",
            "transportconfig",
            "transportserver",
            "filenotfound",
            "notadirectory",
            "isdirectory",
        )
    ):
        return True
    if any(str(code).casefold() in _TRANSPORT_CODES for code in signals.codes):
        return True
    return _contains_any(signals.corpus, _TRANSPORT_MARKERS)


def _safe_signals(value: Any) -> _Signals:
    signals = _Signals()
    try:
        _collect(value, signals)
    except Exception:  # noqa: BLE001 - classification must stay total
        return signals
    return signals


def classify_failure_kind(value: Any, *, phase: str | None = None) -> str:
    """Return the stable failure kind for one exception/payload.

    Priority reflects actionability: authentication and permission refusals
    first, then timeouts, then the request phase (``tools/list``), then
    framing/protocol problems, then the transport layer. Anything not
    recognized fails closed to ``unknown``.
    """
    signals = _safe_signals(value)
    try:
        if _is_auth(signals):
            return "auth"
        if _is_permission(signals):
            return "permission"
        if _is_timeout(signals):
            return "timeout"
        if _is_tool_list(signals, phase):
            return "tool_list"
        if _is_protocol(signals):
            return "protocol"
        if _is_transport(signals):
            return "transport"
    except Exception:  # noqa: BLE001 - never break the status frame
        return "unknown"
    return "unknown"


def _valid_request_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if _VALID_REQUEST_ID.fullmatch(text):
            return text
    return None


def _request_id_from_mapping(mapping: Mapping[str, Any], *, jsonrpc_only: bool) -> str | None:
    for key in _ID_ATTRIBUTES:
        if key in mapping:
            found = _valid_request_id(mapping.get(key))
            if found is not None:
                return found
    if "id" in mapping:
        looks_like_jsonrpc = (
            "jsonrpc" in mapping
            or ("code" in mapping and "message" in mapping)
            or isinstance(mapping.get("error"), Mapping)
        )
        if looks_like_jsonrpc or not jsonrpc_only:
            found = _valid_request_id(mapping.get("id"))
            if found is not None:
                return found
    return None


def _request_id_from_value(
    value: Any,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> str | None:
    if value is None or depth > _MAX_CAUSE_DEPTH:
        return None
    if seen is None:
        seen = set()
    marker = id(value)
    if marker in seen:
        return None
    seen.add(marker)

    if isinstance(value, Mapping):
        found = _request_id_from_mapping(value, jsonrpc_only=True)
        if found is not None:
            return found
        for key in ("error", "data"):
            nested = value.get(key)
            if isinstance(nested, Mapping):
                found = _request_id_from_value(nested, depth=depth + 1, seen=seen)
                if found is not None:
                    return found
        return None

    if isinstance(value, BaseException):
        for attribute in _ID_ATTRIBUTES:
            found = _valid_request_id(getattr(value, attribute, None))
            if found is not None:
                return found
        # ``.id`` is only trusted for an actual JSON-RPC error object, never for
        # an arbitrary exception that happens to expose ``id``.
        error = getattr(value, "error", None)
        jsonrpc_shaped = isinstance(error, Mapping) and "code" in error and "message" in error
        if jsonrpc_shaped:
            found = _valid_request_id(getattr(value, "id", None))
            if found is not None:
                return found
            found = _request_id_from_value(error, depth=depth + 1, seen=seen)
            if found is not None:
                return found
        data = getattr(value, "data", None)
        if isinstance(data, Mapping):
            found = _request_id_from_value(data, depth=depth + 1, seen=seen)
            if found is not None:
                return found
        cause = getattr(value, "__cause__", None)
        if cause is not None:
            return _request_id_from_value(cause, depth=depth + 1, seen=seen)
        return None

    if isinstance(value, str):
        match = _REQUEST_ID_TEXT.search(value)
        if match is not None:
            return _valid_request_id(match.group(1))
    return None


def extract_request_id(value: Any) -> str | None:
    """Best-effort JSON-RPC request id; ``None`` when the shape does not say."""
    try:
        return _request_id_from_value(value)
    except Exception:  # noqa: BLE001 - request ids are advisory
        return None


def _message_from(value: Any) -> str:
    if isinstance(value, Mapping):
        message = value.get("message") or value.get("detail") or value.get("reason")
        if isinstance(message, str) and message.strip():
            message = message.strip()
            # The manager's start error message is generic ("failed to start");
            # ``cause_type`` is the actionable half that names the real failure.
            cause = value.get("cause_type") or value.get("exception_type")
            if (
                isinstance(cause, str)
                and cause.strip()
                and cause.casefold() not in message.casefold()
            ):
                return f"{cause.strip()}: {message}"
            return message
        nested_error = value.get("error")
        if isinstance(nested_error, Mapping):
            nested_message = nested_error.get("message")
            if isinstance(nested_message, str) and nested_message.strip():
                return nested_message.strip()
        code = value.get("code")
        if code is not None:
            try:
                return f"code={code}"
            except Exception:  # noqa: BLE001
                return ""
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError, RuntimeError, RecursionError):
            return ""
    if isinstance(value, BaseException):
        try:
            text = str(value).strip()
        except Exception:  # noqa: BLE001
            return type(value).__name__
        return f"{type(value).__name__}: {text}" if text else type(value).__name__
    if isinstance(value, str):
        return value.strip()
    try:
        return str(value)
    except Exception:  # noqa: BLE001
        return ""


def _scrub_detail(text: str) -> str:
    """Redact known secrets; suppress the detail entirely if that is impossible."""
    try:
        from atlas.secrets_store import scrub

        scrubbed = scrub(text)
        return scrubbed if isinstance(scrubbed, str) else str(scrubbed)
    except Exception:  # noqa: BLE001 - fail closed rather than leak raw text
        return "（详情已隐去）"


def failure_detail(value: Any, *, limit: int = DETAIL_LIMIT) -> str:
    """Secret-scrubbed, ``limit``-bounded detail for display."""
    try:
        text = _message_from(value)
        if not text:
            return ""
        text = _scrub_detail(text)
        bound = max(1, int(limit))
        return text[:bound]
    except Exception:  # noqa: BLE001 - diagnostics must not raise
        return ""


def diagnose_failure(value: Any, *, phase: str | None = None) -> McpFailureDiagnostics:
    """Normalize one failure into the three public fields."""
    kind = classify_failure_kind(value, phase=phase)
    if kind not in FAILURE_KINDS:  # defensive: the classifier only returns members
        kind = "unknown"
    return McpFailureDiagnostics(
        failure_kind=kind,
        request_id=extract_request_id(value),
        detail=failure_detail(value),
    )


def failure_fields(value: Any, *, phase: str | None = None) -> dict[str, Any]:
    """API-ready fields, or ``{}`` when there is no failure to describe.

    ``None`` means "no failure record"; any other value means "a failure
    happened and its cause is this shape", so the result is always populated
    (unknown shapes become ``failure_kind="unknown"``).
    """
    if value is None:
        return {}
    try:
        return diagnose_failure(value, phase=phase).as_dict()
    except Exception:  # noqa: BLE001 - fail closed and still render a failure
        return {"failure_kind": "unknown", "request_id": None, "detail": ""}
