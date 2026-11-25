"""Sqlite persistence for pipeline runs (failure audit + restart visibility).

One row per run holds the serialized :class:`~atlas.team.pipeline.models.PipelineRun`
(JSON), its status and timestamps.  Writes are upserts so the pipeline can
update the same run repeatedly while it advances.  The connection is shared
across the event loop and threads (``check_same_thread=False``) behind a
re-entrant lock; no await ever happens inside the critical section.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from atlas.team.pipeline.models import PipelineRun

logger = logging.getLogger(__name__)

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pipeline_runs ("
    " run_id TEXT PRIMARY KEY,"
    " spec_id TEXT NOT NULL,"
    " status TEXT NOT NULL,"
    " payload TEXT NOT NULL,"
    " created_at REAL NOT NULL,"
    " updated_at REAL NOT NULL)"
)


class PipelineRunStore:
    """Durable run store; ``":memory:"`` is accepted for tests and ephemeral runtimes."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        if self.path != ":memory:":
            from atlas.engine.state.atlas_state_wal import apply_wal_with_fallback

            apply_wal_with_fallback(self._db, db_label="Atlas pipeline runs")
        self._db.execute(_SCHEMA)
        self._db.commit()

    # -- writes --------------------------------------------------------------

    def create(self, run: PipelineRun) -> PipelineRun:
        with self._lock:
            self._upsert_locked(run, created_at=run.created_at or time.time())
        return run

    def update(self, run: PipelineRun) -> PipelineRun:
        with self._lock:
            self._upsert_locked(run, created_at=run.created_at or time.time())
        return run

    def _upsert_locked(self, run: PipelineRun, *, created_at: float) -> None:
        payload = json.dumps(run.to_dict(), ensure_ascii=False, default=str)
        self._db.execute(
            "INSERT INTO pipeline_runs (run_id, spec_id, status, payload, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(run_id) DO UPDATE SET"
            " spec_id=excluded.spec_id, status=excluded.status,"
            " payload=excluded.payload, updated_at=excluded.updated_at",
            (
                run.run_id,
                run.spec_id,
                run.status.value,
                payload,
                float(created_at),
                float(run.updated_at or time.time()),
            ),
        )
        self._db.commit()

    # -- reads ---------------------------------------------------------------

    def get(self, run_id: str) -> PipelineRun | None:
        with self._lock:
            row = self._db.execute(
                "SELECT payload FROM pipeline_runs WHERE run_id = ?", (str(run_id),)
            ).fetchone()
        return self._decode(row[0]) if row else None

    def list_runs(self, spec_id: str = "", limit: int = 50) -> list[PipelineRun]:
        query = "SELECT payload FROM pipeline_runs"
        params: tuple[Any, ...] = ()
        if spec_id:
            query += " WHERE spec_id = ?"
            params = (str(spec_id),)
        query += " ORDER BY updated_at DESC LIMIT ?"
        params += (max(1, int(limit)),)
        with self._lock:
            rows = self._db.execute(query, params).fetchall()
        runs: list[PipelineRun] = []
        for (payload,) in rows:
            run = self._decode(payload)
            if run is not None:
                runs.append(run)
        return runs

    def failed_runs(self, limit: int = 100) -> list[PipelineRun]:
        """Runs whose final status is ``failed`` or ``rolled_back`` (audit helper)."""
        return [
            run
            for run in self.list_runs(limit=limit)
            if run.status.value in {"failed", "rolled_back"}
        ]

    def delete(self, run_id: str) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM pipeline_runs WHERE run_id = ?", (str(run_id),)
            )
            self._db.commit()
            return cursor.rowcount > 0

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _decode(payload: str) -> PipelineRun | None:
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            logger.warning("[pipeline] unreadable run payload", exc_info=True)
            return None
        if not isinstance(data, dict):
            return None
        try:
            return PipelineRun.from_dict(data)
        except (TypeError, ValueError):
            logger.warning("[pipeline] malformed run payload", exc_info=True)
            return None

    def __len__(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()
        return int(row[0]) if row else 0


__all__ = ["PipelineRunStore"]
