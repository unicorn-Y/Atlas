"""Completion for slash commands, model ids and workspace paths.

Completion is a pure function of (text, cursor, workspace, model provider):
the TUI calls it on Tab and applies the returned common prefix.  Filesystem
scanning is bounded and skips dependency/build directories so a Tab press can
never walk a whole checkout.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from atlas.tui.commands import SLASH_COMMANDS

__all__ = ["CompletionEngine", "CompletionItem", "CompletionResult", "apply_completion"]

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "venv",
    }
)
_MAX_ENTRIES = 200
_MAX_ITEMS = 50


@dataclass(frozen=True, slots=True)
class CompletionItem:
    """One completion candidate."""

    text: str
    display: str
    kind: str


@dataclass(frozen=True, slots=True)
class CompletionResult:
    """Candidates plus the replacement span they apply to."""

    items: tuple[CompletionItem, ...]
    common_prefix: str
    token_start: int
    token_end: int

    @property
    def empty(self) -> bool:
        """Whether there is nothing to apply."""
        return not self.items


class CompletionEngine:
    """Build completion candidates for the current editor token."""

    def __init__(
        self,
        *,
        workspace: str | Path | None = None,
        model_ids: Callable[[], Sequence[str]] | None = None,
        max_items: int = _MAX_ITEMS,
    ) -> None:
        self._workspace = Path(workspace).expanduser() if workspace is not None else None
        self._model_ids = model_ids
        self._max_items = max(1, max_items)

    @property
    def workspace(self) -> Path:
        """Directory used for path completion (defaults to the process cwd)."""
        return self._workspace if self._workspace is not None else Path.cwd()

    def set_workspace(self, workspace: str | Path) -> None:
        """Point path completion at a new workspace."""
        self._workspace = Path(workspace).expanduser()

    def complete(self, text: str, cursor: int | None = None) -> CompletionResult:
        """Return candidates for the token under ``cursor``."""
        position = len(text) if cursor is None else max(0, min(cursor, len(text)))
        token_start, token_end, token = _token_at(text, position)
        head = _first_word(text).lower()
        if token_start == 0 and token.startswith("/"):
            return self._complete_commands(token, token_start, token_end)
        if head == "/model" and token_start > 0:
            return self._complete_models(token, token_start, token_end)
        if head == "/cd" and token_start > 0:
            return self._complete_paths(token, token_start, token_end, directories_only=True)
        if token.startswith(("/", "-")):
            return CompletionResult((), token, token_start, token_end)
        return self._complete_paths(token, token_start, token_end, directories_only=False)

    # -- candidate builders -------------------------------------------------

    def _complete_commands(self, token: str, start: int, end: int) -> CompletionResult:
        needle = token.lower()
        items: list[CompletionItem] = []
        for spec in SLASH_COMMANDS:
            names = (spec.name, *spec.aliases)
            for name in names:
                if name.startswith(needle):
                    items.append(CompletionItem(name, f"{name} — {spec.summary}", "slash"))
        texts = [item.text for item in items]
        return CompletionResult(
            tuple(items[: self._max_items]),
            _common_prefix(texts),
            start,
            end,
        )

    def _complete_models(self, token: str, start: int, end: int) -> CompletionResult:
        if self._model_ids is None:
            return CompletionResult((), token, start, end)
        needle = token.lower()
        items: list[CompletionItem] = []
        seen: set[str] = set()
        for model_id in self._model_ids():
            value = str(model_id)
            if not value or value in seen:
                continue
            seen.add(value)
            if value.lower().startswith(needle):
                items.append(CompletionItem(value, value, "model"))
        texts = [item.text for item in items]
        return CompletionResult(
            tuple(items[: self._max_items]),
            _common_prefix(texts),
            start,
            end,
        )

    def _complete_paths(
        self,
        token: str,
        start: int,
        end: int,
        *,
        directories_only: bool,
    ) -> CompletionResult:
        reference = token.startswith("@")
        raw_token = token[1:] if reference else token
        quote = raw_token[0] if raw_token[:1] in {"'", '"'} else ""
        raw = raw_token[1:] if quote else raw_token
        if quote and raw.endswith(quote):
            raw = raw[:-1]
        absolute = Path(raw).expanduser().is_absolute()
        directory, prefix = _split_path(raw, self.workspace)
        try:
            entries = sorted(directory.iterdir(), key=_entry_sort_key)
        except OSError:
            return CompletionResult((), token, start, end)
        items: list[CompletionItem] = []
        for count, entry in enumerate(entries):
            if count >= _MAX_ENTRIES:
                break
            name = entry.name
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if name in _SKIP_DIRS and is_dir:
                continue
            if name.startswith(".") and not prefix.startswith("."):
                continue
            if not name.lower().startswith(prefix.lower()):
                continue
            if directories_only and not is_dir:
                continue
            text = _completion_text(entry, self.workspace, absolute, is_dir)
            if reference:
                text = "@" + (quote if quote else "") + text
            if quote:
                if not is_dir:
                    text += quote
            display = name + (os.sep if is_dir else "")
            items.append(CompletionItem(text, display, "path"))
        texts = [item.text for item in items]
        return CompletionResult(
            tuple(items[: self._max_items]),
            _common_prefix(texts) if items else raw,
            start,
            end,
        )


def apply_completion(editor: object, result: CompletionResult) -> bool:
    """Replace the completed token in ``editor`` with the common prefix.

    ``editor`` only needs the small :class:`~atlas.tui.editor.LineEditor`
    surface used here (``text``, ``cursor``, ``set_text``), which keeps this
    helper reusable by tests and alternate front ends.
    """
    if result.empty:
        return False
    replacement = result.common_prefix or result.items[0].text
    text = getattr(editor, "text")
    cursor = getattr(editor, "cursor")
    new_text = text[: result.token_start] + replacement + text[result.token_end :]
    set_text = getattr(editor, "set_text")
    set_text(new_text, cursor=result.token_start + len(replacement))
    return new_text != text or cursor != result.token_start + len(replacement)


# -- helpers ----------------------------------------------------------------


def _token_at(text: str, cursor: int) -> tuple[int, int, str]:
    start = 0
    quote = ""
    for index, char in enumerate(text[:cursor]):
        if char in {"'", '"'} and (index == 0 or text[index - 1] != "\\"):
            quote = "" if quote == char else (char if not quote else quote)
        elif char.isspace() and not quote:
            start = index + 1
    end = cursor
    quote = ""
    while end < len(text):
        char = text[end]
        if char in {"'", '"'} and (end == 0 or text[end - 1] != "\\"):
            quote = "" if quote == char else (char if not quote else quote)
        elif char.isspace() and not quote:
            break
        end += 1
    return start, end, text[start:end]


def _first_word(text: str) -> str:
    stripped = text.lstrip()
    if not stripped:
        return ""
    return stripped.split(maxsplit=1)[0]


def _split_path(raw: str, workspace: Path) -> tuple[Path, str]:
    expanded = Path(raw).expanduser()
    trailing_separator = raw.endswith(("/", os.sep, "\\")) if raw else False
    if expanded.is_absolute():
        if trailing_separator:
            return expanded, ""
        return expanded.parent, expanded.name
    if trailing_separator or raw in {"", "."}:
        return (workspace / raw) if raw else workspace, ""
    relative = Path(raw)
    return workspace / relative.parent, relative.name


def _completion_text(entry: Path, workspace: Path, absolute: bool, is_dir: bool) -> str:
    if absolute:
        text = str(entry)
    else:
        try:
            text = str(entry.relative_to(workspace))
        except ValueError:
            text = str(entry)
    if is_dir and not text.endswith((os.sep, "/", "\\")):
        text += os.sep
    return text


def _entry_sort_key(entry: Path) -> tuple[int, str]:
    try:
        is_dir = entry.is_dir()
    except OSError:
        is_dir = False
    return (0 if is_dir else 1, entry.name.casefold())


def _common_prefix(values: Sequence[str]) -> str:
    if not values:
        return ""
    prefix = values[0]
    for value in values[1:]:
        while prefix and not value.startswith(prefix):
            prefix = prefix[:-1]
    return prefix
