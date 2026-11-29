"""The context-composition preview is a production caller of ContextAssembler."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.context_assembly import SectionKind

pytestmark = pytest.mark.asyncio


class _Memory:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace

    async def get_conversation(self, conversation_id: str):
        return {"id": conversation_id, "workspace": self.workspace}


async def test_preview_endpoint_assembles_context_sections(monkeypatch, tmp_path) -> None:
    from atlas.api import conversations_router

    calls: dict[str, object] = {}

    class FakeRender:
        kind = SectionKind.INSTRUCTIONS
        label = "workspace-instructions"
        used_tokens = 12
        limit_tokens = 100
        truncated = False
        dropped = ("skip.md: budget",)

    class FakeResult:
        used_tokens = 12
        truncated = False
        sections = (FakeRender(),)

    class FakeAssembler:
        def __init__(self, root, *, budget=None, **kwargs):
            calls["root"] = root
            calls["budget"] = budget

        def assemble(self, **kwargs):
            calls["assemble"] = kwargs
            return FakeResult()

    monkeypatch.setattr("atlas.context_assembly.ContextAssembler", FakeAssembler)
    monkeypatch.setattr("atlas.engine.session_sync.read_session_messages", lambda *args, **kwargs: [])
    monkeypatch.setattr("atlas.agent.project_instructions.load_project_instructions", lambda *args, **kwargs: [])
    monkeypatch.setattr("atlas.engine.atlas_runtime._ATLAS_SOUL", "soul")

    services = SimpleNamespace(memory=_Memory(str(tmp_path)))
    response = await conversations_router.get_conversation_context_composition(
        services, "conv-context", model_window=10_000,
    )
    assert calls["root"] == str(tmp_path)
    assert calls["budget"].total_tokens == 16_000
    assert calls["assemble"]["system"] == "soul"
    assert response["conversationId"] == "conv-context"
    assert response["assembly"]["used_tokens"] == 12
    assert response["assembly"]["sections"][0]["kind"] == "instructions"
    assert response["assembly"]["sections"][0]["dropped"] == ["skip.md: budget"]