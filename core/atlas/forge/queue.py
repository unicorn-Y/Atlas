"""The review queue state machine: draft comments, cancel, conflict/busy guards, publish.

One queue owns one change request at one head commit. It is intentionally the only
place that transitions a queued comment to published; providers never publish through
their own side channel. Publication always requires an explicit ``confirm=True``.
"""
from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from atlas.forge.errors import ForgeError, ForgeErrorCode
from atlas.forge.models import (
    ChangeRequestRef,
    ForgeLineComment,
    PublicationReceipt,
    PublishRequest,
    ReviewEvent,
)
from atlas.forge.provider import ForgeProvider


class ReviewQueueState(StrEnum):
    DRAFT = "draft"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    DISCARDED = "discarded"


class ReviewItemState(StrEnum):
    PENDING = "pending"
    CANCELLED = "cancelled"
    PUBLISHED = "published"


@dataclass
class ReviewQueueItem:
    item_id: str
    comment: ForgeLineComment
    state: ReviewItemState = ReviewItemState.PENDING
    remote_id: str | None = None
    error: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "state": self.state.value,
            "comment": self.comment.to_dict(),
            "remote_id": self.remote_id,
            "error": self.error,
        }


@dataclass
class ReviewQueue:
    """Thread-safe queue for one change request at one confirmed head commit."""

    provider: ForgeProvider
    ref: ChangeRequestRef
    head_sha: str
    base_sha: str | None = None
    summary: str = ""
    event: ReviewEvent = ReviewEvent.COMMENT
    queue_id: str = field(default_factory=lambda: f"rq_{secrets.token_hex(10)}")
    _items: list[ReviewQueueItem] = field(default_factory=list, repr=False)
    _state: ReviewQueueState = ReviewQueueState.DRAFT
    _receipt: PublicationReceipt | None = None
    _last_error: dict[str, Any] | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        self.head_sha = str(self.head_sha or "").strip()
        self.base_sha = str(self.base_sha or "").strip() or None
        self.summary = str(self.summary or "")
        self.event = ReviewEvent.parse(self.event)

    # ------------------------------------------------------------------ reads
    @property
    def state(self) -> ReviewQueueState:
        with self._lock:
            return self._state

    def pending_items(self) -> tuple[ReviewQueueItem, ...]:
        with self._lock:
            return tuple(item for item in self._items if item.state is ReviewItemState.PENDING)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counts = {
                "pending": sum(
                    1 for item in self._items if item.state is ReviewItemState.PENDING
                ),
                "cancelled": sum(
                    1 for item in self._items if item.state is ReviewItemState.CANCELLED
                ),
                "published": sum(
                    1 for item in self._items if item.state is ReviewItemState.PUBLISHED
                ),
            }
            return {
                "queue_id": self.queue_id,
                "provider": self.provider.forge,
                "ref": self.ref.to_dict(),
                "head_sha": self.head_sha,
                "base_sha": self.base_sha,
                "state": self._state.value,
                "summary": self.summary,
                "event": self.event.value,
                "items": [item.to_dict() for item in self._items],
                "counts": counts,
                "receipt": self._receipt.to_dict() if self._receipt is not None else None,
                "last_error": self._last_error,
            }

    # ----------------------------------------------------------------- writes
    def add_comments(
        self,
        comments: list[ForgeLineComment] | tuple[ForgeLineComment, ...],
        *,
        summary: str | None = None,
        event: ReviewEvent | str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._require_mutable("add comments")
            if summary is not None:
                self.summary = str(summary)
            if event is not None:
                self.event = ReviewEvent.parse(event)
            if not comments:
                raise ForgeError(ForgeErrorCode.EMPTY_CONTENT, "at least one comment is required")
            validated = list(comments)
            for comment in validated:
                if not isinstance(comment, ForgeLineComment):
                    raise ForgeError(
                        ForgeErrorCode.INVALID_INPUT,
                        "queue comments must be ForgeLineComment values",
                    )
                comment.validate()
            self._items.extend(
                ReviewQueueItem(item_id=f"c_{secrets.token_hex(6)}", comment=comment)
                for comment in validated
            )
            self._last_error = None
            return self.snapshot()

    def cancel(self, item_id: str) -> dict[str, Any]:
        with self._lock:
            self._require_mutable("cancel a comment")
            target = next((item for item in self._items if item.item_id == item_id), None)
            if target is None:
                raise ForgeError(
                    ForgeErrorCode.NOT_FOUND,
                    f"queue {self.queue_id} has no comment {item_id}",
                    details={"queue_id": self.queue_id, "item_id": item_id},
                )
            if target.state is ReviewItemState.PUBLISHED:
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    f"comment {item_id} is already published and cannot be "
                    "withdrawn from the queue",
                    details={"queue_id": self.queue_id, "item_id": item_id},
                )
            if target.state is ReviewItemState.CANCELLED:
                return self.snapshot()
            target.state = ReviewItemState.CANCELLED
            self._last_error = None
            return self.snapshot()

    def discard(self) -> dict[str, Any]:
        with self._lock:
            self._require_mutable("discard the queue")
            for item in self._items:
                if item.state is ReviewItemState.PENDING:
                    item.state = ReviewItemState.CANCELLED
            self._state = ReviewQueueState.DISCARDED
            self._last_error = None
            return self.snapshot()

    def publish(self, *, confirm: bool = False, head_sha: str | None = None) -> PublicationReceipt:
        """Publish every pending comment once, after an explicit confirmation.

        The state flips to ``publishing`` before any host call. A second publish, an
        add or a cancel during that window is refused with ``busy``; a moved head is
        refused with ``conflict`` and leaves the queue retryable as a draft.
        """
        with self._lock:
            if self._state is ReviewQueueState.PUBLISHING:
                raise ForgeError(
                    ForgeErrorCode.BUSY,
                    f"queue {self.queue_id} is already publishing",
                    details={"queue_id": self.queue_id},
                )
            if self._state is ReviewQueueState.PUBLISHED:
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    f"queue {self.queue_id} is already published",
                    details={"queue_id": self.queue_id},
                )
            if self._state is ReviewQueueState.DISCARDED:
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    f"queue {self.queue_id} was discarded",
                    details={"queue_id": self.queue_id},
                )
            if not confirm:
                raise ForgeError(
                    ForgeErrorCode.CONFIRMATION_REQUIRED,
                    "publishing requires explicit confirm=true authorization",
                    details={"queue_id": self.queue_id},
                )
            requested_head = str(head_sha or "").strip()
            if requested_head and self.head_sha and requested_head.lower() != self.head_sha.lower():
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    "publication head does not match the queued head",
                    details={
                        "queue_id": self.queue_id,
                        "queued_head_sha": self.head_sha,
                        "requested_head_sha": requested_head,
                    },
                )
            pending = [item for item in self._items if item.state is ReviewItemState.PENDING]
            if not pending:
                raise ForgeError(
                    ForgeErrorCode.EMPTY_CONTENT,
                    f"queue {self.queue_id} has no pending comments to publish",
                    details={"queue_id": self.queue_id, "counts": self._counts()},
                )
            self._state = ReviewQueueState.PUBLISHING
            self._last_error = None

        try:
            # Read the authoritative head after opening the publishing window: a queue
            # prepared against an older head must conflict rather than comment on code
            # the reviewer never saw.
            snapshot = self.provider.fetch(self.ref)
            if self.head_sha and snapshot.head_sha.lower() != self.head_sha.lower():
                raise ForgeError(
                    ForgeErrorCode.CONFLICT,
                    "change request head moved while the review was queued",
                    details={
                        "queue_id": self.queue_id,
                        "queued_head_sha": self.head_sha,
                        "actual_head_sha": snapshot.head_sha,
                    },
                )
            if not self.head_sha:
                self.head_sha = snapshot.head_sha
            if not self.base_sha:
                self.base_sha = snapshot.base_sha
            request = PublishRequest(
                head_sha=self.head_sha,
                comments=tuple(item.comment for item in pending),
                summary=self.summary,
                event=self.event,
                base_sha=self.base_sha,
            )
            receipt = self.provider.publish_review(self.ref, request)
        except ForgeError as exc:
            with self._lock:
                self._state = ReviewQueueState.DRAFT
                self._last_error = exc.to_dict()
            raise
        except Exception as exc:  # noqa: BLE001 - unknown provider failures must not strand the queue
            with self._lock:
                self._state = ReviewQueueState.DRAFT
                wrapped = ForgeError(
                    ForgeErrorCode.UNKNOWN,
                    f"publication outcome is unknown: {type(exc).__name__}: {exc}",
                    details={"queue_id": self.queue_id},
                )
                self._last_error = wrapped.to_dict()
            raise wrapped from exc

        with self._lock:
            for index, item in enumerate(pending):
                item.state = ReviewItemState.PUBLISHED
                if len(receipt.remote_ids) == len(pending):
                    item.remote_id = receipt.remote_ids[index]
                elif len(receipt.remote_ids) == 1:
                    item.remote_id = receipt.remote_ids[0]
            self._state = ReviewQueueState.PUBLISHED
            self._receipt = receipt
            return receipt

    # ---------------------------------------------------------------- helpers
    def _require_mutable(self, action: str) -> None:
        if self._state is ReviewQueueState.PUBLISHING:
            raise ForgeError(
                ForgeErrorCode.BUSY,
                f"cannot {action} while queue {self.queue_id} is publishing",
                details={"queue_id": self.queue_id},
            )
        if self._state is ReviewQueueState.PUBLISHED:
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                f"cannot {action} after queue {self.queue_id} was published",
                details={"queue_id": self.queue_id},
            )
        if self._state is ReviewQueueState.DISCARDED:
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                f"cannot {action} after queue {self.queue_id} was discarded",
                details={"queue_id": self.queue_id},
            )

    def _counts(self) -> dict[str, int]:
        return {
            "pending": sum(1 for item in self._items if item.state is ReviewItemState.PENDING),
            "cancelled": sum(1 for item in self._items if item.state is ReviewItemState.CANCELLED),
            "published": sum(1 for item in self._items if item.state is ReviewItemState.PUBLISHED),
        }
