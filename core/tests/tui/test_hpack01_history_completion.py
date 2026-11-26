"""History persistence and completion tests for the native Atlas TUI."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from atlas.tui.completion import CompletionEngine, apply_completion
from atlas.tui.editor import LineEditor
from atlas.tui.history import HistoryStore

pytestmark = pytest.mark.unit


def test_history_persists_across_instances_and_dedupes_consecutive(tmp_path: Path) -> None:
    path = tmp_path / "history" / "input.jsonl"
    store = HistoryStore(path)
    assert store.append("first") is True
    assert store.append("first") is False
    assert store.append("second") is True
    assert store.append("first") is True
    assert store.entries == ("first", "second", "first")

    reloaded = HistoryStore(path)
    assert reloaded.entries == ("first", "second", "first")
    assert path.exists()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == ["first", "second", "first"]


def test_history_whitespace_is_trimmed_and_empty_ignored(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.jsonl")
    assert store.append("   ") is False
    assert store.append("  padded  ") is True
    assert store.entries == ("padded",)


def test_history_prefix_search_is_newest_first(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.jsonl")
    for value in ("deploy staging", "deploy prod", "debug logs", "deploy staging"):
        store.append(value)
    assert store.search_prefix("deplo") == [
        "deploy staging",
        "deploy prod",
        "deploy staging",
    ]
    assert store.search_prefix("debug") == ["debug logs"]
    assert store.search_prefix("missing") == []
    limited = store.search_prefix("de", limit=2)
    assert limited == ["deploy staging", "debug logs"]


def test_history_navigation_restores_draft(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.jsonl")
    store.append("one")
    store.append("two")
    store.append("three")

    assert store.previous("draft text") == "three"
    assert store.previous() == "two"
    assert store.previous() == "one"
    assert store.previous() == "one"
    assert store.next() == "two"
    assert store.next() == "three"
    assert store.next() == "draft text"
    assert store.next() is None
    assert store.previous("again") == "three"
    store.reset_navigation()
    assert store.next() is None


def test_history_max_entries_keeps_newest(tmp_path: Path) -> None:
    path = tmp_path / "h.jsonl"
    store = HistoryStore(path, max_entries=3)
    for value in ("a", "b", "c", "d", "e"):
        store.append(value)
    assert store.entries == ("c", "d", "e")
    assert HistoryStore(path, max_entries=3).entries == ("c", "d", "e")


def test_history_atomic_write_leaves_no_stray_files(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    store = HistoryStore(directory / "history.jsonl")
    for index in range(5):
        store.append(f"entry {index}")
    names = sorted(entry.name for entry in directory.iterdir())
    assert names == ["history.jsonl"]
    first_line = (directory / "history.jsonl").read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(first_line) == "entry 0"


def test_history_memory_only_store_has_no_file(tmp_path: Path) -> None:
    store = HistoryStore(None)
    store.append("kept in memory")
    assert store.entries == ("kept in memory",)
    assert list(tmp_path.iterdir()) == []


def test_history_tolerates_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "h.jsonl"
    path.write_text('"good"\nnot json\n\n"also good"\n', encoding="utf-8")
    store = HistoryStore(path)
    assert store.entries == ("good", "not json", "also good")


def test_complete_slash_commands() -> None:
    engine = CompletionEngine()
    result = engine.complete("/mo")
    names = [item.text for item in result.items]
    assert names == ["/model", "/models"]
    assert result.common_prefix == "/model"
    assert result.token_start == 0
    assert result.token_end == 3
    assert all(item.kind == "slash" for item in result.items)


def test_complete_model_ids() -> None:
    engine = CompletionEngine(model_ids=lambda: ["deepseek-v3", "deepseek-r1", "gpt-5"])
    result = engine.complete("/model dee")
    assert [item.text for item in result.items] == ["deepseek-v3", "deepseek-r1"]
    assert result.common_prefix == "deepseek-"
    assert result.token_start == 7

    editor = LineEditor("/model dee")
    apply_completion(editor, result)
    assert editor.text == "/model deepseek-"
    assert editor.cursor == len(editor.text)


def test_complete_workspace_file_paths(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('x')", encoding="utf-8")
    (tmp_path / "src" / "app_test.py").write_text("", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "left-pad.js").write_text("", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("", encoding="utf-8")

    engine = CompletionEngine(workspace=tmp_path)
    result = engine.complete("src/ap")
    texts = sorted(item.text for item in result.items)
    assert texts == [f"src{os.sep}app.py", f"src{os.sep}app_test.py"]
    assert result.common_prefix == f"src{os.sep}app"

    inside_dependency = engine.complete("node_modules/le")
    assert [item.text for item in inside_dependency.items] == [
        f"node_modules{os.sep}left-pad.js"
    ]
    assert engine.complete(".g").items == ()

    directory = engine.complete("sr")
    assert directory.items[0].text == f"src{os.sep}"
    assert directory.items[0].kind == "path"


def test_complete_cd_uses_directories_only(tmp_path: Path) -> None:
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / "alpha.txt").write_text("", encoding="utf-8")
    engine = CompletionEngine(workspace=tmp_path)
    result = engine.complete("/cd al")
    assert [item.text for item in result.items] == [f"alpha{os.sep}"]


def test_apply_completion_replaces_only_current_token() -> None:
    editor = LineEditor("/model dee suffix", cursor=10)
    engine = CompletionEngine(model_ids=lambda: ["deepseek-v3"])
    result = engine.complete(editor.text, editor.cursor)
    apply_completion(editor, result)
    assert editor.text == "/model deepseek-v3 suffix"


def test_completion_without_candidates_is_empty() -> None:
    engine = CompletionEngine(workspace=Path.cwd())
    result = engine.complete("plain words")
    assert result.empty
    assert result.common_prefix == "words"
