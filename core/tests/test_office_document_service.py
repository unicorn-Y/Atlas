"""Document session service: anchors, chunks, viewer state, and save conflicts."""

from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.office_viewer_router import router as office_viewer_router
from atlas.office.document_service import (
    MAX_CHUNK_BYTES,
    MAX_FILE_BYTES,
    DocumentService,
    DocumentServiceError,
    reset_document_service,
)

pytestmark = pytest.mark.unit


def _zip_bytes(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


_DOCX_DOCUMENT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Quarterly Report</w:t></w:r></w:p>
    <w:p><w:r><w:t>Hello world</w:t></w:r></w:p>
    <w:p><w:r><w:t>Third paragraph with searchable needle</w:t></w:r></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>A1</w:t></w:r></w:p></w:tc>
      <w:tc><w:p><w:r><w:t>B1</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
  </w:body>
</w:document>"""

_DOCX_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:rPr><w:b/><w:sz w:val="40"/></w:rPr></w:style>
</w:styles>"""

_PPTX_PRESENTATION = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldSz cx="12192000" cy="6858000"/>
</p:presentation>"""

_PPTX_SLIDE = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
       xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
  <p:cSld><p:spTree>
    <p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
      <p:txBody><a:p><a:r><a:t>Deck title</a:t></a:r></a:p></p:txBody></p:sp>
    <p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="7" name="Table"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>
      <a:graphic><a:graphicData><a:tbl><a:tblGrid><a:gridCol w="457200"/><a:gridCol w="457200"/></a:tblGrid>
        <a:tr><a:tc><a:txBody><a:p><a:r><a:t>A1</a:t></a:r></a:p></a:txBody></a:tc>
          <a:tc><a:txBody><a:p><a:r><a:t>B1</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
        <a:tr><a:tc><a:txBody><a:p><a:r><a:t>A2</a:t></a:r></a:p></a:txBody></a:tc>
          <a:tc><a:txBody><a:p><a:r><a:t>B2</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
      </a:tbl></a:graphicData></a:graphic></p:graphicFrame>
  </p:spTree></p:cSld>
</p:sld>"""


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "report.docx").write_bytes(_zip_bytes({
        "word/document.xml": _DOCX_DOCUMENT,
        "word/styles.xml": _DOCX_STYLES,
    }))
    (tmp_path / "deck.pptx").write_bytes(_zip_bytes({
        "ppt/presentation.xml": _PPTX_PRESENTATION,
        "ppt/slides/slide1.xml": _PPTX_SLIDE,
    }))
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(["Name", "Count"])
    sheet.append(["Tasks", 3])
    workbook.save(tmp_path / "book.xlsx")
    return tmp_path


@pytest.fixture()
def service() -> DocumentService:
    return DocumentService()


def test_docx_outline_anchors_and_text(workspace: Path, service: DocumentService) -> None:
    opened = service.open_document(str(workspace), "report.docx")
    assert opened["kind"] == "document"
    assert opened["path"] == "report.docx"
    assert opened["outline"] == [{"anchor": "p:1", "title": "Quarterly Report", "level": 1}]
    document_id = opened["document_id"]
    text = service.read_text(document_id)
    assert "Hello world" in text["text"]
    assert text["anchor"] == "p:1"
    search = service.search_document(document_id, "needle")
    assert search["matches"][0]["anchor"] == "p:3"
    table = service.read_text(document_id, anchor="t:1")
    assert "A1\tB1" in table["text"]
    with pytest.raises(DocumentServiceError) as error:
        service.show_in_viewer("v", document_id, anchor="p:99")
    assert error.value.code == "invalid_anchor"


def test_pptx_shape_and_table_cell_anchors(workspace: Path, service: DocumentService) -> None:
    opened = service.open_document(str(workspace), "deck.pptx")
    assert opened["kind"] == "presentation"
    assert opened["outline"][0]["anchor"] == "slide:1"
    document_id = opened["document_id"]
    view = service.show_in_viewer("viewer-1", document_id, anchor="slide:1/shape:7/table:R2C2")
    assert view["anchor"] == "slide:1/shape:7/table:R2C2"
    assert service.get_view("viewer-1")["anchor"] == view["anchor"]
    with pytest.raises(DocumentServiceError) as error:
        service.show_in_viewer("viewer-1", document_id, anchor="slide:1/shape:7/table:R9C9")
    assert error.value.code == "invalid_anchor"
    with pytest.raises(DocumentServiceError) as shape_error:
        service.show_in_viewer("viewer-1", document_id, anchor="slide:1/shape:99")
    assert shape_error.value.code == "invalid_anchor"


