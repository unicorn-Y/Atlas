"""Read-only browser element inspection: selectors, tokens and source hints.

The guest page supplies a small element snapshot (tag/id/classes/attributes/text,
computed styles, bounding box and an ancestor path). Everything here is a
deterministic static analysis over that data plus bounded reads inside the
project root. Browser strings are never executed, and the project filesystem is
never written to.

Selector preference, strongest first:
``#id`` > ``[data-testid]`` > unique class combination > ``nth-of-type`` path.
The class strategy is only used when the guest reports that exactly one element
matches the class combination (``class_match_count == 1``).
"""
from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any

from .tokens_importer import SKIP_DIRS, VAR_RE, _files, _project_root, import_design_tokens

# Bounded reads: the inspector is an interactive helper, not a full-project index.
MAX_TOKEN_FILES = 400
MAX_TOKEN_BYTES = 400_000
MAX_TOKENS = 600
MAX_TOKEN_MATCHES = 12
MAX_SOURCE_FILES = 400
MAX_SOURCE_BYTES = 400_000
MAX_SOURCE_CANDIDATES = 40
MAX_PER_TERM = 6
MAX_TERMS = 14
MAX_SUGGESTIONS = 10
MAX_STYLE_ENTRIES = 160
MAX_PATH_SEGMENTS = 32
MAX_TEXT = 300
MAX_HTML = 2000
MAX_ATTRIBUTE_VALUE = 240

CSS_EXTENSIONS = {".css", ".scss", ".sass", ".less"}
SOURCE_EXTENSIONS = {
    ".css", ".scss", ".sass", ".less", ".html", ".htm",
    ".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".vue", ".svelte",
}
CANDIDATE_KIND_ORDER = {"token": 0, "class": 1, "color": 2, "spacing": 3}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,80}$")
_TAG_RE = re.compile(r"[^a-z0-9-]")
_HEX_RE = re.compile(r"^#([0-9a-fA-F]{3,8})$")
_RGB_RE = re.compile(r"^rgba?\(([^)]*)\)$", re.I)
_SLASH_NUMBER_RE = re.compile(r"[,/\s]+")
_LENGTH_RE = re.compile(r"^(-?(?:\d*\.)?\d+)(px|rem|em|%|vh|vw|pt|ch)?$", re.I)
_SPACING_SPLIT_RE = re.compile(r"\s+")

_NAMED_COLORS: dict[str, tuple[float, float, float, float]] = {
    "black": (0.0, 0.0, 0.0, 1.0),
    "white": (255.0, 255.0, 255.0, 1.0),
    "red": (255.0, 0.0, 0.0, 1.0),
    "green": (0.0, 128.0, 0.0, 1.0),
    "blue": (0.0, 0.0, 255.0, 1.0),
    "gray": (128.0, 128.0, 128.0, 1.0),
    "grey": (128.0, 128.0, 128.0, 1.0),
    "transparent": (0.0, 0.0, 0.0, 0.0),
}

_COLOR_PROPS = {
    "color",
    "background-color",
    "outline-color",
    "text-decoration-color",
    "caret-color",
    "accent-color",
    "fill",
    "stroke",
    "column-rule-color",
}
_RADIUS_PROPS = {"border-radius"}
_TYPOGRAPHY_PROPS = {
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "letter-spacing",
    "line-height",
    "word-spacing",
}
_SPACING_PROPS = {
    "gap",
    "row-gap",
    "column-gap",
    "padding",
    "padding-top",
    "padding-right",
    "padding-bottom",
    "padding-left",
    "margin",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
}

