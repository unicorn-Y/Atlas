"""Single write path for the durable conversation transcript (Atlas SessionDB).

DATA-OWNERS.md (H2.1): the conversation record (messages, tool calls/results,
rewinds, forks) has ONE owner — Hermes ``SessionDB`` — and this module is the
only place outside the engine turn loop that writes to it. Truncate, rewind,
fork, delete and import/export operate DIRECTLY on ``SessionDB``: targets are
SessionDB-native (user-turn ordinals), no Atlas message state is read to decide
what gets written. Callers that still address turns by Atlas message id resolve
the ordinal themselves with :func:`atlas_turn_ordinal` and pass it to
:func:`rewind_user_turn` / :func:`fork_session_through_turn`.

Hermes source: ``atlas_state.py::SessionDB``, ``atlas_state_rewind.py`` and
``atlas_state_portability.py`` at unicorn-Y/hermes-agent@562ad75 (MIT).

SessionDB 以 ``conversation_id`` 为会话身份；本模块不持有 task_id 映射，
会话记录保持纯转录权威（H2.1 单一所有者）。
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import uuid
import shutil
import threading
from collections import OrderedDict
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from atlas.engine.kernel.repair import ToolHistoryError
from atlas.engine.state.atlas_state_events import (
    CAUSE_FORKED,
    CAUSE_INTERRUPTED,
    EVENT_IMPORT_COMPLETE,
    SessionCheckpointError,
    checkpoint_on_db,
    latest_snapshot_open_tool_call_ids,
    read_session_event_tail_on_db,
    read_valid_session_events,
    reconcile_event_projection,
    repair_model_history,
    restore_checkpoint_on_db,
    scan_open_turns,
)

from atlas.session_migration_gate import (
    begin_session_migration,
    finish_session_migration,
    require_migration_settled as _require_migration_settled,
    wait_for_session_migration as _wait_for_session_migration,
)


_SESSION_SNAPSHOT_KEY = "_atlas_session_snapshot"
_SESSION_SNAPSHOT_SCHEMA = 1
_TRANSCRIPT_ROLES = frozenset({"system", "user", "assistant", "tool"})
_SESSION_SNAPSHOT_FIELDS = frozenset({
    "schema_version", "kind", "created_at", "method", "boundary_watermark",
    "source_message_count", "source_first_message_id", "source_last_message_id",
    "summary_sha256", "summary_chars", "state",
})
_SESSION_SNAPSHOT_STATE_FIELDS = frozenset({
    "plan", "todo", "open_tool_call_ids", "turn_context_projection",
    "turn_context_ref_index",
})


class SessionForkOpenTurnError(ValueError):
    """A fork cut lands inside an open turn; refusing avoids a half branch.

    PACK-23/DSH ``fork.ts``: a fork seed may only be produced from a closed
    boundary. The default policy is fail-closed; an explicit
    ``repair_open_turn=True`` closes the *clone's* tail with synthetic
    unknown-outcome tool results instead of copying a dangling call group.
    """

    code = "SESSION_FORK_OPEN_TURN"


def _valid_session_snapshot_manifest(manifest: Any, summary: str) -> bool:
    """Reject incomplete, mistyped, or extended snapshot state at the restore boundary."""
    if not isinstance(manifest, dict) or set(manifest) != _SESSION_SNAPSHOT_FIELDS:
        return False
    if (type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != _SESSION_SNAPSHOT_SCHEMA
            or manifest.get("kind") != "context_compaction"
            or manifest.get("method") != "summary"):
        return False
    if not isinstance(manifest.get("created_at"), str):
        return False
    try:
        datetime.fromisoformat(manifest["created_at"].replace("Z", "+00:00"))
    except ValueError:
        return False
    for field in ("boundary_watermark", "source_message_count", "summary_chars"):
        value = manifest.get(field)
        if type(value) is not int or value < 0:
            return False
    first_id, last_id = (manifest.get("source_first_message_id"),
                         manifest.get("source_last_message_id"))
    if any(value is not None and (not isinstance(value, str) or not value)
           for value in (first_id, last_id)):
        return False
    source_count = manifest["source_message_count"]
    if (source_count == 0 and (first_id is not None or last_id is not None)) or (
            source_count > 0 and (first_id is None or last_id is None)):
        return False
    digest = manifest.get("summary_sha256")
    if (not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        return False
    if manifest["summary_chars"] != len(summary):
        return False
    import hashlib

    if digest != hashlib.sha256(summary.encode("utf-8")).hexdigest():
        return False
    state = manifest.get("state")
    if not isinstance(state, dict) or not set(state).issubset(_SESSION_SNAPSHOT_STATE_FIELDS):
        return False
    for field in ("plan", "todo"):
        if field in state and state[field] is not None and not isinstance(state[field], dict):
            return False
    open_calls = state.get("open_tool_call_ids")
    if open_calls is not None and (
            not isinstance(open_calls, list)
            or any(not isinstance(item, str) or not item for item in open_calls)
            or len(set(open_calls)) != len(open_calls)):
        return False
    projection = state.get("turn_context_projection")
    if projection is not None and (
            not isinstance(projection, list) or len(projection) > 128
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("text"), str)
                or not item["text"].strip()
                or len(item["text"]) > 24_000
                or not isinstance(item.get("current_only", False), bool)
                for item in projection
            )
            or sum(len(item["text"]) for item in projection if isinstance(item, dict)
                   and isinstance(item.get("text"), str)) > 96_000):
        return False
    ref_index = state.get("turn_context_ref_index")
    if ref_index is not None and (
            not isinstance(ref_index, list) or len(ref_index) > 512
            or any(not isinstance(item, str) or not re.fullmatch(r"\[ref:[^\]\r\n]{1,250}\]", item)
                   for item in ref_index)
            or len(set(ref_index)) != len(ref_index)):
        return False
    return True


async def wait_for_session_migration(home: str | Path) -> None:
    """Public compatibility wrapper for callers awaiting legacy migration state."""
    await _wait_for_session_migration(home)


def _open_db(home: str | Path):
    """Borrow the process-wide shared SessionDB for *home* (registry refcount).

    A bare ``SessionDB`` per call minted a new writer connection and ran its
    close-time WAL checkpoint on every transcript operation: one agent turn
    opens/closes the writer 8-10 times (append, readback, projection cache,
    events, usage...). The registry keeps ONE writer per resolved state.db
    alive for as long as this process uses the home, so every operation shares
    the same connection. ``with _open_db(...)`` still releases the per-call
    reference on exit and the registry tears the connection down only when the
    pinned reference (or the last holder) is released.
    """
    _require_migration_settled(home)
    root = Path(home).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    from atlas.engine.state.atlas_state_registry import acquire

    _pin_shared_db(root)
    return acquire(root / "state.db")


# Pin at most this many homes: production keeps one, while a test session that
# builds a temporary home per test must not accumulate open state.db handles.
_MAX_PINNED_HOMES = 8
_PINNED_LOCK = threading.Lock()
_PINNED_DBS: OrderedDict[Path, Any] = OrderedDict()


def _pin_shared_db(root: Path) -> Any:
    """Hold one registry reference per home so the shared writer is not closed between calls."""
    from atlas.engine.state.atlas_state_registry import acquire, release

    with _PINNED_LOCK:
        db = _PINNED_DBS.pop(root, None)
        if db is None:
            while len(_PINNED_DBS) >= _MAX_PINNED_HOMES:
                _stale_root, stale = _PINNED_DBS.popitem(last=False)
                release(stale)
            db = acquire(root / "state.db")
        _PINNED_DBS[root] = db
        return db


def _release_pinned_session_dbs() -> None:
    """Release the pinned registry references (interpreter shutdown / tests)."""
    from atlas.engine.state.atlas_state_registry import release

    with _PINNED_LOCK:
        dbs = list(_PINNED_DBS.values())
        _PINNED_DBS.clear()
    for db in dbs:
        release(db)


atexit.register(_release_pinned_session_dbs)


def _message_for_atlas(message: dict[str, Any]) -> dict[str, Any]:
    """Keep the existing Atlas message wire shape while sourcing its body from SessionDB."""
    metadata = dict(message.get("display_metadata") or {})
    for key in ("tool_name", "tool_call_id", "tool_calls", "reasoning", "reasoning_content",
                "reasoning_details", "codex_reasoning_items", "codex_message_items",
                "_compressed_summary", "finish_reason", "token_count", "display_kind",
                "tool_snapshot"):
        if key in message:
            metadata[key] = message[key]
    timestamp = message.get("timestamp") or message.get("created_at") or ""
    if isinstance(timestamp, (int, float)):
        timestamp = datetime.fromtimestamp(timestamp, UTC).isoformat()
    return {
        "id": str(message.get("message_uid") or message.get("id") or ""),
        "role": str(message.get("role") or "unknown"),
        "content": message.get("content") if message.get("content") is not None else "",
        "metadata": metadata,
        "created_at": timestamp,
    }


def read_session_messages(
    home: str | Path, conversation_id: str, *, limit: int = 100,
    before_id: str | None = None, include_compacted: bool = True,
) -> list[dict[str, Any]]:
    """Read an Atlas-shaped chronological page from the canonical SessionDB transcript."""
    with _open_db(home) as db:
        payload = db.export_session(conversation_id, include_compacted=include_compacted)
    if not payload:
        return []
    messages = [_message_for_atlas(item) for item in payload.get("messages", [])]
    if before_id:
        anchor = next((i for i, item in enumerate(messages) if item["id"] == before_id), None)
        if anchor is None:
            return []
        messages = messages[:anchor]
    return messages[-limit:]


def read_session_all_messages(home: str | Path, conversation_id: str) -> list[dict[str, Any]]:
    with _open_db(home) as db:
        payload = db.export_session(conversation_id, include_compacted=True)
    if not payload:
        return []
    return [_message_for_atlas(item) for item in payload.get("messages", [])]


def read_session_model_messages(home: str | Path, conversation_id: str) -> list[dict[str, Any]]:
    """Read the canonical active model history with SessionDB row identities intact.

    PACK-23 reader-side repair: a run killed or cancelled mid-turn can leave an
    assistant ``tool_calls`` group without its results (or a compaction
    snapshot naming an outstanding call). Providers reject that shape, so the
    *projection* closes those tail calls with deterministic synthetic tool
    results (DSH ``ToolCallRecovery``). The durable ``messages`` rows, FTS,
    rewind and fork are never touched; a later real result replaces the
    synthetic row on the next read because the call is then answered.
    """
    with _open_db(home) as db:
        cached = db.read_projection_cache(conversation_id, "model_history", 1)
        if cached is not None:
            model_history = cached
        else:
            revision = db.projection_revision(conversation_id)
            rows = db._fetch_conversation_rows(
                [conversation_id], db._active_clause(False, False), with_session_id=False,
            )
            model_history = db._rows_to_conversation(
                rows, session_id=conversation_id, include_ancestors=False,
                repair_alternation=False, include_row_ids=True, include_summary_markers=True,
            )
            # Older Atlas writes put tool pairing fields in display_metadata. Promote them
            # before alternation repair so valid tool results are not mistaken for stray rows.
            for message in model_history:
                metadata = message.get("display_metadata")
                if not isinstance(metadata, dict):
                    continue
                for key in ("tool_calls", "tool_call_id", "tool_name", "finish_reason",
                            "reasoning", "reasoning_content", "reasoning_details",
                            "codex_reasoning_items", "codex_message_items", "_compressed_summary",
                            "tool_snapshot", "output_ref", "microcompacted", "masked_content"):
                    if key in metadata and key not in message:
                        message[key] = metadata[key]
            # ``import_error`` rows are imported conversation failures: the user sees
            # them, the model must not replay a reply the original service withdrew,
            # failed, or answered with a template.
            _non_model_kinds = {
                "structured_component", "agent_canvas", "subtask_activity", "import_error",
            }
            model_history = [
                message for message in model_history
                if message.get("display_kind") not in _non_model_kinds
                and (message.get("display_metadata") or {}).get(
                    "display_kind") not in _non_model_kinds
            ]
            from atlas.engine.kernel.repair import normalize_tool_results

            # Corrupt orphan/duplicate receipts are excluded from the model projection;
            # the reader-side repair below pairs a tail's unresolved calls with an
            # explicit unknown-outcome receipt before the next request.
            model_history = normalize_tool_results(
                model_history, require_complete=False, drop_orphan_results=True,
            )
            # The cache holds the canonical projection, never the synthetic repair:
            # a later append invalidates it by revision, and synthetic rows stay
            # derived from (and reproducible against) the durable transcript.
            db.write_projection_cache(
                conversation_id, "model_history", 1, revision, model_history,
            )
        started_ids = latest_snapshot_open_tool_call_ids(db, conversation_id)
        repair_tail = (
            not _session_turn_is_active(conversation_id)
            and _tail_needs_reader_repair(db, conversation_id)
        )
    if not repair_tail:
        # The owning run is still alive (or already closed its tail durably):
        # leave recovery to its own durable pass (see _tail_needs_reader_repair).
        projection = list(model_history)
    else:
        projection = repair_model_history(
            model_history, cause=CAUSE_INTERRUPTED, started_call_ids=started_ids,
        ).messages
    # SUP-G06: canonically hydrate the restored provider projection — tool part
    # order (assistant call group -> its results), file parts -> content blocks,
    # and persisted ToolSearch content validation. The projection cache keeps
    # the raw canonical rows; hydration is a deterministic read-side layer.
    from atlas.engine.session_hydration import hydrate_message_history_from_session

    projection = hydrate_message_history_from_session(projection)
    return resolve_session_attachments(home, conversation_id, projection)


_ATTACHMENT_REF_KEY = "_atlas_attachment_ref"
_ACTIVE_SESSION_TURNS: set[tuple[str, str]] = set()


class SessionAttachmentIntegrityError(ToolHistoryError):
    """A durable attachment ref cannot be safely restored into model history."""


def mark_session_turn_active(conversation_id: str, turn_id: str, active: bool) -> None:
    """Track turns in this process so readers never repair a live in-process run."""
    key = (str(conversation_id), str(turn_id))
    if active:
        _ACTIVE_SESSION_TURNS.add(key)
    else:
        _ACTIVE_SESSION_TURNS.discard(key)


def _session_turn_is_active(conversation_id: str) -> bool:
    """Whether this process still drives one of the conversation's turns.

    A live turn's own recovery pass (``repair_unpaired_tool_calls`` in the
    kernel) must receive the raw unpaired projection so it can append its
    durable receipt; reader-side synthesis would make the call look answered
    and silently skip that receipt. Crash/reopen reads (the process that owns
    the turn is gone) are exactly the case the reader repair exists for.
    """
    conversation_id = str(conversation_id)
    return any(key[0] == conversation_id for key in _ACTIVE_SESSION_TURNS)


def _tail_needs_reader_repair(db: Any, conversation_id: str) -> bool:
    """Whether the durable event log ends inside (or without) a closed turn.

    The kernel's own failure/cancel recovery appends its receipt while the turn
    is still open in memory, then closes the turn durably (``turn/end``). A
    reader must not synthesize a second result for that same tail: the kernel
    would treat the call as answered and skip its durable receipt. When the
    last durable turn boundary is a ``turn/end`` later than the newest
    ``message/append``, the tail was already handled; otherwise — a hard kill
    leaves ``turn/start`` open, and a legacy/imported transcript may have no
    lifecycle events at all — the reader repairs it.
    """
    row = db._read_one(
        "SELECT (SELECT seq FROM session_events WHERE session_id = ? "
        "        AND event_type IN ('turn/start', 'turn/end') "
        "ORDER BY seq DESC LIMIT 1) AS turn_seq, "
        "       (SELECT event_type FROM session_events WHERE session_id = ? "
        "        AND event_type IN ('turn/start', 'turn/end') "
        "ORDER BY seq DESC LIMIT 1) AS turn_type, "
        "       (SELECT COALESCE(MAX(seq), 0) FROM session_events "
        "        WHERE session_id = ? AND event_type = 'message/append') AS message_seq",
        (str(conversation_id), str(conversation_id), str(conversation_id)),
    )
    if row is None or row["turn_seq"] is None:
        return True
    return not (
        row["turn_type"] == "turn/end"
        and int(row["turn_seq"]) > int(row["message_seq"] or 0)
    )


def ensure_session_workspace(home: str | Path, conversation_id: str, workspace: Any) -> None:
    """Record the run's local workspace on the engine session row when absent.

    Durable session queries admit a session by matching its stored ``cwd``
    metadata against the current run's workspace. Kernel runs created bare
    session rows without cwd, so that admission gate could never pass. This
    fills the NULL once per session; an existing cwd is never overwritten
    (``_UPSERT_KEEP_EXISTING_SQL`` COALESCE semantics). SSH workspaces are
    skipped: session queries fail closed for them anyway.
    """
    conversation_id = str(conversation_id or "").strip()
    workspace = str(workspace or "").strip()
    if not conversation_id or not workspace or workspace.startswith("ssh://"):
        return
    with _open_db(home) as db:
        db.ensure_session(conversation_id, "api_server", cwd=workspace)


_ATTACHMENT_REF_PREFIX = "atlas-attachment://"

#: Decoded byte ceilings per attachment kind. Video and documents are far larger
#: than a vision payload; the read route serves up to 32 MiB.
_ATTACHMENT_KIND_LIMITS = {
    "image": 8 * 1024 * 1024,
    "video": 32 * 1024 * 1024,
    "file": 32 * 1024 * 1024,
}

#: Data-URL media types Atlas may persist. Unsupported types fail loudly instead
#: of being dropped: a silently missing attachment is worse than a reject.
_ATTACHMENT_KIND_MEDIA_TYPES = {
    "image": frozenset({
        "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
        "image/avif", "image/heic", "image/bmp",
    }),
    "video": frozenset({"video/mp4", "video/webm", "video/quicktime"}),
    "file": frozenset({"application/pdf", "application/octet-stream"}),
}

_IMAGE_BLOCK_TYPES = frozenset({"image_url", "input_image"})
_VIDEO_BLOCK_TYPES = frozenset({"video_url", "input_video"})
_FILE_BLOCK_TYPES = frozenset({"input_file", "file"})
_IMAGE_SLOT_KEYS = ("image_url", "input_image")
_VIDEO_SLOT_KEYS = ("video_url", "input_video")
_FILE_SLOT_KEYS = ("file_data", "file", "source", "url", "data")
#: Slots that stay a URL object after resolution (providers expect ``{url}``).
_URL_OBJECT_SLOT_KEYS = frozenset({"image_url", "input_image", "video_url", "input_video"})


def _attachment_url_slot(value: Any) -> tuple[dict[str, Any] | None, str, str] | None:
    """Locate one base64 data URL inside a block value.

    Returns ``(holder, key, url)``; ``holder`` is ``None`` when the value itself
    is the URL string. Only ``data:`` URLs are considered: remote URLs, file ids
    and other provider references must stay untouched.
    """
    if isinstance(value, str):
        return (None, "", value) if value.startswith("data:") else None
    if not isinstance(value, dict):
        return None
    for key in ("url", "file_data", "data"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.startswith("data:"):
            return (value, key, candidate)
    for key in ("file", "source"):
        nested = value.get(key)
        found = _attachment_url_slot(nested)
        if found is not None:
            return found
    return None


def _attachment_block_slot(
    block: dict[str, Any],
) -> tuple[str, str, dict[str, Any] | None, str, str] | None:
    """Classify a content block and locate its data URL.

    Returns ``(kind, block_key, holder, holder_key, url)``. ``holder`` is the
    nested object that owns the URL (for ``file``/``source`` shapes), and is
    ``None`` when the block-level value is the URL itself.
    """
    block_type = str(block.get("type") or "").strip().lower()
    if block_type in _IMAGE_BLOCK_TYPES:
        kind, keys = "image", _IMAGE_SLOT_KEYS
    elif block_type in _VIDEO_BLOCK_TYPES:
        kind, keys = "video", _VIDEO_SLOT_KEYS
    elif block_type in _FILE_BLOCK_TYPES:
        kind, keys = "file", _FILE_SLOT_KEYS
    elif not block_type and isinstance(block.get("image_url"), (str, dict)):
        # Legacy typed-less content still carried an ``image_url`` member.
        kind, keys = "image", ("image_url",)
    else:
        return None
    for key in keys:
        value = block.get(key)
        if value is None:
            continue
        found = _attachment_url_slot(value)
        if found is None:
            continue
        holder, holder_key, url = found
        return kind, key, holder, holder_key, url
    return None


def _attachment_metadata(
    block: dict[str, Any], holder: dict[str, Any] | None,
) -> tuple[str | None, int | None]:
    """Read name/size metadata already present on the block (never invented)."""
    name = None
    size = None
    for source in (holder, block):
        if not isinstance(source, dict):
            continue
        if name is None:
            for key in ("name", "filename", "file_name"):
                candidate = source.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    name = candidate.strip()
                    break
        if size is None:
            for key in ("size", "bytes"):
                candidate = source.get(key)
                if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
                    size = candidate
                    break
    return name, size


def _decode_attachment_data_url(url: str, kind: str) -> tuple[str, bytes]:
    """Decode one supported base64 data URL, enforcing the kind's mime and size."""
    limit = _ATTACHMENT_KIND_LIMITS[kind]
    if not url.startswith("data:"):
        raise ValueError(f"{kind} attachment must be a base64 data URL")
    header, separator, encoded = url.partition(",")
    if not separator or ";base64" not in header.lower():
        raise ValueError(f"{kind} attachment must be a base64 data URL")
    media_type = header[5:].split(";", 1)[0].strip().lower()
    if media_type not in _ATTACHMENT_KIND_MEDIA_TYPES[kind]:
        allowed = ", ".join(sorted(_ATTACHMENT_KIND_MEDIA_TYPES[kind]))
        raise ValueError(
            f"unsupported {kind} attachment mime type: {media_type or 'unknown'} "
            f"(allowed: {allowed})"
        )
    # Reject an oversized encoding before allocating its decoded copy.
    if len(encoded) > (limit * 4 // 3) + 8:
        raise ValueError(f"{kind} attachment exceeds the {limit // (1024 * 1024)} MiB limit")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{kind} attachment has invalid base64 data") from exc
    if len(payload) > limit:
        raise ValueError(f"{kind} attachment exceeds the {limit // (1024 * 1024)} MiB limit")
    return media_type, payload


def _store_attachment_bytes(root: Path, payload: bytes) -> str:
    """Write one payload under ``<root>/<sha[:2]>/<sha>``; return its digest."""
    digest = hashlib.sha256(payload).hexdigest()
    destination = root / digest[:2] / digest
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
            raise ValueError("existing durable attachment failed integrity verification")
        return digest
    fd, temporary = tempfile.mkstemp(prefix=".attachment-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if destination.exists():
            if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                raise ValueError("existing durable attachment failed integrity verification")
        else:
            os.replace(temporary, destination)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
    return digest


def store_session_attachment_bytes(home: str | Path, payload: bytes) -> str:
    """Persist raw attachment bytes in the durable store and return the SHA-256.

    The edit-composer path needs the original bytes of file attachments, which
    the transcript only carries as extracted text.  Content addressing keeps
    repeated sends idempotent and lets the existing read-only
    ``/api/attachments/{sha256}`` route serve the bytes back.
    """
    if not isinstance(payload, bytes):
        raise ValueError("attachment payload must be bytes")
    root = Path(home).expanduser().resolve() / "attachments"
    return _store_attachment_bytes(root, payload)


def _attachment_ref(
    digest: str, media_type: str, size: int, name: str | None,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the durable ref dict kept in place of the data URL.

    ``base`` preserves provider fields (e.g. ``detail``) from the replaced
    object; mime/name/size stay beside the ref so a reader can rebuild the data
    URL without consulting the content type of the surrounding block.
    """
    ref = dict(base) if isinstance(base, dict) else {}
    for key in ("url", "file_data", "data"):
        ref.pop(key, None)
    ref["url"] = f"{_ATTACHMENT_REF_PREFIX}{digest}"
    ref["media_type"] = media_type
    ref["size"] = size
    if name:
        ref["name"] = name
    ref[_ATTACHMENT_REF_KEY] = True
    return ref


def persist_session_attachments(
    home: str | Path, conversation_id: str, content: Any,
) -> Any:
    """Persist inline attachment data URLs before a transcript row references them.

    Supports the content-block shapes Atlas and imported providers produce:
    ``image_url``/``input_image`` (images), ``video_url``/``input_video``
    (videos) and ``input_file``/``file`` (PDF and opaque files). Each payload is
    content-addressed under ``<home>/attachments/<sha[:2]>/<sha>`` and replaced
    by an ``atlas-attachment://<sha>`` ref that
    :func:`resolve_session_attachments` restores on every model-history read.

    Unsupported, malformed or oversized payloads raise ``ValueError`` instead of
    being silently dropped.
    """
    if not isinstance(content, list):
        return content
    root = Path(home).expanduser().resolve() / "attachments"
    result = []
    for block in content:
        if not isinstance(block, dict):
            result.append(block)
            continue
        # Nested file/source objects are mutated; copy them so the caller's
        # block is never altered when persistence fails halfway.
        item = copy.deepcopy(block)
        slot = _attachment_block_slot(item)
        if slot is None:
            result.append(item)
            continue
        kind, block_key, holder, holder_key, url = slot
        media_type, payload = _decode_attachment_data_url(url, kind)
        digest = _store_attachment_bytes(root, payload)
        name, recorded_size = _attachment_metadata(item, holder)
        reference = _attachment_ref(
            digest, media_type, recorded_size if recorded_size is not None else len(payload), name,
            base=holder if kind in {"image", "video"} else None,
        )
        if kind in {"image", "video"}:
            # Providers expect a URL object at the image/video slot.
            item[block_key] = reference
        elif holder is not None and holder_key:
            holder[holder_key] = reference
        else:
            item[block_key] = reference
        result.append(item)
    return result


def _restore_attachment_ref(
    ref: dict[str, Any], slot_key: str | None, root: Path,
) -> str:
    """Verify one durable ref and rebuild its base64 data URL."""
    url = ref.get("url")
    if not isinstance(url, str) or not url.startswith(_ATTACHMENT_REF_PREFIX):
        raise SessionAttachmentIntegrityError("invalid durable attachment reference")
    digest = url.removeprefix(_ATTACHMENT_REF_PREFIX)
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise SessionAttachmentIntegrityError("invalid durable attachment reference")
    try:
        payload = (root / digest[:2] / digest).read_bytes()
    except OSError as exc:
        raise SessionAttachmentIntegrityError(
            "durable attachment is missing or unreadable"
        ) from exc
    if hashlib.sha256(payload).hexdigest() != digest:
        raise SessionAttachmentIntegrityError(
            "durable attachment failed integrity verification"
        )
    media_type = str(ref.get("media_type") or "").strip().lower()
    if not media_type:
        if slot_key in _URL_OBJECT_SLOT_KEYS:
            media_type = "image/png"
        else:
            raise SessionAttachmentIntegrityError(
                "durable attachment is missing its media type"
            )
    if not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*", media_type):
        raise SessionAttachmentIntegrityError(
            "durable attachment has an invalid media type"
        )
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"


def _resolve_attachment_value(value: Any, slot_key: str | None, root: Path) -> Any:
    if isinstance(value, dict):
        raw_url = value.get("url")
        is_ref = (
            value.get(_ATTACHMENT_REF_KEY) is True
            or (
                slot_key in _URL_OBJECT_SLOT_KEYS
                and isinstance(raw_url, str)
                and raw_url.startswith(_ATTACHMENT_REF_PREFIX)
            )
        ) and isinstance(raw_url, str)
        if is_ref:
            data_url = _restore_attachment_ref(value, slot_key, root)
            if slot_key in _URL_OBJECT_SLOT_KEYS:
                resolved = dict(value)
                resolved["url"] = data_url
                for key in ("media_type", "size", _ATTACHMENT_REF_KEY):
                    resolved.pop(key, None)
                return resolved
            return data_url
        return {
            key: _resolve_attachment_value(child, key, root)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_resolve_attachment_value(child, slot_key, root) for child in value]
    return value


def resolve_session_attachments(
    home: str | Path, conversation_id: str, messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve and SHA-256 verify durable attachment refs on every history read."""
    root = Path(home).expanduser().resolve() / "attachments"
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        message["content"] = [
            _resolve_attachment_value(block, None, root) for block in content
        ]
    return messages


def record_file_observation(
    home: str | Path, conversation_id: str, path: str, token: dict[str, Any],
) -> None:
    """Persist the last provider version token under its owning session and path."""
    key = "fs-observation:" + hashlib.sha256(
        f"{conversation_id}\0{path}".encode("utf-8")
    ).hexdigest()
    with _open_db(home) as db:
        db.set_meta(key, json.dumps({"session_id": conversation_id, "path": path, "token": token}))


def get_file_observation(
    home: str | Path, conversation_id: str, path: str,
) -> dict[str, Any] | None:
    key = "fs-observation:" + hashlib.sha256(
        f"{conversation_id}\0{path}".encode("utf-8")
    ).hexdigest()
    with _open_db(home) as db:
        raw = db.get_meta(key)
    if not raw:
        return None
    value = json.loads(raw)
    return value.get("token") if value.get("session_id") == conversation_id and value.get("path") == path else None


def begin_session_compaction(
    home: str | Path, conversation_id: str, holder: str, *, ttl_seconds: float = 300.0,
) -> int:
    """Acquire the canonical SessionDB compaction lease and capture its start watermark."""
    with _open_db(home) as db:
        if not db.try_acquire_compression_lock(conversation_id, holder, ttl_seconds):
            raise RuntimeError("SessionDB compaction is already active for this conversation")
        try:
            watermark = int(db.get_active_message_watermark(conversation_id))
            db.append_session_event(conversation_id, "compaction/start", {
                "holder": holder, "watermark": watermark,
            })
            return watermark
        except BaseException:
            db.release_compression_lock(conversation_id, holder)
            raise


def abort_session_compaction(home: str | Path, conversation_id: str, holder: str) -> None:
    """Release an acquired compaction lease when preparation or publication fails."""
    with _open_db(home) as db:
        try:
            db.append_session_event(conversation_id, "compaction/end", {
                "holder": holder, "reason": "aborted",
            })
        finally:
            db.release_compression_lock(conversation_id, holder)


def compact_session_messages(
    home: str | Path, conversation_id: str, holder: str, watermark: int,
    held_messages: list[dict[str, Any]], compacted_messages: list[dict[str, Any]], *,
    tail_count: int = 0, carried_messages: list[dict[str, Any]] | None = None,
    snapshot_state: dict[str, Any] | None = None,
) -> int:
    """Publish model compaction and its recoverable snapshot atomically.

    ``snapshot_state`` carries runtime boundary fields that are not part of the
    user-facing transcript (for example plan/todo state and pending tool-call IDs).
    The generated snapshot manifest is stored in display metadata on the summary
    message, in the same SessionDB transaction that archives the old transcript.
    """
    from atlas.engine.agent.conversation_compression_archive import coverage_for_commit
    from atlas.engine.agent.context_compressor import stamp_db_persisted_markers

    import hashlib

    summary = next((item for item in compacted_messages
                    if item.get("_compressed_summary") or (
                        item.get("role") == "user" and isinstance(item.get("content"), str)
                        and item["content"].startswith("[Conversation continuation summary]"))), None)
    if summary is not None:
        summary_text = str(summary.get("content") or "")
        state = dict(snapshot_state or {})
        ref_index = state.get("turn_context_ref_index")
        if isinstance(ref_index, list):
            missing_refs = [ref for ref in ref_index if isinstance(ref, str) and ref not in summary_text]
            if missing_refs:
                summary_text = (summary_text.rstrip() +
                                "\n\n[Retained context refs for searchable audit]\n" +
                                " ".join(missing_refs))
                summary["content"] = summary_text
        source_ids = [str(item.get("message_uid") or item.get("id") or item.get("_row_id"))
                      for item in held_messages
                      if item.get("message_uid") or item.get("id") or item.get("_row_id") is not None]
        manifest = {
            "schema_version": _SESSION_SNAPSHOT_SCHEMA,
            "kind": "context_compaction",
            "created_at": datetime.now(UTC).isoformat(),
            "method": "summary",
            "boundary_watermark": int(watermark),
            "source_message_count": len(source_ids),
            "source_first_message_id": source_ids[0] if source_ids else None,
            "source_last_message_id": source_ids[-1] if source_ids else None,
            "summary_sha256": hashlib.sha256(summary_text.encode("utf-8")).hexdigest(),
            "summary_chars": len(summary_text),
            "state": state,
        }
        display_metadata = dict(summary.get("display_metadata") or {})
        display_metadata[_SESSION_SNAPSHOT_KEY] = manifest
        summary["display_metadata"] = display_metadata

    with _open_db(home) as db:
        try:
            if not db.refresh_compression_lock(conversation_id, holder):
                raise RuntimeError("SessionDB compaction lease expired before publication")
            covered_ids, unresolved_held = coverage_for_commit(
                db, conversation_id, held_messages,
            )
            count = db.archive_and_compact(
                conversation_id, compacted_messages, watermark=watermark,
                lock_holder=holder, tail_count=tail_count,
                carried_messages=carried_messages,
                covered_ids=covered_ids, unresolved_held=unresolved_held,
            )
            stamp_db_persisted_markers(compacted_messages)
            return int(count)
        except BaseException:
            with suppress(Exception):
                db.append_session_event(conversation_id, "compaction/end", {
                    "holder": holder, "reason": "aborted",
                })
            raise
        finally:
            db.release_compression_lock(conversation_id, holder)


def detect_orphaned_compactions(home: str | Path, conversation_id: str) -> list[dict[str, Any]]:
    """Return durable ``compaction/start`` brackets with no matching ``compaction/end``.

    Read-only projection over the session event log. A start without an end for
    the same holder means the run died between lease acquisition and publication
    (crash, kill, power loss) — the lease TTL will expire on its own, but the
    orphan is detectable from the transcript instead of inferred from lock rows.
    """
    with _open_db(home) as db:
        events = db.list_session_events(conversation_id, after_seq=0, limit=10_000)
    open_brackets: dict[str, dict[str, Any]] = {}
    for event in events:
        kind = str(event.get("event_type") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        holder = str(payload.get("holder") or "")
        if kind == "compaction/start" and holder:
            open_brackets[holder] = {
                "holder": holder,
                "watermark": payload.get("watermark"),
                "start_seq": event.get("seq"),
            }
        elif kind == "compaction/end" and holder:
            open_brackets.pop(holder, None)
    return list(open_brackets.values())


def restore_session_snapshot(home: str | Path, conversation_id: str) -> dict[str, Any] | None:
    """Restore from the newest durable summary snapshot plus following active rows.

    SessionDB compaction leaves one active continuation-summary row and the
    post-boundary tail. This projection starts at that row rather than replaying
    archived transcript generations. Legacy summaries without a manifest remain
    resumable and are surfaced with ``legacy=True``.
    """
    messages = read_session_model_messages(home, conversation_id)
    anchor = None
    manifest: dict[str, Any] | None = None
    legacy = False
    for index, message in enumerate(messages):
        metadata = message.get("display_metadata")
        candidate = metadata.get(_SESSION_SNAPSHOT_KEY) if isinstance(metadata, dict) else None
        if isinstance(candidate, dict):
            content = message.get("content")
            if not isinstance(content, str):
                raise ValueError("Invalid session snapshot: summary content is not text")
            if not _valid_session_snapshot_manifest(candidate, content):
                raise ValueError("Invalid session snapshot: manifest integrity check failed")
            anchor, manifest, legacy = index, dict(candidate), False
        elif message.get("_compressed_summary"):
            anchor, manifest, legacy = index, None, True
    if anchor is None:
        return None
    from atlas.engine.session_hydration import read_persisted_token_usage_baseline

    return {
        "snapshot": manifest,
        "snapshot_message": dict(messages[anchor]),
        "messages": [dict(item) for item in messages[anchor:]],
        "post_snapshot_count": max(0, len(messages) - anchor - 1),
        "legacy": legacy,
        # SUP-G06: a compaction snapshot is also a cold-resume boundary; keep
        # the persisted usage baseline visible before the first model request.
        "token_usage_baseline": read_persisted_token_usage_baseline(home, conversation_id),
    }


def latest_session_message_id(
    home: str | Path, conversation_id: str, *, role: str | None = None,
    run_id: str | None = None,
) -> str | None:
    """Newest message id, optionally restricted to the current kernel run.

    Without ``run_id`` a failed turn can pick the previous turn's assistant row
    (there is no new one) and later update its citations with this turn's data.
    """
    with _open_db(home) as db:
        messages = db.get_messages(conversation_id, limit=20, latest=True, include_compacted=True)
    for message in reversed(messages):
        if role is not None and message.get("role") != role:
            continue
        if run_id is not None:
            metadata = message.get("display_metadata")
            if not isinstance(metadata, dict):
                raw = message.get("metadata")
                metadata = raw if isinstance(raw, dict) else {}
            if str(metadata.get("kernel_run_id") or "") != str(run_id):
                continue
        message_id = message.get("message_uid") or message.get("id")
        if message_id is not None:
            return str(message_id)
    return None


def record_failed_attempt(
    home: str | Path, conversation_id: str, *, category: str, detail: str,
    model: str | None = None, run_id: str | None = None,
) -> int | None:
    """Make a run that failed before producing a message replayable.

    A run can die before any transcript row exists — an unknown model id, a
    provider that rejects the request. Without this the session has no events at
    all, so "it failed" lives only in the live socket: nothing durable says what
    was attempted or why it stopped. Recorded as its own event type so a replay
    can show the attempt without inventing a message row.
    """
    if not str(conversation_id or "").strip():
        return None
    try:
        with _open_db(home) as db:
            if db.get_session(conversation_id) is None:
                db.ensure_session(conversation_id, "api_server")
            if run_id:
                # One durable failure fact per run. The run event funnel can be
                # re-entered by a retry/cleanup path; replay must not show two
                # "attempt failed" rows for the same attempt.
                try:
                    existing = db.list_session_events(conversation_id, after_seq=0, limit=5000)
                except (sqlite3.Error, OSError, ValueError, TypeError):
                    existing = []
                for row in reversed(existing):
                    if str(row.get("event_type") or "") != "attempt/failed":
                        continue
                    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                    if str(payload.get("run_id") or "") == str(run_id):
                        return int(row.get("seq") or 0)
            return db.append_session_event(conversation_id, "attempt/failed", {
                "category": str(category or ""),
                "detail": str(detail or "")[:2000],
                "model": model,
                "run_id": run_id,
            })
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RuntimeError):
        # never turn a failure report into a new failure
        return None


def append_session_event(
    home: str | Path, conversation_id: str, event_type: str, payload: dict[str, Any],
) -> int:
    """Append one durable lifecycle event without changing transcript messages."""
    with _open_db(home) as db:
        return db.append_session_event(conversation_id, event_type, payload)


def append_inbox_enqueue_with_receipt(
    home: str | Path, conversation_id: str, payload: dict[str, Any],
) -> tuple[str, int, bool]:
    """Atomically append an inbox event or return the existing request receipt."""
    with _open_db(home) as db:
        return db.append_inbox_enqueue_with_receipt(conversation_id, payload)


def claim_inbox_start(
    home: str | Path, conversation_id: str, *, event_id: str, lane: str,
    run_id: str, request_id: str | None = None,
) -> tuple[int | None, str | None, bool]:
    """Atomically claim one durable inbox event for one worker run."""
    with _open_db(home) as db:
        return db.claim_inbox_start(
            conversation_id, event_id=event_id, lane=lane,
            run_id=run_id, request_id=request_id,
        )


def cancel_inbox_if_unstarted(
    home: str | Path, conversation_id: str, *, event_id: str,
    lane: str, request_id: str | None = None, reason: str | None = None,
) -> bool:
    """Atomically cancel one queued item only while it remains unstarted."""
    with _open_db(home) as db:
        return db.cancel_inbox_if_unstarted(
            conversation_id, event_id=event_id, lane=lane, request_id=request_id,
            reason=reason,
        )


def edit_inbox_if_unstarted(
    home: str | Path, conversation_id: str, *, event_id: str, lane: str,
    content: str, previous_content: str | None = None,
    request_id: str | None = None,
) -> str:
    """Atomically append an edit only while the queued item is unstarted."""
    with _open_db(home) as db:
        return db.edit_inbox_if_unstarted(
            conversation_id, event_id=event_id, lane=lane, content=content,
            previous_content=previous_content, request_id=request_id,
        )


def reorder_inbox_if_unstarted(
    home: str | Path, conversation_id: str, *, event_id: str, lane: str,
    ordered_ids: list[str],
) -> str:
    """Atomically persist one lane's full order while the moved item is unstarted."""
    with _open_db(home) as db:
        return db.reorder_inbox_if_unstarted(
            conversation_id, event_id=event_id, lane=lane, ordered_ids=ordered_ids,
        )


def read_session_events(
    home: str | Path, conversation_id: str, *, after_seq: int = 0, limit: int = 1000,
) -> list[dict[str, Any]]:
    """Close stale turns on read, then return lifecycle events without transcript rewrites.

    Truncated/undecodable event rows are never returned to a reader (the torn
    physical tail is invisible above this layer); use
    :func:`read_session_event_tail` to inspect what was skipped. The synthetic
    ``turn/end`` closer lands in the append-only event log only, never in
    ``messages``.
    """
    with _open_db(home) as db:
        events, _truncated = read_valid_session_events(db, conversation_id, limit=10_000)
        open_turns = scan_open_turns(events)
        stale_turns = {
            turn_id for turn_id, opened in open_turns.items()
            if (str(conversation_id), turn_id) not in _ACTIVE_SESSION_TURNS
            and not _turn_process_is_alive(opened.get("payload") or {})
        }
        if stale_turns:
            db.repair_interrupted_turns(conversation_id, stale_turns)
        rows, _page_truncated = read_valid_session_events(
            db, conversation_id, after_seq=after_seq, limit=limit,
        )
    return rows


def read_session_event_tail(
    home: str | Path, conversation_id: str, *, after_seq: int = 0, limit: int = 1000,
) -> dict[str, Any]:
    """Pure (never-writing) append-only tail view with synthetic closers.

    Returns the durable event page, the deterministic ``turn/end`` closers a
    reader must apply for an open tail, the seqs of skipped truncated rows, and
    the open turn ids. Repeated calls over an unchanged log return identical
    closers (idempotent read-side repair).
    """
    with _open_db(home) as db:
        tail = read_session_event_tail_on_db(
            db, conversation_id, after_seq=after_seq, limit=limit,
        )
    return {
        "events": tail.events,
        "synthetic_closers": tail.synthetic_closers,
        "truncated_seqs": tail.truncated_seqs,
        "open_turn_ids": tail.open_turn_ids,
    }


def read_session_event_page(
    home: str | Path, conversation_id: str, *, after_seq: int = 0, limit: int = 100,
) -> dict[str, Any]:
    """Read one bounded page of the durable session-event stream.

    This is the read-side contract shared by SDK hosts: rows are the canonical
    ``SessionDB.list_session_events`` records (``seq``/``session_id``/
    ``event_type``/``payload``/``created_at``), ordered by ``seq`` and strictly
    after ``after_seq``. ``next_cursor`` is the last returned ``seq`` only when
    another page exists, so a host can reopen a conversation and replay without
    duplicating or skipping a row.
    """
    if type(after_seq) is not int or after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    rows = read_session_events(home, conversation_id, after_seq=after_seq, limit=limit + 1)
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "events": page,
        "has_more": has_more,
        "next_cursor": int(page[-1]["seq"]) if has_more and page else None,
    }


def replay_session_events(
    home: str | Path,
    conversation_id: str,
    *,
    after_seq: int = 0,
    latest_turn_only: bool = True,
    max_events: int = 10_000,
) -> dict[str, Any]:
    """Rebuild the live turn/step/model-stream state from the durable journal.

    This is the cold-replay half of the journal contract: a process that starts
    after a crash reads the same rows a live client received and reconstructs
    the active turn, its steps, the latest streamed text (the current turn only
    by default) and the attempt audits. Reasoning text is never rehydrated —
    only its character count — matching the read-surface privacy rule.

    ``after_seq`` returns the same reconstruction restricted to rows after that
    cursor, which an incremental client can merge into its existing state.
    """
    if type(after_seq) is not int or after_seq < 0:
        raise ValueError("after_seq must be a non-negative integer")
    if type(max_events) is not int or not 1 <= max_events <= 20_000:
        raise ValueError("max_events must be between 1 and 20000")
    events = read_session_events(home, conversation_id, limit=max_events)
    truncated = len(events) >= max_events
    latest_turn_start = 0
    latest_turn_id = ""
    for row in events:
        if str(row.get("event_type") or "") == "turn/start":
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            seq = int(row.get("seq") or 0)
            if seq >= latest_turn_start:
                latest_turn_start = seq
                latest_turn_id = str(payload.get("turn_id") or f"turn:{seq}")

    turns: list[dict[str, Any]] = []
    open_turns: dict[str, dict[str, Any]] = {}
    stream_text: list[str] = []
    stream_refusal: list[str] = []
    reasoning_chars = 0
    tool_argument_chars = 0
    stream_turn_id = latest_turn_id
    stream_last_seq = 0
    attempts: list[dict[str, Any]] = []
    steps: dict[str, list[dict[str, Any]]] = {}
    replayed = 0
    for row in events:
        seq = int(row.get("seq") or 0)
        if seq <= after_seq:
            continue
        kind = str(row.get("event_type") or "")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        replayed += 1
        if kind == "turn/start":
            turn_id = str(payload.get("turn_id") or f"turn:{seq}")
            turn = {
                "turnId": turn_id, "turn": payload.get("turn"),
                "startSeq": seq, "endSeq": None, "endReason": None,
            }
            turns.append(turn)
            open_turns[turn_id] = turn
            steps[turn_id] = []
            stream_turn_id = turn_id
            stream_text.clear()
            stream_refusal.clear()
            reasoning_chars = 0
            tool_argument_chars = 0
            stream_last_seq = seq
        elif kind == "turn/end":
            turn_id = str(payload.get("turn_id") or "")
            turn = open_turns.pop(turn_id, None)
            if turn is not None:
                turn["endSeq"] = seq
                turn["endReason"] = str(payload.get("reason") or "completed")
        elif kind == "step/start":
            turn_id = str(payload.get("turn_id") or stream_turn_id)
            steps.setdefault(turn_id, []).append({
                "step": payload.get("step"), "startSeq": seq,
                "endSeq": None, "endReason": None,
            })
        elif kind == "step/end":
            turn_id = str(payload.get("turn_id") or stream_turn_id)
            rows = steps.setdefault(turn_id, [])
            target = payload.get("step")
            for item in reversed(rows):
                if item["step"] == target and item["endSeq"] is None:
                    item["endSeq"] = seq
                    item["endReason"] = str(payload.get("reason") or "response")
                    break
        elif kind == "model/stream":
            event_type = str(payload.get("type") or "")
            if latest_turn_only and latest_turn_start and seq < latest_turn_start:
                continue
            stream_last_seq = seq
            stream_turn_id = stream_turn_id or ""
            if event_type in {"text_delta", "refusal_delta"}:
                target = stream_refusal if event_type == "refusal_delta" else stream_text
                value = payload.get("delta")
                if isinstance(value, str):
                    target.append(value)
            elif event_type == "reasoning_delta":
                reasoning_chars += len(str(payload.get("delta") or ""))
            elif event_type == "tool_call_delta":
                tool_argument_chars += len(str(payload.get("arguments") or ""))
            elif event_type in {"attempt_discarded", "attempt_committed"}:
                attempts.append({
                    "seq": seq, "event": event_type,
                    "attempt": payload.get("attempt"),
                    "category": payload.get("category"),
                    "retry": payload.get("retry"),
                    "partialTextChars": len(str(payload.get("partial_text") or "")),
                })
            elif event_type.startswith("StreamRecovery") or event_type in {
                "RecoveryAnchorSelected", "TailDiscarded", "RetryStarted",
            }:
                attempts.append({"seq": seq, "event": event_type,
                                 "attempt": payload.get("attempt")})
            elif event_type == "stream_recovery":
                attempts.append({"seq": seq, "event": event_type,
                                 "attempt": payload.get("attempt")})
    active_turn = max(open_turns.values(), key=lambda item: item["startSeq"], default=None)
    return {
        "session_id": conversation_id,
        "high_water": max((int(row.get("seq") or 0) for row in events), default=0),
        "after_seq": after_seq,
        "replayed_events": replayed,
        "truncated": truncated,
        "latest_turn_only": latest_turn_only,
        "turns": turns,
        "steps": steps,
        "active_turn": active_turn,
        "model_stream": {
            "turn_id": stream_turn_id,
            "text": "".join(stream_text),
            "refusal": "".join(stream_refusal),
            "text_chars": sum(len(item) for item in stream_text),
            "reasoning_chars": reasoning_chars,
            "tool_argument_chars": tool_argument_chars,
            "last_seq": stream_last_seq,
        },
        "attempts": attempts,
    }


def claim_session_admission(
    home: str | Path,
    conversation_id: str,
    *,
    request_id: str = "session-lifecycle-ensure",
    workspace: str | None = None,
    owner_epoch: int | None = None,
) -> dict[str, Any]:
    """Admit and start one lifecycle claim in the durable admissions ledger.

    The session lifecycle registry is an in-process state machine; this is its
    durable half. A cold activation admits a ``queue`` intent request and claims
    it against the session's current runtime generation, so two processes that
    race the same session have a FIFO/fence outcome instead of both reporting
    ready. Repeated calls with the same request id are idempotent: an already
    started or terminal row is returned unchanged.
    """
    session_id = str(conversation_id or "").strip()
    if not session_id:
        raise ValueError("conversation_id must not be empty")
    request_key = str(request_id or "").strip()
    if not request_key:
        raise ValueError("request_id must not be empty")
    epoch = int(owner_epoch if owner_epoch is not None else time.time())
    with _open_db(home) as db:
        if db.get_session(session_id) is None:
            db.ensure_session(session_id, "api_server")
        row, created = db.admit(
            principal_id="session-lifecycle",
            session_id=session_id,
            request_id=request_key,
            payload={"workspace": workspace or "", "kind": "ensure_ready"},
            owner_epoch=epoch,
            intent="queue",
        )
        if str(row.get("status") or "") == "queued":
            generation = int(db.runtime_generation(session_id) or 0)
            try:
                row = db.claim_admission(row["admission_id"], epoch, generation)
            except Exception as exc:  # noqa: BLE001 - the row is the honest result
                return {**row, "created": created, "claimed": False,
                        "claim_error": type(exc).__name__}
    return {**row, "created": created, "claimed": True}


def read_session_inbox_events(
    home: str | Path, conversation_id: str, *, after_seq: int = 0, limit: int = 1000,
) -> tuple[list[dict[str, Any]], int]:
    """Read the inbox event stream without scanning or repairing unrelated turn history."""
    with _open_db(home) as db:
        return db.list_inbox_events(conversation_id, after_seq=after_seq, limit=limit)


def classify_retry_recovery(
    events: list[dict[str, Any]], *, run_id: str,
) -> dict[str, Any]:
    """Classify the last durable model attempt without replaying uncertain work.

    A started request without a terminal attempt audit has an unknown remote
    outcome. A discarded attempt with retry=true is only scheduled; the next
    request is known not to have started yet. This function is read-only so a
    host can choose an explicit recovery policy before starting new work.
    """
    attempts = [
        event for event in events
        if event.get("event_type") == "model/attempt"
        and isinstance(event.get("payload"), dict)
        and str(event["payload"].get("run_id") or "") == str(run_id)
    ]
    attempts.sort(key=lambda event: int(event.get("seq") or 0))
    if not attempts:
        return {"state": "none", "run_id": str(run_id)}

    payloads = [event["payload"] for event in attempts]
    latest = payloads[-1]
    status = str(latest.get("status") or "")
    retry_decision = next((
        payload for payload in reversed(payloads)
        if payload.get("status") == "discarded" and payload.get("retry") is True
    ), None)
    budget = {}
    if retry_decision is not None:
        for key in (
            "retry_budget_attempts_used_after_decision",
            "retry_budget_attempts_remaining",
            "retry_budget_wait_s_used_after_decision",
            "retry_budget_wait_s_remaining",
        ):
            if key in retry_decision:
                budget[key] = retry_decision[key]

    if status == "started":
        return {
            "state": "outcome_unknown", "run_id": str(run_id),
            "attempt_id": str(latest.get("attempt_id") or ""),
            "attempt": int(latest.get("attempt") or 0), **budget,
        }
    if (status == "discarded"
            and (latest.get("category") == "cancelled"
                 or latest.get("retry_denied_reason") == "cancelled")):
        # Local cancellation terminates this process's wait, but does not prove
        # the provider did not finish or apply a non-idempotent request.
        return {
            "state": "outcome_unknown", "run_id": str(run_id),
            "attempt_id": str(latest.get("attempt_id") or ""),
            "attempt": int(latest.get("attempt") or 0),
            "attempt_status": status, "outcome_reason": "cancelled_locally",
            **budget,
        }
    if status == "discarded" and latest.get("retry") is True:
        return {
            "state": "retry_scheduled_not_started", "run_id": str(run_id),
            "attempt_id": str(latest.get("attempt_id") or ""),
            "attempt": int(latest.get("attempt") or 0), **budget,
        }
    return {
        "state": "settled" if status in {"committed", "discarded"} else "state_unknown",
        "run_id": str(run_id), "attempt_id": str(latest.get("attempt_id") or ""),
        "attempt": int(latest.get("attempt") or 0), "attempt_status": status,
    }


def _turn_process_is_alive(payload: dict[str, Any]) -> bool:
    """Avoid repairing a live turn; PID reuse is rejected by its process creation token."""
    pid = payload.get("process_id")
    started = payload.get("process_started_at")
    if type(pid) is not int or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if not isinstance(started, (int, float)):
        return False
    try:
        import psutil

        return abs(psutil.Process(pid).create_time() - float(started)) < 0.01
    except ImportError:
        return False
    except (psutil.Error, OSError, ValueError, TypeError) as exc:
        # Access denied is not evidence that the owner died; missing and reused PIDs are.
        if type(exc).__name__ == "AccessDenied":
            return True
        return False


def latest_session_message(
    home: str | Path, conversation_id: str, *, role: str | None = None,
) -> dict[str, Any] | None:
    """Latest message (Atlas shape) of one session, optionally filtered by role.

    同一套稳定 ID 体系：返回的 ``id`` 是 SessionDB ``message_uid``（legacy 行
    回落 row id），与 :func:`latest_session_message_id` / run_drive 的
    ``done.message_id`` 同源 —— UM02/T02.2 真实捕获（memory.capture）用它在
    消息持久化之后取稳定 ID + 原文 + 发生时间，不另造第二套 ID。

    压缩摘要行（``_compressed_summary``）不是真实发言，显式跳过：只有 summary
    时不得伪装成有原话（原消息行保留在 SessionDB 中，原始捕获在原消息层早已
    完成，不受压缩影响）。
    """
    with _open_db(home) as db:
        messages = db.get_messages(conversation_id, limit=50, latest=True, include_compacted=True)
    for message in reversed(messages):
        if message.get("_compressed_summary"):
            continue
        if role is None or message.get("role") == role:
            return _message_for_atlas(message)
    return None


def update_session_assistant_message(
    home: str | Path, conversation_id: str, message_id: str, *,
    content: str, metadata_patch: dict[str, Any],
) -> bool:
    """Attach presentation metadata to a persisted assistant message without changing model history."""
    with _open_db(home) as db:
        return bool(db.update_message_content_and_metadata(
            conversation_id, message_id, content=content, metadata_patch=metadata_patch,
        ))


def session_message_evidence(
    home: str | Path, conversation_id: str | None, message_id: str,
) -> dict[str, Any] | None:
    """Return canonical role/time evidence for a stable SessionDB message UID."""
    with _open_db(home) as db:
        if conversation_id:
            row = db._read_one(
                "SELECT message_uid, role, timestamp FROM messages "
                "WHERE session_id=? AND (message_uid=? OR id=?) LIMIT 1",
                (conversation_id, message_id, message_id),
            )
        else:
            row = db._read_one(
                "SELECT message_uid, role, timestamp FROM messages "
                "WHERE message_uid=? OR id=? LIMIT 1", (message_id, message_id),
            )
    return dict(row) if row is not None else None


def append_session_message(
    home: str | Path, conversation_id: str, role: str, content: Any,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Append an auxiliary visible message (for example a hook denial) to SessionDB.

    One write transaction: the bare session-row upsert, the message row, the
    ``message/append`` event and the session counters all commit together
    (PACK-23). The durable message uid is minted here and returned without a
    second read transaction.
    """
    from atlas.engine.agent.message_metadata import mint_uid
    from atlas.engine.state.atlas_state_messages import split_message_metadata

    role = str(role or "").strip()
    if role not in _TRANSCRIPT_ROLES:
        raise ValueError(f"Unsupported transcript role: {role or '(empty)'}")
    if not str(conversation_id or "").strip():
        raise ValueError("conversation_id must not be empty")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("message metadata must be an object")
    fields, display_metadata = split_message_metadata(metadata)
    message_uid = mint_uid()
    with _open_db(home) as db:
        db.append_message(
            conversation_id, role, content=content,
            display_metadata=display_metadata or None,
            message_uid=message_uid, ensure_session=True, **fields,
        )
    if role == "tool":
        # SUP-G03: a completed tool result is the authoritative source of stable
        # session capability tags. Collection is best effort and records only
        # the closed feature vocabulary — never raw output or metadata values.
        try:
            from atlas.engine.session_features import record_features_from_tool_result

            record_features_from_tool_result(
                home, conversation_id,
                fields.get("tool_name") or (metadata or {}).get("tool_name"),
                content,
                display_metadata,
                tool_search_mode=(metadata or {}).get("tool_search_mode"),
            )
        except Exception:  # noqa: BLE001 - feature accounting must never fail a turn
            pass
    return message_uid


def append_user_message_before_model(
    home: str | Path, conversation_id: str, content: Any,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Synchronously commit a user turn before its first model request.

    ``append_session_message`` returns only after the SessionDB write transaction
    commits. Keep this deliberately synchronous: callers must await/finish it before
    starting a model request, so a killed process remains resumable from the prompt.
    """
    return append_session_message(home, conversation_id, "user", content, metadata)


def append_session_messages(
    home: str | Path, conversation_id: str, messages: list[dict[str, Any]],
) -> list[str]:
    """Append an ordered assistant/tool event batch in one durable transaction.

    This is intended for the assistant tool-call message and its tool results when
    they are already available together. For streaming events use
    :func:`append_session_message` in event order; each call commits before returning.
    The returned IDs follow input order and are the DB row IDs assigned by SessionDB.
    """
    if not messages:
        return []
    if not str(conversation_id or "").strip():
        raise ValueError("conversation_id must not be empty")
    for index, source in enumerate(messages):
        if not isinstance(source, dict):
            raise ValueError(f"session transcript event {index} must be an object")
        role = str(source.get("role") or "").strip()
        if role not in _TRANSCRIPT_ROLES:
            raise ValueError(f"Unsupported transcript role at event {index}: {role or '(empty)'}")
        if "content" not in source:
            raise ValueError(f"session transcript event {index} requires content")
    with _open_db(home) as db:
        rows: list[dict[str, Any]] = []
        for source in messages:
            item = dict(source)
            role = str(item.pop("role", "")).strip()
            item["role"] = role
            item["display_metadata"] = dict(item.pop("display_metadata", {}) or {})
            item["display_metadata"].update(dict(item.pop("metadata", {}) or {}))
            rows.append(item)
        db.append_messages_batch(conversation_id, rows, ensure_session=True)
        result = [str(item.get("message_uid") or item.get("_row_id") or "") for item in rows]
    try:
        from atlas.engine.session_features import record_features_from_tool_result

        for item in rows:
            if item.get("role") != "tool":
                continue
            metadata = item.get("display_metadata") if isinstance(item.get("display_metadata"), dict) else {}
            record_features_from_tool_result(
                home, conversation_id,
                item.get("tool_name") or metadata.get("tool_name"),
                item.get("content"),
                metadata,
                tool_search_mode=metadata.get("tool_search_mode"),
            )
    except Exception:  # noqa: BLE001 - feature accounting must never fail a turn
        pass
    return result


def list_session_previews(home: str | Path, *, limit: int = 1000) -> dict[str, str]:
    with _open_db(home) as db:
        sessions = db.cached_read(
            "session_previews",
            (limit,),
            lambda: [
                {"id": str(item["id"]), "preview": str(item.get("preview") or "")}
                for item in db.list_sessions_rich(
                    limit=limit, include_children=True, include_archived=True, include_hidden=True,
                    project_compression_tips=False,
                )
            ],
        )
    return {item["id"]: item["preview"] for item in sessions}


_FTS_QUERY_INSTANCE = uuid4().hex


def search_session_messages(
    home: str | Path, query: str, *, limit: int = 20,
) -> list[dict[str, Any]]:
    with _open_db(home) as db:
        return _search_session_messages(db, query, limit=limit)


def search_session_message_page(
    home: str | Path, query: str, *, limit: int, cursor: str,
) -> dict[str, Any]:
    from atlas.session_projection import (
        SessionCursorError, decode_cursor, next_cursor, snapshot_corpus_generation,
    )

    request = {"query": query, "limit": limit}
    with _open_db(home) as db:
        snapshot = snapshot_corpus_generation(db)
        if not snapshot.stable or not snapshot.generation:
            raise SessionCursorError("Search index is rebuilding", "SESSION_QUERY_STALE_CURSOR")
        context = {
            "instance": _FTS_QUERY_INSTANCE, "scope": "session-message-fts",
            "request": request, "generation": snapshot.generation,
        }
        offset = decode_cursor(cursor, **context) if cursor else 0
        if offset > snapshot.message_count:
            raise SessionCursorError("Search cursor position exceeds the indexed corpus")
        items = _search_session_messages(db, query, limit=limit + 1, offset=offset)
        if snapshot_corpus_generation(db).generation != snapshot.generation:
            raise SessionCursorError("Search index changed during paging", "SESSION_QUERY_STALE_CURSOR")
        return {
            "items": items[:limit],
            "next_cursor": next_cursor(offset=offset + limit, has_more=len(items) > limit, **context),
        }


def _search_session_messages(db: Any, query: str, *, limit: int, offset: int = 0) -> list[dict[str, Any]]:
    matches = db.search_messages(query, limit=limit, offset=offset)
    output = []
    for item in matches:
        row = db._read_one(
            "SELECT message_uid FROM messages WHERE id=? AND session_id=?",
            (item.get("id"), item.get("session_id")),
        )
        mapped = _message_for_atlas({
            "id": (row[0] if row else None) or item.get("id"),
            "role": item.get("role"), "timestamp": item.get("timestamp"),
        })
        output.append({
            "id": mapped["id"],
            "conversation_id": str(item.get("session_id") or ""),
            "role": str(item.get("role") or "unknown"),
            "created_at": mapped["created_at"],
            "content": str(item.get("snippet") or ""),
            "snippet": str(item.get("snippet") or ""),
        })
    return output


@dataclass(frozen=True)
class MigrationReport:
    status: str
    imported_sessions: int = 0
    imported_messages: int = 0
    ignored_existing_sessions: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "imported_sessions": self.imported_sessions,
            "imported_messages": self.imported_messages,
            "ignored_existing_sessions": self.ignored_existing_sessions,
            "error": self.error,
        }


class _SessionImportValidationError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _copy_sqlite_backup(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        sqlite3.connect(target).close()
        return
    with closing(sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
    _match_sqlite_header_counters(source, target)


def _match_sqlite_header_counters(source: Path, target: Path) -> None:
    """Make a fresh SQLite backup byte-identical to a quiescent source.

    ``Connection.backup`` writes a valid copy but resets the file change
    counter (header offsets 24/92) to 1, so the backup is logically identical
    while differing in two bytes. Audited backups are expected to be verbatim
    snapshots; copying those counters back yields exactly what a file copy of a
    checkpointed database would contain. The destination has no -wal journal,
    so a matching change-counter/version-valid-for pair marks it self-contained.
    """
    try:
        with source.open("rb") as handle:
            source_header = handle.read(100)
        if len(source_header) < 100 or not source_header.startswith(b"SQLite format 3\x00"):
            return
        with target.open("r+b") as handle:
            target_header = handle.read(100)
            if len(target_header) < 100 or not target_header.startswith(b"SQLite format 3\x00"):
                return
            handle.seek(24)
            handle.write(source_header[24:28])
            handle.seek(92)
            handle.write(source_header[92:96])
    except OSError:
        # Best-effort cosmetic parity; the backup itself is already complete.
        return


def _existing_session_ids(state_db: Path) -> set[str]:
    if not state_db.is_file():
        return set()
    with closing(sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True)) as conn:
        tables = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
            )
        }
        if "sessions" not in tables:
            raise RuntimeError("SessionDB transcript preflight found no sessions table")
        return {str(row[0]) for row in conn.execute("SELECT id FROM sessions")}


def _legacy_timestamp(value: Any) -> Any:
    """Convert Atlas SQLite UTC timestamps to Hermes' accepted datetime value."""
    if value is None or value == "":
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("Atlas transcript timestamp is invalid")
        return value
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            numeric = float(value)
        except ValueError:
            numeric = None
        if numeric is not None:
            if not math.isfinite(numeric):
                raise ValueError("Atlas transcript timestamp is invalid")
            return numeric
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Atlas transcript timestamp is invalid") from exc
    else:
        raise ValueError("Atlas transcript timestamp is invalid")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).timestamp()


