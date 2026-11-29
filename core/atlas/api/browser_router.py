"""REST surface for the X2 browser runtime (``/api/browser/*``).

Endpoints (shapes fixed by the frontend ``services/x2Api.ts`` client):

- ``POST /handoff``            — resolve a pending ``browser_handoff`` card
- ``GET/POST /settings``       — browser takeover mode (standalone / copied-profile / cdp /
  extension)
- ``POST /recordings``         — start/stop a learned-workflow recording
- ``GET  /recordings/{id}``    — full recording document (steps)
- ``DELETE /recordings/{id}``  — delete one recording
- ``POST /recordings/{id}/to-skill`` — SKILL.md preview (dry_run) or save
- ``GET/POST/DELETE /vault``   — credential vault; entries carry handles only,
  the password appears once in the POST body and is never echoed back.

OriginGuard: the whole ``atlas.server`` app sits behind the ``atlas.origin_guard``
ASGI middleware, which covers every route below once the integration owner mounts
this router.  The ``_require_trusted_origin`` dependency re-applies the same rule
so the router stays safe when mounted standalone (tests, tooling).

Integration note for the owner of ``atlas/server.py``:

- ``app.include_router(browser_router)`` next to the other routers.
- Bind the handoff channel when building a run's X2Context:
  ``X2Context(..., wait_input=atlas.tools.x2.browser.handoff_wait_input)`` so
  ``POST /handoff`` resolutions reach blocked ``browser_handoff`` tool calls.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_optional_app_services
from atlas.browser_use.errors import BrowserSessionError
from atlas.browser_use.ownership import BrowserOwner
from atlas.origin_guard import TOKEN_HEADER, is_trusted

router = APIRouter(prefix="/api/browser", tags=["browser"])

# BrowserPanel publishes its active webview tabs here. Agent tools only read and
# change ownership; renderer tab objects never cross the process boundary.
_USER_TAB_LOCK = threading.RLock()
_USER_TABS: dict[str, dict[str, Any]] = {}
_USER_TAB_COMMANDS: dict[str, dict[str, Any]] = {}
_USER_TAB_COMMAND_QUEUES: dict[str, deque[str]] = {}
# Panel-level commands (currently ``open``) have no claimed tab to target. They
# let the production agent path ask the embedded browser panel to open a URL;
# the panel creates it through the main-process host with ``source: "agent"`` so
# same-origin reuse applies exactly as in ZCode's controlled browser.
_PANEL_COMMANDS: dict[str, dict[str, Any]] = {}
_PANEL_COMMAND_QUEUES: dict[str, deque[str]] = {}
_MAX_PANEL_COMMANDS = 20
# Tabs the agent handed back to the user with ``tab.markDeliverable`` /
# ``tabs.finalize``. Bounded: one record per tab, replaced on re-delivery.
_DELIVERABLES: dict[str, dict[str, Any]] = {}
_MAX_DELIVERABLES = 100


def _require_trusted_origin(request: Request) -> None:
    trusted = is_trusted(
        request.headers.get("origin"), request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
    )
    if not trusted:
        raise HTTPException(status_code=403, detail="Requests from this origin are not allowed")


def list_user_tabs() -> list[dict[str, Any]]:
    with _USER_TAB_LOCK:
        return [dict(tab) for tab in _USER_TABS.values()]


def has_claimed_user_tab() -> bool:
    with _USER_TAB_LOCK:
        return any(tab.get("agent_claimed") for tab in _USER_TABS.values())


def claim_user_tab(tab_id: str) -> dict[str, Any]:
    with _USER_TAB_LOCK:
        tab = _USER_TABS.get(tab_id)
        if tab is None:
            raise ValueError("Unknown user browser tab")
        if tab.get("agent_claimed"):
            raise ValueError("Browser tab is already claimed")
        tab["agent_claimed"] = True
        tab["claimed_at"] = time.time()
        tab["lifecycle"] = "controlled"
        tab["delivered"] = False
        tab["delivered_at"] = None
        _DELIVERABLES.pop(tab_id, None)
        return dict(tab)


def release_user_tab(tab_id: str, *, reason: str = "User reclaimed browser tab") -> dict[str, Any]:
    with _USER_TAB_LOCK:
        tab = _USER_TABS.get(tab_id)
        if tab is None:
            raise ValueError("Unknown user browser tab")
        tab["agent_claimed"] = False
        tab["claimed_at"] = None
        tab["lifecycle"] = "active"
        tab["delivered"] = False
        tab["delivered_at"] = None
        _DELIVERABLES.pop(tab_id, None)
        _cancel_user_tab_commands(tab_id, reason)
        return dict(tab)


def mark_user_tab_deliverable(tab_id: str, *, note: str = "") -> dict[str, Any]:
    """Hand a claimed tab back to the user and remember the delivery.

    The tab stays open: only ownership changes. This mirrors ZCode's
    ``tab.markDeliverable`` / ``tabs.finalize({status: 'deliverable'})`` contract.
    """
    with _USER_TAB_LOCK:
        tab = _USER_TABS.get(tab_id)
        if tab is None:
            raise ValueError("Unknown user browser tab")
        now = time.time()
        tab["agent_claimed"] = False
        tab["claimed_at"] = None
        tab["delivered"] = True
        tab["delivered_at"] = now
        tab["lifecycle"] = "deliverable"
        _cancel_user_tab_commands(tab_id, "Browser tab delivered to the user")
        record = {
            "tab_id": tab_id,
            "url": str(tab.get("url") or ""),
            "title": str(tab.get("title") or ""),
            "note": str(note or "")[:500],
            "delivered_at": now,
        }
        _DELIVERABLES.pop(tab_id, None)
        _DELIVERABLES[tab_id] = record
        while len(_DELIVERABLES) > _MAX_DELIVERABLES:
            _DELIVERABLES.pop(next(iter(_DELIVERABLES)), None)
        return dict(tab)


def mark_user_tab_handoff(tab_id: str) -> dict[str, Any]:
    """Mark a claimed user tab as a human-handoff target without releasing it."""
    with _USER_TAB_LOCK:
        tab = _USER_TABS.get(tab_id)
        if tab is None:
            raise ValueError("Unknown user browser tab")
        tab["lifecycle"] = "handoff"
        tab["handoff_at"] = time.time()
        return dict(tab)


def list_deliverables() -> list[dict[str, Any]]:
    with _USER_TAB_LOCK:
        return [dict(item) for item in _DELIVERABLES.values()]


def _reset_user_tab_state() -> None:
    """Test helper: drop every registered tab, pending command and deliverable."""
    with _USER_TAB_LOCK:
        _USER_TABS.clear()
        _USER_TAB_COMMANDS.clear()
        _USER_TAB_COMMAND_QUEUES.clear()
        _PANEL_COMMANDS.clear()
        _PANEL_COMMAND_QUEUES.clear()
        _DELIVERABLES.clear()


def _cancel_user_tab_commands(tab_id: str, reason: str) -> None:
    for command_id, pending in tuple(_USER_TAB_COMMANDS.items()):
        if pending["tab_id"] != tab_id:
            continue
        pending["result"] = {"success": False, "error": reason}
        pending["event"].set()
        _USER_TAB_COMMANDS.pop(command_id, None)
    _USER_TAB_COMMAND_QUEUES.pop(tab_id, None)


def run_user_tab_command(action: str, payload: dict[str, Any], timeout: float = 25.0) -> dict[str, Any] | None:
    """Queue a bounded command to a claimed renderer; None means no claimed tab exists."""
    allowed = {"navigate", "snapshot", "click", "type", "scroll", "back", "press"}
    if action not in allowed:
        return {"success": False, "error": "Unsupported action for a claimed user tab"}
    if len(str(payload)) > 16_000:
        return {"success": False, "error": "Browser command payload exceeded the size limit"}
    if action == "navigate":
        url = payload.get("url")
        if not isinstance(url, str) or len(url) > 8192 or not url.lower().startswith(("http://", "https://")):
            return {"success": False, "error": "Only bounded HTTP(S) navigation is allowed"}
    if action == "type" and (not isinstance(payload.get("text"), str) or len(payload["text"]) > 12_000):
        return {"success": False, "error": "Typed text exceeded the size limit"}
    with _USER_TAB_LOCK:
        tab_id = next((key for key, tab in _USER_TABS.items() if tab.get("agent_claimed")), None)
        if tab_id is None:
            return None
        queue = _USER_TAB_COMMAND_QUEUES.setdefault(tab_id, deque())
        if len(queue) >= 8 or len(_USER_TAB_COMMANDS) >= 20:
            return {"success": False, "error": "The claimed browser tab command queue is full"}
        event = threading.Event()
        command_id = uuid.uuid4().hex
        item = {"command_id": command_id, "tab_id": tab_id, "action": action, "payload": dict(payload),
                "event": event, "result": None, "created_at": time.monotonic()}
        _USER_TAB_COMMANDS[command_id] = item
        queue.append(command_id)
    if not event.wait(max(0.1, min(timeout, 30.0))):
        with _USER_TAB_LOCK:
            _USER_TAB_COMMANDS.pop(command_id, None)
            queue = _USER_TAB_COMMAND_QUEUES.get(tab_id)
            if queue and command_id in queue:
                queue.remove(command_id)
        return {"success": False, "error": "Timed out waiting for the claimed browser tab"}
    return item["result"] or {"success": False, "error": "The claimed browser tab returned no result"}


def _normalize_agent_open_url(url: Any) -> str | None:
    if not isinstance(url, str) or not url or len(url) > 8192:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    return url.strip()


def _registered_panel_ids() -> list[str]:
    panels: list[str] = []
    for tab_id in _USER_TABS:
        panel_id = tab_id.split(":", 1)[0]
        if panel_id and panel_id not in panels:
            panels.append(panel_id)
    return panels


def run_agent_open_command(
    url: str, *, panel_id: str | None = None, timeout: float = 25.0,
) -> dict[str, Any]:
    """Ask an embedded browser panel to open an agent-owned tab.

    The renderer executes ``open`` through the main-process host with
    ``source: "agent"``; that host reuses the existing same-origin tab instead
    of stacking duplicates.  The command is panel-level because there is no
    claimed tab required to open a new one.
    """
    normalized = _normalize_agent_open_url(url)
    if normalized is None:
        return {"success": False, "error": "Only bounded credential-free HTTP(S) URLs can be opened"}
    with _USER_TAB_LOCK:
        requested = str(panel_id or "").strip()
        target = requested or (_registered_panel_ids() or [None])[0]
        if not target:
            return {"success": False, "error": "No browser panel is registered for agent tabs"}
        queue = _PANEL_COMMAND_QUEUES.setdefault(target, deque())
        if len(queue) >= 8 or len(_PANEL_COMMANDS) >= _MAX_PANEL_COMMANDS:
            return {"success": False, "error": "The browser panel command queue is full"}
        event = threading.Event()
        command_id = uuid.uuid4().hex
        item = {
            "command_id": command_id,
            "panel_id": target,
            "tab_id": "",
            "action": "open",
            "payload": {"url": normalized},
            "event": event,
            "result": None,
            "created_at": time.monotonic(),
        }
        _PANEL_COMMANDS[command_id] = item
        queue.append(command_id)
    if not event.wait(max(0.1, min(timeout, 30.0))):
        with _USER_TAB_LOCK:
            _PANEL_COMMANDS.pop(command_id, None)
            pending_queue = _PANEL_COMMAND_QUEUES.get(target)
            if pending_queue and command_id in pending_queue:
                pending_queue.remove(command_id)
        return {"success": False, "error": "Timed out waiting for the browser panel to open the tab"}
    return item["result"] or {"success": False, "error": "The browser panel returned no result"}


class UserTabRegistration(BaseModel):
    panel_id: str = Field(default="default", min_length=1, max_length=200)
    tab_id: str = Field(min_length=1, max_length=200)
    url: str = Field(default="", max_length=8192)
    title: str = Field(default="", max_length=500)
    agent_claimed: bool = False


class UserTabCommandResult(BaseModel):
    success: bool
    result: Any = None
    error: str = Field(default="", max_length=2000)


class UserTabCommandRequest(BaseModel):
    action: str
    payload: dict[str, Any] = Field(default_factory=dict)


@router.put("/user-tabs", dependencies=[Depends(_require_trusted_origin)])
async def register_user_tabs(req: list[UserTabRegistration]) -> dict[str, Any]:
    if len(req) > 100:
        raise HTTPException(status_code=413, detail="At most 100 browser tabs can be registered at once")
    now = time.time()
    with _USER_TAB_LOCK:
        incoming = {f"{tab.panel_id}:{tab.tab_id}": tab for tab in req}
        panels = {tab.panel_id for tab in req}
        for tab_id in tuple(_USER_TABS):
            if any(tab_id.startswith(f"{panel}:") for panel in panels) and tab_id not in incoming:
                _USER_TABS.pop(tab_id, None)
                _DELIVERABLES.pop(tab_id, None)
                _cancel_user_tab_commands(tab_id, "Browser tab closed")
        for key, item in incoming.items():
            tab_id = key
            old = _USER_TABS.get(tab_id, {})
            _USER_TABS[tab_id] = {
                "tab_id": tab_id, "url": item.url, "title": item.title,
                "agent_claimed": bool(old.get("agent_claimed", False)),
                "claimed_at": old.get("claimed_at"),
                "lifecycle": str(old.get("lifecycle") or "active"),
                "delivered": bool(old.get("delivered", False)),
                "delivered_at": old.get("delivered_at"),
                "updated_at": now,
            }
        return {"tabs": [dict(tab) for tab in _USER_TABS.values()]}


@router.get("/user-tabs", dependencies=[Depends(_require_trusted_origin)])
async def get_user_tabs() -> dict[str, Any]:
    return {"tabs": list_user_tabs()}


@router.delete("/user-tabs/panel/{panel_id}", dependencies=[Depends(_require_trusted_origin)])
async def unregister_user_tab_panel(panel_id: str) -> dict[str, Any]:
    prefix = f"{panel_id}:"
    with _USER_TAB_LOCK:
        removed = [key for key in _USER_TABS if key.startswith(prefix)]
        for key in removed:
            _USER_TABS.pop(key, None)
            _DELIVERABLES.pop(key, None)
            _cancel_user_tab_commands(key, "Browser panel closed")
        for command_id in tuple(_PANEL_COMMAND_QUEUES.pop(panel_id, ())):
            command = _PANEL_COMMANDS.pop(command_id, None)
            if command is not None:
                command["result"] = {"success": False, "error": "Browser panel closed"}
                command["event"].set()
    return {"removed": len(removed)}


@router.get("/user-tabs/panel/{panel_id}/commands/next", dependencies=[Depends(_require_trusted_origin)])
async def next_user_tab_command(panel_id: str) -> dict[str, Any] | None:
    prefix = f"{panel_id}:"
    with _USER_TAB_LOCK:
        # Panel-level agent opens are served before claimed-tab commands: they
        # do not require a claim and target the panel itself.
        panel_queue = _PANEL_COMMAND_QUEUES.get(panel_id)
        while panel_queue:
            command_id = panel_queue.popleft()
            command = _PANEL_COMMANDS.get(command_id)
            if not command:
                continue
            return {
                "command_id": command_id,
                "tab_id": "",
                "action": command["action"],
                "payload": command["payload"],
            }
        for tab_id, queue in tuple(_USER_TAB_COMMAND_QUEUES.items()):
            if not tab_id.startswith(prefix):
                continue
            tab = _USER_TABS.get(tab_id)
            while queue:
                command_id = queue.popleft()
                command = _USER_TAB_COMMANDS.get(command_id)
                if not command:
                    continue
                if not tab or not tab.get("agent_claimed"):
                    command["result"] = {"success": False, "error": "User reclaimed browser tab"}
                    command["event"].set()
                    _USER_TAB_COMMANDS.pop(command_id, None)
                    continue
                return {"command_id": command_id, "tab_id": tab_id, "action": command["action"], "payload": command["payload"]}
    return None


@router.post("/user-tabs/commands/{command_id}/result", dependencies=[Depends(_require_trusted_origin)])
async def complete_user_tab_command(command_id: str, req: UserTabCommandResult) -> dict[str, Any]:
    with _USER_TAB_LOCK:
        panel_command = _PANEL_COMMANDS.get(command_id)
        if panel_command is not None:
            result = req.result if req.success else {"error": req.error or "Browser command failed"}
            if len(str(result)) > 50_000:
                result = {"error": "Browser result exceeded the size limit"}
                req.success = False
            panel_command["result"] = (
                {"success": req.success, "result": result}
                if req.success
                else {"success": False, **result}
            )
            panel_command["event"].set()
            _PANEL_COMMANDS.pop(command_id, None)
            return {"accepted": True}
        command = _USER_TAB_COMMANDS.get(command_id)
        if command is None:
            raise HTTPException(status_code=404, detail="Command expired or was cancelled")
        tab = _USER_TABS.get(command["tab_id"])
        if not tab or not tab.get("agent_claimed"):
            _cancel_user_tab_commands(command["tab_id"], "User reclaimed browser tab")
            raise HTTPException(status_code=409, detail="User reclaimed browser tab")
        result = req.result if req.success else {"error": req.error or "Browser command failed"}
        if len(str(result)) > 50_000:
            result = {"error": "Browser result exceeded the size limit"}
            req.success = False
        command["result"] = {"success": req.success, "result": result} if req.success else {"success": False, **result}
        command["event"].set()
        _USER_TAB_COMMANDS.pop(command_id, None)
    return {"accepted": True}


class AgentTabOpenRequest(BaseModel):
    url: str = Field(min_length=1, max_length=8192)
    panel_id: str | None = Field(default=None, max_length=200)


@router.post("/user-tabs/open", dependencies=[Depends(_require_trusted_origin)])
async def open_agent_tab(req: AgentTabOpenRequest) -> dict[str, Any]:
    """Open a URL in the embedded browser as an agent tab (production path).

    The renderer creates it through the main-process host with ``source:
    "agent"``, so same-origin reuse applies; the tab stays user-visible after
    the run and can be claimed or delivered like any user tab.
    """
    return await asyncio.to_thread(
        run_agent_open_command, req.url, panel_id=req.panel_id,
    )


@router.post("/user-tabs/{tab_id}/claim", dependencies=[Depends(_require_trusted_origin)])
async def claim_user_tab_endpoint(tab_id: str) -> dict[str, Any]:
    try:
        return claim_user_tab(tab_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/user-tabs/{tab_id}/release", dependencies=[Depends(_require_trusted_origin)])
async def release_user_tab_endpoint(tab_id: str) -> dict[str, Any]:
    try:
        return release_user_tab(tab_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/user-tabs/{tab_id}/deliverable", dependencies=[Depends(_require_trusted_origin)])
async def mark_user_tab_deliverable_endpoint(tab_id: str, note: str = "") -> dict[str, Any]:
    """Release a claimed tab back to its panel as a deliverable (stays open)."""
    try:
        return mark_user_tab_deliverable(tab_id, note=note)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/user-tabs/deliverables", dependencies=[Depends(_require_trusted_origin)])
async def get_user_tab_deliverables() -> dict[str, Any]:
    return {"deliverables": list_deliverables()}

# Injectable credential-vault store (Hermes ``agent.vault_store.VaultStore`` by
# default; tests install a fake).  The store protocol used here: add_item,
# list_items, remove_item.
_vault_store_factory: Callable[[], Any] | None = None


def set_vault_store_factory(factory: Callable[[], Any] | None) -> None:
    """Override the vault store builder (tests, custom wiring)."""
    global _vault_store_factory
    _vault_store_factory = factory


def _vault_store(services: Any = None) -> Any:
    """The credential vault: container first, then module override, then default.

    ``AppServices.vault_store_factory`` existed as a declared-but-never-read
    field, so an application that wired a vault store there was silently served
    the process default instead. Reading the container first makes the wiring
    real; ``set_vault_store_factory`` stays for tests and standalone mounts.
    """
    supplier = getattr(services, "vault_store_factory", None)
    if callable(supplier):
        return supplier()
    if _vault_store_factory is not None:
        return _vault_store_factory()
    from atlas.engine.agent.vault_store import get_vault_store

    return get_vault_store()


# ---------------------------------------------------------------------------
# Handoff resolution
# ---------------------------------------------------------------------------
class HandoffResolution(BaseModel):
    run_id: str
    resolution: str  # open_panel | done | give_up


@router.post("/handoff", dependencies=[Depends(_require_trusted_origin)])
async def resolve_handoff_endpoint(req: HandoffResolution) -> dict[str, Any]:
    """Resolve a pending browser handoff card (browser.handoff_required)."""
    from atlas.tools.x2 import pending as x2pending
    from atlas.tools.x2.browser import resolve_handoff

    if req.resolution not in {"open_panel", "done", "give_up"}:
        raise HTTPException(status_code=422, detail="resolution 必须是 open_panel / done / give_up")
    broker_resolved = resolve_handoff(req.run_id, req.resolution)
    # The run-scoped X2Context blocks on the pending registry, not the broker:
    # both channels are resolved so either wiring resumes the blocked tool call.
    pending_resolved = x2pending.resolve(req.run_id, req.resolution)
    if not (broker_resolved or pending_resolved):
        raise HTTPException(status_code=404, detail="该运行没有等待中的人工交接")
    return {"status": "ok", "run_id": req.run_id, "resolution": req.resolution}


# ---------------------------------------------------------------------------
# Takeover settings (设置 → 浏览器)
# ---------------------------------------------------------------------------
class BrowserSettingsRequest(BaseModel):
    mode: str | None = None
    cdp_url: str | None = None
    proxy: str | None = None
    profile_browser: str | None = None
    profile: str | None = None
    profile_sync_interval_minutes: int | None = None
    incognito: bool | None = None


@router.get("/settings", dependencies=[Depends(_require_trusted_origin)])
async def get_settings() -> dict[str, Any]:
    from pathlib import Path

    from atlas.browser_use.runtime import get_runtime
    from atlas.tools.x2.browser import get_browser_settings
    # The runtime owns the single loopback start path; the settings page asks
    # it to ensure the bridge exists so a first-time pairing flow works.
    extension = get_runtime().extension_info(start=True)
    manifest_path = Path(extension["extension_path"]) / "manifest.json"
    try:
        import json
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        extension.update({"installed": True, "version": str(manifest.get("version", "")),
                         "manifest_version": manifest.get("manifest_version")})
    except (OSError, ValueError):
        extension.update({"installed": False, "version": "", "manifest_version": None})
    return {**get_browser_settings(), "extension": extension}


@router.post("/settings", dependencies=[Depends(_require_trusted_origin)])
async def save_settings(req: BrowserSettingsRequest) -> dict[str, Any]:
    from atlas.tools.x2.browser import apply_browser_settings

    try:
        return apply_browser_settings(
            mode=req.mode or "", cdp_url=req.cdp_url or "", proxy=req.proxy or "",
            profile_browser=req.profile_browser, profile=req.profile,
            profile_sync_interval_minutes=req.profile_sync_interval_minutes,
            incognito=req.incognito)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/extension/disconnect", dependencies=[Depends(_require_trusted_origin)])
async def disconnect_extension() -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    # Release extension-owned sessions first, then the single bridge socket.
    released = await get_runtime().disconnect_extension()
    return {"connected": False, "released": released["released"]}


@router.post("/connection-check", dependencies=[Depends(_require_trusted_origin)])
async def browser_connection_check() -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    endpoint, error = await get_runtime().probe_cdp()
    return {"connected": endpoint is not None, "endpoint": endpoint, "error": error}


# ---------------------------------------------------------------------------
# Unified browser runtime sessions (PACK-32)
# ---------------------------------------------------------------------------
class BrowserSessionRef(BaseModel):
    session_id: str = Field(min_length=1, max_length=200)
    run_id: str = Field(default="", max_length=200)
    task_id: str = Field(default="", max_length=200)


class BrowserSessionOpenRequest(BrowserSessionRef):
    url: str | None = Field(default=None, max_length=8192)
    backend: str | None = Field(default=None, max_length=40)
    headless: bool = True


class BrowserNavigateRequest(BrowserSessionRef):
    url: str = Field(min_length=1, max_length=8192)


class BrowserClickRequest(BrowserSessionRef):
    ref: str = Field(min_length=1, max_length=1024)


class BrowserTypeRequest(BrowserSessionRef):
    ref: str = Field(min_length=1, max_length=1024)
    text: str = Field(default="", max_length=100_000)


class BrowserRunRef(BaseModel):
    run_id: str = Field(min_length=1, max_length=200)


_RUNTIME_ERROR_STATUS = {
    "BROWSER_URL_REJECTED": 400,
    "BROWSER_DRIVER_UNAVAILABLE": 503,
    "BROWSER_UNSUPPORTED_ACTION": 422,
    "BROWSER_ACTION_FAILED": 422,
    "BROWSER_FOREIGN_SESSION": 409,
    "BROWSER_LOCKED": 409,
    "BROWSER_OWNER_NOT_LIVE": 409,
    "BROWSER_CLOSED": 409,
    "BROWSER_IDLE_TIMEOUT": 409,
    "BROWSER_CLEANUP_FAILED": 500,
}


def _runtime_http_error(exc: BrowserSessionError) -> HTTPException:
    return HTTPException(
        status_code=_RUNTIME_ERROR_STATUS.get(exc.code, 500), detail=exc.to_dict(),
    )


def _owner(req: BrowserSessionRef) -> BrowserOwner:
    try:
        return BrowserOwner(
            session_id=req.session_id.strip(), run_id=req.run_id.strip(),
            task_id=req.task_id.strip(),
        )
    except BrowserSessionError as exc:
        raise HTTPException(status_code=422, detail=exc.to_dict()) from exc


@router.post("/session/open", dependencies=[Depends(_require_trusted_origin)])
async def open_browser_session(req: BrowserSessionOpenRequest) -> dict[str, Any]:
    """Open (once) the owner's browser and optionally navigate it."""
    from atlas.browser_use.runtime import get_runtime
    try:
        return await get_runtime().open(
            _owner(req), url=req.url, backend=req.backend,
            options={"headless": req.headless},
        )
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.post("/session/navigate", dependencies=[Depends(_require_trusted_origin)])
async def navigate_browser_session(req: BrowserNavigateRequest) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    try:
        return await get_runtime().navigate(_owner(req), req.url)
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.post("/session/snapshot", dependencies=[Depends(_require_trusted_origin)])
async def snapshot_browser_session(req: BrowserSessionRef) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    try:
        return await get_runtime().snapshot(_owner(req))
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.post("/session/click", dependencies=[Depends(_require_trusted_origin)])
async def click_browser_session(req: BrowserClickRequest) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    try:
        return await get_runtime().click(_owner(req), req.ref)
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.post("/session/type", dependencies=[Depends(_require_trusted_origin)])
async def type_browser_session(req: BrowserTypeRequest) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    try:
        return await get_runtime().type(_owner(req), req.ref, req.text)
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.post("/session/close", dependencies=[Depends(_require_trusted_origin)])
async def close_browser_session(req: BrowserSessionRef) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    try:
        return {"closed": await get_runtime().close(_owner(req))}
    except BrowserSessionError as exc:
        raise _runtime_http_error(exc) from exc


