"""MCP resource routes with endpoint implementations imported on demand.

Besides the resource browser routes, this module is the host half of the MCP
Apps bridge. An app page is untrusted sandboxed HTML; every capability it can
reach is a bounded HTTP endpoint here:

* ``POST /api/mcp/apps/tools/call`` - one filtered tool call (existing).
* ``POST /api/mcp/apps/sample`` - model sampling with a server allow-list, a
  token cap and an outer timeout. The response carries text/model only; keys,
  endpoints and route metadata never leave the process.
* ``POST /api/mcp/apps/elicit`` - register an elicitation as a pending approval
  request, so the existing approval/interaction surface owns the user's
  confirmation and the decision is audited exactly once.
* ``POST /api/mcp/apps/log`` - structured, scrubbed, length-limited logging.
* ``POST /api/mcp/apps/resources/subscribe`` / ``unsubscribe`` - forward a
  resource subscription to the already connected MCP session.

All routes resolve the same ``AppServices`` dependency as the rest of the MCP
surface, so OriginGuard/token middleware and the read-only deployment posture
apply unchanged.
"""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import Mapping
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.mcp_resource_contract import (
    McpAppToolCallRequest,
    ResourceReadRequest,
    ResourceTemplateReadRequest,
)
from atlas.mcp.elicitation import ElicitationError, parse_elicitation_schema

router = APIRouter()
log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Bounds. They are deliberately conservative: an MCP App is untrusted content.
# ---------------------------------------------------------------------------

MCP_APP_SAMPLING_MAX_TOKENS = 2048
MCP_APP_SAMPLING_TIMEOUT_SECONDS = 60.0
MCP_APP_SAMPLING_MAX_MESSAGES = 32
MCP_APP_SAMPLING_MAX_INPUT_BYTES = 128 * 1024
MCP_APP_SAMPLING_MAX_PREFERENCES_BYTES = 8 * 1024
MCP_APP_SAMPLING_MAX_MODEL_HINTS = 8
MCP_APP_SAMPLING_MAX_OUTPUT_CHARS = 64 * 1024
MCP_APP_LOG_MAX_MESSAGE_CHARS = 4000
MCP_APP_LOG_MAX_DATA_BYTES = 16 * 1024
MCP_APP_LOG_MAX_LOGGER_CHARS = 128
MCP_APP_ELICIT_MAX_MESSAGE_CHARS = 4000
MCP_APP_ELICIT_MAX_FIELDS = 32
MCP_APP_ELICIT_MAX_SCHEMA_BYTES = 32 * 1024
MCP_APP_RESOURCE_SUBSCRIPTION_TIMEOUT_SECONDS = 10.0
MCP_APP_SERVER_NAME_MAX_CHARS = 256
MCP_APP_URI_MAX_CHARS = 4096

#: MCP logging levels a page may set. ``notice``/``alert``/``emergency`` have
#: no direct structlog method and map onto the closest stdlib level.
MCP_APP_LOG_LEVELS = (
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
)
_LOG_LEVEL_METHOD = {
    "debug": "debug",
    "info": "info",
    "notice": "info",
    "warning": "warning",
    "error": "error",
    "critical": "critical",
    "alert": "critical",
    "emergency": "critical",
}
_RUNNING_STATES = frozenset({"running", "ready", "connected"})


class McpAppSamplingRequest(BaseModel):
    """A bounded ``sampling/createMessage`` request from one app page."""

    model_config = ConfigDict(extra="forbid")

    server_name: str = Field(min_length=1, max_length=MCP_APP_SERVER_NAME_MAX_CHARS)
    messages: list[Any] = Field(min_length=1, max_length=MCP_APP_SAMPLING_MAX_MESSAGES)
    max_tokens: int = Field(default=1024, ge=1)
    system_prompt: str | None = Field(default=None, max_length=MCP_APP_SAMPLING_MAX_INPUT_BYTES)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    stop_sequences: list[str] = Field(default_factory=list, max_length=16)
    model_preferences: dict[str, Any] | None = None


