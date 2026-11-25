# ported from hermes-agent@c9e076b agent/transcript_repair.py (MIT)
"""Transcript repair for SessionDB batch appends: reconcile in-memory rows with committed SQLite rows
(in-place sanitizer rewrites, assistant blank-row repair, concurrent-winner adoption, watermark-compaction
clone lookup) and sync markers after commit."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence

from atlas.engine.agent.context_compressor import (
    MODEL_ONLY_DISPLAY_METADATA_KEY, _DB_PERSISTED_MARKER, is_compaction_summary_message,
    split_user_originated_turn)
from atlas.engine.agent.message_metadata import (
    CANONICAL_ROW, DB_ROW_SNAPSHOT, MESSAGE_UID, TOOL_CALL_UID, TOOL_CALL_UIDS, copy_identity_fields,
    message_uid_or_none)
from atlas.engine.agent.message_sanitization import (
    coalesce_tool_call_id, tool_call_id_variants, tool_result_id_variants)
from atlas.engine.state.atlas_state_common import _id_chunks, _placeholders
from atlas.engine.state.atlas_state_identity import (
    _fill_missing_tool_call_uids, _restore_row_identity, _stable_tool_key)
from atlas.engine.state.atlas_state_messages import SessionMessagesMixin, _MESSAGE_WRITE_COLUMNS


# Durable payload columns a row-addressed rewrite may change: every INSERT column except row identity,
# role, active flag and the ones owned by the display index / timestamp / session linkage. ``message_uid``
# and a result row's ``tool_call_uid`` are identity too: a rewrite changes the message's content, never
# which logical message (or which call occurrence) the row is. ``tool_call_uids`` IS payload: it follows
# ``tool_calls`` (an assistant merge unions both), so it is rewritten with the row.
_NON_PAYLOAD_COLUMNS = frozenset(
    {"session_id", "role", "timestamp", "active", "display_identity", MESSAGE_UID, "tool_call_uid"})
_REPAIR_COLUMNS = tuple(c for c in _MESSAGE_WRITE_COLUMNS if c not in _NON_PAYLOAD_COLUMNS)
# Columns same-process writers update after our flush (reactions / display-kind stamps, api_content
# backfill, codex reasoning backfill + checkpoint pruning, platform message ids). They are not part of the
# ownership version: a metadata write must never make our own row look like a foreign winner.
_METADATA_COLUMNS = frozenset(
    {"display_kind", "display_metadata", "api_content", "codex_reasoning_items", "platform_message_id"}
)
# The ownership version: what we last committed for the payload the sanitizer / live edits change.
_OWNED_COLUMNS = tuple(c for c in _REPAIR_COLUMNS if c not in _METADATA_COLUMNS)
# Presentation-only metadata a matched (ours) row may hand to a live dict that lacks it.
_LIVE_MISSING_METADATA = ("display_kind", "display_metadata")
# ``message_id`` is identity the flush derived from the live dict (int there, TEXT in SQLite): never synced.
_SYNC_FIELDS = ("role",) + _REPAIR_COLUMNS
# Canonical-row markers: a matched row hands over only missing presentation metadata; a legacy (no-digest)
# dict over a filled assistant row adopts only its content.
_METADATA_ONLY = "_metadata_only"
_CONTENT_ONLY = "_content_only"

# ── Canonical display projection (works with the messages display index) ───────────────────────────
#: ``display_kind`` Atlas derives for a compaction/turn handoff carrier: model-facing scaffolding the
#: display projections never paint (``atlas.engine.agent.context_compressor`` stamps the same value).
DISPLAY_KIND_HIDDEN = "hidden"
#: Presentation kinds the gateway/TUI render as a system notice rather than a model turn. They are
#: durable row semantics (a failed turn / a safety-refused ask), so the projection may never drop them.
SYSTEM_NOTICE_DISPLAY_KINDS = frozenset({"failed_turn", "content_refused", "async_delegation_complete"})
#: Display-metadata keys whose value must be the text the user typed. A non-string is a bug upstream;
#: the canonical projection drops it so a display reader never renders a dict as a prompt.
_DISPLAY_METADATA_TEXT_KEYS = ("typed_ask", "withheld_prompt")
#: Provider id prefix families. The suffix is the same occurrence across them (an Anthropic ``toolu_``
#: result may meet an OpenAI ``call_`` call after a provider move, and legacy writers minted ``tool_`` /
#: ``fc_``), so occurrence matching compares these normalized spellings as aliases.
_PROVIDER_ID_PREFIXES = ("toolu_", "call_", "tool_", "fc_", "call-", "toolu-", "fc-")
#: Legacy function-call index spelling of a tool result id (``functions.read_file:0``).
_FUNCTION_INDEX_ID_RE = re.compile(r"^(?:functions?|tools?)\.([A-Za-z0-9_.-]+):(\d+)$")
#: Columns compared by the re-hand guard: the payload a next request replays, through the writer's own
#: serializer (``token_count`` and ``_compressed_summary`` may legitimately be absent on a restored dict).
_REPLAY_COLUMNS = _OWNED_COLUMNS + ("api_content", "codex_reasoning_items")
_RESTORE_MAY_OMIT = (("token_count", "token_count"), ("_compressed_summary", "_compressed_summary"),
                     ("tool_call_uids", TOOL_CALL_UIDS), ("absorbed_message_uids", "_absorbed_message_uids"))


def _provider_id_core(value: str) -> str:
    """The occurrence core of one provider id spelling: the suffix after a known provider prefix."""
    lowered = value.lower()
    for prefix in _PROVIDER_ID_PREFIXES:
        if lowered.startswith(prefix) and len(value) > len(prefix):
            return value[len(prefix):]
    return value


def _call_field(tool_call: Any, key: str) -> Any:
    return tool_call.get(key) if isinstance(tool_call, dict) else getattr(tool_call, key, None)


def _raw_tool_id_variants(value_or_call: Any) -> set[str]:
    """Every raw pairing id spelling (no normalization) this call entry / result id carries."""
    if isinstance(value_or_call, str):
        return {part for part in tool_result_id_variants(value_or_call) if part}
    variants: set[str] = set()
    for key in ("call_id", "id", "response_item_id"):
        raw = _call_field(value_or_call, key)
        if isinstance(raw, str) and raw.strip():
            variants.update(tool_call_id_variants({key: raw.strip()}))
    return variants


def tool_occurrence_aliases(value_or_call: Any) -> FrozenSet[str]:
    """Every spelling that aliases ONE tool-call occurrence: raw ids, provider-normalized cores, index forms.

    One canonical occurrence key across providers and legacy rows: ``call_abc``, ``toolu_abc`` and the
    ``call_id|response_item_id`` bridge spelling all alias core ``abc``; an index-form call/result spells
    ``index:<n>`` (plus ``<n>`` for an id-less legacy result). Ids with no known prefix alias under
    ``raw:<id>`` so they never collide with a core alias.
    """
    aliases: set[str] = set()
    raws = _raw_tool_id_variants(value_or_call)
    for raw in raws:
        aliases.add(f"raw:{raw}")
        core = _provider_id_core(raw)
        aliases.add(f"core:{core}")
        match = _FUNCTION_INDEX_ID_RE.match(raw)
        if match:
            aliases.update((f"index:{match.group(2)}", f"name:{match.group(1)}"))
    if not isinstance(value_or_call, str):
        index = _call_field(value_or_call, "index")
        if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
            aliases.add(f"index:{index}")
            if not raws:
                aliases.add(f"raw:{index}")
        if not raws:
            function = _call_field(value_or_call, "function")
            name = function.get("name") if isinstance(function, dict) else None
            if isinstance(name, str) and name and isinstance(index, int) and not isinstance(index, bool):
                aliases.add(f"name:{name}")
    return frozenset(aliases)


def canonical_tool_occurrence_key(value_or_call: Any) -> str:
    """The ONE canonical occurrence key of a tool call or result id, ``""`` when it names none.

    Effective id first (``call_id`` before ``id``, bridge suffix split), normalized across provider
    prefixes so both sides of a call/result pair compare equal; an id-less legacy index form keys on
    ``index:<n>``.
    """
    effective = coalesce_tool_call_id(value_or_call) if not isinstance(value_or_call, str) else ""
    if not effective:
        if isinstance(value_or_call, str):
            raw = value_or_call.strip()
            effective = raw.split("|", 1)[0].strip() or raw
        elif not _raw_tool_id_variants(value_or_call):
            index = _call_field(value_or_call, "index")
            if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
                return f"index:{index}"
    if not effective:
        return ""
    return f"core:{_provider_id_core(effective)}"


def _call_occurrence_uid(index: Mapping[str, Any], call_id: str, seen: Dict[str, int]) -> Optional[str]:
    """The uid one call occurrence owns in a ``_tool_call_uids`` map (a list holds one uid per occurrence)."""
    uid = index.get(call_id)
    if isinstance(uid, list):
        nth = seen[call_id] = seen.get(call_id, -1) + 1
        uid = uid[nth] if nth < len(uid) else None
    return uid if isinstance(uid, str) and uid else None


def resolve_tool_occurrence_uid(
    assistant_messages: Sequence[Mapping[str, Any]], tool_call_id: Any,
) -> Optional[str]:
    """The uid the NEAREST preceding assistant names for a result id, through any provider spelling.

    A result pairs with the nearest assistant that names its id; a user turn ends the search (a result
    never pairs across a user turn). Exact raw variants win; when no assistant carries the exact spelling,
    provider-normalized aliases are compared, and only a UNIQUE call in that assistant is adopted (an
    ambiguous alias match pairs nothing rather than mispairing). Assistant dicts without a
    ``_tool_call_uids`` map (legacy rows) pair their results with nothing, exactly like the exact matcher.
    """
    if not isinstance(tool_call_id, str) or not tool_call_id:
        return None
    raw_wanted = tool_result_id_variants(tool_call_id)
    alias_wanted = tool_occurrence_aliases(tool_call_id)
    for assistant in reversed(list(assistant_messages)):
        if not isinstance(assistant, Mapping):
            continue
        if assistant.get("role") == "user":
            return None
        if assistant.get("role") != "assistant":
            continue
        calls = assistant.get("tool_calls")
        calls = calls if isinstance(calls, list) else []
        if not calls:
            continue
        exact_ids = {coalesce_tool_call_id(call) for call in calls if coalesce_tool_call_id(call)}
        if not exact_ids and not any(tool_occurrence_aliases(call) & alias_wanted for call in calls):
            continue
        uids = assistant.get(TOOL_CALL_UIDS)
        uids = uids if isinstance(uids, dict) else {}
        if not uids:
            return None  # the nearest naming row has no identity map: a legacy row, nothing to adopt
        # Exact spelling first: the nearest assistant naming the id owns the result even when it has no uid.
        if raw_wanted & exact_ids:
            seen: Dict[str, int] = {}
            for call in calls:
                call_id = coalesce_tool_call_id(call)
                if not call_id:
                    continue
                uid = _call_occurrence_uid(uids, call_id, seen)
                if call_id in raw_wanted:
                    return uid
            return None
        matches: list[tuple[str, Optional[str]]] = []
        seen = {}
        for call in calls:
            call_id = coalesce_tool_call_id(call)
            if not call_id:
                continue
            uid = _call_occurrence_uid(uids, call_id, seen)
            if tool_occurrence_aliases(call) & alias_wanted:
                matches.append((call_id, uid))
        return matches[0][1] if len(matches) == 1 else None
    return None


def canonical_display_projection(message: Mapping[str, Any]) -> dict[str, Any]:
    """The ONE display projection of one message dict (live batch row or decoded durable row).

    Derives the durable presentation fields Atlas stores — ``display_kind`` and ``display_metadata`` —
    plus the display generation identity, reusing the existing Atlas turn/compaction rules rather than
    re-deriving them: a compaction carrier (``is_compaction_summary_message`` / ``_compressed_summary``)
    projects as the hidden handoff (``"hidden"``) unless the row carries a system-notice kind; a user
    carrier projects its live ask (``split_user_originated_turn``) for the display dedupe key; tool rows
    keep ``model_only`` scaffolding out of display projections. Returns ``display_kind``,
    ``display_metadata``, ``model_only``, ``compaction_carrier``, ``system_notice``, ``dedupe_content``,
    ``display_key`` and ``display_identity`` (the sha256 the durable display index stores).
    """
    role = str(message.get("role") or "unknown")
    metadata = message.get("display_metadata")
    metadata = dict(metadata) if isinstance(metadata, Mapping) else None
    if metadata is not None:
        if MODEL_ONLY_DISPLAY_METADATA_KEY in metadata:
            metadata[MODEL_ONLY_DISPLAY_METADATA_KEY] = bool(metadata[MODEL_ONLY_DISPLAY_METADATA_KEY])
        for key in _DISPLAY_METADATA_TEXT_KEYS:
            value = metadata.get(key)
            if value is not None and not (isinstance(value, str) and value):
                metadata.pop(key, None)
        if not metadata:
            metadata = None
    kind = message.get("display_kind")
    kind = kind.strip() if isinstance(kind, str) and kind.strip() else None
    carrier = bool(message.get("_compressed_summary")) or is_compaction_summary_message(message)
    if carrier and kind is None:
        kind = DISPLAY_KIND_HIDDEN
    dedupe_content = message.get("content")
    if role == "user":
        handoff, live_view = split_user_originated_turn(message)
        if handoff is not None and live_view is not None:
            dedupe_content = live_view.get("content")
    # Compaction carriers keep a logical identity by message uid (reference ``_fold_summary_carrier``);
    # a carrier's content is the wrapped prior tail, not the message it copies, so it folds by uid.
    raw_calls = message.get("tool_calls")
    encoded_calls = raw_calls if isinstance(raw_calls, str) else (
        json.dumps(raw_calls) if raw_calls else None)
    display_key = _stable_tool_key({
        "role": role,
        "tool_calls": encoded_calls,
        "timestamp": message.get("timestamp"),
        "tool_call_id": message.get("tool_call_id"),
        "tool_name": message.get("tool_name"),
    })
    if display_key is None:
        display_key = (role, dedupe_content if role in ("user", "assistant") else message.get("content"),
                       message.get("timestamp"), message.get("tool_call_id"),
                       raw_calls, message.get("tool_name"))
    identity = hashlib.sha256(repr(display_key).encode("utf-8", "surrogatepass")).digest()
    return {
        "role": role,
        "display_kind": kind,
        "display_metadata": metadata,
        "model_only": bool(metadata and metadata.get(MODEL_ONLY_DISPLAY_METADATA_KEY)),
        "compaction_carrier": carrier,
        "system_notice": kind in SYSTEM_NOTICE_DISPLAY_KINDS,
        "dedupe_content": dedupe_content,
        "display_key": display_key,
        "display_identity": identity,
    }


def stored_display_identity(row: Mapping[str, Any], encode_content: Callable[[Any], Any]) -> bytes:
    """The durable ``display_identity`` of a ``SELECT *`` messages row, from the one display key.

    Mirrors :meth:`SessionMessagesMixin._display_dedupe_key` for a caller without a SessionDB instance:
    a user compaction carrier's live-view content is re-encoded exactly as the display index does, and a
    compaction carrier folds to the first row sharing its ``message_uid``. *encode_content* is the store's
    encoder (``SessionMessagesMixin._encode_content``), so the key matches the stored one byte-for-byte.
    """
    from atlas.engine.state.atlas_state_messages import SessionMessagesMixin
    key = _stable_tool_key(row)
    if key is None:
        dedupe_content = row["content"]
        if row["role"] == "user":
            handoff, live_view = split_user_originated_turn({
                "role": "user", "content": SessionMessagesMixin._decode_content(row["content"]),
                "display_kind": row["display_kind"],
                "display_metadata": SessionMessagesMixin._decode_display_metadata(row["display_metadata"])})
            if handoff is not None and live_view is not None:
                dedupe_content = encode_content(live_view.get("content"))
        key = (row["role"], dedupe_content, row["timestamp"], row["tool_call_id"],
               row["tool_calls"], row["tool_name"])
    return hashlib.sha256(repr(key).encode("utf-8", "surrogatepass")).digest()


def fill_missing_tool_result_uids(conn: sqlite3.Connection, session_id: str, messages: list[dict[str, Any]]) -> int:
    """Pair this batch's id-less tool results with their assistant's occurrence uid (any id spelling).

    Reuses the canonical writer (``SessionMessagesMixin._stamp_tool_call_uids``: minting one uid per
    provider id, shadowing an earlier occurrence) for assistant rows that lack uids, then resolves tool
    results through :func:`resolve_tool_occurrence_uid`, so a result whose ``tool_call_id`` differs only
    by provider prefix still lands on the correct occurrence. Only a MISSING uid is filled: a stored uid
    is never rewritten, and this helper writes nothing to the store (the insert does). Returns results set.
    """
    from atlas.engine.state.atlas_state_messages import SessionMessagesMixin, _parse_tool_calls

    assistants: list[dict[str, Any]] = []
    filled = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            assistants.clear()
            continue
        if role == "assistant":
            SessionMessagesMixin._stamp_tool_call_uids(msg, _parse_tool_calls(msg.get("tool_calls")), {})
            assistants.append(msg)
            continue
        if role == "tool" and not msg.get(TOOL_CALL_UID):
            uid = resolve_tool_occurrence_uid(assistants, msg.get("tool_call_id"))
            if uid:
                msg[TOOL_CALL_UID] = uid
                filled += 1
    return filled


def repair_tool_occurrence_uids(conn: sqlite3.Connection, session_id: str) -> dict[str, int]:
    """Durably backfill per-occurrence tool identity on ACTIVE legacy rows (idempotent, CAS-safe).

    The store wrote per-occurrence uids only since schema v31; older rows carry none, and the read path
    resolves them in memory. This repair makes the identity durable so a compaction/host copy keeps it:
    an assistant row with tool calls but no uid map gets one minted per provider id (the canonical
    writer's rule: a repeated id in one response shares ONE uid), and each id-less result is resolved
    against the nearest preceding active assistant row through every provider spelling
    (:func:`resolve_tool_occurrence_uid`). Writes are made only where the column is still NULL and the
    row is still active — a concurrent winner's value is adopted, an inactive row is never resurrected,
    and no row is reordered. Runs inside the caller's write transaction. Returns
    ``{"scanned", "updated", "minted_assistant_uids", "unresolved"}``.
    """
    from atlas.engine.state.atlas_state_messages import SessionMessagesMixin, _parse_tool_calls

    rows = conn.execute(
        "SELECT id, role, message_uid, tool_call_id, tool_call_uid, tool_calls, tool_call_uids "
        "FROM messages WHERE session_id = ? AND active = 1 ORDER BY id", (session_id,)).fetchall()
    assistants: list[dict[str, Any]] = []
    scanned = updated = minted = unresolved = 0
    for row in rows:
        role = row["role"]
        if role == "user":
            assistants.clear()
            continue
        if role == "assistant":
            calls = _parse_tool_calls(row["tool_calls"])
            if calls:
                uids: dict[str, Any] = {}
                if isinstance(row["tool_call_uids"], str) and row["tool_call_uids"]:
                    try:
                        parsed = json.loads(row["tool_call_uids"])
                    except (TypeError, ValueError):
                        parsed = None
                    uids = parsed if isinstance(parsed, dict) else {}
                assistant = {
                    "role": "assistant", "tool_calls": calls, TOOL_CALL_UIDS: dict(uids),
                    "message_uid": row["message_uid"]}
                if not uids:
                    # A legacy assistant row: mint the occurrence ids the writer would have minted, so
                    # its results can pair durably. The column update is a NULL-CAS on an active row.
                    SessionMessagesMixin._stamp_tool_call_uids(assistant, calls, {})
                    minted_uids = assistant.get(TOOL_CALL_UIDS)
                    if isinstance(minted_uids, dict) and minted_uids:
                        changed = conn.execute(
                            "UPDATE messages SET tool_call_uids = ? WHERE id = ? AND session_id = ? "
                            "AND active = 1 AND tool_call_uids IS NULL",
                            (json.dumps(minted_uids, sort_keys=True), int(row["id"]), session_id)).rowcount
                        minted += 1 if changed else 0
                        if not changed:
                            # A concurrent repair won the NULL-CAS: adopt the durable map it wrote
                            # rather than pairing against a value this transaction did not commit.
                            winner = conn.execute(
                                "SELECT tool_call_uids FROM messages WHERE id = ? AND session_id = ?",
                                (int(row["id"]), session_id)).fetchone()
                            try:
                                parsed_winner = json.loads(winner["tool_call_uids"]) if winner and winner[0] else {}
                            except (TypeError, ValueError):
                                parsed_winner = {}
                            assistant[TOOL_CALL_UIDS] = parsed_winner if isinstance(parsed_winner, dict) else {}
                assistants.append(assistant)
            continue
        if role != "tool" or row["tool_call_uid"] or not row["tool_call_id"]:
            continue
        scanned += 1
        uid = resolve_tool_occurrence_uid(assistants, row["tool_call_id"])
        if not uid:
            unresolved += 1
            continue
        changed = conn.execute(
            "UPDATE messages SET tool_call_uid = ? WHERE id = ? AND session_id = ? "
            "AND active = 1 AND tool_call_uid IS NULL", (uid, int(row["id"]), session_id)).rowcount
        updated += 1 if changed else 0
    return {"scanned": scanned, "updated": updated, "minted_assistant_uids": minted,
            "unresolved": unresolved}


def transcript_row_snapshot(row: Mapping[str, Any]) -> str:
    """Fixed-size digest of the owned (non-metadata) columns (the CAS version) of a ``SELECT *`` messages row.

    Callers pass rows read back from SQLite, never Python bind values: column affinity rewrites values on
    storage (int ``platform_message_id`` -> TEXT, float ``token_count`` -> INTEGER), so hashing bind values
    would never match the stored version. A digest rather than a row copy: the value rides on live message
    dicts, so a full copy would double transcript memory and anything that prices dict bytes.
    """
    digest = hashlib.blake2b(digest_size=16)
    for column in _OWNED_COLUMNS:
        value = row[column]
        if value is None:
            digest.update(b"N")
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            tag, data = b"B", bytes(value)
        elif isinstance(value, str):
            tag, data = b"S", value.encode("utf-8", "surrogatepass")
        else:
            tag, data = (b"F" if isinstance(value, float) else b"I"), repr(value).encode("ascii")
        digest.update(tag + len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def stamp_inserted_row_snapshots(conn: sqlite3.Connection, session_id: str, messages: list[dict[str, Any]]) -> None:
    """Stamp the stored-row digest on freshly inserted dicts (every ``_insert_message_rows`` caller; one SELECT
    per batch)."""
    by_id = {msg["_row_id"]: msg for msg in messages if isinstance(msg.get("_row_id"), int)}
    for chunk in _id_chunks(by_id):
        for row in conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND id IN ({_placeholders(chunk)})", (session_id, *chunk)
        ).fetchall():
            by_id[int(row["id"])][DB_ROW_SNAPSHOT] = transcript_row_snapshot(row)


def is_content_blank(content: Any) -> bool:
    """True when decoded message content is None, whitespace-only, or has no visible text parts."""
    if content is None:
        return True
    if isinstance(content, str):
        return not content.strip()
    if isinstance(content, list):
        return not "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text").strip()
    return False


def _active_logical_message_row(
    conn: sqlite3.Connection, session_id: str, role: str, message_uid: str | None,
) -> Mapping[str, Any] | None:
    """Newest active physical row for one durable logical message.

    A ``message_uid`` names a logical message, not a physical row: compaction/copy paths deliberately
    keep it while re-issuing row ids. The later active row is the current version. Callers use this only
    when the live dict also carries a stored-row snapshot, so a fresh message that merely resembles an
    older one can never be adopted here.
    """
    if message_uid is None:
        return None
    return conn.execute(
        "SELECT * FROM messages WHERE session_id = ? AND active = 1 AND role = ? AND message_uid = ? "
        "ORDER BY id DESC LIMIT 1",
        (session_id, role, message_uid),
    ).fetchone()


def _active_uid_rows(
    conn: sqlite3.Connection, session_id: str, messages: list[dict[str, Any]],
) -> dict[str, list[Mapping[str, Any]]]:
    """ACTIVE durable rows by uid among *messages*' born-durable, unaddressed, snapshot-less dicts.

    The re-hand guard for a retried/replayed turn: only a dict the restore marked ``_db_persisted`` (it
    was materialized FROM a durable row of this session) is a candidate — a copied uid alone is never
    proof, so a fresh identical message always inserts. Dicts that still carry a ``_row_id`` or a stored-row
    snapshot are excluded: the CAS path owns them and must keep their live edits reaching the row. Runs
    inside the caller's write transaction, so the active set cannot change between this read and INSERT.
    """
    candidate_uids = sorted({
        uid for msg in messages
        if isinstance(msg, dict)
        and msg.get(_DB_PERSISTED_MARKER) is True
        and not isinstance(msg.get("_row_id"), int)
        and not isinstance(msg.get(DB_ROW_SNAPSHOT), str)
        and (uid := message_uid_or_none(msg))
    })
    durable: dict[str, list[Mapping[str, Any]]] = {}
    for chunk in _id_chunks(candidate_uids):
        for row in conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND active = 1 AND message_uid IN ({_placeholders(chunk)})",
            (session_id, *chunk),
        ).fetchall():
            durable.setdefault(row["message_uid"], []).append(row)
    return durable


def _same_as_stored(
    msg: dict[str, Any], rows: list[Mapping[str, Any]],
    serialize_message_fn: Callable[[dict[str, Any], float], Mapping[str, Any]],
    encode_content_fn: Callable[[Any], Any], decode_content_fn: Callable[[Any], Any],
) -> bool:
    """*msg* serializes to the replayed columns of one of its uid's active *rows*: the re-handed copy, not an edit.

    The row is seen through the restore lens (``_loaded_view_content``: user/assistant text sanitized and
    stripped on load), because that is what the dict was rebuilt from; the dict's own content is never
    normalized, so text that differs after the lens is an edit and inserts.
    """
    for row in rows:
        serialized = dict(serialize_message_fn(msg, float(row["timestamp"] or 0)))
        for column, key in _RESTORE_MAY_OMIT:
            if not msg.get(key):
                serialized[column] = row[column]
        if serialized["content"] == encode_content_fn(
            SessionMessagesMixin._loaded_view_content(row["role"], decode_content_fn(row["content"]))
        ):
            serialized["content"] = row["content"]
        if all(row[column] == serialized[column] for column in _REPLAY_COLUMNS):
            return True
    return False


def _apply_canonical_display_fields(msg: dict[str, Any]) -> dict[str, Any]:
    """Fill a new row's derived presentation fields from the ONE projection (never override an explicit one).

    A compaction/turn handoff carrier that arrives without ``display_kind`` is stamped ``hidden`` (the
    store's own model-facing scaffolding kind), and display metadata is normalized (``model_only`` as a
    bool, a non-string typed/withheld ask dropped) so every append surface derives the same durable row.
    """
    if not isinstance(msg, dict):
        return msg
    existing_metadata = msg.get("display_metadata")
    if isinstance(existing_metadata, str):
        return msg  # an import payload's serialized metadata: the writer's codec owns it
    projection = canonical_display_projection(msg)
    if msg.get("display_kind") is None and projection["display_kind"] is not None:
        msg["display_kind"] = projection["display_kind"]
    metadata = projection["display_metadata"]
    if metadata is not None and metadata != existing_metadata:
        msg["display_metadata"] = metadata
    return msg


def resolve_and_repair_transcript_batch(
    conn: sqlite3.Connection,
    session_id: str,
    messages: list[dict[str, Any]],
    encode_content_fn: Callable[[Any], Any],
    decode_content_fn: Callable[[Any], Any],
    serialize_message_fn: Callable[[dict[str, Any], float], Mapping[str, Any]],
    decode_row_fn: Callable[[Mapping[str, Any]], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve row-addressed rewrites without appending duplicates or replacing concurrent winners.

    A durable row snapshot is a compare-and-swap version for sanitizer rewrites. When a live replay loses
    its physical ``_row_id``, the pair (logical ``message_uid``, stored-row snapshot) recovers the newest
    active generation without matching mutable payload. Watermark-compaction clones are matched by their
    copied payload identity, not timestamp alone. Legacy blank assistant rows retain the narrow interrupted-
    stream content repair. Returns only rows that need fresh inserts.
    """
    inserted_rows: list[dict[str, Any]] = []
    durable_uids = _active_uid_rows(conn, session_id, messages)
    for msg in messages:
        existing_row_id = msg.get("_row_id") if isinstance(msg, dict) else None
        role = msg.get("role", "unknown") if isinstance(msg, dict) else "unknown"
        expected = msg.get(DB_ROW_SNAPSHOT) if isinstance(msg, dict) else None
        target_row = None
        if isinstance(existing_row_id, int):
            target_row = _active_message_row(conn, session_id, existing_row_id, role)
        elif isinstance(expected, str):
            # Logical identity + the CAS version prove this dict came from durable replay. A new message
            # has neither proof, even when role/content/timestamp happen to equal an older message exactly.
            target_row = _active_logical_message_row(conn, session_id, role, message_uid_or_none(msg))
        if target_row is None:
            if (
                isinstance(msg, dict)
                and (stored := durable_uids.get(message_uid_or_none(msg) or ""))
                and _same_as_stored(msg, stored, serialize_message_fn, encode_content_fn, decode_content_fn)
            ):
                # Retry/replay re-hand: a restored logical message with no row address and no CAS version
                # (a wire strip removes every underscore-prefixed field) whose uid already names an ACTIVE
                # durable row holding the same payload. That is the re-insert defect after a retried turn,
                # not a new message: stamp it durable so the retried turn stays ONE logical turn. A
                # restored dict edited since (other content) inserts as before.
                msg[_DB_PERSISTED_MARKER] = True
                continue
            inserted_rows.append(_apply_canonical_display_fields(msg))
            continue

        target_id = int(target_row["id"])
        msg["_row_id"] = target_id
        _fill_missing_tool_call_uids(target_row, msg)  # a dict that lost its uids must not rewrite them away
        canonical = None
        adopt = wrote = False
        if isinstance(expected, str):
            # The digest covers only the columns we own, so it answers "is the row still what we last
            # committed?". Match: the live dict is the source of truth (the DB holds its lossy durable
            # projection, multimodal parts -> text, which must never flow back): write the live owned values
            # and leave same-process metadata writes (reactions, backfills) alone. The caller holds BEGIN
            # IMMEDIATE, so the row cannot change between compare and UPDATE. Mismatch: another writer changed
            # the payload after our flush; adopt its durable version.
            adopt = transcript_row_snapshot(target_row) != expected
            if not adopt:
                serialized = serialize_message_fn(msg, float(target_row["timestamp"]))
                if serialized["token_count"] is None:
                    # Replays never decode token_count (the agent flush row sets it to None): None means
                    # "unknown", not NULL.
                    serialized = {**serialized, "token_count": target_row["token_count"]}
                if any(target_row[column] != serialized[column] for column in _OWNED_COLUMNS):
                    _rewrite_row(conn, session_id, target_row, serialized)
                    wrote = True
                missing = {c: target_row[c] for c in _LIVE_MISSING_METADATA if msg.get(c) is None}
                if any(value is not None for value in missing.values()):
                    decoded = decode_row_fn(target_row)
                    canonical = {c: decoded[c] for c in missing if c in decoded}
                    canonical[_METADATA_ONLY] = True
        elif role == "assistant" and is_content_blank(decode_content_fn(target_row["content"])):
            # Legacy dict (no digest) over a blank assistant row: the interrupted-stream repair. Fill the row
            # from live content with a content-only CAS and never adopt the blank row onto the live dict.
            wrote = conn.execute(
                "UPDATE messages SET content = ? WHERE id = ? AND session_id = ? AND content IS ?",
                (encode_content_fn(msg.get("content")), target_id, session_id, target_row["content"]),
            ).rowcount > 0
        else:
            # Legacy dict (no digest: a row-addressed resume, a clone, or a repair_alternation=False
            # projection) over a non-blank assistant row: another writer already filled it. Adopt its content
            # only, never the whole row: the live tool_calls / reasoning* / codex_* fields may be sanitizer-fixed
            # while the durable JSON still holds the raw escaped surrogate, and live-only fields must survive.
            if role == "assistant":
                canonical = {"content": decode_content_fn(target_row["content"]), _CONTENT_ONLY: True}

        final_row = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND session_id = ?", (target_id, session_id)
        ).fetchone() if wrote else target_row
        msg["timestamp"] = final_row["timestamp"]
        # A row-addressed rewrite keeps the row's identity: the stored uid wins over whatever the live dict
        # carried (a restored dict without one, or a dict stamped before a rolled-back insert).
        _restore_row_identity(final_row, msg)
        msg[DB_ROW_SNAPSHOT] = transcript_row_snapshot(final_row)
        if adopt:
            canonical = decode_row_fn(final_row)
        if canonical:
            msg[CANONICAL_ROW] = canonical
        else:
            msg.pop(CANONICAL_ROW, None)
    # Pair fresh results through every provider spelling before the insert mints uids: a retried turn's
    # replay can carry a ``toolu_`` call and a ``call_`` result (or a legacy index form), and the exact
    # matcher alone would leave the occurrence unpaired. Assistant rows that already carry no uids get
    # theirs from the canonical writer at insert (idempotent here).
    fill_missing_tool_result_uids(conn, session_id, inserted_rows)
    return inserted_rows


