"""Convert between XLSX and CSV.

``export`` writes one worksheet to CSV (cached values by default, formulas with
``--formulas``). ``import`` builds a new workbook from a CSV file, optionally
inferring numbers. Both directions create output directories automatically.

Examples::

    python scripts/xlsx_csv.py export sales.xlsx -o sales.csv --sheet Q1
    python scripts/xlsx_csv.py import sales.csv -o sales.xlsx --sheet Q1 --infer-types
"""

from __future__ import annotations

import argparse
import csv
import re
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json

_INTEGER = re.compile(r"^[+-]?\d+$")
_FLOAT = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")


def _csv_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def _infer(value: str) -> Any:
    if value == "":
        return None
    if _INTEGER.fullmatch(value):
        return int(value)
    if _FLOAT.fullmatch(value):
        return float(value)
    return value


def _export(args: argparse.Namespace) -> int:
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise SkillError(f"只支持 .xlsx/.xlsm 文件：{source}")
    output = Path(args.output).expanduser()
    if output.suffix.casefold() != ".csv":
        raise SkillError(f"输出文件必须以 .csv 结尾：{output}")
    if output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    openpyxl = require("openpyxl", "openpyxl")
    workbook = openpyxl.load_workbook(source, data_only=not args.formulas)
    try:
        if args.sheet:
            if args.sheet not in workbook.sheetnames:
                raise SkillError(
                    f"工作表不存在：{args.sheet}；可用：{', '.join(workbook.sheetnames)}"
                )
            sheet = workbook[args.sheet]
        else:
            sheet = workbook.active
        sheet_name = sheet.title
        rows = []
        for row in sheet.iter_rows(values_only=True):
            values = [_csv_text(value) for value in row]
            while values and values[-1] == "":
                values.pop()
            rows.append(values)
        while rows and not any(cell != "" for cell in rows[-1]):
            rows.pop()
    finally:
        workbook.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding=args.encoding, newline="") as handle:
        writer = csv.writer(handle, delimiter=args.delimiter)
        writer.writerows(rows)
    write_json({
        "status": "ok",
        "direction": "export",
        "path": str(output.resolve()),
        "sheet": sheet_name,
        "rows": len(rows),
        "columns": max((len(row) for row in rows), default=0),
        "encoding": args.encoding,
    })
    return 0


def _import(args: argparse.Namespace) -> int:
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() != ".csv":
        raise SkillError(f"输入文件必须是 .csv：{source}")
    output = Path(args.output).expanduser()
    if output.suffix.casefold() != ".xlsx":
        raise SkillError(f"输出文件必须以 .xlsx 结尾：{output}")
    if output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")
    if len(args.delimiter) != 1:
        raise SkillError("--delimiter 必须是单个字符")

    try:
        with source.open("r", encoding=args.encoding, newline="") as handle:
            rows = [list(row) for row in csv.reader(handle, delimiter=args.delimiter)]
    except UnicodeDecodeError as exc:
        raise SkillError(
            f"按 {args.encoding} 读取 CSV 失败：{exc}；可尝试 --encoding gbk 或 utf-8-sig"
        ) from exc

    openpyxl = require("openpyxl", "openpyxl")
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = args.sheet or "Sheet1"
    for row_number, row in enumerate(rows, 1):
        for column_number, value in enumerate(row, 1):
            cell_value = _infer(value) if args.infer_types else value
            sheet.cell(row=row_number, column=column_number, value=cell_value)

    output.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(str(output))
    write_json({
        "status": "ok",
        "direction": "import",
        "path": str(output.resolve()),
        "sheet": sheet.title,
        "rows": len(rows),
        "columns": max((len(row) for row in rows), default=0),
        "infer_types": bool(args.infer_types),
    })
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="XLSX 与 CSV 互转")
    subparsers = parser.add_subparsers(dest="command", required=True)

    export = subparsers.add_parser("export", help="XLSX 工作表导出为 CSV")
    export.add_argument("input", help="输入 .xlsx 文件")
    export.add_argument("-o", "--output", required=True, help="输出 .csv 路径")
    export.add_argument("--sheet", help="要导出的工作表（默认活动工作表）")
    export.add_argument("--delimiter", default=",", help="分隔符（默认逗号）")
    export.add_argument("--encoding", default="utf-8-sig", help="输出编码（默认 utf-8-sig）")
    export.add_argument("--formulas", action="store_true", help="导出公式文本而不是缓存值")
    export.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    export.set_defaults(handler=_export)

    import_parser = subparsers.add_parser("import", help="CSV 导入为新 XLSX")
    import_parser.add_argument("input", help="输入 .csv 文件")
    import_parser.add_argument("-o", "--output", required=True, help="输出 .xlsx 路径")
    import_parser.add_argument("--sheet", help="工作表名（默认 Sheet1）")
    import_parser.add_argument("--delimiter", default=",", help="分隔符（默认逗号）")
    import_parser.add_argument("--encoding", default="utf-8-sig", help="输入编码（默认 utf-8-sig）")
    import_parser.add_argument("--infer-types", action="store_true",
                               help="把数字字符串转成数字")
    import_parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    import_parser.set_defaults(handler=_import)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    run_cli(main)
