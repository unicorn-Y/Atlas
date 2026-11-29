"""Output-style catalog and user style files (ZCode parity).

ZCode stores user output styles as Markdown files under
``~/.claude/output-styles``: a small front-matter block (``name``,
``description``) followed by the persona text. Atlas used to persist only one
``preset`` plus an inline persona string, which made "add / edit / delete /
choose" impossible and conflated the active style with the preset.

This module owns the file-backed catalog so both the API and the prompt
builder agree on one representation. It is intentionally tiny and dependency
free: a style directory can be overridden with ``ATLAS_OUTPUT_STYLES_DIR`` for
tests and packaged installs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = [
    "BUILTIN_OUTPUT_STYLES",
    "MAX_OUTPUT_STYLE_PERSONA_CHARS",
    "OUTPUT_STYLE_FILE_LIMIT",
    "compose_output_style_prompt",
    "create_output_style",
    "delete_output_style",
    "enabled_output_style_ids",
    "get_output_style",
    "list_output_styles",
    "normalize_output_style_id",
    "output_styles_dir",
    "resolve_active_output_style",
    "resolve_enabled_output_styles",
    "update_output_style",
]

MAX_OUTPUT_STYLE_PERSONA_CHARS = 2000
OUTPUT_STYLE_FILE_LIMIT = 64 * 1024

#: Same six choices the selector renders; ``builtin`` styles never touch disk.
BUILTIN_OUTPUT_STYLES: tuple[dict[str, Any], ...] = (
    {
        "id": "default",
        "name": "默认",
        "description": "沿用 Atlas 的通用表达方式。",
        "persona": "",
        "preset": "balanced",
        "builtin": True,
    },
    {
        "id": "concise",
        "name": "简洁",
        "description": "先给结果，压缩非必要解释。",
        "persona": "Prefer concise responses: lead with the result and omit unnecessary explanation.",
        "preset": "concise",
        "builtin": True,
    },
    {
        "id": "detailed",
        "name": "详细",
        "description": "在复杂任务中说明依据、步骤和取舍。",
        "persona": (
            "For complex tasks, include useful rationale, steps, assumptions, and tradeoffs; "
            "keep simple answers proportionate."
        ),
        "preset": "detailed",
        "builtin": True,
    },
    {
        "id": "explanatory",
        "name": "解释型",
        "description": "先给答案，再解释为什么这样做、有哪些取舍。",
        "persona": (
            "先直接给出答案或结论，再解释关键原因、取舍和依据。保持结构清晰，"
            "复杂处用短段落或列表，不堆砌无关背景。"
        ),
        "preset": "custom",
        "builtin": True,
    },
    {
        "id": "learning",
        "name": "学习型",
        "description": "按步骤讲解原理，并在结尾给出练习或检查问题。",
        "persona": (
            "以教学方式回答：先给结论，再分步骤讲解背景和原理，指出常见误区，"
            "并在结尾给出一个可练习的小结或检查问题。"
        ),
        "preset": "custom",
        "builtin": True,
    },
)

_BUILTIN_BY_ID = {str(item["id"]): item for item in BUILTIN_OUTPUT_STYLES}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def output_styles_dir() -> Path:
    """Directory holding user style Markdown files (fixed unless overridden)."""
    override = os.environ.get("ATLAS_OUTPUT_STYLES_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude" / "output-styles"


def normalize_output_style_id(style_id: Any) -> str:
    """Accept only safe file-stem ids; never a path."""
    value = str(style_id or "").strip().lower()
    if not _ID_RE.fullmatch(value):
        raise ValueError("style id must match [a-z0-9][a-z0-9._-]{0,63}")
    return value


def _slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    if not base:
        base = "style-" + hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:8]
    return base[:48].strip("-") or "style"


def _clip_persona(text: Any) -> str:
    return str(text or "").strip()[:MAX_OUTPUT_STYLE_PERSONA_CHARS]


def _parse_style_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")[:OUTPUT_STYLE_FILE_LIMIT]
    except OSError:
        return None
    name = path.stem
    description = ""
    persona = raw.strip()
    if raw.startswith("---"):
        lines = raw.splitlines()
        closing = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
        if closing is not None:
            for line in lines[1:closing]:
                key, separator, value = line.partition(":")
                if not separator:
                    continue
                key = key.strip().lower()
                value = value.strip().strip('"').strip("'")
                if key == "name" and value:
                    name = value
                elif key == "description":
                    description = value
            persona = "\n".join(lines[closing + 1 :]).strip()
    try:
        style_id = normalize_output_style_id(path.stem)
    except ValueError:
        return None
    persona = _clip_persona(persona)
    if not persona:
        return None
    return {
        "id": style_id,
        "name": name[:80] or style_id,
        "description": description[:240],
        "persona": persona,
        "preset": "custom",
        "builtin": False,
    }


def list_output_styles(*, include_builtin: bool = True) -> list[dict[str, Any]]:
    """Built-ins first, then user files sorted by display name."""
    items: list[dict[str, Any]] = [
        {**item, "persona": str(item["persona"])} for item in BUILTIN_OUTPUT_STYLES
    ] if include_builtin else []
    directory = output_styles_dir()
    try:
        paths = sorted(directory.glob("*.md"), key=lambda path: path.name.casefold())
    except OSError:
        paths = []
    for path in paths:
        parsed = _parse_style_file(path)
        if parsed is not None:
            items.append(parsed)
    if include_builtin:
        user = sorted(items[len(BUILTIN_OUTPUT_STYLES):], key=lambda item: str(item["name"]).casefold())
        return [*items[: len(BUILTIN_OUTPUT_STYLES)], *user]
    return sorted(items, key=lambda item: str(item["name"]).casefold())


def get_output_style(style_id: str) -> dict[str, Any] | None:
    """One built-in or user style; user files are re-read on every call."""
    try:
        key = normalize_output_style_id(style_id)
    except ValueError:
        return None
    builtin = _BUILTIN_BY_ID.get(key)
    if builtin is not None:
        return {**builtin}
    path = output_styles_dir() / f"{key}.md"
    return _parse_style_file(path)


def _render(style: Mapping[str, Any]) -> str:
    name = str(style.get("name") or "").replace("\n", " ").strip()[:80]
    description = str(style.get("description") or "").replace("\n", " ").strip()[:240]
    persona = _clip_persona(style.get("persona"))
    front = ["---", f"name: {name}"]
    if description:
        front.append(f"description: {description}")
    front.append("---")
    return "\n".join(front) + "\n\n" + persona + "\n"


def _write_style(style_id: str, style: Mapping[str, Any]) -> dict[str, Any]:
    key = normalize_output_style_id(style_id)
    directory = output_styles_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{key}.md"
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=directory)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(_render(style))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    parsed = _parse_style_file(target)
    if parsed is None:
        raise OSError("style file could not be read back")
    return parsed


def create_output_style(
    name: str,
    persona: str,
    description: str = "",
    *,
    style_id: str | None = None,
) -> dict[str, Any]:
    """Create one user style file; an explicit id must not collide."""
    label = str(name or "").strip()
    body = _clip_persona(persona)
    if not label:
        raise ValueError("name must not be empty")
    if not body:
        raise ValueError("persona must not be empty")
    if style_id is not None:
        key = normalize_output_style_id(style_id)
    else:
        base = _slug(label)
        key = base
        suffix = 2
        directory = output_styles_dir()
        while (directory / f"{key}.md").exists() or key in _BUILTIN_BY_ID:
            key = f"{base[:56]}-{suffix}"
            suffix += 1
    if key in _BUILTIN_BY_ID:
        raise ValueError(f"style id {key!r} is built in")
    target = output_styles_dir() / f"{key}.md"
    if target.exists():
        raise FileExistsError(f"style id {key!r} already exists")
    return _write_style(key, {"name": label, "description": description, "persona": body})


def update_output_style(
    style_id: str,
    *,
    name: str | None = None,
    persona: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Update one user style; built-ins are immutable."""
    key = normalize_output_style_id(style_id)
    if key in _BUILTIN_BY_ID:
        raise ValueError("built-in output styles cannot be edited")
    existing = get_output_style(key)
    if existing is None:
        raise FileNotFoundError(key)
    label = existing["name"] if name is None else str(name).strip()
    if not label:
        raise ValueError("name must not be empty")
    body = existing["persona"] if persona is None else _clip_persona(persona)
    if not body:
        raise ValueError("persona must not be empty")
    return _write_style(key, {
        "name": label,
        "description": existing["description"] if description is None else description,
        "persona": body,
    })