def _rewrite_row(
    conn: sqlite3.Connection,
    session_id: str,
    target_row: Mapping[str, Any],
    serialized: Mapping[str, Any],
) -> None:
    """Rewrite one durable payload whose digest matched the live dict's last committed version."""
    old_identity = target_row["display_identity"]
    old_peer_ids = [
        int(row["id"])
        for row in conn.execute(
            "SELECT id FROM messages WHERE session_id = ? AND id != ? "
            "AND (active = 1 OR compacted = 1) AND display_identity IS ?",
            (session_id, target_row["id"], old_identity),
        ).fetchall()
    ] if old_identity is not None else []

    # Owned columns only: same-process metadata writes (a reaction, a backfill) stay as committed.
    assignments = ", ".join(f"{column} = ?" for column in _OWNED_COLUMNS)
    conn.execute(
        f"UPDATE messages SET {assignments} WHERE id = ? AND session_id = ?",
        [*(serialized[column] for column in _OWNED_COLUMNS), int(target_row["id"]), session_id],
    )
    _restore_display_index(conn, session_id, target_row, serialized, old_identity, old_peer_ids)


def _restore_display_index(
    conn: sqlite3.Connection,
    session_id: str,
    target_row: Mapping[str, Any],
    serialized: Mapping[str, Any],
    old_identity: Any,
    old_peer_ids: list[int],
) -> None:
    """Restore display identities/orders invalidated by the payload-update trigger."""
    if old_peer_ids:
        placeholders = _placeholders(old_peer_ids)
        old_order = min(old_peer_ids)
        conn.execute(
            f"UPDATE messages SET display_identity = ?, display_order = ? "
            f"WHERE session_id = ? AND id IN ({placeholders})",
            (old_identity, old_order, session_id, *old_peer_ids),
        )

    target_id = int(target_row["id"])
    new_identity = serialized["display_identity"]
    visible = bool(target_row["active"] or target_row["compacted"])
    if not visible:
        conn.execute(
            "UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ? AND session_id = ?",
            (new_identity, target_id, target_id, session_id),
        )
        return

    peers = conn.execute(
        "SELECT id, display_order FROM messages WHERE session_id = ? AND id != ? "
        "AND (active = 1 OR compacted = 1) AND display_identity IS ?",
        (session_id, target_id, new_identity),
    ).fetchall()
    new_order = min(
        [target_id]
        + [int(peer["display_order"] if peer["display_order"] is not None else peer["id"]) for peer in peers]
    )
    conn.execute(
        "UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ? AND session_id = ?",
        (new_identity, new_order, target_id, session_id),
    )
    if peers:
        conn.executemany(
            "UPDATE messages SET display_order = ? WHERE id = ? AND session_id = ?",
            [(new_order, int(peer["id"]), session_id) for peer in peers],
        )


