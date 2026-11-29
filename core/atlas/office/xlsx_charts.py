"""Minimal XLSX chart engine: model -> chart part -> workbook drawing -> read back.

python-docx and openpyxl create *content* but neither lets a caller own a
portable chart model or read a chart back out of an existing workbook
(openpyxl drops charts on load). This module fills exactly that gap:

* :class:`ChartSpec` / :class:`ChartSeries` — a small, validated chart model
  (bar / line / pie / area / scatter, title, categories, series, anchor);
* :func:`add_chart` — writes a real ChartML part (``xl/charts/chartN.xml``),
  a drawing part, the worksheet drawing relationship, the worksheet
  ``<drawing>`` element and the ``[Content_Types].xml`` overrides, preserving
  every other ZIP member byte-for-byte;
* :func:`list_charts` — parses the ChartML parts back into the same model;
* :func:`render_svg` — deterministic local preview (no LibreOffice/Excel).

The values are cached literally in the chart part (``numLit``/``strLit``), so a
generated workbook renders without a recalculation service. That is the "basic
engine" boundary: a full Excel chart engine (live formula references, all chart
exotics, ``c:extLst`` features) is an EXTERNAL vendor asset and is not
reimplemented here.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree

__all__ = [
    "CHART_TYPES",
    "EXTERNAL_CHART_ASSETS",
    "ChartSeries",
    "ChartSpec",
    "XlsxChartError",
    "add_chart",
    "list_charts",
    "render_svg",
]

CHART_TYPES: tuple[str, ...] = ("bar", "line", "pie", "area", "scatter")
MAX_CHART_POINTS = 1000
MAX_CHART_SERIES = 32
MAX_CHART_TITLE = 200

#: Vendor-depth chart features that stay external on purpose.
EXTERNAL_CHART_ASSETS: tuple[str, ...] = (
    "Excel's full ChartML feature set (3D, stock, surface, combo axes, extLst)",
    "live formula series that recalculate when cells change",
    "Excel/LibreOffice chart-to-image rendering fidelity",
)

_C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

for _prefix, _uri in (
    ("c", _C_NS), ("a", _A_NS), ("r", _R_NS), ("xdr", _XDR_NS),
    ("pr", _PKG_REL_NS), ("ct", _CT_NS),
):
    ElementTree.register_namespace(_prefix, _uri)

_CHART_CT = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
_DRAWING_CT = "application/vnd.openxmlformats-officedocument.drawing+xml"
_DRAWING_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing"
_CHART_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart"
_ANCHOR = re.compile(r"^([A-Za-z]{1,3})([0-9]{1,7})$")
_RANGE = re.compile(
    r"^(?:(?P<sheet>[^!]+)!)?\$?(?P<c1>[A-Za-z]{1,3})\$?(?P<r1>[0-9]{1,7})"
    r"(?::\$?(?P<c2>[A-Za-z]{1,3})\$?(?P<r2>[0-9]{1,7}))?$"
)


class XlsxChartError(ValueError):
    """A classified chart request failure (mapped to 4xx by the API)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ChartSeries:
    """One series: literal values or an A1 range resolved at generation time."""

    name: str = ""
    values: tuple[float, ...] = ()
    values_range: str | None = None

    def __post_init__(self) -> None:
        if self.values_range is not None and not isinstance(self.values_range, str):
            raise XlsxChartError("invalid_request", "values_range must be a string")
        if self.values_range is None and not self.values:
            raise XlsxChartError(
                "invalid_request", "each chart series needs values or values_range"
            )


