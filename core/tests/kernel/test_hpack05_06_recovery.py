from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.engine.kernel.recovery_policy import (
    ContinuationDeduper,
    TruncationKind,
    block_length_truncated_tool_calls,
    classify_truncation,
    collapse_continuation_trail,
    final_recovery_delay,
    recovery_ladder_eligible,
    recovery_wait_seconds,
)
from atlas.engine.kernel.model_call import complete_stream
from atlas.models import ModelManager
from atlas.models.router import ModelRouter


@pytest.mark.unit
def test_length_truncation_four_way_classification_and_caps():
    assert (
        classify_truncation(
            finish_reason="length", content="<think>hmm</think>", has_tool_calls=False
        ).kind
        is TruncationKind.THINKING_EXHAUSTED
    )
    assert (
        classify_truncation(
            finish_reason="length", content="", reasoning="private thoughts", has_tool_calls=False
        ).kind
        is TruncationKind.THINKING_EXHAUSTED
    )
    assert (
        classify_truncation(
            finish_reason="length",
            content="part",
            has_tool_calls=False,
            prompt_tokens=9901,
            context_tokens=10000,
        ).kind
        is TruncationKind.WINDOW_FULL
    )
    assert (
        classify_truncation(finish_reason="length", content="part", has_tool_calls=False).kind
        is TruncationKind.CONTINUE_TEXT
    )
    decision = classify_truncation(
        finish_reason="length",
        content=None,
        has_tool_calls=True,
        requested_cap=4096,
        tool_retry_count=0,
        model_output_limit=8192,
    )
    assert decision.kind is TruncationKind.RETRY_TOOL_CALL
    assert decision.boosted_output_cap == 8192
    assert (
        classify_truncation(
            finish_reason="length", content="part", has_tool_calls=False, continuation_count=4
        ).reason
        == "text_continuation_limit"
    )


@pytest.mark.unit
def test_recovery_ladder_is_bounded_transient_and_pre_delivery_only():
    assert recovery_ladder_eligible(
        enabled_cycles=5,
        transient=True,
        delivered_text="",
        fallback_exhausted=True,
        retries_exhausted=True,
    )
    assert not recovery_ladder_eligible(
        enabled_cycles=5,
        transient=True,
        delivered_text="hello",
        fallback_exhausted=True,
        retries_exhausted=True,
    )
    assert recovery_wait_seconds(1) == 15
    assert recovery_wait_seconds(5) == 60
    assert recovery_wait_seconds(2, 250) == 120
    budget = {"cycles": 5, "used": 0, "transient": True, "delivered_text": "", "attempts_left": 1}
    assert final_recovery_delay(**budget, wait_left=14, retry_after=None) is None
    assert final_recovery_delay(**budget, wait_left=15, retry_after=None) == 15


@pytest.mark.unit
def test_real_testclient_reaches_recovery_policy():
    app = FastAPI()

    @app.get("/recovery")
    def decide():
        return {
            "kind": classify_truncation(
                finish_reason="length", content="x", has_tool_calls=False
            ).kind.value
        }

    with TestClient(app) as client:
        response = client.get("/recovery")
    assert response.status_code == 200
    assert response.json() == {"kind": "continue_text"}


@pytest.mark.unit
def test_collapse_continuation_trail_and_duplicate_suffix():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "answer", "_length_continuation_fragment": True},
        {"role": "user", "content": "continue", "_length_continuation_nudge": True},
        {"role": "assistant", "content": "answer", "_length_continuation_fragment": True},
    ]
    assert collapse_continuation_trail(messages, 1) == "answer"
    assert messages[-1]["content"] == "answer"
    assert len(messages) == 2


@pytest.mark.unit
def test_truncated_repairable_tool_json_fails_closed_and_overlap_is_suppressed():
    calls = [{"id": "c1", "name": "write_file", "args": {"path": "a", "content": "x"}}]
    blocked = block_length_truncated_tool_calls(calls, "length")
    assert blocked[0]["truncated"] is True
    assert "not run" in blocked[0]["arg_error"]
    assert blocked[0]["arg_diag"]["arguments_present"] is True
    deduper = ContinuationDeduper("The answer continues")
    assert deduper.feed("continues with additional detail") == " with additional detail"
    suffix = "prefix " + "unique words " * 10 + "distinct final tail"
    repeated = suffix[-120:]
    split = ContinuationDeduper(suffix)
    assert split.feed(repeated[:55]) == ""
    assert split.feed(repeated[55:] + " done", final=True) == " done"
    assert split.feed(" done") == " done"
    short_boundary = ContinuationDeduper("ends on x")
    assert short_boundary.feed("x begins the continuation") == " begins the continuation"
    long_prior = "".join(chr(0x1000 + index) for index in range(33000))
    long_deduper = ContinuationDeduper(long_prior)
    assert long_deduper.feed(long_prior + " new", final=True) == " new"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_loopback_sse_router_classifies_disconnect_and_cancel_blocks_replay():
    body = b'data: {"choices":[{"delta":{"content":"partial answer"}}]}\n\n'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    cancel = asyncio.Event()
    delivered = []
    attempts = []

    async def on_attempt(event):
        attempts.append(event)
        cancel.set()

    try:
        manager = ModelManager()
        manager.add_model(
            {
                "id": "hpack05-loopback",
                "name": "HPACK loopback",
                "provider": "openai",
                "atlas_provider": "openai",
                "litellm_model": "openai/hpack05-loopback",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "api_mode": "openai",
            },
            persist=False,
        )
        agent = SimpleNamespace(_model_router=ModelRouter(manager), source="foreground")
        with pytest.raises(asyncio.CancelledError):
            await complete_stream(
                agent,
                "hpack05-loopback",
                [{"role": "user", "content": "hello"}],
                [],
                max_retries=1,
                cancel_event=cancel,
                on_text=lambda delta: delivered.append(delta),
                on_attempt=on_attempt,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert "".join(delivered) == "partial answer"
    assert attempts[0]["category"] == "connection"
    assert (
        recovery_ladder_eligible(
            enabled_cycles=3,
            transient=True,
            delivered_text="".join(delivered),
            fallback_exhausted=True,
            retries_exhausted=True,
        )
        is False
    )
