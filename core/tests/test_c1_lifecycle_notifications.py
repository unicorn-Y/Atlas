"""C1 lifecycle: durable process notifications reach the next real Atlas turn.

The provider is faked; the agent, kernel, notification inbox and event protocol
are the production objects (AgentOrchestrator -> AtlasKernel -> FakeLLMServer).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.config import AtlasConfig
from atlas.memory import MemoryStore
from atlas.tools.local_execution import LocalExecutionRuntime
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, write_atlas_home
from tests.test_engine_model_wiring import _ProviderKeyManager


def _empty_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools_for_llm.return_value = []
    mcp.list_tools.return_value = []
    mcp.tool_count = 0
    return mcp


@pytest.mark.asyncio
async def test_durable_process_notice_is_visible_to_next_atlas_turn(tmp_path, monkeypatch):
    from atlas.engine.notifications import consume_notifications, publish_notification

    with FakeLLMServer([Text("continued from notice")]) as fake:
        data_root = tmp_path / "atlas-data"
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
        monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
        monkeypatch.setattr("atlas.config._config", AtlasConfig({
            "tools": {"servers": {}, "auto_start": []},
            "agent": {"verify_before_stop": False},
            "memory": {"db_path": str(tmp_path / "store.db")},
        }))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        conversation_id = await memory.create_conversation()
        publish_notification(
            conversation_id, kind="process.completed",
            content="process exit=0; output says READY", source_id="exec-1:completion:1",
        )
        models = _ProviderKeyManager(fake.base_url, current="parent-model", rows=[{
            "id": "parent-model", "provider": "atlas-fixture",
            "atlas_provider": "atlas-fixture",
            "litellm_model": "openai/parent-model", "native_model": "parent-model",
            "max_output_tokens": 256, "context_window": 128000,
        }])
        local = LocalExecutionRuntime()
        agent = AgentOrchestrator(models, memory, mcp_client=_empty_mcp(), local_execution=local)
        try:
            events = [event async for event in agent.run(
                "Continue now that the process completed", conversation_id,
                workspace=str(tmp_path),
            )]
            remaining = await consume_notifications(conversation_id)
        finally:
            await local.shutdown()
            await memory.close()

        request = fake.main_requests()[0]
        assert any(
            "process exit=0; output says READY" in str(item.get("content"))
            for item in request["messages"] if item.get("role") == "system"
        )
        assert remaining == []
        assert any(event.get("type") == "done" for event in events)
