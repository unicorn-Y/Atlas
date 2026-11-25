"""Mine approval history into ranked ``command_allowlist`` proposals.

Nothing here writes to disk: :meth:`ApprovalAllowlistSuggester.suggest` returns
proposal objects and the caller asks the user before persisting anything.

Two independent safety filters keep destructive commands out of the output:

* only commands the analyzer rates ``allow`` (parsed fully, zero findings) are
  eligible at all; ``block``/``denial``/``denied`` result kinds are not implied
  consent and are dropped before analysis;
* :data:`_UNSAFE_CLASS_PATTERNS` is a second, description-level filter, and
  :data:`_UNSAFE_ROOT_BINARIES` forbids dangerous programs from anchoring a
  glob, even if a record somehow survived the analyzer.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .analyzer import analyze_command
from .model import ApprovalAssessment
from .parser_budget import ParserBudgetExceeded
from .tokenizer import tokenize

#: Result kinds that mean the command never ran with user consent. Kept
#: broader than the three documented spellings so a denial recorded as
#: ``rejected``/``timeout``/``cancelled`` cannot count as agreement either.
NON_CONSENT_RESULT_KINDS = frozenset(
    {
        "block",
        "blocked",
        "denial",
        "denied",
        "deny",
        "rejected",
        "reject",
        "cancel",
        "cancelled",
        "canceled",
        "timeout",
        "timed_out",
        "fail_closed",
        "failed",
        "error",
        "pending",
        "pending_approval",
        "approval_required",
    }
)

#: Dangerous-class descriptions that are never proposed, whatever the
#: frequency. Deliberately conservative: a missed benign proposal costs one
#: manual edit, a destructive one costs data.
_UNSAFE_CLASS_PATTERNS: tuple[str, ...] = (
    r"delete",
    r"remove",
    r"destro",
    r"wipe",
    r"truncate",
    r"format",
    r"\bdisk\b",
    r"block device",
    r"\bdd\b",
    r"\bmkfs\b",
    r"fork bomb",
    r"kill",
    r"shutdown",
    r"reboot",
    r"power",
    r"privilege",
    r"\bsudo\b",
    r"\bsu\b",
    r"credential",
    r"\bssh\b",
    r"shell.rc",
    r"system config",
    r"system file",
    r"\bsql\b",
    r"\bchown\b",
    r"\bchmod\b",
    r"writable",
    r"overwrite",
    r"registry",
    r"pipe",
    r"obfuscation",
    r"encoded",
    r"remote",
    r"hardline",
    r"parser",
    r"incomplete",
    r"substitution",
    r"wrapper",
    r"launcher",
    r"inline",
    r"interpreter",
    r"preload",
    r"exec",
    r"unresolvable",
    r"unparseable",
    r"variation selector",
    r"confusable",
)
_UNSAFE_CLASS_RE = re.compile("|".join(_UNSAFE_CLASS_PATTERNS), re.IGNORECASE)

#: Programs that must never anchor a proposed command glob, even after the
#: analyzer allowed the command. ``mkfs`` covers the whole family by prefix.
_UNSAFE_ROOT_BINARIES: frozenset[str] = frozenset(
    {
        "rm",
        "rmdir",
        "unlink",
        "shred",
        "dd",
        "fdisk",
        "parted",
        "wipefs",
        "mke2fs",
        "mkswap",
        "sudo",
        "doas",
        "su",
        "chmod",
        "chown",
        "chgrp",
        "kill",
        "killall",
        "pkill",
        "halt",
        "shutdown",
        "reboot",
        "poweroff",
        "init",
        "telinit",
        "systemctl",
        "del",
        "format",
        "truncate",
        "mount",
        "umount",
        "reg",
        "regedit",
        "wmic",
        "powershell",
        "pwsh",
        "cmd",
        "rundll32",
        "regsvr32",
        "mshta",
        "certutil",
        "bitsadmin",
        "sh",
        "bash",
        "zsh",
        "ksh",
        "dash",
        "fish",
        "eval",
        "xargs",
        "python",
        "python2",
        "python3",
        "perl",
        "ruby",
        "php",
        "node",
        "lua",
        "nc",
        "ncat",
        "netcat",
        "socat",
        "curl",
        "wget",
        "diskpart",
        "bcdedit",
        "vssadmin",
        "wbadmin",
        "taskkill",
        "sc",
        "netsh",
    }
)
_UNSAFE_ROOT_PREFIXES = ("mkfs",)


@dataclass(frozen=True, slots=True)
class AllowlistProposal:
    """One ranked allowlist candidate; the caller asks the user before applying."""

    pattern: str
    command: str
    hits: int
    rationale: str


class ApprovalAllowlistSuggester:
    """Turn repeated implied approvals into a short, ranked proposal list."""

    def __init__(self, *, min_hits: int = 2, limit: int = 20) -> None:
        self.min_hits = max(1, int(min_hits))
        self.limit = max(1, int(limit))

    def suggest(self, records: Iterable[Mapping]) -> list[AllowlistProposal]:
        counts: dict[str, list] = {}
        for record in records:
            if not isinstance(record, Mapping):
                continue
            command = record.get("command")
            if not isinstance(command, str) or not command.strip():
                continue
            kind = str(record.get("result_kind") or "").strip().lower()
            if kind in NON_CONSENT_RESULT_KINDS:
                continue
            pattern = self._pattern_for(command)
            if pattern is None:
                continue
            entry = counts.setdefault(pattern, [command.strip(), 0])
            entry[1] += 1
        ranked = sorted(
            (
                (pattern, command, hits)
                for pattern, (command, hits) in counts.items()
                if hits >= self.min_hits
            ),
            key=lambda item: (-item[2], item[0]),
        )
        return [
            AllowlistProposal(
                pattern=pattern,
                command=command,
                hits=hits,
                rationale=(
                    f"approved {hits} time(s) with no block/denial record; "
                    "proposal only — the user must confirm before it is persisted"
                ),
            )
            for pattern, command, hits in ranked[: self.limit]
        ]

    def _pattern_for(self, command: str) -> str | None:
        assessment: ApprovalAssessment = analyze_command(command)
        if assessment.verdict != "allow" or assessment.fail_closed:
            return None
        if assessment.findings or assessment.dangerous_classes:
            return None
        if _UNSAFE_CLASS_RE.search(
            " ".join(finding.dimension + " " + finding.detail for finding in assessment.findings)
        ):
            return None
        try:
            scan = tokenize(command)
        except (ParserBudgetExceeded, RecursionError):
            return None
        if len(scan.segments) != 1:
            return None
        segment = scan.segments[0]
        tokens = [token.text for token in segment.tokens]
        if not tokens:
            return None
        if any(
            token in ("<", ">", ">>", "<<", "&>", "|", "||", "&&", ";")
            or token.startswith(">")
            or token.startswith("<")
            for token in tokens
        ):
            return None
        if any("$" in token or "`" in token or "\ufffd" in token for token in tokens):
            return None
        if any(any(char in token for char in "*?[") for token in tokens):
            return None
        root = tokens[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        if root.endswith(".exe"):
            root = root[:-4]
        if root in _UNSAFE_ROOT_BINARIES or root.startswith(_UNSAFE_ROOT_PREFIXES):
            return None
        if len(tokens) == 1:
            pattern = tokens[0]
        elif len(tokens) == 2:
            pattern = f"{tokens[0]} {tokens[1]}"
        else:
            pattern = f"{tokens[0]} {tokens[1]} *"
        collapsed = " ".join(command.split())
        if "*" in pattern and not fnmatch.fnmatchcase(collapsed, pattern):
            pattern = collapsed
        if _UNSAFE_CLASS_RE.search(pattern):
            return None
        return pattern
