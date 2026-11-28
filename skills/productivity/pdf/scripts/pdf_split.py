"""Extract selected pages from a PDF and optionally rotate them.

Examples::

    python pdf_split.py doc.pdf --pages 1-3,7 -o part.pdf
    python pdf_split.py doc.pdf --pages 2-4 --rotate 90 -o rotated.pdf
    python pdf_split.py doc.pdf --split-each --out-dir parts/
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _common import ScriptError, open_pdf, parse_pages, require, run, write_pdf


def _prepare_page(page: Any, rotate: int | None, compress: bool) -> None:
    if rotate:
        if rotate % 90 != 0:
            raise ScriptError("--rotate must be a multiple of 90 degrees")
        page.rotate(rotate)
    if compress:
        page.compress_content_streams()


def main() -> int:
    parser = argparse.ArgumentParser(description="Split pages out of a PDF, optionally rotating them.")
    parser.add_argument("pdf", help="input PDF path")
    parser.add_argument("--pages", help="1-based page selection, e.g. 1-3,7 (default: all pages)")
    parser.add_argument("-o", "--output", help="output PDF path for one selected range")
    parser.add_argument("--split-each", action="store_true", help="write one PDF per selected page")
    parser.add_argument("--out-dir", help="output directory used with --split-each")
    parser.add_argument("--rotate", type=int, help="clockwise rotation in degrees (multiple of 90)")
    parser.add_argument("--password", help="password for an encrypted PDF")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    pypdf = require("pypdf", "pypdf", "PDF splitting")
    reader = open_pdf(args.pdf, args.password)
    selected = parse_pages(args.pages, len(reader.pages))

    if args.split_each:
        if not args.out_dir:
            raise ScriptError("--split-each requires --out-dir")
        if args.output:
            raise ScriptError("--output cannot be combined with --split-each")
        directory = Path(args.out_dir).expanduser()
        outputs: list[str] = []
        stem = Path(args.pdf).stem
        for index in selected:
            page = reader.pages[index]
            _prepare_page(page, args.rotate, args.compress)
            writer = pypdf.PdfWriter()
            writer.add_page(page)
            target = directory / f"{stem}_page_{index + 1:03d}.pdf"
            write_pdf(writer, target)
            outputs.append(str(target.resolve()))
        print(json.dumps({"ok": True, "outputs": outputs, "pages": len(outputs)}, ensure_ascii=False))
        return 0

    if not args.output:
        raise ScriptError("provide --output (or use --split-each with --out-dir)")
    writer = pypdf.PdfWriter()
    for index in selected:
        page = reader.pages[index]
        _prepare_page(page, args.rotate, args.compress)
        writer.add_page(page)
    if reader.metadata:
        try:
            writer.add_metadata({str(key): str(value) for key, value in reader.metadata.items()})
        except Exception:
            pass

    target = write_pdf(writer, args.output)
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "pages": len(selected),
                "selected": [index + 1 for index in selected],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
