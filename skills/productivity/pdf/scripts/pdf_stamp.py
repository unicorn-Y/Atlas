"""Stamp text or an image onto selected pages of a PDF."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

from _common import (
    ScriptError,
    open_pdf,
    parse_pages,
    require,
    resolve_font,
    run,
    write_pdf,
)


def _image_with_opacity(path: Path, opacity: float) -> tuple[Any, bool]:
    """Return a ReportLab image source, applying opacity with Pillow if needed."""

    if opacity >= 0.999:
        return str(path), False
    require("PIL.Image", "Pillow", "image opacity")
    from PIL import Image

    try:
        image = Image.open(path).convert("RGBA")
    except Exception as exc:
        raise ScriptError(f"cannot read image '{path}': {exc}") from exc
    alpha = image.getchannel("A").point(lambda value: int(value * opacity))
    image.putalpha(alpha)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    buffer.seek(0)
    return buffer, True


def _make_overlay(width: float, height: float, args: argparse.Namespace) -> io.BytesIO:
    from reportlab.lib import colors
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfgen import canvas

    buffer = io.BytesIO()
    pdf_canvas = canvas.Canvas(buffer, pagesize=(width, height))

    if args.text is not None:
        text = str(args.text)
        font_name = resolve_font(args.font, text)
        size = float(args.size)
        text_width = pdfmetrics.stringWidth(text, font_name, size)
        x = float(args.x) if args.x is not None else (width - text_width) / 2.0
        y = float(args.y) if args.y is not None else (height - size) / 2.0
        pdf_canvas.saveState()
        pdf_canvas.setFillColor(colors.toColor(str(args.color)))
        pdf_canvas.setFillAlpha(float(args.opacity))
        pdf_canvas.translate(x, y)
        pdf_canvas.rotate(float(args.rotation))
        pdf_canvas.setFont(font_name, size)
        pdf_canvas.drawString(0, 0, text)
        pdf_canvas.restoreState()
    else:
        path = Path(str(args.image)).expanduser()
        if not path.exists():
            raise ScriptError(f"image not found: {path}")
        try:
            intrinsic_width, intrinsic_height = ImageReader(str(path)).getSize()
        except Exception as exc:
            raise ScriptError(f"cannot read image '{path}': {exc}") from exc
        if args.width is None and args.height is None:
            image_width, image_height = float(intrinsic_width), float(intrinsic_height)
        elif args.width is None:
            image_height = float(args.height)
            image_width = image_height * float(intrinsic_width) / float(intrinsic_height)
        elif args.height is None:
            image_width = float(args.width)
            image_height = image_width * float(intrinsic_height) / float(intrinsic_width)
        else:
            image_width, image_height = float(args.width), float(args.height)
        if image_width > width:
            scale = width / image_width
            image_width *= scale
            image_height *= scale
        if image_height > height:
            scale = height / image_height
            image_width *= scale
            image_height *= scale
        x = float(args.x) if args.x is not None else (width - image_width) / 2.0
        y = float(args.y) if args.y is not None else (height - image_height) / 2.0
        source, owned = _image_with_opacity(path, float(args.opacity))
        pdf_canvas.drawImage(
            ImageReader(source) if owned else source,
            x,
            y,
            width=image_width,
            height=image_height,
            mask="auto",
        )
        if owned:
            source.close()

    pdf_canvas.save()
    buffer.seek(0)
    return buffer


def main() -> int:
    parser = argparse.ArgumentParser(description="Stamp text or an image onto PDF pages.")
    parser.add_argument("pdf", help="input PDF path")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--text", help="text to draw")
    source.add_argument("--image", help="image file to draw")
    parser.add_argument("--x", type=float, help="X position in PDF points (default: centred)")
    parser.add_argument("--y", type=float, help="Y position in PDF points (default: centred)")
    parser.add_argument("--size", "--font-size", dest="size", type=float, default=36.0, help="font size in points")
    parser.add_argument("--font", help="standard font name or path to a .ttf file")
    parser.add_argument("--color", default="#D00000", help="text colour name or hex value")
    parser.add_argument("--rotation", type=float, default=0.0, help="counter-clockwise rotation in degrees")
    parser.add_argument("--opacity", type=float, default=1.0, help="opacity from 0 to 1")
    parser.add_argument("--width", type=float, help="image width in points")
    parser.add_argument("--height", type=float, help="image height in points")
    parser.add_argument("--pages", help="1-based page selection (default: all pages)")
    parser.add_argument("--password", help="password for an encrypted PDF")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    if not 0.0 <= float(args.opacity) <= 1.0:
        raise ScriptError("--opacity must be between 0 and 1")

    pypdf = require("pypdf", "pypdf", "PDF stamping")
    reader = open_pdf(args.pdf, args.password)
    selected = parse_pages(args.pages, len(reader.pages))
    writer = pypdf.PdfWriter()

    for index in selected:
        page = reader.pages[index]
        box = page.mediabox
        overlay_buffer = _make_overlay(float(box.width), float(box.height), args)
        overlay_page = pypdf.PdfReader(overlay_buffer).pages[0]
        page.merge_page(overlay_page, over=True)
        if args.compress:
            page.compress_content_streams()
        writer.add_page(page)

    target = write_pdf(writer, args.output)
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "pages": len(selected),
                "mode": "text" if args.text is not None else "image",
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
