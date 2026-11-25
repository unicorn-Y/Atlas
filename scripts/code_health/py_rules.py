"""Python measurement and AST rules for the code-health ratchet.

A file is measured once per revision: its lines, its units (functions and classes) with
their metrics, and the fingerprint hits of the pattern rules. The comparison
(:mod:`scripts.code_health.compare`) then decides which units and violations the head
revision may keep.
"""

from __future__ import annotations

import ast
import hashlib
import io
import re
import tokenize
import warnings
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field

MODULE_SCOPE = "<module>"
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CLASSES = (ast.ClassDef,)
_BLOCKS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith, ast.Match)
_TRY_STAR = getattr(ast, "TryStar", None)
if _TRY_STAR is not None:  # Python 3.11+
    _BLOCKS = (*_BLOCKS, _TRY_STAR)

_ALLOW = re.compile(r"#\s*health:\s*allow\s+([A-Za-z][A-Za-z0-9_-]*)\s+--\s+(.+)")


@dataclass(frozen=True)
class Hit:
    """A pattern-rule fingerprint: never a line number, so edits above do not move it."""

    rule: str
    scope: str
    text: str


@dataclass
class Unit:
    qualname: str
    line: int
    end_line: int | None
    metrics: dict[str, int]
    body_hash: str
    parent: str | None = None


@dataclass
class FileMeasure:
    path: str
    lines: list[str] = field(default_factory=list)
    comments: dict[int, str] = field(default_factory=dict)
    units: dict[str, Unit] = field(default_factory=dict)
    metrics: dict[str, int] = field(default_factory=dict)
    hits: Counter[Hit] = field(default_factory=Counter)
    hit_lines: dict[Hit, list[int]] = field(default_factory=dict)
    error: str | None = None

    def source_line(self, line_no: int) -> str:
        if 1 <= line_no <= len(self.lines):
            return self.lines[line_no - 1]
        return ""

    def code_line(self, line_no: int) -> str:
        """The line without its comment and with whitespace normalised.

        This is a violation's identity: editing or dropping a comment (an allow
        directive included) never makes old debt look new.
        """
        line = self.source_line(line_no)
        comment = self.comments.get(line_no)
        if comment and comment in line:
            line = line[: line.rindex(comment)]
        return " ".join(line.split())

    def add_hit(self, rule: str, scope: str, line_no: int) -> None:
        hit = Hit(rule, scope, self.code_line(line_no))
        self.hits[hit] += 1
        self.hit_lines.setdefault(hit, []).append(line_no)


def _child_blocks(node: ast.AST):
    for name in ("body", "orelse", "finalbody"):
        yield getattr(node, name, None) or []
    for handler in getattr(node, "handlers", None) or []:
        yield handler.body
    for case in getattr(node, "cases", None) or []:
        yield case.body


def nesting_depth(statements: list[ast.stmt], depth: int = 0) -> int:
    """Deepest nested control-flow block inside one function body."""
    deepest = depth
    for statement in statements:
        if isinstance(statement, (*_FUNCS, *_CLASSES)) or not isinstance(statement, _BLOCKS):
            continue
        for index, block in enumerate(_child_blocks(statement)):
            # `elif` is an If alone in orelse starting at the same column as its parent.
            is_elif = (
                isinstance(statement, ast.If)
                and index == 1
                and len(block) == 1
                and isinstance(block[0], ast.If)
                and block[0].col_offset == statement.col_offset
            )
            deepest = max(deepest, nesting_depth(block, depth if is_elif else depth + 1))
    return deepest


def body_hash(node: ast.AST) -> str:
    """Name-independent hash: a function moved or renamed unchanged keeps its cap."""
    dumped = ast.dump(node, annotate_fields=False)
    name = getattr(node, "name", "")
    if name:
        dumped = dumped.replace(repr(name), "''")
    return hashlib.sha1(dumped.encode("utf-8")).hexdigest()[:16]


def _first_line(node: ast.AST) -> int:
    """A def/class starts at its first decorator: decorators move with the unit."""
    return min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])


