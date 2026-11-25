"""HPACK-16/E-11 outbound lifecycle webhooks: notify-only bridge over real sockets."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atlas.webhooks.outbound_hooks import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    OutboundHookTarget,
    OutboundWebhookBridge,
    close_outbound_hooks,
    get_outbound_bridge,
    parse_outbound_targets,
    register_outbound_hooks,
    verify_signature,
)

pytestmark = pytest.mark.unit


def _wait_for(predicate, timeout: float = 3.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class _Receiver:
    """Real loopback HTTP server capturing raw POSTs."""

    def __init__(
        self,
        *,
        status: int = 200,
        gate: threading.Event | None = None,
        started: threading.Event | None = None,
    ) -> None:
        self.received: list[dict] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length)
                receiver.received.append(
                    {
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": body,
                    }
                )
                if receiver._started is not None:
                    receiver._started.set()
                if receiver._gate is not None:
                    receiver._gate.wait(10.0)
                self.send_response(receiver._status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # noqa: ANN002
                pass

        self._status = status
        self._gate = gate
        self._started = started
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/hook"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@contextlib.contextmanager
def receiver(**kwargs):
    server = _Receiver(**kwargs)
    try:
        yield server
    finally:
        server.close()


# -- config parsing -----------------------------------------------------------


def test_parse_events_globs_and_timeout_clamp():
    cfg = {
        "hooks": {
            "outbound": [
                {
                    "name": "audit",
                    "url": "http://127.0.0.1:1/hook",
                    "events": ["run.*", "pre_tool_call"],
                    "secret": "s3cret",
                    "matcher": "bash|edit",
                    "timeout": 0.1,
                },
                {
                    "url": "http://127.0.0.1:2/hook",
                    "events": ["run.completed"],
                    "secret": "s3cret",
                    "timeout": 999,
                },
                {
                    "url": "http://127.0.0.1:3/hook",
                    "events": ["*"],
                    "secret": "s3cret",
                },
            ]
        }
    }
    targets = parse_outbound_targets(cfg, env={})
    assert len(targets) == 3
    assert targets[0].timeout == MIN_TIMEOUT_SECONDS
    assert targets[1].timeout == MAX_TIMEOUT_SECONDS
    assert targets[2].timeout == DEFAULT_TIMEOUT_SECONDS
    assert targets[0].matches_event("run.completed") is True
    assert targets[0].matches_event("pre_tool_call") is True
    assert targets[1].matches_event("run.started") is False
    assert targets[2].matches_event("anything") is True
    assert "s3cret" not in repr(targets[0])  # secret never leaks through repr


def test_parse_skips_missing_url_secret_and_events_without_raising():
    cfg = {
        "hooks": {
            "outbound": [
                {"events": ["run.*"], "secret": "s"},
                {"url": "http://x", "events": ["run.*"]},
                {"url": "http://x", "events": ["run.*"], "secret_env": "MISSING_VAR"},
                {"url": "ftp://x", "events": ["run.*"], "secret": "s"},
                {"url": "http://x", "events": [], "secret": "s"},
                "not-a-mapping",
            ]
        }
    }
    assert parse_outbound_targets(cfg, env={}) == []
    assert parse_outbound_targets(None) == []
    assert parse_outbound_targets({"hooks": {"outbound": "nope"}}) == []


def test_parse_accepts_the_atlas_config_wrapper():
    class _Wrapper:
        def __init__(self, raw):
            self.raw = raw

    raw = {
        "hooks": {
            "outbound": [
                {"url": "http://x/hook", "events": ["run.*"], "secret": "s"}
            ]
        }
    }
    assert len(parse_outbound_targets(_Wrapper(raw), env={})) == 1
    assert parse_outbound_targets(_Wrapper(None), env={}) == []


def test_secret_env_is_preferred_and_resolved():
    cfg = {
        "hooks": {
            "outbound": [
                {
                    "url": "http://x/hook",
                    "events": ["run.*"],
                    "secret_env": "ATLAS_TEST_HOOK_SECRET",
                    "secret": "inline",
                }
            ]
        }
    }
    targets = parse_outbound_targets(cfg, env={"ATLAS_TEST_HOOK_SECRET": "from-env"})
    assert len(targets) == 1
    assert targets[0].secret == "from-env"


# -- real HTTP delivery -------------------------------------------------------


def test_real_post_carries_signed_body_event_and_timestamp():
    with receiver() as server:
        target = OutboundHookTarget(
            name="audit",
            url=server.url,
            events=("run.completed",),
            secret="top-secret",
            timeout=5.0,
        )
        bridge = OutboundWebhookBridge([target])
        try:
            assert bridge.emit("run.completed", {"status": "ok", "n": 1}) == 1
            assert _wait_for(lambda: len(server.received) == 1)
            item = server.received[0]
            headers = item["headers"]
            body = item["body"]
            payload = json.loads(body.decode("utf-8"))

            assert headers["x-atlas-event"] == "run.completed"
            assert headers["content-type"] == "application/json"
            timestamp = headers["x-atlas-timestamp"]
            assert timestamp == payload["timestamp"]
            assert payload["hook_event_name"] == "run.completed"
            assert payload["payload"] == {"status": "ok", "n": 1}

            signature = headers["x-atlas-signature-256"]
            expected = hmac.new(
                b"top-secret",
                timestamp.encode("utf-8") + b"." + body,
                hashlib.sha256,
            ).hexdigest()
            assert signature == f"sha256={expected}"
            assert verify_signature("top-secret", timestamp, body, signature) is True
            assert verify_signature("wrong", timestamp, body, signature) is False

            assert _wait_for(lambda: bridge.stats()["delivered"] == 1)
            stats = bridge.stats()
            assert stats["emitted"] == 1 and stats["failed"] == 0
        finally:
            assert bridge.close(timeout=3.0) is True


def test_matcher_filters_tool_scoped_events_only():
    with receiver() as server:
        target = OutboundHookTarget(
            name="tools",
            url=server.url,
            events=("pre_tool_call",),
            secret="s",
            timeout=5.0,
            matcher=re.compile("bash"),
        )
        bridge = OutboundWebhookBridge([target])
        try:
            assert bridge.emit("pre_tool_call", {"tool_name": "edit_file"}) == 0
            assert bridge.emit("pre_tool_call", {"tool_name": "bash -lc ls"}) == 1
            # Atlas' internal hook vocabulary is canonicalized to pre_tool_call.
            assert bridge.emit("tool.before", {"tool_name": "bash -lc pwd"}) == 1
            assert _wait_for(lambda: len(server.received) == 2)
            payloads = [
                json.loads(item["body"].decode("utf-8")) for item in server.received
            ]
            assert [item["hook_event_name"] for item in payloads] == [
                "pre_tool_call",
                "pre_tool_call",
            ]
            assert payloads[0]["payload"]["tool_name"] == "bash -lc ls"
        finally:
            assert bridge.close(timeout=3.0) is True


def test_emit_never_blocks_even_when_receiver_hangs():
    gate = threading.Event()
    started = threading.Event()
    with receiver(gate=gate, started=started) as server:
        target = OutboundHookTarget(
            url=server.url, events=("run.*",), secret="s", timeout=1.0
        )
        bridge = OutboundWebhookBridge([target])
        try:
            assert bridge.emit("run.started", {"seq": 1}) == 1
            assert _wait_for(started.is_set)
            began = time.monotonic()
            accepted = bridge.emit("run.started", {"seq": 2})
            elapsed = time.monotonic() - began
            assert accepted == 1
            assert elapsed < 0.05, f"emit blocked for {elapsed:.3f}s"
            assert bridge.stats()["dropped"] == 0
            assert bridge.close(timeout=0.2) is False  # receiver is still hanging
        finally:
            gate.set()
            bridge.close(timeout=3.0)


def test_full_queue_drops_the_oldest_delivery_and_counts_it():
    gate = threading.Event()
    started = threading.Event()
    with receiver(gate=gate, started=started) as server:
        target = OutboundHookTarget(
            url=server.url, events=("run.*",), secret="s", timeout=5.0
        )
        bridge = OutboundWebhookBridge([target], queue_size=1)
        try:
            assert bridge.emit("run.first", {"seq": 1}) == 1
            assert _wait_for(started.is_set)  # worker is busy with the first POST
            assert bridge.emit("run.second", {"seq": 2}) == 1  # queued
            assert bridge.emit("run.third", {"seq": 3}) == 1  # drops run.second
            gate.set()
            assert _wait_for(lambda: len(server.received) == 2)
            events = [
                json.loads(item["body"].decode("utf-8"))["hook_event_name"]
                for item in server.received
            ]
            assert events == ["run.first", "run.third"]
            stats = bridge.stats()
            assert stats["emitted"] == 3
            assert stats["dropped"] == 1
            assert stats["delivered"] == 2
        finally:
            gate.set()
            assert bridge.close(timeout=3.0) is True


def test_non_2xx_counts_as_failed_without_retry_storm():
    with receiver(status=500) as server:
        target = OutboundHookTarget(
            url=server.url, events=("run.*",), secret="s", timeout=5.0
        )
        bridge = OutboundWebhookBridge([target])
        try:
            assert bridge.emit("run.failed", {"x": 1}) == 1
            assert _wait_for(lambda: bridge.stats()["failed"] == 1)
            stats = bridge.stats()
            assert stats["failed"] == 1
            assert stats["delivered"] == 0
        finally:
            assert bridge.close(timeout=3.0) is True


def test_emit_swallows_unserializable_payload():
    target = OutboundHookTarget(
        url="http://127.0.0.1:1/hook", events=("run.*",), secret="s", timeout=1.0
    )
    bridge = OutboundWebhookBridge([target])
    circular: dict = {}
    circular["self"] = circular
    try:
        assert bridge.emit("run.broken", circular) == 0  # no exception, nothing queued
        assert bridge.stats()["emitted"] == 0
    finally:
        assert bridge.close(timeout=1.0) is True


# -- lifecycle / safe mode ----------------------------------------------------


def test_close_is_idempotent_and_emit_after_close_is_a_no_op():
    target = OutboundHookTarget(
        url="http://127.0.0.1:1/hook", events=("run.*",), secret="s", timeout=1.0
    )
    bridge = OutboundWebhookBridge([target])
    assert bridge.close(timeout=1.0) is True
    assert bridge.close(timeout=1.0) is True
    assert bridge.emit("run.after-close", {}) == 0


def test_safe_mode_skips_registration_and_registration_returns_a_bridge():
    with receiver() as server:
        cfg = {
            "hooks": {
                "outbound": [
                    {
                        "url": server.url,
                        "events": ["run.*"],
                        "secret": "s",
                        "timeout": 1,
                    }
                ]
            }
        }
        assert register_outbound_hooks(cfg, env={"ATLAS_SAFE_MODE": "1"}) is None
        assert get_outbound_bridge() is None
        try:
            bridge = register_outbound_hooks(cfg, env={})
            assert bridge is not None
            assert get_outbound_bridge() is bridge
            assert bridge.targets[0].timeout == 1.0
            assert bridge.emit("run.started", {"ok": True}) == 1
            assert bridge.emit("other.event", {}) == 0
        finally:
            assert close_outbound_hooks(timeout=3.0) is True
            assert get_outbound_bridge() is None
