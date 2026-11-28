"""Lint a JSON form specification before building the AcroForm.

Checks page bounds, overlapping elements, duplicate field names, option lists,
and labels that are wider than their fields.  Exit code 1 means the layout has
errors; warnings alone exit 0 unless ``--strict`` is used.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _common import ScriptError, resolve_font, run
from _forms import Element, PreparedForm, load_form_spec, prepare_form


def _font_for(spec: dict[str, Any]) -> str:
    return resolve_font(
        str(spec["font"]) if spec.get("font") else None,
        json.dumps(spec, ensure_ascii=False),
    )


def _intersects(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> float:
    x0 = max(first[0], second[0])
    y0 = max(first[1], second[1])
    x1 = min(first[2], second[2])
    y1 = min(first[3], second[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def lint_form(spec: dict[str, Any]) -> dict[str, Any]:
    prepared: PreparedForm = prepare_form(spec)
    font_name = _font_for(spec)
    from reportlab.pdfbase import pdfmetrics

    issues: list[dict[str, Any]] = []

    def add(severity: str, page: int, element: Element, message: str) -> None:
        issues.append(
            {
                "severity": severity,
                "page": page,
                "element": element.name or element.kind,
                "message": message,
            }
        )

    page_width, page_height = prepared.page_size
    left = prepared.margins["left"]
    right = page_width - prepared.margins["right"]
    bottom = prepared.margins["bottom"]
    top = page_height - prepared.margins["top"]

    for page_index, page in enumerate(prepared.pages, start=1):
        elements = page.elements
        for element in elements:
            x0, y0, x1, y1 = element.outer_bounds()
            if x0 < left - 0.01:
                add("error", page_index, element, f"left edge {x0:.1f} is outside the left margin {left:.1f}")
            if x1 > right + 0.01:
                add("error", page_index, element, f"right edge {x1:.1f} exceeds the right margin {right:.1f}")
            if y0 < bottom - 0.01:
                add("error", page_index, element, f"bottom edge {y0:.1f} is below the bottom margin {bottom:.1f}")
            if y1 > top + 0.01:
                add("error", page_index, element, f"top edge {y1:.1f} exceeds the top margin {top:.1f}")

            font_size = float(element.raw.get("font_size", prepared.font_size))
            if font_size < 7:
                add("warning", page_index, element, f"font size {font_size:g} pt is small")

            if element.is_field and element.label:
                label_width = pdfmetrics.stringWidth(element.label, font_name, font_size)
                available_width = element.width
                if element.kind == "checkbox":
                    label_width += min(element.width, element.height) + 6
                    available_width = right - element.x
                if label_width > available_width + 0.5:
                    add(
                        "warning",
                        page_index,
                        element,
                        f"label width {label_width:.1f} pt exceeds field width {available_width:.1f} pt",
                    )
            if element.kind == "radio":
                options = [str(option) for option in element.raw.get("options", [])]
                button_size = float(element.raw.get("size", 14.0))
                gap = float(element.raw.get("option_gap", 8.0))
                total = sum(
                    button_size + 3 + pdfmetrics.stringWidth(option, font_name, font_size) + gap
                    for option in options
                )
                if total > element.width + 0.5:
                    add(
                        "warning",
                        page_index,
                        element,
                        f"radio options need {total:.1f} pt but the field is {element.width:.1f} pt wide",
                    )

        for first_index, first in enumerate(elements):
            for second in elements[first_index + 1 :]:
                overlap = _intersects(first.outer_bounds(), second.outer_bounds())
                if overlap > 4.0:
                    add(
                        "error",
                        page_index,
                        first,
                        f"overlaps '{second.name or second.kind}' by {overlap:.1f} pt²",
                    )

    errors = [item for item in issues if item["severity"] == "error"]
    warnings = [item for item in issues if item["severity"] == "warning"]
    return {
        "ok": not errors,
        "page_size": [round(page_width, 2), round(page_height, 2)],
        "pages": len(prepared.pages),
        "fields": prepared.field_count,
        "errors": errors,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint a JSON form layout before building it.")
    parser.add_argument("spec", help="path to the JSON form specification")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    args = parser.parse_args()

    try:
        spec = load_form_spec(args.spec)
        report = lint_form(spec)
    except ScriptError as exc:
        if args.json:
            print(json.dumps({"ok": False, "errors": [str(exc)], "warnings": []}, ensure_ascii=False, indent=2))
        else:
            print(f"error: {exc}")
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Form: {Path(args.spec).expanduser().resolve()}")
        print(f"Page size: {report['page_size'][0]} x {report['page_size'][1]} pt")
        print(f"Pages: {report['pages']}")
        print(f"Fields: {report['fields']}")
        for item in report["errors"]:
            print(f"ERROR page {item['page']}, {item['element']}: {item['message']}")
        for item in report["warnings"]:
            print(f"WARN  page {item['page']}, {item['element']}: {item['message']}")
        print(f"Summary: {len(report['errors'])} error(s), {len(report['warnings'])} warning(s)")

    if report["errors"]:
        return 1
    if args.strict and report["warnings"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
