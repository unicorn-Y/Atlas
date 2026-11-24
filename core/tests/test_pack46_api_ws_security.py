"""PACK-46 acceptance: dashboard token issuance, remote-access boundary, WS protocol.

The R1 remediation already closed the browser cross-site vector in
``origin_guard``/``dashboard_router``; this module proves the closure is
complete, not just the registered case:

* issuance refuses ``Origin: null``, foreign origins and browser fetch metadata,
  and an explicitly wrong ``X-Atlas-Api-Token`` (which the guard used to ignore,
  minting a live token for a typo);
* the WebSocket router answers every frame it cannot apply on the protocol
  channel instead of dropping it, keeps the socket open across approvals, and
  releases its connection in ``finally`` on an abrupt close;
* remote sessions are bounded by TTL, owner-only issuance, revocation and the
  limited-token surface guard;
* the live FastAPI route table has no duplicate method+path shadowing, and no
  ``on_event`` handler is silently dropped by the app lifespan.

pytestmark is unit: every seam is in-process (TestClient/ASGI), no real network,
no model calls.
"""

from __future__ import annotations

import ast
import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from atlas import remote_access
from atlas.api import gateway_run_controller, runtime_ws_router
from atlas.api.app_services import AppServices
from atlas.api.dashboard_router import router as dashboard_router
from atlas.api.runtime import RunState, RuntimeManager
from atlas.api.ws_protocol import INBOUND, describe, validate
from atlas.origin_guard import DEV_ORIGINS, NullOriginTokenCors, OriginGuard
from tests.conftest import API_TOKEN

pytestmark = pytest.mark.unit

BASE_URL = "http://127.0.0.1:8765"
EVIL = "https://evil.example"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def dashboard_client(monkeypatch, tmp_path):
    """A dashboard app with the same middleware pair ``create_app`` mounts."""
    from atlas import dashboard_access

    monkeypatch.setattr(dashboard_access, "control_path", lambda: tmp_path / "dashboard.json")
    app = FastAPI()
    app.add_middleware(OriginGuard)
    app.include_router(dashboard_router)
    app.add_middleware(NullOriginTokenCors)
    app.state.services = AppServices(
        runtime_mgr=SimpleNamespace(runs={}),
        startup=SimpleNamespace(snapshot=lambda: {"api": "ready"}),
    )
    return TestClient(app, client=("127.0.0.1", 50000), base_url=BASE_URL)


@pytest.fixture(scope="module")
def production_app() -> FastAPI:
    """The real composed app (all routers + production middleware stack)."""
    from atlas.api.application import create_app

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield

    return create_app(lifespan=lifespan, services=AppServices(runtime_mgr=RuntimeManager()))


@pytest.fixture
def production_client(production_app):
    # No ``with``: the tests exercise routing/middleware, not startup side effects.
    return TestClient(production_app, client=("testclient", 50000), base_url="http://test")


@pytest.fixture
def owner_token() -> str:
    return API_TOKEN


@pytest.fixture
def remote_store(monkeypatch, tmp_path):
    """Isolate the remote-session store from the shared test data root."""
    monkeypatch.setattr(remote_access, "_PATH", tmp_path / "remote-access.json")
    yield
    remote_access.revoke_remote_session()


@pytest.fixture
def ws_app():
    services = AppServices(runtime_mgr=RuntimeManager())
    from atlas.api.run_drive import _handle_resume, _handle_rules_trust

    services.runtime_resume_handler = _handle_resume
    services.rules_trust_handler = _handle_rules_trust
    app = FastAPI()
    app.add_middleware(OriginGuard)
    app.include_router(runtime_ws_router.router)
    app.state.services = services
    services.runtime_mgr.services = services
    return app, services


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _issued_token(response) -> str:
    assert response.status_code == 200, response.text
    url = response.json()["url"]
    assert url.startswith(f"{BASE_URL}/dashboard#"), url
    return url.rsplit("#", 1)[1]


def _frame(ws, message: dict) -> dict:
    ws.send_text(json.dumps(message))
    return ws.receive_json()


# ---------------------------------------------------------------------------
# 1. Dashboard token issuance
# ---------------------------------------------------------------------------


