"""Session-controller atomics against the running backend (DSH parity receipts).

DSH ``api-session-controller`` obligations checked here, at Atlas's own wire
contract:

* first-send echo / request identity — resending the same ``run_id`` replays the
  recorded frames instead of starting a second run;
* queue versus steer — ``run.steer`` reaches the next model turn and reports
  ``run.steered``; an ``inject`` message lands on its ordered lane;
* cancellation — ``run.cancel`` ends the run as ``run.cancelled`` and the
  partial assistant text never becomes a durable message;
* turn-aligned history paging — ``read_turn_page`` pages backwards by whole
  turns with no overlap and no page starting mid-turn.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.test_c1_websocket_acceptance import IsolatedBackend

TOKEN = "c1-isolated-token"

pytestmark = pytest.mark.unit


async def _drive(
    server: IsolatedBackend,
    *,
    content: str,
    conversation: str | None,
    workspace: Path,
    run_id: str | None = None,
    on_event=None,
) -> tuple[str, list[dict]]:
    """Send one run.start and collect frames until its terminal event."""
    run_id = run_id or uuid.uuid4().hex
    conversation = conversation or await server.conversation()
    received: list[dict] = []
    async with connect(
        server.url.replace("http", "ws", 1) + "/ws/chat",
        additional_headers={"x-atlas-api-token": TOKEN}, max_size=8_000_000,
    ) as ws:
        await ws.send(json.dumps({
            "type": "run.start", "run_id": run_id, "content": content,
            "conversation_id": conversation, "workspace": str(workspace),
            "model": "fake-model",
        }))
        async with asyncio.timeout(90):
            while True:
                event = json.loads(await ws.recv())
                received.append(event)
                if on_event is not None:
                    await on_event(ws, event)
                if (event.get("run_id") == run_id
                        and event.get("event") in {"run.completed", "run.failed", "run.cancelled"}):
                    break
    server.events.extend(received)
    return conversation, received


async def _replay(server: IsolatedBackend, run_id: str) -> list[dict]:
    """Resend an existing run.start on a fresh socket and collect its replay."""
    received: list[dict] = []
    async with connect(
        server.url.replace("http", "ws", 1) + "/ws/chat",
        additional_headers={"x-atlas-api-token": TOKEN}, max_size=8_000_000,
    ) as ws:
        await ws.send(json.dumps({"type": "run.start", "run_id": run_id, "content": "dup"}))
        async with asyncio.timeout(15):
            while True:
                event = json.loads(await ws.recv())
                received.append(event)
                if (event.get("run_id") == run_id
                        and event.get("event") in {"run.completed", "run.failed", "run.cancelled"}):
                    break
    return received


def _marker(message: dict) -> bool:
    return message.get("event") == "message.completed"


@pytest.mark.asyncio
async def test_first_send_replay_does_not_start_a_second_run(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    with FakeLLMServer([Text("hello from the model")]) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            run_id = uuid.uuid4().hex
            conversation, events = await _drive(
                server, content="first send", conversation=None, workspace=workspace,
                run_id=run_id,
            )
            assert any(_marker(event) for event in events)
            assert any(
                event.get("event") == "run.started"
                and (event.get("data") or {}).get("content") == "first send"
                for event in events
            ), "run.started must echo the submission"
            count_after_first = len(fake.main_requests())

            replayed = await _replay(server, run_id)
            assert replayed, "a retried run.start must replay recorded frames"
            assert replayed[-1]["event"] == "run.completed"
            assert len(fake.main_requests()) == count_after_first, \
                "the retried submission must not reach the model again"
            assert conversation
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_steer_reaches_the_next_model_turn_and_is_acknowledged(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    steer_text = "STEER-MARKER: include the totals"
    script = [
        Text("alpha beta gamma delta epsilon zeta eta theta", chunk_chars=2, delay_per_chunk=0.08),
        Text("second turn"),
    ]
    with FakeLLMServer(script) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            steered = False

            async def on_event(ws, event: dict) -> None:
                nonlocal steered
                if event.get("event") == "message.delta" and not steered:
                    steered = True
                    await ws.send(json.dumps({
                        "type": "run.steer", "run_id": event.get("run_id"),
                        "content": steer_text, "event_id": "steer-1",
                    }))

            _, events = await _drive(
                server, content="start the long answer", conversation=None,
                workspace=workspace, on_event=on_event,
            )
            assert any(event.get("event") == "run.steered" for event in events), \
                "the accepted steer must be acknowledged"

            bodies = [json.dumps(request, ensure_ascii=False) for request in fake.main_requests()]
            assert len(bodies) >= 2
            assert any(steer_text in body for body in bodies[1:]), \
                "the steer never reached a model request"
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_injected_messages_honour_their_ordered_lanes(tmp_path: Path) -> None:
    """``next-step`` joins the running loop; ``next-turn`` waits for the next run."""
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    step_text = "STEP-MARKER: before the next model call"
    turn_text = "TURN-MARKER: at the start of the next run"
    script = [
        ToolCall("read_file", {"path": "missing.txt"}),
        Text("after the step injection"),
        Text("second run"),
    ]
    with FakeLLMServer(script) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            injected = False

            async def on_event(ws, event: dict) -> None:
                nonlocal injected
                if event.get("event") == "tool.started" and not injected:
                    injected = True
                    for lane, content in (("next-step", step_text), ("next-turn", turn_text)):
                        await ws.send(json.dumps({
                            "type": "run.steer", "run_id": event.get("run_id"),
                            "inject": True, "lane": lane, "content": content,
                        }))

            conversation, _ = await _drive(
                server, content="long first run", conversation=None,
                workspace=workspace, on_event=on_event,
            )
            bodies = [json.dumps(request, ensure_ascii=False) for request in fake.main_requests()]
            assert any(step_text in body for body in bodies[1:]),                 "the next-step injection never reached the running loop"
            assert not any(turn_text in body for body in bodies),                 "a next-turn injection must not join the current run"

            await _drive(server, content="second run request",
                         conversation=conversation, workspace=workspace)
            bodies = [json.dumps(request, ensure_ascii=False) for request in fake.main_requests()]
            assert any(turn_text in body for body in bodies[2:]),                 "the queued next-turn injection never reached the next run"
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_cancel_mid_stream_rolls_back_partial_text(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    marker = "PARTIAL-CANCEL-MARKER"
    script = [Text((marker + " ") * 40, chunk_chars=4, delay_per_chunk=0.1)]
    with FakeLLMServer(script) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            cancelled = False

            async def on_event(ws, event: dict) -> None:
                nonlocal cancelled
                if event.get("event") == "message.delta" and not cancelled:
                    cancelled = True
                    await ws.send(json.dumps({
                        "type": "run.cancel", "run_id": event.get("run_id"),
                    }))

            conversation, events = await _drive(
                server, content="long answer please", conversation=None,
                workspace=workspace, on_event=on_event,
            )
            assert events[-1]["event"] == "run.cancelled"

            home = tmp_path / "atlas" / "engine"
            from atlas.engine.session_sync import read_session_messages

            rows = await asyncio.to_thread(read_session_messages, home, conversation)
            assistant_text = " ".join(
                str(row.get("content") or "") for row in rows
                if row.get("role") == "assistant"
            )
            assert marker not in assistant_text, \
                "cancelled partial text must be rolled back, not persisted"
        finally:
            await server.close()


@pytest.mark.asyncio
async def test_turn_pages_do_not_overlap_or_start_mid_turn(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    with FakeLLMServer([Text("first answer"), Text("second answer")]) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            conversation = await server.conversation()
            await _drive(server, content="first question", conversation=conversation,
                         workspace=workspace)
            await _drive(server, content="second question", conversation=conversation,
                         workspace=workspace)

            from atlas.agent.session_queries import read_turn_page

            home = tmp_path / "atlas" / "engine"
            newest = await asyncio.to_thread(
                read_turn_page, home, conversation, limit_turns=1,
            )
            assert newest["has_more"] is True
            assert newest["messages"], "the newest page must contain the last turn"
            assert newest["messages"][0]["role"] == "user", "a page must start at a turn"
            older = await asyncio.to_thread(
                read_turn_page, home, conversation, limit_turns=1,
                before_id=newest["next_before_id"],
            )
            older_ids = {row["id"] for row in older["messages"]}
            newest_ids = {row["id"] for row in newest["messages"]}
            assert older_ids and not (older_ids & newest_ids), "pages overlap"
            assert older["messages"][0]["role"] == "user"
            assert any("first question" in str(row.get("content") or "")
                       for row in older["messages"])
            assert any("second question" in str(row.get("content") or "")
                       for row in newest["messages"])
        finally:
            await server.close()
