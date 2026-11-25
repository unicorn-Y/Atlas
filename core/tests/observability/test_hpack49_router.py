"""HPACK-49 observability/auth router: real TestClient, loopback and remote peers."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from atlas.api.dashboard_auth import (
    COOKIE_NAME,
    DashboardAuthMiddleware,
    create_auth_service,
)
from atlas.api.dashboard_auth.router import router as auth_router
from atlas.engine.state.atlas_state import SessionDB
from atlas.observability.router import router as observability_router

pytestmark = pytest.mark.unit

PASSWORD = "atlas-observability-49"
REMOTE_CLIENT = ("10.0.0.5", 50000)


def _seed_store(tmp_path: Path) -> Path:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.create_session("router-session", "cli", model="deepseek-chat")
        db.append_message("router-session", "user", "hi", timestamp=1_700_000_000.0)
        db.append_message("router-session", "assistant", "hello", timestamp=1_700_000_002.0)
        db.update_token_counts(
            "router-session", input_tokens=1_000, output_tokens=200,
            model="deepseek-chat", estimated_cost_usd=0.0003, api_call_count=1, source="cli",
        )
    return db_path


def _build_app(tmp_path: Path, db_path: Path) -> tuple[FastAPI, object]:
    service = create_auth_service(tmp_path / "auth-root", password_iterations=1_000)
    app = FastAPI()
    app.state.dashboard_auth = service
    app.state.observability_db_path = str(db_path)
    app.include_router(auth_router)
    app.include_router(observability_router)
    app.add_middleware(DashboardAuthMiddleware, service=service)
    return app, service


def test_loopback_reads_without_login_and_remote_does_not(tmp_path: Path) -> None:
    app, _ = _build_app(tmp_path, _seed_store(tmp_path))

    with TestClient(app) as local:
        summary = local.get("/api/observability/summary?days=0")
        assert summary.status_code == 200
        assert summary.json()["totals"]["sessions"] == 1
        health = local.get("/api/observability/health?days=0")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        insights = local.get("/api/observability/insights?days=0")
        assert insights.status_code == 200
        assert insights.json()["available"] is True

    with TestClient(app, client=REMOTE_CLIENT) as remote:
        blocked = remote.get("/api/observability/summary")
        assert blocked.status_code == 401
        body = blocked.json()
        assert body == {
            "error": "dashboard_auth_required",
            "detail": "非回环访问需要先登录 Atlas 控制台",
            "authenticated": False,
        }
        status = remote.get("/api/dashboard/auth/status")
        assert status.status_code == 200
        assert status.json()["loopback"] is False
        assert status.json()["authenticated"] is False
        assert status.json()["configured"] is False
        refused = remote.post("/api/dashboard/auth/setup", json={"password": PASSWORD})
        assert refused.status_code == 403


def test_setup_login_cookie_and_logout_flow(tmp_path: Path) -> None:
    app, service = _build_app(tmp_path, _seed_store(tmp_path))

    local = TestClient(app)
    setup = local.post("/api/dashboard/auth/setup", json={"password": PASSWORD})
    assert setup.status_code == 200
    assert setup.json() == {"configured": True}
    assert service.configured is True

    with TestClient(app, client=REMOTE_CLIENT) as remote:
        assert remote.get("/api/observability/summary").status_code == 401
        login = remote.post("/api/dashboard/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        payload = login.json()
        assert payload["authenticated"] is True
        assert payload["expires_in"] == service.ttl_seconds
        assert "token" not in payload
        cookie_header = login.headers["set-cookie"].lower()
        assert "httponly" in cookie_header
        assert "samesite=strict" in cookie_header
        assert "path=/" in cookie_header
        assert "secure" in cookie_header
        # Secure is correct for a non-loopback peer, so this plain-HTTP client
        # will keep the cookie in its jar but never send it back.
        assert remote.get("/api/observability/summary").status_code == 401

    # A loopback login over plain HTTP sets no Secure attribute and is usable.
    login_local = local.post("/api/dashboard/auth/login", json={"password": PASSWORD})
    assert login_local.status_code == 200
    local_cookie = login_local.headers["set-cookie"].lower()
    assert "httponly" in local_cookie and "samesite=strict" in local_cookie
    assert "secure" not in local_cookie
    assert local.get("/api/observability/insights").status_code == 200

    with TestClient(app, client=REMOTE_CLIENT, cookies=local.cookies) as remote:
        assert remote.get("/api/observability/summary").status_code == 200

    # Logout is public and clears the cookie; the same jar is blocked again.
    with TestClient(app, client=REMOTE_CLIENT, cookies=local.cookies) as remote:
        logout = remote.post("/api/dashboard/auth/logout")
        assert logout.status_code == 200
        assert logout.json() == {"authenticated": False}
        assert "max-age=0" in logout.headers["set-cookie"].lower()
        assert remote.get("/api/observability/summary").status_code == 401


def test_wrong_password_and_brute_force_limit(tmp_path: Path) -> None:
    app, service = _build_app(tmp_path, _seed_store(tmp_path))
    local = TestClient(app)
    assert local.post("/api/dashboard/auth/setup", json={"password": PASSWORD}).status_code == 200

    for _ in range(5):
        failed = local.post("/api/dashboard/auth/login", json={"password": "wrong-password"})
        assert failed.status_code == 401
        assert failed.json()["detail"] == "密码错误"
    blocked = local.post("/api/dashboard/auth/login", json={"password": PASSWORD})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.json()["error"] == "rate_limited"
    assert service.retry_after("testclient") > 0

    # A different client identity is unaffected by the first key's failures.
    with TestClient(app, client=REMOTE_CLIENT) as other:
        allowed = other.post("/api/dashboard/auth/login", json={"password": PASSWORD})
        assert allowed.status_code == 200


def test_successful_login_resets_the_failure_window(tmp_path: Path) -> None:
    app, _ = _build_app(tmp_path, _seed_store(tmp_path))
    local = TestClient(app)
    assert local.post("/api/dashboard/auth/setup", json={"password": PASSWORD}).status_code == 200

    for _ in range(4):
        assert local.post(
            "/api/dashboard/auth/login", json={"password": "wrong-password"},
        ).status_code == 401
    assert local.post("/api/dashboard/auth/login", json={"password": PASSWORD}).status_code == 200

    # If the success had not cleared the four failures, the fourth attempt here
    # would already be the eighth failure and answer 429.
    for _ in range(4):
        assert local.post(
            "/api/dashboard/auth/login", json={"password": "wrong-password"},
        ).status_code == 401
    assert local.post("/api/dashboard/auth/login", json={"password": PASSWORD}).status_code == 200


def test_malformed_cookies_are_rejected(tmp_path: Path) -> None:
    app, _ = _build_app(tmp_path, _seed_store(tmp_path))
    with TestClient(app) as local:
        assert local.post(
            "/api/dashboard/auth/setup", json={"password": PASSWORD},
        ).status_code == 200

    with TestClient(app, client=REMOTE_CLIENT) as remote:
        for value in ("garbage", "v1.bm90LWEtdG9rZW4.c2ln", "v1..", "x" * 4_000):
            response = remote.get(
                "/api/observability/summary",
                headers={"cookie": f"{COOKIE_NAME}={value}"},
            )
            assert response.status_code == 401, value
        status = remote.get(
            "/api/dashboard/auth/status",
            headers={"cookie": f'{COOKIE_NAME}="unterminated'},
        )
        assert status.status_code == 200
        assert status.json()["authenticated"] is False


def test_login_before_setup_is_conflict_and_setup_twice_is_conflict(tmp_path: Path) -> None:
    app, _ = _build_app(tmp_path, _seed_store(tmp_path))
    local = TestClient(app)
    early = local.post("/api/dashboard/auth/login", json={"password": PASSWORD})
    assert early.status_code == 409
    assert local.post("/api/dashboard/auth/setup", json={"password": PASSWORD}).status_code == 200
    again = local.post("/api/dashboard/auth/setup", json={"password": "another-password"})
    assert again.status_code == 409


class _DenyNonLoopbackGuard:
    """Stand-in for the origin guard chain: 403 for every non-loopback request."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        client = scope.get("client")
        if scope["type"] == "http" and client and client[0] == REMOTE_CLIENT[0]:
            response = JSONResponse({"detail": "guard rejected"}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def test_gate_installed_last_answers_before_the_guard_chain(tmp_path: Path) -> None:
    db_path = _seed_store(tmp_path)
    app, service = _build_app(tmp_path, db_path)
    # A second app that adds the stand-in guard first and the auth gate last, the
    # same relative order the application patch uses. Starlette treats the last
    # add_middleware call as the outermost wrapper.
    guarded = FastAPI()
    guarded.state.dashboard_auth = service
    guarded.state.observability_db_path = str(db_path)
    guarded.include_router(auth_router)
    guarded.include_router(observability_router)
    guarded.add_middleware(_DenyNonLoopbackGuard)
    guarded.add_middleware(DashboardAuthMiddleware, service=service)

    with TestClient(guarded, client=REMOTE_CLIENT) as remote:
        unauthenticated = remote.get("/api/observability/summary")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["error"] == "dashboard_auth_required"

    with TestClient(guarded) as local:
        assert local.post(
            "/api/dashboard/auth/setup", json={"password": PASSWORD},
        ).status_code == 200
        login = local.post("/api/dashboard/auth/login", json={"password": PASSWORD})
        assert login.status_code == 200
        assert local.get("/api/observability/summary").status_code == 200

    with TestClient(guarded, client=REMOTE_CLIENT, cookies=local.cookies) as remote:
        # A valid session clears this gate; the downstream origin guard still
        # owns its own policy (403 here), exactly as the report states.
        assert remote.get("/api/observability/summary").status_code == 403
