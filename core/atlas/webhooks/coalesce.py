"""Per-entity webhook coalescing (HPACK-23 / E-20).

Five rapid pushes to one pull request each carry a fresh delivery id, so the
delivery ledger cannot suppress them and every event would wake an agent run.
:class:`WebhookCoalescer` groups events by a payload-derived key (provider +
event + a configured payload path) and keeps only the **latest** event per
group: the quiet window restarts on each arrival, and ``max_wait`` measured from
the group's *first* event bounds the wait so a steady stream cannot starve
dispatch.  Superseded delivery ids/events travel with the batch so the run
receipt can say exactly what was folded away.

Pure logic, no I/O and no asyncio: the automation trigger wires it with
``submit(item, now)`` + ``drain_due(now)`` (see the §5 patch in the report).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

DEFAULT_QUIET_WINDOW_SECONDS = 2.0
DEFAULT_MAX_WAIT_SECONDS = 20.0
DEFAULT_MAX_GROUPS = 512
_MISSING = object()

#: First resolving payload path per provider (``repository.full_name`` etc.).
DEFAULT_KEY_PATHS: dict[str, tuple[str, ...]] = {
    "github": ("repository.full_name",),
    "gitlab": ("project.path_with_namespace", "project.id"),
    "linear": ("data.id", "data.identifier"),
    "generic": ("id", "entity_id", "data.id"),
}
_FALLBACK_KEY_PATHS = ("id", "entity_id", "data.id")


@dataclass(slots=True)
class CoalescedItem:
    """One authenticated delivery offered to the coalescer."""

    provider: str
    event: str
    delivery_id: str
    payload: dict[str, Any]
    received_at: float
    prompt: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def group_fields(self) -> tuple[str, str]:
        return (str(self.provider), str(self.event))


@dataclass(frozen=True, slots=True)
class SubmitOutcome:
    """``pending`` (buffered) or ``emit_now`` (dispatch this batch immediately)."""

    disposition: str
    key: str | None = None
    reason: str = ""
    batch: "CoalescedBatch | None" = None

    @property
    def pending(self) -> bool:
        return self.disposition == "pending"


@dataclass(frozen=True, slots=True)
class CoalescedBatch:
    """Latest event of a group plus the ids/events it superseded."""

    key: str
    provider: str
    event: str
    delivery_id: str
    payload: dict[str, Any]
    superseded_delivery_ids: tuple[str, ...] = ()
    superseded_events: tuple[str, ...] = ()
    first_at: float = 0.0
    last_at: float = 0.0
    count: int = 1
    prompt: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def receipt_note(self) -> str:
        """Human-readable supersession note for a run receipt."""
        if self.count <= 1:
            return ""
        superseded = ", ".join(self.superseded_delivery_ids) or "(none)"
        return (
            f"Webhook coalesced {self.count} events for {self.key}; the newest "
            f"({self.delivery_id}) is used and {superseded} were superseded."
        )

    def to_receipt(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "event": self.event,
            "key": self.key,
            "delivery_id": self.delivery_id,
            "count": self.count,
            "superseded_delivery_ids": list(self.superseded_delivery_ids),
            "superseded_events": list(self.superseded_events),
            "note": self.receipt_note(),
        }


@dataclass(slots=True)
class _PendingGroup:
    key: str
    item: CoalescedItem
    first_at: float
    last_at: float
    count: int = 1
    superseded_delivery_ids: list[str] = field(default_factory=list)
    superseded_events: list[str] = field(default_factory=list)
    ready_at: float = 0.0

    def batch(self) -> CoalescedBatch:
        return CoalescedBatch(
            key=self.key,
            provider=str(self.item.provider),
            event=str(self.item.event),
            delivery_id=str(self.item.delivery_id),
            payload=dict(self.item.payload or {}),
            superseded_delivery_ids=tuple(self.superseded_delivery_ids),
            superseded_events=tuple(self.superseded_events),
            first_at=self.first_at,
            last_at=self.last_at,
            count=self.count,
            prompt=self.item.prompt,
            metadata=dict(self.item.metadata or {}),
        )


def _lookup(payload: Any, path: str) -> Any:
    current = payload
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(current, Mapping):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, (list, tuple)):
            if not part.isdigit() or int(part) >= len(current):
                return _MISSING
            current = current[int(part)]
        else:
            return _MISSING
    return current


class WebhookCoalescer:
    """Quiet-window + ``max_wait`` latest-wins group coalescer."""

    def __init__(
        self,
        *,
        quiet_window_seconds: float = DEFAULT_QUIET_WINDOW_SECONDS,
        max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
        key_paths: Mapping[str, str | tuple[str, ...]] | None = None,
        max_groups: int = DEFAULT_MAX_GROUPS,
    ) -> None:
        self.quiet_window_seconds = max(0.0, float(quiet_window_seconds))
        self.max_wait_seconds = max(self.quiet_window_seconds, float(max_wait_seconds))
        self.max_groups = max(1, int(max_groups))
        self._key_paths: dict[str, tuple[str, ...]] = {}
        for provider, paths in (key_paths or {}).items():
            if isinstance(paths, str):
                self._key_paths[str(provider)] = (paths,)
            else:
                self._key_paths[str(provider)] = tuple(paths)
        self._pending: dict[str, _PendingGroup] = {}
        self._forced: list[CoalescedBatch] = []

    # -- keys -------------------------------------------------------------------

    def resolve_key(self, item: CoalescedItem) -> str | None:
        """``provider|event|rendered`` or None when no path resolves.

        An unresolved key must dispatch immediately: unrelated entities must
        never collapse into one shared group.
        """
        provider = str(item.provider)
        paths = self._key_paths.get(provider) or DEFAULT_KEY_PATHS.get(
            provider, _FALLBACK_KEY_PATHS)
        for path in paths:
            value = _lookup(item.payload, path)
            if value is not _MISSING and value not in (None, ""):
                return f"{provider}|{item.event}|{value}"
        return None

    # -- ingestion --------------------------------------------------------------

    def submit(self, item: CoalescedItem, now: float) -> SubmitOutcome:
        key = self.resolve_key(item)
        if key is None:
            return SubmitOutcome("emit_now", None, "key_unresolved")
        current = float(now)
        existing = self._pending.get(key)
        first_at = existing.first_at if existing is not None else current
        count = existing.count + 1 if existing is not None else 1
        superseded_ids = list(existing.superseded_delivery_ids) if existing else []
        superseded_events = list(existing.superseded_events) if existing else []
        if existing is not None:
            superseded_ids.extend([existing.item.delivery_id] + existing.superseded_delivery_ids)
            superseded_events.extend([existing.item.event] + existing.superseded_events)
            superseded_ids = superseded_ids[: self.max_groups]
            superseded_events = superseded_events[: self.max_groups]
        deadline = min(current + self.quiet_window_seconds,
                       first_at + self.max_wait_seconds)
        group = _PendingGroup(
            key=key,
            item=item,
            first_at=first_at,
            last_at=current,
            count=count,
            superseded_delivery_ids=superseded_ids,
            superseded_events=superseded_events,
            ready_at=deadline,
        )
        self._pending[key] = group
        if len(self._pending) > self.max_groups:
            oldest_key = min(self._pending, key=lambda name: self._pending[name].first_at)
            self._forced.append(self._pending.pop(oldest_key).batch())
        if current >= deadline:
            self._pending.pop(key, None)
            return SubmitOutcome("emit_now", key, "max_wait_reached", group.batch())
        return SubmitOutcome("pending", key, "quiet_window")

    # -- draining ---------------------------------------------------------------

    def drain_due(self, now: float) -> list[CoalescedBatch]:
        current = float(now)
        batches = self._forced
        self._forced = []
        for key in list(self._pending):
            group = self._pending.get(key)
            if group is not None and current >= group.ready_at:
                self._pending.pop(key, None)
                batches.append(group.batch())
        batches.sort(key=lambda batch: batch.first_at)
        return batches

    def flush(self) -> list[CoalescedBatch]:
        batches = self._forced + [group.batch() for group in self._pending.values()]
        self._forced = []
        self._pending = {}
        batches.sort(key=lambda batch: batch.first_at)
        return batches

    def pending_groups(self) -> list[str]:
        return list(self._pending)

    def pending_count(self) -> int:
        return len(self._pending)

    def next_due_at(self, now: float | None = None) -> float | None:
        del now
        if not self._pending:
            return None
        return min(group.ready_at for group in self._pending.values())

    def next_delay(self, now: float) -> float:
        due = self.next_due_at(now)
        return 0.0 if due is None else max(0.0, due - float(now))


def coalesce_item(
    *,
    provider: str,
    event: str,
    delivery_id: str,
    payload: dict[str, Any],
    received_at: float,
    prompt: str = "",
    metadata: dict[str, Any] | None = None,
) -> CoalescedItem:
    """Convenience constructor from a :class:`WebhookDelivery`-shaped source."""
    return CoalescedItem(
        provider=str(provider),
        event=str(event),
        delivery_id=str(delivery_id),
        payload=dict(payload or {}),
        received_at=float(received_at),
        prompt=str(prompt),
        metadata=dict(metadata or {}),
    )


__all__ = [
    "CoalescedBatch",
    "CoalescedItem",
    "DEFAULT_KEY_PATHS",
    "DEFAULT_MAX_GROUPS",
    "DEFAULT_MAX_WAIT_SECONDS",
    "DEFAULT_QUIET_WINDOW_SECONDS",
    "SubmitOutcome",
    "WebhookCoalescer",
    "coalesce_item",
]