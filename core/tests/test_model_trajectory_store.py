"""Model-IO trajectory store: bounded, redacted, searchable records."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.observability import model_io

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(model_io, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(model_io, "_ENABLED_CACHE", None)
    monkeypatch.setattr(model_io, "_SECRET_CACHE", None)
    monkeypatch.setattr(model_io, "_LAST_PRUNE", 0.0)
    monkeypatch.setenv("ATLAS_MODEL_IO", "1")
    return tmp_path


def _record(**overrides):
    payload = {
        "request_id": "req-1",
        "run_id": "run-1",
        "session_id": "session-1",
        "attempt": 1,
        "started_at": "2026-11-29T10:00:00+00:00",
        "completed_at": "2026-11-29T10:00:01+00:00",
        "duration_ms": 1000,
        "model_id": "deepseek-chat",
        "provider_id": "deepseek",
        "query_source": "main",
        "status": "ok",
        "messages": [
            {"role": "system", "content": "You are Atlas."},
            {"role": "user", "content": "Hello"},
        ],
        "tool_names": ["read_file"],
        "response": {
            "finish_reason": "stop",
            "text": "Hi there",
            "reasoning_text": "greeting",
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        },
    }
    payload.update(overrides)
    return payload


def test_record_is_redacted_and_round_trips(_isolated_store: Path) -> None:
    assert (
        model_io.record_model_io(
            **_record(
                messages=[
                    {"role": "system", "content": "You are Atlas."},
                    {
                        "role": "user",
                        "content": "Authorization: Bearer sk-super-secret-value-1234567890",
                        "extra": {"api_key": "never-store-this", "password": "nor-this"},
                    },
                    {
                        "role": "tool",
                        "content": [
                            {"type": "text", "text": "ok"},
                            {
                                "type": "image",
                                "media_type": "image/png",
                                "data": "data:image/png;base64,AAAA",
                            },
                        ],
                    },
                ],
                response={
                    "finish_reason": "stop",
                    "text": "The key sk-proj-abcdefghijklmnopqrstuvwxyz was used",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                },
            )
        )
        is True
    )

    files = list((_isolated_store / "data" / "model-io").glob("model-io*.jsonl"))
    assert [path.name for path in files] == ["model-io.jsonl"]
    raw = files[0].read_text(encoding="utf-8")
    assert "sk-super-secret-value" not in raw
    assert "never-store-this" not in raw
    assert "nor-this" not in raw
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in raw
    assert "data:image/png;base64" not in raw

    listed = model_io.list_model_io()
    assert listed["count"] == 1
    assert listed["local_only"] is True
    assert listed["secrets_included"] is False
    record = listed["records"][0]
    assert record["request_id"] == "req-1"
    assert record["query_source"] == "main"
    assert record["response"]["finish_reason"] == "stop"
    assert record["request"]["messages"][2]["parts"][1] == {
        "type": "image",
        "media_type": "image/png",
        "omitted": True,
    }

    detail = model_io.get_model_io_record("req-1")
    assert detail is not None
    assert detail["response"]["usage"]["prompt_tokens"] == 10


def test_search_finds_content_across_fields(_isolated_store: Path) -> None:
    model_io.record_model_io(**_record(request_id="req-search-1"))
    model_io.record_model_io(
        **_record(
            request_id="req-search-2",
            started_at="2026-11-29T10:00:02+00:00",
            messages=[{"role": "user", "content": "unique-needle-in-request"}],
            response={"finish_reason": "stop", "text": "plain answer"},
        )
    )
    result = model_io.list_model_io(query="unique-needle")
    assert result["total"] == 1
    record = result["records"][0]
    assert record["request_id"] == "req-search-2"
    assert record["snippets"]
    assert "unique-needle-in-request" in record["snippets"][0]["text"]

    response_hit = model_io.list_model_io(query="plain answer")
    assert response_hit["total"] == 1
    assert response_hit["records"][0]["request_id"] == "req-search-2"


def test_query_source_inference() -> None:
    title = [{"role": "system", "content": "Generate a concise title for this coding session."}]
    assert model_io.infer_query_source(title) == "session_title"
    compact = [
        {"role": "user", "content": "Create a precise continuation summary for the same agent."}
    ]
    assert model_io.infer_query_source(compact) == "compact"
    assert model_io.infer_query_source([], retry_source="subagent") == "subagent"
    assert model_io.infer_query_source([], retry_source="foreground") == "main"
    assert model_io.normalize_query_source("prompt_enhance") == "prompt_enhance"
    assert model_io.normalize_query_source("goal_check") == "target_completion"


def test_oversized_record_is_shrunk(_isolated_store: Path) -> None:
    huge = "x" * (model_io.MAX_RECORD_BYTES * 2)
    record = model_io.build_record(
        request_id="req-huge",
        messages=[{"role": "user", "content": huge}],
        response={"finish_reason": "stop", "text": huge},
    )
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= model_io.MAX_RECORD_BYTES
    assert record["truncated"] is True


def test_rotation_bounds_directory_size(_isolated_store: Path, monkeypatch) -> None:
    monkeypatch.setattr(model_io, "MAX_FILE_BYTES", 5_000)
    monkeypatch.setattr(model_io, "MAX_FILES", 3)
    monkeypatch.setattr(model_io, "MAX_RECORD_BYTES", 4_000)
    for index in range(16):
        model_io.record_model_io(
            **_record(
                request_id=f"req-{index}",
                messages=[{"role": "user", "content": "z" * 1_500}],
                response={"finish_reason": "stop", "text": "y" * 1_500},
            )
        )
    files = sorted(
        path.name for path in (_isolated_store / "data" / "model-io").glob("model-io*.jsonl")
    )
    assert 1 <= len(files) <= 3
    assert "model-io.jsonl" in files
    total = sum(
        path.stat().st_size
        for path in (_isolated_store / "data" / "model-io").glob("model-io*.jsonl")
    )
    # Worst case per file = rotation threshold + one record that triggered it.
    assert total < (5_000 + 4_000) * 3


def test_disabled_capture_writes_nothing(_isolated_store: Path, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_MODEL_IO", "0")
    monkeypatch.setattr(model_io, "_ENABLED_CACHE", None)
    assert model_io.record_model_io(**_record()) is False
    assert not model_io.model_io_dir().exists()


@pytest.mark.asyncio
async def test_complete_stream_records_raw_model_io(_isolated_store: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from atlas.engine.kernel.model_call import complete_stream

    def chunk(text: str, *, finish_reason=None):
        return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}

    route = SimpleNamespace(
        provider="openai",
        wire_model="test-model",
        model="test-model",
        key="",
        base_url="http://model-io.invalid",
        api_mode="chat_completions",
        model_id="test-model",
        capabilities={},
        purpose="conversation",
    )
    agent = SimpleNamespace(
        _model_router=SimpleNamespace(
            resolve=AsyncMock(return_value=route),
            stream=lambda *_args, **_kwargs: iter(
                [
                    chunk("hello "),
                    chunk("world", finish_reason="stop"),
                ]
            ),
        )
    )

    result = await complete_stream(
        agent,
        "test-model",
        [
            {"role": "system", "content": "You are Atlas."},
            {"role": "user", "content": "unique integration prompt"},
        ],
        [],
        run_id="run-integration",
    )
    assert result.text == "hello world"

    listed = model_io.list_model_io(query="unique integration prompt")
    assert listed["total"] == 1
    record = listed["records"][0]
    assert record["run_id"] == "run-integration"
    assert record["query_source"] == "main"
    assert record["response"]["finish_reason"] == "stop"
    assert record["response"]["text"] == "hello world"
    assert record["request"]["messages"][-1]["content"] == "unique integration prompt"


@pytest.mark.asyncio
async def test_complete_stream_records_failed_attempt(_isolated_store: Path) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from atlas.engine.kernel.model_call import complete_stream

    route = SimpleNamespace(
        provider="openai",
        wire_model="test-model",
        model="test-model",
        key="",
        base_url="http://model-io.invalid",
        api_mode="chat_completions",
        model_id="test-model",
        capabilities={},
        purpose="conversation",
    )

    def failing_stream(*_args, **_kwargs):
        raise ValueError("provider exploded")

    agent = SimpleNamespace(
        _model_router=SimpleNamespace(
            resolve=AsyncMock(return_value=route),
            stream=failing_stream,
        )
    )

    with pytest.raises(Exception):
        await complete_stream(
            agent,
            "test-model",
            [{"role": "user", "content": "a failing prompt"}],
            [],
            run_id="run-failed",
            max_retries=0,
        )

    listed = model_io.list_model_io(query="a failing prompt")
    assert listed["total"] >= 1
    record = listed["records"][-1]
    assert record["status"] == "error"
    assert record["error"]["detail"]
