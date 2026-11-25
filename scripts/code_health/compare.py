"""Base vs head: the ratchet verdict.

Every unit has its own cap: a function, class or file already over its target may not
grow past the value it has on the base revision; anything new must meet the target.
Pattern rules compare multisets of fingerprints, so fixing one violation and adding
another still fails.

Code that moves keeps its cap and its existing violations. Head units are matched to
base units one-to-one, in this order:

1. same file, same name, same body (unchanged code; reserved first, so a copy is new);
2. same file, same body (a rename, or an anonymous callback whose ordinal shifted);
3. any file, same body, when the origin's name is gone from its own file (a real move);
4. same file, same name (edited in place), pairing repeated names by body similarity;
5. another file, same name, similar body (moved AND edited), only when the name is gone
   from its origin file and exactly one unit of that name left and one arrived unmatched.

An occurrence of a pattern rule is old only if it still sits where it was: inside a unit
whose body is unchanged (passes 1-3, so moves and renames keep their debt), or on a line
that survives from the base file compared without comments or whitespace. An identical
violation re-added on a new line is new debt, even in the same function as one that was
removed. A copy is never a move: the origin survives, so a copy's violations are new.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher

from scripts.code_health.config import RULES_BY_ID, TARGETS
from scripts.code_health.py_rules import (
    MODULE_SCOPE,
    FileMeasure,
    Hit,
    Unit,
    allowed_reason,
)

Key = tuple[str, str]  # (path, qualname)
SIMILAR = 0.6
_ORDINAL = re.compile(r"#\d+$")
_MAX_PAIRS = 250_000


@dataclass(frozen=True)
class Change:
    status: str  # A, M, D, R
    old: str | None
    new: str | None


@dataclass
class Finding:
    path: str
    rule: str
    scope: str
    line: int
    detail: str
    blocking: bool = True
    allowed_reason: str | None = None


def _base_name(qual: str) -> str:
    return _ORDINAL.sub("", qual)


def _span(unit: Unit) -> range | None:
    if unit.end_line is None:
        return None
    return range(unit.line, unit.end_line + 1)


def _code(measure: FileMeasure, unit: Unit) -> tuple[str, ...] | None:
    span = _span(unit)
    if span is None:
        return None
    return tuple(code for line in span if (code := measure.code_line(line)))


def _similarity(old: tuple[str, ...] | None, new: tuple[str, ...] | None) -> float | None:
    if old is None or new is None:
        return None
    matcher = SequenceMatcher(None, old, new, autojunk=False)
    if matcher.real_quick_ratio() < SIMILAR or matcher.quick_ratio() < SIMILAR:
        return 0.0
    return matcher.ratio()


class _Matcher:
    def __init__(
        self,
        base: dict[str, FileMeasure],
        head: dict[str, FileMeasure],
        base_of: dict[str, str | None],
        head_of: dict[str, str | None],
    ) -> None:
        self.base, self.head = base, head
        self.base_of, self.head_of = base_of, head_of
        self.taken: set[Key] = set()
        self.match: dict[Key, tuple[str, Unit]] = {}
        self.same_body: set[Key] = set()
        self.by_hash: dict[str, list[tuple[str, Unit]]] = defaultdict(list)
        for bpath, measure in sorted(base.items()):
            for unit in measure.units.values():
                self.by_hash[unit.body_hash].append((bpath, unit))

    def _base_file(self, hpath: str) -> tuple[str | None, FileMeasure | None]:
        bpath = self.base_of.get(hpath, hpath)
        return bpath, (self.base.get(bpath) if bpath else None)

    def _name_gone(self, bpath: str, qual: str) -> bool:
        if "<anon>" in qual:
            return True
        hpath = self.head_of.get(bpath, bpath)
        head_file = self.head.get(hpath) if hpath else None
        return head_file is None or qual not in head_file.units

    def _claim(self, key: Key, origin: tuple[str, Unit]) -> None:
        self.match[key] = origin
        self.taken.add((origin[0], origin[1].qualname))

    def _free(self, bpath: str | None, qual: str) -> bool:
        return bpath is not None and (bpath, qual) not in self.taken

    def run(self) -> dict[Key, tuple[str, Unit]]:
        pending = [
            (hpath, qual, unit)
            for hpath, measure in sorted(self.head.items())
            for qual, unit in measure.units.items()
        ]
        for step in (self._same_unchanged, self._same_file_body, self._moved_body):
            pending = [item for item in pending if not step(*item)]
        self.same_body = set(self.match)
        self._same_name(pending)
        self._moved_edited([item for item in pending if (item[0], item[1]) not in self.match])
        return self.match

    def _same_unchanged(self, hpath: str, qual: str, unit: Unit) -> bool:
        bpath, base_file = self._base_file(hpath)
        prior = base_file.units.get(qual) if base_file else None
        if bpath is None or prior is None or prior.body_hash != unit.body_hash:
            return False
        if not self._free(bpath, qual):
            return False
        self._claim((hpath, qual), (bpath, prior))
        return True

    def _same_file_body(self, hpath: str, qual: str, unit: Unit) -> bool:
        bpath, _ = self._base_file(hpath)
        for opath, origin in self.by_hash.get(unit.body_hash, []):
            if opath == bpath and self._free(opath, origin.qualname):
                self._claim((hpath, qual), (opath, origin))
                return True
        return False

    def _moved_body(self, hpath: str, qual: str, unit: Unit) -> bool:
        for opath, origin in self.by_hash.get(unit.body_hash, []):
            if self._free(opath, origin.qualname) and self._name_gone(opath, origin.qualname):
                self._claim((hpath, qual), (opath, origin))
                return True
        return False

    def _same_name(self, pending: list[tuple[str, str, Unit]]) -> None:
        groups: dict[tuple[str, str], list[tuple[str, Unit]]] = defaultdict(list)
        for hpath, qual, unit in pending:
            groups[(hpath, _base_name(qual))].append((qual, unit))
        by_name: dict[str, dict[str, list[tuple[str, Unit]]]] = {}
        for (hpath, name), heads in sorted(groups.items()):
            bpath, base_file = self._base_file(hpath)
            if bpath is None or base_file is None:
                continue
            if bpath not in by_name:
                by_name[bpath] = defaultdict(list)
                for qual, unit in base_file.units.items():
                    by_name[bpath][_base_name(qual)].append((qual, unit))
            olds = [(q, unit) for q, unit in by_name[bpath].get(name, []) if self._free(bpath, q)]
            if len(heads) > 1 or len(olds) > 1:
                heads, olds = self._pair_similar(hpath, bpath, heads, olds)
            if len(heads) == 1 and len(olds) == 1:
                self._claim((hpath, heads[0][0]), (bpath, olds[0][1]))

    def _pair_similar(
        self,
        hpath: str,
        bpath: str,
        heads: list[tuple[str, Unit]],
        olds: list[tuple[str, Unit]],
    ) -> tuple[list[tuple[str, Unit]], list[tuple[str, Unit]]]:
        head_file, base_file = self.head[hpath], self.base[bpath]
        new_code = [_code(head_file, unit) for _, unit in heads]
        old_code = [_code(base_file, unit) for _, unit in olds]
        if None in new_code or None in old_code or len(heads) * len(olds) > _MAX_PAIRS:
            old_by_qual = dict(olds)
            for qual, _ in heads:
                if qual in old_by_qual:
                    self._claim((hpath, qual), (bpath, old_by_qual[qual]))
            return [], []
        scored = sorted(
            (-(_similarity(old, new) or 0.0), hi, oi)
            for hi, new in enumerate(new_code)
            for oi, old in enumerate(old_code)
        )
        paired_heads: set[int] = set()
        paired_olds: set[int] = set()
        for negative, hi, oi in scored:
            if -negative >= SIMILAR and hi not in paired_heads and oi not in paired_olds:
                paired_heads.add(hi)
                paired_olds.add(oi)
                self._claim((hpath, heads[hi][0]), (bpath, olds[oi][1]))
        return (
            [item for index, item in enumerate(heads) if index not in paired_heads],
            [item for index, item in enumerate(olds) if index not in paired_olds],
        )

    def _moved_edited(self, pending: list[tuple[str, str, Unit]]) -> None:
        gone: dict[str, list[tuple[str, Unit]]] = defaultdict(list)
        for bpath, base_file in sorted(self.base.items()):
            hpath = self.head_of.get(bpath, bpath)
            head_file = self.head.get(hpath) if hpath else None
            left = {_base_name(qual) for qual in head_file.units} if head_file else set()
            for qual, unit in base_file.units.items():
                if self._free(bpath, qual) and _base_name(qual) not in left:
                    gone[_base_name(qual)].append((bpath, unit))
        arrived: dict[str, list[tuple[str, str, Unit]]] = defaultdict(list)
        for hpath, qual, unit in pending:
            arrived[_base_name(qual)].append((hpath, qual, unit))
        for name, heads in sorted(arrived.items()):
            olds = gone.get(name, [])
            if len(heads) != 1 or len(olds) != 1:
                continue
            (hpath, qual, unit), (bpath, origin) = heads[0], olds[0]
            score = _similarity(_code(self.base[bpath], origin), _code(self.head[hpath], unit))
            if score is not None and score >= SIMILAR:
                self._claim((hpath, qual), (bpath, origin))


def _file_findings(path: str, head_file: FileMeasure, base_file: FileMeasure | None) -> list[Finding]:
    if head_file.error:
        return [
            Finding(
                path,
                "MEASURE",
                MODULE_SCOPE,
                1,
                f"could not be measured: {head_file.error}",
            )
        ]
    lines = head_file.metrics.get("FILE_LINES", 0)
    target = TARGETS["FILE_LINES"]
    if lines <= target:
        return []
    base_lines = base_file.metrics.get("FILE_LINES", 0) if base_file else 0
    if lines <= max(target, base_lines):
        return []
    if base_file is None:
        detail = f"file {lines} lines > target {target} (new code must meet the target)"
    elif base_lines <= target:
        detail = f"file {lines} lines > target {target} (was {base_lines})"
    else:
        detail = (
            f"file {lines} lines > {base_lines}, its value on main "
            f"(over target {target}: it may only go down)"
        )
    return [Finding(path, "FILE_LINES", MODULE_SCOPE, 1, detail)]


def _unit_findings(
    path: str, head_file: FileMeasure, match: dict[Key, tuple[str, Unit]]
) -> list[Finding]:
    findings: list[Finding] = []
    for qual, unit in head_file.units.items():
        origin = match.get((path, qual))
        prior = origin[1] if origin else None
        for metric, value in unit.metrics.items():
            target = TARGETS[metric]
            if value <= target:
                continue
            was = prior.metrics.get(metric) if prior else None
            if value > max(target, was or 0):
                findings.append(Finding(path, metric, qual, unit.line, _detail(value, target, was, metric)))
    return findings


def _detail(value: int, target: int, was: int | None, what: str) -> str:
    if was is None:
        return f"{what} {value} > target {target} (new code must meet the target)"
    if was <= target:
        return f"{what} {value} > target {target} (was {was})"
    return f"{what} {value} > {was}, its value on main (over target {target}: it may only go down)"


def _owners(
    head_of: dict[str, str | None], match: dict[Key, tuple[str, Unit]]
) -> Callable[[str, str], tuple[str | None, str]]:
    owner = {
        (opath, origin.qualname): (hpath, qual)
        for (hpath, qual), (opath, origin) in match.items()
    }

    def resolve(bpath: str, scope: str) -> tuple[str | None, str]:
        if (bpath, scope) in owner:
            return owner[(bpath, scope)]
        return head_of.get(bpath, bpath), scope

    return resolve


def _owned_base_hits(
    base: dict[str, FileMeasure], owner_of: Callable[[str, str], tuple[str | None, str]]
) -> dict[str, Counter[Hit]]:
    owned: dict[str, Counter[Hit]] = defaultdict(Counter)
    for bpath, base_file in base.items():
        for hit, count in base_file.hits.items():
            hpath, scope = owner_of(bpath, hit.scope)
            if hpath is None:
                continue
            owned[hpath][Hit(hit.rule, scope, hit.text)] += count
    return owned


def _line_survival(head_file: FileMeasure | None, base_file: FileMeasure | None) -> tuple[set[int], set[int]]:
    if head_file is None or base_file is None or not (head_file.hit_lines or base_file.hit_lines):
        return set(), set()
    old = [base_file.code_line(n) for n in range(1, len(base_file.lines) + 1)]
    new = [head_file.code_line(n) for n in range(1, len(head_file.lines) + 1)]
    blocks = SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
    kept = {block.b + i + 1 for block in blocks for i in range(block.size)}
    survived = {block.a + i + 1 for block in blocks for i in range(block.size)}
    return kept, survived


def _moved_unit_lines(
    base: dict[str, FileMeasure],
    head: dict[str, FileMeasure],
    base_of: dict[str, str | None],
    match: dict[Key, tuple[str, Unit]],
    same_body: set[Key],
) -> dict[str, set[int]]:
    """Head lines of a unit moved to another file AND edited that match its origin."""
    kept: dict[str, set[int]] = defaultdict(set)
    for (hpath, qual), (opath, origin) in match.items():
        if (hpath, qual) in same_body or opath == base_of.get(hpath, hpath):
            continue
        head_file, base_file = head[hpath], base[opath]
        if not head_file.hit_lines:
            continue
        new_span = _span(head_file.units[qual])
        old_span = _span(origin)
        if new_span is None or old_span is None:
            continue
        old = [base_file.code_line(n) for n in old_span]
        new = [head_file.code_line(n) for n in new_span]
        for block in SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks():
            kept[hpath].update(new_span[block.b + i] for i in range(block.size))
    return kept


def _hit_findings(path: str, split: dict[Hit, tuple[list[int], list[int]]], credit: Counter[Hit]) -> list[Finding]:
    findings: list[Finding] = []
    for hit, (old, fresh) in sorted(
        split.items(), key=lambda item: min(item[1][0] + item[1][1], default=0)
    ):
        extra = max(0, len(old) - credit.get(hit, 0))
        rule = RULES_BY_ID[hit.rule]
        lines = list(fresh)
        if extra:
            lines += old[len(old) - extra :]
        for line in sorted(lines):
            findings.append(Finding(path, hit.rule, hit.scope, line, rule.title))
    return findings


def compare(
    base: Mapping[str, FileMeasure],
    head: Mapping[str, FileMeasure],
    changes: list[Change],
) -> list[Finding]:
    """Judge ``head`` against ``base``; both sides are measured trees keyed by path."""
    base_units = dict(base)
    head_units = dict(head)
    base_of = {change.new: change.old for change in changes if change.new and change.old}
    head_of = {change.old: change.new for change in changes if change.old and change.new}
    matcher = _Matcher(base_units, head_units, base_of, head_of)
    match = matcher.run()
    owner_of = _owners(head_of, match)
    owned = _owned_base_hits(base_units, owner_of)
    moved_kept = _moved_unit_lines(base_units, head_units, base_of, match, matcher.same_body)

    findings: list[Finding] = []
    for path in sorted(head_units):
        head_file = head_units[path]
        bpath = base_of.get(path, path)
        base_file = base_units.get(bpath) if bpath else None
        findings += _file_findings(path, head_file, base_file)
        findings += _unit_findings(path, head_file, match)
        kept, _survived = _line_survival(head_file, base_file)
        kept |= moved_kept.get(path, set())
        unchanged = {qual for hpath, qual in matcher.same_body if hpath == path}
        split: dict[Hit, tuple[list[int], list[int]]] = {}
        for hit, lines in head_file.hit_lines.items():
            if hit.scope in unchanged:
                split[hit] = (list(lines), [])
            else:
                split[hit] = (
                    [line for line in lines if line in kept],
                    [line for line in lines if line not in kept],
                )
        findings += _hit_findings(path, split, owned.get(path, Counter()))
    return findings


def apply_allows(findings: list[Finding], head: Mapping[str, FileMeasure]) -> list[Finding]:
    """Drop findings waived by a real ``# health: allow <RULE> -- <why>`` comment."""
    kept: list[Finding] = []
    for finding in findings:
        measure = head.get(finding.path)
        reason = allowed_reason(measure, finding.line, finding.rule) if measure else None
        if reason:
            continue
        kept.append(finding)
    return kept


def verdict(findings: list[Finding]) -> tuple[int, int]:
    """``(blocking, advisory)`` counts; an allowed finding never reaches this list."""
    blocking = sum(1 for finding in findings if finding.blocking)
    return blocking, len(findings) - blocking


def format_findings(findings: list[Finding]) -> str:
    if not findings:
        return ""
    lines = []
    for finding in sorted(findings, key=lambda item: (item.path, item.line, item.rule)):
        rule = RULES_BY_ID.get(finding.rule)
        fix = f" | fix: {rule.fix}" if rule else ""
        lines.append(
            f"{finding.path}:{finding.line}: {finding.rule} {finding.scope}: "
            f"{finding.detail}{fix}"
        )
    return "\n".join(lines)


__all__ = [
    "Change",
    "Finding",
    "apply_allows",
    "compare",
    "format_findings",
    "verdict",
]