def test_plain_local_process_still_gets_a_token(dashboard_client):
    """The CLI (no Origin, no Sec-Fetch-Site) is the explicit local channel."""
    from atlas import dashboard_access

    token = _issued_token(dashboard_client.post("/api/dashboard/access"))
    assert dashboard_access.token_valid(token)
    # The response never echoes the stored hash, only the live bearer URL.
    stored = dashboard_access.read_control()
    assert stored["token_hash"] and stored["token_hash"] != token


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "null"},
        {"Origin": EVIL},
        {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-origin"},
        {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
    ],
)
def test_browser_channels_cannot_mint_a_dashboard_token(dashboard_client, headers):
    response = dashboard_client.post("/api/dashboard/access", headers=headers)
    assert response.status_code == 403, (headers, response.status_code, response.text)


def test_non_loopback_peer_cannot_mint_a_dashboard_token(dashboard_client):
    remote = TestClient(dashboard_client.app, client=("192.0.2.5", 50000), base_url=BASE_URL)
    assert remote.post("/api/dashboard/access").status_code == 403


def test_an_explicitly_wrong_api_token_is_refused(dashboard_client):
    wrong = dashboard_client.post(
        "/api/dashboard/access", headers={"X-Atlas-Api-Token": "not-the-launch-token"},
    )
    assert wrong.status_code == 401, wrong.text
    # With a browser origin the guard refuses first; either refusal is a denial.
    null_wrong = dashboard_client.post(
        "/api/dashboard/access",
        headers={"Origin": "null", "X-Atlas-Api-Token": "not-the-launch-token"},
    )
    assert null_wrong.status_code in {401, 403}


def test_owner_token_mints_and_null_origin_response_is_not_credentialed(
    dashboard_client, owner_token,
):
    from atlas import dashboard_access

    plain = dashboard_client.post(
        "/api/dashboard/access", headers={"X-Atlas-Api-Token": owner_token},
    )
    assert dashboard_access.token_valid(_issued_token(plain))

    # Packaged Electron renderer: file:// sends Origin: null plus the launch
    # token. NullOriginTokenCors gives that pair a readable, credential-less
    # response; a tokenless null origin never reaches here (above case).
    null_origin = dashboard_client.post(
        "/api/dashboard/access",
        headers={"Origin": "null", "X-Atlas-Api-Token": owner_token},
    )
    assert dashboard_access.token_valid(_issued_token(null_origin))
    assert null_origin.headers.get("access-control-allow-origin") == "null"
    assert "access-control-allow-credentials" not in null_origin.headers


def test_limited_remote_token_cannot_mint_an_owner_dashboard_token(dashboard_client, remote_store):
    session = remote_access.create_remote_session(
        600, grants=[{"resource": {"kind": "session", "id": "conv-1"},
                      "actions": ["conversations/read"]}],
    )
    response = dashboard_client.post(
        "/api/dashboard/access", headers={"X-Atlas-Api-Token": session["token"]},
    )
    assert response.status_code == 401, response.text


def test_cors_configuration_never_allows_the_null_origin(production_app):
    from atlas.api.remote_router import RemoteAccessSurfaceGuard

    entries = [
        entry for entry in production_app.user_middleware
        if entry.cls is CORSMiddleware
    ]
    assert len(entries) == 1
    allow_origins = entries[0].kwargs["allow_origins"]
    assert "null" not in allow_origins
    assert entries[0].kwargs["allow_credentials"] is True
    assert set(DEV_ORIGINS) <= set(allow_origins)
    # The narrow file:// shim is mounted outside CORS and only for token-bearing
    # requests; both it and the remote surface guard are present exactly once.
    classes = [entry.cls for entry in production_app.user_middleware]
    assert classes.count(NullOriginTokenCors) == 1
    assert classes.count(OriginGuard) == 1
    assert classes.count(RemoteAccessSurfaceGuard) == 1


# ---------------------------------------------------------------------------
# 2. Remote-access authentication boundary
# ---------------------------------------------------------------------------


def test_remote_session_ttl_is_bounded(remote_store):
    with pytest.raises(ValueError):
        remote_access.create_remote_session(59)
    with pytest.raises(ValueError):
        remote_access.create_remote_session(24 * 60 * 60 + 1)
    assert remote_access.create_remote_session(60)["session_id"]


