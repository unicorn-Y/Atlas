"""Small, deterministic static checks for common design quality issues."""
from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .tokens_importer import MAX_FILE_BYTES, MAX_FILES, SKIP_DIRS, _files, _project_root, _read

HEX_RE = re.compile(r"#([0-9a-fA-F]{3,8})\b")
RGB_RE = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})", re.I)
COLOR_PROP_RE = re.compile(r"(?:^|[;{}])\s*(?:color|background(?:-color)?|border-color)\s*:\s*([^;{}]+)", re.I)
BREAKPOINT_RE = re.compile(r"@media\s*\([^)]*(?:min-width|max-width)\s*:", re.I)


def _rgb(value: str) -> tuple[int, int, int] | None:
    value = value.strip()
    match = HEX_RE.fullmatch(value)
    if match:
        raw = match.group(1)
        if len(raw) in {3, 4}:
            raw = "".join(ch * 2 for ch in raw[:3])
        elif len(raw) in {6, 8}:
            raw = raw[:6]
        else:
            return None
        try:
            return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return None
    match = RGB_RE.match(value)
    if match:
        return tuple(max(0, min(255, int(part))) for part in match.groups())
    named = {"black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0), "blue": (0, 0, 255), "green": (0, 128, 0), "gray": (128, 128, 128), "grey": (128, 128, 128)}
    return named.get(value.lower())


def _luminance(rgb: tuple[int, int, int]) -> float:
    values = [component / 255 for component in rgb]
    linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in values]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


class _MarkupAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.issues: list[dict[str, str]] = []
        self.ids: set[str] = set()
        self.labels_for: set[str] = set()
        self.controls: list[tuple[str, str | None]] = []
        self.pending_label = False
        self.label_has_text = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if attrs_map.get("id"):
            self.ids.add(str(attrs_map["id"]))
        if tag.lower() == "img" and not (attrs_map.get("alt") or "alt" in attrs_map):
            self.issues.append({"rule": "missing-alt", "severity": "warning", "message": "Image is missing an alt attribute."})
        if tag.lower() == "label":
            target = attrs_map.get("for")
            if target:
                self.labels_for.add(str(target))
            self.pending_label = True
            self.label_has_text = False
        if tag.lower() in {"input", "select", "textarea"}:
            input_type = str(attrs_map.get("type") or "").lower()
            if input_type in {"hidden", "submit", "button", "reset", "image"}:
                return
            has_name = bool(attrs_map.get("aria-label") or attrs_map.get("aria-labelledby") or attrs_map.get("title"))
            if not has_name and not self.pending_label:
                self.controls.append((tag, str(attrs_map.get("id")) if attrs_map.get("id") else None))
    def handle_data(self, data: str) -> None:
        if self.pending_label and data.strip():
            self.label_has_text = True
    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "label":
            self.pending_label = False


def audit_project(project_path: str | Path) -> dict[str, Any]:
    """Return source-located style risks without executing project code."""
    root = _project_root(project_path)
    candidates = _files(root)[:MAX_FILES]
    issues: list[dict[str, Any]] = []
    colors: Counter[str] = Counter()
    color_sources: dict[str, set[str]] = {}
    has_breakpoint = False
    for path in candidates:
        text = _read(path)
        if not text:
            continue
        rel = path.relative_to(root).as_posix()
        if path.suffix.lower() in {".css", ".scss", ".sass", ".less"}:
            has_breakpoint = has_breakpoint or bool(BREAKPOINT_RE.search(text))
            for declaration in COLOR_PROP_RE.findall(text):
                color = declaration.strip().lower()
                if color.startswith("var("):
                    continue
                found = HEX_RE.search(color) or RGB_RE.search(color)
                normalized = found.group(0).lower() if found else color if color in {"black", "white", "red", "blue", "green", "gray", "grey"} else ""
                if normalized:
                    colors[normalized] += 1
                    color_sources.setdefault(normalized, set()).add(rel)
        elif path.suffix.lower() in {".html", ".htm"}:
            parser = _MarkupAudit()
            try:
                parser.feed(text)
            except Exception:
                pass
            for tag, control_id in parser.controls:
                if control_id not in parser.labels_for:
                    parser.issues.append({"rule": "missing-label", "severity": "warning", "message": f"<{tag}> control has no associated label or accessible name."})
            for issue in parser.issues:
                issues.append({**issue, "file": rel})
    for color, count in sorted(colors.items()):
        if count >= 3:
            issues.append({"rule": "repeated-hardcoded-color", "severity": "info", "file": sorted(color_sources[color])[0], "message": f"Hardcoded color {color} appears {count} times; consider a design token.", "count": count})
    # Contrast warnings are only emitted where a foreground and background color
    # occur together in the same simple CSS rule. This avoids pairing unrelated colors.
    for path in candidates:
        if path.suffix.lower() not in {".css", ".scss", ".sass", ".less"}:
            continue
        text = _read(path)
        rel = path.relative_to(root).as_posix()
        for block in re.findall(r"[^{}]+\{([^{}]*)\}", text):
            fg = re.search(r"(?:^|;)\s*color\s*:\s*([^;]+)", block, re.I)
            bg = re.search(r"(?:^|;)\s*background(?:-color)?\s*:\s*([^;]+)", block, re.I)
            if not fg or not bg:
                continue
            foreground, background = _rgb(fg.group(1)), _rgb(bg.group(1))
            if foreground and background:
                first, second = sorted((_luminance(foreground), _luminance(background)), reverse=True)
                ratio = (first + 0.05) / (second + 0.05)
                if ratio < 4.5:
                    issues.append({"rule": "contrast-risk", "severity": "warning", "file": rel, "message": "Foreground/background contrast may be below WCAG AA for normal text.", "contrast_ratio": round(ratio, 2)})
    if candidates and not has_breakpoint:
        issues.append({"rule": "missing-responsive-breakpoint", "severity": "info", "file": None, "message": "No CSS media query breakpoint was found in scanned stylesheets."})
    return {"issues": issues, "issue_count": len(issues), "files_scanned": len(candidates), "truncated": len(candidates) >= MAX_FILES}