def _timestamp_epoch(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return parsed.timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return _timestamp_epoch(_legacy_timestamp(value))
    return None


def _publish_staged_database(stage_db: Path, target: Path, stage_dir: Path) -> None:
    """Replace main/WAL/SHM as one quiesced set, restoring exact originals on failure."""
    originals: dict[Path, Path] = {}
    published = False
    try:
        for suffix in ("", "-wal", "-shm"):
            current = Path(f"{target}{suffix}")
            if current.exists():
                saved = stage_dir / f"original{suffix or '.db'}"
                os.replace(current, saved)
                originals[current] = saved
        os.replace(stage_db, target)
        published = True
    except Exception:
        if published:
            Path(target).unlink(missing_ok=True)
        for current, saved in originals.items():
            if saved.exists():
                os.replace(saved, current)
        raise
    # The old WAL/SHM must never be visible beside the new main database.
    for saved in originals.values():
        with suppress(OSError):
            saved.unlink(missing_ok=True)


def _decoded(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _verify_imported_session(db: Any, expected: dict[str, Any]) -> None:
    session_id = str(expected["id"])
    actual = db.export_session(session_id, include_inactive=True)
    if actual is None:
        raise _SessionImportValidationError("session_missing")
    expected_messages = expected.get("messages") or []
    actual_messages = actual.get("messages") or []
    if len(actual_messages) != len(expected_messages):
        raise _SessionImportValidationError("message_count")
    expected_started_at = _timestamp_epoch(expected.get("started_at"))
    actual_started_at = _timestamp_epoch(actual.get("started_at"))
    if expected_started_at is not None and (
        actual_started_at is None or abs(expected_started_at - actual_started_at) > 1e-6
    ):
        raise _SessionImportValidationError("session_started_at")
    for expected_message, actual_message in zip(expected_messages, actual_messages, strict=True):
        for field in ("role", "content", "tool_name", "tool_call_id", "tool_calls",
                      "display_metadata"):
            expected_value = _decoded(expected_message.get(field))
            actual_value = _decoded(actual_message.get(field))
            if field == "display_metadata":
                expected_value = expected_value or {}
                actual_value = actual_value or {}
            if expected_value != actual_value:
                raise _SessionImportValidationError(f"message_{field}")
        expected_uid = expected_message.get("message_uid")
        actual_uid = actual_message.get("message_uid")
        if expected_uid and str(actual_uid or "") != str(expected_uid):
            raise _SessionImportValidationError("message_uid")
        expected_timestamp = _timestamp_epoch(expected_message.get("timestamp"))
        actual_timestamp = _timestamp_epoch(actual_message.get("timestamp"))
        if expected_timestamp is not None and (
            actual_timestamp is None or abs(expected_timestamp - actual_timestamp) > 1e-6
        ):
            raise _SessionImportValidationError("message_timestamp")
    if expected.get("parent_session_id") and str(actual.get("parent_session_id") or "") != str(
        expected["parent_session_id"]
    ):
        raise _SessionImportValidationError("branch_parent")
    expected_config = _decoded(expected.get("model_config")) or {}
    actual_config = _decoded(actual.get("model_config")) or {}
    if not isinstance(expected_config, dict):
        expected_config = {}
    if not isinstance(actual_config, dict):
        actual_config = {}
    anchor = expected_config.get("_branch_message_id")
    if anchor:
        parent_id = str(expected.get("parent_session_id") or expected_config.get("_branched_from") or "")
        parent = db.export_session(parent_id, include_inactive=True) if parent_id else None
        parent_messages = (parent or {}).get("messages") or []
        parent_uids = {
            str(item.get("message_uid") or item.get("id") or "") for item in parent_messages
        }
        if str(anchor) not in parent_uids:
            raise _SessionImportValidationError("branch_anchor_missing")
        if str(actual_config.get("_branch_message_id") or "") != str(anchor):
            raise _SessionImportValidationError("branch_anchor_mismatch")


async def migrate_legacy_sessions(home: str | Path, memory_store: Any, *,
                                  backup_root: str | Path | None = None) -> MigrationReport:
    """Back up both stores, stage missing Atlas transcripts, verify, then publish SessionDB.

    Any imported content is validated in the staged database before the canonical state file
    is replaced. Existing Atlas session IDs remain authoritative and are counted as ignored.
    The caller owns startup health state and user-facing failure notification.
    """
    from atlas.config import get_config

    # Two distinct stores, each bound to its own single-purpose name (PACK-23 B4):
    # the legacy MemoryStore SQLite file and the canonical SessionDB. The old code
    # wrote ``atlas_path = get_config().db_path`` and then reassigned ``atlas_path``
    # to ``<home>/state.db``; the overwritten variable made the legacy backup a
    # second copy of state.db and the store being migrated had no backup at all.
    legacy_store_db = Path(get_config().db_path).expanduser()
    session_db_path = Path(home).expanduser().resolve() / "state.db"
    try:
        same_store = legacy_store_db.resolve() == session_db_path
    except OSError:
        same_store = False
    if same_store:
        # Importing a store into itself would duplicate every row and/or
        # overwrite the source mid-migration: fail closed before any write.
        return MigrationReport(
            "failed",
            error="会话迁移失败（preflight）：legacy store 与 canonical SessionDB 指向同一个数据库",
        )
    begin_session_migration(session_db_path.parent)
    stage_dir: Path | None = None
    settled = False
    phase = "preflight"
    try:
        # T01.3：经 MemoryStore 公开只读方法取 DISTINCT 会话清单
        # （authority-map 1.0，不再直摸 memory_store._db）。
        atlas_ids = {str(cid) for cid in await memory_store.list_conversation_ids()}
        original_session_ids = await asyncio.to_thread(_existing_session_ids, session_db_path)
        pending_ids = atlas_ids - original_session_ids
        ignored_existing = len(atlas_ids & original_session_ids)
        if not pending_ids:
            finish_session_migration(session_db_path.parent, "ready")
            settled = True
            return MigrationReport("ready", ignored_existing_sessions=ignored_existing)

        timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        phase = "backup"
        session_db_path.parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(prefix=".session-migration-", dir=session_db_path.parent))
        stage_db = stage_dir / "state.db"
        backup_dir = (
            Path(backup_root).expanduser() / timestamp
            if backup_root is not None
            else session_db_path.parent / "backup" / timestamp
        )
        backup_dir.mkdir(parents=True, exist_ok=False)
        # SQLite backup APIs are blocking file I/O; keep them off the event loop.
        # The atlas.sqlite3 backup must come from the legacy store — never from
        # the canonical state.db (the B4 variable-overwrite regression).
        await asyncio.to_thread(
            _copy_sqlite_backup, legacy_store_db, backup_dir / "atlas.sqlite3",
        )
        await asyncio.to_thread(
            _copy_sqlite_backup, session_db_path, backup_dir / "state.db",
        )
        await asyncio.to_thread(_copy_sqlite_backup, session_db_path, stage_db)
        phase = "import"
        conversations = await memory_store.list_conversations(limit=None)
        # Gather the legacy rows on the loop (the MemoryStore API is async), then
        # keep every blocking SessionDB/SQLite operation in one worker thread.
        legacy_rows: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for conversation in conversations:
            conversation_id = str(conversation.get("id") or "")
            if not conversation_id:
                continue
            legacy = await memory_store.get_messages_with_rowid(conversation_id)
            if legacy:
                legacy_rows.append((conversation, legacy))

        def _stage_import() -> dict[str, Any]:
            nonlocal phase
            from atlas.engine.state.atlas_state import SessionDB

            with SessionDB(db_path=stage_db) as db:
                existing_rows = db._read_all("SELECT id, title FROM sessions")
                existing = {str(row[0]) for row in existing_rows}
                used_titles = {str(row[1]) for row in existing_rows if row[1] is not None}
                payloads: list[dict[str, Any]] = []
                staged_ignored_existing = 0
                for conversation, legacy in legacy_rows:
                    conversation_id = str(conversation.get("id") or "")
                    if not conversation_id:
                        continue
                    if conversation_id in existing:
                        staged_ignored_existing += 1
                        continue
                    title = str(conversation.get("title") or "对话")
                    if title in used_titles:
                        suffix = f" · Atlas {conversation_id[:8]}"
                        unique_title = f"{title}{suffix}"
                        if unique_title in used_titles:
                            unique_title = f"{title} · Atlas {conversation_id}"
                        sequence = 2
                        while unique_title in used_titles:
                            unique_title = f"{title} · Atlas {conversation_id} ({sequence})"
                            sequence += 1
                        title = unique_title
                    used_titles.add(title)
                    messages = []
                    for row in legacy:
                        try:
                            metadata = row.get("metadata") or "{}"
                            metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
                        except (TypeError, ValueError):
                            metadata = {}
                        metadata = metadata if isinstance(metadata, dict) else {}
                        messages.append({
                            "role": str(row.get("role") or "unknown"),
                            "content": row.get("content") or "",
                            "message_uid": str(row.get("id") or "") or None,
                            "timestamp": _legacy_timestamp(row.get("created_at")),
                            "tool_name": metadata.get("tool_name"),
                            "tool_call_id": metadata.get("tool_call_id"),
                            "tool_calls": metadata.get("tool_calls"),
                            "display_metadata": metadata,
                        })
                    payloads.append({
                        "id": conversation_id, "title": title,
                        "source": conversation.get("source") or "atlas_import",
                        "parent_session_id": conversation.get("parent_conversation_id"),
                        "started_at": _legacy_timestamp(conversation.get("created_at")),
                        "model_config": {
                            "atlas_import": True,
                            **({"_branched_from": conversation["parent_conversation_id"]}
                               if conversation.get("parent_conversation_id") else {}),
                            **({"_branch_message_id": conversation["fork_message_id"]}
                               if conversation.get("fork_message_id") else {}),
                        },
                        "messages": messages,
                    })
                if not payloads:
                    return {
                        "payloads": 0,
                        "ignored_existing": staged_ignored_existing,
                    }
                result = db.import_sessions(payloads)
                if not result.get("ok") or result.get("imported") != len(payloads):
                    raise RuntimeError(f"SessionDB import rejected: {result.get('errors', result)}")
                phase = "verify"
                for payload in payloads:
                    _verify_imported_session(db, payload)
                # Imports copy message rows in bulk and therefore have no
                # per-message ``message/append`` event. Mark the transcript as
                # seeded so same-source reconciliation can tell an intentional
                # import apart from a lost double write, and checkpoints stay
                # fail-closed without refusing every migrated session.
                for payload in payloads:
                    db.append_session_event(
                        str(payload["id"]), EVENT_IMPORT_COMPLETE,
                        {"source": "atlas_legacy", "message_count": len(payload["messages"])},
                    )
                return {
                    "payloads": len(payloads),
                    "imported": int(result["imported"]),
                    "imported_messages": sum(len(payload["messages"]) for payload in payloads),
                    "ignored_existing": staged_ignored_existing,
                }

        staged = await asyncio.to_thread(_stage_import)
        staged_ignored_existing = int(staged.get("ignored_existing") or 0)
        if not staged["payloads"]:
            finish_session_migration(session_db_path.parent, "ready")
            settled = True
            return MigrationReport(
                "ready", ignored_existing_sessions=staged_ignored_existing,
            )
        imported = int(staged["imported"])
        imported_messages = int(staged["imported_messages"])

        def _checkpoint_and_cleanup() -> None:
            with closing(sqlite3.connect(stage_db)) as staged_conn:
                staged_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for sidecar in (Path(f"{stage_db}-wal"), Path(f"{stage_db}-shm")):
                sidecar.unlink(missing_ok=True)

        await asyncio.to_thread(_checkpoint_and_cleanup)
        phase = "publish"
        await asyncio.to_thread(_publish_staged_database, stage_db, session_db_path, stage_dir)
        finish_session_migration(session_db_path.parent, "ready")
        settled = True
        return MigrationReport(
            "ready", imported, imported_messages,
            ignored_existing_sessions=staged_ignored_existing,
        )
    except asyncio.CancelledError:
        finish_session_migration(session_db_path.parent, "failed")
        settled = True
        raise
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, KeyError) as exc:
        finish_session_migration(session_db_path.parent, "failed")
        settled = True
        return MigrationReport(
            "failed", error=(
                f"会话迁移失败（{phase}）：{exc.code}"
                if isinstance(exc, _SessionImportValidationError)
                else f"会话迁移失败（{phase}）：{type(exc).__name__}"
            ),
        )
    finally:
        if not settled:
            finish_session_migration(session_db_path.parent, "failed")
        if stage_dir is not None:
            shutil.rmtree(stage_dir, ignore_errors=True)


