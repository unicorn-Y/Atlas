"""Native XLSX chart engine and PPTX design templates (no Office install needed)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.office_router import router as office_router
from atlas.office import EXTERNAL_OFFICE_ASSETS
from atlas.office.pptx_design import (
    DESIGN_TEMPLATES,
    EXTERNAL_DESIGN_ASSETS,
    PptxDesignError,
    apply_template,
    create_presentation_from_template,
    get_template,
    list_templates,
    read_design,
)
from atlas.office.xlsx_charts import (
    EXTERNAL_CHART_ASSETS,
    ChartSeries,
    ChartSpec,
    XlsxChartError,
    add_chart,
    list_charts,
    render_svg,
)

pytestmark = pytest.mark.unit


def _workbook(path: Path) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(["Month", "Revenue", "Cost"])
    for row in (("Jan", 10, 4), ("Feb", 20, 9), ("Mar", 15, 6)):
        sheet.append(list(row))
    workbook.save(path)
    return path


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(office_router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# XLSX charts
# ---------------------------------------------------------------------------


def test_add_chart_writes_a_real_chart_part_and_reads_back(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "report.xlsx")
    result = add_chart(path, ChartSpec(
        chart_type="bar",
        title="Quarterly revenue",
        categories_range="Data!A2:A4",
        series=(ChartSeries(name="Revenue", values_range="Data!B2:B4"),),
        anchor="E2",
    ))
    assert result["status"] == "ok"
    assert result["chart_part"] == "xl/charts/chart1.xml"
    assert result["chart"]["points"] == 3

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        assert "xl/charts/chart1.xml" in names
        assert "xl/drawings/drawing1.xml" in names
        assert "xl/drawings/_rels/drawing1.xml.rels" in names
        content_types = archive.read("[Content_Types].xml").decode("utf-8")
        assert "/xl/charts/chart1.xml" in content_types
        assert "/xl/drawings/drawing1.xml" in content_types
        worksheet = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "drawing" in worksheet
        sheet_rels = archive.read("xl/worksheets/_rels/sheet1.xml.rels").decode("utf-8")
        assert "../drawings/drawing1.xml" in sheet_rels

    charts = list_charts(path)
    assert charts["count"] == 1
    chart = charts["charts"][0]
    assert chart["chart_type"] == "bar"
    assert chart["title"] == "Quarterly revenue"
    assert chart["series"] == [{"name": "Revenue", "values": [10.0, 20.0, 15.0]}]

    # The workbook still opens and its cells are untouched (openpyxl ignores
    # the drawing/chart parts; the data lives where it always did).
    from openpyxl import load_workbook

    reopened = load_workbook(path)
    try:
        assert reopened["Data"]["B2"].value == 10
        assert reopened.sheetnames == ["Data"]
    finally:
        reopened.close()


def test_multiple_charts_get_distinct_parts_and_types(tmp_path: Path) -> None:
    path = _workbook(tmp_path / "multi.xlsx")
    add_chart(path, ChartSpec(
        chart_type="line", title="Trend",
        categories=("Jan", "Feb", "Mar"),
        series=(ChartSeries(name="Revenue", values=(10, 20, 15)),),
        anchor="E2",
    ))
    add_chart(path, ChartSpec(
        chart_type="pie", title="Mix",
        categories=("Rent", "Food"),
        series=(ChartSeries(name="Spend", values=(70, 30)),),
        anchor="E20",
    ), sheet="Data")
    charts = list_charts(path)["charts"]
    assert [item["chart_type"] for item in charts] == ["line", "pie"]
    assert [item["part"] for item in charts] == [
        "xl/charts/chart1.xml", "xl/charts/chart2.xml",
    ]


def test_chart_spec_rejects_invalid_input(tmp_path: Path) -> None:
    with pytest.raises(XlsxChartError):
        ChartSpec(chart_type="radar", series=(ChartSeries(values=(1,)),))
    with pytest.raises(XlsxChartError):
        ChartSpec(series=())
    with pytest.raises(XlsxChartError):
        ChartSpec(series=(ChartSeries(values=(1,)),), anchor="not-a-cell")
    with pytest.raises(XlsxChartError):
        ChartSpec.from_dict({"series": [{"values": ["x"]}]})

    path = _workbook(tmp_path / "bad.xlsx")
    with pytest.raises(XlsxChartError) as captured:
        add_chart(path, ChartSpec(series=(ChartSeries(values=(1,)),)), sheet="Missing")
    assert captured.value.code == "not_found"

    bad_values = tmp_path / "bad-values.xlsx"
    _workbook(bad_values)
    with pytest.raises(XlsxChartError):
        add_chart(bad_values, ChartSpec(
            categories_range="Data!A2:A3",
            series=(ChartSeries(name="s", values_range="Data!A2:A3"),),
        ))
    with pytest.raises(XlsxChartError) as unsupported:
        add_chart(tmp_path / "notes.txt", ChartSpec(series=(ChartSeries(values=(1,)),)))
    assert unsupported.value.code in {"unsupported_format", "input_missing"}


def test_render_svg_is_deterministic_and_local(tmp_path: Path) -> None:
    spec = ChartSpec(
        chart_type="line", title="Trend",
        categories=("a", "b", "c"),
        series=(ChartSeries(name="s", values=(1, 3, 2)),),
    )
    first = render_svg(spec)
    second = render_svg(spec)
    assert first == second
    assert first.startswith("<svg")
    assert "polyline" in first
    assert "Trend" in first
    pie = render_svg(ChartSpec(
        chart_type="pie", series=(ChartSeries(values=(1, 1)),),
    ))
    assert "<path" in pie


def test_chart_endpoints_round_trip(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _workbook(workspace / "book.xlsx")
    client = _client()

    created = client.post("/api/office/xlsx/charts", json={
        "root": str(workspace),
        "path": "book.xlsx",
        "chart": {
            "chart_type": "bar",
            "title": "Via API",
            "categories_range": "Data!A2:A4",
            "series": [{"name": "Revenue", "values_range": "Data!B2:B4"}],
            "anchor": "E2",
        },
    })
    assert created.status_code == 200, created.text
    assert created.json()["chart_part"] == "xl/charts/chart1.xml"

    listed = client.get("/api/office/xlsx/charts", params={
        "root": str(workspace), "path": "book.xlsx",
    })
    assert listed.status_code == 200
    assert listed.json()["charts"][0]["title"] == "Via API"

    escaped = client.get("/api/office/xlsx/charts", params={
        "root": str(workspace), "path": "../outside.xlsx",
    })
    assert escaped.status_code == 422
    invalid = client.post("/api/office/xlsx/charts", json={
        "root": str(workspace), "path": "book.xlsx", "chart": {"chart_type": "radar"},
    })
    assert invalid.status_code == 422


# ---------------------------------------------------------------------------
# PPTX design templates
# ---------------------------------------------------------------------------


def test_template_catalogue_is_stable_and_named(tmp_path: Path) -> None:
    templates = list_templates()
    assert [item["template_id"] for item in templates] == [
        item.template_id for item in DESIGN_TEMPLATES
    ]
    assert len({item["template_id"] for item in templates}) == len(templates)
    assert get_template("atlas-paper").heading_font == "Georgia"
    with pytest.raises(PptxDesignError):
        get_template("does-not-exist")


def test_create_presentation_from_template_applies_design(tmp_path: Path) -> None:
    from pptx import Presentation

    path = tmp_path / "deck.pptx"
    result = create_presentation_from_template(
        path,
        [
            {"title": "Q3 review", "bullets": ["Revenue up", "Costs flat"], "notes": "speaker note"},
            {"title": "Next steps", "bullets": ["Ship it"]},
        ],
        "atlas-aurora",
        title="Quarterly deck",
    )
    assert result["status"] == "ok"
    assert result["slides"] == 2

    deck = Presentation(path)
    first = deck.slides[0]
    assert str(first.background.fill.fore_color.rgb) == "0B1020"
    names = [shape.name for shape in first.shapes]
    assert "Atlas Title" in names
    assert "Atlas Body" in names
    assert "Atlas Accent" in names
    title = next(shape for shape in first.shapes if shape.name == "Atlas Title")
    assert title.text_frame.text == "Q3 review"
    run = title.text_frame.paragraphs[0].runs[0]
    assert run.font.name == "Segoe UI Semibold"
    assert str(run.font.color.rgb) == "EDF1FF"
    assert run.font.size.pt == 40
    body = next(shape for shape in first.shapes if shape.name == "Atlas Body")
    assert "Revenue up" in body.text_frame.text
    assert first.notes_slide.notes_text_frame.text == "speaker note"


def test_apply_template_restyles_existing_deck_and_preserves_text(tmp_path: Path) -> None:
    from pptx import Presentation

    from atlas.office.preview import create_presentation

    path = tmp_path / "plain.pptx"
    create_presentation(str(tmp_path), {
        "path": "plain.pptx",
        "slides": [{"title": "Existing title", "bullets": ["Existing bullet"]}],
    })
    original = Presentation(path)
    before = original.slides[0].shapes.title.text
    original = None

    result = apply_template(path, "atlas-slate")
    assert result["slides"] == 1
    assert result["accent_bars"] == 1
    # Second application is idempotent: the existing bar is restyled, not stacked.
    again = apply_template(path, "atlas-slate")
    assert again["accent_bars"] == 1

    deck = Presentation(path)
    slide = deck.slides[0]
    assert slide.shapes.title.text == before
    assert str(slide.background.fill.fore_color.rgb) == "11151C"
    accent_bars = [shape for shape in slide.shapes if shape.name == "Atlas Accent"]
    assert len(accent_bars) == 1
    body = next(
        shape for shape in slide.shapes
        if shape.has_text_frame and "Existing bullet" in shape.text_frame.text
    )
    assert body.text_frame.paragraphs[0].runs[0].font.name == "Aptos"


def test_read_design_returns_theme_colors_and_fonts(tmp_path: Path) -> None:
    path = tmp_path / "deck.pptx"
    create_presentation_from_template(path, [{"title": "T"}], "atlas-slate")
    design = read_design(path)
    assert design["colors"].get("accent1", "").startswith("#")
    assert design["fonts"].get("majorFont")
    assert design["fonts"].get("minorFont")


def test_design_endpoints(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client = _client()

    templates = client.get("/api/office/pptx/design/templates")
    assert templates.status_code == 200
    assert templates.json()["templates"][0]["template_id"] == "atlas-slate"

    created = client.post("/api/office/pptx/design/create", json={
        "root": str(workspace), "path": "deck.pptx", "template": "atlas-paper",
        "slides": [{"title": "Hello", "bullets": ["One"]}],
    })
    assert created.status_code == 200, created.text
    assert created.json()["template"]["template_id"] == "atlas-paper"

    applied = client.post("/api/office/pptx/design/apply", json={
        "root": str(workspace), "path": "deck.pptx", "template": "atlas-slate",
    })
    assert applied.status_code == 200
    assert applied.json()["accent_bars"] >= 1

    read = client.get("/api/office/pptx/design/read", params={
        "root": str(workspace), "path": "deck.pptx",
    })
    assert read.status_code == 200
    assert read.json()["colors"]

    unknown = client.post("/api/office/pptx/design/apply", json={
        "root": str(workspace), "path": "deck.pptx", "template": "nope",
    })
    assert unknown.status_code == 404


def test_external_assets_are_named() -> None:
    assert EXTERNAL_OFFICE_ASSETS["xlsx_charts"] == EXTERNAL_CHART_ASSETS
    assert EXTERNAL_OFFICE_ASSETS["pptx_design"] == EXTERNAL_DESIGN_ASSETS
    assert any("SmartArt" in entry for entry in EXTERNAL_DESIGN_ASSETS)
    assert any("ChartML" in entry for entry in EXTERNAL_CHART_ASSETS)