def test_remote_token_scope_revocation_and_expiry(monkeypatch, remote_store):
    session = remote_access.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "conv-1"},
                 "actions": ["conversations/read"]}],
    )
    token, session_id = session["token"], session["session_id"]
    principal = remote_access.Principal("remote", session_id)
    assert remote_access.remote_token_valid(token)
    assert remote_access.principal_for_token(token) == principal
    assert remote_access.session_principal(session_id) == principal
    assert remote_access.session_grants(session_id) == [
        {"resource": {"kind": "session", "id": "conv-1"}, "actions": ["conversations/read"]},
    ]

    allowed = remote_access.decide(
        principal=principal,
        action="conversations/read", resources=[{"kind": "session", "id": "conv-1"}],
    )
    assert allowed.kind == "allow"
    other_resource = remote_access.decide(
        principal=principal,
        action="conversations/read", resources=[{"kind": "session", "id": "conv-2"}],
    )
    assert other_resource.kind == "deny"
    other_action = remote_access.decide(
        principal=principal,
        action="runs/start", resources=[{"kind": "session", "id": "conv-1"}],
    )
    assert other_action.kind == "deny"

    assert remote_access.update_session_grants(session_id, [
        {"resource": {"kind": "session", "id": "conv-1"},
         "actions": ["conversations/read", "runs/start"]},
    ])
    assert remote_access.decide(
        principal=principal,
        action="runs/start", resources=[{"kind": "session", "id": "conv-1"}],
    ).kind == "allow"

    assert remote_access.revoke_remote_session(session_id) == 1
    assert not remote_access.remote_token_valid(token)
    assert remote_access.principal_for_token(token) is None
    assert remote_access.session_principal(session_id) is None
    revoked = remote_access.decide(
        principal=principal,
        action="conversations/read", resources=[{"kind": "session", "id": "conv-1"}],
    )
    assert revoked.kind == "deny" and revoked.reason == "session-revoked"

    # Expiry is enforced on every read path, not only at mint time.
    expiring = remote_access.create_remote_session(
        60, grants=[{"resource": {"kind": "session", "id": "conv-9"},
                     "actions": ["conversations/read"]}],
    )
    monkeypatch.setattr(
        remote_access, "time", SimpleNamespace(time=lambda: time.time() + 61),
    )
    assert not remote_access.remote_token_valid(expiring["token"])
    assert remote_access.principal_for_token(expiring["token"]) is None
    assert remote_access.session_principal(expiring["session_id"]) is None
    assert remote_access.remote_access_status()["active_sessions"] == 0


def test_remote_http_surface_scope_and_owner_only_mint(
    production_client, owner_token, remote_store,
):
    limited = remote_access.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "conv-1"},
                 "actions": ["conversations/read"]}],
    )
    token = {"X-Atlas-Api-Token": limited["token"]}

    # The owner-only mint endpoint is reachable surface but refuses a limited peer.
    assert production_client.post("/api/remote/access", headers=token).status_code == 403
    # Everything outside the remote surface is closed to a limited token.
    refused = production_client.get("/api/health", headers=token)
    assert refused.status_code == 403
    assert refused.json()["detail"]["reason"] == "limited-token-surface"
    # Inside the remote surface the handler's own principal check runs (here 503
    # because this bare app has no memory store, not a surface refusal).
    assert production_client.get("/api/remote/tasks", headers=token).status_code == 503
    # A presented-but-unknown token is unauthenticated, not a tokenless local caller.
    assert production_client.get(
        "/api/health", headers={"X-Atlas-Api-Token": "unknown-token"},
    ).status_code == 401
    # Owner callers are unaffected.
    assert production_client.get(
        "/api/health", headers={"X-Atlas-Api-Token": owner_token},
    ).status_code == 200

    remote_access.revoke_remote_session(limited["session_id"])
    assert production_client.get("/api/health", headers=token).status_code == 401


