"""Agent-navigability benchmark over a real source tree.

The task set is not hand-picked: every ``from <module> import <Name>`` inside
``<tree>/tests`` that resolves to a first-party module becomes one "locate and
read X" task.  Relative imports (``from .helpers import X``, ``from ..pkg import
Y``) are resolved against the importing module's package, so a test package
layout works too.  Re-exports (``from .impl import Name`` in an ``__init__``)
are followed to the module that actually defines the symbol.

For each task the benchmark reports, in real tokenizer tokens:

``file_tokens``
    tokens to read the whole defining file (the naive read cost)
``symbol_tokens``
    tokens of the symbol's own definition (the irreducible answer)
``overhead``
    ``file_tokens - symbol_tokens`` (what unrelated file size costs)
``fits_128k`` / ``fits_32k``
    whether the defining file fits that context window at all
``windows_2k``
    how many 2,000-line read windows the file spans

Token counting prefers tiktoken's ``o200k_base`` encoding and falls back to
``len(utf8_bytes) // 4`` with the label recorded in the result.  A custom
counter can be injected; the label then reports the injection.

The walker never descends into virtualenvs, ``site-packages``, VCS metadata,
caches or symlinked directories, so a checkout with a local environment stays
fast and does not benchmark third-party code.
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import statistics
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "Definition",
    "ImportTask",
    "bench",
    "main",
    "module_name_for_path",
    "resolve_definer",
    "source_modules",
    "symbol_definitions",
    "test_imports",
]

TokenCounter = Callable[[str], int]

#: Directory names never worth scanning for first-party definitions.
SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "virtualenv",
        "site-packages",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "build",
        "dist",
        ".worktrees",
    }
)


@dataclass(frozen=True, slots=True)
class Definition:
    """A module-level definition (function, class, or simple assignment)."""

    name: str
    start_line: int
    end_line: int
    kind: str
    node: ast.AST


@dataclass(frozen=True, slots=True)
class ImportTask:
    """One locate-and-read task derived from a test import."""

    test_file: str
    imported_from: str
    name: str


#: module -> (source, definitions, re-export table), memoized per bench run.
ModuleCache = dict[str, tuple[str, dict[str, Definition], dict[str, tuple[str, str]]]]


def _default_tokenizer() -> tuple[TokenCounter, str]:
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("o200k_base")

        def count(text: str) -> int:
            return len(encoding.encode(text, disallowed_special=()))

        return count, "o200k_base"
    except Exception as exc:  # noqa: BLE001 — optional tokenizer is best-effort
        logger.warning("tiktoken unavailable (%s); token counts are bytes/4", exc)

        def fallback(text: str) -> int:
            return len(text.encode("utf-8")) // 4

        return fallback, "bytes/4"


def _walk_python_files(tree: Path) -> list[Path]:
    """All ``.py`` files under ``tree`` without entering dependency directories."""
    files: list[Path] = []
    for directory, dirnames, filenames in os.walk(tree):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIRS
            and not name.startswith(".")
            and not os.path.islink(os.path.join(directory, name))
        )
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                files.append(Path(directory) / filename)
    return files


def module_name_for_path(path: str | Path, tree: str | Path) -> str:
    """Dotted module name for a file path relative to ``tree``."""
    relative = Path(path).resolve().relative_to(Path(tree).resolve())
    module = ".".join(relative.with_suffix("").parts)
    return module.removesuffix(".__init__")


def source_modules(tree: str | Path) -> dict[str, Path]:
    """Map every first-party dotted module name to its file."""
    tree = Path(tree)
    return {module_name_for_path(path, tree): path for path in _walk_python_files(tree)}


def symbol_definitions(source: str) -> dict[str, Definition]:
    """Top-level def/class/assignment definitions, keyed by name."""
    definitions: dict[str, Definition] = {}
    try:
        module = ast.parse(source)
    except SyntaxError:
        return definitions
    for node in module.body:
        names: list[str] = []
        kind = ""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [node.name]
            kind = "function"
        elif isinstance(node, ast.ClassDef):
            names = [node.name]
            kind = "class"
        elif isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            kind = "assignment"
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
            kind = "assignment"
        if not names:
            continue
        start = node.lineno
        if getattr(node, "decorator_list", None):
            start = min(decorator.lineno for decorator in node.decorator_list)
        end = getattr(node, "end_lineno", None) or start
        for name in names:
            definitions[name] = Definition(
                name=name, start_line=start, end_line=end, kind=kind, node=node
            )
    return definitions


def _package_of(module: str, path: Path) -> str:
    if path.name == "__init__.py":
        return module
    return module.rpartition(".")[0]


def resolve_import_module(
    current_module: str, current_path: Path, node: ast.ImportFrom
) -> str | None:
    """Absolute dotted module for an ``ImportFrom`` (relative imports included)."""
    if node.level == 0:
        return node.module
    package = _package_of(current_module, current_path)
    parts = package.split(".") if package else []
    drop = node.level - 1
    if drop > len(parts):
        return None
    base = parts[: len(parts) - drop] if drop else parts
    if node.module:
        base = [*base, *node.module.split(".")]
    return ".".join(base) if base else None


def _reexports(source: str, module: str, path: Path) -> dict[str, tuple[str, str]]:
    """``name -> (origin_module, original_name)`` for top-level from-imports."""
    out: dict[str, tuple[str, str]] = {}
    try:
        parsed = ast.parse(source)
    except SyntaxError:
        return out
    for node in parsed.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        origin = resolve_import_module(module, path, node)
        if origin is None:
            continue
        for alias in node.names:
            if alias.name == "*":
                continue
            out[alias.asname or alias.name] = (origin, alias.name)
    return out


def _is_alias(definition: Definition) -> bool:
    return definition.kind == "assignment" and isinstance(
        getattr(definition.node, "value", None), ast.Name
    )


def _load_module(
    module: str, modules: dict[str, Path], cache: ModuleCache
) -> tuple[str, dict[str, Definition], dict[str, tuple[str, str]]]:
    if module not in cache:
        path = modules[module]
        source = path.read_text(encoding="utf-8", errors="replace")
        cache[module] = (
            source,
            symbol_definitions(source),
            _reexports(source, module, path),
        )
    return cache[module]


def resolve_definer(
    modules: dict[str, Path],
    name: str,
    start_module: str,
    cache: ModuleCache | None = None,
    depth: int = 0,
) -> str | None:
    """Follow re-export chains to the module whose top level defines ``name``."""
    cache = {} if cache is None else cache
    if depth > 6 or start_module not in modules:
        return None
    _, definitions, reexports = _load_module(start_module, modules, cache)
    if name in definitions and not _is_alias(definitions[name]):
        return start_module
    if name in reexports:
        return resolve_definer(modules, reexports[name][1], reexports[name][0], cache, depth + 1)
    return start_module if name in definitions else None


def test_imports(tree: str | Path, modules: dict[str, Path] | None = None) -> list[ImportTask]:
    """First-party symbol imports found in ``<tree>/tests`` (absolute + relative)."""
    tree = Path(tree)
    modules = source_modules(tree) if modules is None else modules
    tasks: list[ImportTask] = []
    tests_dir = tree / "tests"
    if not tests_dir.is_dir():
        return tasks
    for test_path in sorted(_walk_python_files(tests_dir)):
        module = module_name_for_path(test_path, tree)
        try:
            parsed = ast.parse(test_path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(parsed):
            if not isinstance(node, ast.ImportFrom):
                continue
            origin = resolve_import_module(module, test_path, node)
            if origin is None or origin not in modules:
                continue
            if node.module is None:
                # ``from . import helper`` imports a module, not a symbol; a
                # submodule target is not a locate-a-definition task.
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                tasks.append(
                    ImportTask(
                        test_file=str(test_path.relative_to(tree)),
                        imported_from=origin,
                        name=alias.name,
                    )
                )
    return tasks


def _percentile(values: Sequence[int | float], fraction: float) -> int | float:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def _mean(values: Sequence[int | float]) -> float:
    return round(statistics.mean(values), 2) if values else 0.0


def _cyclomatic(node: ast.AST) -> int:
    complexity = 1
    for child in ast.walk(node):
        if isinstance(
            child,
            (
                ast.If,
                ast.For,
                ast.While,
                ast.ExceptHandler,
                ast.With,
                ast.Assert,
                ast.IfExp,
                ast.comprehension,
                ast.AsyncFor,
                ast.AsyncWith,
                ast.Match,
            ),
        ):
            complexity += 1
        elif isinstance(child, ast.BoolOp):
            complexity += len(child.values) - 1
    return complexity


def bench(
    tree: str | Path,
    label: str,
    *,
    out_dir: str | Path | None = None,
    token_counter: TokenCounter | None = None,
    tokenizer_label: str | None = None,
) -> dict[str, Any]:
    """Benchmark navigability of ``tree`` and return ``{"summary", "rows"}``.

    ``out_dir`` additionally writes ``<label>.navigability.json``.
    """
    tree_path = Path(tree).resolve()
    if not tree_path.is_dir():
        raise ValueError(f"tree is not a directory: {tree_path}")
    if token_counter is None:
        token_counter, detected_label = _default_tokenizer()
        tokenizer_name = tokenizer_label or detected_label
    else:
        tokenizer_name = tokenizer_label or "injected"
    modules = source_modules(tree_path)
    tasks = test_imports(tree_path, modules)
    cache: ModuleCache = {}
    file_token_cache: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    unresolved = 0
    for task in tasks:
        definer = resolve_definer(modules, task.name, task.imported_from, cache)
        if definer is None:
            unresolved += 1
            continue
        source, definitions, _ = cache[definer]
        definition = definitions.get(task.name)
        if definition is None:
            unresolved += 1
            continue
        if definer not in file_token_cache:
            file_token_cache[definer] = int(token_counter(source))
        lines = source.split("\n")
        segment = "\n".join(lines[definition.start_line - 1 : definition.end_line])
        file_tokens = file_token_cache[definer]
        symbol_tokens = int(token_counter(segment))
        file_lines = len(lines)
        rows.append(
            {
                "test": task.test_file,
                "imported_from": task.imported_from,
                "name": task.name,
                "definer": definer,
                "definition_kind": definition.kind,
                "file_lines": file_lines,
                "file_tokens": file_tokens,
                "symbol_lines": definition.end_line - definition.start_line + 1,
                "symbol_tokens": symbol_tokens,
                "overhead": file_tokens - symbol_tokens,
                "fits_128k": file_tokens <= 128_000,
                "fits_32k": file_tokens <= 32_000,
                "windows_2k": max(1, -(-file_lines // 2_000)),
                "siblings": len(definitions) - 1,
                "cyclomatic": _cyclomatic(definition.node)
                if definition.kind in {"function", "class"}
                else 0,
                "reexported": definer != task.imported_from,
            }
        )

    file_tokens_series = [row["file_tokens"] for row in rows]
    symbol_tokens_series = [row["symbol_tokens"] for row in rows]
    overhead_series = [row["overhead"] for row in rows]
    summary = {
        "label": label,
        "tree": str(tree_path),
        "tokenizer": tokenizer_name,
        "tasks": len(rows),
        "unresolved": unresolved,
        "distinct_symbols": len({(row["definer"], row["name"]) for row in rows}),
        "distinct_defining_files": len({row["definer"] for row in rows}),
        "file_tokens_mean": round(_mean(file_tokens_series)),
        "file_tokens_p50": _percentile(file_tokens_series, 0.5),
        "file_tokens_p90": _percentile(file_tokens_series, 0.9),
        "file_tokens_p99": _percentile(file_tokens_series, 0.99),
        "file_tokens_max": max(file_tokens_series) if file_tokens_series else 0,
        "symbol_tokens_mean": round(_mean(symbol_tokens_series)),
        "symbol_tokens_p50": _percentile(symbol_tokens_series, 0.5),
        "overhead_mean": round(_mean(overhead_series)),
        "overhead_p50": _percentile(overhead_series, 0.5),
        "overhead_p90": _percentile(overhead_series, 0.9),
        "overhead_ratio_mean": round(
            statistics.mean(
                row["file_tokens"] / max(1, row["symbol_tokens"]) for row in rows
            ),
            1,
        )
        if rows
        else 0.0,
        "total_file_tokens": sum(file_tokens_series),
        "total_symbol_tokens": sum(symbol_tokens_series),
        "tasks_fits_128k": sum(1 for row in rows if row["fits_128k"]),
        "tasks_fits_32k": sum(1 for row in rows if row["fits_32k"]),
        "tasks_file_over_32k": sum(1 for token_count in file_tokens_series if token_count > 32_000),
        "tasks_file_over_2000_lines": sum(1 for row in rows if row["file_lines"] > 2_000),
        "windows_2k_mean": round(_mean([row["windows_2k"] for row in rows]), 2),
        "windows_2k_max": max((row["windows_2k"] for row in rows), default=0),
        "siblings_mean": round(_mean([row["siblings"] for row in rows]), 2),
    }
    result = {"summary": summary, "rows": rows}
    if out_dir is not None:
        destination = Path(out_dir)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / f"{label}.navigability.json").write_text(
            json.dumps(result, indent=1), encoding="utf-8"
        )
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: ``main(tree, label, --out DIR)``."""
    parser = argparse.ArgumentParser(description="Atlas agent-navigability benchmark.")
    parser.add_argument("tree", help="source tree to scan (tests/ supplies the tasks)")
    parser.add_argument("label", help="label for the run and output file")
    parser.add_argument("--out", default=None, help="directory for <label>.navigability.json")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        result = bench(args.tree, args.label, out_dir=args.out)
    except (OSError, ValueError) as exc:
        logger.error("navigability benchmark failed: %s", exc)
        return 2
    print(json.dumps(result["summary"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
