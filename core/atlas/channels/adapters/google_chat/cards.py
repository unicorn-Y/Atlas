"""Google Chat text dialect and Cards v2 construction.

Chat renders only ``*bold*``, ``_italic_``, ``~strike~`` and code, so standard
Markdown (``**bold**``, ``# heading``, ``[text](url)``) must be translated.
Invisible Unicode codepoints (zero-width spaces/joiners, bidi marks, variation
selectors) are stripped because Chat ignores them and often draws a tofu box.

Card construction is deliberately restricted to the three widget shapes this
adapter emits — ``textParagraph``, ``decoratedText`` and ``buttonList`` — so a
model-supplied structure cannot smuggle arbitrary Chat schema keys onto the
wire.
"""

from __future__ import annotations

import re
from typing import Any

#: Codepoints that render as tofu/blank in Chat's restricted font stack.
_INVISIBLE_RE = re.compile(
    "["
    "\u200b"  # zero-width space
    "\u200c"  # zero-width non-joiner
    "\u200d"  # zero-width joiner
    "\u200e\u200f"  # LTR / RTL marks
    "\u2060"  # word joiner
    "\ufeff"  # BOM / zero-width no-break space
    "\ufe00-\ufe0f"  # variation selectors 1-16
    "\U000e0100-\U000e01ef"  # variation selectors 17-256
    "]"
)
_FENCE_RE = re.compile(r"(```(?:[^\n]*\n)?[\s\S]*?```)")
_INLINE_CODE_RE = re.compile(r"(`[^`]+`)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_MULTI_SPACE_RE = re.compile(r"  +")

_ALLOWED_WIDGETS = frozenset({"textParagraph", "decoratedText", "buttonList"})


def strip_invisible(text: str) -> str:
    """Remove zero-width/format codepoints Chat renders as tofu."""
    return _INVISIBLE_RE.sub("", str(text or ""))


def markdown_to_chat_dialect(text: str) -> str:
    """Convert standard Markdown to the subset Google Chat renders."""
    source = str(text or "")
    if not source:
        return source
    placeholders: dict[str, str] = {}

    def _protect(value: str) -> str:
        key = f"\x00GC{len(placeholders)}\x00"
        placeholders[key] = value
        return key

    rendered = strip_invisible(source)
    rendered = _FENCE_RE.sub(lambda match: _protect(match.group(0)), rendered)
    rendered = _INLINE_CODE_RE.sub(lambda match: _protect(match.group(0)), rendered)
    rendered = _BOLD_ITALIC_RE.sub(lambda match: _protect(f"*_{match.group(1)}_*"), rendered)
    rendered = _BOLD_RE.sub(lambda match: _protect(f"*{match.group(1)}*"), rendered)
    rendered = _LINK_RE.sub(
        lambda match: _protect(f"<{match.group(2)}|{match.group(1)}>"), rendered
    )
    # Headings are translated last so bold/link markers inside a heading are
    # already converted (a protected heading would hide them from the passes).
    rendered = _HEADING_RE.sub(lambda match: _protect(f"*{match.group(1).strip()}*"), rendered)
    rendered = _MULTI_SPACE_RE.sub(" ", rendered)
    # LIFO restore: a later pass may protect a value that contains an earlier
    # placeholder (a bold run inside a heading), so inner keys resolve first.
    for key, value in reversed(list(placeholders.items())):
        rendered = rendered.replace(key, value)
    return rendered


def format_message(content: str) -> str:
    """Backwards-compatible name for :func:`markdown_to_chat_dialect`."""
    return markdown_to_chat_dialect(content)


def _dialect(value: Any) -> str:
    return markdown_to_chat_dialect(str(value or ""))


def _button(widget: dict[str, Any]) -> dict[str, Any]:
    text = str(widget.get("text") or "").strip()
    raw_on_click = widget.get("onClick") if isinstance(widget.get("onClick"), dict) else {}
    raw_action = (
        raw_on_click.get("action") if isinstance(raw_on_click.get("action"), dict) else {}
    )
    function = str(
        widget.get("function") or widget.get("action") or raw_action.get("function") or ""
    ).strip()
    if not text or not function:
        raise ValueError("card button requires text and action/function")
    raw_parameters = widget.get("parameters") or raw_action.get("parameters") or {}
    parameters: list[dict[str, str]] = []
    if isinstance(raw_parameters, dict):
        parameters = [
            {"key": str(key), "value": str(value)}
            for key, value in sorted(raw_parameters.items())
        ]
    elif isinstance(raw_parameters, list):
        for item in raw_parameters:
            if not isinstance(item, dict):
                raise ValueError("button parameters must be objects")
            parameters.append(
                {"key": str(item.get("key") or ""), "value": str(item.get("value") or "")}
            )
    return {
        "text": text,
        "onClick": {"action": {"function": function, "parameters": parameters}},
    }


def _render_widget(widget: Any) -> dict[str, Any]:
    if not isinstance(widget, dict):
        raise ValueError("card widgets must be objects")
    if "textParagraph" in widget:
        return {"textParagraph": {"text": _dialect((widget["textParagraph"] or {}).get("text"))}}
    if "decoratedText" in widget:
        source = widget["decoratedText"] or {}
        decorated: dict[str, Any] = {
            "text": _dialect(source.get("text")),
            "wrapText": bool(source.get("wrapText", True)),
        }
        for key in ("topLabel", "bottomLabel", "startIcon"):
            if source.get(key):
                decorated[key] = source[key]
        return {"decoratedText": decorated}
    if "buttonList" in widget:
        buttons = (widget["buttonList"] or {}).get("buttons") or []
        if not isinstance(buttons, list) or not buttons:
            raise ValueError("buttonList requires at least one button")
        return {"buttonList": {"buttons": [_button(item) for item in buttons]}}
    shorthand = str(widget.get("type") or "").strip()
    if shorthand in {"text", "text_paragraph", "textParagraph"}:
        return {"textParagraph": {"text": _dialect(widget.get("text"))}}
    if shorthand in {"decorated_text", "decoratedText"}:
        decorated = {
            "text": _dialect(widget.get("text")),
            "wrapText": bool(widget.get("wrap_text", widget.get("wrapText", True))),
        }
        for source_key, target_key in (
            ("top_label", "topLabel"),
            ("bottom_label", "bottomLabel"),
        ):
            if widget.get(source_key):
                decorated[target_key] = str(widget[source_key])
        return {"decoratedText": decorated}
    if shorthand in {"buttons", "button_list", "buttonList"}:
        buttons = widget.get("buttons") or []
        if not isinstance(buttons, list) or not buttons:
            raise ValueError("button widgets require at least one button")
        return {"buttonList": {"buttons": [_button(item) for item in buttons]}}
    raise ValueError(f"unsupported card widget: {shorthand or '<missing>'}")


def _render_section(section: Any) -> dict[str, Any]:
    if not isinstance(section, dict):
        raise ValueError("card sections must be objects")
    raw_widgets = section.get("widgets")
    if not isinstance(raw_widgets, list) or not raw_widgets:
        raise ValueError("card section requires at least one widget")
    rendered: dict[str, Any] = {"widgets": [_render_widget(item) for item in raw_widgets]}
    if section.get("header"):
        rendered["header"] = _dialect(section["header"])
    return rendered


def build_cards_v2(
    *,
    card_id: str = "atlas-card",
    title: str = "",
    subtitle: str = "",
    text: str = "",
    sections: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build the restricted ``cardsV2`` array (one card)."""
    rendered_sections: list[dict[str, Any]] = []
    if text:
        rendered_sections.append(
            {"widgets": [{"textParagraph": {"text": markdown_to_chat_dialect(text)}}]}
        )
    for section in sections or []:
        rendered_sections.append(_render_section(section))
    if not rendered_sections:
        raise ValueError("card requires text or at least one section")
    card: dict[str, Any] = {"sections": rendered_sections}
    header: dict[str, Any] = {}
    if title:
        header["title"] = strip_invisible(str(title))
    if subtitle:
        header["subtitle"] = strip_invisible(str(subtitle))
    if header:
        card["header"] = header
    card_id_value = strip_invisible(str(card_id or "")).strip() or "atlas-card"
    return [{"cardId": card_id_value, "card": card}]


def validate_cards_v2(cards: Any) -> bool:
    """Structural check used by tests and by send_card before posting."""
    if not isinstance(cards, list) or not cards:
        return False
    for entry in cards:
        if not isinstance(entry, dict) or not entry.get("cardId"):
            return False
        card = entry.get("card")
        if not isinstance(card, dict) or not isinstance(card.get("sections"), list):
            return False
        for section in card["sections"]:
            if not isinstance(section, dict) or not section.get("widgets"):
                return False
            for widget in section["widgets"]:
                if not isinstance(widget, dict) or not (_ALLOWED_WIDGETS & set(widget)):
                    return False
    return True


__all__ = [
    "build_cards_v2",
    "format_message",
    "markdown_to_chat_dialect",
    "strip_invisible",
    "validate_cards_v2",
]
