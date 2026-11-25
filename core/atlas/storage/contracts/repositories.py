"""Repository protocols a store handle carries as named attributes.

These are the Atlas-owned repository contracts: each names a subset of the store's durable
verbs, with the plain synchronous signatures the Atlas ``SessionDB`` implementation already
provides (records are mapping rows, as the Atlas state layer returns them). The store handle
carries one named attribute per repository; no verb takes a scope, because the handle is
already bound to one store through its :class:`~atlas.storage.contracts.context.StoreScope`.

Only repositories Atlas can genuinely back today are declared here. ``admin`` is declared as
a protocol but answered with ``CapabilityUnsupported`` on the current backend: the physical
admin module is a later capability pack (``PersistenceCapabilities.physical_admin`` is
declared False for that reason).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from atlas.storage.contracts.health import StorageHealth

if TYPE_CHECKING:  # pragma: no cover - import for type checkers only
    from atlas.storage.contracts.aio import AwaitableStore
    from atlas.storage.contracts.capabilities import PersistenceCapabilities
    from atlas.storage.contracts.context import StoreScope

__all__ = [
    "AdmissionRepository",
    "LineageRepository",
    "MessageRepository",
    "PersistenceStore",
    "SessionMaintenance",
    "SessionRepository",
    "SessionSearch",
    "StoreAdmin",
    "UsageRepository",
    "WorkerExecutionRepository",
]


@runtime_checkable
class SessionRepository(Protocol):
    """Session rows: creation, reads, lifecycle, listing and counts."""

    def create_session(self, session_id: str, source: str, **kwargs: Any) -> str:
        """Create or update the session row and return its id."""
        ...

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """The stored session row, or ``None`` when absent."""
        ...

    def end_session(self, session_id: str, end_reason: str) -> None:
        """End the session, recording the reason."""
        ...

    def list_sessions(
        self, source: str | Sequence[str] | None = None, limit: int = 20, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Session rows most-recently-active first."""
        ...

    def session_count(self) -> int:
        """How many session rows the store holds."""
        ...


