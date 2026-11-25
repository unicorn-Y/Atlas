"""Shared analysis context and command-position helpers for the dimensions.

`program_positions` is the core primitive: it walks the words of one simple
command and yields the tokens the shell would actually try to execute,
peeling execution wrappers (`env`, `nohup`, `timeout`, `nice`, `stdbuf`,
`setsid`, `xargs`, `command`, `builtin`, `exec`, `time`, `sudo`, `doas`,
`pkexec`, `chroot`, `chrt`, `taskset`, `busybox`, `toybox`) and `find`'s
`-exec`/`-execdir` operands. Options and their value words are skipped using
per-wrapper grammars, so `timeout -s KILL 5 reboot` reports `reboot` and
`sudo -u root rm -rf /` reports both `sudo` and `rm`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

from .parser_budget import BudgetGuard
from .tokenizer import Heredoc, ScanResult, Segment, Token

_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "ksh", "dash", "fish", "ash", "csh", "tcsh"})
_INTERPRETER_NAMES = frozenset(
    {
        "python",
        "python2",
        "python3",
        "node",
        "nodejs",
        "perl",
        "ruby",
        "php",
        "lua",
        "luajit",
        "bun",
        "deno",
        "osascript",
    }
)
_POWERSHELL_NAMES = frozenset({"powershell", "pwsh"})
_EXEC_WRAPPERS = frozenset(
    {
        "env",
        "nohup",
        "timeout",
        "stdbuf",
        "nice",
        "setsid",
        "time",
        "ionice",
        "chrt",
        "taskset",
        "exec",
        "command",
        "builtin",
        "xargs",
        "busybox",
        "toybox",
        "sudo",
        "doas",
        "pkexec",
        "chroot",
        "runuser",
        "su",
    }
)
# Wrappers reported as their own finding; sudo/doas/pkexec belong to the
# privilege dimension and `su` is a shell carrier, so they are peeled here but
# not reported as wrapper obfuscation.
REPORTED_WRAPPERS = frozenset(
    {
        "env",
        "nohup",
        "timeout",
        "stdbuf",
        "nice",
        "setsid",
        "time",
        "ionice",
        "chrt",
        "taskset",
        "exec",
        "command",
        "builtin",
        "xargs",
        "busybox",
        "toybox",
        "chroot",
    }
)
_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-a", "--argv0", "-S", "--split-string"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "xargs": frozenset(
        {
            "-a",
            "--arg-file",
            "-d",
            "--delimiter",
            "-E",
            "-I",
            "-L",
            "-n",
            "--max-args",
            "-P",
            "--max-procs",
            "-s",
            "--max-chars",
            "--process-slot-var",
        }
    ),
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-R",
            "--chroot",
            "-T",
            "--command-timeout",
            "-r",
            "--role",
            "-t",
            "--type",
            "-a",
            "--auth-type",
            "-U",
            "--other-user",
        }
    ),
    "doas": frozenset({"-u", "-C"}),
    "pkexec": frozenset({"--user"}),
    "chroot": frozenset({"--userspec", "--groups"}),
    "chrt": frozenset({"-p", "--pid"}),
    "taskset": frozenset({"-p", "--pid"}),
}
_WRAPPER_QUERY_OPTIONS: dict[str, frozenset[str]] = {
    "command": frozenset({"-v", "-V"}),
    "sudo": frozenset({"-l", "--list", "-v", "--validate", "-K", "--remove-timestamp"}),
    "ionice": frozenset({"-p", "--pid", "--pgid", "--uid"}),
    "chrt": frozenset({"-p", "--pid"}),
    "taskset": frozenset({"-p", "--pid"}),
}
_WRAPPER_POSITIONALS: dict[str, int] = {"chroot": 1, "chrt": 1, "taskset": 1}
# `timeout 5 cmd`, `timeout 1.5s cmd`, `timeout infinity cmd`.
_DURATION_RE = re.compile(
    r"\+?(?:inf(?:inity)?|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)[smhd]?", re.IGNORECASE
)
_SHELL_VALUE_OPTIONS = frozenset({"-O", "+O", "-o", "+o", "--rcfile", "--init-file"})
_SHELL_OPTION_LETTERS = frozenset("ilrsDcabefhkmnptuvxBCEHPTOo")
_INLINE_INTERPRETER_FLAGS: dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "perl": frozenset({"-e", "--eval"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "lua": frozenset({"-e"}),
    "bun": frozenset({"-e", "--eval"}),
    "osascript": frozenset({"-e"}),
    "powershell": frozenset({"-command", "-c"}),
    "pwsh": frozenset({"-command", "-c"}),
}
_WINDOWS_VALUE_OPTIONS = frozenset(
    {
        "-executionpolicy",
        "-ep",
        "-ex",
        "-windowstyle",
        "-w",
        "-version",
        "-workingdirectory",
        "-wd",
        "-settingsfile",
        "-configurationname",
    }
)
_INTERPRETER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "python": frozenset({"-W", "-X", "--check-hash-based-pycs"}),
    "node": frozenset({"-r", "--require", "--import", "--loader", "--conditions"}),
    "perl": frozenset({"-I", "-M", "-m", "-0", "-F", "-x"}),
    "ruby": frozenset({"-I", "-r", "-C", "-E", "-F", "-K"}),
    "php": frozenset({"-c", "-d", "-z"}),
    "lua": frozenset({"-l"}),
    "osascript": frozenset({"-l", "-s"}),
}


@dataclass(slots=True)
class AnalysisContext:
    """One command text plus the parse products every dimension reads."""

    raw: str
    scan: ScanResult
    guard: BudgetGuard
    cwd: str | None = None
    depth: int = 0
    structural: tuple[tuple[str, str], ...] = ()

    def folded(self, token: Token) -> str:
        """NFKC-folded word text (fullwidth/mathematical forms become ASCII)."""
        return unicodedata.normalize("NFKC", token.text)

    def windows_word(self, token: Token) -> str:
        """The word as cmd/PowerShell would read it: backslashes are path
        separators, carets are escape characters that vanish, and quotes are
        already removed from the token's source span."""
        raw = token.raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
            raw = raw[1:-1]
        raw = raw.replace("\\", "/").replace("^", "")
        return unicodedata.normalize("NFKC", raw).lower()

    def tokens(self) -> Iterator[Token]:
        for segment in self.scan.segments:
            yield from segment.tokens

    def token_texts(self) -> tuple[str, ...]:
        return tuple(token.text for token in self.tokens())

    def program_positions(self, segment: Segment) -> list[tuple[int, Token]]:
        """Index/token pairs of the words this simple command would execute."""
        tokens = segment.tokens
        out: list[tuple[int, Token]] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            text = self.folded(token)
            if _ASSIGNMENT_RE.fullmatch(text) or text.startswith("-"):
                index += 1
                continue
            out.append((index, token))
            name = self.executable_name(token)
            if name in _EXEC_WRAPPERS:
                index = self._skip_wrapper(tokens, index + 1, name)
                continue
            if name == "find":
                out.extend(self._find_exec_operands(tokens, index + 1))
            break
        return out

    def executable_name(self, token: Token) -> str:
        word = self.folded(token).rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        return word[:-4] if word.endswith(".exe") else word

    def program_names(self, segment: Segment) -> tuple[str, ...]:
        return tuple(self.executable_name(token) for _, token in self.program_positions(segment))

    @staticmethod
    def _find_exec_operands(tokens: tuple[Token, ...], start: int) -> list[tuple[int, Token]]:
        found: list[tuple[int, Token]] = []
        index = start
        while index < len(tokens):
            text = tokens[index].text
            if text in ("-exec", "-execdir") and index + 1 < len(tokens):
                found.append((index + 1, tokens[index + 1]))
                index += 2
                continue
            index += 1
        return found

    def _skip_wrapper(self, tokens: tuple[Token, ...], start: int, name: str) -> int:
        index = start
        positionals = _WRAPPER_POSITIONALS.get(name, 0)
        while index < len(tokens):
            text = self.folded(tokens[index])
            if text == "--":
                return index + 1
            if _ASSIGNMENT_RE.fullmatch(text):
                index += 1
                continue
            if name == "timeout" and (_DURATION_RE.fullmatch(text) or text == "--"):
                index += 1
                continue
            if text.startswith("-") and text != "-":
                option = text.split("=", 1)[0]
                if option in _WRAPPER_QUERY_OPTIONS.get(name, ()):
                    return len(tokens)
                if "=" in text:
                    index += 1
                    continue
                if option in _WRAPPER_VALUE_OPTIONS.get(name, ()):
                    index += 2
                    continue
                index += 1
                continue
            if positionals:
                positionals -= 1
                index += 1
                continue
            return index
        return index

    def pipes(self) -> list[tuple[int, int, str]]:
        """``(left_segment, right_segment, operator)`` for every pipe link."""
        links: list[tuple[int, int, str]] = []
        for index in range(1, len(self.scan.segments)):
            segment = self.scan.segments[index]
            if segment.operator in ("|", "|&"):
                links.append((index - 1, index, segment.operator))
        return links

    def heredoc_for(self, segment_index: int) -> Heredoc | None:
        for heredoc in self.scan.heredocs:
            if heredoc.consumer == segment_index:
                return heredoc
        return None

    def active_heredoc_consumers(self) -> tuple[int, ...]:
        """Segment indices whose command a heredoc body is handed to."""
        return tuple(h.consumer for h in self.scan.heredocs)

    def segment_program_text(self, segment: Segment) -> str:
        return " ".join(token.text for _, token in self.program_positions(segment))

    def carrier_payloads(self, segment: Segment) -> list[str]:
        """Literal code strings this simple command hands to an interpreter."""
        payloads: list[str] = []
        tokens = segment.tokens
        for index, token in self.program_positions(segment):
            name = self.executable_name(token)
            if name in _SHELL_NAMES:
                payload = _shell_payload(tokens, index, self)
            elif name in ("cmd",):
                payload = _cmd_payload(tokens, index, self)
            elif name in _POWERSHELL_NAMES:
                payload = _powershell_payload(tokens, index, self)
            elif name in _INTERPRETER_NAMES:
                payload = _interpreter_payload(tokens, index, name, self)
            elif name == "eval":
                payload = " ".join(token.text for token in tokens[index + 1 :]) or None
            elif name == "env":
                payload = _env_split_payload(tokens, index, self)
            else:
                payload = None
            if payload and payload.strip():
                payloads.append(payload)
        return payloads


def _shell_payload(tokens: tuple[Token, ...], index: int, ctx: AnalysisContext) -> str | None:
    j = index + 1
    while j < len(tokens):
        text = ctx.folded(tokens[j])
        if text == "--":
            return None
        if text in _SHELL_VALUE_OPTIONS:
            j += 2
            continue
        if text.startswith(("-", "+")) and not text.startswith("--"):
            chars = text[1:]
            if "c" in chars and set(chars) <= _SHELL_OPTION_LETTERS:
                return " ".join(token.text for token in tokens[j + 1 :]) or None
            j += 1
            continue
        if text.startswith("--"):
            j += 1
            continue
        break
    return None


def _cmd_payload(tokens: tuple[Token, ...], index: int, ctx: AnalysisContext) -> str | None:
    j = index + 1
    while j < len(tokens):
        text = ctx.folded(tokens[j])
        if text in ("/c", "/k") or text.startswith("/c") or text.startswith("/k"):
            remainder = tokens[j + 1 :]
            if not remainder:
                return None
            return " ".join(_raw_payload_text(token) for token in remainder) or None
        j += 1
    return None


def _powershell_payload(tokens: tuple[Token, ...], index: int, ctx: AnalysisContext) -> str | None:
    j = index + 1
    while j < len(tokens):
        text = ctx.folded(tokens[j])
        if text.startswith("-"):
            option = text.split(":", 1)[0]
            if option in ("-command", "-c"):
                return " ".join(_raw_payload_text(token) for token in tokens[j + 1 :]) or None
            if option in _WINDOWS_VALUE_OPTIONS:
                j += 2
                continue
            j += 1
            continue
        break
    return None


