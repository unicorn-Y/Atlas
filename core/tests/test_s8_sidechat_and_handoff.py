from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import side_question_router
from atlas.api.app_services import AppServices
from atlas.api.message_quotes import build_annotation_block, normalize_annotations
from atlas.memory import MemoryStore


def test_annotation_ranges_are_validated_and_rendered_as_one_block() -> None:
    annotations = [
        {"message_id": "m1", "text": "first passage", "comment": "clarify", "start": 4, "end": 17},
        {"message_id": "m1", "text": "second passage", "comment": "", "start": 24, "end": 38},
        {"message_id": "m1", "text": "bad range", "comment": "x", "start": 5, "end": 2},
    ]
    normalized = normalize_annotations(annotations)
    assert len(normalized) == 2
    block = build_annotation_block(annotations)
    assert "批注 1" in block and "批注 2" in block
    assert "clarify" in block and "second passage" in block
    assert "bad range" not in block


def test_handoff_summary_is_bounded_and_mentions_target_task(monkeypatch) -> None:
    async def scenario() -> None:
        memory = MemoryStore()
        await memory.init()
        conversation_id = await memory.create_conversation("handoff source")
        monkeypatch.setattr(side_question_router, "read_session_all_messages", lambda *_: [
            {"role": "user", "content": "Need to migrate the index"},
            {"role": "assistant", "content": "The migration needs a rollback plan."},
        ])
        app = FastAPI()
        app.state.services = AppServices(memory=memory)
        app.include_router(side_question_router.router)
        try:
            with TestClient(app) as client:
                response = client.post(
                    f"/api/conversations/{conversation_id}/handoff-summary",
                    json={"target_task": "write migration", "max_chars": 500},
                    headers={"origin": "http://localhost:5173"},
                )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["target_task"] == "write migration"
            assert "rollback plan" in body["summary"]
            assert len(body["summary"]) <= 500
        finally:
            await memory.close()

    asyncio.run(scenario())
