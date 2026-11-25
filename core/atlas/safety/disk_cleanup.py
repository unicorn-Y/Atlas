"""Provenance-tracked cleanup of Atlas' own ephemeral scratch files.

Only paths this process watched being *created by a tool call* are eligible:
``pre_tool_call`` snapshots which argument paths are absent, ``post_tool_call``
tracks the subset that exists now under the same ``tool_call_id``. Paths merely
named in terminal output are never tracked, and Git-tracked files are exempt
from both tracking and deletion — a ``test_*`` file in a checkout is a committed
regression test, not scratch.

The delete scope is locked to Atlas-owned roots (``DATA_ROOT/scratch``,
``DATA_ROOT/tmp`` and the ``atlas-scratch``/``atlas-tmp`` temp directories).
Cleanup only unlinks files (directories: only when empty) and revalidates the
safe-root and Git exemption per entry before deleting. Every deletion is
recorded in ``maintenance_audit`` best-effort; the audit must never block the
sweep.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_DIR_NAME = "disk-cleanup"
STATE_FILE_NAME = "tracked.json"
PRE_CALL_TTL_SECONDS = 3600.0
GIT_TIMEOUT_SECONDS = 5.0

#: Tool name -> argument extractor. Deliberately excludes result payloads:
#: a path printed by a command is not proof this process created it.
WATCHED_TOOLS = frozenset({"write_file", "patch", "terminal"})

#: Category -> maximum age in days. ``test`` files are due immediately.
AGE_THRESHOLDS_DAYS: dict[str, float] = {
    "test": 0.0,
    "temp": 7.0,
    "cron-output": 14.0,
    "scratch": 30.0,
}

_TEST_NAME_PREFIXES = ("test_", "tmp_")
_TEST_NAME_MARKERS = (".test.",)
_TEST_SUFFIXES = (".test.py", ".test.js", ".test.ts", ".test.md")

_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def default_roots() -> tuple[Path, ...]:
    """The Atlas-owned directories this tracker may ever delete inside."""
    from atlas.config import DATA_ROOT

    temp_root = Path(tempfile.gettempdir())
    return (
        DATA_ROOT / "scratch",
        DATA_ROOT / "tmp",
        temp_root / "atlas-scratch",
        temp_root / "atlas-tmp",
    )


def default_state_path() -> Path:
    from atlas.config import DATA_ROOT

    return DATA_ROOT / "data" / STATE_DIR_NAME / STATE_FILE_NAME


def _git_ok(args: list[str], timeout: float = GIT_TIMEOUT_SECONDS) -> bool:
    """Run git quietly; missing git / non-repo / timeouts all mean "no"."""
    try:
        completed = subprocess.run(
            ["git", *args], capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _single_path_arg(args: dict[str, Any]) -> set[str]:
    value = args.get("path")
    return {value} if isinstance(value, str) and value else set()


def _terminal_path_args(args: dict[str, Any]) -> set[str]:
    """Absolute / ``~`` tokens in a terminal command line.

    ``shlex`` keeps ``"C:\\file"`` intact in non-posix mode (quote characters
    stay on the token, so a fully wrapping pair is stripped before matching).
    """
    command = args.get("command")
    if not isinstance(command, str) or not command:
        return set()
    try:
        tokens = shlex.split(command, posix=os.name == "posix")
    except ValueError:
        return set()
    paths: set[str] = set()
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
            token = token[1:-1]
        if token.startswith(("/", "~")) or _DRIVE_PATH_RE.match(token):
            paths.add(token)
    return paths


_PATH_EXTRACTORS = {
    "write_file": _single_path_arg,
    "patch": _single_path_arg,
    "terminal": _terminal_path_args,
}


class DiskCleanupTracker:
    """Track tool-created scratch files and sweep the aged ones safely."""

    def __init__(
        self, roots: Iterable[str | Path] | None = None,
        state_path: str | Path | None = None, audit: bool = True,
    ) -> None:
        self.roots: tuple[Path, ...] = tuple(
            Path(item) for item in (roots if roots is not None else default_roots())
        )
        self.state_path = Path(state_path) if state_path is not None else default_state_path()
        self.audit = bool(audit)
        self._pre_calls: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}

    # -- scope -----------------------------------------------------------

    def _resolved_roots(self) -> list[Path]:
        resolved: list[Path] = []
        for root in self.roots:
            try:
                resolved.append(root.expanduser().resolve(strict=False))
            except (OSError, RuntimeError):
                continue
        return resolved

    def is_safe_path(self, path: str | Path) -> bool:
        """True only for a path strictly inside one configured Atlas scratch root."""
        raw = Path(path).expanduser()
        if ".." in raw.parts:
            return False
        try:
            resolved = raw.resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        if resolved.parent == resolved:
            return False  # a drive/filesystem root is never a cleanup target
        try:
            home = Path.home().resolve(strict=False)
        except (OSError, RuntimeError):
            home = None
        if home is not None and resolved == home:
            return False
        for root in self._resolved_roots():
            if resolved == root or root.parent == root:
                continue  # never offer the root itself, and never trust a broad root
            if resolved == home:
                continue
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            return True
        return False

    def _root_for(self, path: Path) -> Path | None:
        try:
            resolved = path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            return None
        for root in self._resolved_roots():
            if resolved == root or root.parent == root:
                continue
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            return root
        return None

    def git_tracked(self, path: str | Path) -> bool:
        """True when the enclosing repo tracks *path* (``:(literal)`` name match)."""
        candidate = Path(path).expanduser()
        return _git_ok(
            ["-C", str(candidate.parent), "ls-files", "--error-unmatch", "--",
             ":(literal)" + candidate.name],
        )

    # -- classification --------------------------------------------------

    def _cron_control_paths(self) -> frozenset[str]:
        from atlas.config import DATA_ROOT

        protected: set[str] = set()
        for parent in ("cron", "cronjobs"):
            base = (DATA_ROOT / parent).resolve(strict=False)
            for item in (base, base / "output", base / "jobs.json", base / ".tick.lock"):
                protected.add(str(item))
        return frozenset(protected)

    def _is_cron_control_path(self, path: Path) -> bool:
        try:
            resolved = str(path.resolve(strict=False))
        except (OSError, RuntimeError):
            return False
        return resolved in self._cron_control_paths()

    def guess_category(self, path: str | Path) -> str | None:
        """Category label for *path*, or None when it must not be tracked/deleted."""
        raw = Path(path).expanduser()
        if not self.is_safe_path(raw):
            return None
        root = self._root_for(raw)
        if root is None or self._is_cron_control_path(raw):
            return None
        try:
            relative = raw.resolve(strict=False).relative_to(root.resolve(strict=False))
        except (ValueError, OSError, RuntimeError):
            return None
        parts = relative.parts
        first = parts[0].lower() if parts else ""
        if first in {"cron", "cronjobs"}:
            # Only the disposable output subtree; the scheduler control plane
            # (jobs.json / .tick.lock / the output directory itself) stays.
            if len(parts) >= 2 and parts[1].lower() == "output":
                return None if self._is_cron_control_path(raw) else "cron-output"
            return None
        if first in {"cron-output", "cron_output"}:
            return "cron-output"
        if first in {"test", "tests"}:
            return "test"
        if first in {"tmp", "temp"}:
            return "temp"

        name = raw.name
        if name.startswith(_TEST_NAME_PREFIXES) or name.endswith(_TEST_SUFFIXES) \
                or any(marker in name for marker in _TEST_NAME_MARKERS):
            # Git-owned files are committed artifacts, never disposable scratch.
            return None if self.git_tracked(raw) else "test"
        if first == "scratch":
            return "scratch"
        return "temp" if root.name.lower() in {"tmp", "atlas-tmp"} else "scratch"

    # -- state -----------------------------------------------------------

    def _load_tracked(self) -> list[dict[str, Any]]:
        if not self.state_path.is_file():
            return []
        for candidate in (
            self.state_path,
            self.state_path.with_name(self.state_path.name + ".bak"),
        ):
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, list):
                return [item for item in payload if isinstance(item, dict) and item.get("path")]
            if candidate is self.state_path:
                logger.warning("disk-cleanup state is not a list; trying backup")
        if self.state_path.is_file():
            logger.warning("disk-cleanup state unreadable; starting fresh")
        return []

    def _save_tracked(self, tracked: list[dict[str, Any]]) -> None:
        from atlas.atomic_io import atomic_write_text

        backup = self.state_path.with_name(self.state_path.name + ".bak")
        try:
            if self.state_path.is_file():
                atomic_write_text(
                    backup, self.state_path.read_text(encoding="utf-8-sig"),
                    mode=0o600, create_parents=True,
                )
            atomic_write_text(
                self.state_path, json.dumps(tracked, indent=2, ensure_ascii=False),
                mode=0o600, create_parents=True,
            )
        except (OSError, ValueError) as exc:
            logger.debug("disk-cleanup could not persist tracking state: %s", exc)

    def tracked(self) -> list[dict[str, Any]]:
        return self._load_tracked()

    def track(self, path: str | Path, category: str) -> bool:
        """Register an existing, safe, non-Git-tracked path. Returns True if new."""
        if category not in AGE_THRESHOLDS_DAYS:
            return False
        candidate = Path(path).expanduser()
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        if not resolved.exists() or not self.is_safe_path(resolved):
            return False
        if self._is_cron_control_path(resolved):
            return False
        if self.git_tracked(resolved):
            return False
        tracked = self._load_tracked()
        if any(item.get("path") == str(resolved) for item in tracked):
            return False
        try:
            size = resolved.stat().st_size if resolved.is_file() else 0
        except OSError:
            size = 0
        tracked.append({
            "path": str(resolved),
            "timestamp": datetime.now(UTC).isoformat(),
            "category": category,
            "size": size,
        })
        self._save_tracked(tracked)
        return True

    # -- hooks -----------------------------------------------------------

    def pre_tool_call(
        self, tool_name: str, args: Any, tool_call_id: str, session_id: str = "",
    ) -> None:
        """Snapshot which argument paths do not exist before the call."""
        extractor = _PATH_EXTRACTORS.get(tool_name)
        if not tool_call_id or extractor is None or not isinstance(args, dict):
            return
        absent: set[str] = set()
        try:
            for value in extractor(args):
                candidate = Path(value).expanduser()
                if not candidate.exists():
                    absent.add(str(candidate))
        except (OSError, ValueError, RuntimeError):
            return
        now = time.monotonic()
        with_key = ((session_id or "default"), str(tool_call_id))
        for key in [key for key, (stamp, _paths) in self._pre_calls.items()
                    if now - stamp > PRE_CALL_TTL_SECONDS]:
            del self._pre_calls[key]
        self._pre_calls[with_key] = (now, frozenset(absent))

    def post_tool_call(
        self, tool_name: str, args: Any, tool_call_id: str, session_id: str = "",
        result: Any = None,
    ) -> list[str]:
        """Track only paths this same call created (absent before, present now)."""
        extractor = _PATH_EXTRACTORS.get(tool_name)
        if not tool_call_id or extractor is None or not isinstance(args, dict):
            return []
        absent = self._pre_calls.pop(((session_id or "default"), str(tool_call_id)),
                                     (0.0, frozenset()))[1]
        if not absent:
            return []
        created: list[str] = []
        try:
            candidates = extractor(args)
        except (OSError, ValueError, RuntimeError):
            return []
        # ``result`` is ignored on purpose: terminal output paths are not proof.
        for value in candidates:
            candidate = Path(value).expanduser()
            try:
                if str(candidate) not in absent or not candidate.exists():
                    continue
            except (OSError, ValueError, RuntimeError):
                continue
            category = self.guess_category(candidate)
            if category is not None and self.track(candidate, category):
                created.append(str(candidate.resolve(strict=False)))
        return created

    # -- cleanup ---------------------------------------------------------

    def _audit_delete(self, path: Path, category: str, size: int) -> None:
        if not self.audit:
            return
        try:
            from atlas.diagnostic_store import record_audit_event

            record_audit_event("disk_cleanup", "delete", details={
                "path": str(path), "category": category, "bytes": int(size),
            })
        except Exception as exc:  # noqa: BLE001 - the audit must never block a sweep
            logger.debug("disk-cleanup audit event failed: %s", exc)

    def _age_days(self, path: Path, item: dict[str, Any], now: datetime) -> float:
        try:
            modified = path.stat().st_mtime
        except OSError:
            try:
                parsed = datetime.fromisoformat(str(item.get("timestamp") or ""))
            except ValueError:
                return 0.0
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return max(0.0, (now - parsed).total_seconds() / 86400.0)
        return max(0.0, (now - datetime.fromtimestamp(modified, UTC)).total_seconds() / 86400.0)

    @staticmethod
    def _is_due(category: str, age_days: float) -> bool:
        limit = AGE_THRESHOLDS_DAYS.get(category)
        if limit is None:
            return False
        return age_days >= 0.0 if category == "test" else age_days > limit

    def cleanup(self, now: datetime | None = None, dry_run: bool = False) -> dict[str, Any]:
        """Delete due, tracked, still-safe, non-Git files (empty dirs only)."""
        moment = now or datetime.now(UTC)
        trusted_roots = {str(root) for root in self._resolved_roots()}
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        bytes_freed = 0
        remaining: list[dict[str, Any]] = []
        for item in self._load_tracked():
            path = Path(str(item.get("path") or ""))
            category = str(item.get("category") or "")
            if category not in AGE_THRESHOLDS_DAYS:
                skipped.append({"path": str(path), "reason": "unknown category"})
                continue
            if not path.exists():
                continue  # stale entry, forget it
            try:
                resolved = path.resolve(strict=False)
            except (OSError, RuntimeError):
                skipped.append({"path": str(path), "reason": "unresolvable"})
                remaining.append(item)
                continue
            if str(resolved) in trusted_roots:
                skipped.append({"path": str(resolved), "reason": "cleanup root"})
                remaining.append(item)
                continue
            # Revalidate every entry: stale state may predate a root/Git change.
            if not self.is_safe_path(resolved):
                skipped.append({"path": str(resolved), "reason": "outside safe roots"})
                remaining.append(item)
                continue
            if self._is_cron_control_path(resolved) or self.guess_category(resolved) != category:
                skipped.append({"path": str(resolved), "reason": "reclassified"})
                remaining.append(item)
                continue
            if self.git_tracked(resolved):
                skipped.append({"path": str(resolved), "reason": "git-tracked"})
                remaining.append(item)
                continue
            age = self._age_days(resolved, item, moment)
            if not self._is_due(category, age):
                remaining.append(item)
                continue
            if resolved.is_file():
                try:
                    size = resolved.stat().st_size
                except OSError:
                    size = 0
                if dry_run:
                    deleted.append(str(resolved))
                    bytes_freed += size
                    remaining.append(item)
                    continue
                try:
                    resolved.unlink()
                except OSError as exc:
                    skipped.append({"path": str(resolved), "reason": f"delete failed: {exc}"})
                    remaining.append(item)
                    continue
                deleted.append(str(resolved))
                bytes_freed += size
                self._audit_delete(resolved, category, size)
                continue
            if resolved.is_dir():
                if dry_run:
                    deleted.append(str(resolved))
                    remaining.append(item)
                    continue
                try:
                    resolved.rmdir()  # empty directories only — never rmtree
                except OSError as exc:
                    skipped.append({
                        "path": str(resolved),
                        "reason": f"not an empty directory: {exc}",
                    })
                    remaining.append(item)
                    continue
                deleted.append(str(resolved))
                self._audit_delete(resolved, category, 0)
                continue
            skipped.append({"path": str(resolved), "reason": "not a regular file"})
            remaining.append(item)
        if not dry_run:
            self._save_tracked(remaining)
        return {"deleted": deleted, "skipped": skipped, "bytes_freed": bytes_freed}
