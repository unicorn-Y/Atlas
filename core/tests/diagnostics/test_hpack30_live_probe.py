"""Acceptance tests for HPACK-30 opt-in provider probes — real loopback HTTP only.

No ``unittest.mock``: every request assertion below is backed by a real
``ThreadingHTTPServer`` on ``127.0.0.1:0`` counting the requests it actually
received, so "zero network" and "classification" are observed, not simulated.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from atlas.config import AtlasConfig
from atlas.diagnostics.live_probe import (
    ProbeResult,
    classify_status_code,
    probe_endpoint,
    probe_specs_from_config,
    run_provider_probes,
)

pytestmark = pytest.mark.unit

PROBE_KEY_ENV = "ATLAS_TEST_LIVE_PROBE_KEY"
PROBE_TOKEN = "sk-live-probe-TOKEN-7d2f91"  # must never appear in any detail


class _Recorder:
    """Thread-safe request log shared by the handler and the test assertions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: list[str] = []
        self._headers: list[dict[str, str]] = []

    def record(self, path: str, headers: Any) -> None:
        with self._lock:
            self._paths.append(path)
            self._headers.append({str(key): str(value) for key, value in headers.items()})

    def snapshot(self) -> tuple[list[str], list[dict[str, str]]]:
        with self._lock:
            return list(self._paths), list(self._headers)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.server.recorder.record(self.path, self.headers)  # type: ignore[attr-defined]
        if self.path == "/ok":
            self._send(200, b'{"ok":true}')
        elif self.path == "/v1/models":
            self._send(200, b'{"data":[]}')
        elif self.path == "/auth":
            self._send(401, b'{"error":"unauthorized"}')
        elif self.path == "/slow":
            time.sleep(0.5)
            self._send(200, b'{"slow":true}')
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, b'{"error":"not found"}')

    def _send(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # silence the test output
        pass


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A timed-out probe closes its socket while /slow is still sleeping.
        pass


@contextmanager
def _live_server() -> Iterator[tuple[str, _Recorder]]:
    recorder = _Recorder()
    server = _QuietServer(("127.0.0.1", 0), _Handler)
    server.recorder = recorder  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01},
        name="hpack30-live-probe", daemon=True,
    )
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://127.0.0.1:{port}", recorder
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _config(*probes: dict[str, Any], gateway: str = "") -> AtlasConfig:
    data: dict[str, Any] = {"diagnostics": {"live_probes": list(probes)}}
    if gateway:
        data["models"] = {"gateway": {"base_url": gateway}}
    return AtlasConfig(data)


def _spec(base: str, name: str, path: str, **extra: Any) -> dict[str, Any]:
    entry = {"name": name, "url": base + path, "api_key_env": PROBE_KEY_ENV}
    entry.update(extra)
    return entry


def _closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_classify_status_code_maps_every_class() -> None:
    assert classify_status_code(200) == ("pass", "reachable")
    assert classify_status_code(204) == ("pass", "reachable")
    assert classify_status_code(301) == ("warn", "reachable")
    assert classify_status_code(401) == ("fail", "auth")
    assert classify_status_code(403) == ("fail", "auth")
    assert classify_status_code(404) == ("warn", "reachable")
    assert classify_status_code(408) == ("fail", "timeout")
    assert classify_status_code(500) == ("warn", "reachable")
    assert classify_status_code(504) == ("fail", "timeout")
    assert classify_status_code(101) == ("fail", "invalid")
    assert classify_status_code(99) == ("fail", "invalid")
    assert classify_status_code(None) == ("fail", "invalid")


def test_live_false_makes_zero_requests_even_with_a_config() -> None:
    class _ExplodingConfig:
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("config must not be read when live=False")

    with _live_server() as (base, recorder):
        assert run_provider_probes(_config(_spec(base, "ok", "/ok")), live=False) == []
        assert run_provider_probes(_ExplodingConfig(), live=False) == []
        assert run_provider_probes(live=False) == []
        paths, _ = recorder.snapshot()
        assert paths == []


def test_live_batch_classifies_pass_auth_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROBE_KEY_ENV, PROBE_TOKEN)
    with _live_server() as (base, recorder):
        config = _config(
            _spec(base, "ok", "/ok"),
            _spec(base, "auth", "/auth"),
            _spec(base, "slow", "/slow"),
        )
        started = time.monotonic()
        results = run_provider_probes(config, live=True, timeout_s=0.3, deadline_s=4.0)
        elapsed = time.monotonic() - started
        paths, headers = recorder.snapshot()

    assert [result.name for result in results] == ["ok", "auth", "slow"]
    by_name = {result.name: result for result in results}
    assert (by_name["ok"].status, by_name["ok"].category) == ("pass", "reachable")
    assert by_name["ok"].http_status == 200
    assert (by_name["auth"].status, by_name["auth"].category) == ("fail", "auth")
    assert by_name["auth"].http_status == 401
    assert (by_name["slow"].status, by_name["slow"].category) == ("fail", "timeout")
    assert by_name["slow"].http_status is None
    assert paths == ["/ok", "/auth", "/slow"]
    assert headers[0]["Authorization"] == f"Bearer {PROBE_TOKEN}"
    for result in results:
        assert PROBE_TOKEN not in result.detail
        assert PROBE_TOKEN not in str(result.as_dict())
    assert PROBE_KEY_ENV in by_name["auth"].detail
    assert elapsed < 2.0


