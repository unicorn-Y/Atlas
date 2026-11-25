"""Unified connector credential & authorization lifecycle (PACK-42).

This module is the single lifecycle seam every Atlas connector (Linear, Notion,
Upstream Skills, and any future one) resolves its secret through.  It adds the
pieces the record service does not own:

``scoping``
    a binding is addressed by ``connector + workspace + profile``; the record
    authority (:class:`atlas.connectors.service.ConnectorService`) keeps the
    durable record and the :class:`atlas.models.credential_store.LocalCredentialStore`
    keeps the encrypted-at-rest document.  No third storage authority exists.
``ttl / refresh``
    ``issued_at``/``expires_at``/``last_refresh_at`` plus a refresh skew decide
    ``connected`` / ``refresh_due`` / ``expired`` / ``missing_credentials`` /
    ``unbound``, and :meth:`ConnectorCredentialStore.refresh` either rotates the
    secret or re-stamps the binding.
``health & identity``
    scopes, account identity and the last health observation live in the
    record metadata — never the plaintext, which
    :func:`atlas.credentials.secrets.assert_no_plaintext` refuses at write time.
``full erasure``
    :meth:`ConnectorCredentialStore.disconnect` unsets the stored reference
    (the durable document loses the bytes and the store's in-memory snapshot
    loses the entry), deletes the record, and *zeroizes* the lifecycle's cached
    :class:`~atlas.credentials.secrets.SecretBuffer` for every scope of that
    connector.  A later resolve therefore returns "not configured" and no
    cached plaintext survives in this process.
``legacy adoption``
    the two pre-PACK-42 home-grown tracks (``atlas.secrets_store`` slots
    ``ATLAS_LINEAR_API_KEY`` / ``ATLAS_NOTION_API_KEY``) are read in exactly one
    place — :func:`_read_legacy_secret`, called only when no binding exists —
    and adopted into the unified document.  Routers and connector clients never
    read a legacy slot themselves.

Credential resolution follows the DSH ``credentials`` rule: a value is resolved
*per operation* and must not be cached across operations by its consumer.  This
layer's buffer exists so a disconnect can wipe what it holds; it is not a
long-term credential cache.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog

from atlas.connectors.service import (
    DEFAULT_PROFILE,
    ConnectorAccount,
    ConnectorError,
    ConnectorService,
    normalize_connector_id,
    normalize_profile,
    normalize_workspace,
)
from atlas.credentials.secrets import (
    SecretBuffer,
    assert_no_plaintext,
    mask_secret,
)
from atlas.models.credential_grammar import normalize_api_key

log = structlog.get_logger()

DEFAULT_REFRESH_SKEW_SECONDS = 60.0
_MAX_ZEROIZED_HISTORY = 64

#: The only place the pre-PACK-42 secret slots are named.  Adoption runs once
#: per process and connector, and only while no binding exists.
LEGACY_SECRET_NAMES: Mapping[str, str] = {
    "linear": "ATLAS_LINEAR_API_KEY",
    "notion": "ATLAS_NOTION_API_KEY",
}

_ADOPTION_AUTH_KINDS: Mapping[str, str] = {
    "linear": "api-key",
    "notion": "token",
    "upstream-skills": "token",
}

_LEGACY_READ_ERRORS = (
    ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError,
)


class ConnectorCredentialError(ValueError):
    """A credential lifecycle operation was rejected."""

    code = "connector_credential_error"
    status_code = 400


class ConnectorCredentialNotConfigured(ConnectorCredentialError):  # noqa: N818 - a state, not an error code
    """No usable credential is bound for the requested connector scope."""

    code = "not_configured"
    status_code = 409


class ConnectorCredentialRejected(ConnectorCredentialError):  # noqa: N818 - a verdict, not an error code
    """The supplied secret is not a usable credential (empty or illegal bytes)."""

    code = "credential_rejected"
    status_code = 422


@dataclass(frozen=True)
class CredentialBinding:
    """Credential-free view of one scoped binding, plus its lifecycle state."""

    account: ConnectorAccount
    state: str
    configured: bool
    expired: bool
    refresh_due: bool
    ttl_seconds: float | None = None

    @property
    def connector_id(self) -> str:
        return self.account.connector_id

    @property
    def workspace(self) -> str:
        return self.account.workspace

    @property
    def profile(self) -> str:
        return self.account.profile

    @property
    def masked(self) -> str | None:
        return self.account.credential_masked

    @property
    def credential_ref(self) -> str | None:
        return self.account.credential_ref

    def to_dict(self) -> dict[str, Any]:
        view = self.account.to_dict()
        view.update({
            "state": self.state,
            "configured": self.configured,
            "expired": self.expired,
            "refresh_due": self.refresh_due,
            "ttl_seconds": self.ttl_seconds,
        })
        return view


@dataclass(frozen=True)
class ErasureReport:
    """What :meth:`ConnectorCredentialStore.disconnect` removed, and proof it did."""

    connector_id: str
    workspace: str = ""
    profile: str = DEFAULT_PROFILE
    record_removed: bool = False
    credential_ref: str | None = None
    cache_entries_zeroized: int = 0
    cache_entries_remaining: int = 0
    credential_resolvable: bool = False

    @property
    def erased(self) -> bool:
        return (
            not self.credential_resolvable
            and self.cache_entries_remaining == 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "workspace": self.workspace,
            "profile": self.profile,
            "record_removed": self.record_removed,
            "credential_ref": self.credential_ref,
            "cache_entries_zeroized": self.cache_entries_zeroized,
            "cache_entries_remaining": self.cache_entries_remaining,
            "credential_resolvable": self.credential_resolvable,
            "erased": self.erased,
        }


class ConnectorCredentialStore:
    """Connector+workspace-scoped credential lifecycle over one record authority."""

    def __init__(
        self,
        service: ConnectorService | None = None,
        *,
        path: str | None = None,
        clock: Callable[[], float] = time.time,
        refresh_skew_seconds: float = DEFAULT_REFRESH_SKEW_SECONDS,
        adopt_legacy: bool = True,
    ) -> None:
        if service is None:
            if path is not None:
                from atlas.models.credential_store import LocalCredentialStore

                service = ConnectorService(store=LocalCredentialStore(path=path))
            else:
                service = ConnectorService()
        self.service = service
        self._clock = clock
        self._refresh_skew = max(0.0, float(refresh_skew_seconds))
        self._adopt_legacy = bool(adopt_legacy)
        self._cache: dict[tuple[str, str, str], SecretBuffer] = {}
        self._zeroized: list[SecretBuffer] = []
        self._adopted: set[str] = set()
        self._lock = threading.RLock()

    def __repr__(self) -> str:
        return (
            f"<ConnectorCredentialStore path={self.service.store.filename!r}"
            f" cached={len(self._cache)} zeroized={len(self._zeroized)}>"
        )

    # --- write ------------------------------------------------------------

    def save(
        self,
        connector_id: str,
        secret: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        account_id: str = "default",
        display_name: str = "",
        auth_kind: str = "api-key",
        scopes: Any = (),
        account_identity: Mapping[str, Any] | None = None,
        ttl_seconds: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        health: Mapping[str, Any] | None = None,
    ) -> CredentialBinding:
        """Bind (or rotate) one scoped credential, then return its public view."""
        verdict = normalize_api_key(secret)
        if not verdict.ok:
            raise ConnectorCredentialRejected(
                f"invalid connector credential: {verdict.reason}",
            )
        value = verdict.value
        for label, payload in (
            ("connector metadata", metadata),
            ("connector account identity", account_identity),
            ("connector health", health),
        ):
            try:
                assert_no_plaintext(payload, value, where=label)
            except ValueError as exc:
                raise ConnectorCredentialError(str(exc)) from None
        now = self._clock()
        expires_at = now + float(ttl_seconds) if ttl_seconds else None
        try:
            account = self.service.bind(
                connector_id,
                account_id,
                display_name=display_name,
                secret=value,
                metadata=metadata,
                workspace=workspace,
                profile=profile,
                auth_kind=auth_kind,
                scopes=scopes,
                account_identity=account_identity,
                issued_at=now,
                expires_at=expires_at,
                health=health,
            )
        except ConnectorError as exc:
            raise ConnectorCredentialError(str(exc)) from None
        self._remember(account, value)
        binding = self._binding(account)
        log.info(
            "connector.credential_saved",
            connector=binding.connector_id,
            workspace=binding.workspace or None,
            profile=binding.profile,
            state=binding.state,
        )
        return binding

    def refresh(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        token: str | None = None,
        ttl_seconds: float | None = None,
        account_identity: Mapping[str, Any] | None = None,
        health: Mapping[str, Any] | None = None,
    ) -> CredentialBinding:
        """Rotate a credential, or re-stamp its refresh/expiry state.

        ``token`` rewrites the stored secret through :meth:`save` (a rotation);
        without it the binding's ``last_refresh_at`` moves to now and its
        ``expires_at`` is extended by ``ttl_seconds`` when one is given.
        """
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        current = self.describe(connector, workspace=space, profile=kind)
        if current is None:
            raise ConnectorCredentialNotConfigured(
                f"connector {connector!r} has no binding in this scope",
            )
        if token is not None:
            return self.save(
                connector,
                token,
                workspace=space,
                profile=kind,
                account_id=current.account.account_id or "default",
                display_name=current.account.display_name,
                auth_kind=current.account.auth_kind,
                scopes=current.account.scopes,
                account_identity=account_identity or current.account.account_identity,
                ttl_seconds=ttl_seconds,
                metadata=current.account.metadata,
                health=health or current.account.health,
            )
        now = self._clock()
        patch: dict[str, Any] = {"last_refresh_at": now}
        if ttl_seconds:
            patch["expires_at"] = now + float(ttl_seconds)
        if account_identity is not None:
            patch["account_identity"] = dict(account_identity)
        if health is not None:
            patch["health"] = dict(health)
        updated = self.service.update(
            connector, workspace=space, profile=kind, fields=patch,
        )
        if updated is None:  # revoked between the read and the patch
            raise ConnectorCredentialNotConfigured(
                f"connector {connector!r} was disconnected during the refresh",
            )
        log.info("connector.credential_refreshed", connector=connector)
        return self._binding(updated)

    def record_health(
        self,
        connector_id: str,
        observed: Mapping[str, Any],
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> CredentialBinding | None:
        """Persist the last health observation on the binding (never a secret)."""
        connector = normalize_connector_id(connector_id)
        try:
            assert_no_plaintext(observed, None, where="connector health")
        except ValueError as exc:
            raise ConnectorCredentialError(str(exc)) from None
        updated = self.service.update(
            connector,
            workspace=workspace,
            profile=profile,
            fields={"health": dict(observed), "last_refresh_at": self._clock()},
        )
        return None if updated is None else self._binding(updated)

    # --- read -------------------------------------------------------------

    def load(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        adopt_legacy: bool | None = None,
    ) -> str | None:
        """Resolve the credential for one operation, or ``None`` when unbound.

        A cache hit returns the buffer's value; a miss re-reads the binding and
        the durable document, which is what makes an external edit visible to
        the very next operation.
        """
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        with self._lock:
            buffer = self._cache.get((connector, space, kind))
            if buffer is not None and buffer:
                return buffer.reveal()
            account = self.service.account(connector, workspace=space, profile=kind)
            if account is None:
                adopt = self._adopt_legacy if adopt_legacy is None else adopt_legacy
                account = self._adopt_legacy_binding(connector, space, kind, enabled=adopt)
            if account is None or not account.credential_ref:
                return None
            resolved = self.service.store.resolve(account.credential_ref)
            if resolved is None:
                return None
            value = str(resolved.value or "").strip()
            if not value:
                return None
            self._remember(account, value)
            return value

    def require(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> str:
        """Like :meth:`load`, but raise "not configured" when nothing resolves."""
        value = self.load(connector_id, workspace=workspace, profile=profile)
        if value is None:
            raise ConnectorCredentialNotConfigured(
                f"connector {normalize_connector_id(connector_id)!r} is not configured"
                " in this scope; save a credential first",
            )
        return value

    def describe(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        adopt_legacy: bool | None = None,
    ) -> CredentialBinding | None:
        """The binding's public view (masked credential only), or ``None``.

        A missing binding is where the contained legacy adoption runs, so a
        status read (``GET /status``, the connector catalog) sees the credential
        an earlier build stored without any router reading the legacy slot.
        """
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        account = self.service.account(connector, workspace=space, profile=kind)
        if account is None:
            adopt = self._adopt_legacy if adopt_legacy is None else adopt_legacy
            account = self._adopt_legacy_binding(connector, space, kind, enabled=adopt)
        return None if account is None else self._binding(account)

    def bindings(self, connector_id: str | None = None) -> list[CredentialBinding]:
        """Every binding, optionally filtered to one connector id."""
        wanted = normalize_connector_id(connector_id) if connector_id else None
        views = [
            self._binding(account) for account in self.service.list()
        ]
        if wanted is not None:
            views = [view for view in views if view.connector_id == wanted]
        return views

    def state(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
    ) -> str:
        binding = self.describe(connector_id, workspace=workspace, profile=profile)
        return "unbound" if binding is None else binding.state

    # --- erase ------------------------------------------------------------

    def disconnect(
        self,
        connector_id: str,
        *,
        workspace: str = "",
        profile: str = DEFAULT_PROFILE,
        delete_credential: bool = True,
        adopt_legacy: bool = False,
    ) -> ErasureReport:
        """Erase one binding from disk and memory; a no-op binding still reports.

        The durable document loses the reference and the record (a
        service-managed reference is unset; a caller-owned reference is left
        alone), the store's snapshot drops both entries, and every cached
        buffer for *this connector* — any scope — is zeroized in place and
        dropped, so a stale in-process cache can never answer a later read.
        """
        connector = normalize_connector_id(connector_id)
        space = normalize_workspace(workspace)
        kind = normalize_profile(profile)
        account = self.service.account(connector, workspace=space, profile=kind)
        if account is None and adopt_legacy and self._adopt_legacy:
            account = self._adopt_legacy_binding(connector, space, kind, enabled=True)
        reference = account.credential_ref if account is not None else None
        removed = False
        if account is not None:
            try:
                removed = self.service.revoke(
                    connector,
                    workspace=space,
                    profile=kind,
                    delete_credential=delete_credential,
                )
            except ConnectorError:
                removed = False
        zeroized, remaining = self._zeroize_connector(connector)
        resolvable = False
        if reference:
            try:
                resolvable = self.service.store.resolve(reference) is not None
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError):
                resolvable = False
        report = ErasureReport(
            connector_id=connector,
            workspace=space,
            profile=kind,
            record_removed=removed,
            credential_ref=reference,
            cache_entries_zeroized=zeroized,
            cache_entries_remaining=remaining,
            credential_resolvable=resolvable,
        )
        log.info(
            "connector.disconnected",
            connector=connector,
            record_removed=removed,
            cache_entries_zeroized=zeroized,
            credential_resolvable=resolvable,
        )
        return report

    def zeroize_cache(self, connector_id: str | None = None) -> int:
        """Zeroize every cached buffer, or only one connector's; returns the count."""
        if connector_id is None:
            with self._lock:
                keys = list(self._cache)
                return sum(self._zeroize_key(key) for key in keys)
        connector = normalize_connector_id(connector_id)
        zeroized, _remaining = self._zeroize_connector(connector)
        return zeroized

    def cache_snapshot(self) -> dict[str, Any]:
        """Proof surface: which bindings are cached and how many were zeroized."""
        with self._lock:
            return {
                "cached": [
                    {"connector_id": key[0], "workspace": key[1], "profile": key[2]}
                    for key in sorted(self._cache)
                ],
                "cached_count": len(self._cache),
                "zeroized_total": self._zeroized_count,
                "cached_secrets": [len(buffer) for buffer in self._cache.values()],
            }

    @property
    def _zeroized_count(self) -> int:
        return len(self._zeroized)

    # --- internals ---------------------------------------------------------

    def _binding(self, account: ConnectorAccount) -> CredentialBinding:
        now = self._clock()
        configured = bool(account.credential_configured)
        expires_at = account.expires_at
        issued_at = account.issued_at
        expired = bool(
            expires_at is not None and configured and now >= float(expires_at)
        )
        if expires_at is None or not configured:
            refresh_due = False
        else:
            refresh_due = now >= float(expires_at) - self._refresh_skew
        if account.status == "unbound":
            state = "unbound"
        elif not configured:
            state = "missing_credentials"
        elif expired:
            state = "expired"
        elif refresh_due:
            state = "refresh_due"
        else:
            state = "connected"
        ttl_seconds = (
            float(expires_at) - float(issued_at)
            if expires_at is not None and issued_at is not None else None
        )
        return CredentialBinding(
            account=account,
            state=state,
            configured=configured,
            expired=expired,
            refresh_due=refresh_due,
            ttl_seconds=ttl_seconds,
        )

    def _remember(self, account: ConnectorAccount, value: str) -> None:
        key = (account.connector_id, account.workspace, account.profile)
        with self._lock:
            previous = self._cache.get(key)
            if previous is not None:
                self._retire(previous)
            self._cache[key] = SecretBuffer(value)

    def _retire(self, buffer: SecretBuffer) -> None:
        buffer.zeroize()
        self._zeroized.append(buffer)
        del self._zeroized[:-_MAX_ZEROIZED_HISTORY]

    def _zeroize_key(self, key: tuple[str, str, str]) -> int:
        buffer = self._cache.pop(key, None)
        if buffer is None:
            return 0
        self._retire(buffer)
        return 1

    def _zeroize_connector(self, connector: str) -> tuple[int, int]:
        with self._lock:
            keys = [key for key in self._cache if key[0] == connector]
            count = sum(self._zeroize_key(key) for key in keys)
            remaining = sum(1 for key in self._cache if key[0] == connector)
            return count, remaining

    def _adopt_legacy_binding(
        self,
        connector: str,
        workspace: str,
        profile: str,
        *,
        enabled: bool,
    ) -> ConnectorAccount | None:
        """Adopt the one legacy slot for a connector, once per process.

        Only the default scope is eligible: an old slot carries no workspace
        identity, so binding it to a named workspace would assert a scope the
        stored value never had.  Adoption runs at most once per connector; a
        later disconnect is therefore final and cannot resurrect the value.
        """
        if not enabled or not self._adopt_legacy:
            return None
        if workspace or profile != DEFAULT_PROFILE:
            return None
        with self._lock:
            if connector in self._adopted:
                return None
            self._adopted.add(connector)
        name = LEGACY_SECRET_NAMES.get(connector)
        if name is None:
            return None
        value = _read_legacy_secret(name)
        if not value:
            return None
        identifier = _masked_identity(value)
        try:
            binding = self.save(
                connector,
                value,
                auth_kind=_ADOPTION_AUTH_KINDS.get(connector, "api-key"),
                metadata={
                    "adopted_from": name,
                    "adopted_at": self._clock(),
                    "adopted_identity": identifier,
                },
            )
        except ConnectorCredentialError as exc:
            log.warning(
                "connector.legacy_adoption_failed",
                connector=connector, error=type(exc).__name__,
            )
            return None
        log.info(
            "connector.legacy_adopted", connector=connector, source=name,
        )
        return binding.account


