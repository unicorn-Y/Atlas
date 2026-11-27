"""OpenAI-compatible HTTP endpoints backed by Atlas runs.

The router is transport-thin: request normalization, durable response state,
``Idempotency-Key`` replay and SSE framing live here; the actual turn execution
enters through an injectable runner seam::

    runner(request: dict, turn_start_index: int) -> str | Awaitable[str] | AsyncIterator[str]

``request["messages"]`` is the full conversation (chained history + this turn),
and ``turn_start_index`` is the number of messages before this turn's user row,
so a runner never mistakes the stored history for a fresh user turn. Production
wiring (Atlas orchestrator) is left to the application composition; without a
runner every endpoint answers 503 instead of pretending a turn succeeded.

Endpoints:
    POST   /v1/chat/completions        (JSON or SSE)
    POST   /v1/responses              (JSON or SSE)
    GET    /v1/responses/{id}
    DELETE /v1/responses/{id}
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from atlas.security.redaction import StreamEgressRedactor, redact_for_egress

log = structlog.get_logger(__name__)

MAX_STORED_RESPONSES = 100
MAX_STORED_IDEMPOTENCY_KEYS = 1000
MAX_CHAIN_DEPTH = 32
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})

RunnerOutput = str | Awaitable[str] | AsyncIterator[str]
Runner = Callable[[dict[str, Any], int], RunnerOutput]

_SCOPE_CHAT = "chat.completions"
_SCOPE_RESPONSES = "responses"

_SELECT_IDEMPOTENCY = (
    "SELECT scope, idempotency_key, fingerprint, response_id, status, created_at, updated_at "
    "FROM idempotency WHERE scope=? AND idempotency_key=?"
)
_UPSERT_RESPONSE = (
    "INSERT INTO responses("
    "response_id, model, status, http_status, prompt, turn_json, output_text, output_json,"
    "payload_json, previous_response_id, turn_start_index, conversation_id, run_id,"
    "created_at, accessed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(response_id) DO UPDATE SET "
    "model=excluded.model, status=excluded.status, http_status=excluded.http_status,"
    "prompt=excluded.prompt, turn_json=excluded.turn_json, output_text=excluded.output_text,"
    "output_json=excluded.output_json, payload_json=excluded.payload_json,"
    "previous_response_id=excluded.previous_response_id,"
    "turn_start_index=excluded.turn_start_index, conversation_id=excluded.conversation_id,"
    "run_id=excluded.run_id, accessed_at=excluded.accessed_at"
)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS responses (
        response_id TEXT PRIMARY KEY,
        model TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'in_progress',
        http_status INTEGER NOT NULL DEFAULT 200,
        prompt TEXT NOT NULL DEFAULT '',
        turn_json TEXT NOT NULL DEFAULT '[]',
        output_text TEXT NOT NULL DEFAULT '',
        output_json TEXT NOT NULL DEFAULT '[]',
        payload_json TEXT NOT NULL DEFAULT '{}',
        previous_response_id TEXT,
        turn_start_index INTEGER NOT NULL DEFAULT 0,
        conversation_id TEXT NOT NULL DEFAULT '',
        run_id TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        accessed_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS idempotency (
        scope TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        response_id TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (scope, idempotency_key)
    )""",
    "CREATE INDEX IF NOT EXISTS responses_created ON responses(created_at)",
    "CREATE INDEX IF NOT EXISTS responses_previous ON responses(previous_response_id)",
    "CREATE INDEX IF NOT EXISTS idempotency_response ON idempotency(response_id)",
)


class ResponseChainTooDeepError(ValueError):
    """``previous_response_id`` chain is longer than the configured bound."""


class ResponseChainCycleError(ValueError):
    """``previous_response_id`` pointers form a cycle."""


