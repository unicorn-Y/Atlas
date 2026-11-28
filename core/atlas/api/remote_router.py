"""Remote session control, per-resource ACL HTTP routes, and snapshot/event streams."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from fastapi.responses import HTMLResponse
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from atlas import remote_access
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.relay import router as relay_router
from atlas.remote_access import (
    Principal,
    create_remote_session,
    local_network_address,
    remote_access_status,
    revoke_remote_session,
)

log = logging.getLogger("atlas.api.remote")

router = APIRouter()
# The relay is self-contained and pairing-gated. Mounting it through this
# router keeps application.py unchanged (it already includes ``remote_router``).
router.include_router(relay_router)


# ---------------------------------------------------------------------------
# Caller identity and refusal helpers
# ---------------------------------------------------------------------------


def _token_from_scope(scope: Mapping[str, Any]) -> str | None:
    headers = Headers(scope=scope)
    header = headers.get("x-atlas-api-token")
    if header:
        return header.strip() or None
    protocols = list(scope.get("subprotocols") or ())
    if len(protocols) > 1 and protocols[0] == "atlas":
        return str(protocols[1])
    raw = headers.get("sec-websocket-protocol")
    if raw:
        parts = [item.strip() for item in raw.split(",")]
        if len(parts) > 1 and parts[0] == "atlas":
            return parts[1] or None
    return None


def _principal_for(connection: Request | WebSocket) -> Principal | None:
    """The caller this connection's credential represents.

    A missing token means a loopback-local caller: OriginGuard already only lets
    local processes and trusted dev origins through without one, and both are
    the owner of this machine. A present but invalid/expired token is not the
    owner: the caller is unauthenticated.
    """

    token = _token_from_scope(connection.scope)
    if token is None:
        return Principal("owner")
    return remote_access.principal_for_token(token)


def _denied(action: str, reason: str, *, status: int = 403) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": "remote-access/denied", "action": action, "reason": reason},
    )


def _principal_or_401(connection: Request | WebSocket, action: str) -> Principal:
    principal = _principal_for(connection)
    if principal is None:
        raise _denied(action, "unauthenticated", status=401)
    return principal


def _require_owner(connection: Request | WebSocket, action: str) -> Principal:
    principal = _principal_or_401(connection, action)
    if principal.kind != "owner":
        raise _denied(action, "owner-only")
    return principal


def _authorize(
    connection: Request | WebSocket,
    action: str,
    resources: Iterable[Mapping[str, Any]],
    args: Mapping[str, Any] | None = None,
) -> Principal:
    principal = _principal_or_401(connection, action)
    decision = remote_access.decide(
        principal=principal, action=action, resources=resources, args=args
    )
    if decision.kind != "allow":
        raise _denied(action, decision.reason or "no-allow")
    return principal


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


@router.get("/remote", response_class=HTMLResponse)
async def remote_page() -> HTMLResponse:
    return HTMLResponse(_MOBILE_HTML, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.post("/api/remote/access")
async def start_remote_access(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Mint a mobile session. Only the owner may create sessions or grants."""

    _require_owner(request, "remote/access")
    body = req or {}
    try:
        ttl = int(body.get("ttl_seconds", 8 * 60 * 60))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="ttl_seconds 必须是整数") from exc
    host = str(body.get("host") or local_network_address()).strip()
    if any(char in host for char in "/?#@ ") or len(host) > 253:
        raise HTTPException(status_code=400, detail="远程访问地址无效")
    port = request.url.port or 8765
    grants_supplied = "grants" in body
    principal_value = body.get("principal")
    if principal_value is not None and not isinstance(principal_value, Mapping):
        raise HTTPException(status_code=400, detail="principal 必须是对象")
    if principal_value is not None:
        try:
            requested = Principal(
                str(principal_value.get("kind") or ""),
                str(principal_value["id"]) if principal_value.get("id") is not None else None,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if requested.kind == "owner" and grants_supplied:
            raise HTTPException(status_code=400, detail="owner 会话不能附带受限 grants")
        if requested.kind == "owner":
            principal_value = None  # legacy owner session
    try:
        grant = create_remote_session(
            ttl,
            principal=principal_value if grants_supplied or principal_value is not None else None,
            grants=body.get("grants") if grants_supplied else None,
            label=str(body.get("label") or "") or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    url = f"http://{host}:{port}/remote/#{grant['token']}"
    return {
        "session_id": grant["session_id"],
        "url": url,
        "expires_at": grant["expires_at"],
        "host": host,
        "principal": grant["principal"],
        "grants": grant["grants"],
    }


@router.get("/api/remote/status")
async def remote_status(request: Request) -> dict[str, Any]:
    _require_owner(request, "remote/status")
    return {**remote_access_status(), "host": local_network_address()}


@router.post("/api/remote/diagnostics/probe")
async def probe_remote_target(request: Request, req: dict[str, Any] | None = None) -> dict[str, Any]:
    """Probe a target TCP service and optionally match its greeting marker."""
    _require_owner(request, "remote/diagnostics/probe")
    body = req or {}
    host = str(body.get("host") or "").strip()
    try:
        port = int(body.get("port"))
        timeout = min(5.0, max(0.1, float(body.get("timeout_seconds", 2.0))))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="port 和 timeout_seconds 必须是有效数字") from exc
    if not host or len(host) > 253 or any(ch in host for ch in "/\\?#@ \x00"):
        raise HTTPException(status_code=400, detail="目标主机无效")
    if not 1 <= port <= 65535:
        raise HTTPException(status_code=400, detail="目标端口必须在 1 到 65535 之间")
    marker = str(body.get("service_marker") or "")[:256]
    started = time.monotonic()
    try:
        def _probe() -> tuple[bool, str | None]:
            with socket.create_connection((host, port), timeout=timeout) as conn:
                if not marker:
                    return True, None
                conn.settimeout(min(0.5, timeout))
                try:
                    banner = conn.recv(4096).decode("utf-8", "replace")
                except socket.timeout:
                    banner = ""
                return True, banner
        reachable, banner = await asyncio.to_thread(_probe)
        marker_match = (marker in (banner or "")) if marker else None
        return {
            "host": host, "port": port, "tcp_reachable": reachable,
            "service_marker": marker or None, "service_marker_match": marker_match,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            "failure_reason": None if reachable else "connection_failed",
        }
    except (OSError, TimeoutError) as exc:
        return {
            "host": host, "port": port, "tcp_reachable": False,
            "service_marker": marker or None, "service_marker_match": False if marker else None,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            "failure_reason": f"{type(exc).__name__}: {exc}"[:300],
        }


@router.post("/api/remote/stop")
async def stop_remote_access(request: Request, req: dict[str, Any] | None = None) -> dict[str, int]:
    _require_owner(request, "remote/stop")
    body = req or {}
    session_id = body.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise HTTPException(status_code=400, detail="session_id 必须是字符串")
    return {"revoked": revoke_remote_session(session_id)}


@router.post("/api/remote/grants")
async def update_remote_grants(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Owner-side grant change: open snapshot streams update without reload."""

    _require_owner(request, "remote/grants")
    body = req or {}
    session_id = str(body.get("session_id") or "")
    principal = remote_access.session_principal(session_id)
    if principal is None:
        raise HTTPException(status_code=404, detail="远程会话不存在或已过期")
    if principal.kind == "owner":
        raise HTTPException(status_code=400, detail="owner 会话没有可修改的 grants")
    try:
        updated = remote_access.update_session_grants(session_id, body.get("grants"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="远程会话不存在或已过期")
    return {
        "session_id": session_id,
        "principal": principal.as_dict(),
        "grants": remote_access.session_grants(session_id),
    }


@router.get("/api/remote/tasks")
async def remote_tasks(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> list[dict[str, Any]]:
    principal = _principal_or_401(request, "remote/tasks")
    if services.memory is None or services.runtime_mgr is None:
        raise HTTPException(status_code=503, detail="Atlas 运行时尚未就绪")
    conversations = await services.memory.list_conversations(limit=None)
    # DSH's list methods filter each item through allows(); a non-owner sees
    # only sessions its policy grants the remote/tasks action on.
    with remote_access.invocation(principal, "remote/tasks"):
        visible = [
            item
            for item in conversations
            if remote_access.allows({"kind": "session", "id": str(item["id"])})
        ]
    runs = {run.conversation_id: run for run in services.runtime_mgr.runs.values()}
    return [{"id": str(item["id"]), "title": str(item.get("title") or "无标题"),
             "workspace": str(item.get("workspace") or ""), "preview": str(item.get("preview") or ""),
             "run_id": runs[item["id"]].run_id if item["id"] in runs else None,
             "status": runs[item["id"]].status if item["id"] in runs else "idle",
             "waiting_for": runs[item["id"]].waiting_for if item["id"] in runs else None,
             "pending_approvals": [event["data"] for event in runs[item["id"]].events if event.get("event") == "approval.required"] if item["id"] in runs else []}
            for item in visible]


@router.post("/api/remote/conversations")
async def remote_create_conversation(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a conversation through the remote ACL (global create action)."""

    _authorize(request, "conversations/create", [{"kind": "global"}])
    memory = services.memory
    if memory is None:
        raise HTTPException(status_code=503, detail="Atlas 运行时尚未就绪")
    title = str((req or {}).get("title") or "New Conversation").strip() or "New Conversation"
    conversation_id = await memory.create_conversation(title)
    return {"id": str(conversation_id), "title": title}


@router.get("/api/remote/conversations/{conversation_id}/messages")
async def remote_conversation_messages(
    request: Request,
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    limit: int = Query(100, ge=1, le=1000),
    before_id: str | None = Query(None),
) -> list[dict[str, Any]]:
    _authorize(
        request,
        "conversations/read",
        [{"kind": "session", "id": conversation_id}],
    )
    memory = services.memory
    if memory is None:
        raise HTTPException(status_code=503, detail="Atlas 运行时尚未就绪")
    conversation = await memory.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import read_session_messages

    return await asyncio.to_thread(
        read_session_messages,
        DATA_ROOT / "engine",
        conversation_id,
        limit=limit,
        before_id=before_id,
    )


async def _session_snapshot_messages(
    services: AppServices, conversation_id: str, limit: int = 100,
) -> list[dict[str, Any]] | None:
    """Stored transcript for a snapshot response, or ``None`` when unavailable."""

    memory = services.memory
    if memory is None:
        return None
    try:
        conversation = await memory.get_conversation(conversation_id)
        if not conversation:
            return None
        from atlas.config import DATA_ROOT
        from atlas.engine.session_sync import read_session_messages

        return await asyncio.to_thread(
            read_session_messages,
            DATA_ROOT / "engine",
            conversation_id,
            limit=limit,
            before_id=None,
        )
    except (OSError, ValueError, TypeError, RuntimeError, KeyError):
        return None


@router.get("/api/remote/conversations/{conversation_id}/events")
async def remote_conversation_events(
    request: Request,
    conversation_id: str,
    after_sequence: int = Query(0, ge=0),
    watermark: int | None = Query(None, ge=0),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    """Bounded gap read for the mobile replay stream.

    ``after_sequence`` is the last sequence the page applied, ``watermark``
    the last one it has stored for dedupe. The answer is either ``replay``
    with the missed events or ``snapshot`` when the tail can no longer cover
    the gap; the page then reloads its stored transcript.
    """

    _authorize(
        request,
        "conversations/read",
        [{"kind": "session", "id": conversation_id}],
    )
    return remote_access.replay_resume(
        conversation_id,
        after_sequence=after_sequence,
        watermark=watermark,
        limit=limit,
    )


@router.get("/api/remote/access/snapshot")
async def remote_access_snapshot(request: Request) -> dict[str, Any]:
    principal = _principal_or_401(request, "remoteAccess/follow")
    return remote_access.snapshot_for(principal)


@router.post("/api/remote/access/decide")
async def remote_access_decide(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Answer one access question for the calling peer (used by capability UI)."""

    principal = _principal_or_401(request, "remoteAccess/decide")
    body = req or {}
    action = str(body.get("action") or "")
    if not action:
        raise HTTPException(status_code=400, detail="action 不能为空")
    resources = body.get("resources")
    if resources is None:
        resources = [{"kind": "global"}]
    if not isinstance(resources, list) or not all(isinstance(item, Mapping) for item in resources):
        raise HTTPException(status_code=400, detail="resources 必须是对象数组")
    args = body.get("args")
    if args is not None and not isinstance(args, Mapping):
        raise HTTPException(status_code=400, detail="args 必须是对象")
    decision = remote_access.decide(
        principal=principal, action=action, resources=resources, args=args
    )
    return {
        "principal": principal.as_dict(),
        "action": action,
        "decision": {"kind": decision.kind, "reason": decision.reason},
    }


# ---------------------------------------------------------------------------
# Snapshot stream (equivalent to DSH follow)
# ---------------------------------------------------------------------------


async def _watch_disconnect(websocket: WebSocket, disconnected: asyncio.Event) -> None:
    with suppress(Exception):
        while True:
            await websocket.receive_text()
    disconnected.set()


def _accepted_subprotocol(websocket: WebSocket) -> str | None:
    return "atlas" if "atlas" in list(websocket.scope.get("subprotocols") or ()) else None


@router.websocket("/ws/remote/access")
async def ws_remote_access(websocket: WebSocket) -> None:
    principal = _principal_for(websocket)
    if principal is None:
        await websocket.close(code=1008, reason="untrusted remote credential")
        return
    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))
    cancel = asyncio.Event()
    watcher = asyncio.create_task(_watch_disconnect(websocket, cancel))
    try:
        async for frame in remote_access.follow(principal, cancel):
            await websocket.send_json(frame)
            if frame.get("type") == "deny" and frame.get("reason") == "revoked":
                await websocket.close(code=4403, reason="remote token revoked")
                break
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError, ValueError, TypeError, KeyError):
        log.debug("remote access snapshot stream closed")
    finally:
        cancel.set()
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


# ---------------------------------------------------------------------------
# Filtered event stream
# ---------------------------------------------------------------------------


@dataclass(eq=False, slots=True)
class _EventSubscriber:
    principal: Principal
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[dict[str, Any]]


_EVENT_LOCK = threading.Lock()
_EVENT_SUBSCRIBERS: set[_EventSubscriber] = set()


def _queue_frame(subscriber: _EventSubscriber, frame: dict[str, Any]) -> None:
    try:
        subscriber.queue.put_nowait(frame)
    except asyncio.QueueFull:
        log.debug("remote access event queue full; frame dropped")


def _event_resources(resources: Iterable[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    normalized = [remote_access.normalize_resource(item) for item in (resources or ())]
    return normalized or [{"kind": remote_access.GLOBAL_KIND}]


def publish_remote_event(
    event: str,
    data: Mapping[str, Any] | None = None,
    resources: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, int]:
    """Forward one event to every peer whose policy allows it.

    This is the fan-out seam for a future runtime producer. The event action is
    ``event:<name>`` and the event's resources must be named by the publisher
    (normally the ``session`` resource a run belongs to). Unauthorized
    subscribers never receive the frame; a revoked session receives one
    terminal ``deny`` frame instead.
    """

    action = f"event:{event}"
    resource_list = _event_resources(resources)
    # HPACK-38: a remote subscriber is an external reader; scrub every payload
    # recursively before the frame is queued for any of them.
    from atlas.security.redaction import redact_structured

    redacted = redact_structured(dict(data or {}))
    target_event = str(event)
    frame: dict[str, Any] = {
        "type": "event",
        "event": target_event,
        "data": redacted,
    }
    # Mobile replay keeps its own bounded, sequence-numbered tail per
    # conversation. Desktop's continuous /ws/chat stream never waits for this
    # buffer; it is additive only.
    replay_frames: dict[str, dict[str, Any]] = {}
    for resource in resource_list:
        if resource.get("kind") != "session":
            continue
        conversation_id = str(resource.get("id") or "")
        if not conversation_id:
            continue
        try:
            replay_frames[conversation_id] = remote_access.replay_append(
                conversation_id, target_event, redacted,
            )
        except (ValueError, TypeError, OSError, RuntimeError):
            log.debug("remote replay buffer append failed", event=target_event)
    with _EVENT_LOCK:
        subscribers = tuple(_EVENT_SUBSCRIBERS)
    delivered = dropped = revoked = 0
    for subscriber in subscribers:
        if (
            subscriber.principal.kind == remote_access.REMOTE_KIND
            and remote_access.session_principal(subscriber.principal.id) is None
        ):
            revoked += 1
            denied = {"type": "deny", "code": "remote-access/denied", "reason": "revoked"}
            with suppress(RuntimeError):
                subscriber.loop.call_soon_threadsafe(_queue_frame, subscriber, denied)
            continue
        try:
            decision = remote_access.decide(
                principal=subscriber.principal,
                action=action,
                resources=resource_list,
            )
        except (TypeError, ValueError):
            decision = remote_access.POLICY_FAILED_DECISION
        if decision.kind != "allow":
            dropped += 1
            continue
        outgoing = frame
        for resource in resource_list:
            if resource.get("kind") != "session":
                continue
            candidate = replay_frames.get(str(resource.get("id") or ""))
            if candidate is not None:
                outgoing = candidate
                break
        try:
            subscriber.loop.call_soon_threadsafe(_queue_frame, subscriber, outgoing)
        except RuntimeError:  # subscriber loop closed
            continue
        delivered += 1
    return {
        "subscribers": len(subscribers),
        "delivered": delivered,
        "dropped": dropped,
        "revoked": revoked,
        "buffered": len(replay_frames),
    }


@router.websocket("/ws/remote/events")
async def ws_remote_events(websocket: WebSocket) -> None:
    principal = _principal_for(websocket)
    if principal is None:
        await websocket.close(code=1008, reason="untrusted remote credential")
        return
    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))
    subscriber = _EventSubscriber(principal, asyncio.get_running_loop(), asyncio.Queue(maxsize=256))
    with _EVENT_LOCK:
        _EVENT_SUBSCRIBERS.add(subscriber)
    disconnected = asyncio.Event()
    watcher = asyncio.create_task(_watch_disconnect(websocket, disconnected))
    try:
        await websocket.send_json({"type": "subscribed", "principal": principal.as_dict()})
        while not disconnected.is_set():
            get_task = asyncio.create_task(subscriber.queue.get())
            stop_task = asyncio.create_task(disconnected.wait())
            try:
                await asyncio.wait(
                    (get_task, stop_task), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for task in (get_task, stop_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(get_task, stop_task, return_exceptions=True)
            if disconnected.is_set():
                break
            frame = get_task.result()
            await websocket.send_json(frame)
            if frame.get("type") == "deny" and frame.get("reason") == "revoked":
                await websocket.close(code=4403, reason="remote token revoked")
                break
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError, ValueError, TypeError, KeyError):
        log.debug("remote access event stream closed")
    finally:
        with _EVENT_LOCK:
            _EVENT_SUBSCRIBERS.discard(subscriber)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


# ---------------------------------------------------------------------------
# Replayable mobile event stream (distinct from desktop continuous /ws/chat)
# ---------------------------------------------------------------------------


@router.websocket("/ws/remote/replay")
async def ws_remote_replay(
    websocket: WebSocket,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> None:
    """One-conversation replayable stream for the mobile page.

    The client sends ``{"type": "resume", "conversation_id": "...",
    "after_sequence": N, "watermark": W}`` and receives either a ``replay``
    page of missed sequence-numbered events or a ``snapshot`` (with the stored
    transcript when available) when the gap is older than the bounded tail.
    Live events follow with monotonically increasing ``sequence`` values; the
    client drops anything at or below its watermark.
    """

    principal = _principal_for(websocket)
    if principal is None:
        await websocket.close(code=1008, reason="untrusted remote credential")
        return
    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))

    outbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(512)
    send_lock = asyncio.Lock()
    state: dict[str, Any] = {
        "follower": None,
        "conversation_id": None,
        "watermark": 0,
        "wake": asyncio.Event(),
    }
    disconnected = asyncio.Event()

    async def send(frame: dict[str, Any]) -> None:
        try:
            outbox.put_nowait(frame)
        except asyncio.QueueFull:
            log.debug("remote replay outbox full; frame dropped")

    async def send_direct(frame: dict[str, Any]) -> None:
        async with send_lock:
            with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
                await websocket.send_json(frame)

    async def writer() -> None:
        while True:
            frame = await outbox.get()
            if frame is None:
                return
            async with send_lock:
                try:
                    await websocket.send_json(frame)
                except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
                    return

    async def resume(data: Mapping[str, Any], *, force_snapshot: bool = False) -> bool:
        conversation_id = str(data.get("conversation_id") or "").strip()
        if not conversation_id or len(conversation_id) > 256:
            await send({"type": "protocol.error", "error": "resume needs a conversation_id"})
            return True
        if (
            principal.kind == remote_access.REMOTE_KIND
            and remote_access.session_principal(principal.id) is None
        ):
            await send_direct({
                "type": "deny",
                "code": "remote-access/denied",
                "action": "remote/replay",
                "reason": "revoked",
                "conversation_id": conversation_id,
            })
            await websocket.close(code=4403, reason="remote token revoked")
            return False
        decision = remote_access.decide(
            principal=principal,
            action="conversations/read",
            resources=[{"kind": "session", "id": conversation_id}],
        )
        if decision.kind != "allow":
            await send_direct({
                "type": "deny",
                "code": "remote-access/denied",
                "action": "remote/replay",
                "reason": decision.reason or "no-allow",
                "conversation_id": conversation_id,
            })
            await websocket.close(code=4403, reason="remote replay denied")
            return False
        try:
            after = max(0, int(data.get("after_sequence", 0) or 0))
        except (TypeError, ValueError):
            after = 0
        raw_watermark = data.get("watermark")
        try:
            watermark = None if raw_watermark is None else max(0, int(raw_watermark))
        except (TypeError, ValueError):
            watermark = None
        # Subscribe before reading the tail: an event appended during the
        # snapshot is then either in the answer or in the follower queue, and
        # the sequence/watermark check removes the duplicate. The response is
        # queued before the new follower is made current, so a live frame can
        # never overtake the snapshot/replay on the wire.
        follower = remote_access.subscribe_replay(conversation_id)
        if force_snapshot:
            result = remote_access.replay_snapshot(conversation_id, limit=200)
        else:
            result = remote_access.replay_resume(
                conversation_id,
                after_sequence=after,
                watermark=watermark,
                limit=200,
            )
        if result.get("type") == "snapshot":
            messages = await _session_snapshot_messages(services, conversation_id)
            if messages is not None:
                result["messages"] = messages
        result["principal"] = principal.as_dict()
        await send(result)
        previous = state.get("follower")
        state["follower"] = follower
        state["conversation_id"] = conversation_id
        state["watermark"] = int(result.get("watermark") or 0)
        state["wake"].set()
        if previous is not None:
            previous.close()
        return True

    async def reader() -> None:
        try:
            while True:
                raw = await websocket.receive_text()
                if len(raw.encode("utf-8", "replace")) > 64 * 1024:
                    await send({"type": "protocol.error", "error": "frame too large"})
                    continue
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    await send({"type": "protocol.error", "error": "frame is not valid JSON"})
                    continue
                if not isinstance(data, Mapping):
                    await send({"type": "protocol.error", "error": "frame must be an object"})
                    continue
                kind = str(data.get("type") or "")
                if kind in {"resume", "subscribe", "gap"}:
                    if not await resume(data):
                        return
                elif kind == "snapshot":
                    if not await resume(data, force_snapshot=True):
                        return
                elif kind == "ping":
                    await send({"type": "pong", "t": data.get("t")})
                elif kind == "unsubscribe":
                    follower = state.get("follower")
                    if follower is not None:
                        follower.close()
                    state["follower"] = None
                    state["conversation_id"] = None
                    state["watermark"] = 0
                else:
                    await send({
                        "type": "protocol.error",
                        "error": f"unsupported replay frame {kind!r}",
                    })
        except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
            log.debug("remote replay reader closed")
        finally:
            disconnected.set()
            wake = state.get("wake")
            if isinstance(wake, asyncio.Event):
                wake.set()

    async def next_live(timeout: float) -> tuple[str, dict[str, Any] | None]:
        follower = state.get("follower")
        if follower is None:
            try:
                await asyncio.wait_for(state["wake"].wait(), timeout)
            except TimeoutError:
                return ("timeout", None)
            state["wake"].clear()
            return ("wake", None)
        get_task = asyncio.create_task(follower.get())
        wake_task = asyncio.create_task(state["wake"].wait())
        stop_task = asyncio.create_task(disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                (get_task, wake_task, stop_task),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (get_task, wake_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(get_task, wake_task, stop_task, return_exceptions=True)
        if stop_task in done:
            return ("stop", None)
        if wake_task in done:
            state["wake"].clear()
            return ("wake", None)
        if get_task in done:
            return ("frame", get_task.result())
        return ("timeout", None)

    writer_task = asyncio.create_task(writer())
    reader_task = asyncio.create_task(reader())
    try:
        while not disconnected.is_set():
            kind, frame = await next_live(15.0)
            if kind == "stop":
                break
            if kind == "wake":
                continue
            if kind == "timeout":
                await send({"type": "heartbeat", "ts": int(time.time() * 1000)})
                continue
            if frame is None:
                continue
            sequence = int(frame.get("sequence") or 0)
            if sequence and sequence <= int(state.get("watermark") or 0):
                continue
            if sequence:
                state["watermark"] = max(int(state.get("watermark") or 0), sequence)
            await send(frame)
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
        log.debug("remote replay stream closed")
    finally:
        disconnected.set()
        follower = state.get("follower")
        if follower is not None:
            follower.close()
        with suppress(asyncio.QueueFull):
            outbox.put_nowait(None)
        reader_task.cancel()
        writer_task.cancel()
        await asyncio.gather(reader_task, writer_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Limited-token surface guard
# ---------------------------------------------------------------------------


def _limited_surface_allowed(path: str) -> bool:
    """The only paths a non-owner bearer may reach.

    Everything a limited mobile peer needs is under the remote routes, whose
    handlers decide per action/resource. The relay is reachable because it
    performs its own PairingStore credential/challenge check before accepting a
    socket; a limited token alone can never join a relay channel. All other
    backend APIs and the chat WebSocket stay closed: a limited token must not
    be a full API bearer.
    """

    return (
        path == "/remote"
        or path == "/api/remote"
        or path.startswith("/api/remote/")
        or path.startswith("/ws/remote/")
        or path.startswith("/ws/relay/")
    )


class RemoteAccessSurfaceGuard:
    """ASGI middleware closing the non-remote surface to limited tokens.

    Mount this *inside* :class:`atlas.origin_guard.OriginGuard` (added before it
    in ``create_app``) so origin verification still runs first. The owner token
    and token-less loopback callers pass through unchanged.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Mapping[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope.get("type") == "http" and str(scope.get("method", "")).upper() == "OPTIONS":
            await self.app(scope, receive, send)
            return
        token = _token_from_scope(scope)
        if token is None:
            await self.app(scope, receive, send)
            return
        principal = remote_access.principal_for_token(token)
        if principal is None:
            if scope.get("type") == "websocket":
                await receive()
                await send({
                    "type": "websocket.close",
                    "code": 1008,
                    "reason": "remote credential rejected",
                })
                return
            response = JSONResponse(
                {
                    "detail": {
                        "code": "remote-access/denied",
                        "action": "remoteAccess/surface",
                        "reason": "unauthenticated",
                    }
                },
                status_code=401,
            )
            await response(scope, receive, send)
            return
        path = str(scope.get("path", ""))
        # Mobile/replay bearers can retain the historical owner principal, but
        # must never use replayed API calls to reach local source configuration.
        if remote_access.is_remote_session_token(token) and "source-settings" in path.casefold():
            response = JSONResponse(
                {"detail": {"code": "remote-access/denied", "action": "source-settings",
                            "reason": "mobile-sensitive-surface"}},
                status_code=403,
            )
            await response(scope, receive, send)
            return
        if principal.kind == "owner":
            await self.app(scope, receive, send)
            return
        if _limited_surface_allowed(path):
            await self.app(scope, receive, send)
            return
        if scope.get("type") == "websocket":
            await receive()
            await send({
                "type": "websocket.close",
                "code": 1008,
                "reason": "remote-access denied",
            })
            return
        response = JSONResponse(
            {
                "detail": {
                    "code": "remote-access/denied",
                    "action": "remoteAccess/surface",
                    "reason": "limited-token-surface",
                }
            },
            status_code=403,
        )
        await response(scope, receive, send)


_MOBILE_HTML = r'''<!doctype html><html lang="zh-CN"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#111827"><title>Atlas Remote</title><style>
*{box-sizing:border-box}body{margin:0;background:#10141c;color:#e5e7eb;font:16px system-ui,-apple-system,sans-serif}main{max-width:680px;margin:auto;padding:18px 14px 36px}.top{display:flex;align-items:center;justify-content:space-between}h1{font-size:22px;margin:5px 0}button,input,textarea{font:inherit;border-radius:10px;border:1px solid #374151;background:#1d2430;color:#f9fafb;padding:11px}button{cursor:pointer;background:#315fe8;border:0;margin:3px}button.secondary{background:#293241}button.danger{background:#8b3040}.muted{color:#9ca3af;font-size:13px}.card{background:#181e28;border:1px solid #293241;border-radius:14px;padding:14px;margin:12px 0}.row{display:flex;gap:8px;align-items:center}.row input{flex:1;min-width:0}.items{display:grid;gap:8px}.task{display:flex;justify-content:space-between;gap:10px;text-align:left;width:100%;background:#1d2430;border:1px solid #293241}.task small{display:block;color:#9ca3af}.detail{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}.message{padding:9px 0;border-bottom:1px solid #293241}.message b{color:#8fb0ff}.approval{border:1px solid #a06a27;background:#312719}.err{color:#ff9b9b}.hidden{display:none}textarea{width:100%;min-height:80px}.foot{padding-bottom:env(safe-area-inset-bottom)}
</style><main><header class="top"><h1>Atlas · Remote</h1><button id="reload" class="secondary">刷新</button></header><div id="status" class="muted">正在连接本机 Atlas…</div><div id="error" class="err"></div><section id="listView"><div class="card"><div class="items" id="tasks"></div></div><div class="card" id="createCard"><h3>新建任务</h3><input id="title" placeholder="任务名称" style="width:100%"><textarea id="prompt" placeholder="要继续处理的内容"></textarea><button id="create">开始任务</button></div></section><section id="detailView" class="hidden"><button id="back" class="secondary">← 所有任务</button><div class="card"><h2 id="taskTitle"></h2><div id="controls"></div><div id="transcript"></div></div><div id="approval"></div><div class="card" id="replyCard"><textarea id="reply" placeholder="继续对话"></textarea><button id="send">发送到此会话</button></div></section></main><script>
const token=location.hash.slice(1)||sessionStorage.getItem('atlas.remote.token')||'';if(token)sessionStorage.setItem('atlas.remote.token',token);history.replaceState(null,'',location.pathname);const auth={'X-Atlas-Api-Token':token};let ws=null,current=null,items=[],access={type:'baseline',owner:false,grants:[]},accessWs=null,replayWs=null,replayCid=null,replayRetry=0,replayTimer=0,gapPending=false;const $=id=>document.getElementById(id);function wmKey(id){return'atlas.remote.watermark.'+id}function getWm(id){return Number(sessionStorage.getItem(wmKey(id))||0)}function setWm(id,seq,force){seq=Number(seq||0);if(force||seq>getWm(id))sessionStorage.setItem(wmKey(id),String(seq))}function err(e){$('error').textContent=String(e.message||e);$('status').textContent='连接失败 · 可点“刷新”重试'}async function api(path,opt={}){const r=await fetch(path,{...opt,headers:{...auth,'Content-Type':'application/json',...(opt.headers||{})}});if(!r.ok)throw Error((await r.json().catch(()=>({}))).detail||`HTTP ${r.status}`);return r.json()}function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}function allowed(kind,id,action){if(access.owner)return true;return (access.grants||[]).some(g=>(g.resource||{}).kind===kind&&((g.resource||{}).id===id||((g.resource||{}).id===undefined&&id===undefined))&&(g.actions||[]).indexOf(action)>=0)}function whenAccess(kind,id,action,mount,unmount){const ok=allowed(kind,id,action);if(ok)mount();else if(unmount)unmount();return ok}function applyAccess(){const create=$('createCard');whenAccess('global',undefined,'conversations/create',()=>create.classList.remove('hidden'),()=>create.classList.add('hidden'));const reply=$('replyCard');whenAccess('session',current&&current.id,'runs/start',()=>reply.classList.remove('hidden'),()=>reply.classList.add('hidden'));if(current)controls()}function connectAccess(){if(!token)return;if(accessWs)accessWs.close();const proto=location.protocol==='https:'?'wss:':'ws:';accessWs=new WebSocket(`${proto}//${location.host}/ws/remote/access`,['atlas',token]);accessWs.onmessage=e=>{let f;try{f=JSON.parse(e.data)}catch{return}if(f.type==='baseline'){access=f}else if(f.type==='upsert'){access.grants=(access.grants||[]).filter(g=>!((g.resource||{}).kind===f.grant.resource.kind&&(g.resource||{}).id===f.grant.resource.id));access.grants.push(f.grant)}else if(f.type==='remove'){access.grants=(access.grants||[]).filter(g=>!((g.resource||{}).kind===f.resource.kind&&(g.resource||{}).id===f.resource.id))}else if(f.type==='deny'){err(Error('远程访问凭据已被撤销'));applyAccess();if(ws)ws.close();replayCid=null;if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}return}applyAccess()};accessWs.onerror=()=>{err(Error('访问快照连接中断'))}}async function loadAccess(){if(!token)return;try{access=await api('/api/remote/access/snapshot');applyAccess();connectAccess();if(current)connect()}catch(e){err(e)}}async function refresh(){try{items=await api('/api/remote/tasks');$('tasks').innerHTML=items.map(x=>`<button class="task" data-id="${esc(x.id)}"><span>${esc(x.title)}<small>${esc(x.workspace)} · ${esc(x.preview)}</small></span><small>${esc(x.status)}${x.waiting_for?' · 等待'+esc(x.waiting_for):''}</small></button>`).join('')||'<p class="muted">还没有会话任务。可在下方创建。</p>';document.querySelectorAll('.task').forEach(b=>b.onclick=()=>open(b.dataset.id));$('status').textContent='已连接 · '+items.length+' 个会话';$('error').textContent=''}catch(e){err(e)}}async function open(id){current=items.find(x=>x.id===id)||{id,title:id};$('listView').classList.add('hidden');$('detailView').classList.remove('hidden');$('taskTitle').textContent=current.title;await messages();applyAccess();controls();connectReplay(true);connect()}function renderMessages(ms){$('transcript').innerHTML=(ms||[]).map(m=>`<div class="message"><b>${esc(m.role)}</b><div class="detail">${esc(m.content)}</div></div>`).join('');$('transcript').scrollTop=$('transcript').scrollHeight}async function messages(){try{renderMessages(await api(`/api/remote/conversations/${encodeURIComponent(current.id)}/messages?limit=100`))}catch(e){err(e)}}function controls(){if(current&&!(access.owner||allowed('session',current.id,'runs/control'))){$('controls').innerHTML='';return}const run=items.find(x=>x.id===current.id);$('controls').innerHTML=run&&run.run_id?`<span class="muted">状态：${esc(run.status)}</span> <button class="secondary" id="pause">暂停 / 继续</button> <button class="danger" id="cancel">停止</button>`:'';if($('pause'))$('pause').onclick=()=>wsSend({type:run.status==='paused'?'run.resume':'run.pause',run_id:run.run_id});if($('cancel'))$('cancel').onclick=()=>wsSend({type:'run.cancel',run_id:run.run_id})}function replayApply(x,replaying){if(!current)return;const cid=x.conversation_id||current.id;if(cid!==current.id)return;const seq=Number(x.sequence||0);if(seq&&seq<=getWm(cid))return;if(seq&&!replaying&&seq>getWm(cid)+1){requestGap();return}if(x.event==='approval.required')approval(x);if(x.event==='approval.responded')$('approval').innerHTML='';if(x.event==='message.delta')$('transcript').insertAdjacentHTML('beforeend',`<div class="message"><b>assistant</b><div class="detail">${esc(x.data?.content||'')}</div></div>`);if(['run.completed','run.failed','run.cancelled','run.paused','run.resumed','run.started'].includes(x.event)){void refresh();void messages()}if(seq)setWm(cid,seq)}function requestGap(){if(gapPending)return;gapPending=true;replayResume()}function replayResume(){if(!replayWs||replayWs.readyState!==1||!current)return;replayWs.send(JSON.stringify({type:'resume',conversation_id:current.id,after_sequence:getWm(current.id),watermark:getWm(current.id)}))}function connectReplay(initial){if(!token||!current)return;replayCid=current.id;if(replayTimer){clearTimeout(replayTimer);replayTimer=0}if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}const proto=location.protocol==='https:'?'wss:':'ws:';replayWs=new WebSocket(`${proto}//${location.host}/ws/remote/replay`,['atlas',token]);replayWs.onopen=()=>{replayRetry=0;gapPending=false;if(initial)replayWs.send(JSON.stringify({type:'snapshot',conversation_id:current.id}));else replayResume()};replayWs.onmessage=e=>{let f;try{f=JSON.parse(e.data)}catch{return}const cid=f.conversation_id||replayCid;if(!current||cid!==current.id)return;if(f.type==='snapshot'){setWm(cid,f.watermark||0,true);gapPending=false;if(Array.isArray(f.messages))renderMessages(f.messages);else void messages()}else if(f.type==='replay'){const evs=f.events||[];for(const ev of evs)replayApply(ev,true);const last=evs.length?Number(evs[evs.length-1].sequence):Number(f.next_sequence||getWm(cid));if(last>getWm(cid))setWm(cid,last);gapPending=false;if(f.has_more)requestGap()}else if(f.type==='event'){replayApply(f,false)}else if(f.type==='deny'){err(Error('远程事件流凭据已被撤销'));replayCid=null;if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}}else if(f.type==='protocol.error'){err(Error(f.error||'远程事件流协议错误'))}};replayWs.onclose=()=>{if(replayCid&&current&&current.id===replayCid&&token){const wait=Math.min(15000,1000*Math.pow(2,Math.min(replayRetry++,4)));replayTimer=setTimeout(()=>{if(current&&current.id===replayCid)connectReplay()},wait)}};replayWs.onerror=()=>{}}function connect(){if(!(access.owner||(current&&allowed('session',current.id,'runs/start'))))return;if(ws)ws.close();const proto=location.protocol==='https:'?'wss:':'ws:';ws=new WebSocket(`${proto}//${location.host}/ws/chat`,['atlas',token]);ws.onopen=()=>{if(current.run_id)wsSend({type:'resume',run_id:current.run_id,after_sequence:0})};ws.onmessage=e=>{let x;try{x=JSON.parse(e.data)}catch{return}if(x.event==='approval.required')approval(x);if(x.event==='approval.responded')$('approval').innerHTML='';if(['run.completed','run.failed','run.cancelled','run.paused','run.resumed','run.started'].includes(x.event)){void refresh();void messages()}};ws.onerror=()=>{$('status').textContent='实时连接中断 · 刷新重试'}}function wsSend(x){if(ws&&ws.readyState===1)ws.send(JSON.stringify(x));else err(Error('实时连接尚未建立'))}function approval(x){const d=x.data||{};$('approval').innerHTML=`<div class="card approval"><b>等待操作审批</b><p>${esc(d.description||d.tool||'此操作需要确认')}</p><button id="allow">允许一次</button><button class="danger" id="deny">拒绝</button></div>`;$('allow').onclick=()=>wsSend({type:'approval.response',event_id:d.approval_id||d.event_id,choice:'allow_once'});$('deny').onclick=()=>wsSend({type:'approval.response',event_id:d.approval_id||d.event_id,choice:'deny'})}$('reload').onclick=()=>void refresh();$('back').onclick=()=>{$('detailView').classList.add('hidden');$('listView').classList.remove('hidden');if(ws)ws.close();replayCid=null;if(replayTimer){clearTimeout(replayTimer);replayTimer=0}if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}void refresh()};$('create').onclick=async()=>{try{const title=$('title').value.trim()||'手机任务',content=$('prompt').value.trim();if(!content)throw Error('请输入任务内容');const c=await api('/api/remote/conversations',{method:'POST',body:JSON.stringify({title})});current={id:c.id,title:c.title};await refresh();open(c.id);ws.addEventListener('open',()=>wsSend({type:'run.start',run_id:crypto.randomUUID(),conversation_id:c.id,content}),{once:true})}catch(e){err(e)}};$('send').onclick=()=>{const content=$('reply').value.trim();if(!content||!current)return;const run=items.find(x=>x.id===current.id);if(run&&run.status==='running')wsSend({type:'run.steer',run_id:run.run_id,content});else wsSend({type:'run.start',run_id:crypto.randomUUID(),conversation_id:current.id,content});$('reply').value=''};if(!token){$('status').textContent='缺少临时会话凭据';$('error').textContent='请从桌面或 atlas remote start 重新打开二维码链接'}else{void loadAccess();void refresh();}
</script></html>'''
