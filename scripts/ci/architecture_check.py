#!/usr/bin/env python3
"""Architecture import-boundary gate for the Atlas backend.

The policy is data, not code: ``scripts/ci/architecture-policy.json`` maps a
source subtree to import prefixes it must not depend on. The checker parses
``core/atlas`` with :mod:`ast` (no runtime imports), resolves relative imports,
and reports every violating file/line.

Existing violations can be accepted in ``scripts/ci/architecture-baseline.json``
(fingerprint = ``rule id | file | imported module``); only *new* violations fail
the gate. Regenerate the baseline with ``--update-baseline`` after a reviewed
decision to carry debt.

Exit codes: 0 = pass, 1 = new violation, 2 = cannot run.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPO_ROOT / "core" / "atlas"
POLICY_PATH = REPO_ROOT / "scripts" / "ci" / "architecture-policy.json"
BASELINE_PATH = REPO_ROOT / "scripts" / "ci" / "architecture-baseline.json"
SKIP_DIRS = {"__pycache__"}


class ArchitectureError(RuntimeError):
    """The policy or source tree could not be evaluated."""


@dataclass(frozen=True)
class Rule:
    id: str
    include: tuple[str, ...]
    forbid_imports: tuple[str, ...]
    reason: str = ""


@dataclass(frozen=True)
class Violation:
    rule: str
    file: str
    line: int
    imported: str

    @property
    def fingerprint(self) -> str:
        return f"{self.rule}|{self.file}|{self.imported}"


def load_policy(path: Path) -> list[Rule]:
    if not path.is_file():
        raise ArchitectureError(f"policy not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArchitectureError(f"cannot read policy {path}: {exc}") from exc
    if raw.get("version") != 1 or not isinstance(raw.get("rules"), list):
        raise ArchitectureError("architecture policy must contain version: 1 and a rules array")
    rules: list[Rule] = []
    for item in raw["rules"]:
        if not isinstance(item, dict):
            raise ArchitectureError(f"invalid rule entry: {item!r}")
        rule_id = item.get("id")
        include = item.get("include")
        forbid = item.get("forbidImports")
        if not isinstance(rule_id, str) or not rule_id:
            raise ArchitectureError(f"rule is missing a string id: {item!r}")
        if not isinstance(include, list) or not include or not all(isinstance(v, str) for v in include):
            raise ArchitectureError(f"rule {rule_id} must declare include: [path, ...]")
        if not isinstance(forbid, list) or not forbid or not all(isinstance(v, str) for v in forbid):
            raise ArchitectureError(f"rule {rule_id} must declare forbidImports: [module, ...]")
        rules.append(
            Rule(
                id=rule_id,
                include=tuple(v.strip("/").replace("\\", "/") for v in include),
                forbid_imports=tuple(v for v in forbid),
                reason=str(item.get("reason", "")),
            )
        )
    return rules


def module_name(path: Path) -> str:
    relative = path.relative_to(REPO_ROOT / "core").with_suffix("")
    parts = list(relative.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def package_parts(path: Path) -> list[str]:
    parts = module_name(path).split(".")
    if path.name != "__init__.py":
        parts = parts[:-1]
    return parts


def iter_imports(path: Path) -> Iterable[tuple[str, int]]:
    """Yield (imported module, line) for absolute and relative imports."""
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    current_package = package_parts(path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            aliases = [alias.name for alias in node.names if alias.name != "*"]
            if node.level:
                trim = node.level - 1
                if trim > len(current_package):
                    continue
                base_parts = current_package[: len(current_package) - trim]
                if node.module:
                    base_parts = base_parts + node.module.split(".")
                base = ".".join(base_parts)
            else:
                base = node.module or ""
            if base:
                yield base, node.lineno
            # ``from atlas.engine import state`` is an import of atlas.engine.state even
            # though the AST only stores module="atlas.engine", name="state".
            for alias in aliases:
                candidate = f"{base}.{alias}" if base else alias
                yield candidate, node.lineno


def relative_posix(path: Path) -> str:
    # Policy paths are written relative to ``core`` (e.g. ``atlas/engine/state``).
    return path.relative_to(REPO_ROOT / "core").as_posix()


def rule_applies(rule: Rule, relative_file: str) -> bool:
    return any(
        relative_file == prefix or relative_file.startswith(f"{prefix}/")
        for prefix in rule.include
    )


def import_matches(imported: str, forbidden: tuple[str, ...]) -> bool:
    return any(imported == prefix or imported.startswith(f"{prefix}.") for prefix in forbidden)


def scan(rules: list[Rule]) -> list[Violation]:
    if not SOURCE_ROOT.is_dir():
        raise ArchitectureError(f"source tree not found: {SOURCE_ROOT}")
    violations: list[Violation] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        relative = relative_posix(path)
        applicable = [rule for rule in rules if rule_applies(rule, relative)]
        if not applicable:
            continue
        seen: set[tuple[str, str]] = set()
        try:
            imports = iter_imports(path)
        except (OSError, SyntaxError) as exc:
            raise ArchitectureError(f"cannot parse {relative}: {exc}") from exc
        for imported, line in imports:
            for rule in applicable:
                if not import_matches(imported, rule.forbid_imports):
                    continue
                key = (rule.id, imported)
                if key in seen:
                    continue
                seen.add(key)
                violations.append(Violation(rule=rule.id, file=relative, line=line, imported=imported))
    return violations


def load_baseline(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArchitectureError(f"cannot read baseline {path}: {exc}") from exc
    entries = raw.get("violations", []) if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
        raise ArchitectureError("architecture baseline must be a list of fingerprint strings")
    return set(entries)


def write_baseline(path: Path, violations: list[Violation]) -> None:
    payload = {
        "version": 1,
        "description": "Accepted architecture violations. Regenerate with python scripts/ci/architecture_check.py --update-baseline",
        "violations": sorted({item.fingerprint for item in violations}),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="architecture_check", description=__doc__)
    parser.add_argument("--policy", default=str(POLICY_PATH), help="policy JSON path")
    parser.add_argument("--baseline", default=str(BASELINE_PATH), help="accepted-violations JSON path")
    parser.add_argument("--update-baseline", action="store_true", help="rewrite the baseline file")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    try:
        rules = load_policy(Path(args.policy))
        violations = scan(rules)
        baseline = load_baseline(Path(args.baseline))
    except ArchitectureError as exc:
        print(f"architecture check: cannot run: {exc}", file=sys.stderr)
        return 2

    if args.update_baseline:
        write_baseline(Path(args.baseline), violations)
        print(f"architecture check: baseline updated with {len(violations)} accepted violation(s)")
        return 0

    new_violations = [item for item in violations if item.fingerprint not in baseline]
    stale = sorted(baseline - {item.fingerprint for item in violations})
    if args.json:
        print(
            json.dumps(
                {
                    "ok": not new_violations,
                    "newViolations": [
                        {"rule": item.rule, "file": item.file, "line": item.line, "imported": item.imported}
                        for item in new_violations
                    ],
                    "acceptedViolations": len(violations) - len(new_violations),
                    "staleBaselineEntries": len(stale),
                },
                indent=2,
            )
        )
    else:
        for item in new_violations:
            print(
                f"  {item.file}:{item.line}: {item.rule}: imports {item.imported}",
                file=sys.stderr,
            )
        if new_violations:
            print(
                f"architecture check: FAIL: {len(new_violations)} new import-boundary violation(s)",
                file=sys.stderr,
            )
        else:
            accepted = len(violations) - len(new_violations)
            suffix = f", {accepted} accepted baseline violation(s)" if accepted else ""
            print(f"architecture check: OK ({len(rules)} rules{suffix})")
        if stale:
            print(
                f"architecture check: note: {len(stale)} baseline entr(y/ies) no longer reproduce; "
                "run --update-baseline to shrink the baseline",
                file=sys.stderr,
            )
    return 1 if new_violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