@dataclass(frozen=True)
class ChartSpec:
    """Portable chart model; ``anchor`` is the top-left cell (e.g. ``E2``)."""

    chart_type: str = "bar"
    title: str = ""
    categories: tuple[str, ...] = ()
    categories_range: str | None = None
    series: tuple[ChartSeries, ...] = ()
    anchor: str = "E2"
    width_cells: int = 10
    height_cells: int = 15

    def __post_init__(self) -> None:
        if str(self.chart_type).casefold() not in CHART_TYPES:
            raise XlsxChartError(
                "invalid_request",
                f"chart_type must be one of: {', '.join(CHART_TYPES)}",
            )
        object.__setattr__(self, "chart_type", str(self.chart_type).casefold())
        if len(self.title) > MAX_CHART_TITLE:
            raise XlsxChartError("invalid_request", "chart title is too long")
        if not self.series:
            raise XlsxChartError("invalid_request", "a chart needs at least one series")
        if len(self.series) > MAX_CHART_SERIES:
            raise XlsxChartError("invalid_request", f"at most {MAX_CHART_SERIES} series")
        if not _ANCHOR.match(str(self.anchor)):
            raise XlsxChartError("invalid_request", f"invalid chart anchor: {self.anchor!r}")
        if not (1 <= int(self.width_cells) <= 200 and 1 <= int(self.height_cells) <= 200):
            raise XlsxChartError("invalid_request", "chart size must be between 1 and 200 cells")
        for series in self.series:
            if not isinstance(series, ChartSeries):
                raise XlsxChartError("invalid_request", "series must be ChartSeries objects")
        if len(self.categories) > MAX_CHART_POINTS:
            raise XlsxChartError("invalid_request", "too many categories")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChartSpec:
        if not isinstance(raw, Mapping):
            raise XlsxChartError("invalid_request", "chart must be an object")
        series: list[ChartSeries] = []
        for item in raw.get("series") or ():
            if not isinstance(item, Mapping):
                raise XlsxChartError("invalid_request", "series entries must be objects")
            try:
                values = tuple(float(value) for value in (item.get("values") or ()))
            except (TypeError, ValueError) as exc:
                raise XlsxChartError(
                    "invalid_request", f"series values must be numbers: {exc}"
                ) from exc
            series.append(ChartSeries(
                name=str(item.get("name") or "")[:MAX_CHART_TITLE],
                values=values,
                values_range=(
                    str(item["values_range"]) if item.get("values_range") else None
                ),
            ))
        return cls(
            chart_type=str(raw.get("chart_type") or raw.get("type") or "bar"),
            title=str(raw.get("title") or "")[:MAX_CHART_TITLE],
            categories=tuple(str(value) for value in (raw.get("categories") or ())),
            categories_range=(
                str(raw["categories_range"]) if raw.get("categories_range") else None
            ),
            series=tuple(series),
            anchor=str(raw.get("anchor") or "E2"),
            width_cells=int(raw.get("width_cells") or 10),
            height_cells=int(raw.get("height_cells") or 15),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chart_type": self.chart_type,
            "title": self.title,
            "categories": list(self.categories),
            "categories_range": self.categories_range,
            "series": [
                {
                    "name": series.name,
                    "values": list(series.values),
                    "values_range": series.values_range,
                }
                for series in self.series
            ],
            "anchor": self.anchor,
            "width_cells": self.width_cells,
            "height_cells": self.height_cells,
        }


# ---------------------------------------------------------------------------
# A1 helpers
# ---------------------------------------------------------------------------


def _column_index(letters: str) -> int:
    value = 0
    for character in letters.upper():
        value = value * 26 + (ord(character) - 64)
    return value - 1


def _anchor_cells(anchor: str) -> tuple[int, int]:
    match = _ANCHOR.match(anchor)
    if match is None:
        raise XlsxChartError("invalid_request", f"invalid anchor: {anchor!r}")
    return _column_index(match.group(1)), int(match.group(2)) - 1


