"""Analysis entry point: registry assembly, pre-checks and recursive passes."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from . import anti_bypass, windows_hardline
from .anti_bypass import SHELL_NAMES
from .context import AnalysisContext
from .model import SEVERITY_RANK, ApprovalAssessment, BypassFinding, Dimension
from .parser_budget import (
    MAX_ANALYSIS_DEPTH,
    MAX_SEPARATOR_FREE_CHARS,
    MAX_SUBSTITUTION_DEPTH,
    BudgetGuard,
    ParserBudget,
    ParserBudgetExceeded,
)
from .tokenizer import ScanResult, Token, tokenize

_ORDER: tuple[str, ...] = (
    "ansi_c_quoting",
    "env_word_splitting",
    "pipe_launcher",
    "quoted_newline",
    "unicode_obfuscation",
    "git_dangerous_options",
    "wmic_remote_create",
    "powershell_encoded",
    "windows_lolbin",
    "cmd_escape_obfuscation",
    "cmd_c_chain",
    "wrapper_peel",
    "command_substitution",
    "encoding_obfuscation",
    "setuid_chmod",
    "raw_disk_write",
    "root_recursive_delete",
    "fork_bomb",
    "privilege_escalation",
    "proc_mem_access",
    "ld_preload",
    "netcat_exec",
    "socat_exec",
    "inline_interpreter",
    "disk_format",
    "system_power_control",
    "download_then_run",
    "parser_incomplete",
)

_BY_ID: dict[str, Dimension] = {
    dimension.id: dimension for dimension in (*anti_bypass.DIMENSIONS, *windows_hardline.DIMENSIONS)
}
_unknown = set(_ORDER) - set(_BY_ID)
_missing = set(_BY_ID) - set(_ORDER)
if _unknown or _missing:  # pragma: no cover - registry integrity guard
    raise RuntimeError(
        f"dimension registry drift: unknown={sorted(_unknown)} missing={sorted(_missing)}"
    )

DIMENSIONS: tuple[Dimension, ...] = tuple(_BY_ID[dimension_id] for dimension_id in _ORDER)
if len(DIMENSIONS) != 28:  # pragma: no cover - registry integrity guard
    raise RuntimeError(f"expected 28 dimensions, registered {len(DIMENSIONS)}")

_CONTROL_CHARS = frozenset(chr(code) for code in range(0x20)) - {"\n", "\r", "\t"}
_IFS_RE = re.compile(r"\$\{IFS[^}]{0,64}\}|\$IFS\b")
_LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")
_ESCAPE_RE = re.compile(r"\\([^\n])")
_UNRESOLVED_RE = re.compile(r"\$(?:\{|[A-Za-z_@*])")


def _substitution_depth(text: str) -> int:
    """Deepest unquoted ``$(`` nesting, approximated linearly (no budget charge)."""
    depth = deepest = 0
    quote: str | None = None
    index = 0
    n = len(text)
    while index < n:
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "`":
            end = text.find("`", index + 1)
            index = n if end < 0 else end + 1
            continue
        if char == "$" and index + 1 < n and text[index + 1] == "(":
            depth += 1
            deepest = max(deepest, depth)
            index += 2
            continue
        if char == ")" and depth:
            depth -= 1
        index += 1
    return deepest


def _structural_findings(text: str, budget: ParserBudget) -> list[tuple[str, str]]:
    """Fail-closed reasons that do not depend on tokenization."""
    structural: list[tuple[str, str]] = []
    if "\x00" in text:
        structural.append(("critical", "embedded NUL byte in command text"))
    if any(char in _CONTROL_CHARS for char in text):
        structural.append(("high", "ASCII control characters in command text"))
    if len(text) > MAX_SEPARATOR_FREE_CHARS and not any(char in text for char in ";&|\n"):
        raise ParserBudgetExceeded("separator-free command length limit")
    if "$(" in text and len(text) >= 32:
        if _substitution_depth(text) > MAX_SUBSTITUTION_DEPTH:
            raise ParserBudgetExceeded("substitution nesting limit")
    return structural


def _unresolved_command_word(ctx: AnalysisContext, segment) -> Token | None:
    for _, token in ctx.program_positions(segment):
        text = token.text
        if "\ufffd" in text or _UNRESOLVED_RE.search(text):
            return token
    return None


def _heredoc_payloads(ctx: AnalysisContext, guard: BudgetGuard) -> list[str]:
    """Code a heredoc body contributes.

    A shell consumer executes the whole body. An unquoted delimiter also
    expands ``$(...)``/backticks next to the redirecting command, so those
    substitutions are payloads even when a non-shell consumer (``cat``) only
    prints the text. A quoted delimiter disables expansion entirely.
    """
    payloads: list[str] = []
    for heredoc in ctx.scan.heredocs:
        consumer = (
            ctx.scan.segments[heredoc.consumer]
            if 0 <= heredoc.consumer < len(ctx.scan.segments)
            else None
        )
        names = ctx.program_names(consumer) if consumer is not None else ()
        shell_consumer = any(name in SHELL_NAMES for name in names)
        if shell_consumer:
            payloads.append(heredoc.body)
            continue
        if heredoc.quoted:
            continue
        body_scan = tokenize(heredoc.body, guard)
        payloads.extend(
            substitution.body
            for substitution in body_scan.substitutions
            if substitution.body.strip()
        )
    return payloads


def _run_pass(
    text: str,
    depth: int,
    guard: BudgetGuard,
    budget: ParserBudget,
    findings: list[BypassFinding],
    cwd: str | None,
) -> ScanResult:
    structural = _structural_findings(text, budget)
    scan = tokenize(text, guard)
    ctx = AnalysisContext(raw=text, scan=scan, guard=guard, cwd=cwd, depth=depth)

    if scan.unterminated_quote:
        structural.append(("critical", "unterminated shell quote"))
    if scan.unterminated_substitution:
        structural.append(("critical", "unterminated command substitution"))
    if scan.unterminated_heredoc:
        structural.append(("high", "unterminated heredoc body"))
    for segment in scan.segments:
        unresolved = _unresolved_command_word(ctx, segment)
        if unresolved is not None:
            structural.append(
                ("high", f"command word {unresolved.text!r} is not statically resolvable")
            )

    payloads: list[str] = []
    for substitution in scan.substitutions:
        if substitution.body.strip():
            payloads.append(substitution.body)
    for segment in scan.segments:
        payloads.extend(part for part in ctx.carrier_payloads(segment) if part.strip())
    payloads.extend(part for part in _heredoc_payloads(ctx, guard) if part.strip())

    if payloads and depth >= MAX_ANALYSIS_DEPTH:
        structural.append(("critical", "substitution/carrier nesting exceeds the analysis limit"))

    ctx.structural = tuple(structural)
    for dimension in DIMENSIONS:
        for severity, detail in dimension.probe(ctx):
            findings.append(BypassFinding(dimension.id, severity, detail))

    if depth >= MAX_ANALYSIS_DEPTH:
        return scan

    seen_payloads = set()
    for payload in payloads:
        if payload in seen_payloads or payload == text:
            continue
        seen_payloads.add(payload)
        guard.check_time()
        _run_pass(payload, depth + 1, guard, budget, findings, cwd)
    return scan


def _normalize(raw: str, scan: ScanResult | None) -> str:
    text = raw.replace("\x00", "")
    if scan is not None:
        for start, end, decoded, _escaped in sorted(scan.ansi_c_spans, reverse=True):
            text = text[:start] + decoded + text[end:]
    text = _IFS_RE.sub(" ", text)
    text = _LINE_CONTINUATION_RE.sub("", text)
    text = unicodedata.normalize("NFKC", text)
    text = _ESCAPE_RE.sub(r"\1", text)
    text = text.replace("''", "").replace('""', "")
    return " ".join(text.split())


def _dedupe(findings: Iterable[BypassFinding]) -> list[BypassFinding]:
    seen: dict[tuple[str, str], BypassFinding] = {}
    order: list[BypassFinding] = []
    for finding in findings:
        key = (finding.dimension, finding.detail)
        if key in seen:
            continue
        seen[key] = finding
        order.append(finding)
    return order


def analyze_command(
    command: str,
    *,
    cwd: str | None = None,
    budget: ParserBudget | None = None,
) -> ApprovalAssessment:
    """Analyze one shell command text and return a fail-closed assessment.

    ``cwd`` is accepted for interface parity with the approval service; the
    analyzer itself does not read the filesystem. ``budget`` bounds the work of
    this call (characters, tokens, wall-clock seconds).
    """
    raw = command if isinstance(command, str) else str(command)
    effective_budget = budget if budget is not None else ParserBudget()
    guard = BudgetGuard(effective_budget)
    findings: list[BypassFinding] = []
    top_scan: ScanResult | None = None
    try:
        if effective_budget.max_seconds <= 0:
            raise ParserBudgetExceeded("time budget exhausted")
        top_scan = _run_pass(raw, 0, guard, effective_budget, findings, cwd)
        guard.check_time(force=True)
    except ParserBudgetExceeded as exc:
        findings.append(
            BypassFinding("parser_incomplete", "critical", f"parser budget exhausted: {exc.reason}")
        )
    except RecursionError:
        findings.append(
            BypassFinding("parser_incomplete", "critical", "parser recursion limit reached")
        )

    deduped = _dedupe(findings)
    fail_closed = any(finding.dimension == "parser_incomplete" for finding in deduped)
    highest = max((SEVERITY_RANK.get(finding.severity, 0) for finding in deduped), default=-1)
    if fail_closed or highest >= SEVERITY_RANK["high"]:
        verdict = "deny"
    elif deduped:
        verdict = "review"
    else:
        verdict = "allow"

    classes = sorted(
        {
            dimension.dangerous_class
            for finding in deduped
            if (dimension := _BY_ID.get(finding.dimension)) is not None
            and dimension.dangerous_class
        }
    )

    tokens: tuple[str, ...] = ()
    if top_scan is not None:
        tokens = tuple(token.text for segment in top_scan.segments for token in segment.tokens)

    return ApprovalAssessment(
        raw=raw,
        normalized=_normalize(raw, top_scan),
        tokens=tokens,
        verdict=verdict,
        fail_closed=fail_closed,
        findings=tuple(deduped),
        dangerous_classes=tuple(classes),
    )


__all__ = ["DIMENSIONS", "analyze_command"]
