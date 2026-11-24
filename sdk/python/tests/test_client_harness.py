"""SDK client/harness contract tests against a fake JSON-RPC app-server process.

Covers the DSH-shaped client surface added on top of the existing transport:
notification subscriptions, server→client requests and responses, the harness
session facade, and the event projections.
"""
from __future__ import annotations

import json
from pathlib import Path
import queue
import threading
import time

import pytest

from atlas_sdk.app_server import AppServer, IncomingRequest, Notification
from atlas_sdk.errors import AppServerError, SdkProtocolError, TransportClosedError
from atlas_sdk.harness import (
    AtlasHarness, AtlasHarnessConfig, DeepSeekHarness, final_response, finish_reason,
)


pytestmark = pytest.mark.unit


class _Stdout:
    def __init__(self) -> None:
        self.lines: queue.Queue[str] = queue.Queue()

    def readline(self) -> str:
        return self.lines.get()


class _Stdin:
    def __init__(self, process: "_Process") -> None:
        self.process = process
        self.closed = False

    def write(self, line: str) -> int:
        self.process.client_frames.append(json.loads(line))
        self.process.receive(json.loads(line))
        return len(line)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        self.process.stdout.lines.put("")


class _Process:
    def __init__(self) -> None:
        self.stdout = _Stdout()
        self.stdin = _Stdin(self)
        self.stderr = None
        self.returncode: int | None = None
        self.lock = threading.Lock()
        self.next_session = 0
        self.client_frames: list[dict] = []
        self.prompts: list[dict] = []
        self.approval_responses: list[dict] = []
        self.input_responses: list[dict] = []
        self.working_directory_sets: list[dict] = []
        self.resume_calls: list[dict] = []

    # -- transport helpers -------------------------------------------------
    def _emit(self, message: dict) -> None:
        self.stdout.lines.put(json.dumps({"jsonrpc": "2.0", **message}) + "\n")

    def emit_notification(self, method: str, params: dict) -> None:
        self._emit({"method": method, "params": params})

    def emit_request(self, request_id: str | int, method: str, params: dict) -> None:
        self._emit({"id": request_id, "method": method, "params": params})

    def receive(self, message: dict) -> None:
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            self._emit({"id": request_id, "result": {"protocolVersion": 1}})
        elif method == "session/start":
            with self.lock:
                self.next_session += 1
                index = self.next_session
            self._emit({"id": request_id, "result": {
                "session_id": f"sid-{index}",
                "conversation_id": params.get("conversation_id") or f"conv-{index}",
                "workspace": params["workspace"],
            }})
        elif method == "session/resume":
            self.resume_calls.append(dict(params))
            if params.get("session_id") == "missing":
                self._emit({"id": request_id, "error": {
                    "code": -32002, "message": "unknown session",
                }})
            else:
                self._emit({"id": request_id, "result": {
                    "session_id": "sid-resumed",
                    "conversation_id": params["session_id"],
                    "workspace": params.get("workspace", "/tmp"),
                }})
        elif method == "session/prompt":
            self.prompts.append(dict(params))
            session_id = params["session_id"]
            for event in (
                {"type": "chunk", "content": "hello "},
                {"type": "chunk", "content": "world"},
                {"type": "message.completed", "content": "hello world"},
            ):
                self.emit_notification("session/event", {
                    "session_id": session_id, "event": event,
                })
            self.emit_notification("approval/request", {
                "session_id": session_id, "request_id": "req-1",
                "event_id": "ev-1", "tool_name": "write_file",
            })
            self.emit_notification("subagent.started", {
                "parentSessionId": session_id, "childSessionId": f"{session_id}-child",
            })
            self.emit_notification("session/status", {
                "session_id": session_id, "status": "idle",
            })
            self._emit({"id": request_id, "result": {
                "session_id": session_id, "text": "hello world", "status": "completed",
            }})
        elif method == "approval/response":
            self.approval_responses.append(dict(params))
            self._emit({"id": request_id, "result": {"accepted": True}})
        elif method == "input/response":
            self.input_responses.append(dict(params))
            self._emit({"id": request_id, "result": {"accepted": True}})
        elif method == "session/working-directory/get":
            self._emit({"id": request_id, "result": {"working_directory": "/tmp/atlas"}})
        elif method == "session/working-directory/set":
            self.working_directory_sets.append(dict(params))
            self._emit({"id": request_id, "result": {
                "working_directory": params["working_directory"],
            }})
        elif method in {"session/wait", "session/close", "shutdown"}:
            self._emit({"id": request_id, "result": {}})

    # -- process surface ---------------------------------------------------
    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9


