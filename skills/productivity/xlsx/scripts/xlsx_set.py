"""Modify individual cells of an XLSX workbook.

The workbook is opened with formulas preserved. Text, numbers, booleans, and
``null`` are inferred for ``--set``; ``--formula`` always stores a formula.
Saving with openpyxl drops cached formula results, so recalculate afterwards
when downstream readers need numbers.

Examples::

    python scripts/xlsx_set.py sales.xlsx --sheet Q1 --set A1=地区 --set B2=120
    python scripts/xlsx_set.py sales.xlsx --sheet Q1 --formula C2=SUM(B2:B10) -o updated.xlsx
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json


def _coerce(raw: str) -> Any:
    text = raw.strip()
    lowered = text.casefold()
    if lowered in {"null", "none"}:
        return None
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return raw


def _parse_assignments(raw_items: list[str] | None, flag: str) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for raw in raw_items or []:
        cell, separator, value = raw.partition("=")
        if not separator or not cell.strip():
            raise SkillError(f"{flag} 需要 CELL=VALUE 格式：{raw!r}")
        items.append((cell.strip().upper(), value))
    return items


def _set_cell(sheet: Any, coordinate: str, value: Any) -> tuple[Any, Any]:
    from openpyxl.utils.cell import coordinate_from_string

    try:
        column_letters, row_number = coordinate_from_string(coordinate)
    except ValueError as exc:
        raise SkillError(f"无效单元格地址：{coordinate!r}") from exc
    normalized = f"{column_letters}{row_number}"
    cell = sheet[normalized]
    old = cell.value
    cell.value = value
    return normalized, old


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="修改 XLSX 单元格的值或公式")
    parser.add_argument("input", help="输入 .xlsx 文件")
    parser.add_argument("--sheet", help="目标工作表（默认活动工作表）")
    parser.add_argument("--set", action="append", metavar="CELL=VALUE",
                        help="设置单元格，可重复（自动推断数字/布尔/null）")
    parser.add_argument("--formula", action="append", metavar="CELL=EXPR",
                        help="设置公式，可重复（EXPR 不带等号也可）")
    parser.add_argument("-o", "--output", help="输出路径；省略则原地修改")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise SkillError(f"只支持 .xlsx/.xlsm 文件：{source}")
    sets = _parse_assignments(args.set, "--set")
    formulas = _parse_assignments(args.formula, "--formula")
    if not sets and not formulas:
        raise SkillError("没有修改内容：请使用 --set 或 --formula")
    output = Path(args.output).expanduser() if args.output else source
    if output != source and output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    openpyxl = require("openpyxl", "openpyxl")
    try:
        workbook = openpyxl.load_workbook(
            source, keep_vba=source.suffix.casefold() == ".xlsm",
        )
    except Exception as exc:
        raise SkillError(f"无法打开工作簿：{exc}") from exc
    if args.sheet:
        if args.sheet not in workbook.sheetnames:
            raise SkillError(
                f"工作表不存在：{args.sheet}；可用：{', '.join(workbook.sheetnames)}"
            )
        sheet = workbook[args.sheet]
    else:
        sheet = workbook.active

    changes: list[dict[str, Any]] = []
    for coordinate, raw in sets:
        value = _coerce(raw)
        normalized, old = _set_cell(sheet, coordinate, value)
        changes.append({"cell": normalized, "old": old, "new": value, "kind": "value"})
    for coordinate, raw in formulas:
        expression = raw if raw.strip().startswith("=") else f"={raw}"
        normalized, old = _set_cell(sheet, coordinate, expression)
        changes.append({"cell": normalized, "old": old, "new": expression, "kind": "formula"})

    output.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(output))
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "sheet": sheet.title,
        "changes": changes,
        "note": "openpyxl 保存会清除公式缓存值；需要数值时请用 LibreOffice/Excel 重新计算。",
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
