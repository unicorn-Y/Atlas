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
* :meth:`ConnectorService.update` patches the non-secret fields of a binding
  (authorization metadata, health, refresh stamps) without rewriting a secret.

Bindings are scoped by ``connector + workspace/profile`` (PACK-42).  The default
scope (``workspace=""``, ``profile="default"``) keeps the historical record id
``connectors/<connector>`` and the historical reference name
``ATLAS_CONNECTOR_<CONNECTOR>_<ACCOUNT>`` so existing records keep resolving; a
non-default scope gets a deterministic ``<connector>-<digest>`` record id and a
reference carrying the workspace/profile parts.

Records are ``GrantRecord`` payloads, so the heavy lifting (owner-only file
permissions, cross-process locking, atomic writes, YAML round-tripping) stays
in :mod:`atlas.models.credential_store`.  This module is the *only* record
authority for connectors; the lifecycle layer in :mod:`atlas.credentials` adds
TTL/refresh state and in-memory zeroization on top of it.
"""

from __future__ import annotations

import hashlib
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
DEFAULT_PROFILE = "default"

_CONNECTOR_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_MAX_WORKSPACE_CHARS = 512
_MAX_PROFILE_CHARS = 128
# Fields :meth:`ConnectorService.update` may patch.  ``marker``/``version`` and
# the secret reference are deliberately not in this set: a rotation goes
# through :meth:`ConnectorService.bind`, and an update can never orphan a
# secret that the record still points at.
_PATCHABLE_FIELDS = frozenset({
    "account_id", "display_name", "auth_kind", "workspace", "profile",
    "scopes", "account_identity", "metadata", "health",
    "issued_at", "expires_at", "last_refresh_at",
})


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


def normalize_workspace(value: object) -> str:
    """Validate a workspace selector: empty (global) or a printable path/label."""
    workspace = str(value or "").strip()
    if len(workspace) > _MAX_WORKSPACE_CHARS:
        raise ConnectorError(
            f"workspace must be at most {_MAX_WORKSPACE_CHARS} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in workspace):
        raise ConnectorError("workspace must be printable")
    return workspace


def normalize_profile(value: object) -> str:
    """Validate a profile selector; the empty string means the default profile."""
    profile = str(value or "").strip() or DEFAULT_PROFILE
    if len(profile) > _MAX_PROFILE_CHARS:
        raise ConnectorError(f"profile must be at most {_MAX_PROFILE_CHARS} characters")
    if any(ord(char) < 32 or ord(char) == 127 for char in profile):
        raise ConnectorError("profile must be printable")
    return profile


def binding_record_id(
    connector_id: object, workspace: object = "", profile: object = DEFAULT_PROFILE,
) -> str:
    """The ``<scope>/<id>`` record id one connector binding occupies.

    The default scope keeps the historical id so a record written by an earlier
    build keeps resolving; a scoped binding gets a short deterministic digest
    because the credential-key grammar admits no path or profile separators.
    """
    connector = normalize_connector_id(connector_id)
    scope = (normalize_workspace(workspace), normalize_profile(profile))
    if scope == ("", DEFAULT_PROFILE):
        return connector
    digest = hashlib.sha256(f"{scope[0]}\x1f{scope[1]}".encode()).hexdigest()[:10]
    return f"{connector}-{digest}"


def binding_credential_key(connector_id: object, workspace: object = "",
                           profile: object = DEFAULT_PROFILE) -> str:
    """The store address of one connector binding."""
    return credential_key(
        CONNECTOR_SCOPE, binding_record_id(connector_id, workspace, profile),
    )


def _json_copy(value: Any, *, label: str) -> Any:
    """Validate JSON-serialisability and detach from the caller's object."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ConnectorError(f"{label} must be JSON-serialisable") from exc


def _reference_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").upper()