def capture_session(home: str | Path, conversation_id: str) -> dict[str, Any] | None:
    """Direct SessionDB read/export of one full session payload (导出)."""
    with _open_db(home) as db:
        return db.export_session(conversation_id, include_inactive=True)


def capture_portable_session(home: str | Path, conversation_id: str) -> dict[str, Any] | None:
    """Self-describing cross-machine/cross-profile envelope for one conversation segment.

    The canonical identity of the conversation is its compression lineage: the envelope carries the
    ordered ``lineage_session_ids`` of the whole chain plus this segment's rows, identity columns, events
    and visibility flags. Export every segment with :func:`capture_portable_lineage` when the move must
    re-attach the chain (a strict import refuses a lineage it cannot complete).
    """
    with _open_db(home) as db:
        identity = db.resolve_conversation_identity(conversation_id)
        if identity is None:
            return None
        return db.export_portable_session(identity["session_id"], include_inactive=True)


def capture_portable_lineage(home: str | Path, conversation_id: str) -> list[dict[str, Any]]:
    """Every segment of one conversation's lineage as portable envelopes (root → tip)."""
    with _open_db(home) as db:
        return db.export_portable_lineage(conversation_id, include_inactive=True)


def _portability_payload(payload: dict[str, Any]):
    """``(session payload, portable envelope or None)`` for a raw export or a self-describing envelope."""
    from atlas.engine.state.atlas_state_portability import (
        SESSION_PORTABILITY_FORMAT, SessionPortabilityError, _portable_envelope)

    if "format" in payload or "session" in payload:
        fmt = payload.get("format")
        if fmt is not None and fmt != SESSION_PORTABILITY_FORMAT:
            raise SessionPortabilityError(
                "foreign_format", f"payload format {fmt!r} is not Atlas conversation portability")
        envelope = _portable_envelope(payload)
        return envelope["session"], payload
    return payload, None


