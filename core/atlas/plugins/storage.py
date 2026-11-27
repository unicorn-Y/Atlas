"""Per-plugin persistent data directories, isolated from the plugin install tree.

An installed plugin lives under ``<data root>/plugins/<name>/`` and is replaced
as a whole by install/update: the release ships a new directory, the old one is
renamed aside and deleted. Anything a plugin wants to keep — a database,
caches, user notes — must therefore live *outside* that directory, because the
next generation swap deletes every file the release did not ship. The
convention here is ``<data root>/plugin-data/<name>/`` (``atlas.config.DATA_ROOT``
by default), the same separation the reference implementation uses.

Rules enforced by this module:

* a plugin name is one plain path segment
  (``^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$``): no ``..``, no separator, not an
  absolute path, not a Windows reserved device name (``CON``/``NUL``/``COM1``…,
  case-insensitive and ignoring an extension), and not ending in a dot/space;
* the resolved data directory must stay directly inside the resolved root, so
  a symlink or junction planted at ``plugin-data/<name>`` cannot redirect a
  plugin's reads/writes somewhere else;
* a root that itself sits in a ``data/plugins`` install tree is refused: the
  install swap deletes that tree, so calling it durable storage would be a lie.

Secrets are deliberately *not* part of this convention; credential reads stay
in the existing Atlas credential surfaces.
"""

from __future__ import annotations

import os
import re
import stat
import hashlib
import json
import threading
from pathlib import Path

__all__ = [
    "PluginStorageError",
    "plugin_data_dir",
    "plugin_db_path",
    "plugin_storage_usage",
    "validate_plugin_name",
    "normalize_workspace_identity",
    "plugin_config_options",
    "preview_plugin_config_options",
    "write_plugin_config_options",
]

#: One directory segment. Deliberately stricter than "no separator": the name
#: also becomes a filename prefix for usage/generation records.
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)
_PATH_SEPARATORS = ("/", "\\")
_CONFIG_LOCK = threading.RLock()


class PluginStorageError(ValueError):
    """A plugin storage request that must be refused, with a user-readable reason."""


def validate_plugin_name(name: str) -> str:
    """Return *name* when it is a safe plugin data-directory segment.

    Refused: non-strings, empty names, anything outside the one-segment shape,
    ``..`` anywhere, Windows reserved device names (an extension does not help:
    ``CON.txt`` still names the console device on Windows), and a trailing dot
    or space (Windows silently strips both, so two names could alias one file).
    """
    if not isinstance(name, str):
        raise PluginStorageError("plugin name must be a string")
    if not _PLUGIN_NAME_RE.fullmatch(name):
        raise PluginStorageError(
            f"invalid plugin name for storage: {name!r}; expected one plain "
            "directory segment matching ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
        )
    if ".." in name:
        raise PluginStorageError(f"invalid plugin name for storage: {name!r}; '..' is refused")
    if name.endswith(".") or name != name.rstrip():
        raise PluginStorageError(
            f"invalid plugin name for storage: {name!r}; a trailing dot or space is refused"
        )
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise PluginStorageError(
            f"invalid plugin name for storage: {name!r}; it is a Windows reserved device name"
        )
    return name


def normalize_workspace_identity(workspace: str | Path) -> str:
    """Canonicalize a workspace path for stable, private per-workspace keys."""
    if not isinstance(workspace, (str, Path)) or not str(workspace).strip():
        raise PluginStorageError("workspace must be a non-empty path")
    raw = str(workspace).strip()
    # normcase is case-insensitive on Windows and stable on POSIX. resolve
    # normalizes dot segments without requiring the workspace to exist.
    try:
        return os.path.normcase(str(Path(raw).expanduser().resolve(strict=False)))
    except (OSError, RuntimeError, ValueError) as exc:
        raise PluginStorageError("workspace path is invalid") from exc


def _config_path(name: str, scope: str, workspace: str | Path | None) -> Path:
    name = validate_plugin_name(name)
    if scope not in {"user", "workspace"}:
        raise PluginStorageError("scope must be 'user' or 'workspace'")
    if scope == "workspace":
        if workspace is None:
            raise PluginStorageError("workspace is required for workspace-scoped plugin options")
        identity = normalize_workspace_identity(workspace)
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        directory = _default_data_root().parent / "plugin-private-config" / "workspace" / key
    else:
        directory = _default_data_root().parent / "plugin-private-config" / "user"
    # Plugin names are validated path segments; workspace paths are represented
    # only by a digest and never appear in a filename or response.
    return directory / f"{name}.json"