def _default_db_path() -> Path:
    """Resolve the durable store beside the rest of Atlas data, lazily."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "data" / "openai_compat.sqlite"


def _json_or(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return fallback


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["payload"] = _json_or(record.get("payload_json"), {})
    record["output"] = _json_or(record.get("output_json"), [])
    record["turn"] = _json_or(record.get("turn_json"), [])
    return record


class OpenAICompatStore:
    """Durable Responses/idempotency state with a bounded response cache.

    ``responses`` keeps the chained turn (prompt messages, assistant text,
    output items, payload and turn anchor). ``idempotency`` keeps the
    ``(scope, key)`` reservation and its terminal status. Response bodies are
    evicted oldest-first past ``max_responses``; the reservation row is kept so
    an old retry can never re-execute the turn — it answers a conflict/unknown
    instead.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        max_responses: int = MAX_STORED_RESPONSES,
        max_chain_depth: int = MAX_CHAIN_DEPTH,
        max_idempotency_keys: int = MAX_STORED_IDEMPOTENCY_KEYS,
    ) -> None:
        if max_responses < 1:
            raise ValueError("max_responses must be at least 1")
        if max_chain_depth < 1:
            raise ValueError("max_chain_depth must be at least 1")
        path = _default_db_path() if db_path is None else Path(db_path)
        if str(path) == ":memory:":
            self._db_path: Path | None = None
            target = ":memory:"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db_path = path
            target = str(path)
        self._max_responses = int(max_responses)
        self._max_chain_depth = int(max_chain_depth)
        self._max_idempotency_keys = int(max_idempotency_keys)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(target, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        # Explicit BEGIN IMMEDIATE transactions; no implicit commits between calls.
        self._conn.isolation_level = None
        with suppress(sqlite3.Error):
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    # -- lifecycle ---------------------------------------------------------

    @property
    def path(self) -> Path | None:
        return self._db_path

    @property
    def max_chain_depth(self) -> int:
        return self._max_chain_depth

    def __len__(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM responses").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        with self._lock:
            with suppress(sqlite3.Error):
                self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._evict_responses_locked()

    @contextmanager
    def _txn(self):
        """One writer at a time; the body commits, any error rolls back."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                with suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # -- idempotency -------------------------------------------------------

    def reserve(
        self,
        scope: str,
        key: str,
        fingerprint: str,
        response_id: str,
        *,
        status: str = "in_progress",
    ) -> tuple[str, dict[str, Any]]:
        """Atomically claim ``(scope, key)``; ``created``/``reused``/``conflict``.

        ``reused`` means the same fingerprint already owns the key; the caller
        must replay its terminal result instead of running again.
        """
        now = time.time()
        with self._txn():
            row = self._conn.execute(_SELECT_IDEMPOTENCY, (scope, key)).fetchone()
            if row is not None:
                outcome = (
                    "reused"
                    if hmac.compare_digest(str(row["fingerprint"]), str(fingerprint))
                    else "conflict"
                )
                return outcome, dict(row)
            self._conn.execute(
                "INSERT INTO idempotency("
                "scope, idempotency_key, fingerprint, response_id, status, created_at, updated_at"
                ") VALUES(?,?,?,?,?,?,?)",
                (scope, key, fingerprint, response_id, status, now, now),
            )
            return "created", {
                "scope": scope, "idempotency_key": key, "fingerprint": fingerprint,
                "response_id": response_id, "status": status,
                "created_at": now, "updated_at": now,
            }

    def lookup_replay(
        self, scope: str, key: str, fingerprint: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Classify a key without reserving it.

        Returns ``missing``, ``conflict``, ``pending`` (reserved, not settled),
        ``unknown`` (settled but the body aged out) or ``reused`` with the
        decoded stored row.
        """
        with self._lock:
            row = self._conn.execute(_SELECT_IDEMPOTENCY, (scope, key)).fetchone()
            if row is None:
                return "missing", None
            if not hmac.compare_digest(str(row["fingerprint"]), str(fingerprint)):
                return "conflict", None
            if str(row["status"]) not in TERMINAL_STATUSES:
                return "pending", None
            stored = self._get_row_locked(str(row["response_id"]))
            if stored is None:
                return "unknown", None
            return "reused", stored

    def update_idempotency_status(self, scope: str, key: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE idempotency SET status=?, updated_at=? "
                "WHERE scope=? AND idempotency_key=?",
                (status, time.time(), scope, key),
            )

    # -- responses ---------------------------------------------------------

    def settle(
        self,
        scope: str | None,
        key: str | None,
        response_id: str,
        *,
        status: str,
        payload: dict[str, Any],
        http_status: int = 200,
        model: str = "",
        prompt: str = "",
        turn: list[dict[str, str]] | None = None,
        output_text: str = "",
        output: list[dict[str, Any]] | None = None,
        previous_response_id: str | None = None,
        turn_start_index: int = 0,
        conversation_id: str = "",
        run_id: str = "",
        created_at: float | None = None,
    ) -> None:
        """Store the terminal body and settle its key in one transaction."""
        with self._txn():
            self._save_locked(
                response_id, status=status, payload=payload, http_status=http_status,
                model=model, prompt=prompt, turn=turn, output_text=output_text, output=output,
                previous_response_id=previous_response_id,
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id, created_at=created_at,
            )
            if scope is not None and key is not None:
                self._conn.execute(
                    "UPDATE idempotency SET response_id=?, status=?, updated_at=? "
                    "WHERE scope=? AND idempotency_key=?",
                    (response_id, status, time.time(), scope, key),
                )

    def save_response(self, response_id: str, **fields: Any) -> None:
        """Store one response body without touching idempotency state."""
        with self._txn():
            self._save_locked(response_id, **fields)

    def _save_locked(
        self,
        response_id: str,
        *,
        status: str,
        payload: dict[str, Any],
        http_status: int = 200,
        model: str = "",
        prompt: str = "",
        turn: list[dict[str, str]] | None = None,
        output_text: str = "",
        output: list[dict[str, Any]] | None = None,
        previous_response_id: str | None = None,
        turn_start_index: int = 0,
        conversation_id: str = "",
        run_id: str = "",
        created_at: float | None = None,
    ) -> None:
        now = time.time()
        created = float(created_at) if created_at is not None else now
        self._conn.execute(
            _UPSERT_RESPONSE,
            (
                response_id, model, status, int(http_status), prompt,
                json.dumps(turn or [], ensure_ascii=False),
                output_text, json.dumps(output or [], ensure_ascii=False),
                json.dumps(payload or {}, ensure_ascii=False),
                previous_response_id, int(turn_start_index), conversation_id, run_id,
                created, now,
            ),
        )
        self._evict_responses_locked()

    def _evict_responses_locked(self) -> None:
        row = self._conn.execute("SELECT COUNT(*) FROM responses").fetchone()
        excess = (int(row[0]) if row else 0) - self._max_responses
        if excess > 0:
            ids = [
                str(item[0]) for item in self._conn.execute(
                    "SELECT response_id FROM responses ORDER BY created_at ASC, rowid ASC LIMIT ?",
                    (excess,),
                )
            ]
            for start in range(0, len(ids), 100):
                chunk = ids[start:start + 100]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM responses WHERE response_id IN ({placeholders})", chunk,
                )
        self._evict_idempotency_locked()

    def _evict_idempotency_locked(self) -> None:
        row = self._conn.execute("SELECT COUNT(*) FROM idempotency").fetchone()
        excess = (int(row[0]) if row else 0) - self._max_idempotency_keys
        if excess <= 0:
            return
        # Settled reservations whose body is already gone age out first; a
        # pending reservation is never dropped (that would allow a re-run).
        rows = self._conn.execute(
            "SELECT scope, idempotency_key FROM idempotency "
            "WHERE status IN ('completed','failed','cancelled','interrupted') "
            "ORDER BY (response_id IN (SELECT response_id FROM responses)) ASC, updated_at ASC "
            "LIMIT ?",
            (excess,),
        ).fetchall()
        self._conn.executemany(
            "DELETE FROM idempotency WHERE scope=? AND idempotency_key=?",
            [(row["scope"], row["idempotency_key"]) for row in rows],
        )

    def _get_row_locked(self, response_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM responses WHERE response_id=?", (response_id,),
        ).fetchone()
        return _decode_row(row) if row is not None else None

    def get_record(self, response_id: str) -> dict[str, Any] | None:
        """Full stored row (payload/output parsed), without touching LRU order."""
        with self._lock:
            return self._get_row_locked(response_id)

    def get_response(self, response_id: str) -> dict[str, Any] | None:
        """Stored response payload; reading it refreshes the LRU timestamp."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM responses WHERE response_id=?", (response_id,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE responses SET accessed_at=? WHERE response_id=?",
                (time.time(), response_id),
            )
            try:
                payload = json.loads(row["payload_json"])
            except (json.JSONDecodeError, TypeError):
                log.warning("openai.response_store.corrupt_payload", response_id=response_id)
                return None
            return payload if isinstance(payload, dict) else None

    def delete_response(self, response_id: str) -> bool:
        """Delete a stored body; its idempotency reservation stays anti-replay."""
        with self._txn():
            cursor = self._conn.execute(
                "DELETE FROM responses WHERE response_id=?", (response_id,),
            )
            return cursor.rowcount > 0

    # -- chaining ----------------------------------------------------------

    def load_chain(self, response_id: str) -> list[dict[str, Any]]:
        """Rows from the oldest ancestor to ``response_id``, oldest first.

        Raises :class:`KeyError` for a missing id, :class:`ResponseChainCycle`
        for loops and :class:`ResponseChainTooDeep` past ``max_chain_depth``.
        """
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor: str | None = response_id
        with self._lock:
            while cursor:
                if cursor in seen:
                    raise ResponseChainCycleError(f"previous_response_id cycle at {cursor}")
                if len(rows) >= self._max_chain_depth:
                    raise ResponseChainTooDeepError(
                        f"previous_response_id chain exceeds {self._max_chain_depth}",
                    )
                row = self._conn.execute(
                    "SELECT response_id, prompt, turn_json, output_text, status, "
                    "previous_response_id, turn_start_index, model, created_at, output_json, "
                    "payload_json FROM responses WHERE response_id=?",
                    (cursor,),
                ).fetchone()
                if row is None:
                    raise KeyError(cursor)
                seen.add(cursor)
                rows.append(dict(row))
                cursor = row["previous_response_id"]
        rows.reverse()
        return rows


def chain_messages(rows: list[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Turn stored rows into chat messages for ``previous_response_id`` chaining."""
    messages: list[dict[str, str]] = []
    for row in rows:
        turn = _json_or(row.get("turn_json"), [])
        if isinstance(turn, list) and turn:
            for item in turn:
                if isinstance(item, Mapping) and isinstance(item.get("role"), str):
                    content = item.get("content")
                    messages.append({
                        "role": item["role"],
                        "content": content if isinstance(content, str) else "",
                    })
        else:
            prompt = row.get("prompt")
            if isinstance(prompt, str) and prompt:
                messages.append({"role": "user", "content": prompt})
        text = row.get("output_text")
        if isinstance(text, str) and text:
            messages.append({"role": "assistant", "content": text})
    return messages


# ---------------------------------------------------------------------------
# Request shaping and wire helpers
# ---------------------------------------------------------------------------


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(part.get("content"), str):
                    parts.append(part["content"])
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def _normalize_chat_messages(raw: Any) -> tuple[list[dict[str, str]], int, str]:
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="'messages' must be a non-empty array")
    messages: list[dict[str, str]] = []
    last_user = -1
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise HTTPException(status_code=400, detail=f"messages[{index}] must be an object")
        role = item.get("role")
        if not isinstance(role, str) or not role:
            raise HTTPException(
                status_code=400, detail=f"messages[{index}].role must be a string",
            )
        messages.append({"role": role, "content": _content_text(item.get("content"))})
        if role == "user":
            last_user = index
    if last_user < 0:
        raise HTTPException(
            status_code=400, detail="'messages' must contain at least one user message",
        )
    return messages, last_user, messages[last_user]["content"]


