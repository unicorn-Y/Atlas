"""Provider-agnostic connector account lifecycle.

A connector is a third-party service (GitHub, Linear, Notion, a vendor CLI —
the service does not care).  This module owns the *account record* and the
credential pointer, never a provider protocol:

* :meth:`ConnectorService.bind` stores a record under the credential store's
  ``connectors/<id>`` key and, when a raw secret was supplied, stores it in the
  store's reference space and keeps only the reference name in the record.
* :meth:`ConnectorService.status` reports whether the record exists and whether
  its credential currently resolves.  The only credential material that leaves
  this module is the store's masked form (``mask_credential``); the plaintext is
  never returned, logged or serialised.
* :meth:`ConnectorService.revoke` deletes the record and unsets a reference the
  service itself created.
* :meth:`ConnectorService.list` enumerates records that carry the connector
  marker, ignoring unrelated grant records that share the document.

Records are ``GrantRecord`` payloads, so the heavy lifting (owner-only file
permissions, cross-process locking, atomic writes, YAML round-tripping) stays
in :mod:`atlas.models.credential_store`.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import structlog

from atlas.connectors.archive import build_upstream_manifest
from atlas.models.credential_grammar import (
    credential_key,
    is_credential_ref_name,
    normalize_api_key,
)
from atlas.models.credential_store import (
    CredentialStoreError,
    GrantRecord,
    LocalCredentialStore,
)

log = structlog.get_logger()

CONNECTOR_SCOPE = "connectors"
ACCOUNT_MARKER = "atlas.connector.account"
ACCOUNT_RECORD_VERSION = 1

_CONNECTOR_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")


class ConnectorError(ValueError):
    """A connector lifecycle operation was rejected."""


def normalize_connector_id(value: object) -> str:
    """Validate a provider-agnostic connector id (lowercase, hyphenated)."""
    normalized = str(value or "").strip().casefold()
    if not _CONNECTOR_ID_RE.fullmatch(normalized):
        raise ConnectorError(
            "connector id must match [a-z][a-z0-9-]* (max 64 characters)"
        )
    return normalized


def _normalize_account_id(value: object) -> str:
    account = str(value or "").strip()
    if not account:
        raise ConnectorError("account id is required")
    if len(account) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in account):
        raise ConnectorError("account id must be printable and at most 256 characters")
    return account


def _json_copy(value: Any, *, label: str) -> Any:
    """Validate JSON-serialisability and detach from the caller's object."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"{label} must be JSON-serialisable") from exc


def _default_reference(connector_id: str, account_id: str) -> str:
    account = re.sub(r"[^A-Za-z0-9]+", "_", account_id).strip("_").upper() or "DEFAULT"
    connector = connector_id.upper().replace("-", "_")
    reference = f"ATLAS_CONNECTOR_{connector}_{account}"[:120]
    if not is_credential_ref_name(reference):
        raise ConnectorError("could not derive a credential reference name")
    return reference


@dataclass(frozen=True)
class ConnectorAccount:
    """Credential-free view of one connector account."""

    connector_id: str
    account_id: str = ""
    display_name: str = ""
    status: str = "unbound"
    bound_at: float | None = None
    checked_at: float | None = None
    credential_ref: str | None = None
    credential_configured: bool = False
    credential_masked: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "account_id": self.account_id,
            "display_name": self.display_name,
            "status": self.status,
            "bound": self.status != "unbound",
            "bound_at": self.bound_at,
            "checked_at": self.checked_at,
            "credential_ref": self.credential_ref,
            "credential_configured": self.credential_configured,
            "credential_masked": self.credential_masked,
            "metadata": dict(self.metadata),
        }


