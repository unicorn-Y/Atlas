"""Real loopback acceptance for the remoteAccess contract (D4 matrix).

An isolated FastAPI app mounts the production remote router, the real
OriginGuard, a stub memory store with two conversations, and a probe-only event
producer. uvicorn listens on 127.0.0.1:1896x; HTTP and WebSocket clients are
real network clients. No model, credential, or user data is touched.
"""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from atlas import remote_access as ra
from atlas.api.app_services import AppServices
from atlas.api.remote_router import RemoteAccessSurfaceGuard, publish_remote_event
from atlas.api.remote_router import router as remote_router
from atlas.api.runtime import RunState, RuntimeManager
from atlas.origin_guard import OriginGuard

pytestmark = pytest.mark.integration

OWNER_TOKEN = "owner-loopback-token"


class StubMemory:
    def __init__(self) -> None:
        self.items = [
            {"id": "conv-a", "title": "Session A", "workspace": "/tmp/a", "preview": "a"},
            {"id": "conv-b", "title": "Session B", "workspace": "/tmp/b", "preview": "b"},
        ]

    async def list_conversations(self, limit=None):
        return [dict(item) for item in self.items]

    async def get_conversation(self, conversation_id):
        return next((dict(item) for item in self.items if item["id"] == conversation_id), None)

    async def create_conversation(self, title="New Conversation"):
        conversation_id = f"conv-{len(self.items) + 1}"
        self.items.append({"id": conversation_id, "title": title, "workspace": "", "preview": ""})
        return conversation_id


def _build_app() -> FastAPI:
    app = FastAPI()
    services = AppServices(memory=StubMemory(), runtime_mgr=RuntimeManager())
    services.runtime_mgr.services = services
    app.state.services = services
    app.include_router(remote_router)
    app.add_middleware(RemoteAccessSurfaceGuard)
    app.add_middleware(OriginGuard)

    @app.post("/probe/events")
    async def probe_events(body: dict) -> dict[str, int]:
        return publish_remote_event(
            str(body.get("event") or ""),
            body.get("data") or {},
            body.get("resources") or [],
        )

    @app.websocket("/probe/local")
    async def probe_local(ws: WebSocket, conn_id: str = "") -> None:
        """A local desktop connection registered exactly as the chat WS does."""
        await services.runtime_mgr.connect(ws, conn_id)
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            services.runtime_mgr.disconnect(conn_id)

    @app.post("/probe/run-send")
    async def probe_run_send(body: dict) -> dict[str, object]:
        """Drive the production producer path: RuntimeManager.send -> remote fan-out."""
        mgr = services.runtime_mgr
        conn_id = str(body["conn_id"])
        run_id = str(body["run_id"])
        if body.get("link", True):
            mgr.runs.setdefault(run_id, RunState(run_id, str(body["conversation_id"]), "bridge-probe"))
            mgr.conn_runs[conn_id] = run_id
        await mgr.send(conn_id, {"event": str(body["event"]), "data": body.get("data") or {}})
        return {"ok": True}

    return app


def _free_port() -> int:
    for port in range(18991, 18999):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in 18991-18998")


async def _serve(app: FastAPI, port: int):
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off",
    ))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started
    return server, task


def _headers(token: str | None) -> dict[str, str]:
    return {"X-Atlas-Api-Token": token} if token else {}


def _limited_grants(session_id: str = "conv-a") -> list[dict]:
    return [{
        "resource": {"kind": "session", "id": session_id},
        "actions": ["remote/tasks", "conversations/read", "event:message.delta"],
    }]


async def _mint_limited(client: httpx.AsyncClient, grants: list[dict]) -> dict:
    response = await client.post(
        "/api/remote/access",
        json={"host": "127.0.0.1", "ttl_seconds": 600, "grants": grants},
        headers=_headers(OWNER_TOKEN),
    )
    assert response.status_code == 200, response.text
    grant = response.json()
    token = grant["url"].split("#", 1)[1]
    assert ra.remote_token_valid(token)
    return {**grant, "token": token}