class McpAppElicitRequest(BaseModel):
    """A validated elicitation form that the user must confirm before use."""

    model_config = ConfigDict(extra="forbid")

    server_name: str = Field(min_length=1, max_length=MCP_APP_SERVER_NAME_MAX_CHARS)
    message: str = Field(min_length=1, max_length=MCP_APP_ELICIT_MAX_MESSAGE_CHARS)
    requested_schema: dict[str, Any]
    session_id: str | None = Field(default=None, max_length=MCP_APP_SERVER_NAME_MAX_CHARS)
    timeout_seconds: float = Field(default=300.0, ge=10.0, le=900.0)


class McpAppLogRequest(BaseModel):
    """One structured log line emitted by an app page."""

    model_config = ConfigDict(extra="forbid")

    server_name: str = Field(min_length=1, max_length=MCP_APP_SERVER_NAME_MAX_CHARS)
    level: Literal[
        "debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"
    ] = "info"
    logger: str | None = Field(default=None, max_length=MCP_APP_LOG_MAX_LOGGER_CHARS)
    message: str = Field(min_length=1, max_length=MCP_APP_LOG_MAX_MESSAGE_CHARS)
    data: dict[str, Any] | None = None


class McpAppResourceSubscriptionRequest(BaseModel):
    """Subscribe to (or unsubscribe from) one resource URI of a connected server."""

    model_config = ConfigDict(extra="forbid")

    server_name: str = Field(min_length=1, max_length=MCP_APP_SERVER_NAME_MAX_CHARS)
    uri: str = Field(min_length=1, max_length=MCP_APP_URI_MAX_CHARS)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _manager(services: AppServices) -> Any:
    manager = getattr(services, "mcp_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="MCP runtime is unavailable.")
    return manager


def _server_status(manager: Any, name: str) -> dict[str, Any]:
    """Read one server's status without exposing its configuration.

    ``status_for`` is the manager's public read; the fallback accepts a bare
    ``get_server`` (older fakes) and treats the server as configured but not
    provably running.
    """
    status_for = getattr(manager, "status_for", None)
    if callable(status_for):
        try:
            row = status_for(name)
        except Exception as exc:  # noqa: BLE001 - a missing server is a 404
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}") from exc
        if not isinstance(row, Mapping):
            raise HTTPException(status_code=502, detail="MCP server status is malformed.")
        return dict(row)
    getter = getattr(manager, "get_server", None)
    if callable(getter):
        try:
            spec = getter(name)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}") from exc
        if spec is None:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")
        return {"name": name, "state": "configured"}
    raise HTTPException(status_code=503, detail="MCP runtime is unavailable.")


def _server_running(status: Mapping[str, Any]) -> bool:
    state = str(status.get("state") or "").casefold()
    if state in _RUNNING_STATES:
        return True
    return bool(status.get("connected"))


def _configured_allowlist(services: AppServices, key: str) -> list[str] | None:
    """Read an optional server allow-list; ``None`` means "any configured server"."""
    config = getattr(services, "config", None)
    if config is None:
        try:
            from atlas.config import get_config

            config = get_config()
        except (ImportError, ValueError, OSError):
            config = None
    raw: Any = None
    if config is not None:
        try:
            raw = config.get(key)
        except (AttributeError, TypeError, ValueError):
            raw = None
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name and name not in names:
            names.append(name[:MCP_APP_SERVER_NAME_MAX_CHARS])
    return names


def _authorize_server(services: AppServices, name: str, allowlist_key: str) -> dict[str, Any]:
    """Check that a server is configured, running and (optionally) allow-listed."""
    manager = _manager(services)
    status = _server_status(manager, name)
    if not _server_running(status):
        state = str(status.get("state") or "not running")
        raise HTTPException(status_code=409, detail=f"MCP server is not running (state: {state}).")
    allowed = _configured_allowlist(services, allowlist_key)
    if allowed is not None and name not in allowed:
        raise HTTPException(status_code=403, detail="MCP server is not allowed for MCP Apps.")
    return status


