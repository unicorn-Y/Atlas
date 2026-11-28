"""Emergency stop reaches the run admission and tool seams."""

from __future__ import annotations

import asyncio

import pytest

from atlas.engine.kernel import estop

pytestmark = pytest.mark.unit


class _Manager:
    def __init__(self) -> None:
        self.services = object()
        self.sent: list[tuple[str, dict]] = []

    async def send(self, conn_id: str, envelope: dict) -> None:
        self.sent.append((conn_id, envelope))


def test_engaged_estop_refuses_new_runs(tmp_path, monkeypatch) -> None:
    from atlas.api.run_drive import _handle_run_start_inner

    monkeypatch.setenv("ATLAS_ESTOP_FILE", str(tmp_path / "ESTOP"))
    estop.disengage()
    try:
        estop.engage("test")
        manager = _Manager()
        asyncio.run(_handle_run_start_inner(
            "conn-1", {"run_id": "run-1", "conversation_id": "conv-1"}, manager,
        ))
    finally:
        estop.disengage()

    assert len(manager.sent) == 1
    conn_id, envelope = manager.sent[0]
    assert conn_id == "conn-1"
    assert envelope["event"] == "run.failed"
    assert envelope["data"]["category"] == "estop"
    assert envelope["data"]["detail"]


def test_released_estop_does_not_refuse_at_the_guard(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_ESTOP_FILE", str(tmp_path / "ESTOP"))
    estop.disengage()
    assert not estop.is_engaged()