def _normalize_responses_input(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        raise HTTPException(status_code=400, detail="Missing 'input' field")
    if isinstance(raw, str):
        return [{"role": "user", "content": raw}]
    if not isinstance(raw, list) or not raw:
        raise HTTPException(
            status_code=400, detail="'input' must be a string or a non-empty array",
        )
    turn: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            turn.append({"role": "user", "content": item})
            continue
        if not isinstance(item, Mapping):
            raise HTTPException(status_code=400, detail=f"input[{index}] must be an object")
        role = item.get("role")
        if not isinstance(role, str):
            if item.get("type") in {"input_text", "text"}:
                turn.append({"role": "user", "content": _content_text(item.get("text"))})
                continue
            raise HTTPException(
                status_code=400, detail=f"input[{index}].role must be a string",
            )
        turn.append({
            "role": role,
            "content": _content_text(item.get("content", item.get("text", ""))),
        })
    if not any(message["role"] == "user" for message in turn):
        raise HTTPException(status_code=400, detail="'input' must include a user message")
    return turn


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _request_fingerprint(body: Mapping[str, Any]) -> str:
    """Canonical SHA-256 of the request body; transport mode is not identity."""
    payload = {key: value for key, value in body.items() if key != "stream"}
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _idempotency_key(request: Request) -> str | None:
    raw = request.headers.get("Idempotency-Key")
    key = (raw or "").strip()
    return key or None


def _new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:24]}"


