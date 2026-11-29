"""Cross-process session runtime presence (ZCode session-store parity).

ZCode's SQLite session store records which process currently owns a session
runtime (``registerSessionRuntime`` / ``unregisterSessionRuntime``). Atlas kept
the lifecycle phase in process memory and the durable generation in the
admissions ledger, but there was no small, inspectable presence table telling a
second Atlas process "this session is live in PID 1234, on this host, using this
workspace, at generation N".

This module implements that table as an atomic JSON directory next to the
engine store. It is deliberately a *presence* registry, not a lock service:

* one record per session (``<home>/session-presence/<hash>.json``);
* one workspace owner marker (``ws-<hash>.json``) claimed with
  ``O_CREAT|O_EXCL`` so two processes cannot both become ready for the same
  workspace;
* heartbeats carry the owner PID and process start time, so a crashed process
  is recognised as stale instead of blocking takeover forever;
* every write is atomic (``os.replace``) and every read tolerates corruption.

The caller owns the lifecycle state machine; this module only answers "who is
present" and raises :class:`SessionPresenceConflictError` for a live conflict.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_STALE_AFTER_SECONDS",
    "PRESENCE_SCHEMA_VERSION",
    "SessionPresenceConflictError",
    "SessionPresenceError",
    "cleanup_stale_presence",
    "list_session_presence",
    "read_session_presence",
    "register_session_presence",
    "touch_session_presence",
    "unregister_session_presence",
    "workspace_key",
]

PRESENCE_SCHEMA_VERSION = 1
PRESENCE_DIRNAME = "session-presence"
DEFAULT_STALE_AFTER_SECONDS = 120.0
_LIVE_STATES = frozenset({"starting", "ready", "stopping"})


class SessionPresenceError(RuntimeError):
    """Base class for presence-registry failures."""


class SessionPresenceConflictError(SessionPresenceError):
    """Another live process owns the requested session workspace."""

    def __init__(
        self, session_id: str, workspace: str, owner: str, *, owner_pid: int | None = None,
    ) -> None:
        self.session_id = session_id
        self.workspace = workspace
        self.owner = owner
        self.owner_pid = owner_pid
        super().__init__(
            f"workspace {workspace!r} is already present in session {owner!r}"
            + (f" (pid {owner_pid})" if owner_pid else "")
        )


def _root(home: str | os.PathLike[str]) -> Path:
    return Path(home).expanduser() / PRESENCE_DIRNAME


def _slug(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def workspace_key(workspace: str | None) -> str:
    """Stable identity for workspace arbitration (case-insensitive on Windows)."""
    value = str(workspace or "").strip()
    if not value:
        return ""
    if value.casefold().startswith("ssh://"):
        return value.rstrip("/").casefold()
    try:
        return os.path.normcase(os.path.realpath(os.path.expanduser(value)))
    except (OSError, ValueError):
        return os.path.normcase(value)


def _record_path(root: Path, session_id: str) -> Path:
    return root / f"session-{_slug(session_id)}.json"


def _workspace_path(root: Path, key: str) -> Path:
    return root / f"ws-{_slug(key)}.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write one JSON object atomically; a reader never sees half a record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _process_started(pid: int) -> float | None:
    if pid <= 0:
        return None
    try:
        import psutil

        process = psutil.Process(pid)
        return float(process.create_time())
    except Exception:  # noqa: BLE001 - absence of psutil means "unknown", not "dead"
        return None


def _pid_alive(pid: int, expected_started: Any = None) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        import psutil

        if not psutil.pid_exists(pid):
            return False
        if isinstance(expected_started, (int, float)) and not isinstance(expected_started, bool):
            try:
                actual = float(psutil.Process(pid).create_time())
            except Exception:  # noqa: BLE001 - process vanished between the two calls
                return False
            # A recycled PID with a different start time is not the owner.
            return abs(actual - float(expected_started)) < 2.0
        return True
    except Exception:  # noqa: BLE001 - fall back to the portable kill probe
        if os.name == "nt":
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True


def _stale(record: dict[str, Any], now: float, stale_after: float) -> bool:
    """A live PID (start time checked) wins; the heartbeat is the fallback.

    A long-running Atlas session must not lose its workspace merely because it
    did not refresh a heartbeat file; a crashed process must still be detected.
    PID + process start time is the reliable signal on one machine. The
    heartbeat age only decides when the owner PID cannot be verified (for
    example a record copied from another host).
    """
    pid = record.get("pid")
    if _pid_alive(pid, record.get("pid_started_at")):
        return False
    if isinstance(pid, int) and pid > 0:
        # The PID is known but gone (or belongs to a recycled process).
        return True
    heartbeat = record.get("heartbeat_at")
    try:
        age = now - float(heartbeat)
    except (TypeError, ValueError):
        age = stale_after + 1.0
    return age > max(0.0, float(stale_after))


def _normalize_record(record: Any, now: float, stale_after: float) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    session_id = str(record.get("session_id") or "").strip()
    if not session_id:
        return None
    result = dict(record)
    result["session_id"] = session_id
    result["workspace"] = str(record.get("workspace") or "")
    result["workspace_key"] = str(record.get("workspace_key") or workspace_key(result["workspace"]))
    result["state"] = str(record.get("state") or "ready")
    result["stale"] = bool(record.get("stale")) or _stale(record, now, stale_after)
    return result


def list_session_presence(
    home: str | os.PathLike[str],
    *,
    include_stale: bool = True,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """All presence records, sorted by session id; stale entries are marked."""
    root = _root(home)
    current = time.time() if now is None else float(now)
    try:
        paths = sorted(root.glob("session-*.json"))
    except OSError:
        return []
    items: list[dict[str, Any]] = []
    for path in paths:
        record = _normalize_record(_read_json(path), current, stale_after)
        if record is None:
            continue
        if record["stale"] and not include_stale:
            continue
        items.append(record)
    return sorted(items, key=lambda item: item["session_id"])


def read_session_presence(
    home: str | os.PathLike[str],
    session_id: str,
    *,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
) -> dict[str, Any] | None:
    """One session's presence, or ``None`` when it was never registered."""
    key = str(session_id or "").strip()
    if not key:
        return None
    record = _read_json(_record_path(_root(home), key))
    return _normalize_record(record, time.time(), stale_after)


