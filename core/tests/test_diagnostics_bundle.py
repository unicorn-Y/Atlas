"""Diagnostics bundle contract: redacted logs, device snapshot, local path."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config
from atlas.api.app_services import AppServices
from atlas.api.diagnostics_router import router as diagnostics_router
from atlas.diagnostics_bundle import create_diagnostics_bundle

pytestmark = pytest.mark.unit

REPORT = {
    "schema_version": 1,
    "generated_at": "2026-11-28T00:00:00+00:00",
    "summary": {"status": "ok", "check_count": 1, "warning_count": 0, "error_count": 0},
    "checks": [{"id": "backend", "label": "Atlas 后端", "status": "ok", "detail": "服务已就绪。"}],
    "privacy": {"local_only": True, "network_requests": 0, "uploaded": False,
                "secrets_included": False, "paths_included": False},
}


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    return root


def _write_log(data_root: Path, text: str, name: str = "backend.log") -> Path:
    logs = data_root / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    path.write_text(text, encoding="utf-8")
    return path


def test_bundle_contains_redacted_logs_and_device_snapshot(data_root: Path) -> None:
    _write_log(
        data_root,
        f'api_key=sk-super-secret\nAuthorization: Bearer abc.def.ghi\npath={data_root}/engine/session.json\n',
    )
    result = create_diagnostics_bundle(REPORT)

    archive = Path(result["path"])
    assert archive.is_file()
    assert archive.parent == data_root / "data" / "diagnostics"
    assert result["filename"].startswith("atlas-diagnostics-")
    assert result["logs"] == ["backend.log"]

    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
        assert {"manifest.json", "bundle.json", "logs/backend.log"} <= names
        payload = json.loads(bundle.read("bundle.json"))
        manifest = json.loads(bundle.read("manifest.json"))
        log_text = bundle.read("logs/backend.log").decode("utf-8")

    assert payload["kind"] == "atlas-diagnostics-bundle"
    assert payload["diagnostics"]["checks"][0]["id"] == "backend"
    assert payload["device"]["python"]
    assert "hostname" not in payload["device"]
    assert payload["privacy"]["paths_included"] is False
    assert manifest["redaction"]["home_placeholder"] == "<HOME>"
    assert any(row["path"] == "logs/backend.log" for row in manifest["files"])

    assert "sk-super-secret" not in log_text
    assert "abc.def.ghi" not in log_text
    assert "[redacted]" in log_text
    assert "<ATLAS_DATA>" in log_text
    assert str(data_root) not in log_text


def test_bundle_caps_log_tail(data_root: Path) -> None:
    _write_log(data_root, "x" * 10 + "TAIL-MARKER")
    from atlas import diagnostics_bundle

    result = create_diagnostics_bundle(REPORT)
    with zipfile.ZipFile(result["path"]) as bundle:
        text = bundle.read("logs/backend.log").decode("utf-8")
    assert "TAIL-MARKER" in text
    assert result["bytes"] < diagnostics_bundle.MAX_BUNDLE_BYTES


def test_endpoint_returns_local_bundle_path(data_root: Path) -> None:
    _write_log(data_root, "hello\n")
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(diagnostics_router)
    client = TestClient(app)

    response = client.post("/api/diagnostics/bundle")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "atlas-diagnostics-bundle"
    assert Path(body["path"]).is_file()
    assert Path(body["path"]).parent == data_root / "data" / "diagnostics"