def _json_bytes(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError, UnicodeEncodeError):
        return MCP_APP_SAMPLING_MAX_INPUT_BYTES + 1


def _scrub_text(text: str) -> str:
    """Remove registered and pattern-shaped credentials from provider output."""
    from atlas import secrets_store

    try:
        return secrets_store.scrub_bare_tokens(secrets_store.redact(text))
    except (ImportError, OSError, ValueError, TypeError):
        return text


def _scrub_payload(value: Any) -> Any:
    from atlas import secrets_store

    try:
        return secrets_store.scrub(value)
    except (ImportError, OSError, ValueError, TypeError):
        return "[unscrubbable payload]"


def _model_router(services: AppServices) -> tuple[Any, str]:
    model_mgr = getattr(services, "model_mgr", None)
    if model_mgr is None:
        try:
            from atlas import server

            model_mgr = getattr(server, "model_mgr", None)
        except ImportError:
            model_mgr = None
    router_obj = getattr(model_mgr, "model_router", None)
    if router_obj is None:
        raise HTTPException(status_code=503, detail="Model router is unavailable.")
    selected = str(getattr(model_mgr, "current_model", "") or "")
    if not selected:
        raise HTTPException(status_code=503, detail="No model is selected for sampling.")
    return router_obj, selected


# Category fallbacks mirror the built-in model catalog; explicit `price` metadata
# wins when a model row carries it. Lower cost / higher speed / higher
# intelligence are always the preferred direction.
_MODEL_CATEGORY_COST = {"fast": 1.0, "balanced": 0.55, "flagship": 0.2, "reasoning": 0.2}
_MODEL_CATEGORY_SPEED = {"fast": 1.0, "balanced": 0.55, "flagship": 0.3, "reasoning": 0.25}
_MODEL_CATEGORY_INTELLIGENCE = {"fast": 0.15, "balanced": 0.55, "flagship": 1.0, "reasoning": 0.95}


def _sanitize_model_preferences(value: Any) -> dict[str, Any] | None:
    """Keep only MCP ``ModelPreferences`` names and the three priority knobs."""
    if not isinstance(value, Mapping):
        return None
    cleaned: dict[str, Any] = {}
    raw_hints = value.get("hints")
    if isinstance(raw_hints, list):
        hints: list[dict[str, str]] = []
        for item in raw_hints[:MCP_APP_SAMPLING_MAX_MODEL_HINTS]:
            name = item.strip() if isinstance(item, str) else (
                item.get("name") if isinstance(item, Mapping) else None
            )
            if not isinstance(name, str):
                continue
            name = name.strip()
            if name:
                hints.append({"name": name[:MCP_APP_SERVER_NAME_MAX_CHARS]})
        if hints:
            cleaned["hints"] = hints
    for key in ("costPriority", "speedPriority", "intelligencePriority"):
        raw = value.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        number = float(raw)
        if not math.isfinite(number):
            continue
        cleaned[key] = max(0.0, min(1.0, number))
    return cleaned or None


def _model_metric_scores(model: Mapping[str, Any]) -> tuple[float, float, float]:
    category = str(model.get("category") or "").strip().lower()
    cost = _MODEL_CATEGORY_COST.get(category, 0.5)
    speed = _MODEL_CATEGORY_SPEED.get(category, 0.5)
    intelligence = _MODEL_CATEGORY_INTELLIGENCE.get(category, 0.5)
    price = model.get("price")
    if isinstance(price, Mapping):
        try:
            total = max(0.0, float(price.get("input") or 0) + float(price.get("output") or 0))
        except (TypeError, ValueError):
            total = 0.0
        if total > 0:
            cost = 1.0 / (1.0 + total)
    capabilities = model.get("capabilities")
    if isinstance(capabilities, Mapping) and capabilities.get("supports_reasoning") is True:
        intelligence = min(1.0, intelligence + 0.15)
    return cost, speed, intelligence