def restore_session(home: str | Path, payload: dict[str, Any] | None) -> None:
    """Direct SessionDB write: replace a session with an exported payload (导入).

    The import is validated in a disposable database before the live row is
    deleted: the old order (delete, then import) permanently destroyed the
    session whenever the payload was rejected. If the import still fails after
    validation, the pre-delete export is put back.

    A self-describing portable envelope is accepted too: its events (checkpoints
    included) are imported with the rows and its message identity/flags round-trip.
    The probe additionally runs the canonical conversation-coverage report, so a
    structurally incomplete payload (an orphan tool result, a split display
    generation) is refused before the live row is touched.
    """
    if not payload:
        return
    session_payload, envelope = _portability_payload(payload)
    session_id = str(session_payload.get("id") or "")
    from atlas.engine.state.atlas_state import SessionDB

    def _import(db, payloads):
        if envelope is not None:
            return db.import_portable_sessions(payloads)
        return db.import_sessions(payloads)

    with tempfile.TemporaryDirectory(prefix=".atlas-restore-probe-") as probe_dir:
        with SessionDB(db_path=Path(probe_dir) / "state.db") as probe:
            probe_result = _import(probe, [payload])
            if not probe_result.get("ok") or probe_result.get("imported") != 1:
                raise RuntimeError(
                    f"Atlas session restore rejected: {probe_result.get('errors', probe_result)}"
                )
            coverage = probe.validate_conversation_coverage(session_id)
            if not coverage["ok"]:
                raise RuntimeError(
                    f"Atlas session restore rejected: durable coverage gaps {coverage['gaps']}")
    with _open_db(home) as db:
        previous = db.export_session(session_id, include_inactive=True) if session_id else None
        if session_id:
            db.delete_session(session_id)
        result = _import(db, [payload])
        if not result.get("ok") or result.get("imported") != 1:
            if previous:
                db.import_sessions([previous])
            raise RuntimeError(f"Atlas session restore failed: {result.get('errors', result)}")
        if session_id:
            # Bulk row copy again: record the seed so same-source reconciliation
            # and checkpoints can distinguish this transcript from a lost write.
            db.append_session_event(session_id, EVENT_IMPORT_COMPLETE, {
                "source": "restore",
                "message_count": len(session_payload.get("messages") or []),
            })
            identity = db.resolve_conversation_identity(session_id)
            if identity is None:
                raise RuntimeError(f"Atlas session restore lost the conversation identity of {session_id!r}")


