"""Outbound lifecycle webhooks: ``hooks.outbound[]`` → notify-only POST bridge (E-11).

Atlas historically only had *inbound* webhook providers (GitHub). This module is
the outbound mirror: an operator declares

    [hooks]
    outbound = [
      { name = "audit", url = "https://example.test/atlas", events = ["run.*", "pre_tool_call"],
        secret_env = "ATLAS_AUDIT_WEBHOOK_SECRET", matcher = "bash|edit", timeout = 5 },
    ]

and every matching lifecycle event is POSTed as JSON. The bridge is strictly
**notify-only**:

* :meth:`OutboundWebhookBridge.emit` only serializes and enqueues — it never
  performs network I/O on the caller's thread, never blocks waiting for a
  receiver, and never raises into an agent/tool decision path.
* One bounded ``queue.Queue`` (default 256) feeds a single daemon worker thread.
  When the queue is full the **oldest** delivery is discarded (and counted)
  so a slow receiver cannot apply backpressure to the agent.
* Every POST is signed when a secret is configured:
  ``X-Atlas-Signature-256: sha256=<hex>`` over the UTF-8 bytes
  ``timestamp + "." + raw_body``, where ``Timestamp`` is exactly the
  ``X-Atlas-Timestamp`` header value (and is also inside the JSON body).
  Receivers should compare it with :func:`verify_signature`.

Config parsing is forgiving: entries missing ``url``, ``events`` or a resolvable
secret are skipped with a warning (never an exception), ``timeout`` is clamped
to **[1, 60] seconds**, and a bad matcher regex is ignored. ``events`` entries
are exact names or shell-style globs (``run.*``, ``*tool_call``); ``matcher``
is a regex over the tool name and only applies to ``pre_tool_call`` /
``post_tool_call``. ``ATLAS_SAFE_MODE=1`` disables registration entirely.

Nothing here imports agent code: callers pass the parsed config dict and drive
``emit`` from their own event sites (see the merge patch notes for the
``atlas.hooks``/lifespan wiring).
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 10.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_QUEUE_SIZE = 256
SAFE_MODE_ENV = "ATLAS_SAFE_MODE"
SIGNATURE_HEADER = "X-Atlas-Signature-256"
EVENT_HEADER = "X-Atlas-Event"
TIMESTAMP_HEADER = "X-Atlas-Timestamp"
DELIVERY_HEADER = "X-Atlas-Delivery"
USER_AGENT = "Atlas-Outbound-Webhook"

#: Events whose ``matcher`` field filters on ``tool_name``.
TOOL_SCOPED_EVENTS = frozenset({"pre_tool_call", "post_tool_call"})

#: Atlas/Claude hook vocabulary -> the canonical outbound event names the
#: ``hooks.outbound[].events`` filters and recipients are written against.
_EVENT_ALIASES = {
    "tool.before": "pre_tool_call",
    "tool.after": "post_tool_call",
    "PreToolUse": "pre_tool_call",
    "PostToolUse": "post_tool_call",
    "PostToolUseFailure": "post_tool_call",
    "PermissionRequest": "pre_tool_call",
}

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def canonical_event_name(event: str) -> str:
    """Map Atlas' internal hook names onto ``pre_tool_call`` / ``post_tool_call``."""
    text = str(event or "").strip()
    return _EVENT_ALIASES.get(text, text)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in _TRUTHY


def _header_safe(value: str) -> str:
    """Strip CR/LF so a config/payload value cannot inject an extra header."""
    return str(value).replace("\r", "").replace("\n", "")


@dataclass(frozen=True)
class OutboundHookTarget:
    """One validated ``hooks.outbound[]`` entry."""

    url: str
    events: tuple[str, ...]
    secret: str = field(repr=False)
    name: str = ""
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    matcher: re.Pattern[str] | None = field(default=None, repr=False)

    @property
    def label(self) -> str:
        return self.name or self.url

    def matches_event(self, event: str) -> bool:
        """Exact event name or shell-style glob (``run.*``)."""
        return any(
            pattern == event or fnmatch.fnmatchcase(event, pattern)
            for pattern in self.events
        )

    def matches_tool(self, event: str, tool_name: str) -> bool:
        """``matcher`` only narrows tool-scoped events; everything else passes."""
        if self.matcher is None or event not in TOOL_SCOPED_EVENTS:
            return True
        return bool(self.matcher.search(str(tool_name or "")))


