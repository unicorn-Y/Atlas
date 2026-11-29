"""Content-level, bidirectional extension sync between Atlas devices.

The older ``/api/settings/sync/*`` endpoints move a *metadata inventory*: item
names, versions and switches. That is enough to compare two devices but cannot
reconstruct a skill, command, agent, plugin, MCP server or hook on the other
side. This module implements the content plane:

``collect``
    Read the portable content of every extension category from one Atlas data
    root. Files are text-only and bounded; credential values, plugin config
    values and MCP environment/header *values* never enter a package (their
    key names do, so the receiving device knows what to configure locally).

``preview``
    Compare an incoming package with the local content and preselect one
    resolution per item: ``new`` items import, identical items skip, divergent
    items become conflicts with an explicit ``merge`` or ``keep-local``
    preselection. Nothing is applied by preview.

``apply``
    Apply only the resolved items. Losing content is impossible by accident:
    every divergent item defaults to keeping the local copy, and ``merge``
    only appends missing paragraphs/files. ``use-remote`` is an explicit
    destructive choice and replaces the item.

The package format is ``atlas-extension-sync`` version 1. It contains no
machine-specific paths and is deterministic (sorted file maps, canonical JSON),
so the same content always yields the same ``package_hash`` and two devices can
verify they received intact bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FORMAT = "atlas-extension-sync"
VERSION = 1

#: Categories that carry file/body content. Credential and endpoint metadata
#: stay in the metadata inventory: a content package must never move secrets.
CONTENT_CATEGORIES = (
    "skills",
    "plugins",
    "custom_commands",
    "mcp_servers",
    "hooks",
    "subagents",
    "preferences",
)
#: Categories whose divergent content can be merged without losing either side.
MERGEABLE_CATEGORIES = frozenset(
    {
        "skills",
        "plugins",
        "custom_commands",
        "subagents",
    }
)
#: Categories whose conflict preselection keeps the local copy: applying a
#: remote hook or MCP server would execute/connect something the user has not
#: reviewed on this device.
_KEEP_LOCAL_PRESELECT = frozenset({"hooks", "mcp_servers", "preferences"})

MAX_ITEM_BYTES = 512 * 1024
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
MAX_FILES_PER_ITEM = 512
_TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",
        ".sh",
        ".ps1",
        ".bat",
        ".css",
        ".html",
        ".xml",
        ".csv",
        ".ini",
        ".cfg",
        ".conf",
        ".env.example",
        ".gitignore",
    }
)
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".venv",
        "venv",
        "dist",
        "build",
        ".cache",
        ".turbo",
    }
)
#: Local secret/state files are never package content, whatever their suffix.
_SKIP_FILES = frozenset(
    {
        ".env",
        "credentials.json",
        "secrets.json",
        "auth.json",
        "tokens.json",
        "state.json",
        "user-settings.json",
        "cookies.json",
    }
)


class ExtensionSyncError(ValueError):
    """A package or resolution set that cannot be applied safely."""


# ---------------------------------------------------------------------------
# Deterministic hashing and bounded file reads
# ---------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_digest(content: Any) -> str:
    return hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def package_hash(package: Mapping[str, Any]) -> str:
    """Hash the package body without its own hash/export timestamp."""
    body = {key: package.get(key) for key in ("format", "version", "categories")}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _text_file(path: Path) -> str | None:
    """Return UTF-8 text for a regular, non-symlinked file within the size cap."""
    if path.is_symlink() or not path.is_file():
        return None
    if path.name.lower() in _SKIP_FILES or path.name.lower().startswith(".env."):
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > MAX_ITEM_BYTES:
        return None
    if path.suffix.lower() not in _TEXT_SUFFIXES and path.name not in {
        ".gitignore",
        "LICENSE",
        "README",
    }:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        # Normalize CRLF so the same content hashes identically on every OS.
        return data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        return None


def _collect_files(base: Path) -> dict[str, str]:
    """Collect text files under *base*, keyed by POSIX relative path."""
    if not base.is_dir():
        return {}
    files: dict[str, str] = {}
    total = 0
    for path in sorted(base.rglob("*"), key=lambda item: item.as_posix().casefold()):
        if any(part in _SKIP_DIRS for part in path.relative_to(base).parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        text = _text_file(path)
        if text is None:
            continue
        relative = path.relative_to(base).as_posix()
        if len(files) >= MAX_FILES_PER_ITEM:
            raise ExtensionSyncError(f"同步项文件数量超过上限（{MAX_FILES_PER_ITEM}）：{base}")
        total += len(text.encode("utf-8"))
        if total > MAX_ITEM_BYTES:
            raise ExtensionSyncError(f"同步项内容超过 {MAX_ITEM_BYTES // 1024} KiB：{base}")
        files[relative] = text
    return files


def _frontmatter_version(text: str, default: str = "1") -> str:
    match = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.DOTALL)
    if not match:
        return default
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        if key.strip().lower() == "version" and value.strip():
            return value.strip().strip("\"'")
    return default


def _merge_text(local: str, remote: str) -> str:
    """Append remote paragraphs missing locally; never reorder or delete local text."""
    local_blocks = [block.strip() for block in re.split(r"\n[ \t]*\n", local) if block.strip()]
    remote_blocks = [block.strip() for block in re.split(r"\n[ \t]*\n", remote) if block.strip()]
    have = set(local_blocks)
    missing = [block for block in remote_blocks if block not in have]
    if not missing:
        return local
    return local.rstrip("\n") + "\n\n" + "\n\n".join(missing) + "\n"


# ---------------------------------------------------------------------------
# Local content collection
# ---------------------------------------------------------------------------


def _root_and_data(atlas_home: Path | None, data_root: Path | None) -> tuple[Path, Path]:
    if data_root is not None:
        data = Path(data_root).expanduser()
        root = Path(atlas_home).expanduser() if atlas_home else data.parent
        return root, data
    if atlas_home is not None:
        root = Path(atlas_home).expanduser()
        return root, root / "data"
    from atlas.config import DATA_ROOT

    root = Path(DATA_ROOT)
    return root, root / "data"


def _item(category: str, item_id: str, version: str, content: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "version": str(version or "1"),
        "digest": content_digest(content),
        "content": content,
    }


def _collect_skills(root: Path) -> list[dict[str, Any]]:
    skills_root = root / "skills"
    items: list[dict[str, Any]] = []
    if not skills_root.is_dir():
        return items
    for skill_md in sorted(
        skills_root.rglob("SKILL.md"), key=lambda item: item.as_posix().casefold()
    ):
        if skill_md.is_symlink():
            continue
        directory = skill_md.parent
        relative = directory.relative_to(skills_root)
        if any(part in _SKIP_DIRS for part in relative.parts):
            continue
        files = _collect_files(directory)
        if "SKILL.md" not in files:
            continue
        version = _frontmatter_version(files["SKILL.md"], str(files.get("version", "1")))
        items.append(
            _item(
                "skills",
                relative.as_posix(),
                version,
                {"files": files, "digest": content_digest(files)},
            )
        )
    return items


def _collect_plugins(plugin_runtime: Any) -> list[dict[str, Any]]:
    if plugin_runtime is None or not hasattr(plugin_runtime, "discover"):
        return []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        rows = plugin_runtime.discover()
    except (OSError, RuntimeError, TypeError, AttributeError):
        return []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        root_path = Path(str(row.get("path") or ""))
        files = _collect_files(root_path) if root_path.is_dir() else {}
        content = {
            "files": files,
            "enabled": bool(row.get("enabled", True)),
            "source": str(row.get("source") or ""),
            "digest": content_digest(files),
        }
        items.append(_item("plugins", name, str(row.get("version") or "1"), content))
    return items


def _collect_commands(data: Path) -> list[dict[str, Any]]:
    from atlas.runtime.commands import _frontmatter

    items: list[dict[str, Any]] = []
    commands_root = data / "commands"
    if not commands_root.is_dir():
        return items
    for path in sorted(commands_root.rglob("*.md"), key=lambda item: item.as_posix().casefold()):
        if path.is_symlink() or not path.is_file():
            continue
        text = _text_file(path)
        if text is None:
            continue
        try:
            metadata, body = _frontmatter(text)
        except (ValueError, TypeError):
            metadata, body = {}, text
        safe_metadata = {
            key: metadata[key]
            for key in (
                "description",
                "argument-hint",
                "arguments",
                "allowed-tools",
                "disallowed-tools",
                "model",
                "mode",
                "user-invocable",
                "disable-model-invocation",
            )
            if key in metadata
        }
        relative = path.relative_to(commands_root).with_suffix("").as_posix()
        version = str(metadata.get("version") or "1")
        items.append(
            _item(
                "custom_commands",
                relative,
                version,
                {"metadata": safe_metadata, "body": body, "digest": content_digest(text)},
            )
        )
    return items


def _collect_subagents(data: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    agents_root = data / "agents"
    if not agents_root.is_dir():
        return items
    for path in sorted(agents_root.rglob("*.md"), key=lambda item: item.as_posix().casefold()):
        if path.is_symlink() or not path.is_file():
            continue
        text = _text_file(path)
        if text is None:
            continue
        relative = path.relative_to(agents_root).with_suffix("").as_posix()
        items.append(
            _item(
                "subagents",
                relative,
                _frontmatter_version(text),
                {"markdown": text, "digest": content_digest(text)},
            )
        )
    return items


def _collect_mcp(root: Path) -> list[dict[str, Any]]:
    config = root / "config" / "atlas.toml"
    try:
        with config.open("rb") as stream:
            parsed = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = (parsed.get("tools") or {}).get("servers") or {}
    if not isinstance(servers, dict):
        return []
    items: list[dict[str, Any]] = []
    for name, raw in sorted(servers.items()):
        if not isinstance(raw, dict):
            continue
        transport = str(raw.get("transport") or ("http" if raw.get("url") else "stdio"))
        env = raw.get("env") if isinstance(raw.get("env"), dict) else {}
        headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
        content = {
            "transport": transport,
            "command": str(raw.get("command") or ""),
            "args": [str(arg) for arg in (raw.get("args") or [])],
            "url": str(raw.get("url") or ""),
            "enabled": bool(raw.get("enabled", True)),
            "alwaysLoad": bool(raw.get("always_load", raw.get("alwaysLoad", False))),
            "envKeys": sorted(str(key) for key in env),
            "headerKeys": sorted(str(key) for key in headers),
        }
        content["digest"] = content_digest(content)
        items.append(_item("mcp_servers", str(name), str(raw.get("version") or "1"), content))
    return items


def _collect_hooks(data: Path) -> list[dict[str, Any]]:
    from atlas.runtime.hooks import HookStore

    try:
        rows = HookStore(data / "hooks.toml").list()
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return []
    items: list[dict[str, Any]] = []
    for row in rows:
        hook_id = str(row.get("id") or "").strip()
        command = str(row.get("command") or "")
        if not hook_id or not command:
            continue
        # The enable switch is device-local execution policy and stays in the
        # metadata inventory; content carries what the hook *does*, not whether
        # this machine runs it.
        content = {
            "event": str(row.get("event") or ""),
            "command": command,
            "timeout_s": max(1, min(300, int(row.get("timeout_s", 30) or 30))),
        }
        content["digest"] = content_digest(content)
        items.append(_item("hooks", hook_id, "1", content))
    return items


def collect_content(
    *,
    atlas_home: Path | None = None,
    data_root: Path | None = None,
    plugin_runtime: Any = None,
    preferences: Mapping[str, Any] | None = None,
    categories: Iterable[str] = CONTENT_CATEGORIES,
) -> dict[str, list[dict[str, Any]]]:
    """Collect portable content for every requested category."""
    root, data = _root_and_data(atlas_home, data_root)
    wanted = tuple(dict.fromkeys(str(category) for category in categories))
    unknown = sorted(set(wanted) - set(CONTENT_CATEGORIES))
    if unknown:
        raise ExtensionSyncError(f"不支持的内容同步类别：{', '.join(unknown)}")
    result: dict[str, list[dict[str, Any]]] = {category: [] for category in wanted}
    for category in wanted:
        if category == "skills":
            result[category] = _collect_skills(root)
        elif category == "plugins":
            result[category] = _collect_plugins(plugin_runtime)
        elif category == "custom_commands":
            result[category] = _collect_commands(data)
        elif category == "subagents":
            result[category] = _collect_subagents(data)
        elif category == "mcp_servers":
            result[category] = _collect_mcp(root)
        elif category == "hooks":
            result[category] = _collect_hooks(data)
        elif category == "preferences":
            result[category] = [
                _item("preferences", key, "1", {"value": value})
                for key, value in sorted((preferences or {}).items())
            ]
    result = {
        category: sorted(rows, key=lambda row: row["id"]) for category, rows in result.items()
    }
    encoded = _canonical(result).encode("utf-8")
    if len(encoded) > MAX_PACKAGE_BYTES:
        raise ExtensionSyncError(f"同步内容超过 {MAX_PACKAGE_BYTES // (1024 * 1024)} MiB")
    return result


def build_package(
    *,
    atlas_home: Path | None = None,
    data_root: Path | None = None,
    plugin_runtime: Any = None,
    preferences: Mapping[str, Any] | None = None,
    categories: Iterable[str] = CONTENT_CATEGORIES,
    item_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build a content package. ``item_ids`` uses ``category:id`` keys."""
    content = collect_content(
        atlas_home=atlas_home,
        data_root=data_root,
        plugin_runtime=plugin_runtime,
        preferences=preferences,
        categories=categories,
    )
    if item_ids is not None:
        wanted = set(str(item) for item in item_ids)
        content = {
            category: [row for row in rows if f"{category}:{row['id']}" in wanted]
            for category, rows in content.items()
        }
    package = {
        "format": FORMAT,
        "version": VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "categories": content,
    }
    package["package_hash"] = package_hash(package)
    return package


