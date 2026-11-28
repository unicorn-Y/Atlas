"""REST surface for persistent agents (``/api/agents/*``).

Contract: integration-map §5 — list/create/get/patch/delete, heartbeat config,
session lineage, status projection and channel bindings.
The service singleton is module-level; server wiring (``app.state``) happens
during integration via :func:`set_agent_service`. The conversations-store reader
for session lineage is bound via :func:`set_conversation_lookup` (server
lifespan; tests may stub it).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import get_config
from atlas.origin_guard import TOKEN_HEADER, is_trusted
from atlas.persistent_agents import PersistentAgentService
from atlas.persistent_agents.store import BUILTIN_ROLE_IDS

T = TypeVar("T")

log = logging.getLogger("atlas.agent_router")

_service: PersistentAgentService | None = None
#: async conversation_id → metadata dict | None (bound by the server lifespan)
_conversation_lookup: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None


def _require_trusted_origin(request: Request) -> None:
    """Mirror of the app-level OriginGuard rule for standalone mounts."""
    trusted = is_trusted(
        request.headers.get("origin"),
        request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
    )
    if not trusted:
        raise HTTPException(status_code=403, detail="Requests from this origin are not allowed")


router = APIRouter(
    prefix="/api/agents", tags=["agents"], dependencies=[Depends(_require_trusted_origin)],
)


def get_agent_service() -> PersistentAgentService:
    global _service
    if _service is None:
        _service = PersistentAgentService()
    return _service


def set_agent_service(service: PersistentAgentService | None) -> None:
    """Swap the singleton (app.state injection at integration; test isolation)."""
    global _service
    _service = service


def set_conversation_lookup(
    lookup: Callable[[str], Awaitable[dict[str, Any] | None]] | None,
) -> None:
    """Bind the conversations-store reader for session lineage metadata."""
    global _conversation_lookup
    _conversation_lookup = lookup


def _call(fn: Callable[[], T]) -> T:
    try:
        return fn()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'")) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _with_status(service: PersistentAgentService, record: dict[str, Any]) -> dict[str, Any]:
    if record.get("kind") != "persistent":
        return record
    return {**record, "status": service.get_status(record["id"])["status"]}


def _service_from(services: AppServices) -> PersistentAgentService:
    service = services.persistent_agents
    if service is None:
        raise RuntimeError("FastAPI app is missing its persistent-agent service")
    return service


def _refresh_gateway_routing(services: AppServices) -> None:
    """Re-project channel bindings after a mutation (H7 §9.1) — best-effort.

    A binding-level ``permission_mode`` override only reaches the running
    gateway through the routing projection, so binding CRUD re-syncs it without
    a restart. When the gateway is not running (503) or the router is mounted
    standalone, CRUD still succeeds: routing sync is auxiliary state, never
    part of the store contract. Profile-level overrides need no refresh here —
    the bridge reads them live through its ``get_agent`` hook.
    """
    agents = services.persistent_agents
    if agents is None:
        return
    try:
        from atlas.api.channel_router import get_channel_manager
        from atlas.server import _sync_channel_routing
    except ImportError:  # standalone router mount without the app wiring
        return
    try:
        _sync_channel_routing(agents, get_channel_manager())
    except (HTTPException, sqlite3.Error) as exc:
        # Gateway not started yet (503 degraded state) or the agent store read
        # failed; the CRUD result is already committed, so only sync is skipped.
        log.debug("agents.gateway_routing_sync_failed", error=str(exc))


@router.get("")
async def list_agents(
    services: Annotated[AppServices, Depends(get_app_services)],
    include_roles: bool = Query(default=False),
) -> dict[str, Any]:
    service = _service_from(services)
    agents = [
        _with_status(service, record) for record in service.list_agents(include_roles=include_roles)
    ]
    return {"agents": agents}


@router.post("", status_code=201)
async def create_agent(
    req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return _call(lambda: _service_from(services).create(req))


@router.get("/{agent_id}")
async def get_agent(
    agent_id: str, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    service = _service_from(services)
    record = _call(lambda: service.get(agent_id))
    if record is None:
        raise HTTPException(status_code=404, detail=f"agent not found: {agent_id}")
    return _with_status(service, record)


@router.patch("/{agent_id}")
async def patch_agent(
    agent_id: str, req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return _call(lambda: _service_from(services).update(agent_id, req))


@router.delete("/{agent_id}")
async def delete_agent(
    agent_id: str, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, str]:
    if agent_id in BUILTIN_ROLE_IDS:
        raise HTTPException(status_code=409, detail="Built-in profiles cannot be deleted")
    _call(lambda: _service_from(services).delete(agent_id))
    return {"status": "deleted"}


@router.put("/{agent_id}/heartbeat")
async def put_heartbeat(
    agent_id: str, req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    record = _call(lambda: _service_from(services).set_heartbeat(agent_id, req))
    return {"agent_id": agent_id, "heartbeat": record["agent"]["heartbeat"]}


def _gateway_session_rows(agent_id: str, db_path: Path) -> list[dict[str, Any]]:
    """Agent-scoped rows from the gateway session map (read-only).

    The ``channel_sessions`` sqlite table (``atlas.gateway_service.SessionMapper``)
    is the durable ``session_key → conversation_id`` lineage every inbound
    session writes (``agent:<id>:...`` grammar from
    :func:`atlas.persistent_agents.session_key`). Read here directly from the
    same sqlite path — no second map, no write path.
    """
    db_path = Path(db_path).parent / "channels.sqlite"
    if not db_path.is_file():
        return []
    prefix = f"agent:{agent_id}:"
    try:
        db = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = db.execute(
            "SELECT session_key, conversation_id, created_at FROM channel_sessions",
        ).fetchall()
    except sqlite3.Error:
        return []  # table not created yet (gateway never started)
    finally:
        db.close()
    return [
        {"session_key": row[0], "conversation_id": row[1], "created_at": row[2]}
        for row in rows
        if str(row[0]).startswith(prefix)
    ]


@router.get("/{agent_id}/sessions")
async def list_agent_sessions(
    agent_id: str, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Conversation lineage for one agent (``agent:<id>:*`` session keys)."""
    service = _service_from(services)
    _call(lambda: service.get_status(agent_id))  # 404 unless persistent agent
    sessions: list[dict[str, Any]] = []
    db_path = services.config.db_path if services.config is not None else get_config().db_path
    for row in _gateway_session_rows(agent_id, Path(db_path)):
        conversation = None
        lookup = services.agent_conversation_lookup
        if lookup is not None:
            try:
                conversation = await lookup(str(row["conversation_id"]))
            except (OSError, RuntimeError, sqlite3.Error, ValueError):
                conversation = None
        sessions.append({**row, "conversation": conversation})
    return {"agent_id": agent_id, "sessions": sessions}


