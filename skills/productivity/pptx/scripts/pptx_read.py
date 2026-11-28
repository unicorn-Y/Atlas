"""Read a PPTX: slide titles, text, bullet levels, tables, images, and notes.

Outputs structured JSON by default; ``--format text`` prints a readable outline.
Works with decks produced by ``pptx_create.py`` and the Atlas
``create_presentation`` tool.

Examples::

    python scripts/pptx_read.py deck.pptx
    python scripts/pptx_read.py deck.pptx --format text
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from _common import SkillError, require, run_cli, write_json


def _shape_payload(shape: Any, title_shape: Any) -> dict[str, Any] | None:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    if title_shape is not None and shape.shape_id == title_shape.shape_id:
        return None
    if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
        return {"name": shape.name, "kind": "picture"}
    if getattr(shape, "has_table", False):
        rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
        return {"name": shape.name, "kind": "table", "rows": rows}
    if getattr(shape, "has_text_frame", False):
        paragraphs = [
            {"text": paragraph.text, "level": paragraph.level}
            for paragraph in shape.text_frame.paragraphs
            if paragraph.text.strip()
        ]
        if not paragraphs:
            return None
        return {"name": shape.name, "kind": "text", "paragraphs": paragraphs}
    return None


def read_presentation(path: Path) -> dict[str, Any]:
    pptx = require("pptx", "python-pptx")
    try:
        presentation = pptx.Presentation(str(path))
    except Exception as exc:
        raise SkillError(f"无法打开 PPTX：{exc}") from exc
    slides: list[dict[str, Any]] = []
    for index, slide in enumerate(presentation.slides, 1):
        title_shape = slide.shapes.title
        if title_shape is None:
            title_shape = next(
                (
                    shape for shape in slide.shapes
                    if shape.name == "Title" and getattr(shape, "has_text_frame", False)
                ),
                None,
            )
        title = title_shape.text if title_shape is not None else ""
        shapes = [
            payload
            for shape in slide.shapes
            if (payload := _shape_payload(shape, title_shape)) is not None
        ]
        notes = ""
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text
        slides.append({
            "index": index,
            "layout": slide.slide_layout.name,
            "title": title,
            "shapes": shapes,
            "notes": notes,
        })
    return {
        "path": str(path.resolve()),
        "bytes": path.stat().st_size,
        "slide_count": len(slides),
        "slides": slides,
    }


def render_text(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for slide in payload["slides"]:
        lines.append(f"Slide {slide['index']} [{slide['layout']}] {slide['title']}".rstrip())
        for shape in slide["shapes"]:
            if shape["kind"] == "picture":
                lines.append(f"  [图片] {shape['name']}")
            elif shape["kind"] == "table":
                lines.append(f"  [表格] {shape['name']}")
                for row in shape["rows"]:
                    lines.append("    | " + " | ".join(str(cell) for cell in row) + " |")
            elif shape["kind"] == "text":
                for paragraph in shape["paragraphs"]:
                    indent = "    " + "  " * int(paragraph["level"])
                    lines.append(f"{indent}- {paragraph['text']}")
        if slide["notes"]:
            lines.append(f"  [备注] {slide['notes']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="读取 PPTX 的标题、文本、表格、图片和备注")
    parser.add_argument("input", help="输入 .pptx 文件")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="输出格式（默认 json）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = Path(args.input).expanduser()
    if not source.is_file():
        raise SkillError(f"输入文件不存在：{source}")
    if source.suffix.casefold() != ".pptx":
        raise SkillError(f"只支持 .pptx 文件：{source}")
    payload = read_presentation(source)
    if args.format == "text":
        print(render_text(payload))
    else:
        write_json(payload)
    return 0


if __name__ == "__main__":
    run_cli(main)
