"""Best-effort mirror of conversation metadata into the task index.

The conversation store stays the authority. Every call here is allowed to do
nothing: when no repo was wired, or the index database is unavailable, the
conversation request must still succeed. Failures are logged and swallowed.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from atlas.task_index.repo import FIELD_NAME, SERVICE_NAME, TaskIndexRepo

logger = logging.getLogger("atlas.task_index.sync")

#: Failures a best-effort index write may hit. Explicit rather than
#: ``except Exception`` so a programming error still surfaces in tests.
SYNC_ERRORS: tuple[type[Exception], ...] = (
    sqlite3.Error,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
    LookupError,
    ImportError,
)


def _looks_like_repo(value: Any) -> bool:
    return callable(getattr(value, "upsert_task", None)) and callable(
        getattr(value, "delete_task", None)
    )


def resolve_task_index_repo(services: Any) -> TaskIndexRepo | Any | None:
    """The injected repo, or ``None`` when the composition root did not wire it.

    Resolution order:

    1. the ``AppServices.task_index`` field populated by the server lifespan;
    2. a same-named ``task_index_repo`` field (alternate builds);
    3. ``AppServices.service_registry`` registration under ``task_index_repo``.

    The router maps ``None`` to 503; nothing here constructs a repository.
    """
    if services is None:
        return None
    for field_name in (FIELD_NAME, SERVICE_NAME):
        direct = getattr(services, field_name, None)
        if _looks_like_repo(direct):
            return direct
    registry = getattr(services, "service_registry", None)
    if registry is None:
        return None
    has = getattr(registry, "has", None)
    resolve = getattr(registry, "resolve", None)
    if not callable(has) or not callable(resolve):
        return None
    try:
        if not has(SERVICE_NAME):
            return None
        repo = resolve(SERVICE_NAME)
    except LookupError as exc:
        logger.warning("task index service disappeared during resolution: %s", exc)
        return None
    return repo if _looks_like_repo(repo) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def sync_task_index(
    services: Any, conversation: Any, *, deleted: bool = False
) -> bool:
    """Upsert/delete one conversation in the task index; never raises.

    Returns ``True`` when the index accepted the write. ``deleted=True`` is the
    tombstone path used after the conversation itself has been removed.
    """
    try:
        repo = resolve_task_index_repo(services)
    except SYNC_ERRORS as exc:  # resolution may lazily build the repo
        logger.warning("task index unavailable, skipping sync: %s", exc)
        return False
    if repo is None:
        return False
    data: dict[str, Any] = conversation if isinstance(conversation, dict) else {}
    task_id = str(data.get("id") or data.get("conversation_id") or "").strip()
    if not task_id:
        return False
    try:
        if deleted:
            repo.delete_task(task_id)
            return True
        message_count = data.get("message_count")
        if isinstance(message_count, bool) or not isinstance(message_count, int):
            message_count = None
        repo.upsert_task(
            task_id,
            title=_text(data.get("title")),
            workspace=_text(data.get("workspace")),
            updated_at=data.get("updated_at"),
            created_at=data.get("created_at"),
            message_count=message_count,
            preview=_text(data.get("preview")),
            pinned=data.get("pinned") if isinstance(data.get("pinned"), bool) else None,
            archived=data.get("archived") if isinstance(data.get("archived"), bool) else None,
            unread=data.get("unread") if isinstance(data.get("unread"), bool) else None,
        )
        return True
    except SYNC_ERRORS as exc:
        logger.warning("task index sync failed for %s: %s", task_id, exc)
        return False
