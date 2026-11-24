"""Append-only session event projection, reader-side repair and fail-closed checkpoints.

PACK-23 ports the DeepSeek-Harness session contracts onto Atlas' existing
``SessionDB`` without changing any ``messages`` semantics:

* ``session-persistence/src/storage-contract.ts`` — the event log is the
  append-only record, a torn/undecodable tail is never returned to a reader,
  and every committed event keeps its original row.
* ``packages/core/session/src/repair.ts`` — ``interruptedTurnClosers()``:
  a tail turn that never ended is closed with *deterministic synthetic* close
  events (call results first, then the turn boundary), reusing the last real
  event's sequence/time instead of inventing new chronology.
* ``packages/core/session/src/fork.ts`` — a fork cut inside an open turn is
  refused unless the caller explicitly asks for the repair policy, and the
  repair is applied to the clone only.
* ``session-checkpoint-policy/src/index.ts`` — checkpoint failure is
  fail-closed: a rejected checkpoint surfaces a typed error and the caller
  must not cross the side-effect boundary.

Reader-side repair never rewrites ``messages`` rows: synthetic tool results are
materialised in the *model-history projection* only, so FTS, rewind and fork
(read sides of ``messages``) keep seeing the raw transcript.

Everything here is additive. ``SessionDB._execute_write`` holds a
non-reentrant ``threading.Lock``; helpers that must write take the caller's
already-open ``cursor`` and never open a second ``SessionDB``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

EVENT_TURN_START = "turn/start"
EVENT_TURN_END = "turn/end"
EVENT_MESSAGE_APPEND = "message/append"
EVENT_SESSION_SEED = "session/end-seed"
EVENT_IMPORT_COMPLETE = "session/import-complete"
EVENT_CHECKPOINT_CREATED = "checkpoint/created"

#: A crash/kill interrupted the tail turn.
CAUSE_INTERRUPTED = "interrupted"
#: A fork cut the inherited prefix inside the source's still-open turn.
CAUSE_FORKED = "forked"
_REPAIR_CAUSES = frozenset({CAUSE_INTERRUPTED, CAUSE_FORKED})

#: Events that mark a transcript as imported/seeded or projection-rebased
#: rather than incrementally appended. Those sessions intentionally have
#: message rows without a matching ``message/append`` event (import/fork copy
#: rows in bulk; rewind/compaction install a new active prefix and deactivate
#: the old rows). Missing events are therefore exempt only for these
#: transcripts; duplicate/orphan double writes are still rejected everywhere.
_SEED_EVENT_TYPES = frozenset({
    EVENT_SESSION_SEED, EVENT_IMPORT_COMPLETE, "messages.deactivated",
})

CHECKPOINT_SCHEMA = 1

# Model-visible wording, from DSH ``repair.ts`` CLOSER_TEXT (Atlas names the
# harness explicitly so a model never mistakes "the Harness" for another tool).
_CLOSER_TEXT = {
    CAUSE_INTERRUPTED: {
        "started": (
            "The tool call was interrupted after it was recorded, but no result was durably "
            "recorded. Its outcome is unknown. Decide whether to retry from the tool semantics: "
            "retry only if the operation is read-only or idempotent; if it may have side "
            "effects, first verify external state or ask the user. Do not retry blindly."
        ),
        "not_started": (
            "The tool call was interrupted before Atlas recorded it as started. "
            "Retry it if it is still needed."
        ),
    },
    CAUSE_FORKED: {
        "started": (
            "The history inherited by this branch records this tool call starting but does not "
            "include its result. The parent session may have completed it after the fork point. "
            "Decide whether to retry from the tool semantics: retry only if the operation is "
            "read-only or idempotent; if it may have side effects, first verify external state "
            "or ask the user. Do not retry blindly."
        ),
        "not_started": (
            "The history inherited by this branch has no record of this tool call starting. "
            "The parent session may have executed it after the fork point. Decide whether to "
            "retry from the tool semantics: retry only if the operation is read-only or "
            "idempotent; if it may have side effects, first verify external state or ask the "
            "user. Do not retry blindly."
        ),
    },
}

SYNTHETIC_MESSAGE_UID_PREFIX = "pack23-synthetic-tool-result-"


class SessionCheckpointError(RuntimeError):
    """A session checkpoint could not be created/restored; the caller must stop.

    The ``code`` is a stable, machine-readable reason so a host can map the
    failure onto its own protocol instead of parsing prose.
    """

    CREATE_FAILED = "SESSION_CHECKPOINT_CREATE_FAILED"
    RESTORE_FAILED = "SESSION_CHECKPOINT_RESTORE_FAILED"
    NOT_FOUND = "SESSION_CHECKPOINT_NOT_FOUND"
    RECONCILE_FAILED = "SESSION_CHECKPOINT_RECONCILE_FAILED"
    LEASE_LOST = "SESSION_CHECKPOINT_LEASE_LOST"

    def __init__(self, code: str, message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.cause = cause


@dataclass(frozen=True)
class SessionEventTail:
    """One tolerant read of the append-only log plus its pure-projection repair."""

    events: list[dict[str, Any]]
    synthetic_closers: list[dict[str, Any]]
    truncated_seqs: list[int]
    open_turn_ids: list[str]


@dataclass(frozen=True)
class ModelHistoryRepair:
    """The provider-visible history plus the synthetic rows added to it."""

    messages: list[dict[str, Any]]
    synthesized_tool_results: list[dict[str, Any]] = field(default_factory=list)
    open_tool_call_ids: list[str] = field(default_factory=list)
    unresolved_open_tool_call_ids: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Tolerant event reads (a torn/undecodable tail is skipped, never returned)
# --------------------------------------------------------------------------- #
_EVENT_SELECT = (
    "SELECT seq, session_id, event_type, payload_json, created_at "
    "FROM session_events WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?"
)


def _decode_event_row(row: Any) -> dict[str, Any] | None:
    """Decode one stored event; None marks a truncated/unknown row."""
    payload_json = row["payload_json"]
    event_type = row["event_type"]
    if not isinstance(payload_json, str) or not isinstance(event_type, str) or not event_type:
        return None
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return {
        "seq": int(row["seq"]),
        "session_id": str(row["session_id"]),
        "event_type": event_type,
        "payload": payload,
        "created_at": str(row["created_at"]),
    }


def read_valid_session_events(
    db: Any, session_id: str, *, after_seq: int = 0, limit: int = 1000,
) -> tuple[list[dict[str, Any]], list[int]]:
    """Read contiguous decodable events after *after_seq*; return skipped seqs.

    The append-only table can hold a row whose JSON payload was truncated by a
    crash or damaged on disk. Such a row is never handed to a reader (the torn
    physical tail is invisible above this layer) and is reported separately so
    diagnostics can still account for it.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session_id must not be empty")
    if type(after_seq) is not int or after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if type(limit) is not int or not 1 <= limit <= 10_000:
        raise ValueError("limit must be between 1 and 10000")
    events: list[dict[str, Any]] = []
    truncated: list[int] = []
    cursor = after_seq
    chunk = min(500, limit)
    while len(events) < limit:
        rows = db._read_all(_EVENT_SELECT, (session_id, cursor, chunk))
        if not rows:
            break
        for row in rows:
            cursor = int(row["seq"])
            event = _decode_event_row(row)
            if event is None:
                truncated.append(cursor)
                continue
            events.append(event)
            if len(events) >= limit:
                break
        if len(rows) < chunk:
            break
    return events, truncated


