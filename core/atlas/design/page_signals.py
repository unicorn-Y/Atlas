"""Bounded, redacted ingestion of continuous browser page signals.

The guest script (see ``frontend/.../pageSignals.ts``) observes DOM mutations,
layout shifts, long tasks, clicks and inputs, buffers them in the page and the
renderer drains that buffer with ``executeJavaScript`` and batch-POSTs it here.
No guest code is ever evaluated by this module; every incoming value is treated
as data and normalized field by field.

Privacy rules applied to every accepted event:

* input values are never accepted: only the field name, input type and value
  **length** are stored, with ``redacted: true``;
* free text (click labels, selectors, task names) is stripped of e-mails, long
  digit runs, bearer tokens/JWTs and URL query values;
* attribute values are never stored, only attribute names;
* strings are length-capped and control characters are removed.

Volume is bounded twice: per batch (type quotas + total) and per session
(ring buffer + a small token window), so a noisy page cannot grow process
memory without limit. The store lives in memory only and is cleared explicitly.
"""
from __future__ import annotations

import re
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable
from typing import Any

MAX_BATCH_EVENTS = 200
MAX_SESSION_EVENTS = 500
MAX_SESSIONS = 50
MAX_TIMELINE = 100
MAX_EVENTS_PER_WINDOW = 600
WINDOW_SECONDS = 1.0
MAX_SELECTOR = 160
MAX_TEXT = 80
MAX_NAME = 64
MAX_ATTRIBUTE_NAMES = 8
MAX_SOURCES = 4
MAX_VALUE_LENGTH = 10_000_000

EVENT_TYPES = frozenset({
    "dom_mutation", "layout_shift", "long_task", "click", "input", "performance",
})
TYPE_LIMITS: dict[str, int] = {
    "dom_mutation": 120,
    "layout_shift": 40,
    "long_task": 40,
    "click": 40,
    "input": 40,
    "performance": 40,
}
PERFORMANCE_METRICS = frozenset({
    "ttfb", "fcp", "lcp", "cls", "tbt", "dom_content_loaded", "load", "inp",
})

