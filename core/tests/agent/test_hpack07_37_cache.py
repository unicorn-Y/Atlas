import asyncio
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atlas.agent.prompt_cache_lifecycle import (
    CacheClock,
    PromptCacheLifecycle,
    RouteLearner,
    context_generation,
    lifecycle_for,
)
from atlas.models import ModelManager


pytestmark = pytest.mark.unit


def test_cache_clock_route_and_generation_invalidate():
    now = [10.0]
    clock = CacheClock(clock=lambda: now[0], ttl=5)
    route = clock.route_key("OpenAI", "HTTP://localhost:8000/v1/", "model-a")
    clock.record("s", route, 1)
    assert clock.window("s", route, 1) is not None
    assert clock.window("s", route, 2) is None
    clock.record("s", route, 1)
    now[0] = 15.0
    assert clock.idle_edge("s", route, 1)
    assert CacheClock.route_key("p", "https://HOST/Path", "m")[1].endswith("/Path")
    assert context_generation([{"role": "user", "_row_id": 50}]) == 0
    assert context_generation([{"role": "user", "_row_id": 51, "_compressed_summary": True}]) == 51


def test_cold_miss_is_never_warmed_but_used_near_expiry_is_eligible():
    route = ("local", "http://localhost", "m")
    learner = RouteLearner()
    learner.observe(route, success=True)
    now = [10.0]
    clock = CacheClock(clock=lambda: now[0], ttl=30)
    lifecycle = PromptCacheLifecycle(clock, learner, warm_lead_seconds=10)
    assert not lifecycle.should_warm("s", route, 0)
    clock.record("s", route, 0)
    assert not lifecycle.should_warm("s", route, 0)
    now[0] = 31.0
    assert lifecycle.should_warm("s", route, 0)


def test_router_warm_abort_joins_real_blocked_http_worker():
    started = threading.Event()
    finished = threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"choices":[]}\n\n')
            self.wfile.flush()
            started.set()
            self.connection.settimeout(3)
            try:
                if self.connection.recv(1) == b"":
                    finished.set()
            except ConnectionResetError:
                finished.set()
            except socket.timeout:
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        manager = ModelManager()
        manager.add_model(
            {
                "id": "cache-local",
                "name": "cache-local",
                "provider": "openai",
                "atlas_provider": "openai",
                "litellm_model": "openai/cache-local",
                "api_mode": "openai",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "custom": True,
            },
            persist=False,
        )
        now = [10.0]
        clock = CacheClock(clock=lambda: now[0], ttl=30)
        lifecycle = PromptCacheLifecycle(clock, warm_lead_seconds=5)

        async def exercise():
            assert lifecycle_for(".") is lifecycle_for(".")
            assert lifecycle_for("atlas") is not lifecycle_for(".")
            router = manager.model_router
            route = await router.resolve("cache-local", "conversation")
            witness = await lifecycle.activate("s", route, 4)
            messages = [{"role": "user", "content": "warm"}]
            assert not await lifecycle.warm_with_router(witness, route, router, messages)
            lifecycle.observe_completion(
                witness, {"prompt_tokens": 20, "prompt_tokens_details": {"cached_tokens": 10}}
            )
            now[0] = 39.0
            warm_task = asyncio.create_task(
                lifecycle.warm_with_router(witness, route, router, messages)
            )
            assert await asyncio.to_thread(started.wait, 2)
            replacement = await asyncio.wait_for(lifecycle.activate("s", route, 5), timeout=4)
            assert replacement is not witness
            assert not await warm_task
            assert not lifecycle._runs
            lifecycle.observe_completion(witness, {"cache_read_input_tokens": 10})
            assert clock.window("s", replacement.route, replacement.generation) is None

        asyncio.run(exercise())
        assert finished.wait(1)
        assert len(requests) == 1
        assert requests[0]["max_tokens"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
