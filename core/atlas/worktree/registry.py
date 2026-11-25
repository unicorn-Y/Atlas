"""Per-profile registry of every repository that has Atlas-created worktrees.

A pool sweep run for one repository cannot see trees created for another.  Every creation path
records its repository here, and a maintenance pass unions this list with its own sources, so a
tree made in any repository is eventually classified and reclaimed.

The file is scoped to the active profile (``ATLAS_HOME``), so one profile's sweep never visits
another profile's repositories.  Writes are atomic (temp file plus ``os.replace``) under a
cross-process file lock whose file is separate from the data file: a holder killed mid-write
therefore leaves either the previous complete document or the next one, never a torn one.
Entries whose repository no longer exists are dropped on every read-modify-write and filtered on
read.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

__all__ = ["REGISTRY_FILE_NAME", "WorktreeRegistry", "default_registry_path", "file_lock"]

REGISTRY_FILE_NAME = "worktree_repos.json"
_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_RETRY_SECONDS = 0.01

log = logging.getLogger(__name__)


def default_registry_path() -> Path:
    """The active profile's registry path (``ATLAS_HOME`` first, then the config data root)."""
    home = os.environ.get("ATLAS_HOME", "").strip()
    if home:
        base = Path(os.path.expanduser(os.path.expandvars(home)))
    else:
        from atlas.config import DATA_ROOT

        base = Path(DATA_ROOT) / "engine"
    return base / REGISTRY_FILE_NAME


@contextmanager
def file_lock(lock_path: str | Path, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Hold an exclusive cross-process lock on *lock_path*.

    ``msvcrt.locking`` on Windows, ``fcntl.flock`` everywhere else; the file is opened once and
    never unlinked while held (a waiter on a deleted inode would guard nothing).  Acquisition is
    non-blocking with a bounded retry loop, so a wedged holder surfaces as ``TimeoutError``
    instead of an unbounded hang.
    """
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                _try_lock(fd)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for lock {path}") from exc
                time.sleep(_LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock(fd)
    finally:
        os.close(fd)


def _try_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _repo_exists(repo: str) -> bool:
    try:
        return (Path(repo) / ".git").exists()
    except OSError:
        return False


def _read_repos(path: Path) -> list[str]:
    """Raw stored repository list; a missing or malformed file reads as empty."""
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("worktree registry %s is unreadable (%s); treating it as empty", path, exc)
        return []
    if not isinstance(document, dict):
        return []
    repos = document.get("repos")
    if not isinstance(repos, list):
        return []
    return [repo for repo in repos if isinstance(repo, str) and repo]


def _atomic_write(path: Path, repos: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps({"version": 1, "repos": repos}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


@dataclass(frozen=True)
class WorktreeRegistry:
    """The profile's ``worktree_repos.json``: register, list and forget repository roots."""

    path: str | Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path).expanduser())

    @property
    def lock_path(self) -> Path:
        path = Path(self.path)
        return path.with_name(f"{path.name}.lock")

    def repos(self) -> tuple[str, ...]:
        """Registered roots that still exist, in registration order.  Never creates the file."""
        try:
            stored = _read_repos(Path(self.path))
        except OSError as exc:
            log.warning("worktree registry read failed: %s", exc)
            return ()
        seen: set[str] = set()
        live: list[str] = []
        for repo in stored:
            if repo in seen:
                continue
            seen.add(repo)
            if _repo_exists(repo):
                live.append(repo)
        return tuple(live)

    def register(self, repo_root: str | Path) -> bool:
        """Remember *repo_root*; True when the stored list changed.

        A path that is not a checkout is never stored: creation calls this before the tree is
        used, and a vanished repository is dropped here just as every read drops it.
        """
        if not repo_root:
            return False
        repo = os.path.realpath(str(repo_root))
        path = Path(self.path)
        with file_lock(self.lock_path):
            stored = _read_repos(path)
            kept = [entry for entry in dict.fromkeys(stored) if _repo_exists(entry)]
            changed = kept != stored
            if _repo_exists(repo) and repo not in kept:
                kept.append(repo)
                changed = True
            if not changed:
                return False
            _atomic_write(path, kept)
        return True

    def forget(self, repo_root: str | Path) -> bool:
        """Drop *repo_root*; True when it was stored."""
        repo = os.path.realpath(str(repo_root))
        path = Path(self.path)
        with file_lock(self.lock_path):
            stored = _read_repos(path)
            kept = [
                entry
                for entry in dict.fromkeys(stored)
                if _repo_exists(entry) and entry != repo
            ]
            if kept == stored:
                return False
            _atomic_write(path, kept)
        return True
