"""HPACK-46 / E-14 — A2A interop: card, tasks, JSON-RPC, SSE and the client adapter.

The server tests run a real uvicorn instance on ``127.0.0.1:0`` and talk to it
with httpx over TCP; there is no in-process ASGI shortcut.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from atlas.channels.adapters.a2a.adapter import A2AAdapter
from atlas.channels.adapters.a2a.agent_card import (
    AgentCard,
    AgentSkill,
    build_agent_card,
)
from atlas.channels.adapters.a2a.protocol import (
    Artifact,
    ExecutionOutcome,
    InvalidTaskTransition,
    Part,
    Task,
    TaskState,
    TaskStatus,
    TaskStore,
)
from atlas.channels.adapters.a2a.security import A2AAuth
from atlas.channels.adapters.a2a.server import build_a2a_router
from atlas.channels.contract import ChannelAdapterError

pytestmark = pytest.mark.unit

BIND_HOST = "127.0.0.1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((BIND_HOST, 0))
        return int(sock.getsockname()[1])


class _RealServer:
    """uvicorn in a background thread, awaited through its ``startup`` hook."""

    def __init__(self, app: FastAPI, port: int) -> None:
        self.app = app
        self.port = port
        self.server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    async def start(self) -> str:
        config = uvicorn.Config(
            self.app, host=BIND_HOST, port=self.port, log_level="warning", lifespan="off"
        )
        server = uvicorn.Server(config)
        started = threading.Event()
        original_startup = server.startup

        async def startup(*args: Any, **kwargs: Any) -> None:
            await original_startup(*args, **kwargs)
            started.set()

        server.startup = startup  # type: ignore[method-assign]
        self.server = server
        self._thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
        self._thread.start()
        await asyncio.to_thread(started.wait, 15.0)
        if not started.is_set():
            raise RuntimeError("uvicorn did not start")
        return f"http://{BIND_HOST}:{self.port}"

    async def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        thread, self._thread = self._thread, None
        if thread is not None:
            await asyncio.to_thread(thread.join, 15.0)


def _payload(method: str, params: dict[str, Any], *, req_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


def _message(text: str, *, message_id: str = "msg-1", context_id: str = "ctx-1") -> dict[str, Any]:
    return {
        "role": "user",
        "parts": [{"kind": "text", "text": text}],
        "messageId": message_id,
        "contextId": context_id,
    }


def _sse_frames(body: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for line in body.splitlines():
        if line.startswith("data:"):
            frames.append(json.loads(line[5:].strip()))
    return frames


async def _start_peer(
    *, executor=None, dispatcher=None, bearer_token: str = "", store: TaskStore | None = None
) -> tuple[_RealServer, str, TaskStore, AgentCard]:
    port = _free_port()
    card = build_agent_card(
        "atlas-peer",
        f"http://{BIND_HOST}:{port}/a2a",
        "test peer",
        skills=[AgentSkill(id="echo", name="Echo", tags=["test"])],
    )
    task_store = store or TaskStore()
    app = FastAPI()
    app.include_router(
        build_a2a_router(
            card,
            task_store,
            executor=executor,
            bearer_token=bearer_token,
            dispatcher=dispatcher,
            account="peer-account",
        )
    )
    server = _RealServer(app, port)
    base = await server.start()
    return server, base, task_store, card


# ---------------------------------------------------------------------------
# Card + task model
# ---------------------------------------------------------------------------


def test_agent_card_roundtrip_and_url_validation() -> None:
    card = build_agent_card(
        "peer", "https://peer.example/a2a", "desc", skills=[{"id": "s", "name": "S"}]
    )
    payload = card.to_dict()
    assert payload["protocolVersion"] == "0.2.0"
    assert payload["capabilities"]["streaming"] is True
    assert payload["skills"][0]["id"] == "s"

    parsed = AgentCard.from_dict(json.loads(json.dumps(payload)))
    assert parsed == card

    with pytest.raises(ValueError):
        AgentCard.from_dict({"name": "x", "url": "file:///etc/passwd", "version": "1"})
    with pytest.raises(ValueError):
        AgentCard.from_dict({"url": "https://peer.example", "version": "1"})
    with pytest.raises(ValueError):
        build_agent_card("x", "not-a-url")


def test_task_transitions_reject_illegal_moves() -> None:
    task = Task(id="task-x", context_id="ctx-x", status=TaskStatus(state=TaskState.SUBMITTED))
    task.transition(TaskState.WORKING)
    task.transition(TaskState.COMPLETED, message={"parts": [{"kind": "text", "text": "ok"}]})
    assert task.is_terminal
    assert [entry.state for entry in task.history] == [TaskState.SUBMITTED, TaskState.WORKING]
    with pytest.raises(InvalidTaskTransition):
        task.transition(TaskState.WORKING)


def test_task_store_sqlite_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "a2a_tasks.sqlite3"
    store = TaskStore(path)
    task = store.create("ctx-1")
    task.transition(TaskState.WORKING)
    task.transition(TaskState.COMPLETED, message={"parts": [{"kind": "text", "text": "done"}]})
    store.save(task)
    store.close()

    reopened = TaskStore(path)
    loaded = reopened.get(task.id)
    assert loaded is not None
    assert loaded.status.state is TaskState.COMPLETED
    assert loaded.result_text() == "done"
    reopened.close()


def test_part_and_artifact_serialization() -> None:
    file_part = Part.from_dict(
        {"kind": "file", "file": {"uri": "https://x/y", "name": "y.txt", "mimeType": "text/plain"}}
    )
    assert file_part.url == "https://x/y"
    artifact = Artifact.text("hello")
    parsed = Artifact.from_dict(artifact.to_dict())
    assert parsed.text_content() == "hello"


# ---------------------------------------------------------------------------
# Server over real HTTP
# ---------------------------------------------------------------------------


async def test_discovery_send_get_and_stream() -> None:
    async def executor(text: str, task: Task) -> ExecutionOutcome:
        return ExecutionOutcome(
            text=f"pong:{text}",
            artifacts=[Artifact.text("artifact-body", name="reply")],
        )

    server, base, store, _card = await _start_peer(executor=executor)
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            card_response = await client.get(f"{base}/.well-known/agent.json")
            assert card_response.status_code == 200
            card = card_response.json()
            assert card["name"] == "atlas-peer"
            assert card["url"].endswith("/a2a")

            send = await client.post(
                f"{base}/a2a",
                json=_payload("message/send", {"message": _message("hi")}),
            )
            assert send.status_code == 200
            result = send.json()["result"]["task"]
            assert result["status"]["state"] == "completed"
            reply_text = result["status"]["message"]["parts"][0]["text"]
            # Inbound peer text reaches the executor framed as untrusted external input.
            assert reply_text.startswith("pong:")
            assert reply_text.rstrip().endswith("hi")
            assert result["artifacts"][0]["parts"][0]["text"] == "artifact-body"

            got = await client.post(
                f"{base}/a2a", json=_payload("tasks/get", {"id": result["id"]}, req_id=2)
            )
            assert got.json()["result"]["id"] == result["id"]

            async with client.stream(
                "POST",
                f"{base}/a2a/stream",
                json=_payload(
                    "message/stream",
                    {"message": _message("stream me", message_id="msg-2", context_id="ctx-2")},
                    req_id=3,
                ),
            ) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = [line async for line in response.aiter_lines()]
                body = "\n".join(lines)
        frames = _sse_frames(body)
        events = [frame["result"]["event"] for frame in frames]
        assert events == ["task", "status-update", "artifact-update", "status-update"]
        assert frames[0]["result"]["final"] is False
        assert frames[-1]["result"]["final"] is True
        assert frames[-1]["result"]["status"]["state"] == "completed"
    finally:
        await server.stop()


async def test_error_codes_cancel_semantics_and_duplicate_send() -> None:
    async def input_required(text: str, task: Task) -> dict[str, Any]:
        return {"text": "need more input", "input_required": True}

    server, base, store, _card = await _start_peer(executor=input_required)
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            missing = await client.post(
                f"{base}/a2a", json=_payload("tasks/get", {"id": "nope"})
            )
            assert missing.json()["error"]["code"] == -32001

            unknown = await client.post(
                f"{base}/a2a", json=_payload("tasks/whatever", {}, req_id=2)
            )
            assert unknown.json()["error"]["code"] == -32601

            bad_params = await client.post(
                f"{base}/a2a", json=_payload("message/send", {"message": {}}, req_id=3)
            )
            assert bad_params.json()["error"]["code"] == -32602

            send = await client.post(
                f"{base}/a2a", json=_payload("message/send", {"message": _message("hi")})
            )
            task = send.json()["result"]["task"]
            assert task["status"]["state"] == "input-required"

            canceled = await client.post(
                f"{base}/a2a",
                json=_payload("tasks/cancel", {"id": task["id"]}, req_id=5),
            )
            assert canceled.json()["result"]["status"]["state"] == "canceled"

            again = await client.post(
                f"{base}/a2a",
                json=_payload("tasks/cancel", {"id": task["id"]}, req_id=6),
            )
            assert again.json()["error"]["code"] == -32002

            # A repeated messageId must return the same task, not run a second turn.
            first = await client.post(
                f"{base}/a2a",
                json=_payload(
                    "message/send",
                    {"message": _message("dup", message_id="dup-1", context_id="ctx-dup")},
                    req_id=7,
                ),
            )
            second = await client.post(
                f"{base}/a2a",
                json=_payload(
                    "message/send",
                    {"message": _message("dup", message_id="dup-1", context_id="ctx-dup")},
                    req_id=8,
                ),
            )
            assert first.json()["result"]["task"]["id"] == second.json()["result"]["task"]["id"]
    finally:
        await server.stop()


async def test_bearer_auth_and_inbound_dispatch() -> None:
    captured: list[Any] = []

    async def dispatcher(event) -> str:
        captured.append(event)
        return "handled by gateway"

    server, base, store, _card = await _start_peer(
        dispatcher=dispatcher, bearer_token="s3cret"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            card_response = await client.get(f"{base}/.well-known/agent.json")
            assert card_response.status_code == 200  # card discovery stays public

            denied = await client.post(
                f"{base}/a2a",
                json=_payload(
                    "message/send",
                    {"message": _message("hi"), "peer": "remote-peer"},
                ),
            )
            assert denied.status_code == 401
            assert denied.json()["error"]["code"] == -32000

            headers = {"authorization": "Bearer s3cret"}
            sent = await client.post(
                f"{base}/a2a",
                json=_payload(
                    "message/send",
                    {"message": _message("hello"), "peer": "remote-peer"},
                ),
                headers=headers,
            )
            assert sent.status_code == 200
            assert sent.json()["result"]["task"]["status"]["state"] == "completed"
        assert len(captured) == 1
        event = captured[0]
        assert event.channel == "a2a"
        assert event.chat_id == "ctx-1"
        assert event.sender_id == "remote-peer"
        assert event.event_id == "msg-1"
        assert event.text == "hello"
        assert event.account == "peer-account"
    finally:
        await server.stop()


def test_a2a_auth_constant_time_gate() -> None:
    auth = A2AAuth("tok")
    assert auth.authorized("Bearer tok")
    assert not auth.authorized("Bearer nope")
    assert not auth.authorized("")
    assert not auth.authorized("Basic tok")
    open_auth = A2AAuth("")
    assert open_auth.authorized("")
    assert not A2AAuth("", require_token=True).authorized("")


# ---------------------------------------------------------------------------
# Client adapter
# ---------------------------------------------------------------------------


async def test_adapter_discovers_sends_and_stops() -> None:
    server, base, _store, _card = await _start_peer()
    adapter = A2AAdapter(
        {"agent_url": base, "account": "peer", "timeout": 10.0}, dispatcher=_noop_dispatch
    )
    try:
        await adapter.start()
        assert adapter.card is not None
        assert adapter.card.name == "atlas-peer"
        result = await adapter.send("ctx-client", "hello peer")
        assert result.ok
        assert result.message_id.startswith("task-")
        assert await adapter.send("ctx-client", "second") is not None
        info = await adapter.get_chat_info("ctx-client")
        assert info["name"] == "atlas-peer"
    finally:
        await adapter.stop()
        await adapter.stop()  # idempotent
        await server.stop()


async def test_adapter_streaming_send() -> None:
    server, base, _store, _card = await _start_peer()
    adapter = A2AAdapter(
        {
            "agent_url": f"{base}/.well-known/agent.json",
            "streaming": True,
            "timeout": 10.0,
        },
        dispatcher=_noop_dispatch,
    )
    try:
        await adapter.start()
        result = await adapter.send("ctx-stream", "streaming hello")
        assert result.ok, result.error
        assert result.message_id.startswith("task-")
    finally:
        await adapter.stop()
        await server.stop()


async def test_adapter_rejects_invalid_card() -> None:
    app = FastAPI()

    @app.get("/.well-known/agent.json")
    async def bad_card():  # noqa: ANN202 - test route
        return {"name": "x", "url": "ftp://bad", "version": "1"}

    port = _free_port()
    server = _RealServer(app, port)
    base = await server.start()
    adapter = A2AAdapter({"agent_url": base, "timeout": 5.0}, dispatcher=_noop_dispatch)
    try:
        with pytest.raises(ChannelAdapterError):
            await adapter.start()
    finally:
        await adapter.stop()
        await server.stop()


async def _noop_dispatch(event) -> None:
    return None