def _match_model_hint(models: list[Mapping[str, Any]], hint: str) -> Mapping[str, Any] | None:
    needle = hint.strip().casefold()
    if not needle:
        return None
    for model in models:
        for key in ("id", "name", "litellm_model", "native_model"):
            value = str(model.get(key) or "").strip().casefold()
            if value and value == needle:
                return model
    for model in models:
        for key in ("id", "name", "litellm_model", "native_model"):
            value = str(model.get(key) or "").strip().casefold()
            if value and (value.startswith(needle) or needle.startswith(value)):
                return model
    return None


def _select_sampling_model(
    services: AppServices, preferences: Mapping[str, Any] | None, current: str,
) -> str:
    """Choose a configured model by hint/priority; always fall back to the current model."""
    if not preferences:
        return current
    model_mgr = getattr(services, "model_mgr", None)
    list_models = getattr(model_mgr, "list_models", None)
    if not callable(list_models):
        return current
    try:
        rows = list_models()
    except Exception:  # noqa: BLE001 - a broken catalog must not break sampling
        return current
    models = [
        row for row in rows
        if isinstance(row, Mapping) and str(row.get("id") or "").strip()
    ]
    allowed = _configured_allowlist(services, "mcp.apps.sampling_models")
    if allowed is not None:
        if not allowed:
            return current
        models = [row for row in models if str(row.get("id")) in allowed]
    if not models:
        return current
    by_id = {str(row.get("id")): row for row in models}
    for raw_hint in preferences.get("hints") or []:
        if not isinstance(raw_hint, Mapping):
            continue
        hint = raw_hint.get("name")
        if not isinstance(hint, str):
            continue
        match = _match_model_hint(models, hint)
        if match is not None:
            return str(match.get("id"))
    priorities = {
        key: float(preferences.get(key, 0.0) or 0.0)
        for key in ("costPriority", "speedPriority", "intelligencePriority")
    }
    total_weight = sum(priorities.values())
    if total_weight <= 0:
        return current
    best_id = ""
    best_score = -1.0
    for model_id, model in by_id.items():
        cost, speed, intelligence = _model_metric_scores(model)
        score = (
            priorities["costPriority"] * cost
            + priorities["speedPriority"] * speed
            + priorities["intelligencePriority"] * intelligence
        ) / total_weight
        if score > best_score:
            best_score = score
            best_id = model_id
    return best_id or current


# ---------------------------------------------------------------------------
# Resource browser routes
# ---------------------------------------------------------------------------