@router.delete("/session/{session_id}", dependencies=[Depends(_require_trusted_origin)])
async def release_browser_session(session_id: str, run_id: str = "") -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    runtime = get_runtime()
    if run_id:
        released = await runtime.release_run(run_id)
    else:
        released = await runtime.release_session(session_id)
    return {"released": released}


@router.post("/run/close", dependencies=[Depends(_require_trusted_origin)])
async def close_browser_run(req: BrowserRunRef) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    return {"released": await get_runtime().release_run(req.run_id)}


@router.get("/runtime/ownership", dependencies=[Depends(_require_trusted_origin)])
async def browser_runtime_ownership() -> dict[str, Any]:
    """Ownership table for diagnostics: every owner and its resource counts."""
    from atlas.browser_use.runtime import get_runtime
    runtime = get_runtime()
    stats = runtime.stats()
    return {
        "owners": runtime.ownership(),
        "resources": stats["resources"],
        "provider": stats["provider"],
        "bridge": stats["bridge"],
    }


@router.get("/runtime/status", dependencies=[Depends(_require_trusted_origin)])
async def browser_runtime_status() -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    return get_runtime().stats()


@router.post("/runtime/sweep", dependencies=[Depends(_require_trusted_origin)])
async def sweep_browser_runtime(timeout: float | None = None) -> dict[str, Any]:
    from atlas.browser_use.runtime import get_runtime
    reclaimed = await get_runtime().reap_idle(timeout=timeout)
    return {"reclaimed": [owner.as_dict() for owner in reclaimed]}


