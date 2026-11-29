"""Hooks, commands, usage, safety and ASR surface (``/api/hooks, /api/commands, /api/usage, /api/safety, /api/asr``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import tempfile
import uuid
from contextlib import suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import structlog
import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.asr import ASRManager
from atlas.config import get_config
from atlas.runtime.commands import (
    CommandAck,
    CommandEnvelope,
    CommandInvocationStore,
    UserCommand,
    _frontmatter,
    execute_command_envelope,
    list_user_commands,
    render_user_command,
)
from atlas.runtime.command_availability import CommandAvailabilityStore
from atlas.runtime.hooks import HookStore
from atlas.usage import empty_usage_stats
from atlas.safety.policy import (
    get_log as get_safety_log,
    get_settings as get_safety_settings,
    rule_catalog as get_safety_rules,
    update_settings as update_safety_settings,
)

router = APIRouter()
log = structlog.get_logger(__name__)


def _get_asr_manager(services: AppServices) -> ASRManager:
    """Create the one lazy ASR service owned by this application container."""
    if services.asr_manager is None:
        services.asr_manager = ASRManager()
    return services.asr_manager


def _server() -> Any:
    """Late-bound atlas.server: its module globals stay the seam tests patch."""
    import atlas.server

    return atlas.server


def _service(name: str, services: AppServices) -> Any:
    """Resolve an optional service: per-app container first, then the server module."""
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


@router.get("/api/hooks")
async def list_hooks(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = None,
) -> dict[str, Any]:
    store = _server()._hook_store()
    return {"hooks": store.list_all(workspace), "logs": store.recent_logs()}


@router.post("/api/hooks/{hook_id}/enabled")
async def set_hook_enabled(
    services: Annotated[AppServices, Depends(get_app_services)],
    hook_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    try:
        return _server()._hook_store().set_hook_enabled(
            hook_id, bool(req.get("enabled", True)), req.get("workspace"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Hook 不存在") from exc


@router.post("/api/hooks", status_code=201)
async def create_hook(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    hooks = _server()._hook_store().list()
    hook = {"id": str(req.get("id", "")).strip(),
            "event": str(req.get("event", "")),
            "command": str(req.get("command", "")),
            "timeout_s": int(req.get("timeout_s", 30)),
            "enabled": bool(req.get("enabled", True))}
    if not hook["id"] or hook["event"] not in HookStore.EVENTS or not hook["command"]:
        raise HTTPException(status_code=422, detail="id, valid event, and command are required")
    if not 1 <= hook["timeout_s"] <= 300 or any(item["id"] == hook["id"] for item in hooks):
        raise HTTPException(status_code=409, detail="invalid timeout or duplicate hook id")
    hooks.append(hook)
    _server()._hook_store().save(hooks)
    return hook


@router.put("/api/hooks/{hook_id}")
async def update_hook(
    services: Annotated[AppServices, Depends(get_app_services)],
    hook_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    store = _server()._hook_store()
    hooks = store.list()
    for index, hook in enumerate(hooks):
        if hook["id"] != hook_id:
            continue
        updated = {**hook, **req, "id": hook_id}
        if updated.get("event") not in HookStore.EVENTS or not updated.get("command"):
            raise HTTPException(status_code=422, detail="valid event and command are required")
        updated["timeout_s"] = int(updated.get("timeout_s", 30))
        if not 1 <= updated["timeout_s"] <= 300:
            raise HTTPException(status_code=422, detail="timeout_s must be 1..300")
        hooks[index] = updated
        store.save(hooks)
        return updated
    raise HTTPException(status_code=404, detail="Hook not found")


@router.delete("/api/hooks/{hook_id}")
async def delete_hook(
    services: Annotated[AppServices, Depends(get_app_services)],
    hook_id: str,
) -> dict[str, str]:
    store = _server()._hook_store()
    hooks = store.list()
    filtered = [item for item in hooks if item.get("id") != hook_id]
    if len(filtered) == len(hooks):
        raise HTTPException(status_code=404, detail="Hook not found")
    store.save(filtered)
    return {"status": "ok", "hook_id": hook_id}


@router.post("/api/hooks/{hook_id}/test")
async def test_hook(
    services: Annotated[AppServices, Depends(get_app_services)],
    hook_id: str, workspace: str | None = None,
) -> dict[str, Any]:
    try:
        return await _server()._hook_store().test(hook_id, cwd=workspace)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Hook not found") from exc


# ---------------------------------------------------------------------------
# Custom commands (E5)
# ---------------------------------------------------------------------------

class AtlasUserCommandPayload(BaseModel):
    name: str | None = Field(default=None, max_length=63)
    description: str = Field(default="", max_length=500)
    argument_hint: str = Field(default="", max_length=200)
    body: str = Field(min_length=1, max_length=100_000)


_ATLAS_COMMAND_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}\Z")


def _atlas_command_path(name: str, *, create_root: bool = False) -> Path:
    """Resolve a flat Atlas-user command path without permitting traversal or symlinks."""
    if not _ATLAS_COMMAND_NAME.fullmatch(name):
        raise HTTPException(status_code=422, detail="name must be a 1-63 character command slug")
    root = Path(get_config().db_path).expanduser().parent / "commands"
    if root.is_symlink():
        raise HTTPException(status_code=409, detail="Atlas commands directory cannot be a symbolic link")
    if not root.exists() and create_root:
        root.mkdir(parents=True, exist_ok=True)
    if not root.exists():
        raise HTTPException(status_code=404, detail="Atlas user commands directory does not exist")
    if not root.is_dir():
        raise HTTPException(status_code=409, detail="Atlas commands path is not a directory")
    target = root / f"{name}.md"
    if target.is_symlink():
        raise HTTPException(status_code=409, detail="Symbolic-link command files are not managed")
    try:
        if target.resolve(strict=False).parent != root.resolve(strict=True):
            raise HTTPException(status_code=422, detail="Command path escapes the Atlas user directory")
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot safely resolve Atlas command path") from exc
    return target


def _ensure_no_casefold_collision(root: Path, name: str) -> None:
    for item in root.iterdir():
        if item.suffix == ".md" and item.stem.casefold() == name.casefold():
            raise HTTPException(status_code=409, detail="An Atlas command already uses this name")


def _read_atlas_command(name: str) -> tuple[dict[str, Any], str]:
    target = _atlas_command_path(name)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Atlas user command not found")
    try:
        metadata, body = _frontmatter(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=422, detail="Existing command frontmatter cannot be safely edited") from exc
    return metadata, body


def _command_document(metadata: dict[str, Any], body: str) -> str:
    frontmatter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f"---\n{frontmatter}---\n\n{body}" + ("" if body.endswith("\n") else "\n")


def _atomic_write_command(target: Path, document: str, *, create_only: bool = False) -> None:
    temp_path: Path | None = None
    try:
        descriptor, raw_temp = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".tmp", dir=target.parent)
        temp_path = Path(raw_temp)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            # Windows ACL inheritance is the available protection on Windows.
            pass
        if create_only:
            # A hard-link create is atomic and refuses to clobber a file that appeared
            # after the earlier collision check. Both paths are in the same directory.
            os.link(temp_path, target)
            temp_path.unlink()
        else:
            os.replace(temp_path, target)
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail="An Atlas command already uses this name") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not save Atlas command: {exc}") from exc
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink()


def _command_response(name: str, metadata: dict[str, Any], body: str) -> dict[str, Any]:
    hint = metadata.get("argument-hint") or ""
    if isinstance(hint, list):
        hint = " ".join(str(item) for item in hint)
    return {
        "id": f"atlas:{name}", "name": name,
        "description": str(metadata.get("description") or "").strip(),
        "argument_hint": str(hint).strip(), "body": body, "source": "atlas",
    }


@router.get("/api/commands/atlas-user/{name}")
async def get_atlas_user_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    metadata, body = _read_atlas_command(name)
    return _command_response(name, metadata, body)


@router.post("/api/commands/atlas-user", status_code=201)
async def create_atlas_user_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    payload: AtlasUserCommandPayload,
) -> dict[str, Any]:
    name = str(payload.name or "")
    target = _atlas_command_path(name, create_root=True)
    _ensure_no_casefold_collision(target.parent, name)
    if any(item.name.casefold() == name.casefold() for item in _user_commands()):
        raise HTTPException(status_code=409, detail="A command with this name is already available")
    metadata: dict[str, Any] = {}
    if payload.description.strip():
        metadata["description"] = payload.description.strip()
    if payload.argument_hint.strip():
        metadata["argument-hint"] = payload.argument_hint.strip()
    _atomic_write_command(target, _command_document(metadata, payload.body), create_only=True)
    return _command_response(name, metadata, payload.body)


@router.put("/api/commands/atlas-user/{name}")
async def update_atlas_user_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
    payload: AtlasUserCommandPayload,
) -> dict[str, Any]:
    if payload.name and payload.name != name:
        raise HTTPException(status_code=422, detail="Command names are immutable during editing")
    target = _atlas_command_path(name)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Atlas user command not found")
    metadata, _old_body = _read_atlas_command(name)
    # Keep unrelated Claude-compatible frontmatter (tool restrictions, model, mode, etc.)
    # intact when the Atlas editor changes only the visible summary and command body.
    for key, value in (("description", payload.description.strip()), ("argument-hint", payload.argument_hint.strip())):
        if value:
            metadata[key] = value
        else:
            metadata.pop(key, None)
    _atomic_write_command(target, _command_document(metadata, payload.body))
    return _command_response(name, metadata, payload.body)


@router.delete("/api/commands/atlas-user/{name}")
async def delete_atlas_user_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    name: str,
) -> dict[str, Any]:
    target = _atlas_command_path(name)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Atlas user command not found")
    try:
        target.unlink()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not remove Atlas command: {exc}") from exc
    return {"id": f"atlas:{name}", "deleted": True}

def _user_commands(workspace: str | None = None) -> list[UserCommand]:
    """Atlas, Claude, plugin, and Recipe commands through the shared listing."""
    return list_user_commands(
        workspace=Path(workspace).expanduser() if workspace else None,
        user_dir=get_config().db_path.parent,
        plugin_sources=_server()._plugin_command_sources(),
        recipes=_server()._task_store("recipes").list(),
    )


_command_availability_store: CommandAvailabilityStore | None = None


def _command_availability() -> CommandAvailabilityStore:
    """Process-wide command switch store (one JSON file under the data root)."""
    global _command_availability_store
    if _command_availability_store is None:
        _command_availability_store = CommandAvailabilityStore()
    return _command_availability_store


def _render_recipe_command(recipe: dict[str, Any], values: dict[str, str]) -> dict[str, Any]:
    """Map a Recipe onto the command renderer contract ({{param}} + defaults)."""
    prompt = str(recipe.get("prompt", ""))
    for param in recipe.get("params", []):
        name = str(param.get("name", ""))
        value = values.get(name, param.get("default"))
        if value is not None:
            prompt = prompt.replace("{{" + name + "}}", str(value))
    # Absent keys stay absent: the renderer distinguishes "unset" from None.
    rendered = {"prompt": prompt}
    for key in ("active_skills", "mode", "workspace", "profile_id"):
        if recipe.get(key) is not None:
            rendered[key] = recipe[key]
    return rendered


@router.get("/api/commands")
async def list_commands(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = None,
    include_disabled: bool = Query(False),
) -> dict[str, Any]:
    """List user-defined, plugin-contributed, and Recipe slash commands.

    Disabled commands are hidden by default so the composer catalog and model
    prompt never offer them; settings passes ``include_disabled=true`` to show
    the switch.
    """
    store = _command_availability()
    commands: list[dict[str, Any]] = []
    for item in _user_commands(workspace):
        row = item.to_dict()
        row["enabled"] = store.is_enabled(str(row["id"]))
        commands.append(row)
    commands.extend({
        "id": f"plugin-handler:{item['name']}",
        "name": item["name"],
        "description": item["description"],
        "input": item["input"],
        "source": "plugin-handler",
        "invocation": "direct",
        "enabled": store.is_enabled(f"plugin-handler:{item['name']}"),
    } for item in services.slash_command_registry.list())
    if not include_disabled:
        commands = [item for item in commands if item.get("enabled", True)]
    return {"commands": commands, "disabled_count": len(store.disabled_ids())}


@router.post("/api/commands/{command_id:path}/enabled")
async def set_command_enabled(
    services: Annotated[AppServices, Depends(get_app_services)],
    command_id: str,
    req: dict[str, Any],
    workspace: str | None = None,
) -> dict[str, Any]:
    """Persist one slash command's user switch.

    IDs are the same values ``GET /api/commands`` exposes. A plugin-handler id
    uses the ``plugin-handler:<name>`` form; Markdown/Recipe ids use
    ``<source>:<relative-path>``.
    """
    if not isinstance(req.get("enabled"), bool):
        raise HTTPException(status_code=422, detail="enabled must be a boolean")
    known = {item.id for item in _user_commands(workspace)}
    known.update(f"plugin-handler:{item['name']}" for item in services.slash_command_registry.list())
    if command_id not in known:
        raise HTTPException(status_code=404, detail=f"Command not found: {command_id}")
    result = _command_availability().set_enabled(command_id, bool(req["enabled"]))
    return result


def _command_event_store() -> CommandInvocationStore:
    """The durable command event/ack store shared with the registry inbox."""
    return CommandInvocationStore(
        get_config().db_path.parent / "command-invocations.sqlite3",
    )


def _command_inbox(services: AppServices) -> tuple[CommandInvocationStore, Any]:
    store = _command_event_store()
    return store, services.slash_command_registry.command_inbox(store)


def _command_request_int(req: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = req.get(key)
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"{key} must be an integer") from exc
    return None


def _command_request_name(req: dict[str, Any]) -> str | None:
    """Resolve a handler name from the new or legacy (``id``) request shape."""
    explicit = str(req.get("command") or "").strip()
    if explicit:
        return explicit.removeprefix("plugin-handler:")
    raw_id = str(req.get("id") or "").strip()
    prefix = "plugin-handler:"
    if raw_id.startswith(prefix):
        return raw_id[len(prefix):]
    return None


def _command_envelope(req: dict[str, Any]) -> CommandEnvelope:
    """Build one idempotent envelope, accepting both old and new client shapes."""
    name = _command_request_name(req)
    if name is None:
        raise HTTPException(status_code=400, detail="Expected a plugin-handler command ID")
    arguments = req.get("arguments", {})
    if not isinstance(arguments, dict):
        raise HTTPException(status_code=422, detail="arguments must be an object")
    command_id = str(req.get("command_id") or req.get("commandId") or "").strip()
    if not command_id:
        # Legacy clients have no idempotency key; mint one so their response
        # still carries a durable identity and every old field stays present.
        command_id = uuid.uuid4().hex
    session_id = str(
        req.get("session_id") or req.get("sessionId") or req.get("conversation_id") or ""
    ).strip() or None
    return CommandEnvelope(
        command_id=command_id,
        command=name,
        arguments=arguments,
        session_id=session_id,
        client_id=str(req.get("client_id") or req.get("clientId") or ""),
        priority=str(req.get("priority") or "next"),
        base_revision=_command_request_int(req, "base_revision", "baseRevision"),
        issued_at=str(req.get("issued_at") or req.get("issuedAt") or ""),
        kind=str(req.get("kind") or "command"),
    )


def _command_ack_payload(ack: CommandAck) -> dict[str, Any]:
    """New ack fields plus the two fields old ``/invoke`` clients still read."""
    return {
        "ack": ack.to_dict(),
        "command_id": ack.command_id,
        "status": ack.status,
        "reason_code": ack.reason_code,
        "message": ack.message,
        "admission_seq": ack.admission_seq,
        "result": ack.result,
        # Legacy shape: invocation_id + result.
        "invocation_id": ack.invocation_id,
    }


@router.post("/api/commands/invoke")
async def invoke_plugin_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Invoke a registered plugin handler through the ack envelope contract."""
    envelope = _command_envelope(req)
    if not _command_availability().is_enabled(f"plugin-handler:{envelope.command}"):
        raise HTTPException(status_code=409, detail="命令已被用户停用")
    store = _command_event_store()
    try:
        ack = await execute_command_envelope(
            envelope,
            registry=services.slash_command_registry,
            event_store=store,
        )
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("plugin_command.invoke_failed", command=envelope.command)
        raise HTTPException(status_code=500, detail="Plugin command failed") from exc
    if ack.status == "failed":
        if "unknown slash command" in ack.message:
            # Preserve the legacy 404 for old clients; the durable ack fact
            # stays in the event table for the new query endpoint.
            raise HTTPException(status_code=404, detail="Plugin command not found")
        raise HTTPException(status_code=500, detail={
            "message": "Plugin command failed",
            "ack": ack.to_dict(),
        })
    return _command_ack_payload(ack)


