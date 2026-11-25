import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from atlas.agent.moa import run_moa
from atlas.models import ModelManager


@pytest.mark.unit
def test_moa_routes_each_stage_through_native_router_and_returns_structured_trace():
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers.get("content-length", "0"))
            body = json.loads(self.rfile.read(size))
            requests.append(body)
            payload = {"choices": [{"delta": {"content": f"answer-{len(requests)}"},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 13, "completion_tokens": 7}}
            raw = b"data: " + json.dumps(payload).encode() + b"\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def log_message(self, *_args): pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manager = ModelManager()
        route = f"http://127.0.0.1:{server.server_port}/v1"
        for model_id in ("proposal-local", "review-local", "synthesis-local"):
            manager.add_model({"id": model_id, "name": model_id, "provider": "openai",
                               "atlas_provider": "openai", "litellm_model": f"openai/{model_id}",
                               "base_url": route, "api_mode": "openai", "custom": True})
        result = asyncio.run(run_moa(manager.model_router, "question", ["proposal-local"],
                                     ["review-local"], "synthesis-local"))
        assert [row["stage"] for row in result["trace"]["stages"]] == ["proposal", "review", "synthesis"]
        assert result["answer"] == "answer-3"
        assert [row["model"] for row in requests] == ["proposal-local", "review-local", "synthesis-local"]
        assert result["usage"]["totals"]["input_tokens"] == 39
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)



@pytest.mark.unit
def test_moa_cancel_aborts_a_live_provider_stream_before_next_stage():
    started = threading.Event()
    closed = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            requests.append(body["model"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"proposal"}}]}\n\n')
            self.wfile.flush()
            started.set()
            self.connection.settimeout(3)
            try:
                if self.connection.recv(1) == b"":
                    closed.set()
            except (socket.timeout, ConnectionResetError):
                pass

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manager = ModelManager()
        for model in ("cancel-proposal", "cancel-synthesis"):
            manager.add_model({"id": model, "name": model, "provider": "openai",
                               "atlas_provider": "openai", "litellm_model": f"openai/{model}",
                               "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                               "api_mode": "openai", "custom": True})

        async def exercise():
            cancelled = asyncio.Event()
            task = asyncio.create_task(run_moa(
                manager.model_router, "question", ["cancel-proposal"], [],
                "cancel-synthesis", cancelled=cancelled,
            ))
            assert await asyncio.to_thread(started.wait, 2)
            cancelled.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            assert await asyncio.to_thread(closed.wait, 2)

        asyncio.run(exercise())
        assert requests == ["cancel-proposal"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
