"""Approval control surface: pending list, live stream, decisions and audit.

This is the HTTP half of :class:`atlas.safety.approval_service.ApprovalService`
and the read side of :mod:`atlas.safety.approval_audit`. It deliberately does
not own any approval state: every mutation is delegated to the service, so the
desktop UI, the WebSocket protocol and this router all settle the exact same
request exactly once.

Surfaces
--------
* ``GET  /api/approvals`` - unresolved asks (tool asks + plugin build asks),
  with risk grade and scrubbed arguments.
* ``GET  /api/approvals/events`` - SSE stream of lifecycle records
  (``requested`` / ``decided`` / ``cancelled`` / ``grant_created`` / ...).
* ``POST /api/approvals/{request_id}/decide`` - ``allow_once`` /
  ``allow_session`` / ``deny``.
* ``GET  /api/approvals/history`` - JSONL audit query for the Inspector.
* ``GET  /api/approvals/grants`` - session-scoped grants currently standing.
* ``DELETE /api/approvals/grants`` - revoke one standing grant by its exact
  ``session + tool + path prefix`` scope (the Inspector's one-click undo).

Plugin build approvals are bridged, not duplicated: the existing installer
still waits on its own event, but each pending build is registered as an
external service request, so it appears in the same list, carries the same
audit trail, and can be approved through the same decide endpoint. The
registered settle hook calls the plugin runtime's ``approve_builds``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import time
from functools import partial
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.safety.approval_audit import ApprovalAuditLog, scrub_record
from atlas.safety.approval_service import (
    ApprovalOutcome,
    ApprovalRisk,
    ApprovalService,
    UnknownApprovalRequestError,
)

router = APIRouter(prefix="/api/approvals", tags=["approvals"])

_BUILD_SESSION_PREFIX = "plugin-build:"
_BUILD_ID_PREFIX = "build:"


class ApprovalDecideRequest(BaseModel):
    decision: str = Field(
        ..., description="allow_once | allow_session | deny",
        examples=["allow_once"],
    )
    reason: str | None = Field(default=None, max_length=2000)
    actor: str = Field(default="user", max_length=120)
    # DSH PermissionPort decision contract: the client may replace the tool
    # arguments before execution and attach permission-rule updates.
    modified_input: dict[str, Any] | None = Field(
        default=None, description="Replacement arguments for this one allowed call",
    )
    input_adjustments: list[dict[str, Any]] | None = Field(
        default=None,
        description="[{path, value}] patches applied to the tool arguments",
    )
    permission_updates: list[dict[str, Any]] | None = Field(
        default=None, description="Durable permission rules to retain",
    )
    session_permission_updates: list[dict[str, Any]] | None = Field(
        default=None, description="Session-scoped permission rules to retain",
    )


def _server() -> Any:
    import atlas.server

    return atlas.server


def _service(services: AppServices) -> Any:
    value = getattr(services, "approval_service", None)
    if value is None:
        value = getattr(_server(), "approval_service", None)
    return value


def _require_service(services: AppServices) -> ApprovalService:
    service = _service(services)
    if service is None:
        raise HTTPException(status_code=503, detail="审批服务尚未接线")
    return service


def _audit_log(services: AppServices, service: ApprovalService) -> ApprovalAuditLog:
    value = getattr(services, "approval_audit", None)
    if isinstance(value, ApprovalAuditLog):
        return value
    sink = getattr(service, "audit_sink", None)
    if isinstance(sink, ApprovalAuditLog):
        return sink
    return ApprovalAuditLog()


def _encode_build_name(name: str) -> str:
    return base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_build_name(token: str) -> str:
    padding = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode((token + padding).encode("ascii")).decode("utf-8")


def _build_request_id(profile: str, name: str) -> str:
    return f"{_BUILD_ID_PREFIX}{profile}:{_encode_build_name(name)}"


def _parse_build_request_id(request_id: str) -> tuple[str, str] | None:
    if not request_id.startswith(_BUILD_ID_PREFIX):
        return None
    _, _, rest = request_id.partition(":")
    profile, _, token = rest.partition(":")
    if not profile or not token:
        return None
    try:
        return profile, _decode_build_name(token)
    except (ValueError, UnicodeDecodeError):
        return None


def _build_settled(runtime: Any, profile: str, name: str,
                   outcome: ApprovalOutcome) -> None:
    """Settle hook: an allowed build wakes the waiting installer."""
    if outcome is not ApprovalOutcome.ALLOWED_ONCE:
        return
    try:
        runtime.approve_builds([name], profile=profile)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError,
            ImportError):  # the installer reports its own failure
        pass


async def _sync_build_approvals(
    services: AppServices, service: ApprovalService, profile: str | None,
) -> list[Any]:
    """Mirror the plugin runtime's pending builds into external asks.

    The plugin runtime remains the owner of build policy; this only makes the
    pending decision visible and decidable through the unified surface. Build
    names that are no longer pending are cancelled here so approval cards do
    not outlive the operation that asked.
    """
    runtime = getattr(services, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        snapshot = runtime.pending_builds(profile)
    except (ValueError, OSError):
        return []
    if not isinstance(snapshot, dict):
        return []
    resolved_profile = str(snapshot.get("profile") or "default")
    pending_names = [str(name) for name in snapshot.get("pendingBuilds") or [] if str(name)]
    session = f"{_BUILD_SESSION_PREFIX}{resolved_profile}"
    wanted = {_build_request_id(resolved_profile, name) for name in pending_names}
    for request in service.pending_requests(session):
        if request.call_id and request.call_id.startswith(_BUILD_ID_PREFIX) \
                and request.call_id not in wanted:
            try:
                await service.cancel(request.id, source="build_no_longer_pending",
                                     actor="plugin_runtime")
            except UnknownApprovalRequestError:
                pass
    requests = []
    for name in pending_names:
        call_id = _build_request_id(resolved_profile, name)
        request = service.find_pending_by_call_id(call_id)
        if request is None:
            request = await service.register_external(
                tool_name="plugin_build",
                session_id=session,
                call_id=call_id,
                reason=f"插件安装需要在 {resolved_profile} 配置中运行构建脚本：{name}",
                operation="install_script",
                risk=ApprovalRisk.HIGH,
                arguments={
                    "build": name,
                    "profile": resolved_profile,
                    "scripts": snapshot.get("buildScripts") or [],
                },
                on_settled=partial(_build_settled, runtime, resolved_profile, name),
            )
        requests.append(request)
    return requests


def _serialize(request: Any) -> dict[str, Any]:
    """Public view of one pending ask; arguments go through the audit scrubber."""
    risk = (
        request.risk if isinstance(request.risk, ApprovalRisk)
        else ApprovalRisk(str(request.risk))
    )
    return {
        "request_id": str(request.id),
        "session_id": request.session_id,
        "tool": request.tool_name,
        "call_id": request.call_id,
        "reason": request.reason,
        "risk": risk.value,
        "risk_forces_warning": risk.forces_warning,
        "operation": request.operation,
        "path_prefix": request.path_prefix,
        "created_at": request.created_at,
        "age_seconds": max(0.0, round(time.time() - request.created_at, 3))
        if request.created_at else 0.0,
        "allow_session_available": risk is not ApprovalRisk.CRITICAL,
        "arguments": scrub_record(dict(request.arguments or {})),
    }


@router.get("")
async def list_pending_approvals(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Every unresolved ask, oldest first, plus the standing grants."""
    service = _require_service(services)
    await _sync_build_approvals(services, service, profile)
    pending = [_serialize(request) for request in service.pending_requests(session_id)]
    grants = [
        {
            "session_id": grant.session_id,
            "tool": grant.tool_name,
            "path_prefix": grant.path_prefix,
            "risk": grant.risk.value,
            "created_at": grant.created_at,
        }
        for grant in service.grants(session_id)
    ]
    return {
        "count": len(pending),
        "pending": pending,
        "grants": grants,
        "service_default_policy": str(service.default_policy),
    }


