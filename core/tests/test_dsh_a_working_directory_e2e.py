"""Real-process receipt: per-session cwd survives runs and recovers safely.

Run 1 changes the directory with the ``working_directory`` tool; the durable
session row must carry it. Run 2 starts from it (visible in the volatile system
context). Run 3 starts after the directory vanished and must fall back to the
workspace root with a recovery notice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.test_c1_websocket_acceptance import IsolatedBackend

pytestmark = pytest.mark.unit


def _session_cwd(home: Path, session_id: str) -> str:
    from atlas.engine.working_directory import read_session_cwd

    return read_session_cwd(session_id, home=home)


def _json_path(path: Path) -> str:
    """Paths are JSON-encoded inside the turn context; compare the encoded form."""
    return json.dumps(str(path.resolve()))[1:-1]


def _current_turn_context(request: dict) -> str:
    """The volatile cwd lives in this turn's context block on the user message."""
    messages = request.get("messages") or []
    return str(messages[-1].get("content") or "") if messages else ""


@pytest.mark.asyncio
async def test_working_directory_persists_resumes_and_recovers(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sub = workspace / "sub"
    sub.mkdir()
    script = [
        ToolCall("working_directory", {"cd": "sub"}), Text("moved"),
        Text("second run"),
        ToolCall("working_directory", {}), Text("third run"),
    ]
    with FakeLLMServer(script) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            conversation, first_events = await server.run(
                "go into sub", workspace=workspace,
            )
            assert any(event.get("event") == "run.completed" for event in first_events)

            home = tmp_path / "atlas" / "engine"
            assert Path(_session_cwd(home, conversation)) == sub.resolve(), \
                "the per-session cwd was not committed"

            await server.run("continue", conversation=conversation, workspace=workspace)
            second_turn = _current_turn_context(fake.main_requests()[2])
            assert _json_path(sub) in second_turn, \
                "the next run did not resume in the committed directory"

            # The directory disappears between runs: the run must fall back to
            # the workspace root and say so.
            import shutil

            shutil.rmtree(sub)
            _, third_events = await server.run(
                "after deletion", conversation=conversation, workspace=workspace,
            )
            assert any(event.get("event") == "run.recovery.notice" for event in third_events), \
                "a vanished committed directory must be announced"
            # The effective directory of run 3 is reported by the tool itself.
            tool_results = [
                str(message.get("content") or "")
                for request in fake.main_requests()
                for message in request.get("messages") or [] if message.get("role") == "tool"
            ]
            reported = [content for content in tool_results if '"cwd"' in content]
            assert reported, "working_directory returned no cwd"
            assert _json_path(workspace) in reported[-1], reported[-1]
            assert _json_path(sub) not in reported[-1], reported[-1]

            # The recovery is committed: the next run starts at the root
            # without repeating the notice.
            assert Path(_session_cwd(home, conversation)) == workspace.resolve()
        finally:
            await server.close()