"""Legacy BIFF ``.xls`` preview through the real HTTP route and isolated worker.

The fixtures are genuine BIFF8 workbooks generated locally with ``xlwt`` (values)
and LibreOffice (the password-protected one). They are binary data only: the
preview parses them with ``xlrd`` and never executes formulas or macros.

The product entry is ``GET /api/workspace/preview`` -> ``render_isolated_preview``
-> ``isolated_preview_worker.py`` -> ``render_office``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas import office
from atlas.office import MAX_PREVIEW_BYTES, render_office

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures" / "office"
_MULTI_SHEET = _FIXTURES / "legacy_multi_sheet.xls"
_ENCRYPTED = _FIXTURES / "legacy_encrypted.xls"


def _block_xlrd_in_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Force the isolated worker to import ``atlas.office`` without xlrd."""
    shim = tmp_path / "worker_without_xlrd.py"
    shim.write_text(
        "import runpy\n"
        "import sys\n"
        "sys.modules['xlrd'] = None\n"
        "worker = sys.argv[1]\n"
        "sys.argv = [worker, *sys.argv[2:]]\n"
        "runpy.run_path(worker, run_name='__main__')\n",
        encoding="utf-8",
    )
    real_run = subprocess.run

    def run_without_xlrd(args, **kwargs):
        # args = [python, "-I", worker, source, suffix, renderer]; the shim takes over
        # the worker's argv slot, so both leading interpreter flags are dropped.
        return real_run([sys.executable, "-I", str(shim), *args[2:]], **kwargs)

    monkeypatch.setattr(office, "subprocess", SimpleNamespace(run=run_without_xlrd))


@pytest.fixture
def preview_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api.app_services import AppServices
    from atlas.api.workspace_router import router

    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def _workspace_with(tmp_path: Path, name: str, payload: bytes) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / name).write_bytes(payload)
    return workspace


# --------------------------------------------------------------------------- #
# Direct renderer: a real BIFF workbook
# --------------------------------------------------------------------------- #


def test_xls_renders_multiple_sheets_text_numbers_dates_and_booleans():
    payload = _MULTI_SHEET.read_bytes()

    html = render_office(payload, ".xls")

    assert "<h2>Summary</h2>" in html
    assert "<h2>Métriques</h2>" in html
    assert html.count("<section>") == 2
    assert "<table><tbody>" in html and "<td>Region</td>" in html
    assert "<td>North</td>" in html and "<td>南區</td>" in html
    # Integers do not gain a spurious .0; fractions keep their value.
    assert "<td>12</td>" in html and "<td>1234.5</td>" in html
    assert "<td>7</td>" in html and "<td>88.25</td>" in html
    assert "<td>0</td>" in html and "<td>0.75</td>" in html
    # Date and datetime cells use the workbook date mode instead of raw serials.
    assert "<td>2024-01-31</td>" in html
    assert "<td>2024-02-29</td>" in html
    assert "<td>2024-03-01 14:30:15</td>" in html
    assert "<td>TRUE</td>" in html and "<td>FALSE</td>" in html
    assert "45322" not in html
    # Cell text is HTML-escaped; no active markup or script survives.
    assert "hello &lt;world&gt; &amp; friends" in html
    assert "<script" not in html.casefold()


def test_xls_html_matches_the_workbook_sheet_contract():
    html = render_office(_MULTI_SHEET.read_bytes(), ".xls")

    # FilesPanel.workbookSheets() keeps only SECTION/H2/TABLE/TBODY/TR/TD; the
    # structure this renderer emits must stay inside that allow-list.
    assert "<section>" in html and "</section>" in html
    assert html.index("<h2>Summary</h2>") < html.index("<h2>Métriques</h2>")


def test_xls_encrypted_workbook_reports_a_clear_error():
    with pytest.raises(ValueError, match="加密"):
        render_office(_ENCRYPTED.read_bytes(), ".xls")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"this is not a BIFF workbook", id="random-bytes"),
        pytest.param(_MULTI_SHEET.read_bytes()[:160], id="truncated-biff"),
    ],
)
def test_xls_corrupt_workbook_reports_a_clear_error(payload):
    with pytest.raises(ValueError, match="损坏|格式不受支持"):
        render_office(payload, ".xls")