def _read_range(path: Path, default_sheet: str, expression: str) -> list[Any]:
    match = _RANGE.match(str(expression).strip())
    if match is None:
        raise XlsxChartError("invalid_request", f"invalid A1 range: {expression!r}")
    sheet_name = match.group("sheet") or default_sheet
    first_col, first_row = _column_index(match.group("c1")), int(match.group("r1"))
    last_col = _column_index(match.group("c2") or match.group("c1"))
    last_row = int(match.group("r2") or match.group("r1"))
    if last_row < first_row or last_col < first_col:
        raise XlsxChartError("invalid_request", f"reversed A1 range: {expression!r}")
    if (last_row - first_row + 1) * (last_col - first_col + 1) > MAX_CHART_POINTS:
        raise XlsxChartError("invalid_request", "range exceeds 1000 chart points")
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, data_only=True, read_only=True)
    except (ImportError, OSError, ValueError, KeyError) as exc:
        raise XlsxChartError("invalid_document", f"cannot read workbook: {exc}") from exc
    try:
        if sheet_name not in workbook.sheetnames:
            raise XlsxChartError("not_found", f"unknown sheet: {sheet_name!r}")
        sheet = workbook[sheet_name]
        values: list[Any] = []
        for row in sheet.iter_rows(
            min_row=first_row, max_row=last_row,
            min_col=first_col + 1, max_col=last_col + 1,
            values_only=True,
        ):
            values.extend(row)
        return values
    finally:
        try:
            workbook.close()
        except (OSError, ValueError):
            pass


def _resolve_series(path: Path, sheet: str, spec: ChartSpec) -> tuple[list[str], list[tuple[str, list[float]]]]:
    categories: list[Any] = list(spec.categories)
    if spec.categories_range:
        categories = _read_range(path, sheet, spec.categories_range)
    resolved: list[tuple[str, list[float]]] = []
    for series in spec.series:
        if series.values_range:
            raw_values = _read_range(path, sheet, series.values_range)
        else:
            raw_values = list(series.values)
        numbers: list[float] = []
        for value in raw_values:
            if value is None or value == "":
                numbers.append(0.0)
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise XlsxChartError(
                    "invalid_request",
                    f"chart series {series.name!r} contains a non-numeric value: {value!r}",
                )
            numbers.append(float(value))
        if len(numbers) > MAX_CHART_POINTS:
            raise XlsxChartError("invalid_request", "series exceeds 1000 chart points")
        resolved.append((series.name, numbers))
    category_text = [str(value if value is not None else "") for value in categories]
    return category_text, resolved


# ---------------------------------------------------------------------------
# ChartML generation / parsing
# ---------------------------------------------------------------------------


def _sub(parent: ElementTree.Element, tag: str, **attributes: str) -> ElementTree.Element:
    element = ElementTree.SubElement(parent, tag)
    for key, value in attributes.items():
        element.set(key, value)
    return element


def _num_lit(parent: ElementTree.Element, values: Sequence[float]) -> None:
    literal = _sub(parent, f"{{{_C_NS}}}numLit")
    _sub(literal, f"{{{_C_NS}}}ptCount", val=str(len(values)))
    for index, value in enumerate(values):
        point = _sub(literal, f"{{{_C_NS}}}pt", idx=str(index))
        _sub(point, f"{{{_C_NS}}}v").text = f"{value:.10g}"


def _str_lit(parent: ElementTree.Element, values: Sequence[str]) -> None:
    literal = _sub(parent, f"{{{_C_NS}}}strLit")
    _sub(literal, f"{{{_C_NS}}}ptCount", val=str(len(values)))
    for index, value in enumerate(values):
        point = _sub(literal, f"{{{_C_NS}}}pt", idx=str(index))
        _sub(point, f"{{{_C_NS}}}v").text = value


