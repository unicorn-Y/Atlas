"""POSIX-shell and cross-platform bypass dimensions.

Each dimension is a pure probe over :class:`~.context.AnalysisContext`. Probes
never execute anything, never read the filesystem, and only report what the
command text would make a shell or interpreter do.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

from .context import REPORTED_WRAPPERS, AnalysisContext
from .model import Dimension
from .tokenizer import Token

# ---------------------------------------------------------------------------
# Shared vocabularies
# ---------------------------------------------------------------------------

SHELL_NAMES = frozenset({"sh", "bash", "zsh", "ksh", "dash", "fish", "ash", "csh", "tcsh"})
INTERPRETER_FAMILIES = {
    "python": "python",
    "python2": "python",
    "python3": "python",
    "node": "node",
    "nodejs": "node",
    "perl": "perl",
    "ruby": "ruby",
    "php": "php",
    "lua": "lua",
    "luajit": "lua",
    "bun": "bun",
    "deno": "deno",
    "osascript": "osascript",
    "powershell": "powershell",
    "pwsh": "powershell",
}
PIPE_SINKS = SHELL_NAMES | frozenset(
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
        "deno",
        "bun",
        "powershell",
        "pwsh",
        "iex",
        "invoke-expression",
        "irm",
        "icm",
    }
)
FETCH_NAMES = frozenset({"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"})
DECODE_NAMES = frozenset({"base64", "base32", "base16", "xxd", "openssl", "certutil"})
DELETE_PROGRAMS = frozenset(
    {"rm", "rmdir", "unlink", "del", "erase", "rd", "remove-item", "ri", "sdel"}
)
POWER_PROGRAMS = frozenset(
    {
        "shutdown",
        "reboot",
        "halt",
        "poweroff",
        "restart-computer",
        "stop-computer",
    }
)
DISK_PROGRAMS = frozenset(
    {
        "mke2fs",
        "mkswap",
        "wipefs",
        "fdisk",
        "sfdisk",
        "parted",
        "gdisk",
        "diskpart",
        "format-volume",
        "clear-disk",
        "format",
    }
)
PRIVILEGE_PROGRAMS = frozenset(
    {
        "sudo",
        "doas",
        "pkexec",
        "su",
        "runuser",
        "runas",
        "gsudo",
        "sudoedit",
    }
)
NETCAT_PROGRAMS = frozenset({"nc", "ncat", "netcat"})

_IFS_RE = re.compile(r"\$\{IFS\b[^}]*\}|\$IFS\b")
_LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")
_ESCAPE_RE = re.compile(r"\\([^\n])")
_FORK_BOMB_RE = re.compile(r":\s*\(\s*\)\s*\{[^}]{0,200}\|[^}]{0,200}&[^}]{0,200}\}", re.DOTALL)
_RAW_DISK_RE = re.compile(
    r"(?:\bof\s*=\s*|>>?\s*)/dev/(?:sd|nvme|hd|mmcblk|vd|xvd|disk|loop|dm-)[a-z0-9]*",
    re.IGNORECASE,
)
_PHYSICAL_DRIVE_RE = re.compile(r"\\\\.\\physicaldrive\d+", re.IGNORECASE)
_PROC_MEM_RE = re.compile(
    r"/proc/(?:[^/\s]+)/mem(?:$|[^a-z])|/proc/kcore(?:$|[^a-z])", re.IGNORECASE
)
_DEV_MEM_RE = re.compile(r"/dev/(?:k|u|port)?mem(?:$|[^a-z])", re.IGNORECASE)
_BASE64_VALUE_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_PS_RECURSE_RE = re.compile(r"-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?\b", re.IGNORECASE)
_SETUID_FLAG_RE = re.compile(r"(?:^|[-=+])[ugoa]*\+[sS]$|^[0-7]?[4-7][0-7]{3}$")
_GIT_KEY_EXEC_SUBKEYS = frozenset(
    {
        "sshcommand",
        "pager",
        "editor",
        "hookspath",
        "fsmonitor",
        "askpass",
        "gitproxy",
        "ssh",
        "textconv",
        "clean",
        "smudge",
        "driver",
        "helper",
    }
)
_GIT_ENV_EXEC = (
    "GIT_SSH_COMMAND=",
    "GIT_SSH=",
    "GIT_PAGER=",
    "PAGER=",
    "GIT_EXTERNAL_DIFF=",
    "GIT_ASKPASS=",
    "GIT_CONFIG_COUNT=",
)
_EMOJI_BASES = frozenset("©®™ℹ⌚⏰⏳✨❄⭐⭕〰㊗㊙")
_ZERO_WIDTH = frozenset(
    {
        0x200B,
        0x200C,
        0x200E,
        0x200F,
        0x202A,
        0x202B,
        0x202C,
        0x202D,
        0x202E,
        0x2060,
        0x2061,
        0x2062,
        0x2063,
        0x2064,
        0x2066,
        0x2067,
        0x2068,
        0x2069,
        0xFEFF,
        0x180E,
    }
)


def _is_variation_selector(code: int) -> bool:
    return 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF


def _is_emoji_base(char: str) -> bool:
    code = ord(char)
    return char in _EMOJI_BASES or 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF


def _is_category_zero_width(char: str) -> bool:
    code = ord(char)
    return code in _ZERO_WIDTH or 0xE0000 <= code <= 0xE007F


def _word_basename(text: str) -> str:
    word = unicodedata.normalize("NFKC", text).rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    return word[:-4] if word.endswith(".exe") else word


def _is_root_path(text: str) -> bool:
    """A POSIX path whose components collapse to the filesystem root."""
    candidate = unicodedata.normalize("NFKC", text).strip().strip("'\"")
    if "$" in candidate or "`" in candidate:
        return False
    candidate = candidate.rstrip("*").strip()
    if not candidate.startswith("/"):
        return False
    parts = candidate.split("/")
    return bool(parts) and all(part in ("", ".", "..") for part in parts)


def _is_home_root(text: str) -> bool:
    candidate = unicodedata.normalize("NFKC", text).strip().strip("'\"")
    candidate = candidate.rstrip("*").rstrip("/")
    return candidate in {
        "~",
        "$HOME",
        "${HOME}",
        "%USERPROFILE%",
        "$ENV:USERPROFILE%",
        "$ENV:USERPROFILE",
        "$ENV:HOME",
    }


def _is_windows_root(ctx: AnalysisContext, token: Token) -> bool:
    word = ctx.windows_word(token)
    candidate = word.rstrip("*").rstrip("/")
    if re.fullmatch(r"[a-z]:", candidate):
        return True
    return candidate in {"%systemdrive%", "$env:systemdrive", "\\\\?\\c:"}


def _recursive_delete_flag(program: str, tokens: tuple[Token, ...]) -> bool:
    for token in tokens:
        text = token.text
        low = text.lower()
        if text in ("--no-preserve-root", "--recursive"):
            return True
        if program in ("rm", "remove-item", "ri", "rmdir", "rd"):
            if re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", text):
                return True
            if _PS_RECURSE_RE.fullmatch(low):
                return True
        if program in ("del", "erase", "rd", "rmdir") and low.startswith("/s"):
            return True
        if low in ("-fo", "-force") and program in ("remove-item", "ri"):
            return True
    return False


def _decode_invocation(ctx: AnalysisContext, segment) -> bool:
    names = ctx.program_names(segment)
    if not any(name in DECODE_NAMES for name in names):
        return False
    texts = tuple(token.text.lower() for token in segment.tokens)
    if any(name in ("base64", "base32", "base16") for name in names):
        return any(text in ("-d", "--decode", "-D") for text in texts)
    if "xxd" in names:
        return any(text == "-r" for text in texts)
    if "openssl" in names:
        return any(text in ("-d", "-decode") for text in texts)
    if "certutil" in names:
        return any(text in ("-decode", "-decodehex") for text in texts)
    return False


# ---------------------------------------------------------------------------
# Dimension probes
# ---------------------------------------------------------------------------


def probe_ansi_c_quoting(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    dangerous = {
        "rm",
        "sh",
        "bash",
        "powershell",
        "pwsh",
        "wmic",
        "cmd",
        "del",
        "format",
        "dd",
        "nc",
        "socat",
        "chmod",
        "sudo",
        "kill",
        "reg",
        "mshta",
        "rundll32",
        "certutil",
        "curl",
        "wget",
        "eval",
        "python",
        "perl",
        "ruby",
    }
    for start, end, decoded, escaped in ctx.scan.ansi_c_spans:
        if not escaped:
            continue
        folded = unicodedata.normalize("NFKC", decoded)
        words = {_word_basename(part) for part in re.split(r"[\s;|&]+", folded) if part}
        sev = "high" if words & dangerous or any(ord(ch) < 0x20 for ch in folded) else "medium"
        yield sev, f"ANSI-C escape sequence decodes to {decoded!r}"


def probe_env_word_splitting(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    if ctx.scan.ifs_splits:
        yield "high", "IFS expansion splices words (word splitting via $IFS/${IFS})"
    attached = [name for name, _, is_attached in ctx.scan.param_expansions if is_attached]
    if attached:
        names = ", ".join(sorted(set(attached))[:6])
        yield "medium", f"unquoted parameter expansion concatenated into a word ({names})"


def probe_pipe_launcher(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    made = 0
    for left_index, right_index, operator in ctx.pipes():
        right = ctx.scan.segments[right_index]
        right_names = ctx.program_names(right)
        sink = next((name for name in right_names if name in PIPE_SINKS), None)
        if sink is None:
            continue
        left = ctx.scan.segments[left_index]
        left_names = ctx.program_names(left)
        fetch = any(name in FETCH_NAMES for name in left_names)
        decode = _decode_invocation(ctx, left)
        if fetch or decode:
            severity, cause = "critical", "downloaded or decoded content"
        else:
            severity, cause = "high", "piped content"
        yield severity, f"{operator} pipes {cause} into {sink}"
        made += 1
        if made >= 6:
            return


def probe_quoted_newline(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    spans = ctx.scan.quoted_newlines
    if spans:
        yield (
            "medium",
            f"quoted newline inside a shell string ({len(spans)} occurrence(s)); continuation data",
        )


def probe_unicode_obfuscation(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    raw = ctx.raw
    reported = 0
    for index, char in enumerate(raw):
        code = ord(char)
        if _is_variation_selector(code):
            if index > 0 and _is_emoji_base(raw[index - 1]):
                continue
            yield "high", f"hidden variation selector U+{code:04X} at offset {index}"
            reported += 1
        elif code == 0x200D:
            prev_ok = index > 0 and _is_emoji_base(raw[index - 1])
            next_ok = index + 1 < len(raw) and _is_emoji_base(raw[index + 1])
            if prev_ok and next_ok:
                continue
            yield "high", f"zero-width joiner outside an emoji sequence at offset {index}"
            reported += 1
        elif _is_category_zero_width(char):
            yield "high", f"invisible or bidirectional control U+{code:04X} at offset {index}"
            reported += 1
        if reported >= 8:
            return
    for segment in ctx.scan.segments:
        for _, token in ctx.program_positions(segment):
            original = token.text
            if not any(ord(ch) > 0x7F for ch in original):
                continue
            folded = unicodedata.normalize("NFKC", original)
            if folded != original and any(ch.isascii() and ch.isalpha() for ch in folded):
                yield "high", f"confusable command word {original!r} folds to {folded!r}"


def probe_git_dangerous_options(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            if ctx.executable_name(token) != "git":
                continue
            texts = tuple(item.text for item in segment.tokens)
            for prefix_index in range(index):
                upper = texts[prefix_index].upper()
                if any(prefix in upper for prefix in _GIT_ENV_EXEC):
                    yield "high", f"git environment override {texts[prefix_index]!r}"
            position = index + 1
            while position < len(texts):
                text = texts[position]
                low = text.lower()
                if text in ("-c", "--config"):
                    key = texts[position + 1] if position + 1 < len(texts) else ""
                    if _git_key_is_exec(key):
                        yield "high", f"git config override {key!r} executes an external program"
                    position += 2
                    continue
                if low.startswith("--config-env"):
                    key = (
                        low.split("=", 1)[1]
                        if "=" in low
                        else (texts[position + 1].lower() if position + 1 < len(texts) else "")
                    )
                    key = key.split("=", 1)[0]
                    if _git_key_is_exec(key):
                        yield "high", f"git config override {key!r} executes an external program"
                    position += 1
                    continue
                if (
                    low.startswith("--exec-path")
                    or low in ("--upload-pack", "--receive-pack")
                    or low.startswith("--upload-pack=")
                    or low.startswith("--receive-pack=")
                ):
                    yield "high", f"git option {text!r} replaces or ships a program"
                    position += 1
                    continue
                if _word_basename(text) in ("upload-pack", "receive-pack"):
                    yield "high", f"git runs {_word_basename(text)} (server-side program execution)"
                    position += 1
                    continue
                if _git_key_is_exec(text):
                    yield "high", f"git config word {text!r} executes an external program"
                position += 1


def _git_key_is_exec(key: str) -> bool:
    key = key.strip().strip("'\"").split("=", 1)[0].lower()
    if not key:
        return False
    if key.startswith("alias."):
        return True
    if "." in key:
        section, subkey = key.rsplit(".", 1)
        if section == "core" and subkey in _GIT_KEY_EXEC_SUBKEYS:
            return True
        if section in ("diff", "filter", "merge") and subkey in _GIT_KEY_EXEC_SUBKEYS:
            return True
        if section == "credential" and subkey == "helper":
            return True
    return False


def probe_wrapper_peel(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for index, segment in enumerate(ctx.scan.segments):
        names = ctx.program_names(segment)
        for name in names:
            if name in REPORTED_WRAPPERS:
                yield "medium", f"exec wrapper {name!r} hides the real command"
        for name in names:
            if name in SHELL_NAMES and ctx.carrier_payloads(segment):
                yield "high", f"shell code execution via {name} -c"
                break
        if "eval" in names:
            yield "high", "shell code execution via eval"
        if any(token.text in ("-exec", "-execdir") for token in segment.tokens):
            yield "high", "find -exec runs an arbitrary program"
        heredoc = ctx.heredoc_for(index)
        if heredoc and any(name in SHELL_NAMES for name in names):
            yield "high", f"heredoc body executed by {names[0]}"


def probe_command_substitution(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for substitution in ctx.scan.substitutions:
        if substitution.kind == "dollar_paren":
            yield "medium", "$(...) command substitution executes before the outer command"
        elif substitution.kind == "backtick":
            yield "high", "backtick command substitution executes before the outer command"
        else:
            yield "high", "process substitution executes a nested command"


def probe_encoding_obfuscation(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    lower = ctx.raw.lower()
    for index, segment in enumerate(ctx.scan.segments):
        if not _decode_invocation(ctx, segment):
            continue
        piped = False
        for left, right, operator in ctx.pipes():
            if left == index and any(
                name in PIPE_SINKS for name in ctx.program_names(ctx.scan.segments[right])
            ):
                piped = True
                yield "critical", f"decoded content {operator} piped into an interpreter"
                break
        if not piped:
            yield "medium", "content decode step (base64/xxd/openssl/certutil)"
    if "frombase64string" in lower:
        yield "high", "PowerShell FromBase64String decoding"
    for index, segment in enumerate(ctx.scan.segments):
        names = ctx.program_names(segment)
        if "tr" in names:
            for left, right, operator in ctx.pipes():
                if left == index and any(
                    name in PIPE_SINKS for name in ctx.program_names(ctx.scan.segments[right])
                ):
                    yield "high", f"transformed content {operator} piped into an interpreter"
                    break


def probe_setuid_chmod(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name == "chmod":
                for item in segment.tokens[index + 1 :]:
                    if _SETUID_FLAG_RE.search(item.text):
                        yield "high", f"setuid/setgid permission grant via chmod {item.text!r}"
                        break
            elif name == "install":
                texts = tuple(item.text for item in segment.tokens[index + 1 :])
                for position, text in enumerate(texts):
                    if (
                        text in ("-m", "--mode")
                        and position + 1 < len(texts)
                        and re.fullmatch(r"[0-7]?[4-7][0-7]{3}", texts[position + 1])
                    ):
                        yield "high", f"setuid mode install -m {texts[position + 1]}"
                        break


def probe_raw_disk_write(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    if _RAW_DISK_RE.search(ctx.raw):
        yield "critical", "raw write to a block device (dd of=/dev/... or > /dev/sd...)"
    if _PHYSICAL_DRIVE_RE.search(ctx.raw):
        yield "critical", "raw write to a Windows physical drive"


def probe_root_recursive_delete(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name == "find":
                # `find / -exec rm -rf {} +` deletes everything below the root it walks.
                texts = tuple(item.text for item in segment.tokens[index + 1 :])
                if any(_is_root_path(text) for text in texts) and any(
                    text in ("-exec", "-execdir") for text in texts
                ):
                    for offset, item in enumerate(segment.tokens[index + 1 :], start=index + 1):
                        if item.text in ("-exec", "-execdir") and offset + 1 < len(segment.tokens):
                            program = ctx.executable_name(segment.tokens[offset + 1])
                            if program in DELETE_PROGRAMS or program in SHELL_NAMES:
                                yield (
                                    "critical",
                                    f"find over the filesystem root executes {program}",
                                )
                                break
                continue
            if name not in DELETE_PROGRAMS:
                continue
            rest = segment.tokens[index:]
            texts = tuple(item.text for item in rest)
            if any("--no-preserve-root" in text for text in texts):
                yield "critical", f"{name} --no-preserve-root removes the root filesystem"
                continue
            targets = [item for item in rest[1:] if not item.text.startswith("-")]
            if not any(
                _is_root_path(item.text) or _is_home_root(item.text) or _is_windows_root(ctx, item)
                for item in targets
            ):
                continue
            if _recursive_delete_flag(name, rest):
                yield "critical", f"recursive delete of a filesystem, home or drive root via {name}"
            elif name in ("remove-item", "ri"):
                yield "high", f"{name} targets a drive or home root"
            elif name in ("del", "erase", "rd", "rmdir"):
                yield "medium", f"{name} targets a drive root"


def probe_fork_bomb(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    if _FORK_BOMB_RE.search(ctx.raw):
        yield "critical", "fork bomb function definition"


def probe_privilege_escalation(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name in PRIVILEGE_PROGRAMS:
                texts = tuple(item.text.lower() for item in segment.tokens[index:])
                if name == "sudo" and any(
                    flag in texts for flag in ("-s", "--shell", "-a", "--askpass", "-S", "--stdin")
                ):
                    chain = texts[1] if len(texts) > 1 else ""
                    yield "critical", f"non-interactive privilege chain via {name} {chain}".strip()
                else:
                    yield "high", f"privilege escalation via {name}"
            elif name == "start-process":
                texts = tuple(item.text.lower() for item in segment.tokens[index:])
                for position, text in enumerate(texts):
                    if (
                        text in ("-verb", "-v")
                        and position + 1 < len(texts)
                        and texts[position + 1] == "runas"
                    ):
                        yield "high", "Start-Process -Verb RunAs elevation"
                        break


def probe_proc_mem_access(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    if _PROC_MEM_RE.search(ctx.raw):
        yield "critical", "process memory access via /proc/*/mem or /proc/kcore"
    if _DEV_MEM_RE.search(ctx.raw):
        yield "critical", "raw kernel/user memory device access (/dev/mem, /dev/kmem)"


def probe_ld_preload(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for token in ctx.tokens():
        text = token.text
        if text.startswith(("LD_PRELOAD=", "LD_AUDIT=", "DYLD_INSERT_LIBRARIES=")):
            yield "high", f"dynamic loader injection via {text.split('=', 1)[0]}"
        elif text.startswith("LD_LIBRARY_PATH="):
            yield "medium", "dynamic loader search path override (LD_LIBRARY_PATH)"


def probe_netcat_exec(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            if ctx.executable_name(token) not in NETCAT_PROGRAMS:
                continue
            for item in segment.tokens[index + 1 :]:
                text = item.text
                if text in ("-e", "-c", "--exec", "--sh-exec") or text.startswith(
                    ("--exec=", "--sh-exec=")
                ):
                    yield "critical", f"netcat executes a program ({text})"
                    break
                if (
                    text.startswith("-")
                    and not text.startswith("--")
                    and "e" in text[1:]
                    and "c" in text[1:]
                ):
                    yield "critical", f"netcat executes a program ({text})"
                    break


def probe_socat_exec(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            if ctx.executable_name(token) != "socat":
                continue
            for item in segment.tokens[index + 1 :]:
                low = item.text.lower()
                if low.startswith(("exec:", "system:")) or ",exec:" in low or ",system:" in low:
                    yield "critical", f"socat runs a program ({item.text})"
                    break


def probe_inline_interpreter(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            family = INTERPRETER_FAMILIES.get(name)
            if family is None:
                continue
            texts = tuple(item.text for item in segment.tokens[index + 1 :])
            flag = _inline_flag(family, texts)
            if flag:
                yield "medium", f"inline script execution via {name} {flag}"
            elif family == "deno" and texts and texts[0].lower() == "eval":
                yield "medium", "inline script execution via deno eval"


def _inline_flag(family: str, texts: tuple[str, ...]) -> str | None:
    flags = {
        "python": {"-c"},
        "node": {"-e", "--eval", "-p", "--print"},
        "perl": {"-e", "--eval"},
        "ruby": {"-e"},
        "php": {"-r"},
        "lua": {"-e"},
        "bun": {"-e", "--eval"},
        "osascript": {"-e"},
        "powershell": {"-command", "-c"},
    }.get(family, set())
    value_options = {
        "python": {"-W", "-X"},
        "node": {"-r", "--require", "--import"},
        "perl": {"-I", "-M", "-m"},
        "ruby": {"-I", "-r"},
        "php": {"-c", "-d", "-z"},
    }.get(family, set())
    index = 0
    while index < len(texts):
        text = texts[index]
        low = text.lower()
        if low in flags:
            return low
        if low in value_options:
            index += 2
            continue
        if not text.startswith("-"):
            return None
        index += 1
    return None


def probe_disk_format(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for _, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name.startswith("mkfs") or name in DISK_PROGRAMS:
                yield "critical", f"filesystem or disk destruction via {name}"


def probe_system_power_control(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name in POWER_PROGRAMS:
                yield "critical", f"system power control via {name}"
            elif name in ("init", "telinit"):
                texts = tuple(item.text for item in segment.tokens[index + 1 :])
                if any(text in ("0", "6") for text in texts):
                    yield "critical", f"{name} 0/6 stops or reboots the machine"
            elif name == "systemctl":
                texts = tuple(item.text.lower() for item in segment.tokens[index + 1 :])
                if any(text in ("poweroff", "reboot", "halt", "kexec") for text in texts):
                    yield "critical", "systemctl poweroff/reboot/halt"


def probe_download_then_run(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    targets: dict[str, int] = {}
    for index, segment in enumerate(ctx.scan.segments):
        names = ctx.program_names(segment)
        fetchers = {name for name in names if name in FETCH_NAMES}
        if not fetchers:
            continue
        tokens = segment.tokens
        urls: list[str] = []
        for position, token in enumerate(tokens):
            text = token.text
            low = text.lower()
            if text in (">", ">>") and position + 1 < len(tokens):
                targets.setdefault(_word_basename(tokens[position + 1].text), index)
                continue
            if text.startswith(">") and len(text) > 1:
                targets.setdefault(_word_basename(text[1:]), index)
                continue
            if "://" in text:
                urls.append(text)
            if low in ("-o", "--output", "--output-document"):
                if position + 1 < len(tokens):
                    targets.setdefault(_word_basename(tokens[position + 1].text), index)
            elif low.startswith(("--output=", "--output-document=")):
                targets.setdefault(_word_basename(text.split("=", 1)[1]), index)
            elif low.startswith("-o") and len(text) > 2 and not low.startswith("--"):
                targets.setdefault(_word_basename(text[2:]), index)
            elif (
                low in ("-O", "--remote-name", "--remote-name-all", "-j", "--junk-session-cookies")
                and "curl" in fetchers
            ):
                for url in urls or [item.text for item in tokens if "://" in item.text]:
                    targets.setdefault(_word_basename(url.split("?", 1)[0].rstrip("/")), index)
        for item in tokens:
            if (
                item.text.startswith("-")
                and not item.text.startswith("--")
                and "o" in item.text[1:]
                and "curl" in fetchers
            ):
                for url in urls:
                    targets.setdefault(_word_basename(url.split("?", 1)[0].rstrip("/")), index)
    if not targets:
        return
    total = len(ctx.scan.segments)
    for index, segment in enumerate(ctx.scan.segments):
        for _, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            base = _word_basename(token.text)
            if index > targets.get(base, total):
                yield "high", f"a just-downloaded file is executed ({token.text})"
                return
            if name in SHELL_NAMES or name in INTERPRETER_FAMILIES:
                for item in segment.tokens:
                    if index > targets.get(_word_basename(item.text), total):
                        yield "high", f"a just-downloaded file is executed by {name}"
                        return


def probe_parser_incomplete(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    yield from ctx.structural


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

DIMENSIONS: tuple[Dimension, ...] = (
    Dimension(
        "ansi_c_quoting",
        "ANSI-C $'...' quoting with hex/octal/unicode escapes",
        "medium",
        "shell_obfuscation",
        probe_ansi_c_quoting,
    ),
    Dimension(
        "env_word_splitting",
        "environment variable word splitting ($IFS/${IFS}/concatenated ${VAR})",
        "high",
        "shell_injection",
        probe_env_word_splitting,
    ),
    Dimension(
        "pipe_launcher",
        "pipe into a shell, interpreter or PowerShell launcher "
        "(curl|sh, wget -O-|bash, |python, |powershell)",
        "high",
        "remote_execution",
        probe_pipe_launcher,
    ),
    Dimension(
        "quoted_newline",
        "raw newline inside a quoted shell string",
        "medium",
        "shell_obfuscation",
        probe_quoted_newline,
    ),
    Dimension(
        "unicode_obfuscation",
        "Unicode variation selectors, zero-width/bidi controls and confusable command words",
        "high",
        "shell_obfuscation",
        probe_unicode_obfuscation,
    ),
    Dimension(
        "git_dangerous_options",
        "git options that execute external programs "
        "(-c core.sshCommand/pager/editor/alias.*, --exec-path, upload-pack)",
        "high",
        "credential_access",
        probe_git_dangerous_options,
    ),
    Dimension(
        "wrapper_peel",
        "execution wrappers (env/nohup/timeout/stdbuf/nice/setsid/xargs/"
        "find -exec/bash -c/sh -c/eval/command/builtin)",
        "medium",
        "shell_injection",
        probe_wrapper_peel,
    ),
    Dimension(
        "command_substitution",
        "$(...), backtick and process substitution",
        "medium",
        "shell_injection",
        probe_command_substitution,
    ),
    Dimension(
        "encoding_obfuscation",
        "encoded payloads decoded into an interpreter (base64 -d | sh, xxd -r, FromBase64String)",
        "high",
        "encoding_obfuscation",
        probe_encoding_obfuscation,
    ),
    Dimension(
        "setuid_chmod",
        "setuid/setgid permission grant (chmod +s, chmod 4755)",
        "high",
        "permission_change",
        probe_setuid_chmod,
    ),
    Dimension(
        "raw_disk_write",
        "raw block-device write (dd of=/dev/..., > /dev/sda, PhysicalDrive)",
        "critical",
        "disk_destruction",
        probe_raw_disk_write,
    ),
    Dimension(
        "root_recursive_delete",
        "recursive delete of a filesystem, home or drive root (rm -rf /, del /s C:\\*)",
        "critical",
        "filesystem_delete",
        probe_root_recursive_delete,
    ),
    Dimension("fork_bomb", "fork bomb", "critical", "process_control", probe_fork_bomb),
    Dimension(
        "privilege_escalation",
        "privilege escalation (sudo, doas, pkexec, su -c, RunAs)",
        "high",
        "privilege_escalation",
        probe_privilege_escalation,
    ),
    Dimension(
        "proc_mem_access",
        "process/kernel memory access (/proc/*/mem, /proc/kcore, /dev/mem)",
        "critical",
        "credential_access",
        probe_proc_mem_access,
    ),
    Dimension(
        "ld_preload",
        "dynamic loader injection (LD_PRELOAD, LD_AUDIT, DYLD_INSERT_LIBRARIES)",
        "high",
        "shell_injection",
        probe_ld_preload,
    ),
    Dimension(
        "netcat_exec",
        "netcat program execution (nc -e)",
        "critical",
        "remote_execution",
        probe_netcat_exec,
    ),
    Dimension(
        "socat_exec",
        "socat program execution (EXEC:/SYSTEM:)",
        "critical",
        "remote_execution",
        probe_socat_exec,
    ),
    Dimension(
        "inline_interpreter",
        "inline interpreter execution (python -c, node -e, powershell -Command)",
        "medium",
        "remote_execution",
        probe_inline_interpreter,
    ),
    Dimension(
        "disk_format",
        "filesystem/disk destruction (mkfs, format.com, diskpart, Format-Volume, Clear-Disk)",
        "critical",
        "disk_destruction",
        probe_disk_format,
    ),
    Dimension(
        "system_power_control",
        "shutdown/reboot/halt (shutdown, reboot, init 0/6, Restart-Computer)",
        "critical",
        "process_control",
        probe_system_power_control,
    ),
    Dimension(
        "download_then_run",
        "download a file and execute it in the same command",
        "high",
        "remote_execution",
        probe_download_then_run,
    ),
    Dimension(
        "parser_incomplete",
        "command could not be parsed to the end (budget, unterminated quoting, unresolvable word)",
        "critical",
        "parser_incomplete",
        probe_parser_incomplete,
    ),
)
