"""Desktop-driven mobile pairing wizard (LAN only, no cloud relay).

The existing remote page is a bearer-token document: whoever holds a session
token can open ``/remote``. The wizard keeps that transport as the fallback but
adds the missing pairing lifecycle:

1. the desktop mints a short-lived *enrollment* session with a device label and
   a visible expiry; its token is the one-time credential embedded in the QR;
2. the phone opens ``/remote#token=...`` and calls
   ``POST /api/remote/pairing/claim`` with that enrollment bearer;
3. the claim revokes the enrollment session, mints the normal long-lived
   mobile session and returns its bearer once, so the one-time token cannot be
   replayed;
4. the desktop polls the ticket status and sees ``waiting`` → ``claimed``.

Plaintext enrollment tokens are never stored: the store keeps only a SHA-256
hash. Everything rides the same LAN HTTP/WS surface already used by the bearer
page; no relay or cloud service is invented.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from atlas import remote_access

MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 600
DEFAULT_TTL_SECONDS = 120
DEFAULT_SESSION_TTL_SECONDS = 8 * 60 * 60
MAX_TICKETS = 64
TICKET_RETENTION_SECONDS = 24 * 60 * 60


class PairingWizardError(ValueError):
    """One pairing ticket is missing, expired or already used."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(slots=True)
class PairingTicket:
    pairing_id: str
    device_label: str
    enrollment_session_id: str
    token_hash: str
    created_at: float
    expires_at: float
    session_ttl_seconds: int
    client_mode: str
    status: str = "waiting"
    claimed_at: float | None = None
    claimed_session_id: str | None = None
    claimed_device_id: str | None = None
    client_address: str | None = None
    attachment_id: str | None = None

    def effective_status(self, now: float) -> str:
        if self.status == "waiting" and now >= self.expires_at:
            return "expired"
        return self.status

    def public(self, now: float | None = None) -> dict[str, Any]:
        value = now if now is not None else time.time()
        return {
            "pairing_id": self.pairing_id,
            "device_label": self.device_label,
            "status": self.effective_status(value),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "session_ttl_seconds": self.session_ttl_seconds,
            "client_mode": self.client_mode,
            "claimed_at": self.claimed_at,
            "session_id": self.claimed_session_id,
            "claimed_device_id": self.claimed_device_id,
            "client_address": self.client_address,
            "attachment_id": self.attachment_id,
        }


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise PairingWizardError("设备名称不能为空", reason="invalid")
    if len(text) > 120:
        raise PairingWizardError("设备名称不能超过 120 个字符", reason="invalid")
    return text


def _ttl(value: Any) -> int:
    if value is None:
        return DEFAULT_TTL_SECONDS
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PairingWizardError("有效期必须是整数秒", reason="invalid") from exc
    if not MIN_TTL_SECONDS <= number <= MAX_TTL_SECONDS:
        raise PairingWizardError(
            f"配对有效期必须在 {MIN_TTL_SECONDS} 到 {MAX_TTL_SECONDS} 秒之间",
            reason="invalid",
        )
    return number


def _session_ttl(value: Any) -> int:
    if value is None:
        return DEFAULT_SESSION_TTL_SECONDS
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PairingWizardError("会话有效期必须是整数秒", reason="invalid") from exc
    if not 60 <= number <= 24 * 60 * 60:
        raise PairingWizardError("会话有效期必须在 1 分钟到 24 小时之间", reason="invalid")
    return number