def test_remote_ttl_and_session_id_validation(production_client, owner_token, remote_store):
    headers = {"X-Atlas-Api-Token": owner_token}
    bad_ttl = production_client.post(
        "/api/remote/access", headers=headers, json={"ttl_seconds": "soon"},
    )
    assert bad_ttl.status_code == 400, bad_ttl.text
    short_ttl = production_client.post(
        "/api/remote/access", headers=headers, json={"ttl_seconds": 5},
    )
    assert short_ttl.status_code == 400, short_ttl.text
    bad_session = production_client.post(
        "/api/remote/stop", headers=headers, json={"session_id": {"nested": "object"}},
    )
    assert bad_session.status_code == 400, bad_session.text
    created = production_client.post(
        "/api/remote/access", headers=headers, json={"ttl_seconds": 600},
    )
    assert created.status_code == 200, created.text
    assert remote_access.remote_token_valid(created.json()["url"].rsplit("#", 1)[1])


def test_limited_token_cannot_open_the_chat_websocket(production_client, remote_store):
    limited = remote_access.create_remote_session(
        600, grants=[{"resource": {"kind": "session", "id": "conv-1"},
                      "actions": ["runs/start"]}],
    )
    with pytest.raises(WebSocketDisconnect) as closed:
        with production_client.websocket_connect(
            "/ws/chat", headers={"X-Atlas-Api-Token": limited["token"]},
        ):
            pass
    assert closed.value.code == 1008


# ---------------------------------------------------------------------------
# 3. WebSocket protocol contract and dispatch parity
# ---------------------------------------------------------------------------


def _minimal_frame(spec) -> dict:
    frame = {"type": spec.type}
    for name in spec.required:
        frame[name] = spec.enums.get(name, ("x",))[0] if name in spec.enums else "x"
    for name, allowed in spec.enums.items():
        frame.setdefault(name, allowed[0])
    return frame


def test_contract_accepts_a_minimal_frame_for_every_type():
    for spec in INBOUND:
        payload, error = validate(_minimal_frame(spec))
        assert error is None, (spec.type, error)
        assert payload["type"] == spec.type
    assert len(describe()) == len(INBOUND)


def test_router_dispatch_set_equals_the_contract():
    source = Path(runtime_ws_router.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    dispatched: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
                and node.left.id == "msg_type"):
            continue
        for comparator in node.comparators:
            if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                dispatched.add(comparator.value)
            elif isinstance(comparator, (ast.Set, ast.Tuple, ast.List)):
                dispatched.update(
                    element.value for element in comparator.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str)
                )
    assert dispatched == {spec.type for spec in INBOUND}, sorted(dispatched)


def test_plan_approval_accepts_every_client_spelling():
    for action in ("approve", "reject", "edit", "accept", "deny", "cancel"):
        _payload, error = validate({
            "type": "run.plan.approve", "run_id": "run-1", "action": action,
        })
        assert error is None, (action, error)
    assert validate({"type": "run.plan.approve", "run_id": "run-1", "action": "maybe"})[1]


# ---------------------------------------------------------------------------
# 4. WebSocket smoke: control round trip, approvals, reconnect, cleanup
# ---------------------------------------------------------------------------


def test_control_round_trip_is_ordered_and_acknowledged(ws_app):
    app, services = ws_app
    run = RunState("run-controls", "conv", "model")
    services.runtime_mgr.runs[run.run_id] = run

    with TestClient(app) as client:
        with client.websocket_connect("/ws/chat") as ws:
            frames = [
                _frame(ws, {"type": "run.pause", "run_id": run.run_id}),
                _frame(ws, {"type": "run.resume", "run_id": run.run_id}),
                _frame(ws, {"type": "run.background", "run_id": run.run_id}),
                _frame(ws, {"type": "run.foreground", "run_id": run.run_id}),
            ]

    assert [frame["event"] for frame in frames] == [
        "run.paused", "run.resumed", "run.background", "run.background",
    ]
    assert [frame["sequence"] for frame in frames] == [1, 2, 3, 4]
    assert [frame["event_id"] for frame in frames] == [
        "run-controls:1", "run-controls:2", "run-controls:3", "run-controls:4",
    ]
    assert frames[2]["data"]["background"] is True
    assert frames[3]["data"]["background"] is False
    assert run.status == "running" and run.background is False
    assert run.pause_event.is_set()