def event_high_water(db: Any, session_id: str) -> int:
    """Highest durable seq for one session (0 when the log is empty)."""
    row = db._read_one(
        "SELECT COALESCE(MAX(seq), 0) FROM session_events WHERE session_id = ?",
        (str(session_id),),
    )
    return int(row[0]) if row is not None else 0


# --------------------------------------------------------------------------- #
# Open-turn scan + deterministic synthetic closers (DSH interruptedTurnClosers)
# --------------------------------------------------------------------------- #
def _turn_id(payload: Mapping[str, Any]) -> str:
    return str(payload.get("turn_id") or payload.get("turn") or "")


def scan_open_turns(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return ``{turn_id: opening event}`` for turns with no durable ``turn/end``."""
    open_turns: dict[str, dict[str, Any]] = {}
    for event in events:
        kind = event.get("event_type")
        if kind not in {EVENT_TURN_START, EVENT_TURN_END}:
            continue
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        turn_id = _turn_id(payload)
        if not turn_id:
            continue
        if kind == EVENT_TURN_START:
            open_turns[turn_id] = event
        else:
            open_turns.pop(turn_id, None)
    return open_turns


def _repair_id(session_id: str, cause: str, anchor_seq: int) -> str:
    digest = hashlib.sha256(
        f"{session_id}\x00{cause}\x00{anchor_seq}".encode(),
    ).hexdigest()
    return digest[:32]


def synthetic_turn_closers(
    events: list[dict[str, Any]], session_id: str, *, cause: str = CAUSE_INTERRUPTED,
) -> list[dict[str, Any]]:
    """Build deterministic synthetic ``turn/end`` rows for a log's open tail.

    Mirrors DSH's ``interruptedTurnClosers()``: sequences continue after the
    last real event and timestamps reuse its timestamp, so repeated computation
    over the same prefix yields byte-identical rows (idempotent projection).
    """
    if cause not in _REPAIR_CAUSES:
        raise ValueError(f"unsupported repair cause: {cause}")
    open_turns = scan_open_turns(events)
    if not open_turns or not events:
        return []
    last = events[-1]
    base_seq = int(last.get("seq") or 0)
    created_at = str(last.get("created_at") or datetime.now(UTC).isoformat())
    closers: list[dict[str, Any]] = []
    for offset, (turn_id, opening) in enumerate(sorted(
        open_turns.items(), key=lambda item: int(item[1].get("seq") or 0),
    ), start=1):
        anchor = int(opening.get("seq") or 0)
        closers.append({
            "seq": base_seq + offset,
            "session_id": str(session_id),
            "event_type": EVENT_TURN_END,
            "payload": {
                "turn_id": turn_id,
                "reason": cause,
                "synthetic": True,
                "repair_cause": cause,
                "repair_id": _repair_id(str(session_id), cause, anchor),
            },
            "created_at": created_at,
        })
    return closers


def read_session_event_tail_on_db(
    db: Any, session_id: str, *, after_seq: int = 0, limit: int = 1000,
) -> SessionEventTail:
    """Single read of the log, its synthetic closers and its truncated rows."""
    events, truncated = read_valid_session_events(
        db, session_id, after_seq=0, limit=10_000,
    )
    all_open = scan_open_turns(events)
    page = [event for event in events if int(event["seq"]) > after_seq][:limit]
    closers = synthetic_turn_closers(events, str(session_id))
    return SessionEventTail(
        events=page,
        synthetic_closers=closers,
        truncated_seqs=truncated,
        open_turn_ids=sorted(all_open),
    )


def repaired_event_view(tail: SessionEventTail) -> list[dict[str, Any]]:
    """Durable page plus synthetic closers for readers that must stay pure."""
    known = {int(row["seq"]) for row in tail.events}
    merged = list(tail.events) + [
        event for event in tail.synthetic_closers if int(event["seq"]) not in known
    ]
    merged.sort(key=lambda row: int(row["seq"]))
    return merged


# --------------------------------------------------------------------------- #
# Reader-side repair of the model-history projection (messages stay untouched)
# --------------------------------------------------------------------------- #
def _message_metadata(message: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for key in ("display_metadata", "metadata"):
        candidate = message.get(key)
        if isinstance(candidate, dict):
            values.update(candidate)
    return values


def _message_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = message.get("tool_calls")
    if raw is None:
        raw = _message_metadata(message).get("tool_calls")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _call_id(call: Mapping[str, Any]) -> str:
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    return str(call.get("id") or call.get("tool_call_id") or function.get("id") or "")


def _call_name(call: Mapping[str, Any]) -> str:
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    return str(call.get("name") or function.get("name") or "unknown")


def _result_call_id(message: Mapping[str, Any]) -> str:
    return str(message.get("tool_call_id") or _message_metadata(message).get("tool_call_id") or "")


def _last_user_index(messages: list[dict[str, Any]]) -> int:
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            return index
    return -1


def open_tool_call_ids(messages: list[dict[str, Any]]) -> list[str]:
    """Call ids requested in the tail turn but never answered by a tool result.

    DSH's ``ToolCallRecovery`` clears its pending set at every turn boundary;
    the last user message is Atlas' turn boundary in the model projection.
    """
    tail_start = _last_user_index(messages) + 1
    tail = messages[tail_start:]
    answered = {
        _result_call_id(message) for message in tail
        if message.get("role") in {"tool", "tool_result"} and _result_call_id(message)
    }
    pending: list[str] = []
    for message in tail:
        if message.get("role") != "assistant":
            continue
        for call in _message_calls(message):
            call_id = _call_id(call)
            if call_id and call_id not in answered and call_id not in pending:
                pending.append(call_id)
    return pending


def _synthetic_tool_result(
    call: Mapping[str, Any], *, cause: str, started: bool,
    timestamp: Any = None,
) -> dict[str, Any]:
    call_id = _call_id(call)
    text = _CLOSER_TEXT[cause]["started" if started else "not_started"]
    message: dict[str, Any] = {
        "role": "tool",
        "content": text,
        "tool_call_id": call_id,
        "tool_name": _call_name(call),
        "message_uid": SYNTHETIC_MESSAGE_UID_PREFIX + call_id,
        "_synthetic": True,
        "display_metadata": {
            "synthetic": True,
            "repair_cause": cause,
            "repair_state": "unknown",
            "tool_call_id": call_id,
        },
    }
    if isinstance(timestamp, (int, float, str)) and timestamp != "":
        message["timestamp"] = timestamp
    return message


def repair_model_history(
    messages: list[dict[str, Any]], *,
    cause: str = CAUSE_INTERRUPTED,
    started_call_ids: list[str] | set[str] | None = None,
) -> ModelHistoryRepair:
    """Return a provider-valid projection with the tail's open calls closed.

    The input list is never mutated. Synthetic results are deterministic (the
    message uid is derived from the call id and the wording from *cause*), so
    repeated reads of an unchanged transcript produce identical output and do
    not pollute ``messages``, FTS, rewind or fork.
    """
    if cause not in _REPAIR_CAUSES:
        raise ValueError(f"unsupported repair cause: {cause}")
    pending = open_tool_call_ids(messages)
    started = {str(item) for item in (started_call_ids or set())}
    if not pending:
        return ModelHistoryRepair(messages=list(messages), open_tool_call_ids=[])

    # Pair each pending call with the assistant row that requested it so the
    # synthetic result carries the right tool name and ordering.
    tail_start = _last_user_index(messages) + 1
    owners: dict[str, dict[str, Any]] = {}
    for message in messages[tail_start:]:
        if message.get("role") == "assistant":
            for call in _message_calls(message):
                call_id = _call_id(call)
                if call_id and call_id not in owners:
                    owners[call_id] = call
    last = messages[-1] if messages else {}
    timestamp = last.get("timestamp") or last.get("created_at")
    repaired = list(messages)
    synthesized: list[dict[str, Any]] = []
    for call_id in pending:
        call = owners.get(call_id) or {"id": call_id, "function": {"name": "unknown"}}
        synthetic = _synthetic_tool_result(
            call, cause=cause, started=call_id in started, timestamp=timestamp,
        )
        synthesized.append(synthetic)
        repaired.append(synthetic)
    return ModelHistoryRepair(
        messages=repaired,
        synthesized_tool_results=synthesized,
        open_tool_call_ids=pending,
        unresolved_open_tool_call_ids=sorted(
            call_id for call_id in started if call_id not in set(pending)
        ),
    )


def latest_snapshot_open_tool_call_ids(db: Any, session_id: str) -> list[str]:
    """Open tool-call ids recorded on the newest compaction snapshot, if any.

    The compaction manifest stores the runtime boundary state; on reopen it is
    the only durable evidence that a call was still outstanding when the
    process died. Failure to read it is not fatal: the message projection
    remains the primary evidence.
    """
    try:
        row = db._read_one(
            "SELECT display_metadata FROM messages WHERE session_id = ? AND active = 1 "
            "AND display_metadata LIKE ? ORDER BY id DESC LIMIT 1",
            (str(session_id), "%_atlas_session_snapshot%"),
        )
        if row is None or not row[0]:
            return []
        metadata = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        manifest = metadata.get("_atlas_session_snapshot") if isinstance(metadata, dict) else None
        state = manifest.get("state") if isinstance(manifest, dict) else None
        ids = state.get("open_tool_call_ids") if isinstance(state, dict) else None
        if not isinstance(ids, list):
            return []
        return [str(item) for item in ids if isinstance(item, str) and item]
    except (TypeError, ValueError, KeyError, AttributeError):
        return []


# --------------------------------------------------------------------------- #
# Same-source reconciliation (event projection <-> messages double write)
# --------------------------------------------------------------------------- #
def _reconcile_on_conn(
    conn: Any, session_id: str, *, sample_limit: int = 20,
) -> dict[str, Any]:
    """Compare the append-only event projection with the messages table."""
    rows = conn.execute(
        "SELECT id, message_uid, role, active FROM messages WHERE session_id = ? ORDER BY id",
        (str(session_id),),
    ).fetchall()
    row_ids = [int(row["id"]) for row in rows]
    row_id_set = set(row_ids)
    event_rows = conn.execute(
        "SELECT seq, event_type, payload_json FROM session_events "
        "WHERE session_id = ? ORDER BY seq",
        (str(session_id),),
    ).fetchall()
    message_append_ids: list[int] = []
    seeded = False
    truncated_seqs: list[int] = []
    synthetic_events = 0
    for row in event_rows:
        event_type = str(row["event_type"] or "")
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            truncated_seqs.append(int(row["seq"]))
            continue
        if not isinstance(payload, dict):
            truncated_seqs.append(int(row["seq"]))
            continue
        if payload.get("synthetic"):
            synthetic_events += 1
        if event_type in _SEED_EVENT_TYPES:
            seeded = True
        elif event_type == EVENT_MESSAGE_APPEND:
            message_id = payload.get("message_id")
            if type(message_id) is int:
                message_append_ids.append(message_id)

    seen: set[int] = set()
    duplicates: list[int] = []
    for message_id in message_append_ids:
        if message_id in seen:
            duplicates.append(message_id)
        seen.add(message_id)
    missing = [row_id for row_id in row_ids if row_id not in seen]
    orphans = [message_id for message_id in message_append_ids if message_id not in row_id_set]
    # A seeded/rebased transcript may carry events from before its bulk copy
    # (restore deletes rows, then imports new ids; fork/compaction historically
    # did the same), so missing/orphan pairs are expected there. Duplicates are
    # never expected: they are the double-write this check exists to catch.
    consistent = not duplicates and (seeded or (not orphans and not missing))
    return {
        "status": "consistent" if consistent else "inconsistent",
        "seeded": seeded,
        "message_rows": len(row_ids),
        "active_message_rows": sum(1 for row in rows if row["active"]),
        "message_append_events": len(message_append_ids),
        "synthetic_events": synthetic_events,
        "truncated_seqs": truncated_seqs[:sample_limit],
        "missing_event_message_ids": missing[:sample_limit],
        "orphan_event_message_ids": orphans[:sample_limit],
        "duplicate_event_message_ids": duplicates[:sample_limit],
    }


def reconcile_event_projection(
    db: Any, session_id: str, *, sample_limit: int = 20,
) -> dict[str, Any]:
    """Read-only same-source reconciliation; callers fail closed on ``inconsistent``."""
    def _read(conn: Any) -> dict[str, Any]:
        return _reconcile_on_conn(conn, session_id, sample_limit=sample_limit)

    return db._read_retrying_ioerr(_read)


# --------------------------------------------------------------------------- #
# Fail-closed checkpoints (DSH session-checkpoint-policy)
# --------------------------------------------------------------------------- #
def _checkpoint_digest(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {key: value for key, value in payload.items() if key != "digest"},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def decode_checkpoint_payload(payload: Any) -> dict[str, Any]:
    """Validate a checkpoint payload or raise the fail-closed restore error."""
    if not isinstance(payload, dict):
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED, "session checkpoint payload is not an object")
    if payload.get("schema_version") != CHECKPOINT_SCHEMA:
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED, "session checkpoint schema is unsupported")
    checkpoint_id = payload.get("checkpoint_id")
    digest = payload.get("digest")
    if not isinstance(checkpoint_id, str) or not checkpoint_id:
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED, "session checkpoint has no identity")
    if not isinstance(digest, str) or len(digest) != 64 or _checkpoint_digest(payload) != digest:
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED, "session checkpoint integrity check failed")
    return dict(payload)


def checkpoint_on_db(
    db: Any, session_id: str, *, label: str | None = None,
    lease_holder: str | None = None, lease_ttl_seconds: float = 300.0,
) -> dict[str, Any]:
    """Create one durable checkpoint in a single write transaction.

    The transaction re-verifies the projection (event stream vs ``messages``)
    before writing the marker, so a divergence rejects the checkpoint and
    leaves nothing behind — the fail-closed boundary DSH's checkpoint policy
    requires before a model/tool side effect.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        raise SessionCheckpointError(
            SessionCheckpointError.CREATE_FAILED, "session checkpoint requires a session id")

    def _do(conn: Any) -> dict[str, Any]:
        exists = conn.execute(
            "SELECT 1 FROM sessions WHERE id = ? LIMIT 1", (session_id,),
        ).fetchone()
        if exists is None:
            raise SessionCheckpointError(
                SessionCheckpointError.NOT_FOUND,
                f"session checkpoint target does not exist: {session_id!r}",
            )
        if lease_holder:
            from atlas.engine.state.atlas_state_messages import _TURN_LEASE_ROW_SQL
            conversation_id = db._session_turn_lease_key_on_conn(conn, session_id)
            lease = conn.execute(_TURN_LEASE_ROW_SQL, (conversation_id,)).fetchone()
            if lease is None or lease["holder"] != lease_holder:
                raise SessionCheckpointError(
                    SessionCheckpointError.LEASE_LOST,
                    "session turn lease was lost before the checkpoint landed",
                )
        projection = _reconcile_on_conn(conn, session_id)
        if projection["status"] != "consistent":
            raise SessionCheckpointError(
                SessionCheckpointError.RECONCILE_FAILED,
                "session checkpoint rejected: event projection diverged from the messages table "
                f"(missing={projection['missing_event_message_ids']}, "
                f"orphan={projection['orphan_event_message_ids']}, "
                f"duplicate={projection['duplicate_event_message_ids']})",
            )
        watermark = int(conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM session_events WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0])
        message_rows = int(conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,),
        ).fetchone()[0])
        tail = conn.execute(
            "SELECT message_uid FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        payload = {
            "schema_version": CHECKPOINT_SCHEMA,
            "checkpoint_id": uuid.uuid4().hex,
            "label": str(label or ""),
            "created_at": datetime.now(UTC).isoformat(),
            "event_watermark": watermark,
            "message_rows": message_rows,
            "message_tail_uid": str(tail[0]) if tail is not None and tail[0] else None,
            "projection": projection,
        }
        payload["digest"] = _checkpoint_digest(payload)
        db.append_session_event_with_cursor(
            conn, session_id, EVENT_CHECKPOINT_CREATED, payload,
        )
        return payload

    try:
        return db._execute_write(_do)
    except SessionCheckpointError:
        raise
    except Exception as exc:  # noqa: BLE001 - every storage failure is fail-closed here
        raise SessionCheckpointError(
            SessionCheckpointError.CREATE_FAILED,
            f"session checkpoint could not be written: {type(exc).__name__}: {exc}",
            cause=exc,
        ) from exc


