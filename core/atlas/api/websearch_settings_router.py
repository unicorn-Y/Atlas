"""Atlas settings for web search provider routing (DSH rc.5 parity).

The page lists the search providers Atlas knows, shows DeepSeek key presence as a
boolean (never the key), and stores the chosen provider plus the two DeepSeek
endpoint settings in ``data/user-settings.json`` under ``web``. Those values win
over ``atlas.toml`` for the next search, exactly like other settings-UI choices.

No response ever carries a credential. ``search_provider`` empty means automatic:
the route of the model request that called ``web_search`` picks the first provider.
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from atlas import config as config_module
from atlas.websearch.providers import PROVIDERS, get_provider
from atlas.websearch.providers.deepseek import (
    DEEPSEEK_OFFICIAL,
    DEEPSEEK_OFFICIAL_DEFAULT_BASE,
    DEEPSEEK_SEARCH_API,
    DEEPSEEK_SEARCH_API_DEFAULT_BASE,
    deepseek_key_available,
    valid_base_url,
)
from atlas.websearch.settings import WebSettings, load_settings

log = structlog.get_logger()

websearch_settings_router = APIRouter()


class WebSearchSettingsBody(BaseModel):
    """Editable web-search settings; ``None`` leaves a field unchanged."""

    search_provider: str | None = None
    deepseek_base_url: str | None = None
    deepseek_search_base_url: str | None = None
    deepseek_model: str | None = None
    deepseek_max_uses: int | None = None
    deepseek_search_count: int | None = None


def _file_settings() -> WebSettings:
    """Values from the configuration file, without the settings-UI overlay."""
    try:
        raw = config_module.get_config().raw
    except (OSError, ValueError):
        raw = {}
    return load_settings(raw=raw)


def _source(effective: WebSettings, file_values: WebSettings, field: str) -> str:
    if getattr(effective, field) != getattr(file_values, field):
        return "user-settings"
    return "atlas.toml" if getattr(file_values, field) else "default"


def _payload(settings: WebSettings | None = None) -> dict[str, Any]:
    effective = settings or load_settings()
    file_values = _file_settings()
    providers = [
        {
            "id": provider.name,
            "label": provider.display_name,
            "available": bool(provider.can_search and provider.available(effective)),
        }
        for provider in PROVIDERS.values()
        if provider.can_search
    ]
    return {
        "search_provider": effective.search_provider,
        "source": {
            "search_provider": _source(effective, file_values, "search_provider"),
            "deepseek_base_url": _source(effective, file_values, "deepseek_base_url"),
            "deepseek_search_base_url": _source(effective, file_values, "deepseek_search_base_url"),
        },
        "providers": providers,
        "deepseek": {
            "base_url": effective.deepseek_base_url,
            "search_base_url": effective.deepseek_search_base_url,
            "model": effective.deepseek_model,
            "max_uses": effective.deepseek_max_uses,
            "search_count": effective.deepseek_search_count,
            "key_present": deepseek_key_available(effective),
        },
        "defaults": {
            "deepseek_base_url": DEEPSEEK_OFFICIAL_DEFAULT_BASE,
            "deepseek_search_base_url": DEEPSEEK_SEARCH_API_DEFAULT_BASE,
        },
        # Wording kept in the backend so the page and API agree with the rc.5
        # provider descriptions.
        "descriptions": {
            DEEPSEEK_OFFICIAL: (
                "搜索不按次收费，但每次搜索都会额外消耗模型 token。需要 DeepSeek API Key。"
            ),
            DEEPSEEK_SEARCH_API: "按次收费，由 DeepSeek API Key 支付。",
        },
    }


def _validate(body: WebSearchSettingsBody) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if body.search_provider is not None:
        value = str(body.search_provider).strip().lower()
        if value:
            provider = get_provider(value)
            if provider is None or not provider.can_search:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"未知的网页搜索提供方：{value}。"
                        "请从 Atlas 支持的搜索提供方中选择，或选自动选择。"
                    ),
                )
            value = provider.name
        updates["search_provider"] = value
    for field in ("deepseek_base_url", "deepseek_search_base_url"):
        value = getattr(body, field)
        if value is None:
            continue
        value = str(value).strip().rstrip("/")
        if value and not valid_base_url(value):
            raise HTTPException(
                status_code=422,
                detail=f"{field} 必须以 http:// 或 https:// 开头，并包含主机名。",
            )
        updates[field] = value
    if body.deepseek_model is not None:
        updates["deepseek_model"] = str(body.deepseek_model).strip()
    if body.deepseek_max_uses is not None:
        if not 1 <= body.deepseek_max_uses <= 20:
            raise HTTPException(status_code=422, detail="deepseek_max_uses 必须在 1 到 20 之间。")
        updates["deepseek_max_uses"] = body.deepseek_max_uses
    if body.deepseek_search_count is not None:
        if not 1 <= body.deepseek_search_count <= 50:
            raise HTTPException(
                status_code=422,
                detail="deepseek_search_count 必须在 1 到 50 之间。",
            )
        updates["deepseek_search_count"] = body.deepseek_search_count
    return updates


@websearch_settings_router.get("/api/websearch/settings")
async def get_websearch_settings() -> dict[str, Any]:
    """Effective web-search routing settings plus provider availability (no secrets)."""
    return _payload()


@websearch_settings_router.put("/api/websearch/settings")
async def save_websearch_settings(body: WebSearchSettingsBody) -> dict[str, Any]:
    """Persist the settings page's values; the next search reads them live."""
    updates = _validate(body)
    data = config_module.load_user_settings()
    web = data.get("web") if isinstance(data.get("web"), dict) else {}
    web = {**web, **updates}
    data = {**data, "web": web}
    try:
        config_module.save_user_settings(data)
    except OSError as exc:
        log.warning("websearch.settings_save_failed", error=str(exc))
        raise HTTPException(status_code=500, detail=f"保存网页搜索设置失败：{exc}") from None
    return _payload()


__all__ = ["websearch_settings_router"]
