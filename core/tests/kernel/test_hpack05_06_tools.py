from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.engine.kernel.stuck import StuckDetector
from atlas.engine.kernel.tools import ToolScheduler


@pytest.mark.unit
def test_dispatch_cap_and_new_user_reset():
    detector = StuckDetector(max_tool_dispatches=2)
    assert detector.allow_tool_dispatch()
    assert detector.allow_tool_dispatch()
    assert not detector.allow_tool_dispatch()
    detector.observe_message("new instruction", role="user")
    assert detector.tool_dispatches == 0
    assert detector.allow_tool_dispatch()


@pytest.mark.unit
def test_duplicate_model_view_keeps_each_audit_receipt():
    detector = StuckDetector()
    original, receipt1 = detector.model_result_view("read_file", {"path": "a"}, "same output", "r1")
    duplicate, receipt2 = detector.model_result_view(
        "read_file", {"path": "a"}, "same output", "r2"
    )
    assert original == "same output" and receipt1 == {"duplicate": False, "receipt": "r1"}
    assert "Repeated read_file result" in duplicate
    assert receipt2 == {"duplicate": True, "receipt": "r2", "first_receipt": "r1"}
    multimodal = [
        {"type": "text", "text": "same output"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
    ]
    view, metadata = detector.model_result_view("read_file", {"path": "a"}, multimodal, "r3")
    assert view == multimodal
    assert metadata == {"duplicate": False, "receipt": "r3"}


@pytest.mark.unit
def test_real_testclient_dispatch_probe():
    detector = StuckDetector(max_tool_dispatches=2)
    calls = []

    async def dispatch(call_id, name, args):
        if not detector.allow_tool_dispatch():
            return {"content": "per-turn tool cap reached", "is_error": True, "outcome": "denied"}
        calls.append((call_id, name, args))
        return {"content": "stable result body"}

    scheduler = ToolScheduler(dispatch, allow=["read_file"])
    app = FastAPI()

    @app.post("/dispatch")
    def dispatch_route():
        results = asyncio.run(
            scheduler.run(
                [
                    {
                        "id": f"c{len(calls)}",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path":"a"}',
                        },
                    }
                ]
            )
        )
        result = results[0]
        receipt = result.receipt.as_dict()
        content, view = detector.model_result_view(
            result.name,
            {"path": "a"},
            result.output["content"],
            receipt,
        )
        return {"content": content, "receipt": receipt, "duplicate": view["duplicate"]}

    with TestClient(app) as client:
        first = client.post("/dispatch")
        second = client.post("/dispatch")
        third = client.post("/dispatch")
    assert first.json()["content"] == "stable result body"
    assert first.json()["duplicate"] is False
    assert "Repeated read_file result" in second.json()["content"]
    assert second.json()["duplicate"] is True
    assert second.json()["receipt"]["state"] == "completed"
    assert third.json()["receipt"]["state"] == "denied"
    assert len(calls) == 2