# ---------------------------------------------------------------------------
# Learned-workflow recordings
# ---------------------------------------------------------------------------
class RecordingControlRequest(BaseModel):
    action: str  # start | stop
    recording_id: str | None = None


class BrowserUserStepRequest(BaseModel):
    action: str
    url: str = ""
    selector: str = ""
    target: str = ""
    value: str | None = None
    password_field: bool = False


def _recording_summary(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "recording_id": doc.get("recording_id"),
        "status": doc.get("status"),
        "site": doc.get("site", ""),
        "step_count": len(doc.get("steps") or []),
    }


@router.post("/recordings", dependencies=[Depends(_require_trusted_origin)])
async def control_recording(req: RecordingControlRequest) -> dict[str, Any]:
    from atlas.tools.x2.browser import get_runtime

    if req.action == "start":
        doc = get_runtime().start_recording()
        return _recording_summary(doc)
    if req.action == "stop":
        doc = get_runtime().stop_recording()
        if doc is None:
            raise HTTPException(status_code=409, detail="当前没有进行中的浏览器录制")
        return _recording_summary(doc)
    raise HTTPException(status_code=422, detail="action 必须是 start 或 stop")


@router.get("/recordings/{recording_id}", dependencies=[Depends(_require_trusted_origin)])
async def get_recording(recording_id: str) -> dict[str, Any]:
    from atlas.tools.x2.browser import get_runtime

    doc = get_runtime().recordings.load(recording_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"没有 id 为 {recording_id!r} 的浏览器录制")
    return {**doc, "step_count": len(doc.get("steps") or [])}