@router.get("/{agent_id}/status")
async def get_agent_status(
    agent_id: str, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return _call(lambda: _service_from(services).get_status(agent_id))


@router.put("/{agent_id}/status")
async def put_agent_status(
    agent_id: str, req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    status = req.get("status", "")
    error = req.get("error")
    record = _call(lambda: _service_from(services).set_status(agent_id, str(status), error))
    return {"agent_id": agent_id, "status": record["agent"]["last_status"]}


@router.get("/{agent_id}/channels")
async def list_agent_channels(
    agent_id: str, services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    channels = _call(lambda: _service_from(services).list_channels(agent_id))
    return {"agent_id": agent_id, "channels": channels}


@router.post("/{agent_id}/channels", status_code=201)
async def add_agent_channel(
    agent_id: str, req: dict[str, Any], services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    channels = _call(lambda: _service_from(services).add_channel(
        agent_id,
        str(req.get("channel", "")),
        str(req.get("target", "")),
        str(req.get("account", "")),
        permission_mode=req.get("permission_mode"),
        mention_names=req.get("mention_names") if isinstance(req.get("mention_names"), list) else [],
        workspace=req.get("workspace") if isinstance(req.get("workspace"), str) else None,
    ))
    _refresh_gateway_routing(services)
    return {"agent_id": agent_id, "channels": channels}


@router.delete("/{agent_id}/channels")
async def remove_agent_channel(
    agent_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    channel: str = Query(...),
    target: str = Query(...),
    account: str | None = Query(default=None),
) -> dict[str, Any]:
    channels = _call(lambda: _service_from(services).remove_channel(
        agent_id, channel, target, account,
    ))
    _refresh_gateway_routing(services)
    return {"agent_id": agent_id, "channels": channels}


__all__ = [
    "get_agent_service",
    "router",
    "set_agent_service",
    "set_conversation_lookup",
]