def _active_message_row(conn: sqlite3.Connection, session_id: str, row_id: int, role: str):
    """The same-role active clone for ``row_id``, or the addressed inactive row when no clone exists."""
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? AND session_id = ?", (row_id, session_id)
    ).fetchone()
    if row is None or row["role"] != role:
        return None
    if int(row["active"] or 0) == 1:
        return row
    # Watermark compaction copies the complete durable row payload and display identity byte-for-byte.
    # Timestamp alone is not an identity: externally supplied event timestamps may collide across unrelated
    # messages. Legacy rows without an indexed identity cannot be resolved safely, so retain the addressed row.
    if row["display_identity"] is None:
        return row
    payload_predicates = " AND ".join(f"{column} IS ?" for column in _REPAIR_COLUMNS)
    clones = conn.execute(
        "SELECT * FROM messages WHERE session_id = ? AND active = 1 AND role = ? "
        "AND display_identity IS ? AND timestamp IS ? AND id != ? AND "
        f"{payload_predicates} ORDER BY id DESC LIMIT 2",
        (
            session_id,
            role,
            row["display_identity"],
            row["timestamp"],
            row["id"],
            *(row[column] for column in _REPAIR_COLUMNS),
        ),
    ).fetchall()
    return clones[0] if len(clones) == 1 else row


