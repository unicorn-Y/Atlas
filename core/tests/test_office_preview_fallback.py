"""Office preview must stay useful when python-docx or python-pptx is absent.

The product entry is ``GET /api/workspace/preview`` -> ``render_isolated_preview`` ->
``isolated_preview_worker.py`` -> ``render_office``. These tests build real OOXML
packages with ``zipfile`` and drive either the HTTP route or the isolated worker, so
the fallback is exercised where it actually runs.
"""

from __future__ import annotations

import io
import subprocess
import sys
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas import office
from atlas.office import MAX_OOXML_TEXT_CHARS, MAX_PREVIEW_BYTES, render_office

pytestmark = pytest.mark.unit


def _zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _write_zip(path: Path, files: dict[str, bytes | str]) -> None:
    path.write_bytes(_zip_bytes(files))


def _docx_files(document_xml: bytes | None = None) -> dict[str, bytes | str]:
    return {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
            '2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ),
        "word/document.xml": document_xml if document_xml is not None else _rich_docx_xml(),
    }


def _rich_docx_xml() -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:body>"
        b'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        b"<w:r><w:t>Quarterly Report</w:t></w:r></w:p>"
        b'<w:p><w:r><w:t xml:space="preserve">Hello &lt;World&gt; &amp; friends</w:t></w:r></w:p>'
        b'<w:p><w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
        b"<w:r><w:t>Budget</w:t></w:r></w:p>"
        b"<w:tbl>"
        b"<w:tr><w:tc><w:p><w:r><w:t>Name</w:t></w:r></w:p></w:tc>"
        b"<w:tc><w:p><w:r><w:t>Count</w:t></w:r></w:p></w:tc></w:tr>"
        b"<w:tr><w:tc><w:p><w:r><w:t>Tasks</w:t></w:r></w:p></w:tc>"
        b"<w:tc><w:p><w:r><w:t>3</w:t></w:r></w:p></w:tc></w:tr>"
        b"</w:tbl>"
        b"</w:body></w:document>"
    )


def _slide_xml(title: str, body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title 1"/><p:cNvSpPr/>'
        '<p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
        f"<p:txBody><a:bodyPr/><a:p><a:r><a:t>{title}</a:t></a:r></a:p></p:txBody></p:sp>"
        '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Content 2"/><p:cNvSpPr/>'
        '<p:nvPr><p:ph idx="1"/></p:nvPr></p:nvSpPr>'
        f"<p:txBody><a:bodyPr/><a:p><a:r><a:t>{body}</a:t></a:r></a:p></p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>"
    ).encode()


def _pptx_files() -> dict[str, bytes | str]:
    return {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
            '2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            "</Relationships>"
        ),
        "ppt/presentation.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'
        ),
        # Deliberately out of lexical order: numeric order must win.
        "ppt/slides/slide10.xml": _slide_xml("Slide Ten", "Tenth body"),
        "ppt/slides/slide2.xml": _slide_xml("Slide Two", "First body"),
    }


