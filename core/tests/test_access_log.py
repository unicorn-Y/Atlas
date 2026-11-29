"""Access middleware contract: bounded request registry, redaction, WS records."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient

from atlas.api.access_log import (
    MAX_RECENT_REQUESTS,
    AccessLogMiddleware,
    clear_requests,
    redact_query,
    snapshot_requests,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated_registry():
    clear_requests()
    yield
    clear_requests()


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AccessLogMiddleware)

    @app.get("/api/demo")
    def demo(q: str = "") -> dict[str, str]:
        return {"q": q}

    @app.get("/api/boom")
    def boom() -> dict[str, str]:
        raise RuntimeError("boom")

    @app.websocket("/ws/demo")
    async def socket(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close(code=1000)

    return app


def test_redact_query_removes_credentials_and_bounds_values() -> None:
    query = "q=hello&token=abc123&api_key=sk-live&page=2&code=123456"
    redacted = redact_query(query)
    assert "abc123" not in redacted
    assert "sk-live" not in redacted
    assert "123456" not in redacted
    assert "q=hello" in redacted
    assert "page=2" in redacted
    assert redacted.count("[redacted]") == 3
    assert len(redact_query("x=" + "a" * 5000)) < 1100


def test_http_request_is_recorded_with_id_header_and_no_credentials() -> None:
    with TestClient(_app()) as client:
        response = client.get(
            "/api/demo",
            params={"q": "visible", "token": "super-secret"},
            headers={
                "Cookie": "session=cookie-secret",
                "Authorization": "Bearer header-secret",
                "Origin": "http://127.0.0.1:5173",
                "User-Agent": "atlas-test/1.0",
            },
        )
    assert response.status_code == 200
    request_id = response.headers.get("x-atlas-request-id")
    assert request_id

    snapshot = snapshot_requests()
    assert snapshot["in_flight"] == []
    assert snapshot["counts"]["total_seen"] >= 1
    row = next(item for item in snapshot["recent"] if item["id"] == request_id)
    assert row["method"] == "GET"
    assert row["path"] == "/api/demo"
    assert row["status"] == 200
    assert row["duration_ms"] >= 0
    assert row["query"] == "q=visible&token=[redacted]"
    assert row["headers"]["origin"] == "http://127.0.0.1:5173"
    assert row["headers"]["user_agent"] == "atlas-test/1.0"
    assert "cookie" not in row["headers"]
    assert "authorization" not in row["headers"]
    rendered = str(row)
    assert "super-secret" not in rendered
    assert "cookie-secret" not in rendered
    assert "header-secret" not in rendered


def test_caller_correlation_id_is_honoured_only_when_safe() -> None:
    with TestClient(_app()) as client:
        trusted = client.get("/api/demo", headers={"X-Atlas-Correlation-Id": "renderer-abc_1"})
        unsafe = client.get("/api/demo", headers={"X-Atlas-Correlation-Id": "bad id with spaces!"})
    assert trusted.headers["x-atlas-request-id"] == "renderer-abc_1"
    assert unsafe.headers["x-atlas-request-id"].startswith("req-")
    ids = {row["id"] for row in snapshot_requests()["recent"]}
    assert "renderer-abc_1" in ids


def test_websocket_session_is_recorded_with_duration() -> None:
    with TestClient(_app()) as client:
        with client.websocket_connect("/ws/demo?token=ws-secret") as socket:
            assert socket.receive_json() == {"ok": True}
    snapshot = snapshot_requests()
    entry = next(row for row in snapshot["recent"] if row["ws"])
    assert entry["method"] == "WS"
    assert entry["path"] == "/ws/demo"
    assert entry["status"] == 1000
    assert entry["query"] == "token=[redacted]"
    assert entry["duration_ms"] >= 0


def test_exceptions_are_recorded_and_re_raised() -> None:
    with TestClient(_app(), raise_server_exceptions=False) as client:
        response = client.get("/api/boom")
    assert response.status_code == 500
    row = next(item for item in snapshot_requests()["recent"] if item["path"] == "/api/boom")
    assert row["status"] == 500
    assert row["outcome"] == "exception"


def test_recent_ring_is_bounded() -> None:
    with TestClient(_app()) as client:
        for _ in range(MAX_RECENT_REQUESTS + 25):
            assert client.get("/api/demo").status_code == 200
    snapshot = snapshot_requests(limit=500)
    assert len(snapshot["recent"]) == MAX_RECENT_REQUESTS
    assert snapshot["counts"]["total_seen"] >= MAX_RECENT_REQUESTS + 25
    assert snapshot["limits"]["max_recent"] == MAX_RECENT_REQUESTS