def delete_session(home: str | Path, conversation_id: str) -> bool:
    """Direct SessionDB write: remove one session and its transcript (删除)."""
    with _open_db(home) as db:
        return db.delete_session(conversation_id)


def atlas_turn_ordinal(
    messages: list[dict[str, Any]], message_id: str, *, through_target: bool,
) -> int | None:
    """Resolve a message id inside a caller-supplied message list to the
    SessionDB user-turn ordinal it addresses.

    Pure adapter math for the transition period (DATA-OWNERS step 2): counts
    user messages before ``message_id`` (``through_target=False`` — rewind
    starts AT that turn) or through it (``through_target=True`` — fork keeps
    that turn). Returns None when the id is not in the list.
    """
    target = next((index for index, item in enumerate(messages)
                   if str(item.get("id")) == message_id), None)
    if target is None:
        return None
    span = messages[:target + 1] if through_target else messages[:target]
    return sum(1 for item in span if item.get("role") == "user")


def rewind_user_turn(
    home: str | Path, conversation_id: str, user_ordinal: int,
) -> dict[str, Any] | None:
    """Direct SessionDB write: export a redo snapshot, then rewind the durable
    transcript to just before user turn ``user_ordinal`` (0 = oldest).

    The durable coverage plan is validated FIRST (target user index present, no
    unknown tool-result gap in the retained prefix): a rewind that cannot be
    proven safe refuses before the redo snapshot is taken or any row changes.
    The rewind itself remains one SessionDB operation and appends its
    ``messages.deactivated`` event, so the redo snapshot is the pre-rewind
    transcript and the event projection stays causal.
    """
    from atlas.engine.state.atlas_state_rewind import RewindCoverageError, RewindTargetUnavailableError

    with _open_db(home) as db:
        plan = db.validate_rewind_coverage(conversation_id, user_ordinal)
        if not plan["ok"]:
            raise RewindCoverageError(
                "durable rewind coverage is incomplete: " + ", ".join(plan["gaps"]))
        snapshot = db.export_session(conversation_id, include_inactive=True)
        if snapshot is None:
            return None
        try:
            db.rewind_user_turn(conversation_id, user_ordinal, validate_coverage=False)
        except RewindTargetUnavailableError:
            raise
        return snapshot


