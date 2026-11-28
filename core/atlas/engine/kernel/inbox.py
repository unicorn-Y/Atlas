"""Durable, ordered next-turn and next-step message inbox for an agent session."""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

InboxLane = Literal["next-turn", "next-step"]

INBOX_LANES: tuple[InboxLane, ...] = ("next-turn", "next-step")

#: Upper bound for content accepted by the mutation surface. Enqueue has no
#: historical cap; mutations reuse the 100k task-content ceiling the cluster
#: task-start route applies so a single edit cannot persist an unbounded row.
MAX_INBOX_CONTENT_CHARS = 100_000

#: Event ids are generated as ``uuid.uuid4().hex``; the journal is append-only,
#: so the validator admits a slightly wider printable alphabet but bounds length.
_MAX_EVENT_ID_CHARS = 128
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class InboxValidationError(ValueError):
    """The caller supplied an invalid lane, event id, content or reorder anchor."""


class InboxMutationConflictError(ValueError):
    """The item moved under the caller: it started, vanished, or the order is stale."""


class InboxItemStartedError(InboxMutationConflictError):
    """The item crossed the durable start boundary and can no longer be mutated."""


class InboxLaneMismatchError(InboxMutationConflictError):
    """The event id exists in another lane than the one the caller named."""


class InboxItemNotFoundError(LookupError):
    """A referenced item (usually a reorder anchor) is not queued."""


def _validate_lane(lane: object, *, optional: bool = False) -> InboxLane | None:
    if lane is None and optional:
        return None
    if lane not in INBOX_LANES:
        raise InboxValidationError("lane must be 'next-turn' or 'next-step'")
    return lane  # type: ignore[return-value]


def _validate_event_id(event_id: object) -> str:
    value = str(event_id or "").strip()
    if not value or len(value) > _MAX_EVENT_ID_CHARS or not _EVENT_ID_RE.match(value):
        raise InboxValidationError(
            "inbox event id must be 1-128 characters of letters, digits, "
            "'.', '_', ':' or '-'"
        )
    return value


def _normalize_content(content: object) -> str:
    value = str(content or "").strip()
    if not value:
        raise InboxValidationError("inbox content must not be empty")
    if len(value) > MAX_INBOX_CONTENT_CHARS:
        raise InboxValidationError(
            f"inbox content must be at most {MAX_INBOX_CONTENT_CHARS} characters"
        )
    return value


@dataclass(frozen=True, slots=True)
class InboxItem:
    event_id: str
    lane: InboxLane
    content: str
    seq: int = 0
    started_run_id: str | None = None
    request_id: str | None = None


