"""Persistent delivery-id replay protection (PACK-47).

A verified webhook delivery id is claimed exactly once.  The claim lives in
SQLite under the data directory, not in process memory: restarting the backend
must not let GitHub redeliver the same delivery and run an automation twice.

The table is bounded two ways — a retention TTL (default 30 days) and a maximum
row count (default 10 000, oldest evicted first).  Eviction is a deliberate
trade-off: unbounded replay history would itself become a disk/memory problem.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from atlas.webhooks.base import (
    MAX_DELIVERY_ID_CHARS,
    WebhookStorageUnavailable,
)

DEFAULT_MAX_RECORDS = 10_000
DEFAULT_TTL_SECONDS = 30 * 24 * 60 * 60


class DeliveryStore:
    """SQLite-backed, bounded, process-safe delivery-id ledger."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_records: int = DEFAULT_MAX_RECORDS,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock=time.time,
    ) -> None:
        if path is None:
            from atlas.config import DATA_ROOT

            path = DATA_ROOT / "data" / "webhook-deliveries.sqlite3"
        self.path = Path(path)
        if int(max_records) < 1:
            raise ValueError("max_records must be >= 1")
        if float(ttl_seconds) <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self.max_records = int(max_records)
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WebhookStorageUnavailable(
                f"cannot create webhook delivery store directory: {exc}"
            ) from exc
        try:
            return sqlite3.connect(self.path, timeout=10)
        except sqlite3.Error as exc:
            raise WebhookStorageUnavailable(
                f"cannot open webhook delivery store: {exc}"
            ) from exc

    def _prune(self, db: sqlite3.Connection, now: float, *, keep: int | None = None) -> None:
        db.execute(
            "DELETE FROM webhook_deliveries WHERE received_at < ?",
            (now - self.ttl_seconds,),
        )
        limit = self.max_records if keep is None else max(0, int(keep))
        db.execute(
            "DELETE FROM webhook_deliveries WHERE rowid NOT IN ("
            "SELECT rowid FROM webhook_deliveries ORDER BY received_at DESC, rowid DESC LIMIT ?)",
            (limit,),
        )

    def claim(
        self, provider: str, delivery_id: str, *, received_at: float | None = None,
    ) -> bool:
        """Return True the first time ``(provider, delivery_id)`` is seen.

        A duplicate returns False without touching the row.  The insert is the
        primary-key arbitration, so two processes racing the same delivery
        cannot both win.
        """
        provider = str(provider or "").strip()
        delivery_id = str(delivery_id or "").strip()
        if not provider or not delivery_id:
            raise WebhookStorageUnavailable("provider and delivery id are required")
        if len(delivery_id) > MAX_DELIVERY_ID_CHARS:
            raise WebhookStorageUnavailable("delivery id is too long")
        now = float(received_at if received_at is not None else self._clock())
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
                    "provider TEXT NOT NULL, "
                    "delivery_id TEXT NOT NULL, "
                    "received_at REAL NOT NULL, "
                    "PRIMARY KEY (provider, delivery_id))"
                )
                self._prune(db, now, keep=self.max_records - 1)
                try:
                    db.execute(
                        "INSERT INTO webhook_deliveries (provider, delivery_id, received_at) "
                        "VALUES (?, ?, ?)",
                        (provider, delivery_id, now),
                    )
                except sqlite3.IntegrityError:
                    return False
                db.commit()
                return True
            except sqlite3.Error as exc:
                raise WebhookStorageUnavailable(
                    f"webhook delivery store failed: {exc}"
                ) from exc
            finally:
                db.close()

    def seen(self, provider: str, delivery_id: str) -> bool:
        """Read-only probe used by tests/diagnostics."""
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
                    "provider TEXT NOT NULL, "
                    "delivery_id TEXT NOT NULL, "
                    "received_at REAL NOT NULL, "
                    "PRIMARY KEY (provider, delivery_id))"
                )
                row = db.execute(
                    "SELECT 1 FROM webhook_deliveries WHERE provider = ? AND delivery_id = ?",
                    (str(provider), str(delivery_id)),
                ).fetchone()
                return row is not None
            except sqlite3.Error as exc:
                raise WebhookStorageUnavailable(
                    f"webhook delivery store failed: {exc}"
                ) from exc
            finally:
                db.close()

    def count(self) -> int:
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
                    "provider TEXT NOT NULL, "
                    "delivery_id TEXT NOT NULL, "
                    "received_at REAL NOT NULL, "
                    "PRIMARY KEY (provider, delivery_id))"
                )
                row = db.execute("SELECT COUNT(*) FROM webhook_deliveries").fetchone()
                return int(row[0]) if row else 0
            except sqlite3.Error as exc:
                raise WebhookStorageUnavailable(
                    f"webhook delivery store failed: {exc}"
                ) from exc
            finally:
                db.close()

    def clear(self) -> None:
        with self._lock:
            db = self._connect()
            try:
                db.execute("DELETE FROM webhook_deliveries")
                db.commit()
            finally:
                db.close()

    def release(self, provider: str, delivery_id: str) -> None:
        """Give a delivery id back after a non-dispatch (5xx) outcome.

        A runtime that could not accept the delivery never accepted it; holding
        the claim would turn every provider retry into a 202 duplicate and lose
        the event.  Dispatch success keeps the claim forever (bounded by TTL).
        """
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "DELETE FROM webhook_deliveries WHERE provider = ? AND delivery_id = ?",
                    (str(provider), str(delivery_id)),
                )
                db.commit()
            except sqlite3.Error as exc:
                raise WebhookStorageUnavailable(
                    f"webhook delivery store failed: {exc}"
                ) from exc
            finally:
                db.close()


__all__ = [
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_TTL_SECONDS",
    "DeliveryStore",
]