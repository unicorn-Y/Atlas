"""User-local policy for sessions hosted by the WSL runtime."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import load_user_settings, save_user_settings

router = APIRouter(tags=["wsl-policy"])


class WslPolicyRequest(BaseModel):
    enabled: bool = True
    require_isolation: bool = False


class RemoteWorkspaceRequest(BaseModel):
    workspace: str


def parse_managed_workspace(workspace: str) -> dict[str, str]:
    """Validate a WSL/Docker workspace URI without treating it as a local path."""
    parsed = urlsplit(str(workspace or "").strip())
    kind = parsed.scheme.casefold()
    if kind not in {"wsl", "docker"} or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("工作区必须是 wsl://发行版/绝对路径 或 docker://容器/绝对路径")
    authority = parsed.netloc
    if "@" in authority or ":" in authority:
        raise ValueError("WSL 发行版或 Docker 容器标识格式无效")
    if kind == "wsl":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,127}", authority):
            raise ValueError("WSL 发行版名称格式无效")
    elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", authority):
        raise ValueError("Docker 容器名称格式无效")
    path = parsed.path
    if (not path.startswith("/") or "\\" in path or "//" in path
            or any(part in {".", ".."} for part in path.split("/"))):
        raise ValueError("远端工作目录必须是规范的绝对 POSIX 路径")
    normalized = str(PurePosixPath(path))
    if normalized != path.rstrip("/") and not (path == "/" and normalized == "/"):
        raise ValueError("远端工作目录必须是规范路径")
    return {"kind": kind, "authority": authority, "path": normalized}


async def probe_managed_workspace(workspace: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """Check the directory inside WSL/Docker; never fall back to a host path."""
    identity = parse_managed_workspace(workspace)
    kind, authority, path = identity["kind"], identity["authority"], identity["path"]
    executable = shutil.which("wsl.exe" if kind == "wsl" and os.name == "nt" else
                               "wsl" if kind == "wsl" else "docker")
    if not executable:
        raise ConnectionError(f"{kind.upper()} 客户端不可用；远端工作区保持离线")
    if kind == "wsl":
        argv = [executable, "-d", authority, "--", "sh", "-lc", "test -d \"$1\"", "atlas-probe", path]
    else:
        argv = [executable, "exec", authority, "test", "-d", path]
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        if process is not None and process.returncode is None:
            process.kill()
            await process.communicate()
        raise ConnectionError(f"{kind.upper()} 远端探测超时；不会使用本机路径") from exc
    except OSError as exc:
        raise ConnectionError(f"{kind.upper()} 远端探测失败；不会使用本机路径: {exc}") from exc
    detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[:400]
    if process.returncode != 0:
        raise ConnectionError(detail or f"{kind.upper()} 目标不可达或目录不存在；不会使用本机路径")
    return {"ok": True, "workspace": workspace, "kind": kind, "authority": authority,
            "path": path, "detail": detail or "远端目录可访问"}


def is_wsl_runtime() -> bool:
    """Detect the current Linux process environment without confusing WSL timeouts with policy."""
    import os
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in open("/proc/version", encoding="utf-8", errors="replace").read().lower()
    except OSError:
        return False


def get_wsl_policy() -> dict[str, bool]:
    settings = load_user_settings()
    value = settings.get("wsl_session_policy", {})
    if not isinstance(value, dict):
        value = {}
    return {
        "enabled": value.get("enabled", True) is True,
        "require_isolation": value.get("require_isolation", False) is True,
    }


def apply_wsl_session_policy(sandbox: dict[str, Any] | None, *, runtime_is_wsl: bool | None = None) -> dict[str, Any] | None:
    """Apply the local policy to a run and fail explicitly when WSL is disabled."""
    active = is_wsl_runtime() if runtime_is_wsl is None else runtime_is_wsl
    if not active:
        return sandbox
    policy = get_wsl_policy()
    if not policy["enabled"]:
        raise PermissionError("本机策略已禁用 WSL 会话")
    if policy["require_isolation"]:
        # This is a forced runtime policy: a caller-provided Docker config must
        # not be able to turn networking back on or select a non-isolated host.
        forced = {"type": "docker", "network": False}
        if isinstance(sandbox, dict) and isinstance(sandbox.get("image"), str):
            forced["image"] = sandbox["image"]
        return forced
    return sandbox


@router.get("/api/settings/wsl-policy")
async def read_wsl_policy(services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    return {**get_wsl_policy(), "runtime_is_wsl": is_wsl_runtime(), "runtime": "wsl" if is_wsl_runtime() else "native"}


@router.put("/api/settings/wsl-policy")
async def write_wsl_policy(req: WslPolicyRequest, services: AppServices = Depends(get_app_services)) -> dict[str, Any]:
    settings = load_user_settings()
    settings["wsl_session_policy"] = req.model_dump()
    try:
        save_user_settings(settings)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法保存 WSL 会话策略") from exc
    return {**get_wsl_policy(), "runtime_is_wsl": is_wsl_runtime(), "runtime": "wsl" if is_wsl_runtime() else "native"}


@router.get("/api/settings/remote-workspaces")
async def list_remote_workspaces() -> dict[str, Any]:
    settings = load_user_settings()
    records = settings.get("managed_remote_workspaces", [])
    if not isinstance(records, list):
        records = []
    return {"workspaces": [item for item in records if isinstance(item, dict)]}


@router.put("/api/settings/remote-workspaces")
async def save_remote_workspace(req: RemoteWorkspaceRequest) -> dict[str, Any]:
    try:
        identity = parse_managed_workspace(req.workspace)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    settings = load_user_settings()
    records = settings.get("managed_remote_workspaces", [])
    records = [item for item in records if isinstance(item, dict)] if isinstance(records, list) else []
    item = {"workspace": req.workspace.strip(), **identity}
    records = [record for record in records if record.get("workspace") != item["workspace"]]
    records.append(item)
    settings["managed_remote_workspaces"] = records[-100:]
    try:
        save_user_settings(settings)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法保存远端工作区") from exc
    return {"workspace": item}


@router.delete("/api/settings/remote-workspaces")
async def delete_remote_workspace(req: RemoteWorkspaceRequest) -> dict[str, bool]:
    settings = load_user_settings()
    records = settings.get("managed_remote_workspaces", [])
    settings["managed_remote_workspaces"] = [
        item for item in records if isinstance(item, dict) and item.get("workspace") != req.workspace
    ] if isinstance(records, list) else []
    try:
        save_user_settings(settings)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法更新远端工作区") from exc
    return {"ok": True}