def sync_flushed_message_markers(batch_msgs: list[dict[str, Any]], batch_rows: list[dict[str, Any]]) -> None:
    """Stamp persistence markers and sync canonical durable fields onto live dicts after commit."""
    for written, row in zip(batch_msgs, batch_rows):
        written[_DB_PERSISTED_MARKER] = True
        if isinstance(row.get("_row_id"), int):
            written["_row_id"] = row["_row_id"]
        copy_identity_fields(row, written)
        if isinstance(row.get("timestamp"), (int, float)):
            written["timestamp"] = row["timestamp"]
        if isinstance(row.get(DB_ROW_SNAPSHOT), str):
            written[DB_ROW_SNAPSHOT] = row[DB_ROW_SNAPSHOT]
        canonical = row.get(CANONICAL_ROW)
        if isinstance(canonical, dict) and canonical.get(_METADATA_ONLY):
            # Our own row: only hand over presentation metadata the live dict lacks, never payload.
            for key in _LIVE_MISSING_METADATA:
                if canonical.get(key) is not None and written.get(key) is None:
                    written[key] = canonical[key]
        elif isinstance(canonical, dict) and canonical.get(_CONTENT_ONLY):
            written["content"] = canonical["content"]
        elif isinstance(canonical, dict):
            for key in _SYNC_FIELDS:
                if key in canonical and canonical[key] is not None:
                    written[key] = canonical[key]
                elif key not in ("role", "content"):
                    written.pop(key, None)