class ConnectorService:
    """Account records over one :class:`LocalCredentialStore`."""

    def __init__(
        self,
        store: LocalCredentialStore | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._clock = clock

    @property
    def store(self) -> LocalCredentialStore:
        if self._store is None:
            self._store = LocalCredentialStore()
        return self._store

    # --- lifecycle ---------------------------------------------------------

    def bind(
        self,
        connector_id: str,
        account_id: str,
        *,
        display_name: str = "",
        secret: str | None = None,
        credential_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ConnectorAccount:
        """Create or replace one connector account.

        ``secret`` (an API key/token) is written to the credential store's
        reference space; the record keeps ``credential_ref`` only.  A caller
        that already manages a reference may pass ``credential_ref`` and no
        secret, in which case the service never unsets it on revoke.
        """
        connector = normalize_connector_id(connector_id)
        account = _normalize_account_id(account_id)
        reference = credential_ref
        managed = False
        if secret is not None:
            verdict = normalize_api_key(secret)
            if not verdict.ok:
                raise ConnectorError(f"invalid connector credential: {verdict.reason}")
            reference = reference or _default_reference(connector, account)
            if not is_credential_ref_name(reference):
                raise ConnectorError("credential_ref is not a valid environment reference name")
            self.store.set_ref(reference, verdict.value)
            managed = True
        elif reference is not None:
            if not is_credential_ref_name(reference):
                raise ConnectorError("credential_ref is not a valid environment reference name")
            reference = str(reference)
        metadata_copy = _json_copy(dict(metadata or {}), label="connector metadata")
        payload: dict[str, Any] = {
            "marker": ACCOUNT_MARKER,
            "version": ACCOUNT_RECORD_VERSION,
            "account_id": account,
            "display_name": str(display_name or "").strip()[:500],
            "bound_at": self._clock(),
            "credential_ref": reference,
            "managed_credential": managed,
            "metadata": metadata_copy,
        }
        key = credential_key(CONNECTOR_SCOPE, connector)
        try:
            self.store.modify_record(
                key, lambda _current: GrantRecord(payload=payload),
            )
        except Exception as exc:  # noqa: BLE001 - store errors carry no secret by contract
            # The store already redacts diagnostics; still keep the local message
            # generic so a bad record cannot echo a credential through our logger.
            log.warning("connector.bind_failed", connector=connector, error=type(exc).__name__)
            raise ConnectorError("could not store the connector account record") from exc
        log.info(
            "connector.bound", connector=connector,
            account=account, credential_configured=reference is not None,
        )
        return self._view(connector, payload)

    def status(self, connector_id: str) -> ConnectorAccount:
        """Current account view, with the credential masked and re-resolved."""
        connector = normalize_connector_id(connector_id)
        payload = self._read_payload(connector)
        if payload is None:
            return ConnectorAccount(connector_id=connector, checked_at=self._clock())
        return self._view(connector, payload, checked_at=self._clock())

    def check(self, connector_id: str) -> ConnectorAccount:
        """Alias for :meth:`status`; the check is local and never talks upstream."""
        return self.status(connector_id)

    def revoke(self, connector_id: str, *, delete_credential: bool = True) -> bool:
        """Remove the account; a service-managed reference is unset first."""
        connector = normalize_connector_id(connector_id)
        payload = self._read_payload(connector)
        if payload is None:
            return False
        reference = payload.get("credential_ref")
        if delete_credential and payload.get("managed_credential") is True \
                and isinstance(reference, str) and is_credential_ref_name(reference):
            self.store.unset_ref(reference)
        self.store.delete_record(credential_key(CONNECTOR_SCOPE, connector))
        log.info("connector.revoked", connector=connector)
        return True

    def list(self) -> list[ConnectorAccount]:
        """Every connector account record, sorted by connector id."""
        views: list[ConnectorAccount] = []
        for entry in self.store.list_records():
            if entry.kind != "grant" or not entry.key.startswith(f"{CONNECTOR_SCOPE}/"):
                continue
            connector = entry.key[len(CONNECTOR_SCOPE) + 1:]
            try:
                normalize_connector_id(connector)
            except ConnectorError:
                continue
            payload = self._read_payload(connector)
            if payload is not None:
                views.append(self._view(connector, payload))
        return sorted(views, key=lambda view: view.connector_id)

    def account(self, connector_id: str) -> ConnectorAccount | None:
        connector = normalize_connector_id(connector_id)
        payload = self._read_payload(connector)
        return None if payload is None else self._view(connector, payload)

    # --- archive contract --------------------------------------------------

    def build_manifest(
        self,
        connector_id: str,
        connector_version: str,
        *,
        skills: Any = (),
        capabilities: Any = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export manifest for a bound connector; independent of its provider."""
        connector = normalize_connector_id(connector_id)
        account = self.account(connector)
        if account is None:
            raise ConnectorError(f"connector {connector!r} has no bound account")
        return build_upstream_manifest(
            connector, connector_version,
            skills=skills, capabilities=capabilities,
            metadata=metadata or {},
            account_id=account.account_id,
        )

    # --- internals ---------------------------------------------------------

    def _read_payload(self, connector_id: str) -> dict[str, Any] | None:
        record = self.store.read_record(credential_key(CONNECTOR_SCOPE, connector_id))
        if not isinstance(record, GrantRecord):
            return None
        payload = record.payload
        if not isinstance(payload, Mapping):
            return None
        if payload.get("marker") != ACCOUNT_MARKER \
                or payload.get("version") != ACCOUNT_RECORD_VERSION:
            return None
        return dict(payload)

    def _view(self, connector_id: str, payload: Mapping[str, Any], *,
              checked_at: float | None = None) -> ConnectorAccount:
        reference = payload.get("credential_ref")
        reference = reference if isinstance(reference, str) else None
        configured = False
        masked: str | None = None
        if reference:
            try:
                info = self.store.describe(reference)
            except (CredentialStoreError, OSError, ValueError, TypeError, KeyError,
                    RuntimeError, AttributeError):  # a broken document keeps the record visible
                info = None
            if info is not None:
                configured = bool(info.configured)
                masked = info.masked
        if reference is None:
            status = "connected"
        else:
            status = "connected" if configured else "missing_credentials"
        return ConnectorAccount(
            connector_id=connector_id,
            account_id=str(payload.get("account_id") or ""),
            display_name=str(payload.get("display_name") or ""),
            status=status,
            bound_at=_optional_float(payload.get("bound_at")),
            checked_at=checked_at,
            credential_ref=reference,
            credential_configured=configured,
            credential_masked=masked,
            metadata=dict(payload.get("metadata") or {}),
        )


def _optional_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


__all__ = [
    "ACCOUNT_MARKER",
    "ACCOUNT_RECORD_VERSION",
    "CONNECTOR_SCOPE",
    "ConnectorAccount",
    "ConnectorError",
    "ConnectorService",
    "normalize_connector_id",
]