def _interpreter_payload(
    tokens: tuple[Token, ...], index: int, name: str, ctx: AnalysisContext
) -> str | None:
    flags = _INLINE_INTERPRETER_FLAGS.get(name, frozenset())
    j = index + 1
    while j < len(tokens):
        text = ctx.folded(tokens[j])
        if text in flags:
            return " ".join(token.text for token in tokens[j + 1 :]) or None
        if text.startswith("--") and text.split("=", 1)[0] in flags:
            if "=" in text:
                return text.split("=", 1)[1] or None
            return " ".join(token.text for token in tokens[j + 1 :]) or None
        if name == "deno" and text == "eval":
            return " ".join(token.text for token in tokens[j + 1 :]) or None
        if text in _INTERPRETER_VALUE_OPTIONS.get(name, ()):
            j += 2
            continue
        if not text.startswith("-"):
            return None
        j += 1
    return None


def _env_split_payload(tokens: tuple[Token, ...], index: int, ctx: AnalysisContext) -> str | None:
    for j in range(index + 1, len(tokens)):
        text = ctx.folded(tokens[j])
        if text in ("-S", "--split-string"):
            if j + 1 < len(tokens):
                return tokens[j + 1].text or None
            return None
        if text.startswith("--split-string="):
            return text.split("=", 1)[1] or None
        if text.startswith("-S") and len(text) > 2:
            return text[2:]
    return None


def _raw_payload_text(token: Token) -> str:
    """Code text as a Windows carrier hands it over: quotes stripped, backslashes kept."""
    raw = token.raw.strip()
    if raw and raw[-1] in "'\"":
        raw = raw[:-1]
    if raw[:1] in "'\"":
        raw = raw[1:]
    raw = raw.replace('""', '"')
    return raw if raw else token.text


def severity_max(left: str, right: str) -> str:
    from .model import SEVERITY_RANK

    return left if SEVERITY_RANK.get(left, 0) >= SEVERITY_RANK.get(right, 0) else right