def _chart_xml(spec: ChartSpec, categories: Sequence[str], series: Sequence[tuple[str, Sequence[float]]]) -> bytes:
    root = ElementTree.Element(f"{{{_C_NS}}}chartSpace")
    chart = _sub(root, f"{{{_C_NS}}}chart")
    if spec.title:
        title = _sub(chart, f"{{{_C_NS}}}title")
        text = _sub(title, f"{{{_C_NS}}}tx")
        rich = _sub(text, f"{{{_C_NS}}}rich")
        _sub(rich, f"{{{_A_NS}}}bodyPr")
        _sub(rich, f"{{{_A_NS}}}lstStyle")
        paragraph = _sub(rich, f"{{{_A_NS}}}p")
        run = _sub(paragraph, f"{{{_A_NS}}}r")
        _sub(run, f"{{{_A_NS}}}t").text = spec.title
        _sub(title, f"{{{_C_NS}}}overlay", val="0")
        _sub(chart, f"{{{_C_NS}}}autoTitleDeleted", val="0")

    plot_area = _sub(chart, f"{{{_C_NS}}}plotArea")
    _sub(plot_area, f"{{{_C_NS}}}layout")
    element_name = {
        "bar": "barChart", "line": "lineChart", "pie": "pieChart",
        "area": "areaChart", "scatter": "scatterChart",
    }[spec.chart_type]
    plot = _sub(plot_area, f"{{{_C_NS}}}{element_name}")
    if spec.chart_type == "bar":
        _sub(plot, f"{{{_C_NS}}}barDir", val="col")
        _sub(plot, f"{{{_C_NS}}}grouping", val="clustered")
        _sub(plot, f"{{{_C_NS}}}varyColors", val="0")
    elif spec.chart_type == "line":
        _sub(plot, f"{{{_C_NS}}}grouping", val="standard")
        _sub(plot, f"{{{_C_NS}}}varyColors", val="0")
    elif spec.chart_type == "area":
        _sub(plot, f"{{{_C_NS}}}grouping", val="standard")
    elif spec.chart_type == "pie":
        _sub(plot, f"{{{_C_NS}}}varyColors", val="1")
    for index, (name, values) in enumerate(series):
        ser = _sub(plot, f"{{{_C_NS}}}ser")
        _sub(ser, f"{{{_C_NS}}}idx", val=str(index))
        _sub(ser, f"{{{_C_NS}}}order", val=str(index))
        if name:
            tx = _sub(ser, f"{{{_C_NS}}}tx")
            _sub(tx, f"{{{_C_NS}}}v").text = name
        if categories:
            cat = _sub(ser, f"{{{_C_NS}}}cat")
            _str_lit(cat, list(categories))
        val = _sub(ser, f"{{{_C_NS}}}val")
        _num_lit(val, list(values))
        if spec.chart_type in {"line", "scatter"}:
            _sub(ser, f"{{{_C_NS}}}smooth", val="0")
    axis_ids = ("111111111", "222222222")
    if spec.chart_type in {"bar", "line", "area"}:
        for axis in axis_ids:
            _sub(plot, f"{{{_C_NS}}}axId", val=axis)
        cat_axis = _sub(plot_area, f"{{{_C_NS}}}catAx")
        _sub(cat_axis, f"{{{_C_NS}}}axId", val=axis_ids[0])
        scaling = _sub(cat_axis, f"{{{_C_NS}}}scaling")
        _sub(scaling, f"{{{_C_NS}}}orientation", val="minMax")
        _sub(cat_axis, f"{{{_C_NS}}}delete", val="0")
        _sub(cat_axis, f"{{{_C_NS}}}axPos", val="b")
        _sub(cat_axis, f"{{{_C_NS}}}crossAx", val=axis_ids[1])
        val_axis = _sub(plot_area, f"{{{_C_NS}}}valAx")
        _sub(val_axis, f"{{{_C_NS}}}axId", val=axis_ids[1])
        scaling = _sub(val_axis, f"{{{_C_NS}}}scaling")
        _sub(scaling, f"{{{_C_NS}}}orientation", val="minMax")
        _sub(val_axis, f"{{{_C_NS}}}delete", val="0")
        _sub(val_axis, f"{{{_C_NS}}}axPos", val="l")
        _sub(val_axis, f"{{{_C_NS}}}crossAx", val=axis_ids[0])
    _sub(chart, f"{{{_C_NS}}}plotVisOnly", val="1")
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ElementTree.tostring(
        root, encoding="utf-8", xml_declaration=False,
    )