@router.get("/api/commands/query")
async def query_plugin_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    command_id: str = Query(min_length=1),
    session_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Answer one ``command_id`` from live state, the ack ledger or discarded log."""
    _store, inbox = _command_inbox(services)
    ack = await inbox.query_one(session_id, command_id)
    if ack is None:
        return {
            "command_id": command_id,
            "session_id": session_id,
            "status": "unknown",
            "reason_code": "",
            "message": "",
            "admission_seq": None,
            "result": "unknown",
            "ack": "unknown",
            "invocation_id": "",
            "results": [{
                "key": {"session_id": session_id, "command_id": command_id},
                "result": "unknown",
            }],
        }
    answer = ack.to_dict()
    return {
        "command_id": ack.command_id,
        "session_id": ack.session_id,
        "status": ack.status,
        "reason_code": ack.reason_code,
        "message": ack.message,
        "admission_seq": ack.admission_seq,
        # ZCode's commands/query result is the ack itself, not the handler result.
        "result": answer,
        "execution_result": ack.result,
        "ack": answer,
        "invocation_id": ack.invocation_id,
        "results": [{
            "key": {"session_id": ack.session_id, "command_id": ack.command_id},
            "result": answer,
        }],
    }


@router.get("/api/commands/discarded")
async def list_discarded_commands(
    services: Annotated[AppServices, Depends(get_app_services)],
    session_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=512),
) -> dict[str, Any]:
    """List bounded discarded-input facts (prompts dropped by resume/cancel)."""
    _store, inbox = _command_inbox(services)
    ledger = inbox.ledger
    rows = [] if ledger is None else ledger.discarded_inputs(session_id, limit=limit)
    total = 0 if ledger is None else ledger.discarded_count(session_id)
    return {
        "discarded": rows,
        "rows": rows,
        "count": len(rows),
        "total": total,
        "session_id": session_id,
    }


@router.post("/api/commands/render")
async def render_command(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    """Expand one selected command body into a runnable prompt."""
    command_id = str(req.get("id", ""))
    if not _command_availability().is_enabled(command_id):
        raise HTTPException(status_code=409, detail="命令已被用户停用")
    command = next(
        (item for item in _user_commands(req.get("workspace")) if item.id == command_id), None,
    )
    if command is None:
        raise HTTPException(status_code=404, detail=f"Command not found: {command_id}")
    rendered = render_user_command(
        command, str(req.get("arguments", "")),
        recipes=_server()._task_store("recipes").list(),
        recipe_renderer=_render_recipe_command,
    )
    return asdict(rendered)



# ---------------------------------------------------------------------------
# Runtime Protocol
# ---------------------------------------------------------------------------


@router.get("/api/runtime/protocol")
async def runtime_protocol(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, str]:
    """Advertise Runtime Event Protocol version."""
    return {"version": "1.10"}


@router.get("/api/usage")
async def get_usage(
    services: Annotated[AppServices, Depends(get_app_services)],
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
    group_by: str = Query(default="day", pattern="^(day|conversation|model)$"),
    model: str | None = Query(default=None, max_length=256),
) -> dict[str, Any]:
    usage_ledger = _service("usage_ledger", services)
    if usage_ledger is None:
        return {"rows": [], "totals": {"runs": 0, "input_tokens": 0,
                "output_tokens": 0, "cached_input_tokens": 0,
                "cache_hit_rate": None, "est_cost": 0}}
    report = await usage_ledger.query(start=from_, end=to, group_by=group_by, model=model)
    model_rows = await usage_ledger.query(start=from_, end=to, group_by="model", model=model)
    available_model_rows = (await usage_ledger.query(start=from_, end=to, group_by="model")
                            if model else model_rows)
    conversation_rows = await usage_ledger.query(start=from_, end=to, group_by="conversation", model=model)
    providers: dict[str, dict[str, Any]] = {}
    for row in model_rows.get("rows", []):
        key = str(row.get("key", ""))
        provider = key.split("/", 1)[0] if "/" in key else "unknown"
        target = providers.setdefault(provider, {
            "key": provider, "label": provider, "runs": 0, "input_tokens": 0,
            "output_tokens": 0, "cached_input_tokens": 0, "est_cost": 0.0,
            "_priced": True,
        })
        target["runs"] += int(row.get("runs", 0) or 0)
        for field in ("input_tokens", "output_tokens", "cached_input_tokens"):
            target[field] += int(row.get(field, 0) or 0)
        cost = row.get("est_cost")
        if cost is None:
            target["_priced"] = False
        else:
            target["est_cost"] += float(cost)
    provider_rows = []
    for row in providers.values():
        row["cache_hit_rate"] = (row["cached_input_tokens"] / row["input_tokens"]
                                  if row["input_tokens"] else None)
        if not row.pop("_priced"):
            row["est_cost"] = None
        provider_rows.append(row)
    provider_rows.sort(key=lambda row: row["input_tokens"] + row["output_tokens"], reverse=True)
    return {
        **report,
        "models": [row["key"] for row in available_model_rows.get("rows", [])],
        "by_model": model_rows.get("rows", []),
        "by_provider": provider_rows,
        "by_conversation": conversation_rows.get("rows", []),
    }


def _snapshot_generated_ms(snapshot: dict[str, Any]) -> int:
    """Epoch milliseconds for the ZCode AppUsageSnapshot ``generatedAt`` field."""
    from datetime import UTC, datetime

    text = str(snapshot.get("generated_at") or "")
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return int(moment.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError):
        return int(datetime.now(UTC).timestamp() * 1000)


def app_usage_snapshot(snapshot: dict[str, Any], *, range_key: str, time_zone: str) -> dict[str, Any]:
    """Project the internal stats dict onto ZCode's exact AppUsageSnapshot wire shape."""
    models = []
    for row in snapshot.get("models", []):
        total = int(row.get("totalTokens") or row.get("tokens") or 0)
        models.append({
            "modelId": row.get("modelId") or row.get("model") or None,
            "totalTokens": total,
            "inputTokens": int(row.get("input_tokens") or 0),
            "outputTokens": int(row.get("output_tokens") or 0),
            "requestCount": int(row.get("requestCount") or row.get("requests") or 0),
            "share": float(row.get("share") or 0.0),
        })
    tools = []
    for row in snapshot.get("tools", []):
        count = int(row.get("callCount") or row.get("count") or 0)
        errors = int(row.get("errorCount") or row.get("errors") or 0)
        avg = row.get("avgDurationMs")
        if avg is None:
            avg = row.get("avg_duration_ms")
        tools.append({
            "toolName": row.get("toolName") or row.get("tool_name") or "(unknown)",
            "callCount": count,
            "errorCount": errors,
            "errorRate": float(row.get("errorRate") or (errors / count if count else 0.0)),
            "avgDurationMs": None if avg is None else int(avg),
        })
    return {
        "range": range_key,
        "generatedAt": _snapshot_generated_ms(snapshot),
        "timeZone": time_zone,
        "source": "agent-db",
        "summary": snapshot.get("summary", {}),
        "heatmap": snapshot.get("heatmap", {}),
        "dailyModelUsage": snapshot.get("dailyModelUsage", []),
        "models": models,
        "tools": tools,
    }