def _claim_workspace(
    root: Path,
    record: dict[str, Any],
    *,
    now: float,
    stale_after: float,
) -> None:
    """Atomically take the workspace owner marker or raise a live conflict."""
    key = str(record.get("workspace_key") or "")
    if not key:
        return
    path = _workspace_path(root, key)
    payload = {
        **record,
        "kind": "workspace-owner",
        "claimed_at": now,
    }
    for _attempt in range(4):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            owner = _read_json(path)
            if isinstance(owner, dict) and str(owner.get("session_id") or "") == record["session_id"]:
                _write_json(path, payload)
                return
            if isinstance(owner, dict) and not _stale(owner, now, stale_after):
                raise SessionPresenceConflictError(
                    str(record["session_id"]), str(record.get("workspace") or ""),
                    str(owner.get("session_id") or "unknown"),
                    owner_pid=owner.get("pid") if isinstance(owner.get("pid"), int) else None,
                )
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise SessionPresenceError(
                    f"could not clear a stale workspace presence marker: {exc}"
                ) from exc
            continue
        except OSError as exc:
            raise SessionPresenceError(
                f"could not claim workspace presence: {exc}"
            ) from exc
        else:
            try:
                os.write(descriptor, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return
    raise SessionPresenceError("workspace presence claim lost four races in a row")


def register_session_presence(
    home: str | os.PathLike[str],
    session_id: str,
    *,
    workspace: str | None = None,
    generation: int = 0,
    state: str = "ready",
    pid: int | None = None,
    host: str | None = None,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
) -> dict[str, Any]:
    """Mark one session runtime live; raises on a live workspace conflict.

    Re-registering the same session is idempotent and refreshes its heartbeat.
    A record whose PID is gone or whose heartbeat expired is replaced, which is
    what lets a new process take over after a crash.
    """
    key = str(session_id or "").strip()
    if not key:
        raise ValueError("session_id must not be empty")
    normalized_state = str(state or "ready").strip().lower()
    if normalized_state not in _LIVE_STATES:
        raise ValueError(f"state must be one of: {', '.join(sorted(_LIVE_STATES))}")
    root = _root(home)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SessionPresenceError(f"could not create session presence directory: {exc}") from exc
    now = time.time()
    owner_pid = int(pid if pid is not None else os.getpid())
    record = {
        "schema_version": PRESENCE_SCHEMA_VERSION,
        "session_id": key,
        "workspace": str(workspace or ""),
        "workspace_key": workspace_key(workspace),
        "generation": max(0, int(generation or 0)),
        "state": normalized_state,
        "pid": owner_pid,
        "pid_started_at": _process_started(owner_pid),
        "host": str(host or socket.gethostname()),
        "started_at": now,
        "heartbeat_at": now,
        "stale": False,
    }
    previous = _read_json(_record_path(root, key))
    previous_key = str((previous or {}).get("workspace_key") or "")
    if previous_key and previous_key != record["workspace_key"]:
        old_marker = _workspace_path(root, previous_key)
        owner = _read_json(old_marker)
        if isinstance(owner, dict) and str(owner.get("session_id") or "") == key:
            try:
                old_marker.unlink()
            except OSError:
                pass
    _claim_workspace(root, record, now=now, stale_after=stale_after)
    _write_json(_record_path(root, key), record)
    return record


def touch_session_presence(
    home: str | os.PathLike[str],
    session_id: str,
    *,
    state: str | None = None,
) -> dict[str, Any] | None:
    """Refresh the heartbeat of an existing record owned by this process."""
    key = str(session_id or "").strip()
    if not key:
        return None
    root = _root(home)
    record = _read_json(_record_path(root, key))
    if not isinstance(record, dict):
        return None
    if record.get("pid") != os.getpid():
        return record
    record["heartbeat_at"] = time.time()
    if state:
        normalized_state = str(state).strip().lower()
        if normalized_state not in _LIVE_STATES:
            raise ValueError(f"state must be one of: {', '.join(sorted(_LIVE_STATES))}")
        record["state"] = normalized_state
    _write_json(_record_path(root, key), record)
    workspace = str(record.get("workspace_key") or "")
    if workspace:
        marker = _workspace_path(root, workspace)
        owner = _read_json(marker)
        if isinstance(owner, dict) and str(owner.get("session_id") or "") == key:
            _write_json(marker, {**owner, "heartbeat_at": record["heartbeat_at"]})
    return record


def unregister_session_presence(
    home: str | os.PathLike[str],
    session_id: str,
) -> bool:
    """Remove one session record and any workspace marker it owns."""
    key = str(session_id or "").strip()
    if not key:
        return False
    root = _root(home)
    record = _read_json(_record_path(root, key))
    removed = False
    try:
        _record_path(root, key).unlink()
        removed = True
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SessionPresenceError(f"could not remove session presence: {exc}") from exc
    workspace = str((record or {}).get("workspace_key") or "")
    if workspace:
        marker = _workspace_path(root, workspace)
        owner = _read_json(marker)
        if isinstance(owner, dict) and str(owner.get("session_id") or "") == key:
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass
    return removed


def cleanup_stale_presence(
    home: str | os.PathLike[str],
    *,
    stale_after: float = DEFAULT_STALE_AFTER_SECONDS,
) -> int:
    """Remove records and workspace markers whose owner is gone."""
    root = _root(home)
    now = time.time()
    removed = 0
    try:
        paths = list(root.glob("*.json"))
    except OSError:
        return 0
    for path in paths:
        record = _read_json(path)
        if not isinstance(record, dict):
            continue
        if not _stale(record, now, stale_after):
            continue
        session_id = str(record.get("session_id") or "")
        # Only the session record removes its own marker; a workspace marker
        # whose owner record is stale is handled by the owner path below.
        if path.name.startswith("session-") and session_id:
            unregister_session_presence(home, session_id)  # also removes the marker
            removed += 1
        elif path.name.startswith("ws-"):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed