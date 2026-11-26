"""MCP server-initiated sampling behind an explicit user approval gate.

Sampling lets an MCP server ask the client's model to generate text. It is a
powerful capability, so this bridge is fail-closed: a user-facing approver must
return exactly ``True`` before the sampler is invoked. Rejections, approver
errors, and timeouts never call the sampler, and audit records carry counts
only (no message bodies).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger()

__all__ = [
    "SamplingBridge",
    "SamplingDenied",
    "SamplingRejected",
    "SamplingRequest",
    "parse_sampling_request",
]

#: MCP sampling messages may only carry these roles; a system prompt is separate.
SAMPLING_ROLES = frozenset({"user", "assistant"})


class SamplingDenied(RuntimeError):  # noqa: N818 - public name fixed by the API contract
    """The sampling request was refused by this client (invalid or failed)."""


class SamplingRejected(SamplingDenied):  # noqa: N818 - public name fixed by the API contract
    """A human (or the approval gate) declined the request."""


@dataclass(frozen=True, slots=True)
class SamplingRequest:
    """A validated sampling request handed to the approver and the sampler."""

    messages: list[dict[str, Any]]
    model_preferences: dict[str, Any] | None
    system_prompt: str | None
    max_tokens: int
    temperature: float | None
    stop_sequences: list[str]
    metadata: dict[str, Any] = field(default_factory=dict)


def _text_content(role: str, content: Any) -> str:
    if isinstance(content, str):
        if not content:
            raise SamplingDenied("sampling message content must not be empty")
        return content
    if isinstance(content, list):
        texts = [
            part["text"]
            for part in content
            if isinstance(part, Mapping)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        if not texts:
            raise SamplingDenied("sampling message content has no text parts")
        return "\n".join(texts)
    raise SamplingDenied(f"sampling message content for role {role!r} is not text")


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SamplingDenied(f"sampling {label} must be a positive integer")
    return value


def _optional_number(value: Any, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SamplingDenied(f"sampling {label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise SamplingDenied(f"sampling {label} must be finite")
    return number


def _stop_sequences(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise SamplingDenied("sampling stopSequences must be an array of strings")
    if any(not isinstance(item, str) for item in value):
        raise SamplingDenied("sampling stopSequences must contain only strings")
    return list(value)


def parse_sampling_request(
    params: Mapping[str, Any], *, max_tokens_cap: int = 4096
) -> SamplingRequest:
    """Validate an MCP ``sampling/createMessage`` request into a local request.

    ``maxTokens`` above the cap is clamped (not rejected) and marked in
    ``metadata["clamped"]`` so the approver can see the effective budget.
    """
    if not isinstance(params, Mapping):
        raise SamplingDenied("sampling params must be an object")
    cap = _positive_int(max_tokens_cap, "max_tokens_cap")
    raw_messages = params.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise SamplingDenied("sampling requires at least one message")
    messages: list[dict[str, Any]] = []
    for raw in raw_messages:
        if not isinstance(raw, Mapping):
            raise SamplingDenied("sampling messages must be objects")
        role = raw.get("role")
        if role not in SAMPLING_ROLES:
            raise SamplingDenied("sampling message role must be 'user' or 'assistant'")
        messages.append({"role": role, "content": _text_content(role, raw.get("content"))})
    max_tokens_raw = params.get("maxTokens", params.get("max_tokens"))
    max_tokens = _positive_int(max_tokens_raw, "maxTokens")
    clamped = max_tokens > cap
    if clamped:
        max_tokens = cap
    preferences_raw = params.get("modelPreferences", params.get("model_preferences"))
    if preferences_raw is not None and not isinstance(preferences_raw, Mapping):
        raise SamplingDenied("sampling modelPreferences must be an object")
    system_prompt = params.get("systemPrompt", params.get("system_prompt"))
    if system_prompt is not None and not isinstance(system_prompt, str):
        raise SamplingDenied("sampling systemPrompt must be a string")
    temperature = _optional_number(params.get("temperature"), "temperature")
    stop_sequences = _stop_sequences(params.get("stopSequences", params.get("stop_sequences")))
    metadata_raw = params.get("metadata")
    if metadata_raw is not None and not isinstance(metadata_raw, Mapping):
        raise SamplingDenied("sampling metadata must be an object")
    metadata = {str(key): value for key, value in (metadata_raw or {}).items()}
    if clamped:
        metadata["clamped"] = True
    return SamplingRequest(
        messages=messages,
        model_preferences=dict(preferences_raw) if isinstance(preferences_raw, Mapping) else None,
        system_prompt=system_prompt if isinstance(system_prompt, str) else None,
        max_tokens=max_tokens,
        temperature=temperature,
        stop_sequences=stop_sequences,
        metadata=metadata,
    )


class _AuditError(Exception):
    """Internal marker: an audit callback raised."""


class SamplingBridge:
    """Approval-gated MCP sampling bridge; refuses to exist without an approver."""

    def __init__(
        self,
        *,
        sampler: Callable[[SamplingRequest], Awaitable[Mapping[str, Any] | str]],
        approver: Callable[[SamplingRequest], Awaitable[bool]],
        timeout: float = 120.0,
        max_tokens_cap: int = 4096,
        audit: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        if not callable(approver):
            raise ValueError(
                "SamplingBridge requires an approver callback; refusing to auto-approve"
            )
        if not callable(sampler):
            raise ValueError("SamplingBridge requires a sampler callback")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("SamplingBridge timeout must be a positive number")
        _positive_int(max_tokens_cap, "max_tokens_cap")
        if audit is not None and not callable(audit):
            raise ValueError("SamplingBridge audit must be callable")
        self._sampler = sampler
        self._approver = approver
        self._audit_callback = audit
        self.timeout = float(timeout)
        self.max_tokens_cap = int(max_tokens_cap)

    async def sample(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Approve, then sample; return an MCP ``CreateMessageResult`` shape."""
        request = parse_sampling_request(params, max_tokens_cap=self.max_tokens_cap)
        approved = await self._approve(request)
        self._audit(approved, request)
        if not approved:
            raise SamplingRejected("sampling was not approved")
        raw = await self._run_sampler(request)
        return self._result(raw)

    async def _approve(self, request: SamplingRequest) -> bool:
        try:
            decision = await asyncio.wait_for(self._approver(request), timeout=self.timeout)
        except TimeoutError as exc:
            raise SamplingRejected("sampling approval timed out") from exc
        except Exception as exc:  # noqa: BLE001 - re-raised as a rejection
            raise SamplingRejected(
                f"sampling approval failed ({type(exc).__name__})"
            ) from exc
        return decision is True

    async def _run_sampler(self, request: SamplingRequest) -> Mapping[str, Any] | str:
        try:
            return await asyncio.wait_for(self._sampler(request), timeout=self.timeout)
        except TimeoutError as exc:
            raise SamplingDenied("sampling provider timed out") from exc
        except Exception as exc:  # noqa: BLE001 - re-raised as a typed denial
            raise SamplingDenied(
                f"sampling provider failed ({type(exc).__name__})"
            ) from exc

    @staticmethod
    def _result(raw: Mapping[str, Any] | str) -> dict[str, Any]:
        if isinstance(raw, str):
            if not raw:
                raise SamplingDenied("sampling provider returned empty text")
            return {
                "role": "assistant",
                "content": {"type": "text", "text": raw},
                "model": "unknown",
            }
        if not isinstance(raw, Mapping):
            raise SamplingDenied("sampling provider returned no text content")
        text = raw.get("text")
        model = raw.get("model")
        if not isinstance(text, str) or not text:
            content = raw.get("content")
            if isinstance(content, str) and content:
                text = content
            elif isinstance(content, Mapping) and isinstance(content.get("text"), str):
                text = content["text"]
            else:
                text = None
        if not isinstance(text, str) or not text:
            raise SamplingDenied("sampling provider returned no text content")
        return {
            "role": "assistant",
            "content": {"type": "text", "text": text},
            "model": model if isinstance(model, str) and model else "unknown",
        }

    def _audit(self, approved: bool, request: SamplingRequest) -> None:
        if self._audit_callback is None:
            return
        record = {
            "approved": approved,
            "messages": len(request.messages),
            "max_tokens": request.max_tokens,
        }
        try:
            self._audit_impl(record)
        except _AuditError as exc:
            # Auditing is diagnostic: never turn a valid decision into a failure.
            log.warning("mcp.sampling_audit_failed", error=str(exc))

    def _audit_impl(self, record: Mapping[str, Any]) -> None:
        callback = self._audit_callback
        assert callback is not None
        try:
            callback(record)
        except Exception as exc:  # noqa: BLE001 - re-raised as the internal marker
            raise _AuditError(type(exc).__name__) from exc