@router.post("/recordings/{recording_id}/steps", dependencies=[Depends(_require_trusted_origin)])
async def append_user_recording_step(
    recording_id: str, req: BrowserUserStepRequest,
) -> dict[str, Any]:
    """Persist an interaction recorded in the embedded webview by its user."""
    from atlas.tools.x2.browser import get_runtime
    from atlas.tools.x2.recording import Recorder

    if req.action not in {"navigate", "click", "type", "wait"}:
        raise HTTPException(status_code=422, detail="unsupported browser recording action")
    runtime = get_runtime()
    doc = runtime.recordings.load(recording_id)
    if doc is None or doc.get("status") != "recording":
        raise HTTPException(status_code=404, detail="recording is not active")
    if req.action == "navigate":
        params = {"url": req.url[:4096]}
    elif req.action == "wait":
        params = {"reason": req.target[:256]}
    elif req.action == "click":
        params = {"selector": req.selector[:1024], "target": req.target[:300]}
    else:
        params = {
            "selector": req.selector[:1024], "target": req.target[:300],
            "password_field": req.password_field,
        }
        if not req.password_field and req.value is not None:
            params["text"] = req.value[:2000]
    step = Recorder(doc, runtime.recordings).record(req.action, params)
    return {"step": step, "step_count": len(doc.get("steps") or [])}


