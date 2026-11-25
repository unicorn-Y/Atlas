"""A2A server: JSON-RPC handlers (non-streaming + SSE) and a FastAPI router factory.

The server is transport-agnostic on purpose: :meth:`A2AServer.handle_rpc` and
:meth:`A2AServer.stream_rpc` are plain coroutines/generators, and
:func:`build_a2a_router` only wraps them in FastAPI routes:

    GET  /.well-known/agent.json   → the Agent Card
    POST /a2a                      → one JSON-RPC response
    POST /a2a/stream               → SSE frames (``data: {...}\\n\\n``)

An inbound ``message/send`` creates or advances a ``Task`` and runs the
injected ``executor`` callback (``executor(text, task)``; the default echoes the
user text, which makes the router usable as a test peer).  If no executor is
given but a ``dispatcher`` is, the message is normalized into a
:class:`~atlas.channels.contract.MessageEvent` and handed to the gateway; a
string return value becomes the task reply, ``None`` leaves the task in
``input-required`` for an out-of-band ``complete_task`` call.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from atlas.channels.adapters.a2a import protocol
from atlas.channels.adapters.a2a.agent_card import AgentCard, build_agent_card
from atlas.channels.adapters.a2a.protocol import (
    Artifact,
    ExecutionOutcome,
    InvalidTaskTransition,
    Task,
    TaskNotFound,
    TaskState,
    TaskStatus,
    TaskStore,
    jsonrpc_error,
    jsonrpc_result,
)
from atlas.channels.adapters.a2a.security import UNAUTHORIZED_MESSAGE, A2AAuth, wrap_inbound
from atlas.channels.contract import MessageEvent, MessageType, causality_fields
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

Executor = Callable[[str, Task], Awaitable[Any]]
Dispatcher = Callable[[MessageEvent], Awaitable[str | None]]


class A2ARequestError(RuntimeError):
    """A JSON-RPC request failure carrying the protocol error code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)


class TaskNotCancelable(RuntimeError):  # noqa: N818 - name fixed by the A2A contract
    """Raised when ``tasks/cancel`` targets a task in a terminal state."""


def _invalid_params(message: str) -> A2ARequestError:
    return A2ARequestError(protocol.ERR_INVALID_PARAMS, message)


@dataclass(slots=True)
class _Request:
    """A validated request: the task already in ``working`` plus the user text."""

    task: Task
    text: str
    peer: str


