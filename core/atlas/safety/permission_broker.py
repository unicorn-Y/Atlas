"""Generic permission broker port and the ApprovalService adapter.

ZCode exposes one ``PermissionPort`` to every tool gate: a request returns a
closed decision carrying ``modifiedInput`` / ``inputAdjustments`` and optional
permission-rule updates, and the gate applies the adjusted arguments before the
tool runs. Atlas had that information inside :class:`ApprovalService` but every
caller spoke a different dialect — ``"allow"`` strings, ``{"outcome": ...}``
dicts, and silent argument replacement only on the native kernel path.

This module makes the contract explicit:

* :class:`PermissionDecision` is the one answer shape. ``adjusted_arguments``
  applies ``modified_input`` and then the ordered ``input_adjustments``.
* :class:`PermissionBrokerPort` is the structural port (request/decide/pending/
  cancel). New brokers only need these methods.
* :class:`ApprovalServiceBroker` adapts the existing service without changing
  its persistence, timeout or session-grant semantics.
* :func:`decision_from_answer` normalizes legacy callback answers so a dict
  carrying ``modified_input`` is never flattened into an unrecognised string
  (which used to fail closed and discard the user's edit).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from atlas.approval_outcome import ALLOWED, normalize

__all__ = [
    "ApprovalServiceBroker",
    "PermissionBrokerPort",
    "PermissionDecision",
    "decision_from_answer",
    "permission_updates_of",
]


def _mapping(value: Any) -> dict[str, Any] | None:
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else None


def _adjustments(value: Any) -> tuple[dict[str, Any], ...]:
    if not value:
        return ()

    def one(item: Any) -> dict[str, Any] | None:
        if isinstance(item, Mapping):
            return copy.deepcopy(dict(item))
        path = getattr(item, "path", None)
        if path is not None:
            return {"path": copy.deepcopy(path), "value": copy.deepcopy(
                getattr(item, "value", None)
            )}
        return None

    if isinstance(value, Mapping):
        return (copy.deepcopy(dict(value)),)
    try:
        return tuple(
            converted for item in value if (converted := one(item)) is not None
        )
    except TypeError:
        return ()


def _updates(value: Any) -> tuple[dict[str, Any], ...]:
    if not value:
        return ()
    if isinstance(value, Mapping):
        return (copy.deepcopy(dict(value)),)
    try:
        return tuple(
            copy.deepcopy(dict(item)) for item in value if isinstance(item, Mapping)
        )
    except TypeError:
        return ()


def _apply_adjustments(
    arguments: dict[str, Any], adjustments: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Apply ``{path, value}`` patches in order; a missing path fails closed."""
    result = copy.deepcopy(arguments)
    for patch in adjustments:
        path = patch.get("path")
        if isinstance(path, str):
            keys: list[Any] = [path]
        elif isinstance(path, (list, tuple)):
            keys = list(path)
        else:
            raise ValueError("input adjustment path must be a key or a key list")
        if not keys:
            raise ValueError("input adjustment path must not be empty")
        cursor: Any = result
        for key in keys[:-1]:
            if isinstance(cursor, dict) and isinstance(key, str) and key in cursor:
                cursor = cursor[key]
            elif isinstance(cursor, list) and isinstance(key, int) and 0 <= key < len(cursor):
                cursor = cursor[key]
            else:
                raise ValueError("input adjustment path does not exist")
        last = keys[-1]
        if isinstance(cursor, dict) and isinstance(last, str):
            cursor[last] = copy.deepcopy(patch.get("value"))
        elif isinstance(cursor, list) and isinstance(last, int) and 0 <= last < len(cursor):
            cursor[last] = copy.deepcopy(patch.get("value"))
        else:
            raise ValueError("input adjustment path does not exist")
    return result


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    """One closed permission answer plus every mutation it carries."""

    outcome: str
    reason: str = ""
    request_id: str = ""
    modified_input: dict[str, Any] | None = None
    input_adjustments: tuple[dict[str, Any], ...] = ()
    permission_updates: tuple[dict[str, Any], ...] = ()
    session_permission_updates: tuple[dict[str, Any], ...] = ()

    @property
    def allowed(self) -> bool:
        return self.outcome == ALLOWED

    def adjusted_arguments(self, original: Mapping[str, Any]) -> dict[str, Any]:
        """Original arguments with ``modifiedInput``/``inputAdjustments`` applied.

        A replacement returns the replacement as-is (the client showed the full
        new object); patches then apply in order. Never mutates ``original``.
        """
        base = self.modified_input if self.modified_input is not None else dict(original)
        result = copy.deepcopy(base)
        if self.input_adjustments:
            result = _apply_adjustments(result, self.input_adjustments)
        return result


def decision_from_answer(value: Any, *, request_id: str = "") -> PermissionDecision:
    """Normalize an approval callback answer onto :class:`PermissionDecision`.

    Accepts a decision, a legacy string, a bool, or the dict shape transports
    already return (``outcome``/``decision``/``choice`` plus ``modified_input``).
    An unrecognised answer maps to ``unavailable`` — never to consent.
    """
    if isinstance(value, PermissionDecision):
        return value
    if isinstance(value, Mapping):
        outcome_value = (
            value.get("outcome")
            or value.get("decision")
            or value.get("choice")
            or value.get("allowed")
            or value.get("result")
        )
        final = normalize(outcome_value)
        return PermissionDecision(
            outcome=final,
            reason=str(value.get("reason") or value.get("deny_reason") or ""),
            request_id=str(value.get("request_id") or request_id or ""),
            modified_input=_mapping(
                value.get("modified_input", value.get("modifiedInput", value.get("effective_arguments")))
            ),
            input_adjustments=_adjustments(
                value.get("input_adjustments", value.get("inputAdjustments"))
            ),
            permission_updates=_updates(
                value.get("permission_updates", value.get("permissionUpdates"))
            ),
            session_permission_updates=_updates(
                value.get("session_permission_updates", value.get("sessionPermissionUpdates"))
            ),
        )
    return PermissionDecision(outcome=normalize(value), request_id=request_id)


