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

Two further pieces serve the conversation-side host that ZCode implements in
``packages/ui/src/plugin-ui``:

* :func:`extract_tool_result_ui_meta` reads the ``_meta.ui.resourceUri`` of an
  MCP tool result (the ``ui://`` page a tool call wants rendered inline), and
  :func:`match_surface_for_ui_meta` maps that metadata onto one parsed surface.
* :class:`SurfaceSessionRegistry` implements the ``availability: "session"``
  lifecycle: one page instance per open tool call, several instances of the
  same surface per conversation, deterministic instance ids for re-renders and
  bounded capacity. The registry is deliberately in-memory; an instance is a
  live UI handle, not persisted state.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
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

#: Tool-result ``_meta`` is untrusted MCP output. It is parsed as a bounded
#: tree: a huge or deeply nested payload contributes no inline page.
MAX_TOOL_RESULT_UI_META_BYTES = 256 * 1024
MAX_TOOL_RESULT_UI_META_DEPTH = 8
MAX_TOOL_RESULT_UI_META_ITEMS = 32
MAX_PLUGIN_ID = 200
#: Session and tool-call ids become registry keys and frontend widget-state
#: keys; keep them short, printable and bounded like every other declaration.
MAX_SESSION_ID = 200
MAX_TOOL_CALL_ID = 200
#: Live session-surface instances are bounded per session, per surface and
#: globally so a malicious page/tool loop cannot grow the host without limit.
MAX_INSTANCES_PER_SESSION = 16
MAX_INSTANCES_PER_SURFACE = 8
MAX_SURFACE_SESSIONS = 128
#: Idle instances are dropped after two hours; a session closing drops its own.
SURFACE_INSTANCE_IDLE_SECONDS = 2 * 60 * 60
#: Display modes a tool-result page may request from the host.
TOOL_RESULT_DISPLAY_MODES = ("inline", "side", "fullscreen")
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


class SurfaceSessionError(SurfaceError):
    """A session-scoped surface instance cannot be opened or addressed."""


class SurfaceInstanceLimitError(SurfaceSessionError):
    """The bounded live-instance budget for a session/surface was exhausted."""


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


# ---------------------------------------------------------------------------
# Tool-result UI metadata (``_meta.ui.resourceUri``)
# ---------------------------------------------------------------------------


def _bounded_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(ord(char) < 0x20 for char in text):
        return ""
    return text[:limit]


def _valid_tool_result_resource_uri(value: Any) -> str:
    """Accept only a bounded ``ui://plugin/page`` resource reference.

    Tool output is untrusted. A malformed or oversized URI contributes no page;
    traversal segments are rejected for the same reason the entry resolver
    rejects them, even though the URI is only used as a lookup key here.
    """
    text = _bounded_text(value, MAX_RESOURCE_URI)
    if not text.startswith("ui://"):
        return ""
    rest = text[len("ui://"):]
    if "/" not in rest:
        return ""
    if any(part == ".." for part in rest.split("/")):
        return ""
    return text


def _parse_ui_meta_fields(value: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalise one ``ui`` metadata object; ``None`` when it names no page."""
    raw_uri = value.get("resourceUri")
    if raw_uri is None:
        raw_uri = value.get("resource_uri")
    resource_uri = _valid_tool_result_resource_uri(raw_uri)
    if not resource_uri:
        return None

    def first_text(*keys: str, limit: int) -> str:
        for key in keys:
            text = _bounded_text(value.get(key), limit)
            if text:
                return text
        return ""

    meta: dict[str, Any] = {"resourceUri": resource_uri}
    plugin_id = first_text("pluginId", "plugin_id", "plugin", limit=MAX_PLUGIN_ID)
    if plugin_id:
        meta["pluginId"] = plugin_id
    server_name = first_text("serverName", "server_name", "server", limit=MAX_SERVER_NAME)
    if server_name:
        meta["serverName"] = server_name
    surface = first_text("surface", "surfaceId", "surface_id", limit=MAX_SURFACE_ID)
    if surface:
        meta["surface"] = surface
    mode = first_text(
        "preferredDisplayMode", "preferred_display_mode", "displayMode", "display_mode",
        limit=32,
    ).lower()
    if mode in TOOL_RESULT_DISPLAY_MODES:
        meta["preferredDisplayMode"] = mode
    for key, field in (("showInline", "showInline"), ("show_inline", "showInline")):
        if isinstance(value.get(key), bool):
            meta[field] = value[key]
    for key, field in (("isError", "isError"), ("is_error", "isError")):
        if isinstance(value.get(key), bool):
            meta[field] = value[key]
    return meta


def _ui_meta_from_mapping(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    for key in ("ui", "io.modelcontextprotocol/ui"):
        nested = value.get(key)
        if isinstance(nested, Mapping):
            parsed = _parse_ui_meta_fields(nested)
            if parsed:
                return parsed
    return _parse_ui_meta_fields(value)


def extract_tool_result_ui_meta(value: Any) -> dict[str, Any] | None:
    """Extract ``_meta.ui.resourceUri`` from a tool result of any common shape.

    MCP results reach the host as a result object, a list of content blocks, a
    JSON string (Atlas stores a clipped JSON rendering on the timeline) or a
    ZCode-style ``display.ui`` object. The walk is bounded and only follows
    known result keys, so unrelated ``resourceUri`` fields cannot make a random
    payload open a page.
    """
    seen: set[int] = set()

    def walk(node: Any, depth: int) -> dict[str, Any] | None:
        if depth > MAX_TOOL_RESULT_UI_META_DEPTH:
            return None
        if isinstance(node, str):
            text = node.strip()
            if not text or len(text.encode("utf-8", "ignore")) > MAX_TOOL_RESULT_UI_META_BYTES:
                return None
            if text[0] not in "[{":
                return None
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return None
            return walk(parsed, depth + 1)
        if isinstance(node, Mapping):
            marker = id(node)
            if marker in seen:
                return None
            seen.add(marker)
            for key in ("_meta", "meta"):
                parsed = _ui_meta_from_mapping(node.get(key))
                if parsed:
                    return parsed
            display = node.get("display")
            if isinstance(display, Mapping):
                parsed = _ui_meta_from_mapping(display.get("ui"))
                if parsed:
                    if "serverName" not in parsed:
                        server_name = _bounded_text(
                            display.get("serverName") or display.get("server_name"),
                            MAX_SERVER_NAME,
                        )
                        if server_name:
                            parsed["serverName"] = server_name
                    return parsed
            for key in ("ui", "io.modelcontextprotocol/ui", "resourceMeta"):
                parsed = _ui_meta_from_mapping(node.get(key))
                if parsed:
                    return parsed
            for key in (
                "result", "content", "contents", "structuredContent", "structured_content",
                "data", "output", "execution", "output_contract", "outputContract",
                "presentation_meta", "presentationMeta", "toolCall", "tool_call", "raw",
            ):
                if key in node:
                    parsed = walk(node[key], depth + 1)
                    if parsed:
                        return parsed
            return None
        if isinstance(node, (list, tuple)):
            for item in list(node)[:MAX_TOOL_RESULT_UI_META_ITEMS]:
                parsed = walk(item, depth + 1)
                if parsed:
                    return parsed
        return None

    return walk(value, 0)


def _plugin_from_resource_uri(resource_uri: str) -> str:
    rest = resource_uri[len("ui://"):] if resource_uri.startswith("ui://") else ""
    return rest.split("/", 1)[0] if "/" in rest else ""


def _surface_server_names(surface: Mapping[str, Any]) -> list[str]:
    raw = surface.get("server")
    items = raw if isinstance(raw, list) else [raw]
    return [item.strip() for item in items if isinstance(item, str) and item.strip()]


def match_surface_for_ui_meta(
    surfaces: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Any] | None,
    *,
    plugin: str = "",
    server: str = "",
) -> dict[str, Any] | None:
    """Match tool-result UI metadata to one parsed surface of one plugin.

    ``surfaces`` must be the parsed rows of a single plugin (``parse_ui_surfaces``
    output). Exact ``resourceUri`` wins, then an explicit surface id, then a
    unique page-basename match. A declared ``pluginId`` that contradicts
    ``plugin`` matches nothing rather than opening a foreign plugin's page.
    """
    if not isinstance(meta, Mapping):
        return None
    resource_uri = _valid_tool_result_resource_uri(meta.get("resourceUri"))
    if not resource_uri:
        return None
    declared_plugin = _bounded_text(meta.get("pluginId"), MAX_PLUGIN_ID)
    if declared_plugin and plugin and declared_plugin != plugin:
        return None
    rows = [dict(surface) for surface in surfaces if isinstance(surface, Mapping)]
    if not rows:
        return None

    exact = next((row for row in rows if row.get("resourceUri") == resource_uri), None)
    if exact is not None:
        return exact

    surface_id = _bounded_text(meta.get("surface"), MAX_SURFACE_ID)
    if surface_id:
        by_id = next((row for row in rows if row.get("id") == surface_id), None)
        if by_id is not None:
            return by_id

    basename = _resource_basename(resource_uri)
    if not basename:
        return None
    candidates = [
        row for row in rows
        if _resource_basename(str(row.get("resourceUri") or "")) == basename
    ]
    if not candidates:
        candidates = [
            row for row in rows
            if str(row.get("entry") or "").replace("\\", "/").rsplit("/", 1)[-1] == basename
        ]
    server_name = _bounded_text(meta.get("serverName"), MAX_SERVER_NAME) or server
    if server_name and len(candidates) > 1:
        bound = [row for row in candidates if server_name in _surface_server_names(row)]
        if bound:
            candidates = bound
    if len(candidates) == 1:
        return candidates[0]
    return None


# ---------------------------------------------------------------------------
# ``availability: session`` page instances
# ---------------------------------------------------------------------------


class SurfaceSessionRegistry:
    """Bounded in-memory lifecycle for session-scoped plugin pages.

    One conversation owns many page instances: the same surface may be opened
    by several tool calls (e.g. two documents), and re-rendering the same tool
    call must address the same instance. ``open`` is therefore idempotent on
    ``(session_id, plugin, surface_id, tool_call_id)`` and distinct otherwise.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._instances: dict[str, dict[str, Any]] = {}
        self._sequence = 0

    @staticmethod
    def _key(value: Any, limit: int, label: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise SurfaceSessionError(f"{label} 不能为空")
        text = value.strip()
        if len(text) > limit:
            text = text[:limit]
        if any(ord(char) < 0x20 for char in text):
            raise SurfaceSessionError(f"{label} 不允许包含控制字符")
        return text

    @staticmethod
    def _public(row: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in row.items() if not str(key).startswith("_")}

    def _prune_locked(self, now: float) -> None:
        expired = [
            instance_id for instance_id, row in self._instances.items()
            if now - float(row.get("last_seen_at", now)) > SURFACE_INSTANCE_IDLE_SECONDS
        ]
        for instance_id in expired:
            self._instances.pop(instance_id, None)

    def open(
        self,
        *,
        plugin: str,
        surface_id: str,
        session_id: str,
        tool_call_id: str = "",
        resource_uri: str = "",
    ) -> dict[str, Any]:
        plugin_name = self._key(plugin, MAX_PLUGIN_ID, "plugin")
        surface_key = self._key(surface_id, MAX_SURFACE_ID, "surface_id")
        session_key = self._key(session_id, MAX_SESSION_ID, "session_id")
        tool_key = self._key(tool_call_id, MAX_TOOL_CALL_ID, "tool_call_id") if tool_call_id else ""
        uri = _valid_tool_result_resource_uri(resource_uri)
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            if tool_key:
                for row in self._instances.values():
                    if (
                        row["session_id"] == session_key
                        and row["plugin"] == plugin_name
                        and row["surface_id"] == surface_key
                        and row["tool_call_id"] == tool_key
                    ):
                        row["last_seen_at"] = now
                        if uri:
                            row["resource_uri"] = uri
                        return {**self._public(row), "reused": True}
            sessions = {row["session_id"] for row in self._instances.values()}
            if session_key not in sessions and len(sessions) >= MAX_SURFACE_SESSIONS:
                raise SurfaceInstanceLimitError("同时活跃的会话页面数量达到上限")
            session_instances = [
                row for row in self._instances.values() if row["session_id"] == session_key
            ]
            if len(session_instances) >= MAX_INSTANCES_PER_SESSION:
                raise SurfaceInstanceLimitError("本会话打开的插件页面实例达到上限")
            surface_instances = [
                row for row in session_instances
                if row["plugin"] == plugin_name and row["surface_id"] == surface_key
            ]
            if len(surface_instances) >= MAX_INSTANCES_PER_SURFACE:
                raise SurfaceInstanceLimitError("同一插件页面在本会话的实例达到上限")
            instance_id = f"psi_{uuid.uuid4().hex}"
            self._sequence += 1
            row = {
                "instance_id": instance_id,
                "plugin": plugin_name,
                "surface_id": surface_key,
                "session_id": session_key,
                "tool_call_id": tool_key,
                "resource_uri": uri,
                "state_key": f"{plugin_name}/{surface_key}/{instance_id}",
                "created_at": now,
                "last_seen_at": now,
                "_sequence": self._sequence,
            }
            self._instances[instance_id] = row
            return {**self._public(row), "reused": False}

    def list(self, session_id: str) -> list[dict[str, Any]]:
        session_key = self._key(session_id, MAX_SESSION_ID, "session_id")
        with self._lock:
            self._prune_locked(self._clock())
            ordered = sorted(
                (
                    (int(row.get("_sequence") or 0), self._public(row))
                    for row in self._instances.values()
                    if row["session_id"] == session_key
                ),
                key=lambda item: (item[0], item[1]["instance_id"]),
            )
        return [row for _sequence, row in ordered]

    def touch(self, instance_id: str, session_id: str) -> dict[str, Any]:
        id_key = self._key(instance_id, 64, "instance_id")
        session_key = self._key(session_id, MAX_SESSION_ID, "session_id")
        with self._lock:
            row = self._instances.get(id_key)
            if row is None or row["session_id"] != session_key:
                raise SurfaceSessionError("插件页面实例不存在或不属于此会话")
            row["last_seen_at"] = self._clock()
            return self._public(row)

    def close(self, instance_id: str, session_id: str) -> bool:
        id_key = self._key(instance_id, 64, "instance_id")
        session_key = self._key(session_id, MAX_SESSION_ID, "session_id")
        with self._lock:
            row = self._instances.get(id_key)
            if row is None or row["session_id"] != session_key:
                return False
            self._instances.pop(id_key, None)
            return True

    def close_session(self, session_id: str) -> int:
        session_key = self._key(session_id, MAX_SESSION_ID, "session_id")
        with self._lock:
            doomed = [
                instance_id for instance_id, row in self._instances.items()
                if row["session_id"] == session_key
            ]
            for instance_id in doomed:
                self._instances.pop(instance_id, None)
            return len(doomed)

    def reset(self) -> None:
        with self._lock:
            self._instances.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._instances)


__all__ = [
    "MAX_INSTANCES_PER_SESSION",
    "MAX_INSTANCES_PER_SURFACE",
    "MAX_RESOURCE_URI",
    "MAX_SURFACE_HTML_BYTES",
    "MAX_SURFACE_SESSIONS",
    "SURFACE_INSTANCE_IDLE_SECONDS",
    "SurfaceError",
    "SurfaceInstanceLimitError",
    "SurfaceNotFoundError",
    "SurfaceOutsideRootError",
    "SurfaceSessionError",
    "SurfaceSessionRegistry",
    "SurfaceTooLargeError",
    "extract_tool_result_ui_meta",
    "load_manifest",
    "match_surface_for_ui_meta",
    "parse_ui_surfaces",
    "read_surface_html",
    "resolve_entry",
    "surface_status",
]

