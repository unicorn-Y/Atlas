"""High-level session facade for the Atlas app-server SDK protocol.

This is the Atlas counterpart of the DSH Python SDK's ``DeepSeekHarness`` /
``Session`` surface: reusable sessions, a run result carrying root events and
notifications, and the module-level ``final_response`` / ``finish_reason``
projections. It talks to the existing ``AppServer`` JSON-RPC client, so the
low-level contract (``request``, ``notify``, subscriptions, ``respond``) stays
available through :attr:`AtlasHarness.client`.

Naming differences are intentional and documented:

* DSH ``session/prompt`` takes ``contentBlocks``; Atlas takes one prompt
  string. ``Session.run`` accepts a string or a list of text blocks and joins
  them. Image blocks raise ``SdkProtocolError`` until the protocol carries
  attachments.
* DSH session ids are durable. Atlas app-server sessions are runtime handles
  over a durable conversation; persist ``Session.conversation_id`` and use
  :meth:`AtlasHarness.resume_session` to reattach.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import time
from typing import Any, Callable, Sequence

from .app_server import (
    AppServer, AppServerEventPage, AppServerSession, IncomingRequest, Notification,
    NotificationSubscription,
)
from .errors import AppServerError, HarnessError, SdkProtocolError

JsonObject = dict[str, Any]
NotificationCallback = Callable[[Notification], None]


@dataclass(slots=True)
class AtlasHarnessConfig:
    """Startup input for one local Atlas app-server runtime.

    Atlas-native fields come first. The remaining DSH-shaped fields are
    accepted so one config object can move between the two SDKs; ``profile``,
    ``patches`` and ``dsh_home`` do not apply to Atlas and are recorded only.
    """

    executable: str | Sequence[str] = "atlas"
    workspace: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    request_timeout_seconds: float | None = None
    shutdown_timeout_seconds: float = 1.0
    provider: str = "atlas"
    model: str | None = None
    reasoning_effort: str | None = None
    max_tokens: int | None = None
    cwd: str | None = None
    runtime_cwd: str | None = None
    dsh_bin: str | None = None
    profile: str = "sdk"
    patches: tuple[str, ...] = ()
    dsh_home: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    approval_requests: bool = False


@dataclass(slots=True)
class RunResult:
    """One completed session run: text, finish reason, events, notifications."""

    session_id: str
    final_response: str
    finish_reason: str | None
    events: list[JsonObject]
    notifications: list[Notification]


class AtlasHarness:
    """Reusable synchronous harness over one Atlas app-server subprocess."""

    def __init__(
        self,
        config: AtlasHarnessConfig | None = None,
        *,
        _launch_args: tuple[str, ...] | None = None,
        **kwargs: object,
    ) -> None:
        if config is not None and kwargs:
            raise TypeError("pass either AtlasHarnessConfig or keyword options, not both")
        self.config = config or AtlasHarnessConfig(**kwargs)  # type: ignore[arg-type]
        workspace = self.config.workspace or self.config.cwd
        self._cwd = str(Path(workspace or Path.cwd()).resolve())
        executable = self.config.dsh_bin or self.config.executable
        env = dict(self.config.env)
        if self.config.base_url is not None:
            env.setdefault("ATLAS_BASE_URL", self.config.base_url)
        if self.config.api_key is not None:
            env.setdefault("ATLAS_API_KEY", self.config.api_key)
        command: str | Sequence[str]
        if _launch_args:
            command = [*_launch_args]
        else:
            command = executable
        self._client = AppServer(
            command, workspace=self._cwd, env=env,
            request_timeout=self.config.request_timeout_seconds,
            shutdown_timeout=self.config.shutdown_timeout_seconds,
        )
        self._initialized = False
        self._sessions: dict[str, Session] = {}

    def __enter__(self) -> "AtlasHarness":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def client(self) -> AppServer:
        """Read-only access to the low-level app-server client."""
        return self._client

    def start(self) -> None:
        if self._initialized:
            return
        self._client.start()
        self._initialized = True

    def close(self) -> None:
        self._client.close()
        self._initialized = False
        self._sessions.clear()

    def start_session(self, session_id: str | None = None, *,
                      workspace: str | os.PathLike[str] | None = None) -> "Session":
        """Start (or name) a fresh session and return its reusable handle.

        A supplied ``session_id`` is used as the durable conversation id; the
        app-server session id stays a runtime handle. Use
        :meth:`resume_session` when the conversation must already exist.
        """
        self.start()
        session: AppServerSession = self._client.new_session(
            workspace=workspace or self._cwd, conversation_id=session_id,
        )
        handle = Session(self, session.session_id, session.conversation_id)
        self._sessions[session.session_id] = handle
        return handle

    def resume_session(self, session_id: str, *,
                       workspace: str | os.PathLike[str] | None = None) -> "Session":
        """Reattach a persisted conversation by id without sending input."""
        self.start()
        session = self._client.resume_session(
            session_id, workspace=workspace or self._cwd,
        )
        handle = Session(self, session.session_id, session.conversation_id)
        self._sessions[session.session_id] = handle
        return handle

    def run(
        self,
        input: str | list[JsonObject],
        *,
        session_id: str | None = None,
        on_notification: NotificationCallback | None = None,
        approve: Callable[[dict[str, Any]], bool] | None = None,
        answer: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> RunResult:
        return self.start_session(session_id).run(
            input, on_notification=on_notification, approve=approve, answer=answer,
        )


class Session:
    """One reusable Atlas app-server session (durable conversation handle)."""

    def __init__(self, harness: AtlasHarness, session_id: str,
                 conversation_id: str | None = None) -> None:
        self.harness = harness
        self.id = session_id
        self.conversation_id = conversation_id or session_id

    def get_working_directory(self) -> str:
        self.harness.start()
        return self.harness.client.get_working_directory(self.id)

    def set_working_directory(self, path: str | os.PathLike[str]) -> str:
        self.harness.start()
        return self.harness.client.set_working_directory(self.id, path)

    def events(self, *, after_seq: int = 0, limit: int = 100) -> AppServerEventPage:
        """Read a durable, replayable page of this session's recorded events.

        This is the cursor carried across process restarts: persist
        ``page.next_cursor`` (or the last ``event.seq``), reattach with
        :meth:`AtlasHarness.resume_session`, and request the next page on the
        resumed handle. The response is a lifecycle/audit stream, not the
        assistant transcript; use :meth:`run` for model output.
        """
        self.harness.start()
        return self.harness.client.session_events(
            self.id, after_seq=after_seq, limit=limit,
        )

    def run(
        self,
        input: str | list[JsonObject],
        *,
        on_notification: NotificationCallback | None = None,
        approve: Callable[[dict[str, Any]], bool] | None = None,
        answer: Callable[[dict[str, Any]], str | None] | None = None,
    ) -> RunResult:
        """Run text (or text blocks) through ``session/prompt`` to completion.

        Root ``session/event`` payloads are collected as ``events``; every
        notification in this session tree (including subagent descendants) is
        collected as ``notifications`` and forwarded to ``on_notification``.
        """
        self.harness.start()
        prompt = _prompt_text(input)
        events: list[JsonObject] = []
        notifications: list[Notification] = []
        subscription = self.harness.client.subscribe_session_notifications(self.id)
        try:
            result = self.harness.client.prompt(
                self.id, prompt,
                on_event=lambda event: events.append(event),
                approve=approve, answer=answer,
            )
            # ``session/status idle`` is emitted just before the settle barrier
            # resolves; give the reader a bounded window to enqueue it.
            deadline = time.monotonic() + 0.25
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    notification = subscription.next(timeout_seconds=remaining)
                except TimeoutError:
                    break
                notifications.append(notification)
                if on_notification is not None:
                    on_notification(notification)
        finally:
            subscription.close()
        reason = finish_reason(events)
        if reason is None:
            reason = {"completed": "completed", "failed": "error", "cancelled": "cancelled"}.get(
                result.status,
            )
        return RunResult(
            session_id=self.id,
            final_response=result.text or final_response(events),
            finish_reason=reason,
            events=events,
            notifications=notifications,
        )


def _prompt_text(input: str | list[JsonObject]) -> str:
    if isinstance(input, str):
        if not input.strip():
            raise ValueError("prompt must not be empty")
        return input
    if not isinstance(input, list):
        raise TypeError("input must be a string or a list of content blocks")
    parts: list[str] = []
    for block in input:
        if not isinstance(block, dict):
            raise SdkProtocolError("content blocks must be JSON objects")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif kind == "image":
            raise SdkProtocolError(
                "Atlas app-server session/prompt does not carry image content blocks yet",
            )
        else:
            raise SdkProtocolError(f"unsupported content block type: {kind!r}")
    text = "".join(parts)
    if not text.strip():
        raise ValueError("prompt must not be empty")
    return text


def _kind_and_payload(event: object) -> tuple[str | None, JsonObject]:
    if not isinstance(event, dict):
        return None, {}
    kind = event.get("type")
    if isinstance(kind, str):
        return kind, event
    envelope_event = event.get("event")
    if isinstance(envelope_event, str):
        data = event.get("data")
        return envelope_event, data if isinstance(data, dict) else {}
    event_type = event.get("event_type")
    if isinstance(event_type, str):
        payload = event.get("payload")
        return event_type, payload if isinstance(payload, dict) else {}
    return None, {}


def _unwrap_data(payload: JsonObject) -> JsonObject:
    """Unwrap one DSH ``{type, data}`` envelope layer when it carries the fields."""
    nested = payload.get("data")
    if isinstance(nested, dict) and not any(
        key in payload for key in ("content", "message", "reason", "finish_reason", "result")
    ):
        return nested
    return payload


def _content_text(payload: JsonObject) -> str | None:
    payload = _unwrap_data(payload)
    content = payload.get("content")
    if isinstance(content, str):
        return content
    owner = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    blocks = owner.get("content")
    if not isinstance(blocks, list):
        return None
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


def final_response(events: list[JsonObject]) -> str:
    """Return the last assistant text from one run's event stream.

    Malformed events are skipped; no assistant text yields ``""``. The last
    ``message.completed`` wins; DSH-shaped ``assistant/message`` events are
    understood too; otherwise ordered ``chunk`` text is concatenated.
    """
    for event in reversed(events):
        kind, payload = _kind_and_payload(event)
        if kind in {"message.completed", "assistant/message"}:
            text = _content_text(payload)
            if text is not None:
                return text
    parts: list[str] = []
    for event in events:
        kind, payload = _kind_and_payload(event)
        if kind == "chunk":
            content = payload.get("content")
            if isinstance(content, str):
                parts.append(content)
    return "".join(parts)


def finish_reason(events: list[JsonObject]) -> str | None:
    """Return the last terminal reason kind.

    Understands Atlas ``run.completed`` / ``run.failed`` / ``run.cancelled``,
    Atlas durable ``turn/end`` payloads (a plain string reason such as
    ``completed`` or ``user_interrupted``), and the DSH ``turn/end`` shape. A
    ``turn/end`` without a usable reason raises ``SdkProtocolError``.
    """
    for event in reversed(events):
        kind, payload = _kind_and_payload(event)
        if kind == "turn/end":
            payload = _unwrap_data(payload)
            reason = payload.get("reason")
            if isinstance(reason, str) and reason:
                # Durable Atlas session rows store the kernel TurnEndReason as
                # a string; normalize its terminal vocabulary to the same
                # completed/failed/cancelled words RunResult uses.
                return {
                    "user_interrupted": "cancelled",
                    "failed": "error",
                }.get(reason, reason)
            value = reason.get("kind") if isinstance(reason, dict) else None
            if not isinstance(value, str):
                raise SdkProtocolError("turn/end event requires a string data.reason.kind")
            return value
        if kind == "run.failed":
            return "error"
        if kind == "run.cancelled":
            return "cancelled"
        if kind == "run.completed":
            payload = _unwrap_data(payload)
            for key in ("finish_reason", "reason"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    return value
                if isinstance(value, dict) and isinstance(value.get("kind"), str):
                    return str(value["kind"])
            return "completed"
        if kind == "error":
            return "error"
    return None


#: DSH-shaped name for callers ported from the upstream SDK.
DeepSeekHarness = AtlasHarness
DeepSeekHarnessConfig = AtlasHarnessConfig

__all__ = [
    "AppServerError", "AtlasHarness", "AtlasHarnessConfig", "DeepSeekHarness",
    "DeepSeekHarnessConfig", "HarnessError", "IncomingRequest", "Notification",
    "NotificationSubscription", "RunResult", "Session", "SdkProtocolError",
    "final_response", "finish_reason",
]