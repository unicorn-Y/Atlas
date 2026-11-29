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
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import HTMLResponse
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from atlas import remote_access
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.relay import router as relay_router
from atlas.remote import attachments as remote_attachments
from atlas.remote import connections as remote_connections
from atlas.remote import delivery as remote_delivery
from atlas.remote import local_host as remote_local_host
from atlas.remote import pairing as remote_pairing
from atlas.remote import pairing_wizard as remote_pairing_wizard
from atlas.remote import prompt_attachments as remote_prompt_attachments
from atlas.remote import shared_files as remote_shared_files
from atlas.remote import source_server as remote_source_server
from atlas.remote import task_view as remote_task_view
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
# Live connection registry helpers
# ---------------------------------------------------------------------------


def _scope_query(scope: Mapping[str, Any]) -> dict[str, str]:
    from urllib.parse import parse_qs

    raw = scope.get("query_string", b"")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    values = parse_qs(str(raw), keep_blank_values=False)
    return {key: items[-1] for key, items in values.items() if items}


def _connection_metadata(connection: Request | WebSocket) -> dict[str, Any]:
    """Everything the owner's connection list shows for one live consumer."""

    headers = Headers(scope=connection.scope)
    query = _scope_query(connection.scope)
    token = _token_from_scope(connection.scope)
    principal = _principal_for(connection)
    session_id = remote_access.session_id_for_token(token) if token else None
    role = (
        remote_connections.ROLE_DESKTOP
        if principal is not None and principal.kind == "owner" and session_id is None
        else remote_connections.ROLE_MOBILE
    )
    client = getattr(connection, "client", None)
    address = str(getattr(client, "host", "") or "")
    port = getattr(client, "port", None)
    if not address:
        pair = connection.scope.get("client")
        if isinstance(pair, (tuple, list)) and pair:
            address = str(pair[0] or "")
            port = pair[1] if len(pair) > 1 else None
    return {
        "session_id": session_id,
        "role": role,
        "transport": remote_connections.TRANSPORT_WEBSOCKET,
        "address": address,
        "port": port,
        "device_id": query.get("device_id") or headers.get("x-atlas-device-id"),
        "user_agent": headers.get("user-agent"),
    }


def register_connection(connection: Request | WebSocket) -> remote_connections.Connection | None:
    """Register one live WS consumer; ``None`` for an unauthenticated socket."""

    metadata = _connection_metadata(connection)
    return remote_connections.registry.register(**metadata)


async def _watch_connection_revocation(
    websocket: WebSocket,
    handle: remote_connections.Connection | None,
    disconnected: asyncio.Event,
) -> None:
    """Close one socket when the owner disconnects exactly this connection."""

    if handle is None:
        return
    await handle.wait_revoked()
    with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
        await websocket.close(code=4404, reason="remote connection revoked")
    disconnected.set()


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
            client_mode=str(body.get("client_mode") or "mobile-replayable"),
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
        "client_mode": grant["client_mode"],
        "generation": grant["generation"],
        "created_at": grant["created_at"],
        "label": grant.get("label"),
    }


@router.get("/api/remote/status")
async def remote_status(request: Request) -> dict[str, Any]:
    _require_owner(request, "remote/status")
    status = remote_access_status()
    counts = remote_connections.registry.counts_by_session()
    status["active_connections"] = sum(counts.values())
    status["connections_by_session"] = counts
    status["connections"] = remote_connections.registry.list()
    return {**status, "host": local_network_address()}


@router.get("/api/remote/connections")
async def remote_connections_list(request: Request) -> dict[str, Any]:
    """Owner view: live sockets with address, role, start time and device id."""

    _require_owner(request, "remote/connections")
    sessions = {row["session_id"]: row for row in remote_access.list_remote_sessions()}
    rows: list[dict[str, Any]] = []
    for item in remote_connections.registry.list():
        session = sessions.get(str(item.get("session_id") or ""))
        rows.append({
            **item,
            "session_label": (session or {}).get("label"),
            "principal_kind": ((session or {}).get("principal") or {}).get("kind"),
            "client_mode": (session or {}).get("client_mode"),
            "generation": (session or {}).get("generation"),
            "expires_at": (session or {}).get("expires_at"),
        })
    return {
        "connections": rows,
        "sessions": list(sessions.values()),
        "host": local_network_address(),
    }


@router.post("/api/remote/connections/{connection_id}/disconnect")
async def disconnect_remote_connection(request: Request, connection_id: str) -> dict[str, Any]:
    """Disconnect exactly one live connection without revoking its session."""

    _require_owner(request, "remote/connection-disconnect")
    if not remote_connections.registry.revoke(connection_id):
        raise HTTPException(status_code=404, detail="连接不存在或已断开")
    return {"disconnected": True, "connection_id": connection_id}


@router.delete("/api/remote/connections/{connection_id}")
async def disconnect_remote_connection_rest(request: Request, connection_id: str) -> dict[str, Any]:
    """REST-style alias for the per-connection disconnect action."""

    return await disconnect_remote_connection(request, connection_id)


# ---------------------------------------------------------------------------
# Local desktop host registration (window-scoped host process analogue)
# ---------------------------------------------------------------------------


