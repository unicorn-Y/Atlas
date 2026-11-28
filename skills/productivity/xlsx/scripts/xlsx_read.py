"""Read an XLSX workbook: cached values plus every formula.

openpyxl never recalculates formulas. This script therefore loads the workbook
twice: formulas from ``data_only=False`` and cached values from
``data_only=True``. Formula cells whose value is ``null`` were never calculated
by Excel/LibreOffice — run ``office_recalculate`` or open/save the file once.

Examples::

    python scripts/xlsx_read.py sales.xlsx
    python scripts/xlsx_read.py sales.xlsx --sheet Q1 --range A1:C10 --format text
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _select_sheet(workbook: Any, name: str | None) -> Any:
    if name is None:
        return workbook.active
    if name not in workbook.sheetnames:
        raise SkillError(f"工作表不存在：{name}；可用：{', '.join(workbook.sheetnames)}")
    return workbook[name]


def _sheet_payload(sheet: Any, value_sheet: Any, args: argparse.Namespace) -> dict[str, Any]:
    from openpyxl.utils import range_boundaries

    min_row, min_col, max_row, max_col = 1, 1, sheet.max_row, sheet.max_column
    selected_range = None
    if args.range:
        try:
            min_col, min_row, max_col, max_row = range_boundaries(args.range)
        except ValueError as exc:
            raise SkillError(f"--range 不是有效的 A1 区域：{args.range}") from exc
        selected_range = str(args.range).upper()
        max_row = min(max_row, sheet.max_row)
        max_col = min(max_col, sheet.max_column)
        if min_row > max_row or min_col > max_col:
            max_row, max_col = min_row - 1, min_col - 1
    requested_rows = max(0, max_row - min_row + 1)
    limited = requested_rows > args.max_rows
    if limited:
        max_row = min_row + args.max_rows - 1

    rows: list[list[Any]] = []
    formulas: dict[str, str] = {}
    cached_missing = 0
    for row in range(min_row, max_row + 1):
        values: list[Any] = []
        for column in range(min_col, max_col + 1):
            formula_cell = sheet.cell(row=row, column=column)
            value_cell = value_sheet.cell(row=row, column=column)
            formula = (
                formula_cell.value
                if isinstance(formula_cell.value, str) and formula_cell.value.startswith("=")
                else None
            )
            if formula is not None:
                formulas[formula_cell.coordinate] = formula
                if value_cell.value is None:
                    cached_missing += 1
            values.append(_jsonable(value_cell.value))
        rows.append(values)
    return {
        "name": sheet.title,
        "max_row": sheet.max_row,
        "max_column": sheet.max_column,
        "start_row": min_row,
        "start_column": min_col,
        "range": selected_range
        or f"{sheet.cell(min_row, min_col).coordinate}:{sheet.cell(max_row, max_col).coordinate}",
        "row_count": len(rows),
        "column_count": max(0, max_col - min_col + 1),
        "truncated": limited,
        "rows": rows,
        "formulas": formulas,
        "cached_values_missing": cached_missing,
        "merged_cells": [str(item) for item in sheet.merged_cells.ranges],
    }


def render_text(sheets: list[dict[str, Any]], show_formulas: bool) -> str:
    lines: list[str] = []
    for sheet in sheets:
        lines.append(
            f"=== Sheet: {sheet['name']} "
            f"({sheet['max_row']} rows x {sheet['max_column']} cols) ==="
        )
        for row_offset, row in enumerate(sheet["rows"]):
            cells: list[str] = []
            for column_offset, value in enumerate(row):
                from openpyxl.utils import get_column_letter

                coordinate = (
                    f"{get_column_letter(sheet['start_column'] + column_offset)}"
                    f"{sheet['start_row'] + row_offset}"
                )
                formula = sheet["formulas"].get(coordinate)
                if show_formulas and formula or value is None and formula:
                    cells.append(formula)
                else:
                    cells.append("" if value is None else str(value))
            lines.append("\t".join(cells))
        if sheet["truncated"]:
            lines.append(f"... 已截断（显示前 {len(sheet['rows'])} 行）")
        lines.append("")
    return "\n".join(lines).rstrip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="读取 XLSX 的单元格值、公式和工作表结构")
    parser.add_argument("input", help="输入 .xlsx 文件")
    parser.add_argument("--sheet", help="只读取指定工作表（默认活动工作表）")
    parser.add_argument("--range", dest="range", metavar="A1:D20",
                        help="限定读取区域（默认整张表）")
    parser.add_argument("--max-rows", type=int, default=1000,
                        help="每个工作表最多输出的行数（默认 1000）")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="输出格式（默认 json）")
    parser.add_argument("--show-formulas", action="store_true",
                        help="text 格式下公式单元格显示公式而不是缓存值")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise SkillError(f"只支持 .xlsx/.xlsm 文件：{source}")
    if args.max_rows < 1:
        raise SkillError("--max-rows 必须大于 0")

    openpyxl = require("openpyxl", "openpyxl")
    try:
        formula_book = openpyxl.load_workbook(source, data_only=False)
        value_book = openpyxl.load_workbook(source, data_only=True)
    except Exception as exc:
        raise SkillError(f"无法打开工作簿：{exc}") from exc
    try:
        if args.sheet:
            sheets = [_select_sheet(formula_book, args.sheet)]
        else:
            sheets = list(formula_book.worksheets)
        payloads = [
            _sheet_payload(sheet, value_book[sheet.title], args)
            for sheet in sheets
        ]
    finally:
        formula_book.close()
        value_book.close()

    total_formulas = sum(len(item["formulas"]) for item in payloads)
    missing = sum(item["cached_values_missing"] for item in payloads)
    note = None
    if total_formulas:
        note = (
            "openpyxl 不计算公式；value 为 Excel/LibreOffice 保存的缓存值。"
            + (f" 当前有 {missing} 个公式单元格没有缓存值。" if missing else "")
        )
    payload = {
        "path": str(source.resolve()),
        "sheet_count": len(payloads),
        "formula_count": total_formulas,
        "note": note,
        "sheets": payloads,
    }
    if args.format == "text":
        print(render_text(payloads, args.show_formulas))
    else:
        write_json(payload)
    return 0


if __name__ == "__main__":
    run_cli(main)
