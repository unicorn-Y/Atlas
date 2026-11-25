"""Per-hook review endpoints backed by HookStore's independent trust registry."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

router = APIRouter()


def _server() -> Any:
    import atlas.server

    return atlas.server


class HookTrustRequest(BaseModel):
    trusted: bool
    fingerprint: str = Field(min_length=64, max_length=64)
    workspace: str | None = None


@router.get("/api/hooks/trust")
async def list_hook_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = None,
) -> dict[str, Any]:
    del services
    return {"hooks": _server()._hook_store().list_all(workspace)}


@router.put("/api/hooks/{hook_id}/trust")
async def set_hook_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    hook_id: str,
    request: HookTrustRequest,
) -> dict[str, Any]:
    del services
    store = _server()._hook_store()
    try:
        result = store.set_hook_trust(
            hook_id,
            request.trusted,
            fingerprint=request.fingerprint,
            cwd=request.workspace,
        )
        if request.workspace and str(result.get("source") or "").startswith(
            ("claude:project:", "claude:local:", "codex:project:"),
        ):
            from atlas.hooks import WorkspaceHookTrust, discover_workspace_hooks
            from atlas.hooks.trust import HookTrustError

            try:
                WorkspaceHookTrust(store).record_reviewed_hooks(discover_workspace_hooks(request.workspace))
            except HookTrustError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return result
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Hook 不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Install-time build approval. Separate names, storage and verbs from runtime
# hook trust: nothing here reads or writes HookStore's hooks.trust.json, and
# the hook-trust routes above never touch a profile's allowBuilds policy.
# ---------------------------------------------------------------------------


class InstallBuildApprovalRequest(BaseModel):
    #: The waiting install/upgrade operation this decision belongs to. A user
    #: approval is never accepted without naming the operation it settles.
    requestId: str = Field(min_length=1, max_length=128)
    builds: list[str] = Field(min_length=1, max_length=100)
    profile: str | None = None
    workspace: str | None = None


def _service(name: str, services: AppServices) -> Any:
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


def _install_approval_profile(profile: str | None, workspace: str | None) -> str:
    from atlas.plugins.build_approval import profile_slug, workspace_profile

    if profile:
        return profile_slug(profile)
    return workspace_profile(workspace) or "default"


@router.get("/api/plugins/build-approvals")
async def list_install_build_approvals(
    services: Annotated[AppServices, Depends(get_app_services)],
    profile: str | None = None,
    workspace: str | None = None,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    try:
        slug = _install_approval_profile(profile, workspace)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result = plugin_runtime.pending_builds(slug)
    # The settings page needs the operation a decision settles, not only the
    # profile's package names; one waiting operation per installed plugin.
    result["waitingOperations"] = plugin_runtime.waiting_build_operations(slug)
    return result


@router.post("/api/plugins/build-approvals/approve")
async def approve_install_builds(
    services: Annotated[AppServices, Depends(get_app_services)],
    request: InstallBuildApprovalRequest,
) -> dict[str, Any]:
    plugin_runtime = _service("plugin_runtime", services)
    if plugin_runtime is None:
        raise HTTPException(status_code=503, detail="插件服务尚未就绪")
    from atlas.plugins.build_approval import (
        PACKAGE_NAME_MAX_LENGTH,
        StaleBuildApprovalError,
        carries_credential,
    )

    try:
        slug = _install_approval_profile(request.profile, request.workspace)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    names: list[str] = []
    for raw in request.builds:
        name = str(raw).strip()
        if (not name or "*" in name or "?" in name or len(name) > PACKAGE_NAME_MAX_LENGTH
                or carries_credential(name)):
            raise HTTPException(status_code=422, detail="builds must be exact package names")
        if name not in names:
            names.append(name)
    try:
        # Binding: request id + profile + current pending names. A stale name,
        # another profile's operation, or an operation that is no longer
        # waiting is refused before the policy is written.
        return plugin_runtime.approve_builds_for_operation(
            request.requestId, names, profile=slug,
        )
    except StaleBuildApprovalError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "stale-approval", "names": exc.names,
            "requestId": request.requestId, "profile": slug,
            "message": "build approval is stale; read pending builds again",
        }) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