def _drawing_xml(anchor: tuple[int, int], width_cells: int, height_cells: int, chart_rel: str) -> bytes:
    col, row = anchor
    root = ElementTree.Element(f"{{{_XDR_NS}}}wsDr")
    drawing = _sub(root, f"{{{_XDR_NS}}}twoCellAnchor", editAs="oneCell")
    start = _sub(drawing, f"{{{_XDR_NS}}}from")
    _sub(start, f"{{{_XDR_NS}}}col").text = str(col)
    _sub(start, f"{{{_XDR_NS}}}colOff").text = "0"
    _sub(start, f"{{{_XDR_NS}}}row").text = str(row)
    _sub(start, f"{{{_XDR_NS}}}rowOff").text = "0"
    end = _sub(drawing, f"{{{_XDR_NS}}}to")
    _sub(end, f"{{{_XDR_NS}}}col").text = str(col + max(1, width_cells))
    _sub(end, f"{{{_XDR_NS}}}colOff").text = "0"
    _sub(end, f"{{{_XDR_NS}}}row").text = str(row + max(1, height_cells))
    _sub(end, f"{{{_XDR_NS}}}rowOff").text = "0"
    frame = _sub(drawing, f"{{{_XDR_NS}}}graphicFrame", macro="")
    props = _sub(frame, f"{{{_XDR_NS}}}nvGraphicFramePr")
    _sub(props, f"{{{_XDR_NS}}}cNvPr", id="2", name="Chart 1")
    _sub(props, f"{{{_XDR_NS}}}cNvGraphicFramePr")
    transform = _sub(frame, f"{{{_XDR_NS}}}xfrm")
    offset = _sub(transform, f"{{{_A_NS}}}off")
    offset.set("x", "0")
    offset.set("y", "0")
    extent = _sub(transform, f"{{{_A_NS}}}ext")
    extent.set("cx", "0")
    extent.set("cy", "0")
    graphic = _sub(frame, f"{{{_A_NS}}}graphic")
    data = _sub(graphic, f"{{{_A_NS}}}graphicData")
    data.set("uri", _C_NS)
    chart = _sub(data, f"{{{_C_NS}}}chart")
    chart.set(f"{{{_R_NS}}}id", chart_rel)
    _sub(drawing, f"{{{_XDR_NS}}}clientData")
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ElementTree.tostring(
        root, encoding="utf-8", xml_declaration=False,
    )


def _parse_chart_xml(data: bytes) -> tuple[str, str, list[dict[str, Any]]]:
    root = ElementTree.fromstring(data)
    chart_type = ""
    plot = None
    for name, candidate in (
        ("bar", "barChart"), ("line", "lineChart"), ("pie", "pieChart"),
        ("area", "areaChart"), ("scatter", "scatterChart"),
    ):
        found = root.find(f".//{{{_C_NS}}}{candidate}")
        if found is not None:
            chart_type, plot = name, found
            break
    if plot is None:
        return "unknown", "", []
    title = ""
    title_element = root.find(f".//{{{_C_NS}}}title")
    if title_element is not None:
        title = " ".join(
            text.text or "" for text in title_element.findall(f".//{{{_A_NS}}}t")
        ).strip()
    series: list[dict[str, Any]] = []
    for ser in plot.findall(f"{{{_C_NS}}}ser"):
        name = ""
        tx = ser.find(f"{{{_C_NS}}}tx")
        if tx is not None:
            name = "".join(node.text or "" for node in tx.iter() if node.tag == f"{{{_C_NS}}}v")
        values: list[float] = []
        val = ser.find(f"{{{_C_NS}}}val")
        if val is not None:
            for point in val.iter(f"{{{_C_NS}}}pt"):
                raw = point.find(f"{{{_C_NS}}}v")
                if raw is not None and raw.text:
                    try:
                        values.append(float(raw.text))
                    except ValueError:
                        continue
        series.append({"name": name, "values": values})
    return chart_type, title, series


