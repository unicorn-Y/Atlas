"""Best-effort append-only audit trail for dashboard authentication.

One JSON object per line under ``dashboard-auth/audit.jsonl``. The record shape is
fixed and numeric/bounded: no password, hash, cookie or token ever reaches this
module — a session is identified by its ``jti`` only. A failed write never breaks
the login flow it was describing.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from threading import Lock
from typing import Any

AUDIT_EVENTS = frozenset({
    "login_success",
    "login_failure",
    "login_rate_limited",
    "logout",
    "setup_success",
    "setup_refused",
})

_ALLOWED_FIELDS = frozenset({
    "client_ip", "path", "reason", "jti", "expires_at", "loopback", "configured",
})


class AuthAuditLog:
    """Writes bounded auth events; construction touches no file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = Lock()

    def record(self, event: str, *, ts: float | None = None, **fields: Any) -> bool:
        """Append one event; returns ``False`` when the sink is unavailable."""
        if event not in AUDIT_EVENTS:
            raise ValueError(f"unknown audit event: {event}")
        record: dict[str, Any] = {
            "ts": round(float(ts if ts is not None else time.time()), 3),
            "event": event,
        }
        for key, value in fields.items():
            if key in _ALLOWED_FIELDS and value is not None:
                record[key] = value
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                return False
        return True


__all__ = ["AUDIT_EVENTS", "AuthAuditLog"]
