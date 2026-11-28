"""Rasterise selected PDF pages to PNG or JPEG using pypdfium2.

This script is optional: when pypdfium2 is not installed it prints an
executable ``pip install pypdfium2`` hint and exits with code 2.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

from _common import ScriptError, atomic_write_bytes, parse_pages, require, run


def main() -> int:
    parser = argparse.ArgumentParser(description="Render PDF pages to images (requires pypdfium2).")
    parser.add_argument("pdf", help="input PDF path")
    parser.add_argument("--pages", help="1-based page selection, e.g. 1-3 (default: all pages)")
    parser.add_argument("--out-dir", required=True, help="directory for rendered images")
    parser.add_argument("--dpi", type=float, default=150.0, help="render resolution (default: 150)")
    parser.add_argument("--format", choices=("png", "jpg", "jpeg"), default="png", help="image format")
    parser.add_argument("--prefix", help="output filename prefix (default: PDF stem)")
    parser.add_argument("--password", help="password for an encrypted PDF")
    args = parser.parse_args()

    if args.dpi <= 0:
        raise ScriptError("--dpi must be positive")

    pdfium = require("pypdfium2", "pypdfium2", "page rasterization")
    source = Path(args.pdf).expanduser()
    if not source.exists():
        raise ScriptError(f"input PDF not found: {source}")

    try:
        document = pdfium.PdfDocument(str(source), password=args.password or None)
    except Exception as exc:
        raise ScriptError(f"cannot open '{source}' with pypdfium2: {exc}") from exc

    try:
        total_pages = len(document)
        selected = parse_pages(args.pages, total_pages)
        directory = Path(args.out_dir).expanduser()
        prefix = args.prefix or source.stem
        extension = "jpg" if args.format in {"jpg", "jpeg"} else "png"
        scale = args.dpi / 72.0
        outputs: list[str] = []

        for index in selected:
            page = document[index]
            try:
                bitmap = page.render(scale=scale, may_draw_forms=True)
                image = bitmap.to_pil()
                buffer = io.BytesIO()
                if extension == "jpg":
                    image.save(buffer, format="JPEG", quality=90)
                else:
                    image.save(buffer, format="PNG")
            except Exception as exc:
                raise ScriptError(f"cannot render page {index + 1}: {exc}") from exc
            target = directory / f"{prefix}_page_{index + 1:03d}.{extension}"
            atomic_write_bytes(target, buffer.getvalue())
            outputs.append(str(target.resolve()))
            buffer.close()
            image.close()
            bitmap.close()
    finally:
        document.close()

    print(
        json.dumps(
            {
                "ok": True,
                "out_dir": str(directory.resolve()),
                "dpi": args.dpi,
                "format": extension,
                "outputs": outputs,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
