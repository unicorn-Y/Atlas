#!/usr/bin/env python3
"""Select (and optionally run) the backend pytest subset affected by a change.

The full Atlas pytest suite is not green on a clean checkout yet, so CI runs it in
report-only mode. This script implements the cheaper half of the phased plan: on a
pull request it maps changed ``core/atlas`` modules to the test files that import
them, and exits without invoking pytest when no backend test can be affected.

Selection is deliberately conservative:
  * a changed test file is always selected;
  * a change to ``core/pyproject.toml`` or any ``conftest.py`` selects the full suite;
  * ``core/atlas/<pkg>/<module>.py`` selects tests importing ``atlas.pkg.module``
    (or a parent package of it, down to ``atlas.<pkg>``);
  * non-Python and non-``core`` changes select nothing.

Usage:
    python scripts/ci/affected_pytest.py --base origin/main --run
    python scripts/ci/affected_pytest.py --files core/atlas/config.py --json

Exit codes: 0 = pass / nothing selected, 1 = pytest failed, 2 = cannot run.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_DIR = REPO_ROOT / "core"
TEST_DIR = CORE_DIR / "tests"
GLOBAL_TEST_TRIGGERS = {
    "core/pyproject.toml",
    "core/requirements.lock",
    "core/tests/conftest.py",
}
DEFAULT_MARKER = "not live and not desktop"


class AffectedError(RuntimeError):
    """Git or source inspection failed."""


def git(*args: str) -> str:
    process = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    if process.returncode != 0:
        raise AffectedError(f"git {' '.join(args)} failed: {process.stderr.strip()}")
    return process.stdout


def changed_files(base: str | None, explicit: list[str] | None) -> list[str]:
    if explicit:
        files = []
        for item in explicit:
            path = Path(item)
            if not path.is_absolute():
                path = (Path.cwd() / path).resolve()
            try:
                files.append(path.relative_to(REPO_ROOT).as_posix())
            except ValueError:
                files.append(item.replace("\\", "/"))
        return sorted(set(files))

    if base:
        merge_base = git("merge-base", base, "HEAD").strip() or base
        diff = git("diff", "--name-only", "--diff-filter=ACMR", merge_base)
    else:
        diff = git("diff", "--name-only", "--diff-filter=ACMR", "HEAD")
    files = {line.strip() for line in diff.splitlines() if line.strip()}
    untracked = git("ls-files", "--others", "--exclude-standard")
    files.update(line.strip() for line in untracked.splitlines() if line.strip())
    return sorted(files)


def is_test_file(path: Path) -> bool:
    return path.suffix == ".py" and (path.name.startswith("test_") or path.name.endswith("_test.py"))


def test_files() -> list[Path]:
    if not TEST_DIR.is_dir():
        raise AffectedError(f"test directory not found: {TEST_DIR}")
    return sorted(path for path in TEST_DIR.rglob("*.py") if is_test_file(path))


def module_for_changed_file(path: str) -> str | None:
    if not path.endswith(".py") or not path.startswith("core/atlas/"):
        return None
    relative = path[len("core/") :]
    parts = list(Path(relative).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imports_of(path: Path) -> set[str]:
    """All ``atlas.*`` modules imported by a test file (absolute and relative)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return set()
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level == 0 and base:
                imported.add(base)
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(f"{base}.{alias.name}")
    return {name for name in imported if name == "atlas" or name.startswith("atlas.")}


def matches(imported: str, changed_module: str) -> bool:
    if imported == changed_module:
        return True
    if imported.startswith(f"{changed_module}."):
        return True
    # A test importing a parent package is affected by any child module, but
    # top-level ``import atlas`` must not select the entire suite.
    if changed_module.startswith(f"{imported}.") and imported.count(".") >= 1:
        return True
    return False


def select(changed: list[str]) -> tuple[str, list[str]]:
    """Return (mode, sorted test paths relative to the repo root)."""
    all_tests = test_files()
    all_relative = [path.relative_to(REPO_ROOT).as_posix() for path in all_tests]

    if any(item in GLOBAL_TEST_TRIGGERS or item.endswith("/conftest.py") for item in changed):
        return "full", all_relative

    selected: set[str] = set()
    changed_modules: set[str] = set()
    for item in changed:
        path = REPO_ROOT / item
        if path.is_file() and is_test_file(path) and TEST_DIR in path.parents:
            selected.add(item)
            continue
        module = module_for_changed_file(item)
        if module:
            changed_modules.add(module)

    if not changed_modules:
        return ("selected", sorted(selected)) if selected else ("none", [])

    for test in all_tests:
        relative = test.relative_to(REPO_ROOT).as_posix()
        imported = imports_of(test)
        if any(matches(name, module) for name in imported for module in changed_modules):
            selected.add(relative)
    return ("selected", sorted(selected))


def run_pytest(mode: str, tests: list[str], marker: str) -> int:
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-o",
        "addopts=",
        "-m",
        marker,
        "-p",
        "no:cacheprovider",
    ]
    if mode == "selected":
        command.extend(tests)
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    print(f"[affected-pytest] running: {' '.join(command)} (cwd={CORE_DIR})")
    process = subprocess.run(command, cwd=CORE_DIR, env=env)
    return process.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="affected_pytest", description=__doc__)
    parser.add_argument("--base", help="git base ref (default: working tree vs HEAD)")
    parser.add_argument("--files", nargs="+", help="explicit changed-file list instead of git diff")
    parser.add_argument("--run", action="store_true", help="invoke pytest on the selection")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--marker", default=DEFAULT_MARKER, help="pytest -m expression (default: %(default)s)")
    args = parser.parse_args(argv)

    try:
        changed = changed_files(args.base, args.files)
        mode, tests = select(changed)
    except AffectedError as exc:
        print(f"affected pytest: cannot run: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"mode": mode, "changed": changed, "tests": tests}, indent=2))
    else:
        if mode == "none":
            print("[affected-pytest] no backend Python changes; nothing to run")
        elif mode == "full":
            print(f"[affected-pytest] full suite selected ({len(tests)} test files)")
        else:
            print(f"[affected-pytest] {len(tests)} affected test file(s) of {len(test_files())}")

    if args.run and mode != "none":
        return run_pytest(mode, tests, args.marker)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