class PairingWizardStore:
    """Process-local pairing tickets; a server restart invalidates pending QR."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._tickets: dict[str, PairingTicket] = {}

    # -- creation --------------------------------------------------------
    def create(
        self,
        device_label: str,
        *,
        ttl_seconds: Any = DEFAULT_TTL_SECONDS,
        session_ttl_seconds: Any = DEFAULT_SESSION_TTL_SECONDS,
        client_mode: str = "mobile-replayable",
        attachment_id: str | None = None,
    ) -> dict[str, Any]:
        label = _label(device_label)
        ttl = _ttl(ttl_seconds)
        session_ttl = _session_ttl(session_ttl_seconds)
        try:
            session = remote_access.create_remote_session(
                ttl,
                label=f"配对 · {label}",
                client_mode=client_mode,
                # The enrollment bearer may only call the pairing claim route
                # (a plain authenticated request, not a policy action); it must
                # never be an owner-power token while it sits in a QR code.
                grants=[],
            )
        except ValueError as exc:
            raise PairingWizardError(str(exc), reason="invalid") from exc
        now = self.clock()
        ticket = PairingTicket(
            pairing_id=f"pair_{secrets.token_hex(10)}",
            device_label=label,
            enrollment_session_id=session["session_id"],
            token_hash=_hash_token(session["token"]),
            created_at=now,
            expires_at=now + ttl,
            session_ttl_seconds=session_ttl,
            client_mode=session["client_mode"],
            attachment_id=str(attachment_id) if attachment_id else None,
        )
        with self._lock:
            self._prune_locked(now)
            self._tickets[ticket.pairing_id] = ticket
        return {
            **ticket.public(now),
            "token": session["token"],
            "session_id": session["session_id"],
        }

    # -- status ----------------------------------------------------------
    def get(self, pairing_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            ticket = self._tickets.get(str(pairing_id))
            if ticket is None:
                raise PairingWizardError("配对票据不存在", reason="unknown")
            return ticket.public(now)

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        now = self.clock()
        size = max(1, min(int(limit or 20), 50))
        with self._lock:
            self._prune_locked(now)
            tickets = sorted(
                self._tickets.values(),
                key=lambda item: (item.created_at, item.pairing_id),
                reverse=True,
            )[:size]
            return [ticket.public(now) for ticket in tickets]

    def find_by_session(self, session_id: str | None) -> PairingTicket | None:
        if not session_id:
            return None
        with self._lock:
            for ticket in self._tickets.values():
                if ticket.enrollment_session_id == session_id:
                    return ticket
        return None

    # -- claim / cancel --------------------------------------------------
    def claim(
        self,
        session_id: str,
        *,
        device_label: str | None = None,
        device_id: str | None = None,
        client_address: str | None = None,
    ) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            ticket = next(
                (
                    item for item in self._tickets.values()
                    if item.enrollment_session_id == str(session_id)
                ),
                None,
            )
            if ticket is None:
                raise PairingWizardError("该凭据不是配对票据", reason="unknown")
            current = ticket.effective_status(now)
            if current == "expired":
                raise PairingWizardError("配对二维码已过期，请在桌面重新生成", reason="expired")
            if current == "revoked":
                raise PairingWizardError("配对票据已被取消", reason="revoked")
            if current == "claimed":
                raise PairingWizardError("配对凭据已被使用", reason="claimed")
            label = _label(device_label) if device_label else ticket.device_label
            try:
                session = remote_access.create_remote_session(
                    ticket.session_ttl_seconds,
                    label=label,
                    client_mode=ticket.client_mode,
                )
            except ValueError as exc:
                raise PairingWizardError(str(exc), reason="invalid") from exc
            # Burn the enrollment token before handing out the long-lived one.
            remote_access.revoke_remote_session(ticket.enrollment_session_id)
            ticket.status = "claimed"
            ticket.claimed_at = now
            ticket.claimed_session_id = session["session_id"]
            ticket.claimed_device_id = str(device_id or "")[:64] or None
            ticket.client_address = str(client_address or "")[:200] or None
            return {
                "pairing_id": ticket.pairing_id,
                "session_id": session["session_id"],
                "token": session["token"],
                "expires_at": session["expires_at"],
                "device_label": label,
                "client_mode": session["client_mode"],
                "created_at": session["created_at"],
                "generation": session["generation"],
            }

    def cancel(self, pairing_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            ticket = self._tickets.get(str(pairing_id))
            if ticket is None:
                raise PairingWizardError("配对票据不存在", reason="unknown")
            if ticket.status == "waiting":
                ticket.status = "revoked"
                remote_access.revoke_remote_session(ticket.enrollment_session_id)
            return ticket.public(now)

    # -- housekeeping ----------------------------------------------------
    def _prune_locked(self, now: float) -> None:
        stale = [
            key for key, ticket in self._tickets.items()
            if ticket.created_at + TICKET_RETENTION_SECONDS < now
        ]
        for key in stale:
            self._tickets.pop(key, None)
        if len(self._tickets) > MAX_TICKETS:
            ordered = sorted(
                self._tickets.values(), key=lambda item: item.created_at,
            )
            for ticket in ordered[: len(self._tickets) - MAX_TICKETS]:
                self._tickets.pop(ticket.pairing_id, None)

    def reset(self) -> None:
        with self._lock:
            self._tickets.clear()


_store = PairingWizardStore()


def create(
    device_label: str,
    *,
    ttl_seconds: Any = DEFAULT_TTL_SECONDS,
    session_ttl_seconds: Any = DEFAULT_SESSION_TTL_SECONDS,
    client_mode: str = "mobile-replayable",
    attachment_id: str | None = None,
) -> dict[str, Any]:
    return _store.create(
        device_label,
        ttl_seconds=ttl_seconds,
        session_ttl_seconds=session_ttl_seconds,
        client_mode=client_mode,
        attachment_id=attachment_id,
    )


def get(pairing_id: str) -> dict[str, Any]:
    return _store.get(pairing_id)


def list_tickets(limit: int = 20) -> list[dict[str, Any]]:
    return _store.list(limit)


def find_by_session(session_id: str | None) -> PairingTicket | None:
    return _store.find_by_session(session_id)


def claim(
    session_id: str,
    *,
    device_label: str | None = None,
    device_id: str | None = None,
    client_address: str | None = None,
) -> dict[str, Any]:
    return _store.claim(
        session_id,
        device_label=device_label,
        device_id=device_id,
        client_address=client_address,
    )


def cancel(pairing_id: str) -> dict[str, Any]:
    return _store.cancel(pairing_id)


def reset_for_tests() -> PairingWizardStore:
    global _store
    _store = PairingWizardStore()
    return _store


def store() -> PairingWizardStore:
    return _store


__all__ = [
    "DEFAULT_SESSION_TTL_SECONDS",
    "DEFAULT_TTL_SECONDS",
    "MAX_TICKETS",
    "MAX_TTL_SECONDS",
    "MIN_TTL_SECONDS",
    "PairingTicket",
    "PairingWizardError",
    "PairingWizardStore",
    "TICKET_RETENTION_SECONDS",
    "cancel",
    "claim",
    "create",
    "find_by_session",
    "get",
    "list_tickets",
    "reset_for_tests",
    "store",
]
