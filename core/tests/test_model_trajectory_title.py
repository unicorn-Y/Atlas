"""Auxiliary model calls (title generation) reach the model trajectory store."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.models.router import CompletionResult, ModelRouter
from atlas.observability import model_io

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_io, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(model_io, "_ENABLED_CACHE", None)
    monkeypatch.setattr(model_io, "_SECRET_CACHE", None)
    monkeypatch.setattr(model_io, "_LAST_PRUNE", 0.0)
    monkeypatch.setenv("ATLAS_MODEL_IO", "1")


def test_complete_for_records_title_call_source() -> None:
    router = object.__new__(ModelRouter)
    route = SimpleNamespace(model="deepseek-chat", wire_model="deepseek-chat", provider="deepseek")

    async def resolve(candidate: str, purpose: str):
        assert purpose == "title"
        return route

    async def complete(_route, messages, **kwargs):
        assert messages[0]["content"].startswith("You name chat sessions")
        return CompletionResult(text='{"title": "Fix login button"}')

    router.resolve = resolve  # type: ignore[method-assign]
    router.complete = complete  # type: ignore[method-assign]
    result = asyncio.run(router.complete_for(
        "deepseek-chat", "title",
        [{"role": "user", "content": "You name chat sessions. User message: fix the login button"}],
    ))
    assert result.text == '{"title": "Fix login button"}'

    listed = model_io.list_model_io(limit=10)
    assert listed["total"] == 1
    record = listed["records"][0]
    assert record["query_source"] == "session_title"
    assert record["model"]["role"] == "title"
    assert record["response"]["text"] == '{"title": "Fix login button"}'


def test_complete_for_records_auxiliary_failure() -> None:
    router = object.__new__(ModelRouter)
    route = SimpleNamespace(model="m", wire_model="m", provider="p", credential_pool=None)

    async def resolve(_candidate: str, _purpose: str):
        return route

    async def complete(_route, _messages, **_kwargs):
        raise ValueError("provider exploded")

    router.resolve = resolve  # type: ignore[method-assign]
    router.complete = complete  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="All model candidates failed"):
        asyncio.run(router.complete_for("m", "title", [{"role": "user", "content": "x"}]))

    listed = model_io.list_model_io(limit=10)
    assert listed["total"] >= 1
    assert any(row["status"] == "error" and row["query_source"] == "session_title" for row in listed["records"])