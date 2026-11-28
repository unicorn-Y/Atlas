"""Helper broker authentication: HMAC one-time tokens + peer/launcher proof.

There is no officially signed Atlas CUA helper binary yet.  This module defines
the authentication gate a future helper *must* pass before Atlas routes any
Computer Use action to it:

* Atlas mints a short-lived, HMAC-SHA256 signed, single-use token bound to the
  helper id, launcher pid/identity, scope and optional session;
* the helper (or a local broker client) presents the token together with peer
  evidence collected by the transport (peer pid/uid, the launcher process it
  descends from, and whether that launcher was signature-verified);
* verification is constant-time, checks expiry, rejects replayed nonces and
  refuses any missing/mismatched peer or launcher field.

Every failure is closed with a stable ``CUA_BROKER_*`` code.  The service
integration (:meth:`atlas.cua.service.CuaService.authorize_helper_route`)
verifies the token *and* the existing permission grant / generation before it
returns a permit, so a revoked session cannot keep using a token minted before
the revoke.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .errors import (
    CUA_BROKER_EXPIRED,
    CUA_BROKER_REPLAY,
    CUA_BROKER_UNAUTHORIZED,
    CUA_BROKER_UNAVAILABLE,
    CuaError,
)

TOKEN_PREFIX = "v1"
DEFAULT_TOKEN_TTL_SECONDS = 60.0
MAX_TOKEN_LIFETIME_SECONDS = 300.0
MAX_TOKEN_BYTES = 8 * 1024
MIN_SECRET_BYTES = 32
MAX_TRACKED_NONCES = 20_000


class BrokerAuthError(CuaError):
    """A broker token or peer identity failed a fail-closed check."""


@dataclass(frozen=True)
class BrokerToken:
    """Decoded metadata for one minted token (never includes the secret)."""

    token: str
    nonce: str
    issued_at: float
    expires_at: float
    helper_id: str
    launcher_pid: int
    launcher_identity: str
    session_id: str | None = None
    scope: str = "helper"
    generation: int | None = None

    def as_dict(self, *, include_token: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "nonce": self.nonce,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "helper_id": self.helper_id,
            "launcher_pid": self.launcher_pid,
            "launcher_identity": self.launcher_identity,
            "session_id": self.session_id,
            "scope": self.scope,
            "generation": self.generation,
        }
        if include_token:
            payload["token"] = self.token
        return payload


@dataclass(frozen=True)
class BrokerPeer:
    """Peer/launcher evidence supplied by the local transport.

    ``launcher_verified`` must only be set by the helper lifecycle after the
    installed executable passed signature + hash verification.  A caller that
    self-reports this flag without that check re-opens the confused-deputy
    hole the token exists to close; the lifecycle never trusts outside input
    for it.
    """

    pid: int
    launcher_pid: int
    launcher_identity: str
    launcher_verified: bool
    in_launcher_tree: bool
    uid: int | str | None = None
    helper_id: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> BrokerPeer:
        try:
            pid = int(value.get("pid") or 0)
            launcher_pid = int(value.get("launcher_pid") or 0)
        except (TypeError, ValueError) as exc:
            raise BrokerAuthError(
                CUA_BROKER_UNAUTHORIZED, "Broker peer pid fields are not integers."
            ) from exc
        return cls(
            pid=pid,
            launcher_pid=launcher_pid,
            launcher_identity=str(value.get("launcher_identity") or ""),
            launcher_verified=bool(value.get("launcher_verified", False)),
            in_launcher_tree=bool(value.get("in_launcher_tree", False)),
            uid=value.get("uid"),
            helper_id=(
                str(value.get("helper_id")) if value.get("helper_id") is not None else None
            ),
        )


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


class HelperBroker:
    """Mint and verify one-time helper broker tokens.

    The secret is process-local by default (``os.urandom``); pass a shared
    secret only when the helper and Atlas agree out of band.  The class is
    thread-safe.
    """

    def __init__(
        self,
        secret: bytes | str | None = None,
        *,
        clock: Callable[[], float] = time.time,
        token_ttl_seconds: float = DEFAULT_TOKEN_TTL_SECONDS,
        peer_uid: int | str | None = None,
        max_tracked_nonces: int = MAX_TRACKED_NONCES,
    ) -> None:
        if secret is None:
            secret_bytes = os.urandom(32)
        elif isinstance(secret, str):
            secret_bytes = secret.encode("utf-8")
        else:
            secret_bytes = bytes(secret)
        if len(secret_bytes) < MIN_SECRET_BYTES:
            raise CuaError(
                CUA_BROKER_UNAVAILABLE,
                f"Broker secret must be at least {MIN_SECRET_BYTES} bytes.",
            )
        self._secret = secret_bytes
        self._clock = clock
        self._ttl = max(1.0, min(MAX_TOKEN_LIFETIME_SECONDS, float(token_ttl_seconds)))
        self._peer_uid = peer_uid
        self._max_nonces = max(16, int(max_tracked_nonces))
        self._used_nonces: dict[str, float] = {}
        self._issued_nonces: dict[str, tuple[float, str | None]] = {}
        self._revoked_nonces: dict[str, float] = {}
        self._lock = threading.RLock()
        self._minted = 0
        self._verified = 0
        self._rejected = 0
        self._last_used_at: float | None = None

    # ------------------------------------------------------------------
    # Mint
    # ------------------------------------------------------------------
    def mint(
        self,
        *,
        helper_id: str,
        launcher_pid: int,
        launcher_identity: str,
        session_id: str | None = None,
        scope: str = "helper",
        generation: int | None = None,
        ttl_seconds: float | None = None,
    ) -> BrokerToken:
        helper = str(helper_id or "").strip()
        identity = str(launcher_identity or "").strip()
        if not helper:
            raise BrokerAuthError(
                CUA_BROKER_UNAUTHORIZED, "A broker token requires a helper id."
            )
        if not identity:
            raise BrokerAuthError(
                CUA_BROKER_UNAUTHORIZED, "A broker token requires a launcher identity."
            )
        try:
            launcher = int(launcher_pid)
        except (TypeError, ValueError) as exc:
            raise BrokerAuthError(
                CUA_BROKER_UNAUTHORIZED, "A broker token requires a launcher pid."
            ) from exc
        if launcher <= 0:
            raise BrokerAuthError(
                CUA_BROKER_UNAUTHORIZED, "A broker token requires a positive launcher pid."
            )
        lifetime = self._ttl if ttl_seconds is None else float(ttl_seconds)
        lifetime = max(1.0, min(MAX_TOKEN_LIFETIME_SECONDS, lifetime))
        now = float(self._clock())
        nonce = os.urandom(16).hex()
        payload = {
            "v": 1,
            "n": nonce,
            "iat": now,
            "exp": now + lifetime,
            "hid": helper,
            "lpid": launcher,
            "lid": identity,
            "sid": session_id,
            "scope": str(scope or "helper"),
            "gen": generation,
        }
        payload_bytes = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        payload_part = _b64encode(payload_bytes)
        signature = hmac.new(
            self._secret, f"{TOKEN_PREFIX}.{payload_part}".encode("ascii"), hashlib.sha256
        ).digest()
        token = f"{TOKEN_PREFIX}.{payload_part}.{_b64encode(signature)}"
        with self._lock:
            self._minted += 1
            self._issued_nonces[nonce] = (
                now + lifetime,
                str(session_id) if session_id is not None else None,
            )
            self._trim_issued_locked()
        return BrokerToken(
            token=token,
            nonce=nonce,
            issued_at=now,
            expires_at=now + lifetime,
            helper_id=helper,
            launcher_pid=launcher,
            launcher_identity=identity,
            session_id=session_id,
            scope=str(scope or "helper"),
            generation=generation,
        )

    # ------------------------------------------------------------------
    # Verify
    # ------------------------------------------------------------------
    def verify(
        self,
        token: str,
        *,
        helper_id: str,
        peer: BrokerPeer | Mapping[str, Any] | None,
        session_id: str | None = None,
        scope: str | None = None,
        generation: int | None = None,
        consume: bool = True,
    ) -> BrokerToken:
        """Verify one token and its peer/launcher evidence.

        The nonce is consumed only after every check passes, so a failed peer
        check cannot burn a legitimate token.  ``consume=False`` is for a
        read-only status probe that must not grant anything.
        """
        with self._lock:
            self._purge_expired_locked()
        raw = str(token or "")
        if len(raw) > MAX_TOKEN_BYTES or raw.count(".") != 2:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Malformed broker token.")
        prefix, payload_part, signature_part = raw.split(".")
        if prefix != TOKEN_PREFIX:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Unsupported broker token version.")
        try:
            payload_bytes = _b64decode(payload_part)
            supplied_signature = _b64decode(signature_part)
        except (binascii.Error, ValueError) as exc:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED, f"Broker token encoding is invalid: {exc}"
            ) from exc
        expected = hmac.new(
            self._secret,
            f"{prefix}.{payload_part}".encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected, supplied_signature):
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Broker token signature is invalid.")
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED, f"Broker token payload is invalid: {exc}"
            ) from exc
        if not isinstance(payload, Mapping) or payload.get("v") != 1:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Broker token payload version is invalid.")

        expected_helper = str(helper_id or "").strip()
        payload_helper = str(payload.get("hid") or "")
        if not expected_helper or payload_helper != expected_helper:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker token was minted for a different helper.",
            )
        if session_id is not None and payload.get("sid") != session_id:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker token is not bound to this session.",
            )
        if scope is not None and str(payload.get("scope") or "") != str(scope):
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker token is not bound to this scope.",
            )
        if generation is not None and payload.get("gen") != generation:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker token is not bound to the current permission generation.",
            )

        now = float(self._clock())
        try:
            issued_at = float(payload.get("iat"))
            expires_at = float(payload.get("exp"))
            launcher_pid = int(payload.get("lpid") or 0)
        except (TypeError, ValueError) as exc:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED, "Broker token timestamps are invalid."
            ) from exc
        if expires_at <= now:
            raise self._reject(CUA_BROKER_EXPIRED, "Broker token has expired.")
        if issued_at > now + 60.0 or expires_at <= issued_at:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Broker token lifetime is invalid.")
        if expires_at - issued_at > MAX_TOKEN_LIFETIME_SECONDS:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED, "Broker token lifetime exceeds the maximum."
            )
        nonce = str(payload.get("n") or "")
        if not nonce:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Broker token has no nonce.")
        session_value = payload.get("sid")
        with self._lock:
            if nonce in self._revoked_nonces:
                raise self._reject(
                    CUA_BROKER_UNAUTHORIZED,
                    "This broker token was revoked; request a fresh one.",
                )
        self._verify_peer(
            peer,
            launcher_pid=launcher_pid,
            launcher_identity=str(payload.get("lid") or ""),
            helper_id=expected_helper,
        )
        if consume:
            with self._lock:
                if nonce in self._used_nonces:
                    raise self._reject(
                        CUA_BROKER_REPLAY, "Broker token was already used."
                    )
                self._used_nonces[nonce] = expires_at
                self._trim_nonces_locked()
                self._verified += 1
                self._last_used_at = now
        return BrokerToken(
            token=raw,
            nonce=nonce,
            issued_at=issued_at,
            expires_at=expires_at,
            helper_id=payload_helper,
            launcher_pid=launcher_pid,
            launcher_identity=str(payload.get("lid") or ""),
            session_id=str(session_value) if session_value is not None else None,
            scope=str(payload.get("scope") or "helper"),
            generation=(
                int(payload["gen"]) if payload.get("gen") is not None else None
            ),
        )

    def _verify_peer(
        self,
        peer: BrokerPeer | Mapping[str, Any] | None,
        *,
        launcher_pid: int,
        launcher_identity: str,
        helper_id: str,
    ) -> None:
        if peer is None:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker peer identity is missing; refusing the route.",
            )
        try:
            evidence = peer if isinstance(peer, BrokerPeer) else BrokerPeer.from_mapping(peer)
        except BrokerAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - malformed transport evidence
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED, f"Broker peer identity is invalid: {exc}"
            ) from exc
        if evidence.pid <= 0:
            raise self._reject(CUA_BROKER_UNAUTHORIZED, "Broker peer pid is missing.")
        if evidence.launcher_pid != launcher_pid:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker peer reports a different launcher pid than the token.",
            )
        if not evidence.launcher_identity or evidence.launcher_identity != launcher_identity:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "Broker peer launcher identity does not match the token.",
            )
        if not evidence.launcher_verified:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "The launcher has not been verified against the signed helper manifest.",
            )
        if not evidence.in_launcher_tree:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "The broker peer is not inside the verified launcher process tree.",
            )
        if self._peer_uid is not None and evidence.uid is not None:
            if str(evidence.uid) != str(self._peer_uid):
                raise self._reject(
                    CUA_BROKER_UNAUTHORIZED,
                    "The broker peer runs as a different user.",
                )
        if evidence.helper_id is not None and evidence.helper_id != helper_id:
            raise self._reject(
                CUA_BROKER_UNAUTHORIZED,
                "The broker peer identifies a different helper.",
            )

    def _reject(self, code: str, message: str) -> BrokerAuthError:
        with self._lock:
            self._rejected += 1
        return BrokerAuthError(code, message)

    # ------------------------------------------------------------------
    # Lifecycle / inspection
    # ------------------------------------------------------------------
    def revoke_session(self, session_id: str) -> int:
        """Reject every outstanding token bound to ``session_id``."""
        key = str(session_id or "")
        if not key:
            return 0
        with self._lock:
            now = float(self._clock())
            removed = [
                nonce
                for nonce, (_expires_at, bound_session) in self._issued_nonces.items()
                if bound_session == key
            ]
            for nonce in removed:
                expires_at, _session = self._issued_nonces.pop(nonce)
                self._revoked_nonces[nonce] = max(expires_at, now)
        return len(removed)

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._purge_expired_locked()
            return {
                "enabled": True,
                "ttl_seconds": self._ttl,
                "tokens_minted": self._minted,
                "tokens_verified": self._verified,
                "tokens_rejected": self._rejected,
                "tracked_nonces": len(self._used_nonces),
                "issued_nonces": len(self._issued_nonces),
                "revoked_nonces": len(self._revoked_nonces),
                "last_used_at": self._last_used_at,
                "secret_source": "process",
                "peer_uid_bound": self._peer_uid is not None,
            }

    def _purge_expired_locked(self) -> None:
        now = float(self._clock())
        expired = [nonce for nonce, expires_at in self._used_nonces.items() if expires_at <= now]
        for nonce in expired:
            self._used_nonces.pop(nonce, None)
        expired_issued = [
            nonce
            for nonce, (expires_at, _session) in self._issued_nonces.items()
            if expires_at <= now
        ]
        for nonce in expired_issued:
            self._issued_nonces.pop(nonce, None)
        expired_revoked = [
            nonce for nonce, expires_at in self._revoked_nonces.items() if expires_at <= now
        ]
        for nonce in expired_revoked:
            self._revoked_nonces.pop(nonce, None)

    def _trim_nonces_locked(self) -> None:
        if len(self._used_nonces) <= self._max_nonces:
            return
        overflow = len(self._used_nonces) - self._max_nonces
        oldest = sorted(self._used_nonces, key=self._used_nonces.get)[:overflow]
        for nonce in oldest:
            self._used_nonces.pop(nonce, None)

    def _trim_issued_locked(self) -> None:
        if len(self._issued_nonces) <= self._max_nonces:
            return
        overflow = len(self._issued_nonces) - self._max_nonces
        oldest = sorted(self._issued_nonces, key=lambda item: self._issued_nonces[item][0])
        for nonce in oldest[:overflow]:
            self._issued_nonces.pop(nonce, None)


def broker_capabilities(broker: HelperBroker | None = None) -> dict[str, Any]:
    return {
        "supported": True,
        "available": broker is not None,
        "scheme": "hmac-sha256-one-time",
        "token_prefix": TOKEN_PREFIX,
        "max_lifetime_seconds": MAX_TOKEN_LIFETIME_SECONDS,
        "default_lifetime_seconds": DEFAULT_TOKEN_TTL_SECONDS,
        "checks": [
            "hmac",
            "expiry",
            "replay",
            "helper_id",
            "session",
            "scope",
            "generation",
            "peer_pid",
            "launcher_pid",
            "launcher_identity",
            "launcher_verified",
            "launcher_process_tree",
            "peer_uid",
        ],
        "fail_closed": True,
        "official_helper": False,
        "status": broker.status() if broker is not None else None,
    }


__all__ = [
    "BrokerAuthError",
    "BrokerPeer",
    "BrokerToken",
    "DEFAULT_TOKEN_TTL_SECONDS",
    "HelperBroker",
    "MAX_TOKEN_LIFETIME_SECONDS",
    "TOKEN_PREFIX",
    "broker_capabilities",
]