@pytest.mark.asyncio
async def test_remote_access_loopback_acceptance(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_API_TOKEN", OWNER_TOKEN)
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()

    port = _free_port()
    app = _build_app()
    server, server_task = await _serve(app, port)
    base_url = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    owner = _headers(OWNER_TOKEN)
    results: list[tuple[str, bool, str]] = []

    def record(name: str, condition: bool, detail: str = "") -> None:
        results.append((name, bool(condition), detail))
        assert condition, f"{name}: {detail}"

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            # --- token minting -------------------------------------------------
            limited = await _mint_limited(client, _limited_grants())
            limited_headers = _headers(limited["token"])
            limited_ok = (
                limited["principal"]["kind"] == "remote"
                and limited["grants"][0]["resource"]["id"] == "conv-a"
            )
            record(
                "limited token carries a remote principal with grants",
                limited_ok,
                json.dumps({"principal": limited["principal"], "grants": limited["grants"]}),
            )

            # --- owner is full-power ------------------------------------------
            owner_tasks = await client.get("/api/remote/tasks", headers=owner)
            owner_ids = [item["id"] for item in owner_tasks.json()]
            record(
                "owner lists every session",
                owner_tasks.status_code == 200 and owner_ids == ["conv-a", "conv-b"],
                f"{owner_tasks.status_code} {owner_ids}",
            )
            owner_messages = await client.get(
                "/api/remote/conversations/conv-b/messages", headers=owner,
            )
            record(
                "owner reads any session",
                owner_messages.status_code == 200,
                f"{owner_messages.status_code} {owner_messages.text[:120]}",
            )
            owner_status = await client.get("/api/remote/status", headers=owner)
            record(
                "owner sees session status",
                owner_status.status_code == 200
                and owner_status.json()["limited_sessions"] == 1,
                f"{owner_status.status_code} {owner_status.text}",
            )

            # --- limited list and read filtering ------------------------------
            limited_tasks = await client.get("/api/remote/tasks", headers=limited_headers)
            limited_ids = [item["id"] for item in limited_tasks.json()]
            record(
                "limited list is filtered by allows()",
                limited_tasks.status_code == 200 and limited_ids == ["conv-a"],
                f"{limited_tasks.status_code} {limited_ids}",
            )
            allowed_read = await client.get(
                "/api/remote/conversations/conv-a/messages", headers=limited_headers,
            )
            record(
                "limited reads its granted session",
                allowed_read.status_code == 200,
                f"{allowed_read.status_code} {allowed_read.text[:120]}",
            )
            denied_read = await client.get(
                "/api/remote/conversations/conv-b/messages", headers=limited_headers,
            )
            denied_detail = denied_read.json().get("detail")
            record(
                "limited read of another session is denied with code+reason",
                denied_read.status_code == 403
                and isinstance(denied_detail, dict)
                and denied_detail.get("code") == "remote-access/denied"
                and denied_detail.get("reason") == "no-allow",
                f"{denied_read.status_code} {denied_read.text}",
            )
            denied_create = await client.post(
                "/api/remote/conversations", json={"title": "nope"}, headers=limited_headers,
            )
            record(
                "limited create is denied (global grant absent)",
                denied_create.status_code == 403
                and denied_create.json()["detail"]["reason"] == "no-allow",
                f"{denied_create.status_code} {denied_create.text}",
            )
            owner_create = await client.post(
                "/api/remote/conversations", json={"title": "owner-created"}, headers=owner,
            )
            record(
                "owner create succeeds",
                owner_create.status_code == 200,
                f"{owner_create.status_code} {owner_create.text}",
            )
            denied_admin = await client.post(
                "/api/remote/stop", json={}, headers=limited_headers,
            )
            record(
                "limited cannot administer sessions",
                denied_admin.status_code == 403
                and denied_admin.json()["detail"]["reason"] == "owner-only",
                f"{denied_admin.status_code} {denied_admin.text}",
            )
            bogus = await client.get(
                "/api/remote/tasks", headers=_headers("bogus-token"),
            )
            record(
                "invalid token is unauthenticated",
                bogus.status_code == 401
                and bogus.json()["detail"]["reason"] == "unauthenticated",
                f"{bogus.status_code} {bogus.text}",
            )
            direct_read = await client.get(
                "/api/conversations/conv-b/messages", headers=limited_headers,
            )
            record(
                "limited token cannot bypass the remote surface",
                direct_read.status_code == 403
                and direct_read.json()["detail"]["reason"] == "limited-token-surface",
                f"{direct_read.status_code} {direct_read.text}",
            )
            # websockets >= 14 raises InvalidStatus (a WebSocketException);
            # older releases exposed the deprecated InvalidStatusCode alias.
            with pytest.raises(websockets.exceptions.WebSocketException):
                async with websockets.connect(
                    f"{ws_base}/ws/chat", subprotocols=["atlas", limited["token"]],
                    open_timeout=5,
                ):
                    pass
            record("limited token cannot open the chat WebSocket", True, "handshake refused")

            # --- snapshot and decide API --------------------------------------
            snapshot = await client.get(
                "/api/remote/access/snapshot", headers=limited_headers,
            )
            frame = snapshot.json()
            record(
                "snapshot excludes event actions",
                snapshot.status_code == 200
                and frame["owner"] is False
                and frame["grants"] == [{
                    "resource": {"kind": "session", "id": "conv-a"},
                    "actions": ["conversations/read", "remote/tasks"],
                }],
                json.dumps(frame),
            )
            decision = await client.post(
                "/api/remote/access/decide",
                json={"action": "conversations/read",
                      "resources": [{"kind": "session", "id": "conv-b"}]},
                headers=limited_headers,
            )
            record(
                "decide endpoint returns the same reason",
                decision.status_code == 200
                and decision.json()["decision"] == {"kind": "deny", "reason": "no-allow"},
                decision.text,
            )

            # --- follow stream: upsert/remove without reload, then revocation --
            ws_url = f"{ws_base}/ws/remote/access"
            async with websockets.connect(
                ws_url, subprotocols=["atlas", limited["token"]], open_timeout=5,
            ) as access_ws:
                baseline = json.loads(await asyncio.wait_for(access_ws.recv(), 5))
                record(
                    "follow sends the baseline to the limited peer",
                    baseline["type"] == "baseline" and baseline["owner"] is False,
                    json.dumps(baseline),
                )

                grant_update = await client.post(
                    "/api/remote/grants",
                    json={"session_id": limited["session_id"],
                          "grants": _limited_grants("conv-a") + _limited_grants("conv-b")},
                    headers=owner,
                )
                record("owner updates grants", grant_update.status_code == 200, grant_update.text)
                upsert = json.loads(await asyncio.wait_for(access_ws.recv(), 5))
                record(
                    "grant update is pushed as upsert without reload",
                    upsert["type"] == "upsert"
                    and upsert["grant"]["resource"]["id"] == "conv-b",
                    json.dumps(upsert),
                )

                grant_remove = await client.post(
                    "/api/remote/grants",
                    json={"session_id": limited["session_id"],
                          "grants": _limited_grants("conv-a")},
                    headers=owner,
                )
                record("owner removes a grant", grant_remove.status_code == 200, grant_remove.text)
                remove = json.loads(await asyncio.wait_for(access_ws.recv(), 5))
                record(
                    "grant removal is pushed as remove",
                    remove["type"] == "remove" and remove["resource"]["id"] == "conv-b",
                    json.dumps(remove),
                )

                stop = await client.post(
                    "/api/remote/stop",
                    json={"session_id": limited["session_id"]},
                    headers=owner,
                )
                record(
                    "owner revokes the token",
                    stop.status_code == 200 and stop.json()["revoked"] == 1,
                    stop.text,
                )
                tail = []
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    while True:
                        tail.append(json.loads(await asyncio.wait_for(access_ws.recv(), 5)))
                removed_seen = any(
                    item["type"] == "remove" and item["resource"]["id"] == "conv-a"
                    for item in tail
                )
                record(
                    "revoked follow stream receives remove then deny",
                    removed_seen
                    and tail[-1]["type"] == "deny"
                    and tail[-1]["reason"] == "revoked",
                    json.dumps(tail),
                )
                record(
                    "follow socket closes with 4403",
                    access_ws.close_code == 4403,
                    str(access_ws.close_code),
                )

            # --- event stream: unauthorized frames are dropped ----------------
            event_grant = await _mint_limited(client, _limited_grants())
            async with websockets.connect(
                f"{ws_base}/ws/remote/events",
                subprotocols=["atlas", event_grant["token"]],
                open_timeout=5,
            ) as event_ws:
                subscribed = json.loads(await asyncio.wait_for(event_ws.recv(), 5))
                record(
                    "event stream subscribes the limited peer",
                    subscribed["type"] == "subscribed"
                    and subscribed["principal"]["kind"] == "remote",
                    json.dumps(subscribed),
                )
                allowed_emit = await client.post(
                    "/probe/events",
                    json={"event": "message.delta", "data": {"content": "visible"},
                          "resources": [{"kind": "session", "id": "conv-a"}]},
                )
                visible = json.loads(await asyncio.wait_for(event_ws.recv(), 5))
                record(
                    "authorized event frame is delivered",
                    visible["type"] == "event" and visible["event"] == "message.delta",
                    f"{allowed_emit.text} {json.dumps(visible)}",
                )
                denied_emit = await client.post(
                    "/probe/events",
                    json={"event": "message.delta", "data": {"content": "hidden"},
                          "resources": [{"kind": "session", "id": "conv-b"}]},
                )
                record(
                    "publisher reports the unauthorized frame dropped",
                    denied_emit.json()["delivered"] == 0 and denied_emit.json()["dropped"] >= 1,
                    denied_emit.text,
                )
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(event_ws.recv(), 0.4)
                record(
                    "unauthorized event frame never reaches the client",
                    True,
                    "timeout with no frame",
                )

                stop_event_session = await client.post(
                    "/api/remote/stop",
                    json={"session_id": event_grant["session_id"]},
                    headers=owner,
                )
                record(
                    "owner revokes the event-stream token",
                    stop_event_session.status_code == 200,
                    stop_event_session.text,
                )
                revoked_emit = await client.post(
                    "/probe/events",
                    json={"event": "message.delta", "data": {"content": "after-revoke"},
                          "resources": [{"kind": "session", "id": "conv-a"}]},
                )
                denied = json.loads(await asyncio.wait_for(event_ws.recv(), 5))
                record(
                    "revoked event stream receives deny",
                    denied["type"] == "deny" and denied["reason"] == "revoked",
                    f"{revoked_emit.text} {json.dumps(denied)}",
                )
                with pytest.raises(websockets.exceptions.ConnectionClosed):
                    await asyncio.wait_for(event_ws.recv(), 5)
                record(
                    "revoked event socket closes with 4403",
                    event_ws.close_code == 4403,
                    str(event_ws.close_code),
                )

        print("\nD4 acceptance matrix:")
        for name, ok, detail in results:
            print(f"  {'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
        print(f"  total={len(results)} passed={sum(1 for _, ok, _ in results if ok)}")
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10)
        ra._reset_state_for_tests()


@pytest.mark.asyncio
async def test_runtime_send_forwards_real_run_events_to_remote_subscribers(
    tmp_path, monkeypatch,
):
    """The production producer path: RuntimeManager.send -> publish_remote_event.

    A local desktop WebSocket is attached to a run, and two limited remote
    event subscribers hold grants for different sessions. One event frame
    produced through ``RuntimeManager.send`` must reach the local socket and
    the remote subscriber whose grant names that run's conversation — never the
    other one. A send with no linked run forwards nothing.
    """

    monkeypatch.setenv("ATLAS_API_TOKEN", OWNER_TOKEN)
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()

    port = _free_port()
    app = _build_app()
    server, server_task = await _serve(app, port)
    base_url = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    owner = _headers(OWNER_TOKEN)
    results: list[tuple[str, bool, str]] = []

    def record(name: str, condition: bool, detail: str = "") -> None:
        results.append((name, bool(condition), detail))
        assert condition, f"{name}: {detail}"

    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            allowed_grant = await _mint_limited(client, _limited_grants("conv-a"))
            other_grant = await _mint_limited(client, _limited_grants("conv-b"))
            event_url = f"{ws_base}/ws/remote/events"
            async with (
                websockets.connect(event_url, subprotocols=["atlas", allowed_grant["token"]], open_timeout=5) as allowed_ws,
                websockets.connect(event_url, subprotocols=["atlas", other_grant["token"]], open_timeout=5) as other_ws,
                websockets.connect(f"{ws_base}/probe/local?conn_id=conn-live", open_timeout=5) as local_ws,
            ):
                allowed_hello = json.loads(await asyncio.wait_for(allowed_ws.recv(), 5))
                other_hello = json.loads(await asyncio.wait_for(other_ws.recv(), 5))
                record(
                    "both remote event subscribers are subscribed",
                    allowed_hello["type"] == "subscribed" and other_hello["type"] == "subscribed",
                    json.dumps({"allowed": allowed_hello, "other": other_hello}),
                )

                sent = await client.post("/probe/run-send", json={
                    "conn_id": "conn-live", "run_id": "run-live",
                    "conversation_id": "conv-a", "event": "message.delta",
                    "data": {"content": "real run frame"},
                })
                record("RuntimeManager.send accepted the run frame", sent.status_code == 200, sent.text)

                local_frame = json.loads(await asyncio.wait_for(local_ws.recv(), 5))
                record(
                    "local desktop socket still receives the frame first",
                    local_frame["event"] == "message.delta"
                    and local_frame["data"]["content"] == "real run frame",
                    json.dumps(local_frame),
                )
                remote_frame = json.loads(await asyncio.wait_for(allowed_ws.recv(), 5))
                record(
                    "granted remote subscriber receives the live run event",
                    remote_frame["type"] == "event"
                    and remote_frame["event"] == "message.delta"
                    and remote_frame["data"]["content"] == "real run frame",
                    json.dumps(remote_frame),
                )
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(other_ws.recv(), 0.6)
                record(
                    "subscriber without that session grant receives nothing",
                    True,
                    "timeout with no frame",
                )

                unlinked = await client.post("/probe/run-send", json={
                    "conn_id": "conn-unlinked", "run_id": "run-unlinked",
                    "conversation_id": "conv-a", "event": "message.delta",
                    "data": {"content": "must not leave the local path"}, "link": False,
                })
                record("a send with no linked run is accepted", unlinked.status_code == 200, unlinked.text)
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(allowed_ws.recv(), 0.6)
                record(
                    "no run link means no remote fan-out",
                    True,
                    "timeout with no frame",
                )

                stopped = await client.post(
                    "/api/remote/stop",
                    json={"session_id": allowed_grant["session_id"]},
                    headers=owner,
                )
                record("owner revokes the live run subscriber", stopped.status_code == 200, stopped.text)
                revoked_send = await client.post("/probe/run-send", json={
                    "conn_id": "conn-live", "run_id": "run-live",
                    "conversation_id": "conv-a", "event": "message.delta",
                    "data": {"content": "after revoke"},
                })
                denied = json.loads(await asyncio.wait_for(allowed_ws.recv(), 5))
                record(
                    "revoked subscriber gets deny instead of the run event",
                    denied["type"] == "deny" and denied["reason"] == "revoked",
                    f"{revoked_send.text} {json.dumps(denied)}",
                )

        print("\nRuntime producer bridge matrix:")
        for name, ok, detail in results:
            print(f"  {'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
        print(f"  total={len(results)} passed={sum(1 for _, ok, _ in results if ok)}")
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10)
        ra._reset_state_for_tests()
