"""HPACK-29 navigability benchmark: real trees, re-exports, relative imports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.evals.navigability import (
    bench,
    main,
    module_name_for_path,
    source_modules,
    symbol_definitions,
)

pytestmark = pytest.mark.unit

_IMPL = '''\
class Widget:
    def ping(self):
        return OTHER


OTHER = 41


def helper():
    return OTHER
'''


def _build_tree(root: Path) -> Path:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("from .impl import Widget\n", encoding="utf-8")
    (root / "pkg" / "impl.py").write_text(_IMPL, encoding="utf-8")
    (root / "tests" / "sub").mkdir(parents=True)
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests" / "helpers.py").write_text("LOCAL = 41\n", encoding="utf-8")
    (root / "tests" / "test_sample.py").write_text(
        "from pkg import Widget\n"
        "from pkg.impl import helper\n"
        "from .helpers import LOCAL\n"
        "from . import helpers\n",
        encoding="utf-8",
    )
    (root / "tests" / "sub" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests" / "sub" / "test_deep.py").write_text(
        "from ...pkg.impl import OTHER\n", encoding="utf-8"
    )
    # Dependency trees must never be scanned.
    (root / ".venv" / "lib" / "site-packages").mkdir(parents=True)
    (root / ".venv" / "lib" / "site-packages" / "evil.py").write_text(
        "VALUE = 'dependency'\n", encoding="utf-8"
    )
    (root / "site-packages").mkdir()
    (root / "site-packages" / "vendored.py").write_text("VE = 1\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "js.py").write_text("N = 1\n", encoding="utf-8")
    (root / ".cache").mkdir()
    (root / ".cache" / "hidden.py").write_text("H = 1\n", encoding="utf-8")
    return root


def test_bench_resolves_reexports_and_relative_imports(tmp_path):
    tree = _build_tree(tmp_path / "tree")

    result = bench(
        tree,
        "unit-tree",
        token_counter=lambda text: len(text.encode("utf-8")),
        tokenizer_label="bytes",
    )

    rows = {(row["name"], row["definer"]): row for row in result["rows"]}
    assert set(rows) == {
        ("Widget", "pkg.impl"),
        ("helper", "pkg.impl"),
        ("LOCAL", "tests.helpers"),
        ("OTHER", "pkg.impl"),
    }
    widget = rows[("Widget", "pkg.impl")]
    assert widget["imported_from"] == "pkg"
    assert widget["reexported"] is True
    assert widget["fits_128k"] is True
    assert widget["fits_32k"] is True
    assert widget["windows_2k"] == 1
    assert widget["file_tokens"] >= widget["symbol_tokens"]
    assert widget["overhead"] == widget["file_tokens"] - widget["symbol_tokens"]
    assert rows[("LOCAL", "tests.helpers")]["reexported"] is False
    # ``from . import helpers`` is a module import, not a symbol task.
    assert not any(row["name"] == "helpers" for row in result["rows"])

    summary = result["summary"]
    assert summary["tasks"] == 4
    assert summary["unresolved"] == 0
    assert summary["tokenizer"] == "bytes"
    assert summary["distinct_defining_files"] == 2
    assert summary["distinct_symbols"] == 4
    assert summary["tasks_fits_32k"] == 4
    assert summary["windows_2k_mean"] == 1


def test_dependency_and_hidden_directories_are_not_scanned(tmp_path):
    tree = _build_tree(tmp_path / "tree")

    modules = source_modules(tree)

    assert "pkg.impl" in modules
    assert "tests.helpers" in modules
    assert "vendored" not in modules
    assert not any("evil" in name or "hidden" in name for name in modules)
    assert module_name_for_path(tree / "pkg" / "__init__.py", tree) == "pkg"


def test_symbol_definitions_cover_decorators_assignments_and_annotations():
    source = (
        "@decorate\n"
        "def run():\n"
        "    pass\n"
        "\n"
        "class Box:\n"
        "    pass\n"
        "\n"
        "VALUE = 1\n"
        "COUNT: int = 2\n"
    )

    definitions = symbol_definitions(source)

    assert definitions["run"].start_line == 1
    assert definitions["run"].kind == "function"
    assert definitions["Box"].kind == "class"
    assert definitions["VALUE"].kind == "assignment"
    assert definitions["COUNT"].kind == "assignment"


def test_bench_writes_result_file_and_reports_tokenizer(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "tests").mkdir()
    (tree / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (tree / "tests" / "test_mod.py").write_text("from mod import X\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    default = bench(tree, "default")
    injected = bench(
        tree,
        "custom",
        out_dir=out_dir,
        token_counter=lambda text: len(text.split()),
        tokenizer_label="words",
    )

    assert default["summary"]["tokenizer"] in {"o200k_base", "bytes/4"}
    assert default["summary"]["tasks"] == 1
    assert injected["summary"]["tokenizer"] == "words"
    assert injected["rows"][0]["fits_32k"] is True
    written = json.loads((out_dir / "custom.navigability.json").read_text(encoding="utf-8"))
    assert written["summary"]["label"] == "custom"
    assert len(written["rows"]) == 1


def test_tree_without_tests_dir_and_cli(tmp_path, capsys):
    tree = tmp_path / "no-tests"
    tree.mkdir()
    (tree / "mod.py").write_text("X = 1\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    empty = bench(tree, "empty")
    exit_code = main([str(tree), "cli", "--out", str(out_dir)])
    printed = capsys.readouterr().out

    assert empty["summary"]["tasks"] == 0
    assert empty["rows"] == []
    assert exit_code == 0
    assert '"tasks": 0' in printed
    assert (out_dir / "cli.navigability.json").is_file()