@router.delete("/recordings/{recording_id}", dependencies=[Depends(_require_trusted_origin)])
async def delete_recording(recording_id: str) -> dict[str, Any]:
    from atlas.tools.x2.browser import get_runtime

    if not get_runtime().recordings.delete(recording_id):
        raise HTTPException(status_code=404, detail=f"没有 id 为 {recording_id!r} 的浏览器录制")
    return {"status": "ok"}


class ToSkillRequest(BaseModel):
    dry_run: bool = True
    save: bool = False
    name: str | None = None


@router.post("/recordings/{recording_id}/to-skill", dependencies=[Depends(_require_trusted_origin)])
async def recording_to_skill(recording_id: str, req: ToSkillRequest) -> dict[str, Any]:
    from atlas.tools.x2.browser import get_runtime
    from atlas.tools.x2.recording import to_skill_bundle

    doc = get_runtime().recordings.load(recording_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"没有 id 为 {recording_id!r} 的浏览器录制")
    bundle = to_skill_bundle(doc, name=req.name or "")
    # 默认仍是纯预览（前端 dry_run 契约不变）；save=true 或显式 dry_run=false 才落盘。
    if not (req.save or not req.dry_run):
        return {"name": bundle["name"], "description": bundle["description"],
                "skill_md": bundle["skill_md"], "steps": bundle["steps"]}
    # 保存：写入用户技能目录（与市场安装同一布局 <user skills>/community/<name>），
    # 并经 register_local 以 origin_kind=local_recorded 记入唯一注册表。
    from atlas.api.skills_market_router import _http_error, save_local_skill_bundle
    from atlas.skills.market import MarketError

    def persist() -> dict[str, Any]:
        return save_local_skill_bundle(
            bundle["name"], {"SKILL.md": bundle["skill_md"]},
            origin_kind="local_recorded",
            reason=f"X2 浏览器录制保存为技能（录制 {doc.get('recording_id')}）")

    try:
        result = await asyncio.to_thread(persist)
    except MarketError as exc:
        raise _http_error(exc) from None
    return {"saved": True, "skill": bundle["name"], "skill_id": bundle["name"],
            "name": bundle["name"], "version": result["version"],
            "path": result["path"], "origin_kind": "local_recorded",
            "skill_md": bundle["skill_md"]}


# ---------------------------------------------------------------------------
# Browser operation videos (real WebM produced by the agent-browser recorder)
# ---------------------------------------------------------------------------
_VIDEO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.webm$")
_VIDEO_UPLOAD_MAX_BYTES = 256 * 1024 * 1024


def _video_recordings_dir() -> Path:
    from atlas.engine.atlas_constants import get_atlas_dir

    return get_atlas_dir("cache/browser_recordings", "browser_recordings")


