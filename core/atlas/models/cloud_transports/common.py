"""Shared primitives for Atlas-owned cloud model transports.

Everything here is transport plumbing: optional-dependency guards with clear
runtime errors, an HTTP response value object, pooled HTTPX clients that never
inherit the host proxy, SSE iteration for native streaming, and the normalized
``CloudCompletion`` result every native transport returns.

Importing this module has no side effects: no optional SDK is imported, no
socket is opened, no credential is read.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

_INSTALL_HINTS: dict[str, str] = {
    "boto3": "pip install boto3",
    "botocore": "pip install boto3",
    "google.auth": "pip install google-auth",
    "azure.identity": "pip install azure-identity",
}


class CloudTransportError(RuntimeError):
    """A native cloud transport failed to complete (HTTP, protocol or auth)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.code = code


class OptionalDependencyError(RuntimeError):
    """An optional SDK needed by this transport is not installed."""


def optional_available(module_name: str) -> bool:
    """True when ``module_name`` can be imported (does not import it)."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):  # a parent package can be broken
        return False


def require_optional(module_name: str, *, feature: str, install_hint: str | None = None) -> Any:
    """Import an optional SDK or raise :class:`OptionalDependencyError`.

    The error text names the missing package, the feature that needs it and the
    exact install command, so a user never sees a bare ``ImportError``.
    """
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        hint = install_hint or _INSTALL_HINTS.get(module_name, f"pip install {module_name.split('.')[0]}")
        raise OptionalDependencyError(
            f"{module_name} is not installed; {feature} requires it. Install with: {hint}"
        ) from exc


@dataclass
class HttpResponse:
    """Minimal response object shared by every transport (and by test doubles)."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        try:
            return json.loads(self.text or "null")
        except json.JSONDecodeError as exc:
            raise CloudTransportError(
                f"provider returned non-JSON body (HTTP {self.status_code}): {self.text[:400]}",
                status_code=self.status_code,
                body=self.text,
                code="invalid_json",
            ) from exc


# ---------------------------------------------------------------------------
# HTTPX client pool. ``trust_env=False`` on purpose: these native transports
# are rejected by the model proxy/CA settings (see network_transport), and a
# host-level HTTP(S)_PROXY silently redirecting a cloud control-plane request
# would contradict that rejection. Callers that need a proxy must inject their
# own ``http_post``/client.
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT = 600.0
_CLIENTS: dict[float, Any] = {}
_CLIENTS_LOCK = threading.Lock()


def _client_for(timeout: float | None) -> Any:
    import httpx

    key = float(timeout if timeout is not None else _DEFAULT_TIMEOUT)
    client = _CLIENTS.get(key)
    if client is None:
        with _CLIENTS_LOCK:
            client = _CLIENTS.get(key)
            if client is None:
                client = _CLIENTS[key] = httpx.Client(
                    timeout=httpx.Timeout(connect=30.0, read=key, write=60.0, pool=30.0),
                    trust_env=False,
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=40),
                )
    return client


def reset_http_clients() -> None:
    """Close every pooled client (tests, profile switches)."""
    with _CLIENTS_LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for client in clients:
        with suppress(Exception):  # closing must never mask the real failure
            client.close()


def default_http_post(
    url: str, *, headers: Mapping[str, str], body: bytes, timeout: float | None = None,
) -> HttpResponse:
    """Real HTTPS POST via httpx; the default seam for :func:`send_converse`."""
    response = _client_for(timeout).post(url, headers=dict(headers), content=body)
    return HttpResponse(response.status_code, dict(response.headers), response.content)


def iter_sse_json(
    url: str, *, headers: Mapping[str, str], body: bytes, timeout: float | None = None,
) -> Iterator[dict[str, Any]]:
    """POST ``body`` and yield each ``data:`` JSON object from the SSE stream.

    A non-2xx status is raised after the bounded body read, so the caller sees
    the provider's error JSON rather than an empty stream.
    """
    response = _client_for(timeout).stream("POST", url, headers=dict(headers), content=body)
    with response as stream:
        if stream.status_code >= 400:
            text = stream.read().decode("utf-8", errors="replace")
            raise CloudTransportError(
                f"provider stream rejected the request (HTTP {stream.status_code}): {text[:1000]}",
                status_code=stream.status_code,
                body=text,
                code="stream_http_error",
            )
        buffer = ""
        for chunk in stream.iter_text():
            buffer += chunk or ""
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                payload = _sse_payload(line)
                if payload is not None:
                    yield payload
        if buffer.strip():
            payload = _sse_payload(buffer)
            if payload is not None:
                yield payload


def _sse_payload(line: str) -> dict[str, Any] | None:
    line = line.rstrip("\r")
    if not line.startswith("data:"):
        return None
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return None
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


@runtime_checkable
class RequestSigner(Protocol):
    """Adds authentication headers to one outbound request."""

    def __call__(
        self, *, method: str, url: str, headers: dict[str, str], body: bytes,
    ) -> Mapping[str, str]: ...


HttpPost = Callable[..., HttpResponse]


@dataclass
class CloudCompletion:
    """Normalized result shared by every native cloud transport.

    The shape mirrors Atlas' OpenAI chat-completion conventions so the router
    can consume it without provider-specific branches: ``text`` is the visible
    answer, ``tool_calls`` are OpenAI-shaped dicts, ``usage`` uses
    ``prompt_tokens``/``completion_tokens``/``total_tokens`` (eventually with
    cache counters), and ``finish_reason`` is the OpenAI vocabulary
    (``stop``/``tool_calls``/``length``/``content_filter``).
    """

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str = "stop"
    reasoning_content: str | None = None
    reasoning_details: list[dict[str, Any]] = field(default_factory=list)
    raw: Any = field(default=None, repr=False, compare=False)

    def openai_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        if self.reasoning_content:
            message["reasoning_content"] = self.reasoning_content
        if self.reasoning_details:
            message["reasoning_details"] = self.reasoning_details
        return message

    def openai_response(self, *, model: str = "") -> dict[str, Any]:
        return {
            "model": model,
            "choices": [
                {"index": 0, "message": self.openai_message(), "finish_reason": self.finish_reason}
            ],
            "usage": dict(self.usage),
        }
