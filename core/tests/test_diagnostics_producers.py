"""Renderer/electron log producers, startup-failure ids and bundle tiers."""

from __future__ import annotations

import json
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config, diagnostics_bundle
from atlas.api.diagnostics_router import router as diagnostics_router
from atlas.api.app_services import AppServices

pytestmark = pytest.mark.unit


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    monkeypatch.delenv("ATLAS_CLI_LOG_DIR", raising=False)
    monkeypatch.delenv("ATLAS_ELECTRON_LOG_DIR", raising=False)
    monkeypatch.delenv("ATLAS_RENDERER_LOG_DIR", raising=False)
    return root


@pytest.fixture()
def client(data_root) -> TestClient:
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(diagnostics_router)
    return TestClient(app)


def test_renderer_log_batch_is_persisted_redacted_and_bounded(client: TestClient, data_root) -> None:
    response = client.post("/api/diagnostics/renderer-logs", json={"lines": [
        {
            "level": "error", "event": "renderer.uncaught_error",
            "at": "2026-11-29T10:00:00Z", "correlation_id": "rnd-abc",
            "fields": {"message": "token=super-secret-value failed", "count": 2},
        },
        # Non-scalar fields are dropped instead of serializing arbitrary objects.
        {"level": "info", "event": "renderer.ok", "fields": {"nested": {"a": 1}}},
        "not an object",
    ]})
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == 2
    assert body["dropped"] == 1

    path = data_root / "data" / "logs" / "renderer.log"
    text = path.read_text(encoding="utf-8")
    assert "super-secret-value" not in text
    assert "[redacted]" in text
    lines = [json.loads(line) for line in text.splitlines()]
    assert lines[0]["level"] == "error"
    assert lines[0]["event"] == "renderer.uncaught_error"
    assert lines[0]["correlation_id"] == "rnd-abc"
    assert "nested" not in lines[1]["fields"]
    assert all(line["process"] == "renderer" for line in lines)


def test_renderer_log_batch_rejects_oversized_payload(client: TestClient) -> None:
    response = client.post(
        "/api/diagnostics/renderer-logs",
        json={"lines": [{"event": "x"}] * 201},
    )
    assert response.status_code == 422


def test_startup_failure_id_round_trips_and_is_embedded_in_bundle(
    client: TestClient, data_root
) -> None:
    recorded = client.post("/api/diagnostics/startup-failure", json={
        "code": "DUPLICATE_ENTRY_ID",
        "message": "manifest token=super-secret broke",
        "path": "$.entries[1].id",
        "hint": "每个条目 id 只能出现一次。",
        "source": "renderer-boot",
    })
    assert recorded.status_code == 200, recorded.text
    failure_id = recorded.json()["id"]
    assert failure_id.startswith("boot-")

    listed = client.get("/api/diagnostics/startup-failures").json()
    assert listed["count"] == 1
    row = listed["failures"][0]
    assert row["id"] == failure_id
    assert row["code"] == "DUPLICATE_ENTRY_ID"
    assert "super-secret" not in row["message"]

    # A generated caller id is preserved; an unsafe one is replaced.
    second = client.post("/api/diagnostics/startup-failure", json={
        "id": "custom-boot-1", "code": "MISSING_ASSET",
    }).json()
    assert second["id"] == "custom-boot-1"
    third = client.post("/api/diagnostics/startup-failure", json={
        "id": "bad id!", "code": "MISSING_ASSET",
    }).json()
    assert third["id"].startswith("boot-")

    client.post("/api/diagnostics/renderer-logs", json={"lines": [
        {"level": "info", "event": "renderer.bundle_probe", "fields": {"n": 1}},
    ]})
    bundle_response = client.post("/api/diagnostics/bundle")
    assert bundle_response.status_code == 200, bundle_response.text
    result = bundle_response.json()
    assert result["diagnostics_id"].startswith("diag-")

    with zipfile.ZipFile(result["path"]) as archive:
        payload = json.loads(archive.read("bundle.json"))
        manifest = json.loads(archive.read("manifest.json"))
        names = set(archive.namelist())
    assert payload["diagnostics_id"] == result["diagnostics_id"]
    assert payload["startup_failures"][0]["id"]
    assert payload["logs_truncated"] is False
    assert "logs/renderer.log" in names
    redaction = manifest["redaction"]
    assert redaction["max_log_bytes_per_file"] == 8 * 1024 * 1024
    assert redaction["max_total_log_bytes"] == 32 * 1024 * 1024
    assert diagnostics_bundle.MAX_LOG_BYTES == 8 * 1024 * 1024
    assert diagnostics_bundle.MAX_BUNDLE_BYTES == 32 * 1024 * 1024


def test_bundle_enforces_total_log_budget(data_root, monkeypatch) -> None:
    logs = data_root / "data" / "logs"
    logs.mkdir(parents=True)
    # Three files with enough content to exceed a deliberately small budget.
    for index in range(3):
        (logs / f"renderer-{index}.log").write_text("x" * 200, encoding="utf-8")
    monkeypatch.setattr(diagnostics_bundle, "MAX_TOTAL_LOG_BYTES", 300)

    result = diagnostics_bundle.create_diagnostics_bundle({"checks": []})
    with zipfile.ZipFile(result["path"]) as archive:
        payload = json.loads(archive.read("bundle.json"))
        manifest = json.loads(archive.read("manifest.json"))
    assert payload["logs_truncated"] is True
    assert manifest["redaction"]["logs_truncated"] is True
    assert sum(row["bytes"] for row in payload["logs"]) <= 300