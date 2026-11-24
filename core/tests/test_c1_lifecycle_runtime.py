"""C1 lifecycle: the real AgentOrchestrator -> AtlasKernel -> provider chain.

Only the provider is faked (loopback OpenAI-compatible server). Every model
manager double exposes the live router surface the kernel resolves through, so
the assertions are on the bytes that actually reach the provider and on the
events the production run path yields.
"""

from __future__ import annotations

import asyncio
import base64
import struct
import zlib
from types import MethodType
from unittest.mock import MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.config import AtlasConfig
from atlas.memory import MemoryStore
from atlas.tools.local_execution import LocalExecutionRuntime
from tests.fakes.fake_llm_provider import (
    Error,
    FakeLLMServer,
    StallMidStream,
    Text,
    write_atlas_home,
)
from tests.test_engine_model_wiring import _ProviderKeyManager


def _tiny_png_data_url():
    def chunk(kind, data):
        body = kind + data
        return (
            struct.pack(">I", len(data)) + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    png += chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _row(model_id: str, **overrides) -> dict:
    row = {
        "id": model_id, "provider": "atlas-fixture", "atlas_provider": "atlas-fixture",
        "litellm_model": f"openai/{model_id}", "native_model": model_id,
        "max_output_tokens": 256, "context_window": 128000,
    }
    row.update(overrides)
    return row


def _models(fake, rows, current="parent-model"):
    return _ProviderKeyManager(fake.base_url, current=current, rows=rows)


def _isolate_config(tmp_path, monkeypatch, **extra):
    data_root = tmp_path / "atlas-data"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    config = {
        "tools": {"servers": {}, "auto_start": []},
        "agent": {"verify_before_stop": False},
        "memory": {"db_path": str(tmp_path / "store.db")},
        **extra,
    }
    monkeypatch.setattr("atlas.config._config", AtlasConfig(config))
    return data_root


def _empty_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools_for_llm.return_value = []
    mcp.list_tools.return_value = []
    mcp.tool_count = 0
    return mcp


async def _orchestrator(models, memory):
    local = LocalExecutionRuntime()
    agent = AgentOrchestrator(models, memory, mcp_client=_empty_mcp(), local_execution=local)
    return agent, local


def _done(events):
    return next((event for event in events if event.get("type") == "done"), None)


@pytest.mark.asyncio
async def test_parallel_runs_keep_model_snapshots_without_changing_selection(tmp_path, monkeypatch):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer(default_text="model response") as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _models(fake, [_row("parent-model"), _row("worker-model")])
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local = await _orchestrator(models, memory)
        try:
            async def run(model_id, conversation_id):
                return [event async for event in agent.run(
                    "identify the selected model", conversation_id,
                    model=model_id, workspace=str(tmp_path),
                )]

            results = await asyncio.gather(
                run("parent-model", "parent-turn"), run("worker-model", "worker-turn"),
            )
        finally:
            await local.shutdown()
            await memory.close()

        for events in results:
            assert _done(events)
        # The wire model is the bare router id; the openai/ prefix is a routing
        # hint that strict OpenAI-compatible resellers reject.
        assert {request["model"] for request in fake.main_requests()} == {
            "parent-model", "worker-model",
        }
        assert models.current_model == "parent-model"


@pytest.mark.asyncio
async def test_worker_done_event_reports_requested_model_without_mutating_selection(
    tmp_path, monkeypatch,
):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([Text("worker completed")]) as fake:
        data_root = tmp_path / "atlas-data"
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _models(fake, [_row("parent-model"), _row("worker-model")])
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        conversation_id = await memory.create_conversation()
        agent, local = await _orchestrator(models, memory)
        try:
            events = [event async for event in agent.run(
                "complete on the worker model", conversation_id,
                model="worker-model", workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        assert fake.main_requests()[0]["model"] == "worker-model"
        done = _done(events)
        assert done is not None and done["model"] == "worker-model"
        assert models.current_model == "parent-model"


@pytest.mark.asyncio
async def test_durable_process_notice_is_visible_to_next_atlas_turn(tmp_path, monkeypatch):
    from atlas.engine.notifications import consume_notifications, publish_notification

    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([Text("continued from notice")]) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        conversation_id = await memory.create_conversation()
        publish_notification(
            conversation_id, kind="process.completed",
            content="process exit=0; output says READY", source_id="exec-1:completion:1",
        )
        models = _models(fake, [_row("parent-model")])
        agent, local = await _orchestrator(models, memory)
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
        assert _done(events)


@pytest.mark.asyncio
async def test_real_atlas_request_includes_transient_image_content(tmp_path, monkeypatch):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([Text("image received")]) as fake:
        data_root = tmp_path / "atlas-data"
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        model_rows = [_row("parent-model", capabilities={"supports_vision": True})]
        models = _models(fake, model_rows)
        memory = MemoryStore(db_path=tmp_path / "atlas-memory.sqlite3")
        await memory.init()
        conversation_id = await memory.create_conversation()
        agent, local = await _orchestrator(models, memory)
        try:
            events = [event async for event in agent.run(
                "What is in this image?", conversation_id,
                workspace=str(tmp_path), image_attachments=[_tiny_png_data_url()],
            )]
        finally:
            await local.shutdown()
            await memory.close()

        user_message = next((
            item for request in fake.main_requests() for item in request["messages"]
            if item["role"] == "user" and isinstance(item.get("content"), list)
        ), None)
        assert user_message is not None, {"requests": fake.main_requests()}
        assert any(
            item.get("type") == "text" and "What is in this image?" in str(item.get("text"))
            for item in user_message["content"]
        )
        assert user_message["content"][-1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert _done(events)


@pytest.mark.asyncio
async def test_real_sdk_stream_timeout_retries_through_fake_http_service(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    monkeypatch.setenv("ATLAS_MODEL_FIRST_CHUNK_TIMEOUT", "0.2")
    monkeypatch.setenv("ATLAS_MODEL_STREAM_IDLE_TIMEOUT", "0.2")
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer(
        [StallMidStream(seconds=1.0)], default_text="recovered after timeout",
    ) as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _models(fake, [_row("parent-model")])
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local = await _orchestrator(models, memory)
        try:
            events = [event async for event in agent.run(
                "complete after transport timeout", "timeout-turn",
                model="parent-model", workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        assert len(fake.main_requests()) >= 2
        chunks = "".join(
            str(event.get("content") or "") for event in events if event.get("type") == "chunk"
        )
        assert chunks.endswith("recovered after timeout")
        assert _done(events)


@pytest.mark.asyncio
async def test_provider_context_overflow_recovers_and_continues(tmp_path, monkeypatch):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([
        Error(400, "maximum context length is 64 tokens; request had 1024 tokens"),
        Text("continued after provider overflow"),
    ]) as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url, context_length=512)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _models(fake, [_row("parent-model")])
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local = await _orchestrator(models, memory)

        # The provider-overflow recovery hook is host-owned
        # (``compact_for_context_overflow``); AgentOrchestrator currently has no
        # implementation of it, so this test pins the kernel contract with the
        # hook a host wiring supplies: the retry must carry the compacted history.
        async def compact_for_context_overflow(self):
            return [{"role": "user", "content": "continue the task (compacted)"}]

        agent.compact_for_context_overflow = MethodType(compact_for_context_overflow, agent)
        try:
            events = [event async for event in agent.run(
                "continue the task", "overflow-turn",
                model="parent-model", workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        assert len(fake.main_requests()) >= 2
        assert fake.main_requests()[-1]["messages"][-1]["content"] == (
            "continue the task (compacted)"
        )
        chunks = "".join(
            str(event.get("content") or "") for event in events if event.get("type") == "chunk"
        )
        assert chunks == "continued after provider overflow"
        assert _done(events)


@pytest.mark.asyncio
async def test_fallback_request_uses_configured_model_identity(tmp_path, monkeypatch):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([
        Error(404, "model not found on this endpoint"),
        Text("fallback model response"),
    ]) as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _models(fake, [
            _row("parent-model", fallback=["fallback-model"]),
            _row("fallback-model"),
        ])
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local = await _orchestrator(models, memory)
        try:
            events = [event async for event in agent.run(
                "continue on fallback", "fallback-turn",
                model="parent-model", workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        assert [request["model"] for request in fake.main_requests()[:2]] == [
            "parent-model", "fallback-model",
        ]
        chunks = "".join(
            str(event.get("content") or "") for event in events if event.get("type") == "chunk"
        )
        assert chunks == "fallback model response"
        assert _done(events)