def test_xlsx_sheet_cell_anchor_and_search(workspace: Path, service: DocumentService) -> None:
    opened = service.open_document(str(workspace), "book.xlsx")
    assert opened["kind"] == "spreadsheet"
    document_id = opened["document_id"]
    assert opened["outline"][0]["anchor"] == "Data!A1"
    view = service.show_in_viewer("sheet-viewer", document_id, anchor="Data!B2")
    assert view["anchor"] == "Data!B2"
    assert "Tasks" in service.read_text(document_id, anchor="Data!B2")["text"]
    assert service.search_document(document_id, "Tasks")["matches"][0]["anchor"] == "Data!A2"
    with pytest.raises(DocumentServiceError) as missing_sheet:
        service.show_in_viewer("sheet-viewer", document_id, anchor="Missing!A1")
    assert missing_sheet.value.code == "invalid_anchor"


def test_chunk_reads_are_capped_and_continue(workspace: Path, service: DocumentService) -> None:
    opened = service.open_document(str(workspace), "report.docx")
    document_id = opened["document_id"]
    first = service.read_chunk(document_id, max_bytes=10)
    assert first["next_token"] is not None
    assert len(base64.b64decode(first["data_base64"])) == 10
    second = service.read_chunk(token=first["next_token"], max_bytes=MAX_CHUNK_BYTES * 4)
    assert second["offset"] == 10
    assert second["max_chunk_bytes"] == MAX_CHUNK_BYTES
    with pytest.raises(DocumentServiceError):
        service.read_chunk(document_id, offset=-1)


def test_check_and_save_conflict(workspace: Path, service: DocumentService) -> None:
    opened = service.open_document(str(workspace), "report.docx")
    document_id = opened["document_id"]
    assert service.check_document(document_id)["changed"] is False
    path = workspace / "report.docx"
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    changed = service.check_document(document_id)
    assert changed["changed"] is True
    with pytest.raises(DocumentServiceError) as conflict:
        service.save_document(str(workspace), "report.docx", b"new bytes", base_revision=opened["revision"])
    assert conflict.value.code == "stale_revision"
    saved = service.save_document(str(workspace), "report.docx", b"new bytes", base_revision=changed["revision"])
    assert saved["saved"] is True
    assert path.read_bytes() == b"new bytes"
    with pytest.raises(DocumentServiceError) as required:
        service.save_document(str(workspace), "report.docx", b"x", base_revision=None)
    assert required.value.code == "invalid_request"


def test_file_limits_and_path_escape(workspace: Path, service: DocumentService) -> None:
    big = workspace / "big.docx"
    with big.open("wb") as handle:
        handle.truncate(MAX_FILE_BYTES + 1)
    with pytest.raises(DocumentServiceError) as too_large:
        service.open_document(str(workspace), "big.docx")
    assert too_large.value.code == "too_large"
    with pytest.raises(DocumentServiceError) as escape:
        service.open_document(str(workspace), "../outside.docx")
    assert escape.value.code == "invalid_path"


def test_viewer_router_roundtrip(workspace: Path) -> None:
    reset_document_service()
    app = FastAPI()
    app.include_router(office_viewer_router, prefix="/api/office")
    with TestClient(app) as client:
        opened = client.post("/api/office/viewer/open", json={"root": str(workspace), "path": "report.docx"}).json()
        document_id = opened["document_id"]
        assert opened["outline"][0]["anchor"] == "p:1"
        read = client.post("/api/office/viewer/read", json={"document_id": document_id, "max_bytes": 8}).json()
        assert len(base64.b64decode(read["data_base64"])) == 8
        shown = client.post("/api/office/viewer/show", json={
            "viewer_id": "panel", "document_id": document_id, "anchor": "p:2",
        }).json()
        assert shown["anchor"] == "p:2"
        view = client.get("/api/office/viewer/view", params={"viewer_id": "panel", "document_id": document_id}).json()
        assert view["anchor"] == "p:2"
        reported = client.post("/api/office/viewer/report", json={
            "viewer_id": "panel", "document_id": document_id, "anchor": "p:3", "selection": "needle",
        }).json()
        assert reported["selection"] == "needle"
        invalid = client.post("/api/office/viewer/show", json={
            "viewer_id": "panel", "document_id": document_id, "anchor": "p:99",
        })
        assert invalid.status_code == 422
        assert invalid.json()["detail"]["code"] == "invalid_anchor"
    reset_document_service()