def test_approval_answer_keeps_socket_and_reconnect_keeps_sequence(ws_app):
    app, services = ws_app
    run = RunState("run-approval", "conv", "model")
    run.next_envelope("approval.required", {
        "approval_id": "appr-1", "tool": "local_shell", "description": "需要确认",
    })
    run.approval_contexts["appr-1"] = {}
    services.runtime_mgr.runs[run.run_id] = run

    with TestClient(app) as client:
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_text(json.dumps({
                "type": "resume", "run_id": run.run_id, "after_sequence": 0,
            }))
            replay = ws.receive_json()
            assert (replay["event"], replay["sequence"]) == ("approval.required", 1)

            answered = _frame(ws, {
                "type": "approval.response", "event_id": "appr-1", "choice": "allow",
            })
            assert answered["event"] == "approval.responded"
            assert answered["sequence"] == 2

            # The old handler broke out of the loop after one approval; the same
            # socket must still accept the next command.
            paused = _frame(ws, {"type": "run.pause", "run_id": run.run_id})
            assert paused["event"] == "run.paused" and paused["sequence"] == 3

        assert _wait_until(lambda: not services.runtime_mgr.connections)

        with client.websocket_connect("/ws/chat") as ws_again:
            ws_again.send_text(json.dumps({
                "type": "resume", "run_id": run.run_id, "after_sequence": 2,
            }))
            tail = ws_again.receive_json()
            assert tail["event"] == "run.paused"
            assert tail["sequence"] == 3
            assert tail["event_id"] == "run-approval:3"


def test_unanswerable_frames_are_reported_not_dropped(ws_app):
    app, services = ws_app
    live = RunState("run-live", "conv", "model")
    services.runtime_mgr.runs[live.run_id] = live

    with TestClient(app) as client:
        with client.websocket_connect("/ws/chat") as ws:
            unknown = _frame(ws, {"type": "run.teleport", "run_id": live.run_id})
            assert unknown["type"] == "protocol.error"
            missing = _frame(ws, {"type": "run.pause", "run_id": "missing"})
            assert missing["type"] == "protocol.error"
            paused = _frame(ws, {"type": "run.pause", "run_id": live.run_id})
            assert paused["event"] == "run.paused"
            # Pausing a paused run is a state refusal with a reason, not silence.
            refused = _frame(ws, {"type": "run.pause", "run_id": live.run_id})
            assert refused["type"] == "protocol.error" and "not running" in refused["error"]
            resumed = _frame(ws, {"type": "run.resume", "run_id": live.run_id})
            assert resumed["event"] == "run.resumed"
            assert _frame(ws, {
                "type": "input.response", "event_id": "no-question", "value": "x",
            })["type"] == "protocol.error"
            assert _frame(ws, {
                "type": "run.plan.approve", "run_id": live.run_id, "action": "approve",
            })["type"] == "protocol.error"
            assert _frame(ws, {
                "type": "rules.trust", "run_id": live.run_id, "event_id": "no-trust", "trust": True,
            })["type"] == "error"
            rejection = _frame(ws, {
                "type": "subtask.message", "run_id": live.run_id,
                "subtask_id": "st-1", "text": "补充要求", "event_id": "evt-1",
            })
            assert rejection["event"] == "subtask.steer_rejected"
            assert rejection["data"]["reason"] == "orchestrator_unavailable"


async def _new_future():
    """A Future bound to the app's loop (portal.call would await a bare Future)."""
    return asyncio.get_running_loop().create_future()


def test_plan_and_input_answers_settle_live_waiters(ws_app):
    app, services = ws_app
    run = RunState("run-waiters", "conv", "model")
    services.runtime_mgr.runs[run.run_id] = run

    with TestClient(app) as client:
        input_future = client.portal.call(_new_future)
        plan_future = client.portal.call(_new_future)
        run.status = "waiting"
        run.input_futures["question-1"] = input_future
        run.plan_future = plan_future
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_text(json.dumps({
                "type": "input.response", "event_id": "question-1", "text": "42",
            }))
            ws.send_text(json.dumps({
                "type": "run.plan.approve", "run_id": run.run_id,
                "event_id": f"plan:{run.run_id}", "action": "deny",
            }))
            assert _wait_until(lambda: input_future.done() and plan_future.done())

    assert input_future.result() == "42"
    assert plan_future.result()["action"] == "reject"


