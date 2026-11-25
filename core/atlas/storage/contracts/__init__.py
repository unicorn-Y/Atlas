"""Backend-neutral persistence contracts for Atlas.

This package defines what application code is allowed to ask persistence to do: the store
scope, an error taxonomy, capability declarations, health reporting, an awaitable facade, and
the repository protocols one store handle carries. It never imports a database driver or the
concrete ``SessionDB``; the adapter in :mod:`atlas.storage.backend` implements these contracts
over the existing Atlas state store.
"""

from __future__ import annotations

from atlas.storage.contracts.aio import AwaitableRepository, AwaitableStore
from atlas.storage.contracts.capabilities import PersistenceCapabilities
from atlas.storage.contracts.context import StoreScope, canonical_store_key, resolve_store_path
from atlas.storage.contracts.errors import (
    AdmissionConflict,
    BackendUnavailable,
    CapabilityUnsupported,
    FenceStale,
    InvalidParams,
    LedgerNotFound,
    PersistenceError,
    ProofRejected,
    StaleFenceKind,
    StoreReplaced,
    UnknownOutcomeBarrier,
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

__all__ = [
    "AdmissionConflict",
    "AdmissionRepository",
    "AwaitableRepository",
    "AwaitableStore",
    "BackendUnavailable",
    "CapabilityUnsupported",
    "FenceStale",
    "InvalidParams",
    "LedgerNotFound",
    "LineageRepository",
    "MessageRepository",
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