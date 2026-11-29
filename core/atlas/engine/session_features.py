"""SUP-G03: per-session capability tags and the model-request feature header.

ZCode parity: ``runtime/session-features/session-features.ts`` records a
monotonic set of *stable* capability names while a session runs, persists one
session entry, restores it on resume and attaches the sorted set to model
requests as ``x-zcode-session-features``.

Atlas keeps the same observable contract without copying ZCode's internal
representation:

* :func:`features_from_tool_result` is a pure function that maps a tool name /
  tool-search result onto a closed vocabulary of capability tags.  Arbitrary
  tool output can never become a tag, so the header cannot leak prompts, paths,
  credentials or provider data.
* :func:`merge_session_features` is a pure, monotonic union (tags only ever
  grow; a session never loses a capability it demonstrated earlier).
* :func:`record_session_features` persists the union in SessionDB's
  ``state_meta`` table under ``session-features:<session_id>``.
* :func:`restore_session_features` first reads that entry and, for sessions
  created before this feature existed, reconstructs it from persisted tool
  messages (ZCode ``sessionFeaturesFromPersistedMessages``).
* :func:`current_session_feature_headers` returns the request headers for the
  active run context; ``atlas.models.router`` merges them into every outbound
  provider request.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Iterable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "ActiveSessionFeatures",
    "DEFAULT_SESSION_FEATURES_HEADER",
    "STABLE_SESSION_FEATURES",
    "activate_session_features",
    "build_session_features_entry",
    "current_session_feature_headers",
    "deactivate_session_features",
    "features_from_persisted_messages",
    "features_from_tool_result",
    "merge_session_features",
    "normalize_session_feature",
    "parse_session_features_entry",
    "read_session_features",
    "record_features_from_tool_result",
    "record_session_features",
    "restore_session_features",
    "session_feature_headers",
    "session_features_header_value",
]

#: ZCode's closed enum plus Atlas-specific stable capability names.  Only these
#: names may ever appear in a persisted entry or the outbound header.
STABLE_SESSION_FEATURES = frozenset(
    {
        "browser_use",
        "computer_use",
        "site_deploy",
        "tool_search_called",
        "tool_search_local",
        "tool_search_native",
        "workflow_auto",
        "workflow_auto_attempt",
        "workflow_cmd",
    }
)

DEFAULT_SESSION_FEATURES_HEADER = "x-atlas-session-features"
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,80}$")
_FEATURE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_MAX_HEADER_CHARS = 256
_STATE_META_PREFIX = "session-features:"
_ENTRY_SCHEMA_VERSION = 1
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def normalize_session_feature(value: Any) -> str | None:
    """Return the canonical stable tag for *value*, or ``None`` when unsafe.

    Tags are deliberately a closed vocabulary: arbitrary strings (prompt text,
    file names, tokens) are rejected instead of being forwarded.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text or not _FEATURE_RE.fullmatch(text):
        return None
    return text if text in STABLE_SESSION_FEATURES else None


def merge_session_features(
    existing: Iterable[str] | None,
    incoming: Iterable[str] | None,
) -> tuple[str, ...]:
    """Monotonic union: the result only grows as capabilities are observed."""
    merged: set[str] = set()
    for value in existing or ():
        tag = normalize_session_feature(value)
        if tag:
            merged.add(tag)
    for value in incoming or ():
        tag = normalize_session_feature(value)
        if tag:
            merged.add(tag)
    return tuple(sorted(merged))


def _feature_for_tool_name(name: Any) -> set[str]:
    """Map one tool name onto stable capability tags (never the name itself)."""
    text = str(name or "").strip().lower()
    if not text:
        return set()
    tags: set[str] = set()
    if text in {"site_deploy", "site-deploy", "deploy_site", "sites_deploy"}:
        tags.add("site_deploy")
    if text.startswith("browser") or text.startswith("browser_") or "browser_" in text:
        tags.add("browser_use")
    if text.startswith("computer") or "computer_" in text:
        tags.add("computer_use")
    if text in {"workflow", "create_workflow", "workflow_tool"} or text.startswith("workflow_"):
        tags.add("workflow_auto_attempt")
    return tags


def _tool_search_name(name: Any) -> bool:
    text = str(name or "").strip().lower().replace("-", "_")
    return text in {"tool_search", "toolsearch", "local_tool_search", "localtoolsearch"}


def _tool_search_mode_from_name(name: Any) -> str | None:
    text = str(name or "").strip().lower()
    if "local" in text:
        return "local"
    if "native" in text:
        return "native"
    return None