async def _usage_stats_snapshot(
    services: AppServices, *, days: int, model: str | None,
    range_key: str = "", time_zone: str = "UTC",
) -> dict[str, Any]:
    usage_ledger = _service("usage_ledger", services)
    stats_query = getattr(usage_ledger, "stats", None)
    if not callable(stats_query):
        return empty_usage_stats(
            days=max(1, days), range_key=range_key or f"{max(1, days)}d",
            time_zone=time_zone,
        )
    try:
        try:
            snapshot = stats_query(
                days=days, model=model, range_key=range_key, time_zone=time_zone,
            )
        except TypeError:
            # A fake/older ledger in a test double accepts only days/model.
            snapshot = stats_query(days=days, model=model)
        if hasattr(snapshot, "__await__"):
            snapshot = await snapshot
    except Exception:  # noqa: BLE001 - a broken facts table must not 500 the dashboard
        log.exception("usage.stats_query_failed")
        return empty_usage_stats(
            days=max(1, days), range_key=range_key or f"{max(1, days)}d",
            time_zone=time_zone,
        )
    return snapshot if isinstance(snapshot, dict) else empty_usage_stats(
        days=max(1, days), range_key=range_key or f"{max(1, days)}d", time_zone=time_zone)


def _effective_usage_days(days: int, range_key: str | None) -> tuple[int, str]:
    key = str(range_key or "").lower()
    if key == "all":
        return 0, "all"
    if key == "7d":
        return 7, "7d"
    if key == "30d":
        return 30, "30d"
    return days, f"{days}d"


