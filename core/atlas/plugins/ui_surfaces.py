"""Read-only ``ui.surfaces`` projection for installed plugin manifests.

ZCode UI plugins declare side-panel pages under ``ui.surfaces`` and serve them
through an MCP App: the host reads a ``ui://`` resource and renders it in a
sandboxed guest. Atlas has no plugin route, panel or tool registry (see
``PluginRuntime._declared_only_counts``), so the native equivalent stops at the
manifest declaration: this module parses the surfaces, confines each declared
``entry`` to the plugin root, and reads the HTML for a sandboxed, read-only
iframe. It never starts an MCP server, never exposes ``tools/call`` and never
grants filesystem access beyond the one declared entry file.

Accepted manifest shapes (``ui.surfaces`` may be a list or a mapping keyed by
surface id)::

    {"ui": {"surfaces": [
        {"id": "editor", "title": "Editor", "entry": "ui/editor.html",
         "resourceUri": "ui://demo/editor.html", "server": "demo-server"},
        {"id": "board", "entry": "ui/board.html",
         "server": ["demo-server", "other-server"]},  # per-surface binding
        "ui/notes.html",   # bare entry path; id/title derive from the file name
        "map",             # bare surface id; entry defaults to ui/map.html
    ]}}

Only entries that stay inside the plugin root after normalisation, symlink and
junction checks are readable. Files larger than
:data:`MAX_SURFACE_HTML_BYTES` are rejected before reading.

Each parsed surface keeps a ``server`` binding naming the MCP servers the page
may call. The manifest may declare one server (string) or several (array of
strings); the parsed value keeps that shape (an empty list when absent or
invalid). Names are trimmed, truncated to :data:`MAX_SERVER_NAME` and capped at
:data:`MAX_SERVERS_PER_SURFACE`.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

MANIFEST_NAMES = (".zcode-plugin/plugin.json", ".claude-plugin/plugin.json", "plugin.json")

#: Largest HTML document one surface may serve. The desktop renders the page
#: in a sandboxed iframe, so an unreasonable bundle is an error, not a page.
MAX_SURFACE_HTML_BYTES = 2 * 1024 * 1024
#: A manifest cannot declare an unbounded number of panels.
MAX_SURFACES_PER_PLUGIN = 32
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SURFACE_ID = 128
MAX_SURFACE_TITLE = 200
MAX_RESOURCE_URI = 2048
MAX_ENTRY_LENGTH = 512
#: One surface may bind at most this many MCP servers; names are manifest text
#: and become request fields, so they are bounded like every other declaration.
MAX_SERVER_NAME = 128
MAX_SERVERS_PER_SURFACE = 8
#: Plugin pages are addressed by URL path segment; keep ids filesystem and
#: route safe instead of accepting arbitrary manifest text.
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: Locale preference mirrors the desktop UI. English is the fallback language
#: for plugin manifests that only declare one locale.
_TITLE_LOCALES = ("zh-CN", "zh", "en", "en-US")


class SurfaceError(ValueError):
    """A declared surface cannot be served."""


class SurfaceNotFoundError(SurfaceError):
    """The declared entry does not exist or is not a regular file."""


class SurfaceOutsideRootError(SurfaceError):
    """The declared entry escapes the plugin root (traversal or symlink)."""


class SurfaceTooLargeError(SurfaceError):
    """The declared entry exceeds the HTML size limit."""


def load_manifest(root: Path) -> dict[str, Any]:
    """Read the installed manifest for ``root`` without raising.

    Discovery already found the root; a malformed or missing manifest simply
    contributes no surfaces. The read is bounded so a huge manifest cannot be
    used to make the listing endpoint allocate without limit.
    """
    root = Path(root)
    for name in MANIFEST_NAMES:
        path = root / name
        try:
            if not path.is_file():
                continue
            if path.stat().st_size > MAX_MANIFEST_BYTES:
                return {}
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _title_text(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_SURFACE_TITLE]
    if isinstance(value, Mapping):
        for locale in _TITLE_LOCALES:
            localized = value.get(locale)
            if isinstance(localized, str) and localized.strip():
                return localized.strip()[:MAX_SURFACE_TITLE]
        for localized in value.values():
            if isinstance(localized, str) and localized.strip():
                return localized.strip()[:MAX_SURFACE_TITLE]
    return fallback[:MAX_SURFACE_TITLE]


def _entry_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().replace("\\", "/")[:MAX_ENTRY_LENGTH]


def _looks_like_entry(value: str) -> bool:
    lowered = value.lower()
    return "/" in value or "\\" in value or lowered.endswith((".html", ".htm"))


def _entry_stem(entry: str) -> str:
    name = entry.replace("\\", "/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem if _ID_PATTERN.fullmatch(stem or "") else ""


def _resource_basename(resource_uri: str) -> str:
    """File name carried by a ``ui://plugin/file.html`` resource URI."""
    if not resource_uri.startswith("ui://"):
        return ""
    path = resource_uri.split("?", 1)[0].split("#", 1)[0]
    rest = path[len("ui://"):]
    if "/" not in rest:
        return ""
    name = rest.split("/", 1)[1].rsplit("/", 1)[-1]
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        return ""
    return name


