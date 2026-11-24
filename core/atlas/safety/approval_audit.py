"""Append-only JSONL audit trail for approval requests and decisions.

Every ask the :class:`~atlas.safety.approval_service.ApprovalService` registers,
and every settlement (decision, automatic allow, timeout, session cancel),
produces one line here. The trail exists to answer four questions after the
fact without replaying a run:

* what was asked (tool, operation, risk, exact path scope),
* who asked (session, tool call id),
* who decided and through which transport (desktop, WS, gateway, timeout),
* how long the user had to wait.

Atomicity
---------
This is an append-only log, not a rewritten document, so a crash can at worst
truncate the last line. One record is serialized first and handed to a single
``os.write`` on a file opened with ``O_APPEND``, then ``fsync``-ed, so a reader
never observes a half-line from the same process. A process-wide lock keeps
concurrent asyncio tasks from interleaving; separate processes each append a
whole line. Windows can transiently deny the write while an antivirus scanner
holds the handle, so the write retries ``PermissionError`` five times with
10/20/40/80/160 ms backoff (the same ladder the credential store uses).

Secrets
-------
Arguments run through :func:`atlas.secrets_store.scrub` before serialization:
values under credential-like keys are masked by name, and content-based
redaction catches tokens embedded in text. Filesystem paths are preserved -
they are what the user needs to see - but a path that literally contains a
secret token is still redacted by the content rule.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "ApprovalAuditLog",
    "audit_log_path",
    "default_audit_log",
    "scrub_record",
]

_LOCK = threading.RLock()
_RETRY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.16)


def audit_log_path() -> Path:
    """The default trail location: beside the main Atlas database."""
    from atlas.config import get_config

    return get_config().db_path.parent / "approval-audit.jsonl"


#: Fields the trail itself owns. They are identifiers, not credentials, and must
#: stay readable so a request can be traced; a blanket ``scrub`` would mask
#: ``session_id`` (the hint list includes "session") and destroy the trail's
#: usefulness. Values are still content-redacted (a token pasted into a reason
#: does not survive).
_AUDIT_META_KEYS = frozenset({
    "event", "request_id", "session_id", "call_id", "tool", "reason", "risk",
    "operation", "path_prefix", "policy", "created_at", "age_ms", "ts", "epoch",
    "outcome", "source", "actor", "decision", "decision_reason", "grant",
    "arguments", "build", "profile", "scripts",
})


def _scrub_metadata(value: Any) -> Any:
    """Content-redact a metadata value without masking its key by name."""
    from atlas.secrets_store import redact, scrub, scrub_bare_tokens

    if isinstance(value, dict):
        return {
            str(key): (
                _scrub_metadata(item) if str(key) in _AUDIT_META_KEYS
                else scrub(item, str(key))
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_metadata(item) for item in value]
    if isinstance(value, str):
        return scrub_bare_tokens(redact(value))
    return value


def scrub_record(record: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy ``record`` with credential values masked.

    Audit metadata (request/session/call ids, tool, path, risk, reason) keeps
    its key names readable; free-form ``arguments`` go through the full
    name-and-content scrubber so a token under ``token``/``api_key``/``secret``
    is masked while ``path`` stays visible.

    Imports the secret scrubber lazily: the audit module is otherwise stdlib
    only, and a test that builds a bare service must not need the store.
    """
    try:
        from atlas.secrets_store import scrub

        cleaned: dict[str, Any] = {}
        for key, value in record.items():
            if key == "arguments":
                cleaned[key] = scrub(value)
            elif key in _AUDIT_META_KEYS:
                cleaned[key] = _scrub_metadata(value)
            else:
                cleaned[key] = scrub(value, str(key))
        return cleaned
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        # a scrubber failure must not lose the trail
        cleaned = {}
        for key, value in record.items():
            if any(marker in str(key).lower() for marker in (
                "token", "secret", "password", "passwd", "credential",
                "api_key", "apikey", "authorization", "cookie", "private_key",
            )):
                cleaned[key] = "***"
            else:
                cleaned[key] = value
        return cleaned


class ApprovalAuditLog:
    """One JSONL trail; safe for concurrent tasks in one process."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else audit_log_path()
        self._last_error: str | None = None

    @property
    def path(self) -> Path:
        """File this log appends to."""
        return self._path

    @property
    def last_error(self) -> str | None:
        """Most recent write error, if the last append failed."""
        return self._last_error

    def record(self, event: dict[str, Any]) -> None:
        """Append one lifecycle record. Never raises.

        The caller (the approval service) treats the trail as best effort: a
        locked or full disk must not make a pending approval undecidable.
        """
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "epoch": time.time(),
            **scrub_record(event),
        }
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        data = line.encode("utf-8")
        try:
            self._append(data)
            self._last_error = None
        except OSError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"

    def _append(self, data: bytes) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        last_error: OSError | None = None
        for delay in (0.0, *_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            with _LOCK:
                try:
                    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
                    if hasattr(os, "O_BINARY"):
                        flags |= os.O_BINARY
                    fd = os.open(self._path, flags, 0o600)
                except OSError as exc:
                    last_error = exc
                    continue
                try:
                    written = os.write(fd, data)
                    if written != len(data):
                        raise OSError(
                            f"short audit append: {written} of {len(data)} bytes",
                        )
                    os.fsync(fd)
                    return
                except OSError as exc:
                    last_error = exc
                finally:
                    os.close(fd)
        if last_error is not None:
            raise last_error
        raise OSError("approval audit append failed")

    def read(
        self,
        *,
        limit: int = 200,
        request_id: str | None = None,
        session_id: str | None = None,
        event: str | None = None,
        newest_first: bool = True,
    ) -> list[dict[str, Any]]:
        """Query the trail, newest first by default.

        Malformed lines (for example a crash-truncated tail) are skipped rather
        than raising: one bad line must not make the Inspector go blank.
        """
        if not self._path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        with _LOCK:
            text = self._path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if request_id is not None and str(item.get("request_id") or "") != request_id:
                continue
            if session_id is not None and str(item.get("session_id") or "") != session_id:
                continue
            if event is not None and str(item.get("event") or "") != event:
                continue
            rows.append(item)
        if newest_first:
            rows.reverse()
        if limit > 0:
            rows = rows[:limit]
        return rows

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        """The newest ``limit`` records."""
        return self.read(limit=limit)

    def summarize(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Counts by event / outcome / risk for the Inspector header."""
        rows = self.read(limit=0, session_id=session_id)
        events: dict[str, int] = {}
        outcomes: dict[str, int] = {}
        risks: dict[str, int] = {}
        for item in rows:
            name = str(item.get("event") or "")
            events[name] = events.get(name, 0) + 1
            outcome = item.get("outcome")
            if outcome:
                outcomes[str(outcome)] = outcomes.get(str(outcome), 0) + 1
            risk = str(item.get("risk") or "")
            if risk:
                risks[risk] = risks.get(risk, 0) + 1
        return {
            "path": str(self._path),
            "records": len(rows),
            "events": dict(sorted(events.items())),
            "outcomes": dict(sorted(outcomes.items())),
            "risks": dict(sorted(risks.items())),
        }


_default: ApprovalAuditLog | None = None
_default_path: Path | None = None


def default_audit_log() -> ApprovalAuditLog:
    """The process-wide trail for the configured data directory.

    Re-resolves the path when the config points elsewhere (tests swap
    ``ATLAS_DATA_DIR`` between cases), so two suites never share a trail.
    """
    global _default, _default_path
    path = audit_log_path()
    if _default is None or _default_path != path:
        _default = ApprovalAuditLog(path)
        _default_path = path
    return _default
