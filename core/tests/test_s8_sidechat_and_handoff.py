from __future__ import annotations

import asyncio
from types import SimpleNamespace

from atlas.api.app_services import AppServices
from atlas.api.conversations_router import create_handoff_summary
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


def test_handoff_summary_uses_the_production_transcript_and_model(monkeypatch) -> None:
    async def scenario() -> None:
        memory = MemoryStore()
        await memory.init()
        conversation_id = await memory.create_conversation("handoff source")

        def rows(*_args, **_kwargs):
            return [
                {"id": "m1", "role": "user", "content": "Need to migrate the index"},
                {"id": "m2", "role": "assistant",
                 "content": "The migration needs a rollback plan."},
            ]

        monkeypatch.setattr("atlas.engine.session_sync.read_session_messages", rows)

        class Router:
            async def resolve(self, model, purpose):
                return SimpleNamespace(model=model, purpose=purpose)

            async def complete(self, route, *, messages, max_tokens, temperature, timeout):
                assert any("rollback plan" in str(item.get("content", "")) for item in messages)
                return SimpleNamespace(text="## 交接\n- 需要 rollback plan。")

        class ModelManager:
            current_model = "fake-model"
            model_router = Router()

        try:
            body = await create_handoff_summary(
                AppServices(memory=memory, model_mgr=ModelManager()),
                conversation_id,
            )
            assert body["model"] == "fake-model"
            assert "rollback plan" in body["text"]
        finally:
            await memory.close()

    asyncio.run(scenario())
