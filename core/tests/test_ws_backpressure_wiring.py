"""Production wiring for the bounded WebSocket fan-out (HPACK-56).

``RuntimeManager.send`` used to await ``ws.send_json`` inline while holding the
run's ``event_lock``; a slow client therefore blocked persistence and every
other connection. These tests pin the opt-in contract:

* a manager that never calls ``enable_backpressure()`` keeps the old direct,
  synchronous send (unit tests and any caller asserting sends stay valid);
* once enabled, ``send`` only enqueues on the per-connection hub, the consumer
  task writes the socket, and ``disconnect`` detaches the queue;
* ``ATLAS_WS_BACKPRESSURE=0`` turns the queue off even when production asks;
* ``send_run`` still owns persistence while fanning the frame out.

The socket is an in-process double: no HTTP server is involved.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from atlas.api.runtime import RuntimeManager, RunState
from atlas.api.ws_backpressure import WSBackpressureHub

pytestmark = pytest.mark.unit


class _RecordingWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


def _frame(event: str = "message.delta", sequence: int = 1) -> dict[str, Any]:
    return {
        "type": "agent_event", "run_id": "run-1", "event_id": f"run-1:{sequence}",
        "sequence": sequence, "timestamp": "2026-11-27T00:00:00+00:00",
        "event": event, "data": {"content": f"chunk-{sequence}"},
    }


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition did not become true in time")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_send_stays_synchronous_until_backpressure_is_enabled() -> None:
    manager = RuntimeManager()
    ws = _RecordingWS()
    await manager.connect(ws, "conn-1")
    try:
        frame = _frame()
        await manager.send("conn-1", frame)
        # No queue, no consumer task: the socket was written before send returned.
        assert ws.sent == [frame]
        assert manager.backpressure_enabled is False
        assert manager.backpressure_hub is None
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_enabled_send_enqueues_and_disconnect_detaches() -> None:
    hub = WSBackpressureHub(max_queue=8, send_timeout=1.0)
    manager = RuntimeManager(backpressure_hub=hub)
    assert manager.enable_backpressure(hub) is True
    ws = _RecordingWS()
    await manager.connect(ws, "conn-1")
    try:
        frame = _frame()
        await manager.send("conn-1", frame)
        # enqueue never awaits the socket; the consumer task writes it later.
        assert ws.sent == []
        assert hub.active_connections == 1
        assert hub.queue_depth("conn-1") == 1
        await _wait_until(lambda: ws.sent == [frame])
        assert hub.queue_depth("conn-1") == 0
    finally:
        manager.disconnect("conn-1")
        await hub.aclose()
    assert hub.active_connections == 0


@pytest.mark.asyncio
async def test_feature_flag_zero_forces_the_direct_send_path(monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_WS_BACKPRESSURE", "0")
    hub = WSBackpressureHub(max_queue=8, send_timeout=1.0)
    manager = RuntimeManager(backpressure_hub=hub)
    assert manager.enable_backpressure(hub) is False
    assert manager.backpressure_enabled is False
    ws = _RecordingWS()
    await manager.connect(ws, "conn-1")
    try:
        frame = _frame()
        await manager.send("conn-1", frame)
        assert ws.sent == [frame]
        assert hub.active_connections == 0
    finally:
        manager.disconnect("conn-1")
        await hub.aclose()


@pytest.mark.asyncio
async def test_feature_flag_other_values_keep_the_queue_enabled(monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_WS_BACKPRESSURE", "1")
    hub = WSBackpressureHub(max_queue=8, send_timeout=1.0)
    manager = RuntimeManager(backpressure_hub=hub)
    try:
        assert manager.enable_backpressure() is True
        assert manager.backpressure_enabled is True
        assert manager.backpressure_hub is hub
    finally:
        manager.disable_backpressure()
        await hub.aclose()


@pytest.mark.asyncio
async def test_send_run_persists_and_enqueues_through_the_hub(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.sqlite3"
    hub = WSBackpressureHub(max_queue=8, send_timeout=1.0)
    manager = RuntimeManager(db_path, backpressure_hub=hub)
    await manager.init()
    assert manager.enable_backpressure(hub) is True
    ws = _RecordingWS()
    await manager.connect(ws, "conn-1")
    run = RunState("run-1", "conversation-1", "model-1")
    manager.runs[run.run_id] = run
    manager.conn_runs["conn-1"] = run.run_id
    envelope = run.next_envelope("run.started", {"status": "running"})
    try:
        await manager.send_run(run, envelope, fallback_conn_id="conn-1")
        # Persistence is send_run's job and happens before the queued socket write.
        assert run.persisted_sequence == envelope["sequence"]
        await _wait_until(lambda: ws.sent == [envelope])
    finally:
        manager.disconnect("conn-1")
        await hub.aclose()
        await manager.close()
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT status, sequence FROM runtime_runs WHERE run_id=?", (run.run_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == "running"
    assert row[1] == envelope["sequence"]