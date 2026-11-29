"""Persistent user-level output style preferences for new Atlas runs.

The active style is either one of the built-ins (``default``/``concise``/
``detailed``/``explanatory``/``learning``) or a Markdown file in
``~/.claude/output-styles``. ``preset`` plus ``custom_persona`` remain in the
payload for old clients and old settings files.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from atlas.config import load_user_settings, save_user_settings
from atlas.output_styles import (
    BUILTIN_OUTPUT_STYLES,
    MAX_OUTPUT_STYLE_PERSONA_CHARS,
    create_output_style,
    delete_output_style,
    get_output_style,
    list_output_styles,
    normalize_output_style_id,
    resolve_enabled_output_styles,
    update_output_style,
)

router = APIRouter(tags=["output-style-settings"])

MAX_CUSTOM_PERSONA_CHARS = MAX_OUTPUT_STYLE_PERSONA_CHARS
_PRESETS = {"concise", "balanced", "detailed", "custom"}


class OutputStyleSettingsUpdate(BaseModel):
    preset: Literal["concise", "balanced", "detailed", "custom"]
    custom_persona: str = Field(default="", max_length=MAX_CUSTOM_PERSONA_CHARS)
    #: Built-in or user style id. ``None`` clears any previously active style
    #: so an old client's preset update is not silently overridden by a file.
    style_id: str | None = Field(default=None, max_length=80)
    #: Multi-style selection in priority order. ``None`` keeps the previous
    #: list (old clients); an empty list clears it but keeps ``style_id``.
    enabled_styles: list[str] | None = Field(default=None, max_length=8)


class OutputStyleFileCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    persona: str = Field(..., min_length=1, max_length=MAX_CUSTOM_PERSONA_CHARS)
    style_id: str | None = Field(default=None, max_length=80)


class OutputStyleFileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=240)
    persona: str | None = Field(default=None, min_length=1, max_length=MAX_CUSTOM_PERSONA_CHARS)


def _stored_settings(settings: dict[str, Any]) -> dict[str, Any]:
    raw = settings.get("output_style")
    if not isinstance(raw, dict):
        raw = {}
    preset = raw.get("preset")
    if preset not in _PRESETS:
        preset = "balanced"
    custom_persona = raw.get("custom_persona")
    if not isinstance(custom_persona, str):
        custom_persona = ""
    active_style = raw.get("active_style")
    if not isinstance(active_style, str):
        active_style = ""
    enabled = raw.get("enabled_styles")
    enabled_styles = [
        str(item) for item in enabled if isinstance(item, str) and item
    ] if isinstance(enabled, list) else []
    if not active_style and enabled_styles:
        # Multi-style payloads predate ``active_style`` in some clients; the
        # first enabled style is always the primary/back-compat selection.
        active_style = enabled_styles[0]
    return {
        "preset": preset,
        "custom_persona": custom_persona[:MAX_CUSTOM_PERSONA_CHARS],
        "active_style": active_style[:80],
        "style_id": active_style[:80],
        "enabled_styles": enabled_styles,
    }


def _styles_payload() -> list[dict[str, Any]]:
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "description": item.get("description") or "",
            "persona": item.get("persona") or "",
            "preset": item.get("preset") or "custom",
            "builtin": bool(item.get("builtin")),
        }
        for item in list_output_styles()
    ]


def _response() -> dict[str, Any]:
    settings = load_user_settings()
    stored = _stored_settings(settings)
    effective = resolve_enabled_output_styles({"output_style": settings.get("output_style")})
    return {
        **stored,
        "max_custom_persona_chars": MAX_CUSTOM_PERSONA_CHARS,
        "applies_to": "new_runs",
        "builtin_styles": [item["id"] for item in BUILTIN_OUTPUT_STYLES],
        "styles": _styles_payload(),
        # Priority-ordered ids the next run will actually use (single active
        # style remains the one-item fallback).
        "effective_styles": [
            str(item.get("id") or "") for item in effective if item.get("id")
        ],
    }


@router.get("/api/settings/output-style")
def get_output_style_settings() -> dict[str, Any]:
    return _response()


@router.put("/api/settings/output-style")
def update_output_style_settings(payload: OutputStyleSettingsUpdate) -> dict[str, Any]:
    custom_persona = payload.custom_persona.strip()
    style_id = str(payload.style_id or "").strip()
    if style_id:
        try:
            normalize_output_style_id(style_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if get_output_style(style_id) is None:
            raise HTTPException(status_code=422, detail=f"未知的输出风格：{style_id}")
    enabled_styles: list[str] = []
    if payload.enabled_styles is not None:
        for raw_style in payload.enabled_styles:
            candidate = str(raw_style or "").strip()
            if not candidate:
                continue
            try:
                normalize_output_style_id(candidate)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if get_output_style(candidate) is None:
                raise HTTPException(
                    status_code=422, detail=f"未知的输出风格：{candidate}",
                )
            if candidate not in enabled_styles:
                enabled_styles.append(candidate)
        style_id = style_id or (enabled_styles[0] if enabled_styles else "")
    if payload.preset == "custom" and not style_id and not custom_persona:
        raise HTTPException(status_code=422, detail="选择自定义风格时，请填写 persona 描述。")

    settings = load_user_settings()
    previous = settings.get("output_style") if isinstance(settings.get("output_style"), dict) else {}
    if payload.enabled_styles is None:
        stored_enabled = previous.get("enabled_styles")
        enabled_styles = [
            str(item) for item in stored_enabled if isinstance(item, str)
        ] if isinstance(stored_enabled, list) else []
    settings["output_style"] = {
        "preset": payload.preset,
        "custom_persona": custom_persona,
        "active_style": style_id,
        "enabled_styles": enabled_styles,
    }
    try:
        save_user_settings(settings)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法保存输出风格设置。") from exc
    return _response()


@router.get("/api/settings/output-styles")
def get_output_styles() -> dict[str, Any]:
    return {
        "styles": _styles_payload(),
        "builtin_styles": [item["id"] for item in BUILTIN_OUTPUT_STYLES],
        "directory": "~/.claude/output-styles",
    }


@router.post("/api/settings/output-styles", status_code=201)
def post_output_style(payload: OutputStyleFileCreate) -> dict[str, Any]:
    try:
        created = create_output_style(
            payload.name, payload.persona, payload.description,
            style_id=payload.style_id,
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法写入输出风格文件：{exc}") from exc
    return {**created, "styles": _styles_payload()}


@router.put("/api/settings/output-styles/{style_id}")
def put_output_style(style_id: str, payload: OutputStyleFileUpdate) -> dict[str, Any]:
    try:
        updated = update_output_style(
            style_id,
            name=payload.name,
            persona=payload.persona,
            description=payload.description,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"找不到输出风格：{style_id}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法写入输出风格文件：{exc}") from exc
    return {**updated, "styles": _styles_payload()}


@router.delete("/api/settings/output-styles/{style_id}")
def remove_output_style(style_id: str) -> dict[str, Any]:
    try:
        removed = delete_output_style(style_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"找不到可删除的自定义输出风格：{style_id}")
    settings = load_user_settings()
    raw = settings.get("output_style")
    if isinstance(raw, dict):
        raw = dict(raw)
        changed = False
        if str(raw.get("active_style") or "") == style_id:
            raw["active_style"] = ""
            changed = True
        enabled = raw.get("enabled_styles")
        if isinstance(enabled, list) and style_id in enabled:
            raw["enabled_styles"] = [item for item in enabled if item != style_id]
            if not raw.get("active_style") and raw["enabled_styles"]:
                raw["active_style"] = str(raw["enabled_styles"][0])
            changed = True
        if changed:
            settings["output_style"] = raw
            try:
                save_user_settings(settings)
            except OSError:
                pass
    return {"deleted": style_id, "styles": _styles_payload()}