def _json_payload(value: Any) -> dict[str, Any] | None:
    """Decode a tool result that is either already a dict or a JSON text blob."""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None
    if isinstance(value, list):
        # OpenAI-style content blocks: join text blocks and try to decode.
        text = "\n".join(
            str(block.get("text") or "")
            for block in value
            if isinstance(block, Mapping) and block.get("type") in {"text", None}
        )
        if text:
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                return None
            return dict(parsed) if isinstance(parsed, Mapping) else None
    return None


def _features_from_tool_search_output(output: Any) -> set[str]:
    payload = _json_payload(output)
    tags: set[str] = {"tool_search_called"}
    if payload is None:
        return tags
    # Accept the raw tool-execution envelope (``data``/``content``) as well as
    # the persisted JSON object Atlas writes to the transcript.
    nested_data = payload.get("data")
    if isinstance(nested_data, Mapping) and "tools" not in payload:
        payload = dict(nested_data)
    elif "tools" not in payload and "content" in payload:
        nested_payload = _json_payload(payload.get("content"))
        if nested_payload is not None:
            payload = nested_payload
    names: set[str] = set()
    tools = payload.get("tools")
    if isinstance(tools, Mapping):
        names.update(str(name) for name in tools)
    elif isinstance(tools, list):
        for item in tools:
            if isinstance(item, Mapping):
                name = item.get("name")
                if isinstance(name, str) and name:
                    names.add(name)
    results = payload.get("results")
    if isinstance(results, list):
        for item in results:
            if isinstance(item, Mapping):
                matches = item.get("matches")
                if isinstance(matches, list):
                    names.update(str(name) for name in matches if name)
    for name in names:
        tags.update(_feature_for_tool_name(name))
    return tags


def features_from_tool_result(
    tool_name: Any,
    output: Any = None,
    *,
    metadata: Mapping[str, Any] | None = None,
    tool_search_mode: str | None = None,
) -> frozenset[str]:
    """Pure derivation of stable capability tags from one tool result.

    ``output`` may be a provider envelope, a JSON string (the persisted tool
    transcript shape), or content blocks.  ``metadata`` may carry
    ``tool_search_announcement`` / ``tool_search_mode`` facts from the runtime.
    """
    name = str(tool_name or "").strip()
    metadata = metadata if isinstance(metadata, Mapping) else {}
    tags: set[str] = set(_feature_for_tool_name(name))

    if _tool_search_name(name):
        tags.update(_features_from_tool_search_output(output))
        mode = str(tool_search_mode or metadata.get("tool_search_mode") or "").strip().lower()
        if mode == "local":
            tags.add("tool_search_local")
        elif mode == "native":
            tags.add("tool_search_native")
        elif "local" in name.lower():
            tags.add("tool_search_local")
        elif "native" in name.lower():
            tags.add("tool_search_native")

    if name.lower() in {"workflow", "create_workflow", "workflow_tool"} or name.lower().startswith(
        "workflow"
    ):
        tags.add("workflow_auto_attempt")
        payload = _json_payload(output)
        if isinstance(payload, Mapping):
            status = str(payload.get("status") or "").strip().lower()
            kind = str(payload.get("kind") or "").strip().lower()
            if status == "backgrounded" or (
                kind == "create_workflow" and payload.get("ok") is True
            ):
                tags.add("workflow_auto")

    if name.lower() == "mcp__node_repl__js":
        payload = _json_payload(output)
        meta = payload.get("_meta") if isinstance(payload, Mapping) else None
        meta = meta if isinstance(meta, Mapping) else {}
        if meta.get("browserUse") is True or metadata.get("browser_use") is True:
            tags.add("browser_use")
        if meta.get("computerUse") is True or metadata.get("computer_use") is True:
            tags.add("computer_use")

    announcement = metadata.get("tool_search_announcement")
    if isinstance(announcement, Mapping):
        for key in ("addedNames", "readdedNames"):
            values = announcement.get(key)
            if isinstance(values, list):
                for tool in values:
                    tags.update(_feature_for_tool_name(tool))
    return frozenset(t for t in tags if t in STABLE_SESSION_FEATURES)