def verify_signature(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    """Receiver helper: constant-time check of ``sha256=…`` for the signed body."""
    expected = hmac.new(
        str(secret).encode("utf-8"),
        f"{timestamp}.".encode() + bytes(body),
        hashlib.sha256,
    ).hexdigest()
    provided = str(signature or "").strip()
    if provided.startswith("sha256="):
        provided = provided[len("sha256="):]
    return hmac.compare_digest(expected, provided)


# -- config parsing -----------------------------------------------------------


def _clamp_timeout(raw: Any) -> float:
    """Parse and clamp ``timeout`` to [1, 60]; unusable values use the default."""
    if isinstance(raw, bool):
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    if value != value or value in (float("inf"), float("-inf")):  # NaN/inf
        return DEFAULT_TIMEOUT_SECONDS
    return max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, value))


def _config_mapping(cfg: Any) -> Mapping[str, Any] | None:
    """Accept a plain dict or Atlas' config wrapper (``AtlasConfig.raw``)."""
    if isinstance(cfg, Mapping):
        return cfg
    raw = getattr(cfg, "raw", None)
    return raw if isinstance(raw, Mapping) else None


def parse_outbound_targets(
    cfg: Any,
    *,
    env: Mapping[str, str] | None = None,
) -> list[OutboundHookTarget]:
    """Parse ``hooks.outbound[]`` without side effects; malformed input → ``[]``."""
    config = _config_mapping(cfg)
    if config is None:
        return []
    hooks_cfg = config.get("hooks")
    if not isinstance(hooks_cfg, Mapping):
        return []
    raw = hooks_cfg.get("outbound")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        logger.warning(
            "hooks.outbound must be a list of webhook targets; got %s",
            type(raw).__name__,
        )
        return []
    environ = os.environ if env is None else env
    targets: list[OutboundHookTarget] = []
    for index, entry in enumerate(raw):
        target = _parse_target(index, entry, environ)
        if target is not None:
            targets.append(target)
    return targets


def _parse_target(
    index: int, raw: Any, env: Mapping[str, str]
) -> OutboundHookTarget | None:
    def warn(message: str, *args: Any) -> None:
        logger.warning("hooks.outbound[%d]" + message, index, *args)

    if not isinstance(raw, Mapping):
        warn(" must be a mapping with 'url', 'events' and a secret; got %s",
             type(raw).__name__)
        return None

    url = raw.get("url")
    if not isinstance(url, str) or not url.strip():
        warn(" is missing a non-empty 'url' — skipped")
        return None
    url = url.strip()
    if not url.lower().startswith(("http://", "https://")):
        warn(" .url must be http(s); got %r — skipped", url)
        return None

    events_raw = raw.get("events")
    if isinstance(events_raw, str):
        events_raw = [events_raw]
    if not isinstance(events_raw, (list, tuple)) or not events_raw:
        warn(" needs a non-empty 'events' list (exact names or globs) — skipped")
        return None
    events: list[str] = []
    for event in events_raw:
        text = str(event or "").strip()
        if text and text not in events:
            events.append(text)
    if not events:
        warn(" has no usable event names — skipped")
        return None

    secret_value = ""
    secret_env = raw.get("secret_env")
    if isinstance(secret_env, str) and secret_env.strip():
        secret_value = str(env.get(secret_env.strip(), "") or "")
        if not secret_value:
            warn(" .secret_env=%r is not set — skipped (unsigned deliveries are not "
                 "accepted)", secret_env.strip())
            return None
    else:
        inline = raw.get("secret")
        secret_value = inline if isinstance(inline, str) and inline else ""
    if not secret_value:
        warn(" is missing a secret ('secret_env' preferred, or 'secret') — skipped")
        return None

    matcher_source = raw.get("matcher")
    matcher: re.Pattern[str] | None = None
    if matcher_source is not None:
        if not isinstance(matcher_source, str):
            warn(" .matcher must be a string regex; ignoring")
        elif not any(event in TOOL_SCOPED_EVENTS for event in events):
            warn(" .matcher will be ignored — matcher only applies to "
                 "pre_tool_call / post_tool_call")
        else:
            try:
                matcher = re.compile(matcher_source)
            except re.error as exc:
                warn(" .matcher=%r is not a valid regex (%s); ignoring",
                     matcher_source, exc)

    name = raw.get("name")
    timeout = _clamp_timeout(raw.get("timeout", DEFAULT_TIMEOUT_SECONDS))
    return OutboundHookTarget(
        name=name.strip() if isinstance(name, str) else "",
        url=url,
        events=tuple(events),
        secret=secret_value,
        timeout=timeout,
        matcher=matcher,
    )


# -- delivery -----------------------------------------------------------------


