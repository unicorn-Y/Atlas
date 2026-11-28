"""Apply a PDF page as a watermark/stamp over every page of a document."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _common import ScriptError, open_pdf, parse_pages, require, run, write_pdf


def _page_size(page: Any) -> tuple[float, float]:
    box = page.mediabox
    return float(box.width), float(box.height)


def main() -> int:
    parser = argparse.ArgumentParser(description="Overlay or underlay a PDF page on selected pages.")
    parser.add_argument("pdf", help="input PDF path")
    parser.add_argument("--stamp", required=True, help="PDF whose page is used as the watermark")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    parser.add_argument("--pages", help="1-based page selection (default: all pages)")
    parser.add_argument("--stamp-page", type=int, default=1, help="1-based page of the stamp PDF (default: 1)")
    parser.add_argument("--behind", action="store_true", help="place the stamp behind the page content")
    parser.add_argument("--password", help="password for the input PDF")
    parser.add_argument("--stamp-password", help="password for the stamp PDF")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    pypdf = require("pypdf", "pypdf", "PDF watermarking")
    reader = open_pdf(args.pdf, args.password)
    stamp_reader = open_pdf(args.stamp, args.stamp_password)
    selected = parse_pages(args.pages, len(reader.pages))
    if args.stamp_page < 1 or args.stamp_page > len(stamp_reader.pages):
        raise ScriptError(
            f"--stamp-page {args.stamp_page} is out of range "
            f"(stamp has {len(stamp_reader.pages)} pages)"
        )
    stamp_page = stamp_reader.pages[args.stamp_page - 1]
    stamp_width, stamp_height = _page_size(stamp_page)

    writer = pypdf.PdfWriter()
    for index in selected:
        page = reader.pages[index]
        page_width, page_height = _page_size(page)
        same_size = abs(page_width - stamp_width) < 0.01 and abs(page_height - stamp_height) < 0.01
        if same_size:
            page.merge_page(stamp_page, over=not args.behind)
        else:
            scale_x = page_width / stamp_width if stamp_width else 1.0
            scale_y = page_height / stamp_height if stamp_height else 1.0
            page.merge_transformed_page(
                stamp_page,
                pypdf.Transformation().scale(scale_x, scale_y),
                over=not args.behind,
            )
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
                "stamp": str(Path(args.stamp).expanduser().resolve()),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
