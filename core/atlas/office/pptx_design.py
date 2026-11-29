"""PPTX design templates: a portable theme model, generation and restyling.

Atlas can already create a deck (``atlas.office.preview.create_presentation``),
but every deck used python-pptx's default Office theme. This module adds the
missing "design template" layer:

* :class:`DesignTemplate` — an id, a name, a validated colour palette and a
  heading/body font pair;
* :func:`create_presentation_from_template` — build a deck (16:9) with the
  template's background, typography and accent bar, from the same slide spec
  the existing creator accepts;
* :func:`apply_template` — restyle an *existing* deck in place (backgrounds,
  text runs, accent bars) without touching slide text;
* :func:`read_design` — read the theme colours/fonts back out of a deck's
  ``ppt/theme/theme1.xml``.

The deep vendor assets — SmartArt layouts, animations/transitions, embedded
fonts, and the Office design-idea engine — stay EXTERNAL; this is a small,
deterministic local model.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

__all__ = [
    "DESIGN_TEMPLATES",
    "EXTERNAL_DESIGN_ASSETS",
    "DesignPalette",
    "DesignTemplate",
    "PptxDesignError",
    "apply_template",
    "create_presentation_from_template",
    "get_template",
    "list_templates",
    "read_design",
]

#: Vendor-depth design features deliberately not reimplemented.
EXTERNAL_DESIGN_ASSETS: tuple[str, ...] = (
    "Office design-idea / template gallery",
    "SmartArt layouts and diagram layout engine",
    "animations, transitions and morph",
    "embedded fonts and Office theme variants beyond the color/font scheme",
)

_HEX = re.compile(r"^#?[0-9A-Fa-f]{6}$")
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_MAX_SLIDES = 200


class PptxDesignError(ValueError):
    """A classified design request failure (mapped to 4xx by the API)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _hex(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not _HEX.match(text):
        raise PptxDesignError("invalid_request", f"{field} must be a #RRGGBB colour")
    return text.lstrip("#").upper()


@dataclass(frozen=True)
class DesignPalette:
    """Six validated colours; the deck only uses these."""

    background: str = "#11151C"
    surface: str = "#1B2230"
    text: str = "#F3F6FA"
    muted: str = "#A7B0BE"
    accent: str = "#4F7CFF"
    accent_secondary: str = "#33B58C"

    def __post_init__(self) -> None:
        for field in (
            "background", "surface", "text", "muted", "accent", "accent_secondary",
        ):
            object.__setattr__(self, field, _hex(getattr(self, field), field))

    def to_dict(self) -> dict[str, str]:
        return {
            "background": f"#{self.background}",
            "surface": f"#{self.surface}",
            "text": f"#{self.text}",
            "muted": f"#{self.muted}",
            "accent": f"#{self.accent}",
            "accent_secondary": f"#{self.accent_secondary}",
        }


@dataclass(frozen=True)
class DesignTemplate:
    template_id: str
    name: str
    palette: DesignPalette
    heading_font: str = "Aptos Display"
    body_font: str = "Aptos"
    accent_bar: bool = True

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", str(self.template_id)):
            raise PptxDesignError("invalid_request", "template_id must be a slug")
        if not str(self.name).strip():
            raise PptxDesignError("invalid_request", "template name is required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "name": self.name,
            "palette": self.palette.to_dict(),
            "heading_font": self.heading_font,
            "body_font": self.body_font,
            "accent_bar": self.accent_bar,
        }


DESIGN_TEMPLATES: tuple[DesignTemplate, ...] = (
    DesignTemplate(
        template_id="atlas-slate",
        name="Atlas Slate",
        palette=DesignPalette(
            background="#11151C", surface="#1B2230", text="#F3F6FA",
            muted="#A7B0BE", accent="#4F7CFF", accent_secondary="#33B58C",
        ),
        heading_font="Aptos Display", body_font="Aptos",
    ),
    DesignTemplate(
        template_id="atlas-paper",
        name="Atlas Paper",
        palette=DesignPalette(
            background="#FBFAF7", surface="#F1EFE9", text="#1E2329",
            muted="#5E6670", accent="#C25E34", accent_secondary="#2F7D6B",
        ),
        heading_font="Georgia", body_font="Calibri",
    ),
    DesignTemplate(
        template_id="atlas-aurora",
        name="Atlas Aurora",
        palette=DesignPalette(
            background="#0B1020", surface="#141B33", text="#EDF1FF",
            muted="#9AA7CC", accent="#7C5CFF", accent_secondary="#28C2D1",
        ),
        heading_font="Segoe UI Semibold", body_font="Segoe UI",
    ),
)

_BY_ID = {template.template_id: template for template in DESIGN_TEMPLATES}


def list_templates() -> list[dict[str, Any]]:
    """Stable template catalogue for the API and the model tools."""
    return [template.to_dict() for template in DESIGN_TEMPLATES]


def get_template(value: str | DesignTemplate | None = None) -> DesignTemplate:
    if isinstance(value, DesignTemplate):
        return value
    template = _BY_ID.get(str(value or "atlas-slate"))
    if template is None:
        raise PptxDesignError(
            "not_found",
            "unknown template; choose one of: " + ", ".join(_BY_ID),
        )
    return template


def _rgb(value: str) -> Any:
    from pptx.dml.color import RGBColor

    return RGBColor.from_string(value)


def _blank_slide(presentation: Any, template: DesignTemplate) -> Any:
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    background = slide.background
    background.fill.solid()
    background.fill.fore_color.rgb = _rgb(template.palette.background)
    return slide


def _accent_bar(slide: Any, template: DesignTemplate) -> None:
    if not template.accent_bar:
        return
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches

    shape = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(0.14), Inches(7.5))
    shape.name = "Atlas Accent"
    shape.fill.solid()
    shape.fill.fore_color.rgb = _rgb(template.palette.accent)
    shape.line.fill.background()