def _read_legacy_secret(name: str) -> str | None:
    """Read one pre-PACK-42 secret slot — the only legacy read in the codebase.

    Imported lazily and read through the module attribute so a test (or an
    operator's harness) that patches :mod:`atlas.secrets_store` is honoured.
    Any failure of the legacy store reads as "nothing stored", because the
    adoption path must never break connector status.
    """
    try:
        from atlas import secrets_store

        value = secrets_store.resolve_secret(name)
    except _LEGACY_READ_ERRORS:
        return None
    except Exception:  # noqa: BLE001 - a legacy store failure must never break status
        log.warning("connector.legacy_read_failed", source=name)
        return None
    text = str(value or "").strip()
    return text or None


def _masked_identity(value: str) -> str:
    """A masked hint recorded with an adopted credential (never the value)."""
    return mask_secret(value)


# --- process-wide accessor ------------------------------------------------


_default_lock = threading.Lock()
_default_store: ConnectorCredentialStore | None = None
_default_path: str | None = None
#: True when a caller installed an explicit lifecycle; the accessor then never
#: rebuilds it from the environment, so an injected (test/smoke/app) store is
#: the one every connector resolves through.
_default_pinned = False


def _configured_document_path() -> str:
    from atlas.models.credential_store import default_credentials_path

    return str(default_credentials_path())


