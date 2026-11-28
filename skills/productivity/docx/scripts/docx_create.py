"""Create a DOCX from a JSON spec.

The block vocabulary matches Atlas's ``create_document`` tool (heading /
paragraph / bullets / table / image) and adds ``title``, ``page_break``,
nested list levels, table header repetition, and document header/footer text
with ``{page}`` / ``{pages}`` page-number fields.

Example::

    python scripts/docx_create.py spec.json -o report.docx

Spec::

    {
      "title": "季度报告",
      "header": "内部资料",
      "footer": "第 {page} 页 / 共 {pages} 页",
      "blocks": [
        {"type": "heading", "text": "概览", "level": 1},
        {"type": "paragraph", "text": "正文段落。"},
        {"type": "bullets", "items": ["要点 A", {"text": "子项", "level": 1}]},
        {"type": "table", "header": true, "rows": [["列1", "列2"], ["a", "b"]]},
        {"type": "image", "path": "chart.png", "width": 5.5},
        {"type": "page_break"}
      ]
    }
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from _common import (
    SkillError,
    read_json,
    require,
    resolve_file,
    run_cli,
    write_json,
)

_FIELD_PATTERN = re.compile(r"\{(page|pages)\}", re.IGNORECASE)


def _append_field(paragraph: Any, instruction: str) -> None:
    """Append a Word field (PAGE / NUMPAGES) to one paragraph."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instruction_node = OxmlElement("w:instrText")
    instruction_node.set(qn("xml:space"), "preserve")
    instruction_node.text = f" {instruction} "
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    placeholder = OxmlElement("w:t")
    placeholder.text = "1"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instruction_node)
    run._r.append(separate)
    run._r.append(placeholder)
    run._r.append(end)


def _write_template(paragraph: Any, template: str) -> None:
    """Write header/footer text, turning ``{page}``/``{pages}`` into live fields."""
    paragraph.clear()
    cursor = 0
    for match in _FIELD_PATTERN.finditer(template):
        prefix = template[cursor:match.start()]
        if prefix:
            paragraph.add_run(prefix)
        _append_field(paragraph, "PAGE" if match.group(1).casefold() == "page" else "NUMPAGES")
        cursor = match.end()
    tail = template[cursor:]
    if tail:
        paragraph.add_run(tail)


def _list_style(document: Any, kind: str, level: int) -> str:
    """Pick a built-in list style, falling back to the plain one."""
    base = "List Number" if kind == "number" else "List Bullet"
    suffix = "" if level <= 0 else f" {min(level + 1, 3)}"
    candidate = f"{base}{suffix}"
    try:
        document.styles[candidate]
    except KeyError:
        return base
    return candidate