class DurableInbox:
    """Append-only session inbox; injecting an item never wakes an active run."""

    def __init__(self, home: str | Path, session_id: str) -> None:
        self.home = Path(home)
        self.session_id = str(session_id)
        self._pending: dict[InboxLane, list[InboxItem]] = {
            "next-turn": [], "next-step": [],
        }
        self._receipts: dict[str, InboxItem] = {}
        self._lock = asyncio.Lock()
        self._restored = False
        self._restore_cursor = 0
        self._current_turn_event_id: str | None = None

    def set_current_turn_event(self, event_id: str | None) -> None:
        """Mark an item already supplied as the run's user message, avoiding a second projection."""
        self._current_turn_event_id = str(event_id) if event_id else None

    def _locate(
        self, event_id: str, lane: InboxLane | None,
    ) -> tuple[list[InboxItem], int, InboxItem] | None:
        """Find a queued item under the lock; another lane's id is an error."""
        lanes = (lane,) if lane is not None else INBOX_LANES
        for key in lanes:
            items = self._pending[key]
            index = next(
                (index for index, item in enumerate(items) if item.event_id == event_id),
                None,
            )
            if index is not None:
                return items, index, items[index]
        if lane is not None:
            for key in INBOX_LANES:
                if key == lane:
                    continue
                if any(item.event_id == event_id for item in self._pending[key]):
                    raise InboxLaneMismatchError(
                        f"inbox item {event_id} belongs to lane {key!r}, not {lane!r}"
                    )
        return None

    def _apply_edit(
        self, lane: InboxLane, event_id: str, content: str, request_id: str | None,
    ) -> None:
        items = self._pending[lane]
        index = next(
            (index for index, item in enumerate(items) if item.event_id == event_id),
            None,
        )
        if index is None:
            return
        updated = replace(items[index], content=content)
        items[index] = updated
        # The receipt tracks the request's current payload, matching the
        # durable dedup scan, so replaying the edited content is idempotent.
        receipt_id = request_id or updated.request_id
        if receipt_id and self._receipts.get(receipt_id, updated).event_id == event_id:
            self._receipts[receipt_id] = updated

    def _apply_order(self, lane: InboxLane, ordered_ids: list[object]) -> None:
        items = self._pending[lane]
        by_id = {item.event_id: item for item in items}
        reordered: list[InboxItem] = []
        for raw in ordered_ids:
            if not isinstance(raw, str):
                continue
            item = by_id.pop(raw, None)
            if item is not None:
                reordered.append(item)
        # Items enqueued after the order snapshot keep their relative tail
        # order instead of being dropped by a stale full-order event.
        reordered.extend(item for item in items if item.event_id in by_id)
        items[:] = reordered

    async def restore(self) -> None:
        """Restore once, then incrementally apply inbox lifecycle events from other processes."""
        async with self._lock:
            if not self._restored:
                self._pending = {"next-turn": [], "next-step": []}
                self._receipts = {}
                self._restore_cursor = 0
            from atlas.engine.session_sync import read_session_inbox_events

            cursor = self._restore_cursor
            while True:
                page, next_cursor = await asyncio.to_thread(
                    read_session_inbox_events, self.home, self.session_id,
                    after_seq=cursor, limit=1000,
                )
                for event in page:
                    kind = str(event.get("event_type") or "")
                    payload = event.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    event_id = str(payload.get("event_id") or "")
                    if not event_id:
                        continue
                    if kind == "inbox.enqueued":
                        lane, content = payload.get("lane"), payload.get("content")
                        if lane not in self._pending or not isinstance(content, str):
                            continue
                        request_id = str(payload.get("request_id") or "").strip() or None
                        item = InboxItem(
                            event_id, lane, content, int(event.get("seq") or 0),
                            request_id=request_id,
                        )
                        items = self._pending[lane]
                        existing_index = next(
                            (index for index, existing in enumerate(items)
                             if existing.event_id == event_id), None,
                        )
                        if existing_index is None:
                            items.append(item)
                        else:
                            items[existing_index] = item
                        if request_id:
                            previous = self._receipts.get(request_id)
                            if previous is not None and (
                                previous.lane != item.lane or previous.content != item.content
                            ):
                                raise RuntimeError("persisted inbox request id has conflicting payloads")
                            self._receipts.setdefault(request_id, item)
                    elif kind == "inbox.started":
                        run_id = str(payload.get("run_id") or "").strip()
                        if run_id:
                            for items in self._pending.values():
                                index = next(
                                    (index for index, existing in enumerate(items)
                                     if existing.event_id == event_id), None,
                                )
                                if index is not None:
                                    items[index] = replace(items[index], started_run_id=run_id)
                                    break
                    elif kind == "inbox.edited":
                        lane, content = payload.get("lane"), payload.get("content")
                        if lane in self._pending and isinstance(content, str):
                            request_id = str(payload.get("request_id") or "").strip() or None
                            self._apply_edit(lane, event_id, content, request_id)
                    elif kind == "inbox.reordered":
                        lane, ordered = payload.get("lane"), payload.get("ordered_ids")
                        if lane in self._pending and isinstance(ordered, list):
                            self._apply_order(lane, ordered)
                    elif kind in {"inbox.consumed", "inbox.cancelled"}:
                        for items in self._pending.values():
                            items[:] = [item for item in items if item.event_id != event_id]

                cursor = max(cursor, next_cursor)
                self._restore_cursor = cursor
                if len(page) < 1000:
                    break
            self._restored = True

    async def inject(self, content: str, *, lane: InboxLane = "next-step",
                     request_id: str | None = None) -> str:
        """Durably enqueue content for a later boundary without interrupting a run."""
        event_id, _created = await self.inject_with_receipt(
            content, lane=lane, request_id=request_id,
        )
        return event_id

    async def inject_with_receipt(self, content: str, *, lane: InboxLane = "next-step",
                                  request_id: str | None = None) -> tuple[str, bool]:
        """Return the stable receipt and whether this call appended a new item."""
        value = str(content or "").strip()
        if lane not in self._pending:
            raise ValueError("lane must be 'next-turn' or 'next-step'")
        if not value:
            raise ValueError("inbox content must not be empty")
        request_key = str(request_id or "").strip()
        if request_id is not None and not request_key:
            raise ValueError("request id must not be empty")
        if len(request_key) > 256:
            raise ValueError("request id must be at most 256 characters")
        await self.restore()
        refresh_after_duplicate = False
        async with self._lock:
            if request_key:
                existing = self._receipts.get(request_key)
                if existing is not None:
                    if existing.lane != lane or existing.content != value:
                        raise ValueError("request id was already used with a different payload")
                    return existing.event_id, False

            candidate_event_id = uuid.uuid4().hex
            from atlas.engine.session_sync import append_inbox_enqueue_with_receipt

            payload = {"event_id": candidate_event_id, "lane": lane, "content": value}
            if request_key:
                payload["request_id"] = request_key
            event_id, seq, created = await asyncio.to_thread(
                append_inbox_enqueue_with_receipt,
                self.home, self.session_id, payload,
            )
            if created:
                item = InboxItem(event_id, lane, value, seq, request_id=request_key or None)
                self._pending[lane].append(item)
                if request_key:
                    self._receipts[request_key] = item
            else:
                # Another inbox instance may have committed this event while our
                # local restore snapshot was stale. Refresh after releasing the
                # lock so this instance can also drain the durable pending item.
                self._restored = False
                refresh_after_duplicate = True
        if refresh_after_duplicate:
            await self.restore()
        return event_id, created

    async def mark_started(self, event_id: str, *, lane: InboxLane, run_id: str) -> bool:
        """Persist the worker run identity before execution; claimed items are not replayed."""
        if lane not in self._pending:
            raise ValueError("lane must be 'next-turn' or 'next-step'")
        run_key = str(run_id or "").strip()
        if not run_key or len(run_key) > 256:
            raise ValueError("run id must be non-empty and at most 256 characters")
        await self.restore()
        refresh_snapshot = False
        async with self._lock:
            items = self._pending[lane]
            index = next((i for i, item in enumerate(items)
                          if item.event_id == str(event_id)), None)
            if index is None:
                return False
            item = items[index]
            if item.started_run_id is not None:
                return item.started_run_id == run_key
            from atlas.engine.session_sync import claim_inbox_start

            _seq, owner_run_id, claimed = await asyncio.to_thread(
                claim_inbox_start, self.home, self.session_id,
                event_id=item.event_id, lane=item.lane, run_id=run_key,
                request_id=item.request_id,
            )
            if owner_run_id is not None:
                items[index] = replace(item, started_run_id=owner_run_id)
            else:
                self._restored = False
                refresh_snapshot = True
        if refresh_snapshot:
            await self.restore()
        return claimed

    async def take(self, lane: InboxLane) -> InboxItem | None:
        """Consume the oldest item in one lane and append its consumed marker."""
        item = await self.peek(lane)
        if item is None:
            return None
        await self.ack(item.event_id, lane=lane)
        return item

    async def peek(self, lane: InboxLane) -> InboxItem | None:
        """Read the oldest item without consuming it; safe across interrupted calls."""
        if lane not in self._pending:
            raise ValueError("lane must be 'next-turn' or 'next-step'")
        await self.restore()
        async with self._lock:
            item = self._pending[lane][0] if self._pending[lane] else None
            if (lane == "next-turn" and item is not None
                    and item.event_id == self._current_turn_event_id):
                return None
            return item

    async def ack(self, event_id: str, *, lane: InboxLane) -> bool:
        """Append a consumed marker after the item was included in a model request."""
        if lane not in self._pending:
            raise ValueError("lane must be 'next-turn' or 'next-step'")
        await self.restore()
        async with self._lock:
            item = next((item for item in self._pending[lane]
                         if item.event_id == str(event_id)), None)
            if item is None:
                return False
            from atlas.engine.session_sync import append_session_event

            await asyncio.to_thread(
                append_session_event, self.home, self.session_id, "inbox.consumed",
                {"event_id": item.event_id, "lane": item.lane,
                 "request_id": item.request_id},
            )
            self._pending[lane].remove(item)
            return True

    async def cancel(self, event_id: str, *, lane: InboxLane) -> bool:
        """Cancel a queued item only while it has not crossed the durable start boundary."""
        if lane not in self._pending:
            raise ValueError("lane must be 'next-turn' or 'next-step'")
        await self.restore()
        refresh_snapshot = False
        async with self._lock:
            items = self._pending[lane]
            index = next((i for i, item in enumerate(items)
                          if item.event_id == str(event_id)), None)
            item = items[index] if index is not None else None
            if item is None or item.started_run_id is not None:
                return False
            from atlas.engine.session_sync import cancel_inbox_if_unstarted

            cancelled = await asyncio.to_thread(
                cancel_inbox_if_unstarted, self.home, self.session_id,
                event_id=item.event_id, lane=item.lane, request_id=item.request_id,
            )
            if cancelled:
                items.pop(index)
            else:
                self._restored = False
                refresh_snapshot = True
        if refresh_snapshot:
            await self.restore()
        return cancelled

    def _anchor_index(
        self, items: list[InboxItem], anchor: str, lane: InboxLane,
    ) -> int:
        index = next(
            (index for index, item in enumerate(items) if item.event_id == anchor),
            None,
        )
        if index is not None:
            return index
        for other in INBOX_LANES:
            if other == lane:
                continue
            if any(item.event_id == anchor for item in self._pending[other]):
                raise InboxLaneMismatchError(
                    f"inbox anchor {anchor} belongs to lane {other!r}, not {lane!r}"
                )
        raise InboxItemNotFoundError(f"inbox anchor {anchor} is not queued")

    async def list_items(self, lane: InboxLane | None = None) -> list[InboxItem]:
        """Return a read-only snapshot; ``lane=None`` returns both lanes in order."""
        lane_key = _validate_lane(lane, optional=True)
        await self.restore()
        async with self._lock:
            if lane_key is not None:
                return list(self._pending[lane_key])
            return [item for key in INBOX_LANES for item in self._pending[key]]

    async def edit(
        self, event_id: str, content: str, *, lane: InboxLane | None = None,
    ) -> InboxItem | None:
        """Replace a queued item's content; ``None`` when the id is not queued.

        Only unstarted items are mutable, a named lane that does not own the
        item raises :class:`InboxLaneMismatchError`, and the edit is persisted
        as ``inbox.edited`` before the local snapshot changes.
        """
        event_key = _validate_event_id(event_id)
        value = _normalize_content(content)
        lane_key = _validate_lane(lane, optional=True)
        await self.restore()
        from atlas.engine.session_sync import edit_inbox_if_unstarted

        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                return None
            items, index, item = located
            if item.started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {item.event_id} has already started"
                )
            try:
                status = await asyncio.to_thread(
                    edit_inbox_if_unstarted, self.home, self.session_id,
                    event_id=item.event_id, lane=item.lane, content=value,
                    previous_content=item.content, request_id=item.request_id,
                )
            except ValueError as exc:
                # Kernel-side validation already passed, so the only remaining
                # ValueError is the request-id binding conflict.
                raise InboxMutationConflictError(str(exc)) from exc
            if status == "edited":
                updated = replace(item, content=value)
                items[index] = updated
                if updated.request_id:
                    self._receipts[updated.request_id] = updated
                return updated
            if status == "unchanged":
                return item
            # The durable log disagrees with this snapshot: a concurrent worker
            # or process started/removed the item after our restore. Refresh so
            # the caller gets the honest outcome instead of a stale success.
            self._restored = False
        await self.restore()
        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                return None
            item = located[2]
            if item.started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {item.event_id} has already started"
                )
            if item.content == value:
                return item
        raise InboxMutationConflictError("inbox item changed while the edit was persisted")

    async def remove(self, event_id: str, *, lane: InboxLane | None = None) -> bool:
        """Delete a queued item durably; a later ``restore`` never revives it."""
        event_key = _validate_event_id(event_id)
        lane_key = _validate_lane(lane, optional=True)
        await self.restore()
        from atlas.engine.session_sync import cancel_inbox_if_unstarted

        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                return False
            items, index, item = located
            if item.started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {item.event_id} has already started"
                )
            removed = await asyncio.to_thread(
                cancel_inbox_if_unstarted, self.home, self.session_id,
                event_id=item.event_id, lane=item.lane,
                request_id=item.request_id, reason="removed",
            )
            if removed:
                items.pop(index)
                return True
            self._restored = False
        await self.restore()
        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                return False
            if located[2].started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {located[2].event_id} has already started"
                )
        return False

    async def reorder(
        self, event_id: str, *, before: str | None = None,
        after: str | None = None, lane: InboxLane | None = None,
    ) -> list[InboxItem]:
        """Move ``event_id`` before/after a sibling in the same lane.

        The whole lane order is persisted as ``inbox.reordered`` with the full
        ordered id list, so restoring replays the same order regardless of how
        many processes observe the event. Returns the lane's new snapshot.
        """
        event_key = _validate_event_id(event_id)
        lane_key = _validate_lane(lane, optional=True)
        before_key = _validate_event_id(before) if before is not None else None
        after_key = _validate_event_id(after) if after is not None else None
        if (before_key is None) == (after_key is None):
            raise InboxValidationError(
                "reorder requires exactly one of 'before' or 'after'"
            )
        anchor_key = before_key or after_key
        if anchor_key == event_key:
            raise InboxValidationError("reorder anchor must be another inbox item")
        await self.restore()
        from atlas.engine.session_sync import reorder_inbox_if_unstarted

        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                raise InboxItemNotFoundError(f"inbox item {event_key} is not queued")
            items, index, item = located
            if item.started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {item.event_id} has already started"
                )
            self._anchor_index(items, anchor_key, item.lane)
            candidate = list(items)
            moved = candidate.pop(index)
            anchor_index = next(
                position for position, current in enumerate(candidate)
                if current.event_id == anchor_key
            )
            candidate.insert(
                anchor_index if before_key is not None else anchor_index + 1,
                moved,
            )
            ordered_ids = [current.event_id for current in candidate]
            status = await asyncio.to_thread(
                reorder_inbox_if_unstarted, self.home, self.session_id,
                event_id=item.event_id, lane=item.lane, ordered_ids=ordered_ids,
            )
            if status in {"reordered", "unchanged"}:
                items[:] = candidate
                return list(items)
            self._restored = False
        await self.restore()
        async with self._lock:
            located = self._locate(event_key, lane_key)
            if located is None:
                raise InboxItemNotFoundError(f"inbox item {event_key} is not queued")
            if located[2].started_run_id is not None:
                raise InboxItemStartedError(
                    f"inbox item {located[2].event_id} has already started"
                )
        raise InboxMutationConflictError("inbox order changed concurrently; reload and retry")