def _style_paragraph(
    paragraph: Any, *, font: str, color: str, size: int | None = None,
    bold: bool | None = None,
) -> None:
    from pptx.util import Pt

    for run in paragraph.runs:
        run.font.name = font
        run.font.color.rgb = _rgb(color)
        if size is not None:
            run.font.size = Pt(size)
        if bold is not None:
            run.font.bold = bold


def _style_runs(text_frame: Any, *, font: str, color: str, size: int | None = None, bold: bool | None = None) -> None:
    from pptx.util import Pt

    for paragraph in text_frame.paragraphs:
        for run in paragraph.runs:
            run.font.name = font
            run.font.color.rgb = _rgb(color)
            if size is not None:
                run.font.size = Pt(size)
            if bold is not None:
                run.font.bold = bold


def create_presentation_from_template(
    path: str | Path,
    slides: Sequence[Mapping[str, Any]],
    template: str | DesignTemplate | None = None,
    *,
    title: str = "",
) -> dict[str, Any]:
    """Create a 16:9 deck with the template's background and typography."""
    from pptx import Presentation
    from pptx.util import Inches

    resolved = get_template(template)
    if len(slides) > _MAX_SLIDES:
        raise PptxDesignError("invalid_request", f"at most {_MAX_SLIDES} slides")
    target = Path(path)
    if target.suffix.casefold() != ".pptx":
        raise PptxDesignError("unsupported_format", "path must end in .pptx")
    target.parent.mkdir(parents=True, exist_ok=True)
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    if title:
        presentation.core_properties.title = title
    for slide_spec in slides:
        if not isinstance(slide_spec, Mapping):
            raise PptxDesignError("invalid_request", "each slide must be an object")
        slide = _blank_slide(presentation, resolved)
        heading = str(slide_spec.get("title") or "")
        if heading:
            box = slide.shapes.add_textbox(Inches(0.7), Inches(0.5), Inches(11.9), Inches(1.1))
            box.name = "Atlas Title"
            frame = box.text_frame
            frame.word_wrap = True
            frame.text = heading
            _style_runs(
                frame, font=resolved.heading_font, color=resolved.palette.text,
                size=40, bold=True,
            )
        bullets = list(slide_spec.get("bullets") or ())
        if bullets:
            box = slide.shapes.add_textbox(Inches(0.8), Inches(1.9), Inches(11.6), Inches(4.9))
            box.name = "Atlas Body"
            frame = box.text_frame
            frame.word_wrap = True
            for index, bullet in enumerate(bullets):
                paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
                paragraph.text = f"\u2022 {bullet}"
                _style_paragraph(
                    paragraph, font=resolved.body_font,
                    color=resolved.palette.muted, size=20,
                )
        if slide_spec.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(slide_spec["notes"])
        _accent_bar(slide, resolved)
    presentation.save(target)
    return {
        "status": "ok",
        "path": str(target),
        "template": resolved.to_dict(),
        "slides": len(slides),
        "bytes": target.stat().st_size,
    }