_PROPERTY_HINTS: dict[str, tuple[str, ...]] = {
    "color": ("text", "fg", "foreground", "ink", "content", "brand"),
    "background-color": ("background", "bg", "surface", "panel", "brand", "primary", "accent"),
    "border-color": ("border", "line", "divider", "outline"),
    "font-family": ("font", "family", "type", "display", "body", "sans", "serif", "mono"),
    "font-size": ("font", "text", "type", "size"),
    "font-weight": ("font", "weight", "text"),
    "line-height": ("line", "height", "leading", "text"),
    "border-radius": ("radius", "rounded", "corner"),
    "padding": ("space", "spacing", "padding", "inset", "gap"),
    "margin": ("space", "spacing", "margin", "gap"),
    "gap": ("space", "spacing", "gap", "gutter"),
}

_SENSITIVE_ATTRIBUTES = {"value", "checked", "selected"}


# ----------------------------------------------------------------------- helpers
def _text(value: Any, limit: int) -> str:
    return " ".join(str(value if value is not None else "").split())[:limit]


def _kebab(prop: str) -> str:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", prop.replace("_", "-"))
    return value.strip().lower()[:80]


def _valid_ident(value: Any) -> bool:
    return bool(_IDENT_RE.match(str(value or "").strip()))


def _escape_attribute(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _safe_tag(value: Any) -> str:
    tag = _TAG_RE.sub("", _text(value, 64).lower())
    return tag if tag and tag[0].isalpha() else ""


def _normalize_value(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split()).strip().lower()[:300]


def _channel(value: str) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(255.0, number))


def _alpha(value: str | None) -> float:
    if value is None:
        return 1.0
    raw = value.strip()
    try:
        if raw.endswith("%"):
            return max(0.0, min(1.0, float(raw[:-1]) / 100))
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return 1.0


def _parse_color(value: Any) -> tuple[float, float, float, float] | None:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    if raw in _NAMED_COLORS:
        return _NAMED_COLORS[raw]
    hex_match = _HEX_RE.match(raw)
    if hex_match:
        digits = hex_match.group(1)
        if len(digits) in {3, 4}:
            digits = "".join(char * 2 for char in digits)
        if len(digits) not in {6, 8}:
            return None
        try:
            parts = tuple(int(digits[index:index + 2], 16) for index in (0, 2, 4))
            alpha = int(digits[6:8], 16) / 255 if len(digits) == 8 else 1.0
        except ValueError:
            return None
        return (float(parts[0]), float(parts[1]), float(parts[2]), alpha)
    rgb_match = _RGB_RE.match(raw)
    if not rgb_match:
        return None
    parts = [item for item in _SLASH_NUMBER_RE.split(rgb_match.group(1).strip()) if item]
    if len(parts) < 3:
        return None
    channels = [_channel(item) for item in parts[:3]]
    if any(item is None for item in channels):
        return None
    alpha = _alpha(parts[3] if len(parts) > 3 else None)
    return (channels[0] or 0.0, channels[1] or 0.0, channels[2] or 0.0, alpha)


def _colors_equal(left: Any, right: Any) -> bool:
    first, second = _parse_color(left), _parse_color(right)
    if first is not None and second is not None:
        return all(abs(a - b) < 0.01 for a, b in zip(first, second, strict=True))
    return _normalize_value(left) == _normalize_value(right)


def _spacing_equal(left: str, right: str) -> bool:
    if left in {"0", "0px", "0rem", "0em"} and right in {"0", "0px", "0rem", "0em"}:
        return True
    return _normalize_value(left) == _normalize_value(right)


def _values_match(category: str, value: Any, token_value: Any) -> bool:
    if category == "color":
        return _colors_equal(value, token_value)
    if category == "font-family":
        left = _normalize_value(value).replace('"', "").replace("'", "")
        right = _normalize_value(token_value).replace('"', "").replace("'", "")
        if left == right:
            return True
        return left.split(",")[0].strip() == right.split(",")[0].strip()
    left, right = _normalize_value(value), _normalize_value(token_value)
    if left == right:
        return True
    return left in {"0", "0px"} and right in {"0", "0px"}


