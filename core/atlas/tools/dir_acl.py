"""One entry point for creating user-owned state directories that stay usable.

Source: upstream agent@1bddac5b8c (MIT).

Since CPython 3.13, ``os.mkdir(path, 0o700)`` on Windows applies a protected DACL
naming exactly SYSTEM, Administrators and OWNER RIGHTS. An elevated process's default
owner is ``BUILTIN\\Administrators``, so OWNER RIGHTS resolves to Administrators too and
the user's own non-elevated token (where Administrators is deny-only) gets
``WinError 5`` on that directory and everything created inside it. A plain ``mkdir``
inherits the parent ACL instead, which names the user, so the ``mode=0o700`` sites are
the ones that strand the user.

:func:`make_user_dir` is the single place this is handled. Off Windows it is
``makedirs`` plus an exact ``chmod``. On Windows it adds an explicit, inheriting
full-control ACE for the token's user — independently of elevation, so a directory an
earlier elevated run left behind is repaired as well.
"""

from __future__ import annotations

import getpass
import logging
import os
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

ACL_TIMEOUT_S = 60


def current_user_identity() -> str:
    """The current user as ``DOMAIN\\user`` on Windows (``user`` elsewhere).

    ``whoami`` is the authoritative token view (an elevated token still belongs to the
    user); ``getpass.getuser()`` is the fallback when it is unavailable.
    """
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["whoami"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=ACL_TIMEOUT_S, check=False,
            )
            identity = (completed.stdout or "").strip().splitlines()
            if completed.returncode == 0 and identity and identity[0].strip():
                return identity[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return ""


def grant_user_ace(path: str | Path, *, identity: str | None = None) -> bool:
    """Give the token's user an inheriting full-control ACE on *path* (Windows only).

    ``icacls /inheritance:r`` drops inherited ACEs so the directory's protection does
    not depend on the parent, then ``/grant:r`` writes exactly one explicit ACE for
    the current user; ``(OI)(CI)`` makes it inherit onto files and subdirectories, so
    everything created later stays usable unelevated. Idempotent (``/grant:r``
    replaces the user's existing grant). Returns whether the grant was applied; a
    failure is logged, never raised — creating the directory still succeeded.
    """
    if os.name != "nt":
        return False
    user = identity or current_user_identity()
    if not user:
        return False
    try:
        completed = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "/Q", "/C"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=ACL_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Could not grant %s access to %s: %s", user, path, exc)
        return False
    if completed.returncode != 0:
        log.warning(
            "Could not grant %s access to %s (icacls exit %s): %s",
            user, path, completed.returncode, (completed.stdout or completed.stderr or "").strip(),
        )
        return False
    return True


def make_user_dir(
    path: str | Path, mode: int = 0o700, *, parents: bool = True, exist_ok: bool = True,
    grant: bool = True,
) -> Path:
    """Create *path* as a directory the current user can always use.

    Off Windows: ``makedirs`` then an exact ``chmod(mode)``. On Windows: create, then
    (unless *grant* is false) write the inheriting user ACE described in the module
    docstring. An existing directory is re-granted too, which repairs a directory an
    earlier elevated run created.
    """
    target = Path(path)
    target.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
    if os.name == "nt":
        if grant:
            grant_user_ace(target)
    else:
        try:
            os.chmod(target, mode)
        except OSError as exc:
            log.warning("Could not chmod %s to %o: %s", target, mode, exc)
    return target