def read_checkpoint_payloads(
    db: Any, session_id: str, *, limit: int = 1000,
) -> list[dict[str, Any]]:
    """Decode every durable checkpoint marker for one session, newest first."""
    rows = db._read_all(
        "SELECT seq, payload_json, created_at FROM session_events "
        "WHERE session_id = ? AND event_type = ? ORDER BY seq DESC LIMIT ?",
        (str(session_id), EVENT_CHECKPOINT_CREATED, limit),
    )
    payloads: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError) as exc:
            raise SessionCheckpointError(
                SessionCheckpointError.RESTORE_FAILED,
                "session checkpoint marker is unreadable",
                cause=exc,
            ) from exc
        decoded = decode_checkpoint_payload(payload)
        decoded["seq"] = int(row["seq"])
        decoded["created_at"] = str(decoded.get("created_at") or row["created_at"])
        payloads.append(decoded)
    return payloads


def restore_checkpoint_on_db(
    db: Any, session_id: str, *, checkpoint_id: str | None = None,
) -> dict[str, Any]:
    """Read back a checkpoint and prove the store still satisfies it; fail-closed."""
    payloads = read_checkpoint_payloads(db, session_id)
    if not payloads:
        raise SessionCheckpointError(
            SessionCheckpointError.NOT_FOUND,
            f"no durable session checkpoint exists for {session_id!r}",
        )
    chosen = payloads[0]
    if checkpoint_id is not None:
        chosen = next(
            (item for item in payloads if item["checkpoint_id"] == str(checkpoint_id)), None,
        )
        if chosen is None:
            raise SessionCheckpointError(
                SessionCheckpointError.NOT_FOUND,
                f"session checkpoint {checkpoint_id!r} does not exist",
            )
    watermark = int(chosen.get("event_watermark") or 0)
    current = event_high_water(db, session_id)
    if current < watermark:
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED,
            "session checkpoint watermark no longer exists in the event log "
            f"(recorded {watermark}, current {current}) — refusing to restore",
        )
    projection = reconcile_event_projection(db, session_id)
    if projection["status"] != "consistent":
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED,
            "session checkpoint restore rejected: live projection diverged from the event stream",
        )
    return chosen


__all__ = [
    "CAUSE_FORKED",
    "CAUSE_INTERRUPTED",
    "CHECKPOINT_SCHEMA",
    "EVENT_CHECKPOINT_CREATED",
    "EVENT_IMPORT_COMPLETE",
    "EVENT_MESSAGE_APPEND",
    "EVENT_SESSION_SEED",
    "EVENT_TURN_END",
    "EVENT_TURN_START",
    "ModelHistoryRepair",
    "SessionCheckpointError",
    "SessionEventTail",
    "SYNTHETIC_MESSAGE_UID_PREFIX",
    "checkpoint_on_db",
    "decode_checkpoint_payload",
    "event_high_water",
    "latest_snapshot_open_tool_call_ids",
    "open_tool_call_ids",
    "read_checkpoint_payloads",
    "read_session_event_tail_on_db",
    "read_valid_session_events",
    "reconcile_event_projection",
    "repair_model_history",
    "repaired_event_view",
    "restore_checkpoint_on_db",
    "scan_open_turns",
    "synthetic_turn_closers",
]
