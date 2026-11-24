"""Real-process receipt: a team task executes through the running backend.

One ephemeral ``atlas.server`` subprocess with a loopback scripted model. The
team runner is installed by the app's own wiring (``install_team_event_emitter``
-> ``install_team_runner``), so this exercises the same path a desktop request
takes: REST -> coordinator -> native subagent run -> durable task result.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tests.fakes.fake_llm_provider import FakeLLMServer, Text
from tests.test_c1_websocket_acceptance import IsolatedBackend

pytestmark = pytest.mark.unit


async def _poll_completed(server: IsolatedBackend, team_id: str, task_id: str) -> dict:
    for _ in range(300):
        response = await server.http.get(f"/api/teams/{team_id}")
        assert response.status_code == 200, response.text
        snapshot = response.json()
        for task in snapshot["tasks"]:
            if task["task_id"] == task_id and task["status"] in {"completed", "failed"}:
                return task
        await asyncio.sleep(0.1)
    raise AssertionError("team task never reached a terminal status")


@pytest.mark.asyncio
async def test_team_dispatch_runs_real_subagent_and_delivers_board_message(tmp_path: Path) -> None:
    (tmp_path / "workspace").mkdir()
    script = [
        Text("first pass complete; waiting for guidance", chunk_chars=4, delay_per_chunk=0.12),
        Text("finished with the team update"),
    ]
    with FakeLLMServer(script) as fake:
        server = IsolatedBackend(tmp_path, fake)
        try:
            await server.ready()
            workspace = str(tmp_path / "workspace")

            created = await server.http.post("/api/teams", json={
                "name": "Receipt team",
                "goal": "prove real team execution",
                "workspace": workspace,
                "members": ["worker", "leader"],
            })
            assert created.status_code == 200, created.text
            team_id = created.json()["team_id"]

            task_response = await server.http.post(f"/api/teams/{team_id}/tasks", json={
                "title": "Write the receipt",
                "description": "Reply with a short confirmation",
                "task_id": "receipt-task",
            })
            assert task_response.status_code == 200, task_response.text

            accepted = await server.http.post(
                f"/api/teams/{team_id}/tasks/receipt-task/dispatch",
                json={"owner": "worker"},
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["status"] == "dispatched"

            # The child is mid-turn when the board message is posted. Delivery
            # goes through the live member mailbox and must reach the next
            # model request as a steer, not merely sit on the board.
            await asyncio.to_thread(fake.wait_for_requests, 1, 40.0)
            sent = await server.http.post(f"/api/teams/{team_id}/messages", json={
                "from_member": "leader",
                "to_member": "worker",
                "kind": "update",
                "body": "include the numbers",
            })
            assert sent.status_code == 200, sent.text

            task = await _poll_completed(server, team_id, "receipt-task")
            assert task["status"] == "completed", task
            summary = task["result"]["summary"]
            # The child's two turns are both captured; the steer produced the
            # second one.
            assert "first pass" in summary
            assert summary.endswith("finished with the team update")
            assert task["result"]["session_id"], "child session id must be recorded"
            assert task["result"]["status"] == "completed"

            # A real child conversation exists for the task.
            conversations = await server.http.get("/api/conversations", params={"limit": 50})
            assert conversations.status_code == 200
            ids = {row.get("id") for row in conversations.json()}
            assert task["result"]["session_id"] in ids

            # The running child received the board message before it finished.
            bodies = [json.dumps(request, ensure_ascii=False) for request in fake.main_requests()]
            assert len(bodies) >= 2, "the child did not take a second turn after the steer"
            assert any("include the numbers" in body for body in bodies[1:]), bodies[-1][:2000]

            final = await server.http.get(f"/api/teams/{team_id}")
            snapshot = final.json()
            assert snapshot["runner_wired"] is True
            assert snapshot["counts"]["completed"] == 1
        finally:
            await server.close()