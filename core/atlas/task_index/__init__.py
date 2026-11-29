"""Independent task metadata index (the ZCode task-index node).

The package owns a SQLite index of task/conversation metadata only: titles,
workspace scope, MRU timestamps, UI flags, counts and a truncated search
excerpt. Transcript bodies stay in the session stores.

Public surface:

* :class:`TaskIndexRepo` — the store;
* :func:`build_task_index_repo` — composition-root factory;
* :func:`workspace_key_for` / :func:`workspace_identity_for` — workspace
  scope hashing and its readable counterpart;
* :func:`resolve_task_index_repo` / :func:`sync_task_index` — the injection
  seam and the best-effort conversation mirror used by the conversations API.
"""

from atlas.task_index.repo import (
    DEFAULT_DB_FILENAME,
    ENV_DB_PATH,
    FIELD_NAME,
    SERVICE_NAME,
    LIST_KINDS,
    SORT_FIELDS,
    InvalidTaskCursor,
    TaskIndexRepo,
    TaskIndexTombstoned,
    build_task_index_repo,
    default_database_path,
    workspace_identity_for,
    workspace_key_for,
)
from atlas.task_index.sync import resolve_task_index_repo, sync_task_index

__all__ = [
    "DEFAULT_DB_FILENAME",
    "ENV_DB_PATH",
    "FIELD_NAME",
    "SERVICE_NAME",
    "LIST_KINDS",
    "SORT_FIELDS",
    "InvalidTaskCursor",
    "TaskIndexRepo",
    "TaskIndexTombstoned",
    "build_task_index_repo",
    "default_database_path",
    "resolve_task_index_repo",
    "sync_task_index",
    "workspace_identity_for",
    "workspace_key_for",
]
