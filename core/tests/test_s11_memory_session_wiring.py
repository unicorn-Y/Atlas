from __future__ import annotations

import pytest

from atlas.agent import run_phases


@pytest.mark.unit
async def test_memory_recall_paths_receive_current_conversation_session(monkeypatch):
    calls: list[tuple[str, str | None]] = []

    class Library:
        def recall(self, message: str, *, session_id: str | None = None):
            calls.append(("full", session_id))
            return {"system_block": "", "relevant": "", "refs": []}

        def recall_resident(self, *, session_id: str | None = None):
            calls.append(("resident", session_id))
            return {"system_block": "", "relevant": "", "refs": []}

    monkeypatch.setattr("atlas.memory.library.get_library", lambda: Library())
    monkeypatch.setattr(run_phases, "_loaded_bundle_memory", lambda _library: {"text": "", "refs": []})

    await run_phases._merge_library_recall({}, "hello", session_id="conversation-17")
    await run_phases._merge_library_recall_resident({}, session_id="conversation-17")

    assert calls == [("full", "conversation-17"), ("resident", "conversation-17")]