class A2AServer:
    """Protocol engine behind the HTTP routes."""

    def __init__(
        self,
        card: AgentCard | None = None,
        store: TaskStore | None = None,
        executor: Executor | None = None,
        bearer_token: str = "",
        *,
        dispatcher: Dispatcher | None = None,
        account: str = "",
        require_token: bool = False,
    ) -> None:
        self.card = card or build_agent_card("Atlas Agent", "http://127.0.0.1:0")
        self.store = store or TaskStore()
        self.executor = executor
        self.dispatcher = dispatcher
        self.account = str(account or "")
        self.auth = A2AAuth(bearer_token, require_token=require_token)

    # -- authorization -------------------------------------------------------

    def authorized(self, auth_header: str) -> bool:
        return self.auth.authorized(auth_header)

    # -- request plumbing ----------------------------------------------------

    def _resolve_task(self, params: dict[str, Any]) -> _Request:
        """Find/create the target task and move it to ``working``.

        Returns the validated request (task, user text, peer).  A retry that
        repeats a ``messageId`` resolves to the same task instead of starting a
        second turn; a task supplied as ``taskId`` continues where it stopped.
        """
        message = params.get("message")
        if not isinstance(message, dict):
            raise _invalid_params("params.message must be an object")
        text = protocol.extract_text({"message": message})
        if not text.strip():
            raise _invalid_params("message contains no text part")
        message_id = str(message.get("messageId") or "")
        context_id = str(message.get("contextId") or params.get("contextId") or "")
        task_id = str(params.get("taskId") or params.get("id") or "")
        peer = str(params.get("peer") or message.get("peer") or "a2a-peer")
        task: Task | None = None
        if task_id:
            task = self.store.get(task_id)
            if task is None:
                raise TaskNotFound(task_id)
        elif message_id:
            task = self.store.find_by_message_id(message_id)
        if task is None:
            task = self.store.create(
                context_id or protocol.new_context_id(),
                metadata={"peer": peer, "last_message_id": message_id},
                now=time.time(),
            )
        elif task.is_terminal:
            # An idempotent retry of an already-finished turn returns the final task.
            return _Request(task, text, peer)
        task.metadata["peer"] = peer
        if message_id:
            task.metadata["last_message_id"] = message_id
        if task.state is not TaskState.WORKING:
            task.transition(
                TaskState.WORKING,
                message=protocol.text_message(protocol.ROLE_USER, text),
            )
        task = self.store.save(task)
        return _Request(task, text, peer)

    async def _run_executor(self, task: Task, text: str) -> ExecutionOutcome:
        framed = wrap_inbound(str(task.metadata.get("peer") or "a2a-peer"), text)
        try:
            if self.executor is not None:
                value = self.executor(framed, task)
                if inspect.isawaitable(value):
                    value = await value
            elif self.dispatcher is not None:
                reply = await self.dispatcher(self._build_event(task, text))
                value = ExecutionOutcome(
                    text=reply or "",
                    state=TaskState.COMPLETED if reply else TaskState.INPUT_REQUIRED,
                )
            else:
                value = text
        except Exception as exc:  # executor/dispatcher bug must not kill the server
            logger.exception("A2A executor failed for task %s", task.id)
            return ExecutionOutcome(
                text=redact_for_egress(f"Task failed: {exc}"), state=TaskState.FAILED
            )
        return self._coerce_outcome(value, text)

    @staticmethod
    def _coerce_outcome(value: Any, text: str) -> ExecutionOutcome:
        if value is None:
            return ExecutionOutcome(text=text)
        if isinstance(value, ExecutionOutcome):
            return value
        if isinstance(value, str):
            return ExecutionOutcome(text=value)
        if isinstance(value, dict):
            state_raw = value.get("state")
            if state_raw is None:
                state = (
                    TaskState.INPUT_REQUIRED
                    if value.get("input_required")
                    else TaskState.COMPLETED
                )
            else:
                state = TaskState(str(state_raw))
            artifacts = [
                item if isinstance(item, Artifact) else Artifact.from_dict(item)
                for item in value.get("artifacts") or []
            ]
            return ExecutionOutcome(
                text=str(value.get("text") or ""),
                state=state,
                artifacts=artifacts,
                metadata=dict(value.get("metadata") or {}),
            )
        raise TypeError(
            f"executor must return str/dict/ExecutionOutcome, got {type(value).__name__}"
        )

    def _build_event(self, task: Task, text: str) -> MessageEvent:
        message_id = str(task.metadata.get("last_message_id") or task.id)
        peer = str(task.metadata.get("peer") or "a2a-peer")
        raw: dict[str, Any] = {"task": task.to_dict(), "peer": peer}
        return MessageEvent(
            channel="a2a",
            account=self.account,
            event_id=message_id,
            chat_id=task.context_id,
            sender_id=peer,
            kind=MessageType.TEXT,
            text=text,
            thread_id=task.context_id,
            sender_name=peer,
            sender_is_bot=True,
            ts=time.time(),
            raw=raw,
            **causality_fields(raw, "a2a", message_id),
        )

    def _finish_task(
        self, task: Task, outcome: ExecutionOutcome, *, now: float | None = None
    ) -> Task:
        latest = self.store.get(task.id) or task
        if latest.metadata.get("cancel_requested") or latest.is_terminal:
            return latest
        latest.set_artifacts(list(outcome.artifacts))
        latest.metadata.update(outcome.metadata)
        message = (
            protocol.text_message(protocol.ROLE_AGENT, redact_for_egress(outcome.text))
            if outcome.text
            else None
        )
        latest.transition(outcome.state, message=message, now=now)
        return latest

    async def _execute(self, task: Task, text: str, *, now: float | None = None) -> Task:
        outcome = await self._run_executor(task, text)
        return self.store.save(self._finish_task(task, outcome, now=now))

    # -- RPC methods ---------------------------------------------------------

    async def handle_rpc(
        self, payload: dict[str, Any], *, auth: str = "", now: float | None = None
    ) -> dict[str, Any]:
        """One JSON-RPC request → one JSON-RPC response (never raises)."""
        if not isinstance(payload, dict):
            return jsonrpc_error(None, protocol.ERR_PARSE, "Parse error: payload must be an object")
        req_id = payload.get("id")
        if not self.authorized(auth):
            return jsonrpc_error(req_id, protocol.ERR_UNAUTHORIZED, UNAUTHORIZED_MESSAGE)
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return jsonrpc_error(
                req_id, protocol.ERR_INVALID_REQUEST, "Invalid request: method is required"
            )
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return jsonrpc_error(
                req_id,
                protocol.ERR_INVALID_PARAMS,
                "Invalid params: params must be an object",
            )
        try:
            if method == protocol.METHOD_SEND:
                request = self._resolve_task(params)
                if request.task.is_terminal:
                    return jsonrpc_result(req_id, {"task": request.task.to_dict()})
                task = await self._execute(request.task, request.text, now=now)
                return jsonrpc_result(req_id, {"task": task.to_dict()})
            if method == protocol.METHOD_TASKS_GET:
                return jsonrpc_result(req_id, self._tasks_get(params).to_dict())
            if method == protocol.METHOD_TASKS_CANCEL:
                return jsonrpc_result(req_id, self._tasks_cancel(params, now=now).to_dict())
            return jsonrpc_error(
                req_id, protocol.ERR_METHOD_NOT_FOUND, f"Method not found: {method}"
            )
        except TaskNotFound as exc:
            return jsonrpc_error(
                req_id, protocol.ERR_TASK_NOT_FOUND, f"Task not found: {exc.args[0]}"
            )
        except TaskNotCancelable as exc:
            return jsonrpc_error(req_id, protocol.ERR_TASK_NOT_CANCELABLE, str(exc))
        except A2ARequestError as exc:
            return jsonrpc_error(req_id, exc.code, exc.message)
        except InvalidTaskTransition as exc:
            return jsonrpc_error(req_id, protocol.ERR_INVALID_PARAMS, f"Invalid task state: {exc}")
        except ValueError as exc:  # malformed parts/state in params
            return jsonrpc_error(req_id, protocol.ERR_INVALID_PARAMS, f"Invalid params: {exc}")

    def _tasks_get(self, params: dict[str, Any]) -> Task:
        task_id = str(params.get("id") or params.get("taskId") or "")
        if not task_id:
            raise _invalid_params("tasks/get requires params.id")
        return self.store.require(task_id)

    def _tasks_cancel(self, params: dict[str, Any], *, now: float | None = None) -> Task:
        task = self._tasks_get(params)
        if task.state not in protocol.CANCELABLE_STATES:
            raise TaskNotCancelable(
                f"Task cannot be canceled in state {task.state.value!r}"
            )
        task.metadata["cancel_requested"] = True
        task.transition(
            TaskState.CANCELED,
            message=protocol.text_message(protocol.ROLE_AGENT, "Task canceled by request."),
            now=now,
        )
        return self.store.save(task)

    async def complete_task(
        self, task_id: str, text: str, *, state: TaskState = TaskState.COMPLETED
    ) -> Task:
        """Finish a task out of band (dispatcher path), e.g. when the agent reply arrives."""
        task = self.store.require(task_id)
        if task.is_terminal or task.metadata.get("cancel_requested"):
            return task
        if task.state is not TaskState.WORKING:
            task.transition(TaskState.WORKING)
        task.transition(
            state, message=protocol.text_message(protocol.ROLE_AGENT, redact_for_egress(text))
        )
        return self.store.save(task)

    # -- streaming -----------------------------------------------------------

    @staticmethod
    def _event(
        req_id: Any, event: str, payload: dict[str, Any], *, final: bool = False
    ) -> dict[str, Any]:
        body = {"event": event, **payload, "final": bool(final)}
        return jsonrpc_result(req_id, body)

    @staticmethod
    def _status_event(task: Task, state: TaskState, *, final: bool) -> dict[str, Any]:
        status = TaskStatus(
            state=state,
            timestamp=task.status.timestamp,
            message=task.status.message if task.status.state is state else None,
        )
        return {"taskId": task.id, "contextId": task.context_id, "status": status.to_dict()}

    async def stream_rpc(
        self, payload: dict[str, Any], *, auth: str = "", now: float | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """SSE frames for ``message/stream``: task → working → artifacts → final status."""
        if not isinstance(payload, dict):
            yield jsonrpc_error(None, protocol.ERR_PARSE, "Parse error: payload must be an object")
            return
        req_id = payload.get("id")
        if not self.authorized(auth):
            yield jsonrpc_error(req_id, protocol.ERR_UNAUTHORIZED, UNAUTHORIZED_MESSAGE)
            return
        if payload.get("method") != protocol.METHOD_STREAM:
            yield jsonrpc_error(
                req_id,
                protocol.ERR_METHOD_NOT_FOUND,
                f"Method not found: {payload.get('method')!r} (stream_rpc serves message/stream)",
            )
            return
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            yield jsonrpc_error(
                req_id,
                protocol.ERR_INVALID_PARAMS,
                "Invalid params: params must be an object",
            )
            return
        try:
            request = self._resolve_task(params)
        except TaskNotFound as exc:
            yield jsonrpc_error(
                req_id, protocol.ERR_TASK_NOT_FOUND, f"Task not found: {exc.args[0]}"
            )
            return
        except A2ARequestError as exc:
            yield jsonrpc_error(req_id, exc.code, exc.message)
            return
        except (InvalidTaskTransition, ValueError) as exc:
            yield jsonrpc_error(req_id, protocol.ERR_INVALID_PARAMS, f"Invalid params: {exc}")
            return
        task = request.task
        yield self._event(req_id, "task", {"task": task.to_dict()})
        if task.is_terminal:
            yield self._event(
                req_id,
                "status-update",
                self._status_event(task, task.state, final=True),
                final=True,
            )
            return
        working = self._status_event(task, TaskState.WORKING, final=False)
        yield self._event(req_id, "status-update", working)
        outcome = await self._run_executor(task, request.text)
        for artifact in outcome.artifacts:
            yield self._event(
                req_id,
                "artifact-update",
                {"taskId": task.id, "contextId": task.context_id, "artifact": artifact.to_dict()},
            )
        final_task = self._finish_task(task, outcome, now=now)
        final_task = self.store.save(final_task)
        yield self._event(
            req_id,
            "status-update",
            self._status_event(final_task, final_task.state, final=True),
            final=True,
        )


# -- module-level default server (contract convenience) ----------------------

_DEFAULT_SERVER: A2AServer | None = None


def set_default_server(server: A2AServer) -> None:
    global _DEFAULT_SERVER
    _DEFAULT_SERVER = server


def get_default_server() -> A2AServer:
    global _DEFAULT_SERVER
    if _DEFAULT_SERVER is None:
        _DEFAULT_SERVER = A2AServer()
    return _DEFAULT_SERVER


async def handle_rpc(
    payload: dict[str, Any], *, auth: str = "", now: float | None = None
) -> dict[str, Any]:
    """Module-level entry point bound to the most recently built router's server."""
    return await get_default_server().handle_rpc(payload, auth=auth, now=now)


async def stream_rpc(
    payload: dict[str, Any], *, auth: str = "", now: float | None = None
) -> AsyncIterator[dict[str, Any]]:
    """Module-level SSE stream bound to the most recently built router's server."""
    async for frame in get_default_server().stream_rpc(payload, auth=auth, now=now):
        yield frame


def build_a2a_router(
    card: AgentCard,
    store: TaskStore,
    executor: Executor | None = None,
    bearer_token: str = "",
    *,
    dispatcher: Dispatcher | None = None,
    account: str = "",
):
    """FastAPI router exposing the Agent Card, JSON-RPC and SSE endpoints.

    Mount it in ``atlas/api/application.py`` (see the delivery notes): the
    contract files (``server.py``/``application.py``) are shared, so wiring is a
    one-line ``include_router`` in the app factory.
    """
    server = A2AServer(
        card=card,
        store=store,
        executor=executor,
        bearer_token=bearer_token,
        dispatcher=dispatcher,
        account=account,
        require_token=False,
    )
    set_default_server(server)
    router = APIRouter()

    @router.get("/.well-known/agent.json")
    async def agent_card() -> JSONResponse:  # noqa: ANN202 - FastAPI route
        return JSONResponse(card.to_dict())

    @router.post("/a2a")
    async def rpc_endpoint(request: Request) -> JSONResponse:  # noqa: ANN202 - FastAPI route
        try:
            payload = json.loads(await request.body() or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse(
                jsonrpc_error(None, protocol.ERR_PARSE, "Parse error: body is not valid JSON")
            )
        auth = request.headers.get("authorization", "")
        result = await server.handle_rpc(payload, auth=auth)
        status = 401 if result.get("error", {}).get("code") == protocol.ERR_UNAUTHORIZED else 200
        return JSONResponse(result, status_code=status)

    @router.post("/a2a/stream")
    async def stream_endpoint(request: Request):  # noqa: ANN202 - FastAPI route
        try:
            payload = json.loads(await request.body() or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse(
                jsonrpc_error(None, protocol.ERR_PARSE, "Parse error: body is not valid JSON")
            )
        auth = request.headers.get("authorization", "")
        if not server.authorized(auth):
            return JSONResponse(
                jsonrpc_error(payload.get("id"), protocol.ERR_UNAUTHORIZED, UNAUTHORIZED_MESSAGE),
                status_code=401,
            )

        async def frames():
            try:
                async for envelope in server.stream_rpc(payload, auth=auth):
                    yield f"data: {json.dumps(envelope, ensure_ascii=False)}\n\n"
            except Exception:  # never leave the stream half-broken without a trace
                logger.exception("A2A SSE stream failed")
                internal = json.dumps(
                    jsonrpc_error(payload.get("id"), -32603, "Internal error"),
                    ensure_ascii=False,
                )
                yield f"data: {internal}\n\n"
            yield ": done\n\n"

        return StreamingResponse(frames(), media_type="text/event-stream")

    return router


__all__ = [
    "A2ARequestError",
    "A2AServer",
    "Dispatcher",
    "Executor",
    "TaskNotCancelable",
    "build_a2a_router",
    "get_default_server",
    "handle_rpc",
    "set_default_server",
    "stream_rpc",
]
