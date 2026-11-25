"""Unit tests for the auxiliary attempt executor (HPACK-51 workstation 1)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.models import aux_executor as aux

pytestmark = pytest.mark.unit


class _State:
    """Per-server counters/events shared with the handler class."""

    def __init__(self) -> None:
        self.requests = 0
        self.retry_after: str | None = None
        self.status = 429
        self.body = ""
        self.lock = threading.Lock()
        self.release = threading.Event()
        self.seen: list[dict] = []


def _handler_for(state: _State, mode: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802 - stdlib handler contract
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            with state.lock:
                state.requests += 1
                state.seen.append(json.loads(body or b"{}"))
                status = state.status
                self_body = state.body
                retry_after = state.retry_after
            payload = self_body.encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            if retry_after is not None and status == 429:
                self.send_header("retry-after", retry_after)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802 - stdlib handler contract
            if self.path == "/ok":
                self.send_response(200)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
                return
            if mode == "huge":
                self.send_response(500)
                self.send_header("content-type", "text/plain")
                self.send_header("content-length", str(512 * 1024))
                self.end_headers()
                chunk = b"x" * 8192
                for _ in range(64):
                    self.wfile.write(chunk)
                self.wfile.flush()
                return
            if mode == "stall":
                self.send_response(200)
                self.send_header("content-type", "text/plain")
                self.send_header("content-length", "1000")
                self.end_headers()
                self.wfile.write(b"partial")
                self.wfile.flush()
                state.release.wait(10.0)
                return
            self.send_response(200)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    return Handler


class _Server:
    def __init__(self, mode: str = "post") -> None:
        self.state = _State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self.state, mode))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _Server:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.state.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)
        return False

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def _client() -> httpx.Client:
    return httpx.Client(trust_env=False, timeout=httpx.Timeout(5.0, connect=2.0))


# ---------------------------------------------------------------------------
# 429 same-credential retry
# ---------------------------------------------------------------------------


def test_429_retry_after_zero_twice_then_success():
    with _Server() as server:
        server.state.body = '{"error":{"message":"rate limited"}}'
        server.state.retry_after = "0"
        original_send = _client()

        def send() -> httpx.Response:
            with server.state.lock:
                if server.state.requests >= 2:
                    server.state.status = 200
                    server.state.body = '{"ok":true}'
                    server.state.retry_after = None
            return original_send.post(f"{server.base}/v1/chat/completions", json={"model": "m"})

        sleeps: list[float] = []
        executor = aux.AuxAttemptExecutor(max_attempts=3, sleep=sleeps.append)
        try:
            response = executor.execute(send, model="m", route_key="route-one")
        finally:
            original_send.close()
        assert response.status_code == 200
        assert server.state.requests == 3
        assert sleeps == [0.0, 0.0]
        response.close()


def test_retry_after_beyond_cap_returns_without_waiting():
    with _Server() as server:
        server.state.body = "slow down"
        server.state.retry_after = "60"
        client = _client()
        sleeps: list[float] = []
        executor = aux.AuxAttemptExecutor(max_attempts=3, retry_after_cap=5.0, sleep=sleeps.append)
        try:
            response = executor.execute(
                lambda: client.post(f"{server.base}/v1/chat/completions", json={}),
                model="m",
                route_key="route-one",
            )
        finally:
            client.close()
        assert response.status_code == 429
        assert server.state.requests == 1
        assert sleeps == []


def test_backoff_without_header_still_retries():
    with _Server() as server:
        server.state.body = "rate limited"

        def send() -> httpx.Response:
            with server.state.lock:
                if server.state.requests >= 1:
                    server.state.status = 200
                    server.state.body = "{}"
            client = _client()
            try:
                return client.post(f"{server.base}/v1/chat/completions", json={})
            finally:
                client.close()

        sleeps: list[float] = []
        executor = aux.AuxAttemptExecutor(max_attempts=2, backoff_base=0.0, sleep=sleeps.append)
        response = executor.execute(send, model="m", route_key="r")
        assert response.status_code == 200
        assert sleeps == [0.0]


def test_retry_after_parsing_forms():
    assert aux.parse_retry_after("2") == 2.0
    assert aux.parse_retry_after("0") == 0.0
    assert aux.parse_retry_after(None) is None
    assert aux.retry_after_from_text("Please retry after 1.5s") == 1.5
    assert aux.retry_after_from_text("try again in 250 ms") == 0.25
    assert aux.retry_after_from_text("try again in 2 minutes") == 120.0
    assert aux.retry_after_from_text("no hint here") is None


# ---------------------------------------------------------------------------
# Bounded error body
# ---------------------------------------------------------------------------


def test_bounded_read_caps_huge_error_body():
    with _Server("huge") as server:
        client = _client()
        try:
            with client.stream("GET", f"{server.base}/huge") as response:
                assert response.status_code == 500
                text = aux.bounded_read(response, max_bytes=64 * 1024, deadline_s=10.0)
        finally:
            client.close()
        assert len(text.encode("utf-8")) == 64 * 1024
        assert set(text) == {"x"}


def test_bounded_read_returns_partial_on_deadline():
    with _Server("stall") as server:
        client = _client()
        try:
            with client.stream("GET", f"{server.base}/stall") as response:
                started = time.monotonic()
                text = aux.bounded_read(response, max_bytes=1024, deadline_s=0.3)
                elapsed = time.monotonic() - started
        finally:
            client.close()
        assert text == "partial"
        assert elapsed < 3.0


# ---------------------------------------------------------------------------
# Stream watchdog
# ---------------------------------------------------------------------------


def test_watchdog_wakes_blocked_stream_and_pool_stays_usable():
    with _Server("stall") as server:
        client = _client()
        try:
            request = client.build_request("GET", f"{server.base}/stall")
            response = client.send(request, stream=True)
            watchdog = aux.AuxAttemptExecutor().watch(response, window=0.2)
            assert watchdog.armed
            started = time.monotonic()
            try:
                for _chunk in response.iter_bytes():
                    pass
            except Exception:  # noqa: BLE001, S110 - a killed socket surfaces as a transport error
                pass
            elapsed = time.monotonic() - started
            response.close()
            assert watchdog.fired
            assert elapsed < 3.0
            # Only this attempt's socket was shut down; the pool still serves a new request.
            server.state.release.set()
            with client.stream("GET", f"{server.base}/ok") as fresh:
                assert fresh.status_code == 200
        finally:
            server.state.release.set()
            client.close()


# ---------------------------------------------------------------------------
# Reasoning floor and structured-output memory
# ---------------------------------------------------------------------------


def test_reasoning_floor_memory_lifts_disabled_reasoning():
    memory = aux.ReasoningFloorMemory()
    assert aux.apply_reasoning_floor(
        {"enabled": False, "effort": "none"}, "route-a", "m", memory
    ) == {
        "enabled": False,
        "effort": "none",
    }
    memory.remember("route-a", "m")
    lifted = aux.apply_reasoning_floor({"enabled": False, "effort": "none"}, "route-a", "m", memory)
    assert lifted == {"enabled": True, "effort": aux.reasoning_floor_effort()}
    assert aux.reasoning_floor_effort() == "low"
    # Other routes/models untouched.
    assert aux.apply_reasoning_floor({"enabled": False}, "route-b", "m", memory) == {
        "enabled": False
    }


def test_executor_learns_floor_from_400_and_resends():
    with _Server() as server:
        server.state.status = 400
        server.state.body = '{"error":{"message":"reasoning cannot be disabled"}}'
        client = _client()
        adjustments_seen: list[dict] = []

        def resend(adjustments: dict) -> httpx.Response:
            adjustments_seen.append(adjustments)
            with server.state.lock:
                server.state.status = 200
                server.state.body = "{}"
            return client.post(
                f"{server.base}/v1/chat/completions", json={"reasoning": adjustments}
            )

        executor = aux.AuxAttemptExecutor(sleep=lambda _s: None)
        try:
            response = executor.execute(
                lambda: client.post(
                    f"{server.base}/v1/chat/completions", json={"reasoning": {"enabled": False}}
                ),
                model="gpt-6-astra",
                route_key="https://portal.example.com",
                reasoning={"enabled": False, "effort": "none"},
                resend=resend,
            )
        finally:
            client.close()
        assert response.status_code == 200
        assert adjustments_seen == [{"reasoning": {"enabled": True, "effort": "low"}}]
        assert executor.reasoning_floors.known("https://portal.example.com", "gpt-6-astra")
        assert executor.apply_reasoning_floor(
            {"enabled": False},
            "https://portal.example.com",
            "gpt-6-astra",
        ) == {"enabled": True, "effort": "low"}


def test_structured_output_deepseek_default_and_learned_rejections():
    memory = aux.StructuredOutputMemory()
    schema = {"type": "json_schema", "json_schema": {"name": "x", "schema": {}}}
    json_object = {"type": "json_object"}
    assert (
        aux.prepare_response_format(
            schema,
            endpoint="https://api.deepseek.com/anthropic",
            model="deepseek-v4",
            memory=memory,
        )
        is None
    )
    assert (
        aux.prepare_response_format(
            json_object,
            endpoint="https://api.deepseek.com/anthropic",
            model="deepseek-v4",
            memory=memory,
        )
        == json_object
    )
    assert (
        aux.prepare_response_format(
            schema,
            endpoint="https://relay.example.com",
            model="m",
            memory=memory,
        )
        == schema
    )
    memory.remember("https://relay.example.com", "m", "json_schema")
    assert memory.rejects("https://relay.example.com", "m", "json_schema")
    assert not memory.rejects("https://relay.example.com", "other-model", "json_schema")
    assert memory.prepare("https://relay.example.com", "m", schema) is None


def test_executor_learns_structured_output_rejection():
    with _Server() as server:
        server.state.status = 400
        server.state.body = '{"error":{"message":"This response_format type is unavailable now"}}'
        client = _client()
        try:
            executor = aux.AuxAttemptExecutor(sleep=lambda _s: None)
            response = executor.execute(
                lambda: client.post(f"{server.base}/v1/chat/completions", json={}),
                model="deepseek-v4",
                route_key="https://relay.example.com",
                response_format={"type": "json_schema"},
            )
        finally:
            client.close()
        assert response.status_code == 400
        assert executor.structured_outputs.rejects(
            "https://relay.example.com",
            "deepseek-v4",
            "json_schema",
        )
        assert (
            executor.prepare_response_format(
                {"type": "json_schema"},
                endpoint="https://relay.example.com",
                model="deepseek-v4",
            )
            is None
        )


def test_rejection_marker_classifiers():
    assert aux.is_reasoning_floor_rejection("Thinking is required for this model")
    assert not aux.is_reasoning_floor_rejection("invalid temperature")
    assert aux.is_structured_output_rejection("unsupported parameter: response_format")
    assert not aux.is_structured_output_rejection(
        "Invalid schema for response_format 'json_schema': additionalProperties must be false",
    )
