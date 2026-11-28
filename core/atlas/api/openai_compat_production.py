"""Production wiring for the OpenAI-compatible API.

The router in :mod:`atlas.api.openai_compat_router` is transport-only: it
validates the OpenAI request shape, persists idempotency/replay state, and
delegates the actual turn to an injected ``runner``.  This module supplies the
Atlas runner so the same API that used to exist only inside tests is now a
first-class local endpoint.

The runner is intentionally small: one OpenAI request is one Atlas turn in a
fresh (or caller-supplied) conversation.  Streaming requests receive the
orchestrator's chunk events as they arrive; non-streaming requests collect the
same chunks into one response.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog
from fastapi import APIRouter

from atlas.api.app_services import AppServices
from atlas.api.openai_compat_router import create_openai_compat_router

log = structlog.get_logger(__name__)

_RUNNER_ERROR = "Atlas runner failed"
_ALLOWED_PERMISSION_MODES = frozenset({"full_access", "read_only", "plan"})


def runner_policy() -> tuple[str, bool]:
    """Permission mode and workspace trust for external OpenAI clients.

    The compatibility API has no interactive approval channel, so ``ask_writes``
    would deadlock; operators can still choose ``read_only``/``plan`` or opt out
    of workspace trust through config or environment.
    """
    section: dict[str, Any] = {}
    try:
        from atlas.config import get_config

        raw = get_config().raw
        candidate = raw.get("openai_compat") if isinstance(raw, dict) else None
        if isinstance(candidate, dict):
            section = candidate
    except (ImportError, OSError, ValueError, RuntimeError, AttributeError):
        section = {}
    mode = str(
        os.environ.get("ATLAS_OPENAI_COMPAT_PERMISSION")
        or section.get("permission_mode")
        or "full_access"
    ).strip().lower()
    if mode not in _ALLOWED_PERMISSION_MODES:
        log.warning("openai_compat.permission_mode_invalid", value=mode)
        mode = "full_access"
    raw_trusted = os.environ.get("ATLAS_OPENAI_COMPAT_WORKSPACE_TRUSTED")
    if raw_trusted is None:
        trusted = section.get("workspace_trusted", True)
        trusted = bool(trusted) if isinstance(trusted, bool) else True
    else:
        trusted = str(raw_trusted).strip().lower() not in {"0", "false", "no", "off"}
    return mode, trusted


def _request_text(payload: dict[str, Any]) -> str:
    text = payload.get("input")
    if isinstance(text, str) and text.strip():
        return text
    messages = payload.get("messages")
    if isinstance(messages, list):
        for item in reversed(messages):
            if isinstance(item, dict) and item.get("role") == "user":
                content = item.get("content")
                if isinstance(content, str) and content.strip():
                    return content
                if isinstance(content, list):
                    parts = [
                        str(part.get("text", ""))
                        for part in content
                        if isinstance(part, dict) and part.get("type") in {"text", "input_text"}
                    ]
                    joined = "".join(parts).strip()
                    if joined:
                        return joined
    return ""


def _request_model(payload: dict[str, Any]) -> str | None:
    model = payload.get("model")
    if (
        isinstance(model, str)
        and model.strip()
        and model.strip().lower() not in {"atlas", "default"}
    ):
        return model.strip()
    return None


async def _workspace_for(services: AppServices, payload: dict[str, Any]) -> str:
    explicit = payload.get("workspace")
    if isinstance(explicit, str) and explicit.strip():
        candidate = Path(explicit).expanduser()
        if candidate.is_dir():
            return str(candidate.resolve())
    try:
        from atlas.config import get_config

        configured = get_config().get("server.workspace", "")
        if isinstance(configured, str) and configured.strip():
            candidate = Path(configured).expanduser()
            if candidate.is_dir():
                return str(candidate.resolve())
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return str(Path.cwd())


async def _conversation_for(services: AppServices, payload: dict[str, Any], text: str) -> str:
    supplied = payload.get("conversation_id")
    if isinstance(supplied, str) and supplied.strip():
        return supplied.strip()[:200]
    memory = services.memory
    if memory is not None and hasattr(memory, "create_conversation"):
        try:
            created = await memory.create_conversation(f"OpenAI API · {text[:48]}")
            if isinstance(created, str) and created:
                return created
        except (OSError, ValueError, RuntimeError, TypeError):
            pass
    return str(uuid4())


async def _run_turn(
    services: AppServices, payload: dict[str, Any],
) -> AsyncIterator[str]:
    text = _request_text(payload)
    if not text:
        raise ValueError("The request did not contain any user text")
    orchestrator = services.orchestrator
    if orchestrator is None:
        raise RuntimeError("Atlas orchestrator is not ready")
    conversation_id = await _conversation_for(services, payload, text)
    workspace = await _workspace_for(services, payload)
    model = _request_model(payload)
    permission_mode, workspace_trusted = runner_policy()
    kwargs: dict[str, Any] = {
        "workspace": workspace,
        "workspace_trusted": workspace_trusted,
        "permission_mode": permission_mode,
    }
    if model:
        kwargs["model"] = model
    emitted = False
    async for event in orchestrator.run(text, conversation_id, **kwargs):
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "chunk":
            content = event.get("content")
            if isinstance(content, str) and content:
                emitted = True
                yield content
        elif kind == "error":
            detail = event.get("detail") or _RUNNER_ERROR
            raise RuntimeError(str(detail))
    if not emitted:
        # A completed turn with no text is not an error for tools-only turns,
        # but the OpenAI surface needs a stable textual answer.
        yield ""


def build_openai_compat_router(services: AppServices) -> APIRouter:
    """Return the OpenAI-compatible router bound to this app's services."""

    def runner(payload: dict[str, Any], turn_start_index: int) -> AsyncIterator[str]:
        del turn_start_index  # the OpenAI transport already sliced the new turn
        return _run_turn(services, payload)

    return create_openai_compat_router(runner=runner)
