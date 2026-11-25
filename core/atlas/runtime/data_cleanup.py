"""Pure planning for a data-only wipe: what may go, what must stay, and why it is refused.

A profile home mixes disposable state (logs, caches of user data, a session store) with the
*install* that is currently executing the wipe.  Deleting the second kind leaves a machine that
cannot restart, and deleting a link's target reaches outside the home entirely.  Planning is
therefore a separate, testable step with no side effects:

* a hard-coded protection set covers the virtualenv, the store, installs, tool/bin directories,
  caches, the spawn ledger, the gateway and backup locks, provider-plugin snapshots, the active
  session lock, the cron tick lock and the checkpoint store;
* the filesystem root is always refused, and the user home is refused unless the caller opts in;
* a symlink or junction is only ever a directory entry to delete — its target is never walked;
* when a path is an ancestor of a protected path, it is not removed: only its non-protected
  siblings are, recursively.

Execution (:func:`apply_data_removal`) refuses a plan that carries a refusal and re-checks that a
path's parent did not turn into a link after the plan was made.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "DataRemovalPlan",
    "PROTECTED_DIR_NAMES",
    "PROTECTED_FILE_NAMES",
    "PROTECTED_NESTED_NAMES",
    "RemovalReport",
    "apply_data_removal",
    "default_protected_paths",
    "plan_data_removal",
]

log = logging.getLogger(__name__)

PROTECTED_DIR_NAMES = (
    "venv",
    "store",
    "installs",
    "tools",
    "bin",
    "cache",
    "provider_snapshots",
    "provider-snapshots",
    "checkpoints",
)
PROTECTED_FILE_NAMES = (
    "spawn-ledger.json",
    "spawn-ledger.json.lock",
    "gateway.lock",
    ".backup.lock",
)
PROTECTED_NESTED_NAMES = (
    "runtime/active_sessions.lock",
    "runtime/active_sessions.json",
    "cron/.tick.lock",
    "cron/.tick.lock.tmp",
)


@dataclass(frozen=True)
class DataRemovalPlan:
    """The result of planning: removable entries, protected entries, and a refusal when unsafe."""

    root: Path
    remove: tuple[Path, ...] = ()
    keep: tuple[Path, ...] = ()
    refused: str | None = None
    protected: tuple[Path, ...] = ()

    @property
    def ok(self) -> bool:
        """Whether the plan may be executed."""
        return self.refused is None


@dataclass(frozen=True)
class RemovalReport:
    """What :func:`apply_data_removal` removed, and what it could not."""

    removed: tuple[Path, ...] = ()
    failed: tuple[tuple[Path, str], ...] = ()
    refused: str | None = None

    @property
    def ok(self) -> bool:
        return self.refused is None and not self.failed


def default_protected_paths(root: str | Path) -> tuple[Path, ...]:
    """Every path that must survive a data wipe of *root* (the profile home)."""
    base = Path(root)
    protected = [base / name for name in PROTECTED_DIR_NAMES]
    protected += [base / name for name in PROTECTED_FILE_NAMES]
    protected += [base / name for name in PROTECTED_NESTED_NAMES]
    return tuple(protected)


def is_link_like(path: Path) -> bool:
    """Whether *path* is a symlink or a Windows junction (a directory entry, not a directory)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True  # unreadable: treat as a link so nothing is walked
    checker = getattr(os.path, "isjunction", None)
    if checker is None:
        return False
    try:
        return bool(checker(path))
    except OSError:
        return True


def _refusal(root: Path, allow_home: bool) -> str | None:
    if root == Path(root.anchor) or root.parent == root:
        return f"refusing to erase an entire filesystem: {root}"
    try:
        home = Path.home().resolve()
    except OSError:
        home = None
    if not allow_home and home is not None and root == home:
        return f"refusing to erase the user home: {root}"
    return None


def plan_data_removal(
    root: str | Path,
    *,
    protected: Iterable[str | Path] = (),
    allow_home: bool = False,
) -> DataRemovalPlan:
    """Plan a data wipe of *root*: ``remove`` / ``keep`` / a ``refused`` reason.

    Pure: only ``lstat``/``resolve`` calls are made.  A path is removable only when it is neither a
    protected path nor an ancestor of one.
    """
    base = Path(root).expanduser()
    try:
        base = base.resolve()
    except OSError as exc:
        return DataRemovalPlan(root=base, refused=f"cannot resolve the root: {exc}")
    refusal = _refusal(base, allow_home)
    if refusal is not None:
        return DataRemovalPlan(root=base, refused=refusal)
    if not base.is_dir():
        return DataRemovalPlan(root=base, refused=f"root is not a directory: {base}")
    protected_set: list[Path] = [
        path.resolve(strict=False) for path in default_protected_paths(base)
    ]
    for extra in protected:
        try:
            candidate = Path(extra).expanduser().resolve(strict=False)
        except OSError:
            continue
        if candidate == base or candidate.is_relative_to(base):
            protected_set.append(candidate)
    protected_set = list(dict.fromkeys(protected_set))
    removable: list[Path] = []
    kept: list[Path] = []

    def protected_from(path: Path) -> bool:
        return any(
            path == root_path or path.is_relative_to(root_path) for root_path in protected_set
        )

    def ancestor_of_protected(path: Path) -> bool:
        return any(
            root_path.is_relative_to(path) and root_path != path for root_path in protected_set
        )

    def visit(path: Path) -> None:
        try:
            mode = path.lstat().st_mode
        except OSError:
            kept.append(path)
            return
        if protected_from(path):
            kept.append(path)
            return
        if is_link_like(path):
            removable.append(path)  # delete the entry, never its target
            return
        if ancestor_of_protected(path):
            if stat.S_ISDIR(mode):
                try:
                    children = sorted(path.iterdir())
                except OSError:
                    kept.append(path)
                    return
                for child in children:
                    visit(child)
            else:
                kept.append(path)
            return
        removable.append(path)

    try:
        children = sorted(base.iterdir())
    except OSError as exc:
        return DataRemovalPlan(root=base, refused=f"cannot list the root: {exc}")
    for child in children:
        visit(child)
    return DataRemovalPlan(
        root=base,
        remove=tuple(removable),
        keep=tuple(sorted(kept)),
        protected=tuple(sorted(protected_set)),
    )


def _rmtree_handler(func, target, exc_info) -> None:
    """Retry an unlink after clearing the read-only bit Windows keeps on packed files."""
    del exc_info
    with contextlib.suppress(OSError):
        os.chmod(target, 0o666)
        func(target)


def _remove_entry(path: Path) -> None:
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        path.unlink()
    elif not stat.S_ISDIR(mode):
        path.unlink()
    elif is_link_like(path):
        path.rmdir()  # a junction: removes the directory entry only
    elif sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_rmtree_handler)
    else:  # pragma: no cover - Python 3.11 compatibility
        shutil.rmtree(path, onerror=lambda func, target, info: _rmtree_handler(func, target, info))


def apply_data_removal(plan: DataRemovalPlan) -> RemovalReport:
    """Execute an accepted plan; refuses a plan that carries a refusal, records per-path errors."""
    if plan.refused is not None:
        return RemovalReport(refused=plan.refused)
    removed: list[Path] = []
    failed: list[tuple[Path, str]] = []
    for path in plan.remove:
        try:
            if path.parent.resolve() != path.parent:
                failed.append((path, "parent directory changed after confirmation"))
                continue
            _remove_entry(path)
            removed.append(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failed.append((path, str(exc)))
            log.warning("could not remove %s: %s", path, exc)
    return RemovalReport(removed=tuple(removed), failed=tuple(failed))