def _conversation_id(body: Mapping[str, Any]) -> str:
    raw = body.get("conversation") or body.get("conversation_id")
    if isinstance(raw, Mapping):
        raw = raw.get("id")
    return raw if isinstance(raw, str) else ""


def _run_id(body: Mapping[str, Any]) -> str:
    raw = body.get("run_id")
    if not isinstance(raw, str):
        metadata = body.get("metadata")
        if isinstance(metadata, Mapping):
            raw = metadata.get("run_id")
    return raw if isinstance(raw, str) else ""


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON in request body") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return body


async def _iter_runner_chunks(
    runner: Runner, request_payload: dict[str, Any], turn_start_index: int,
) -> AsyncIterator[str]:
    outcome = runner(request_payload, turn_start_index)
    if inspect.isawaitable(outcome):
        outcome = await outcome
    if isinstance(outcome, str):
        if outcome:
            yield outcome
        return
    if hasattr(outcome, "__aiter__"):
        async for chunk in outcome:  # type: ignore[union-attr]
            if chunk is not None and str(chunk):
                yield str(chunk)
        return
    if isinstance(outcome, (list, tuple)):
        for chunk in outcome:
            if chunk is not None and str(chunk):
                yield str(chunk)
        return
    if outcome is not None:
        text = str(outcome)
        if text:
            yield text


async def _collect_runner(
    runner: Runner, request_payload: dict[str, Any], turn_start_index: int,
) -> str:
    parts: list[str] = []
    async for chunk in _iter_runner_chunks(runner, request_payload, turn_start_index):
        parts.append(chunk)
    # This text leaves the process toward an external OpenAI-compatible client.
    return redact_for_egress("".join(parts))


async def _iter_egress_chunks(
    runner: Runner, request_payload: dict[str, Any], turn_start_index: int,
) -> AsyncIterator[str]:
    """Runner chunks trimmed to the settled, scrubbed boundary.

    A streamed reply is scrubbed while it is still arriving, so a token that
    might still grow into a secret is withheld, never emitted half-masked.
    """
    redactor = StreamEgressRedactor()
    async for chunk in _iter_runner_chunks(runner, request_payload, turn_start_index):
        delta = redactor.feed_delta(chunk)
        if delta:
            yield delta
    tail = redactor.flush()
    if tail:
        yield tail