def fork_session_through_turn(
    home: str | Path, source_id: str, fork_id: str, user_turns: int, *,
    branch_message_id: str | None = None,
    preamble: dict[str, Any] | None = None,
    repair_open_turn: bool = False,
) -> None:
    """Direct SessionDB write: clone the durable transcript through the first
    ``user_turns`` user turns. The cut point is computed from the SessionDB
    transcript itself, never from Atlas state.

    ``preamble`` (an optional raw SessionDB message dict) is imported as the
    clone's FIRST message — the fork's context summary must sit ahead of the
    carried-over transcript, before the next user message.

    Fail-closed open-turn guard (PACK-23): a cut that would inherit an
    unanswered tool call (or a trailing tool result without its assistant
    answer) refuses with :class:`SessionForkOpenTurnError` before any row is
    written, so a fork can never surface as a half branch. ``repair_open_turn``
    is the explicit alternative policy: the clone's tail receives the DSH
    forked-cause synthetic tool results and its source transcript stays intact.
    """
    with _open_db(home) as db:
        payload = db.export_session(source_id, include_inactive=True)
        if payload is None:
            return
        transcript = payload.get("messages", [])
        seen_users = 0
        stop = len(transcript)
        for index, item in enumerate(transcript):
            if item.get("role") == "user":
                if seen_users >= user_turns:
                    stop = index
                    break
                seen_users += 1
        prefix = transcript[:stop]
        open_turn = bool(prefix) and _has_open_turn(prefix)
        repair = None
        if open_turn:
            if not repair_open_turn:
                raise SessionForkOpenTurnError(
                    "Cannot fork a session through an open turn: the cut inherits an "
                    "unanswered tool call or a trailing tool result. Retry with "
                    "repair_open_turn=True to close the clone's tail with synthetic "
                    "unknown-outcome results."
                )
            repair = repair_model_history(prefix, cause=CAUSE_FORKED)
            prefix = repair.messages
        model_config = payload.get("model_config") or {}
        if isinstance(model_config, str):
            try:
                model_config = json.loads(model_config)
            except ValueError:
                model_config = {}
        cloned = {
            **payload, "id": fork_id, "parent_session_id": source_id,
            "title": f"{str(payload.get('title') or '对话')[:80]} · 分支 {fork_id[:6]}",
            "model_config": {**model_config, "_branched_from": source_id,
                             "_branch_message_id": branch_message_id},
            "messages": ([preamble] if preamble else []) + prefix,
        }
        result = db.import_sessions(
            [cloned],
            session_events=[{
                "session_id": fork_id,
                "event_type": "session/end-seed",
                "payload": {
                    "inherited": True,
                    "source_session_id": source_id,
                    "source_message_count": len(prefix),
                    # Present only under the explicit repair policy, so the
                    # default fork payload stays byte-compatible with readers
                    # that pin its exact shape.
                    **({
                        "repaired_open_turn": True,
                        "synthetic_tool_results": [
                            item["tool_call_id"] for item in repair.synthesized_tool_results
                        ],
                    } if repair is not None else {}),
                },
            }],
        )
        if not result.get("ok") or result.get("imported") != 1:
            raise RuntimeError(f"Atlas session fork failed: {result.get('errors', result)}")


