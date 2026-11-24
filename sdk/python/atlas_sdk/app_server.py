"""Typed client for Atlas' versioned JSON-RPC app-server stdio protocol."""
from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Literal, Sequence

from .errors import (
    AppServerError, HarnessError, JsonRpcError, SdkProtocolError, TransportClosedError,
)


@dataclass(frozen=True)
class AppServerSession:
    session_id: str
    conversation_id: str
    workspace: str


@dataclass(frozen=True)
class AppServerResult:
    session_id: str
    text: str
    status: Literal["completed", "failed", "cancelled"]


@dataclass(frozen=True)
class AppServerEnqueueReceipt:
    session_id: str
    conversation_id: str
    request_id: str
    event_id: str
    status: Literal["queued"]


@dataclass(frozen=True)
class AppServerRetryRecovery:
    session_id: str
    conversation_id: str
    state: Literal[
        "none", "retry_scheduled_not_started", "outcome_unknown", "settled", "state_unknown",
    ]
    run_id: str | None
    attempt_id: str | None
    attempt: int | None
    retry_budget_attempts_remaining: int | None
    retry_budget_wait_s_remaining: float | None
    recommended_action: Literal[
        "none", "explicit_resume_required", "do_not_replay", "manual_review",
    ]


@dataclass(frozen=True)
class AppServerSessionEvent:
    seq: int
    event_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class AppServerEventPage:
    session_id: str
    conversation_id: str
    after_seq: int
    events: tuple[AppServerSessionEvent, ...]
    next_cursor: int | None


@dataclass(frozen=True)
class AppServerPendingRequest:
    request_id: str
    session_id: str
    kind: Literal["input", "approval", "unknown"]
    status: Literal["pending", "invalidated"]
    prompt: str | None = None
    options: tuple[str, ...] = ()
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None


@dataclass(frozen=True)
class AppServerTaskStatus:
    request_id: str
    session_id: str
    status: Literal[
        "queued", "running", "cancelling", "completed", "failed", "cancelled",
        "outcome_unknown", "too_late",
    ]
    event_id: str | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class Notification:
    """One server→client notification frame (``method`` + ``params``)."""

    method: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class IncomingRequest:
    """One server→client JSON-RPC request frame awaiting ``respond``."""

    id: str | int
    method: str
    payload: dict[str, Any]


NotificationFilter = Callable[[Notification], bool]


class NotificationSubscription:
    """A filtered queue of notifications owned by one subscriber.

    Use it as a context manager or call :meth:`close`; after close, matching
    notifications fall back to the client's default queue again.
    """

    def __init__(self, client: "AppServer", subscription_id: str,
                 notifications: queue.Queue[Any]) -> None:
        self._client = client
        self._subscription_id = subscription_id
        self._notifications = notifications
        self._closed = False

    def __enter__(self) -> "NotificationSubscription":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._client._unsubscribe_notifications(self._subscription_id)  # noqa: SLF001

    def next(self, timeout_seconds: float | None = None) -> Notification:
        """Read one notification; the timeout only stops this local wait."""
        try:
            item = self._notifications.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError("timed out waiting for an SDK notification") from exc
        if isinstance(item, BaseException):
            raise item
        return item

    def drain(self, on_notification: Callable[[Notification], None]) -> None:
        """Non-blocking: deliver every queued notification, then return."""
        while True:
            try:
                item = self._notifications.get_nowait()
            except queue.Empty:
                return
            if isinstance(item, BaseException):
                raise item
            on_notification(item)

    def empty(self) -> bool:
        """Whether this subscription currently has no queued notification."""
        return self._notifications.empty()