def _sse_frame(payload: Mapping[str, Any], *, event: str | None = None) -> str:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {line}\n\n"


def _sse_response(generator: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _openai_error(message: str, *, code: str = "runner_error") -> dict[str, Any]:
    """Use the common OpenAI error envelope for JSON and SSE failures."""
    return {"error": {"message": message, "type": "server_error", "param": None, "code": code}}


def _chat_payload(
    response_id: str, model: str, content: str, *, created: int | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "chat.completion",
        "created": int(created if created is not None else time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop",
        }],
    }


def _chat_chunk(
    response_id: str, created: int, model: str, delta: Mapping[str, Any],
    *, finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": dict(delta), "finish_reason": finish_reason}],
    }


def _chat_content(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
        if isinstance(message, Mapping):
            content = message.get("content")
            if isinstance(content, str):
                return content
    return ""


def _response_payload(
    response_id: str,
    model: str,
    created_at: int,
    text: str,
    *,
    status: str = "completed",
    previous_response_id: str | None = None,
    item_id: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    output: list[dict[str, Any]] = []
    if status == "completed":
        output = [{
            "id": item_id or f"msg_{uuid.uuid4().hex[:24]}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }]
    payload: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "created_at": int(created_at),
        "model": model,
        "status": status,
        "output": output,
        "previous_response_id": previous_response_id,
    }
    if error is not None:
        payload.update(_openai_error(str(error)))
    return payload


def _response_text(payload: Mapping[str, Any]) -> str:
    output = payload.get("output")
    if not isinstance(output, list):
        return ""
    parts: list[str] = []
    for item in output:
        if not isinstance(item, Mapping):
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
    return "".join(parts)


def _error_message(payload: Mapping[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, Mapping) and isinstance(error.get("message"), str):
        return error["message"]
    return "The stored turn failed."


def create_openai_compat_router(
    store: OpenAICompatStore | None = None,
    runner: Runner | None = None,
) -> APIRouter:
    """Build the OpenAI-compatible router; mounting/prefix belongs to the app."""
    response_store = store if store is not None else OpenAICompatStore()
    runner_seam = runner
    router = APIRouter()

    def require_runner() -> Runner:
        if runner_seam is None:
            raise HTTPException(
                status_code=503,
                detail="OpenAI-compatible runner is not configured",
            )
        return runner_seam

    def raise_replay_error(outcome: str) -> None:
        if outcome == "conflict":
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key was already used with a different request body",
            )
        if outcome == "pending":
            raise HTTPException(
                status_code=409,
                detail="An identical request is still running; retry after it settles",
            )
        if outcome == "unknown":
            raise HTTPException(
                status_code=409,
                detail="The stored result for this Idempotency-Key is no longer available",
            )
        raise HTTPException(status_code=409, detail="Idempotency-Key could not be replayed")

    def admit(
        scope: str, key: str, fingerprint: str, response_id: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Return ``(response_id, stored_row_or_None)``; reserve when new."""
        outcome, stored = response_store.lookup_replay(scope, key, fingerprint)
        if outcome == "missing":
            outcome, _ = response_store.reserve(scope, key, fingerprint, response_id)
            if outcome == "created":
                return response_id, None
            if outcome == "conflict":
                raise_replay_error("conflict")
            outcome, stored = response_store.lookup_replay(scope, key, fingerprint)
        if outcome == "reused" and stored is not None:
            return str(stored["response_id"]), stored
        raise_replay_error(outcome)
        raise HTTPException(status_code=409, detail="Idempotency-Key could not be replayed")

    def _decode_stored_replay(
        stored: Mapping[str, Any],
    ) -> tuple[dict[str, Any], int, Mapping[str, Any]]:
        payload = stored.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}
        http_status = int(stored.get("http_status") or 200)
        return dict(payload), http_status, stored

    # -- chat completions --------------------------------------------------

    @router.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        runner_callable = require_runner()
        body = await _json_body(request)
        messages, turn_start_index, user_text = _normalize_chat_messages(body.get("messages"))
        model = str(body.get("model") or "atlas")
        stream = _coerce_bool(body.get("stream"))
        key = _idempotency_key(request)
        fingerprint = _request_fingerprint(body)
        response_id = _new_id("chatcmpl-")
        if key:
            response_id, stored = admit(_SCOPE_CHAT, key, fingerprint, response_id)
            if stored is not None:
                replay_payload, http_status, stored_row = _decode_stored_replay(stored)
                if str(stored_row.get("status")) != "completed":
                    # A terminal failure replays as the same HTTP error, never a re-run.
                    raise HTTPException(
                        status_code=http_status, detail=_error_message(replay_payload),
                    )
                if stream:
                    return _sse_response(_replay_chat_stream(stored_row))
                return JSONResponse(replay_payload, status_code=http_status)
        request_payload = {
            "route": _SCOPE_CHAT,
            "model": model,
            "input": user_text,
            "messages": messages,
            "instructions": body.get("instructions"),
            "previous_response_id": None,
            "turn_start_index": turn_start_index,
            "stream": stream,
        }
        conversation_id = _conversation_id(body)
        run_id = _run_id(body)
        if stream:
            return _sse_response(_chat_stream(
                runner_callable, request_payload, response_id=response_id, model=model,
                scope=_SCOPE_CHAT if key else None, key=key, prompt=user_text,
                turn=messages[turn_start_index:], turn_start_index=turn_start_index,
                conversation_id=conversation_id, run_id=run_id,
            ))
        try:
            text = await _collect_runner(runner_callable, request_payload, turn_start_index)
        except HTTPException as exc:
            _settle_chat_failure(
                response_id, model, prompt=user_text, turn=messages[turn_start_index:],
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id, scope=_SCOPE_CHAT if key else None, key=key,
                message=redact_for_egress(str(exc.detail)), status="failed", http_status=exc.status_code,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - any runner failure is a 502
            message = redact_for_egress(str(exc) or type(exc).__name__)
            _settle_chat_failure(
                response_id, model, prompt=user_text, turn=messages[turn_start_index:],
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id, scope=_SCOPE_CHAT if key else None, key=key,
                message=message, status="failed", http_status=502,
            )
            raise HTTPException(status_code=502, detail=message) from exc
        payload = _chat_payload(response_id, model, text)
        response_store.settle(
            _SCOPE_CHAT if key else None, key, response_id, status="completed",
            payload=payload, http_status=200, model=model, prompt=user_text,
            turn=messages[turn_start_index:], output_text=text,
            turn_start_index=turn_start_index, conversation_id=conversation_id,
            run_id=run_id,
        )
        return JSONResponse(payload)

    def _settle_chat_failure(
        response_id: str,
        model: str,
        *,
        prompt: str,
        turn: list[dict[str, str]],
        turn_start_index: int,
        conversation_id: str,
        run_id: str,
        scope: str | None,
        key: str | None,
        message: str,
        status: str,
        http_status: int,
    ) -> None:
        response_store.settle(
            scope, key, response_id, status=status,
            payload=_openai_error(message),
            http_status=http_status, model=model, prompt=prompt, turn=turn,
            turn_start_index=turn_start_index, conversation_id=conversation_id,
            run_id=run_id,
        )

    async def _chat_stream(
        runner_callable: Runner,
        request_payload: dict[str, Any],
        *,
        response_id: str,
        model: str,
        scope: str | None,
        key: str | None,
        prompt: str,
        turn: list[dict[str, str]],
        turn_start_index: int,
        conversation_id: str,
        run_id: str,
    ) -> AsyncIterator[str]:
        created = int(time.time())
        parts: list[str] = []
        outcome_status = "failed"
        failure_message = "runner stream failed"
        settled = False
        try:
            yield _sse_frame(_chat_chunk(
                response_id, created, model, {"role": "assistant", "content": ""},
            ))
            async for chunk in _iter_egress_chunks(
                runner_callable, request_payload, turn_start_index,
            ):
                parts.append(chunk)
                yield _sse_frame(_chat_chunk(response_id, created, model, {"content": chunk}))
            text = "".join(parts)
            payload = _chat_payload(response_id, model, text, created=created)
            response_store.settle(
                scope, key, response_id, status="completed", payload=payload,
                http_status=200, model=model, prompt=prompt, turn=turn,
                output_text=text, turn_start_index=turn_start_index,
                conversation_id=conversation_id, run_id=run_id,
            )
            settled = True
            outcome_status = "completed"
            yield _sse_frame(_chat_chunk(
                response_id, created, model, {}, finish_reason="stop",
            ))
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError:
            outcome_status = "cancelled"
            failure_message = "client disconnected"
            raise
        except Exception as exc:  # noqa: BLE001 - stream errors become an error frame
            failure_message = redact_for_egress(str(exc) or type(exc).__name__)
            yield _sse_frame(_openai_error(failure_message))
            yield "data: [DONE]\n\n"
        finally:
            if not settled:
                _settle_chat_failure(
                    response_id, model, prompt=prompt, turn=turn,
                    turn_start_index=turn_start_index, conversation_id=conversation_id,
                    run_id=run_id, scope=scope, key=key, message=failure_message,
                    status=outcome_status, http_status=502,
                )

    async def _replay_chat_stream(stored: Mapping[str, Any]) -> AsyncIterator[str]:
        payload = stored.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}
        if str(stored.get("status")) != "completed":
            yield _sse_frame(_openai_error(_error_message(payload)))
            yield "data: [DONE]\n\n"
            return
        response_id = str(payload.get("id") or stored.get("response_id") or "")
        created = int(payload.get("created") or stored.get("created_at") or time.time())
        model = str(payload.get("model") or stored.get("model") or "")
        content = redact_for_egress(_chat_content(payload))
        yield _sse_frame(_chat_chunk(
            response_id, created, model, {"role": "assistant", "content": ""},
        ))
        if content:
            yield _sse_frame(_chat_chunk(response_id, created, model, {"content": content}))
        yield _sse_frame(_chat_chunk(
            response_id, created, model, {}, finish_reason="stop",
        ))
        yield "data: [DONE]\n\n"

    # -- responses ---------------------------------------------------------

    def load_history(previous_id: str) -> list[dict[str, str]]:
        try:
            chain = response_store.load_chain(previous_id)
        except KeyError:
            raise HTTPException(
                status_code=404, detail=f"previous_response_id not found: {previous_id}",
            ) from None
        except ResponseChainTooDeepError:
            raise HTTPException(
                status_code=400, detail="previous_response_id chain is too deep",
            ) from None
        except ResponseChainCycleError:
            raise HTTPException(
                status_code=400, detail="previous_response_id chain contains a cycle",
            ) from None
        if len(chain) >= response_store.max_chain_depth:
            raise HTTPException(
                status_code=400, detail="previous_response_id chain is too deep",
            )
        return chain_messages(chain)

    @router.post("/v1/responses")
    async def create_response(request: Request) -> Any:
        runner_callable = require_runner()
        body = await _json_body(request)
        turn = _normalize_responses_input(body.get("input"))
        model = str(body.get("model") or "atlas")
        stream = _coerce_bool(body.get("stream"))
        raw_previous = body.get("previous_response_id")
        previous_id = raw_previous if isinstance(raw_previous, str) and raw_previous else None
        key = _idempotency_key(request)
        fingerprint = _request_fingerprint(body)
        response_id = _new_id("resp_")
        if key:
            # Replay before expanding the chain: the stored terminal answer is
            # authoritative even if an ancestor response was deleted since.
            response_id, stored = admit(_SCOPE_RESPONSES, key, fingerprint, response_id)
            if stored is not None:
                replay_payload, http_status, stored_row = _decode_stored_replay(stored)
                if str(stored_row.get("status")) != "completed":
                    raise HTTPException(
                        status_code=http_status, detail=_error_message(replay_payload),
                    )
                if stream:
                    return _sse_response(_replay_response_stream(stored_row))
                return JSONResponse(replay_payload, status_code=http_status)
        history = load_history(previous_id) if previous_id is not None else []
        messages = history + turn
        turn_start_index = len(history)
        user_text = "\n".join(
            message["content"] for message in turn if message["role"] == "user"
        )
        instructions = body.get("instructions")
        conversation_id = _conversation_id(body)
        run_id = _run_id(body)
        request_payload = {
            "route": _SCOPE_RESPONSES,
            "model": model,
            "input": user_text,
            "messages": messages,
            "history": history,
            "instructions": instructions,
            "previous_response_id": previous_id,
            "turn_start_index": turn_start_index,
            "stream": stream,
        }
        created_at = int(time.time())
        if stream:
            return _sse_response(_response_stream(
                runner_callable, request_payload, response_id=response_id, model=model,
                created_at=created_at, previous_response_id=previous_id, prompt=user_text,
                turn=turn, turn_start_index=turn_start_index,
                conversation_id=conversation_id, run_id=run_id,
                scope=_SCOPE_RESPONSES if key else None, key=key,
            ))
        try:
            text = await _collect_runner(runner_callable, request_payload, turn_start_index)
        except HTTPException as exc:
            _settle_response_failure(
                response_id, model, created_at, previous_id, prompt=user_text, turn=turn,
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id, scope=_SCOPE_RESPONSES if key else None, key=key,
                message=redact_for_egress(str(exc.detail)), status="failed", http_status=exc.status_code,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - any runner failure is a 502
            message = redact_for_egress(str(exc) or type(exc).__name__)
            _settle_response_failure(
                response_id, model, created_at, previous_id, prompt=user_text, turn=turn,
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id, scope=_SCOPE_RESPONSES if key else None, key=key,
                message=message, status="failed", http_status=502,
            )
            raise HTTPException(status_code=502, detail=message) from exc
        payload = _response_payload(
            response_id, model, created_at, text, previous_response_id=previous_id,
        )
        response_store.settle(
            _SCOPE_RESPONSES if key else None, key, response_id, status="completed",
            payload=payload, http_status=200, model=model, prompt=user_text, turn=turn,
            output_text=text, output=payload["output"],
            previous_response_id=previous_id, turn_start_index=turn_start_index,
            conversation_id=conversation_id, run_id=run_id,
        )
        return JSONResponse(payload)

    def _settle_response_failure(
        response_id: str,
        model: str,
        created_at: int,
        previous_id: str | None,
        *,
        prompt: str,
        turn: list[dict[str, str]],
        turn_start_index: int,
        conversation_id: str,
        run_id: str,
        scope: str | None,
        key: str | None,
        message: str,
        status: str,
        http_status: int,
    ) -> None:
        payload = _response_payload(
            response_id, model, created_at, "", status=status,
            previous_response_id=previous_id, error=message,
        )
        response_store.settle(
            scope, key, response_id, status=status, payload=payload,
            http_status=http_status, model=model, prompt=prompt, turn=turn,
            previous_response_id=previous_id, turn_start_index=turn_start_index,
            conversation_id=conversation_id, run_id=run_id,
        )

    async def _response_stream(
        runner_callable: Runner,
        request_payload: dict[str, Any],
        *,
        response_id: str,
        model: str,
        created_at: int,
        previous_response_id: str | None,
        prompt: str,
        turn: list[dict[str, str]],
        turn_start_index: int,
        conversation_id: str,
        run_id: str,
        scope: str | None,
        key: str | None,
    ) -> AsyncIterator[str]:
        item_id = f"msg_{uuid.uuid4().hex[:24]}"
        created_payload = _response_payload(
            response_id, model, created_at, "", status="in_progress",
            previous_response_id=previous_response_id,
        )
        yield _sse_frame(
            {"type": "response.created", "response": created_payload},
            event="response.created",
        )
        parts: list[str] = []
        outcome_status = "failed"
        failure_message = "runner stream failed"
        settled = False
        try:
            async for chunk in _iter_egress_chunks(
                runner_callable, request_payload, turn_start_index,
            ):
                parts.append(chunk)
                yield _sse_frame(
                    {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": chunk,
                    },
                    event="response.output_text.delta",
                )
            text = "".join(parts)
            payload = _response_payload(
                response_id, model, created_at, text,
                previous_response_id=previous_response_id, item_id=item_id,
            )
            response_store.settle(
                scope, key, response_id, status="completed", payload=payload,
                http_status=200, model=model, prompt=prompt, turn=turn,
                output_text=text, output=payload["output"],
                previous_response_id=previous_response_id,
                turn_start_index=turn_start_index, conversation_id=conversation_id,
                run_id=run_id,
            )
            settled = True
            outcome_status = "completed"
            yield _sse_frame(
                {"type": "response.completed", "response": payload},
                event="response.completed",
            )
        except asyncio.CancelledError:
            outcome_status = "cancelled"
            failure_message = "client disconnected"
            raise
        except Exception as exc:  # noqa: BLE001 - stream errors become response.failed
            failure_message = redact_for_egress(str(exc) or type(exc).__name__)
            failed = _response_payload(
                response_id, model, created_at, "", status="failed",
                previous_response_id=previous_response_id, error=failure_message,
            )
            yield _sse_frame(
                {"type": "response.failed", "response": failed},
                event="response.failed",
            )
        finally:
            if not settled:
                _settle_response_failure(
                    response_id, model, created_at, previous_response_id, prompt=prompt,
                    turn=turn, turn_start_index=turn_start_index,
                    conversation_id=conversation_id, run_id=run_id, scope=scope, key=key,
                    message=failure_message, status=outcome_status, http_status=502,
                )

    async def _replay_response_stream(stored: Mapping[str, Any]) -> AsyncIterator[str]:
        payload = stored.get("payload")
        if not isinstance(payload, Mapping):
            payload = {}
        response_id = str(payload.get("id") or stored.get("response_id") or "")
        created_at = int(payload.get("created_at") or stored.get("created_at") or time.time())
        model = str(payload.get("model") or stored.get("model") or "")
        previous_id = payload.get("previous_response_id")
        created_payload = _response_payload(
            response_id, model, created_at, "", status="in_progress",
            previous_response_id=previous_id if isinstance(previous_id, str) else None,
        )
        yield _sse_frame(
            {"type": "response.created", "response": created_payload},
            event="response.created",
        )
        if str(stored.get("status")) != "completed":
            yield _sse_frame(
                {"type": "response.failed", "response": dict(payload)},
                event="response.failed",
            )
            return
        text = redact_for_egress(str(stored.get("output_text") or _response_text(payload)))
        item_id = ""
        output = payload.get("output")
        if isinstance(output, list) and output and isinstance(output[0], Mapping):
            item_id = str(output[0].get("id") or "")
        for start in range(0, len(text), 64):
            yield _sse_frame(
                {
                    "type": "response.output_text.delta",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text[start:start + 64],
                },
                event="response.output_text.delta",
            )
        yield _sse_frame(
            {"type": "response.completed", "response": dict(payload)},
            event="response.completed",
        )

    @router.get("/v1/responses/{response_id}")
    async def get_response(response_id: str) -> Any:
        payload = response_store.get_response(response_id)
        if payload is None:
            raise HTTPException(status_code=404, detail=f"Response not found: {response_id}")
        return JSONResponse(payload)

    @router.delete("/v1/responses/{response_id}")
    async def delete_response(response_id: str) -> Any:
        if not response_store.delete_response(response_id):
            raise HTTPException(status_code=404, detail=f"Response not found: {response_id}")
        return JSONResponse({"id": response_id, "object": "response", "deleted": True})

    return router
