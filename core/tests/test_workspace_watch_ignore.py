"""Editable workspace ignore rules used by the file watcher."""

from __future__ import annotations

import pytest

from atlas.api.workspace_router import (
    _scan_watch_tree,
    _watch_ignore_patterns,
    _watch_path_ignored,
)

pytestmark = pytest.mark.unit


def test_zcodeignore_patterns_and_negation(tmp_path) -> None:
    (tmp_path / ".zcodeignore").write_text(
        "# generated\n*.log\nbuild/\n!keep.log\n", encoding="utf-8",
    )
    (tmp_path / "keep.log").write_text("keep", encoding="utf-8")
    (tmp_path / "drop.log").write_text("drop", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.bin").write_text("x", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print(1)", encoding="utf-8")

    patterns = _watch_ignore_patterns(tmp_path)
    assert patterns == ("*.log", "build/", "!keep.log")
    assert _watch_path_ignored("drop.log", "drop.log", patterns) is True
    assert _watch_path_ignored("keep.log", "keep.log", patterns) is False
    assert _watch_path_ignored("build/out.bin", "out.bin", patterns) is True

    snapshot, truncated = _scan_watch_tree(
        tmp_path, {".git"}, ignore_patterns=patterns,
    )
    assert truncated is False
    assert "keep.log" in snapshot
    assert "src/main.py" in snapshot
    assert "drop.log" not in snapshot
    assert "build/out.bin" not in snapshot


def test_missing_or_symlinked_ignore_file_is_ignored(tmp_path) -> None:
    assert _watch_ignore_patterns(tmp_path) == ()
    target = tmp_path / "rules.txt"
    target.write_text("*.tmp\n", encoding="utf-8")
    link = tmp_path / ".zcodeignore"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    assert _watch_ignore_patterns(tmp_path) == ()
