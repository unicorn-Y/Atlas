"""Real-process receipt: the model can call ``session_list`` through the kernel.

One ephemeral backend subprocess with a scripted loopback model. The first turn
issues ``session_list``; the second turn must receive a tool result that carries
the calling conversation, proving both the advertised schema and the kernel
dispatch branch (not just the unit-level handler).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.test_c1_websocket_acceptance import IsolatedBackend

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_session_list_tool_round_trip_in_real_backend(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    workspace = tmp_path / "workspace"
    with FakeLLMServer([ToolCall("session_list", {"limit": 5}), Text("listed")]) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            conversation, _ = await server.run("list my sessions", workspace=workspace)

            first = fake.main_requests()[0]
            names = [tool["function"]["name"] for tool in first.get("tools") or []]
            assert "session_list" in names, "the tool schema never reached the model"

            tool_results = [
                message for request in fake.main_requests()
                for message in request["messages"] if message.get("role") == "tool"
            ]
            assert tool_results, "the tool call produced no result"
            contents = [str(message.get("content") or "") for message in tool_results]
            assert any('"sessions"' in content for content in contents), contents
            assert any(conversation in content for content in contents), \
                "the calling conversation must be listable"
            assert any("<untrusted_session_snapshot>" in content for content in contents)
        finally:
            await server.close()