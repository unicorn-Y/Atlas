import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.agent.side_question import snapshot_messages
from atlas.agent.side_question import side_question_lease
from atlas.api.app_services import AppServices
from atlas.api.side_question_router import router
from atlas.engine.session_sync import _open_db, append_session_message, read_session_all_messages
from atlas.memory import MemoryStore
from atlas.models import ModelManager
from atlas.config import DATA_ROOT


@pytest.mark.unit
def test_snapshot_is_detached_and_side_question_lease_is_independent():
    async def scenario():
        original = [{"role": "user", "content": "private", "event": "keep out"}]
        snap = snapshot_messages(original)
        original[0]["content"] = "changed"
        assert snap == [{"role": "user", "content": "private"}]
        order = []
        waiter_ready = asyncio.Event()
        async with side_question_lease("conversation-1"):
            order.append("first")
            waiter = asyncio.create_task(acquire_second(order, waiter_ready))
            await waiter_ready.wait()
            assert order == ["first"]
        await waiter
        assert order == ["first", "second"]
    async def acquire_second(order, ready):
        ready.set()
        async with side_question_lease("conversation-1"):
            order.append("second")
    asyncio.run(scenario())


@pytest.mark.unit
def test_side_question_testclient_reads_snapshot_without_transcript_or_event_writes():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("content-length", "0")); self.rfile.read(size)
            payload = {"choices": [{"delta": {"content": "detached answer"},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 8, "completion_tokens": 3}}
            raw = b"data: " + json.dumps(payload).encode() + b"\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def log_message(self, *_args): pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    async def setup():
        memory = MemoryStore(); await memory.init(); cid = await memory.create_conversation("side-question")
        return memory, cid
    memory, cid = asyncio.run(setup())
    try:
        append_session_message(DATA_ROOT / "engine", cid, "user", "original transcript")
        before = read_session_all_messages(DATA_ROOT / "engine", cid)
        with _open_db(DATA_ROOT / "engine") as db:
            events = db.list_session_events(cid)
        manager = ModelManager(); manager.add_model({"id":"side-local","name":"side","provider":"openai","atlas_provider":"openai","litellm_model":"openai/side-local","base_url":f"http://127.0.0.1:{server.server_port}/v1","api_mode":"openai","custom":True})
        app = FastAPI(); app.state.services = AppServices(memory=memory, model_mgr=manager); app.include_router(router)
        with TestClient(app) as client:
            response = client.post(f"/api/conversations/{cid}/side-question", json={"question":"What happened?","model":"side-local"}, headers={"origin":"http://localhost:5173"})
        assert response.status_code == 200, response.text
        assert response.json()["answer"] == "detached answer"
        assert read_session_all_messages(DATA_ROOT / "engine", cid) == before
        with _open_db(DATA_ROOT / "engine") as db:
            assert db.list_session_events(cid) == events
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)
        asyncio.run(memory.close())
