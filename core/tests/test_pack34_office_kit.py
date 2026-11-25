"""PACK-34: unified Office kit, workbook recalculation, page rendering, add-in guards.

Every case is a unit test. Engine-dependent paths (LibreOffice, Excel COM) are
exercised with injected backends because this machine has neither, while the
PDF raster pipeline is covered for real through :mod:`reportlab` + ``pdftoppm``.
The add-in cases start the real Node HTTPS server (when node and openssl exist)
and import its static resolver for the private-key bypass matrix.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from atlas import office
from atlas.office import engine, office_kit

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ADDIN = _REPO_ROOT / "office-addin"


# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #


def _xlsx_with_formulas(path: Path) -> Path:
    """A real .xlsx whose formula cells have no cached value, like openpyxl writes."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet["A1"] = 1
    sheet["A2"] = 2
    sheet["A3"] = 3
    sheet["A4"] = "=SUM(A1:A3)"
    sheet["B1"] = "=1/0"
    workbook.save(path)
    return path


def _inject_cached_values(path: Path, values: dict[str, str]) -> None:
    """Rewrite sheet1.xml so openpyxl sees engine-style cached formula results."""
    temporary = path.with_suffix(".patched.xlsx")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(
        temporary, "w", zipfile.ZIP_DEFLATED,
    ) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                for coordinate, cached in values.items():
                    if cached.startswith("#"):
                        text = re.sub(
                            rf'<c r="{coordinate}"([^>]*)>',
                            rf'<c r="{coordinate}"\1 t="e">',
                            text, count=1,
                        )
                    pattern = (
                        rf'(<c r="{coordinate}"[^>]*><f>[^<]*</f>)'
                        rf"(?:<v\s*/>|<v></v>)?"
                    )
                    replaced = re.sub(
                        pattern, rf"\1<v>{cached}</v>", text, count=1,
                    )
                    assert replaced != text, f"formula cell {coordinate} was not found"
                    text = replaced
                data = text.encode("utf-8")
            target.writestr(item, data)
    shutil.move(temporary, path)


def _make_pdf(path: Path, pages: int) -> Path:
    reportlab = pytest.importorskip("reportlab.pdfgen.canvas")
    canvas = reportlab.Canvas(str(path))
    for index in range(pages):
        canvas.drawString(72, 720, f"Atlas page {index + 1}")
        canvas.showPage()
    canvas.save()
    return path


