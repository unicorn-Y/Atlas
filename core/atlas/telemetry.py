"""OpenTelemetry traces for Atlas runs.

Atlas already emits a rich structured event stream, but that stream is only
visible to a client that is attached. This module exports standard OTLP spans so
an external collector (Jaeger, Tempo, Honeycomb, an OTel Collector) can see the
same work, correlated with the log stream.

Design constraints, in order of importance:

* **Off unless configured.** No endpoint means no provider, no exporter, no
  background thread. Importing this module must stay free.
* **Never breaks a run.** Every entry point swallows its own failures. Telemetry
  that can abort an agent turn is worse than no telemetry.
* **Redaction is shared.** Attribute values pass through the same scrubber the
  logs use, so a secret cannot reach a collector through a span attribute.
* **Trace ids reach the logs.** ``configure_logging`` installs a processor that
  stamps the active ``trace_id``/``span_id`` onto every log line, which is what
  makes "find the trace for this error" a single query.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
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
    """Redact secret-looking values, and coerce to OTel-safe scalar types.

    Two layers, because either alone leaks:

    * ``is_secret_key`` on the **attribute name** — a span attribute called
      ``api_key`` is a secret regardless of what its value looks like, and
      ``scrub`` is context-based (it needs ``key=value`` in a string), so it
      passes a bare ``sk-...`` straight through.
    * ``scrub`` on every string — catches embedded credentials in free text.
    """
    try:
        from atlas import secrets_store
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError):
        secrets_store = None  # type: ignore[assignment]

    safe: dict[str, Any] = {}
    for key, value in attributes.items():
        if value is None or isinstance(value, (bool, int, float)):
            safe[key] = value
            continue
        text = value if isinstance(value, str) else str(value)
        if secrets_store is not None:
            if secrets_store.is_secret_key(key):
                safe[key] = secrets_store.mask(text)
                continue
            text = secrets_store.scrub(text)
        safe[key] = text
    return safe


def _tracer_for(name: str) -> Any:
    """Route a span to its channel by name prefix.

    ``atlas.session.*`` spans go to the independent session-log channel; every
    other span goes to the ordinary-event channel.
    """
    if name.startswith(SESSION_LOG_SPAN_PREFIX):
        return _state["session_tracer"]
    return _state["tracer"]


@contextmanager
def span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
    """Start a span if telemetry is enabled, otherwise yield ``None``.

    Yields the span so callers can set attributes mid-flight; they must not
    assume it is non-``None``. ``atlas.session.*`` names are exported through
    the independent session-log channel.
    """
    tracer = _tracer_for(name)
    if tracer is None:
        yield None
        return
    try:
        span_context = tracer.start_as_current_span(name)
        current = span_context.__enter__()
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # a span must never abort the caller
        log.debug("telemetry.span_failed", span=name, error=str(exc))
        yield None
        return

    if attributes:
        try:
            for key, value in _scrub_attributes(attributes).items():
                current.set_attribute(key, value)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # telemetry cannot abort the caller
            log.debug("telemetry.span_attributes_failed", span=name, error=str(exc))

    try:
        yield current
    except BaseException as exc:
        # Preserve the caller's exception. The exporter should see it, but a
        # broken span processor must not replace it with its own failure.
        try:
            span_context.__exit__(type(exc), exc, exc.__traceback__)
        except (RuntimeError, ValueError, TypeError, AttributeError) as span_exc:
            log.debug("telemetry.span_failed", span=name, error=str(span_exc))
        raise
    else:
        try:
            span_context.__exit__(None, None, None)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:  # telemetry cannot abort the caller
            log.debug("telemetry.span_failed", span=name, error=str(exc))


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
            current.add_event(name, attributes=_scrub_attributes(attributes or {}))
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
        "env": {
            key: bool(os.environ.get(key))
            for key in (
                "OTEL_EXPORTER_OTLP_ENDPOINT",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                SESSION_LOG_ENDPOINT_ENV,
            )
        },
    }