@router.get("/grants")
async def list_grants(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str | None = None,
) -> dict[str, Any]:
    """Session-scoped grants, optionally narrowed to one session."""
    service = _require_service(services)
    return {
        "grants": [
            {
                "session_id": grant.session_id,
                "tool": grant.tool_name,
                "path_prefix": grant.path_prefix,
                "risk": grant.risk.value,
                "created_at": grant.created_at,
                "request_id": str(grant.request_id),
            }
            for grant in service.grants(session_id)
        ],
    }


@router.get("/history")
async def approval_history(
    services: Annotated[AppServices, Depends(get_app_services)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    request_id: str | None = None,
    session_id: str | None = None,
    event: str | None = None,
) -> dict[str, Any]:
    """Audit trail query for the Inspector (newest first)."""
    service = _require_service(services)
    log = _audit_log(services, service)
    return {
        "path": str(log.path),
        "items": log.read(
            limit=limit, request_id=request_id, session_id=session_id, event=event,
        ),
        "summary": log.summarize(session_id=session_id),
    }


@router.get("/events")
async def approval_events(
    request: Request,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> StreamingResponse:
    """SSE stream of approval lifecycle records.

    One stream per client; the queue drops its oldest record for a slow
    consumer rather than stalling approvals. A comment heartbeat every 15 s
    keeps desktop proxies from closing an idle connection.
    """
    service = _require_service(services)
    queue = service.subscribe()

    async def stream():
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    record = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                payload = json.dumps(record, ensure_ascii=False, default=str)
                # The live stream speaks the same two names as the runtime
                # WebSocket, while the JSON body keeps the finer lifecycle
                # event (requested / decided / cancelled / grant_created).
                sse_event = {
                    "requested": "approval.required",
                    "decided": "approval.responded",
                    "cancelled": "approval.responded",
                }.get(str(record.get("event") or ""), str(record.get("event") or "approval"))
                yield f"event: {sse_event}\ndata: {payload}\n\n"
        finally:
            service.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _publish_run_response(
    services: AppServices, request: Any, outcome: ApprovalOutcome,
    decision: str, reason: str | None,
) -> None:
    """Echo an HTTP decision onto the run event stream that presented it.

    The WebSocket path emits ``approval.responded`` itself; an HTTP decision
    (Inspector/mobile) would otherwise leave the desktop card waiting because
    the dock filters on that event. Best effort: an unwired runtime or a run
    that already cleaned up is not an approval failure.
    """
    manager = getattr(services, "runtime_mgr", None)
    call_id = getattr(request, "call_id", None)
    if manager is None or not call_id:
        return
    run = None
    for candidate in getattr(manager, "runs", {}).values():
        if call_id in getattr(candidate, "approval_contexts", {}):
            run = candidate
            break
    if run is None:
        for candidate in getattr(manager, "runs", {}).values():
            recent = getattr(candidate, "events", ())[-50:]
            if any(
                env.get("event") == "approval.required"
                and str((env.get("data") or {}).get("approval_id") or "") == call_id
                for env in recent
            ):
                run = candidate
                break
    if run is None:
        return
    choice = (
        "allow_once" if decision == "allow"
        else "allow_always" if decision == "allow_session"
        else "deny"
    )
    data: dict[str, Any] = {
        "event_id": call_id,
        "approval_id": call_id,
        "choice": choice,
        "outcome": str(outcome),
        "source": "http",
    }
    if reason:
        data["reason"] = reason
    try:
        env = run.next_envelope("approval.responded", data)
        await manager.persist_run(run)
        await manager.send_run(run, env)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
            RuntimeError):  # the decision already landed in the tool gate
        return


@router.post("/{request_id:path}/decide")
async def decide_approval(
    request_id: str,
    payload: ApprovalDecideRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Settle one pending ask exactly once."""
    service = _require_service(services)
    decision = payload.decision.strip().lower()
    if decision in {"allow", "allowed", "allowed-once", "allow_once", "allow-once"}:
        mapped = "allow"
    elif decision in {"allow_session", "allow-session", "always", "allow_always"}:
        mapped = "allow_session"
    elif decision in {"deny", "denied", "reject", "rejected"}:
        mapped = "deny"
    else:
        raise HTTPException(
            status_code=422,
            detail="decision must be allow_once, allow_session or deny",
        )
    parsed_build = _parse_build_request_id(request_id)
    effective_id = request_id
    if parsed_build is not None:
        # Make sure a build ask that appeared since the last poll is registered
        # before the decision arrives; otherwise the id would be unknown.
        profile, _name = parsed_build
        await _sync_build_approvals(services, service, profile)
        by_call = service.find_pending_by_call_id(request_id)
        if by_call is not None:
            effective_id = str(by_call.id)
    pending_request = next(
        (item for item in service.pending_requests() if str(item.id) == str(effective_id)),
        None,
    )
    try:
        outcome = await service.decide(
            effective_id, mapped, actor=payload.actor, source="http",
            reason=payload.reason,
            modified_input=payload.modified_input,
            input_adjustments=payload.input_adjustments,
            permission_updates=payload.permission_updates,
            session_permission_updates=payload.session_permission_updates,
        )
    except UnknownApprovalRequestError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if pending_request is not None:
        await _publish_run_response(
            services, pending_request, outcome, mapped, payload.reason,
        )
    settlement = service.settlement_of(effective_id)
    response: dict[str, Any] = {
        "request_id": request_id,
        "settled_request_id": effective_id,
        "decision": mapped,
        "outcome": str(outcome),
        "allowed": outcome is ApprovalOutcome.ALLOWED_ONCE,
    }
    if settlement is not None:
        response["modified_input"] = settlement.modified_input
        response["input_adjustments"] = [
            {"path": list(item.path), "value": item.value}
            for item in settlement.input_adjustments
        ]
        response["permission_updates"] = list(settlement.permission_updates)
        response["session_permission_updates"] = list(settlement.session_permission_updates)
    effective = service.effective_arguments_of(effective_id)
    if effective is not None:
        response["effective_arguments"] = effective
    return response


@router.delete("/grants")
async def revoke_approval_grant(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str,
    tool: str,
    path_prefix: str | None = None,
) -> dict[str, Any]:
    """Revoke one standing session grant by its exact scope.

    Declared before ``/{request_id:path}`` below: that catch-all is a path
    parameter, so without this literal route ``grants`` would be read as an
    approval request id. The mutation is delegated to the service; nothing is
    stored here.
    """
    service = _require_service(services)
    if not session_id.strip() or not tool.strip():
        raise HTTPException(status_code=422, detail="session_id and tool are required")
    revoked = await service.revoke_grant(session_id, tool, path_prefix or None)
    if not revoked:
        raise HTTPException(status_code=404, detail="grant not found")
    return {
        "revoked": True,
        "session_id": session_id,
        "tool": tool,
        "path_prefix": path_prefix or None,
    }


@router.delete("/{request_id:path}")
async def cancel_approval(
    request_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Withdraw a pending ask without a user decision."""
    service = _require_service(services)
    try:
        outcome = await service.cancel(request_id, source="http_cancel", actor="user")
    except UnknownApprovalRequestError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"request_id": request_id, "outcome": str(outcome)}