@runtime_checkable
class MessageRepository(Protocol):
    """Transcript rows of one session."""

    def append_message(
        self, session_id: str, role: str, content: str | None = None, **kwargs: Any
    ) -> int:
        """Append one message and return its row id."""
        ...

    def get_messages(self, session_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        """The session's messages in insertion order."""
        ...

    def latest_message_row_id(
        self, session_id: str, role: str = "user", offset: int = 0, **kwargs: Any
    ) -> int | None:
        """The newest row id of the given role, or ``None``."""
        ...


@runtime_checkable
class SessionSearch(Protocol):
    """Full-text and substring search over stored messages."""

    def search_messages(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Search matches, with the same filters and paging the state layer supports."""
        ...


@runtime_checkable
class UsageRepository(Protocol):
    """Token and cost accounting attached to sessions."""

    def update_token_counts(self, session_id: str, **kwargs: Any) -> None:
        """Apply one usage report to the session's counters and route."""
        ...

    def usage_totals(self, **kwargs: Any) -> dict[str, float]:
        """Aggregate usage across sessions."""
        ...

    def auxiliary_usage_by_task(self, session_id: str) -> dict[str, dict[str, float]]:
        """Per-task auxiliary usage for the session."""
        ...


@runtime_checkable
class LineageRepository(Protocol):
    """The compression/delegation lineage of a conversation."""

    def conversation_root(self, session_id: str) -> str:
        """The stable root id of the session's conversation."""
        ...

    def lineage(self, session_id: str) -> list[str]:
        """The session ids from root to tip."""
        ...


@runtime_checkable
class AdmissionRepository(Protocol):
    """The durable admission ledger of the handle's store (HPACK-11).

    Statuses are ``queued``, ``started``, ``unknown`` and ``terminal``; intents are
    ``queue``, ``steer`` and ``redirect``. Every write verb is one transaction and refuses
    stale authority fences with ``FenceStale``. A started admission whose settlement is lost
    becomes ``unknown`` on recovery and blocks later work until explicitly resolved.
    """

    def admit(
        self,
        *,
        principal_id: str,
        session_id: str,
        request_id: str,
        payload: Mapping[str, Any],
        owner_epoch: int,
        intent: str = "queue",
        lineage: Sequence[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Admit one input; the bool is ``created``.

        The digest covers the target, the intent and the payload. Re-admitting the same
        ``(principal, session, request)`` with the same digest returns the existing row
        (``created`` False); the same identity with a different digest raises
        ``AdmissionConflict``.
        """
        ...

    def claim_admission(self, admission_id: str, owner_epoch: int, generation: int) -> dict[str, Any]:
        """Start the FIFO head of its session's queue at ``generation + 1``.

        ``generation`` is the session generation the caller observed (see
        :meth:`runtime_generation`). The verb refuses FIFO head violations with
        ``AdmissionConflict``, an ``unknown`` barrier with ``UnknownOutcomeBarrier``, and a
        stale generation with ``FenceStale``.
        """
        ...

    def settle_admission(
        self,
        admission_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        """Settle a started admission as terminal.

        An exact replay (already terminal with the same outcome) returns the row unchanged.
        Optional fences must match the row, and the row must still be its session's current
        generation, else ``FenceStale`` is raised.
        """
        ...

    def cancel_admission(self, admission_id: str, *, owner_epoch: int | None = None) -> dict[str, Any]:
        """Cancel a still-queued admission; a terminal row is returned unchanged."""
        ...

    def mark_unknown_admissions(self, *, owner_epoch: int | None = None) -> int:
        """Recovery: mark started admissions without a settlement ``unknown``; returns how many.

        With an ``owner_epoch`` the caller's own live claims are left untouched and only
        foreign-epoch started rows are marked.
        """
        ...

    def resolve_unknown_admission(
        self, admission_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        """The explicit resolution of an ``unknown`` admission; never a blind replay.

        ``outcome="requeued"`` puts the row back at its original FIFO position as ``queued``
        under ``epoch``; any terminal outcome settles it. A generation other than the row's
        raises ``FenceStale``.
        """
        ...

    def list_admissions(
        self,
        session_id: str | None = None,
        *,
        pending_only: bool = False,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Admission rows in ``seq`` order, optionally scoped to one session, pending rows, or a status."""
        ...

    def admission_status(self, admission_id: str) -> dict[str, Any] | None:
        """The admission row, or ``None`` when absent."""
        ...

    def runtime_generation(self, session_id: str) -> int:
        """The session's current runtime generation (0 before the first claim)."""
        ...


@runtime_checkable
class WorkerExecutionRepository(Protocol):
    """Worker executions and their receipt stream (HPACK-11)."""

    def register_worker_execution(
        self,
        *,
        execution_id: str,
        session_id: str,
        kind: str,
        owner_epoch: int,
        generation: int,
        adoption_secret: str,
    ) -> dict[str, Any]:
        """Register an execution; an exact re-register returns the row, any digest mismatch conflicts."""
        ...

    def start_worker_execution(
        self, *, execution_id: str, owner_epoch: int, generation: int
    ) -> dict[str, Any]:
        """Move a registered execution to ``running`` under the given fences."""
        ...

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
        """Commit one sequenced receipt and its domain write in the same transaction.

        ``write_fn(conn)`` runs in the receipt's transaction and must not commit. An exact
        duplicate ``(sequence, digest)`` returns the stored result without running
        ``write_fn`` again; a gap or out-of-order sequence is refused, as is a different
        digest at a committed sequence. The optional ``session_id``/``owner_epoch``/
        ``generation`` fences are enforced before the replay read: a stale owner can neither
        append nor replay a receipt.
        """
        ...

    def settle_worker_execution(
        self,
        execution_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        """Settle a running or unknown execution as terminal with its outcome.

        An ``unknown`` execution requires both fences to be supplied (and matching), because
        clearing a recovery verdict needs explicit authority.
        """
        ...

    def recover_unknown_worker_executions(self, *, owner_epoch: int | None = None) -> int:
        """Recovery: mark running executions ``unknown``; returns how many."""
        ...

    def resolve_unknown_worker_execution(
        self, execution_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        """The explicit resolution of an ``unknown`` execution; a blind replay is refused."""
        ...

    def adopt_worker_execution(
        self,
        *,
        execution_id: str,
        session_id: str,
        generation: int,
        adoption_secret: str,
        owner_epoch: int,
    ) -> dict[str, Any]:
        """Re-own an execution on proof of its adoption secret, under a newer epoch."""
        ...

    def list_worker_executions(
        self, session_id: str | None = None, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        """Execution rows, optionally scoped to a session and status."""
        ...

    def worker_execution_status(self, execution_id: str) -> dict[str, Any] | None:
        """The execution row, or ``None`` when absent."""
        ...

    def worker_receipts(self, execution_id: str) -> list[dict[str, Any]]:
        """The execution's committed receipts in sequence order, results decoded."""
        ...


@runtime_checkable
class SessionMaintenance(Protocol):
    """Store maintenance verbs that already exist on the Atlas session store."""

    def flush_token_counts(self, timeout: float = 5.0) -> bool:
        """Flush queued usage deltas; whether the queue drained."""
        ...

    def optimize_fts_storage(self, **kwargs: Any) -> dict[str, Any]:
        """Repair the search index storage, reporting progress through ``progress_cb``."""
        ...


@runtime_checkable
class StoreAdmin(Protocol):
    """The physical admin capability (file-level operations).

    Declared for the contract, but the current Atlas backend does not offer it:
    ``PersistenceCapabilities.physical_admin`` is False and every verb answers
    ``CapabilityUnsupported``. The admin module is a later capability pack.
    """

    def stats(self) -> dict[str, Any]:
        """Row counts and file facts of the store."""
        ...

    def integrity_check(self) -> str:
        """The integrity check's answer, ``"ok"`` for a sound file."""
        ...

    def journal_mode(self) -> str | None:
        """The store's journal mode on disk."""
        ...

    def backup_to(self, dst: Any, *, timeout_seconds: float = 10.0) -> bool:
        """Write a consistent copy of the store to ``dst``."""
        ...

    def vacuum(self) -> int:
        """Rewrite the file to reclaim free pages."""
        ...


@runtime_checkable
class PersistenceStore(Protocol):
    """One store handle bound to one scope: its repositories as named attributes beside these facts."""

    scope: StoreScope
    read_only: bool
    capabilities: PersistenceCapabilities
    aio: AwaitableStore
    health: StorageHealth
    sessions: SessionRepository
    messages: MessageRepository
    search: SessionSearch
    usage: UsageRepository
    lineage: LineageRepository
    admissions: AdmissionRepository
    worker_executions: WorkerExecutionRepository
    maintenance: SessionMaintenance
    admin: StoreAdmin

    def serves_same_store(self, other: PersistenceStore) -> bool:
        """Whether ``other`` serves the same store as this handle, the same physical file included.

        False for another store, and once the file was replaced under one of the two handles.
        """
        ...