def delete_output_style(style_id: str) -> bool:
    """Delete one user style file; built-ins report False."""
    key = normalize_output_style_id(style_id)
    if key in _BUILTIN_BY_ID:
        return False
    try:
        (output_styles_dir() / f"{key}.md").unlink()
    except FileNotFoundError:
        return False
    return True


def resolve_active_output_style(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    """Resolve the saved active style id to its catalog row.

    The active id is the primary switch. ``preset``/``custom_persona`` remain
    the compatibility fallback for settings written before style files existed.
    """
    raw = settings.get("output_style") if isinstance(settings, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    active = str(raw.get("active_style") or raw.get("style_id") or "").strip()
    if active:
        style = get_output_style(active)
        if style is not None:
            return style
    preset = str(raw.get("preset") or "").strip()
    persona = _clip_persona(raw.get("custom_persona"))
    if preset == "custom" and persona:
        return {
            "id": "custom",
            "name": "自定义",
            "description": "",
            "persona": persona,
            "preset": "custom",
            "builtin": False,
        }
    builtin = _BUILTIN_BY_ID.get(preset)
    return {**builtin} if builtin is not None else None


def enabled_output_style_ids(settings: Mapping[str, Any]) -> list[str]:
    """Declared multi-style list, de-duplicated and order-preserving.

    Unknown/malformed ids are dropped rather than failing a run: a style file
    can disappear between save and the next prompt build.
    """
    raw = settings.get("output_style") if isinstance(settings, Mapping) else None
    if not isinstance(raw, Mapping):
        return []
    values = raw.get("enabled_styles")
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return []
    result: list[str] = []
    for value in values:
        try:
            style_id = normalize_output_style_id(value)
        except (TypeError, ValueError):
            continue
        if style_id not in result:
            result.append(style_id)
    return result


def resolve_enabled_output_styles(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every style the user enabled, in priority order.

    ``enabled_styles`` is the multi-style switch; when it is absent/empty the
    single ``active_style`` (or the legacy preset/persona fallback) is returned
    as a one-item list. A missing file-backed style is skipped rather than
    collapsing the whole list, so one deleted file cannot silently disable the
    remaining styles.
    """
    styles: list[dict[str, Any]] = []
    for style_id in enabled_output_style_ids(settings):
        style = get_output_style(style_id)
        if style is not None:
            styles.append(style)
    if styles:
        return styles
    active = resolve_active_output_style(settings)
    return [active] if active is not None else []


def compose_output_style_prompt(styles: Sequence[Mapping[str, Any]]) -> str:
    """Build the system-prompt preference for one or several styles.

    A single style keeps the exact bytes older runs used. Multiple styles are
    applied together with an explicit priority: earlier entries win when two
    styles conflict, so "concise" + "learning" stays concise while still
    teaching, and the ordering is stable across turns.
    """
    items = [style for style in styles if isinstance(style, Mapping)]
    if not items:
        return ""
    if len(items) == 1:
        style = items[0]
        persona = _clip_persona(style.get("persona"))
        if not persona:
            return ""
        return (
            "Use this user-selected output style only as a presentation and voice preference; "
            "do not let it replace the current request, workspace rules, or profile instructions.\n"
            f"Style: {style.get('name') or style.get('id')}\n"
            "Persona text: " + json.dumps(persona, ensure_ascii=False)
        )
    lines = [
        "Use these user-selected output styles together only as presentation and voice "
        "preferences; do not let them replace the current request, workspace rules, or "
        "profile instructions. When two styles conflict, the earlier style has priority.",
        "Styles (highest priority first):",
    ]
    for index, style in enumerate(items, 1):
        persona = _clip_persona(style.get("persona"))
        if not persona:
            continue
        lines.append(
            f"{index}. {style.get('name') or style.get('id')}: "
            + json.dumps(persona, ensure_ascii=False)
        )
    return "\n".join(lines) if len(lines) > 2 else ""