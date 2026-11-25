"""Atlas persistence contract boundary (HPACK-10 / HPACK-11).

The package gives application code a backend-neutral way to ask the existing Atlas session
store for durable work, without replacing ``SessionDB`` or creating a second database:

* :class:`StoreScope` names the one store a handle is bound to.
* :class:`PersistenceCapabilities` states what the backend can do.
* the exported error family is the only failure shape that crosses the boundary.
* repository protocols describe the verbs a store handle carries as named attributes.
* :class:`AtlasSessionBackend` adapts the concrete ``SessionDB`` to those contracts.

The durable admission ledger and the worker receipt ledger live in the same
``state.db``; ``ensure_persistence_ledger_schema`` is the single schema hook for them.
"""

from __future__ import annotations

from atlas.storage.backend import (
    ATLAS_SQLITE_CAPABILITIES,
    AtlasSessionBackend,
    AtlasSessionStore,
    AtlasStorageHealth,
    PersistenceBackend,
)
from atlas.storage.contracts import (
    AdmissionConflict,
    AdmissionRepository,
    AwaitableRepository,
    AwaitableStore,
    BackendUnavailable,
    CapabilityUnsupported,
    FenceStale,
    InvalidParams,
    LedgerNotFound,
    LineageRepository,
    MessageRepository,
    PersistenceCapabilities,
    PersistenceError,
    PersistenceStore,
    ProofRejected,
    SessionMaintenance,
    SessionRepository,
    SessionSearch,
    StaleFenceKind,
    StorageHealth,
    StorageHealthReport,
    StorageState,
    StoreAdmin,
    StoreReplaced,
    StoreScope,
    UnknownOutcomeBarrier,
    UsageRepository,
    WorkerExecutionRepository,
    canonical_store_key,
    resolve_store_path,
)

__all__ = [
    "ATLAS_SQLITE_CAPABILITIES",
    "AdmissionConflict",
    "AdmissionRepository",
    "AtlasSessionBackend",
    "AtlasSessionStore",
    "AtlasStorageHealth",
    "AwaitableRepository",
    "AwaitableStore",
    "BackendUnavailable",
    "CapabilityUnsupported",
    "FenceStale",
    "InvalidParams",
    "LedgerNotFound",
    "LineageRepository",
    "MessageRepository",
    "PersistenceBackend",
    "PersistenceCapabilities",
    "PersistenceError",
    "PersistenceStore",
    "ProofRejected",
    "SessionMaintenance",
    "SessionRepository",
    "SessionSearch",
    "StaleFenceKind",
    "StorageHealth",
    "StorageHealthReport",
    "StorageState",
    "StoreAdmin",
    "StoreReplaced",
    "StoreScope",
    "UnknownOutcomeBarrier",
    "UsageRepository",
    "WorkerExecutionRepository",
    "canonical_store_key",
    "resolve_store_path",
]