def _iter_declarations(raw: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(raw, str):
        if raw.strip():
            yield "", raw
    elif isinstance(raw, list):
        for item in raw:
            yield "", item
    elif isinstance(raw, Mapping):
        for key, item in raw.items():
            yield str(key), item


def _server_names(value: Any) -> list[str]:
    """Normalise a per-surface MCP server binding to ordered unique names.

    Only a string or an array of strings is accepted; any other shape (including
    nested objects) contributes no binding. Names are trimmed, truncated to
    :data:`MAX_SERVER_NAME`, de-duplicated and capped at
    :data:`MAX_SERVERS_PER_SURFACE`.
    """
    raw = value if isinstance(value, list) else [value] if isinstance(value, str) else []
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()[:MAX_SERVER_NAME]
        if not name or name in names:
            continue
        names.append(name)
        if len(names) >= MAX_SERVERS_PER_SURFACE:
            break
    return names


def _server_binding(value: Any) -> str | list[str]:
    """Keep the manifest's declared shape while applying the name rules.

    A string declaration stays a string (or ``[]`` when it normalises empty);
    an array declaration stays an array. No declaration and unsupported shapes
    become an empty list so the caller never has to distinguish types.
    """
    if isinstance(value, str):
        names = _server_names(value)
        return names[0] if names else []
    return _server_names(value)


def _normalize_surface(
    key: str, item: Any, *, plugin_name: str, index: int,
) -> dict[str, Any] | None:
    entry = ""
    resource_uri = ""
    raw_title: Any = None
    raw_availability: Any = None
    raw_icon: Any = None
    title_i18n: dict[str, str] = {}
    servers: str | list[str] = []

    if isinstance(item, str):
        value = item.strip()
        if not value:
            return None
        surface_id = key.strip()
        # A bare string is a ``ui://`` resource URI, an entry path, or a
        # surface id whose page follows the ui/<id>.html convention.
        if value.startswith("ui://"):
            resource_uri = value[:MAX_RESOURCE_URI]
            basename = _resource_basename(value)
            if not basename:
                return None
            entry = f"ui/{basename}"
            if not surface_id:
                surface_id = _entry_stem(basename) or f"surface-{index + 1}"
        elif _looks_like_entry(value):
            entry = _entry_text(value)
            if not surface_id:
                surface_id = _entry_stem(entry) or f"surface-{index + 1}"
        else:
            if not surface_id:
                surface_id = value
            entry = f"ui/{value}.html"
    elif isinstance(item, Mapping):
        raw_id = item.get("id")
        surface_id = raw_id.strip() if isinstance(raw_id, str) else ""
        entry = _entry_text(item.get("entry"))
        raw_uri = item.get("resourceUri") or item.get("resourceURI")
        resource_uri = raw_uri.strip()[:MAX_RESOURCE_URI] if isinstance(raw_uri, str) else ""
        if not entry and resource_uri:
            basename = _resource_basename(resource_uri)
            if basename:
                entry = f"ui/{basename}"
        if not surface_id and key.strip():
            surface_id = key.strip()
        if not surface_id and entry:
            surface_id = _entry_stem(entry)
        if not surface_id:
            surface_id = f"surface-{index + 1}"
        raw_title = item.get("title")
        raw_availability = item.get("availability")
        raw_icon = item.get("icon")
        if isinstance(raw_title, Mapping):
            title_i18n = {
                str(locale): value.strip()[:MAX_SURFACE_TITLE]
                for locale, value in list(raw_title.items())[:8]
                if isinstance(value, str) and value.strip()
            }
        declared_server = item.get("server")
        if declared_server is None:
            declared_server = item.get("servers")
        servers = _server_binding(declared_server)
    else:
        return None

    if not surface_id or len(surface_id) > MAX_SURFACE_ID:
        return None
    if not _ID_PATTERN.fullmatch(surface_id):
        return None
    if not entry:
        entry = f"ui/{surface_id}.html"
    if not resource_uri:
        resource_uri = f"ui://{plugin_name or 'plugin'}/{surface_id}.html"

    return {
        "id": surface_id,
        "title": _title_text(raw_title, surface_id),
        "titleI18n": title_i18n,
        "entry": entry[:MAX_ENTRY_LENGTH],
        "resourceUri": resource_uri[:MAX_RESOURCE_URI],
        "server": servers,
        # ZCode only defines "session"; an unknown value is ignored rather than
        # silently turning every panel into a session side panel.
        "availability": "session" if isinstance(raw_availability, str)
        and raw_availability.strip().lower() == "session" else "",
        "icon": raw_icon.strip()[:512] if isinstance(raw_icon, str) else "",
    }


def parse_ui_surfaces(
    manifest: Mapping[str, Any] | None, plugin_name: str = "",
) -> list[dict[str, Any]]:
    """Normalise ``ui.surfaces`` from one manifest, dropping unusable rows.

    Object rows carry ``id``/``title``/``entry``/``resourceUri``/``server``; string
    rows are either an entry path or a bare id. Invalid ids and duplicate ids are
    skipped, and the declaration count is capped. ``server`` keeps the declared
    shape (string for one server, array for several, empty list when absent).
    This function never touches the filesystem -- availability is decided by
    :func:`surface_status`.
    """
    if not isinstance(manifest, Mapping):
        return []
    ui = manifest.get("ui")
    if not isinstance(ui, Mapping):
        return []
    raw = ui.get("surfaces")
    surfaces: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, (key, item) in enumerate(_iter_declarations(raw)):
        surface = _normalize_surface(key, item, plugin_name=plugin_name, index=index)
        if surface is None or surface["id"] in seen:
            continue
        seen.add(surface["id"])
        surfaces.append(surface)
        if len(surfaces) >= MAX_SURFACES_PER_PLUGIN:
            break
    return surfaces


def _entry_parts(entry: str) -> list[str]:
    if not isinstance(entry, str) or not entry.strip():
        raise SurfaceOutsideRootError("entry 未声明")
    text = entry.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise SurfaceOutsideRootError("entry 必须是插件根目录内的相对路径")
    if any(ord(char) < 0x20 for char in text):
        raise SurfaceOutsideRootError("entry 不允许包含控制字符")
    segments = text.split("/")
    if any(part == ".." for part in segments):
        raise SurfaceOutsideRootError("entry 不允许穿越插件根目录")
    parts = [part for part in segments if part not in {"", "."}]
    if not parts:
        raise SurfaceOutsideRootError("entry 未声明")
    # A colon is an alternate data stream on Windows and never belongs in a
    # page path on any platform.
    if any(":" in part for part in parts):
        raise SurfaceOutsideRootError("entry 不允许包含冒号")
    if len(parts) > 32:
        raise SurfaceOutsideRootError("entry 层级过深")
    return parts


def resolve_entry(
    root: Path, entry: str, *, max_bytes: int | None = None,
) -> tuple[Path, int]:
    """Resolve one declared entry to a real file confined to ``root``.

    Rejects absolute paths, ``..`` traversal, Windows drive/ADS paths, any
    symlink or junction in the path, and files outside the resolved plugin
    root. Returns ``(resolved_path, size)`` and enforces the size limit from
    the stat result before the caller reads anything.
    """
    limit = MAX_SURFACE_HTML_BYTES if max_bytes is None else max_bytes
    parts = _entry_parts(entry)
    root_path = Path(root)
    try:
        root_resolved = root_path.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise SurfaceNotFoundError("插件根目录不存在") from exc

    current = root_path
    isjunction = getattr(os.path, "isjunction", None)
    for part in parts:
        current = current / part
        try:
            if current.is_symlink() or (isjunction is not None and isjunction(current)):
                raise SurfaceOutsideRootError("entry 不允许经过符号链接")
        except OSError as exc:
            raise SurfaceNotFoundError(f"无法检查 entry 路径: {exc}") from exc

    try:
        resolved = current.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise SurfaceNotFoundError("entry 文件不存在") from exc
    try:
        if not resolved.is_relative_to(root_resolved):
            raise SurfaceOutsideRootError("entry 超出插件根目录")
    except ValueError as exc:
        raise SurfaceOutsideRootError("entry 超出插件根目录") from exc

    try:
        info = resolved.stat()
    except OSError as exc:
        raise SurfaceNotFoundError("entry 文件不存在") from exc
    if not stat.S_ISREG(info.st_mode):
        raise SurfaceNotFoundError("entry 不是普通文件")
    if info.st_size > limit:
        raise SurfaceTooLargeError(f"entry 超过 {limit} 字节上限")
    return resolved, int(info.st_size)


def surface_status(
    root: Path, surface: Mapping[str, Any], *, max_bytes: int | None = None,
) -> dict[str, Any]:
    """Attach availability facts to one parsed surface."""
    status = dict(surface)
    try:
        path, size = resolve_entry(root, str(surface.get("entry") or ""), max_bytes=max_bytes)
    except SurfaceError as exc:
        status.update({"available": False, "reason": str(exc), "size": None})
        return status
    status.update({"available": True, "reason": "", "size": size, "path": str(path)})
    return status


def read_surface_html(
    root: Path, entry: str, *, max_bytes: int | None = None,
) -> str:
    """Read one confined entry as UTF-8 HTML, enforcing the size limit."""
    limit = MAX_SURFACE_HTML_BYTES if max_bytes is None else max_bytes
    path, _size = resolve_entry(root, entry, max_bytes=limit)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SurfaceNotFoundError(f"无法读取 entry 文件: {exc}") from exc
    if len(data) > limit:
        raise SurfaceTooLargeError(f"entry 超过 {limit} 字节上限")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SurfaceError("entry 必须是 UTF-8 编码的 HTML") from exc


__all__ = [
    "MAX_SURFACE_HTML_BYTES",
    "SurfaceError",
    "SurfaceNotFoundError",
    "SurfaceOutsideRootError",
    "SurfaceTooLargeError",
    "load_manifest",
    "parse_ui_surfaces",
    "read_surface_html",
    "resolve_entry",
    "surface_status",
]
