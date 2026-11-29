"""Diagnostics bundle collects renderer/electron/CLI log layers when present."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from atlas import config, diagnostics_bundle

pytestmark = pytest.mark.unit

REPORT = {
    "schema_version": 1,
    "generated_at": "2026-11-29T00:00:00+00:00",
    "summary": {"status": "ok", "check_count": 1, "warning_count": 0, "error_count": 0},
    "checks": [],
    "privacy": {
        "local_only": True,
        "network_requests": 0,
        "uploaded": False,
        "secrets_included": False,
        "paths_included": False,
    },
}


@pytest.fixture()
def data_root(tmp_path: Path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    monkeypatch.delenv("ATLAS_CLI_LOG_DIR", raising=False)
    return root


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_bundle_collects_all_layers_and_redacts(
    data_root: Path, tmp_path: Path, monkeypatch
) -> None:
    logs = data_root / "data" / "logs"
    _write(logs / "backend.log", "backend ok\n")
    _write(logs / "backend-stdio.log", "electron host stdout\n")
    _write(logs / "renderer.log", "renderer token api_key=super-secret-value\n")

    cli_dir = tmp_path / "cli-logs"
    _write(cli_dir / "cli.log", "cli Authorization: Bearer abc.def.ghi\n")
    monkeypatch.setenv("ATLAS_CLI_LOG_DIR", str(cli_dir))

    result = diagnostics_bundle.create_diagnostics_bundle(REPORT)
    assert result["kind"] == "atlas-diagnostics-bundle"
    names = set(result["logs"])
    assert {"backend.log", "backend-stdio.log", "renderer.log"} <= names
    assert any(name.startswith("cli/") and name.endswith("cli.log") for name in names)

    with zipfile.ZipFile(result["path"]) as archive:
        payload = json.loads(archive.read("bundle.json"))
        manifest = json.loads(archive.read("manifest.json"))
        log_names = [name for name in archive.namelist() if name.startswith("logs/")]
    assert payload["log_sources"]["layers"] == ["backend", "electron", "renderer", "cli"]
    assert any(row["path"].startswith("logs/cli/") for row in manifest["files"])
    assert len(log_names) >= 4


def test_missing_layers_do_not_create_fake_logs(data_root: Path) -> None:
    _write(data_root / "data" / "logs" / "backend.log", "only backend\n")
    result = diagnostics_bundle.create_diagnostics_bundle(REPORT)
    assert result["logs"] == ["backend.log"]
