"""Per-session working directory: durable change and read-back (DSH parity).

DSH's ``working-directory`` service commits ``working-directory/change`` to the
session log, keeps the effective directory in a projection, and never moves the
sandbox/permission root: an existing process keeps its own directory, and the
workspace root stays what permissions were granted for.

Atlas already validates ``working_directory`` tool calls inside ``tool_node``
and injects ``Current working directory`` into the volatile system context, but
the desktop run path never persisted the choice: the next run silently started
back at the workspace root. This module is the durable seam the run driver uses:

* :func:`read_session_cwd` — the last committed directory of one session.
* :func:`persist_session_cwd` — commit a new one to ``sessions.cwd``.
* :func:`resume_directory` — what a new run should start in: the committed
  directory when it still exists and is still inside the workspace, otherwise
  ``None`` (the driver then uses the workspace root, mirroring DSH's recovery
  to the original project directory).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

__all__ = ["read_session_cwd", "persist_session_cwd", "resume_directory"]


def _engine_home(home: Any = None) -> Path:
    if home is not None:
        return Path(home)
    from atlas.config import DATA_ROOT

    return DATA_ROOT / "engine"


def read_session_cwd(session_id: str, *, home: Any = None) -> str:
    """Return ``sessions.cwd`` for one session, or ``""`` when absent."""
    if not session_id:
        return ""
    from atlas.engine.session_sync import _open_db

    try:
        with _open_db(_engine_home(home)) as db:
            row = db.get_session(session_id)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return ""
    if not row:
        return ""
    return str(row.get("cwd") or "")


def persist_session_cwd(session_id: str, cwd: str, *, home: Any = None) -> bool:
    """Commit the effective directory; ``False`` when the row cannot be updated."""
    if not session_id or not cwd:
        return False
    from atlas.engine.session_sync import _open_db

    try:
        with _open_db(_engine_home(home)) as db:
            generation = db.update_session_cwd(session_id, cwd)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return False
    return generation is not None


def resume_directory(workspace: str, persisted: str) -> str | None:
    """Admit a persisted directory for a new run under ``workspace``.

    Returns ``None`` when the value is empty, no longer a directory, or outside
    the workspace root. The caller then starts at the workspace root; the
    per-session authority is never widened by a stale path.
    """
    if not workspace or not persisted:
        return None
    try:
        root = Path(workspace).expanduser().resolve(strict=True)
        candidate = Path(persisted).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not root.is_dir() or not candidate.is_dir():
        return None
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return str(candidate)