"""Model trajectory HTTP surface: list, search, detail, settings, open-folder."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config
from atlas.api import model_trajectory_router
from atlas.api.diagnostics_router import router as diagnostics_router
from atlas.observability import model_io

pytestmark = pytest.mark.unit


@pytest.fixture()
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(model_io, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(model_io, "_ENABLED_CACHE", None)
    monkeypatch.setattr(model_io, "_SECRET_CACHE", None)
    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "data" / "user-settings.json")
    monkeypatch.setenv("ATLAS_MODEL_IO", "1")
    model_io.record_model_io(
        request_id="req-api-1",
        run_id="run-api",
        attempt=1,
        started_at="2026-11-29T10:00:00+00:00",
        model_id="deepseek-chat",
        provider_id="deepseek",
        query_source="main",
        status="ok",
        messages=[{"role": "user", "content": "hello api"}],
        response={
            "finish_reason": "stop",
            "text": "hello response",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        },
    )
    app = FastAPI()
    app.include_router(diagnostics_router)
    return TestClient(app)


def test_list_search_and_detail(client: TestClient) -> None:
    listed = client.get("/api/diagnostics/model-trajectory", params={"limit": 20})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["count"] == 1
    assert body["local_only"] is True
    assert body["secrets_included"] is False
    assert body["records"][0]["request_id"] == "req-api-1"

    searched = client.get("/api/diagnostics/model-trajectory", params={"q": "hello response"})
    assert searched.status_code == 200
    assert searched.json()["total"] == 1

    detail = client.get("/api/diagnostics/model-trajectory/req-api-1")
    assert detail.status_code == 200, detail.text
    assert detail.json()["record"]["response"]["text"] == "hello response"

    missing = client.get("/api/diagnostics/model-trajectory/does-not-exist")
    assert missing.status_code == 404


def test_settings_toggle_persists_preference(
    client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    current = client.get("/api/diagnostics/model-trajectory/settings")
    assert current.status_code == 200
    assert current.json()["enabled"] is True
    assert current.json()["directory"]

    # The environment override used to seed records wins over the preference;
    # drop it so this test exercises the persisted toggle itself.
    monkeypatch.delenv("ATLAS_MODEL_IO", raising=False)
    monkeypatch.setattr(model_io, "_ENABLED_CACHE", None)
    disabled = client.put(
        "/api/diagnostics/model-trajectory/settings",
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    saved = json.loads((tmp_path / "data" / "user-settings.json").read_text(encoding="utf-8"))
    assert saved["diagnostics"]["model_io_enabled"] is False


def test_open_folder_is_fixed_and_reports_result(client: TestClient, monkeypatch) -> None:
    opened: list[str] = []

    def fake_open(path: str) -> bool:
        opened.append(path)
        return True

    monkeypatch.setattr(model_trajectory_router, "_open_directory", fake_open)
    response = client.post("/api/diagnostics/model-trajectory/open-folder")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["opened"] is True
    assert opened == [body["path"]]
    assert "model-io" in body["path"]
