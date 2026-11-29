"""Prompt admission decision and turn reservation (SUP-G08).

ZCode's ``admitPrompt`` makes one decision before any content is queued: is the
conversation busy, should this input steer the active turn or wait for the next
one, can a turn reservation be issued, and if not, what is the typed rejection
reason? Atlas had the queue primitive (``DurableInbox``) and single-flight run
start, but no unified decision object and no reservation owner.

This module supplies both:

* :class:`PromptAdmission` returns an :class:`AdmissionDecision` with one of
  ``accept`` / ``queue`` / ``steer`` / ``reject`` and a stable ``reason``.
* :class:`TurnReservationLedger` enforces at most one active turn owner per
  session, with a monotonic reservation revision. Release and finish are
  idempotent and a stale owner cannot release someone else's reservation.

The admission decision is pure apart from the inbox append: it never starts a
run, so a caller can persist the same decision before execution.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

__all__ = [
    "AdmissionDecision",
    "PromptAdmission",
    "ReservationConflict",
    "TurnReservation",
    "TurnReservationLedger",
    "admit_prompt",
    "get_reservation_ledger",
]

AdmissionAction = Literal["accept", "queue", "steer", "reject"]
RejectionReason = Literal[
    "invalid_mode", "empty_content", "queue_paused", "reservation_conflict",
    "busy", "edit_locked",
]


class ReservationConflict(RuntimeError):
    """A session already has a live turn reservation owned by another caller."""

    def __init__(self, session_id: str, owner: str, active_owner: str) -> None:
        self.session_id = session_id
        self.owner = owner
        self.active_owner = active_owner
        super().__init__(
            f"session {session_id!r} already has an active turn reservation "
            f"owned by {active_owner!r}"
        )


@dataclass(frozen=True, slots=True)
class TurnReservation:
    session_id: str
    owner: str
    request_id: str
    revision: int
    state: str = "active"
    acquired_at: float = 0.0
    released_at: float = 0.0
    outcome: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "owner": self.owner,
            "requestId": self.request_id,
            "revision": self.revision,
            "state": self.state,
            "acquiredAt": self.acquired_at,
            "releasedAt": self.released_at,
            "outcome": self.outcome,
        }


@dataclass
class _SessionReservation:
    active: TurnReservation | None = None
    revision: int = 0
    history: list[TurnReservation] = field(default_factory=list)


class TurnReservationLedger:
    """One live model-turn owner per session, with monotonic revisions."""

    def __init__(self, history_limit: int = 32) -> None:
        if history_limit < 0:
            raise ValueError("history_limit must not be negative")
        self._history_limit = history_limit
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionReservation] = {}

    def reserve(
        self, session_id: str, *, owner: str, request_id: str,
        expected_revision: int | None = None,
    ) -> TurnReservation:
        key = str(session_id or "").strip()
        owner_key = str(owner or "").strip()
        if not key or not owner_key:
            raise ValueError("session_id and owner must not be empty")
        with self._lock:
            state = self._sessions.setdefault(key, _SessionReservation())
            if expected_revision is not None and state.revision != expected_revision:
                raise ReservationConflict(key, owner_key, "stale-revision")
            active = state.active
            if active is not None:
                if active.owner == owner_key:
                    return active
                raise ReservationConflict(key, owner_key, active.owner)
            state.revision += 1
            reservation = TurnReservation(
                session_id=key,
                owner=owner_key,
                request_id=str(request_id or ""),
                revision=state.revision,
                state="active",
                acquired_at=time.time(),
            )
            state.active = reservation
            return reservation

    def release(
        self, session_id: str, *, owner: str, outcome: str = "released",
    ) -> TurnReservation | None:
        key = str(session_id or "").strip()
        owner_key = str(owner or "").strip()
        with self._lock:
            state = self._sessions.get(key)
            if state is None or state.active is None:
                return None
            if state.active.owner != owner_key:
                raise ReservationConflict(key, owner_key, state.active.owner)
            finished = TurnReservation(
                session_id=state.active.session_id,
                owner=state.active.owner,
                request_id=state.active.request_id,
                revision=state.active.revision,
                state="finished",
                acquired_at=state.active.acquired_at,
                released_at=time.time(),
                outcome=str(outcome or "released"),
            )
            state.active = None
            state.history.append(finished)
            if self._history_limit == 0:
                state.history.clear()
            elif len(state.history) > self._history_limit:
                del state.history[: len(state.history) - self._history_limit]
            return finished

    def active(self, session_id: str) -> TurnReservation | None:
        with self._lock:
            state = self._sessions.get(str(session_id or "").strip())
            return state.active if state else None

    def revision(self, session_id: str) -> int:
        with self._lock:
            state = self._sessions.get(str(session_id or "").strip())
            return state.revision if state else 0

    def history(self, session_id: str) -> tuple[TurnReservation, ...]:
        with self._lock:
            state = self._sessions.get(str(session_id or "").strip())
            return tuple(state.history) if state else ()


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """The one prompt-admission answer a caller persists and acts on."""

    session_id: str
    action: AdmissionAction
    reason: str
    mode: str
    item: Any = None
    created: bool = False
    reservation: TurnReservation | None = None
    queue_state: dict[str, Any] | None = None

    @property
    def accepted(self) -> bool:
        return self.action in {"accept", "steer"}

    @property
    def queued(self) -> bool:
        return self.action in {"accept", "queue"}

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sessionId": self.session_id,
            "action": self.action,
            "reason": self.reason,
            "mode": self.mode,
            "created": self.created,
            "accepted": self.accepted,
            "reservation": self.reservation.as_dict() if self.reservation else None,
            "queueState": self.queue_state,
        }
        if self.item is not None:
            payload["eventId"] = str(getattr(self.item, "event_id", ""))
            payload["lane"] = str(getattr(self.item, "lane", ""))
        return payload


class PromptAdmission:
    """Decide accept/queue/steer/reject before the inbox append."""

    def __init__(self, reservations: TurnReservationLedger | None = None) -> None:
        self.reservations = reservations or TurnReservationLedger()

    async def admit(
        self,
        inbox: Any,
        *,
        session_id: str,
        mode: str,
        content: str,
        request_id: str | None = None,
        busy: bool = False,
        owner: str | None = None,
        reserve_when_idle: bool = True,
    ) -> AdmissionDecision:
        key = str(session_id or "").strip()
        if not key:
            raise ValueError("session_id must not be empty")
        normalized = str(mode or "queue").strip().lower()
        text = str(content or "").strip()
        if normalized not in {"guide", "queue"}:
            return AdmissionDecision(
                session_id=key, action="reject", reason="invalid_mode",
                mode=normalized, queue_state=None,
            )
        if not text:
            return AdmissionDecision(
                session_id=key, action="reject", reason="empty_content",
                mode=normalized,
            )
        queue_state = await inbox.queue_state()
        state_payload = queue_state.as_dict()
        reservation: TurnReservation | None = None
        if busy:
            # A guide steers the active run and never needs a turn reservation.
            action: AdmissionAction = "steer" if normalized == "guide" else "queue"
            reason = (
                "busy_steer" if normalized == "guide"
                else "queue_paused" if not queue_state.auto_drain
                else "busy_queue"
            )
        else:
            action = "accept"
            reason = "ready" if queue_state.auto_drain else "queue_paused"
            if reserve_when_idle:
                reservation_owner = str(owner or request_id or uuid.uuid4().hex)
                try:
                    reservation = self.reservations.reserve(
                        key, owner=reservation_owner,
                        request_id=str(request_id or ""),
                    )
                except ReservationConflict as exc:
                    return AdmissionDecision(
                        session_id=key, action="reject",
                        reason="reservation_conflict", mode=normalized,
                        queue_state=state_payload,
                        reservation=self.reservations.active(key),
                    )
        item, created = await inbox.admit(text, mode=normalized, request_id=request_id)
        return AdmissionDecision(
            session_id=key,
            action=action,
            reason=reason,
            mode=normalized,
            item=item,
            created=created,
            reservation=reservation,
            queue_state=state_payload,
        )


_GLOBAL_LEDGER: TurnReservationLedger | None = None
_GLOBAL_LOCK = threading.Lock()


def get_reservation_ledger() -> TurnReservationLedger:
    global _GLOBAL_LEDGER
    with _GLOBAL_LOCK:
        if _GLOBAL_LEDGER is None:
            _GLOBAL_LEDGER = TurnReservationLedger()
        return _GLOBAL_LEDGER


async def admit_prompt(
    inbox: Any,
    *,
    session_id: str,
    mode: str,
    content: str,
    request_id: str | None = None,
    busy: bool = False,
    owner: str | None = None,
) -> AdmissionDecision:
    """Convenience entry point over the process-wide reservation ledger."""
    return await PromptAdmission(get_reservation_ledger()).admit(
        inbox, session_id=session_id, mode=mode, content=content,
        request_id=request_id, busy=busy, owner=owner,
    )