@router.get("/api/usage/stats")
async def get_usage_stats(
    services: Annotated[AppServices, Depends(get_app_services)],
    days: int = Query(default=7, ge=1, le=3650),
    model: str | None = Query(default=None, max_length=256),
    range_key: str | None = Query(default=None, alias="range", pattern="^(all|7d|30d)$"),
    time_zone: str = Query(default="UTC", alias="timeZone", max_length=64),
) -> dict[str, Any]:
    """Turn/tool/approval plus canonical per-request snapshot from the agent DB.

    ``range=all|7d|30d`` and ``timeZone`` mirror ZCode's AppUsageRequest. The
    response keeps the legacy ``daily``/``totals`` fields and adds the
    AppUsageSnapshot ``summary``/``heatmap``/``dailyModelUsage``/``ttft``
    blocks; ``/api/usage/app-stats`` exposes the exact wire shape.
    """
    effective_days, range_label = _effective_usage_days(days, range_key)
    return await _usage_stats_snapshot(
        services, days=effective_days, model=model,
        range_key=range_label, time_zone=time_zone,
    )


@router.get("/api/usage/app-stats")
async def get_app_usage_stats(
    services: Annotated[AppServices, Depends(get_app_services)],
    range_key: str = Query(default="7d", alias="range", pattern="^(all|7d|30d)$"),
    time_zone: str = Query(default="UTC", alias="timeZone", max_length=64),
) -> dict[str, Any]:
    """ZCode AppUsageSnapshot wire contract (``source=agent-db``)."""
    effective_days, range_label = _effective_usage_days(7, range_key)
    snapshot = await _usage_stats_snapshot(
        services, days=effective_days, model=None,
        range_key=range_label, time_zone=time_zone,
    )
    return app_usage_snapshot(snapshot, range_key=range_label, time_zone=time_zone)