def _style_category(prop: str) -> str:
    if prop in _COLOR_PROPS or prop.endswith("-color"):
        return "color"
    if prop == "font-family":
        return "font-family"
    if prop in _TYPOGRAPHY_PROPS or prop.startswith("font-"):
        return "typography"
    if "radius" in prop:
        return "radius"
    if prop in _SPACING_PROPS or prop.startswith(("padding-", "margin-")):
        return "spacing"
    return ""


_COLOR_NAME_HINTS = (
    "color", "colour", "background", "foreground",
    "border", "primary", "secondary", "accent",
)
_SPACE_NAME_HINTS = ("space", "gap", "padding", "margin", "size")


def _token_category(name: str, value: str) -> str:
    hint = name.lower()
    if (
        any(word in hint for word in _COLOR_NAME_HINTS)
        or _parse_color(value)
    ):
        return "color"
    if any(word in hint for word in ("font", "type", "text")) or "font" in value.lower():
        return "typography"
    if any(word in hint for word in ("radius", "round")):
        return "radius"
    if any(word in hint for word in _SPACE_NAME_HINTS) or _LENGTH_RE.match(value.strip()):
        return "spacing"
    return "other"


def _read_text(path: Path, limit: int) -> str:
    try:
        if path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _source_files(root: Path) -> list[Path]:
    """Bounded markup/source walk; ``_files`` only knows the token extensions."""
    found: list[Path] = []
    for directory, names, filenames in os.walk(root, followlinks=False):
        names[:] = sorted(
            name for name in names
            if name not in SKIP_DIRS and not (Path(directory) / name).is_symlink()
        )
        for filename in sorted(filenames):
            path = Path(directory) / filename
            if path.suffix.lower() not in SOURCE_EXTENSIONS or path.is_symlink():
                continue
            try:
                if not path.is_relative_to(root):
                    continue
            except ValueError:
                continue
            found.append(path)
            if len(found) >= MAX_SOURCE_FILES:
                return sorted(found, key=lambda item: item.as_posix())
    return sorted(found, key=lambda item: item.as_posix())