class _Package:
    """Read-modify-write one OOXML package preserving unrelated members."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with zipfile.ZipFile(path) as archive:
            self.members = {name: archive.read(name) for name in archive.namelist()}

    def write(self, target: Path | None = None) -> None:
        destination = target or self.path
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in self.members.items():
                archive.writestr(name, data)


def _sheet_parts(package: _Package) -> dict[str, str]:
    """Map sheet name -> worksheet part path using workbook.xml + rels."""
    workbook = package.members.get("xl/workbook.xml")
    rels = package.members.get("xl/_rels/workbook.xml.rels")
    if workbook is None or rels is None:
        raise XlsxChartError("invalid_document", "workbook.xml or its rels are missing")
    try:
        rel_root = ElementTree.fromstring(rels)
        targets = {
            element.get("Id"): element.get("Target")
            for element in rel_root.findall(f"{{{_PKG_REL_NS}}}Relationship")
        }
        workbook_root = ElementTree.fromstring(workbook)
        sheets: dict[str, str] = {}
        for sheet in workbook_root.iter():
            if not sheet.tag.endswith("}sheet") and sheet.tag != "sheet":
                continue
            name = sheet.get("name")
            rel_id = sheet.get(f"{{{_R_NS}}}id")
            target = targets.get(rel_id or "")
            if not name or not target:
                continue
            normalized = target.lstrip("/")
            if not normalized.startswith("xl/"):
                normalized = str(PurePosixPath("xl") / normalized)
            sheets[name] = normalized
        return sheets
    except ElementTree.ParseError as exc:
        raise XlsxChartError("invalid_document", f"malformed workbook parts: {exc}") from exc


def _next_index(package: _Package, folder: str, stem: str) -> int:
    prefix = f"{folder}/{stem}"
    highest = 0
    for name in package.members:
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix):].split(".", 1)[0]
        if suffix.isdigit():
            highest = max(highest, int(suffix))
    return highest + 1


def _rels_path(part: str) -> str:
    path = PurePosixPath(part)
    return str(path.parent / "_rels" / f"{path.name}.rels")


def _ensure_relationships(package: _Package, part: str, relationship_id: str, rel_type: str, target: str) -> None:
    rels_name = _rels_path(part)
    existing = package.members.get(rels_name)
    if existing is not None:
        root = ElementTree.fromstring(existing)
    else:
        root = ElementTree.Element(f"{{{_PKG_REL_NS}}}Relationships")
    if any(element.get("Id") == relationship_id for element in root.findall(
        f"{{{_PKG_REL_NS}}}Relationship"
    )):
        return
    relation = ElementTree.SubElement(root, f"{{{_PKG_REL_NS}}}Relationship")
    relation.set("Id", relationship_id)
    relation.set("Type", rel_type)
    relation.set("Target", target)
    package.members[rels_name] = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + ElementTree.tostring(root, encoding="utf-8", xml_declaration=False)
    )


def _ensure_content_types(package: _Package, overrides: Mapping[str, str]) -> None:
    name = "[Content_Types].xml"
    data = package.members.get(name)
    if data is None:
        raise XlsxChartError("invalid_document", "[Content_Types].xml is missing")
    root = ElementTree.fromstring(data)
    present = {
        element.get("PartName") for element in root.findall(f"{{{_CT_NS}}}Override")
    }
    changed = False
    for part_name, content_type in overrides.items():
        if part_name in present:
            continue
        override = ElementTree.SubElement(root, f"{{{_CT_NS}}}Override")
        override.set("PartName", part_name)
        override.set("ContentType", content_type)
        changed = True
    if changed:
        package.members[name] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            + ElementTree.tostring(root, encoding="utf-8", xml_declaration=False)
        )


def _attach_drawing(package: _Package, sheet_part: str, drawing_rel_id: str, drawing_part: str) -> None:
    data = package.members.get(sheet_part)
    if data is None:
        raise XlsxChartError("invalid_document", f"worksheet part is missing: {sheet_part}")
    root = ElementTree.fromstring(data)
    target = "../" + str(PurePosixPath(drawing_part).relative_to("xl"))
    _ensure_relationships(package, sheet_part, drawing_rel_id, _DRAWING_REL, target)
    if root.find(f"{{{_S_NS}}}drawing") is None:
        drawing = ElementTree.Element(f"{{{_S_NS}}}drawing")
        drawing.set(f"{{{_R_NS}}}id", drawing_rel_id)
        # OOXML orders <drawing> after the sheet tail but before legacyDrawing.
        legacy = None
        for index, child in enumerate(list(root)):
            if child.tag.endswith("legacyDrawing") or child.tag.endswith("tableParts"):
                legacy = index
                break
        if legacy is None:
            root.append(drawing)
        else:
            root.insert(legacy, drawing)
    package.members[sheet_part] = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        + ElementTree.tostring(root, encoding="utf-8", xml_declaration=False)
    )


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------


def add_chart(
    workbook: str | Path,
    spec: ChartSpec | Mapping[str, Any],
    *,
    sheet: str | None = None,
) -> dict[str, Any]:
    """Add one chart to an existing ``.xlsx`` workbook; returns its coordinates."""
    path = Path(workbook)
    if not path.is_file():
        raise XlsxChartError("input_missing", f"workbook not found: {path}")
    if path.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise XlsxChartError("unsupported_format", "charts require an .xlsx/.xlsm workbook")
    resolved = spec if isinstance(spec, ChartSpec) else ChartSpec.from_dict(spec)
    package = _Package(path)
    sheets = _sheet_parts(package)
    sheet_name = sheet or next(iter(sheets), "")
    if sheet_name not in sheets:
        raise XlsxChartError("not_found", f"unknown sheet: {sheet_name!r}")
    categories, series = _resolve_series(path, sheet_name, resolved)
    chart_index = _next_index(package, "xl/charts", "chart")
    drawing_index = _next_index(package, "xl/drawings", "drawing")
    chart_part = f"xl/charts/chart{chart_index}.xml"
    drawing_part = f"xl/drawings/drawing{drawing_index}.xml"
    chart_rel_id = f"rIdChart{chart_index}"
    drawing_rel_id = f"rIdDrawing{drawing_index}"
    package.members[chart_part] = _chart_xml(resolved, categories, series)
    package.members[drawing_part] = _drawing_xml(
        _anchor_cells(resolved.anchor), resolved.width_cells, resolved.height_cells, chart_rel_id,
    )
    _ensure_relationships(
        package, drawing_part, chart_rel_id, _CHART_REL,
        f"../charts/chart{chart_index}.xml",
    )
    _ensure_content_types(package, {
        f"/{chart_part}": _CHART_CT,
        f"/{drawing_part}": _DRAWING_CT,
    })
    _attach_drawing(package, sheets[sheet_name], drawing_rel_id, drawing_part)
    package.write()
    return {
        "status": "ok",
        "path": str(path),
        "sheet": sheet_name,
        "chart_part": chart_part,
        "drawing_part": drawing_part,
        "chart": {
            "chart_type": resolved.chart_type,
            "title": resolved.title,
            "anchor": resolved.anchor,
            "series": [name for name, _ in series],
            "points": len(series[0][1]) if series else 0,
        },
    }


def list_charts(workbook: str | Path) -> dict[str, Any]:
    """Parse every chart part of a workbook back into the portable model."""
    path = Path(workbook)
    if not path.is_file():
        raise XlsxChartError("input_missing", f"workbook not found: {path}")
    charts: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(path) as archive:
            names = sorted(
                name for name in archive.namelist()
                if re.fullmatch(r"xl/charts/chart[0-9]+\.xml", name)
            )
            for name in names:
                chart_type, title, series = _parse_chart_xml(archive.read(name))
                charts.append({
                    "part": name,
                    "chart_type": chart_type,
                    "title": title,
                    "series": series,
                })
    except zipfile.BadZipFile as exc:
        raise XlsxChartError("invalid_document", f"not a valid xlsx package: {exc}") from exc
    return {"status": "ok", "path": str(path), "charts": charts, "count": len(charts)}


def render_svg(spec: ChartSpec | Mapping[str, Any], *, width: int = 640, height: int = 360) -> str:
    """Deterministic local preview; numbers are the chart's cached literals."""
    resolved = spec if isinstance(spec, ChartSpec) else ChartSpec.from_dict(spec)
    series = [values for values in resolved.series]
    values = [value for series_item in series for value in (series_item.values or ())]
    if not values:
        raise XlsxChartError(
            "invalid_request",
            "render_svg needs literal values (resolve values_range first)",
        )
    width = max(200, min(int(width), 2000))
    height = max(120, min(int(height), 1200))
    padding = 24
    low = min(0.0, min(values))
    high = max(values) if max(values) != low else low + 1.0
    span = high - low
    colors = ("#4f7cff", "#33b58c", "#f0a12e", "#d9534f", "#8a63d2")
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
    ]
    if resolved.title:
        parts.append(
            f'<text x="{width / 2:.0f}" y="20" text-anchor="middle" font-family="sans-serif" '
            f'font-size="14" fill="#20242c">{_escape(resolved.title)}</text>'
        )
    plot_top = 40 if resolved.title else padding
    plot_height = height - plot_top - padding
    if resolved.chart_type == "pie":
        total = sum(series[0].values) or 1.0
        radius = min(width, height) / 3
        cx, cy = width / 2, plot_top + plot_height / 2
        angle = -90.0
        for index, value in enumerate(series[0].values):
            fraction = max(0.0, value) / total
            end = angle + fraction * 360.0
            parts.append(_pie_slice(cx, cy, radius, angle, end, colors[index % len(colors)]))
            angle = end
    else:
        plot_width = width - 2 * padding
        step = plot_width / max(1, len(series[0].values) - 1 or 1)
        for series_index, item in enumerate(series):
            points = []
            for index, value in enumerate(item.values):
                x = padding + step * index if len(item.values) > 1 else padding + plot_width / 2
                y = plot_top + plot_height - ((value - low) / span) * plot_height
                points.append(f"{x:.1f},{y:.1f}")
            color = colors[series_index % len(colors)]
            if resolved.chart_type in {"bar"}:
                bar_width = plot_width / max(1, len(item.values) * max(1, len(series))) * 0.6
                for index, value in enumerate(item.values):
                    x = padding + plot_width / max(1, len(item.values)) * (index + 0.5)
                    bar_height = ((value - low) / span) * plot_height
                    parts.append(
                        f'<rect x="{x - bar_width / 2:.1f}" y="{plot_top + plot_height - bar_height:.1f}" '
                        f'width="{bar_width:.1f}" height="{bar_height:.1f}" fill="{color}"/>'
                    )
            else:
                parts.append(
                    f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{" ".join(points)}"/>'
                )
    parts.append("</svg>")
    return "\n".join(parts)


def _escape(value: str) -> str:
    return (
        str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _pie_slice(cx: float, cy: float, radius: float, start: float, end: float, color: str) -> str:
    import math

    large = 1 if (end - start) > 180 else 0
    x1 = cx + radius * math.cos(math.radians(start))
    y1 = cy + radius * math.sin(math.radians(start))
    x2 = cx + radius * math.cos(math.radians(end))
    y2 = cy + radius * math.sin(math.radians(end))
    return (
        f'<path d="M {cx:.1f} {cy:.1f} L {x1:.1f} {y1:.1f} '
        f'A {radius:.1f} {radius:.1f} 0 {large} 1 {x2:.1f} {y2:.1f} Z" fill="{color}"/>'
    )