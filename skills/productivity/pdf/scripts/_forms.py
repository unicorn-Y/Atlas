"""Form-spec validation and layout shared by form builder and linter scripts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from _common import ScriptError, resolve_margins, resolve_page_size

FIELD_TYPES = {"text", "checkbox", "radio", "choice", "listbox"}
STATIC_TYPES = {"label", "heading", "paragraph"}
ALL_TYPES = FIELD_TYPES | STATIC_TYPES

_TYPE_ALIASES = {
    "textarea": "text",
    "dropdown": "choice",
    "select": "choice",
    "combobox": "choice",
}


@dataclass
class Element:
    """A resolved form element with a box in PDF points (origin bottom-left)."""

    kind: str
    raw: dict[str, Any]
    page: int
    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0
    label_height: float = 0.0

    @property
    def name(self) -> str:
        return str(self.raw.get("name", "")).strip()

    @property
    def label(self) -> str:
        return str(self.raw.get("label", "")).strip()

    @property
    def is_field(self) -> bool:
        return self.kind in FIELD_TYPES

    def outer_bounds(self) -> tuple[float, float, float, float]:
        """Return (x0, y0, x1, y1) including the label area above a field."""

        return (
            self.x,
            self.y,
            self.x + self.width,
            self.y + self.height + self.label_height,
        )


@dataclass
class PageLayout:
    """One rendered form page."""

    title: str | None = None
    elements: list[Element] = field(default_factory=list)


@dataclass
class PreparedForm:
    """A fully validated and positioned form."""

    page_size: tuple[float, float]
    margins: dict[str, float]
    font: str | None
    font_size: float
    pages: list[PageLayout]

    @property
    def field_count(self) -> int:
        return sum(
            1 for page in self.pages for element in page.elements if element.is_field
        )


def load_form_spec(path: str | Path) -> dict[str, Any]:
    """Load a JSON form specification from *path*."""

    source = Path(path).expanduser()
    if not source.exists():
        raise ScriptError(f"form spec not found: {source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ScriptError(f"invalid JSON in '{source}': {exc}") from exc
    except OSError as exc:
        raise ScriptError(f"cannot read '{source}': {exc}") from exc
    if not isinstance(data, dict):
        raise ScriptError("form spec must be a JSON object")
    return data


def _normalise_type(raw: dict[str, Any]) -> str:
    value = str(raw.get("type") or ("text" if raw.get("name") else "label")).lower()
    return _TYPE_ALIASES.get(value, value)


def _number(raw: dict[str, Any], key: str, default: float, *, minimum: float = 0.0) -> float:
    value = raw.get(key, default)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ScriptError(f"'{key}' must be a number, got {value!r}") from exc
    if result < minimum:
        raise ScriptError(f"'{key}' must be >= {minimum:g}, got {result:g}")
    return result


def _default_size(kind: str, raw: dict[str, Any], content_width: float, font_size: float) -> tuple[float, float]:
    if kind == "checkbox":
        size = _number(raw, "size", 14.0, minimum=6.0)
        return size, size
    if kind == "radio":
        size = _number(raw, "size", 14.0, minimum=6.0)
        return content_width, max(18.0, size)
    if kind == "text":
        if raw.get("multiline") or raw.get("type") == "textarea":
            return content_width, 64.0
        return content_width, 20.0
    if kind == "choice":
        return content_width, 20.0
    if kind == "listbox":
        return content_width, 80.0
    if kind == "heading":
        return content_width, font_size * 1.5
    if kind == "paragraph":
        return content_width, font_size * 1.4
    return content_width, font_size * 1.2


def _label_height(kind: str, label: str, font_size: float) -> float:
    if kind in FIELD_TYPES and kind != "checkbox" and label:
        return font_size + 4.0
    return 0.0


def _page_elements(raw_page: dict[str, Any]) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    raw_labels = raw_page.get("labels", [])
    if raw_labels is not None:
        if not isinstance(raw_labels, list):
            raise ScriptError("'labels' must be a list")
        for item in raw_labels:
            if not isinstance(item, dict):
                raise ScriptError("each label must be a JSON object")
            label = dict(item)
            label.setdefault("type", "label")
            elements.append(label)
    for key in ("fields", "elements"):
        value = raw_page.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ScriptError(f"'{key}' must be a list")
        for item in value:
            if not isinstance(item, dict):
                raise ScriptError("each form element must be a JSON object")
            elements.append(dict(item))
    return elements


def _validate_element(raw: dict[str, Any], page_number: int, seen_names: set[str]) -> str:
    kind = _normalise_type(raw)
    if kind not in ALL_TYPES:
        raise ScriptError(
            f"page {page_number}: unknown element type '{kind}' "
            f"(use {', '.join(sorted(ALL_TYPES))})"
        )
    if kind in FIELD_TYPES:
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ScriptError(f"page {page_number}: field of type '{kind}' needs a 'name'")
        if name in seen_names:
            raise ScriptError(f"page {page_number}: duplicate field name '{name}'")
        seen_names.add(name)
        if kind in {"radio", "choice", "listbox"}:
            options = raw.get("options")
            if not isinstance(options, list) or not options:
                raise ScriptError(
                    f"page {page_number}: field '{name}' of type '{kind}' needs a non-empty 'options' list"
                )
            if not all(isinstance(option, (str, int, float)) for option in options):
                raise ScriptError(f"page {page_number}: options for '{name}' must be strings")
            if any(not str(option).isascii() for option in options):
                raise ScriptError(
                    f"page {page_number}: field '{name}' has non-ASCII options; "
                    "ReportLab AcroForm widgets only render ASCII option text"
                )
        if kind == "text":
            value = raw.get("value")
            if value not in (None, "") and not str(value).isascii():
                raise ScriptError(
                    f"page {page_number}: field '{name}' has a non-ASCII default value; "
                    "build it empty and set the value with pdf_fill_form.py"
                )
    else:
        text = raw.get("text", raw.get("label", ""))
        if not str(text).strip():
            raise ScriptError(f"page {page_number}: static element '{kind}' needs 'text'")
    return kind


def _make_element(raw: dict[str, Any], kind: str) -> Element:
    return Element(kind=kind, raw=raw, page=0)


def _layout_absolute(
    elements: list[Element],
    page_number: int,
    page_size: tuple[float, float],
    margins: dict[str, float],
    font_size: float,
) -> PageLayout:
    page_width, _page_height = page_size
    content_width = page_width - margins["left"] - margins["right"]
    for element in elements:
        element.page = page_number
        default_width, default_height = _default_size(
            element.kind, element.raw, content_width, font_size
        )
        element.width = _number(element.raw, "width", default_width, minimum=0.1)
        element.height = _number(element.raw, "height", default_height, minimum=0.1)
        element.x = _number(element.raw, "x", margins["left"])
        element.y = _number(element.raw, "y", margins["bottom"])
        element.label_height = _label_height(element.kind, element.label, font_size)
    return PageLayout(title=None, elements=elements)


def _layout_auto(
    elements: list[Element],
    page_size: tuple[float, float],
    margins: dict[str, float],
    font_size: float,
    title: str | None,
) -> list[PageLayout]:
    page_width, page_height = page_size
    content_width = page_width - margins["left"] - margins["right"]
    pages: list[PageLayout] = [PageLayout(title=title)]
    cursor = page_height - margins["top"]
    if title:
        cursor -= font_size * 1.45 + 16.0

    for element in elements:
        default_width, default_height = _default_size(
            element.kind, element.raw, content_width, font_size
        )
        element.width = _number(element.raw, "width", default_width, minimum=0.1)
        element.height = _number(element.raw, "height", default_height, minimum=0.1)
        element.label_height = _label_height(element.kind, element.label, font_size)
        block_height = element.height + element.label_height
        gap = 10.0 if element.is_field else 4.0

        if pages[-1].elements and cursor - block_height < margins["bottom"]:
            pages.append(PageLayout(title=None))
            cursor = page_height - margins["top"]

        element.page = len(pages) - 1
        element.x = margins["left"]
        element.y = cursor - element.label_height - element.height
        cursor = element.y - gap
        pages[-1].elements.append(element)
    return pages


def prepare_form(spec: dict[str, Any]) -> PreparedForm:
    """Validate *spec* and return a positioned multi-page form."""

    page_size = resolve_page_size(spec.get("page_size", "A4"), str(spec.get("orientation", "portrait")))
    margins = resolve_margins(spec.get("margins"))
    font = spec.get("font")
    font_size = _number(spec, "font_size", 10.0, minimum=4.0)

    raw_pages = spec.get("pages")
    if raw_pages is None:
        raw_pages = [spec]
    if not isinstance(raw_pages, list) or not raw_pages:
        raise ScriptError("'pages' must be a non-empty list")
    if not all(isinstance(page, dict) for page in raw_pages):
        raise ScriptError("every entry in 'pages' must be a JSON object")

    prepared: list[PageLayout] = []
    seen_names: set[str] = set()

    for page_index, raw_page in enumerate(raw_pages, start=1):
        raw_elements = _page_elements(raw_page)
        elements: list[Element] = []
        for raw in raw_elements:
            kind = _validate_element(raw, page_index, seen_names)
            elements.append(_make_element(raw, kind))
        if not elements:
            continue

        has_coordinates = ["x" in raw and "y" in raw for raw in raw_elements]
        if all(has_coordinates):
            page = _layout_absolute(elements, len(prepared), page_size, margins, font_size)
            page.title = raw_page.get("title") or (spec.get("title") if page_index == 1 else None)
            prepared.append(page)
        elif not any(has_coordinates):
            title = raw_page.get("title") or (spec.get("title") if page_index == 1 else None)
            prepared.extend(_layout_auto(elements, page_size, margins, font_size, title))
        else:
            raise ScriptError(
                f"page {page_index}: either give x and y for every element or for none "
                "(mixed explicit and automatic layout is ambiguous)"
            )

    if not prepared:
        raise ScriptError("form spec contains no elements")

    return PreparedForm(
        page_size=page_size,
        margins=margins,
        font=str(font) if font else None,
        font_size=font_size,
        pages=prepared,
    )