def test_total_deadline_truncates_remaining_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROBE_KEY_ENV, PROBE_TOKEN)
    with _live_server() as (base, recorder):
        config = _config(
            _spec(base, "slow", "/slow"),
            _spec(base, "ok", "/ok"),
            _spec(base, "auth", "/auth"),
        )
        started = time.monotonic()
        results = run_provider_probes(config, live=True, timeout_s=5.0, deadline_s=0.2)
        elapsed = time.monotonic() - started
        paths, _ = recorder.snapshot()

    assert (results[0].status, results[0].category) == ("fail", "timeout")
    assert (results[1].status, results[1].category) == ("skip", "skipped")
    assert (results[2].status, results[2].category) == ("skip", "skipped")
    assert "deadline" in results[1].detail
    assert elapsed < 1.0  # the batch converges on the deadline, not on the slow handler
    assert paths == ["/slow"]  # truncated probes never reached the server


def test_redirect_is_reported_and_never_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROBE_KEY_ENV, PROBE_TOKEN)
    with _live_server() as (base, recorder):
        results = run_provider_probes(
            _config(_spec(base, "redirect", "/redirect")),
            live=True, timeout_s=2.0, deadline_s=3.0,
        )
        paths, _ = recorder.snapshot()

    assert len(results) == 1
    assert (results[0].status, results[0].category) == ("warn", "reachable")
    assert results[0].http_status == 302
    assert "重定向" in results[0].detail
    assert paths == ["/redirect"]  # /ok was never fetched


def test_missing_key_skips_without_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PROBE_KEY_ENV, raising=False)
    with _live_server() as (base, recorder):
        results = run_provider_probes(
            _config(_spec(base, "ok", "/ok")),
            live=True, timeout_s=2.0, deadline_s=3.0,
        )
        paths, _ = recorder.snapshot()

    assert len(results) == 1
    assert (results[0].status, results[0].category) == ("skip", "skipped")
    assert PROBE_KEY_ENV in results[0].detail
    assert paths == []


def test_illegal_scheme_and_url_are_invalid_without_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PROBE_KEY_ENV, PROBE_TOKEN)
    with _live_server() as (base, recorder):
        results = run_provider_probes(
            _config(
                {"name": "ftp", "url": "ftp://example.test/x", "api_key_env": PROBE_KEY_ENV},
                {"name": "nonsense", "url": "not a url", "api_key_env": PROBE_KEY_ENV},
            ),
            live=True, timeout_s=1.0, deadline_s=2.0,
        )
        paths, _ = recorder.snapshot()

    assert [(item.status, item.category) for item in results] == [
        ("fail", "invalid"), ("fail", "invalid"),
    ]
    assert paths == []
    assert base  # the loopback server stayed untouched, not merely unused


def test_connection_refused_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROBE_KEY_ENV, PROBE_TOKEN)
    port = _closed_loopback_port()
    started = time.monotonic()
    results = run_provider_probes(
        _config({"name": "dead", "url": f"http://127.0.0.1:{port}/x",
                 "api_key_env": PROBE_KEY_ENV}),
        # Windows reports ECONNREFUSED on loopback only after ~2s of retries,
        # so the per-probe timeout must sit above that to see the real refusal.
        live=True, timeout_s=3.0, deadline_s=5.0,
    )
    elapsed = time.monotonic() - started

    assert len(results) == 1
    assert (results[0].status, results[0].category) == ("fail", "unreachable")
    assert elapsed < 4.0


def test_gateway_base_url_derives_metadata_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_API_KEY", PROBE_TOKEN)
    with _live_server() as (base, recorder):
        results = run_provider_probes(
            _config(gateway=base), live=True, timeout_s=2.0, deadline_s=3.0,
        )
        paths, headers = recorder.snapshot()

    assert len(results) == 1
    assert results[0].name == "gateway"
    assert (results[0].status, results[0].category) == ("pass", "reachable")
    assert paths == ["/v1/models"]
    assert headers[0]["Authorization"] == f"Bearer {PROBE_TOKEN}"
    assert PROBE_TOKEN not in results[0].detail


def test_injected_secret_authenticates_without_leaking() -> None:
    with _live_server() as (base, recorder):
        result = probe_endpoint("ok", base + "/ok", secret=PROBE_TOKEN, timeout_s=2.0)
        paths, headers = recorder.snapshot()

    assert isinstance(result, ProbeResult)
    assert (result.status, result.category) == ("pass", "reachable")
    assert paths == ["/ok"]
    assert headers[0]["Authorization"] == f"Bearer {PROBE_TOKEN}"
    assert PROBE_TOKEN not in result.detail


def test_probe_specs_resolve_from_config_and_dedupe() -> None:
    config = AtlasConfig({
        "diagnostics": {"live_probes": [
            {"name": "gateway", "url": "https://api.example.test/v1/models",
             "api_key_env": "EXPLICIT_KEY"},
        ]},
        "models": {
            "gateway": {"base_url": "https://api.example.test"},
            "custom": [
                {"id": "local", "base_url": "http://127.0.0.1:11434/v1"},
                {"id": "no-base", "name": "skip me"},
            ],
        },
    })
    specs = probe_specs_from_config(config)

    assert [(spec.name, spec.url) for spec in specs] == [
        ("gateway", "https://api.example.test/v1/models"),
        ("model:local", "http://127.0.0.1:11434/v1/models"),
    ]
    assert specs[0].api_key_env == "EXPLICIT_KEY"
    assert specs[1].api_key_env == "ATLAS_API_KEY"
    assert all("sk-" not in spec.url for spec in specs)