def _repeat_header_row(table: Any) -> None:
    """Mark the first table row as a repeating header row."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    row_properties = table.rows[0]._tr.get_or_add_trPr()
    marker = OxmlElement("w:tblHeader")
    marker.set(qn("w:val"), "true")
    row_properties.append(marker)


def _add_table(document: Any, block: dict[str, Any]) -> None:
    rows = block.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(row, list) for row in rows):
        raise SkillError("table 块需要非空的 rows 二维数组")
    columns = max(len(row) for row in rows)
    table = document.add_table(rows=0, cols=columns)
    style_name = str(block.get("style") or "Table Grid")
    try:
        table.style = style_name
    except KeyError as exc:
        raise SkillError(f"未知表格样式：{style_name!r}") from exc
    for row_index, row in enumerate(rows):
        cells = table.add_row().cells
        for column_index, value in enumerate(row):
            cells[column_index].text = "" if value is None else str(value)
            if row_index == 0 and block.get("header"):
                for run in cells[column_index].paragraphs[0].runs:
                    run.bold = True
    if block.get("header"):
        _repeat_header_row(table)


def _add_bullets(document: Any, block: dict[str, Any]) -> None:
    items = block.get("items")
    if not isinstance(items, list):
        raise SkillError("bullets 块需要 items 数组")
    kind = str(block.get("style") or "bullet").casefold()
    if kind not in {"bullet", "number"}:
        raise SkillError("bullets.style 只支持 bullet 或 number")
    for item in items:
        if isinstance(item, dict):
            text = str(item.get("text", ""))
            level = int(item.get("level", 0))
        else:
            text, level = str(item), 0
        document.add_paragraph(text, style=_list_style(document, kind, level))


def _add_image(document: Any, block: dict[str, Any], base: Path) -> None:
    from docx.shared import Inches

    raw_path = block.get("path")
    if not raw_path:
        raise SkillError("image 块需要 path")
    image_path = resolve_file(base, str(raw_path), "图片")
    kwargs: dict[str, Any] = {}
    if block.get("width") is not None:
        kwargs["width"] = Inches(float(block["width"]))
    if block.get("height") is not None:
        kwargs["height"] = Inches(float(block["height"]))
    document.add_picture(str(image_path), **kwargs)


def _add_blocks(document: Any, blocks: list[Any], base: Path) -> dict[str, int]:
    counters = {"blocks": 0, "tables": 0, "images": 0, "page_breaks": 0}
    for index, block in enumerate(blocks, 1):
        if not isinstance(block, dict):
            raise SkillError(f"第 {index} 个 block 必须是对象")
        kind = str(block.get("type") or "").casefold()
        if kind in {"title", "heading"}:
            level = 0 if kind == "title" else int(block.get("level", 1))
            document.add_heading(str(block.get("text", "")), level=level)
        elif kind == "paragraph":
            style_name = block.get("style") or None
            if style_name:
                try:
                    document.styles[str(style_name)]
                except KeyError as exc:
                    raise SkillError(f"未知段落样式：{style_name!r}") from exc
            paragraph = document.add_paragraph(style=style_name)
            run = paragraph.add_run(str(block.get("text", "")))
            if block.get("bold") is not None:
                run.bold = bool(block["bold"])
            if block.get("italic") is not None:
                run.italic = bool(block["italic"])
        elif kind in {"bullets", "list"}:
            _add_bullets(document, block)
        elif kind == "table":
            _add_table(document, block)
            counters["tables"] += 1
        elif kind == "image":
            _add_image(document, block, base)
            counters["images"] += 1
        elif kind == "page_break":
            document.add_page_break()
            counters["page_breaks"] += 1
        else:
            raise SkillError(f"不支持的 block 类型：{kind or '（空）'}；可用：title/heading/paragraph/bullets/table/image/page_break")
        counters["blocks"] += 1
    return counters


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从 JSON 规范创建 DOCX 文档")
    parser.add_argument("spec", nargs="?", help="JSON 规范文件路径")
    parser.add_argument("--json", help="内联 JSON 规范字符串（与 spec 二选一）")
    parser.add_argument("-o", "--output", required=True, help="输出 .docx 路径")
    parser.add_argument("--title", help="覆盖规范中的文档标题")
    parser.add_argument("--header", help="覆盖规范中的页眉文本")
    parser.add_argument("--footer", help="覆盖规范中的页脚文本")
    parser.add_argument("--overwrite", action="store_true", help="输出文件存在时覆盖")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    payload, base = read_json(args.spec, args.json, "spec")
    if not isinstance(payload, dict):
        raise SkillError("JSON 顶层必须是对象（mapping）")
    output = Path(args.output).expanduser()
    if output.suffix.casefold() != ".docx":
        raise SkillError(f"输出文件必须以 .docx 结尾：{output}")
    if output.exists() and not args.overwrite:
        raise SkillError(f"输出文件已存在：{output}（加 --overwrite 覆盖）")

    docx = require("docx", "python-docx")
    document = docx.Document()
    title = args.title if args.title is not None else payload.get("title")
    if title:
        document.core_properties.title = str(title)
        document.add_heading(str(title), level=0)

    blocks = payload.get("blocks", [])
    if not isinstance(blocks, list):
        raise SkillError("blocks 必须是数组")
    counters = _add_blocks(document, blocks, base)

    header = args.header if args.header is not None else payload.get("header")
    footer = args.footer if args.footer is not None else payload.get("footer")
    for section in document.sections:
        if header:
            _write_template(section.header.paragraphs[0], str(header))
        if footer:
            _write_template(section.footer.paragraphs[0], str(footer))

    output.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(output))
    write_json({
        "status": "ok",
        "path": str(output.resolve()),
        "bytes": output.stat().st_size,
        "title": str(title or ""),
        **counters,
    })
    return 0


if __name__ == "__main__":
    run_cli(main)
