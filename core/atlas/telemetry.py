"""OpenTelemetry traces for Atlas runs.

Atlas already emits a rich structured event stream, but that stream is only
visible to a client that is attached. This module exports standard OTLP spans so
an external collector (Jaeger, Tempo, Honeycomb, an OTel Collector) can see the
same work, correlated with the log stream.

Design constraints, in order of importance:

* **Off unless configured.** No endpoint means no provider, no exporter, no
  background thread, and no network client. Importing this module stays free.
  Nothing is ever sent to a DeepSeek/Atlas cloud service: the only exporters are
  the OTLP endpoints an operator sets explicitly (``OTEL_EXPORTER_OTLP_*`` or the
  ``endpoint`` argument), plus the local-only sinks below.
* **Local evidence without a collector.** A bounded in-memory ring records every
  span (``local_spans()``) and an operator can opt into a JSONL file
  (``configure_local_spans(jsonl=True)`` / ``ATLAS_LOCAL_SPANS_JSONL=1``,
  default path ``DATA_ROOT/data/telemetry/spans.jsonl``). Both are written from
  a self-contained implementation, so they work with no SDK, no endpoint, and
  no collector.
* **Never breaks a run.** Every entry point swallows its own failures. Telemetry
  that can abort an agent turn is worse than no telemetry.
* **Redaction is shared.** Attribute values pass through the same scrubber the
  logs use — by attribute *name* and by *content*, recursively — so a secret
  cannot reach a collector, a ring buffer, or a JSONL file through a span.
* **Trace ids reach the logs.** ``configure_logging`` installs a processor that
  stamps the active ``trace_id``/``span_id`` onto every log line, which is what
  makes "find the trace for this error" a single query.
"""

from __future__ import annotations

import contextvars
import copy
import itertools
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

_TRACER_NAME = "atlas"

# Session-log spans (``atlas.session.*``) ride a second, fully independent
# provider/processor/exporter so a stalled session-log export can never
# head-of-line block ordinary event spans, and vice versa (DSH parity S22:
# ordinary-event vs session-log channels with separate bounded queues).
SESSION_LOG_SPAN_PREFIX = "atlas.session."
SESSION_LOG_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_SESSION_LOG_ENDPOINT"

_state: dict[str, Any] = {
    "provider": None, "tracer": None, "endpoint": None,
    "session_provider": None, "session_tracer": None, "session_endpoint": None,
}

# Local observability sinks. These are deliberately independent of the OTLP
# provider state above: a missing SDK, a missing endpoint, or a dead collector
# must not remove the one piece of evidence a local operator can always read.
_LOCAL_SCHEMA = "atlas.span.v1"
_LOCAL_MEMORY_LIMIT = 256
_LOCAL_JSONL_ENV = "ATLAS_LOCAL_SPANS_JSONL"
_LOCAL_PATH_ENV = "ATLAS_LOCAL_SPANS_PATH"
_LOCAL_LOCK = threading.Lock()
_local_buffer: deque[dict[str, Any]] = deque(maxlen=_LOCAL_MEMORY_LIMIT)
_local_export: dict[str, Any] = {"jsonl": None, "path": None}
_local_current: Any = contextvars.ContextVar("atlas_local_span", default=None)
# Start order is recorded because the ring is appended on *completion*: a nested
# tool span closes before the turn that contains it, so append order alone would
# report the inner span first. The counter makes "oldest first" exact even when
# two spans start inside the same millisecond.
_local_sequence = itertools.count(1)


