"""Batch-2 cross-package wiring: the OpenAI-compatible surface is an egress.

The runner seam is a test double, but the HTTP round trip, SSE byte stream and
durable store are real. The assertion is the security property this batch adds:
a secret produced by the model never reaches the external client — including
when the secret arrives split across stream chunks.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.openai_compat_router import OpenAICompatStore, create_openai_compat_router

pytestmark = pytest.mark.unit

SECRET_BODY = "abcdefghijklmnopqrstuvwxyz0123456789"
SECRET = f"Bearer {SECRET_BODY}"


def _client(tmp_path, chunks: list[str]) -> TestClient:
    async def runner(request: dict[str, Any], turn_start_index: int) -> AsyncIterator[str]:
        for chunk in chunks:
            yield chunk

    store = OpenAICompatStore(tmp_path / "openai_compat.sqlite")
    app = FastAPI()
    app.include_router(create_openai_compat_router(store=store, runner=runner))
    return TestClient(app)


def test_chat_completion_never_returns_the_secret(tmp_path):
    client = _client(tmp_path, [f"the token is {SECRET} ok"])
    response = client.post(
        "/v1/chat/completions",
        json={"model": "atlas", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    assert SECRET_BODY not in response.text
    assert "the token is" in response.text


def test_chat_completion_stream_holds_a_split_secret(tmp_path):
    # The secret is cut in the middle of the "Bearer" label and again inside the
    # token: a naive per-frame scrub would emit both halves.
    client = _client(tmp_path, ["the token is Bear", f"er {SECRET_BODY[:16]}", f"{SECRET_BODY[16:]} ok"])
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "atlas",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert response.status_code == 200
    body = response.text
    assert SECRET_BODY not in body
    assert SECRET_BODY[:16] not in body
    assert "data: [DONE]" in body


def test_responses_endpoint_never_returns_the_secret(tmp_path):
    client = _client(tmp_path, [f"credential: {SECRET}"])
    created = client.post(
        "/v1/responses",
        json={"model": "atlas", "input": "hi"},
    )
    assert created.status_code == 200
    assert SECRET_BODY not in created.text

    response_id = created.json()["id"]
    fetched = client.get(f"/v1/responses/{response_id}")
    assert fetched.status_code == 200
    assert SECRET_BODY not in fetched.text


def test_responses_stream_never_returns_the_secret(tmp_path):
    client = _client(tmp_path, ["credential: Bear", f"er {SECRET_BODY}"])
    response = client.post(
        "/v1/responses",
        json={"model": "atlas", "input": "hi", "stream": True},
    )
    assert response.status_code == 200
    assert SECRET_BODY not in response.text