class AppServer:
    """Launch and drive `atlas app-server` using newline-delimited JSON-RPC 2.0."""

    protocol_version = 1

    def __init__(self, executable: str | Sequence[str] = "atlas", *, workspace: str | os.PathLike[str] | None = None,
                 env: dict[str, str] | None = None, request_timeout: float | None = None,
                 shutdown_timeout: float = 1.0):
        self.command = [executable] if isinstance(executable, str) else list(executable)
        if not self.command:
            raise ValueError("executable command must not be empty")
        self.workspace = str(Path(workspace).resolve()) if workspace is not None else str(Path.cwd())
        self.env = {**os.environ, **(env or {})}
        if request_timeout is not None and request_timeout <= 0:
            raise ValueError("request_timeout must be positive or None")
        if shutdown_timeout <= 0:
            raise ValueError("shutdown_timeout must be positive")
        self.request_timeout = request_timeout
        self.shutdown_timeout = shutdown_timeout
        self._process: subprocess.Popen[str] | None = None
        self._next_id = 0
        self._session_ids: set[str] = set()
        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, dict[str, Any]] = {}
        self._active_prompts: set[str] = set()
        # DSH SDK notification contract: every unmatched notification falls to
        # one default queue; filtered subscriptions receive their own copy and
        # suppress the default copy while open.
        self._notifications: queue.Queue[Any] = queue.Queue()
        self._notification_subscribers: dict[
            str, tuple[queue.Queue[Any], NotificationFilter | None]
        ] = {}
        self._requests: queue.Queue[Any] = queue.Queue()
        self._session_parents: dict[str, str] = {}
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._reader_error: BaseException | None = None

    def start(self) -> "AppServer":
        process = self._process
        if process is not None:
            alive = process.poll() is None
            reader = self._reader_thread
            if alive and self._reader_error is None and (reader is None or reader.is_alive()):
                return self
            if alive:
                # The child is still running but its stdout reader is gone, so
                # requests can never be answered again. Tear the unusable
                # transport down before spawning a replacement.
                self.close()
                self._discard_stale_transport_frames()
            else:
                self._reap_dead_transport()
        self._process = subprocess.Popen(
            [*self.command, "app-server", "--workspace", self.workspace],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=self.env, bufsize=1,
        )
        self._reader_error = None
        self._reader_thread = threading.Thread(
            target=self._read_dispatch_loop, name="atlas-sdk-app-server-reader", daemon=True,
        )
        self._reader_thread.start()
        self._stderr_tail.clear()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="atlas-sdk-app-server-stderr", daemon=True,
        )
        self._stderr_thread.start()
        try:
            result = self._request("initialize", {"protocolVersion": self.protocol_version})
            version = result.get("protocolVersion")
            if version != self.protocol_version:
                raise AppServerError(-32002, f"Atlas app-server protocol mismatch: expected {self.protocol_version}, got {version!r}")
        except BaseException:
            self.close()
            raise
        return self

    def _reap_dead_transport(self) -> None:
        """Reap a child that exited on its own and drop its stale frames."""
        process = self._process
        if process is not None:
            try:
                process.wait(timeout=1)
            except (subprocess.TimeoutExpired, OSError):
                pass
        self._fail_waiters(TransportClosedError(
            "app-server process exited before its transport was replaced",
        ))
        self._join_transport_threads(2.0)
        self._close_process_streams(process)
        self._discard_stale_transport_frames()
        self._process = None
        self._reader_thread = None
        self._stderr_thread = None

    @staticmethod
    def _close_process_streams(process: subprocess.Popen[str] | None) -> None:
        """Best-effort pipe closure so inherited handles cannot pin old readers."""
        if process is None:
            return
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, name, None)
            close = getattr(stream, "close", None)
            if close is None:
                continue
            try:
                close()
            except (OSError, ValueError):
                pass

    def _join_transport_threads(self, timeout: float) -> None:
        for thread in (self._reader_thread, self._stderr_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=timeout)

    def _discard_stale_transport_frames(self) -> None:
        """Restart boundary: no failure frame from the old child may leak in."""
        for frames in (self._notifications, self._requests):
            while True:
                try:
                    frames.get_nowait()
                except queue.Empty:
                    break
        with self._state_lock:
            self._notification_subscribers.clear()
            self._pending.clear()
            self._active_prompts.clear()
            self._session_parents.clear()
        self._reader_error = None

    def _drain_stderr(self) -> None:
        process = self._process
        stream = process.stderr if process is not None else None
        if stream is None:
            return
        try:
            for line in stream:
                self._stderr_tail.append(line.rstrip("\r\n"))
        except (OSError, ValueError):
            return

    def _write(self, message: dict[str, Any]) -> None:
        if not self._process or not self._process.stdin:
            raise RuntimeError("AppServer.start() must be called first")
        with self._write_lock:
            self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self._process.stdin.flush()

    def _next_request_id(self) -> int:
        with self._state_lock:
            self._next_id += 1
            return self._next_id

    def _read(self) -> dict[str, Any]:
        if not self._process or not self._process.stdout:
            raise RuntimeError("AppServer.start() must be called first")
        line = self._process.stdout.readline()
        if not line:
            error = "\n".join(self._stderr_tail)
            raise RuntimeError(f"Atlas app-server exited: {error.strip() or self._process.poll()}")
        value = json.loads(line)
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise RuntimeError("Atlas app-server returned an invalid JSON-RPC message")
        return value

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send one raw notification frame (no id, no response expected)."""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def _request(self, method: str, params: dict[str, Any],
                 *, timeout: float | None = None) -> dict[str, Any]:
        if self._reader_thread is None:
            raise RuntimeError("AppServer.start() must be called first")
        request_id, pending = self._begin_request(method, params)
        if not pending["event"].wait(timeout=self.request_timeout if timeout is None else timeout):
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise TimeoutError(f"Atlas app-server {method} request timed out")
        with self._state_lock:
            self._pending.pop(request_id, None)
        if pending.get("error") is not None:
            raise TransportClosedError(f"Atlas app-server reader failed: {pending['error']}")
        message = pending.get("message") or {}
        if isinstance(message.get("error"), dict):
            error = message["error"]
            raise AppServerError(
                int(error.get("code", -32603)), str(error.get("message", "JSON-RPC error")),
                error.get("data"),
            )
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _begin_request(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        request_id = self._next_request_id()
        pending: dict[str, Any] = {"event": threading.Event(), "message": None, "error": None}
        with self._state_lock:
            self._pending[request_id] = pending
        try:
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        except BaseException:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise
        return request_id, pending

    def _read_dispatch_loop(self) -> None:
        error: BaseException | None = None
        try:
            while True:
                message = self._read()
                method = message.get("method")
                if isinstance(method, str):
                    params = message.get("params") if isinstance(message.get("params"), dict) else {}
                    if message.get("id") is not None:
                        # A server→client JSON-RPC request (approval/request,
                        # user-question/ask, ACP fs handlers). It is not a
                        # notification and must be answered by ``respond``.
                        self._requests.put(IncomingRequest(message["id"], method, dict(params)))
                        continue
                    notification = Notification(method, dict(params))
                    self._record_session_relationship(notification)
                    with self._state_lock:
                        subscribers = list(self._notification_subscribers.items())
                    delivered = False
                    for subscription_id, (subscriber, predicate) in subscribers:
                        try:
                            matches = predicate is None or predicate(notification)
                        except BaseException as exc:
                            with self._state_lock:
                                current = self._notification_subscribers.get(subscription_id)
                                if current is not None and current[0] is subscriber:
                                    self._notification_subscribers.pop(subscription_id, None)
                            subscriber.put(exc)
                            continue
                        if matches:
                            subscriber.put(notification)
                            delivered = True
                    if not delivered:
                        self._notifications.put(notification)
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int):
                    with self._state_lock:
                        pending = self._pending.get(request_id)
                    if pending is not None:
                        pending["message"] = message
                        pending["event"].set()
        except BaseException as exc:
            error = exc
        finally:
            failure = error or TransportClosedError("app-server output closed")
            if not isinstance(failure, HarnessError):
                failure = TransportClosedError(f"app-server transport failed: {failure}")
            self._fail_waiters(failure)

    def _fail_waiters(self, exc: BaseException) -> None:
        """Wake every blocked reader and propagate the transport failure once."""
        with self._state_lock:
            self._reader_error = exc
            pending_requests = list(self._pending.values())
            self._pending.clear()
            subscribers = list(self._notification_subscribers.values())
            self._notification_subscribers.clear()
        for pending in pending_requests:
            if not pending["event"].is_set():
                pending["error"] = exc
                pending["event"].set()
        for subscriber, _predicate in subscribers:
            subscriber.put(exc)
        self._notifications.put(exc)
        self._requests.put(exc)

    def _record_session_relationship(self, notification: Notification) -> None:
        if notification.method != "subagent.started":
            return
        parent_id = notification.payload.get("parentSessionId") or notification.payload.get("parent_session_id")
        child_id = notification.payload.get("childSessionId") or notification.payload.get("child_session_id")
        if (isinstance(parent_id, str) and parent_id
                and isinstance(child_id, str) and child_id and parent_id != child_id):
            with self._state_lock:
                self._session_parents[child_id] = parent_id

    def _notification_belongs_to_session_tree(self, session_id: str) -> NotificationFilter:
        def belongs(notification: Notification) -> bool:
            payload = notification.payload
            if notification.method in {"subagent.started", "subagent.finished"}:
                parent_id = payload.get("parentSessionId") or payload.get("parent_session_id")
                if isinstance(parent_id, str) and self._session_is_descendant_of(parent_id, session_id):
                    return True
                return (payload.get("childSessionId") or payload.get("child_session_id")) == session_id
            related_id = payload.get("sessionId") or payload.get("session_id")
            return isinstance(related_id, str) and self._session_is_descendant_of(related_id, session_id)

        return belongs

    def _session_is_descendant_of(self, session_id: str, root_session_id: str) -> bool:
        current = session_id
        visited: set[str] = set()
        while current not in visited:
            if current == root_session_id:
                return True
            visited.add(current)
            with self._state_lock:
                parent = self._session_parents.get(current)
            if parent is None:
                return False
            current = parent
        return False

    def _unsubscribe_notifications(self, subscription_id: str) -> None:
        with self._state_lock:
            self._notification_subscribers.pop(subscription_id, None)

    def _send_request(self, method: str, params: dict[str, Any]) -> int:
        request_id = self._next_request_id()
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return request_id

    def request(self, method: str, params: dict[str, Any] | None = None, *,
                timeout_seconds: float | None = None) -> dict[str, Any]:
        """Send a typed JSON-RPC request and return its object result.

        This is the public DSH ``HarnessClient.request`` equivalent; errors are
        ``AppServerError`` and a closed transport is ``TransportClosedError``.
        """
        value = str(method or "").strip()
        if not value:
            raise ValueError("method must not be empty")
        return self._request(value, dict(params or {}), timeout=timeout_seconds)

    def next_notification(self, timeout_seconds: float | None = None) -> Notification:
        """Block for the next notification that no subscription consumed."""
        try:
            item = self._notifications.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError("timed out waiting for an SDK notification") from exc
        if isinstance(item, BaseException):
            raise item
        return item

    def subscribe_notifications(
        self, notification_filter: NotificationFilter | None = None,
    ) -> NotificationSubscription:
        """Create a filtered notification subscription with its own queue."""
        subscription_id = uuid.uuid4().hex
        notifications: queue.Queue[Any] = queue.Queue()
        with self._state_lock:
            self._notification_subscribers[subscription_id] = (notifications, notification_filter)
        return NotificationSubscription(self, subscription_id, notifications)

    def subscribe_session_notifications(self, session_id: str) -> NotificationSubscription:
        """Subscribe to one session and every subagent descendant it creates."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        return self.subscribe_notifications(self._notification_belongs_to_session_tree(value))

    def next_request(self, timeout_seconds: float | None = None) -> IncomingRequest:
        """Block for the next server→client request awaiting ``respond``."""
        try:
            item = self._requests.get(timeout=timeout_seconds)
        except queue.Empty as exc:
            raise TimeoutError("timed out waiting for an SDK request") from exc
        if isinstance(item, BaseException):
            raise item
        return item

    def respond(self, request_id: str | int, result: Any) -> None:
        """Answer a server→client request with a result frame."""
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            raise ValueError("request_id must be a string or integer")
        if isinstance(request_id, str) and not request_id:
            raise ValueError("request_id must not be empty")
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def respond_error(self, request_id: str | int, *, code: int, message: str,
                      data: Any = None) -> None:
        """Answer a server→client request with an error frame."""
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            raise ValueError("request_id must be a string or integer")
        if isinstance(request_id, str) and not request_id:
            raise ValueError("request_id must not be empty")
        if type(code) is not int:
            raise ValueError("code must be an integer")
        error: dict[str, Any] = {"code": code, "message": str(message)}
        if data is not None:
            error["data"] = data
        self._write({"jsonrpc": "2.0", "id": request_id, "error": error})

    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._request("tools/list", {}).get("tools", []))

    def new_session(self, *, workspace: str | os.PathLike[str] | None = None,
                    conversation_id: str | None = None) -> AppServerSession:
        params: dict[str, Any] = {"workspace": str(Path(workspace).resolve()) if workspace else self.workspace}
        if conversation_id:
            params["conversation_id"] = conversation_id
        result = self._request("session/start", params)
        session_id = str(result["session_id"])
        self._session_ids.add(session_id)
        return AppServerSession(session_id, str(result["conversation_id"]), str(result["workspace"]))

    def resume_session(self, session_id: str, *,
                       workspace: str | os.PathLike[str] | None = None) -> AppServerSession:
        """Reattach a persisted conversation by its durable id.

        The returned session has a fresh runtime id and the same
        ``conversation_id``; history continues where the stored conversation
        ended. A missing conversation or a workspace mismatch raises
        ``AppServerError`` instead of silently creating a new session.
        """
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        params: dict[str, Any] = {"session_id": value}
        if workspace is not None:
            params["workspace"] = str(Path(workspace).resolve())
        result = self._request("session/resume", params)
        session_id_value = str(result["session_id"])
        conversation_value = str(result.get("conversation_id") or "")
        if conversation_value != value:
            # The server must echo the durable identity it reattached; a
            # different conversation is a protocol violation, not a resume.
            raise RuntimeError(
                "Atlas app-server resumed a different conversation: "
                f"requested {value!r}, got {conversation_value!r}",
            )
        self._session_ids.add(session_id_value)
        return AppServerSession(
            session_id_value, conversation_value, str(result["workspace"]),
        )

    def get_working_directory(self, session_id: str) -> str:
        """Return the session's effective local execution directory."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        result = self._request("session/working-directory/get", {"session_id": value})
        directory = str(result.get("working_directory") or "")
        if not directory:
            raise RuntimeError("Atlas app-server returned an empty working directory")
        return directory

    def set_working_directory(
        self, session_id: str, working_directory: str | os.PathLike[str],
    ) -> str:
        """Set an existing directory within the session's trusted local workspace."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        result = self._request("session/working-directory/set", {
            "session_id": value,
            "working_directory": str(Path(working_directory).expanduser().resolve()),
        })
        directory = str(result.get("working_directory") or "")
        if not directory:
            raise RuntimeError("Atlas app-server returned an empty working directory")
        return directory

    def enqueue(self, session_id: str, prompt: str, *, request_id: str) -> AppServerEnqueueReceipt:
        """Persist a next-turn user prompt and return its idempotent receipt."""
        value = str(prompt or "").strip()
        key = str(request_id or "").strip()
        if not value:
            raise ValueError("prompt must not be empty")
        if not key or len(key) > 256:
            raise ValueError("request_id must be non-empty and at most 256 characters")
        result = self._request("session/enqueue", {
            "session_id": str(session_id), "prompt": value, "request_id": key,
        })
        if (str(result.get("session_id") or "") != str(session_id)
                or str(result.get("request_id") or "") != key
                or str(result.get("status") or "") != "queued"
                or not result.get("conversation_id") or not result.get("event_id")):
            raise RuntimeError("Atlas app-server returned an invalid enqueue receipt")
        return AppServerEnqueueReceipt(
            session_id=str(result["session_id"]),
            conversation_id=str(result["conversation_id"]),
            request_id=str(result["request_id"]),
            event_id=str(result["event_id"]),
            status="queued",
        )

    def wait(self, session_id: str) -> None:
        """Wait until the app-server reports this session's active worker settled."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        self._request("session/wait", {"session_id": value})

    def session_events(self, session_id: str, *, after_seq: int = 0,
                       limit: int = 100) -> AppServerEventPage:
        """Read a bounded, replayable page of this session's durable events."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        if type(after_seq) is not int or after_seq < 0:
            raise ValueError("after_seq must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        result = self._request("session/events", {
            "session_id": value, "after_seq": after_seq, "limit": limit,
        })
        if str(result.get("session_id") or "") != value:
            raise RuntimeError("Atlas app-server returned events for another session")
        conversation_id = str(result.get("conversation_id") or "")
        if not conversation_id:
            raise RuntimeError("Atlas app-server returned events without a conversation id")
        echoed_cursor = result.get("after_seq")
        if type(echoed_cursor) is not int or echoed_cursor != after_seq:
            raise RuntimeError("Atlas app-server returned an invalid event cursor")
        raw_events = result.get("events")
        if not isinstance(raw_events, list) or len(raw_events) > limit:
            raise RuntimeError("Atlas app-server returned an invalid event page")
        events: list[AppServerSessionEvent] = []
        previous_seq = after_seq
        for row in raw_events:
            if not isinstance(row, dict):
                raise RuntimeError("Atlas app-server returned a malformed session event")
            seq = row.get("seq")
            event_type = row.get("event_type")
            payload = row.get("payload")
            if (type(seq) is not int or seq <= previous_seq
                    or not isinstance(event_type, str) or not event_type
                    or not isinstance(payload, dict)):
                raise RuntimeError("Atlas app-server returned an invalid session event")
            events.append(AppServerSessionEvent(seq, event_type, dict(payload)))
            previous_seq = seq
        next_cursor = result.get("next_cursor")
        if next_cursor is not None:
            if (type(next_cursor) is not int or not events
                    or next_cursor != events[-1].seq or len(events) != limit):
                raise RuntimeError("Atlas app-server returned an invalid next event cursor")
        return AppServerEventPage(
            session_id=value, conversation_id=conversation_id,
            after_seq=after_seq, events=tuple(events), next_cursor=next_cursor,
        )

    def pending_requests(self, session_id: str) -> tuple[AppServerPendingRequest, ...]:
        """Discover live requests for this process and invalidated requests from prior processes."""
        value = str(session_id or "").strip()
        if not value:
            raise ValueError("session_id must not be empty")
        result = self._request("session/pending_requests", {"session_id": value})
        if str(result.get("session_id") or "") != value:
            raise RuntimeError("Atlas app-server returned pending requests for another session")
        raw = result.get("requests")
        if not isinstance(raw, list):
            raise RuntimeError("Atlas app-server returned an invalid pending request list")
        requests: list[AppServerPendingRequest] = []
        seen: set[str] = set()
        for row in raw:
            if not isinstance(row, dict):
                raise RuntimeError("Atlas app-server returned a malformed pending request")
            request_id = str(row.get("request_id") or "")
            row_session = str(row.get("session_id") or "")
            kind = str(row.get("kind") or "")
            status = str(row.get("status") or "")
            if (not request_id or request_id in seen
                    or (status == "pending" and row_session != value)
                    or kind not in {"input", "approval", "unknown"}
                    or status not in {"pending", "invalidated"}):
                raise RuntimeError("Atlas app-server returned an invalid pending request identity/state")
            seen.add(request_id)
            options = row.get("options", [])
            arguments = row.get("arguments")
            if not isinstance(options, list) or not all(isinstance(item, str) for item in options):
                raise RuntimeError("Atlas app-server returned invalid pending request options")
            if arguments is not None and not isinstance(arguments, dict):
                raise RuntimeError("Atlas app-server returned invalid pending approval arguments")
            prompt = row.get("prompt")
            tool_name = row.get("tool_name")
            if prompt is not None and not isinstance(prompt, str):
                raise RuntimeError("Atlas app-server returned an invalid pending input prompt")
            if tool_name is not None and not isinstance(tool_name, str):
                raise RuntimeError("Atlas app-server returned an invalid pending tool name")
            requests.append(AppServerPendingRequest(
                request_id=request_id, session_id=row_session,
                kind=kind, status=status, prompt=prompt,
                options=tuple(options), tool_name=tool_name,
                arguments=dict(arguments) if arguments is not None else None,
            ))
        return tuple(requests)

    def respond_approval(self, request_id: str, choice: Literal["allow", "deny"]) -> None:
        value = str(request_id or "").strip()
        if not value:
            raise ValueError("request_id must not be empty")
        if choice not in {"allow", "deny"}:
            raise ValueError("choice must be 'allow' or 'deny'")
        self._request("approval/response", {"request_id": value, "choice": choice})

    def respond_input(self, request_id: str, value: str) -> None:
        request_key = str(request_id or "").strip()
        if not request_key:
            raise ValueError("request_id must not be empty")
        if not isinstance(value, str):
            raise ValueError("input response value must be a string")
        self._request("input/response", {"request_id": request_key, "value": value})

    def task_status(self, session_id: str, request_id: str) -> AppServerTaskStatus:
        return self._task_request("session/task_status", session_id, request_id)

    def cancel_task(self, session_id: str, request_id: str) -> AppServerTaskStatus:
        """Cancel one enqueued task and wait for the worker's bounded cleanup response."""
        return self._task_request("session/task_cancel", session_id, request_id)

    def _task_request(self, method: str, session_id: str,
                      request_id: str) -> AppServerTaskStatus:
        session = str(session_id or "").strip()
        task = str(request_id or "").strip()
        if not session:
            raise ValueError("session_id must not be empty")
        if not task:
            raise ValueError("request_id must not be empty")
        result = self._request(method, {"session_id": session, "request_id": task})
        if (str(result.get("session_id") or "") != session
                or str(result.get("request_id") or "") != task):
            raise RuntimeError("Atlas app-server returned a task status for another request")
        status = str(result.get("status") or "")
        if status not in {
            "queued", "running", "cancelling", "completed", "failed", "cancelled",
            "outcome_unknown", "too_late",
        }:
            raise RuntimeError(f"Atlas app-server returned an unknown task status: {status}")
        event_id = str(result.get("event_id") or "")
        run_id = str(result.get("run_id") or "")
        return AppServerTaskStatus(
            request_id=task, session_id=session, status=status,  # type: ignore[arg-type]
            event_id=event_id or None, run_id=run_id or None,
        )

    def retry_recovery(self, session_id: str) -> AppServerRetryRecovery:
        """Read durable retry state without replaying a model request."""
        value = str(session_id)
        result = self._request("session/retry_recovery", {"session_id": value})
        if str(result.get("session_id") or "") != value:
            raise RuntimeError("Atlas app-server returned a retry recovery for another session")
        conversation_id = str(result.get("conversation_id") or "")
        if not conversation_id:
            raise RuntimeError("Atlas app-server returned retry recovery without a conversation id")
        state = str(result.get("state") or "")
        if state not in {
            "none", "retry_scheduled_not_started", "outcome_unknown", "settled", "state_unknown",
        }:
            raise RuntimeError(f"Atlas app-server returned an unknown retry recovery state: {state}")
        recommended_action = str(result.get("recommended_action") or "")
        if recommended_action not in {
            "none", "explicit_resume_required", "do_not_replay", "manual_review",
        }:
            raise RuntimeError("Atlas app-server returned an unknown retry recovery action")
        attempt = result.get("attempt")
        attempts_remaining = result.get("retry_budget_attempts_remaining")
        wait_remaining = result.get("retry_budget_wait_s_remaining")
        if attempt is not None and (type(attempt) is not int or attempt < 0):
            raise RuntimeError("Atlas app-server returned an invalid recovery attempt number")
        if attempts_remaining is not None and (
            type(attempts_remaining) is not int or attempts_remaining < 0
        ):
            raise RuntimeError("Atlas app-server returned an invalid retry budget remainder")
        if wait_remaining is not None and (
            type(wait_remaining) not in {int, float} or wait_remaining < 0
        ):
            raise RuntimeError("Atlas app-server returned an invalid retry wait remainder")
        run_id = str(result.get("run_id") or "")
        attempt_id = str(result.get("attempt_id") or "")
        return AppServerRetryRecovery(
            session_id=value,
            conversation_id=conversation_id,
            state=state,  # type: ignore[arg-type]
            run_id=run_id or None,
            attempt_id=attempt_id or None,
            attempt=attempt,
            retry_budget_attempts_remaining=attempts_remaining,
            retry_budget_wait_s_remaining=float(wait_remaining) if wait_remaining is not None else None,
            recommended_action=recommended_action,  # type: ignore[arg-type]
        )

    def prompt(self, session_id: str, prompt: str, *,
               on_event: Callable[[dict[str, Any]], None] | None = None,
               approve: Callable[[dict[str, Any]], bool] | None = None,
               answer: Callable[[dict[str, Any]], str | None] | None = None,
               on_input_cancelled: Callable[[dict[str, Any]], None] | None = None,
               ) -> AppServerResult:
        """Run one prompt and drive its host requests.

        ``answer`` returns the text to submit. Returning ``None`` defers the
        answer: the request stays pending (for ``respond_input`` or the
        runtime's cancellation notification) instead of submitting an empty
        string.

        ``on_input_cancelled`` receives the exact ``user-question.cancelled``
        params (``requestId`` / ``sessionId``) the runtime emits when it stops
        waiting for a pending question.
        """
        if not prompt.strip():
            raise ValueError("prompt must not be empty")
        with self._state_lock:
            if session_id in self._active_prompts:
                raise RuntimeError(f"Atlas app-server session already has a local prompt consumer: {session_id}")
            self._active_prompts.add(session_id)
        # One notification owner per run: the session-tree subscription replaces
        # the old per-session queue that duplicated every frame into both this
        # consumer and the default queue.
        subscription = self.subscribe_session_notifications(session_id)
        request_id: int | None = None
        deadline = time.monotonic() + self.request_timeout if self.request_timeout is not None else None
        callback_error: Exception | None = None

        def cancel_after_callback_failure(error: Exception) -> None:
            nonlocal callback_error
            if callback_error is not None:
                return
            callback_error = error
            # Keep consuming the original prompt request until the server has
            # completed its cooperative cleanup. Returning from this method
            # while ask_user/approval is still waiting would strand the run.
            self._request("session/cancel", {"session_id": session_id})

        try:
            request_id, pending = self._begin_request(
                "session/prompt", {"session_id": session_id, "prompt": prompt},
            )
            while True:
                try:
                    wait_for = 0.02
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 and not pending["event"].is_set():
                            raise TimeoutError("Atlas app-server session/prompt request timed out")
                        wait_for = min(wait_for, max(remaining, 0.001))
                    notification = subscription.next(timeout_seconds=wait_for)
                except TimeoutError:
                    notification = None
                if notification is not None:
                    method = notification.method
                    params = notification.payload
                    if method == "approval/request":
                        try:
                            allowed = bool(approve and approve(params)) if callback_error is None else False
                        except Exception as exc:
                            cancel_after_callback_failure(exc)
                            allowed = False
                        if callback_error is None:
                            self._send_request("approval/response", {
                                "request_id": params.get("request_id"),
                                "event_id": params.get("event_id"),
                                "choice": "allow" if allowed else "deny",
                            })
                    elif method == "input/request":
                        try:
                            value = answer(params) if answer and callback_error is None else ""
                        except Exception as exc:
                            cancel_after_callback_failure(exc)
                            value = ""
                        if callback_error is None and value is None:
                            # Deferred answer: leave the request pending for
                            # respond_input(...) or the runtime's cancellation
                            # notification instead of submitting "".
                            continue
                        if callback_error is None:
                            request_key = str(params.get("request_id") or "")
                            payload: dict[str, Any] = {"value": str(value)}
                            if request_key:
                                # The durable request id is the only identity
                                # modern app-server builds accept.
                                payload["request_id"] = request_key
                            elif params.get("call_id"):
                                # Fallback for a pre-request_id server: never
                                # send both identities in one frame.
                                payload["call_id"] = params.get("call_id")
                            self._send_request("input/response", payload)
                    elif method == "user-question.cancelled":
                        # The runtime stopped waiting for the pending question.
                        # A deferred answer is never delivered; a late
                        # respond_input(requestId, ...) is rejected by the
                        # server with -32602.
                        if on_input_cancelled:
                            on_input_cancelled(params)
                    elif method == "session/event":
                        item = params.get("event")
                        if isinstance(item, dict) and on_event:
                            try:
                                on_event(item)
                            except Exception as exc:
                                cancel_after_callback_failure(exc)
                if pending["event"].is_set() and subscription.empty():
                    break
            if pending.get("error") is not None:
                raise TransportClosedError(f"Atlas app-server reader failed: {pending['error']}")
            message = pending.get("message") or {}
            result = message.get("result") if isinstance(message, dict) else None
            if isinstance(result, dict) and result.get("status") in {
                "completed", "failed", "cancelled",
            }:
                # session/prompt responds just before run_prompt's finally
                # clears its active-session entry. Use the server's settle
                # barrier before exposing a reusable session to the caller.
                self._request("session/wait", {"session_id": session_id})
            if callback_error is not None:
                raise callback_error
            if isinstance(message.get("error"), dict):
                error = message["error"]
                raise AppServerError(
                    int(error.get("code", -32603)), str(error.get("message", "JSON-RPC error")),
                    error.get("data"),
                )
            result = message.get("result") if isinstance(message.get("result"), dict) else {}
            status = str(result.get("status", "completed"))
            if status not in {"completed", "failed", "cancelled"}:
                raise RuntimeError(f"Atlas app-server returned an unknown prompt status: {status}")
            return AppServerResult(session_id, str(result.get("text", "")), status)  # type: ignore[arg-type]
        finally:
            subscription.close()
            with self._state_lock:
                self._active_prompts.discard(session_id)
                if request_id is not None:
                    self._pending.pop(request_id, None)

    def cancel_session(self, session_id: str) -> None:
        """Ask the runtime to cancel a session's active run (notification frame)."""
        self.notify("session/cancel", {"session_id": str(session_id)})

    def close_session(self, session_id: str) -> None:
        self._request("session/close", {"session_id": session_id})
        self._session_ids.discard(session_id)

    def close(self) -> None:
        process = self._process
        if process is not None:
            if process.poll() is None:
                try:
                    for session_id in tuple(self._session_ids):
                        try:
                            self._request("session/close", {"session_id": session_id},
                                          timeout=self.shutdown_timeout)
                        except (HarnessError, TimeoutError, OSError, ValueError):
                            pass
                    self._session_ids.clear()
                    # Bounded drain: one shutdown request, then escalate. A
                    # runtime that ignores shutdown must never keep the caller
                    # waiting, and a timed-out request never means "leave the
                    # child running".
                    try:
                        self._request("shutdown", {}, timeout=self.shutdown_timeout)
                    except (HarnessError, TimeoutError, OSError, ValueError):
                        pass
                    if process.stdin:
                        try:
                            process.stdin.close()
                        except (OSError, ValueError):
                            pass
                except (OSError, RuntimeError, AppServerError, subprocess.TimeoutExpired):
                    pass
            # Every close path ends in a proven exit: wait, terminate, kill.
            try:
                process.wait(timeout=max(2.0, self.shutdown_timeout + 1.0))
            except subprocess.TimeoutExpired:
                try:
                    process.terminate()
                except OSError:
                    pass
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=5.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            except OSError:
                pass
            self._join_transport_threads(3.0)
            self._close_process_streams(process)
            self._process = None
            self._session_ids.clear()
            self._reader_thread = None
            self._stderr_thread = None
            with self._state_lock:
                self._pending.clear()
                self._active_prompts.clear()
                self._notification_subscribers.clear()
                self._session_parents.clear()
        # DSH client contract: every later reader rejects instead of blocking,
        # including a close before start or after the child was reaped.
        failure = TransportClosedError("app-server transport closed")
        self._reader_error = failure
        self._notifications.put(failure)
        self._requests.put(failure)

    def __enter__(self) -> "AppServer":
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()