class _Collector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: list[str] = []
        self.func_stack: list[str] = []
        self.units: dict[str, Unit] = {}
        self.seen: set[str] = set()
        self.total_lines: dict[str, int] = {}
        self._class_methods: dict[str, int] = {}

    def _qualname(self, name: str) -> str:
        base = ".".join([*self.stack, name])
        qual, ordinal = base, 1
        while qual in self.seen:
            ordinal += 1
            qual = f"{base}#{ordinal}"
        self.seen.add(qual)
        return qual

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qual = self._qualname(node.name)
        methods = sum(
            1 for statement in node.body if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        )
        self.units[qual] = Unit(
            qualname=qual,
            line=node.lineno,
            end_line=node.end_lineno,
            metrics={"CLASS_METHODS": methods},
            body_hash=body_hash(node),
            parent=self.func_stack[-1] if self.func_stack else None,
        )
        self.stack.append(qual.rsplit(".", 1)[-1])
        self.generic_visit(node)
        self.stack.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qual = self._qualname(node.name)
        end = node.end_lineno or node.lineno
        first = _first_line(node)
        total = end - first + 1
        self.total_lines[qual] = total
        self.units[qual] = Unit(
            qualname=qual,
            line=node.lineno,
            end_line=end,
            metrics={"FUNC_LINES": total, "NESTING": nesting_depth(node.body)},
            body_hash=body_hash(node),
            parent=self.func_stack[-1] if self.func_stack else None,
        )
        self.stack.append(qual.rsplit(".", 1)[-1])
        self.func_stack.append(qual)
        self.generic_visit(node)
        self.func_stack.pop()
        self.stack.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function


def _scope_index(units: Mapping[str, Unit]) -> tuple[list[tuple[int, int, str]], list[int]]:
    spans = sorted(
        ((unit.line, unit.end_line, qual) for qual, unit in units.items() if unit.end_line is not None),
        key=lambda span: (span[0], -(span[1] or span[0])),
    )
    starts = [span[0] for span in spans]
    return spans, starts


def _scope_for(spans: list[tuple[int, int, str]], starts: list[int], line: int) -> str:
    best = MODULE_SCOPE
    best_size: int | None = None
    for start, end, qual in spans[: bisect_right(starts, line)]:
        if start <= line <= (end or start):
            size = (end or start) - start
            if best_size is None or size <= best_size:
                best, best_size = qual, size
    return best


def _comments(text: str) -> dict[int, str]:
    comments: dict[int, str] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                comments[token.start[0]] = comments.get(token.start[0], "") + token.string
    except (tokenize.TokenError, SyntaxError):
        pass
    return comments


def _is_mutable_default(node: ast.AST) -> bool:
    if isinstance(node, (ast.List, ast.Dict, ast.Set)):
        return True
    return bool(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"list", "dict", "set", "bytearray"}
    )


def _pattern_hits(tree: ast.Module, measure: FileMeasure) -> None:
    spans, starts = _scope_index(measure.units)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            measure.add_hit(
                "BARE_EXCEPT",
                _scope_for(spans, starts, node.lineno),
                node.lineno,
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = [*node.args.defaults, *node.args.kw_defaults]
            for default in defaults:
                if default is None or not _is_mutable_default(default):
                    continue
                measure.add_hit(
                    "MUTABLE_DEFAULT",
                    _scope_for(spans, starts, default.lineno),
                    default.lineno,
                )


def scan_source(path: str, text: str) -> FileMeasure:
    """Measure one Python source; an unparseable file records ``error`` instead of findings."""
    measure = FileMeasure(path=path, lines=text.splitlines())
    measure.metrics["FILE_LINES"] = len(measure.lines)
    measure.comments = _comments(text)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text)
    except SyntaxError as exc:
        measure.error = f"does not parse: {exc.msg} (line {exc.lineno})"
        return measure
    collector = _Collector()
    collector.visit(tree)
    for unit in collector.units.values():
        if unit.parent is not None and unit.qualname in collector.total_lines:
            parent = collector.units[unit.parent]
            parent.metrics["FUNC_LINES"] -= collector.total_lines[unit.qualname]
    measure.units = collector.units
    _pattern_hits(tree, measure)
    return measure


def measure_many(sources: Mapping[str, str]) -> dict[str, FileMeasure]:
    """Measure ``{path: text}`` in one pass (no disk access, no external tools)."""
    return {path: scan_source(path, text) for path, text in sources.items()}


def allowed_reason(measure: FileMeasure, line: int, rule: str) -> str | None:
    """The ``-- why`` of a ``# health: allow <RULE> -- <why>`` on this line, if any."""
    comment = measure.comments.get(line, "")
    for match in _ALLOW.finditer(comment):
        if match.group(1) == rule and match.group(2).strip():
            return match.group(2).strip()
    return None


__all__ = [
    "MODULE_SCOPE",
    "FileMeasure",
    "Hit",
    "Unit",
    "allowed_reason",
    "body_hash",
    "measure_many",
    "nesting_depth",
    "scan_source",
]