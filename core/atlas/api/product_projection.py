"""Backend-authoritative ProductProjection for one conversation.

The renderer currently derives its snapshot from WebSocket deltas plus several
independent stores (messages, queue, approvals, command history). This module
makes the backend the authority instead: one revisioned, sequence-watermarked
snapshot that folds every product-facing source the UI needs:

* conversation messages (the bounded tail the client renders),
* the durable queue (items, auto-drain gate, pause reason, edit leases),
* pending interactions (approval asks and ask-user/plan/trust waits),
* recent command acknowledgements/results for the session,
* a client-safe ``hook.ran`` summary,
* server-computed availability (fork/rewind while a run is active).

The snapshot is deliberately boring to consume:

``revision``
    Monotonic per conversation *and* per process. Any content change bumps it;
    equal revision means "reuse what you already have".
``seq``
    The durable session-event high-water mark the snapshot reflects. A client
    can hold this cursor and know whether the underlying journal moved.
``epoch``
    Stable identity for the projection stream (one per conversation). A
    process restart reuses the same epoch and lets ``revision`` restart from
    at least ``seq``, so clients resync rather than guess.

The projection is assembled on demand from the existing authorities; it never
writes conversation state. Only the small in-process revision ledger is
retained (bounded LRU) so repeated reads with unchanged content do not churn
client caches.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

PRODUCT_PROJECTION_VERSION = 1
DEFAULT_MESSAGE_WINDOW = 50
DEFAULT_COMMAND_RESULTS = 20
DEFAULT_HOOK_RESULTS = 20

router = APIRouter(tags=["product-projection"])


def _engine_home(engine_home: str | Path | None = None) -> Path:
    if engine_home is not None:
        return Path(engine_home)
    import atlas.config as atlas_config

    return Path(atlas_config.DATA_ROOT) / "engine"


def _command_db_path(command_db_path: str | Path | None = None) -> Path:
    if command_db_path is not None:
        return Path(command_db_path)
    import atlas.config as atlas_config

    return atlas_config.get_config().db_path.parent / "command-invocations.sqlite3"


def _read_messages(home: Path, conversation_id: str, limit: int) -> list[dict[str, Any]]:
    from atlas.engine.session_sync import read_session_messages

    return read_session_messages(home, conversation_id, limit=limit)


def _read_journal(
    home: Path, conversation_id: str, hook_limit: int,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """Return event high-water, session counters and the newest hook summaries."""
    db_path = Path(home) / "state.db"
    if not db_path.is_file():
        return 0, {}, []
    from atlas.engine.state.atlas_state import SessionDB
    from atlas.engine.state.atlas_state_events import event_high_water
    from atlas.runtime.hook_history import WHITELIST_FIELDS

    hooks: list[dict[str, Any]] = []
    with SessionDB(db_path=db_path, read_only=True) as db:
        seq = int(event_high_water(db, conversation_id))
        session = db.get_session(conversation_id) or {}
        after_seq = 0
        while True:
            page = db.list_session_events(conversation_id, after_seq=after_seq, limit=1000)
            if not page:
                break
            for row in page:
                if row.get("event_type") != "hook.ran":
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                hooks.append({
                    "seq": int(row.get("seq") or 0),
                    "created_at": row.get("created_at"),
                    "payload": {
                        key: value for key, value in payload.items()
                        if key in WHITELIST_FIELDS
                    },
                })
            next_seq = int(page[-1]["seq"])
            if next_seq <= after_seq or len(page) < 1000:
                break
            after_seq = next_seq
    return seq, session, hooks[-hook_limit:] if hook_limit > 0 else []


def _read_command_results(
    db_path: Path, conversation_id: str, limit: int,
) -> list[dict[str, Any]]:
    """Newest command acknowledgements for one session from the durable ledger."""
    if limit <= 0 or not Path(db_path).is_file():
        return []
    try:
        with sqlite3.connect(str(db_path), timeout=5) as db:
            db.row_factory = sqlite3.Row
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_ack_facts'",
            ).fetchone()
            if exists is None:
                return []
            rows = db.execute(
                "SELECT command_id,status,reason_code,message,result_json,"
                "admission_seq,created_at FROM command_ack_facts "
                "WHERE session_id IN (?, '@global') "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (conversation_id, int(limit)),
            ).fetchall()
    except sqlite3.Error:
        return []
    results: list[dict[str, Any]] = []
    for row in reversed(rows):
        raw_result = row["result_json"]
        try:
            result = json.loads(raw_result) if raw_result else None
        except (TypeError, ValueError):
            result = None
        results.append({
            "commandId": str(row["command_id"]),
            "status": str(row["status"]),
            "reasonCode": str(row["reason_code"] or ""),
            "message": str(row["message"] or ""),
            "result": result,
            "admissionSeq": row["admission_seq"],
            "createdAt": str(row["created_at"] or ""),
        })
    return results


def _conversation_runs(services: AppServices, conversation_id: str) -> list[Any]:
    manager = getattr(services, "runtime_mgr", None)
    runs = getattr(manager, "runs", None) if manager is not None else None
    values = getattr(runs, "values", None)
    if values is None:
        return []
    return [
        run for run in values()
        if str(getattr(run, "conversation_id", "") or "") == conversation_id
        and not getattr(run, "ephemeral", False)
    ]


def _run_is_active(run: Any) -> bool:
    return str(getattr(run, "status", "") or "") not in {"completed", "failed", "cancelled"}


def _run_summary(run: Any) -> dict[str, Any]:
    return {
        "runId": str(getattr(run, "run_id", "") or ""),
        "status": str(getattr(run, "status", "") or ""),
        "waitingFor": getattr(run, "waiting_for", None),
        "startedAt": str(getattr(run, "started_at", "") or ""),
        "updatedAt": str(getattr(run, "updated_at", "") or ""),
        "sequence": int(getattr(run, "sequence", 0) or 0),
    }


def _pending_interactions(services: AppServices, conversation_id: str) -> list[dict[str, Any]]:
    """Pending human interactions, deduped by event id across sources."""
    interactions: list[dict[str, Any]] = []
    seen: set[str] = set()

    service = getattr(services, "approval_service", None)
    if service is not None:
        try:
            from atlas.api.approval_router import _serialize as serialize_approval

            for request in service.pending_requests(conversation_id):
                entry = {"kind": "approval", **serialize_approval(request)}
                # ``age_seconds`` is derived from the wall clock; keeping it in
                # the snapshot payload would change the content digest (and
                # therefore revision) on every read.
                entry.pop("age_seconds", None)
                identity = str(entry.get("call_id") or entry.get("request_id") or "")
                if identity and identity in seen:
                    continue
                if identity:
                    seen.add(identity)
                interactions.append(entry)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            pass

    for run in _conversation_runs(services, conversation_id):
        if not _run_is_active(run):
            continue
        waiting = str(getattr(run, "waiting_for", "") or "")
        if waiting not in {"input", "plan", "trust", "approval"}:
            continue
        events = list(getattr(run, "events", []) or [])
        wanted = {
            "input": "input.required",
            "plan": "run.plan.proposed",
            "trust": "rules.trust_required",
            "approval": "approval.required",
        }.get(waiting)
        for envelope in reversed(events):
            if not isinstance(envelope, dict) or envelope.get("event") != wanted:
                continue
            event_id = str(envelope.get("event_id") or "")
            if event_id and event_id in seen:
                break
            if event_id:
                seen.add(event_id)
            data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
            entry: dict[str, Any] = {
                "kind": waiting,
                "eventId": event_id,
                "runId": str(getattr(run, "run_id", "") or ""),
                "createdAt": envelope.get("timestamp"),
            }
            if waiting == "input":
                entry["question"] = str(data.get("question") or "")
                options = data.get("options")
                entry["options"] = list(options) if isinstance(options, list) else None
            elif waiting == "plan":
                entry["plan"] = data.get("plan")
            elif waiting == "trust":
                entry["detail"] = {
                    key: data.get(key) for key in ("name", "reason", "sourceKind")
                    if data.get(key) is not None
                }
            interactions.append(entry)
            break
    return interactions


async def _queue_snapshot(
    services: AppServices, conversation_id: str, home: Path,
) -> dict[str, Any]:
    # Prefer the inbox instance a live run is draining; otherwise restore the
    # same journal from the exact engine home this snapshot is reading.
    from atlas.api.inbox_router import _conversation_runs
    from atlas.engine.kernel.inbox import DurableInbox

    inbox = None
    for run in _conversation_runs(services, conversation_id):
        candidate = getattr(run, "inbox", None)
        if candidate is not None:
            await candidate.restore()
            inbox = candidate
            break
    if inbox is None:
        inbox = DurableInbox(home, conversation_id)
        await inbox.restore()
    state = await inbox.queue_state()
    items = await inbox.list_items()
    # ``expires_in_s`` is a countdown; only the lock identity belongs in the
    # revision digest, or a held lease would churn the snapshot every read.
    locks = {
        event_id: {"owner": lease.get("owner", "")}
        for event_id, lease in inbox.edit_locks().items()
    }
    busy = any(_run_is_active(run) for run in _conversation_runs(services, conversation_id))
    decision = await inbox.auto_drain_decision(busy=busy)
    return {
        "autoDrain": state.auto_drain,
        "paused": not state.auto_drain,
        "pauseReason": state.pause_reason,
        "stateSeq": state.seq,
        "busy": busy,
        "gate": {"allowed": decision.allowed, "reason": decision.reason},
        "items": [
            {
                "eventId": item.event_id,
                "lane": item.lane,
                "delivery": "guide" if item.lane == "next-step" else "queue",
                "content": item.content,
                "seq": item.seq,
                "started": item.started_run_id is not None,
                "startedRunId": item.started_run_id,
                "requestId": item.request_id,
                "editLocked": item.event_id in locks,
            }
            for item in items
        ],
        "editLocks": locks,
    }


def _availability(
    active_run: Any, message_count: int,
) -> dict[str, dict[str, Any]]:
    run_active = active_run is not None and _run_is_active(active_run)
    return {
        "send": {"allowed": True, "reason": None},
        "fork": {"allowed": message_count > 0, "reason": None if message_count else "empty"},
        "rewind": {
            "allowed": message_count > 0 and not run_active,
            "reason": (
                "run_active" if run_active else ("empty" if message_count == 0 else None)
            ),
        },
        "editQueue": {"allowed": True, "reason": None},
    }


def _row_identity(row: Any, index: int = 0) -> str:
    if not isinstance(row, dict):
        return f"row:{index}"
    for key in ("id", "message_id", "message_uid", "_row_id", "event_id", "eventId",
                "commandId", "call_id", "seq"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    role = str(row.get("role") or "")
    content = str(row.get("content") or "")
    return f"{role}:{content[:64]}:{index}"


def _diff_rows(previous: Any, current: Any) -> dict[str, Any]:
    old = previous if isinstance(previous, list) else []
    new = current if isinstance(current, list) else []
    old_map = {_row_identity(row, index): row for index, row in enumerate(old)}
    new_map = {_row_identity(row, index): row for index, row in enumerate(new)}
    added = [row for key, row in new_map.items() if key not in old_map]
    updated = [
        row for key, row in new_map.items()
        if key in old_map and old_map[key] != row
    ]
    removed = [key for key in old_map if key not in new_map]
    return {
        "added": added, "updated": updated, "removed": removed,
        "unchanged": len(new_map) - len(added) - len(updated),
    }


def _product_delta(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """The row/state deltas ZCode applies for one product projection step."""
    changed = {
        key: [previous.get(key), current.get(key)]
        for key in ("conversation", "run", "window", "availability")
        if previous.get(key) != current.get(key)
    }
    previous_queue = previous.get("queue") if isinstance(previous.get("queue"), dict) else {}
    current_queue = current.get("queue") if isinstance(current.get("queue"), dict) else {}
    queue_state_changed = {
        key: [previous_queue.get(key), current_queue.get(key)]
        for key in ("autoDrain", "paused", "pauseReason", "stateSeq", "gate")
        if previous_queue.get(key) != current_queue.get(key)
    }
    return {
        "messages": _diff_rows(previous.get("messages"), current.get("messages")),
        "queue": {
            "items": _diff_rows(previous_queue.get("items"), current_queue.get("items")),
            "editLocks": _diff_rows(
                [
                    {"eventId": key, **value}
                    for key, value in (previous_queue.get("editLocks") or {}).items()
                    if isinstance(value, dict)
                ],
                [
                    {"eventId": key, **value}
                    for key, value in (current_queue.get("editLocks") or {}).items()
                    if isinstance(value, dict)
                ],
            ),
            "state": queue_state_changed,
        },
        "pendingInteractions": _diff_rows(
            previous.get("pendingInteractions"), current.get("pendingInteractions"),
        ),
        "commandResults": _diff_rows(
            previous.get("commandResults"), current.get("commandResults"),
        ),
        "hooks": _diff_rows(previous.get("hooks"), current.get("hooks")),
        "changed": changed,
    }


class ProductProjection:
    """Builds the authoritative snapshot and tracks per-conversation revisions."""

    def __init__(self, *, max_cached_conversations: int = 128) -> None:
        if max_cached_conversations < 1:
            raise ValueError("max_cached_conversations must be at least 1")
        self._max_cached = max_cached_conversations
        self._lock = threading.RLock()
        self._revisions: OrderedDict[str, int] = OrderedDict()
        self._digests: dict[str, str] = {}
        #: Last computed content per conversation, kept only for incremental
        #: deltas. Bounded by the same LRU as the revision ledger.
        self._contents: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()

    def _stamp(self, conversation_id: str, digest: str, seq: int) -> int:
        with self._lock:
            previous_digest = self._digests.get(conversation_id)
            previous_revision = self._revisions.get(conversation_id, 0)
            if previous_digest == digest:
                revision = max(previous_revision, int(seq))
            else:
                revision = max(previous_revision + 1, int(seq), 1)
            self._digests[conversation_id] = digest
            self._revisions[conversation_id] = revision
            self._revisions.move_to_end(conversation_id)
            while len(self._revisions) > self._max_cached:
                oldest, _ = self._revisions.popitem(last=False)
                self._digests.pop(oldest, None)
                self._contents.pop(oldest, None)
            return revision

    def revision(self, conversation_id: str) -> int:
        with self._lock:
            return int(self._revisions.get(conversation_id, 0))

    async def delta(
        self,
        services: AppServices,
        conversation_id: str,
        *,
        since_revision: int,
        message_limit: int = DEFAULT_MESSAGE_WINDOW,
        command_limit: int = DEFAULT_COMMAND_RESULTS,
        hook_limit: int = DEFAULT_HOOK_RESULTS,
        engine_home: str | Path | None = None,
        command_db_path: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Incremental change set between two revisions of one conversation.

        A client that holds revision N receives only rows/queue/interaction
        changes since N. When this process did not compute that revision (a
        restart or an evicted entry), the answer is an explicit ``resync`` with
        the full snapshot — the client must never guess a missing delta.
        """
        with self._lock:
            previous_entry = self._contents.get(conversation_id)
        snapshot = await self.snapshot(
            services, conversation_id, message_limit=message_limit,
            command_limit=command_limit, hook_limit=hook_limit,
            engine_home=engine_home, command_db_path=command_db_path,
        )
        if snapshot is None:
            return None
        current_revision = int(snapshot["revision"])
        if int(since_revision) == current_revision:
            return {
                "notModified": True, "resync": False,
                "conversationId": conversation_id,
                "revision": current_revision, "seq": snapshot["seq"],
                "epoch": snapshot["epoch"], "delta": {},
            }
        # Capture the pre-snapshot entry: ``snapshot`` above overwrites the
        # cache for this conversation, so reading it afterwards would always
        # look like a revision we never stored.
        with self._lock:
            cached = previous_entry
        if cached is None or int(cached[0]) != int(since_revision):
            return {
                "notModified": False, "resync": True,
                "conversationId": conversation_id,
                "revision": current_revision, "seq": snapshot["seq"],
                "epoch": snapshot["epoch"], "snapshot": snapshot, "delta": {},
            }
        previous = cached[1]
        return {
            "notModified": False, "resync": False,
            "conversationId": conversation_id,
            "fromRevision": int(since_revision),
            "revision": current_revision, "seq": snapshot["seq"],
            "epoch": snapshot["epoch"],
            "delta": _product_delta(previous, snapshot),
        }

    async def snapshot(
        self,
        services: AppServices,
        conversation_id: str,
        *,
        message_limit: int = DEFAULT_MESSAGE_WINDOW,
        command_limit: int = DEFAULT_COMMAND_RESULTS,
        hook_limit: int = DEFAULT_HOOK_RESULTS,
        engine_home: str | Path | None = None,
        command_db_path: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """Return one authoritative snapshot, or ``None`` for an unknown session."""
        key = str(conversation_id or "").strip()
        if not key:
            raise ValueError("conversation id must not be empty")
        if type(message_limit) is not int or not 1 <= message_limit <= 500:
            raise ValueError("message_limit must be between 1 and 500")
        if type(command_limit) is not int or not 0 <= command_limit <= 200:
            raise ValueError("command_limit must be between 0 and 200")

        memory = getattr(services, "memory", None)
        if memory is None:
            from atlas import server as server_module

            memory = getattr(server_module, "memory", None)
        if memory is None:
            return None
        conversation = await memory.get_conversation(key)
        if conversation is None:
            return None

        home = _engine_home(engine_home)
        db_path = _command_db_path(command_db_path)
        messages, journal = await asyncio.gather(
            asyncio.to_thread(_read_messages, home, key, message_limit),
            asyncio.to_thread(_read_journal, home, key, hook_limit),
        )
        seq, session, hooks = journal
        queue = await _queue_snapshot(services, key, home)
        interactions = _pending_interactions(services, key)
        command_results = await asyncio.to_thread(
            _read_command_results, db_path, key, command_limit,
        )
        runs = _conversation_runs(services, key)
        active_run = next((run for run in runs if _run_is_active(run)), None)
        total_messages = int(session.get("message_count") or 0) if session else 0
        if total_messages < len(messages):
            total_messages = len(messages)

        data: dict[str, Any] = {
            "conversation": {
                "id": key,
                "title": conversation.get("title"),
                "createdAt": conversation.get("created_at"),
                "updatedAt": conversation.get("updated_at"),
                "workspace": conversation.get("workspace"),
                "archived": bool(conversation.get("archived")),
                "pinned": bool(conversation.get("pinned")),
            },
            "messages": messages,
            "window": {
                "limit": message_limit,
                "returned": len(messages),
                "total": total_messages,
                "hasMore": total_messages > len(messages),
            },
            "run": _run_summary(active_run) if active_run is not None else None,
            "queue": queue,
            "pendingInteractions": interactions,
            "commandResults": command_results,
            "hooks": hooks,
            "availability": _availability(active_run, total_messages),
        }
        digest = hashlib.sha256(
            json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        revision = self._stamp(key, digest, seq)
        with self._lock:
            self._contents[key] = (revision, data)
            self._contents.move_to_end(key)
            while len(self._contents) > self._max_cached:
                self._contents.popitem(last=False)
        return {
            "projectionVersion": PRODUCT_PROJECTION_VERSION,
            "conversationId": key,
            "revision": revision,
            "seq": int(seq),
            "epoch": f"session:{key}",
            "stale": False,
            "generatedAt": datetime.now(UTC).isoformat(),
            "contentChecksum": digest,
            **data,
        }


def _projector(services: AppServices) -> ProductProjection:
    projector = getattr(services, "product_projection", None)
    if projector is None:
        projector = ProductProjection()
        try:
            services.product_projection = projector
        except (AttributeError, TypeError):
            pass
    return projector


@router.get("/api/conversations/{conversation_id}/product-projection")
async def get_product_projection(
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    message_limit: Annotated[int, Query(alias="messageLimit", ge=1, le=500)] = DEFAULT_MESSAGE_WINDOW,
    command_limit: Annotated[int, Query(alias="commandLimit", ge=0, le=200)] = DEFAULT_COMMAND_RESULTS,
    since_revision: Annotated[int | None, Query(alias="sinceRevision", ge=0)] = None,
) -> dict[str, Any]:
    """Authoritative product snapshot with revision/sequence watermark."""
    key = str(conversation_id or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="conversation id must not be empty")
    snapshot = await _projector(services).snapshot(
        services, key, message_limit=message_limit, command_limit=command_limit,
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if since_revision is not None and int(since_revision) == int(snapshot["revision"]):
        return {
            "notModified": True,
            "conversationId": key,
            "revision": snapshot["revision"],
            "seq": snapshot["seq"],
            "epoch": snapshot["epoch"],
        }
    return {"notModified": False, **snapshot}


@router.get("/api/conversations/{conversation_id}/product-projection/delta")
async def get_product_projection_delta(
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    since_revision: Annotated[int, Query(alias="sinceRevision", ge=0)],
    message_limit: Annotated[int, Query(alias="messageLimit", ge=1, le=500)] = DEFAULT_MESSAGE_WINDOW,
    command_limit: Annotated[int, Query(alias="commandLimit", ge=0, le=200)] = DEFAULT_COMMAND_RESULTS,
) -> dict[str, Any]:
    """Incremental product changes since a client-held revision."""
    key = str(conversation_id or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="conversation id must not be empty")
    delta = await _projector(services).delta(
        services, key, since_revision=since_revision,
        message_limit=message_limit, command_limit=command_limit,
    )
    if delta is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return delta


@router.get("/api/conversations/{conversation_id}/product-projection/revision")
async def get_product_projection_revision(
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Cheap revision probe; still computes the snapshot so the answer is authoritative."""
    key = str(conversation_id or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="conversation id must not be empty")
    snapshot = await _projector(services).snapshot(services, key)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {
        "conversationId": key,
        "revision": snapshot["revision"],
        "seq": snapshot["seq"],
        "epoch": snapshot["epoch"],
    }
