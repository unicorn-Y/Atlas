"""Fill AcroForm fields from a JSON mapping, optionally flattening the result."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from _common import ScriptError, open_pdf, require, run, write_pdf


class _DuplicateXObjectFilter(logging.Filter):
    """Hide pypdf's harmless duplicate-XObject warning when flattening radio groups."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "already added to page resources" not in record.getMessage()


def _load_values(path: str) -> dict[str, Any]:
    source = Path(path).expanduser()
    if not source.exists():
        raise ScriptError(f"fields JSON not found: {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ScriptError(f"invalid JSON in '{source}': {exc}") from exc
    except OSError as exc:
        raise ScriptError(f"cannot read '{source}': {exc}") from exc

    if isinstance(data, dict):
        return {str(key): value for key, value in data.items()}
    if isinstance(data, list):
        result: dict[str, Any] = {}
        for item in data:
            if not isinstance(item, dict) or "name" not in item:
                raise ScriptError("list entries must be objects with 'name' and 'value'")
            result[str(item["name"])] = item.get("value")
        return result
    raise ScriptError("fields JSON must be an object or a list of {name, value} objects")


def _normalise_values(reader: Any, values: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Convert JSON-friendly values to the strings pypdf expects for each field type."""

    try:
        fields = reader.get_fields() or {}
    except Exception:
        fields = {}
    normalised: dict[str, Any] = {}
    unknown: list[str] = []
    for name, value in values.items():
        field = fields.get(name)
        if field is None:
            # Be tolerant about leading slashes in field names.
            for candidate in fields:
                if str(candidate).lstrip("/") == name.lstrip("/"):
                    field = fields[candidate]
                    name = str(candidate)
                    break
        if field is None:
            unknown.append(name)
        field_type = str(field.get("/FT", "")) if isinstance(field, dict) else ""
        if field_type == "/Btn":
            if isinstance(value, (int, float)):
                normalised[name] = "/Yes" if value else "/Off"
            elif isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in {"true", "yes", "on", "1", "checked"}:
                    normalised[name] = "/Yes"
                elif lowered in {"false", "no", "off", "0", "unchecked", ""}:
                    normalised[name] = "/Off"
                else:
                    normalised[name] = value if value.startswith("/") else f"/{value}"
            else:
                normalised[name] = "/Yes" if value else "/Off"
        elif isinstance(value, list):
            normalised[name] = [str(item) for item in value]
        elif value is None:
            normalised[name] = ""
        else:
            normalised[name] = str(value)
    return normalised, unknown


def main() -> int:
    parser = argparse.ArgumentParser(description="Fill a PDF AcroForm from JSON values.")
    parser.add_argument("pdf", help="input form PDF")
    parser.add_argument("--fields-json", required=True, help="JSON object mapping field names to values")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    parser.add_argument("--flatten", action="store_true", help="bake appearances into the page and remove widgets")
    parser.add_argument("--password", help="password for an encrypted PDF")
    parser.add_argument("--compress", action="store_true", help="compress content streams")
    args = parser.parse_args()

    pypdf = require("pypdf", "pypdf", "PDF form filling")
    reader = open_pdf(args.pdf, args.password)
    if not reader.get_fields():
        raise ScriptError(f"'{args.pdf}' has no AcroForm fields")
    values, unknown = _normalise_values(reader, _load_values(args.fields_json))

    if args.flatten:
        logging.getLogger("pypdf._writer").addFilter(_DuplicateXObjectFilter())

    writer = pypdf.PdfWriter(clone_from=reader)
    pages = [page for page in writer.pages if "/Annots" in page]
    for page in pages:
        writer.update_page_form_field_values(page, values, flatten=args.flatten)
    if args.flatten:
        writer.remove_annotations("/Widget")
        if "/AcroForm" in writer._root_object:
            del writer._root_object["/AcroForm"]
    else:
        writer.set_need_appearances_writer(True)
    if args.compress:
        for page in writer.pages:
            page.compress_content_streams()

    target = write_pdf(writer, args.output)

    result = open_pdf(target)
    try:
        remaining = result.get_fields() or {}
    except Exception:
        remaining = {}
    filled = {
        name: (field.get("/V") if isinstance(field, dict) else None)
        for name, field in remaining.items()
    }
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "filled": sorted(values),
                "unknown_fields": unknown,
                "flattened": bool(args.flatten),
                "remaining_fields": len(remaining),
                "values": {str(key): str(value) for key, value in filled.items()},
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
