"""Build a fillable AcroForm PDF from a JSON form specification.

Form spec shape::

    {
      "title": "Application Form",
      "page_size": "A4",
      "margins": 54,
      "font_size": 10,
      "fields": [
        {"name": "full_name", "type": "text", "label": "Full name", "required": true},
        {"name": "subscribe", "type": "checkbox", "label": "Subscribe"},
        {"name": "country", "type": "choice", "label": "Country",
         "options": ["US", "CN", "DE"]},
        {"name": "gender", "type": "radio", "label": "Gender",
         "options": ["Male", "Female"]}
      ]
    }

Give ``x`` and ``y`` (PDF points, origin bottom-left) on every element for
absolute layout, or omit them everywhere for automatic top-down layout.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from _common import (
    ScriptError,
    atomic_path,
    bold_variant,
    require,
    resolve_font,
    run,
)
from _forms import Element, PreparedForm, load_form_spec, prepare_form


def _element_font_size(element: Element, default: float) -> float:
    value = element.raw.get("font_size")
    return float(value) if value is not None else default


def _draw_text(
    pdf_canvas: Any,
    text: str,
    x: float,
    y: float,
    font_name: str,
    font_size: float,
    *,
    bold: bool = False,
    color: str = "#111827",
) -> None:
    from reportlab.lib import colors

    pdf_canvas.setFillColor(colors.toColor(color))
    pdf_canvas.setFont(bold_variant(font_name) if bold else font_name, font_size)
    pdf_canvas.drawString(x, y, text)


def _draw_static(pdf_canvas: Any, element: Element, font_name: str, default_size: float) -> None:
    text = str(element.raw.get("text", element.raw.get("label", "")))
    size = _element_font_size(element, default_size)
    bold = element.kind == "heading" or bool(element.raw.get("bold"))
    lines = text.splitlines() or [""]
    line_height = size * 1.3
    baseline = element.y + element.height - size
    for line in lines:
        _draw_text(
            pdf_canvas,
            line,
            element.x,
            baseline,
            font_name,
            size,
            bold=bold,
            color=str(element.raw.get("color", "#111827")),
        )
        baseline -= line_height


def _field_flags(element: Element, base: str = "") -> str:
    flags = [base] if base else []
    if element.raw.get("required"):
        flags.append("required")
    if element.raw.get("read_only"):
        flags.append("readOnly")
    return " ".join(flags)


_FORM_FONTS = {
    "Helvetica",
    "Helvetica-Bold",
    "Helvetica-Oblique",
    "Helvetica-BoldOblique",
    "Times-Roman",
    "Times-Bold",
    "Times-Italic",
    "Times-BoldItalic",
    "Courier",
    "Courier-Bold",
    "Courier-Oblique",
    "Courier-BoldOblique",
}


def _field_font(font_name: str) -> str:
    """AcroForm widgets only support the standard 14 fonts in ReportLab."""

    return font_name if font_name in _FORM_FONTS else "Helvetica"


def _draw_field(
    pdf_canvas: Any,
    element: Element,
    font_name: str,
    field_font: str,
    default_size: float,
) -> None:
    from reportlab.lib import colors

    raw = element.raw
    size = _element_font_size(element, default_size)
    label = element.label
    border_color = colors.HexColor(str(raw.get("border_color", "#6B7280")))
    fill_color = colors.HexColor(str(raw.get("fill_color", "#FFFFFF")))

    if element.kind != "checkbox" and label:
        _draw_text(
            pdf_canvas,
            label,
            element.x,
            element.y + element.height + 4,
            font_name,
            size,
            color=str(raw.get("label_color", "#111827")),
        )

    if element.kind == "text":
        kwargs: dict[str, Any] = {
            "name": element.name,
            "value": str(raw.get("value", "")),
            "x": element.x,
            "y": element.y,
            "width": element.width,
            "height": element.height,
            "fontName": field_font,
            "fontSize": size,
            "borderWidth": float(raw.get("border_width", 0.8)),
            "borderColor": border_color,
            "fillColor": fill_color,
            "forceBorder": True,
            "tooltip": label or element.name,
        }
        flags = _field_flags(element, "multiline" if raw.get("multiline") else "")
        if flags:
            kwargs["fieldFlags"] = flags
        if raw.get("max_length") is not None:
            kwargs["maxlen"] = int(raw["max_length"])
        pdf_canvas.acroForm.textfield(**kwargs)

    elif element.kind == "checkbox":
        box_size = min(element.width, element.height)
        checked = bool(raw.get("checked", raw.get("value", False)))
        pdf_canvas.acroForm.checkbox(
            name=element.name,
            checked=checked,
            x=element.x,
            y=element.y,
            size=box_size,
            buttonStyle=str(raw.get("button_style", "check")),
            shape=str(raw.get("shape", "square")),
            borderWidth=float(raw.get("border_width", 0.8)),
            borderColor=border_color,
            fillColor=fill_color,
            forceBorder=True,
            fieldFlags=_field_flags(element),
            tooltip=label or element.name,
        )
        if label:
            _draw_text(
                pdf_canvas,
                label,
                element.x + box_size + 6,
                element.y + max(2.0, (box_size - size) / 2.0),
                font_name,
                size,
                color=str(raw.get("label_color", "#111827")),
            )

    elif element.kind == "radio":
        options = [str(option) for option in raw.get("options", [])]
        selected = raw.get("value", raw.get("selected"))
        selected_text = "" if selected is None else str(selected)
        button_size = float(raw.get("size", 14.0))
        gap = float(raw.get("option_gap", 8.0))
        offset = 0.0
        flags = _field_flags(element, "noToggleToOff radio")
        for option in options:
            pdf_canvas.acroForm.radio(
                name=element.name,
                value=option,
                selected=(option == selected_text),
                x=element.x + offset,
                y=element.y,
                size=button_size,
                buttonStyle=str(raw.get("button_style", "circle")),
                shape=str(raw.get("shape", "circle")),
                borderWidth=float(raw.get("border_width", 0.8)),
                borderColor=border_color,
                fillColor=fill_color,
                forceBorder=True,
                fieldFlags=flags,
                tooltip=label or element.name,
            )
            _draw_text(
                pdf_canvas,
                option,
                element.x + offset + button_size + 3,
                element.y + max(2.0, (button_size - size) / 2.0),
                font_name,
                size,
                color=str(raw.get("label_color", "#111827")),
            )
            from reportlab.pdfbase import pdfmetrics

            offset += button_size + pdfmetrics.stringWidth(option, font_name, size) + 3 + gap

    elif element.kind in {"choice", "listbox"}:
        options = [str(option) for option in raw.get("options", [])]
        value = str(raw.get("value", ""))
        if not value and options:
            value = options[0]
        flags = _field_flags(element, "combo" if raw.get("combo", True) and element.kind == "choice" else "")
        method = pdf_canvas.acroForm.choice if element.kind == "choice" else pdf_canvas.acroForm.listbox
        method(
            name=element.name,
            value=value,
            options=options,
            x=element.x,
            y=element.y,
            width=element.width,
            height=element.height,
            fontName=field_font,
            fontSize=size,
            borderWidth=float(raw.get("border_width", 0.8)),
            borderColor=border_color,
            fillColor=fill_color,
            forceBorder=True,
            fieldFlags=flags,
            tooltip=label or element.name,
        )
    else:
        raise ScriptError(f"unsupported form element type '{element.kind}'")


def build_form(spec: dict[str, Any], output: str) -> Path:
    require("reportlab", "reportlab", "PDF form generation")
    from reportlab.pdfgen import canvas

    prepared: PreparedForm = prepare_form(spec)
    all_text = json.dumps(spec, ensure_ascii=False)
    font_name = resolve_font(str(prepared.font) if prepared.font else None, all_text)
    base_size = prepared.font_size

    target = Path(output).expanduser()
    with atomic_path(target) as temp_path:
        pdf_canvas = canvas.Canvas(str(temp_path), pagesize=prepared.page_size)
        pdf_canvas.setTitle(str(spec.get("title", "") or ""))
        pdf_canvas.setAuthor(str(spec.get("author", "") or ""))
        pdf_canvas.setSubject(str(spec.get("subject", "") or ""))
        pdf_canvas.setCreator("Atlas PDF Skill")

        for page in prepared.pages:
            _page_width, page_height = prepared.page_size
            if page.title:
                _draw_text(
                    pdf_canvas,
                    str(page.title),
                    prepared.margins["left"],
                    page_height - prepared.margins["top"] - 14,
                    font_name,
                    16,
                    bold=True,
                    color="#111827",
                )
            for element in page.elements:
                if element.is_field:
                    _draw_field(pdf_canvas, element, font_name, _field_font(font_name), base_size)
                else:
                    _draw_static(pdf_canvas, element, font_name, base_size)
            pdf_canvas.showPage()
        pdf_canvas.save()

    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a fillable AcroForm PDF from a JSON spec.")
    parser.add_argument("spec", help="path to the JSON form specification")
    parser.add_argument("-o", "--output", required=True, help="output PDF path")
    args = parser.parse_args()

    spec = load_form_spec(args.spec)
    target = build_form(spec, args.output)
    prepared = prepare_form(spec)
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(target.resolve()),
                "pages": len(prepared.pages),
                "fields": prepared.field_count,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
