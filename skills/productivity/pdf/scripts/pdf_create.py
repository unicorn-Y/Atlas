"""Create a PDF document from a JSON specification.

Spec shape (all keys optional except ``content``)::

    {
      "title": "Quarterly Report",
      "subtitle": "Q3 2026",
      "author": "Atlas",
      "page_size": "A4",
      "orientation": "portrait",
      "margins": {"top": 54, "right": 54, "bottom": 54, "left": 54},
      "header": "Internal",
      "footer": "Confidential",
      "page_numbers": true,
      "page_number_format": "Page {page} of {total}",
      "content": [
        {"type": "heading", "text": "Summary", "level": 1},
        {"type": "paragraph", "text": "Body text..."},
        {"type": "list", "items": ["One", "Two"], "ordered": false},
        {"type": "table", "header": ["A", "B"], "rows": [[1, 2]]},
        {"type": "image", "path": "logo.png", "width": 160},
        {"type": "page_break"}
      ]
    }
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from _common import (
    ScriptError,
    atomic_path,
    bold_variant,
    open_pdf,
    require,
    resolve_font,
    resolve_margins,
    resolve_page_size,
    run,
)


def _load_spec(path: str) -> tuple[dict[str, Any], Path]:
    source = Path(path).expanduser()
    if not source.exists():
        raise ScriptError(f"spec file not found: {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ScriptError(f"invalid JSON in '{source}': {exc}") from exc
    except OSError as exc:
        raise ScriptError(f"cannot read '{source}': {exc}") from exc
    if not isinstance(data, dict):
        raise ScriptError("spec must be a JSON object")
    return data, source.parent


def _blocks(spec: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("content", "blocks"):
        value = spec.get(key)
        if value is not None:
            if not isinstance(value, list):
                raise ScriptError(f"'{key}' must be a list")
            if not all(isinstance(block, dict) for block in value):
                raise ScriptError(f"every entry in '{key}' must be a JSON object")
            return [dict(block) for block in value]
    paragraphs = spec.get("paragraphs")
    if paragraphs is not None:
        if not isinstance(paragraphs, list):
            raise ScriptError("'paragraphs' must be a list of strings")
        return [{"type": "paragraph", "text": str(item)} for item in paragraphs]
    return []


def _make_styles(font_name: str, base_size: float) -> dict[str, Any]:
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle

    bold = bold_variant(font_name)
    return {
        "title": ParagraphStyle(
            "PDFTitle",
            fontName=bold,
            fontSize=22,
            leading=27,
            spaceAfter=6,
            textColor=colors.HexColor("#1F2937"),
        ),
        "subtitle": ParagraphStyle(
            "PDFSubtitle",
            fontName=font_name,
            fontSize=13,
            leading=17,
            spaceAfter=16,
            textColor=colors.HexColor("#4B5563"),
        ),
        "heading1": ParagraphStyle(
            "PDFHeading1", fontName=bold, fontSize=16, leading=20, spaceBefore=12, spaceAfter=6
        ),
        "heading2": ParagraphStyle(
            "PDFHeading2", fontName=bold, fontSize=14, leading=18, spaceBefore=10, spaceAfter=5
        ),
        "heading3": ParagraphStyle(
            "PDFHeading3", fontName=bold, fontSize=12, leading=15, spaceBefore=8, spaceAfter=4
        ),
        "heading4": ParagraphStyle(
            "PDFHeading4", fontName=bold, fontSize=11, leading=14, spaceBefore=6, spaceAfter=3
        ),
        "body": ParagraphStyle(
            "PDFBody",
            fontName=font_name,
            fontSize=base_size,
            leading=base_size * 1.45,
            spaceAfter=8,
        ),
        "cell": ParagraphStyle(
            "PDFCell", fontName=font_name, fontSize=base_size - 0.5, leading=(base_size - 0.5) * 1.25
        ),
        "cell_header": ParagraphStyle(
            "PDFCellHeader",
            fontName=bold,
            fontSize=base_size - 0.5,
            leading=(base_size - 0.5) * 1.25,
        ),
        "bullet": ParagraphStyle(
            "PDFBullet",
            parent=None,
            fontName=font_name,
            fontSize=base_size,
            leading=base_size * 1.4,
            leftIndent=18,
            bulletIndent=4,
            bulletFontName=font_name,
            spaceAfter=3,
        ),
        "quote": ParagraphStyle(
            "PDFQuote",
            fontName=font_name,
            fontSize=base_size,
            leading=base_size * 1.45,
            leftIndent=16,
            rightIndent=8,
            spaceBefore=4,
            spaceAfter=10,
            textColor=colors.HexColor("#4B5563"),
        ),
        "caption": ParagraphStyle(
            "PDFCaption",
            fontName=font_name,
            fontSize=base_size - 1.5,
            leading=(base_size - 1.5) * 1.3,
            alignment=1,
            textColor=colors.HexColor("#6B7280"),
        ),
    }


def _rich_text(raw: dict[str, Any], key: str = "text") -> str:
    text = escape(str(raw.get(key, "") or ""))
    text = text.replace("\n", "<br/>")
    if raw.get("bold"):
        text = f"<b>{text}</b>"
    if raw.get("italic"):
        text = f"<i>{text}</i>"
    return text


def _paragraph(raw: dict[str, Any], style: Any) -> Any:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph

    overrides: dict[str, Any] = {}
    if raw.get("font_size"):
        size = float(raw["font_size"])
        overrides["fontSize"] = size
        overrides["leading"] = size * 1.4
    if raw.get("color"):
        overrides["textColor"] = colors.toColor(str(raw["color"]))
    if raw.get("align"):
        mapping = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT, "justify": TA_JUSTIFY}
        if raw["align"] not in mapping:
            raise ScriptError(f"unknown align '{raw['align']}'")
        overrides["alignment"] = mapping[raw["align"]]
    if raw.get("space_after") is not None:
        overrides["spaceAfter"] = float(raw["space_after"])
    chosen = (
        ParagraphStyle(f"{style.name}-Custom", parent=style, **overrides)
        if overrides
        else style
    )
    return Paragraph(_rich_text(raw), chosen)


def _table_flowable(raw: dict[str, Any], styles: dict[str, Any], content_width: float) -> Any:
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Table, TableStyle

    header = raw.get("header", raw.get("headers", []))
    rows = raw.get("rows", [])
    if header is None:
        header = []
    if not isinstance(header, list):
        raise ScriptError("table 'header' must be a list")
    if not isinstance(rows, list):
        raise ScriptError("table 'rows' must be a list of rows")
    data_rows: list[list[Any]] = []
    if header:
        data_rows.append(list(header))
    for row in rows:
        if not isinstance(row, list):
            raise ScriptError("every table row must be a list")
        data_rows.append(list(row))
    if not data_rows:
        return None
    column_count = max(len(row) for row in data_rows)
    for row in data_rows:
        row.extend([""] * (column_count - len(row)))

    cell_style = styles["cell"]
    header_style = styles["cell_header"]
    body_size = float(raw.get("font_size") or cell_style.fontSize)
    if body_size != cell_style.fontSize:
        from reportlab.lib.styles import ParagraphStyle

        cell_style = ParagraphStyle(
            "PDFCellCustom",
            parent=cell_style,
            fontSize=body_size,
            leading=body_size * 1.25,
        )
        header_style = ParagraphStyle(
            "PDFCellHeaderCustom",
            parent=header_style,
            fontSize=body_size,
            leading=body_size * 1.25,
        )

    rendered: list[list[Any]] = []
    for row_index, row in enumerate(data_rows):
        rendered_row = []
        for cell in row:
            if cell is None:
                cell = ""
            text = escape(str(cell)).replace("\n", "<br/>")
            rendered_row.append(
                Paragraph(text, header_style if row_index == 0 and header else cell_style)
            )
        rendered.append(rendered_row)

    widths = raw.get("col_widths")
    if widths is not None:
        if not isinstance(widths, list) or len(widths) != column_count:
            raise ScriptError(f"table 'col_widths' must contain {column_count} numbers")
        numeric = [float(value) for value in widths]
        if all(value <= 1.0 for value in numeric) and sum(numeric) <= 1.05:
            col_widths = [content_width * value for value in numeric]
        else:
            col_widths = numeric
    else:
        col_widths = [content_width / column_count] * column_count

    table = Table(rendered, colWidths=col_widths, repeatRows=1 if header else 0, hAlign="LEFT")
    commands: list[tuple[Any, ...]] = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor(str(raw.get("grid_color", "#AAB4C0")))),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]
    if header:
        commands.append(
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(str(raw.get("header_bg", "#E8EEF7"))))
        )
    if raw.get("zebra", True):
        for row_index in range(1 + (1 if header else 0), len(rendered)):
            if (row_index - (1 if header else 0)) % 2 == 0:
                commands.append(
                    ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#F7F9FC"))
                )
    table.setStyle(TableStyle(commands))
    return table


def _image_flowable(raw: dict[str, Any], spec_dir: Path, styles: dict[str, Any], content_width: float) -> Any:
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Image, KeepTogether, Paragraph

    value = raw.get("path")
    if not value:
        raise ScriptError("image block needs 'path'")
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = spec_dir / path
    if not path.exists():
        raise ScriptError(f"image not found: {path}")
    try:
        intrinsic_width, intrinsic_height = ImageReader(str(path)).getSize()
    except Exception as exc:
        raise ScriptError(f"cannot read image '{path}': {exc}") from exc

    width = raw.get("width")
    height = raw.get("height")
    if width is None and height is None:
        width = float(intrinsic_width)
        height = float(intrinsic_height)
    elif width is None:
        height = float(height)
        width = height * float(intrinsic_width) / float(intrinsic_height)
    elif height is None:
        width = float(width)
        height = width * float(intrinsic_height) / float(intrinsic_width)
    else:
        width, height = float(width), float(height)
    if width > content_width:
        scale = content_width / width
        width *= scale
        height *= scale

    image = Image(str(path), width=width, height=height)
    align = str(raw.get("align", "left")).lower()
    image.hAlign = {"left": "LEFT", "center": "CENTER", "right": "RIGHT"}.get(align, "LEFT")
    caption = raw.get("caption")
    if caption:
        return KeepTogether([image, Paragraph(escape(str(caption)), styles["caption"])])
    return image


def _render_blocks(
    blocks: list[dict[str, Any]],
    styles: dict[str, Any],
    spec_dir: Path,
    content_width: float,
) -> list[Any]:
    from reportlab.lib import colors
    from reportlab.platypus import (
        HRFlowable,
        PageBreak,
        Paragraph,
        Preformatted,
        Spacer,
    )

    story: list[Any] = []
    for raw in blocks:
        kind = str(raw.get("type", "paragraph")).lower()
        if kind == "title":
            story.append(_paragraph(raw, styles["title"]))
        elif kind == "subtitle":
            story.append(_paragraph(raw, styles["subtitle"]))
        elif kind == "heading":
            level = int(raw.get("level", 1))
            level = min(max(level, 1), 4)
            story.append(_paragraph(raw, styles[f"heading{level}"]))
        elif kind == "paragraph":
            story.append(_paragraph(raw, styles["body"]))
        elif kind == "quote":
            story.append(_paragraph(raw, styles["quote"]))
        elif kind == "list":
            items = raw.get("items", [])
            if not isinstance(items, list):
                raise ScriptError("list 'items' must be a list")
            ordered = bool(raw.get("ordered", False))
            start = int(raw.get("start", 1))
            bullet_style = styles["bullet"]
            for index, item in enumerate(items):
                text = item.get("text", "") if isinstance(item, dict) else item
                text = escape(str(text)).replace("\n", "<br/>")
                bullet = f"{start + index}." if ordered else "•"
                story.append(Paragraph(text, bullet_style, bulletText=bullet))
        elif kind == "table":
            table = _table_flowable(raw, styles, content_width)
            if table is not None:
                story.append(table)
                story.append(Spacer(1, 8))
        elif kind == "image":
            story.append(_image_flowable(raw, spec_dir, styles, content_width))
            story.append(Spacer(1, 8))
        elif kind in {"divider", "hr"}:
            story.append(
                HRFlowable(
                    width="100%",
                    thickness=float(raw.get("thickness", 0.7)),
                    color=colors.toColor(str(raw.get("color", "#9CA3AF"))),
                    spaceBefore=float(raw.get("space_before", 2)),
                    spaceAfter=float(raw.get("space_after", 10)),
                )
            )
        elif kind == "spacer":
            story.append(Spacer(1, float(raw.get("height", 12))))
        elif kind == "page_break":
            story.append(PageBreak())
        elif kind == "code":
            code_style = styles["body"].clone("PDFCode")
            code_style.fontName = "Courier"
            code_style.fontSize = float(raw.get("font_size", 8.5))
            code_style.leading = code_style.fontSize * 1.25
            code_style.backColor = colors.HexColor("#F3F4F6")
            story.append(Preformatted(str(raw.get("text", "")), code_style))
            story.append(Spacer(1, 8))
        else:
            raise ScriptError(f"unknown content block type '{kind}'")
    return story


def _page_decorator(config: dict[str, Any], margins: dict[str, float], font_name: str) -> Any:
    from reportlab.lib import colors

    header = config.get("header")
    footer = config.get("footer")
    page_numbers = config.get("page_numbers", False)
    number_format = str(config.get("page_number_format", "Page {page} of {total}"))
    if isinstance(page_numbers, dict):
        number_format = str(page_numbers.get("format", number_format))
    header_size = float(config.get("header_font_size", 8.5))
    footer_size = float(config.get("footer_font_size", 8.5))

    def draw(canvas: Any, total: int) -> None:
        page_number = canvas.getPageNumber()
        canvas.saveState()
        canvas.setFillColor(colors.HexColor("#6B7280"))
        width, height = canvas._pagesize
        if header:
            text = str(header).format(page=page_number, total=total)
            canvas.setFont(font_name, header_size)
            canvas.drawCentredString(width / 2.0, height - margins["top"] / 2.0, text)
        if footer:
            text = str(footer).format(page=page_number, total=total)
            canvas.setFont(font_name, footer_size)
            canvas.drawString(margins["left"], margins["bottom"] / 2.0, text)
        if page_numbers:
            text = number_format.format(page=page_number, total=total)
            canvas.setFont(font_name, footer_size)
            if footer:
                canvas.drawRightString(width - margins["right"], margins["bottom"] / 2.0, text)
            else:
                canvas.drawCentredString(width / 2.0, margins["bottom"] / 2.0, text)
        canvas.restoreState()

    return draw


def create_pdf(spec: dict[str, Any], spec_dir: Path, output: str, compress: bool) -> Path:
    """Render *spec* to *output* and return the final path."""

    require("reportlab", "reportlab", "PDF generation")
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.platypus import SimpleDocTemplate

    page_size = resolve_page_size(spec.get("page_size", "A4"), str(spec.get("orientation", "portrait")))
    margins = resolve_margins(spec.get("margins"))
    base_size = float(spec.get("font_size", 10.5))
    all_text = json.dumps(spec, ensure_ascii=False)
    font_name = resolve_font(str(spec["font"]) if spec.get("font") else None, all_text)
    styles = _make_styles(font_name, base_size)

    blocks = _blocks(spec)
    show_title = bool(spec.get("show_title", True))
    if show_title and spec.get("title") and not any(block.get("type") == "title" for block in blocks):
        blocks.insert(0, {"type": "title", "text": str(spec["title"])})
    if show_title and spec.get("subtitle") and not any(block.get("type") == "subtitle" for block in blocks):
        insert_at = 1 if blocks and blocks[0].get("type") == "title" else 0
        blocks.insert(insert_at, {"type": "subtitle", "text": str(spec["subtitle"])})
    if not blocks:
        raise ScriptError("spec contains no content blocks")

    content_width = page_size[0] - margins["left"] - margins["right"]
    story = _render_blocks(blocks, styles, spec_dir, content_width)

    class NumberedCanvas(Canvas):
        def __init__(self, *args: Any, page_decorator: Any = None, **kwargs: Any) -> None:
            self._page_decorator = page_decorator
            super().__init__(*args, **kwargs)
            self._saved_page_states: list[dict[str, Any]] = []

        def showPage(self) -> None:
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self) -> None:
            total = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                if self._page_decorator:
                    self._page_decorator(self, total)
                Canvas.showPage(self)
            Canvas.save(self)

    metadata = spec.get("metadata") if isinstance(spec.get("metadata"), dict) else {}
    title = str(metadata.get("title", spec.get("title", "") or ""))
    author = str(metadata.get("author", spec.get("author", "") or ""))
    subject = str(metadata.get("subject", spec.get("subject", "") or ""))
    keywords = metadata.get("keywords", spec.get("keywords", ""))
    if isinstance(keywords, (list, tuple)):
        keywords = ", ".join(str(item) for item in keywords)

    target = Path(output).expanduser()
    with atomic_path(target) as temp_path:
        doc = SimpleDocTemplate(
            str(temp_path),
            pagesize=page_size,
            leftMargin=margins["left"],
            rightMargin=margins["right"],
            topMargin=margins["top"],
            bottomMargin=margins["bottom"],
            title=title,
            author=author,
            subject=subject,
            creator=str(metadata.get("creator", "Atlas PDF Skill")),
            keywords=str(keywords or ""),
            pageCompression=1 if compress else 0,
        )
        decorator = _page_decorator(spec, margins, font_name)
        doc.build(story, canvasmaker=lambda *args, **kwargs: NumberedCanvas(*args, page_decorator=decorator, **kwargs))
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a PDF from a JSON spec.")
    parser.add_argument("spec", help="path to the JSON specification")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    spec, spec_dir = _load_spec(args.spec)
    target = create_pdf(spec, spec_dir, args.output, args.compress)
    reader = open_pdf(target)
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "pages": len(reader.pages),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