def _read_options(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginStorageError(f"could not read private plugin options: {type(exc).__name__}") from exc
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise PluginStorageError("private plugin options file must contain an object")
    return value


def plugin_config_options(
    name: str, *, scope: str = "user", workspace: str | Path | None = None,
) -> dict[str, object]:
    """Read the private options object for one plugin and scope."""
    path = _config_path(name, scope, workspace)
    with _CONFIG_LOCK:
        return _read_options(path)


def preview_plugin_config_options(
    name: str, *, scope: str = "user", workspace: str | Path | None = None,
    options: object = None, clear_option_keys: object = None,
) -> dict[str, object]:
    """Validate and preview an options patch without changing any file."""
    if options is None:
        options = {}
    if not isinstance(options, dict) or any(not isinstance(key, str) or not key for key in options):
        raise PluginStorageError("options must be an object with non-empty string keys")
    try:
        json.dumps(options, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PluginStorageError("options must contain JSON-compatible values") from exc
    if clear_option_keys is None:
        clear_option_keys = []
    if not isinstance(clear_option_keys, list) or any(not isinstance(key, str) or not key for key in clear_option_keys):
        raise PluginStorageError("clearOptionKeys must be a list of non-empty strings")
    path = _config_path(name, scope, workspace)
    with _CONFIG_LOCK:
        current = _read_options(path)
        updated = dict(current)
        for key in clear_option_keys:
            updated.pop(key, None)
        updated.update(options)
    workspace_key = None
    if scope == "workspace":
        identity = normalize_workspace_identity(workspace)
        workspace_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return {
        "name": name, "scope": scope, "workspaceKey": workspace_key,
        "options": updated, "changed": updated != current,
        "setOptionKeys": sorted(options), "clearedOptionKeys": sorted(set(clear_option_keys)),
        "dryRun": True,
    }


def write_plugin_config_options(
    name: str, *, scope: str = "user", workspace: str | Path | None = None,
    options: object = None, clear_option_keys: object = None,
) -> dict[str, object]:
    """Atomically persist a validated options patch in the private store."""
    preview = preview_plugin_config_options(
        name, scope=scope, workspace=workspace, options=options,
        clear_option_keys=clear_option_keys,
    )
    if not preview["changed"]:
        return {**preview, "dryRun": False}
    path = _config_path(name, scope, workspace)
    payload = json.dumps(preview["options"], ensure_ascii=False, indent=2, allow_nan=False)
    with _CONFIG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        try:
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return {**preview, "dryRun": False}
def _default_data_root() -> Path:
    """The live ``<data root>/plugin-data``; resolved on every call, never cached."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "plugin-data"


def _looks_like_install_tree(base: Path) -> bool:
    """True when *base* is (inside) a conventional ``data/plugins`` install tree.

    Plugin installs rename and delete their target directory wholesale, so a
    data directory nested there would disappear on the next install/update.
    The check is deliberately literal: a root whose resolved parts contain the
    adjacent segments ``data`` then ``plugins`` is the install layout this
    repository uses, and calling it durable storage would be misleading.
    """
    lowered = [part.lower() for part in base.resolve().parts]
    return any(
        lowered[index] == "data" and lowered[index + 1] == "plugins"
        for index in range(len(lowered) - 1)
    )


def plugin_data_dir(
    name: str, *, root: Path | None = None, create: bool = True,
) -> Path:
    """Return the resolved ``<root>/<name>`` data directory for one plugin.

    ``root`` defaults to ``atlas.config.DATA_ROOT / "plugin-data"``. The result
    is resolved and asserted to be a direct child of the resolved root: a
    symlink or junction at that name resolves outside and is refused instead of
    silently becoming the plugin's storage. ``create=True`` (default) makes the
    directory exist.
    """
    name = validate_plugin_name(name)
    base = Path(root) if root is not None else _default_data_root()
    if _looks_like_install_tree(base):
        raise PluginStorageError(
            f"plugin data root {str(base)!r} sits in a data/plugins install tree; "
            "installed plugins are replaced wholesale, so persistent data must live elsewhere"
        )
    base_resolved = base.resolve()
    target = (base_resolved / name).resolve()
    if target.parent != base_resolved or not target.is_relative_to(base_resolved):
        raise PluginStorageError(
            f"plugin data directory for {name!r} escapes its root {str(base_resolved)!r}; "
            "refusing a symlink/junction redirection"
        )
    if target.name != name:
        raise PluginStorageError(
            f"plugin data directory for {name!r} resolves to {str(target)!r}"
        )
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def plugin_db_path(
    name: str, filename: str = "data.db", *, root: Path | None = None,
) -> Path:
    """Return ``<data dir>/<filename>`` for a plugin-owned database file.

    ``filename`` is a plain file name: a path, ``.``, ``..`` or an empty value
    is refused so a database name can never address something outside the
    plugin's own data directory.
    """
    if not isinstance(filename, str) or not filename:
        raise PluginStorageError("plugin db filename must be a non-empty string")
    if filename in {".", ".."}:
        raise PluginStorageError(f"invalid plugin db filename: {filename!r}")
    if any(separator in filename for separator in _PATH_SEPARATORS) or ":" in filename:
        raise PluginStorageError(f"invalid plugin db filename: {filename!r}")
    if Path(filename).name != filename:
        raise PluginStorageError(f"invalid plugin db filename: {filename!r}")
    directory = plugin_data_dir(name, root=root, create=False)
    return directory / filename


def _regular_file_size(path: Path) -> int | None:
    """lstat size for a regular, non-symlink file; ``None`` when absent/other."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def plugin_storage_usage(name: str, *, root: Path | None = None) -> dict:
    """Report the plugin's data-directory footprint without following links.

    ``{"path", "files", "bytes", "exists"}``; only regular files count, so a
    symlink planted inside the directory cannot inflate the number with bytes
    that belong elsewhere. A missing directory reports zeros, not an error.
    """
    directory = plugin_data_dir(name, root=root, create=False)
    files = 0
    total = 0
    exists = directory.is_dir()
    if exists:
        for directory_path, directory_names, file_names in os.walk(
            directory, followlinks=False,
        ):
            current = Path(directory_path)
            directory_names[:] = [
                child for child in directory_names
                if not (current / child).is_symlink()
            ]
            for file_name in file_names:
                size = _regular_file_size(current / file_name)
                if size is None:
                    continue
                files += 1
                total += size
    return {
        "path": str(directory),
        "files": files,
        "bytes": total,
        "exists": exists,
    }
