"""Safety checks for spill files: where a tool dumps oversized intermediate output.

Spill files are written by machinery, named by machinery, and read back by
machinery — which is exactly why a hostile name or a planted link is dangerous:
``open(path, "w")`` follows a symlink onto any file the user can write. The check
is therefore a decision, applied before the open, over four independent facts:

* **containment** — the resolved path must stay inside the designated spill root;
* **link-freedom** — the leaf and every ancestor below the root must be a real
  entry, not a symlink (Windows junctions and other reparse points included);
* **bounding** — size caps on what already exists and on what is about to be
  written;
* **shape** — a machine-safe file name (no controls, no reserved DOS device
  names, no separators, no trailing dot/space) and private permission bits where
  the platform has them.

The mode check is POSIX-only by necessity, and it says so in
``skipped_checks`` instead of silently passing: a caller on Windows must be able
to see that the permission assertion did not run.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

#: 64 MiB: a spill is an *intermediate*, and anything bigger belongs in chunking.
DEFAULT_MAX_SPILL_BYTES = 64 * 1024 * 1024
#: Machine-generated names are short; longer ones are an escape attempt or a bug.
MAX_SPILL_NAME_LENGTH = 200
_ALLOWED_NAME_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789._-"
)
_RESERVED_DOS_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)
_REPARSE_POINT_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

__all__ = [
    "DEFAULT_MAX_SPILL_BYTES",
    "MAX_SPILL_NAME_LENGTH",
    "SpillDecision",
    "check_spill_path",
]


@dataclass(frozen=True)
class SpillDecision:
    """Whether ``path`` may be used for a spill file/directory, and why.

    ``rule`` is a stable token: ``ok``, ``bad-name``, ``escaped-root``,
    ``path-is-root``, ``symlink*``, ``not-a-file``, ``not-a-directory``,
    ``size-limit``, ``insecure-mode``. ``skipped_checks`` names every check that
    did not apply on this platform.
    """

    allowed: bool
    reason: str
    path: str
    rule: str
    skipped_checks: tuple[str, ...] = ()
    size_bytes: int | None = None
    mode: int | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "path": self.path,
            "rule": self.rule,
            "skipped_checks": list(self.skipped_checks),
            "size_bytes": self.size_bytes,
            "mode": None if self.mode is None else oct(self.mode),
        }


def _is_reparse_or_symlink(status: os.stat_result) -> bool:
    """A symlink, or a Windows junction / other reparse point."""
    if stat.S_ISLNK(status.st_mode):
        return True
    return bool(getattr(status, "st_file_attributes", 0) & _REPARSE_POINT_FLAG)


def _name_reason(name: str) -> str | None:
    """Refusal reason for an unsafe leaf name, else ``None``."""
    if not name or name in {".", ".."}:
        return "empty or traversal file name"
    if len(name) > MAX_SPILL_NAME_LENGTH:
        return f"file name longer than {MAX_SPILL_NAME_LENGTH} characters"
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        return "control character in file name"
    if not set(name) <= _ALLOWED_NAME_CHARS:
        return "file name contains characters Atlas never generates for spills"
    if name.endswith((".", " ")):
        return "file name ends with a dot or space (Windows strips it, POSIX keeps it)"
    stem = name.split(".", 1)[0].lower()
    if stem in _RESERVED_DOS_NAMES:
        return f"file name is a reserved device name: {stem}"
    return None


def _link_reason(lexical: Path, root: Path) -> str | None:
    """Refusal reason for a symlink/reparse point at the leaf or an ancestor.

    The walk is *lexical* (``lexical`` is the absolute, unresolved path): a
    symlinked leaf resolves to its target, so checking the resolved path would
    look at the target and see an ordinary file. The spill root itself is not
    inspected — it is call-site configuration, and on platforms where the temp
    root is a symlink (``/var`` -> ``/private/var``) refusing it would refuse
    every legitimate spill; containment is enforced on the resolved path.
    """
    candidates: list[Path] = [lexical]
    current = lexical.parent
    for _step in range(64):
        if current == root or not current.is_relative_to(root):
            break
        candidates.append(current)
        if current.parent == current:
            break
        current = current.parent
    for candidate in candidates:
        if not os.path.lexists(candidate):
            continue
        try:
            status = os.lstat(candidate)
        except OSError:
            return f"cannot stat spill path component: {candidate}"
        if _is_reparse_or_symlink(status):
            label = "spill target" if candidate == lexical else "spill path component"
            return f"refusing a symlink or reparse point as the {label}: {candidate}"
    return None


def check_spill_path(
    path: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str],
    max_bytes: int = DEFAULT_MAX_SPILL_BYTES,
    content_bytes: int | None = None,
    require_private: bool = True,
    expect: str = "file",
    operation: str = "write",
) -> SpillDecision:
    """Decide whether ``operation`` may use ``path`` as a spill target under ``root``.

    ``content_bytes`` is the size about to be written; ``max_bytes`` bounds both
    that and any already-existing file. ``expect`` is ``file``, ``dir`` or
    ``any``. Permission bits are asserted on POSIX and reported as skipped on
    Windows.
    """
    del operation  # decisions are identical for create/write/delete; kept for call-site symmetry
    candidate = Path(os.path.expanduser(str(path)))
    root_path = Path(os.path.expanduser(str(root)))
    lexical = Path(os.path.abspath(candidate))
    root_lexical = Path(os.path.abspath(root_path))
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return SpillDecision(False, "path cannot be resolved", str(candidate), "unresolvable")
    try:
        root_resolved = root_path.resolve()
    except (OSError, RuntimeError, ValueError):
        return SpillDecision(False, "spill root cannot be resolved", str(root_path), "unresolvable")

    name_reason = _name_reason(lexical.name)
    if name_reason is not None:
        return SpillDecision(False, name_reason, str(resolved), "bad-name")
    if resolved == root_resolved:
        return SpillDecision(
            False, "spill target is the spill root itself", str(resolved), "path-is-root"
        )
    if not resolved.is_relative_to(root_resolved):
        return SpillDecision(
            False,
            f"spill path escapes its root: {resolved} is not inside {root_resolved}",
            str(resolved),
            "escaped-root",
        )
    link_reason = _link_reason(lexical, root_lexical)
    if link_reason is not None:
        return SpillDecision(False, link_reason, str(resolved), "symlink")

    skipped: list[str] = []
    size_bytes: int | None = None
    mode: int | None = None
    exists = os.path.lexists(resolved)
    if exists:
        try:
            status = os.lstat(resolved)
        except OSError as exc:
            return SpillDecision(
                False,
                f"cannot stat spill target: {type(exc).__name__}",
                str(resolved),
                "unreadable",
            )
        is_dir = stat.S_ISDIR(status.st_mode)
        if expect == "file" and not stat.S_ISREG(status.st_mode):
            return SpillDecision(
                False,
                "spill target exists and is not a regular file",
                str(resolved),
                "not-a-file",
            )
        if expect == "dir" and not is_dir:
            return SpillDecision(
                False,
                "spill target exists and is not a directory",
                str(resolved),
                "not-a-directory",
            )
        if not is_dir:
            size_bytes = int(status.st_size)
        mode = stat.S_IMODE(status.st_mode)
    if size_bytes is not None and size_bytes > max_bytes:
        return SpillDecision(
            False,
            f"existing spill file is {size_bytes} bytes, above the {max_bytes}-byte limit",
            str(resolved),
            "size-limit",
            tuple(skipped),
            size_bytes,
            mode,
        )
    if content_bytes is not None and content_bytes > max_bytes:
        return SpillDecision(
            False,
            f"content is {content_bytes} bytes, above the {max_bytes}-byte limit",
            str(resolved),
            "size-limit",
            tuple(skipped),
            size_bytes,
            mode,
        )
    if os.name == "nt":
        skipped.append("posix-permission-mode")
    elif require_private and mode is not None and mode & 0o077:
        return SpillDecision(
            False,
            f"spill target mode {oct(mode)} grants group/other access",
            str(resolved),
            "insecure-mode",
            tuple(skipped),
            size_bytes,
            mode,
        )
    return SpillDecision(
        True, "spill target passed containment, link, size and name checks", str(resolved), "ok",
        tuple(skipped), size_bytes, mode,
    )