def _default_reference(
    connector_id: str, account_id: str,
    workspace: str = "", profile: str = DEFAULT_PROFILE,
) -> str:
    """Derive the reference a service-managed secret is stored under.

    The default scope reproduces the historical ``ATLAS_CONNECTOR_<ID>_<ACCOUNT>``
    name verbatim; a scoped binding inserts its workspace/profile parts before
    the account so two scopes can never share one stored secret.
    """
    parts = [connector_id.upper().replace("-", "_")]
    if workspace:
        parts.append(_reference_part(workspace) or "WORKSPACE")
    if profile != DEFAULT_PROFILE:
        parts.append(_reference_part(profile) or "PROFILE")
    parts.append(_reference_part(account_id) or "DEFAULT")
    reference = f"ATLAS_CONNECTOR_{'_'.join(parts)}"[:120]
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
    workspace: str = ""
    profile: str = DEFAULT_PROFILE
    auth_kind: str = "api-key"
    scopes: tuple[str, ...] = ()
    account_identity: Mapping[str, Any] | None = None
    issued_at: float | None = None
    expires_at: float | None = None
    last_refresh_at: float | None = None
    health: Mapping[str, Any] = field(default_factory=dict)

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
            "workspace": self.workspace,
            "profile": self.profile,
            "auth_kind": self.auth_kind,
            "scopes": list(self.scopes),
            "account_identity": (
                None if self.account_identity is None else dict(self.account_identity)
            ),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "last_refresh_at": self.last_refresh_at,
            "health": dict(self.health),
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
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        auth_kind: str = "api-key",
        scopes: Any = (),
        account_identity: Mapping[str, Any] | None = None,
        issued_at: float | None = None,
        expires_at: float | None = None,
        health: Mapping[str, Any] | None = None,
    ) -> ConnectorAccount:
        """Create or replace one connector account.

        ``secret`` (an API key/token) is written to the credential store's
        reference space; the record keeps ``credential_ref`` only.  A caller
        that already manages a reference may pass ``credential_ref`` and no
        secret, in which case the service never unsets it on revoke.

        ``workspace``/``profile`` select the binding a second account of the
        same connector may occupy; they never touch the stored secret of
        another binding.  The remaining keyword arguments are authorization
        metadata: they are JSON-copied into the record, and none of them may
        carry the plaintext credential (that is the lifecycle layer's assertion).
        """
        connector = normalize_connector_id(connector_id)
        account = _normalize_account_id(account_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        reference = credential_ref
        managed = False
        if secret is not None:
            verdict = normalize_api_key(secret)
            if not verdict.ok:
                raise ConnectorError(f"invalid connector credential: {verdict.reason}")
            reference = reference or _default_reference(connector, account, space, kind)
            if not is_credential_ref_name(reference):
                raise ConnectorError("credential_ref is not a valid environment reference name")
            self.store.set_ref(reference, verdict.value)
            managed = True
        elif reference is not None:
            if not is_credential_ref_name(reference):
                raise ConnectorError("credential_ref is not a valid environment reference name")
            reference = str(reference)
        metadata_copy = _json_copy(dict(metadata or {}), label="connector metadata")
        stamped = self._clock()
        payload: dict[str, Any] = {
            "marker": ACCOUNT_MARKER,
            "version": ACCOUNT_RECORD_VERSION,
            "connector_id": connector,
            "account_id": account,
            "display_name": str(display_name or "").strip()[:500],
            "bound_at": stamped,
            "credential_ref": reference,
            "managed_credential": managed,
            "metadata": metadata_copy,
            "workspace": space,
            "profile": kind,
            "auth_kind": str(auth_kind or "api-key").strip()[:64] or "api-key",
            "scopes": _copy_scopes(scopes),
            "account_identity": None
            if account_identity is None
            else _json_copy(dict(account_identity), label="connector account identity"),
            "issued_at": _optional_float(issued_at) if issued_at is not None else stamped,
            "expires_at": _optional_float(expires_at),
            "last_refresh_at": None,
            "health": {} if health is None else _json_copy(dict(health), label="connector health"),
        }
        key = binding_credential_key(connector, space, kind)
        try:
            self.store.modify_record(
                key, lambda _current: GrantRecord(payload=payload),
            )
        except Exception as exc:  # noqa: BLE001 - store errors carry no secret by contract
            if managed and reference is not None:
                # The reference was written before the record; a failed record
                # write must not leave an orphaned secret in the document.
                try:
                    self.store.unset_ref(reference)
                except Exception:  # noqa: BLE001 - the original failure is the one to report
                    log.warning(
                        "connector.orphan_cleanup_failed", connector=connector,
                    )
            log.warning("connector.bind_failed", connector=connector, error=type(exc).__name__)
            raise ConnectorError("could not store the connector account record") from exc
        log.info(
            "connector.bound", connector=connector,
            account=account, credential_configured=reference is not None,
        )
        return self._view(connector, payload)

    def update(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        fields: Mapping[str, Any] | None = None,
    ) -> ConnectorAccount | None:
        """Patch the non-secret fields of one binding; ``None`` when unbound.

        A field outside :data:`_PATCHABLE_FIELDS` is rejected rather than
        silently dropped, so a caller cannot rewrite the record marker or
        detach the credential reference through this path.
        """
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        patch = dict(fields or {})
        unknown = sorted(set(patch) - _PATCHABLE_FIELDS)
        if unknown:
            raise ConnectorError(
                "connector update may not change: " + ", ".join(unknown)
            )
        cleaned: dict[str, Any] = {}
        for name, value in patch.items():
            if name in {"issued_at", "expires_at", "last_refresh_at"}:
                cleaned[name] = _optional_float(value)
            elif name in {"metadata", "account_identity", "health"}:
                cleaned[name] = None if value is None else _json_copy(value, label=name)
            elif name == "scopes":
                cleaned[name] = _copy_scopes(value)
            elif name == "workspace":
                cleaned[name] = normalize_workspace(value)
            elif name == "profile":
                cleaned[name] = normalize_profile(value)
            elif name in {"account_id", "display_name", "auth_kind"}:
                cleaned[name] = "" if value is None else str(value).strip()[:500]
            else:  # pragma: no cover - the allowlist above covers the table
                cleaned[name] = value
        current = self._find_payload(connector, space, kind)
        if current is None:
            return None
        current.update(cleaned)
        try:
            self.store.modify_record(
                binding_credential_key(connector, space, kind),
                lambda _record: GrantRecord(payload=current),
            )
        except Exception as exc:  # noqa: BLE001 - store errors carry no secret by contract
            log.warning("connector.update_failed", connector=connector, error=type(exc).__name__)
            raise ConnectorError("could not update the connector account record") from exc
        log.info("connector.updated", connector=connector, fields=sorted(cleaned))
        return self._view(connector, current, checked_at=self._clock())

    def status(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> ConnectorAccount:
        """Current account view, with the credential masked and re-resolved."""
        connector = normalize_connector_id(connector_id)
        payload = self._find_payload(connector, workspace, profile)
        if payload is None:
            return ConnectorAccount(
                connector_id=connector,
                workspace=normalize_workspace(workspace),
                profile=normalize_profile(profile),
                checked_at=self._clock(),
            )
        return self._view(connector, payload, checked_at=self._clock())

    def check(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> ConnectorAccount:
        """Alias for :meth:`status`; the check is local and never talks upstream."""
        return self.status(connector_id, workspace=workspace, profile=profile)

    def revoke(
        self,
        connector_id: str,
        *,
        delete_credential: bool = True,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> bool:
        """Remove the account; a service-managed reference is unset first."""
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        payload = self._find_payload(connector, space, kind)
        if payload is None:
            return False
        reference = payload.get("credential_ref")
        if delete_credential and payload.get("managed_credential") is True \
                and isinstance(reference, str) and is_credential_ref_name(reference):
            self.store.unset_ref(reference)
        self.store.delete_record(binding_credential_key(connector, space, kind))
        log.info("connector.revoked", connector=connector)
        return True

    def list(self) -> list[ConnectorAccount]:
        """Every connector account record, sorted by connector id then scope."""
        views: list[ConnectorAccount] = []
        for entry in self.store.list_records():
            if entry.kind != "grant" or not entry.key.startswith(f"{CONNECTOR_SCOPE}/"):
                continue
            record = self.store.read_record(entry.key)
            if not isinstance(record, GrantRecord) or not isinstance(record.payload, Mapping):
                continue
            payload = dict(record.payload)
            if payload.get("marker") != ACCOUNT_MARKER \
                    or payload.get("version") != ACCOUNT_RECORD_VERSION:
                continue
            connector = payload.get("connector_id")
            if not isinstance(connector, str):
                connector = entry.key[len(CONNECTOR_SCOPE) + 1:]
                connector = connector.split("-", 1)[0]
            try:
                connector = normalize_connector_id(connector)
            except ConnectorError:
                continue
            views.append(self._view(connector, payload))
        return sorted(
            views,
            key=lambda view: (view.connector_id, view.workspace, view.profile),
        )

    def account(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> ConnectorAccount | None:
        connector = normalize_connector_id(connector_id)
        payload = self._find_payload(connector, workspace, profile)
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

    def _find_payload(
        self, connector_id: str, workspace: object, profile: object,
    ) -> dict[str, Any] | None:
        """Read the payload of exactly the binding the scope selects."""
        return self._read_payload(
            binding_record_id(connector_id, workspace, profile),
        )

    def _read_payload(self, record_id: str) -> dict[str, Any] | None:
        record = self.store.read_record(credential_key(CONNECTOR_SCOPE, record_id))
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
            workspace=str(payload.get("workspace") or ""),
            profile=str(payload.get("profile") or DEFAULT_PROFILE),
            auth_kind=str(payload.get("auth_kind") or "api-key"),
            scopes=tuple(str(item) for item in payload.get("scopes") or ()),
            account_identity=_optional_mapping(payload.get("account_identity")),
            issued_at=_optional_float(payload.get("issued_at")),
            expires_at=_optional_float(payload.get("expires_at")),
            last_refresh_at=_optional_float(payload.get("last_refresh_at")),
            health=dict(payload.get("health") or {}),
        )


def _copy_scopes(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    try:
        items = list(value)
    except TypeError as exc:
        raise ConnectorError("scopes must be a sequence of strings") from exc
    scopes: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > 128:
            raise ConnectorError("a connector scope must be at most 128 characters")
        scopes.append(text)
    return scopes


def _optional_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_mapping(value: Any) -> Mapping[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


__all__ = [
    "ACCOUNT_MARKER",
    "ACCOUNT_RECORD_VERSION",
    "CONNECTOR_SCOPE",
    "ConnectorAccount",
    "ConnectorError",
    "ConnectorService",
    "DEFAULT_PROFILE",
    "binding_credential_key",
    "binding_record_id",
    "normalize_connector_id",
    "normalize_profile",
    "normalize_workspace",
]