# ---------------------------------------------------------------------------
# Preview / conflict resolution
# ---------------------------------------------------------------------------


def _local_index(
    local: Mapping[str, list[dict[str, Any]]],
) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (category, str(row.get("id"))): row
        for category, rows in local.items()
        for row in rows
        if isinstance(row, dict)
    }


def validate_package(package: Any) -> dict[str, Any]:
    if not isinstance(package, dict):
        raise ExtensionSyncError("同步包必须是 JSON 对象")
    if package.get("format") != FORMAT or package.get("version") != VERSION:
        raise ExtensionSyncError("不支持的同步包格式或版本")
    categories = package.get("categories")
    if not isinstance(categories, dict):
        raise ExtensionSyncError("同步包缺少 categories")
    unknown = sorted(set(categories) - set(CONTENT_CATEGORIES))
    if unknown:
        raise ExtensionSyncError(f"同步包包含不支持的类别：{', '.join(unknown)}")
    encoded = _canonical(package).encode("utf-8")
    if len(encoded) > MAX_PACKAGE_BYTES:
        raise ExtensionSyncError(f"同步包超过 {MAX_PACKAGE_BYTES // (1024 * 1024)} MiB")
    for category, rows in categories.items():
        if not isinstance(rows, list):
            raise ExtensionSyncError(f"类别 {category} 必须是数组")
        for row in rows:
            if not isinstance(row, dict):
                raise ExtensionSyncError(f"类别 {category} 包含非对象条目")
            if not isinstance(row.get("id"), str) or not row["id"]:
                raise ExtensionSyncError(f"类别 {category} 的条目缺少 id")
            if (
                not isinstance(row.get("content"), (dict, list, str, int, float, bool))
                and row.get("content") is not None
            ):
                raise ExtensionSyncError(f"类别 {category} 的条目内容无效")
    expected = package.get("package_hash")
    if expected is not None and str(expected) != package_hash(package):
        raise ExtensionSyncError("同步包校验失败：内容与 package_hash 不一致")
    return package


