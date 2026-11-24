"""Plugin patch layers: keep local edits across an install or upgrade.

The problem this solves
-----------------------
``PluginRuntime._copy_replace`` replaces an installed plugin directory wholesale.
That is correct for a deploy snapshot and catastrophic for a user who fixed one
line in a plugin's ``SKILL.md``: the next ``install``/upgrade silently deletes the
edit, and nothing tells them. ``reload`` re-reads from disk, so it cannot help —
the file is already gone.

The model: three copies, one truth per question
-----------------------------------------------
Every patched file has up to three versions on disk under ``<plugin>/patches/``::

    patches/files/<rel>       what the user wants        (the patch)
    patches/.originals/<rel>  what upstream shipped       (for revert)
    <plugin>/<rel>            what readers actually load  (materialised)

The shipped path is *materialised* — the patch is copied over it — rather than
resolved at read time. That is deliberate: every existing reader (skill registry,
command discovery, hook specs, MCP configs) keeps doing ``root / relative`` and
therefore needs no change at all. A read-time overlay would have required
touching each of them, and any one missed would make a patch look like it did
nothing.

``.originals`` is what makes ``revert`` real. Without it, "undo my edit" is
impossible once the file has been overwritten.

Upgrade behaviour
-----------------
:func:`carry_over` runs before ``_copy_replace`` swaps the directory. It copies
``patches/`` out, and :func:`reapply` runs after the new files land, re-copying
each patch over the freshly shipped version. An upgrade therefore keeps the
user's edits instead of asking them to redo the work. Overrides whose shipped
file no longer exists are reported, not dropped silently.

Security boundary
-----------------
A patch path arrives from an HTTP body, so it is untrusted: ``..`` escapes,
absolute paths, the ``.git`` internals and executables are all refused. A patch
layer that could rewrite ``.git/config`` or drop a ``.exe`` would be a
code-execution vector hiding inside a "text override" feature.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

PATCH_DIRNAME = "patches"
FILES_DIRNAME = "files"
ORIGINALS_DIRNAME = ".originals"
MANIFEST_NAME = "manifest.json"

#: Refused by suffix: the patch layer changes text, it does not deliver binaries.
_DENIED_SUFFIXES = {".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".ps1", ".scr", ".msi"}
#: Refused by name: repository internals and the manifest itself.
_DENIED_NAMES = {".git", ".gitignore", ".gitmodules", MANIFEST_NAME}


class PatchError(ValueError):
    """A patch request that must be refused, with a user-readable reason."""

    def __init__(self, message: str, *, code: str = "invalid_patch") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _patch_root(plugin_root: str | Path) -> Path:
    return Path(plugin_root) / PATCH_DIRNAME


def merge_config_layers(*layers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply ordered config rows; matching row ids replace in place, new ids insert.

    A row may set ``before`` or ``after`` to another row id to control insertion.
    ``op='delete'`` removes an existing row. Layers are applied in call order,
    which callers use as base, profile, bundle, then local patch.
    """
    rows: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    for layer in layers:
        if not isinstance(layer, list):
            raise ValueError("config layers must be lists")
        for raw in layer:
            if not isinstance(raw, dict):
                raise ValueError("config rows must be objects")
            row = dict(raw)
            row_id = row.get("row_id")
            if not isinstance(row_id, str) or not row_id.strip():
                raise ValueError("config rows require a non-empty row_id")
            row_id = row_id.strip()
            row["row_id"] = row_id
            old_index = positions.get(row_id)
            if row.get("op") == "delete":
                if old_index is not None:
                    rows.pop(old_index)
                    positions = {item["row_id"]: i for i, item in enumerate(rows)}
                continue
            row.pop("op", None)
            if old_index is not None:
                rows[old_index] = row
                continue
            anchor = row.pop("before", row.pop("after", None))
            relation = "before" if "before" in raw else "after"
            if anchor is None or anchor not in positions:
                rows.append(row)
            else:
                index = positions[anchor] + (1 if relation == "after" else 0)
                rows.insert(index, row)
                positions = {item["row_id"]: i for i, item in enumerate(rows)}
            positions[row_id] = rows.index(row)
    return rows