class _FakeRenderer:
    """Minimal renderer protocol double that writes real PNGs through Pillow."""

    name = "fake-renderer"

    def __init__(self, pages: int = 3, *, fail_on: int | None = None) -> None:
        self.pages = pages
        self.fail_on = fail_on
        self.rendered: list[int] = []

    def prepare(self, source: Path, scratch: Path) -> Path:
        return source

    def page_count(self, pdf: Path) -> int:
        return self.pages

    def render_page(self, pdf: Path, page: int, dpi: int, out_path: Path) -> tuple[int, int]:
        if self.fail_on is not None and page == self.fail_on:
            raise subprocess.TimeoutExpired(cmd=["fake-renderer"], timeout=1)
        from PIL import Image

        width, height = max(8, dpi), max(8, dpi // 2)
        Image.new("RGB", (width, height), (32, 64, 96)).save(out_path, format="PNG")
        self.rendered.append(page)
        return width, height


@pytest.fixture
def api_client(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api.app_services import AppServices
    from atlas.api.office_router import router

    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(router)
    with TestClient(app) as client:
        yield client


# --------------------------------------------------------------------------- #
# Single import surface
# --------------------------------------------------------------------------- #


def test_office_is_one_package_and_the_old_module_is_gone():
    import atlas.office as package

    atlas_dir = Path(package.__file__).resolve().parent
    assert atlas_dir.name == "office"
    assert (atlas_dir / "__init__.py").is_file()
    assert not (atlas_dir.parent / "office.py").exists(), "office.py would shadow the package"
    assert (atlas_dir / "kit.py").is_file()
    assert (atlas_dir / "engine.py").is_file()
    assert (atlas_dir / "preview.py").is_file()


def test_libreoffice_is_a_true_alias_of_the_package_engine():
    import atlas.libreoffice as legacy

    assert legacy is engine, "legacy names must share one module namespace"
    for name in (
        "find_soffice", "_run", "convert", "convert_to_path", "export_pdf",
        "recalculate", "render", "status", "probe", "_EXPORTABLE", "_RENDERABLE",
        "_TIMEOUT_SECONDS", "subprocess",
    ):
        assert hasattr(legacy, name), name


def test_package_reexports_the_whole_public_surface():
    from atlas.office import preview

    for name in (
        "MAX_PREVIEW_BYTES", "MAX_OOXML_TEXT_CHARS", "OfficeDependencyMissingError",
        "create_document", "create_spreadsheet", "create_presentation", "read_office",
        "render_office", "render_isolated_preview",
    ):
        assert hasattr(office, name), name
    assert office.render_office is preview.render_office
    assert office.office_kit is office_kit
    for name in ("convert", "recalculate", "render_images", "inspect"):
        assert callable(getattr(office, name))


def test_probe_engines_reports_every_probed_path_and_reason(monkeypatch):
    monkeypatch.setattr(engine, "find_soffice", lambda: None)
    monkeypatch.setattr(
        engine, "excel_com_available", lambda: (False, "Excel.Application is not registered"),
    )
    probed = office_kit.probe_engines()

    libreoffice = probed["libreoffice"]
    assert libreoffice["available"] is False
    assert libreoffice["path_lookup"] == {"soffice": None, "libreoffice": None}
    assert len(libreoffice["candidates"]) >= 4
    assert all(item["exists"] is False for item in libreoffice["candidates"])
    assert libreoffice["command"][0] == "soffice"
    assert probed["excel_com"]["reason"] == "Excel.Application is not registered"
    assert len(probed["pdf_rasterizer"]["attempts"]) == 3


# --------------------------------------------------------------------------- #
# Recalculation: probe failure, same-format round-trip, verification, timeout
# --------------------------------------------------------------------------- #


def test_recalculate_without_engine_returns_engine_unavailable(monkeypatch, tmp_path):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(engine, "find_soffice", lambda: None)
    monkeypatch.setattr(
        engine, "excel_com_available", lambda: (False, "Excel.Application is not registered"),
    )

    result = office.recalculate(source, root=str(tmp_path))

    assert result["status"] == "error"
    assert result["code"] == "engine_unavailable"
    assert result["probed"]["libreoffice"]["available"] is False
    assert result["probed"]["excel_com"]["available"] is False
    assert result["output_path"].endswith("book-recalculated.xlsx")
    assert not Path(result["output_path"]).exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


def test_recalculate_libreoffice_roundtrip_uses_ods_pivot_and_verifies(monkeypatch, tmp_path):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")
    calls: list[tuple[str, str]] = []

    def fake_convert(source_path, *, target="pdf", out_dir=None, timeout=180):
        calls.append((Path(source_path).suffix, target))
        destination = Path(out_dir) / f"{Path(source_path).stem}.{target}"
        if target == "ods":
            destination.write_bytes(b"fake-ods")
        else:
            _xlsx_with_formulas(destination)
            _inject_cached_values(destination, {"A4": "6", "B1": "#DIV/0!"})
        return {"ok": True, "path": str(destination), "bytes": destination.stat().st_size,
                "target": target}

    monkeypatch.setattr(engine, "find_soffice", lambda: "fake-soffice")
    monkeypatch.setattr(engine, "convert", fake_convert)

    result = office.recalculate(source, root=str(tmp_path))

    assert result["status"] == "ok", result
    assert result["engine"] == "libreoffice"
    assert calls == [(".xlsx", "ods"), (".ods", "xlsx")]
    output = Path(result["output_path"])
    assert output.is_file() and output.suffix == ".xlsx"
    assert result["updated_cells"] == 2
    assert result["formula_cells"] == 2
    errors = {(item["sheet"], item["cell"], item["value"]) for item in result["errors"]}
    assert ("Data", "B1", "#DIV/0!") in errors
    verification = result["verification"]
    assert verification["formulas_preserved"] is True
    assert verification["cached_before"] == 0
    assert verification["cached_after"] == 2


def test_recalculate_of_ods_output_pivots_through_xlsx(tmp_path, monkeypatch):
    source = tmp_path / "legacy.ods"
    source.write_bytes(b"fake-ods")
    destination = tmp_path / "legacy-recalculated.ods"
    calls: list[str] = []

    def fake_convert(source_path, *, target="pdf", out_dir=None, timeout=180):
        calls.append(target)
        produced = Path(out_dir) / f"{Path(source_path).stem}.{target}"
        produced.write_bytes(b"pivot")
        return {"ok": True, "path": str(produced), "bytes": 5, "target": target}

    monkeypatch.setattr(engine, "convert", fake_convert)
    office_kit._libreoffice_recalculate(source, destination, "ods", 30)

    assert calls == ["xlsx", "ods"]
    assert destination.read_bytes() == b"pivot"


def test_recalculate_xlsx_to_ods_changes_container_in_one_export(tmp_path, monkeypatch):
    source = tmp_path / "legacy.xlsx"
    source.write_bytes(b"fake-xlsx")
    destination = tmp_path / "legacy-recalculated.ods"
    calls: list[str] = []

    def fake_convert(source_path, *, target="pdf", out_dir=None, timeout=180):
        calls.append(target)
        produced = Path(out_dir) / f"{Path(source_path).stem}.{target}"
        produced.write_bytes(b"single-hop")
        return {"ok": True, "path": str(produced), "bytes": 11, "target": target}

    monkeypatch.setattr(engine, "convert", fake_convert)
    office_kit._libreoffice_recalculate(source, destination, "ods", 30)

    assert calls == ["ods"]
    assert destination.read_bytes() == b"single-hop"


def test_recalculate_falls_back_to_the_next_available_engine(tmp_path):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")

    def broken(source_path, destination, format_name, timeout):
        raise RuntimeError("LibreOffice produced no workbook")

    def working(source_path, destination, format_name, timeout):
        _xlsx_with_formulas(destination)
        _inject_cached_values(destination, {"A4": "6"})

    result = office.recalculate(
        source, root=str(tmp_path), engines={"libreoffice": broken, "excel_com": working},
    )

    assert result["status"] == "ok", result
    assert result["engine"] == "excel_com"
    assert result["updated_cells"] == 1


def test_recalculate_timeout_removes_the_partial_output(tmp_path):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")

    def slow(source_path, destination, format_name, timeout):
        destination.write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout)

    result = office.recalculate(source, root=str(tmp_path), timeout=5,
                                engines={"libreoffice": slow})

    assert result["status"] == "error"
    assert result["code"] == "timeout"
    assert not Path(result["output_path"]).exists()


# --------------------------------------------------------------------------- #
# render_images: real PDF pipeline, selection/DPI rules, boundaries, timeout
# --------------------------------------------------------------------------- #


def test_render_images_renders_real_pdf_pages_with_a_manifest(tmp_path):
    source = _make_pdf(tmp_path / "deck.pdf", 3)

    result = office.render_images(
        source, root=str(tmp_path), out_dir="renders", pages=[1, 3], dpi=72,
    )

    assert result["status"] == "ok", result
    assert result["page_count"] == 3
    assert result["dpi"] == 72
    assert [image["page"] for image in result["images"]] == [1, 3]
    for image in result["images"]:
        png = Path(image["path"])
        assert png.is_file() and png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert image["width"] > 0 and image["height"] > 0
        assert image["bytes"] == png.stat().st_size
        assert Path(image["path"]).parent == tmp_path / "renders"
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["page_count"] == 3
    assert manifest["dpi"] == 72
    assert [entry["file"] for entry in manifest["images"]] == ["page-001.png", "page-003.png"]
    assert not Path(tmp_path / "renders" / "page-002.png").exists()


def test_render_images_accepts_a_range_string_and_caps_dpi(tmp_path):
    source = _make_pdf(tmp_path / "doc.pdf", 2)

    ranged = office.render_images(source, root=str(tmp_path), out_dir="range", pages="1-2", dpi=300)
    assert ranged["status"] == "ok"
    assert [image["page"] for image in ranged["images"]] == [1, 2]

    too_high = office.render_images(source, root=str(tmp_path), out_dir="high", dpi=301)
    assert too_high["code"] == "invalid_request"
    too_low = office.render_images(source, root=str(tmp_path), out_dir="low", dpi=23)
    assert too_low["code"] == "invalid_request"
    repeated = office.render_images(source, root=str(tmp_path), out_dir="dupe", pages=[1, 1])
    assert repeated["code"] == "invalid_request"


def test_render_images_refuses_paths_outside_the_root(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    source = _make_pdf(root / "doc.pdf", 1)

    for out_dir in ("../escaped", str(tmp_path / "absolute-outside")):
        result = office.render_images(source, root=str(root), out_dir=out_dir)
        assert result["status"] == "error"
        assert result["code"] == "invalid_path"
        assert not (tmp_path / "escaped").exists()
        assert not (tmp_path / "absolute-outside").exists()

    shared = office.render_images(source, root=str(root), out_dir=".")
    assert shared["code"] == "invalid_path", "rendering into the source directory would be unsafe"

    escaping_source = office.render_images("../doc.pdf", root=str(root), out_dir="out")
    assert escaping_source["code"] == "invalid_path"


def test_render_images_uses_an_injected_renderer_and_manifest_sizes(tmp_path):
    source = tmp_path / "slides.pdf"
    source.write_bytes(b"%PDF-1.4 fake")
    renderer = _FakeRenderer(pages=5)

    result = office.render_images(
        source, root=str(tmp_path), out_dir="fake-out", pages=[2, 4], dpi=40, renderer=renderer,
    )

    assert result["status"] == "ok", result
    assert result["engine"] == "fake-renderer"
    assert renderer.rendered == [2, 4]
    assert [(image["page"], image["width"], image["height"]) for image in result["images"]] == [
        (2, 40, 20), (4, 40, 20),
    ]
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["engine"] == "fake-renderer"
    assert [(item["page"], item["width"]) for item in manifest["images"]] == [(2, 40), (4, 40)]


def test_render_images_timeout_cleans_partial_images(tmp_path):
    source = tmp_path / "slides.pdf"
    source.write_bytes(b"%PDF-1.4 fake")
    renderer = _FakeRenderer(pages=3, fail_on=2)

    result = office.render_images(
        source, root=str(tmp_path), out_dir="timeout-out", renderer=renderer,
    )

    assert result["status"] == "error"
    assert result["code"] == "timeout"
    assert renderer.rendered == [1]
    assert not (tmp_path / "timeout-out").exists(), "partial PNGs must be removed"


def test_render_images_of_office_without_libreoffice_is_engine_unavailable(monkeypatch, tmp_path):
    docx = pytest.importorskip("docx")
    source = tmp_path / "probe.docx"
    document = docx.Document()
    document.add_paragraph("Atlas render probe")
    document.save(source)
    monkeypatch.setattr(engine, "find_soffice", lambda: None)

    result = office.render_images(source, root=str(tmp_path), out_dir="pdf-only")

    assert result["status"] == "error"
    assert result["code"] == "engine_unavailable"
    assert result["probed"]["libreoffice"]["available"] is False
    assert not (tmp_path / "pdf-only").exists()


# --------------------------------------------------------------------------- #
# inspect
# --------------------------------------------------------------------------- #


def test_inspect_xlsx_reports_formulas_cached_values_and_error_cells(tmp_path):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")

    before = office.inspect(source, root=str(tmp_path))
    assert before["status"] == "ok"
    assert before["kind"] == "spreadsheet"
    assert before["sheets"] == ["Data"]
    assert before["formula_cells"] == 2
    assert before["cached_formula_cells"] == 0
    assert before["has_cached_values"] is False
    # A bare formula cell has no error value yet; the literal error is only visible
    # after a calculation, which this file has not been through.
    assert before["error_cells"] == []

    _inject_cached_values(source, {"A4": "6", "B1": "#DIV/0!"})
    after = office.inspect(source, root=str(tmp_path))
    assert after["cached_formula_cells"] == 2
    assert {(item["cell"], item["value"]) for item in after["error_cells"]} == {
        ("B1", "#DIV/0!"),
    }


def test_inspect_docx_and_pptx_report_real_shapes(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_heading("Report", level=1)
    document.add_paragraph("first body")
    document.add_paragraph("second body")
    document.save(tmp_path / "report.docx")

    pptx = pytest.importorskip("pptx")
    presentation = pptx.Presentation()
    for index in range(2):
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = f"Slide {index + 1}"
        presentation.save(tmp_path / "deck.pptx")

    doc = office.inspect(tmp_path / "report.docx", root=str(tmp_path))
    assert doc["status"] == "ok"
    assert doc["kind"] == "document"
    assert doc["paragraphs"] >= 2

    deck = office.inspect(tmp_path / "deck.pptx", root=str(tmp_path))
    assert deck["status"] == "ok"
    assert deck["kind"] == "presentation"
    assert deck["page_count"] == 2


# --------------------------------------------------------------------------- #
# API transport
# --------------------------------------------------------------------------- #


def test_api_inspect_and_render_images(api_client, tmp_path):
    report = _xlsx_with_formulas(tmp_path / "book.xlsx")
    pdf = _make_pdf(tmp_path / "pages.pdf", 2)

    inspected = api_client.post(
        "/api/office/inspect", json={"root": str(tmp_path), "path": report.name},
    )
    assert inspected.status_code == 200, inspected.text
    assert inspected.json()["formula_cells"] == 2

    rendered = api_client.post("/api/office/render-images", json={
        "root": str(tmp_path), "path": pdf.name, "output_dir": "api-renders",
        "pages": "1-2", "dpi": 72,
    })
    assert rendered.status_code == 200, rendered.text
    payload = rendered.json()
    assert payload["status"] == "ok"
    assert [image["page"] for image in payload["images"]] == [1, 2]
    assert Path(payload["manifest_path"]).is_file()

    escaped = api_client.post("/api/office/render-images", json={
        "root": str(tmp_path), "path": pdf.name, "output_dir": "../escape",
    })
    assert escaped.status_code == 400
    assert escaped.json()["detail"]["code"] == "invalid_path"


def test_api_recalculate_without_engine_returns_503_with_probes(api_client, tmp_path, monkeypatch):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")
    monkeypatch.setattr(engine, "find_soffice", lambda: None)
    monkeypatch.setattr(
        engine, "excel_com_available", lambda: (False, "Excel.Application is not registered"),
    )

    response = api_client.post(
        "/api/office/recalculate", json={"root": str(tmp_path), "path": source.name},
    )

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "engine_unavailable"
    assert detail["probed"]["libreoffice"]["available"] is False
    assert detail["probed"]["excel_com"]["available"] is False
    assert not (tmp_path / "book-recalculated.xlsx").exists()


def test_api_convert_without_engine_returns_503(api_client, tmp_path, monkeypatch):
    source = _xlsx_with_formulas(tmp_path / "book.xlsx")
    monkeypatch.setattr(engine, "find_soffice", lambda: None)

    response = api_client.post(
        "/api/office/convert", json={"root": str(tmp_path), "path": source.name},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "engine_unavailable"


class _FakeMemory:
    async def get_conversation(self, conversation_id: str):
        return {"id": conversation_id}


def test_api_handoff_accepts_powerpoint_and_rejects_unknown_hosts():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api.app_services import AppServices
    from atlas.api.office_router import router

    app = FastAPI()
    app.state.services = AppServices(memory=_FakeMemory())
    app.include_router(router)
    with TestClient(app) as client:
        pairing = client.post("/api/office/pairings", json={"conversation_id": "c1"})
        assert pairing.status_code == 200, pairing.text
        code = pairing.json()["pairing_code"]
        paired = client.post("/api/office/pair", json={"pairing_code": code})
        assert paired.status_code == 200, paired.text
        token = paired.json()["session_token"]
        headers = {"X-Atlas-Office-Token": token}

        accepted = client.post("/api/office/context", headers=headers, json={
            "host": "PowerPoint", "document_name": "deck.pptx",
            "address": "shape 3", "selection": "quarterly numbers",
        })
        assert accepted.status_code == 200, accepted.text
        assert accepted.json() == {"queued": True}

        refused = client.post("/api/office/context", headers=headers, json={
            "host": "Outlook", "document_name": "mail", "address": "body", "selection": "x",
        })
        assert refused.status_code == 422
        assert "PowerPoint" in refused.json()["detail"]


# --------------------------------------------------------------------------- #
# Add-in: static resolver and the real HTTPS server
# --------------------------------------------------------------------------- #

_NODE = shutil.which("node")
_OPENSSL = shutil.which("openssl")

_STATIC_EXPECTATIONS = {
    "/taskpane.html": 200,
    "/manifest.xml": 200,
    "/icon-32.png": 200,
    "/certs/localhost-key.pem": 403,
    "/CERTS/localhost-key.pem": 403,
    "/certs/": 403,
    "/certs": 403,
    "/certs%2Flocalhost-key.pem": 403,
    "/%63erts/localhost-key.pem": 403,
    "/certs./localhost-key.pem": 403,
    "/localhost-key.pem": 403,
    "/server.mjs": 404,
    "/generate-icons.mjs": 404,
    "/package.json": 404,
    "/taskpane.html%00.png": 404,
    "/CERT~1/localhost-key.pem": 404,
}


@pytest.mark.skipif(_NODE is None, reason="node is required for the add-in resolver smoke")
def test_addin_static_resolver_denies_private_keys_and_source():
    script = (
        "import { resolveStaticRequest } from "
        + json.dumps((_ADDIN / "server.mjs").as_uri())
        + ";const cases="
        + json.dumps(list(_STATIC_EXPECTATIONS))
        + ";console.log(JSON.stringify(Object.fromEntries(cases.map((p)=>[p,"
        "resolveStaticRequest(p).status]))))"
    )
    completed = subprocess.run(
        [_NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    statuses = json.loads(completed.stdout)
    for path, expected in _STATIC_EXPECTATIONS.items():
        assert statuses[path] == expected, (path, statuses[path])


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(0.2)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(
    _NODE is None or _OPENSSL is None,
    reason="node and openssl are required for the HTTPS add-in smoke",
)
def test_addin_https_server_refuses_the_private_key(tmp_path):
    certificates = tmp_path / "certs"
    certificates.mkdir()
    certificate = certificates / "localhost.pem"
    private_key = certificates / "key.pem"
    prepared = subprocess.run(
        [_OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(private_key), "-out", str(certificate), "-days", "2",
         "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
        capture_output=True, text=True, timeout=120,
    )
    assert prepared.returncode == 0, prepared.stderr[-2000:]

    port = _free_port()
    environment = {
        **os.environ,
        "ATLAS_OFFICE_PORT": str(port),
        "ATLAS_OFFICE_CERT_FILE": str(certificate),
        "ATLAS_OFFICE_KEY_FILE": str(private_key),
        "NO_PROXY": "localhost,127.0.0.1",
        "no_proxy": "localhost,127.0.0.1",
    }
    process = subprocess.Popen(
        [_NODE, "server.mjs"], cwd=_ADDIN, env=environment,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        assert _wait_for_port(port), process.stderr.read()[-2000:] if process.stderr else ""
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context),
        )

        def fetch(path: str) -> tuple[int, str]:
            try:
                with opener.open(f"https://127.0.0.1:{port}{path}", timeout=10) as response:
                    return response.status, response.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as error:
                return error.code, error.read().decode("utf-8", "replace")

        status, body = fetch("/taskpane.html")
        assert status == 200 and "Atlas for Office" in body
        for path, expected in _STATIC_EXPECTATIONS.items():
            if path == "/server.mjs":
                continue
            status, body = fetch(path)
            assert status == expected, (path, status)
        status, body = fetch("/certs/localhost-key.pem")
        assert status == 403 and body.strip() == "Forbidden"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive cleanup
            process.kill()
