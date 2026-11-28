"""Convert an XLSX workbook to PDF with the Atlas Office engine (LibreOffice).

Reuses ``core/atlas/office`` when this skill lives inside the Atlas repo, honors
``ATLAS_SOFFICE`` / ``SOFFICE_PATH``, and prints an actionable degradation
message when no LibreOffice binary exists.

Examples::

    python scripts/xlsx_to_pdf.py sales.xlsx
    python scripts/xlsx_to_pdf.py sales.xlsx -o out/sales.pdf
"""

from __future__ import annotations

import argparse
from pathlib import Path

from _common import SkillError, export_pdf, run_cli, write_json


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="将 XLSX 转换为 PDF（LibreOffice）")
    parser.add_argument("input", help="输入 .xlsx 文件")
    parser.add_argument("-o", "--output", help="输出 .pdf 路径；省略时与源文件同目录同名")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() not in {".xlsx", ".xlsm"}:
        raise SkillError(f"只支持 .xlsx/.xlsm 文件：{source}")
    output = Path(args.output).expanduser() if args.output else source.with_suffix(".pdf")
    result = export_pdf(source, output, overwrite=args.overwrite)
    write_json({"status": "ok", **result})
    return 0


if __name__ == "__main__":
    run_cli(main)
