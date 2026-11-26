"""HPACK-20: per-plugin data directories are isolated from the install tree."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from atlas.config import DATA_ROOT
from atlas.plugins.storage import (
    PluginStorageError,
    plugin_data_dir,
    plugin_db_path,
    plugin_storage_usage,
    validate_plugin_name,
)


def _try_symlink(target: Path, link: Path, *, directory: bool) -> bool:
    try:
        link.symlink_to(target, target_is_directory=directory)
        return True
    except (OSError, NotImplementedError):
        return False


def _try_junction(target: Path, link: Path) -> bool:
    """Windows directory junctions work unprivileged where symlinks do not."""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0 and link.is_dir()


def _link_directory_or_skip(target: Path, link: Path) -> None:
    if _try_symlink(target, link, directory=True) or _try_junction(target, link):
        return
    pytest.skip("neither symlinks nor junctions are available in this environment")


@pytest.mark.unit
def test_valid_name_creates_a_resolved_directory(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    directory = plugin_data_dir("demo.plugin_1", root=root)
    assert directory == (root / "demo.plugin_1").resolve()
    assert directory.is_dir()
    assert directory.parent == root.resolve()


@pytest.mark.unit
def test_create_false_does_not_create(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    directory = plugin_data_dir("demo", root=root, create=False)
    assert directory.name == "demo"
    assert not directory.exists()


@pytest.mark.unit
@pytest.mark.parametrize("name", [
    "",
    "..",
    "../escape",
    "a/b",
    "a\\b",
    "..\\escape",
    ".",
    "_leading",
    "-leading",
    "name.",
    "name ",
    "x" * 65,
    "CON",
    "con",
    "CON.txt",
    "NUL.tar.gz",
    "COM1",
    "lpt9.log",
])
def test_invalid_names_are_refused(name: str) -> None:
    with pytest.raises(PluginStorageError):
        validate_plugin_name(name)


@pytest.mark.unit
def test_absolute_path_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PluginStorageError):
        validate_plugin_name(str(tmp_path / "plugin"))


@pytest.mark.unit
def test_valid_name_is_returned_unchanged() -> None:
    assert validate_plugin_name("Web.Provider_1") == "Web.Provider_1"


@pytest.mark.unit
def test_symlink_escape_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "steal.txt").write_text("secret", encoding="utf-8")
    _link_directory_or_skip(outside, root / "demo")
    with pytest.raises(PluginStorageError):
        plugin_data_dir("demo", root=root)


@pytest.mark.unit
def test_data_root_inside_install_tree_is_refused(tmp_path: Path) -> None:
    install_root = tmp_path / "data" / "plugins"
    install_root.mkdir(parents=True)
    with pytest.raises(PluginStorageError, match="install tree"):
        plugin_data_dir("demo", root=install_root)


@pytest.mark.unit
def test_default_root_is_plugin_data_under_the_data_root() -> None:
    directory = plugin_data_dir("hpack20-default-root", create=False)
    assert directory == (DATA_ROOT / "plugin-data" / "hpack20-default-root").resolve()
    assert directory.parent.name == "plugin-data"


@pytest.mark.unit
def test_usage_counts_regular_files_only(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    directory = plugin_data_dir("demo", root=root)
    (directory / "state.json").write_text("abc", encoding="utf-8")
    nested = directory / "cache"
    nested.mkdir()
    (nested / "blob.bin").write_bytes(b"12345")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"0" * 2048)
    linked = _try_symlink(outside, directory / "linked.bin", directory=False)

    usage = plugin_storage_usage("demo", root=root)
    assert usage["exists"] is True
    assert usage["path"] == str(directory)
    assert usage["files"] == 2
    assert usage["bytes"] == 8
    if linked:
        # A file symlink is not a regular file and must not contribute bytes.
        assert (directory / "linked.bin").is_symlink()
    assert json.dumps(usage)


@pytest.mark.unit
def test_usage_of_missing_directory_reports_zero(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    usage = plugin_storage_usage("never-created", root=root)
    assert usage == {
        "path": str((root / "never-created").resolve()),
        "files": 0,
        "bytes": 0,
        "exists": False,
    }


@pytest.mark.unit
@pytest.mark.parametrize("filename", [
    "", ".", "..", "../escape.db", "a/b.db", "a\\b.db", "C:data.db", "/absolute.db",
])
def test_db_filename_traversal_is_refused(tmp_path: Path, filename: str) -> None:
    with pytest.raises(PluginStorageError):
        plugin_db_path("demo", filename, root=tmp_path / "plugin-data")


@pytest.mark.unit
def test_db_path_stays_in_the_plugin_data_dir(tmp_path: Path) -> None:
    root = tmp_path / "plugin-data"
    path = plugin_db_path("demo", "sessions.sqlite3", root=root)
    assert path == (root / "demo" / "sessions.sqlite3").resolve()
    assert plugin_db_path("demo", root=root).name == "data.db"