def copy_goal_state(home: str | Path, source_id: str, fork_id: str) -> bool:
    """Copy goal context to a branch without inheriting the parent's authority.

    A branch gets an independent goal identity and full planning progress, but
    automatic continuation is disarmed until the user explicitly resumes it.
    """
    from dataclasses import replace
    from atlas.engine.goals import GoalManager

    source = GoalManager(source_id, home=home).state
    if source is None:
        return False
    target = GoalManager(fork_id, home=home)
    if target.state is not None:
        return False
    target._state = replace(
        source, goal_id=uuid.uuid4().hex, revision=0, armed=False, owner="", armed_at=0.0,
    )
    target._base_revision = 0
    target._base_goal_id = None
    target._save()
    return True


def _has_open_turn(messages: list[dict[str, Any]]) -> bool:
    """Whether a transcript prefix ends before its assistant turn is complete.

    Tool calls are paired by call id because multiple calls can be outstanding in
    one assistant message and their results can arrive in any order. A trailing
    ``user`` message is a valid fork boundary (the branch starts at that prompt
    and has no assistant answer yet); a trailing ``tool`` result without a
    closing assistant answer, or an unanswered tool call, is not.
    """
    pending: set[str] = set()
    last_role: str | None = None
    for message in messages:
        role = str(message.get("role") or "")
        if role == "assistant":
            raw_calls = message.get("tool_calls") or []
            if isinstance(raw_calls, str):
                try:
                    raw_calls = json.loads(raw_calls)
                except (TypeError, ValueError):
                    raw_calls = []
            if isinstance(raw_calls, list):
                for call in raw_calls:
                    if isinstance(call, dict) and call.get("id"):
                        pending.add(str(call["id"]))
        elif role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            if call_id:
                pending.discard(call_id)
        if role not in {"system", "developer"}:
            last_role = role
    return bool(pending) or last_role == "tool"