@router.post("/api/remote/hosts/register")
async def register_local_host(
    request: Request, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Register/reattach one desktop window's local host.

    The renderer reload path calls this with the previous ``host_id``: an
    online host is re-attached at the same generation, a dropped one reconnects
    as the next generation and receives its missed event tail.
    """

    _require_owner(request, "remote/hosts")
    body = req or {}
    try:
        return remote_local_host.registry.register(
            str(body.get("window_id") or body.get("windowId") or ""),
            label=str(body.get("label") or ""),
            pid=body.get("pid", 0),
            workspace=str(body.get("workspace") or ""),
            capabilities=body.get("capabilities"),
            client_mode=str(body.get("client_mode") or "desktop-continuous"),
            host_id=str(body.get("host_id") or body.get("hostId") or "") or None,
        )
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/remote/hosts")
async def list_local_hosts(
    request: Request,
    include_offline: bool = Query(True),
) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    return {
        "hosts": remote_local_host.registry.list(include_offline=include_offline),
        "heartbeat_interval": remote_local_host.HOST_HEARTBEAT_INTERVAL,
        "heartbeat_timeout": remote_local_host.HOST_HEARTBEAT_TIMEOUT,
    }


@router.post("/api/remote/hosts/{host_id}/heartbeat")
async def heartbeat_local_host(
    request: Request, host_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    body = req or {}
    try:
        return remote_local_host.registry.heartbeat(
            host_id,
            subscriptions=body.get("subscriptions"),
            activity=body.get("activity"),
        )
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/remote/hosts/{host_id}/disconnect")
async def disconnect_local_host(
    request: Request, host_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    try:
        host = remote_local_host.registry.disconnect(
            host_id, reason=str((req or {}).get("reason") or ""),
        )
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"disconnected": True, "host": host}


@router.delete("/api/remote/hosts/{host_id}")
async def remove_local_host(request: Request, host_id: str) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    if not remote_local_host.registry.remove(host_id):
        raise HTTPException(status_code=404, detail="host 不存在")
    return {"removed": True, "host_id": host_id}


@router.post("/api/remote/hosts/{host_id}/subscribe")
async def subscribe_local_host(
    request: Request, host_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Install/refresh the host's continuous subscription and answer its gap."""

    _require_owner(request, "remote/hosts")
    body = req or {}
    try:
        return remote_local_host.registry.subscribe(
            host_id,
            topics=body.get("topics"),
            after_sequence=body.get("after_sequence", body.get("afterSequence", 0)),
        )
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/remote/hosts/{host_id}/events")
async def local_host_events(
    request: Request,
    host_id: str,
    after_sequence: int = Query(0, ge=0),
    limit: int = Query(60, ge=1, le=512),
    topics: str | None = Query(None),
) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    try:
        return remote_local_host.registry.resume(
            host_id,
            after_sequence=after_sequence,
            topics=[item for item in str(topics or "").split(",") if item] or None,
            limit=limit,
        )
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/remote/hosts/{host_id}/ack")
async def ack_local_host_events(
    request: Request, host_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _require_owner(request, "remote/hosts")
    try:
        return remote_local_host.registry.ack(host_id, (req or {}).get("sequence"))
    except remote_local_host.LocalHostError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
async def stop_remote_access(request: Request, req: dict[str, Any] | None = None) -> dict[str, Any]:
    _require_owner(request, "remote/stop")
    body = req or {}
    connection_id = body.get("connection_id")
    if connection_id is not None:
        if not isinstance(connection_id, str):
            raise HTTPException(status_code=400, detail="connection_id 必须是字符串")
        if not remote_connections.registry.revoke(connection_id):
            raise HTTPException(status_code=404, detail="连接不存在或已断开")
        return {"revoked": 0, "disconnected": 1, "connection_id": connection_id}
    session_id = body.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise HTTPException(status_code=400, detail="session_id 必须是字符串")
    revoked = revoke_remote_session(session_id)
    disconnected = remote_connections.registry.revoke_session(session_id) if session_id else 0
    if session_id:
        leases_revoked = remote_attachments.registry.revoke_session(session_id)
        transfers_cancelled = await asyncio.to_thread(
            remote_prompt_attachments.store.cancel_for_session, session_id,
        )
    else:
        leases_revoked = len(remote_attachments.registry.list())
        remote_attachments.registry.clear()
        transfers_cancelled = await asyncio.to_thread(
            remote_prompt_attachments.store.cancel_all,
        )
    return {
        "revoked": revoked,
        "disconnected": disconnected,
        "attachments_revoked": leases_revoked,
        "transfers_cancelled": transfers_cancelled,
    }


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
        "generation": remote_access.session_generation(session_id),
    }


@router.post("/api/remote/attachments")
async def create_remote_attachment(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Owner-side allocation of one shared host attachment lease."""

    _require_owner(request, "remote/attachments")
    body = req or {}
    workspace = str(body.get("workspace") or "").strip()
    if not workspace:
        raise HTTPException(status_code=400, detail="workspace 不能为空")
    session_id = str(body.get("session_id") or "") or None
    if session_id and remote_access.session_principal(session_id) is None:
        raise HTTPException(status_code=404, detail="远程会话不存在或已过期")
    try:
        lease = remote_attachments.registry.create(
            session_id=session_id,
            workspace=workspace,
            client_mode=body.get("client_mode") or remote_delivery.MOBILE_REPLAYABLE,
            host_kind=body.get("host_kind"),
            remote_session_id=body.get("remote_session_id"),
            generation=body.get("generation", 0),
            capabilities=body.get("capabilities"),
            ttl_seconds=body.get("ttl_seconds", remote_attachments.DEFAULT_TTL_SECONDS),
            host_id=body.get("host_id") or body.get("hostId"),
            host_generation=body.get("host_generation", body.get("hostGeneration")),
        )
    except remote_attachments.AttachmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"attachment": lease.public()}


@router.get("/api/remote/attachments")
async def list_remote_attachments(request: Request) -> dict[str, Any]:
    principal = _principal_or_401(request, "remote/attachments")
    token = _token_from_scope(request.scope)
    token_session = remote_access.session_id_for_token(token) if token else None
    session_filter = (
        None if principal.kind == "owner" and not token_session
        else (principal.id or token_session)
    )
    rows = remote_attachments.registry.list(session_filter)
    return {
        "attachments": rows,
        "selected_attachment_id": remote_attachments.registry.selected(session_filter),
        "delivery_profiles": [
            remote_delivery.delivery_profile(remote_delivery.DESKTOP_CONTINUOUS).as_dict(),
            remote_delivery.delivery_profile(remote_delivery.MOBILE_REPLAYABLE).as_dict(),
        ],
    }


@router.delete("/api/remote/attachments/{attachment_id}")
async def revoke_remote_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
    principal = _principal_or_401(request, "remote/attachments")
    lease = remote_attachments.registry.get(attachment_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    if principal.kind != "owner" and lease.session_id != principal.id:
        raise _denied("remote/attachments", "no-allow")
    remote_attachments.registry.revoke(attachment_id)
    await asyncio.to_thread(
        remote_prompt_attachments.store.cancel_for_attachment, attachment_id,
    )
    return {"revoked": True, "attachment_id": attachment_id}


@router.post("/api/remote/attachments/{attachment_id}/heartbeat")
async def heartbeat_remote_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
    principal = _principal_or_401(request, "remote/attachments")
    lease = remote_attachments.registry.get(attachment_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    if principal.kind != "owner" and lease.session_id != principal.id:
        raise _denied("remote/attachments", "no-allow")
    remote_attachments.registry.touch(attachment_id)
    return {"ok": True, "attachment": lease.public()}


@router.post("/api/remote/attachments/{attachment_id}/select")
async def select_remote_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
    """Dispatch this consumer onto one shared host attachment lease."""

    principal = _principal_or_401(request, "remote/attachments")
    token = _token_from_scope(request.scope)
    token_session = remote_access.session_id_for_token(token) if token else None
    consumer_session = principal.id or token_session
    lease = remote_attachments.registry.select(attachment_id, session_id=consumer_session)
    if lease is None:
        existing = remote_attachments.registry.get(attachment_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
        raise _denied("remote/attachments", "no-allow")
    return {
        "selected": True,
        "attachment_id": lease.attachment_id,
        "attachment": lease.public(),
    }


# ---------------------------------------------------------------------------
# Shared attachment file selection (cross-host, guarded paths)
# ---------------------------------------------------------------------------


@router.get("/api/remote/attachments/{attachment_id}/files")
async def list_remote_attachment_files(
    request: Request,
    attachment_id: str,
    path: str = Query("", max_length=2048),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    """List one directory under the lease's workspace (local or ssh)."""

    lease = _attachment_lease_for_transfer(request, attachment_id, write=False)
    try:
        entries = await remote_shared_files.list_lease_files_async(
            lease, path, limit=limit,
        )
    except remote_shared_files.SharedFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "attachment_id": lease.attachment_id,
        "workspace": lease.scope.workspace,
        "workspace_identity": lease.scope.workspace_identity,
        "path": path,
        "entries": entries,
    }


@router.post("/api/remote/attachments/{attachment_id}/files/select")
async def select_remote_attachment_file(
    request: Request, attachment_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn one selected workspace file into a transfer in the binary loop.

    ``direction=pull`` registers the file now (bytes read from the local disk
    or SFTP); ``direction=push`` registers declared size/SHA-256 so the remote
    side uploads chunks. Path validation happens against the lease root before
    any transfer exists.
    """

    lease = _attachment_lease_for_transfer(request, attachment_id, write=True)
    body = req or {}
    relative = str(body.get("path") or "").strip()
    direction = str(body.get("direction") or "pull").strip().lower()
    if direction not in {"pull", "push"}:
        raise HTTPException(status_code=400, detail="direction 必须是 pull 或 push")
    try:
        if direction == "push":
            from pathlib import PurePosixPath

            if not relative:
                raise HTTPException(status_code=400, detail="path 不能为空")
            name = str(body.get("filename") or PurePosixPath(relative.replace("\\", "/")).name)
            record = await asyncio.to_thread(
                remote_prompt_attachments.store.create,
                lease,
                direction="push",
                filename=name,
                mime=body.get("mime"),
                size=body.get("size"),
                sha256=body.get("sha256"),
                target_path=body.get("target_path") or relative,
                chunk_size=body.get("chunk_size"),
            )
        else:
            if lease.scope.host_type == "local":
                described = remote_shared_files.describe_lease_file(lease, relative)
                record = await asyncio.to_thread(
                    remote_prompt_attachments.store.create,
                    lease,
                    direction="pull",
                    filename=body.get("filename") or described["name"],
                    mime=body.get("mime") or described["mime"],
                    path=relative,
                    size=described["size"],
                    chunk_size=body.get("chunk_size"),
                )
            else:
                described = await remote_shared_files.describe_lease_file_async(
                    lease, relative,
                )
                record = await asyncio.to_thread(
                    remote_prompt_attachments.store.create,
                    lease,
                    direction="pull",
                    filename=body.get("filename") or described["name"],
                    mime=body.get("mime") or described["mime"],
                    data=described["content"],
                    size=described["size"],
                    chunk_size=body.get("chunk_size"),
                )
    except remote_shared_files.SharedFileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    return {"transfer": record.public(), "selected_path": relative}


@router.post("/api/remote/attachments/{attachment_id}/mount")
async def mount_remote_attachment(
    request: Request, attachment_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind/re-bind a lease to a local host generation (cross-host mount)."""

    principal = _principal_or_401(request, "remote/attachments")
    lease = remote_attachments.registry.get(attachment_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    if principal.kind != "owner" and lease.session_id not in (None, principal.id):
        raise _denied("remote/attachments", "no-allow")
    body = req or {}
    try:
        bound = remote_attachments.registry.bind_host(
            attachment_id,
            str(body.get("host_id") or body.get("hostId") or ""),
            generation=body.get("generation", body.get("host_generation", 0)),
        )
    except remote_attachments.AttachmentError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if bound is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    return {"attachment": bound.public()}


# ---------------------------------------------------------------------------
# Remote Source Server directory (owner-registered roots, guarded listing)
# ---------------------------------------------------------------------------


def _source_principals_workspace_keys(principal: Principal, token: str | None) -> list[str]:
    """Workspace keys a limited caller may browse through its attachment leases."""

    session_id = principal.id if principal.kind == remote_access.REMOTE_KIND else (
        remote_access.session_id_for_token(token) if token else None
    )
    keys: list[str] = []
    for lease in remote_attachments.registry.list(session_id):
        key = str(lease.get("workspaceKeyHash") or "")
        if key and key not in keys:
            keys.append(key)
    return keys


def _source_server_or_deny(
    request: Request, server_id: str, *, action: str,
) -> tuple[remote_source_server.SourceServer, Principal]:
    principal = _principal_or_401(request, action)
    server = remote_source_server.registry.get(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="Source Server 不存在")
    token = _token_from_scope(request.scope)
    if not remote_source_server.SourceServerRegistry.accessible_to(
        server,
        principal_kind=principal.kind,
        attachment_workspace_keys=_source_principals_workspace_keys(principal, token),
    ):
        raise _denied(action, "no-allow")
    return server, principal


@router.post("/api/remote/source-servers")
async def register_remote_source_server(
    request: Request, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Owner registers one local/SSH root as a browsable Source Server."""

    _require_owner(request, "remote/source-servers")
    body = req or {}
    try:
        server = await asyncio.to_thread(
            remote_source_server.registry.register,
            str(body.get("label") or ""),
            str(body.get("root") or ""),
            server_id=body.get("server_id") or body.get("serverId"),
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
            probe=body.get("probe", True) is not False,
        )
    except remote_source_server.SourceServerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"server": server}


@router.get("/api/remote/source-servers")
async def list_remote_source_servers(request: Request) -> dict[str, Any]:
    principal = _principal_or_401(request, "remote/source-servers")
    token = _token_from_scope(request.scope)
    keys = _source_principals_workspace_keys(principal, token)
    rows = []
    for row in remote_source_server.registry.list():
        server = remote_source_server.registry.get(str(row["serverId"]))
        if server is None:
            continue
        if not remote_source_server.SourceServerRegistry.accessible_to(
            server, principal_kind=principal.kind, attachment_workspace_keys=keys,
        ):
            continue
        rows.append(row)
    return {"servers": rows, "owner": principal.kind == "owner"}


@router.post("/api/remote/source-servers/{server_id}/probe")
async def probe_remote_source_server(request: Request, server_id: str) -> dict[str, Any]:
    _require_owner(request, "remote/source-servers")
    try:
        return {"server": await asyncio.to_thread(
            remote_source_server.registry.probe, server_id,
        )}
    except remote_source_server.SourceServerError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/remote/source-servers/{server_id}/entries")
async def list_remote_source_entries(
    request: Request,
    server_id: str,
    path: str = Query("", max_length=2048),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    _source_server_or_deny(request, server_id, action="remote/source-servers")
    try:
        return await remote_source_server.registry.list_entries_async(
            server_id, path, limit=limit,
        )
    except remote_source_server.SourceServerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/remote/source-servers/{server_id}/assets")
async def list_remote_source_assets(
    request: Request,
    server_id: str,
    kinds: str | None = Query(None, max_length=200),
    limit: int = Query(200, ge=1, le=500),
) -> dict[str, Any]:
    _source_server_or_deny(request, server_id, action="remote/source-servers")
    try:
        return await asyncio.to_thread(
            remote_source_server.registry.list_assets,
            server_id,
            kinds=[item for item in str(kinds or "").split(",") if item] or None,
            limit=limit,
        )
    except remote_source_server.SourceServerError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/remote/source-servers/{server_id}")
async def remove_remote_source_server(request: Request, server_id: str) -> dict[str, Any]:
    _require_owner(request, "remote/source-servers")
    if not remote_source_server.registry.remove(server_id):
        raise HTTPException(status_code=404, detail="Source Server 不存在")
    return {"removed": True, "server_id": server_id}


# ---------------------------------------------------------------------------
# Prompt attachment binary transfer (chunked, resumable, hash-verified)
# ---------------------------------------------------------------------------


def _attachment_lease_for_transfer(
    connection: Request | WebSocket, attachment_id: str, *, write: bool,
) -> remote_attachments.AttachmentLease:
    """Resolve one lease for a transfer call without inventing a new auth path.

    A token-less loopback caller stays the desktop owner. A remote bearer must
    resolve to a live session whose id is the lease's ``session_id``; a legacy
    owner-principal mobile bearer still has a session record, so it is held to
    the same rule. The lease capability then decides read vs write access.
    """

    principal = _principal_or_401(connection, "remote/attachments")
    token = _token_from_scope(connection.scope)
    token_session = remote_access.session_id_for_token(token) if token else None
    lease = remote_attachments.registry.get(attachment_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    # A lease created with a session_id is private to that session. A lease
    # without one is the owner-shared host channel the pairing wizard hands to
    # a claimed device, so any live remote session (or the desktop owner) may
    # use it — the same rule as ``/select``.
    if token_session is not None and lease.session_id not in (None, token_session):
        raise _denied("remote/attachments", "no-allow")
    if principal.kind != "owner" and lease.session_id not in (None, principal.id):
        raise _denied("remote/attachments", "no-allow")
    capability = "attachments/write" if write else "attachments/read"
    if capability not in lease.capabilities:
        raise _denied("remote/attachments", "capability-not-granted")
    return lease


def _transfer_for_route(attachment_id: str, transfer_id: str) -> Any:
    record = remote_prompt_attachments.store.get(transfer_id)
    if record is None or record.attachment_id != attachment_id:
        raise HTTPException(status_code=404, detail="传输任务不存在")
    return record


def _prompt_transfer_http_error(
    exc: remote_prompt_attachments.PromptAttachmentError,
) -> HTTPException:
    if isinstance(exc, remote_prompt_attachments.PromptTransferNotFoundError):
        status = 404
    elif isinstance(exc, remote_prompt_attachments.PromptTransferForbiddenError):
        status = 403
    elif isinstance(exc, remote_prompt_attachments.PromptTransferConflictError):
        status = 409
    elif isinstance(exc, remote_prompt_attachments.PromptTransferTooLargeError):
        status = 413
    else:
        status = 400
    return HTTPException(status_code=status, detail=str(exc))


@router.post("/api/remote/attachments/{attachment_id}/transfers")
async def register_prompt_attachment_transfer(
    request: Request, attachment_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Register one prompt attachment as a transferable object.

    ``pull`` carries bytes from the host (inline base64/data URL or a path
    inside the lease workspace); ``push`` is metadata-only and accepts uploaded
    chunks from the remote receiver. In both directions the record exposes the
    SHA-256, size, MIME type, filename and source workspace identity.
    """

    lease = _attachment_lease_for_transfer(request, attachment_id, write=True)
    body = req or {}
    encoded = body.get("content_base64")
    if encoded in (None, ""):
        encoded = body.get("data_base64")
    try:
        record = await asyncio.to_thread(
            remote_prompt_attachments.store.create,
            lease,
            direction=body.get("direction") or "pull",
            filename=body.get("filename"),
            mime=body.get("mime"),
            data_url=body.get("data_url"),
            data=(
                remote_prompt_attachments.decode_base64(encoded)
                if encoded not in (None, "")
                else None
            ),
            path=body.get("path"),
            sha256=body.get("sha256"),
            size=body.get("size"),
            target_path=body.get("target_path"),
            chunk_size=body.get("chunk_size"),
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    return {"transfer": record.public()}


@router.get("/api/remote/attachments/{attachment_id}/transfers")
async def list_prompt_attachment_transfers(
    request: Request, attachment_id: str,
) -> dict[str, Any]:
    _attachment_lease_for_transfer(request, attachment_id, write=False)
    rows = await asyncio.to_thread(
        remote_prompt_attachments.store.list, attachment_id,
    )
    return {"attachment_id": attachment_id, "transfers": rows}


@router.get("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}")
async def get_prompt_attachment_transfer(
    request: Request, attachment_id: str, transfer_id: str,
) -> dict[str, Any]:
    _attachment_lease_for_transfer(request, attachment_id, write=False)
    record = await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    return {"transfer": record.public()}


@router.get("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}/chunks/{index}")
async def download_prompt_attachment_chunk(
    request: Request, attachment_id: str, transfer_id: str, index: int,
) -> Response:
    """Serve one chunk to a pulling receiver; re-reading an index is allowed."""

    _attachment_lease_for_transfer(request, attachment_id, write=False)
    await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    try:
        record, data = await asyncio.to_thread(
            remote_prompt_attachments.store.read_chunk, transfer_id, index,
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    quoted = quote(record.filename, safe="")
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
            "X-Transfer-Id": record.transfer_id,
            "X-Chunk-Index": str(index),
            "X-Chunk-Count": str(record.chunks_total),
            "X-Chunk-Size": str(len(data)),
            "X-Total-Size": str(record.size),
            "X-Content-SHA256": record.sha256,
            "X-Transfer-Status": record.status,
            "X-Transfer-Progress": f"{record.progress:.4f}",
        },
    )


@router.put("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}/chunks/{index}")
async def upload_prompt_attachment_chunk(
    request: Request, attachment_id: str, transfer_id: str, index: int,
) -> Any:
    """Accept one sequential chunk from a pushing sender."""

    _attachment_lease_for_transfer(request, attachment_id, write=True)
    record = await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > remote_prompt_attachments.MAX_CHUNK_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"分块超过 {remote_prompt_attachments.MAX_CHUNK_BYTES} 字节上限",
            )
        data.extend(block)
    if not data:
        raise HTTPException(status_code=422, detail="分块内容为空")
    try:
        record = await asyncio.to_thread(
            remote_prompt_attachments.store.write_chunk,
            transfer_id, index, bytes(data),
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    if record.status == "failed":
        return JSONResponse(
            status_code=409,
            content={"detail": record.error, "transfer": record.public()},
        )
    return {"transfer": record.public(), "progress": record.progress}


@router.post("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}/complete")
async def complete_prompt_attachment_transfer(
    request: Request, attachment_id: str, transfer_id: str,
    req: dict[str, Any] | None = None,
) -> Any:
    """Finish a transfer after all chunks were exchanged and verified."""

    _attachment_lease_for_transfer(request, attachment_id, write=True)
    await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    body = req or {}
    try:
        record = await asyncio.to_thread(
            remote_prompt_attachments.store.complete,
            transfer_id,
            actual_sha256=body.get("sha256"),
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    if record.status == "failed":
        return JSONResponse(
            status_code=409,
            content={"detail": record.error, "transfer": record.public()},
        )
    return {"transfer": record.public()}


@router.post("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}/retry")
async def retry_prompt_attachment_transfer(
    request: Request, attachment_id: str, transfer_id: str,
) -> dict[str, Any]:
    """Reset a failed/cancelled transfer to ``pending`` at zero progress."""

    _attachment_lease_for_transfer(request, attachment_id, write=True)
    await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    try:
        record = await asyncio.to_thread(
            remote_prompt_attachments.store.retry, transfer_id,
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    return {"transfer": record.public()}


@router.post("/api/remote/attachments/{attachment_id}/transfers/{transfer_id}/cancel")
async def cancel_prompt_attachment_transfer(
    request: Request, attachment_id: str, transfer_id: str,
) -> dict[str, Any]:
    _attachment_lease_for_transfer(request, attachment_id, write=True)
    await asyncio.to_thread(_transfer_for_route, attachment_id, transfer_id)
    try:
        record = await asyncio.to_thread(
            remote_prompt_attachments.store.cancel, transfer_id,
        )
    except remote_prompt_attachments.PromptAttachmentError as exc:
        raise _prompt_transfer_http_error(exc) from exc
    return {"transfer": record.public()}


# ---------------------------------------------------------------------------
# Relay pairing (one-time challenge for an already paired device)
# ---------------------------------------------------------------------------


@router.get("/api/remote/pairing/status")
async def remote_pairing_status(
    request: Request, device_id: str = Query("", max_length=64)
) -> dict[str, Any]:
    _require_owner(request, "remote/pairing")
    try:
        return remote_pairing.pairing_status(device_id)
    except remote_pairing.PairingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/remote/devices")
async def list_remote_devices(request: Request) -> dict[str, Any]:
    """Owner view of paired devices (id, relay challenges, live connections)."""

    _require_owner(request, "remote/devices")
    from atlas.relay import get_pairing_store

    store = get_pairing_store()
    rows = await asyncio.to_thread(store.list_paired_devices)
    live = remote_connections.registry.list()
    for row in rows:
        device_id = str(row.get("device_id") or "")
        row["relay_challenges"] = await asyncio.to_thread(
            store.relay_challenge_count, device_id,
        )
        row["connections"] = sum(
            1 for item in live if item.get("device_id") == device_id
        )
        row["trusted"] = True
    return {"devices": rows}


@router.post("/api/remote/devices/{device_id}/revoke")
async def revoke_remote_device(request: Request, device_id: str) -> dict[str, Any]:
    """Revoke one device credential and every outstanding relay challenge."""

    _require_owner(request, "remote/devices")
    from atlas.relay import get_pairing_store

    store = get_pairing_store()
    if not await asyncio.to_thread(store.has_credential, device_id):
        raise HTTPException(status_code=404, detail="设备未配对或凭据已撤销")
    await asyncio.to_thread(store.revoke_credential, device_id)
    return {"device_id": device_id, "revoked": True, "paired": False}


@router.post("/api/remote/pairing/relay-token")
async def create_remote_relay_token(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Mint one single-use relay challenge and return the phone join path."""

    _require_owner(request, "remote/pairing")
    body = req or {}
    device_id = str(body.get("device_id") or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="device_id 不能为空")
    try:
        ttl = int(body.get("ttl_seconds", 60))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="ttl_seconds 必须是整数") from exc
    try:
        result = remote_pairing.create_relay_pairing(
            device_id, channel=body.get("channel"), ttl_seconds=ttl,
        )
    except remote_pairing.PairingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


# ---------------------------------------------------------------------------
# Mobile pairing wizard (LAN one-time ticket, existing bearer page as fallback)
# ---------------------------------------------------------------------------


def _pairing_host(request: Request, body: Mapping[str, Any]) -> tuple[str, int]:
    host = str(body.get("host") or local_network_address()).strip()
    if any(char in host for char in "/?#@ ") or len(host) > 253:
        raise HTTPException(status_code=400, detail="远程访问地址无效")
    return host, request.url.port or 8765


@router.post("/api/remote/pairing/wizard")
async def create_mobile_pairing_ticket(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Create one device-labeled pairing ticket for the desktop QR wizard."""

    _require_owner(request, "remote/pairing")
    body = req or {}
    host, port = _pairing_host(request, body)
    attachment_id = str(body.get("attachment_id") or "").strip() or None
    if attachment_id and remote_attachments.registry.get(attachment_id) is None:
        raise HTTPException(status_code=404, detail="附件租约不存在或已过期")
    try:
        ticket = remote_pairing_wizard.create(
            str(body.get("device_label") or body.get("label") or ""),
            ttl_seconds=body.get(
                "ttl_seconds", remote_pairing_wizard.DEFAULT_TTL_SECONDS,
            ),
            session_ttl_seconds=body.get(
                "session_ttl_seconds",
                remote_pairing_wizard.DEFAULT_SESSION_TTL_SECONDS,
            ),
            client_mode=str(body.get("client_mode") or "mobile-replayable"),
            attachment_id=attachment_id,
        )
    except remote_pairing_wizard.PairingWizardError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    token = str(ticket.pop("token"))
    fragment = f"token={token}"
    if attachment_id:
        fragment += f"&attachment_id={attachment_id}"
    return {
        **ticket,
        "url": f"http://{host}:{port}/remote/#{fragment}",
        "token": token,
        "host": host,
    }


@router.get("/api/remote/pairing/wizard")
async def list_mobile_pairing_tickets(
    request: Request, limit: int = Query(20, ge=1, le=50)
) -> dict[str, Any]:
    _require_owner(request, "remote/pairing")
    return {"pairings": remote_pairing_wizard.list_tickets(limit)}


@router.get("/api/remote/pairing/wizard/{pairing_id}")
async def get_mobile_pairing_ticket(request: Request, pairing_id: str) -> dict[str, Any]:
    _require_owner(request, "remote/pairing")
    try:
        return remote_pairing_wizard.get(pairing_id)
    except remote_pairing_wizard.PairingWizardError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/api/remote/pairing/wizard/{pairing_id}")
async def cancel_mobile_pairing_ticket(request: Request, pairing_id: str) -> dict[str, Any]:
    _require_owner(request, "remote/pairing")
    try:
        return {"pairing": remote_pairing_wizard.cancel(pairing_id)}
    except remote_pairing_wizard.PairingWizardError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/remote/pairing/claim")
async def claim_mobile_pairing(
    request: Request, req: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Phone-side single-use claim: swap the enrollment bearer for a session."""

    principal = _principal_or_401(request, "remote/pairing/claim")
    token = _token_from_scope(request.scope)
    session_id = remote_access.session_id_for_token(token) if token else None
    if not session_id:
        raise _denied("remote/pairing/claim", "not-a-pairing-session")
    body = req or {}
    client = getattr(request, "client", None)
    try:
        result = remote_pairing_wizard.claim(
            session_id,
            device_label=str(body.get("device_label") or "") or None,
            device_id=str(body.get("device_id") or "") or None,
            client_address=str(getattr(client, "host", "") or "") or None,
        )
    except remote_pairing_wizard.PairingWizardError as exc:
        status = {
            "unknown": 404,
            "expired": 410,
            "revoked": 410,
            "claimed": 409,
            "invalid": 400,
        }.get(exc.reason, 400)
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return {
        **result,
        "principal": principal.as_dict(),
    }


# ---------------------------------------------------------------------------
# Mobile task view (projection snapshot + unread/mark-read)
# ---------------------------------------------------------------------------


def _remote_principal_key(principal: Principal, token: str | None) -> str:
    session_id = remote_access.session_id_for_token(token) if token else None
    if session_id:
        return f"session:{session_id}"
    return f"principal:{principal.kind}:{principal.id or ''}"


async def _remote_task_rows(
    services: AppServices, principal: Principal, token: str | None,
) -> list[dict[str, Any]]:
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
    from atlas.workspace_identity import workspace_fields

    bearer_session = (
        principal.id if principal.kind == remote_access.REMOTE_KIND
        else (remote_access.session_id_for_token(token) if token else None)
    )
    bearer_generation = remote_access.session_generation(bearer_session)
    rows: list[dict[str, Any]] = []
    for item in visible:
        workspace = str(item.get("workspace") or "")
        fields = workspace_fields(workspace) if workspace else {}
        run = runs.get(item["id"])
        rows.append({
            "id": str(item["id"]),
            "title": str(item.get("title") or "无标题"),
            "workspace": workspace,
            "workspace_key": fields.get("workspace_key", ""),
            "workspace_identity": fields.get("workspace_identity", ""),
            "remoteSessionId": bearer_session,
            "generation": bearer_generation,
            "preview": str(item.get("preview") or ""),
            "run_id": run.run_id if run else None,
            "status": run.status if run else "idle",
            "waiting_for": run.waiting_for if run else None,
            "pending_approvals": [
                event["data"] for event in run.events
                if event.get("event") == "approval.required"
            ] if run else [],
        })
    return rows


@router.get("/api/remote/tasks")
async def remote_tasks(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> list[dict[str, Any]]:
    principal = _principal_or_401(request, "remote/tasks")
    return await _remote_task_rows(
        services, principal, _token_from_scope(request.scope),
    )


@router.get("/api/remote/task-view")
async def remote_task_view_snapshot(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
    tail: int | None = Query(None, ge=1, le=500),
) -> dict[str, Any]:
    """Mobile task-view projection: epoch, seq, tasks and unread state.

    ``tail`` bounds the snapshot window (the replayable profile default is 60
    rows); omitting it keeps the historical full projection.
    """

    principal = _principal_or_401(request, "remote/tasks")
    token = _token_from_scope(request.scope)
    rows = await _remote_task_rows(services, principal, token)
    view = remote_task_view.project(_remote_principal_key(principal, token), rows)
    if tail is not None:
        view = remote_task_view.snapshot(_remote_principal_key(principal, token), tail)
    return view


@router.post("/api/remote/task-view/mark-read")
async def remote_task_view_mark_read(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Clear unread state with an optional ``expected_unread_at`` CAS."""

    principal = _principal_or_401(request, "remote/tasks")
    token = _token_from_scope(request.scope)
    body = req or {}
    updates = body.get("tasks")
    if updates is None and (body.get("task_id") or body.get("taskId")):
        updates = [body]
    if not isinstance(updates, list) or not all(
        isinstance(item, Mapping) for item in updates
    ):
        raise HTTPException(status_code=400, detail="tasks 必须是对象数组")
    rows = await _remote_task_rows(services, principal, token)
    key = _remote_principal_key(principal, token)
    remote_task_view.project(key, rows)
    try:
        return remote_task_view.mark_read(key, updates)
    except remote_task_view.TaskViewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/remote/task-view/view")
async def remote_task_view_set_view(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record the task currently open on the phone (suppresses new unread)."""

    principal = _principal_or_401(request, "remote/tasks")
    token = _token_from_scope(request.scope)
    body = req or {}
    key = _remote_principal_key(principal, token)
    rows = await _remote_task_rows(services, principal, token)
    remote_task_view.project(key, rows)
    view = body.get("view")
    if view is None and (body.get("task_id") or body.get("taskId")):
        view = body
    if view is not None and not isinstance(view, Mapping):
        raise HTTPException(status_code=400, detail="view 必须是对象")
    try:
        return remote_task_view.set_view(key, view)
    except remote_task_view.TaskViewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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


async def _watch_disconnect(
    websocket: WebSocket,
    disconnected: asyncio.Event,
    handle: remote_connections.Connection | None = None,
) -> None:
    with suppress(Exception):
        while True:
            await websocket.receive_text()
            if handle is not None:
                remote_connections.registry.touch(handle.connection_id)
            if handle is not None and handle.revoked:
                break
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
    handle = register_connection(websocket)
    cancel = asyncio.Event()
    watcher = asyncio.create_task(_watch_disconnect(websocket, cancel, handle))
    revoker = asyncio.create_task(_watch_connection_revocation(websocket, handle, cancel))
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
        revoker.cancel()
        await asyncio.gather(watcher, revoker, return_exceptions=True)
        if handle is not None:
            remote_connections.registry.unregister(handle.connection_id)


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
    event_identifier = str(
        (data or {}).get("event_id")
        or (data or {}).get("eventId")
        or ""
    ).strip() or None
    resource_topics = tuple(
        str(resource.get("id") or "")
        for resource in resource_list
        if resource.get("kind") == "session" and resource.get("id")
    )
    host_result: dict[str, Any] = {}
    try:
        host_result = remote_local_host.registry.publish(
            target_event,
            redacted,
            topics=resource_topics,
            event_id=event_identifier,
        )
    except (ValueError, TypeError, OSError, RuntimeError):
        log.debug("local host event publish failed", event=target_event)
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
                conversation_id, target_event, redacted, event_id=event_identifier,
            )
        except (ValueError, TypeError, OSError, RuntimeError):
            log.debug("remote replay buffer append failed", event=target_event)
        # The mobile task view is a projection over the same run events: keep
        # its per-principal unread/status state in sync before subscribers are
        # notified below. A duplicate producer event is not projected twice.
        if replay_frames.get(conversation_id, {}).get("duplicate"):
            continue
        try:
            remote_task_view.note_event(conversation_id, target_event, redacted)
        except (ValueError, TypeError, OSError, RuntimeError):
            log.debug("remote task view update failed", event=target_event)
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
        "host_delivered": int(host_result.get("delivered") or 0),
        "host_duplicate": bool(host_result.get("duplicate")),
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
    handle = register_connection(websocket)
    disconnected = asyncio.Event()
    watcher = asyncio.create_task(_watch_disconnect(websocket, disconnected, handle))
    revoker = asyncio.create_task(_watch_connection_revocation(websocket, handle, disconnected))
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
            if handle is not None:
                remote_connections.registry.touch(handle.connection_id)
            if frame.get("type") == "deny" and frame.get("reason") == "revoked":
                await websocket.close(code=4403, reason="remote token revoked")
                break
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError, ValueError, TypeError, KeyError):
        log.debug("remote access event stream closed")
    finally:
        with _EVENT_LOCK:
            _EVENT_SUBSCRIBERS.discard(subscriber)
        watcher.cancel()
        revoker.cancel()
        await asyncio.gather(watcher, revoker, return_exceptions=True)
        if handle is not None:
            remote_connections.registry.unregister(handle.connection_id)


# ---------------------------------------------------------------------------
# Replayable mobile event stream (distinct from desktop continuous /ws/chat)
# ---------------------------------------------------------------------------


@router.websocket("/ws/remote/replay")
async def ws_remote_replay(
    websocket: WebSocket,
    services: Annotated[AppServices, Depends(get_app_services)],
    client_mode: str | None = None,
) -> None:
    """One-conversation replayable stream for the mobile page.

    The client sends ``{"type": "resume", "conversation_id": "...",
    "after_sequence": N, "watermark": W}`` and receives either a ``replay``
    page of missed sequence-numbered events or a ``snapshot`` (with the stored
    transcript when available) when the gap is older than the bounded tail.
    Live events follow with monotonically increasing ``sequence`` values; the
    client drops anything at or below its watermark. ``ack`` frames advance a
    per-connection acknowledgement watermark without changing the tail.
    """

    principal = _principal_for(websocket)
    if principal is None:
        await websocket.close(code=1008, reason="untrusted remote credential")
        return
    requested_mode = client_mode or _scope_query(websocket.scope).get("client_mode") or ""
    try:
        profile = remote_delivery.delivery_profile(
            requested_mode or remote_delivery.MOBILE_REPLAYABLE
        )
    except remote_delivery.DeliveryProfileError:
        await websocket.close(code=1008, reason="unsupported delivery profile")
        return
    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))
    handle = register_connection(websocket)

    outbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(512)
    send_lock = asyncio.Lock()
    state: dict[str, Any] = {
        "follower": None,
        "conversation_id": None,
        "watermark": 0,
        "ack": 0,
        "client_mode": profile.client_mode,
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
        result["client_mode"] = profile.client_mode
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
                    if handle is not None:
                        remote_connections.registry.touch(handle.connection_id)
                    await send({"type": "pong", "t": data.get("t")})
                elif kind == "ack":
                    try:
                        acknowledged = max(0, int(data.get("sequence", 0) or 0))
                    except (TypeError, ValueError):
                        acknowledged = 0
                    state["ack"] = max(int(state.get("ack") or 0), acknowledged)
                    await send({
                        "type": "ack",
                        "conversation_id": state.get("conversation_id"),
                        "sequence": state["ack"],
                        "watermark": state.get("watermark", 0),
                    })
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
    revoker = asyncio.create_task(_watch_connection_revocation(websocket, handle, disconnected))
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
        revoker.cancel()
        await asyncio.gather(reader_task, writer_task, revoker, return_exceptions=True)
        if handle is not None:
            remote_connections.registry.unregister(handle.connection_id)


# ---------------------------------------------------------------------------
# Mobile task view live projection
# ---------------------------------------------------------------------------


@router.websocket("/ws/remote/task-view")
async def ws_remote_task_view(
    websocket: WebSocket,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> None:
    """Push task-list deltas (epoch/seq) to one phone.

    The first frame is always the full snapshot; later frames are
    ``task-view.update`` deltas produced by run events or by mark-read on any
    connection of the same session. A slow reader repairs gaps with a fresh
    ``GET /api/remote/task-view``.
    """

    principal = _principal_for(websocket)
    if principal is None:
        await websocket.close(code=1008, reason="untrusted remote credential")
        return
    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))
    token = _token_from_scope(websocket.scope)
    key = _remote_principal_key(principal, token)
    handle = register_connection(websocket)
    follower = remote_task_view.subscribe(key)
    disconnected = asyncio.Event()
    watcher = asyncio.create_task(_watch_disconnect(websocket, disconnected, handle))
    revoker = asyncio.create_task(
        _watch_connection_revocation(websocket, handle, disconnected)
    )
    try:
        try:
            rows = await _remote_task_rows(services, principal, token)
        except HTTPException:
            rows = []
        snapshot = remote_task_view.project(key, rows)
        await websocket.send_json(snapshot)
        watermark = int(snapshot.get("seq") or 0)
        while not disconnected.is_set():
            frame = await follower.get(15.0)
            if disconnected.is_set():
                break
            if frame is None:
                # Periodic resync: a task created on the desktop does not emit
                # a run event, so the projection is refreshed on the same idle
                # tick as the heartbeat.
                latest: dict[str, Any] | None = None
                try:
                    rows = await _remote_task_rows(services, principal, token)
                    latest = remote_task_view.project(key, rows)
                except (HTTPException, RuntimeError, ValueError, TypeError, OSError):
                    latest = None
                if latest is not None and int(latest.get("seq") or 0) > watermark:
                    watermark = int(latest["seq"])
                    await websocket.send_json({
                        "type": "task-view.update",
                        "epoch": latest["epoch"],
                        "seq": latest["seq"],
                        "tasks": latest["tasks"],
                        "removed": [],
                        "unread_count": latest["unread_count"],
                        "generated_at": latest.get("generated_at"),
                    })
                else:
                    await websocket.send_json({
                        "type": "heartbeat", "ts": int(time.time() * 1000),
                    })
                continue
            sequence = int(frame.get("seq") or 0)
            if sequence and sequence <= watermark:
                continue  # the snapshot already covered this projection change
            if sequence:
                watermark = max(watermark, sequence)
            await websocket.send_json(frame)
            if handle is not None:
                remote_connections.registry.touch(handle.connection_id)
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError, ValueError, TypeError):
        log.debug("remote task view stream closed")
    finally:
        disconnected.set()
        follower.close()
        watcher.cancel()
        revoker.cancel()
        await asyncio.gather(watcher, revoker, return_exceptions=True)
        if handle is not None:
            remote_connections.registry.unregister(handle.connection_id)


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
*{box-sizing:border-box}body{margin:0;background:#10141c;color:#e5e7eb;font:16px system-ui,-apple-system,sans-serif}main{max-width:680px;margin:auto;padding:18px 14px 36px}.top{display:flex;align-items:center;justify-content:space-between}h1{font-size:22px;margin:5px 0}button,input,textarea{font:inherit;border-radius:10px;border:1px solid #374151;background:#1d2430;color:#f9fafb;padding:11px}button{cursor:pointer;background:#315fe8;border:0;margin:3px}button.secondary{background:#293241}button.danger{background:#8b3040}.muted{color:#9ca3af;font-size:13px}.card{background:#181e28;border:1px solid #293241;border-radius:14px;padding:14px;margin:12px 0}.row{display:flex;gap:8px;align-items:center}.row input{flex:1;min-width:0}.items{display:grid;gap:8px}.task{display:flex;justify-content:space-between;gap:10px;text-align:left;width:100%;background:#1d2430;border:1px solid #293241}.task small{display:block;color:#9ca3af}.detail{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}.message{padding:9px 0;border-bottom:1px solid #293241}.message b{color:#8fb0ff}.approval{border:1px solid #a06a27;background:#312719}.err{color:#ff9b9b}.unread{color:#f2b35e;font-size:11px}.hidden{display:none}textarea{width:100%;min-height:80px}.foot{padding-bottom:env(safe-area-inset-bottom)}
</style><main><header class="top"><h1>Atlas · Remote</h1><button id="reload" class="secondary">刷新</button></header><div id="status" class="muted">正在连接本机 Atlas…</div><div id="error" class="err"></div><section id="listView"><div class="card"><div class="items" id="tasks"></div></div><div class="card" id="createCard"><h3>新建任务</h3><input id="title" placeholder="任务名称" style="width:100%"><textarea id="prompt" placeholder="要继续处理的内容"></textarea><button id="create">开始任务</button></div></section><section id="detailView" class="hidden"><button id="back" class="secondary">← 所有任务</button><div class="card"><h2 id="taskTitle"></h2><div id="controls"></div><div id="transcript"></div></div><div id="approval"></div><div class="card" id="replyCard"><textarea id="reply" placeholder="继续对话"></textarea><button id="send">发送到此会话</button></div></section></main><script>
const fragText=location.hash.slice(1),frag=new URLSearchParams(fragText),rawToken=/^(token|pair)=/.test(fragText)?'':fragText;let token=frag.get('token')||frag.get('pair')||rawToken||sessionStorage.getItem('atlas.remote.token')||'';const attachmentId=frag.get('attachment_id')||sessionStorage.getItem('atlas.remote.attachment')||'';if(attachmentId)sessionStorage.setItem('atlas.remote.attachment',attachmentId);if(token)sessionStorage.setItem('atlas.remote.token',token);history.replaceState(null,'',location.pathname);const deviceId=(()=>{try{let v=localStorage.getItem('atlas.remote.device');if(!v){v='web-'+(crypto.randomUUID?crypto.randomUUID().slice(0,8):String(Date.now()).slice(-8));localStorage.setItem('atlas.remote.device',v)}return v}catch{return''}})();const auth={'X-Atlas-Api-Token':token};let ws=null,current=null,items=[],access={type:'baseline',owner:false,grants:[]},accessWs=null,replayWs=null,replayCid=null,replayRetry=0,replayTimer=0,gapPending=false,taskWs=null,taskRetry=0,taskTimer=0;const $=id=>document.getElementById(id);function wmKey(id){return'atlas.remote.watermark.'+id}function getWm(id){return Number(sessionStorage.getItem(wmKey(id))||0)}function setWm(id,seq,force){seq=Number(seq||0);if(force||seq>getWm(id))sessionStorage.setItem(wmKey(id),String(seq))}function err(e){$('error').textContent=String(e.message||e);$('status').textContent='连接失败 · 可点“刷新”重试'}async function api(path,opt={}){const r=await fetch(path,{...opt,headers:{...auth,'Content-Type':'application/json',...(opt.headers||{})}});if(!r.ok)throw Error((await r.json().catch(()=>({}))).detail||`HTTP ${r.status}`);return r.json()}function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}function allowed(kind,id,action){if(access.owner)return true;return (access.grants||[]).some(g=>(g.resource||{}).kind===kind&&((g.resource||{}).id===id||((g.resource||{}).id===undefined&&id===undefined))&&(g.actions||[]).indexOf(action)>=0)}function whenAccess(kind,id,action,mount,unmount){const ok=allowed(kind,id,action);if(ok)mount();else if(unmount)unmount();return ok}function applyAccess(){const create=$('createCard');whenAccess('global',undefined,'conversations/create',()=>create.classList.remove('hidden'),()=>create.classList.add('hidden'));const reply=$('replyCard');whenAccess('session',current&&current.id,'runs/start',()=>reply.classList.remove('hidden'),()=>reply.classList.add('hidden'));if(current)controls()}function connectAccess(){if(!token)return;if(accessWs)accessWs.close();const proto=location.protocol==='https:'?'wss:':'ws:';accessWs=new WebSocket(`${proto}//${location.host}/ws/remote/access?device_id=${encodeURIComponent(deviceId)}`,['atlas',token]);accessWs.onmessage=e=>{let f;try{f=JSON.parse(e.data)}catch{return}if(f.type==='baseline'){access=f}else if(f.type==='upsert'){access.grants=(access.grants||[]).filter(g=>!((g.resource||{}).kind===f.grant.resource.kind&&(g.resource||{}).id===f.grant.resource.id));access.grants.push(f.grant)}else if(f.type==='remove'){access.grants=(access.grants||[]).filter(g=>!((g.resource||{}).kind===f.resource.kind&&(g.resource||{}).id===f.resource.id))}else if(f.type==='deny'){err(Error('远程访问凭据已被撤销'));applyAccess();if(ws)ws.close();replayCid=null;if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}return}applyAccess()};accessWs.onerror=()=>{err(Error('访问快照连接中断'))}}async function loadAccess(){if(!token)return;try{access=await api('/api/remote/access/snapshot');applyAccess();connectAccess();if(current)connect()}catch(e){err(e)}}function renderTasks(view){const unread=Number((view&&view.unread_count)||0);$('tasks').innerHTML=items.map(x=>`<button class="task" data-id="${esc(x.id)}"><span>${esc(x.title)}${x.unread_at?' <b class="unread">未读</b>':''}<small>${esc(x.workspace)} · ${esc(x.preview)}</small></span><small>${esc(x.status)}${x.waiting_for?' · 等待'+esc(x.waiting_for):''}</small></button>`).join('')||'<p class="muted">还没有会话任务。可在下方创建。</p>';document.querySelectorAll('.task').forEach(b=>b.onclick=()=>open(b.dataset.id));$('status').textContent='已连接 · '+items.length+' 个会话'+(unread?' · '+unread+' 个未读':'');$('error').textContent=''}async function refresh(){try{const view=await api('/api/remote/task-view');items=view.tasks||[];renderTasks(view)}catch(e){try{items=await api('/api/remote/tasks');renderTasks({unread_count:0})}catch(fallback){err(fallback)}}}async function markTaskRead(task){if(!task||task.unread_at==null)return;try{const view=await api('/api/remote/task-view/mark-read',{method:'POST',body:JSON.stringify({task_id:task.id,expected_unread_at:task.unread_at})});items=view.tasks||items;renderTasks(view)}catch(e){}}async function open(id){current=items.find(x=>x.id===id)||{id,title:id};$('listView').classList.add('hidden');$('detailView').classList.remove('hidden');$('taskTitle').textContent=current.title;void markTaskRead(current);api('/api/remote/task-view/view',{method:'POST',body:JSON.stringify({task_id:id,workspace:current.workspace||'',workspace_identity:current.workspace_identity||''})}).catch(()=>{});await messages();applyAccess();controls();connectReplay(true);connect()}function renderMessages(ms){$('transcript').innerHTML=(ms||[]).map(m=>`<div class="message"><b>${esc(m.role)}</b><div class="detail">${esc(m.content)}</div></div>`).join('');$('transcript').scrollTop=$('transcript').scrollHeight}async function messages(){try{renderMessages(await api(`/api/remote/conversations/${encodeURIComponent(current.id)}/messages?limit=100`))}catch(e){err(e)}}function controls(){if(current&&!(access.owner||allowed('session',current.id,'runs/control'))){$('controls').innerHTML='';return}const run=items.find(x=>x.id===current.id);$('controls').innerHTML=run&&run.run_id?`<span class="muted">状态：${esc(run.status)}</span> <button class="secondary" id="pause">暂停 / 继续</button> <button class="danger" id="cancel">停止</button>`:'';if($('pause'))$('pause').onclick=()=>wsSend({type:run.status==='paused'?'run.resume':'run.pause',run_id:run.run_id});if($('cancel'))$('cancel').onclick=()=>wsSend({type:'run.cancel',run_id:run.run_id})}function replayApply(x,replaying){if(!current)return;const cid=x.conversation_id||current.id;if(cid!==current.id)return;const seq=Number(x.sequence||0);if(seq&&seq<=getWm(cid))return;if(seq&&!replaying&&seq>getWm(cid)+1){requestGap();return}if(x.event==='approval.required')approval(x);if(x.event==='approval.responded')$('approval').innerHTML='';if(x.event==='message.delta')$('transcript').insertAdjacentHTML('beforeend',`<div class="message"><b>assistant</b><div class="detail">${esc(x.data?.content||'')}</div></div>`);if(['run.completed','run.failed','run.cancelled','run.paused','run.resumed','run.started'].includes(x.event)){void refresh();void messages()}if(seq)setWm(cid,seq)}function requestGap(){if(gapPending)return;gapPending=true;replayResume()}function replayResume(){if(!replayWs||replayWs.readyState!==1||!current)return;replayWs.send(JSON.stringify({type:'resume',conversation_id:current.id,after_sequence:getWm(current.id),watermark:getWm(current.id)}))}function connectReplay(initial){if(!token||!current)return;replayCid=current.id;if(replayTimer){clearTimeout(replayTimer);replayTimer=0}if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}const proto=location.protocol==='https:'?'wss:':'ws:';replayWs=new WebSocket(`${proto}//${location.host}/ws/remote/replay?device_id=${encodeURIComponent(deviceId)}`,['atlas',token]);replayWs.onopen=()=>{replayRetry=0;gapPending=false;if(initial)replayWs.send(JSON.stringify({type:'snapshot',conversation_id:current.id}));else replayResume()};replayWs.onmessage=e=>{let f;try{f=JSON.parse(e.data)}catch{return}const cid=f.conversation_id||replayCid;if(!current||cid!==current.id)return;if(f.type==='snapshot'){setWm(cid,f.watermark||0,true);gapPending=false;if(Array.isArray(f.messages))renderMessages(f.messages);else void messages()}else if(f.type==='replay'){const evs=f.events||[];for(const ev of evs)replayApply(ev,true);const last=evs.length?Number(evs[evs.length-1].sequence):Number(f.next_sequence||getWm(cid));if(last>getWm(cid))setWm(cid,last);gapPending=false;if(f.has_more)requestGap()}else if(f.type==='event'){replayApply(f,false)}else if(f.type==='deny'){err(Error('远程事件流凭据已被撤销'));replayCid=null;if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}}else if(f.type==='protocol.error'){err(Error(f.error||'远程事件流协议错误'))}};replayWs.onclose=()=>{if(replayCid&&current&&current.id===replayCid&&token){const wait=Math.min(15000,1000*Math.pow(2,Math.min(replayRetry++,4)));replayTimer=setTimeout(()=>{if(current&&current.id===replayCid)connectReplay()},wait)}};replayWs.onerror=()=>{}}function connect(){if(!(access.owner||(current&&allowed('session',current.id,'runs/start'))))return;if(ws)ws.close();const proto=location.protocol==='https:'?'wss:':'ws:';ws=new WebSocket(`${proto}//${location.host}/ws/chat?device_id=${encodeURIComponent(deviceId)}`,['atlas',token]);ws.onopen=()=>{if(current.run_id)wsSend({type:'resume',run_id:current.run_id,after_sequence:0})};ws.onmessage=e=>{let x;try{x=JSON.parse(e.data)}catch{return}if(x.event==='approval.required')approval(x);if(x.event==='approval.responded')$('approval').innerHTML='';if(['run.completed','run.failed','run.cancelled','run.paused','run.resumed','run.started'].includes(x.event)){void refresh();void messages()}};ws.onerror=()=>{$('status').textContent='实时连接中断 · 刷新重试'}}function connectTaskView(){if(!token)return;if(taskWs){taskWs.onclose=null;taskWs.close()}const proto=location.protocol==='https:'?'wss:':'ws:';taskWs=new WebSocket(`${proto}//${location.host}/ws/remote/task-view?device_id=${encodeURIComponent(deviceId)}`,['atlas',token]);taskWs.onmessage=e=>{let f;try{f=JSON.parse(e.data)}catch{return}if(f.type==='task-view.snapshot'){items=f.tasks||[];renderTasks(f)}else if(f.type==='task-view.update'){const byId=new Map(items.map(x=>[x.id,x]));for(const t of f.tasks||[])byId.set(t.id,t);for(const id of f.removed||[])byId.delete(id);items=[...byId.values()];renderTasks(f)}};taskWs.onclose=()=>{if(token){const wait=Math.min(15000,1000*Math.pow(2,Math.min(taskRetry++,4)));taskTimer=setTimeout(()=>connectTaskView(),wait)}};taskWs.onerror=()=>{}}async function adoptPairing(){if(!token)return;try{const r=await fetch('/api/remote/pairing/claim',{method:'POST',headers:{...auth,'Content-Type':'application/json'},body:JSON.stringify({device_label:(()=>{try{return localStorage.getItem('atlas.remote.device.label')||''}catch{return''}})(),device_id:deviceId})});if(!r.ok)return;const p=await r.json();if(p.token){token=p.token;sessionStorage.setItem('atlas.remote.token',p.token);auth['X-Atlas-Api-Token']=p.token}if(p.device_label){try{localStorage.setItem('atlas.remote.device.label',p.device_label)}catch{}}}catch(e){}}async function selectAttachment(){if(!attachmentId)return;try{await api(`/api/remote/attachments/${encodeURIComponent(attachmentId)}/select`,{method:'POST'});$('status').textContent='已挂载共享附件通道';setInterval(()=>{api(`/api/remote/attachments/${encodeURIComponent(attachmentId)}/heartbeat`,{method:'POST'}).catch(()=>{})},30000)}catch(e){}}function wsSend(x){if(ws&&ws.readyState===1)ws.send(JSON.stringify(x));else err(Error('实时连接尚未建立'))}function approval(x){const d=x.data||{};$('approval').innerHTML=`<div class="card approval"><b>等待操作审批</b><p>${esc(d.description||d.tool||'此操作需要确认')}</p><button id="allow">允许一次</button><button class="danger" id="deny">拒绝</button></div>`;$('allow').onclick=()=>wsSend({type:'approval.response',event_id:d.approval_id||d.event_id,choice:'allow_once'});$('deny').onclick=()=>wsSend({type:'approval.response',event_id:d.approval_id||d.event_id,choice:'deny'})}$('reload').onclick=()=>void refresh();$('back').onclick=()=>{$('detailView').classList.add('hidden');$('listView').classList.remove('hidden');if(ws)ws.close();replayCid=null;if(replayTimer){clearTimeout(replayTimer);replayTimer=0}if(replayWs){replayWs.onclose=null;replayWs.close();replayWs=null}void refresh()};$('create').onclick=async()=>{try{const title=$('title').value.trim()||'手机任务',content=$('prompt').value.trim();if(!content)throw Error('请输入任务内容');const c=await api('/api/remote/conversations',{method:'POST',body:JSON.stringify({title})});current={id:c.id,title:c.title};await refresh();open(c.id);ws.addEventListener('open',()=>wsSend({type:'run.start',run_id:crypto.randomUUID(),conversation_id:c.id,content}),{once:true})}catch(e){err(e)}};$('send').onclick=()=>{const content=$('reply').value.trim();if(!content||!current)return;const run=items.find(x=>x.id===current.id);if(run&&run.status==='running')wsSend({type:'run.steer',run_id:run.run_id,content});else wsSend({type:'run.start',run_id:crypto.randomUUID(),conversation_id:current.id,content});$('reply').value=''};if(!token){$('status').textContent='缺少临时会话凭据';$('error').textContent='请从桌面或 atlas remote start 重新打开二维码链接'}else{void adoptPairing().then(()=>{void loadAccess();void refresh();void connectTaskView();if(attachmentId)void selectAttachment()})}
</script></html>'''