class _LocalSpan:
    """A span the local sinks own; no SDK object is required to finish it."""

    __slots__ = ("record", "started")

    def __init__(self, record: dict[str, Any], started: float) -> None:
        self.record = record
        self.started = started


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _jsonl_enabled() -> bool:
    explicit = _local_export.get("jsonl")
    if explicit is not None:
        return bool(explicit)
    return os.environ.get(_LOCAL_JSONL_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def local_span_path() -> Path:
    """Where the local JSONL exporter writes (whether or not it is enabled).

    Explicit configuration wins, then the environment, then the default under
    the data root. Nothing is created until a span is exported.
    """
    configured = _local_export.get("path")
    if configured:
        return Path(configured)
    from_env = os.environ.get(_LOCAL_PATH_ENV, "").strip()
    if from_env:
        return Path(from_env)
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "data" / "telemetry" / "spans.jsonl"


def configure_local_spans(
    *,
    jsonl: bool | None = None,
    path: str | os.PathLike[str] | None = None,
    memory_limit: int | None = None,
) -> dict[str, Any]:
    """Explicitly switch the local sinks; returns the resulting state.

    ``jsonl`` defaults to off (or the ``ATLAS_LOCAL_SPANS_JSONL`` env flag).
    ``path`` only changes the destination; it does not turn writing on by
    itself. ``memory_limit`` bounds the in-memory ring.
    """
    global _local_buffer
    with _LOCAL_LOCK:
        if jsonl is not None:
            _local_export["jsonl"] = bool(jsonl)
        if path is not None:
            _local_export["path"] = Path(path)
        if memory_limit is not None:
            limit = max(1, int(memory_limit))
            _local_buffer = deque(_local_buffer, maxlen=limit)
    return local_status()


def local_status() -> dict[str, Any]:
    return {
        "schema": _LOCAL_SCHEMA,
        "buffered": len(_local_buffer),
        "memory_limit": _local_buffer.maxlen,
        "jsonl_enabled": _jsonl_enabled(),
        "jsonl_path": str(local_span_path()),
    }


def local_spans(limit: int | None = None) -> list[dict[str, Any]]:
    """Bounded in-memory span evidence, oldest **start** first.

    The ring is appended on completion, so nested spans arrive inner-first. The
    returned list is re-sorted by start order (``started_at`` plus the start
    counter assigned when the span began), which is the order a reader expects
    from a trace. The JSONL file deliberately keeps append/completion order: it
    is an event stream, and each line is still a finished span.

    The records are copies: mutating them cannot corrupt the ring, and a caller
    cannot use the returned list to edit what the next reader sees.
    """
    with _LOCAL_LOCK:
        rows = list(_local_buffer)
    rows.sort(key=lambda row: (
        row.get("started_at") or "", row.get("sequence") or 0, row.get("span_id") or "",
    ))
    if limit is None:
        return copy.deepcopy(rows)
    if limit <= 0:
        return []
    return copy.deepcopy(rows[-limit:])


def clear_local_spans() -> None:
    """Drop the in-memory ring (tests and an explicit operator reset)."""
    with _LOCAL_LOCK:
        _local_buffer.clear()


def _local_write_jsonl(record: dict[str, Any]) -> None:
    if not _jsonl_enabled():
        return
    path = local_span_path()
    line = json.dumps(record, ensure_ascii=False, default=str)
    with _LOCAL_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")


def _local_start(name: str, attributes: dict[str, Any], kind: str) -> _LocalSpan | None:
    """Begin a local span record; returns ``None`` (and must never raise) on failure."""
    try:
        parent = _local_current.get()
        if parent is not None:
            trace_id = str(parent.record["trace_id"])
            parent_span_id = str(parent.record["span_id"])
        else:
            trace_id = uuid.uuid4().hex
            parent_span_id = None
        record: dict[str, Any] = {
            "schema": _LOCAL_SCHEMA,
            "sequence": next(_local_sequence),
            "name": str(name),
            "kind": str(kind or ""),
            "trace_id": trace_id,
            "span_id": uuid.uuid4().hex[:16],
            "parent_span_id": parent_span_id,
            "started_at": _utc_now(),
            "ended_at": None,
            "duration_ms": None,
            "status": "ok",
            "attributes": _scrub_attributes(attributes),
        }
        return _LocalSpan(record, time.perf_counter())
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError) as exc:
        log.debug("telemetry.local_span_failed", span=str(name), error=str(exc))
        return None


def _local_finish(local: _LocalSpan | None, error: BaseException | None) -> None:
    """Close a local span into the ring/JSONL; contains every failure."""
    if local is None:
        return
    record = local.record
    try:
        record["ended_at"] = _utc_now()
        record["duration_ms"] = round((time.perf_counter() - local.started) * 1000.0, 3)
        if error is not None:
            record["status"] = "error"
            record["error"] = {"type": type(error).__name__}
            try:
                from atlas import secrets_store

                record["error"]["message"] = secrets_store.scrub(str(error))[:300]
            except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError):
                record["error"]["message"] = ""
        with _LOCAL_LOCK:
            _local_buffer.append(record)
        try:
            _local_write_jsonl(record)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            log.debug("telemetry.local_export_failed", error=str(exc))
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError) as exc:
        # Telemetry must never abort the caller, not even while closing a span.
        log.debug("telemetry.local_span_finish_failed", error=str(exc))


