"""Machine-wide ``(pid, create_time)`` process identity ledger.

A pid alone is a reusable number; ``(pid, create_time)`` is an incarnation.  Every
spawn is recorded with its kernel start time, so a reaper — or a writer-refusal
check — can tell a live registered process from a stranger that inherited the
number.  Entries are pruned as they are seen dead and the file is replaced
atomically, so a crashed writer never truncates the roster.

Spawn tags are stamped into the child's environment (``ATLAS_SPAWN_TAG``) so a
process also carries its own provenance when the ledger is unavailable.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "CREATE_TIME_TOLERANCE",
    "IDENTITY_LEDGER_ENV",
    "SPAWN_TAG_ENV",
    "IdentityLedger",
    "IdentityMatch",
    "default_ledger_path",
    "lookup",
        "record_spawn",
    "refuse_writers",
]

logger = logging.getLogger(__name__)

SPAWN_TAG_ENV = "ATLAS_SPAWN_TAG"
IDENTITY_LEDGER_ENV = "ATLAS_PROCESS_LEDGER"

#: Windows/Linux create times are stable epoch floats; 2 s absorbs the
#: sub-second rounding older psutil builds apply on some platforms.
CREATE_TIME_TOLERANCE = 2.0


def _live_create_time(pid: int) -> float | None:
    """Kernel start time of a live non-zombie process, or ``None``."""
    try:
        import psutil

        proc = psutil.Process(int(pid))
        if not proc.is_running():
            return None
        if os.name != "nt" and proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return float(proc.create_time())
    except Exception:  # noqa: BLE001 - best-effort OS probe, "unknown" is a valid answer
        return None


def _process_exists(pid: int) -> bool:
    """Whether ``pid`` still exists; an unreadable probe counts as existing."""
    try:
        import psutil

        return bool(psutil.pid_exists(int(pid)))
    except Exception:  # noqa: BLE001 - unknown is treated as present (fail-closed)
        return True


def _same_incarnation(live: float | None, recorded: float | None) -> bool:
    if live is None or recorded is None:
        return False
    return abs(live - float(recorded)) <= CREATE_TIME_TOLERANCE


@dataclass(frozen=True)
class IdentityMatch:
    """Answer of :meth:`IdentityLedger.lookup` for one pid.

    ``create_time`` is the *recorded* birth (``None`` when the pid was never
    registered).  ``alive`` means "the live incarnation is the recorded one";
    ``reused`` means "the pid lives, but as a different incarnation".
    """

    pid: int
    create_time: float | None
    alive: bool
    reused: bool


def default_ledger_path() -> Path:
    """Ledger path: ``ATLAS_PROCESS_LEDGER`` if set, else ``ATLAS_DATA_DIR``/home."""
    explicit = os.environ.get(IDENTITY_LEDGER_ENV)
    if explicit:
        return Path(explicit).expanduser()
    data_dir = os.environ.get("ATLAS_DATA_DIR")
    base = Path(data_dir).expanduser() if data_dir else Path.home() / ".atlas"
    return base / "process_registry" / "identity-ledger.json"


_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = _PATH_LOCKS[key] = threading.Lock()
        return lock


class IdentityLedger:
    """One JSON ledger file shared by every registry of a machine/user."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = _lock_for(self.path)

    # --- persistence ---------------------------------------------------

    def _read(self) -> list[dict[str, Any]] | None:
        """Entries; ``[]`` when missing/empty; ``None`` when corrupt (never silent)."""
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError):
            return None
        if not text.strip():
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return None
        if isinstance(parsed, list):
            return [entry for entry in parsed if isinstance(entry, dict)]
        return None

    def _read_or_quarantine(self) -> list[dict[str, Any]]:
        entries = self._read()
        if entries is None:
            parked = self.path.with_suffix(self.path.suffix + ".corrupt")
            try:
                os.replace(self.path, parked)
                logger.warning("process identity ledger was unreadable; moved to %s", parked)
            except OSError:
                pass
        return entries or []

    def _write(self, entries: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        payload = json.dumps(entries, ensure_ascii=True, indent=1)
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    # --- commands ------------------------------------------------------

    @staticmethod
    def _entry_alive(entry: dict[str, Any]) -> bool:
        """Whether the entry's pid still may be the registered process.

        Deliberately conservative: an unreadable pid or an unrecorded birth keeps
        the entry (a process may still be ours, and writer refusal must not open
        early).  ``lookup`` remains strict about proving a concrete incarnation.
        """
        pid = entry.get("pid")
        recorded = entry.get("create_time")
        if not isinstance(pid, int) or pid <= 0:
            return False
        live = _live_create_time(pid)
        if live is None:
            return _process_exists(pid)
        if not isinstance(recorded, (int, float)):
            return True
        return abs(live - float(recorded)) <= CREATE_TIME_TOLERANCE

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._read_or_quarantine())

    def record_spawn(
        self,
        pid: int,
        create_time: float | None,
        tag: str,
        *,
        home: str = "",
        argv: str = "",
        purpose: str = "",
    ) -> dict[str, Any]:
        """Register a spawned incarnation and prune entries that are provably dead."""
        entry = {
            "pid": int(pid),
            "create_time": None if create_time is None else float(create_time),
            "tag": str(tag or ""),
            "home": str(home or ""),
            "argv": str(argv or "")[:400],
            "purpose": str(purpose or ""),
            "registered_at": time.time(),
        }
        with self._lock:
            entries = self._read_or_quarantine()
            kept = [
                item for item in entries
                if isinstance(item.get("pid"), int)
                and item["pid"] != entry["pid"]
                and self._entry_alive(item)
            ]
            kept.append(entry)
            self._write(kept)
        return entry

    def forget(self, pid: int) -> bool:
        with self._lock:
            entries = self._read_or_quarantine()
            kept = [item for item in entries if item.get("pid") != int(pid)]
            changed = len(kept) != len(entries)
            if changed:
                self._write(kept)
            return changed

    def prune(self) -> int:
        """Drop every entry whose incarnation is gone; return how many went."""
        with self._lock:
            entries = self._read_or_quarantine()
            kept = [item for item in entries if self._entry_alive(item)]
            removed = len(entries) - len(kept)
            if removed:
                self._write(kept)
            return removed

    def lookup(self, pid: int) -> IdentityMatch:
        """Compare the live incarnation of ``pid`` with the recorded one."""
        target = int(pid)
        recorded: float | None = None
        found = False
        with self._lock:
            for entry in self._read_or_quarantine():
                if entry.get("pid") == target:
                    raw = entry.get("create_time")
                    recorded = float(raw) if isinstance(raw, (int, float)) else None
                    found = True
        live = _live_create_time(target)
        if not found:
            return IdentityMatch(pid=target, create_time=None, alive=False, reused=False)
        if live is None:
            return IdentityMatch(pid=target, create_time=recorded, alive=False, reused=False)
        if recorded is None:
            # No recorded birth: the pid lives but identity is unproven.
            return IdentityMatch(pid=target, create_time=None, alive=False, reused=False)
        if _same_incarnation(live, recorded):
            return IdentityMatch(pid=target, create_time=recorded, alive=True, reused=False)
        return IdentityMatch(pid=target, create_time=recorded, alive=False, reused=True)

    def refuse_writers(self, home: str) -> bool:
        """Whether a registered process that still may hold ``home`` exists.

        Fail-closed: a registered pid that psutil cannot read (permissions, a
        transient error) counts as holding the home, exactly like a live
        incarnation does.  Only a provably dead pid or a provably different
        incarnation releases the home.
        """
        wanted = os.path.normcase(os.path.abspath(str(home))) if home else ""
        if not wanted:
            return False
        with self._lock:
            entries = self._read_or_quarantine()
        for entry in entries:
            tagged_home = str(entry.get("home") or "")
            matches_home = bool(tagged_home) and os.path.normcase(
                os.path.abspath(tagged_home)
            ) == wanted
            if not matches_home:
                continue
            if self._entry_alive(entry):
                return True
            pid = entry.get("pid")
            if not isinstance(pid, int) or pid <= 0:
                continue
            if entry.get("create_time") is not None and _live_create_time(pid) is not None:
                continue  # a different (or duplicate) incarnation writes elsewhere
            if _process_exists(pid):
                return True
        return False


# --- module-level convenience (default ledger) ------------------------------


def record_spawn(
    pid: int,
    create_time: float | None,
    tag: str,
    *,
    home: str = "",
    ledger: IdentityLedger | None = None,
) -> dict[str, Any]:
    return (ledger or IdentityLedger(default_ledger_path())).record_spawn(
        pid, create_time, tag, home=home,
    )


def lookup(pid: int, *, ledger: IdentityLedger | None = None) -> IdentityMatch:
    return (ledger or IdentityLedger(default_ledger_path())).lookup(pid)


def refuse_writers(home: str, *, ledger: IdentityLedger | None = None) -> bool:
    return (ledger or IdentityLedger(default_ledger_path())).refuse_writers(home)
