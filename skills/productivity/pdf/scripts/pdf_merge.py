"""Merge several PDF files into one document, optionally adding bookmarks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _common import open_pdf, require, run, write_pdf


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge PDF files preserving page order.")
    parser.add_argument("inputs", nargs="+", help="input PDF files (in merge order)")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    parser.add_argument("--password", help="password applied to all encrypted inputs")
    parser.add_argument("--no-bookmarks", action="store_true", help="do not import outlines or add per-file bookmarks")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    pypdf = require("pypdf", "pypdf", "PDF merging")
    writer = pypdf.PdfWriter()
    sources: list[dict[str, Any]] = []

    for index, item in enumerate(args.inputs):
        reader = open_pdf(item, args.password)
        writer.append(
            reader,
            outline_item=None if args.no_bookmarks else Path(item).stem,
            import_outline=not args.no_bookmarks,
        )
        if index == 0 and reader.metadata:
            try:
                writer.add_metadata({str(key): str(value) for key, value in reader.metadata.items()})
            except Exception:
                pass
        sources.append({"file": str(Path(item).expanduser().resolve()), "pages": len(reader.pages)})

    if args.compress:
        for page in writer.pages:
            page.compress_content_streams()

    target = write_pdf(writer, args.output)
    result = open_pdf(target)
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "pages": len(result.pages),
                "inputs": sources,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
