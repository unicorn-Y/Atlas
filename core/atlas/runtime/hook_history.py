"""Durable ``hook.ran`` history for a reopened conversation.

Live hook executions are streamed as ``hook.ran`` events and the UI aggregates
them per turn into a footer anchor.  That stream lives only in the active run's
in-memory event buffer, so reopening a session lost the summary.  This module
writes the *same* executions into the conversation's append-only session event
journal so the history view can rebuild the anchor.

Privacy contract (the reason this module exists instead of journaling the live
log verbatim): an emitted ``hook.ran`` log carries ``output``, ``stderr``, the
raw ``source`` (which can embed absolute settings paths) and, for legacy Atlas
hooks, the command was already run.  Only the fields the UI renders are
persisted:

``event``, ``name``, ``sourceKind``, ``status``, ``duration_ms``,
``exit_code``, ``run_id`` and ``turn_id``.

Everything else — stdout, stderr, paths, commands, tool input/result, trust
state — is dropped before the payload reaches ``SessionDB``.

Writes are idempotent per ``(run_id, hook_id, attempt)`` invocation: the same
execution recorded twice in one process appends one journal row, while a real
re-execution (different attempt, different tool call) is a new row.  Journal
failures are swallowed and logged: hook history must never fail a turn.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Session event type understood by the renderer's `hook.ran` timeline case.
EVENT_TYPE = "hook.ran"

#: The only fields that may enter the durable journal.
WHITELIST_FIELDS = frozenset({
    "event", "name", "sourceKind", "status",
    "duration_ms", "exit_code", "run_id", "turn_id",
})

_STATUSES = frozenset({
    "success", "blocked", "failed", "timed_out", "cancelled", "running",
})
_SAFE_LABEL = re.compile(r"^[^\x00-\x1f\\/]{1,80}$")
_MAX_SEEN = 4096
# Invocations are told apart by their inputs; bound the material hashed so a
# large tool result cannot make every hook write expensive.
_FINGERPRINT_CHARS = 16_384
_SEEN: OrderedDict[tuple[str, str, str, str, str], None] = OrderedDict()
_SEEN_LOCK = threading.Lock()


def _reset_idempotency_cache() -> None:
    """Clear the in-process dedupe cache (tests only)."""
    with _SEEN_LOCK:
        _SEEN.clear()


def _resolve_home(home: str | Path | None) -> Path | None:
    if home is not None:
        try:
            return Path(home).expanduser()
        except (TypeError, ValueError, OSError):
            return None
    try:
        from atlas.config import DATA_ROOT
    except Exception:  # noqa: BLE001 - a missing config must not fail a hook turn
        logger.warning("hook_history.data_root_unavailable", exc_info=True)
        return None
    try:
        return Path(DATA_ROOT)
    except (TypeError, ValueError, OSError):
        return None


def _text(value: Any, *, max_length: int = 200) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    return text[:max_length]


def _safe_label(value: Any) -> str:
    """A display identity that can never be a filesystem path."""
    text = _text(value)
    return text if text and _SAFE_LABEL.fullmatch(text) else ""


def _number(value: Any) -> int | float | None:
    """An int/float (or numeric string) without booleans or NaN/Infinity."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = value
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _duration_ms(value: Any) -> int | float | None:
    number = _number(value)
    if number is None or number < 0:
        return None
    return min(number, 86_400_000)


def _exit_code(value: Any) -> int | None:
    number = _number(value)
    if number is None or not float(number).is_integer():
        return None
    return int(number)


def _source_kind(value: Any) -> str:
    """Collapse a raw source (which may embed a path) onto the visible kinds."""
    raw = _text(value).lower()
    if not raw:
        return ""
    if raw in {"user", "project", "plugin", "unknown"}:
        return raw
    if raw.startswith("plugin"):
        return "plugin"
    if raw.startswith(("claude:project", "codex:project", "claude:local")):
        return "project"
    if raw.startswith(("claude:user", "codex:user", "atlas")):
        return "user"
    return "unknown"


def _status(payload: Mapping[str, Any]) -> str:
    raw = _text(
        payload.get("status") or payload.get("outcome") or payload.get("state")
    ).lower()
    if raw in _STATUSES:
        return raw
    if raw == "started":
        return "running"
    if raw == "timeout":
        return "timed_out"
    if raw == "canceled":
        return "cancelled"
    if raw == "error":
        return "failed"
    if raw == "completed":
        return "success"
    if payload.get("timed_out") is True:
        return "timed_out"
    if payload.get("cancelled") is True:
        return "cancelled"
    if payload.get("blocked") is True:
        return "blocked"
    exit_code = _exit_code(payload.get("exit_code"))
    if exit_code is None:
        return ""
    if exit_code == 0:
        return "success"
    if exit_code == 2:
        return "blocked"
    return "failed"


