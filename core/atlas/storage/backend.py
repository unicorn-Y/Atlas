"""The Atlas persistence backend: contracts over the one existing state database.

``AtlasSessionBackend`` opens the existing :class:`atlas.engine.state.atlas_state.SessionDB`
for a :class:`~atlas.storage.contracts.context.StoreScope` and returns an
:class:`AtlasSessionStore` whose repositories are thin adapters over the concrete
``SessionDB`` verbs. There is no second database, no duplicated SQL, and no second store
lifecycle: the adapter adds the backend-neutral contract shape around the store Atlas already
owns.

The package stays importable without importing ``SessionDB``: the concrete class is imported
lazily inside :meth:`AtlasSessionBackend.open` (and only through ``TYPE_CHECKING`` at module
scope), so importing :mod:`atlas.storage` cannot create a cycle with the state layer.

Capabilities are the backend's declaration (see :data:`ATLAS_SQLITE_CAPABILITIES`). A verb
that needs a repository the opened store does not implement answers
``CapabilityUnsupported`` instead of pretending; the controller wires the HPACK-11 mixins into
``SessionDB`` (see ``atlas_state_admissions`` / ``atlas_state_worker_executions``).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol, Sequence, runtime_checkable

from atlas.storage.contracts.aio import AwaitableStore
from atlas.storage.contracts.capabilities import PersistenceCapabilities
from atlas.storage.contracts.context import StoreScope
from atlas.storage.contracts.errors import (
    BackendUnavailable,
    CapabilityUnsupported,
    PersistenceError,
    StoreReplaced,
)
from atlas.storage.contracts.health import StorageHealth, StorageHealthReport, StorageState
from atlas.storage.contracts.repositories import (
    AdmissionRepository,
    LineageRepository,
    MessageRepository,
    PersistenceStore,
    SessionMaintenance,
    SessionRepository,
    SessionSearch,
    StoreAdmin,
    UsageRepository,
    WorkerExecutionRepository,
)

if TYPE_CHECKING:  # pragma: no cover - type checkers only; runtime import stays lazy
    from atlas.engine.state.atlas_state import SessionDB

__all__ = [
    "ATLAS_SQLITE_CAPABILITIES",
    "AtlasSessionBackend",
    "AtlasSessionStore",
    "AtlasStorageHealth",
    "PersistenceBackend",
]


#: The Atlas SQLite backend's declared capabilities.
#:
#: Truthful for the one Atlas state database: FTS5-backed search with a LIKE substring
#: fallback, atomic claims under ``BEGIN IMMEDIATE``, cross-process WAL access, durable
#: reopen, epoch/generation fences, the durable admission ledger and receipted writes.
#: ``physical_admin`` is deliberately False in this stage: the separate admin module is a
#: later capability pack (HPACK-14), so the handle's admin door answers
#: ``CapabilityUnsupported`` until then. Nothing here is remote.
ATLAS_SQLITE_CAPABILITIES = PersistenceCapabilities(
    full_text_search=True,
    substring_search=True,
    transactional_claims=True,
    cross_process=True,
    remote=False,
    reopen_durability=True,
    authority_fences=True,
    durable_admissions=True,
    receipted_writes=True,
    physical_admin=False,
)

#: The ``state_meta`` key holding the store file's durable generation stamp.
_GENERATION_KEY = "db_file_generation"

#: The SessionDB verbs each wired ledger repository needs; a store without them is not wired yet.
_ADMISSION_PROBES = ("admit", "claim_admission", "settle_admission")
_WORKER_PROBES = ("register_worker_execution", "record_worker_receipt", "settle_worker_execution")


@runtime_checkable
class PersistenceBackend(Protocol):
    """One assembled backend over the stores it serves."""

    capabilities: PersistenceCapabilities

    def open(self, scope: StoreScope) -> PersistenceStore:
        """The store handle bound to ``scope``."""
        ...

    def close(self) -> None:
        """Release every handle this backend opened and refuse further use."""
        ...


def _translate_store_error(exc: BaseException) -> BaseException:
    """Translate a backend-specific failure into the typed family; unknown exceptions stay as they are."""
    try:
        from atlas.engine.state.atlas_state_errors import StateDbReplacedError
    except Exception:  # pragma: no cover - defensive: the state package is always importable in practice
        StateDbReplacedError = ()  # type: ignore[assignment]
    if isinstance(exc, StateDbReplacedError):
        return StoreReplaced(f"the state store was replaced underneath this handle: {exc}")
    if isinstance(exc, (sqlite3.Error, OSError)):
        return BackendUnavailable(f"{type(exc).__name__}: {exc}")
    return exc


class _AtlasRepository:
    """Base adapter: resolves one concrete ``SessionDB`` verb per call and translates store failures."""

    _atlas_store_repository = True
    _capability = "persistence"

    def __init__(self, session_db: "SessionDB", store: "AtlasSessionStore | None" = None) -> None:
        self._db = session_db
        self._store = store

    def _call(self, verb: str, *args: Any, **kwargs: Any) -> Any:
        if self._store is not None and self._store.closed:
            raise BackendUnavailable("this store handle was closed")
        target = getattr(self._db, verb, None)
        if not callable(target):
            raise CapabilityUnsupported(self._capability)
        try:
            return target(*args, **kwargs)
        except PersistenceError:
            raise
        except BaseException as exc:
            translated = _translate_store_error(exc)
            if translated is exc:
                raise
            raise translated from exc


class AtlasSessionsRepository(_AtlasRepository):
    """Session rows over ``SessionDB``'s session verbs."""

    _capability = "sessions"

    def create_session(self, session_id: str, source: str, **kwargs: Any) -> str:
        return self._call("create_session", session_id, source, **kwargs)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self._call("get_session", session_id)

    def end_session(self, session_id: str, end_reason: str) -> None:
        self._call("end_session", session_id, end_reason)

    def list_sessions(
        self, source: str | Sequence[str] | None = None, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        return self._call("search_sessions", source=source, limit=limit, offset=offset)

    def session_count(self) -> int:
        return int(self._call("session_count") or 0)


class AtlasMessagesRepository(_AtlasRepository):
    """Transcript rows over ``SessionDB``'s message verbs."""

    _capability = "messages"

    def append_message(self, session_id: str, role: str, content: str | None = None, **kwargs: Any) -> int:
        return int(self._call("append_message", session_id, role, content, **kwargs))

    def get_messages(self, session_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._call("get_messages", session_id, **kwargs)

    def latest_message_row_id(
        self, session_id: str, role: str = "user", offset: int = 0, **kwargs: Any
    ) -> int | None:
        row_id = self._call("latest_message_row_id", session_id, role=role, offset=offset, **kwargs)
        return None if row_id is None else int(row_id)


class AtlasSessionSearchRepository(_AtlasRepository):
    """Message search over ``SessionDB.search_messages``."""

    _capability = "search"

    def search_messages(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._call("search_messages", query, **kwargs)


class AtlasUsageRepository(_AtlasRepository):
    """Usage accounting over ``SessionDB``'s usage verbs."""

    _capability = "usage"

    def update_token_counts(self, session_id: str, **kwargs: Any) -> None:
        self._call("update_token_counts", session_id, **kwargs)

    def usage_totals(self, **kwargs: Any) -> dict[str, float]:
        return self._call("usage_totals", **kwargs)

    def auxiliary_usage_by_task(self, session_id: str) -> dict[str, dict[str, float]]:
        return self._call("auxiliary_usage_by_task", session_id)


class AtlasLineageRepository(_AtlasRepository):
    """Conversation lineage over the store's root/chain read."""

    _capability = "lineage"

    def conversation_root(self, session_id: str) -> str:
        return self._call("get_conversation_root", session_id)

    def lineage(self, session_id: str) -> list[str]:
        return list(self._call("_session_lineage_root_to_tip", session_id))


class AtlasAdmissionsRepository(_AtlasRepository):
    """The durable admission ledger (HPACK-11 mixin verbs)."""

    _capability = "durable_admissions"

    def admit(self, **kwargs: Any) -> tuple[dict[str, Any], bool]:
        return self._call("admit", **kwargs)

    def claim_admission(self, admission_id: str, owner_epoch: int, generation: int) -> dict[str, Any]:
        return self._call("claim_admission", admission_id, owner_epoch, generation)

    def settle_admission(
        self,
        admission_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "settle_admission", admission_id, outcome, owner_epoch=owner_epoch, generation=generation
        )

    def cancel_admission(self, admission_id: str, *, owner_epoch: int | None = None) -> dict[str, Any]:
        return self._call("cancel_admission", admission_id, owner_epoch=owner_epoch)

    def mark_unknown_admissions(self, *, owner_epoch: int | None = None) -> int:
        return int(self._call("mark_unknown_admissions", owner_epoch=owner_epoch) or 0)

    def resolve_unknown_admission(
        self, admission_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        return self._call(
            "resolve_unknown_admission", admission_id, outcome, epoch=epoch, generation=generation
        )

    def list_admissions(
        self,
        session_id: str | None = None,
        *,
        pending_only: bool = False,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._call("list_admissions", session_id, pending_only=pending_only, status=status)

    def admission_status(self, admission_id: str) -> dict[str, Any] | None:
        return self._call("admission_status", admission_id)

    def runtime_generation(self, session_id: str) -> int:
        return int(self._call("runtime_generation", session_id) or 0)


class AtlasWorkerExecutionsRepository(_AtlasRepository):
    """Worker executions and receipts (HPACK-11 mixin verbs)."""

    _capability = "receipted_writes"

    def register_worker_execution(self, **kwargs: Any) -> dict[str, Any]:
        return self._call("register_worker_execution", **kwargs)

    def start_worker_execution(
        self, *, execution_id: str, owner_epoch: int, generation: int
    ) -> dict[str, Any]:
        return self._call(
            "start_worker_execution", execution_id=execution_id, owner_epoch=owner_epoch, generation=generation
        )

    def record_worker_receipt(
        self,
        execution_id: str,
        expected_sequence: int,
        payload_digest: str,
        result_json: Any,
        write_fn: Callable[[Any], Any] | None = None,
        *,
        session_id: str | None = None,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> Any:
        return self._call(
            "record_worker_receipt",
            execution_id,
            expected_sequence,
            payload_digest,
            result_json,
            write_fn,
            session_id=session_id,
            owner_epoch=owner_epoch,
            generation=generation,
        )

    def settle_worker_execution(
        self,
        execution_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "settle_worker_execution", execution_id, outcome, owner_epoch=owner_epoch, generation=generation
        )

    def recover_unknown_worker_executions(self, *, owner_epoch: int | None = None) -> int:
        return int(self._call("recover_unknown_worker_executions", owner_epoch=owner_epoch) or 0)

    def resolve_unknown_worker_execution(
        self, execution_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        return self._call(
            "resolve_unknown_worker_execution", execution_id, outcome, epoch=epoch, generation=generation
        )

    def adopt_worker_execution(self, **kwargs: Any) -> dict[str, Any]:
        return self._call("adopt_worker_execution", **kwargs)

    def list_worker_executions(
        self, session_id: str | None = None, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        return self._call("list_worker_executions", session_id, status=status)

    def worker_execution_status(self, execution_id: str) -> dict[str, Any] | None:
        return self._call("worker_execution_status", execution_id)

    def worker_receipts(self, execution_id: str) -> list[dict[str, Any]]:
        return self._call("worker_receipts", execution_id)


class AtlasMaintenanceRepository(_AtlasRepository):
    """Maintenance verbs that already exist on ``SessionDB``."""

    _capability = "maintenance"

    def flush_token_counts(self, timeout: float = 5.0) -> bool:
        return bool(self._call("flush_token_counts", timeout))

    def optimize_fts_storage(self, **kwargs: Any) -> dict[str, Any]:
        return self._call("optimize_fts_storage", **kwargs)


class AtlasAdminRepository:
    """The physical admin door on a backend that declares no physical admin.

    Every verb answers ``CapabilityUnsupported``: the admin module is a later capability pack
    (HPACK-14). Declaring the door here keeps the contract stable without pretending.
    """

    _atlas_store_repository = True
    _capability = "physical_admin"

    def _unsupported(self) -> None:
        raise CapabilityUnsupported(self._capability)

    def stats(self) -> dict[str, Any]:
        self._unsupported()

    def integrity_check(self) -> str:
        self._unsupported()

    def journal_mode(self) -> str | None:
        self._unsupported()

    def backup_to(self, dst: Any, *, timeout_seconds: float = 10.0) -> bool:
        self._unsupported()

    def vacuum(self) -> int:
        self._unsupported()


class AtlasStorageHealth:
    """The handle's health source: the Atlas corruption latch plus repository availability."""

    def __init__(self, store: "AtlasSessionStore") -> None:
        self._store = store

    def report(self) -> StorageHealthReport:
        db_path = str(self._store.db_path)
        try:
            from atlas.engine.state.atlas_state_health import storage_corrupt_reason, storage_state

            state = StorageState.CORRUPT if storage_state(db_path) == StorageState.CORRUPT.value else StorageState.OK
            detail = storage_corrupt_reason(db_path)
        except Exception as exc:  # pragma: no cover - health must never fail the caller
            state, detail = StorageState.OK, f"health source unavailable: {type(exc).__name__}: {exc}"
        return StorageHealthReport(
            state=state,
            detail=detail,
            repositories=self._store.available_repositories(),
            db_path=db_path,
        )


def _read_generation_token(session_db: "SessionDB") -> str | None:
    """The store file's durable generation stamp, read through the handle (no write, no new connection)."""
    try:
        with session_db._read_ctx() as conn:
            row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (_GENERATION_KEY,)).fetchone()
        return str(row[0]) if row is not None and row[0] else None
    except Exception:
        return None


def _store_identity(session_db: "SessionDB") -> tuple[str, tuple[int, int] | None, str | None]:
    """``(resolved path key, recorded inode identity, durable generation token)`` for a live handle."""
    path_key = os.path.normcase(
        str(Path(session_db.db_path).expanduser().resolve(strict=False))
    )
    inode = getattr(session_db, "_db_file_identity", None)
    return path_key, inode, _read_generation_token(session_db)


class AtlasSessionStore:
    """One store handle over the Atlas ``SessionDB``, exposing the contract's named repositories."""

    def __init__(
        self,
        *,
        scope: StoreScope,
        session_db: "SessionDB",
        capabilities: PersistenceCapabilities,
        read_only: bool,
    ) -> None:
        self.scope = scope
        self.read_only = read_only
        self.capabilities = capabilities
        self._db = session_db
        self._closed = False
        self._identity = _store_identity(session_db)
        self.sessions: SessionRepository = AtlasSessionsRepository(session_db, self)
        self.messages: MessageRepository = AtlasMessagesRepository(session_db, self)
        self.search: SessionSearch = AtlasSessionSearchRepository(session_db, self)
        self.usage: UsageRepository = AtlasUsageRepository(session_db, self)
        self.lineage: LineageRepository = AtlasLineageRepository(session_db, self)
        self.admissions: AdmissionRepository = AtlasAdmissionsRepository(session_db, self)
        self.worker_executions: WorkerExecutionRepository = AtlasWorkerExecutionsRepository(session_db, self)
        self.maintenance: SessionMaintenance = AtlasMaintenanceRepository(session_db, self)
        self.admin: StoreAdmin = AtlasAdminRepository()
        self.health: StorageHealth = AtlasStorageHealth(self)
        self.aio = AwaitableStore(self)

    # ── Facts ─────────────────────────────────────────────────────────────

    @property
    def db_path(self) -> Path:
        """The resolved database file the concrete handle is actually serving."""
        return Path(self._db.db_path).expanduser().resolve(strict=False)

    @property
    def session_db(self) -> "SessionDB":
        """The concrete store behind the contract (integration and diagnostics)."""
        return self._db

    @property
    def closed(self) -> bool:
        """Whether this handle was closed."""
        return self._closed

    def available_repositories(self) -> tuple[str, ...]:
        """The names of the repositories this handle can genuinely serve.

        ``admissions`` and ``worker_executions`` appear only once the HPACK-11 mixins are wired
        into the concrete store class; ``admin`` appears only on a backend declaring
        ``physical_admin``.
        """
        available = ["sessions", "messages", "search", "usage", "lineage", "maintenance"]
        if all(callable(getattr(self._db, name, None)) for name in _ADMISSION_PROBES):
            available.insert(5, "admissions")
        if all(callable(getattr(self._db, name, None)) for name in _WORKER_PROBES):
            available.insert(6 if "admissions" in available else 5, "worker_executions")
        if self.capabilities.physical_admin:
            available.append("admin")
        return tuple(available)

    def serves_same_store(self, other: PersistenceStore) -> bool:
        """Whether ``other`` serves the same physical store as this handle.

        Two open handles over the same file (and the same recorded file identity) serve the
        same store even after either one wrote. The answer is False for another path, for a
        handle that was closed, and once the file was replaced under either handle (the older
        handle stays on the generation it opened).
        """
        if not isinstance(other, AtlasSessionStore):
            return False
        if self._closed or other._closed:
            return False
        if self._identity[0] != other._identity[0]:
            return False
        if self._db_file_replaced() or other._db_file_replaced():
            return False
        mine, theirs = self._identity[1], other._identity[1]
        if mine is not None and theirs is not None and mine != theirs:
            return False
        return self._identity[2] == other._identity[2]

    def recover_ledger(self, *, owner_epoch: int | None = None) -> tuple[int, int]:
        """Restart recovery for both ledgers: interrupted work becomes ``unknown``, never replayed.

        Returns ``(admissions_marked, executions_marked)``. The caller runs this once after
        opening a writable handle (and after :func:`atlas.engine.state.atlas_state_admissions.
        ensure_persistence_ledger_schema` created the tables); ``owner_epoch`` is the opening
        process's authority epoch, so its own live work is left untouched. An explicit
        resolution is still required to clear either barrier.
        """
        admissions = self.admissions.mark_unknown_admissions(owner_epoch=owner_epoch)
        executions = self.worker_executions.recover_unknown_worker_executions(owner_epoch=owner_epoch)
        return admissions, executions

    def _db_file_replaced(self) -> bool:
        try:
            return bool(self._db._db_file_was_replaced())
        except Exception:
            return True

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def close(self) -> None:
        """Close the underlying store handle; idempotent."""
        if self._closed:
            return
        self._closed = True
        self._db.close()

    def __enter__(self) -> "AtlasSessionStore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"AtlasSessionStore(scope={self.scope.name!r}, db_path={str(self.db_path)!r})"


class AtlasSessionBackend:
    """The Atlas persistence backend over the existing state database.

    ``session_db_factory`` is the integration seam: the controller (or a test) may pass a
    concrete store class that composes the HPACK-11 mixins; the default opens the existing
    ``SessionDB`` unchanged. No handle is opened until :meth:`open` is called, and closing the
    backend closes every handle it opened.
    """

    capabilities = ATLAS_SQLITE_CAPABILITIES

    def __init__(
        self,
        *,
        read_only: bool = False,
        session_db_factory: Callable[..., "SessionDB"] | None = None,
    ) -> None:
        self.read_only = read_only
        self._session_db_factory = session_db_factory
        self._stores: list[AtlasSessionStore] = []
        self._closed = False

    def open(self, scope: StoreScope) -> AtlasSessionStore:
        """Open (or connect to) the scope's store and return its contract handle."""
        if self._closed:
            raise BackendUnavailable("this persistence backend was closed")
        if not isinstance(scope, StoreScope):
            raise TypeError("scope must be a StoreScope")
        factory = self._session_db_factory
        if factory is None:
            from atlas.engine.state.atlas_state import SessionDB as factory  # lazy: no import cycle
        try:
            session_db = factory(scope.db_path, read_only=self.read_only)
        except PersistenceError:
            raise
        except BaseException as exc:
            translated = _translate_store_error(exc)
            if translated is exc:
                raise
            raise translated from exc
        store = AtlasSessionStore(
            scope=scope,
            session_db=session_db,
            capabilities=self.capabilities,
            read_only=self.read_only,
        )
        self._stores.append(store)
        return store

    def close(self) -> None:
        """Close every handle this backend opened; idempotent."""
        if self._closed:
            return
        self._closed = True
        for store in self._stores:
            try:
                store.close()
            except Exception:
                # Teardown is best-effort per handle; the remaining handles still close.
                continue
        self._stores.clear()

    def __enter__(self) -> "AtlasSessionBackend":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()