def _block_office_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Force the isolated worker to run with docx/pptx unimportable."""
    shim = tmp_path / "worker_without_office_deps.py"
    shim.write_text(
        "import runpy\n"
        "import sys\n"
        "sys.modules['docx'] = None\n"
        "sys.modules['pptx'] = None\n"
        "worker = sys.argv[1]\n"
        "sys.argv = [worker, *sys.argv[2:]]\n"
        "runpy.run_path(worker, run_name='__main__')\n",
        encoding="utf-8",
    )
    real_run = subprocess.run

    def run_with_blocked_dependencies(args, **kwargs):
        # args = [python, "-I", worker, source, suffix, renderer]; the shim takes over
        # the worker's argv slot, so both leading interpreter flags are dropped.
        return real_run([sys.executable, "-I", str(shim), *args[2:]], **kwargs)

    monkeypatch.setattr(office, "subprocess", SimpleNamespace(run=run_with_blocked_dependencies))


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


# --------------------------------------------------------------------------- #
# Direct renderer: fallback output and the primary parser's priority
# --------------------------------------------------------------------------- #


def test_docx_fallback_renders_headings_paragraphs_and_tables(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)

    html = render_office(_zip_bytes(_docx_files()), ".docx")

    assert "<h1>Quarterly Report</h1>" in html
    assert "<h2>Budget</h2>" in html
    assert "<p>Hello &lt;World&gt; &amp; friends</p>" in html
    assert "<table><tbody>" in html
    assert "<td>Name</td>" in html and "<td>Tasks</td>" in html and "<td>3</td>" in html
    # Table cell text is rendered once, as a cell, not duplicated as body paragraphs.
    assert html.count("Name") == 1
    assert "<script" not in html.casefold()
    assert "ModuleNotFoundError" not in html


def test_pptx_fallback_reads_slides_in_numeric_order(monkeypatch):
    monkeypatch.setitem(sys.modules, "pptx", None)

    html = render_office(_zip_bytes(_pptx_files()), ".pptx")

    assert '<section class="slide" data-slide="1">' in html
    assert '<section class="slide" data-slide="2">' in html
    assert html.index("Slide Two") < html.index("Slide Ten")
    assert "First body" in html and "Tenth body" in html


def test_docx_primary_parser_is_preferred_when_importable(monkeypatch):
    paragraph = SimpleNamespace(text="PRIMARY-DOCX", style=SimpleNamespace(name="Normal"))
    document = SimpleNamespace(
        paragraphs=[paragraph], tables=[], part=SimpleNamespace(rels={}),
    )
    module = types.ModuleType("docx")
    module.Document = lambda _stream: document
    monkeypatch.setitem(sys.modules, "docx", module)

    assert "PRIMARY-DOCX" in render_office(b"not a zip", ".docx")


def test_pptx_primary_parser_is_preferred_when_importable(monkeypatch):
    title = SimpleNamespace(text="PRIMARY-PPTX", shape_id=7)

    class _Shapes(list):
        pass

    shapes = _Shapes([title])
    shapes.title = title
    presentation = SimpleNamespace(slides=[SimpleNamespace(shapes=shapes)])
    module = types.ModuleType("pptx")
    module.Presentation = lambda _stream: presentation
    monkeypatch.setitem(sys.modules, "pptx", module)

    assert "PRIMARY-PPTX" in render_office(b"not a zip", ".pptx")


# --------------------------------------------------------------------------- #
# Bounds: traversal, member count, text length
# --------------------------------------------------------------------------- #


def test_docx_fallback_failure_mentions_dependency_missing_instead_of_module_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)
    payload = _zip_bytes({"word/styles.xml": b"<x/>"})

    with pytest.raises(ValueError, match="dependency_missing:.*word/document.xml"):
        render_office(payload, ".docx")


def test_xlsx_without_openpyxl_reports_dependency_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "openpyxl", None)

    with pytest.raises(ValueError, match="dependency_missing:.*openpyxl"):
        render_office(b"not a zip", ".xlsx")


def test_docx_fallback_rejects_path_traversal_members(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)
    payload = _zip_bytes({**_docx_files(), "../escape.txt": b"x"})

    with pytest.raises(ValueError, match="不安全的包内路径"):
        render_office(payload, ".docx")


def test_docx_fallback_rejects_too_many_members(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)
    files = _docx_files()
    files.update({f"word/media/{index}.bin": b"" for index in range(office.MAX_OOXML_MEMBERS)})

    with pytest.raises(ValueError, match="成员过多"):
        render_office(_zip_bytes(files), ".docx")


def test_docx_fallback_truncates_excessive_text(monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)
    long_paragraph = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>"
        + "A" * (MAX_OOXML_TEXT_CHARS + 5000)
        + "</w:t></w:r></w:p></w:body></w:document>"
    ).encode("utf-8")

    html = render_office(_zip_bytes(_docx_files(long_paragraph)), ".docx")

    assert "预览已截断" in html
    assert html.count("A") <= MAX_OOXML_TEXT_CHARS


# --------------------------------------------------------------------------- #
# The real HTTP route + isolated worker
# --------------------------------------------------------------------------- #


def test_http_docx_preview_uses_fallback_without_python_docx(
    tmp_path, preview_client, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_zip(workspace / "brief.docx", _docx_files())
    _block_office_dependencies(monkeypatch, tmp_path)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "brief.docx"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-atlas-preview-mode"] == "office-html"
    assert response.headers["x-atlas-preview-isolated"] == "true"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert "Quarterly Report" in response.text
    assert "<td>Tasks</td>" in response.text and "<td>3</td>" in response.text


def test_http_pptx_preview_uses_fallback_without_python_pptx(
    tmp_path, preview_client, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_zip(workspace / "deck.pptx", _pptx_files())
    _block_office_dependencies(monkeypatch, tmp_path)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "deck.pptx"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["x-atlas-preview-mode"] == "office-html"
    assert "Slide Two" in response.text and "First body" in response.text
    assert response.text.index("Slide Two") < response.text.index("Slide Ten")


def test_http_preview_rejects_an_unsafe_zip_member(
    tmp_path, preview_client, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_zip(workspace / "tampered.docx", {**_docx_files(), "../escape.txt": b"x"})
    _block_office_dependencies(monkeypatch, tmp_path)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "tampered.docx"},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "不安全的包内路径" in detail
    assert "ModuleNotFoundError" not in detail


@pytest.mark.parametrize("name", ["legacy.doc", "legacy.ppt"])
def test_http_preview_legacy_formats_report_missing_converter(
    tmp_path, preview_client, name, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / name).write_bytes(b"\x00")
    monkeypatch.setattr(
        "atlas.office.convert",
        lambda *_args, **_kwargs: {
            "status": "error",
            "error": "LibreOffice is not installed; conversion needs soffice.",
        },
    )

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": name},
    )

    assert response.status_code == 422
    assert "LibreOffice" in response.json()["detail"]


def test_http_preview_rejects_oversized_office_file(tmp_path, preview_client):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    oversized = workspace / "huge.docx"
    with oversized.open("wb") as stream:
        stream.seek(MAX_PREVIEW_BYTES)
        stream.write(b"\x00")

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "huge.docx"},
    )

    assert response.status_code == 413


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


# --------------------------------------------------------------------------- #
# Legacy .doc/.ppt: convert through the Office kit, then use the same preview
# --------------------------------------------------------------------------- #


def test_http_doc_preview_converts_through_office_kit(
    tmp_path, preview_client, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "legacy.doc").write_bytes(b"legacy binary")
    converted = _zip_bytes(_docx_files())
    calls: list[tuple[Path, str]] = []

    def fake_convert(source, *, target, out_dir, **_kwargs):
        calls.append((Path(source), target))
        output = Path(out_dir) / f"legacy.{target}"
        output.write_bytes(converted)
        return {"status": "ok", "output_path": str(output), "format": target}

    monkeypatch.setattr("atlas.office.convert", fake_convert)
    _block_office_dependencies(monkeypatch, tmp_path)

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "legacy.doc"},
    )

    assert response.status_code == 200, response.text
    assert calls and calls[0][1] == "docx"
    assert "Quarterly Report" in response.text


def test_http_doc_preview_reports_missing_converter(
    tmp_path, preview_client, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "legacy.doc").write_bytes(b"legacy binary")

    monkeypatch.setattr(
        "atlas.office.convert",
        lambda *_args, **_kwargs: {
            "status": "error",
            "error": "LibreOffice is not installed; conversion needs soffice.",
        },
    )

    response = preview_client.get(
        "/api/workspace/preview", params={"root": str(workspace), "path": "legacy.doc"},
    )

    assert response.status_code == 422
    assert "LibreOffice" in response.json()["detail"]