# ------------------------------------------------------------------- element data
def _element_view(element: dict[str, Any]) -> dict[str, Any]:
    """Sanitize the browser-supplied element payload; every value is bounded."""
    raw = element or {}
    tag = _safe_tag(raw.get("tag")) or "div"
    element_id = _text(raw.get("id"), 200)
    attributes: dict[str, str] = {}
    raw_attributes = raw.get("attributes")
    if isinstance(raw_attributes, dict):
        for key, value in list(raw_attributes.items())[:64]:
            name = _text(key, 80).lower()
            if not name or name in _SENSITIVE_ATTRIBUTES:
                continue
            attributes[name] = _text(value, MAX_ATTRIBUTE_VALUE)
    raw_classes = raw.get("classes")
    classes: list[str] = []
    if isinstance(raw_classes, list):
        classes = [_text(item, 80) for item in raw_classes]
    elif isinstance(raw_attributes, dict) and raw_attributes.get("class"):
        classes = _text(raw_attributes.get("class"), 400).split(" ")
    classes = [item for item in dict.fromkeys(classes) if item and len(item) <= 80][:24]

    styles: dict[str, str] = {}
    raw_styles = raw.get("computedStyles")
    if not isinstance(raw_styles, dict):
        raw_styles = raw.get("computed_styles")
    if isinstance(raw_styles, dict):
        for key, value in list(raw_styles.items())[:MAX_STYLE_ENTRIES]:
            prop = _kebab(str(key))
            normalized = _text(value, 200)
            if prop and normalized:
                styles[prop] = normalized

    box = raw.get("boundingBox")
    if not isinstance(box, dict):
        box = raw.get("bounding_box")
    bounding_box: dict[str, float] | None = None
    if isinstance(box, dict):
        numbers: dict[str, float] = {}
        for key in ("x", "y", "width", "height"):
            try:
                number = float(box.get(key, 0))
            except (TypeError, ValueError):
                number = 0.0
            if not math.isfinite(number):
                number = 0.0
            numbers[key] = round(number, 2)
        numbers["width"] = max(0.0, numbers["width"])
        numbers["height"] = max(0.0, numbers["height"])
        bounding_box = numbers

    path: list[dict[str, Any]] = []
    raw_path = raw.get("path")
    if isinstance(raw_path, list):
        for item in raw_path[:MAX_PATH_SEGMENTS]:
            if not isinstance(item, dict):
                continue
            segment_tag = _safe_tag(item.get("tag"))
            if not segment_tag:
                continue
            segment_classes = item.get("classes")
            if not isinstance(segment_classes, list):
                segment_classes = []
            try:
                index = int(item.get("index")) if item.get("index") is not None else None
            except (TypeError, ValueError):
                index = None
            try:
                sibling_count = int(item.get("siblingCount", item.get("sibling_count")))
                if sibling_count is None:
                    sibling_count = None
            except (TypeError, ValueError):
                sibling_count = None
            test_id = _text(item.get("testId") or item.get("test_id"), 200)
            path.append({
                "tag": segment_tag,
                "id": _text(item.get("id"), 200),
                "classes": [_text(value, 80) for value in segment_classes[:8] if _text(value, 80)],
                "test_id": test_id,
                "index": index if index and index > 0 else None,
                "sibling_count": sibling_count if sibling_count and sibling_count > 0 else None,
            })

    raw_count = raw.get("classMatchCount")
    if raw_count is None:
        raw_count = raw.get("class_match_count")
    try:
        class_match_count = int(raw_count) if raw_count is not None else None
        if class_match_count is not None and class_match_count < 0:
            class_match_count = None
    except (TypeError, ValueError):
        class_match_count = None

    return {
        "tag": tag,
        "id": element_id,
        "classes": classes,
        "attributes": attributes,
        "text": _text(raw.get("text"), MAX_TEXT),
        "computed_styles": styles,
        "bounding_box": bounding_box,
        "path": path,
        "class_match_count": class_match_count,
        "html": _text(raw.get("html"), MAX_HTML),
        "page_url": _text(raw.get("pageUrl") or raw.get("page_url"), 4096),
        "page_title": _text(raw.get("pageTitle") or raw.get("page_title"), 512),
    }


def _test_id(element: dict[str, Any]) -> str:
    attributes = element.get("attributes") or {}
    value = attributes.get("data-testid") if isinstance(attributes, dict) else ""
    return _text(value, 200)


def _class_selector(classes: list[str]) -> str:
    valid = [item for item in classes if _valid_ident(item)][:3]
    return "".join(f".{item}" for item in valid)


def _segment_part(segment: dict[str, Any]) -> str:
    element_id = str(segment.get("id") or "")
    if _valid_ident(element_id):
        return f"#{element_id}"
    test_id = str(segment.get("test_id") or "")
    if test_id:
        return f'[data-testid="{_escape_attribute(test_id)}"]'
    tag = _safe_tag(segment.get("tag")) or "div"
    index = segment.get("index")
    sibling_count = segment.get("sibling_count")
    if (
        isinstance(index, int) and isinstance(sibling_count, int)
        and sibling_count > 1 and 0 < index <= 10000
    ):
        return f"{tag}:nth-of-type({index})"
    return tag


def _nth_path_selector(path: list[dict[str, Any]]) -> str:
    if not path:
        return ""
    start = 0
    for index, segment in enumerate(path[:-1]):
        if _valid_ident(segment.get("id")) or segment.get("test_id"):
            start = index
    parts = [_segment_part(path[start])]
    for segment in path[start + 1:]:
        parts.append(_segment_part(segment))
    return " > ".join(parts)


def _unique_classes(element: dict[str, Any]) -> bool:
    return element.get("class_match_count") == 1