def _csv_cell(value: Any) -> str:
    """CSV values from model/tool names must not become spreadsheet formulas."""
    text = "" if value is None else str(value)
    if text[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def _usage_export_table(
    snapshot: dict[str, Any], group_by: str,
) -> tuple[list[str], list[list[Any]]]:
    if group_by == "day":
        header = ["date", "input_tokens", "output_tokens", "tokens", "turns", "cost"]
        rows = [
            [row.get("date"), row["totals"].get("input_tokens"),
             row["totals"].get("output_tokens"), row["totals"].get("tokens"),
             row["totals"].get("turns"), row["totals"].get("cost")]
            for row in snapshot.get("daily", [])
        ]
        return header, rows
    if group_by == "model":
        header = ["model", "input_tokens", "output_tokens", "tokens",
                  "requests", "turns", "errors", "share"]
        rows = [
            [row.get("model"), row.get("input_tokens"), row.get("output_tokens"),
             row.get("tokens"), row.get("requests"), row.get("turns"),
             row.get("errors", 0), row.get("share", 0.0)]
            for row in snapshot.get("models", [])
        ]
        return header, rows
    if group_by == "source":
        header = ["source", "input_tokens", "output_tokens", "tokens",
                  "requests", "errors", "share"]
        rows = [
            [row.get("source"), row.get("input_tokens"), row.get("output_tokens"),
             row.get("tokens"), row.get("requests"), row.get("errors", 0),
             row.get("share", 0.0)]
            for row in snapshot.get("sources", [])
        ]
        return header, rows
    if group_by == "provider":
        header = ["provider", "input_tokens", "output_tokens", "tokens",
                  "requests", "errors", "share"]
        rows = [
            [row.get("provider"), row.get("input_tokens"), row.get("output_tokens"),
             row.get("tokens"), row.get("requests"), row.get("errors", 0),
             row.get("share", 0.0)]
            for row in snapshot.get("providers", [])
        ]
        return header, rows
    header = ["tool", "calls", "errors", "error_rate", "avg_duration_ms",
              "total_duration_ms"]
    rows = [
        [row.get("tool_name"), row.get("callCount", row.get("count")),
         row.get("errorCount", row.get("errors")), row.get("errorRate"),
         row.get("avgDurationMs", row.get("avg_duration_ms")),
         row.get("duration_ms")]
        for row in snapshot.get("tools", [])
    ]
    return header, rows


@router.get("/api/usage/retention")
async def get_usage_retention() -> dict[str, Any]:
    """Current retention policy for usage facts and canonical request rows."""
    from atlas.usage import usage_retention_policy

    return {"retention": usage_retention_policy(), "local_only": True}


@router.get("/api/usage/export")
async def export_usage(
    services: Annotated[AppServices, Depends(get_app_services)],
    format: Literal["csv", "json"] = Query(default="csv"),
    range_key: str | None = Query(default=None, alias="range", pattern="^(all|7d|30d)$"),
    time_zone: str = Query(default="UTC", alias="timeZone", max_length=64),
    group_by: Literal["day", "model", "source", "provider", "tool"] = Query(
        default="day", alias="groupBy"),
    model: str | None = Query(default=None, max_length=256),
    days: int = Query(default=7, ge=1, le=3650),
) -> Any:
    """Download the app-usage aggregation as CSV or JSON.

    CSV is a single table selected by ``groupBy``; JSON is the full stats
    snapshot (daily, models, sources, providers, tools, heatmap, retention).
    Both read the same ``model_usage``/``turn_usage`` facts as /api/usage/stats.
    """
    from fastapi import Response

    effective_days, range_label = _effective_usage_days(days, range_key)
    snapshot = await _usage_stats_snapshot(
        services, days=effective_days, model=model,
        range_key=range_label, time_zone=time_zone,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    if format == "json":
        body = json.dumps(
            {"format": "atlas-usage-export", "version": 1,
             "exported_at": datetime.now(UTC).isoformat(), "snapshot": snapshot},
            ensure_ascii=False, separators=(",", ":"),
        )
        return Response(
            content=body,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="atlas-usage-{stamp}.json"',
                "X-Atlas-Local-Only": "1",
            },
        )
    header, rows = _usage_export_table(snapshot, group_by)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([_csv_cell(value) for value in row])
    return Response(
        # BOM keeps Excel from mangling Chinese model/source labels.
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="atlas-usage-{group_by}-{stamp}.csv"'),
            "X-Atlas-Local-Only": "1",
        },
    )


