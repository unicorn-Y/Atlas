"""REST surface for the X2 computer runtime (``/api/computer/*``).

The router mirrors the engine computer-use doctor output (readiness, driver
version, diagnostics) and never raises: the handler funnels every failure into
an ``{"ok": false, "error": ...}`` payload with a 200 status so the frontend
card can render a degraded state instead of an error page.

The permission/stop endpoints now converge on the unified
:class:`atlas.cua.service.CuaService` (``runtime.cua``) while keeping the
historical response shapes.  ``POST /foreground`` still resolves the pending
foreground-confirmation registry shared with ``POST /api/browser/handoff``.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from atlas.origin_guard import TOKEN_HEADER, is_trusted

router = APIRouter(prefix="/api/computer", tags=["computer"])


def _require_trusted_origin(request: Request) -> None:
    """Mirror of the app-level OriginGuard rule for standalone mounts."""
    trusted = is_trusted(
        request.headers.get("origin"),
        request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
    )
    if not trusted:
        raise HTTPException(status_code=403, detail="Requests from this origin are not allowed")


def _runtime(request: Request) -> Any:
    return getattr(getattr(request.app.state, "services", None), "computer_use", None)


def _cua_service(request: Request) -> Any:
    """Resolve the unified service (``runtime.cua``) with a services fallback."""
    runtime = _runtime(request)
    service = getattr(runtime, "cua", None)
    if service is None:
        service = getattr(getattr(request.app.state, "services", None), "cua_service", None)
    return service


@router.get("/teach")
async def teach_status() -> dict[str, Any]:
    from atlas.computer_teach import snapshot
    return snapshot()


@router.post("/teach/start", dependencies=[Depends(_require_trusted_origin)])
async def teach_start() -> dict[str, Any]:
    from atlas.computer_teach import start
    try:
        return await asyncio.to_thread(start)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/teach/stop", dependencies=[Depends(_require_trusted_origin)])
async def teach_stop() -> dict[str, Any]:
    from atlas.computer_teach import stop
    try:
        return await asyncio.to_thread(stop)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.put("/teach/steps", dependencies=[Depends(_require_trusted_origin)])
async def teach_correct(req: dict[str, Any]) -> dict[str, Any]:
    from atlas.computer_teach import correct
    try:
        return correct(req.get("steps", []))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/teach/replay", dependencies=[Depends(_require_trusted_origin)])
async def teach_replay() -> dict[str, Any]:
    from atlas.computer_teach import replay
    try:
        return await asyncio.to_thread(replay)
    except Exception as exc:  # noqa: BLE001 - legacy error surface
        raise HTTPException(400, str(exc)) from exc


@router.post("/teach/export", dependencies=[Depends(_require_trusted_origin)])
async def teach_export(req: dict[str, Any], request: Request) -> dict[str, Any]:
    from atlas.computer_teach import export_skill
    try:
        from atlas import server
        app_services = getattr(request.app.state, "services", None)
        model_mgr = getattr(app_services, "model_mgr", None) or getattr(server, "model_mgr", None)
        if model_mgr is None:
            raise HTTPException(503, "技能整理模型暂不可用。")
        from atlas.computer_teach import snapshot
        state = snapshot()
        system_prompt = (
            "你把桌面演示步骤整理成可复用 Atlas 技能。只返回完整 SKILL.md（含 YAML frontmatter、"
            "用途、参数、逐步操作及每步定位策略）。优先窗口/控件定位，其次锚点截图匹配，最后坐标。"
            "保留目标窗口信息；敏感输入只要求用户运行时提供，不得推断或生成任何凭据。"
        )
        user_payload = {
            "name": req.get("name"),
            "purpose": req.get("purpose"),
            "parameters": req.get("parameters", []),
            "steps": [
                {key: value for key, value in step.items() if key != "anchor"}
                for step in state.get("steps", [])
            ],
        }
        prompt = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]
        result = await model_mgr.model_router.complete_for(
            model_mgr.current_model, "conversation", prompt, max_tokens=2400, temperature=.2
        )
        draft = str(getattr(result, "text", "") or "")
        exported = await asyncio.to_thread(
            export_skill,
            str(req.get("name", "")),
            str(req.get("purpose", "")),
            req.get("parameters", []),
            draft,
        )
        skill_mgr = getattr(app_services, "skill_mgr", None)
        if skill_mgr is not None:
            await asyncio.to_thread(skill_mgr.scan_skills_sync)
        return exported
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/status")
async def computer_status(request: Request) -> dict[str, Any]:
    """Desktop-control readiness: engine doctor report + unified CUA surface.

    The same payload advertises the first-party AX tree/locator, allowlisted
    application launcher and broker capability gates so a client can render
    "unavailable (fail closed)" without guessing from a missing tool.
    """
    from atlas.cua.capabilities import cua_capabilities
    from atlas.tools.x2.computer import status_snapshot

    snapshot = await asyncio.to_thread(status_snapshot)
    service = _cua_service(request)
    if service is not None:
        try:
            snapshot = {**snapshot, "cua": service.status()}
        except Exception as exc:  # noqa: BLE001 - status must never raise
            snapshot = {
                **snapshot,
                "cua": {"ok": False, "error": f"查询统一 CUA 状态失败：{exc}"},
            }
    lifecycle = getattr(request.app.state, "cua_helper_lifecycle", None)
    try:
        snapshot["capabilities"] = cua_capabilities(
            service=service, helper_lifecycle=lifecycle
        )
    except Exception as exc:  # noqa: BLE001 - capability advertisement must render
        snapshot["capabilities"] = {
            "ok": False,
            "error": f"Failed to read CUA capabilities: {exc}",
            "official_helper": False,
        }
    return snapshot


class ForegroundResolution(BaseModel):
    run_id: str
    approve: bool


@router.post("/foreground", dependencies=[Depends(_require_trusted_origin)])
async def resolve_foreground_endpoint(req: ForegroundResolution) -> dict[str, Any]:
    """Resolve a pending foreground confirmation (computer.foreground_required)."""
    from atlas.tools.x2 import pending as x2pending

    run_id = req.run_id.strip()
    if not run_id:
        raise HTTPException(status_code=422, detail="run_id 不能为空")
    if not x2pending.resolve(run_id, "allow" if req.approve else "deny"):
        raise HTTPException(status_code=404, detail="该运行没有等待中的前台确认")
    return {"status": "ok", "run_id": run_id, "approved": req.approve}


class PauseRequest(BaseModel):
    run_id: str
    pause: bool = True


@router.post("/pause", dependencies=[Depends(_require_trusted_origin)])
async def pause_computer_endpoint(req: PauseRequest) -> dict[str, Any]:
    """User moved the mouse during a foreground sequence — pause (or resume)."""
    from atlas.tools.x2.computer import set_paused

    ok = set_paused(req.run_id, req.pause)
    if not ok:
        raise HTTPException(status_code=404, detail="没有可暂停的电脑操作任务")
    return {"status": "ok", "run_id": req.run_id, "paused": req.pause}


@router.get("/runs/{run_id}/steps", dependencies=[Depends(_require_trusted_origin)])
async def computer_run_steps(run_id: str) -> dict[str, Any]:
    """Recorded step trail for the operation replay panel (thumbnails capped)."""
    from atlas.tools.x2.computer import run_steps

    return {"run_id": run_id, "steps": run_steps(run_id)}


@router.get("/access-requests", dependencies=[Depends(_require_trusted_origin)])
async def computer_access_requests(request: Request) -> dict[str, Any]:
    """Pending Computer Use approvals for the desktop permission surface."""
    service = _cua_service(request)
    if service is not None:
        return {"requests": service.pending_requests()}
    runtime = _runtime(request)
    if runtime is None:
        raise HTTPException(status_code=503, detail="Computer Use runtime is unavailable")
    return {"requests": runtime.access_requests(pending_only=True)}


class ComputerAccessResolution(BaseModel):
    approve: bool


@router.post(
    "/access-requests/{request_id}/resolve",
    dependencies=[Depends(_require_trusted_origin)],
)
async def resolve_computer_access(
    request_id: str, req: ComputerAccessResolution, request: Request
) -> dict[str, Any]:
    """Resolve an explicit access prompt; grants are issued by the waiting run only."""
    service = _cua_service(request)
    resolved = service.resolve_request(request_id, req.approve) if service is not None else None
    if resolved is None:
        runtime = _runtime(request)
        if service is None and runtime is not None:
            resolved = runtime.resolve_access_request(request_id, req.approve)
    if resolved is None:
        if service is None and _runtime(request) is None:
            raise HTTPException(status_code=503, detail="Computer Use runtime is unavailable")
        raise HTTPException(status_code=404, detail="No pending Computer Use request exists")
    return resolved


@router.get("/audit", dependencies=[Depends(_require_trusted_origin)])
async def computer_permission_audit(request: Request, limit: int = 50) -> dict[str, Any]:
    """Auditable approval/denial/revocation trail from the unified service."""
    service = _cua_service(request)
    if service is None:
        raise HTTPException(status_code=503, detail="Computer Use runtime is unavailable")
    return {"events": service.audit_events(limit=max(0, min(int(limit), 500)))}


@router.post("/runs/{run_id}/stop", dependencies=[Depends(_require_trusted_origin)])
async def stop_computer_run(run_id: str, request: Request) -> dict[str, Any]:
    """Latch stop, revoke the run grant, and cancel its active Computer Use call."""
    runtime = _runtime(request)
    if runtime is not None:
        return {"status": "stopped", **await runtime.stop_run(run_id)}
    service = _cua_service(request)
    if service is not None:
        stopped = await service.stop(run_id, latched=True, reason="router_stop")
        return {"status": "stopped", **stopped}
    raise HTTPException(status_code=503, detail="Computer Use runtime is unavailable")


# ---------------------------------------------------------------------------
# Sidecar helper lifecycle (versioned install / ensure / stop / status)
# ---------------------------------------------------------------------------


def _helper_lifecycle(request: Request) -> Any:
    """One lifecycle object per app (it owns the live process handle)."""
    lifecycle = getattr(request.app.state, "cua_helper_lifecycle", None)
    if lifecycle is None:
        from atlas.config import DATA_ROOT
        from atlas.cua.helper_lifecycle import HelperLifecycle

        lifecycle = HelperLifecycle(archive_root=DATA_ROOT)
        request.app.state.cua_helper_lifecycle = lifecycle
    return lifecycle


def _data_root_path(raw: str, field: str) -> Path:
    """Resolve an operator-supplied path and confine it to DATA_ROOT."""
    from atlas.config import DATA_ROOT

    root = Path(DATA_ROOT).expanduser().resolve()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise HTTPException(
            status_code=403,
            detail=f"{field} must be inside DATA_ROOT ({root})",
        )
    return resolved


class HelperInstallRequest(BaseModel):
    archive_path: str
    manifest_path: str | None = None
    require_verified: bool = False


@router.get("/helper/status")
async def helper_status(request: Request, auto_start: bool = False) -> dict[str, Any]:
    """Installed/current/healthy/failure_kind/version for the sidecar helper.

    Returns 200 with ``installed: false`` and ``failure_kind: not_installed``
    when no helper exists -- this endpoint never pretends the helper is usable.
    ``auto_start=true`` performs the first-use lifecycle: start an installed
    verified helper, or install a bundled archive from ``<helper>/bundles``.
    """
    lifecycle = _helper_lifecycle(request)
    try:
        status = (
            await asyncio.to_thread(lifecycle.auto_ensure) if auto_start
            else await asyncio.to_thread(lifecycle.status)
        )
        status["official_helper"] = bool(
            status.get("verified")
            and str(status.get("signature_key_source") or "").startswith("pinned:")
        )
        return status
    except Exception as exc:  # noqa: BLE001 - status must render as degraded
        return {
            "ok": False,
            "installed": False,
            "current": None,
            "version": None,
            "healthy": False,
            "official_helper": False,
            "failure_kind": "status_failed",
            "detail": f"Failed to read the CUA helper status: {exc}",
        }


@router.post("/helper/install", dependencies=[Depends(_require_trusted_origin)])
async def helper_install(req: HelperInstallRequest, request: Request) -> dict[str, Any]:
    """Install an archive that already exists inside DATA_ROOT.

    Multipart upload is intentionally not exposed here: callers place the
    archive under ``DATA_ROOT`` first, then pass its path.  The manifest (or a
    sidecar ``<archive>.manifest.json``) supplies the expected SHA-256.
    """
    from atlas.cua.helper_lifecycle import HELPER_UNVERIFIED, HelperLifecycleError

    lifecycle = _helper_lifecycle(request)
    archive = _data_root_path(req.archive_path, "archive_path")
    if not archive.is_file():
        raise HTTPException(status_code=404, detail="Helper archive was not found")
    manifest = (
        _data_root_path(req.manifest_path, "manifest_path")
        if req.manifest_path
        else None
    )
    try:
        return await asyncio.to_thread(
            lifecycle.install,
            archive,
            manifest_path=manifest,
            require_verified=req.require_verified,
        )
    except HelperLifecycleError as exc:
        status_code = 409 if exc.failure_kind == HELPER_UNVERIFIED else 400
        raise HTTPException(status_code=status_code, detail=exc.as_dict()) from exc


@router.post("/helper/ensure", dependencies=[Depends(_require_trusted_origin)])
async def helper_ensure(request: Request) -> dict[str, Any]:
    """Start the verified current helper, or install a bundled one on first use."""
    lifecycle = _helper_lifecycle(request)
    status = await asyncio.to_thread(lifecycle.status)
    result = (
        await asyncio.to_thread(lifecycle.ensure)
        if status.get("installed")
        else await asyncio.to_thread(lifecycle.auto_ensure)
    )
    if not result.get("healthy"):
        raise HTTPException(status_code=409, detail=result)
    return result


@router.post("/helper/stop", dependencies=[Depends(_require_trusted_origin)])
async def helper_stop(request: Request) -> dict[str, Any]:
    """Stop the helper; 409 when nothing is installed."""
    lifecycle = _helper_lifecycle(request)
    status = await asyncio.to_thread(lifecycle.status)
    if not status.get("installed"):
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "failure_kind": status.get("failure_kind") or "not_installed",
                "detail": status.get("detail") or "No CUA helper is installed",
            },
        )
    return await asyncio.to_thread(lifecycle.stop)


@router.get("/helper/transport")
async def helper_transport_status() -> dict[str, Any]:
    """Advertise the helper transport's real peer-validation capabilities.

    The signed helper installer is not shipped yet, so this endpoint reports
    ``launcher_signature_verification: false`` rather than pretending the
    broker is production-ready.  Hosts must not route actions when
    ``peer_validation`` is false.
    """
    from atlas.cua.peer_transport import peer_transport_capabilities

    return {"ok": True, **peer_transport_capabilities()}


def _helper_broker_host(request: Request) -> Any:
    """One lifecycle-gated broker socket host per app."""
    host = getattr(request.app.state, "cua_helper_broker_host", None)
    if host is None:
        from atlas.cua.helper_host import HelperBrokerHost

        host = HelperBrokerHost(_helper_lifecycle(request))
        request.app.state.cua_helper_broker_host = host
    return host


@router.get("/helper/broker/status")
async def helper_broker_status(request: Request) -> dict[str, Any]:
    """Broker socket gate/status; never starts a server."""
    return await asyncio.to_thread(_helper_broker_host(request).status)


@router.post("/helper/broker/start", dependencies=[Depends(_require_trusted_origin)])
async def helper_broker_start(request: Request) -> dict[str, Any]:
    """Start the local broker socket only for a verified, healthy helper.

    Without an installed signed helper this fails with 409 and the lifecycle
    gate in the body -- the broker never degrades to an unauthenticated
    loopback socket.
    """
    host = _helper_broker_host(request)
    try:
        return await asyncio.to_thread(host.start)
    except Exception as exc:  # noqa: BLE001 - surfaced as a structured refusal
        status = await asyncio.to_thread(host.status)
        raise HTTPException(status_code=409, detail={
            "code": getattr(exc, "code", "CUA_BROKER_UNAVAILABLE"),
            "error": getattr(exc, "message", str(exc)),
            **status,
        }) from exc


@router.post("/helper/broker/stop", dependencies=[Depends(_require_trusted_origin)])
async def helper_broker_stop(request: Request) -> dict[str, Any]:
    return await asyncio.to_thread(_helper_broker_host(request).stop)


__all__ = ["router"]