def _server(monkeypatch) -> tuple[AppServer, _Process]:
    process = _Process()
    monkeypatch.setattr("atlas_sdk.app_server.subprocess.Popen", lambda *args, **kwargs: process)
    server = AppServer("atlas", workspace=".", request_timeout=5).start()
    return server, process


def _next(timeout: float = 2.0):
    return timeout


def test_filtered_subscription_and_unmatched_default_queue(monkeypatch):
    server, process = _server(monkeypatch)
    subscription = server.subscribe_notifications(
        lambda notification: notification.payload.get("session_id") == "s1",
    )
    process.emit_notification("session/event", {"session_id": "s1", "event": {"type": "chunk"}})
    process.emit_notification("session/event", {"session_id": "s2", "event": {"type": "chunk"}})

    matched = subscription.next(timeout_seconds=_next())
    assert isinstance(matched, Notification)
    assert matched.method == "session/event"
    assert matched.payload["session_id"] == "s1"

    # The matched notification did not also land in the default queue: the
    # next default item is s2.
    unmatched = server.next_notification(timeout_seconds=_next())
    assert unmatched.payload["session_id"] == "s2"

    subscription.close()
    process.emit_notification("session/event", {"session_id": "s1", "event": {"type": "chunk"}})
    assert server.next_notification(timeout_seconds=_next()).payload["session_id"] == "s1"
    server.close()


def test_session_subscription_follows_subagent_descendants(monkeypatch):
    server, process = _server(monkeypatch)
    subscription = server.subscribe_session_notifications("root")
    process.emit_notification("subagent.started", {
        "parentSessionId": "root", "childSessionId": "child",
    })
    process.emit_notification("session/event", {"session_id": "child", "event": {"type": "chunk"}})
    process.emit_notification("session/event", {"sessionId": "root", "event": {"type": "chunk"}})
    process.emit_notification("session/event", {"session_id": "other", "event": {"type": "chunk"}})

    seen = [subscription.next(timeout_seconds=_next()).method for _ in range(3)]
    assert seen == ["subagent.started", "session/event", "session/event"]
    assert server.next_notification(timeout_seconds=_next()).payload["session_id"] == "other"
    subscription.close()
    server.close()


def test_next_request_respond_and_respond_error_frames(monkeypatch):
    server, process = _server(monkeypatch)
    process.emit_request("req-7", "approval/request", {"sessionId": "s1", "toolName": "write_file"})
    request = server.next_request(timeout_seconds=_next())
    assert isinstance(request, IncomingRequest)
    assert (request.id, request.method, request.payload["toolName"]) == (
        "req-7", "approval/request", "write_file",
    )

    server.respond("req-7", {"outcome": "allowed-once"})
    server.respond_error(9, code=-32602, message="bad input", data={"field": "x"})
    server.respond_error(10, code=-32603, message="no data")
    server.notify("custom.event")

    deadline = time.monotonic() + 2
    while len(process.client_frames) < 6 and time.monotonic() < deadline:
        time.sleep(0.01)
    replies = [frame for frame in process.client_frames if frame.get("id") in {"req-7", 9, 10}]
    assert {"jsonrpc": "2.0", "id": "req-7", "result": {"outcome": "allowed-once"}} in replies
    error = next(frame for frame in replies if frame["id"] == 9)["error"]
    assert error == {"code": -32602, "message": "bad input", "data": {"field": "x"}}
    no_data = next(frame for frame in replies if frame["id"] == 10)["error"]
    assert "data" not in no_data
    custom = next(frame for frame in process.client_frames if frame.get("method") == "custom.event")
    assert "params" not in custom
    server.close()


def test_transport_close_wakes_every_reader(monkeypatch):
    server, process = _server(monkeypatch)
    subscription = server.subscribe_notifications()
    process.stdout.lines.put("")  # EOF without a JSON frame

    with pytest.raises(TransportClosedError):
        subscription.next(timeout_seconds=_next())
    with pytest.raises(TransportClosedError):
        server.next_notification(timeout_seconds=_next())
    with pytest.raises(TransportClosedError):
        server.next_request(timeout_seconds=_next())
    server.close()