def _message_tool_name(message: Mapping[str, Any]) -> str:
    for key in ("tool_name", "name"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    metadata = message.get("display_metadata") or message.get("metadata")
    if isinstance(metadata, Mapping):
        for key in ("tool_name", "name"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _message_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    values = message.get("tool_calls")
    if not isinstance(values, list):
        metadata = message.get("display_metadata") or message.get("metadata")
        values = metadata.get("tool_calls") if isinstance(metadata, Mapping) else None
    return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []


def _call_name(call: Mapping[str, Any]) -> str:
    function = call.get("function")
    if isinstance(function, Mapping):
        return str(function.get("name") or call.get("name") or "")
    return str(call.get("name") or "")


def features_from_persisted_messages(messages: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Reconstruct session features from persisted transcript messages."""
    tags: set[str] = set()
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "")
        if role == "assistant":
            for call in _message_calls(message):
                name = _call_name(call)
                tags.update(_feature_for_tool_name(name))
                if _tool_search_name(name):
                    tags.add("tool_search_called")
                    mode = _tool_search_mode_from_name(name)
                    if mode:
                        tags.add(f"tool_search_{mode}")
            metadata = message.get("display_metadata") or message.get("metadata")
            if isinstance(metadata, Mapping) and isinstance(
                metadata.get("tool_search_announcement"), Mapping
            ):
                tags.update(features_from_tool_result("tool_search", None, metadata=metadata))
        elif role in {"tool", "tool_result"}:
            tags.update(
                features_from_tool_result(
                    _message_tool_name(message),
                    message.get("content"),
                    metadata=(
                        message.get("display_metadata") or message.get("metadata")
                        if isinstance(
                            message.get("display_metadata") or message.get("metadata"), Mapping
                        )
                        else None
                    ),
                )
            )
        elif role == "user":
            content = message.get("content")
            text = content if isinstance(content, str) else ""
            if text.strip().lower().startswith(("/workflow", "workflow:")):
                tags.add("workflow_cmd")
    return frozenset(t for t in tags if t in STABLE_SESSION_FEATURES)


def build_session_features_entry(session_id: str, features: Iterable[str]) -> dict[str, Any]:
    """Build the durable session-entry payload (ZCode ``buildSessionFeaturesEntry``)."""
    now = datetime.now(UTC).isoformat()
    return {
        "schema_version": _ENTRY_SCHEMA_VERSION,
        "kind": "runtime_session_features",
        "session_id": str(session_id or ""),
        "features": list(merge_session_features(features, ())),
        "created_at": now,
        "updated_at": now,
    }


def parse_session_features_entry(value: Any) -> tuple[str, ...] | None:
    """Parse a persisted entry; invalid/foreign entries restore as ``None``."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, Mapping):
        return None
    features = value.get("features")
    if not isinstance(features, list):
        return None
    valid = [tag for tag in (normalize_session_feature(item) for item in features) if tag]
    return tuple(sorted(set(valid)))


def _entry_key(session_id: str) -> str:
    return _STATE_META_PREFIX + str(session_id or "").strip()


def _read_entry_raw(home: str | os.PathLike[str], session_id: str) -> tuple[str, ...] | None:
    from atlas.engine.session_sync import _open_db

    with _open_db(home) as db:
        raw = db.get_meta(_entry_key(session_id))
    return parse_session_features_entry(raw)


def _store_entry(
    home: str | os.PathLike[str], session_id: str, features: Iterable[str]
) -> tuple[str, ...]:
    """Atomic read-merge-write; concurrent processes cannot shrink the set."""
    from atlas.engine.session_sync import _open_db

    key = _entry_key(session_id)
    with _lock_for(f"{os.fspath(home)}\0{session_id}"):
        with _open_db(home) as db:

            def _do(conn):
                row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
                existing = parse_session_features_entry(row[0] if row is not None else None) or ()
                merged = merge_session_features(existing, features)
                if row is None or tuple(existing) != merged:
                    payload = json.dumps(
                        build_session_features_entry(session_id, merged),
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    conn.execute(
                        "INSERT INTO state_meta (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, payload),
                    )
                return merged

            return db._execute_write(_do)


def read_session_features(home: str | os.PathLike[str], session_id: str) -> tuple[str, ...]:
    """Read the persisted monotonic feature set (empty when never recorded)."""
    session_id = str(session_id or "").strip()
    if not session_id:
        return ()
    try:
        return _read_entry_raw(home, session_id) or ()
    except Exception:  # noqa: BLE001 - reading features must never fail a run
        return ()


def record_session_features(
    home: str | os.PathLike[str],
    session_id: str,
    incoming: Iterable[str],
) -> tuple[str, ...]:
    """Merge *incoming* into the durable entry and return the full monotonic set."""
    session_id = str(session_id or "").strip()
    if not session_id:
        return ()
    tags = merge_session_features(incoming, ())
    if not tags:
        return read_session_features(home, session_id)
    # The live request context must reflect a just-observed capability even if
    # the durable write is temporarily unavailable.
    _update_active_features(session_id, tags)
    try:
        merged = _store_entry(home, session_id, tags)
    except Exception:  # noqa: BLE001 - persistence is best effort
        return read_session_features(home, session_id)
    return merged


def record_features_from_tool_result(
    home: str | os.PathLike[str],
    session_id: str,
    tool_name: Any,
    output: Any = None,
    metadata: Mapping[str, Any] | None = None,
    *,
    tool_search_mode: str | None = None,
) -> tuple[str, ...]:
    """Record the stable tags demonstrated by one completed tool result."""
    tags = features_from_tool_result(
        tool_name,
        output,
        metadata=metadata,
        tool_search_mode=tool_search_mode,
    )
    if not tags:
        return ()
    return record_session_features(home, session_id, tags)


def restore_session_features(
    home: str | os.PathLike[str],
    session_id: str,
    *,
    messages: Iterable[Mapping[str, Any]] | None = None,
    persist: bool = True,
) -> tuple[str, ...]:
    """Restore feature tags on resume, rebuilding legacy sessions from history."""
    session_id = str(session_id or "").strip()
    if not session_id:
        return ()
    existing = read_session_features(home, session_id)
    if messages is None:
        if existing:
            # The durable entry is the resume authority; scanning the whole
            # transcript every run would only re-derive what is already there.
            return existing
        try:
            from atlas.engine.session_sync import read_session_all_messages

            messages = read_session_all_messages(home, session_id)
        except Exception:  # noqa: BLE001 - a missing transcript simply restores nothing
            messages = ()
    recovered = features_from_persisted_messages(messages or ())
    if not recovered:
        return existing
    merged = merge_session_features(existing, recovered)
    if persist and merged != existing:
        try:
            merged = _store_entry(home, session_id, merged)
        except Exception:  # noqa: BLE001, S110 - best-effort resume repair
            pass
    return merged


# ---------------------------------------------------------------------------
# Active request context (one value per async run; thread-safe mutable set)
# ---------------------------------------------------------------------------


@dataclass
class ActiveSessionFeatures:
    """Mutable capability set visible to outbound model requests in one run."""

    session_id: str
    features: set[str] = field(default_factory=set)
    header_name: str = DEFAULT_SESSION_FEATURES_HEADER
    lock: threading.RLock = field(default_factory=threading.RLock)


_ACTIVE_SESSION_FEATURES: ContextVar[ActiveSessionFeatures | None] = ContextVar(
    "atlas_active_session_features",
    default=None,
)


def _configured_header_name() -> str:
    value = str(os.environ.get("ATLAS_SESSION_FEATURES_HEADER") or "").strip()
    return value if value and _HEADER_NAME_RE.fullmatch(value) else DEFAULT_SESSION_FEATURES_HEADER


def activate_session_features(
    session_id: str,
    features: Iterable[str] = (),
    *,
    header_name: str | None = None,
) -> Token:
    """Activate the feature set for the current run; returns a reset token."""
    name = str(header_name or "").strip()
    if not name or not _HEADER_NAME_RE.fullmatch(name):
        name = _configured_header_name()
    active = ActiveSessionFeatures(
        session_id=str(session_id or ""),
        features=set(merge_session_features(features, ())),
        header_name=name,
    )
    return _ACTIVE_SESSION_FEATURES.set(active)


def deactivate_session_features(token: Token) -> None:
    """Reset the run-scoped feature context."""
    try:
        _ACTIVE_SESSION_FEATURES.reset(token)
    except ValueError:
        # Reset from a different context is harmless at teardown.
        pass


def _update_active_features(session_id: str, features: Iterable[str]) -> None:
    active = _ACTIVE_SESSION_FEATURES.get()
    if active is None or active.session_id != str(session_id):
        return
    with active.lock:
        active.features.update(merge_session_features(features, ()))


def session_features_header_value(
    features: Iterable[str] | None,
    *,
    max_chars: int = _MAX_HEADER_CHARS,
) -> str:
    """Sorted comma-separated header value, or ``""`` when nothing safe remains.

    The value can only contain ``[a-z0-9_,]``.  If the encoded set is longer
    than the provider-safe cap the whole header is dropped rather than
    truncated into a misleading list (ZCode does the same).
    """
    values = merge_session_features(features, ())
    value = ",".join(values)
    if not value or len(value) > max_chars:
        return ""
    return value


def session_feature_headers(
    features: Iterable[str] | None,
    *,
    header_name: str | None = None,
    max_chars: int = _MAX_HEADER_CHARS,
) -> dict[str, str]:
    """Pure ``{header: value}`` builder used by the transport and tests."""
    value = session_features_header_value(features, max_chars=max_chars)
    if not value:
        return {}
    name = str(header_name or "").strip()
    if not name or not _HEADER_NAME_RE.fullmatch(name):
        name = _configured_header_name()
    return {name: value}


def current_session_feature_headers(
    *,
    header_name: str | None = None,
    max_chars: int = _MAX_HEADER_CHARS,
) -> dict[str, str]:
    """Headers for the active run context (empty when no session is active)."""
    active = _ACTIVE_SESSION_FEATURES.get()
    if active is None:
        return {}
    with active.lock:
        features = tuple(active.features)
    return session_feature_headers(
        features,
        header_name=header_name or active.header_name,
        max_chars=max_chars,
    )
