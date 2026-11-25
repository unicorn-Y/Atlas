"""The code-health ratchet: ``python -m scripts.code_health --check``.

Judge the head revision against a base revision. Each unit's cap is its own value on the
base revision when that value is already over target, otherwise the target; moved code
keeps its cap and existing violations, a copy is new code, and a violation waived with
``# health: allow <RULE> -- <why>`` on its own line does not count.

The ``ENFORCEMENT`` switch is read from ``main`` (or ``--enforcement-ref``), never from
the branch under test, so a pull request cannot relax its own check. When that ref does
not exist the run falls back to the worktree copy, records ``source=worktree-fallback``
and warns; ``--strict-enforcement`` turns that fallback into a failure.

``--check`` writes nothing. Exit codes: 0 pass (or advisory/off), 1 violations, 2 the
check could not run (missing ref, unreadable source, strict enforcement fallback).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.code_health.compare import (
    Change,
    Finding,
    apply_allows,
    compare,
    format_findings,
    verdict,
)
from scripts.code_health.config import parse_enforcement
from scripts.code_health.py_rules import measure_many

CONFIG_FILE = "scripts/code_health/config.py"


class GitError(RuntimeError):
    """A git command needed by the check failed."""


@dataclass(frozen=True)
class Enforcement:
    mode: str
    source: str
    detail: str = ""


def _git(repo: Path, *args: str, check: bool = True) -> str:
    process = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    if check and process.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {process.stderr.strip()}")
    return process.stdout


def repo_root(start: Path) -> Path:
    return Path(_git(start, "rev-parse", "--show-toplevel").strip())


def resolve_rev(repo: Path, rev: str) -> str:
    out = _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}", check=False).strip()
    if not out:
        raise GitError(f"unknown revision {rev!r}")
    return out


def default_base(repo: Path, tip: str = "HEAD") -> str:
    for ref in ("origin/main", "main"):
        out = _git(repo, "merge-base", tip, ref, check=False).strip()
        if out:
            return out
    raise GitError("no merge-base with origin/main or main; pass --base")


def read_file(repo: Path, rev: str | None, path: str) -> str | None:
    if rev is None:
        try:
            return (repo / path).read_text(encoding="utf-8-sig", errors="replace")
        except (FileNotFoundError, IsADirectoryError):
            return None
    process = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        cwd=repo,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if process.returncode != 0:
        return None
    return process.stdout.decode("utf-8-sig", errors="replace")


def _parse_name_status(out: str) -> list[Change]:
    fields = out.split("\0")
    changes: list[Change] = []
    index = 0
    while index < len(fields) and fields[index]:
        code = fields[index][0]
        if code in "RC":
            old, new = fields[index + 1], fields[index + 2]
            changes.append(Change("R" if code == "R" else "A", old if code == "R" else None, new))
            index += 3
            continue
        path = fields[index + 1]
        if code == "D":
            changes.append(Change("D", path, None))
        elif code == "A":
            changes.append(Change("A", None, path))
        else:
            changes.append(Change("M", path, path))
        index += 2
    return changes


def changed_files(repo: Path, base: str, head: str | None) -> list[Change]:
    args = ["diff", "--name-status", "-M", "-z", "--no-color", base]
    if head is not None:
        args.append(head)
    changes = _parse_name_status(_git(repo, *args))
    if head is None:
        untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
        changes.extend(Change("A", None, path) for path in untracked.split("\0") if path)
    return changes


def load_enforcement(repo: Path, ref: str | None = None) -> Enforcement:
    """Read the switch from ``ref`` (``main`` by default); fall back to the worktree copy."""
    candidates = [ref] if ref else ["main", "origin/main"]
    for candidate in candidates:
        text = _git(repo, "show", f"{candidate}:{CONFIG_FILE}", check=False)
        if text.strip():
            return Enforcement(parse_enforcement(text), str(candidate))
    try:
        text = (repo / CONFIG_FILE).read_text(encoding="utf-8-sig")
    except OSError as exc:
        return Enforcement("blocking", "worktree-fallback", f"config unreadable: {exc}")
    return Enforcement(
        parse_enforcement(text),
        "worktree-fallback",
        f"{', '.join(candidates)} has no {CONFIG_FILE}",
    )


def _measure_tree(
    repo: Path, rev: str | None, paths: list[str]
) -> dict[str, Any]:
    sources = {}
    for path in paths:
        text = read_file(repo, rev, path)
        if text is not None:
            sources[path] = text
    return measure_many(sources)


def run(
    repo: Path,
    base: str,
    head: str | None = None,
    *,
    enforcement_ref: str | None = None,
    as_json: bool = False,
    strict_enforcement: bool = False,
) -> int:
    started = time.monotonic()
    enforcement = load_enforcement(repo, enforcement_ref)
    if enforcement.mode == "off":
        _emit(
            f"code health: enforcement=off source={enforcement.source} (ENFORCEMENT in {CONFIG_FILE})",
            as_json,
            {"enforcement": enforcement.mode, "source": enforcement.source, "findings": []},
        )
        return 0
    base_sha = resolve_rev(repo, base)
    head_sha = resolve_rev(repo, head) if head else None
    changes = changed_files(repo, base_sha, head_sha)
    head_paths = sorted({change.new for change in changes if change.new and _in_scope(change.new)})
    base_paths = sorted({change.old for change in changes if change.old and _in_scope(change.old)})
    if not head_paths:
        _emit(
            "code health: no measured files changed",
            as_json,
            {"enforcement": enforcement.mode, "source": enforcement.source, "findings": []},
        )
        return 0
    base_measures = _measure_tree(repo, base_sha, base_paths)
    head_measures = _measure_tree(repo, head_sha, head_paths)
    findings = compare(base_measures, head_measures, changes)
    findings = apply_allows(findings, head_measures)
    blocking, advisory = verdict(findings)
    failed = bool(blocking) and enforcement.mode == "blocking"
    fallback_failed = strict_enforcement and enforcement.source == "worktree-fallback"
    elapsed = time.monotonic() - started
    payload = {
        "enforcement": enforcement.mode,
        "source": enforcement.source,
        "base": base_sha,
        "head": head_sha or "worktree",
        "blocking": blocking,
        "advisory": advisory,
        "findings": [_finding_payload(finding) for finding in findings],
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        body = format_findings(findings)
        if body:
            print(body)
        print(
            f"\ncode health: {len(head_paths)} files vs {base_sha[:12]}: "
            f"{blocking} blocking, {advisory} advisory; enforcement={enforcement.mode} "
            f"source={enforcement.source} ({elapsed:.1f}s)"
        )
        if enforcement.source == "worktree-fallback":
            message = (
                f"code health: ENFORCEMENT came from the worktree ({enforcement.detail}); "
                "main is unavailable, so a branch could relax its own check"
            )
            print(message, file=sys.stderr)
            if fallback_failed:
                print("code health: --strict-enforcement refuses the fallback", file=sys.stderr)
        if blocking:
            print(
                "Each unit keeps its own cap: its value on main when already over target, "
                "otherwise the target. New code meets the target; moved code keeps its cap. "
                "A reviewed exception goes on the line: "
                "`# health: allow <RULE> -- <why>`."
            )
        if blocking and not failed:
            print(f"advisory mode (ENFORCEMENT in {CONFIG_FILE}): not failing on the above.")
    if fallback_failed:
        return 2
    return 1 if failed else 0


def _in_scope(path: str) -> bool:
    from scripts.code_health.config import in_scope

    return in_scope(path)


def _finding_payload(finding: Finding) -> dict[str, Any]:
    return {
        "path": finding.path,
        "rule": finding.rule,
        "scope": finding.scope,
        "line": finding.line,
        "detail": finding.detail,
        "blocking": finding.blocking,
    }


def _emit(message: str, as_json: bool, payload: dict[str, Any]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(message)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code_health", description=__doc__)
    parser.add_argument("--base", help="base revision (default: merge-base of HEAD with main)")
    parser.add_argument("--head", help="head revision (default: the working tree)")
    parser.add_argument("--check", action="store_true", help="write nothing; the CI gate")
    parser.add_argument(
        "--enforcement-ref",
        help="git ref the ENFORCEMENT switch is read from (default: main)",
    )
    parser.add_argument(
        "--strict-enforcement",
        action="store_true",
        help="fail when the switch had to fall back to the worktree copy",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--repo", help="repository root (default: git root of the cwd)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    started = Path(args.repo) if args.repo else Path.cwd()
    try:
        repo = repo_root(started)
        head = resolve_rev(repo, args.head) if args.head else None
        base = resolve_rev(repo, args.base) if args.base else default_base(repo, head or "HEAD")
        return run(
            repo,
            base,
            head,
            enforcement_ref=args.enforcement_ref,
            as_json=args.json,
            strict_enforcement=args.strict_enforcement,
        )
    except GitError as exc:
        print(f"code health: {exc}", file=sys.stderr)
        return 2
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"code health: measurement tooling failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())