def test_harness_run_collects_events_notifications_and_reason(monkeypatch):
    process = _Process()
    monkeypatch.setattr("atlas_sdk.app_server.subprocess.Popen", lambda *args, **kwargs: process)
    harness = AtlasHarness(AtlasHarnessConfig(
        executable="atlas", workspace=".", request_timeout_seconds=5,
    ))
    session = harness.start_session()
    assert session.conversation_id == "conv-1"
    seen: list[Notification] = []
    result = session.run("hi", approve=lambda params: True, on_notification=seen.append)

    assert result.session_id == "sid-1"
    assert result.final_response == "hello world"
    assert result.finish_reason == "completed"
    assert any(event.get("type") == "message.completed" for event in result.events)
    methods = [notification.method for notification in result.notifications]
    assert "session/event" in methods
    assert "approval/request" in methods
    assert "subagent.started" in methods
    assert methods[-1] == "session/status"
    assert [notification.method for notification in seen] == methods
    assert process.prompts[0]["prompt"] == "hi"
    deadline = time.monotonic() + 2
    while not process.approval_responses and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process.approval_responses[0]["choice"] == "allow"
    harness.close()
    assert process.stdin.closed


def test_harness_text_blocks_and_image_rejection(monkeypatch):
    process = _Process()
    monkeypatch.setattr("atlas_sdk.app_server.subprocess.Popen", lambda *args, **kwargs: process)
    harness = AtlasHarness(AtlasHarnessConfig(executable="atlas", workspace=".", request_timeout_seconds=5))
    session = harness.start_session()
    session.run([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])
    assert process.prompts[-1]["prompt"] == "ab"
    with pytest.raises(SdkProtocolError):
        session.run([{"type": "image", "url": "data:image/png;base64,AA=="}])
    harness.close()


def test_harness_resume_and_working_directory(monkeypatch):
    process = _Process()
    monkeypatch.setattr("atlas_sdk.app_server.subprocess.Popen", lambda *args, **kwargs: process)
    harness = AtlasHarness(AtlasHarnessConfig(executable="atlas", workspace=".", request_timeout_seconds=5))
    session = harness.resume_session("conv-existing")
    assert (session.id, session.conversation_id) == ("sid-resumed", "conv-existing")
    assert process.resume_calls[-1]["session_id"] == "conv-existing"
    assert session.get_working_directory() == "/tmp/atlas"
    expected = str(Path("/tmp/atlas/sub").resolve())
    assert session.set_working_directory("/tmp/atlas/sub") == expected
    assert process.working_directory_sets[-1]["working_directory"] == expected
    with pytest.raises(AppServerError):
        harness.resume_session("missing")
    harness.close()


def test_final_response_and_finish_reason_projections():
    upstream_events = [
        {"type": "assistant/message", "data": {"message": {"content": [
            {"type": "text", "text": "first"},
        ]}}},
        {"type": "assistant/message", "data": {"content": [{"type": "text", "text": "last"}]}},
        {"type": "turn/end", "data": {"reason": {"kind": "stop"}}},
    ]
    assert final_response(upstream_events) == "last"
    assert finish_reason(upstream_events) == "stop"

    with pytest.raises(SdkProtocolError):
        finish_reason([{"type": "turn/end", "data": {"reason": {}}}])

    assert finish_reason([{"type": "run.failed", "error": "boom"}]) == "error"
    assert finish_reason([{"type": "run.cancelled"}]) == "cancelled"
    assert finish_reason([{"type": "run.completed", "result": "completed"}]) == "completed"
    assert finish_reason([{"type": "run.completed", "finish_reason": "length"}]) == "length"
    assert finish_reason([]) is None

    envelope = [{"event": "message.completed", "data": {"content": "envelope"}}]
    assert final_response(envelope) == "envelope"
    durable = [{"event_type": "message.completed", "payload": {"content": "durable"}}]
    assert final_response(durable) == "durable"
    chunks = [{"type": "chunk", "content": "a"}, {"type": "chunk", "content": "b"}]
    assert final_response(chunks) == "ab"


def test_deepseek_harness_name_is_the_atlas_facade(monkeypatch):
    process = _Process()
    monkeypatch.setattr("atlas_sdk.app_server.subprocess.Popen", lambda *args, **kwargs: process)
    harness = DeepSeekHarness(AtlasHarnessConfig(executable="atlas", workspace=".", request_timeout_seconds=5))
    assert harness.client is harness._client
    run = harness.run("hi")
    assert run.final_response == "hello world"
    harness.close()