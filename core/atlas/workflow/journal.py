# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/dynamic-workflow/src/engine/engine.ts (Apache-2.0)
"""SQLite event journal and graph snapshot replay for workflow runs."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .graph import ensure_idempotency_keys, graph_from_dict, graph_to_dict, node_idempotency_key
from .types import WorkflowGraph

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    workflow_id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL,
    graph_json TEXT NOT NULL,
    status TEXT NOT NULL,
    pause_requested INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    sequence INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_events (
    workflow_id TEXT NOT NULL REFERENCES workflow_runs(workflow_id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    event_json TEXT NOT NULL,
    PRIMARY KEY (workflow_id, sequence)
);
CREATE TABLE IF NOT EXISTS workflow_context (
    workflow_id TEXT PRIMARY KEY REFERENCES workflow_runs(workflow_id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'workflow'
);
CREATE TABLE IF NOT EXISTS workflow_node_commits (
    workflow_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    output TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    committed_at TEXT NOT NULL,
    PRIMARY KEY (workflow_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS workflow_events_by_type
    ON workflow_events(workflow_id, timestamp);
CREATE INDEX IF NOT EXISTS workflow_node_commits_by_node
    ON workflow_node_commits(workflow_id, node_id);
CREATE TABLE IF NOT EXISTS workflow_node_cache (
    cache_key TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    output TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS workflow_node_cache_by_workspace
    ON workflow_node_cache(workspace, updated_at);
"""


