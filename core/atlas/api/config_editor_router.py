"""设置 → 主体配置：直接查看和修改 atlas.toml、界面设置（user-settings.json），带自动备份。"""

from __future__ import annotations

import json
import re
import time
import tomllib
from pathlib import Path
from typing import Any

import tomli_w
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from atlas import config as config_module
from atlas import expert_mode, secrets_store

router = APIRouter()

_KEEP_BACKUPS = 30

_SECTION_RE = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
_KEY_RE = re.compile(r'^(\s*)([A-Za-z0-9_.\-\"]+)(\s*=\s*)(.*)$')


class TextBody(BaseModel):
    text: str


class RestoreBody(BaseModel):
    name: str


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _split_comment(text: str) -> tuple[str, str]:
    """Split ``value # comment`` without mistaking ``#`` inside a string for a comment."""
    quote: str | None = None
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if quote == '"' and char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in {'"', "'"}:
            quote = char
        elif char == "#":
            return text[:index], text[index:]
    return text, ""


def _toml_line_value(raw: str) -> Any:
    """Parse one assignment's right-hand side, or return ``None`` when not a scalar."""
    core, _comment = _split_comment(raw)
    core = core.strip()
    if not core:
        return None
    try:
        return tomllib.loads("value = " + core)["value"]
    except (tomllib.TOMLDecodeError, KeyError):
        return None


def _lookup(data: Any, path: str, array_index: int = 0) -> Any:
    node = data
    for part in path.split("."):
        if isinstance(node, list):
            node = node[array_index] if array_index < len(node) else None
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _toml_assignment(line: str) -> tuple[str, str, str] | None:
    match = _KEY_RE.match(line)
    if not match:
        return None
    indent, key, _equals, raw = match.groups()
    return indent, key.strip('"'), raw