def apply_template(
    path: str | Path,
    template: str | DesignTemplate | None = None,
    *,
    accent_bar: bool | None = None,
) -> dict[str, Any]:
    """Restyle an existing deck in place; slide text is preserved verbatim."""
    from pptx import Presentation

    resolved = get_template(template)
    target = Path(path)
    if not target.is_file():
        raise PptxDesignError("input_missing", f"presentation not found: {target}")
    if target.suffix.casefold() != ".pptx":
        raise PptxDesignError("unsupported_format", "path must end in .pptx")
    presentation = Presentation(target)
    bars = 0
    titled = 0
    body_frames = 0
    for slide in presentation.slides:
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = _rgb(resolved.palette.background)
        for shape in slide.shapes:
            if getattr(shape, "name", "") == "Atlas Accent":
                # Idempotent restyle: reuse the existing bar instead of stacking.
                shape.fill.solid()
                shape.fill.fore_color.rgb = _rgb(resolved.palette.accent)
                bars += 1
                continue
            if not getattr(shape, "has_text_frame", False):
                continue
            is_title = getattr(shape, "name", "") == "Atlas Title"
            try:
                from pptx.enum.shapes import PP_PLACEHOLDER

                is_title = is_title or bool(
                    shape.is_placeholder
                    and shape.placeholder_format.type in (
                        PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE,
                    )
                )
            except (AttributeError, ValueError):
                is_title = False
            if is_title:
                _style_runs(
                    shape.text_frame, font=resolved.heading_font,
                    color=resolved.palette.text, size=40, bold=True,
                )
                titled += 1
            else:
                _style_runs(
                    shape.text_frame, font=resolved.body_font,
                    color=resolved.palette.muted,
                )
                body_frames += 1
        want_bar = resolved.accent_bar if accent_bar is None else accent_bar
        if want_bar and not any(getattr(shape, "name", "") == "Atlas Accent" for shape in slide.shapes):
            _accent_bar(slide, resolved)
            bars += 1
    presentation.save(target)
    return {
        "status": "ok",
        "path": str(target),
        "template": resolved.to_dict(),
        "slides": len(presentation.slides),
        "accent_bars": bars,
        "title_shapes": titled,
        "body_text_frames": body_frames,
    }


def read_design(path: str | Path) -> dict[str, Any]:
    """Read theme colours/fonts out of ``ppt/theme/theme1.xml``."""
    target = Path(path)
    if not target.is_file():
        raise PptxDesignError("input_missing", f"presentation not found: {target}")
    try:
        with zipfile.ZipFile(target) as archive:
            raw = archive.read("ppt/theme/theme1.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise PptxDesignError(
            "invalid_document", f"presentation has no readable theme: {exc}"
        ) from exc
    root = ElementTree.fromstring(raw)
    colors: dict[str, str] = {}
    scheme = root.find(f".//{{{_A_NS}}}clrScheme")
    if scheme is not None:
        for entry in list(scheme):
            tag = entry.tag.rsplit("}", 1)[-1]
            value = ""
            for child in list(entry):
                value = child.get("lastClr") or child.get("val") or ""
                if value:
                    break
            if value and _HEX.match(value):
                colors[tag] = f"#{value.upper()}"
    fonts: dict[str, str] = {}
    font_scheme = root.find(f".//{{{_A_NS}}}fontScheme")
    if font_scheme is not None:
        for role in ("majorFont", "minorFont"):
            node = font_scheme.find(f"{{{_A_NS}}}{role}")
            if node is None:
                continue
            latin = node.find(f"{{{_A_NS}}}latin")
            if latin is not None and latin.get("typeface"):
                fonts[role] = str(latin.get("typeface"))
    return {
        "status": "ok",
        "path": str(target),
        "name": str(font_scheme.get("name") if font_scheme is not None else ""),
        "colors": colors,
        "fonts": fonts,
    }