"""Create an XLSX workbook from a JSON spec.

The sheet vocabulary matches Atlas's ``create_spreadsheet`` tool (name / rows /
header / column_widths) and adds formulas (any string starting with ``=``),
explicit ``freeze`` panes, header styling, workbook title, and an optional
bar/column/line/pie chart per sheet.

Example::

    python scripts/xlsx_create.py spec.json -o sales.xlsx

Spec::

    {
      "title": "销售报表",
      "sheets": [
        {
          "name": "Q1",
          "header": true,
          "rows": [["地区", "一月", "二月"], ["华东", 100, 120], ["合计", "=SUM(B2:C2)", "=SUM(C2:C2)"]],
          "column_widths": [12, 10, 10],
          "freeze": "A2",
          "chart": {"type": "bar", "title": "月度对比", "data_range": "A1:C3", "anchor": "E2"}
        }
      ]
    }
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, read_json, require, run_cli, write_json


def _create_chart(chart_spec: dict[str, Any], sheet: Any) -> None:
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.utils import range_boundaries

    kind = str(chart_spec.get("type") or "bar").casefold()
    chart_types: dict[str, Any] = {
        "bar": BarChart,
        "column": BarChart,
        "line": LineChart,
        "pie": PieChart,
    }
    if kind not in chart_types:
        raise SkillError(f"不支持的图表类型：{kind}；可用：{', '.join(chart_types)}")
    chart = chart_types[kind]()
    if kind == "column":
        chart.type = "col"
    if chart_spec.get("title"):
        chart.title = str(chart_spec["title"])
    chart.style = int(chart_spec.get("style", 10))
    data_range = chart_spec.get("data_range")
    if not data_range:
        raise SkillError("chart 需要 data_range（如 \"A1:C4\"）")
    try:
        min_col, min_row, max_col, max_row = range_boundaries(str(data_range))
    except ValueError as exc:
        raise SkillError(f"chart.data_range 不是有效的 A1 区域：{data_range}") from exc
    data = Reference(sheet, min_col=min_col, min_row=min_row, max_col=max_col, max_row=max_row)
    chart.add_data(data, titles_from_data=bool(chart_spec.get("titles_from_data", True)))
    categories_range = chart_spec.get("categories_range")
    if categories_range:
        try:
            c_min_col, c_min_row, c_max_col, c_max_row = range_boundaries(str(categories_range))
        except ValueError as exc:
            raise SkillError(
                f"chart.categories_range 不是有效的 A1 区域：{categories_range}"
            ) from exc
        chart.set_categories(
            Reference(
                sheet, min_col=c_min_col, min_row=c_min_row,
                max_col=c_max_col, max_row=c_max_row,
            )
        )
    sheet.add_chart(chart, str(chart_spec.get("anchor") or "E2"))


def _write_sheet(workbook: Any, sheet_spec: dict[str, Any], index: int) -> dict[str, Any]:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    if not isinstance(sheet_spec, dict):
        raise SkillError(f"第 {index} 个 sheet 必须是对象")
    name = str(sheet_spec.get("name") or f"Sheet{index}")
    try:
        sheet = workbook.create_sheet(title=name)
    except ValueError as exc:
        raise SkillError(f"工作表名无效：{name!r}（{exc}）") from exc

    rows = sheet_spec.get("rows", [])
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise SkillError(f"工作表 {name} 的 rows 必须是二维数组")
    header = bool(sheet_spec.get("header", False))
    for row_number, row in enumerate(rows, 1):
        for column_number, value in enumerate(row, 1):
            cell = sheet.cell(row=row_number, column=column_number, value=value)
            if header and row_number == 1:
                cell.font = Font(bold=True)
                cell.fill = PatternFill("solid", fgColor="DDEBF7")
                cell.alignment = Alignment(horizontal="center", vertical="center")

    widths = sheet_spec.get("column_widths", [])
    if not isinstance(widths, list):
        raise SkillError(f"工作表 {name} 的 column_widths 必须是数组")
    for column_number, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column_number)].width = float(width)

    freeze = sheet_spec.get("freeze")
    if freeze:
        sheet.freeze_panes = str(freeze)
    elif header:
        sheet.freeze_panes = "A2"

    chart_spec = sheet_spec.get("chart")
    if chart_spec:
        if not isinstance(chart_spec, dict):
            raise SkillError(f"工作表 {name} 的 chart 必须是对象")
        _create_chart(chart_spec, sheet)

    return {
        "name": name,
        "rows": len(rows),
        "columns": max((len(row) for row in rows), default=0),
        "chart": bool(chart_spec),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从 JSON 规范创建 XLSX 工作簿")
    parser.add_argument("spec", nargs="?", help="JSON 规范文件路径")
    parser.add_argument("--json", help="内联 JSON 规范字符串（与 spec 二选一）")
    parser.add_argument("-o", "--output", required=True, help="输出 .xlsx 路径")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    payload, _base = read_json(args.spec, args.json, "spec")
    if not isinstance(payload, dict):
        raise SkillError("JSON 顶层必须是对象（mapping）")
    output = Path(args.output).expanduser()
    if output.suffix.casefold() != ".xlsx":
        raise SkillError(f"输出文件必须以 .xlsx 结尾：{output}")
    if output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    openpyxl = require("openpyxl", "openpyxl")
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    sheets = payload.get("sheets", [])
    if not isinstance(sheets, list) or not sheets:
        raise SkillError("sheets 必须是非空数组")
    summary = [
        _write_sheet(workbook, sheet_spec, index)
        for index, sheet_spec in enumerate(sheets, 1)
    ]
    if payload.get("title"):
        workbook.properties.title = str(payload["title"])

    output.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(output))
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "bytes": output.stat().st_size,
        "title": str(payload.get("title") or ""),
        "sheets": summary,
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