def connector_credentials() -> ConnectorCredentialStore:
    """The process-wide lifecycle over the configured credentials document.

    Rebuilt when the resolved document path changes (a test or the desktop
    shell may point ``ATLAS_CREDENTIALS_FILE``/``ATLAS_DATA_DIR`` elsewhere), so
    two app instances in one process never share a stale store.
    """
    global _default_store, _default_path
    path = None if _default_pinned else _configured_document_path()
    with _default_lock:
        if _default_store is None or (not _default_pinned and _default_path != path):
            _default_store = ConnectorCredentialStore(path=str(path))
            _default_path = _default_store.service.store.filename
        return _default_store


def set_connector_credentials(store: ConnectorCredentialStore) -> None:
    """Install an explicit lifecycle (tests, smoke, or a composed app)."""
    global _default_store, _default_path, _default_pinned
    with _default_lock:
        _default_store = store
        _default_path = store.service.store.filename
        _default_pinned = True


def reset_connector_credentials(*, zeroize: bool = True) -> None:
    """Drop the process-wide lifecycle; optionally wipe its in-memory buffers."""
    global _default_store, _default_path, _default_pinned
    with _default_lock:
        store, _default_store, _default_path = _default_store, None, None
        _default_pinned = False
    if store is not None and zeroize:
        store.zeroize_cache()


__all__ = [
    "ConnectorCredentialError",
    "ConnectorCredentialNotConfigured",
    "ConnectorCredentialRejected",
    "ConnectorCredentialStore",
    "CredentialBinding",
    "DEFAULT_REFRESH_SKEW_SECONDS",
    "ErasureReport",
    "LEGACY_SECRET_NAMES",
    "connector_credentials",
    "reset_connector_credentials",
    "set_connector_credentials",
]