class WorkflowJournal:
    """Own a dedicated ``workflow.db``; it never opens or alters Atlas SessionDB."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_journal_path()
        self.path = self.path.expanduser().resolve()
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(workflow_runs)")}
            if "cancel_requested" not in columns:
                connection.execute("ALTER TABLE workflow_runs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")

    def bind_context(self, workflow_id: str, conversation_id: str, *, kind: str = "workflow") -> None:
        """Associate a durable run with its owning conversation for lifecycle commands."""
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO workflow_context(workflow_id, conversation_id, kind) VALUES(?,?,?) "
                "ON CONFLICT(workflow_id) DO UPDATE SET conversation_id=excluded.conversation_id, kind=excluded.kind",
                (workflow_id, conversation_id, kind),
            )

    def current_for_conversation(self, conversation_id: str, *, kind: str | None = None) -> dict[str, Any] | None:
        query = "SELECT r.workflow_id,r.status,c.kind FROM workflow_runs r JOIN workflow_context c ON c.workflow_id=r.workflow_id WHERE c.conversation_id=?"
        args: list[Any] = [conversation_id]
        if kind:
            query += " AND c.kind=?"
            args.append(kind)
        query += " ORDER BY r.updated_at DESC LIMIT 1"
        with self._connect() as connection:
            row = connection.execute(query, args).fetchone()
        return {"workflow_id": row[0], "status": row[1], "kind": row[2]} if row else None

    def ensure_graph(self, graph: WorkflowGraph, *, resume: bool = False) -> tuple[WorkflowGraph, str, bool, bool]:
        """Create a run once or load its persisted graph for deterministic resume."""
        if not graph.workflow_id:
            raise ValueError("Workflow graph must have a workflow_id before journaling")
        ensure_idempotency_keys(graph)
        now = _utc_now()
        graph_json = _encode_graph(graph)
        input_hash = _input_hash(graph)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT input_hash, graph_json, status, pause_requested FROM workflow_runs WHERE workflow_id = ?",
                (graph.workflow_id,),
            ).fetchone()
            if row is None:
                if resume:
                    raise KeyError(f"Unknown workflow id: {graph.workflow_id}")
                connection.execute(
                    "INSERT INTO workflow_runs(workflow_id,input_hash,graph_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                    (graph.workflow_id, input_hash, graph_json, "running", now, now),
                )
                return graph_from_dict(json.loads(graph_json)), "running", False, True
            saved_hash, saved_json, status, pause_requested = row
            if not resume and saved_hash != input_hash:
                raise ValueError(f"Workflow id {graph.workflow_id!r} already exists with a different input graph")
            return graph_from_dict(json.loads(saved_json)), status, bool(pause_requested), False

    def load_graph(self, workflow_id: str) -> WorkflowGraph:
        """Replay the latest graph snapshot for a stored run."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT graph_json FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown workflow id: {workflow_id}")
        return graph_from_dict(json.loads(row[0]))

    def status(self, workflow_id: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown workflow id: {workflow_id}")
        return str(row[0])

    def pause_requested(self, workflow_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT pause_requested FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown workflow id: {workflow_id}")
        return bool(row[0])

    def cancel_requested(self, workflow_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT cancel_requested FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown workflow id: {workflow_id}")
        return bool(row[0])

    def request_cancel(self, workflow_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status,graph_json,sequence FROM workflow_runs WHERE workflow_id=?", (workflow_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown workflow id: {workflow_id}")
            if row[0] not in {"running", "paused"}:
                return
            now = _utc_now()
            if row[0] == "paused":
                graph = json.loads(row[1])
                for node in graph.get("nodes", []):
                    if node.get("status") in {"pending", "active"}:
                        node["status"] = "cancelled"
                graph_json = json.dumps(graph, ensure_ascii=False, separators=(",", ":"))
                sequence = int(row[2]) + 1
                event = {"workflow_id": workflow_id, "timestamp": now, "type": "workflow_cancelled", "message": "Workflow stopped by user."}
                connection.execute("INSERT INTO workflow_events(workflow_id,sequence,timestamp,event_json) VALUES(?,?,?,?)", (workflow_id, sequence, now, json.dumps(event, separators=(",", ":"))))
                connection.execute("UPDATE workflow_runs SET graph_json=?,status='cancelled',cancel_requested=1,sequence=?,updated_at=? WHERE workflow_id=?", (graph_json, sequence, now, workflow_id))
            else:
                connection.execute("UPDATE workflow_runs SET cancel_requested=1,updated_at=? WHERE workflow_id=?", (now, workflow_id))

    def request_pause(self, workflow_id: str) -> None:
        """Persist a cooperative pause request; the scheduler drains active nodes."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT sequence FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown workflow id: {workflow_id}")
            sequence = int(row[0]) + 1
            timestamp = _utc_now()
            event = {"workflow_id": workflow_id, "timestamp": timestamp, "type": "workflow_pause_requested"}
            connection.execute(
                "INSERT INTO workflow_events(workflow_id,sequence,timestamp,event_json) VALUES(?,?,?,?)",
                (workflow_id, sequence, timestamp, json.dumps(event, separators=(",", ":"))),
            )
            connection.execute(
                "UPDATE workflow_runs SET pause_requested = 1, sequence = ?, updated_at = ? WHERE workflow_id = ?",
                (sequence, timestamp, workflow_id),
            )

    def clear_pause_request(self, workflow_id: str) -> None:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE workflow_runs SET pause_requested = 0, updated_at = ? WHERE workflow_id = ?",
                (_utc_now(), workflow_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Unknown workflow id: {workflow_id}")

    def record_event(
        self,
        graph: WorkflowGraph,
        event: dict[str, Any],
        *,
        status: str | None = None,
        node_commit: dict[str, Any] | None = None,
    ) -> int:
        """Atomically append an event, persist the graph state, and commit a node result.

        ``node_commit`` carries ``node_id``/``idempotency_key`` (plus optional
        ``attempt``/``output``/``metadata``). It is written in the same SQLite
        transaction as the matching ``node_completed`` event and graph snapshot,
        so a crash can never leave a completed side effect without its durable
        commit record: a resumed run adopts the commit instead of re-executing.
        """
        if not graph.workflow_id:
            raise ValueError("Workflow graph has no workflow_id")
        now = _utc_now()
        event_json = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        graph_json = _encode_graph(graph)
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT sequence, status FROM workflow_runs WHERE workflow_id = ?",
                (graph.workflow_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown workflow id: {graph.workflow_id}")
            sequence = int(row[0]) + 1
            next_status = status if status is not None else str(row[1])
            connection.execute(
                "INSERT INTO workflow_events(workflow_id,sequence,timestamp,event_json) VALUES(?,?,?,?)",
                (graph.workflow_id, sequence, str(event.get("timestamp", now)), event_json),
            )
            if node_commit is not None:
                _write_node_commit(connection, graph.workflow_id, node_commit, now)
            connection.execute(
                "UPDATE workflow_runs SET graph_json = ?, status = ?, sequence = ?, updated_at = ? WHERE workflow_id = ?",
                (graph_json, next_status, sequence, now, graph.workflow_id),
            )
            return sequence

    def node_commit(self, workflow_id: str, node_id: str) -> dict[str, Any] | None:
        """Return the durable result commit of one node, if it ever completed."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT node_id, idempotency_key, attempt, output, metadata_json, committed_at "
                "FROM workflow_node_commits WHERE workflow_id = ? AND node_id = ? ORDER BY committed_at DESC LIMIT 1",
                (workflow_id, node_id),
            ).fetchone()
        return _commit_row(row)

    def node_commits(self, workflow_id: str) -> dict[str, dict[str, Any]]:
        """Return every durable node commit of a run, keyed by node id."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT node_id, idempotency_key, attempt, output, metadata_json, committed_at "
                "FROM workflow_node_commits WHERE workflow_id = ? ORDER BY committed_at",
                (workflow_id,),
            ).fetchall()
        commits: dict[str, dict[str, Any]] = {}
        for row in rows:
            commit = _commit_row(row)
            if commit is not None:
                commits[str(commit["node_id"])] = commit
        return commits

    def committed_node_ids(self, workflow_id: str) -> set[str]:
        """Return the ids of nodes whose side effects are durably committed."""
        return set(self.node_commits(workflow_id))

    def cached_node(self, workspace: str, cache_key: str) -> dict[str, Any] | None:
        """Return an explicitly cacheable node result for the same workspace."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT output,metadata_json,updated_at FROM workflow_node_cache "
                "WHERE workspace=? AND cache_key=?", (workspace, cache_key),
            ).fetchone()
        if row is None:
            return None
        try:
            metadata = json.loads(row[1]) if row[1] else {}
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict) or not metadata.get("cacheable") or metadata.get("workspace_write"):
            return None
        return {"output": row[0], "metadata": metadata, "updated_at": row[2]}

    def cache_node(self, workspace: str, cache_key: str, output: str | None,
                   metadata: dict[str, Any]) -> None:
        """Persist only results the runner explicitly marked side-effect-free."""
        if not metadata.get("cacheable") or metadata.get("workspace_write"):
            return
        metadata_json = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO workflow_node_cache(cache_key,workspace,output,metadata_json,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET "
                "workspace=excluded.workspace,output=excluded.output,metadata_json=excluded.metadata_json,updated_at=excluded.updated_at",
                (cache_key, workspace, output, metadata_json, _utc_now()),
            )

    def invalidate_node_cache(self, workspace: str, cache_keys: set[str]) -> None:
        """Drop cache entries when a completed node reports a workspace write."""
        if not cache_keys:
            return
        with self._lock, self._connect() as connection:
            connection.executemany(
                "DELETE FROM workflow_node_cache WHERE workspace=? AND cache_key=?",
                [(workspace, key) for key in cache_keys],
            )

    def latest_sequence(self, workflow_id: str) -> int:
        """Return the newest durable event sequence of a run (0 when none)."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT sequence FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown workflow id: {workflow_id}")
        return int(row[0])

    def events(self, workflow_id: str, *, after_sequence: int = 0) -> list[dict[str, Any]]:
        """Read journal events in durable sequence order, each carrying its sequence."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT sequence, event_json FROM workflow_events "
                "WHERE workflow_id = ? AND sequence > ? ORDER BY sequence",
                (workflow_id, after_sequence),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for sequence, event_json in rows:
            event = json.loads(event_json)
            event["sequence"] = int(sequence)
            events.append(event)
        return events

    def observe(self, workflow_id: str, *, after_sequence: int = 0) -> list[dict[str, Any]]:
        """Ordered observation read: identical to :meth:`events` for the durable stream."""
        return self.events(workflow_id, after_sequence=after_sequence)

    def runs_for_conversation(self, conversation_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Durable runs bound to one conversation, newest first.

        The TUI's ``/dwf`` list is session-scoped; this is the read it uses.
        Events are not loaded because the list row only needs the label and
        the run state.
        """

        bounded = max(1, min(int(limit), 100))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT r.workflow_id, r.graph_json, r.status, r.created_at, r.updated_at, r.sequence "
                "FROM workflow_runs r JOIN workflow_context c ON c.workflow_id = r.workflow_id "
                "WHERE c.conversation_id = ? ORDER BY r.updated_at DESC LIMIT ?",
                (conversation_id, bounded),
            ).fetchall()
        output: list[dict[str, Any]] = []
        for row in rows:
            try:
                graph = json.loads(row[1])
            except (TypeError, ValueError):
                graph = {}
            output.append({
                "workflow_id": row[0], "graph": graph, "status": row[2],
                "created_at": row[3], "updated_at": row[4], "sequence": row[5],
            })
        return output

    def list_runs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent durable workflow snapshots with their complete event streams."""
        bounded = max(1, min(int(limit), 500))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT workflow_id, graph_json, status, created_at, updated_at, sequence "
                "FROM workflow_runs ORDER BY updated_at DESC LIMIT ?", (bounded,),
            ).fetchall()
        return [{
            "workflow_id": row[0], "graph": json.loads(row[1]), "status": row[2],
            "created_at": row[3], "updated_at": row[4], "sequence": row[5],
            "events": self.events(row[0]),
        } for row in rows]

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=15)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