def dump_config_preview(config: dict[str, Any], layers: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """Return a non-writing preview and JSON dump of the effective ordered rows."""
    effective = merge_config_layers(*layers)
    return {
        "config": dict(config),
        "layers": len(layers),
        "effective": effective,
        "json": json.dumps({**config, "rows": effective}, ensure_ascii=False, indent=2),
    }


def _safe_relative(value: str) -> Path:
    """Reject absolute paths and ``..`` escapes before anything touches disk."""
    raw = str(value or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise PatchError(f"补丁路径必须相对于插件根目录：{value!r}")
    relative = Path(raw)
    if any(part == ".." for part in relative.parts):
        raise PatchError(f"补丁路径不能包含 '..'：{value!r}")
    if relative.parts[0] in _DENIED_NAMES or relative.name in _DENIED_NAMES:
        raise PatchError(f"{relative.name} 不能通过补丁层修改", code="denied_path")
    if relative.suffix.lower() in _DENIED_SUFFIXES:
        raise PatchError(
            f"补丁层只改文本，拒绝写入可执行文件 {relative.name}", code="denied_path",
        )
    if relative.parts[0] == PATCH_DIRNAME:
        raise PatchError("补丁路径不能指向补丁目录本身", code="denied_path")
    return relative


def _read_manifest(root: Path) -> dict[str, Any]:
    """The manifest, always carrying a ``patches`` mapping.

    A missing or corrupt manifest must not make the patch layer unusable: the
    files under ``patches/files/`` are the truth, and the manifest only annotates
    them. Callers therefore always get a dict they can index.
    """
    try:
        data = json.loads((_patch_root(root) / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("patches"), dict):
        data["patches"] = {}
    return data


def _write_manifest(root: Path, data: dict[str, Any]) -> None:
    directory = _patch_root(root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / MANIFEST_NAME).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8",
    )


def _original_path(root: Path, key: Path) -> Path:
    return _patch_root(root) / ORIGINALS_DIRNAME / key


def _patch_file(root: Path, key: Path) -> Path:
    return _patch_root(root) / FILES_DIRNAME / key


def _materialise(root: Path, key: Path) -> None:
    """Copy the patch over the shipped path so ordinary readers see it."""
    source = _patch_file(root, key)
    if not source.is_file():
        return
    target = root / key
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def list_patches(plugin_root: str | Path) -> dict[str, Any]:
    """Every override on this plugin, with what it shadows.

    ``added`` marks an override for a path the plugin never shipped. It is
    derived from ``original_saved`` rather than from the shipped file's existence,
    because materialisation writes the patch over that path — asking "does
    ``root/key`` exist" after applying a patch always answers yes and says nothing.
    """
    root = Path(plugin_root)
    manifest = _read_manifest(root)
    records = manifest.get("patches", {})
    files = _patch_root(root) / FILES_DIRNAME
    entries: list[dict[str, Any]] = []
    if files.is_dir():
        for path in sorted(files.rglob("*")):
            if not path.is_file():
                continue
            key = path.relative_to(files)
            record = records.get(key.as_posix(), {})
            original_saved = _original_path(root, key).is_file()
            entries.append({
                "path": key.as_posix(),
                "bytes": path.stat().st_size,
                "original_saved": original_saved,
                "added": not original_saved,
                "note": record.get("note", "") if isinstance(record, dict) else "",
                "row_id": record.get("row_id") if isinstance(record, dict) else None,
                "order": (
                    record.get("order", 0)
                    if isinstance(record, dict)
                    and isinstance(record.get("order", 0), int)
                    and not isinstance(record.get("order", 0), bool)
                    else 0
                ),
                "modified": int(path.stat().st_mtime),
            })
    entries.sort(key=lambda item: (int(item.get("order") or 0), item["path"]))
    return {"plugin_root": str(root), "patches": entries, "count": len(entries)}


def effective_text(plugin_root: str | Path, relative: str) -> str:
    """The content a reader should see, patch included."""
    root = Path(plugin_root)
    key = _safe_relative(relative)
    patch = _patch_file(root, key)
    if patch.is_file():
        return patch.read_text(encoding="utf-8", errors="replace")
    return (root / key).read_text(encoding="utf-8", errors="replace")


def write(
    plugin_root: str | Path,
    relative: str,
    content: str,
    *,
    note: str = "",
    row_id: str | None = None,
    order: int | None = None,
) -> dict[str, Any]:
    """Record a local edit as a patch, keeping the shipped original for revert.

    Refuses a patch identical to what is already effective: an override that
    changes nothing is not an edit, and leaving one behind means the next
    upstream change to that file silently never arrives.
    """
    root = Path(plugin_root)
    key = _safe_relative(relative)
    if row_id is not None and (not isinstance(row_id, str) or not row_id.strip()):
        raise PatchError("补丁 row_id 必须是非空字符串")
    if order is not None and (not isinstance(order, int) or isinstance(order, bool)):
        raise PatchError("补丁 order 必须是整数")
    manifest = _read_manifest(root)
    if row_id is not None:
        previous = next((path for path, record in manifest["patches"].items()
                         if isinstance(record, dict) and record.get("row_id") == row_id
                         and path != key.as_posix()), None)
        if previous is not None:
            # A stable row identity moves as a unit; restore its former target
            # before materialising the replacement at the new path.
            revert(root, previous)
            manifest = _read_manifest(root)
    shipped = root / key
    patch = _patch_file(root, key)
    original = _original_path(root, key)

    baseline = patch if patch.is_file() else shipped
    if baseline.is_file():
        try:
            if baseline.read_text(encoding="utf-8", errors="replace") == content:
                raise PatchError(
                    f"补丁内容与当前生效文件相同，未写入（{key.as_posix()}）",
                    code="redundant_patch",
                )
        except OSError:
            pass

    # Save the shipped file exactly once: on the second edit of the same file the
    # "original" is still the upstream version, not the user's first patch.
    if not original.exists() and shipped.is_file():
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(shipped, original)

    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(content, encoding="utf-8")
    _materialise(root, key)

    manifest["patches"][key.as_posix()] = {
        "note": note,
        "row_id": row_id,
        "order": order if order is not None else 0,
    }
    _write_manifest(root, manifest)
    return {"path": key.as_posix(), "bytes": patch.stat().st_size, "note": note,
            "row_id": row_id, "order": order if order is not None else 0}


def revert(plugin_root: str | Path, relative: str) -> dict[str, Any]:
    """Drop one override and put the shipped content back in place."""
    root = Path(plugin_root)
    key = _safe_relative(relative)
    patch = _patch_file(root, key)
    if not patch.is_file():
        raise PatchError(f"没有针对 {key.as_posix()} 的补丁", code="patch_not_found")

    original = _original_path(root, key)
    if original.is_file():
        target = root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
        original.unlink()
    patch.unlink()

    # Prune directories the patch created, stopping at the patch root.
    for parent in list(patch.parents):
        if parent == _patch_root(root) or _patch_root(root) not in parent.parents:
            break
        try:
            parent.rmdir()
        except OSError:
            break

    manifest = _read_manifest(root)
    manifest["patches"].pop(key.as_posix(), None)
    _write_manifest(root, manifest)
    return {"path": key.as_posix(), "reverted": True, "restored_from_original": original.exists() is False}


def revert_all(plugin_root: str | Path) -> dict[str, Any]:
    """Remove every override, restoring each shipped file first."""
    root = Path(plugin_root)
    listing = list_patches(root)
    restored: list[str] = []
    for entry in listing["patches"]:
        try:
            revert(root, entry["path"])
            restored.append(entry["path"])
        except PatchError:
            continue
    base = _patch_root(root)
    if base.is_dir():
        shutil.rmtree(base, ignore_errors=True)
    return {"plugin_root": str(root), "reverted": restored, "count": len(restored)}


def carry_over(previous_root: str | Path, new_root: str | Path) -> dict[str, Any]:
    """Preserve the patch layer across a directory replacement.

    Called with the old root *before* ``_copy_replace`` swaps the directory, so
    the patches can be re-applied to the new files afterwards. Returns the count
    so the install report can say "N edits kept" instead of failing silently.

    ``.originals`` is refreshed from the *new* release. Keeping the old copy
    would make ``revert`` restore a version the upgrade just replaced: the
    patch would be gone but the plugin would read as stale v1 forever. Patches
    whose upstream file no longer ships lose their original and are reported as
    additions, exactly as a patch for a brand-new file.
    """
    old_base = _patch_root(Path(previous_root))
    if not old_base.is_dir():
        return {"carried": 0, "orphaned": [], "had_patches": False}

    new_root = Path(new_root)
    new_base = _patch_root(new_root)
    old_files = old_base / FILES_DIRNAME
    new_files = new_base / FILES_DIRNAME
    new_originals = new_base / ORIGINALS_DIRNAME
    carried = 0
    if old_files.is_dir():
        # The new release may ship its own patches. Merge rather than pick a
        # winner: losing the user's edits is the one outcome this exists to stop.
        # An existing target means the release already owns that path.
        for path in sorted(old_files.rglob("*")):
            if not path.is_file():
                continue
            key = path.relative_to(old_files)
            target = new_files / key
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            # Count edits, not files: ``.originals`` is bookkeeping and
            # reporting it would double the number the caller shows.
            carried += 1

    # Point every surviving patch at this release's shipped bytes. This runs
    # before ``reapply`` materialises the patches, so ``new_root / key`` is
    # still upstream's content rather than the user's edit.
    if new_files.is_dir():
        for path in sorted(new_files.rglob("*")):
            if not path.is_file():
                continue
            key = path.relative_to(new_files)
            shipped = new_root / key
            original = new_originals / key
            if shipped.is_file():
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(shipped, original)
            elif original.exists():
                original.unlink()
    return {"carried": carried, "had_patches": True}


def reapply(plugin_root: str | Path) -> dict[str, Any]:
    """Re-materialise every patch after new files have landed.

    Without this step an upgrade would leave ``patches/`` intact but the plugin
    directory holding upstream's bytes, so the patch would exist and do nothing.
    Patches that add a file the plugin never shipped are re-applied too, and
    counted separately: they are legitimate (a user can add a command) but they
    are the ones to re-check after an upgrade.
    """
    root = Path(plugin_root)
    files = _patch_root(root) / FILES_DIRNAME
    applied: list[str] = []
    added: list[str] = []
    if files.is_dir():
        for path in sorted(files.rglob("*")):
            if not path.is_file():
                continue
            key = path.relative_to(files)
            _materialise(root, key)
            applied.append(key.as_posix())
            if not _original_path(root, key).is_file():
                added.append(key.as_posix())
    return {"applied": applied, "count": len(applied), "added": added}