def build_css_selector(element: dict[str, Any] | None) -> dict[str, Any]:
    """Return a stable selector plus the strategies that were available."""
    view = _element_view(element or {})
    element_id = view["id"]
    test_id = _test_id(view)
    classes = [item for item in view["classes"] if _valid_ident(item)]
    path = view["path"]
    alternatives: list[str] = []

    def add(value: str) -> None:
        if value and value not in alternatives:
            alternatives.append(value)

    if _valid_ident(element_id):
        primary, strategy, stable = f"#{element_id}", "id", True
    elif test_id:
        primary = f'[data-testid="{_escape_attribute(test_id)}"]'
        strategy, stable = "data-testid", True
    elif _unique_classes(view) and classes:
        primary, strategy, stable = _class_selector(classes), "class", True
    elif path:
        primary, strategy, stable = _nth_path_selector(path), "nth-of-type", True
    elif classes:
        primary, strategy, stable = _class_selector(classes), "class", False
    else:
        primary, strategy, stable = view["tag"], "tag", False

    if _valid_ident(element_id):
        add(f"#{element_id}")
    if test_id:
        add(f'[data-testid="{_escape_attribute(test_id)}"]')
    if _unique_classes(view) and classes:
        add(_class_selector(classes))
    if classes:
        add(_class_selector(classes))
    if path:
        add(_nth_path_selector(path))
    add(view["tag"])

    return {
        "selector": primary,
        "strategy": strategy,
        "stable": stable,
        "alternatives": alternatives[:4],
    }


# ------------------------------------------------------------------------- tokens
def _scan_css_variables(root: Path) -> dict[str, dict[str, Any]]:
    paths = sorted(
        (path for path in _files(root) if path.suffix.lower() in CSS_EXTENSIONS),
        key=lambda path: path.as_posix(),
    )[:MAX_TOKEN_FILES]
    found: dict[str, dict[str, Any]] = {}
    for path in paths:
        text = _read_text(path, MAX_TOKEN_BYTES)
        if not text:
            continue
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            continue
        for match in VAR_RE.finditer(text):
            name, raw_value = match.group(1), match.group(2)
            clean_name = name.strip()[:80]
            value = _text(raw_value, 200)
            if not clean_name or not value or clean_name in found:
                continue
            line_number = text.count("\n", 0, match.start()) + 1
            found[clean_name] = {
                "name": f"--{clean_name}",
                "key": clean_name,
                "value": value,
                "source": relative,
                "line": line_number,
                "category": _token_category(clean_name, value),
                "is_css_variable": True,
            }
            if len(found) >= MAX_TOKENS:
                return found
    return found


def _load_project_tokens(root: Path) -> dict[str, Any]:
    variables = _scan_css_variables(root)
    try:
        imported = import_design_tokens(root)
    except (OSError, ValueError):
        imported = {"design_tokens": {}, "sources": []}
    category_names = {
        "colors": "color",
        "typography": "typography",
        "spacing": "spacing",
        "radii": "radius",
        "other": "other",
    }
    tokens: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def append(token: dict[str, Any]) -> None:
        signature = (str(token["name"]), str(token["value"]), str(token["source"]))
        if signature in seen:
            return
        seen.add(signature)
        tokens.append(token)

    imported_tokens = imported.get("design_tokens")
    if not isinstance(imported_tokens, dict):
        imported_tokens = {}
    for raw_category, entries in imported_tokens.items():
        if not isinstance(entries, dict):
            continue
        category = category_names.get(raw_category, "other")
        for key, rows in list(entries.items())[:MAX_TOKENS]:
            if not isinstance(rows, list):
                continue
            for row in rows[:2]:
                if not isinstance(row, dict):
                    continue
                value = _text(row.get("value"), 200)
                source = _text(row.get("source"), 4096)
                if not value or not source:
                    continue
                variable = variables.get(str(key))
                is_variable = bool(variable and _values_match(category, value, variable["value"]))
                append({
                    "name": f"--{key}" if is_variable else str(key)[:120],
                    "key": str(key),
                    "value": value,
                    "source": source,
                    "line": int(variable["line"]) if is_variable and variable else 0,
                    "category": category,
                    "is_css_variable": is_variable,
                })
                if len(tokens) >= MAX_TOKENS * 2:
                    break
    for key, variable in variables.items():
        append({
            "name": variable["name"],
            "key": key,
            "value": variable["value"],
            "source": variable["source"],
            "line": variable["line"],
            "category": variable["category"],
            "is_css_variable": True,
        })
    tokens = [token for token in tokens if not str(token["name"]).startswith("candidate:")]
    tokens.sort(key=lambda token: (str(token["name"]), str(token["value"]), str(token["source"])))
    return {"tokens": tokens[:MAX_TOKENS * 2], "sources": sorted(imported.get("sources") or [])}