@router.get("/api/safety")
async def get_safety(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"settings": get_safety_settings(), "rules": get_safety_rules()}


@router.put("/api/safety")
async def put_safety(
    services: Annotated[AppServices, Depends(get_app_services)],
    body: dict[str, Any],
) -> dict[str, Any]:
    try:
        return {"settings": update_safety_settings(body), "rules": get_safety_rules()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/safety/log")
async def get_safety_review_log(
    services: Annotated[AppServices, Depends(get_app_services)],
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    return {"rows": get_safety_log(limit)}


@router.get("/api/asr/status")
async def get_asr_status(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    asr_manager = _get_asr_manager(services)
    return asr_manager.status()


@router.post("/api/asr/download")
async def download_asr_model(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    asr_manager = _get_asr_manager(services)
    try:
        await asr_manager.download()
    except Exception as exc:  # noqa: BLE001 — downloader libraries use transport-specific errors
        log.exception("asr.model_download_failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return asr_manager.status()


@router.websocket("/ws/asr")
async def asr_websocket(
    services: Annotated[AppServices, Depends(get_app_services)],
    websocket: WebSocket,
) -> None:
    await websocket.accept()
    asr_manager = _get_asr_manager(services)
    if not asr_manager.status()["ready"]:
        await websocket.send_json({"type": "preparing", "detail": "首次使用正在自动下载并准备本地 SenseVoice 语音模型。"})
        preparation = asyncio.create_task(asr_manager.download())
        while not preparation.done():
            await websocket.send_json({"type": "progress", **asr_manager.status()})
            await asyncio.sleep(0.5)
        try:
            await preparation
        except (RuntimeError, OSError) as exc:  # preserve transport detail for a recoverable user error
            await websocket.send_json({"type": "error", "detail": str(exc)})
            await websocket.close(code=1013)
            return
    await websocket.send_json({"type": "ready", **asr_manager.status()})
    try:
        while True:
            packet = await websocket.receive()
            if packet["type"] == "websocket.disconnect":
                return
            if packet.get("bytes") is not None:
                data = packet["bytes"]
                if len(data) > 128 * 1024 or len(data) % 2:
                    await websocket.send_json({"type": "error", "detail": "音频帧大小或 PCM 格式无效。"})
                    continue
                partials, finals = await asyncio.to_thread(asr_manager.process_frame, data)
                for text in partials:
                    await websocket.send_json({"type": "partial", "text": text})
                for text in finals:
                    await websocket.send_json({"type": "final", "text": text})
            elif packet.get("text") is not None:
                try:
                    message = json.loads(packet["text"])
                except ValueError:
                    continue
                if message.get("type") == "end":
                    partials, finals = await asyncio.to_thread(asr_manager.process_frame, b"", final=True)
                    for text in finals:
                        await websocket.send_json({"type": "final", "text": text})
                    await websocket.send_json({"type": "ended"})
                    await websocket.close()
                    return
    except WebSocketDisconnect:
        return
    except Exception as exc:  # noqa: BLE001 — decoder and VAD providers expose native exceptions
        log.exception("asr.websocket_failed")
        with suppress(Exception):
            await websocket.send_json({"type": "error", "detail": str(exc)})
            await websocket.close(code=1011)