def _write_node_commit(
    connection: sqlite3.Connection,
    workflow_id: str,
    commit: dict[str, Any],
    now: str,
) -> None:
    """Insert one node commit once; the first commit of a key is authoritative."""
    node_id = str(commit.get("node_id") or "").strip()
    if not node_id:
        raise ValueError("node_commit requires a node_id")
    key = str(commit.get("idempotency_key") or "").strip()
    if not key:
        key = node_idempotency_key(workflow_id, node_id)
    metadata = commit.get("metadata")
    metadata_json = json.dumps(metadata if isinstance(metadata, dict) else {}, ensure_ascii=False, separators=(",", ":"))
    output = commit.get("output")
    connection.execute(
        "INSERT OR IGNORE INTO workflow_node_commits"
        "(workflow_id,node_id,idempotency_key,attempt,output,metadata_json,committed_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            workflow_id,
            node_id,
            key,
            max(0, int(commit.get("attempt") or 0)),
            None if output is None else str(output),
            metadata_json,
            now,
        ),
    )


def _commit_row(row: tuple[Any, ...] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        metadata = json.loads(row[4]) if row[4] else {}
    except (TypeError, ValueError):
        metadata = {}
    return {
        "node_id": str(row[0]),
        "idempotency_key": str(row[1]),
        "attempt": int(row[2]),
        "output": row[3],
        "metadata": metadata if isinstance(metadata, dict) else {},
        "committed_at": str(row[5]),
    }


def default_journal_path() -> Path:
    """Return ``<ATLAS_DATA_DIR>/workflow.db`` or the checkout's ``data/workflow.db``."""
    configured = os.environ.get("ATLAS_WORKFLOW_DB")
    if configured:
        return Path(configured)
    data_root = os.environ.get("ATLAS_DATA_DIR")
    if data_root:
        return Path(data_root) / "workflow.db"
    repository_root = Path(__file__).resolve().parents[3]
    return repository_root / "data" / "workflow.db"


def _input_hash(graph: WorkflowGraph) -> str:
    encoded = _encode_graph(graph)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _encode_graph(graph: WorkflowGraph) -> str:
    return json.dumps(graph_to_dict(graph), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()