def _match_score(property_name: str, token: dict[str, Any]) -> int:
    name = str(token["name"]).lstrip("-").lower()
    hints = _PROPERTY_HINTS.get(property_name)
    if hints is None:
        if property_name.startswith("padding"):
            hints = _PROPERTY_HINTS["padding"]
        elif property_name.startswith("margin"):
            hints = _PROPERTY_HINTS["margin"]
        elif property_name.endswith("-color"):
            hints = _PROPERTY_HINTS["border-color"]
        elif property_name == "font-family":
            hints = _PROPERTY_HINTS["font-family"]
    score = 0
    for hint in hints or ():
        if hint in name:
            score += 3
    return score


def _match_tokens(styles: dict[str, str], tokens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for property_name in sorted(styles):
        category = _style_category(property_name)
        if not category:
            continue
        value = styles[property_name]
        candidates = [
            token for token in tokens
            if _values_match(category, value, token["value"])
        ]
        candidates.sort(key=lambda token: (
            -_match_score(property_name, token),
            len(str(token["name"])),
            str(token["name"]),
            str(token["source"]),
        ))
        property_matches = 0
        for token in candidates:
            key = (property_name, str(token["name"]))
            if key in seen:
                continue
            seen.add(key)
            exact = _normalize_value(value) == _normalize_value(token["value"])
            matched.append({
                "property": property_name,
                "value": value,
                "token": token["name"],
                "token_value": token["value"],
                "source": token["source"],
                "line": token["line"],
                "category": category,
                "confidence": "exact" if exact else "equivalent",
                "can_use_as_var": bool(token["is_css_variable"]),
            })
            property_matches += 1
            if property_matches >= 1 or len(matched) >= MAX_TOKEN_MATCHES:
                break
        if len(matched) >= MAX_TOKEN_MATCHES:
            break
    return matched


# ------------------------------------------------------------------------ sources
_COLOR_SEARCH_PROPS = (
    "color", "background-color", "border-color", "border-top-color",
    "border-right-color", "border-bottom-color", "border-left-color", "outline-color",
)


def _search_terms(
    element: dict[str, Any], styles: dict[str, str], matched: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    terms: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, value: str) -> None:
        clean = value.strip()
        if not clean or clean in seen or len(clean) > 120:
            return
        seen.add(clean)
        terms.append((kind, clean))

    for token_match in matched[:4]:
        if token_match["can_use_as_var"]:
            add("token", str(token_match["token"]))
    for class_name in element["classes"][:6]:
        add("class", class_name)
    for property_name in _COLOR_SEARCH_PROPS:
        value = styles.get(property_name)
        if not value:
            continue
        parsed = _parse_color(value)
        if parsed is not None and parsed[3] <= 0.01:
            continue
        add("color", value)
        if parsed is not None:
            add("color", "#" + "".join(f"{int(channel):02x}" for channel in parsed[:3]))
    for property_name in sorted(_SPACING_PROPS | _RADIUS_PROPS):
        value = styles.get(property_name)
        if not value:
            continue
        for part in _SPACING_SPLIT_RE.split(value):
            if part and part.lower() not in {"0", "0px", "0rem", "0em", "auto", "normal", "none"}:
                add("spacing", part)
    return terms[:MAX_TERMS]


def _search_sources(
    root: Path, terms: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    files = _source_files(root)
    scanned = files[:MAX_SOURCE_FILES]
    patterns: list[tuple[str, str, re.Pattern[str]]] = []
    for kind, term in terms:
        flags = re.IGNORECASE if kind == "color" else 0
        patterns.append((kind, term, re.compile(re.escape(term), flags)))
    candidates: list[dict[str, Any]] = []
    per_term: dict[str, int] = {}
    for path in scanned:
        text = _read_text(path, MAX_SOURCE_BYTES)
        if not text:
            continue
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            for kind, term, pattern in patterns:
                if per_term.get(term, 0) >= MAX_PER_TERM:
                    continue
                match = pattern.search(line)
                if not match:
                    continue
                per_term[term] = per_term.get(term, 0) + 1
                candidates.append({
                    "path": relative,
                    "line": line_number,
                    "column": match.start() + 1,
                    "kind": kind,
                    "term": term,
                    "snippet": line.strip()[:200],
                })
                if len(candidates) >= MAX_SOURCE_CANDIDATES:
                    break
            if len(candidates) >= MAX_SOURCE_CANDIDATES:
                break
        if len(candidates) >= MAX_SOURCE_CANDIDATES:
            break
    candidates.sort(key=lambda item: (
        CANDIDATE_KIND_ORDER.get(str(item["kind"]), 9),
        str(item["path"]),
        int(item["line"]),
    ))
    return candidates, {
        "files_scanned": len(scanned),
        "max_files": MAX_SOURCE_FILES,
        "max_file_bytes": MAX_SOURCE_BYTES,
        "truncated": len(files) > MAX_SOURCE_FILES or len(candidates) >= MAX_SOURCE_CANDIDATES,
    }


# --------------------------------------------------------------------- suggestions
def _suggestion_kind(category: str) -> str:
    return {
        "color": "replace-hardcoded-color",
        "spacing": "replace-hardcoded-spacing",
        "radius": "replace-hardcoded-radius",
        "typography": "replace-hardcoded-font",
    }.get(category, "use-design-token")


def _build_suggestions(matched: list[dict[str, Any]]) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for token_match in matched:
        if not token_match["can_use_as_var"]:
            continue
        token = str(token_match["token"])
        property_name = str(token_match["property"])
        if not token.startswith("--") or not _valid_ident(token[2:]):
            continue
        key = (property_name, token)
        if key in seen:
            continue
        seen.add(key)
        suggested = f"var({token})"
        suggestions.append({
            "kind": _suggestion_kind(str(token_match["category"])),
            "property": property_name,
            "current": token_match["value"],
            "suggested": suggested,
            "declaration": f"{property_name}: {suggested};",
            "token": token,
            "token_value": token_match["token_value"],
            "source": token_match["source"],
            "line": token_match["line"],
            "reason": "Computed value matches an existing CSS custom property.",
        })
        if len(suggestions) >= MAX_SUGGESTIONS:
            break
    return suggestions


# ----------------------------------------------------------------------- box model
def _px(value: Any) -> float | None:
    match = _LENGTH_RE.match(str(value or "").strip())
    if not match or match.group(2) not in {None, "px"}:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def _edge_values(styles: dict[str, str], prefix: str) -> dict[str, str]:
    return {
        side: styles.get(f"{prefix}-{side}", "")
        for side in ("top", "right", "bottom", "left")
    }


def _box_model(bounding_box: dict[str, float] | None, styles: dict[str, str]) -> dict[str, Any]:
    box = bounding_box or {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}
    padding = _edge_values(styles, "padding")
    margin = _edge_values(styles, "margin")
    border = {
        side: {
            "width": styles.get(f"border-{side}-width", ""),
            "style": styles.get(f"border-{side}-style", ""),
            "color": styles.get(f"border-{side}-color", ""),
        }
        for side in ("top", "right", "bottom", "left")
    }
    horizontal = sum(_px(padding[side]) or 0.0 for side in ("left", "right"))
    vertical = sum(_px(padding[side]) or 0.0 for side in ("top", "bottom"))
    border_horizontal = sum(_px(border[side]["width"]) or 0.0 for side in ("left", "right"))
    border_vertical = sum(_px(border[side]["width"]) or 0.0 for side in ("top", "bottom"))
    return {
        "x": box["x"],
        "y": box["y"],
        "width": box["width"],
        "height": box["height"],
        "padding": padding,
        "margin": margin,
        "border": border,
        "content": {
            "width": max(0.0, round(box["width"] - horizontal - border_horizontal, 2)),
            "height": max(0.0, round(box["height"] - vertical - border_vertical, 2)),
        },
    }


# -------------------------------------------------------------------------- entry
def inspect_element(
    project_path: str | Path,
    element: dict[str, Any] | None,
    *,
    max_source_files: int | None = None,
) -> dict[str, Any]:
    """Inspect one browser element against a project without writing anything."""
    root = _project_root(project_path)
    view = _element_view(element or {})
    selector = build_css_selector(element or {})
    token_bundle = _load_project_tokens(root)
    matched = _match_tokens(view["computed_styles"], token_bundle["tokens"])
    suggestions = _build_suggestions(matched)
    terms = _search_terms(view, view["computed_styles"], matched)
    candidates, source_limits = _search_sources(root, terms)
    # Token definitions found by the variable scan are authoritative path:line
    # hits even when the searchable term list was capped.
    token_hits: list[dict[str, Any]] = []
    seen_locations: set[tuple[str, int, str]] = set()
    for candidate in candidates:
        seen_locations.add((str(candidate["path"]), int(candidate["line"]), str(candidate["kind"])))
    for match in matched:
        source, line = str(match.get("source") or ""), int(match.get("line") or 0)
        if not source or line <= 0 or (source, line, "token") in seen_locations:
            continue
        token_hits.append({
            "path": source,
            "line": line,
            "column": 1,
            "kind": "token",
            "term": str(match["token"]),
            "snippet": "",
        })
    combined = token_hits + candidates
    combined = combined[:MAX_SOURCE_CANDIDATES]
    combined.sort(key=lambda item: (
        CANDIDATE_KIND_ORDER.get(str(item["kind"]), 9),
        str(item["path"]),
        int(item["line"]),
    ))
    if max_source_files is not None:
        source_limits = {
            **source_limits,
            "requested_max_files": max(1, min(MAX_SOURCE_FILES, int(max_source_files))),
        }
    return {
        "selector": selector["selector"],
        "selector_strategy": selector["strategy"],
        "selector_stable": selector["stable"],
        "selector_alternatives": selector["alternatives"],
        "element": {
            "tag": view["tag"],
            "id": view["id"],
            "classes": view["classes"],
            "text": view["text"],
            "html": view["html"],
            "page_url": view["page_url"],
            "page_title": view["page_title"],
        },
        "box_model": _box_model(view["bounding_box"], view["computed_styles"]),
        "computed_styles": dict(list(sorted(view["computed_styles"].items()))[:40]),
        "tokens": {
            "matched": matched,
            "count": len(matched),
            "sources": sorted({str(item["source"]) for item in matched if item.get("source")}),
        },
        "source_candidates": combined,
        "source_candidate_count": len(combined),
        "suggestions": suggestions,
        "limits": {
            **source_limits,
            "max_token_files": MAX_TOKEN_FILES,
            "max_token_bytes": MAX_TOKEN_BYTES,
            "max_matches": MAX_TOKEN_MATCHES,
            "max_candidates": MAX_SOURCE_CANDIDATES,
        },
        "read_only": True,
        "files_written": [],
    }