def endpoint_from_env() -> str | None:
    """Resolve the OTLP endpoint from the environment, or ``None``."""
    for key in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return None


def session_log_endpoint_from_env() -> str | None:
    """Resolve the dedicated session-log OTLP endpoint, or ``None``.

    A missing dedicated endpoint means the session-log channel shares the
    ordinary-event endpoint (still with its own queue and exporter).
    """
    value = os.environ.get(SESSION_LOG_ENDPOINT_ENV, "").strip()
    return value or None


def is_enabled() -> bool:
    """True once a real provider is installed."""
    return _state["provider"] is not None


def setup_telemetry(
    endpoint: str | None = None,
    *,
    service_name: str = "atlas",
    session_log_endpoint: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Install global tracer providers exporting OTLP/HTTP over two channels.

    Channel one carries ordinary event spans. Channel two carries
    ``atlas.session.*`` session-log spans on its own provider, batch
    processor, bounded queue, and exporter, so neither channel can
    head-of-line block the other. When no dedicated session-log endpoint is
    configured the second channel shares the first endpoint but never the
    queue.

    Returns a status dict; never raises. Calling twice is a no-op unless ``force``.
    """
    if _state["provider"] is not None and not force:
        return {"enabled": True, "endpoint": _state["endpoint"], "already": True}

    resolved = endpoint or endpoint_from_env()
    if not resolved:
        return {"enabled": False, "reason": "no endpoint configured"}

    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        log.warning("telemetry.unavailable", error=str(exc))
        return {"enabled": False, "reason": f"missing dependency: {exc}"}

    try:
        resource = Resource.create({
            "service.name": service_name,
            "service.version": _version(),
        })
        provider = TracerProvider(resource=resource)
        # A local collector is on the same machine; a batch of 512 with a 5s delay
        # keeps per-turn overhead invisible while bounding loss on hard exit.
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=resolved),
                max_queue_size=2048,
                max_export_batch_size=512,
                schedule_delay_millis=5000,
            )
        )
        trace.set_tracer_provider(provider)

        session_resolved = (
            session_log_endpoint or session_log_endpoint_from_env() or resolved
        )
        # Deliberately NOT installed as the global tracer provider: it is only
        # reachable through span() name routing below, and it owns a separate
        # queue/exporter so session-log backpressure stays isolated.
        session_provider = TracerProvider(resource=resource)
        session_provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=session_resolved),
                max_queue_size=2048,
                max_export_batch_size=512,
                schedule_delay_millis=5000,
            )
        )
        _state.update(
            provider=provider, tracer=provider.get_tracer(_TRACER_NAME), endpoint=resolved,
            session_provider=session_provider,
            session_tracer=session_provider.get_tracer(f"{_TRACER_NAME}.session"),
            session_endpoint=session_resolved,
        )
        log.info("telemetry.enabled", endpoint=resolved, session_log_endpoint=session_resolved)
        return {"enabled": True, "endpoint": resolved, "session_log_endpoint": session_resolved}
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        ImportError,
        AssertionError,
    ) as exc:  # telemetry must not break startup
        log.warning("telemetry.setup_failed", error=str(exc))
        return {"enabled": False, "reason": str(exc)}


def shutdown() -> None:
    """Flush pending spans on both channels. Safe to call when nothing was configured."""
    providers = [_state["provider"], _state["session_provider"]]
    if providers[0] is None:
        return
    try:
        for provider in providers:
            if provider is None:
                continue
            try:
                provider.shutdown()
            except (RuntimeError, OSError, ValueError, TypeError, AttributeError, KeyError, AssertionError) as exc:
                log.warning("telemetry.shutdown_failed", error=str(exc))
    finally:
        _state.update(
            provider=None, tracer=None, endpoint=None,
            session_provider=None, session_tracer=None, session_endpoint=None,
        )


def _version() -> str:
    try:
        from atlas import __version__

        return str(__version__)
    except (ImportError, AttributeError):
        return "unknown"


def service_version() -> str:
    """Public product-telemetry attribute source for the running Atlas version."""
    return _version()


def _scrub_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    """Redact secret-looking values recursively, by name *and* by content.

    Two layers, because either alone leaks:

    * ``is_secret_key`` on the **attribute name** — a span attribute called
      ``api_key`` is a secret regardless of what its value looks like, and
      ``scrub`` is context-based (it needs ``key=value`` in a string), so it
      passes a bare ``sk-...`` straight through.
    * ``scrub`` on every string — catches embedded credentials in free text.

    Nested dicts/lists keep their shape and carry their dotted attribute path
    down (``headers.Authorization``), so a credential nested inside a container
    is still recognised by name. Non-string scalars stay as they are: an
    attribute called ``max_output_tokens`` with the value ``8192`` is a count,
    not a token.
    """
    try:
        from atlas import secrets_store
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError):
        secrets_store = None  # type: ignore[assignment]

    safe: dict[str, Any] = {}
    for key, value in attributes.items():
        name = str(key)
        safe[name] = _scrub_attribute_value(name, value, secrets_store)
    return safe


def _scrub_attribute_value(key: str, value: Any, secrets_store: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(name): _scrub_attribute_value(
                f"{key}.{name}" if key else str(name), item, secrets_store
            )
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_scrub_attribute_value(key, item, secrets_store) for item in value]
    if isinstance(value, str):
        # ``scrub`` applies the name rule and the numeric exemption together:
        # ``api_key`` is masked, ``max_output_tokens = "8192"`` stays readable.
        # Telemetry is an external egress, so the one egress scrub always runs too.
        from atlas.engine.agent.redact import redact_for_egress

        scrubbed = secrets_store.scrub(value, key) if secrets_store is not None else value
        return redact_for_egress(scrubbed)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    from atlas.engine.agent.redact import redact_for_egress

    scrubbed = secrets_store.scrub(str(value), key) if secrets_store is not None else str(value)
    return redact_for_egress(scrubbed)


def _otel_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    """Coerce scrubbed attributes into the scalar shapes OTel accepts.

    OTel attributes are scalars or homogeneous scalar sequences; a nested table
    would be dropped by the SDK (and possibly logged as an exporter warning).
    The scrubbed structure is serialised as JSON instead, which keeps every
    masked value visible in the collector without changing what was hidden.
    """
    safe: dict[str, Any] = {}
    for key, value in attributes.items():
        if value is None:
            continue
        safe[key] = _otel_attribute_value(value)
    return safe


def _otel_attribute_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        if all(item is None or isinstance(item, (bool, int, float, str)) for item in value):
            return [item for item in value if item is not None]
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _tracer_for(name: str) -> Any:
    """Route a span to its channel by name prefix.

    ``atlas.session.*`` spans go to the independent session-log channel; every
    other span goes to the ordinary-event channel.
    """
    if name.startswith(SESSION_LOG_SPAN_PREFIX):
        return _state["session_tracer"]
    return _state["tracer"]


@contextmanager
def span(
    name: str, attributes: dict[str, Any] | None = None, *, kind: str = ""
) -> Iterator[Any]:
    """Record a span locally, and export it through OTLP when one is configured.

    Yields the SDK span so callers can set attributes mid-flight; they must not
    assume it is non-``None``. ``atlas.session.*`` names go to the independent
    session-log channel.

    The local record is written whether or not an SDK/provider/collector exists:
    no endpoint yields ``None`` here (unchanged contract) while ``local_spans()``
    and the optional JSONL file still receive a scrubbed record. ``kind`` labels
    the record (``turn``/``tool``/``model_call``/...) without leaking into the
    OTLP span name.
    """
    local = _local_start(name, attributes or {}, kind)
    local_token = _local_current.set(local) if local is not None else None
    span_context = None
    current = None
    tracer = _tracer_for(name)
    if tracer is not None:
        try:
            span_context = tracer.start_as_current_span(name)
            current = span_context.__enter__()
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # a span must never abort the caller
            log.debug("telemetry.span_failed", span=name, error=str(exc))
            span_context = None
            current = None

    if current is not None and attributes:
        try:
            for key, value in _otel_attributes(_scrub_attributes(attributes)).items():
                current.set_attribute(key, value)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # telemetry cannot abort the caller
            log.debug("telemetry.span_attributes_failed", span=name, error=str(exc))

    try:
        yield current
    except BaseException as exc:
        # Preserve the caller's exception. The exporter should see it, but a
        # broken span processor must not replace it with its own failure.
        if span_context is not None:
            try:
                span_context.__exit__(type(exc), exc, exc.__traceback__)
            except (RuntimeError, ValueError, TypeError, AttributeError) as span_exc:
                log.debug("telemetry.span_failed", span=name, error=str(span_exc))
        _local_finish(local, exc)
        if local_token is not None:
            _local_current.reset(local_token)
        raise
    else:
        if span_context is not None:
            try:
                span_context.__exit__(None, None, None)
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # telemetry cannot abort the caller
                log.debug("telemetry.span_failed", span=name, error=str(exc))
        _local_finish(local, None)
        if local_token is not None:
            _local_current.reset(local_token)


@contextmanager
def turn_span(
    turn_id: str | int | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """Span for one agent turn. ``turn.id`` is added when the caller knows it."""
    attrs = dict(attributes or {})
    if turn_id is not None:
        attrs.setdefault("turn.id", str(turn_id))
    with span("atlas.turn", attrs, kind="turn") as current:
        yield current


@contextmanager
def tool_span(
    tool_name: str,
    attributes: dict[str, Any] | None = None,
    *,
    tool_call_id: str | None = None,
) -> Iterator[Any]:
    """Span for one tool invocation; the tool name is an attribute, scrubbed like any other."""
    attrs = dict(attributes or {})
    attrs.setdefault("tool.name", str(tool_name))
    if tool_call_id is not None:
        attrs.setdefault("tool.call_id", str(tool_call_id))
    with span("atlas.tool", attrs, kind="tool") as current:
        yield current


@contextmanager
def model_call_span(
    model: str,
    attributes: dict[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> Iterator[Any]:
    """Span for one model call; never includes prompts or responses on its own."""
    attrs = dict(attributes or {})
    attrs.setdefault("model.name", str(model))
    if provider is not None:
        attrs.setdefault("model.provider", str(provider))
    with span("atlas.model_call", attrs, kind="model_call") as current:
        yield current


def current_ids() -> dict[str, str]:
    """Active ``trace_id``/``span_id`` as hex, or ``{}`` when none."""
    try:
        from opentelemetry import trace

        context = trace.get_current_span().get_span_context()
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        return {}
    if not context or not context.is_valid:
        return {}
    return {
        "trace_id": format(context.trace_id, "032x"),
        "span_id": format(context.span_id, "016x"),
    }


def product_event(name: str, attributes: dict[str, Any] | None = None) -> bool:
    """Export an explicitly selected product event through the configured OTLP sink.

    Only attributes supplied by the caller are included. Session history and
    runtime context are never inspected by this entry point.
    """
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", name):
        return False
    with span("atlas.product") as current:
        if current is None:
            return False
        try:
            current.add_event(
                name, attributes=_otel_attributes(_scrub_attributes(attributes or {})),
            )
        except (RuntimeError, ValueError, TypeError, AttributeError, OSError) as exc:  # product analytics is best-effort
            log.debug("telemetry.product_event_failed", error=str(exc))
            return False
    return True


def trace_log_processor(
    _logger: Any, _method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Structlog processor: stamp trace context onto every log record."""
    ids = current_ids()
    if ids:
        event_dict.update(ids)
    return event_dict


def status() -> dict[str, Any]:
    """Introspection payload describing the current telemetry state."""
    return {
        "enabled": is_enabled(),
        "endpoint": _state["endpoint"],
        "session_log_endpoint": _state["session_endpoint"],
        "channels": {
            "events": {"endpoint": _state["endpoint"], "queue": "independent"},
            "session-log": {"endpoint": _state["session_endpoint"], "queue": "independent"},
        },
        "configured_via": (
            "argument" if is_enabled() else ("env" if endpoint_from_env() else None)
        ),
        "local": local_status(),
        "env": {
            key: bool(os.environ.get(key))
            for key in (
                "OTEL_EXPORTER_OTLP_ENDPOINT",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                SESSION_LOG_ENDPOINT_ENV,
                _LOCAL_JSONL_ENV,
                _LOCAL_PATH_ENV,
            )
        },
    }
