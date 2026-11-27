from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas import diagnostic_store
from atlas.api import feedback_router, maintenance_router

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_model_trace_summary_has_ttft_retry_and_redacts_secrets(monkeypatch) -> None:
    class FakeRun:
        model_calls = [SimpleNamespace(phase="post", first_token_ms=123)]
        errors = [{"retry": True}]

    monkeypatch.setattr(maintenance_router, "list_model_requests", lambda *_args: [{
        "request_id": "req-1", "run_id": "run-1", "model": "model-x", "provider": "provider-x",
        "endpoint": "https://provider.invalid/v1", "request_params": {"api_key": "never-show-this", "stream": True},
        "duration_ms": 456, "status": "error", "error_detail": "Bearer never-show-this",
    }])
    monkeypatch.setattr("atlas.run_replay.load_run", lambda _run_id: FakeRun())

    result = await maintenance_router.get_model_traces()
    trace = result["traces"][0]
    assert trace["ttft_ms"] == 123
    assert trace["retry_count"] == 1
    assert trace["total_duration_ms"] == 456
    assert trace["request_params"]["api_key"] == "（已隐藏）"
    assert "never-show-this" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.asyncio
async def test_storage_categories_only_clear_cache_and_temp_and_preserve_core_data(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(maintenance_router, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(diagnostic_store, "DATA_ROOT", tmp_path)
    files = {
        "cache/item.bin": b"cache-data",
        "data/cache/entry.bin": b"more-cache",
        "temp/scratch.tmp": b"temporary",
        "logs/session.log": b"keep-log",
        "artifacts/output.bin": b"keep-media",
        "data/core.sqlite3": b"keep-database",
        "config/credentials.json": b'{"token":"keep-me"}',
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    categories = await maintenance_router.get_storage_categories()
    by_id = {item["id"]: item for item in categories["categories"]}
    assert by_id["cache"]["bytes"] == len(files["cache/item.bin"]) + len(files["data/cache/entry.bin"])
    assert by_id["temporary"]["clearable"] is True
    assert by_id["session_logs"]["clearable"] is False

    cache = await maintenance_router.clear_storage_category({"category": "cache", "confirm": True})
    temporary = await maintenance_router.clear_storage_category({"category": "temporary", "confirm": True})
    assert cache["released_bytes"] > 0 and temporary["released_bytes"] > 0
    assert not (tmp_path / "cache").exists() and not (tmp_path / "data/cache").exists()
    assert not (tmp_path / "temp").exists()
    assert (tmp_path / "logs/session.log").exists()
    assert (tmp_path / "artifacts/output.bin").exists()
    assert (tmp_path / "data/core.sqlite3").read_bytes() == b"keep-database"
    assert (tmp_path / "config/credentials.json").exists()
    with pytest.raises(Exception):
        await maintenance_router.clear_storage_category({"category": "media", "confirm": True})


@pytest.mark.asyncio
async def test_feedback_diagnostics_preferences_are_local_and_field_limited(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "feedback-diagnostics-preferences.json"
    monkeypatch.setattr(feedback_router, "_diagnostics_preferences_path", lambda: path)
    result = await feedback_router.put_diagnostics_preferences({
        "channel": "custom", "custom_url": "https://feedback.example.test/new",
        "diagnostic_fields": ["summary", "model_traces"], "local_export_enabled": True,
    })
    assert result["channel"] == "custom"
    assert result["diagnostic_fields"] == ["model_traces", "summary"]
    assert result["network_upload_enabled"] is False
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["custom_url"] == "https://feedback.example.test/new"
    assert "message" not in stored["diagnostic_fields"]

    with pytest.raises(Exception):
        await feedback_router.put_diagnostics_preferences({
            "channel": "custom", "custom_url": "http://insecure.example.test",
            "diagnostic_fields": ["summary"],
        })