def test_xls_without_xlrd_reports_dependency_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "xlrd", None)

    with pytest.raises(ValueError, match="dependency_missing:.*xlrd"):
        render_office(_MULTI_SHEET.read_bytes(), ".xls")


# --------------------------------------------------------------------------- #
# The real HTTP route + isolated worker
# --------------------------------------------------------------------------- #


def test_http_xls_preview_renders_through_the_isolated_worker(tmp_path, preview_client):
    workspace = _workspace_with(tmp_path, "legacy.xls", _MULTI_SHEET.read_bytes())

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "legacy.xls"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-atlas-preview-mode"] == "office-html"
    assert response.headers["x-atlas-preview-isolated"] == "true"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert "<h2>Summary</h2>" in response.text
    assert "<h2>Métriques</h2>" in response.text
    assert "<td>North</td>" in response.text
    assert "<td>2024-01-31</td>" in response.text
    assert "<td>2024-03-01 14:30:15</td>" in response.text


def test_http_xls_encrypted_workbook_is_422_without_a_server_error(tmp_path, preview_client):
    workspace = _workspace_with(tmp_path, "secret.xls", _ENCRYPTED.read_bytes())

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "secret.xls"},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "加密" in detail
    assert "ModuleNotFoundError" not in detail
    assert "Traceback" not in detail


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"not a BIFF workbook", id="random-bytes"),
        pytest.param(_MULTI_SHEET.read_bytes()[:160], id="truncated-biff"),
    ],
)
def test_http_xls_corrupt_workbook_is_422_without_a_server_error(
    tmp_path, preview_client, payload,
):
    workspace = _workspace_with(tmp_path, "broken.xls", payload)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "broken.xls"},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "损坏" in detail
    assert "ModuleNotFoundError" not in detail


def test_http_xls_without_xlrd_returns_a_product_message(tmp_path, preview_client, monkeypatch):
    workspace = _workspace_with(tmp_path, "legacy.xls", _MULTI_SHEET.read_bytes())
    _block_xlrd_in_worker(monkeypatch, tmp_path)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "legacy.xls"},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "dependency_missing" in detail
    assert "xlrd" in detail and "未安装" in detail
    assert "ModuleNotFoundError" not in detail


@pytest.mark.parametrize("name", ["legacy.doc", "legacy.ppt"])
def test_http_preview_still_rejects_other_legacy_office_formats(tmp_path, preview_client, name):
    workspace = _workspace_with(tmp_path, name, b"\x00")

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": name},
    )

    assert response.status_code == 415


def test_http_preview_rejects_oversized_xls(tmp_path, preview_client):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    oversized = workspace / "huge.xls"
    with oversized.open("wb") as stream:
        stream.seek(MAX_PREVIEW_BYTES)
        stream.write(b"\x00")

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "huge.xls"},
    )

    assert response.status_code == 413


# --------------------------------------------------------------------------- #
# Existing spreadsheet/text formats do not regress
# --------------------------------------------------------------------------- #


def test_http_xlsx_preview_still_uses_the_existing_path(tmp_path, preview_client):
    openpyxl = pytest.importorskip("openpyxl")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Totals"
    sheet["A1"] = "Amount"
    sheet["A2"] = 42
    workbook.save(workspace / "data.xlsx")

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "data.xlsx"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-atlas-preview-mode"] == "office-html"
    assert "<h2>Totals</h2>" in response.text
    assert "<td>42</td>" in response.text


@pytest.mark.parametrize("name", ["data.csv", "data.tsv"])
def test_csv_tsv_remain_raw_text_and_are_not_pretended_office(tmp_path, preview_client, name):
    payload = (
        b"name,value\nalpha,1\nbeta,2\n" if name.endswith(".csv")
        else b"name\tvalue\nalpha\t1\n"
    )
    workspace = _workspace_with(tmp_path, name, payload)

    preview = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": name},
    )
    raw = preview_client.get(
        "/api/workspace/raw", params={"root": str(workspace), "path": name},
    )

    assert preview.status_code == 415
    assert raw.status_code == 200
    assert raw.content == payload