def permission_updates_of(value: Any, *, session: bool = False) -> tuple[dict[str, Any], ...]:
    """Read rule updates from a decision-shaped value (service adapters use it)."""
    return decision_from_answer(value).session_permission_updates if session else (
        decision_from_answer(value).permission_updates
    )


@runtime_checkable
class PermissionBrokerPort(Protocol):
    """The generic port every tool gate can depend on."""

    async def request(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        call_id: str | None = None,
        reason: str | None = None,
        timeout: float | None = None,
        on_pending: Any = None,
        operation: str | None = None,
        risk: Any = None,
        path_prefix: str | None = None,
    ) -> PermissionDecision: ...

    async def decide(self, request_id: str, decision: Any, **kwargs: Any) -> PermissionDecision: ...

    def pending(self, session_id: str | None = None) -> tuple[Any, ...]: ...

    async def cancel(self, request_id: str, reason: str | None = None) -> bool: ...

    async def cancel_session(self, session_id: str, reason: str | None = None) -> int: ...


class ApprovalServiceBroker:
    """Adapt :class:`ApprovalService` to :class:`PermissionBrokerPort`."""

    def __init__(self, service: Any) -> None:
        if service is None:
            raise TypeError("an ApprovalService instance is required")
        self.service = service

    async def request(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        call_id: str | None = None,
        reason: str | None = None,
        timeout: float | None = None,
        on_pending: Any = None,
        operation: str | None = None,
        risk: Any = None,
        path_prefix: str | None = None,
    ) -> PermissionDecision:
        request_id = ""
        request_ref: dict[str, Any] = {}

        def _pending(request: Any) -> None:
            request_ref["request"] = request
            if callable(on_pending):
                on_pending(request)

        outcome = await self.service.request(
            tool_name=tool_name, session_id=session_id, call_id=call_id,
            reason=reason, timeout=timeout, on_pending=_pending,
            operation=operation, risk=risk, path_prefix=path_prefix,
            arguments=dict(arguments),
        )
        request = request_ref.get("request")
        if request is not None:
            request_id = str(request.id)
        settlement = self.service.settlement_of(request_id) if request_id else None
        return PermissionDecision(
            outcome=str(outcome),
            reason=str(getattr(settlement, "reason", "") or (reason or "")),
            request_id=request_id,
            modified_input=copy.deepcopy(getattr(settlement, "modified_input", None)),
            input_adjustments=_adjustments(
                [dict(item) for item in getattr(settlement, "input_adjustments", ()) or ()]
            ),
            permission_updates=_updates(
                [dict(item) for item in getattr(settlement, "permission_updates", ()) or ()]
            ),
            session_permission_updates=_updates(
                [dict(item) for item in
                 getattr(settlement, "session_permission_updates", ()) or ()]
            ),
        )

    async def decide(self, request_id: str, decision: Any, **kwargs: Any) -> PermissionDecision:
        value = decision_from_answer(decision, request_id=str(request_id))
        from atlas.approval_outcome import CANCELLED as _CANCELLED
        from atlas.approval_outcome import UNAVAILABLE as _UNAVAILABLE

        if value.outcome in {_CANCELLED, _UNAVAILABLE}:
            await self.service.cancel(request_id, source="cancel")
        else:
            await self.service.decide(
                request_id, "allow" if value.allowed else "deny",
                reason=value.reason or kwargs.get("reason"),
                modified_input=value.modified_input,
                input_adjustments=value.input_adjustments or None,
                permission_updates=value.permission_updates or None,
                session_permission_updates=value.session_permission_updates or None,
            )
        settlement = self.service.settlement_of(request_id)
        final = str(getattr(settlement, "outcome", value.outcome))
        return PermissionDecision(
            outcome=final,
            reason=str(getattr(settlement, "reason", "") or value.reason),
            request_id=str(request_id),
            modified_input=copy.deepcopy(getattr(settlement, "modified_input", None)),
            input_adjustments=_adjustments(
                [dict(item) for item in getattr(settlement, "input_adjustments", ()) or ()]
            ),
            permission_updates=_updates(
                [dict(item) for item in getattr(settlement, "permission_updates", ()) or ()]
            ),
            session_permission_updates=_updates(
                [dict(item) for item in
                 getattr(settlement, "session_permission_updates", ()) or ()]
            ),
        )

    def pending(self, session_id: str | None = None) -> tuple[Any, ...]:
        return tuple(self.service.pending_requests(session_id))

    async def cancel(self, request_id: str, reason: str | None = None) -> bool:
        from atlas.approval_outcome import CANCELLED as _CANCELLED

        outcome = await self.service.cancel(request_id)
        return str(outcome) == _CANCELLED

    async def cancel_session(self, session_id: str, reason: str | None = None) -> int:
        return len(await self.service.cancel_session(session_id))