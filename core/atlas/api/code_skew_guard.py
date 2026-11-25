"""Detect running code that drifted from the checkout after a hot update.

A long-lived Atlas process has its ``sys.modules`` frozen at boot.  If the
checkout is updated underneath it (``git pull``, a worktree switch, a packaged
update), a first-time lazy import can resolve a freshly written module against
a stale cached dependency and raise ``ImportError``.  This module snapshots the
checkout revision at startup, detects drift against the on-disk revision, and
persists a ``restart-required`` marker that the diagnostics page can surface.

Marker lifecycle:

* :func:`mark_restart_required` atomically writes
  ``DATA_ROOT/state/code-skew.json`` with the boot and disk SHAs.
* :func:`clear_on_boot` runs at process startup.  The marker describes *stale
  code still in memory*, so it is only cleared when the marker's recorded
  ``disk_sha`` equals the revision currently on disk: that proves this new
  process booted after the drift and therefore loaded the new code.  If the
  checkout moved again since the marker was written, the marker is retained
  and refreshed with the newest disk SHA (this process is still stale, and the
  next restart has another revision to load).
* :func:`restart_required_state` is the diagnostics payload; it never raises.

If the revision cannot be read (non-git install, git missing, IO error), the
snapshot stays ``None`` and every check no-ops.  A false "restart required"
banner is worse than a missed one.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_GIT_TIMEOUT_SECS = 5.0
_SHA_LABEL_LEN = 10
_OFF_WORDS = frozenset({"", "off", "none", "false", "disabled"})

_LOCK = threading.RLock()
_boot_recorded = False
_boot_fingerprint: str | None = None

__all__ = [
    "CodeSkew",
    "RestartMarker",
    "clear_on_boot",
    "clear_restart_marker",
    "current_code_sha",
    "detect_code_skew",
    "mark_restart_required",
    "read_restart_marker",
    "record_boot_fingerprint",
    "reset_boot_fingerprint",
    "restart_required_state",
]


@dataclass(frozen=True)
class CodeSkew:
    """Boot revision versus the revision now on disk."""

    boot_fingerprint: str
    disk_fingerprint: str
    boot_sha: str
    disk_sha: str
    boot_label: str
    disk_label: str


@dataclass(frozen=True)
class RestartMarker:
    """Persisted ``restart-required`` record."""

    boot_sha: str | None
    disk_sha: str | None
    detected_at: str
    reason: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "boot_sha": self.boot_sha,
            "disk_sha": self.disk_sha,
            "detected_at": self.detected_at,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# git fingerprint
# ---------------------------------------------------------------------------


def _default_project_root() -> Path:
    try:
        from atlas.config import PROJECT_ROOT

        return Path(PROJECT_ROOT)
    except Exception:  # noqa: BLE001 - path resolution must not break boot
        return Path(__file__).resolve().parents[3]


def _git(*args: str) -> str | None:
    """Run one read-only git query; ``None`` on any failure."""
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        completed = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECS,
            env=environment,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


def _fingerprint(project_root: Path | str | None = None) -> str | None:
    """``git:<ref>:<sha>`` for the checkout at ``project_root``, else ``None``.

    The queried directory must be the repository's own top level.  A random
    directory that merely sits below some repository must not inherit that
    repository's revision, or a user working inside a larger tree would see a
    false drift banner.
    """
    try:
        root = Path(project_root) if project_root is not None else _default_project_root()
        if not root.is_dir():
            return None
        root = root.resolve()
        toplevel = _git("-C", str(root), "rev-parse", "--show-toplevel")
        if toplevel is None or Path(toplevel).resolve() != root:
            return None
        ref = _git("-C", str(root), "rev-parse", "--abbrev-ref", "HEAD")
        sha = _git("-C", str(root), "rev-parse", "HEAD")
    except (OSError, TypeError, ValueError):
        return None
    if not ref or not sha:
        return None
    if not all(character in "0123456789abcdef" for character in sha.lower()):
        return None
    return f"git:{ref}:{sha}"


def _sha_of(fingerprint: str | None) -> str | None:
    if not fingerprint:
        return None
    sha = fingerprint.rsplit(":", 1)[-1]
    return sha or None


def _short_label(fingerprint: str) -> str:
    sha = fingerprint.rsplit(":", 1)[-1]
    return sha[:_SHA_LABEL_LEN] if len(sha) > _SHA_LABEL_LEN else sha


def reset_boot_fingerprint() -> None:
    """Forget the in-process boot snapshot (new-process and test seam)."""
    global _boot_recorded, _boot_fingerprint
    with _LOCK:
        _boot_recorded = False
        _boot_fingerprint = None


def record_boot_fingerprint(project_root: Path | str | None = None) -> str | None:
    """Snapshot the checkout revision for this process (idempotent).

    The first successful call wins.  When the revision is unreadable the
    snapshot is recorded as "unavailable" so later calls do not retry and every
    drift check stays a no-op instead of producing a false positive.
    """
    global _boot_recorded, _boot_fingerprint
    try:
        with _LOCK:
            if _boot_recorded:
                return _boot_fingerprint
            _boot_fingerprint = _fingerprint(project_root)
            _boot_recorded = True
            return _boot_fingerprint
    except Exception:  # noqa: BLE001 - a boot snapshot must never break startup
        logger.warning("recording the boot revision failed", exc_info=True)
        return None


def current_code_sha() -> str | None:
    """Full SHA of the checkout on disk right now, or ``None`` when unresolved."""
    try:
        return _sha_of(_fingerprint())
    except Exception:  # noqa: BLE001 - advisory lookup
        return None


def detect_code_skew(project_root: Path | str | None = None) -> CodeSkew | None:
    """Return boot-vs-disk drift, or ``None`` when identical/unresolvable.

    A drift is reported only when both the boot snapshot and the current disk
    revision are readable and differ.  Any unreadable side yields ``None``.
    """
    try:
        with _LOCK:
            boot = _boot_fingerprint
        if boot is None:
            return None
        current = _fingerprint(project_root)
        if current is None or current == boot:
            return None
        boot_sha = _sha_of(boot)
        disk_sha = _sha_of(current)
        if boot_sha is None or disk_sha is None:
            return None
        return CodeSkew(
            boot_fingerprint=boot,
            disk_fingerprint=current,
            boot_sha=boot_sha,
            disk_sha=disk_sha,
            boot_label=_short_label(boot),
            disk_label=_short_label(current),
        )
    except Exception:  # noqa: BLE001 - detection is advisory
        logger.warning("code skew detection failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# restart-required marker
# ---------------------------------------------------------------------------


def _runtime_setting(name: str, default: Any) -> Any:
    try:
        from atlas.config import get_config

        return get_config().get(f"runtime.code_skew.{name}", default)
    except Exception:  # noqa: BLE001 - config must not break boot
        return default


def _default_marker_path() -> Path:
    try:
        from atlas.config import DATA_ROOT

        data_root = Path(DATA_ROOT)
    except Exception:  # noqa: BLE001 - fall back next to the package
        data_root = Path(__file__).resolve().parents[3] / "data"
    configured = _runtime_setting("marker_path", None)
    if isinstance(configured, str) and configured.strip().lower() not in _OFF_WORDS:
        candidate = Path(configured.strip()).expanduser()
        return candidate if candidate.is_absolute() else data_root / candidate
    return data_root / "state" / "code-skew.json"


def _marker_path(path: Path | str | None) -> Path:
    return Path(path) if path is not None else _default_marker_path()


def _timestamp(now: datetime | None) -> str:
    try:
        moment = now or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.isoformat()
    except (AttributeError, TypeError, ValueError):
        return datetime.now(UTC).isoformat()


def _write_marker(target: Path, marker: RestartMarker) -> None:
    from atlas.atomic_io import atomic_write_text

    atomic_write_text(
        target,
        json.dumps(marker.as_payload(), ensure_ascii=False, indent=2, sort_keys=True),
        create_parents=True,
        fsync=True,
    )


def _read_marker_unlocked(target: Path) -> RestartMarker | None:
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    boot_sha = payload.get("boot_sha")
    disk_sha = payload.get("disk_sha")
    detected_at = payload.get("detected_at")
    reason = payload.get("reason")
    if boot_sha is not None and not isinstance(boot_sha, str):
        return None
    if disk_sha is not None and not isinstance(disk_sha, str):
        return None
    if not isinstance(detected_at, str) or not detected_at:
        return None
    if not isinstance(reason, str) or not reason:
        return None
    return RestartMarker(
        boot_sha=boot_sha or None,
        disk_sha=disk_sha or None,
        detected_at=detected_at,
        reason=reason,
    )


def mark_restart_required(
    reason: str,
    *,
    path: Path | str | None = None,
    now: datetime | None = None,
    project_root: Path | str | None = None,
) -> RestartMarker:
    """Write the ``restart-required`` marker atomically.

    ``reason`` is a short operator-facing explanation (for example
    ``"code drift after hot update"``).  ``now`` is the clock seam; naive
    datetimes are treated as UTC.  ``project_root`` pins the disk revision for
    callers that are not running from the default checkout.  Write failures are
    logged and swallowed: marking is advisory and must not break a turn.
    """
    disk_sha = _sha_of(_fingerprint(project_root))
    try:
        target: Path | None = _marker_path(path)
    except (OSError, TypeError, ValueError):
        logger.warning("resolving the restart marker path failed", exc_info=True)
        target = None
    with _LOCK:
        existing = _read_marker_unlocked(target) if target is not None else None
        boot_sha = _sha_of(_boot_fingerprint) or (existing.boot_sha if existing else None)
        try:
            reason_text = str(reason).strip()
        except Exception:  # noqa: BLE001 - a bad reason must not drop the marker
            reason_text = ""
        marker = RestartMarker(
            boot_sha=boot_sha,
            disk_sha=disk_sha,
            detected_at=_timestamp(now),
            reason=reason_text or "code drift detected",
        )
        if target is not None:
            try:
                _write_marker(target, marker)
            except Exception:  # noqa: BLE001 - marker persistence is best-effort
                logger.warning("writing the restart-required marker failed", exc_info=True)
    return marker


def read_restart_marker(path: Path | str | None = None) -> RestartMarker | None:
    """Read the marker, or ``None`` when absent/corrupt/unreadable.

    Corrupt content is treated as "no marker" (fail-safe) because a malformed
    file cannot reliably distinguish "restart needed" from "restart done".
    """
    try:
        with _LOCK:
            return _read_marker_unlocked(_marker_path(path))
    except Exception:  # noqa: BLE001 - diagnostics must not raise
        return None


def clear_restart_marker(path: Path | str | None = None) -> bool:
    """Delete the marker; ``True`` only when this call removed it."""
    try:
        with _LOCK:
            _marker_path(path).unlink()
            return True
    except FileNotFoundError:
        return False
    except (OSError, TypeError, ValueError):
        return False


def restart_required_state(path: Path | str | None = None) -> dict[str, Any]:
    """Diagnostics payload for the restart banner.

    Always contains ``restart_required``, ``boot_sha``, ``disk_sha``, ``reason``
    and ``detected_at``; values are ``None`` when no valid marker exists.
    """
    marker = read_restart_marker(path)
    if marker is None:
        return {
            "restart_required": False,
            "boot_sha": None,
            "disk_sha": None,
            "reason": None,
            "detected_at": None,
        }
    return {"restart_required": True, **marker.as_payload()}


def clear_on_boot(
    project_root: Path | str | None = None,
    path: Path | str | None = None,
) -> bool:
    """Reconcile the marker at process startup.

    Clears the marker and returns ``True`` when the marker's ``disk_sha`` equals
    the revision now on disk: the marker was written by a previous process
    against exactly the code this process loaded, so the restart requirement is
    satisfied.  This is the "cleared after restart" rule; clearing on any other
    condition would hide a live skew.

    When the disk revision is unreadable, or differs from the marker (the
    checkout moved again before this process started), the marker is retained;
    in the drifted case it is refreshed with the newest ``disk_sha`` and
    detection timestamp so diagnostics describe the current code on disk.
    Returns ``False`` in both retained cases.
    """
    try:
        return _clear_on_boot_impl(project_root, path)
    except Exception:  # noqa: BLE001 - startup reconciliation must never fail boot
        logger.warning("clearing the restart marker on boot failed", exc_info=True)
        return False


def _clear_on_boot_impl(
    project_root: Path | str | None,
    path: Path | str | None,
) -> bool:
    with _LOCK:
        target = _marker_path(path)
        marker = _read_marker_unlocked(target)
        if marker is None:
            return False
        disk_sha = _sha_of(_fingerprint(project_root))
        if disk_sha is None:
            return False
        if marker.disk_sha is not None and marker.disk_sha == disk_sha:
            try:
                target.unlink()
            except OSError:
                return False
            return True
        refreshed = RestartMarker(
            boot_sha=marker.boot_sha,
            disk_sha=disk_sha,
            detected_at=_timestamp(None),
            reason=marker.reason,
        )
        try:
            _write_marker(target, refreshed)
        except Exception:  # noqa: BLE001 - refresh is best-effort
            logger.warning("refreshing the restart-required marker failed", exc_info=True)
        return False