class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    """Refuse redirects: urllib would turn a redirected POST into a body-less GET."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER_DEFAULT = urlrequest.build_opener(_NoRedirectHandler)
#: Loopback targets bypass proxies: a local receiver must never be routed through
#: an HTTP proxy (and tests talk to a real local socket).
_OPENER_DIRECT = urlrequest.build_opener(urlrequest.ProxyHandler({}), _NoRedirectHandler)


def _opener_for(url: str):
    host = (urlparse.urlsplit(url).hostname or "").casefold()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return _OPENER_DIRECT
    return _OPENER_DEFAULT


class OutboundWebhookBridge:
    """Notify-only, bounded, single-worker webhook delivery bridge."""

    def __init__(
        self,
        targets: Sequence[OutboundHookTarget],
        *,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        clock: Any = time.time,
    ) -> None:
        self.targets: tuple[OutboundHookTarget, ...] = tuple(targets)
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=max(1, int(queue_size))
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._stats: dict[str, int] = {
            "emitted": 0,   # deliveries handed to the bridge
            "dropped": 0,   # deliveries discarded because the queue was full
            "failed": 0,    # POSTs that failed (transport error / non-2xx)
            "delivered": 0,  # POSTs acknowledged with 2xx
        }

    # -- statistics -----------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            snapshot = dict(self._stats)
        snapshot["pending"] = self._queue.qsize()
        return snapshot

    def _bump(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._stats[name] = self._stats.get(name, 0) + amount

    # -- emit (never blocks, never raises) ------------------------------------

    def emit(self, event: str, payload: Mapping[str, Any] | None = None) -> int:
        """Serialize + enqueue one event for every matching target.

        Returns the number of deliveries accepted. Not I/O, not blocking, and
        every exception is contained (notify-only contract).
        """
        event_name = canonical_event_name(event)
        if not event_name or self._closed:
            return 0
        try:
            data = dict(payload or {})
            # The notify-only contract still requires a serializable payload:
            # a circular/unencodable body queues nothing (and never raises).
            json.dumps(data, ensure_ascii=False, default=str)
            # HPACK-38: this body leaves the process for an operator endpoint;
            # scrub structure recursively before it is hashed or queued.
            from atlas.security.redaction import redact_structured

            data = redact_structured(data)
            # The notify-only contract still requires a serializable payload:
            # a circular/unencodable body queues nothing (and never raises).
            json.dumps(data, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001 - notify-only: a payload can never fail a caller
            logger.warning("outbound hook payload is not mapping-like for %r", event_name)
            return 0
        accepted = 0
        for target in self.targets:
            try:
                if not target.matches_event(event_name):
                    continue
                if not target.matches_tool(event_name, str(data.get("tool_name", "") or "")):
                    continue
                delivery = self._build_delivery(target, event_name, data)
                if delivery is not None and self._enqueue(delivery):
                    accepted += 1
            except Exception:  # a bad target/payload must never reach the agent
                logger.warning(
                    "outbound hook delivery skipped (event=%s target=%s)",
                    event_name,
                    getattr(target, "label", "?"),
                    exc_info=True,
                )
        return accepted

    def _build_delivery(
        self,
        target: OutboundHookTarget,
        event: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        delivery_id = uuid.uuid4().hex
        body = json.dumps(
            {
                "hook_event_name": event,
                "event": event,
                "timestamp": timestamp,
                "delivery_id": delivery_id,
                "payload": payload,
            },
            ensure_ascii=False,
            default=str,
            sort_keys=True,
        ).encode("utf-8")
        digest = hmac.new(
            target.secret.encode("utf-8"),
            f"{timestamp}.".encode() + body,
            hashlib.sha256,
        ).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            EVENT_HEADER: _header_safe(event),
            TIMESTAMP_HEADER: _header_safe(timestamp),
            DELIVERY_HEADER: delivery_id,
            SIGNATURE_HEADER: f"sha256={digest}",
        }
        return {
            "target": target,
            "url": target.url,
            "label": target.label,
            "event": event,
            "body": body,
            "headers": headers,
            "timeout": target.timeout,
        }

    def _enqueue(self, delivery: dict[str, Any]) -> bool:
        self._ensure_worker()
        self._bump("emitted")
        try:
            self._queue.put_nowait(delivery)
            return True
        except queue.Full:
            pass
        # Bounded queue: drop the OLDEST pending delivery, keep the newest event.
        try:
            self._queue.get_nowait()
            self._queue.task_done()
            self._bump("dropped")
        except queue.Empty:
            pass
        try:
            self._queue.put_nowait(delivery)
            return True
        except queue.Full:
            self._bump("dropped")
            return False

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            thread = threading.Thread(
                target=self._worker_loop, name="atlas-outbound-hooks", daemon=True
            )
            self._thread = thread
            thread.start()

    def _worker_loop(self) -> None:
        while True:
            delivery = self._queue.get()
            try:
                if delivery is None:
                    return
                self._deliver(delivery)
            except Exception:  # pragma: no cover - defensive
                label = delivery.get("label") if isinstance(delivery, dict) else "?"
                logger.warning("outbound hook delivery crashed (target=%s)", label,
                               exc_info=True)
            finally:
                self._queue.task_done()

    def _deliver(self, delivery: dict[str, Any]) -> None:
        request = urlrequest.Request(
            delivery["url"],
            data=delivery["body"],
            headers=delivery["headers"],
            method="POST",
        )
        label, event = delivery["label"], delivery["event"]
        try:
            with _opener_for(delivery["url"]).open(
                request, timeout=delivery["timeout"]
            ) as response:
                status = int(getattr(response, "status", 200) or 200)
            if 200 <= status < 300:
                self._bump("delivered")
                logger.debug("outbound hook delivered: %s -> %s (HTTP %d)",
                             event, label, status)
                return
            self._bump("failed")
            logger.warning("outbound hook rejected: %s -> %s (HTTP %d)",
                           event, label, status)
        except urlerror.HTTPError as exc:
            self._bump("failed")
            logger.warning("outbound hook rejected: %s -> %s (HTTP %d)",
                           event, label, exc.code)
        except Exception as exc:  # noqa: BLE001 - a delivery failure is counted, never raised
            self._bump("failed")
            logger.warning("outbound hook delivery failed: %s -> %s (%s)",
                           event, label, type(exc).__name__)

    # -- shutdown -------------------------------------------------------------

    def close(self, timeout: float = 5.0) -> bool:
        """Bounded drain: stop the worker after queued deliveries or *timeout*.

        Returns ``True`` when the worker exited within the budget. Never raises
        and never waits on the network longer than *timeout*.
        """
        with self._lock:
            if self._closed:
                thread = self._thread
            else:
                self._closed = True
                thread = self._thread
        if thread is None:
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while thread.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                self._queue.put(None, timeout=min(0.1, remaining))
            except queue.Full:
                continue
            break
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return not thread.is_alive()


# -- module-level registration ------------------------------------------------


_BRIDGE: OutboundWebhookBridge | None = None
_BRIDGE_LOCK = threading.Lock()


def register_outbound_hooks(
    cfg: Any,
    *,
    env: Mapping[str, str] | None = None,
    queue_size: int = DEFAULT_QUEUE_SIZE,
) -> OutboundWebhookBridge | None:
    """Parse + register ``hooks.outbound[]``; ``None`` when disabled/empty.

    ``ATLAS_SAFE_MODE=1`` returns ``None`` without touching the network or the
    global bridge. Registration replaces any previous process-wide bridge.
    """
    environ = os.environ if env is None else env
    if _truthy(environ.get(SAFE_MODE_ENV)):
        logger.info("ATLAS_SAFE_MODE=1 — outbound hook registration skipped")
        return None
    targets = parse_outbound_targets(cfg, env=environ)
    if not targets:
        return None
    bridge = OutboundWebhookBridge(targets, queue_size=queue_size)
    global _BRIDGE
    with _BRIDGE_LOCK:
        previous, _BRIDGE = _BRIDGE, bridge
    if previous is not None:
        previous.close(timeout=0.5)
    logger.info(
        "outbound hooks registered: %d target(s) (%s)",
        len(targets),
        ", ".join(target.label for target in targets),
    )
    return bridge


def get_outbound_bridge() -> OutboundWebhookBridge | None:
    """The process-wide bridge installed by :func:`register_outbound_hooks`."""
    return _BRIDGE


def close_outbound_hooks(timeout: float = 5.0) -> bool:
    """Close and forget the process-wide bridge (bounded); safe to call twice."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        bridge, _BRIDGE = _BRIDGE, None
    if bridge is None:
        return True
    return bridge.close(timeout=timeout)


def emit_event(event: str, payload: Mapping[str, Any] | None = None) -> int:
    """Convenience: emit on the process-wide bridge, silently no-op when absent."""
    bridge = _BRIDGE
    if bridge is None:
        return 0
    return bridge.emit(event, payload)


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MIN_TIMEOUT_SECONDS",
    "MAX_TIMEOUT_SECONDS",
    "DEFAULT_QUEUE_SIZE",
    "SAFE_MODE_ENV",
    "SIGNATURE_HEADER",
    "EVENT_HEADER",
    "TIMESTAMP_HEADER",
    "DELIVERY_HEADER",
    "TOOL_SCOPED_EVENTS",
    "canonical_event_name",
    "OutboundHookTarget",
    "OutboundWebhookBridge",
    "parse_outbound_targets",
    "register_outbound_hooks",
    "get_outbound_bridge",
    "close_outbound_hooks",
    "emit_event",
    "verify_signature",
]
