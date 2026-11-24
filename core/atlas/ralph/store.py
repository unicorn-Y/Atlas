"""Atomic on-disk persistence for durable Ralph tasks.

One JSON file per task under ``<root>/tasks/<task-id>.json``.  Every write goes
through :func:`atlas.atomic_io.atomic_write_text` (temp file in the destination
directory, fsync, then ``os.replace``), so a reader never observes a half-written
file: it sees the previous complete state or the next complete state.

The store owns no locks and no caching.  The controller is the single writer for
a given root inside one process; tasks are only large enough for a full rewrite,
and every rewrite is atomic.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text
from atlas.ralph.state import (
    MAX_TASK_ID_CHARS,
    RalphError,
    RalphStoreError,
    RalphTask,
    RalphValidationError,
)

log = logging.getLogger(__name__)

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def new_task_id() -> str:
    """Return a fresh collision-resistant task id."""
    return f"ralph-{uuid.uuid4().hex[:12]}"


def validate_task_id(task_id: Any) -> str:
    """Return ``task_id`` if it is a safe single path component."""
    if not isinstance(task_id, str) or not task_id:
        raise RalphValidationError("Ralph task id must be a non-empty string")
    if len(task_id) > MAX_TASK_ID_CHARS:
        raise RalphValidationError(
            f"Ralph task id must be at most {MAX_TASK_ID_CHARS} characters")
    if not _TASK_ID_RE.match(task_id):
        raise RalphValidationError(
            "Ralph task id may only contain letters, digits, '.', '_' and '-' "
            "and must start with a letter or digit")
    return task_id


class RalphStore:
    """File-per-task store rooted at ``root`` (``<root>/tasks/*.json``)."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        """The store root directory."""
        return self._root

    @property
    def tasks_dir(self) -> Path:
        """The directory holding one JSON file per task."""
        return self._root / "tasks"

    def path_for(self, task_id: str) -> Path:
        """Return the file path for ``task_id``, validating the id first."""
        return self.tasks_dir / f"{validate_task_id(task_id)}.json"

    def save(self, task: RalphTask) -> Path:
        """Persist the whole task atomically and return the file path."""
        path = self.path_for(task.id)
        task.touch()
        payload = json.dumps(task.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
        try:
            atomic_write_text(path, f"{payload}\n", create_parents=True)
        except OSError as exc:
            raise RalphStoreError(
                f"Failed to persist Ralph task {task.id!r} at {path}: {exc}") from exc
        return path

    def load(self, task_id: str) -> RalphTask | None:
        """Load one task; ``None`` when the file does not exist.

        Corrupt content raises :class:`RalphStoreError` naming the file, because
        an explicit read of a known task must not be silently dropped.
        """
        path = self.path_for(task_id)
        if not path.is_file():
            return None
        try:
            return self._read(path)
        except RalphError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RalphStoreError(f"Ralph task file {path} is unreadable: {exc}") from exc

    def load_all(self) -> list[RalphTask]:
        """Load every readable task, skipping corrupt files with a warning.

        Listing must stay usable after a crash or a hand-edited file; a corrupt
        file is logged with its path and left untouched for inspection.
        """
        if not self.tasks_dir.is_dir():
            return []
        tasks: list[RalphTask] = []
        for path in sorted(self.tasks_dir.glob("*.json")):
            try:
                tasks.append(self._read(path))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.warning("ralph.store.skip_unreadable path=%s error=%s", path, exc)
        return tasks

    @staticmethod
    def _read(path: Path) -> RalphTask:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("task file must contain a JSON object")
        return RalphTask.from_dict(data)
