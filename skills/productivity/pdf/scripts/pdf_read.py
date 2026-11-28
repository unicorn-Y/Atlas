"""Extract text, tables, metadata and AcroForm field values from a PDF.

Examples::

    python pdf_read.py doc.pdf --text
    python pdf_read.py doc.pdf --tables --csv-dir tables/
    python pdf_read.py doc.pdf --meta
    python pdf_read.py form.pdf --fields
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from _common import (
    ScriptError,
    atomic_text_writer,
    jsonable,
    open_pdf,
    parse_pages,
    require,
    run,
)


def _clean_value(value: Any) -> Any:
    """Turn pypdf NameObject-style values into friendly JSON values."""

    converted = jsonable(value)
    if isinstance(converted, str) and converted.startswith("/") and " " not in converted:
        return converted[1:]
    return converted


def _extract_meta(reader: Any, path: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    try:
        if reader.metadata:
            metadata = {str(key).lstrip("/"): jsonable(value) for key, value in reader.metadata.items()}
    except Exception:
        metadata = {}

    page_sizes: list[dict[str, Any]] = []
    likely_scanned: list[int] = []
    for index, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if not text.strip():
            likely_scanned.append(index + 1)
        box = page.mediabox
        page_sizes.append(
            {
                "page": index + 1,
                "width": round(float(box.width), 2),
                "height": round(float(box.height), 2),
                "rotation": int(page.rotation or 0),
            }
        )

    return {
        "file": str(Path(path).expanduser().resolve()),
        "pages": len(reader.pages),
        "encrypted": reader.is_encrypted,
        "metadata": metadata,
        "likely_scanned_pages": likely_scanned,
        "page_sizes": page_sizes,
    }


def _extract_text(reader: Any, pages: list[int]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index in pages:
        try:
            text = reader.pages[index].extract_text() or ""
            error = None
        except Exception as exc:  # pragma: no cover - malformed PDFs
            text = ""
            error = str(exc)
        item: dict[str, Any] = {"page": index + 1, "text": text}
        if error:
            item["error"] = error
        result.append(item)
    return result


def _extract_fields(reader: Any) -> list[dict[str, Any]]:
    try:
        fields = reader.get_fields() or {}
    except Exception as exc:
        raise ScriptError(f"cannot read form fields: {exc}") from exc

    type_names = {"/Tx": "text", "/Btn": "button", "/Ch": "choice", "/Sig": "signature"}
    result: list[dict[str, Any]] = []
    for name, field in fields.items():
        if not isinstance(field, dict):
            field = {}
        field_type = str(field.get("/FT", ""))
        entry: dict[str, Any] = {
            "name": str(name),
            "type": type_names.get(field_type, field_type.lstrip("/") or "unknown"),
            "value": _clean_value(field.get("/V")),
            "default": _clean_value(field.get("/DV")),
            "required": bool(int(field.get("/Ff", 0) or 0) & 2),
            "read_only": bool(int(field.get("/Ff", 0) or 0) & 1),
        }
        options = field.get("/Opt")
        if options:
            entry["options"] = [_clean_value(option) for option in options]
        max_length = field.get("/MaxLen")
        if max_length is not None:
            entry["max_length"] = int(max_length)
        result.append(entry)
    return result


def _write_table_csv(
    csv_dir: Path, page_number: int, table_number: int, rows: list[list[str]]
) -> Path:
    csv_dir.mkdir(parents=True, exist_ok=True)
    path = csv_dir / f"page_{page_number:03d}_table_{table_number:02d}.csv"
    with atomic_text_writer(path, encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)
    return path


def _extract_tables(
    path: str,
    pages_spec: str | None,
    password: str | None,
    csv_dir: str | None,
    total_pages: int,
) -> list[dict[str, Any]]:
    pdfplumber = require("pdfplumber", "pdfplumber", "table extraction")
    selected = parse_pages(pages_spec, total_pages)
    output: list[dict[str, Any]] = []
    directory = Path(csv_dir).expanduser() if csv_dir else None
    try:
        with pdfplumber.open(str(path), password=password or "") as pdf:
            for index in selected:
                page = pdf.pages[index]
                try:
                    tables = page.extract_tables() or []
                except Exception as exc:
                    output.append({"page": index + 1, "tables": [], "error": str(exc)})
                    continue
                cleaned: list[list[list[str]]] = []
                csv_files: list[str] = []
                for table_number, table in enumerate(tables, start=1):
                    rows = [
                        ["" if cell is None else str(cell) for cell in row]
                        for row in table
                    ]
                    cleaned.append(rows)
                    if directory is not None:
                        csv_files.append(
                            str(_write_table_csv(directory, index + 1, table_number, rows).resolve())
                        )
                item: dict[str, Any] = {"page": index + 1, "tables": cleaned}
                if csv_files:
                    item["csv"] = csv_files
                output.append(item)
    except ScriptError:
        raise
    except Exception as exc:
        raise ScriptError(f"cannot extract tables: {exc}") from exc
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description="Read text, tables, metadata or form fields from a PDF.")
    parser.add_argument("pdf", help="input PDF path")
    parser.add_argument("--text", action="store_true", help="extract per-page text")
    parser.add_argument("--tables", action="store_true", help="extract tables (requires pdfplumber)")
    parser.add_argument("--meta", action="store_true", help="show metadata and page information")
    parser.add_argument("--fields", action="store_true", help="list AcroForm fields and values")
    parser.add_argument("--csv-dir", help="write each extracted table to a CSV file in this directory")
    parser.add_argument("--pages", help="page selection for --text/--tables (1-based, e.g. 1-3,7)")
    parser.add_argument("--password", help="password for an encrypted PDF")
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    args = parser.parse_args()

    if not any((args.text, args.tables, args.meta, args.fields)):
        args.meta = True
    if args.csv_dir and not args.tables:
        args.tables = True

    reader = open_pdf(args.pdf, args.password)
    payload: dict[str, Any] = {"file": str(Path(args.pdf).expanduser().resolve())}

    if args.meta:
        payload["meta"] = _extract_meta(reader, args.pdf)
    pages = parse_pages(args.pages, len(reader.pages)) if (args.text or args.tables) else []
    if args.text:
        payload["text"] = _extract_text(reader, pages)
    if args.tables:
        payload["tables"] = _extract_tables(
            args.pdf, args.pages, args.password, args.csv_dir, len(reader.pages)
        )
    if args.fields:
        payload["fields"] = _extract_fields(reader)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.meta:
        print("== Metadata ==")
        print(json.dumps(payload["meta"], ensure_ascii=False, indent=2))
    if args.text:
        print("== Text ==")
        for item in payload["text"]:
            print(f"--- Page {item['page']} ---")
            print(item["text"])
            if item.get("error"):
                print(f"[extract error: {item['error']}]")
    if args.tables:
        print("== Tables ==")
        for item in payload["tables"]:
            print(f"--- Page {item['page']} ---")
            if not item["tables"]:
                print("(no tables found)")
            for table_number, table in enumerate(item["tables"], start=1):
                print(f"Table {table_number}:")
                print(json.dumps(table, ensure_ascii=False))
            for csv_path in item.get("csv", []):
                print(f"CSV: {csv_path}")
            if item.get("error"):
                print(f"[extract error: {item['error']}]")
    if args.fields:
        print("== Fields ==")
        print(json.dumps(payload["fields"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