def _record_payload(
    payload: Mapping[str, Any], conversation_id: str, run_id: str,
) -> dict[str, Any]:
    """Build the whitelisted journal payload (no output/stderr/paths/commands)."""
    record: dict[str, Any] = {}
    event = _safe_label(payload.get("event"))
    if event:
        record["event"] = event
    name = _safe_label(payload.get("name")) or _safe_label(payload.get("hook_id"))
    if name:
        record["name"] = name
    source_kind = _source_kind(
        payload.get("sourceKind") if "sourceKind" in payload else payload.get("source")
    )
    if source_kind:
        record["sourceKind"] = source_kind
    status = _status(payload)
    if status:
        record["status"] = status
    duration_ms = _duration_ms(payload.get("duration_ms"))
    if duration_ms is not None:
        record["duration_ms"] = duration_ms
    exit_code = _exit_code(payload.get("exit_code"))
    if exit_code is not None:
        record["exit_code"] = exit_code
    run = _text(run_id or payload.get("run_id"), max_length=128)
    if run:
        record["run_id"] = run
    turn = _text(payload.get("turn_id"), max_length=128) or run
    if turn:
        record["turn_id"] = turn
    return {key: value for key, value in record.items() if key in WHITELIST_FIELDS}


def _invocation_fingerprint(payload: Mapping[str, Any]) -> str:
    """Stable digest of a hook *invocation* (not its output) for dedupe."""
    material: dict[str, Any] = {
        key: payload.get(key)
        for key in ("event", "tool_call_id", "tool_name", "step", "parameters")
    }
    try:
        encoded = json.dumps(material, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(encoded[:_FINGERPRINT_CHARS].encode("utf-8")).hexdigest()[:24]


def _identity(
    payload: Mapping[str, Any], conversation_id: str, run_id: str,
) -> tuple[str, str, str, str, str]:
    hook_id = _text(payload.get("hook_id") or payload.get("id"), max_length=128)
    raw_attempt = payload.get("attempt")
    if raw_attempt is None or isinstance(raw_attempt, bool):
        raw_attempt = payload.get("attempt_id")
    attempt = "" if raw_attempt is None or isinstance(raw_attempt, bool) else _text(
        str(raw_attempt), max_length=64,
    )
    return (
        conversation_id, run_id, hook_id, attempt,
        _invocation_fingerprint(payload),
    )


def _claim(identity: tuple[str, str, str, str, str]) -> bool:
    """Reserve one execution identity; ``False`` means it was already written."""
    with _SEEN_LOCK:
        if identity in _SEEN:
            _SEEN.move_to_end(identity)
            return False
        _SEEN[identity] = None
        while len(_SEEN) > _MAX_SEEN:
            _SEEN.popitem(last=False)
        return True


def _release(identity: tuple[str, str, str, str, str]) -> None:
    """A failed append must not claim the identity forever."""
    with _SEEN_LOCK:
        _SEEN.pop(identity, None)


def record_hook_run(
    home: str | Path | None,
    conversation_id: str,
    run_id: str,
    payload: Mapping[str, Any],
) -> bool:
    """Journal one executed hook; never raises and never blocks the turn.

    Returns ``True`` when a new session event was appended, ``False`` when the
    call was skipped (no conversation), deduplicated, or the append failed.
    """
    try:
        conversation = _text(conversation_id, max_length=200)
        if not conversation or not isinstance(payload, Mapping):
            return False
        root = _resolve_home(home)
        if root is None:
            return False
        run = _text(run_id, max_length=128)
        record = _record_payload(payload, conversation, run)
        if not record:
            return False
        # Without a run identity there is no safe "same execution" key; record
        # it rather than risk hiding a genuinely separate run.
        identity = _identity(payload, conversation, run) if run else None
        if identity is not None and not _claim(identity):
            return False

        from atlas.engine import session_sync

        session_sync.append_session_event(
            root / "engine", conversation, EVENT_TYPE, record,
        )
        return True
    except Exception:  # noqa: BLE001 - hook history must never fail a turn
        logger.warning(
            "hook_history.record_failed",
            extra={"conversation_id": str(conversation_id or "")},
            exc_info=True,
        )
        if "identity" in locals() and identity is not None:
            _release(identity)
        return False
