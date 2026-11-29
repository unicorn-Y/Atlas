"""Local model trajectory API: search, expand, settings and source folder.

Everything is read from ``DATA_ROOT/data/model-io`` and stays on this machine.
The endpoints never accept paths from the client: the folder is fixed by the
backend and "open folder" only reveals that fixed directory.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.observability import model_io

router = APIRouter()


class ModelIOSettingsPatch(BaseModel):
    enabled: bool = Field(..., description="Persist raw model request/response capture")


@router.get("/api/diagnostics/model-trajectory")
async def list_model_trajectory(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=model_io.DEFAULT_LIST_LIMIT, ge=1, le=model_io.MAX_LIST_LIMIT),
    run_id: str = Query(default="", max_length=200),
    source: str = Query(default="", max_length=40),
) -> dict[str, Any]:
    """Search bounded model-IO records; bodies are previews, detail expands."""
    return model_io.list_model_io(query=q, limit=limit, run_id=run_id, source=source)


@router.get("/api/diagnostics/model-trajectory/settings")
async def get_model_trajectory_settings() -> dict[str, Any]:
    """Capture toggle, directory and hard storage bounds."""
    return {**model_io.settings_payload(), "stats": model_io.model_io_stats()}


@router.put("/api/diagnostics/model-trajectory/settings")
async def put_model_trajectory_settings(payload: ModelIOSettingsPatch) -> dict[str, Any]:
    """Persist the local opt-in switch; existing records are not modified."""
    try:
        return {**model_io.set_enabled(payload.enabled), "stats": model_io.model_io_stats()}
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法保存模型轨迹设置：{exc}") from exc


def _open_directory(path: str) -> bool:
    """Reveal the fixed trajectory directory in the OS file manager."""
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except (OSError, ValueError, AttributeError):
        return False


@router.post("/api/diagnostics/model-trajectory/open-folder")
async def open_model_trajectory_folder() -> dict[str, Any]:
    """Open the local model-IO directory; the path cannot be influenced."""
    directory = model_io.model_io_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法创建模型轨迹目录：{exc}") from exc
    return {
        "opened": _open_directory(str(directory)),
        "path": str(directory),
        "local_only": True,
    }


@router.get("/api/diagnostics/model-trajectory/{request_id}")
async def get_model_trajectory_record(request_id: str) -> dict[str, Any]:
    """Full bounded record for one attempt (the preview list is clipped)."""
    record = model_io.get_model_io_record(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="模型调用记录不存在或已被轮换清理。")
    return {
        "record": record,
        "local_only": True,
        "secrets_included": False,
    }
