"""HPACK-56: OpenAI-compatible /v1 routes, durable replay and turn boundaries.

The tests drive a real FastAPI app through a real ``TestClient`` (real HTTP
round trips inside the ASGI transport), a real SQLite store in ``tmp_path`` and
real SSE bytes. Only the runner behind the injectable seam is a test double.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.openai_compat_router import (
    MAX_STORED_RESPONSES,
    OpenAICompatStore,
    create_openai_compat_router,
)

pytestmark = pytest.mark.unit

CHAT_BODY = {
    "model": "atlas-test",
    "messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ],
}


def _sse_payloads(text: str) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if not line.startswith("data: "):
                continue
            raw = line[len("data: "):]
            if raw == "[DONE]":
                continue
            payloads.append(json.loads(raw))
    return payloads


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in text.split("\n\n"):
        event_name = ""
        data: dict[str, Any] | None = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if data is not None:
            events.append((event_name, data))
    return events


class FakeRunner:
    """Async-generator runner; records every request and its turn anchor."""

    def __init__(self, chunks: tuple[str, ...] = ("Hello", " world"), *,
                 fail: bool = False, awaitable: bool = False) -> None:
        self.chunks = chunks
        self.fail = fail
        self.awaitable = awaitable
        self.calls: list[tuple[dict[str, Any], int]] = []

    def __call__(self, request: dict[str, Any], turn_start_index: int):
        self.calls.append((request, turn_start_index))
        if self.fail:
            async def explode():
                raise RuntimeError("model exploded")
                yield ""  # pragma: no cover - keeps this an async generator
            return explode()
        if self.awaitable:
            async def one_shot() -> str:
                return "".join(self.chunks)
            return one_shot()

        async def stream() -> AsyncIterator[str]:
            for chunk in self.chunks:
                yield chunk

        return stream()


def _client(store: OpenAICompatStore, runner=None) -> TestClient:
    app = FastAPI()
    app.include_router(create_openai_compat_router(store=store, runner=runner))
    return TestClient(app)


@pytest.fixture
def store(tmp_path) -> OpenAICompatStore:
    instance = OpenAICompatStore(tmp_path / "openai_compat.sqlite")
    yield instance
    instance.close()


def test_chat_completions_non_stream_and_stream(store: OpenAICompatStore) -> None:
    runner = FakeRunner()
    with _client(store, runner) as client:
        response = client.post("/v1/chat/completions", json=CHAT_BODY)
        assert response.status_code == 200
        body = response.json()
        assert body["object"] == "chat.completion"
        assert body["id"].startswith("chatcmpl-")
        assert body["choices"][0]["message"]["content"] == "Hello world"
        assert body["choices"][0]["finish_reason"] == "stop"
        request, turn_start = runner.calls[0]
        assert turn_start == 1  # the last user row, not the system row
        assert request["turn_start_index"] == 1
        assert request["input"] == "hi"
        assert request["messages"] == CHAT_BODY["messages"]

        stream = client.post("/v1/chat/completions", json={**CHAT_BODY, "stream": True})
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert "data: [DONE]" in stream.text
        chunks = _sse_payloads(stream.text)
        assert chunks and chunks[0]["object"] == "chat.completion.chunk"
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
        text = "".join(
            chunk["choices"][0]["delta"].get("content", "") for chunk in chunks
        )
        assert text == "Hello world"
        assert runner.calls[-1][1] == 1


def test_chat_completions_validates_bodies(store: OpenAICompatStore) -> None:
    runner = FakeRunner()
    with _client(store, runner) as client:
        assert client.post(
            "/v1/chat/completions", json={"model": "m", "messages": []},
        ).status_code == 400
        assert client.post(
            "/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "assistant", "content": "x"}]},
        ).status_code == 400
        assert client.post(
            "/v1/chat/completions",
            content=b"{not json", headers={"content-type": "application/json"},
        ).status_code == 400
    assert runner.calls == []


def test_responses_create_get_delete_round_trip(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("answer",))
    with _client(store, runner) as client:
        created = client.post("/v1/responses", json={"model": "m", "input": "hello"})
        assert created.status_code == 200
        body = created.json()
        response_id = body["id"]
        assert response_id.startswith("resp_")
        assert body["object"] == "response"
        assert body["status"] == "completed"
        assert body["previous_response_id"] is None
        assert body["output"][0]["content"][0]["text"] == "answer"
        assert runner.calls[0][1] == 0

        fetched = client.get(f"/v1/responses/{response_id}")
        assert fetched.status_code == 200
        assert fetched.json() == body

        deleted = client.delete(f"/v1/responses/{response_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert client.get(f"/v1/responses/{response_id}").status_code == 404
        assert client.delete(f"/v1/responses/{response_id}").status_code == 404

        assert client.post(
            "/v1/responses",
            json={"model": "m", "input": "x", "previous_response_id": "resp_missing"},
        ).status_code == 404
        assert client.post("/v1/responses", json={"model": "m"}).status_code == 400


def test_responses_stream_emits_created_deltas_and_completed(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("par", "tial"))
    with _client(store, runner) as client:
        response = client.post(
            "/v1/responses", json={"model": "m", "input": "go", "stream": True},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = _sse_events(response.text)
        names = [name for name, _ in events]
        assert names[0] == "response.created"
        assert "response.output_text.delta" in names
        assert names[-1] == "response.completed"
        deltas = "".join(
            data["delta"] for name, data in events
            if name == "response.output_text.delta"
        )
        assert deltas == "partial"
        created = events[0][1]["response"]
        assert created["status"] == "in_progress"
        completed = events[-1][1]["response"]
        assert completed["status"] == "completed"
        assert completed["output"][0]["content"][0]["text"] == "partial"
        assert client.get(f"/v1/responses/{completed['id']}").status_code == 200


def test_idempotency_replays_terminal_result_without_rerunning(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("once",))
    headers = {"Idempotency-Key": "key-1"}
    with _client(store, runner) as client:
        first = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers)
        second = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert len(runner.calls) == 1

        # Streaming is a transport choice, not a new request identity.
        streamed = client.post(
            "/v1/chat/completions", json={**CHAT_BODY, "stream": True}, headers=headers,
        )
        assert streamed.status_code == 200
        assert "data: [DONE]" in streamed.text
        assert len(runner.calls) == 1

        conflict = client.post(
            "/v1/chat/completions",
            json={**CHAT_BODY, "messages": [{"role": "user", "content": "different"}]},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert len(runner.calls) == 1


def test_idempotency_scopes_chat_and_responses_separately(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("answer",))
    headers = {"Idempotency-Key": "shared-key"}
    with _client(store, runner) as client:
        assert client.post(
            "/v1/chat/completions", json=CHAT_BODY, headers=headers,
        ).status_code == 200
        assert client.post(
            "/v1/responses", json={"model": "m", "input": "hi"}, headers=headers,
        ).status_code == 200
    assert len(runner.calls) == 2


def test_failed_turn_replays_its_terminal_failure(store: OpenAICompatStore) -> None:
    runner = FakeRunner(fail=True)
    headers = {"Idempotency-Key": "fail-key"}
    with _client(store, runner) as client:
        first = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers)
        assert first.status_code == 502
        second = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers)
        assert second.status_code == 502
        assert second.json() == first.json()
    assert len(runner.calls) == 1  # the failure is terminal, never re-executed


def test_previous_response_id_anchors_the_current_turn(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("first answer",))
    with _client(store, runner) as client:
        first = client.post("/v1/responses", json={"model": "m", "input": "first"})
        assert first.status_code == 200
        first_id = first.json()["id"]

        second = client.post("/v1/responses", json={
            "model": "m", "input": "second", "previous_response_id": first_id,
        })
        assert second.status_code == 200
        second_body = second.json()
        assert second_body["previous_response_id"] == first_id

        request, turn_start = runner.calls[1]
        assert turn_start == 2
        assert request["turn_start_index"] == 2
        assert request["history"] == [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first answer"},
        ]
        assert request["messages"] == [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second"},
        ]
        record = store.get_record(second_body["id"])
        assert record is not None
        assert record["turn_start_index"] == 2
        assert record["previous_response_id"] == first_id


def test_previous_response_id_chain_depth_over_limit_is_400(tmp_path) -> None:
    store = OpenAICompatStore(tmp_path / "chain.sqlite", max_chain_depth=2)
    runner = FakeRunner(("ok",))
    try:
        with _client(store, runner) as client:
            first = client.post("/v1/responses", json={"model": "m", "input": "one"})
            second = client.post("/v1/responses", json={
                "model": "m", "input": "two",
                "previous_response_id": first.json()["id"],
            })
            assert second.status_code == 200
            third = client.post("/v1/responses", json={
                "model": "m", "input": "three",
                "previous_response_id": second.json()["id"],
            })
            assert third.status_code == 400
            assert "too deep" in third.json()["detail"]
            assert len(runner.calls) == 2  # the over-limit turn never ran
    finally:
        store.close()


def test_response_store_evicts_the_oldest_beyond_100(tmp_path) -> None:
    store = OpenAICompatStore(tmp_path / "lru.sqlite")
    try:
        assert MAX_STORED_RESPONSES == 100
        for index in range(101):
            store.save_response(
                f"resp_{index:03d}",
                status="completed",
                payload={"id": f"resp_{index:03d}"},
                created_at=1000.0 + index,
            )
        assert len(store) == 100
        assert store.get_record("resp_000") is None
        assert store.get_record("resp_001") is not None
        assert store.get_response("resp_100") == {"id": "resp_100"}
    finally:
        store.close()


def test_awaitable_runner_seam_is_supported(store: OpenAICompatStore) -> None:
    runner = FakeRunner(("whole", " answer"), awaitable=True)
    with _client(store, runner) as client:
        response = client.post("/v1/chat/completions", json=CHAT_BODY)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "whole answer"


def test_missing_runner_answers_503_instead_of_faking_success(store: OpenAICompatStore) -> None:
    with _client(store, None) as client:
        chat = client.post("/v1/chat/completions", json=CHAT_BODY)
        assert chat.status_code == 503
        responses = client.post("/v1/responses", json={"model": "m", "input": "x"})
        assert responses.status_code == 503