@router.get("/api/mcp/resources")
async def list_mcp_resources(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """List resources advertised by live sessions and expose current lifecycle state."""
    from atlas.api.mcp_resources_router import list_mcp_resources as handler

    return await handler(services)


@router.post("/api/mcp/resources/read")
async def read_mcp_resource(
    req: ResourceReadRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Read one URI that the selected connected server currently advertises."""
    from atlas.api.mcp_resources_router import read_mcp_resource as handler

    return await handler(req, services)


@router.get("/api/mcp/resource-templates")
async def list_mcp_resource_templates(
    services: Annotated[AppServices, Depends(get_app_services)],
    server_name: str | None = Query(default=None, max_length=256),
    cursor: str | None = Query(default=None, max_length=4096),
) -> dict[str, Any]:
    """List templates declared by connected MCP servers, one server page at a time."""
    from atlas.api.mcp_resources_router import list_mcp_resource_templates as handler

    return await handler(services, server_name=server_name, cursor=cursor)


@router.post("/api/mcp/resource-templates/read")
async def read_mcp_resource_template(
    req: ResourceTemplateReadRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Expand a declared MCP URI template and return its resource contents."""
    from atlas.api.mcp_resources_router import read_mcp_resource_template as handler

    return await handler(req, services)


@router.post("/api/mcp/apps/tools/call")
async def call_mcp_app_tool(
    req: McpAppToolCallRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Call one MCP server tool on behalf of an explicitly authorized app."""
    manager = getattr(services, "mcp_manager", None)
    if manager is None or not callable(getattr(manager, "call_tool", None)):
        raise HTTPException(status_code=503, detail="MCP runtime is unavailable.")
    try:
        result = await asyncio.wait_for(
            manager.call_tool(req.server_name, req.name, req.arguments), timeout=20.0,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="MCP App tool call timed out.") from exc
    except Exception as exc:  # manager errors are scrubbed by the MCP manager
        status = 404 if "unknown" in type(exc).__name__.lower() else 409
        detail = getattr(exc, "message", None) or str(exc) or "MCP App tool call failed."
        raise HTTPException(status_code=status, detail=str(detail)[:500]) from exc
    return {"server_name": req.server_name, "name": req.name, "result": result}


# ---------------------------------------------------------------------------
# Host-side advanced MCP Apps capabilities
# ---------------------------------------------------------------------------


@router.post("/api/mcp/apps/sample")
async def sample_mcp_app_message(
    req: McpAppSamplingRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Run one ``sampling/createMessage`` request through the local model router.

    The page can neither choose an arbitrary endpoint nor observe credentials:
    the server is checked against the runtime/allow-list, ``maxTokens`` is
    clamped, the request size is bounded and the external call has an outer
    timeout. Only assistant text and the selected model id are returned.
    """
    _authorize_server(services, req.server_name, "mcp.apps.sampling_servers")
    if _json_bytes([req.messages, req.system_prompt]) > MCP_APP_SAMPLING_MAX_INPUT_BYTES:
        raise HTTPException(
            status_code=413, detail="Sampling request exceeds the input size limit.",
        )
    if req.model_preferences is not None \
            and _json_bytes(req.model_preferences) > MCP_APP_SAMPLING_MAX_PREFERENCES_BYTES:
        raise HTTPException(
            status_code=413, detail="Sampling model preferences exceed the size limit.",
        )
    model_preferences = _sanitize_model_preferences(req.model_preferences)

    from atlas.mcp.sampling import SamplingDenied, parse_sampling_request

    params = {
        "messages": req.messages,
        "maxTokens": req.max_tokens,
        "modelPreferences": model_preferences,
        "systemPrompt": req.system_prompt,
        "temperature": req.temperature,
        "stopSequences": req.stop_sequences,
    }
    try:
        sampling = parse_sampling_request(params, max_tokens_cap=MCP_APP_SAMPLING_MAX_TOKENS)
    except SamplingDenied as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc

    router_obj, current_model = _model_router(services)
    selected = _select_sampling_model(services, model_preferences, current_model)
    messages: list[dict[str, Any]] = []
    if sampling.system_prompt:
        messages.append({"role": "system", "content": sampling.system_prompt})
    messages.extend(sampling.messages)
    kwargs: dict[str, Any] = {
        "max_tokens": sampling.max_tokens,
        "timeout": MCP_APP_SAMPLING_TIMEOUT_SECONDS,
    }
    if sampling.temperature is not None:
        kwargs["temperature"] = sampling.temperature
    if sampling.stop_sequences:
        kwargs["stop"] = list(sampling.stop_sequences)

    try:
        complete_for = getattr(router_obj, "complete_for", None)
        if callable(complete_for):
            request = complete_for(selected, "mcp_sampling", messages, **kwargs)
        else:
            resolve = getattr(router_obj, "resolve", None)
            complete = getattr(router_obj, "complete", None)
            if not callable(resolve) or not callable(complete):
                raise HTTPException(status_code=503, detail="Model router is unavailable.")

            async def _complete() -> Any:
                route = await resolve(selected, "mcp_sampling")
                return await complete(route, messages, **kwargs)

            request = _complete()
        result = await asyncio.wait_for(
            request, timeout=MCP_APP_SAMPLING_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="MCP App sampling timed out.") from exc
    except HTTPException:
        raise
    except Exception as exc:  # provider failures are surfaced without secrets
        message = _scrub_text(str(exc) or type(exc).__name__)[:500]
        raise HTTPException(status_code=502, detail=f"MCP App sampling failed: {message}") from exc

    text = str(getattr(result, "text", "") or "")
    if not text:
        text = str(
            getattr(result, "content", "")
            if not isinstance(getattr(result, "content", None), Mapping)
            else (getattr(result, "content") or {}).get("text", "")
        )
    text = _scrub_text(text)[:MCP_APP_SAMPLING_MAX_OUTPUT_CHARS]
    if not text:
        raise HTTPException(status_code=502, detail="MCP App sampling returned no text.")
    model = str(getattr(result, "model", "") or selected)[:MCP_APP_SERVER_NAME_MAX_CHARS]
    return {
        "role": "assistant",
        "content": {"type": "text", "text": text},
        "model": model,
    }


@router.post("/api/mcp/apps/elicit")
async def elicit_mcp_app_input(
    req: McpAppElicitRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Register an elicitation as a pending approval; never auto-accept.

    The returned ``request_id`` is the existing approval request id, so the
    global approval dock, the Inspector and this page's card all settle the
    same ask through ``POST /api/approvals/{id}/decide``. The schema is
    validated before it can reach a UI; secret fields stay marked for masking.
    """
    _authorize_server(services, req.server_name, "mcp.apps.elicit_servers")
    if _json_bytes(req.requested_schema) > MCP_APP_ELICIT_MAX_SCHEMA_BYTES:
        raise HTTPException(status_code=413, detail="Elicitation schema exceeds the size limit.")
    try:
        schema = parse_elicitation_schema(
            {"message": req.message, "requestedSchema": req.requested_schema},
        )
    except ElicitationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc
    if len(schema.fields) > MCP_APP_ELICIT_MAX_FIELDS:
        raise HTTPException(status_code=413, detail="Elicitation schema has too many fields.")

    service = getattr(services, "approval_service", None)
    if service is None:
        try:
            from atlas import server

            service = getattr(server, "approval_service", None)
        except ImportError:
            service = None
    if service is None or not callable(getattr(service, "register_external", None)):
        raise HTTPException(status_code=503, detail="Approval service is unavailable.")

    from atlas.safety.approval_service import ApprovalRisk

    fields = [
        {
            "name": field.name,
            "type": field.kind,
            "title": field.title,
            "description": field.description,
            "required": field.required,
            "choices": list(field.choices or ()),
            "minimum": field.minimum,
            "maximum": field.maximum,
            "pattern": field.pattern,
            "secret": field.secret,
        }
        for field in schema.fields
    ]
    session_id = (req.session_id or f"mcp-app:{req.server_name}")[:MCP_APP_SERVER_NAME_MAX_CHARS]
    call_id = f"mcp-elicit:{uuid.uuid4().hex}"
    request = await service.register_external(
        tool_name="mcp_app_elicit",
        session_id=session_id,
        call_id=call_id,
        reason=f"MCP App（{req.server_name}）请求用户填写：{schema.message[:500]}",
        operation="elicitation",
        risk=ApprovalRisk.MEDIUM,
        arguments={
            "server": req.server_name,
            "message": schema.message,
            "requested_schema": schema.requested_schema,
            "fields": fields,
            "timeout_seconds": req.timeout_seconds,
        },
    )
    outcome_of = getattr(service, "outcome_of", None)
    outcome = outcome_of(request.id) if callable(outcome_of) else None
    if outcome is not None:
        # A NEVER policy settles immediately; fail closed instead of pretending
        # the form is still pending.
        return {
            "request_id": str(request.id),
            "server_name": req.server_name,
            "action": "declined",
            "message": schema.message,
            "requested_schema": schema.requested_schema,
            "fields": fields,
        }
    return {
        "request_id": str(request.id),
        "server_name": req.server_name,
        "action": "pending",
        "message": schema.message,
        "requested_schema": schema.requested_schema,
        "fields": fields,
        "timeout_seconds": req.timeout_seconds,
    }


@router.post("/api/mcp/apps/log")
async def log_mcp_app_message(
    req: McpAppLogRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Write one scrubbed, bounded structured log record for an app page."""
    payload = _scrub_payload(req.data) if req.data else None
    if payload is not None and _json_bytes(payload) > MCP_APP_LOG_MAX_DATA_BYTES:
        raise HTTPException(status_code=413, detail="MCP App log data exceeds the size limit.")
    message = _scrub_text(req.message)[:MCP_APP_LOG_MAX_MESSAGE_CHARS]
    fields: dict[str, Any] = {
        "server": req.server_name,
        "app_logger": (req.logger or "")[:MCP_APP_LOG_MAX_LOGGER_CHARS],
        "source": "mcp-app",
    }
    if payload is not None:
        fields["data"] = payload
    method = getattr(log, _LOG_LEVEL_METHOD[req.level], None)
    if not callable(method):
        method = log.info
    method("mcp_app.log", message=message, **fields)
    return {"logged": True, "level": req.level}


async def _resource_session(services: AppServices, server_name: str, uri: str) -> Any:
    """Resolve only a live session that already belongs to the MCP runtime."""
    from atlas.api.mcp_resources_router import _connected_session, _supports_resources

    client = getattr(services, "mcp_client", None)
    if client is None:
        try:
            from atlas import server

            client = getattr(server, "mcp_client", None)
        except ImportError:
            client = None
    if client is None:
        raise HTTPException(status_code=503, detail="MCP runtime is unavailable.")
    session = _connected_session(client, server_name)
    if session is None:
        raise HTTPException(status_code=409, detail="MCP server is not connected.")
    if not _supports_resources(session):
        raise HTTPException(
            status_code=409, detail="MCP server did not declare the resources capability.",
        )
    if len(uri) > MCP_APP_URI_MAX_CHARS:
        raise HTTPException(status_code=422, detail="Resource URI is too long.")
    return session


@router.post("/api/mcp/apps/resources/subscribe")
async def subscribe_mcp_app_resource(
    req: McpAppResourceSubscriptionRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Ask the connected server to push updates for one URI."""
    session = await _resource_session(services, req.server_name, req.uri)
    subscribe = getattr(session, "subscribe_resource", None)
    if not callable(subscribe):
        raise HTTPException(status_code=409, detail="MCP server does not support subscriptions.")
    try:
        await asyncio.wait_for(
            subscribe(req.uri), timeout=MCP_APP_RESOURCE_SUBSCRIPTION_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="MCP resource subscription timed out.") from exc
    except Exception as exc:  # noqa: BLE001 - protocol errors are bounded
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        raise HTTPException(status_code=502, detail=str(message)[:500]) from exc
    return {"server_name": req.server_name, "uri": req.uri, "subscribed": True}


@router.post("/api/mcp/apps/resources/unsubscribe")
async def unsubscribe_mcp_app_resource(
    req: McpAppResourceSubscriptionRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Stop server-pushed updates for one URI."""
    session = await _resource_session(services, req.server_name, req.uri)
    unsubscribe = getattr(session, "unsubscribe_resource", None)
    if not callable(unsubscribe):
        raise HTTPException(status_code=409, detail="MCP server does not support subscriptions.")
    try:
        await asyncio.wait_for(
            unsubscribe(req.uri), timeout=MCP_APP_RESOURCE_SUBSCRIPTION_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504, detail="MCP resource unsubscription timed out.",
        ) from exc
    except Exception as exc:  # noqa: BLE001
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        raise HTTPException(status_code=502, detail=str(message)[:500]) from exc
    return {"server_name": req.server_name, "uri": req.uri, "unsubscribed": True}