def create_session_checkpoint(
    home: str | Path, conversation_id: str, *, label: str | None = None,
) -> dict[str, Any]:
    """Durably checkpoint one session; every failure is fail-closed (PACK-23).

    DSH ``session-checkpoint-policy`` checkpoint rejections must never be
    skipped: the caller gets a :class:`SessionCheckpointError` with a stable
    code and must not cross its model/tool side-effect boundary. The marker and
    the projection re-verification share one write transaction, so a rejected
    checkpoint leaves no partial row behind.
    """
    try:
        with _open_db(home) as db:
            return checkpoint_on_db(db, conversation_id, label=label)
    except SessionCheckpointError:
        raise
    except Exception as exc:  # noqa: BLE001 - storage failure is the fail-closed signal
        raise SessionCheckpointError(
            SessionCheckpointError.CREATE_FAILED,
            f"session checkpoint could not be created: {type(exc).__name__}: {exc}",
            cause=exc,
        ) from exc


def restore_session_checkpoint(
    home: str | Path, conversation_id: str, *, checkpoint_id: str | None = None,
) -> dict[str, Any]:
    """Read back a checkpoint and prove the store still satisfies it; fail-closed."""
    try:
        with _open_db(home) as db:
            return restore_checkpoint_on_db(db, conversation_id, checkpoint_id=checkpoint_id)
    except SessionCheckpointError:
        raise
    except Exception as exc:  # noqa: BLE001 - restore failure must never degrade to a silent resume
        raise SessionCheckpointError(
            SessionCheckpointError.RESTORE_FAILED,
            f"session checkpoint could not be restored: {type(exc).__name__}: {exc}",
            cause=exc,
        ) from exc


def reconcile_session_transcript(home: str | Path, conversation_id: str) -> dict[str, Any]:
    """Read-only event-projection vs ``messages`` same-source reconciliation, plus durable coverage.

    The canonical conversation-coverage report rides along under ``coverage``: an event-consistent
    transcript can still hold an unpaired tool result or two active generations of one logical message,
    and the caller gets both verdicts from one read-only pass. The report never mutates.
    """
    with _open_db(home) as db:
        result = reconcile_event_projection(db, conversation_id)
        result["coverage"] = db.validate_conversation_coverage(conversation_id)
        return result


def list_branch_tree(home: str | Path, conversation_id: str) -> list[dict[str, Any]]:
    """Return the explicit Hermes branch lineage around one session."""
    with _open_db(home) as db:
        session = db.get_session(conversation_id)
        if session is None:
            return []
        sessions = []
        offset = 0
        while True:
            page = db.list_sessions_rich(
                include_children=True, include_archived=True, include_hidden=True,
                limit=1000, offset=offset, project_compression_tips=False,
            )
            sessions.extend(page)
            if len(page) < 1000:
                break
            offset += len(page)
    by_id = {str(item.get("id")): item for item in sessions}
    by_id[conversation_id] = {**by_id.get(conversation_id, {}), **session}
    for item in by_id.values():
        config = item.get("model_config") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except ValueError:
                config = {}
        item["_branch_config"] = config if isinstance(config, dict) else {}
    branched = {
        key: value for key, value in by_id.items()
        if value["_branch_config"].get("_branched_from")
    }
    root = conversation_id
    ancestors: set[str] = set()
    while root not in ancestors:
        ancestors.add(root)
        parent = str(by_id.get(root, {}).get("parent_session_id") or "")
        if parent not in by_id or root not in branched:
            break
        root = parent
    output: list[dict[str, Any]] = []
    pending = [root]
    seen: set[str] = set()
    while pending:
        current = pending.pop(0)
        if current in seen and current != root:
            continue
        seen.add(current)
        item = by_id.get(current)
        if item is None:
            continue
        output.append({
            "id": current, "parent_session_id": item.get("parent_session_id"),
            "title": item.get("title") or "未命名对话",
            "branch_message_id": item["_branch_config"].get("_branch_message_id"),
        })
        pending.extend(sorted(
            key for key, child in branched.items()
            if child.get("parent_session_id") == current and key not in seen
        ))
    return output


def goal_command(
    home: str | Path, conversation_id: str, command: str, *,
    expected_goal_id: str | None = None, expected_revision: int | None = None,
) -> dict[str, Any]:
    """Apply Atlas per-session /goal command and return its continuation prompt."""
    from atlas.engine.goal_command import GoalCommandResult, dispatch_goal_command, is_goal_control
    from atlas.engine.goals import GoalManager, GoalRevisionConflict

    manager = GoalManager(conversation_id, home=home)
    previous = manager.state
    try:
        if expected_goal_id is not None or expected_revision is not None:
            manager.check_revision(expected_goal_id, expected_revision)
        result = dispatch_goal_command(
            manager, command, authorize_gate=lambda: "Goal gates require explicit approval.")
    except GoalRevisionConflict as exc:
        result = GoalCommandResult(str(exc), error=True)
    state = manager.state
    normalized = command.strip().split(maxsplit=1)[0].casefold() if command.strip() else ""
    event = None
    if normalized in {"pause", "resume", "clear", "stop", "done"}:
        event = "goal.paused" if normalized == "pause" else (
            "goal.resumed" if normalized == "resume" else "goal.cleared"
        )
    elif not is_goal_control(command) and state and (
            previous is None or previous.status == "cleared"):
        event = "goal.created"
    elif not is_goal_control(command) and state and previous and previous.goal != state.goal:
        event = "goal.replaced"
    if event and not result.error:
        record_goal_event(home, conversation_id, event, {"goal": state.goal if state else ""})
    return {
        "output": result.output, "prompt": result.prompt, "kickoff": result.kickoff,
        "error": result.error,
        "goal": ({"text": state.goal, "status": state.status, "turns_used": state.turns_used,
                  "max_turns": state.max_turns, "subgoals": state.subgoals,
                  "completed_subgoals": state.completed_subgoals,
                  "goal_id": state.goal_id, "revision": state.revision}
                 if state is not None else None),
    }


def evaluate_goal_after_turn(
    home: str | Path, conversation_id: str, response: str, judge=None,
) -> dict[str, Any]:
    """Evaluate the persisted per-session goal after an assistant turn."""
    from atlas.engine.goals import GoalManager

    manager = GoalManager(conversation_id, home=home)
    if not manager.is_active():
        return {"status": manager.state.status if manager.state else None,
                "should_continue": False, "continuation_prompt": None,
                "verdict": "inactive", "message": ""}
    return manager.evaluate_after_turn(response or "", judge=judge)


def goal_state(home: str | Path, conversation_id: str) -> dict[str, Any] | None:
    """Return the persisted goal state for a conversation or automation session."""
    from atlas.engine.goals import GoalManager

    state = GoalManager(conversation_id, home=home).state
    return json.loads(state.to_json()) if state is not None else None


def set_goal(home: str | Path, conversation_id: str, goal: str) -> dict[str, Any]:
    """Create or replace a goal in the per-session state store."""
    from atlas.engine.goals import GoalManager

    manager = GoalManager(conversation_id, home=home)
    state = manager.set(goal)
    return json.loads(state.to_json())


def mutate_goal(
    home: str | Path, conversation_id: str, action: str, reason: str = "user-paused",
) -> dict[str, Any] | None:
    """Apply a per-session done, pause, resume, or clear action."""
    from atlas.engine.goals import GoalManager

    manager = GoalManager(conversation_id, home=home)
    if action == "pause":
        state = manager.pause(reason)
    elif action == "resume":
        state = manager.resume()
    elif action == "done":
        manager.mark_done(reason)
        state = manager.state
    elif action == "clear":
        manager.clear()
        state = None
    else:
        raise ValueError(f"unsupported goal action: {action}")
    return json.loads(state.to_json()) if state is not None else None


def record_goal_event(
    home: str | Path, conversation_id: str, event: str,
    data: dict[str, Any] | None = None, run_id: str | None = None,
) -> dict[str, Any]:
    """Append audit-only goal history in SessionDB state metadata."""
    with _open_db(home) as db:
        key = f"goal-events:{conversation_id}"
        events = json.loads(db.get_meta(key) or "[]")
        if not isinstance(events, list):
            events = []
        sequence = max(
            (int(item.get("sequence", -1)) for item in events if isinstance(item, dict)),
            default=-1,
        ) + 1
        record = {
            "event_id": f"{conversation_id}:{sequence}",
            "sequence": sequence,
            "event": event,
            "timestamp": datetime.now(UTC).isoformat(),
            "data": data or {},
        }
        if run_id:
            record["run_id"] = run_id
        events.append(record)
        db.set_meta(key, json.dumps(events[-200:], ensure_ascii=False))
        return record


def goal_events(
    home: str | Path, conversation_id: str, run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read audit-only goal events from SessionDB state metadata."""
    with _open_db(home) as db:
        events = json.loads(db.get_meta(f"goal-events:{conversation_id}") or "[]")
    if not isinstance(events, list):
        return []
    return [event for event in events if isinstance(event, dict)
            and (run_id is None or event.get("run_id") == run_id)]


def append_branch_summary(
    home: str | Path, parent_id: str, child_id: str, fork_message_id: str, content: str,
) -> None:
    """Mirror the Atlas branch note into Hermes' authoritative parent transcript."""
    with _open_db(home) as db:
        if db.get_session(parent_id) is None:
            return
        existing = db.get_messages_as_conversation(parent_id)
        if any(item.get("display_kind") == "branch_summary"
               and (item.get("display_metadata") or {}).get("child_conversation_id") == child_id
               for item in existing):
            return
        db.append_message(parent_id, "assistant", content, display_kind="branch_summary",
                          display_metadata={"child_conversation_id": child_id,
                                            "fork_message_id": fork_message_id})


def read_session_lifecycle(home: str | Path, conversation_id: str) -> dict[str, Any]:
    """Durable half of the session lifecycle snapshot (generation + revision).

    The in-process phase lives in :class:`atlas.session_projections.
    SessionLifecycleRegistry`; this reader supplies the watermarks that survive
    a restart: the transcript projection revision and the runtime generation
    recorded by the admission ledger. A missing session still returns zeros so
    a cold-activation route can decide to create one.
    """
    session_id = str(conversation_id or "").strip()
    if not session_id:
        raise ValueError("conversation_id must not be empty")
    with _open_db(home) as db:
        revision = int(db.projection_revision(session_id) or 0)
        generation = 0
        runtime_generation = getattr(db, "runtime_generation", None)
        if callable(runtime_generation):
            try:
                generation = int(runtime_generation(session_id) or 0)
            except (OSError, ValueError, TypeError, RuntimeError):
                generation = 0
        session = db.get_session(session_id)
        if session is None:
            return {
                "session_id": session_id,
                "exists": False,
                "durable_revision": revision,
                "durable_generation": generation,
                "message_count": 0,
                "workspace": None,
                "started_at": None,
                "ended_at": None,
                "end_reason": None,
                "active_turn": _session_turn_is_active(session_id),
            }
        return {
            "session_id": session_id,
            "exists": True,
            "durable_revision": revision,
            "durable_generation": generation,
            "message_count": int(session.get("message_count") or 0),
            "workspace": session.get("cwd"),
            "started_at": session.get("started_at"),
            "ended_at": session.get("ended_at"),
            "end_reason": session.get("end_reason"),
            "active_turn": _session_turn_is_active(session_id),
        }


# ---------------------------------------------------------------------------
# SUP-G03 / SUP-G06 public surface
#
# These names are re-exported here because session_sync is the canonical
# session-state entry point used by resume/replay code and by the host API.
# The implementations live in two small modules so the pure functions stay
# independently testable; both import session_sync only lazily.
# ---------------------------------------------------------------------------

from atlas.engine.session_features import (  # noqa: E402
    STABLE_SESSION_FEATURES,
    activate_session_features,
    build_session_features_entry,
    current_session_feature_headers,
    deactivate_session_features,
    features_from_persisted_messages,
    features_from_tool_result,
    merge_session_features,
    normalize_session_feature,
    parse_session_features_entry,
    read_session_features,
    record_features_from_tool_result,
    record_session_features,
    restore_session_features,
    session_feature_headers,
    session_features_header_value,
)
from atlas.engine.session_hydration import (  # noqa: E402
    canonical_tool_part_order,
    file_part_to_content_block,
    hydrate_file_parts_in_message,
    hydrate_message_history_from_session,
    hydrate_read_file_state_from_session,
    hydrate_session_history,
    hydrate_tool_search_content,
    hydrate_tool_search_state_from_session,
    persisted_token_usage_baseline,
    read_file_state_from_messages,
    read_persisted_token_usage_baseline,
    select_tool_parts_for_history,
    tool_search_state_from_messages,
)