def test_abrupt_disconnect_releases_the_connection(ws_app):
    app, services = ws_app
    with TestClient(app) as client:
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_text(json.dumps({"type": "run.pause", "run_id": "not-there"}))
            assert ws.receive_json()["type"] == "protocol.error"
            assert len(services.runtime_mgr.connections) == 1
        assert _wait_until(lambda: not services.runtime_mgr.connections)
        assert services.runtime_mgr.conn_runs == {}


def test_untrusted_origin_is_refused_before_accept(ws_app):
    app, _services = ws_app
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect("/ws/chat", headers={"Origin": EVIL}):
                pass
        assert closed.value.code == 1008


# ---------------------------------------------------------------------------
# 5. Run-control controller is the one state machine
# ---------------------------------------------------------------------------


def test_run_control_controller_is_shared_by_router_and_reports_state(ws_app):
    app, services = ws_app
    run = RunState("run-controller", "conv", "model")
    services.runtime_mgr.runs[run.run_id] = run

    # The router calls this module; identity proves the old inline branches are
    # gone rather than copied next to it.
    assert runtime_ws_router.run_control is gateway_run_controller

    async def exercise():
        missing = await gateway_run_controller.pause(services.runtime_mgr, "absent")
        assert missing.reason == "run_not_active"
        await gateway_run_controller.pause(services.runtime_mgr, run.run_id)
        assert run.status == "paused"
        not_running = await gateway_run_controller.pause(services.runtime_mgr, run.run_id)
        assert not_running.reason == "run_not_running"
        await gateway_run_controller.resume(services.runtime_mgr, run.run_id)
        background = await gateway_run_controller.set_background(
            services.runtime_mgr, run.run_id, True,
        )
        assert background.error is None and run.background is True
        run.status = "completed"
        terminal = await gateway_run_controller.set_background(
            services.runtime_mgr, run.run_id, False,
        )
        assert terminal.reason == "run_terminal"
        # Cancel is idempotent on a terminal run and emits no second terminal event.
        event_count = len(run.events)
        assert (await gateway_run_controller.cancel(services.runtime_mgr, run.run_id)).error is None
        assert len(run.events) == event_count

    with TestClient(app) as client:
        client.portal.call(exercise)


# ---------------------------------------------------------------------------
# 6. Live route table: no shadowing, no lifespan-ignored on_event
# ---------------------------------------------------------------------------


def _effective_routes(app: FastAPI) -> list[tuple[str, set[str], str]]:
    """Flatten this FastAPI fork's lazy ``_IncludedRouter`` tree."""
    from fastapi.routing import _IncludedRouter

    found: list[tuple[str, set[str], str]] = []

    def walk(entries):
        for entry in entries:
            if isinstance(entry, _IncludedRouter):
                walk(entry.effective_candidates())
                continue
            path = getattr(entry, "path", "")
            if not isinstance(path, str):
                continue
            methods = {str(item) for item in (getattr(entry, "methods", None) or ())}
            found.append((path, methods, type(entry).__name__))

    walk(app.router.routes)
    return found


def test_live_route_table_has_no_duplicate_method_path(production_app):
    routes = _effective_routes(production_app)
    assert len(routes) > 200, "lazy routers must be materialised before scanning"

    seen: dict[tuple[str, str], str] = {}
    duplicates: list[tuple[str, str]] = []
    for path, methods, kind in routes:
        for method in methods:
            if method == "HEAD":
                continue
            key = (method, path)
            if key in seen:
                duplicates.append(key)
            seen[key] = kind
    assert duplicates == [], duplicates
    # The routes PACK-46 itself owns are registered exactly once.
    for method, path in (
        ("POST", "/api/dashboard/access"),
        ("GET", "/api/remote/access/snapshot"),
        ("POST", "/api/remote/access/decide"),
        ("POST", "/api/remote/stop"),
    ):
        assert (method, path) in seen, (method, path)


def test_no_lifespan_ignored_on_event_handlers(production_app):
    assert production_app.router.on_startup == []
    assert production_app.router.on_shutdown == []

    api_root = Path(__file__).resolve().parents[1] / "atlas"
    offenders: list[str] = []
    for path in [*api_root.rglob("*.py"), api_root / "server.py"]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "on_event"):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], offenders