def _resolution_digest(
    package_digest: str, local_digest: str, rows: Iterable[Mapping[str, Any]]
) -> str:
    """Bind a confirmation to the package, the local content and every choice."""
    return hashlib.sha256(
        _canonical(
            {
                "package": package_digest,
                "local": local_digest,
                "resolutions": [
                    {"key": row["key"], "resolution": row["resolution"]}
                    for row in sorted(rows, key=lambda item: str(item["key"]))
                ],
            }
        ).encode("utf-8")
    ).hexdigest()


def _preselect(
    category: str, local: dict[str, Any] | None, remote: dict[str, Any]
) -> tuple[str, str]:
    if local is None:
        return "new", "use-remote"
    if str(local.get("digest")) == str(remote.get("digest")):
        return "same", "keep-local"
    if category in _KEEP_LOCAL_PRESELECT:
        return "conflict", "keep-local"
    if category in MERGEABLE_CATEGORIES:
        return "conflict", "merge"
    return "conflict", "keep-local"


def preview_package(
    package: Mapping[str, Any],
    *,
    atlas_home: Path | None = None,
    data_root: Path | None = None,
    plugin_runtime: Any = None,
    preferences: Mapping[str, Any] | None = None,
    resolutions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compare a package with local content and preselect a resolution per item.

    ``resolutions`` (``category:id`` -> ``use-remote|merge|keep-local``) overrides
    the preselection. Invalid resolutions are refused instead of ignored.
    """
    root = atlas_home
    validated = validate_package(package)
    categories = validated["categories"]
    local = collect_content(
        atlas_home=root,
        data_root=data_root,
        plugin_runtime=plugin_runtime,
        preferences=preferences,
        categories=categories.keys(),
    )
    local_index = _local_index(local)
    chosen = {str(key): str(value) for key, value in (resolutions or {}).items()}
    rows: list[dict[str, Any]] = []
    for category, remote_rows in categories.items():
        for remote in remote_rows:
            key = f"{category}:{remote['id']}"
            current = local_index.get((category, str(remote["id"])))
            status, default_resolution = _preselect(category, current, remote)
            resolution = chosen.get(key, default_resolution)
            if resolution not in {"use-remote", "merge", "keep-local"}:
                raise ExtensionSyncError(f"无效的冲突处理方式：{key}={resolution}")
            if resolution == "merge" and category not in MERGEABLE_CATEGORIES:
                raise ExtensionSyncError(f"类别 {category} 不支持合并：{key}")
            if status == "same":
                resolution = "keep-local"
            rows.append(
                {
                    "key": key,
                    "category": category,
                    "id": remote["id"],
                    "version": remote.get("version", "1"),
                    "localVersion": current.get("version") if current else None,
                    "remoteDigest": remote.get("digest"),
                    "localDigest": current.get("digest") if current else None,
                    "status": status,
                    "conflict": status == "conflict",
                    "preselect": default_resolution,
                    "resolution": resolution,
                    "mergeable": category in MERGEABLE_CATEGORIES,
                    "executable": category in {"hooks", "plugins"},
                }
            )
    rows.sort(key=lambda row: (row["category"], row["id"]))
    local_digest = content_digest(local)
    return {
        "format": FORMAT,
        "version": VERSION,
        "package_hash": validated["package_hash"],
        "local_digest": local_digest,
        "preview_hash": _resolution_digest(validated["package_hash"], local_digest, rows),
        "items": rows,
        "counts": {
            "new": sum(1 for row in rows if row["status"] == "new"),
            "same": sum(1 for row in rows if row["status"] == "same"),
            "conflict": sum(1 for row in rows if row["status"] == "conflict"),
            "applying": sum(1 for row in rows if row["resolution"] != "keep-local"),
        },
    }


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _safe_target(base: Path, relative: str) -> Path:
    raw = str(relative or "").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ExtensionSyncError(f"同步项路径无效：{relative!r}")
    pure = Path(*[part for part in raw.split("/") if part not in {"", "."}])
    if any(part == ".." for part in pure.parts):
        raise ExtensionSyncError(f"同步项路径不能向上穿越：{relative!r}")
    target = (base / pure).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError as exc:
        raise ExtensionSyncError(f"同步项路径越出目标目录：{relative!r}") from exc
    return target


def _write_text(target: Path, text: str) -> None:
    if target.is_symlink():
        raise ExtensionSyncError(f"目标文件是符号链接，已拒绝写入：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".sync-tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(target)


def _apply_file_set(base: Path, item_id: str, content: Mapping[str, Any], resolution: str) -> str:
    files = content.get("files")
    if not isinstance(files, dict) or not files:
        return "skipped"
    target_base = _safe_target(base, item_id)
    outcome = "merged" if resolution == "merge" else "applied"
    existing: set[str] = set()
    for relative, text in sorted(files.items()):
        if not isinstance(text, str):
            raise ExtensionSyncError(f"同步项文件内容不是文本：{item_id}/{relative}")
        target = _safe_target(target_base, str(relative))
        if target.is_file():
            current = target.read_text(encoding="utf-8", errors="replace")
            if current == text:
                existing.add(relative)
                continue
            if resolution == "merge" and target.suffix.lower() in {".md", ".markdown"}:
                merged = _merge_text(current, text)
                _write_text(target, merged)
                outcome = "merged"
            elif resolution == "merge":
                # Binary-like or code files cannot be paragraph-merged.
                outcome = "conflict-left" if outcome != "merged" else outcome
            else:
                _write_text(target, text)
        else:
            _write_text(target, text)
        existing.add(relative)
    if resolution == "use-remote" and target_base.is_dir():
        for path in sorted(target_base.rglob("*"), key=lambda item: item.as_posix(), reverse=True):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(target_base).as_posix()
            if relative not in files and path.suffix.lower() in _TEXT_SUFFIXES:
                path.unlink()
    return outcome


def _apply_single_file(
    base: Path, item_id: str, text: str, resolution: str, *, suffix: str = ".md"
) -> str:
    target = _safe_target(base, f"{item_id}{suffix}")
    if not target.is_file():
        _write_text(target, text if text.endswith("\n") else text + "\n")
        return "applied"
    current = target.read_text(encoding="utf-8", errors="replace")
    if current == text:
        return "skipped"
    if resolution == "merge":
        _write_text(target, _merge_text(current, text))
        return "merged"
    _write_text(target, text if text.endswith("\n") else text + "\n")
    return "applied"


def _render_command_text(content: Mapping[str, Any]) -> str:
    metadata = content.get("metadata")
    body = str(content.get("body") or "")
    if not isinstance(metadata, dict) or not metadata:
        return body
    import yaml

    frontmatter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=True).strip()
    return f"---\n{frontmatter}\n---\n{body}"


def _apply_mcp(root: Path, name: str, content: Mapping[str, Any], resolution: str) -> str:
    from atlas.runtime.external_import import _remove_server_table, _server_block

    config_path = root / "config" / "atlas.toml"
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ExtensionSyncError("本机 atlas.toml 解析失败，未写入 MCP 服务器") from exc
    existing = (parsed.get("tools") or {}).get("servers") or {}
    local_env: dict[str, Any] = {}
    if isinstance(existing, dict) and name in existing:
        current = existing[name]
        if isinstance(current, dict) and isinstance(current.get("env"), dict):
            # Environment/header values are device-local credentials: syncing
            # the server must not wipe the values this device already holds.
            local_env = dict(current["env"])
        if resolution == "merge" and isinstance(current, dict):
            # Preserve this device's environment values and switches.
            merged = {
                "transport": content.get("transport") or current.get("transport") or "stdio",
                "url": content.get("url") or current.get("url") or "",
                "command": content.get("command") or current.get("command") or "",
                "args": content.get("args")
                if content.get("args") is not None
                else current.get("args") or [],
                "env": current.get("env") or {},
            }
            content = merged
        if _canonical(current) == _canonical(content):
            return "skipped"
        text = _remove_server_table(text, name)
    entry = {
        "transport": str(content.get("transport") or "stdio"),
        "url": str(content.get("url") or ""),
        "command": str(content.get("command") or ""),
        "args": [str(arg) for arg in (content.get("args") or [])],
        "env": local_env,
    }
    if entry["transport"] == "stdio" and not entry["command"]:
        raise ExtensionSyncError(f"MCP 服务器 {name} 缺少 command，未写入")
    if entry["transport"] != "stdio" and not entry["url"]:
        raise ExtensionSyncError(f"MCP 服务器 {name} 缺少 url，未写入")
    # Environment values never travel. A synced server whose local copy is new
    # still records the expected key names (empty value) so the device can show
    # what has to be configured instead of silently dropping them.
    for key in content.get("envKeys") or []:
        if isinstance(key, str) and key and key not in entry["env"]:
            entry["env"][key] = ""
    text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + _server_block(name, entry) + "\n"
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ExtensionSyncError(f"MCP 服务器 {name} 写入后 atlas.toml 校验失败") from exc
    config_path.parent.mkdir(parents=True, exist_ok=True)
    _write_text(config_path, text)
    return "applied"


def _apply_entry(
    category: str,
    item: Mapping[str, Any],
    resolution: str,
    *,
    root: Path,
    data: Path,
    preferences_apply: Callable[[dict[str, Any]], list[str]] | None,
) -> str:
    item_id = str(item["id"])
    content = item.get("content") or {}
    if category == "skills":
        if not isinstance(content, Mapping):
            raise ExtensionSyncError(f"技能内容无效：{item_id}")
        return _apply_file_set(root / "skills", item_id, content, resolution)
    if category == "plugins":
        if not isinstance(content, Mapping):
            raise ExtensionSyncError(f"插件内容无效：{item_id}")
        return _apply_file_set(data / "plugins", item_id, content, resolution)
    if category == "custom_commands":
        if not isinstance(content, Mapping):
            raise ExtensionSyncError(f"命令内容无效：{item_id}")
        return _apply_single_file(
            data / "commands", item_id, _render_command_text(content), resolution
        )
    if category == "subagents":
        if not isinstance(content, Mapping) or not isinstance(content.get("markdown"), str):
            raise ExtensionSyncError(f"子 Agent 内容无效：{item_id}")
        return _apply_single_file(data / "agents", item_id, content["markdown"], resolution)
    if category == "mcp_servers":
        if not isinstance(content, Mapping):
            raise ExtensionSyncError(f"MCP 内容无效：{item_id}")
        return _apply_mcp(root, item_id, content, resolution)
    if category == "hooks":
        from atlas.runtime.hooks import HookStore

        if not isinstance(content, Mapping) or not str(content.get("command") or ""):
            raise ExtensionSyncError(f"Hook 内容无效：{item_id}")
        store = HookStore(data / "hooks.toml")
        hooks = store.list()
        row = {
            "id": item_id,
            "event": str(content.get("event") or ""),
            "command": str(content.get("command") or ""),
            "timeout_s": max(1, min(300, int(content.get("timeout_s", 30) or 30))),
            # Imported hooks stay disabled until the user trusts them locally.
            "enabled": False,
        }
        if row["event"] not in HookStore.EVENTS:
            raise ExtensionSyncError(f"Hook 事件无效：{item_id}")
        existing = next((hook for hook in hooks if hook.get("id") == item_id), None)
        if existing is not None:
            if all(existing.get(key) == row[key] for key in ("event", "command", "timeout_s")):
                return "skipped"
            if resolution != "use-remote":
                return "conflict-left"
            hooks = [row if hook.get("id") == item_id else hook for hook in hooks]
            store.save(hooks)
            return "applied"
        hooks.append(row)
        store.save(hooks)
        return "applied"
    if category == "preferences":
        if preferences_apply is None:
            raise ExtensionSyncError("没有可用的偏好写入器")
        applied = preferences_apply({item_id: (content or {}).get("value")})
        return "applied" if applied else "skipped"
    raise ExtensionSyncError(f"未知内容同步类别：{category}")


def apply_package(
    package: Mapping[str, Any],
    *,
    resolutions: Mapping[str, str],
    atlas_home: Path | None = None,
    data_root: Path | None = None,
    plugin_runtime: Any = None,
    preferences: Mapping[str, Any] | None = None,
    preferences_apply: Callable[[dict[str, Any]], list[str]] | None = None,
    preview_hash: str | None = None,
) -> dict[str, Any]:
    """Apply resolved items. Every unresolved divergent item keeps its local copy.

    ``preview_hash`` (when supplied) must match a fresh preview of the same
    package against the current local content; a changed item or local edit
    refuses the apply instead of applying a stale confirmation.
    """
    validated = validate_package(package)
    root, data = _root_and_data(atlas_home, data_root)
    local = collect_content(
        atlas_home=root,
        data_root=data,
        plugin_runtime=plugin_runtime,
        preferences=preferences,
        categories=validated["categories"].keys(),
    )
    local_index = _local_index(local)
    chosen = {str(key): str(value) for key, value in resolutions.items()}
    final_rows: list[dict[str, Any]] = []
    for category, rows in validated["categories"].items():
        for item in rows:
            key = f"{category}:{item['id']}"
            status, default_resolution = _preselect(
                category, local_index.get((category, str(item["id"]))), item
            )
            final_rows.append(
                {
                    "key": key,
                    "resolution": chosen.get(key, default_resolution),
                }
            )
    if preview_hash is not None:
        expected = _resolution_digest(validated["package_hash"], content_digest(local), final_rows)
        if str(preview_hash) != expected:
            raise ExtensionSyncError("预览内容已变化，请重新预览后确认")
    applied: list[str] = []
    merged: list[str] = []
    skipped: list[str] = []
    conflicts: list[str] = []
    for category, rows in validated["categories"].items():
        for item in rows:
            key = f"{category}:{item['id']}"
            current = local_index.get((category, str(item["id"])))
            status, default_resolution = _preselect(category, current, item)
            resolution = chosen.get(key, default_resolution)
            if resolution not in {"use-remote", "merge", "keep-local"}:
                raise ExtensionSyncError(f"无效的冲突处理方式：{key}={resolution}")
            if resolution == "merge" and category not in MERGEABLE_CATEGORIES:
                raise ExtensionSyncError(f"类别 {category} 不支持合并：{key}")
            if status == "same":
                skipped.append(key)
                continue
            if resolution == "keep-local":
                (conflicts if status == "conflict" else skipped).append(key)
                continue
            outcome = _apply_entry(
                category,
                item,
                resolution,
                root=root,
                data=data,
                preferences_apply=preferences_apply,
            )
            if outcome == "merged":
                merged.append(key)
            elif outcome == "conflict-left":
                conflicts.append(key)
            elif outcome == "skipped":
                skipped.append(key)
            else:
                applied.append(key)
    return {
        "applied": applied,
        "merged": merged,
        "skipped": skipped,
        "conflicts": conflicts,
        "counts": {
            "applied": len(applied),
            "merged": len(merged),
            "skipped": len(skipped),
            "conflicts": len(conflicts),
        },
    }
