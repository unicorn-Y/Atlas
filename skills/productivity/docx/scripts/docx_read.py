"""Read a DOCX: paragraphs with styles, tables, headers, and footers.

Outputs structured JSON by default; ``--format text`` prints a markdown-ish
outline for quick inspection. Works well with documents produced by
``docx_create.py`` and the Atlas ``create_document`` tool.

Example::

    python scripts/docx_read.py report.docx
    python scripts/docx_read.py report.docx --format text
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json


def _paragraph_payload(paragraph: Any, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "style": paragraph.style.name if paragraph.style else "",
        "text": paragraph.text,
    }


def _table_payload(table: Any, index: int) -> dict[str, Any]:
    rows = [[cell.text for cell in row.cells] for row in table.rows]
    return {
        "index": index,
        "rows": rows,
        "row_count": len(rows),
        "column_count": max((len(row) for row in rows), default=0),
    }


def _story_payload(container: Any) -> dict[str, Any]:
    paragraphs = [
        _paragraph_payload(paragraph, index)
        for index, paragraph in enumerate(container.paragraphs, 1)
        if paragraph.text.strip()
    ]
    tables = [_table_payload(table, index) for index, table in enumerate(container.tables, 1)]
    return {"paragraphs": paragraphs, "tables": tables}


def read_document(path: Path) -> dict[str, Any]:
    docx = require("docx", "python-docx")
    try:
        document = docx.Document(str(path))
    except Exception as exc:
        raise SkillError(f"无法打开 DOCX：{exc}") from exc
    body = _story_payload(document)
    headers: list[str] = []
    footers: list[str] = []
    for section in document.sections:
        headers.extend(p.text for p in section.header.paragraphs if p.text.strip())
        footers.extend(p.text for p in section.footer.paragraphs if p.text.strip())
    return {
        "path": str(path.resolve()),
        "bytes": path.stat().st_size,
        "title": document.core_properties.title or "",
        "section_count": len(document.sections),
        "paragraphs": body["paragraphs"],
        "tables": body["tables"],
        "headers": headers,
        "footers": footers,
    }


def _heading_prefix(style: str) -> str:
    normalized = style.casefold().strip()
    if normalized == "title":
        return "# "
    if normalized.startswith("heading "):
        try:
            level = max(1, min(6, int(normalized.split(" ", 1)[1])))
        except ValueError:
            level = 2
        return "#" * level + " "
    return ""


def render_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    title_in_body = any(
        paragraph["style"].casefold() == "title" and paragraph["text"] == payload["title"]
        for paragraph in payload["paragraphs"]
    )
    if payload["title"] and not title_in_body:
        lines.append(f"# {payload['title']}")
    for paragraph in payload["paragraphs"]:
        prefix = _heading_prefix(str(paragraph["style"]))
        lines.append(prefix + str(paragraph["text"]))
    for table in payload["tables"]:
        lines.append("")
        lines.append(f"[Table {table['index']}]")
        for row in table["rows"]:
            lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    if payload["headers"]:
        lines.append("")
        lines.extend(f"[Header] {text}" for text in payload["headers"])
    if payload["footers"]:
        lines.extend(f"[Footer] {text}" for text in payload["footers"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="读取 DOCX 的文本、表格、页眉页脚")
    parser.add_argument("input", help="输入 .docx 文件")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="输出格式（默认 json）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() != ".docx":
        raise SkillError(f"只支持 .docx 文件：{source}")
    payload = read_document(source)
    if args.format == "text":
        print(render_text(payload))
    else:
        write_json(payload)
    return 0


if __name__ == "__main__":
    run_cli(main)