def _toml_value(value: Any) -> str:
    """Render a parsed value as a TOML *value* on one line.

    ``json.dumps`` happens to be valid TOML for strings, numbers and arrays of
    those, which is why it was used here — but an inline table needs
    ``{ key = value }``, not ``{"key": "value"}``. Rendering the JSON form made
    the document unparseable, so a masked credential sitting inside an inline
    table could not be masked on read (the comment-preserving pass bailed out)
    or restored on save (the whole save returned 422). This renders the real
    inline syntax instead.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        inner = ", ".join(
            f"{json.dumps(str(key), ensure_ascii=False)} = {_toml_value(item)}"
            for key, item in value.items()
        )
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def _mask_config_text(text: str) -> str:
    """Mask credential values in raw TOML while keeping comments and formatting.

    ``tomli_w.dumps(scrub(data))`` would be lossless for detection but rewrites
    the whole document, dropping every comment the user wrote. This masks only
    the offending assignment lines. If a credential value spans multiple lines,
    the line pass cannot prove it was hidden, so the function falls back to the
    parsed dump for the whole document (comments lost, but no key leaked).
    """
    if not text.strip():
        return text
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # A file that does not parse cannot be masked structurally. Still run
        # both content passes: registered secrets (``redact``) and
        # self-identifying token shapes (``sk-…``, ``Bearer …``) are hidden,
        # and the remaining text is shown only so the user can fix the syntax.
        # Saving re-validates the whole document, so a broken file can never be
        # written back with a mask standing in for a real value.
        return secrets_store.scrub_bare_tokens(secrets_store.redact(text))
    output: list[str] = []
    section = ""
    section_counts: dict[str, int] = {}
    for line in text.splitlines(keepends=True):
        header = _SECTION_RE.match(line)
        if header:
            section = header.group(1).strip().strip('"')
            if "[[" in line:
                section_counts[section] = section_counts.get(section, -1) + 1
            output.append(line)
            continue
        assignment = _toml_assignment(line)
        if assignment is None:
            output.append(line)
            continue
        indent, key, raw = assignment
        full_key = f"{section}.{key}" if section else key
        value = _toml_line_value(raw)
        if not value or secrets_store.is_masked(value):
            output.append(line)
            continue
        # ``scrub`` masks by full key name and also catches self-identifying
        # credential shapes (``sk-…``) inside otherwise ordinary strings.
        masked_value = secrets_store.scrub(value, full_key)
        if masked_value == value:
            output.append(line)
            continue
        _core, comment = _split_comment(raw)
        ending = "\n" if line.endswith("\n") else ""
        trailing = f" {comment.strip()}" if comment.strip() else ""
        rendered = _toml_value(masked_value)
        output.append(f"{indent}{key} = {rendered}{trailing}{ending}")
    masked = "".join(output)
    if _sensitive_values_are_masked(masked):
        return masked
    return tomli_w.dumps(secrets_store.scrub(parsed))


def _sensitive_values_are_masked(text: str) -> bool:
    """Re-parse the masked document and confirm no credential survived."""
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False

    def walk(node: Any, prefix: str) -> bool:
        if isinstance(node, dict):
            return all(walk(value, f"{prefix}.{key}" if prefix else str(key))
                       for key, value in node.items())
        if isinstance(node, list):
            return all(walk(item, prefix) for item in node)
        if isinstance(node, str) and node:
            if secrets_store.is_secret_key(prefix):
                return bool(secrets_store.is_masked(node)
                            or re.fullmatch(r"\s*[-+]?\d+(\.\d+)?\s*", node))
            return secrets_store.scrub_bare_tokens(node) == node
        return True

    return walk(parsed, "")


def _contains_masked(value: Any) -> bool:
    """True when a value carries a mask, including a mask embedded in a sentence.

    ``is_masked`` recognises the *whole-value* placeholders this module emits.
    Content masking (a ``sk-…`` token inside ``notes = "call with sk-…"``) only
    replaces a fragment, so the string as a whole does not match. That case has
    to be recognised too: if it was not, saving the untouched editor would write
    the fragment mask to disk and destroy the real token.
    """
    if isinstance(value, str):
        return "***" in value
    if isinstance(value, dict):
        return any(_contains_masked(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_masked(item) for item in value)
    return False


def _restore_masked_config(text: str, current_text: str) -> str:
    """Put the on-disk credential back where the editor echoed a mask back."""
    try:
        current = tomllib.loads(current_text) if current_text.strip() else {}
    except tomllib.TOMLDecodeError:
        current = {}
    output: list[str] = []
    section = ""
    section_counts: dict[str, int] = {}
    for line in text.splitlines(keepends=True):
        header = _SECTION_RE.match(line)
        if header:
            section = header.group(1).strip().strip('"')
            if "[[" in line:
                section_counts[section] = section_counts.get(section, -1) + 1
            output.append(line)
            continue
        assignment = _toml_assignment(line)
        if assignment is None:
            output.append(line)
            continue
        indent, key, raw = assignment
        full_key = f"{section}.{key}" if section else key
        value = _toml_line_value(raw)
        if not _contains_masked(value):
            output.append(line)
            continue
        original = _lookup(current, full_key, section_counts.get(section, 0))
        if original is None:
            output.append(line)
            continue
        restored = _restore_masked_tree(value, original, full_key)
        _core, comment = _split_comment(raw)
        ending = "\n" if line.endswith("\n") else ""
        trailing = f" {comment.strip()}" if comment.strip() else ""
        rendered = _toml_value(restored)
        output.append(f"{indent}{key} = {rendered}{trailing}{ending}")
    restored_text = "".join(output)
    # A masked value inside a multi-line array/table cannot be rewritten by the
    # line pass. Re-parse the result and restore by structural position; if
    # anything still had to change, emit the parsed document (comments are lost
    # only for this uncommon shape, and no placeholder is written to disk).
    try:
        parsed = tomllib.loads(restored_text)
    except tomllib.TOMLDecodeError:
        return restored_text
    restored_tree = _restore_masked_tree(parsed, current)
    return restored_text if restored_tree == parsed else tomli_w.dumps(restored_tree)


def _mask_settings_text(text: str) -> str:
    if not text.strip():
        return text
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return secrets_store.scrub_bare_tokens(secrets_store.redact(text))
    return json.dumps(secrets_store.scrub(data), ensure_ascii=False, indent=2)


def _restore_masked_tree(incoming: Any, current: Any, key: str = "") -> Any:
    """Replace every echo of our own mask with the value already on disk.

    The comparison is "is this string exactly what ``scrub`` would have produced
    from the current value?", which covers full-value placeholders, fingerprints
    embedded in a sentence, and a numeric value that came back as a string. It
    is deliberately not "does it look masked": a value the user really typed is
    kept unless it was provably produced by this module.
    """
    if isinstance(incoming, dict):
        current_map = current if isinstance(current, dict) else {}
        return {
            name: _restore_masked_tree(
                value, current_map.get(name), f"{key}.{name}" if key else str(name)
            )
            for name, value in incoming.items()
        }
    if isinstance(incoming, list):
        current_list = current if isinstance(current, list) else []
        return [
            _restore_masked_tree(
                value, current_list[index] if index < len(current_list) else None, key
            )
            for index, value in enumerate(incoming)
        ]
    if current is None or isinstance(current, (dict, list)):
        return incoming
    if isinstance(incoming, str):
        original_text = "" if current is None else str(current)
        if incoming != original_text and secrets_store.scrub(original_text, key) == incoming:
            return current
    if secrets_store.is_masked(incoming) and not secrets_store.is_masked(current):
        return current
    return incoming


def _backup_glob(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.bak-*"), key=lambda p: p.name, reverse=True)


def _write_with_backup(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (path.parent / f"{path.name}.bak-{stamp}").write_bytes(path.read_bytes())
        for old in _backup_glob(path)[_KEEP_BACKUPS:]:
            old.unlink(missing_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _effective_text() -> str:
    try:
        return tomli_w.dumps(secrets_store.scrub(config_module.get_config().raw))
    except (TypeError, ValueError) as exc:
        return f"# 无法显示：{exc}"


def _state() -> dict[str, Any]:
    main = config_module.CONFIG_PATH
    settings = config_module.USER_SETTINGS_PATH
    return {
        "config_path": str(main),
        # The editor is an HTTP surface. Echoing atlas.toml verbatim would hand
        # every plaintext provider key in it to any client that can read this
        # route, so both documents and the effective view are masked here.
        "config_text": _mask_config_text(_read(main)),
        "settings_path": str(settings),
        "settings_text": _mask_settings_text(_read(settings)),
        "effective_text": _effective_text(),
        "expert_enabled": expert_mode.is_enabled(),
        "backups": [
            {"name": p.name, "kind": "config" if p.name.startswith(main.name) else "settings", "size": p.stat().st_size}
            for p in [*_backup_glob(main), *_backup_glob(settings)]
        ],
    }


@router.get("/api/config/main")
async def get_main_config() -> dict[str, Any]:
    return _state()


@router.put("/api/config/main")
async def save_main_config(body: TextBody) -> dict[str, Any]:
    restored = _restore_masked_config(body.text, _read(config_module.CONFIG_PATH))
    try:
        tomllib.loads(restored)
    except tomllib.TOMLDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"atlas.toml 写法有错，没有保存：{exc}") from None
    _write_with_backup(config_module.CONFIG_PATH, restored)
    config_module.reload_config()
    return _state()


@router.put("/api/config/settings")
async def save_user_settings(body: TextBody) -> dict[str, Any]:
    try:
        data = json.loads(body.text or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"JSON 写法有错，没有保存：{exc}") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="界面设置必须是一个 JSON 对象（{ ... }）")
    try:
        current = json.loads(_read(config_module.USER_SETTINGS_PATH) or "{}")
    except json.JSONDecodeError:
        current = {}
    restored = _restore_masked_tree(data, current if isinstance(current, dict) else {})
    _write_with_backup(config_module.USER_SETTINGS_PATH, json.dumps(restored, ensure_ascii=False, indent=2))
    config_module.reload_config()
    return _state()


@router.post("/api/config/restore")
async def restore_backup(body: RestoreBody) -> dict[str, Any]:
    for target in (config_module.CONFIG_PATH, config_module.USER_SETTINGS_PATH):
        backup = target.parent / body.name
        if body.name.startswith(f"{target.name}.bak-") and "/" not in body.name and "\\" not in body.name and backup.is_file():
            _write_with_backup(target, backup.read_text(encoding="utf-8"))
            config_module.reload_config()
            return _state()
    raise HTTPException(status_code=404, detail="没有这个备份")
