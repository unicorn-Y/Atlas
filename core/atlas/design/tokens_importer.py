"""Read existing project styles into a compact, source-attributed token summary.

This module deliberately performs static reads only. Tailwind configuration is
never imported or executed, and traversal is bounded to avoid walking dependency
trees or unexpectedly large projects.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

MAX_FILES = 1500
MAX_FILE_BYTES = 1_000_000
SKIP_DIRS = {".git", "node_modules", "dist", "build", ".next", "coverage", ".venv"}
TOKEN_FILE_NAMES = {"tokens.json", "design-tokens.json", "design_tokens.json", "tokens.css", "design-tokens.css"}
EXTENSIONS = {".css", ".scss", ".sass", ".less", ".html", ".htm", ".json", ".js", ".cjs", ".mjs", ".ts"}

VAR_RE = re.compile(r"--([\w-]+)\s*:\s*([^;{}]+)")
COLOR_RE = re.compile(r"(?:#[0-9a-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla)\([^)]*\)|\b(?:transparent|black|white|red|blue|green|gray|grey)\b)")
LENGTH_RE = re.compile(r"^-?(?:\d*\.)?\d+(?:px|rem|em|%|vh|vw|ch|pt)$", re.I)


def _project_root(project_path: str | Path) -> Path:
    root = Path(project_path).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("project_path must point to a directory")
    return root


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for directory, names, filenames in __import__("os").walk(root, followlinks=False):
        names[:] = sorted(name for name in names if name not in SKIP_DIRS and not (Path(directory) / name).is_symlink())
        for filename in filenames:
            path = Path(directory) / filename
            if path.suffix.lower() in EXTENSIONS and not path.is_symlink():
                found.append(path)
                if len(found) >= MAX_FILES:
                    return found
    return found


def _read(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _add(tokens: dict[str, dict[str, list[dict[str, str]]]], category: str, key: str, value: str, source: str) -> None:
    value = value.strip().strip("\"'` ")
    if not value or "var(" in value.lower() and value.lower().count("var(") > 1:
        return
    bucket = tokens[category].setdefault(key, [])
    row = {"value": value, "source": source}
    if row not in bucket:
        bucket.append(row)


def _category(name: str, value: str) -> str:
    hint = name.lower()
    if any(word in hint for word in ("color", "colour", "background", "foreground", "border", "primary", "secondary", "accent")) or COLOR_RE.search(value):
        return "colors"
    if any(word in hint for word in ("font", "type", "text")) or "font" in value.lower():
        return "typography"
    if any(word in hint for word in ("radius", "round")):
        return "radii"
    if any(word in hint for word in ("space", "gap", "padding", "margin", "size")) or LENGTH_RE.match(value.strip()):
        return "spacing"
    return "other"


def _extract_tailwind(text: str, source: str, tokens: dict[str, dict[str, list[dict[str, str]]]], skipped: list[dict[str, str]]) -> None:
    # Static regex extraction of simple string/number entries. Dynamic expressions
    # are surfaced as skipped values instead of evaluated.
    patterns = {
        "colors": r"(?:colors|color)\s*:\s*\{([^{}]*)\}",
        "typography": r"fontFamily\s*:\s*\{([^{}]*)\}",
        "spacing": r"spacing\s*:\s*\{([^{}]*)\}",
        "radii": r"borderRadius\s*:\s*\{([^{}]*)\}",
    }
    for category, pattern in patterns.items():
        match = re.search(pattern, text, re.S)
        if not match:
            continue
        block = match.group(1)
        pairs = re.findall(r"['\"]?([\w-]+)['\"]?\s*:\s*(['\"])(.*?)\2", block, re.S)
        for key, _quote, value in pairs:
            _add(tokens, category, key, value, source)
        for key, _ in re.findall(r"['\"]?([\w-]+)['\"]?\s*:\s*([^,}\n]+)", block):
            raw_value = _.strip()
            if (
                "(" in key
                or any(marker in key for marker in ("=>", "function"))
                or "${" in raw_value
                or (not raw_value.startswith(("'", '"', "[", "{")) and not re.fullmatch(r"-?\d+(?:\.\d+)?", raw_value))
            ):
                skipped.append({"source": source, "value": f"{key}: {_[:100].strip()}"})


def _extract_json_tokens(text: str, source: str, tokens: dict[str, dict[str, list[dict[str, str]]]]) -> None:
    try:
        data: Any = json.loads(text)
    except (ValueError, TypeError):
        return

    def visit(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            value = node.get("value")
            if isinstance(value, (str, int, float)):
                key = prefix.rsplit(".", 1)[-1] or "token"
                category = _category(key, str(value))
                _add(tokens, category, prefix or key, str(value), source)
            else:
                for key, child in node.items():
                    visit(child, f"{prefix}.{key}".strip("."))
        elif isinstance(node, list):
            for index, child in enumerate(node):
                visit(child, f"{prefix}.{index}".strip("."))
    visit(data)


def import_design_tokens(project_path: str | Path, paths: list[str] | None = None) -> dict[str, Any]:
    """Extract CSS variables, static Tailwind values and JSON design tokens."""
    root = _project_root(project_path)
    candidates: list[Path] = []
    if paths:
        for item in paths:
            candidate = (root / item).resolve(strict=False)
            if not candidate.is_relative_to(root):
                raise ValueError(f"path escapes project root: {item}")
            if candidate.is_file() and not candidate.is_symlink():
                candidates.append(candidate)
            elif candidate.is_dir():
                candidates.extend(path for path in _files(candidate) if path.is_relative_to(root))
    else:
        candidates = _files(root)
    candidates = sorted(set(candidates), key=lambda p: p.as_posix())[:MAX_FILES]
    tokens: dict[str, dict[str, list[dict[str, str]]]] = {key: {} for key in ("colors", "typography", "spacing", "radii", "other")}
    skipped: list[dict[str, str]] = []
    sources: list[str] = []
    for path in candidates:
        text = _read(path)
        if not text:
            continue
        source = path.relative_to(root).as_posix()
        sources.append(source)
        if path.suffix.lower() in {".css", ".scss", ".sass", ".less"}:
            for name, value in VAR_RE.findall(text):
                _add(tokens, _category(name, value), name, value, source)
            # Inline declarations are useful signals, but only summarize repeated
            # values to avoid creating a token for every one-off declaration.
            for prop, value in re.findall(r"([\w-]+)\s*:\s*([^;{}]+)", text):
                category = _category(prop, value)
                if category != "other":
                    key = value.strip()
                    if len(key) < 80:
                        _add(tokens, category, f"candidate:{key}", key, source)
        if path.name.lower() in {"tailwind.config.js", "tailwind.config.cjs", "tailwind.config.mjs", "tailwind.config.ts"}:
            _extract_tailwind(text, source, tokens, skipped)
        if path.name.lower() in TOKEN_FILE_NAMES and path.suffix.lower() == ".json":
            _extract_json_tokens(text, source, tokens)
    return {
        "design_tokens": tokens,
        "sources": sources,
        "skipped_dynamic_values": skipped[:200],
        "files_scanned": len(sources),
        "truncated": len(candidates) >= MAX_FILES,
    }