def _video_metadata(path: Path) -> dict[str, Any]:
    """Read the sidecar the compat recorder writes, tolerating older bare files."""
    meta: dict[str, Any] = {}
    try:
        raw = path.with_suffix(".json").read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            meta = parsed
    except (OSError, ValueError, TypeError):
        meta = {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    return {
        "recording_id": str(meta.get("recording_id") or path.stem),
        "session_id": str(meta.get("session_id") or ""),
        "task_id": str(meta.get("task_id") or ""),
        "status": str(meta.get("status") or "available"),
        "name": path.name,
        "path": str(path),
        "size_bytes": stat.st_size,
        "modified_at": stat.st_mtime,
        "mime_type": "video/webm",
    }


@router.get("/video-recordings", dependencies=[Depends(_require_trusted_origin)])
async def list_video_recordings(session_id: str = "") -> dict[str, Any]:
    """List real browser operation videos, newest first, optionally by session."""
    directory = _video_recordings_dir()
    recordings: list[dict[str, Any]] = []
    try:
        candidates = sorted(directory.glob("*.webm"), key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        candidates = []
    for path in candidates[:500]:
        item = _video_metadata(path)
        if not item:
            continue
        if session_id and item["session_id"] != session_id and item["task_id"] != session_id:
            continue
        recordings.append(item)
    return {"recordings": recordings, "session_id": session_id}


class BrowserVideoUploadRequest(BaseModel):
    data_base64: str = Field(min_length=16, max_length=360_000_000)
    name: str | None = Field(default=None, max_length=200)
    session_id: str = Field(default="", max_length=200)
    task_id: str = Field(default="", max_length=200)


@router.post("/video-recordings", dependencies=[Depends(_require_trusted_origin)])
async def upload_video_recording(req: BrowserVideoUploadRequest) -> dict[str, Any]:
    """Persist a WebM produced by the embedded browser's MediaRecorder."""
    try:
        payload = base64.b64decode(req.data_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid WebM payload: {exc}") from None
    if len(payload) < 4 or len(payload) > _VIDEO_UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="WebM recording is empty or exceeds the size limit")
    if not payload.startswith(b"\x1aE\xdf\xa3"):
        raise HTTPException(status_code=422, detail="Payload is not a WebM (EBML) file")
    directory = _video_recordings_dir()
    directory.mkdir(parents=True, exist_ok=True)
    stem = _safe_export_stem(req.name or "browser-recording")
    name = f"{stem}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.webm"
    path = directory / name
    await asyncio.to_thread(path.write_bytes, payload)
    recording_id = path.stem
    meta = {
        "recording_id": recording_id,
        "session_id": req.session_id,
        "task_id": req.task_id,
        "status": "available",
        "started_at": None,
        "stopped_at": time.time(),
    }
    await asyncio.to_thread(
        path.with_suffix(".json").write_text,
        json.dumps(meta, ensure_ascii=False),
        encoding="utf-8",
    )
    return {"ok": True, **_video_metadata(path)}


@router.get("/video-recordings/{name}", dependencies=[Depends(_require_trusted_origin)])
async def get_video_recording(name: str) -> FileResponse:
    """Serve one WebM recording by file name (traversal-safe, .webm only)."""
    if not _VIDEO_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid browser video file name")
    path = _video_recordings_dir() / name
    try:
        resolved = path.resolve()
        resolved.relative_to(_video_recordings_dir().resolve())
    except (OSError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid browser video file path") from None
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="Browser video recording was not found")
    return FileResponse(resolved, media_type="video/webm", filename=name)


# ---------------------------------------------------------------------------
# Credential vault (handles only; passwords write-only)
# ---------------------------------------------------------------------------
class VaultNewEntry(BaseModel):
    label: str
    username: str | None = None
    password: str
    url: str | None = None


def _vault_entry(meta: Any) -> dict[str, Any]:
    """VaultItemMeta (or dict) -> frontend VaultEntry shape — never a secret."""
    if hasattr(meta, "to_dict"):
        meta = meta.to_dict()
    return {
        "id": str(meta.get("id") or ""),
        "label": str(meta.get("label") or ""),
        "username": str(meta.get("identifier") or ""),
        "url": str(meta.get("origin") or ""),
        "created_at": str(meta.get("created_at") or ""),
        "kind": str(meta.get("kind") or "login"),
        "login_method": (
            meta.get("login_method") if isinstance(meta.get("login_method"), dict) else None
        ),
    }


@router.get("/vault", dependencies=[Depends(_require_trusted_origin)])
async def list_vault_entries(
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    store = await asyncio.to_thread(_vault_store, services)
    metas = await asyncio.to_thread(store.list_items)
    return {"entries": [_vault_entry(meta) for meta in metas]}


@router.post("/vault", dependencies=[Depends(_require_trusted_origin)])
async def add_vault_entry(
    req: VaultNewEntry,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    if not req.label.strip():
        raise HTTPException(status_code=422, detail="label 不能为空")
    if not req.password:
        raise HTTPException(status_code=422, detail="password 不能为空")
    if not (req.url or "").strip():
        raise HTTPException(status_code=422, detail="网站 origin 不能为空，例如 https://example.com")
    store = await asyncio.to_thread(_vault_store, services)
    try:
        meta = await asyncio.to_thread(
            store.add_item,
            "login",
            req.label.strip(),
            {
                "identifier_type": "username",
                "identifier": (req.username or "").strip(),
                "password": req.password,
            },
            (req.url or "").strip() or None,
            login_method={"fields": {"identifier": "username", "password": "current-password"},
                          "confirm_before_fill": True, "source": "Atlas 设置"},
        )
    except Exception as exc:  # noqa: BLE001 - vault errors carry no secret values
        raise HTTPException(status_code=400, detail=f"凭据保存失败：{exc}") from exc
    return _vault_entry(meta)


@router.delete("/vault/{item_id}", dependencies=[Depends(_require_trusted_origin)])
async def delete_vault_entry(
    item_id: str,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    store = await asyncio.to_thread(_vault_store, services)
    removed = await asyncio.to_thread(store.remove_item, item_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"没有 id 为 {item_id!r} 的凭据条目")
    return {"status": "ok"}


class VaultRotateRequest(BaseModel):
    password: str


@router.get("/vault/import-candidates", dependencies=[Depends(_require_trusted_origin)])
async def list_browser_password_candidates(browser: str = "chrome") -> dict[str, Any]:
    """List metadata from a local Chromium password manager; never return passwords."""
    from atlas.engine.agent.browser_password_import import list_candidates, list_profiles
    try:
        profiles = await asyncio.to_thread(list_profiles, browser)
        candidates = await asyncio.to_thread(list_candidates, browser)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"browser": browser, "profiles": [{"id": p.id, "label": p.label} for p in profiles],
            "candidates": candidates}


class VaultImportRequest(BaseModel):
    browser: str = "chrome"
    selected_ids: list[str]
    overwrite_confirmed: bool = False
    import_token: str | None = None


@router.post("/vault/import", dependencies=[Depends(_require_trusted_origin)])
async def import_browser_passwords(
    req: VaultImportRequest,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    """Import only explicitly selected browser rows into the encrypted local vault."""
    if len(req.selected_ids) > 500 or any(len(item) > 64 for item in req.selected_ids):
        raise HTTPException(status_code=422, detail="选择的条目数量或标识无效")
    from atlas.engine.agent.browser_password_import import import_selected
    store = await asyncio.to_thread(_vault_store, services)
    existing: dict[str, str] = {}
    for meta in await asyncio.to_thread(store.list_items):
        data = meta.to_dict() if hasattr(meta, "to_dict") else meta
        if data.get("kind") == "login" and data.get("origin"):
            key = f"{data['origin']}\0{data.get('identifier') or ''}"
            existing[key] = str(data.get("id") or "")
    try:
        result = await asyncio.to_thread(import_selected, req.browser, req.selected_ids, store,
                                         existing_origins=existing,
                                         overwrite_confirmed=req.overwrite_confirmed)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


class VaultCsvPreviewRequest(BaseModel):
    source: str = "Chrome / Edge CSV"
    csv_text: str


@router.post("/vault/import-preview", dependencies=[Depends(_require_trusted_origin)])
async def preview_browser_password_csv(
    req: VaultCsvPreviewRequest,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    """Keep an explicitly chosen password export in process memory for 15 minutes."""
    from atlas.engine.agent.browser_password_csv import preview_csv
    try:
        return await asyncio.to_thread(preview_csv, req.source, req.csv_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/vault/import-selected", dependencies=[Depends(_require_trusted_origin)])
async def import_selected_browser_passwords(
    req: VaultImportRequest,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, Any]:
    if not req.import_token:
        raise HTTPException(status_code=422, detail="缺少导入预览标识")
    from atlas.engine.agent.browser_password_csv import import_selected
    store = await asyncio.to_thread(_vault_store, services)
    try:
        return await asyncio.to_thread(import_selected, req.import_token, req.selected_ids, store,
                                       overwrite_confirmed=req.overwrite_confirmed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/vault/{item_id}/password", dependencies=[Depends(_require_trusted_origin)])
async def rotate_vault_password(
    item_id: str,
    req: VaultRotateRequest,
    services: AppServices | None = Depends(get_optional_app_services),
) -> dict[str, bool]:
    if not req.password:
        raise HTTPException(status_code=422, detail="password is required")
    store = await asyncio.to_thread(_vault_store, services)
    try:
        updated = await asyncio.to_thread(store.rotate_login_password, item_id, req.password)
    except Exception as exc:  # noqa: BLE001 - vault errors contain metadata only
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="vault entry not found")
    return {"updated": True}


# ---------------------------------------------------------------------------
# Browser page export (PNG / PDF)
#
# The embedded browser captures PNG through `webContents.capturePage()` and PDF
# through `webContents.printToPDF()` in the Electron main process.  The renderer
# posts the bounded result here so exports also land in the workspace
# `artifacts/browser/exports` folder (or the process data directory when no
# workspace is active) and can be opened like any other Atlas artifact.
# ---------------------------------------------------------------------------
_EXPORT_LIMIT_BYTES = {"png": 25 * 1024 * 1024, "pdf": 64 * 1024 * 1024}
_EXPORT_MAGIC = {"png": b"\x89PNG\r\n\x1a\n", "pdf": b"%PDF-"}
_EXPORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.(?:png|pdf)$")


def browser_exports_dir() -> Path:
    """Directory for exports that have no workspace of their own."""
    from atlas.engine.atlas_constants import get_atlas_dir

    return Path(get_atlas_dir("cache/browser_exports", "browser_exports"))


def _safe_export_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-._")[:96]
    return stem or "browser-page"


def _decode_export_payload(req: "BrowserPageExportRequest") -> bytes:
    fmt = req.format.strip().lower()
    if fmt not in _EXPORT_LIMIT_BYTES:
        raise HTTPException(status_code=422, detail="format must be png or pdf")
    raw = req.data_base64 or ""
    if not raw and req.data_url:
        if not req.data_url.lower().startswith(f"data:image/{'png' if fmt == 'png' else 'pdf'};base64,"):
            # Some exporters use application/pdf rather than image/pdf.
            prefix = f"data:application/pdf;base64," if fmt == "pdf" else ""
            if not prefix or not req.data_url.lower().startswith(prefix):
                raise HTTPException(status_code=422, detail="data_url is not a base64 export payload")
        raw = req.data_url.split(",", 1)[1] if "," in req.data_url else ""
    if not raw:
        raise HTTPException(status_code=422, detail="data_base64 or data_url is required")
    if len(raw) > (_EXPORT_LIMIT_BYTES[fmt] * 4 // 3) + 16:
        raise HTTPException(status_code=413, detail="Browser export exceeds the size limit")
    try:
        payload = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid base64 export payload: {exc}") from None
    if not payload or len(payload) > _EXPORT_LIMIT_BYTES[fmt]:
        raise HTTPException(status_code=413, detail="Browser export is empty or exceeds the size limit")
    if not payload.startswith(_EXPORT_MAGIC[fmt]):
        raise HTTPException(status_code=422, detail=f"Payload is not a valid {fmt.upper()} file")
    return payload


def _export_workspace_root(workspace: str | None) -> Path | None:
    """Only local existing directories are accepted; SSH workspaces stay remote."""
    raw = str(workspace or "").strip()
    if not raw or raw.startswith("ssh://"):
        return None
    candidate = Path(raw).expanduser()
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


class BrowserPageExportRequest(BaseModel):
    format: str = "png"
    data_base64: str | None = Field(default=None, max_length=90_000_000)
    data_url: str | None = Field(default=None, max_length=90_000_000)
    filename: str | None = Field(default=None, max_length=200)
    workspace: str | None = Field(default=None, max_length=4096)


@router.post("/page-export", dependencies=[Depends(_require_trusted_origin)])
async def export_browser_page(req: BrowserPageExportRequest) -> dict[str, Any]:
    """Persist one real PNG/PDF page capture and return its artifact location."""
    fmt = req.format.strip().lower()
    payload = await asyncio.to_thread(_decode_export_payload, req)
    name = req.filename if req.filename and _EXPORT_NAME_RE.match(req.filename) else ""
    if not name:
        name = f"{_safe_export_stem(req.filename or 'browser-page')}-{time.strftime('%Y%m%d-%H%M%S')}.{fmt}"
    if not name.lower().endswith(f".{fmt}"):
        name = f"{name}.{fmt}"
    workspace_root = _export_workspace_root(req.workspace)
    if workspace_root is not None:
        target_dir = workspace_root / "artifacts" / "browser" / "exports"
        artifact_path = f"artifacts/browser/exports/{name}"
    else:
        target_dir = browser_exports_dir()
        artifact_path = ""
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / name
    # A concurrent export with the same second-level name never overwrites an
    # earlier artifact; the suffix stays inside the same directory.
    if target.exists():
        target = target_dir / f"{target.stem}-{uuid.uuid4().hex[:8]}{target.suffix}"
        if artifact_path:
            artifact_path = f"artifacts/browser/exports/{target.name}"
    await asyncio.to_thread(target.write_bytes, payload)
    return {
        "ok": True,
        "format": fmt,
        "name": target.name,
        "path": str(target),
        "artifact_path": artifact_path,
        "workspace": str(workspace_root) if workspace_root is not None else "",
        "size_bytes": len(payload),
        "mime_type": "image/png" if fmt == "png" else "application/pdf",
    }


@router.get("/page-exports/{name}", dependencies=[Depends(_require_trusted_origin)])
async def get_browser_page_export(name: str) -> FileResponse:
    """Serve one stored export (traversal-safe, .png/.pdf only)."""
    if not _EXPORT_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid browser export file name")
    root = browser_exports_dir().resolve()
    path = (root / name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid browser export path") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Browser export was not found")
    media = "image/png" if name.lower().endswith(".png") else "application/pdf"
    return FileResponse(path, media_type=media, filename=name)


class BrowserTurnScreenshotRequest(BaseModel):
    task_id: str = Field(default="", max_length=200)
    run_id: str = Field(default="", max_length=200)
    turn_id: str = Field(default="", max_length=200)
    max_bytes: int = Field(default=1_500_000, ge=64_000, le=8_000_000)
    max_width: int = Field(default=1600, ge=320, le=4096)


@router.post("/turn-screenshot", dependencies=[Depends(_require_trusted_origin)])
async def browser_turn_final_screenshot(req: BrowserTurnScreenshotRequest) -> dict[str, Any]:
    """Append the per-turn final browser screenshot (skipped when unused)."""
    from atlas.tools.browser_use_compat import capture_browser_turn_screenshot

    return await capture_browser_turn_screenshot(
        task_id=req.task_id, run_id=req.run_id, turn_id=req.turn_id,
        max_bytes=req.max_bytes, max_width=req.max_width,
    )


# ---------------------------------------------------------------------------
# Browser site-permission governance
#
# The Electron shell keeps its own permission store for the embedded
# WebContentsView.  This store is the durable, origin-keyed policy surface for
# the rest of Atlas (agent tools, remote clients and non-Electron fallbacks):
# unknown origins and unknown permissions are denied.
# ---------------------------------------------------------------------------
SITE_PERMISSION_NAMES = frozenset({
    "notifications", "geolocation", "clipboard-read", "clipboard-write",
    "media", "display-capture", "midi", "midi-sysex", "idle-detection",
    "speaker-selection", "window-management", "keyboard-lock",
    "storage-access", "file-system", "fullscreen", "pointer-lock",
})
_SITE_PERMISSION_LOCK = threading.RLock()


def normalize_site_origin(value: str) -> str:
    """Return a canonical ``scheme://host[:port]`` origin or raise ValueError."""
    raw = str(value or "").strip()
    if not raw or len(raw) > 2048:
        raise ValueError("origin is required")
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("origin must be an http(s) URL")
    if parts.username or parts.password:
        raise ValueError("origin must not contain credentials")
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise ValueError("origin must not contain a path, query or fragment")
    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid origin port: {exc}") from None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" if port in {None, default_port} else f"{parts.scheme}://{host}:{port}"


class BrowserSitePermissionStore:
    """Durable origin-keyed permission policy with fail-closed defaults."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._state: dict[str, dict[str, dict[str, Any]]] = {}
        self._loaded = False

    def _file(self) -> Path:
        if self.path is not None:
            return self.path
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT) / "browser_site_permissions.json"

    def _load(self) -> None:
        with _SITE_PERMISSION_LOCK:
            if self._loaded:
                return
            self._loaded = True
            try:
                parsed = json.loads(self._file().read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                self._state = {}
                return
            state: dict[str, dict[str, dict[str, Any]]] = {}
            if isinstance(parsed, dict):
                for raw_origin, permissions in parsed.items():
                    try:
                        origin = normalize_site_origin(str(raw_origin))
                    except ValueError:
                        continue
                    if not isinstance(permissions, dict):
                        continue
                    record: dict[str, dict[str, Any]] = {}
                    for permission, value in permissions.items():
                        if permission not in SITE_PERMISSION_NAMES:
                            continue
                        if isinstance(value, dict):
                            record[permission] = {
                                "allowed": value.get("allowed") is True,
                                "updated_at": float(value.get("updated_at") or 0.0),
                            }
                        else:
                            record[permission] = {"allowed": value is True, "updated_at": 0.0}
                    if record:
                        state[origin] = record
            self._state = state

    def _save(self) -> None:
        path = self._file()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(f"{path.suffix}.{uuid.uuid4().hex}.tmp")
            temp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temp.replace(path)
        except OSError:
            # The in-memory policy is still authoritative for this process.
            pass

    def get(self, origin: str) -> dict[str, bool]:
        canonical = normalize_site_origin(origin)
        self._load()
        with _SITE_PERMISSION_LOCK:
            return {name: bool(value.get("allowed")) for name, value in self._state.get(canonical, {}).items()}

    def check(self, origin: str, permission: str) -> bool:
        if permission not in SITE_PERMISSION_NAMES:
            return False
        return self.get(origin).get(permission, False)

    def set(self, origin: str, permission: str, allowed: bool) -> dict[str, bool]:
        canonical = normalize_site_origin(origin)
        if permission not in SITE_PERMISSION_NAMES:
            raise ValueError(f"unsupported site permission: {permission}")
        self._load()
        with _SITE_PERMISSION_LOCK:
            record = self._state.setdefault(canonical, {})
            record[permission] = {"allowed": bool(allowed), "updated_at": time.time()}
            self._save()
            return {name: bool(value.get("allowed")) for name, value in record.items()}

    def clear(self, origin: str | None = None) -> int:
        self._load()
        with _SITE_PERMISSION_LOCK:
            if origin is None:
                removed = len(self._state)
                self._state = {}
            else:
                canonical = normalize_site_origin(origin)
                removed = 1 if self._state.pop(canonical, None) is not None else 0
            self._save()
            return removed

    def all(self) -> dict[str, dict[str, bool]]:
        self._load()
        with _SITE_PERMISSION_LOCK:
            return {
                origin: {name: bool(value.get("allowed")) for name, value in permissions.items()}
                for origin, permissions in self._state.items()
            }


_site_permission_store: BrowserSitePermissionStore | None = None


def get_site_permission_store() -> BrowserSitePermissionStore:
    global _site_permission_store
    with _SITE_PERMISSION_LOCK:
        if _site_permission_store is None:
            _site_permission_store = BrowserSitePermissionStore()
        return _site_permission_store


def set_site_permission_store(store: BrowserSitePermissionStore | None) -> None:
    """Test/tooling override; ``None`` restores the process default."""
    global _site_permission_store
    with _SITE_PERMISSION_LOCK:
        _site_permission_store = store


class SitePermissionUpdate(BaseModel):
    origin: str = Field(min_length=1, max_length=2048)
    permission: str = Field(min_length=1, max_length=64)
    allowed: bool


class SitePermissionCheck(BaseModel):
    origin: str = Field(min_length=1, max_length=2048)
    permission: str = Field(min_length=1, max_length=64)


@router.get("/site-permissions", dependencies=[Depends(_require_trusted_origin)])
async def get_site_permissions(origin: str = Query(default="", max_length=2048)) -> dict[str, Any]:
    store = get_site_permission_store()
    if not origin:
        return {"policy": "fail-closed", "origins": store.all(), "permissions": []}
    try:
        return {"policy": "fail-closed", "origin": normalize_site_origin(origin),
                "permissions": store.get(origin), "names": sorted(SITE_PERMISSION_NAMES)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/site-permissions", dependencies=[Depends(_require_trusted_origin)])
async def update_site_permission(req: SitePermissionUpdate) -> dict[str, Any]:
    store = get_site_permission_store()
    try:
        permissions = store.set(req.origin, req.permission, req.allowed)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "origin": normalize_site_origin(req.origin), "permissions": permissions}


@router.delete("/site-permissions", dependencies=[Depends(_require_trusted_origin)])
async def delete_site_permissions(origin: str = Query(default="", max_length=2048)) -> dict[str, Any]:
    store = get_site_permission_store()
    try:
        removed = store.clear(origin or None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "removed": removed}


@router.post("/site-permissions/check", dependencies=[Depends(_require_trusted_origin)])
async def check_site_permission(req: SitePermissionCheck) -> dict[str, Any]:
    store = get_site_permission_store()
    try:
        allowed = store.check(req.origin, req.permission)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"origin": normalize_site_origin(req.origin), "permission": req.permission,
            "allowed": allowed, "policy": "fail-closed"}


__all__ = [
    "router",
    "set_vault_store_factory",
    "browser_exports_dir",
    "normalize_site_origin",
    "run_agent_open_command",
    "BrowserSitePermissionStore",
    "get_site_permission_store",
    "set_site_permission_store",
]