_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_METRIC_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_FIELD_RE = re.compile(r"^[A-Za-z0-9_\-\[\].:]{0,64}$")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_QUERY_RE = re.compile(
    r"(^|[\s?&])((?:token|key|secret|password|passwd|auth|session|sig|code|state)=)[^&#\s]+",
    re.I,
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}")
_LONG_DIGITS_RE = re.compile(r"(?:\+?\d[\d\s().-]{5,}\d|\d{6,})")
_SECRET_FIELD_RE = re.compile(
    r"(pass(?:word|wd)?|token|secret|api[-_]?key|auth|session|cookie|credit|card|cvv|ssn)",
    re.I,
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_QUOTED_ATTR_RE = re.compile(r"(\[[^\]=\s]+)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\]\s]+)(\])")


# ------------------------------------------------------------------ sanitizers
def redact_text(value: Any, limit: int = MAX_TEXT) -> str:
    """Strip common identifiers from free text and cap its length."""
    text = _CONTROL_RE.sub(" ", str(value if value is not None else ""))
    text = " ".join(text.split())
    text = _EMAIL_RE.sub("[email]", text)
    text = _JWT_RE.sub("[token]", text)
    text = _BEARER_RE.sub("Bearer [redacted]", text)
    text = _URL_QUERY_RE.sub(r"\1\2[redacted]", text)
    text = _LONG_DIGITS_RE.sub("[number]", text)
    return text[:limit]


def sanitize_selector(value: Any, limit: int = MAX_SELECTOR) -> str:
    """Keep a recognisable selector shape but drop attribute values/text."""
    text = _CONTROL_RE.sub(" ", str(value if value is not None else ""))
    text = " ".join(text.split())
    text = _QUOTED_ATTR_RE.sub(r"\1\2", text)
    text = redact_text(text, limit * 2)
    return text[:limit]


def _field_name(value: Any) -> str:
    text = _CONTROL_RE.sub("", str(value if value is not None else ""))[:MAX_NAME]
    if not _FIELD_RE.match(text):
        return ""
    if _SECRET_FIELD_RE.search(text):
        return "[redacted]"
    return text


def _bounded_int(value: Any, minimum: int = 0, maximum: int = MAX_VALUE_LENGTH) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return minimum
    if not isinstance(number, int):
        return minimum
    return max(minimum, min(maximum, number))


def _bounded_float(value: Any, *, minimum: float = 0.0, maximum: float = 1e12) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return minimum
    if number != number or number in (float("inf"), float("-inf")):
        return minimum
    return max(minimum, min(maximum, round(number, 3)))


def _timestamp(value: Any, fallback: int) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return fallback
    if number <= 0:
        return fallback
    # Guest clocks can be far off; clamp to a plausible epoch window.
    return max(1_000_000_000_000, min(9_999_999_999_999, number))


# ----------------------------------------------------------------- normalization
def _dom_mutation(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    attributes = raw.get("attributes")
    names = []
    if isinstance(attributes, list):
        names = [
            _field_name(item) for item in attributes[:MAX_ATTRIBUTE_NAMES]
        ]
    single = _field_name(raw.get("attribute"))
    if single:
        names.append(single)
    return {
        "type": "dom_mutation",
        "ts": ts,
        "target": sanitize_selector(raw.get("target")),
        "added": _bounded_int(raw.get("added"), 0, 10_000),
        "removed": _bounded_int(raw.get("removed"), 0, 10_000),
        "attributes": [name for name in dict.fromkeys(names) if name][:MAX_ATTRIBUTE_NAMES],
        "attribute_values": False,
    }


def _layout_shift(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    sources = raw.get("sources")
    rows: list[str] = []
    if isinstance(sources, list):
        rows = [sanitize_selector(item, 80) for item in sources[:MAX_SOURCES]]
    return {
        "type": "layout_shift",
        "ts": ts,
        "value": _bounded_float(raw.get("value"), maximum=1000.0),
        "sources": [item for item in rows if item],
        "had_recent_input": bool(
            raw.get("had_recent_input") or raw.get("hadRecentInput")
        ),
    }


def _long_task(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    return {
        "type": "long_task",
        "ts": ts,
        "duration_ms": _bounded_float(raw.get("duration"), maximum=600_000.0),
        "name": redact_text(raw.get("name"), MAX_NAME),
        "attribution": sanitize_selector(raw.get("attribution"), 80),
    }


def _click(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    return {
        "type": "click",
        "ts": ts,
        "target": sanitize_selector(raw.get("target")),
        "tag": redact_text(raw.get("tag"), 32).lower(),
        "text": redact_text(raw.get("text"), MAX_TEXT),
        "redacted": True,
    }


def _input(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    # The value itself is never read, even if a caller sends one.
    return {
        "type": "input",
        "ts": ts,
        "target": sanitize_selector(raw.get("target")),
        "tag": redact_text(raw.get("tag"), 32).lower(),
        "input_type": redact_text(raw.get("input_type") or raw.get("type"), 32).lower(),
        "field": _field_name(raw.get("field")),
        "value_length": _bounded_int(
            raw.get("value_length") if raw.get("value_length") is not None
            else raw.get("valueLength"),
            0, MAX_VALUE_LENGTH,
        ),
        "redacted": True,
    }


def _performance(raw: dict[str, Any], ts: int) -> dict[str, Any]:
    metric = str(raw.get("metric") or "").strip().lower()
    if not _METRIC_RE.match(metric):
        return {}
    if metric not in PERFORMANCE_METRICS:
        metric = "custom"
    return {
        "type": "performance",
        "ts": ts,
        "metric": metric,
        "value": _bounded_float(raw.get("value")),
        "name": redact_text(raw.get("name"), MAX_NAME) if metric == "custom" else "",
    }


_SANITIZERS: dict[str, Callable[[dict[str, Any], int], dict[str, Any]]] = {
    "dom_mutation": _dom_mutation,
    "layout_shift": _layout_shift,
    "long_task": _long_task,
    "click": _click,
    "input": _input,
    "performance": _performance,
}


def sanitize_event(raw: Any, *, now_ms: int | None = None) -> dict[str, Any] | None:
    """Normalize one guest event; unknown or malformed events return ``None``."""
    if not isinstance(raw, dict):
        return None
    event_type = str(raw.get("event_type") or raw.get("type") or "").strip().lower()
    sanitizer = _SANITIZERS.get(event_type)
    if sanitizer is None:
        return None
    fallback = int(now_ms if now_ms is not None else time.time() * 1000)
    event = sanitizer(raw, _timestamp(raw.get("ts", raw.get("timestamp")), fallback))
    return event or None


# -------------------------------------------------------------------- summary
def summarize(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic counters and performance aggregates for one session."""
    rows = list(events)
    counts: Counter[str] = Counter(str(item.get("type") or "") for item in rows)
    layout_values = [
        float(item.get("value") or 0.0)
        for item in rows if item.get("type") == "layout_shift"
    ]
    long_tasks = [
        float(item.get("duration_ms") or 0.0)
        for item in rows if item.get("type") == "long_task"
    ]
    mutations = [item for item in rows if item.get("type") == "dom_mutation"]
    performance: dict[str, float] = {}
    for item in rows:
        if item.get("type") != "performance":
            continue
        metric = str(item.get("metric") or "")
        if metric in {"custom", ""}:
            continue
        performance[metric] = float(item.get("value") or 0.0)
    timestamps = [int(item.get("ts") or 0) for item in rows if int(item.get("ts") or 0) > 0]
    first_ts = min(timestamps) if timestamps else 0
    last_ts = max(timestamps) if timestamps else 0
    return {
        "total": len(rows),
        "counts": {key: counts.get(key, 0) for key in sorted(EVENT_TYPES)},
        "layout_shift_total": round(sum(layout_values), 3),
        "layout_shift_max": round(max(layout_values, default=0.0), 3),
        "long_task_count": len(long_tasks),
        "long_task_total_ms": round(sum(long_tasks), 1),
        "long_task_max_ms": round(max(long_tasks, default=0.0), 1),
        "mutations": len(mutations),
        "attribute_mutations": sum(
            1 for item in mutations if item.get("attributes")
        ),
        "added_nodes": sum(int(item.get("added") or 0) for item in mutations),
        "removed_nodes": sum(int(item.get("removed") or 0) for item in mutations),
        "clicks": counts.get("click", 0),
        "inputs": counts.get("input", 0),
        "performance": performance,
        "window": {
            "first_ts": first_ts,
            "last_ts": last_ts,
            "duration_ms": max(0, last_ts - first_ts),
        },
        "redacted_inputs": True,
    }


# ----------------------------------------------------------------------- store
class SignalStore:
    """In-memory, capped per-session signal store with a coarse rate window."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_sessions: int = MAX_SESSIONS,
        max_session_events: int = MAX_SESSION_EVENTS,
        max_events_per_window: int = MAX_EVENTS_PER_WINDOW,
        window_seconds: float = WINDOW_SECONDS,
    ) -> None:
        self._clock = clock
        self._max_sessions = max(1, max_sessions)
        self._max_session_events = max(1, max_session_events)
        self._max_events_per_window = max(1, max_events_per_window)
        self._window_seconds = max(0.001, window_seconds)
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _session(self, session_id: str) -> dict[str, Any]:
        row = self._sessions.get(session_id)
        if row is None:
            row = {
                "events": [],
                "window_start": self._clock(),
                "window_count": 0,
                "received": 0,
            }
            self._sessions[session_id] = row
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)
        self._sessions.move_to_end(session_id)
        return row

    def ingest(self, session_id: str, events: Iterable[Any]) -> dict[str, Any]:
        valid_id = str(session_id or "").strip()
        if not _SESSION_RE.match(valid_id):
            raise ValueError("invalid session_id")
        row = self._session(valid_id)
        now = self._clock()
        if now - float(row["window_start"]) >= self._window_seconds:
            row["window_start"] = now
            row["window_count"] = 0
        per_type: Counter[str] = Counter()
        accepted: list[dict[str, Any]] = []
        dropped = 0
        throttled = 0
        for raw in list(events)[:MAX_BATCH_EVENTS]:
            if int(row["window_count"]) + len(accepted) >= self._max_events_per_window:
                throttled += 1
                continue
            event = sanitize_event(raw)
            if event is None:
                dropped += 1
                continue
            if per_type[event["type"]] >= TYPE_LIMITS[event["type"]]:
                dropped += 1
                continue
            per_type[event["type"]] += 1
            accepted.append(event)
        row["window_count"] = int(row["window_count"]) + len(accepted)
        row["received"] = int(row["received"]) + len(accepted)
        row["events"].extend(accepted)
        overflow = len(row["events"]) - self._max_session_events
        if overflow > 0:
            del row["events"][:overflow]
        return {
            "session_id": valid_id,
            "accepted": len(accepted),
            "dropped": dropped,
            "throttled": throttled,
            "events": accepted,
            "stored": len(row["events"]),
        }

    def snapshot(self, session_id: str) -> dict[str, Any]:
        valid_id = str(session_id or "").strip()
        row = self._sessions.get(valid_id)
        events = list(row["events"]) if row else []
        return {
            "session_id": valid_id,
            "timeline": events[-MAX_TIMELINE:],
            "stored": len(events),
            "summary": summarize(events),
            "limits": {
                "max_batch_events": MAX_BATCH_EVENTS,
                "max_session_events": self._max_session_events,
                "max_timeline": MAX_TIMELINE,
                "events_per_window": self._max_events_per_window,
                "window_seconds": self._window_seconds,
            },
        }

    def clear(self, session_id: str) -> bool:
        return self._sessions.pop(str(session_id or "").strip(), None) is not None

    def clear_all(self) -> int:
        count = len(self._sessions)
        self._sessions.clear()
        return count


SIGNAL_STORE = SignalStore()


def ingest_signals(session_id: str, events: Iterable[Any]) -> dict[str, Any]:
    """Ingest one drained batch and include the refreshed session summary."""
    result = SIGNAL_STORE.ingest(session_id, events)
    snapshot = SIGNAL_STORE.snapshot(session_id)
    return {
        **result,
        "summary": snapshot["summary"],
        "stored": snapshot["stored"],
        "limits": snapshot["limits"],
    }


def session_snapshot(session_id: str) -> dict[str, Any]:
    return SIGNAL_STORE.snapshot(session_id)


def clear_session(session_id: str) -> dict[str, Any]:
    return {"session_id": str(session_id or "").strip(), "cleared": SIGNAL_STORE.clear(session_id)}


__all__ = [
    "EVENT_TYPES",
    "MAX_BATCH_EVENTS",
    "MAX_SESSION_EVENTS",
    "MAX_TIMELINE",
    "SIGNAL_STORE",
    "TYPE_LIMITS",
    "SignalStore",
    "clear_session",
    "ingest_signals",
    "redact_text",
    "sanitize_event",
    "sanitize_selector",
    "session_snapshot",
    "summarize",
]
