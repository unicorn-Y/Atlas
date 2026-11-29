# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/tool/handlers/read.ts (Apache-2.0)
# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/tool/handlers/write.ts (Apache-2.0)
# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/tool/handlers/edit.ts (Apache-2.0)
# Ported from anomalyco/opencode@03cb9b9946e0baa027d7678b690f8f352eb9a2bc: packages/core/src/tool/plugin/read.ts (MIT)
"""Atlas-owned FULL_ACCESS local shell, process, filesystem, and Git tools.

Hermes process actions adapted from tools/process_registry.py@562ad75:
write, submit, close, and handoff map to Atlas process IDs and the shared local
execution runtime. Windows PTY input/output uses the existing optional pywinpty.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import copy
import glob as glob_module
import hashlib
import functools
import json
import math
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.fs import observation_policy as fs_observation
from atlas.fs import patch_engine as fs_patch
from atlas.fs import search as fs_search
from atlas.fs import str_replace as fs_replace
from atlas.fs.search import SearchCancelledError


def _redact_nested(value: Any, redact: Any) -> Any:
    if isinstance(value, str): return redact(value)
    if isinstance(value, list): return [_redact_nested(item, redact) for item in value]
    if isinstance(value, tuple): return tuple(_redact_nested(item, redact) for item in value)
    if isinstance(value, dict): return {key: _redact_nested(item, redact) for key, item in value.items()}
    return value

import structlog

from atlas.config import get_config

log = structlog.get_logger()
OutputCallback = Callable[[str, str, str], Awaitable[None] | None]
_MAX_READ_BYTES = 256 * 1024
_MAX_READ_PAGE_BYTES = 1024 * 1024
_MAX_READ_LINES = 2000
_MAX_BATCH_READ = 20
MAX_PROCESS_LOG_BYTES = 5 * 1024 * 1024 * 1024
MAX_TERMINAL_LOG_BYTES = 4 * 1024 * 1024
_LOG_TRUNCATION_MARKER = b"\n... process output truncated: disk limit reached ...\n"
# An interpreter invoked with inline code: python -c, py -3 -c, node -e/-p, ruby -e ...
_INLINE_CODE = re.compile(
    r"(?:^|[\s;&|(\"'])(?:python[0-9.]*|py|node|deno|ruby|perl|php)(?:\.exe)?"
    r"(?:\s+(?:-[XW]\s*\S+|-[0-9A-Za-z]+))*?\s+-(?:c|e|p)\b",
    re.IGNORECASE,
)

_NO_MATCH_COMMANDS = {"grep", "rg", "ripgrep", "find", "diff", "test", "["}
_ROBOCOPY_COMMANDS = {"robocopy", "robocopy.exe"}
_COMMAND_BOUNDARY = re.compile(r"(?:^|[|;&\r\n])\s*(?:\([^)]*\)\s*)?(?:command\s+)?(?:sudo\s+)?([\w./\\-]+)", re.I)
_MAX_SEARCH_RESULTS = 2000
_GIT_LOCAL_ENV_NAMES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    # Transport/helper overrides are a command-execution surface even when the
    # subcommand looks read-only; a local_git call must not inherit them.
    "GIT_SSH_COMMAND", "GIT_SSH", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS",
    "SSH_ASKPASS",
})
#: Options that turn an innocuous git subcommand into arbitrary code execution
#: or a write outside the repository. Rejected before any child starts.
_GIT_FORBIDDEN_OPTIONS = (
    "--upload-pack", "--receive-pack", "--ext-diff", "--config",
    "--exec-path", "--git-dir", "--work-tree", "--output", "--no-index",
)
_GIT_READ_ONLY_ACTIONS = frozenset({"status", "diff", "log", "branch", "show"})


def _git_child_env_overrides() -> dict[str, object]:
    """Explicit overrides for _spawn; None removes inherited repo selection state."""
    return {
        **{name: None for name in _GIT_LOCAL_ENV_NAMES},
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "GIT_TERMINAL_PROMPT": "0",
        "PAGER": "cat",
        "TERM": "dumb",
        "LC_ALL": "C",
        "LANG": "C",
    }


def _normalized_encoding(value: Any) -> str:
    """Return an explicit text codec, defaulting unset/None/blank to UTF-8.

    MCP clients and optional tool arguments send ``null`` for keywords they do
    not set; ``str(None)`` would become the literal codec name ``"None"`` and
    every read/write would fail with ``unknown encoding: None``.
    """
    normalized = str(value or "").strip()
    return normalized or "utf-8"


def _file_search_timeout_seconds() -> float:
    """Use the larger search budget needed by the WSL filesystem boundary."""
    return 60.0 if os.environ.get("WSL_DISTRO_NAME") else 20.0


def search_files(
    path: str | Path,
    query: str,
    *,
    timeout_seconds: float = 20.0,
    max_results: int = _MAX_SEARCH_RESULTS,
    encoding: str = "utf-8",
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Compatibility facade over :func:`atlas.fs.search.search_files`.

    The bounded walk, ignore rules, binary skipping and deadline live in the
    shared package; this wrapper only pins Atlas' historical defaults so old
    callers keep the same signature and result keys.
    """
    return fs_search.search_files(
        path, query,
        timeout_seconds=timeout_seconds,
        max_results=max_results,
        encoding=encoding,
        cancel_check=cancel_check,
    )


def command_exit_is_error(command: str, exit_code: int | None) -> bool:
    """Interpret shell exit codes using the documented command-specific contracts.

    Most commands treat only 0 as success. Search/test utilities use 1 for the
    expected "no match/false" result, while robocopy reserves 0–7 for successful
    copy/compare outcomes. Unknown commands keep the conservative nonzero rule.
    """
    if exit_code is None or exit_code == 0:
        return False
    names = {
        Path(match.group(1).replace("\\", "/")).name.lower()
        for match in _COMMAND_BOUNDARY.finditer(str(command or ""))
    }
    if any(name in _ROBOCOPY_COMMANDS for name in names):
        return not 0 <= exit_code <= 7
    if exit_code == 1 and names & _NO_MATCH_COMMANDS:
        return False
    return True


def record_exit_is_error(record: Any, exit_code: int | None) -> bool:
    """Whether a settled process record's exit code is a tool-level failure.

    A direct executable invocation (``local_exec``/``local_process`` with
    ``executable`` + ``args``) reports its own return code: exit 7 is the
    program's answer, not a broken tool, so it stays data for the model. Shell
    invocations keep the command-specific contracts (``grep`` 1 = no match,
    ``robocopy`` 0-7 = success, everything else nonzero = failure).
    """
    if record.direct_exec:
        return False
    return command_exit_is_error(record.exit_code_command or record.command, exit_code)


# --- Exit-code meaning / recovery hints (Source: upstream agent@1bddac5b8c (MIT)) ---
# Annotation only: ``command_exit_is_error`` and the ``is_error`` outcome are never
# changed here, the model just stops having to guess what a bare -9 / 137 / 124 means.

# Signal-death notes keyed by signum, used for both ``-signum`` (subprocess) and
# ``128+signum`` (shell) encodings. Curated, not exhaustive, so a legitimate application
# exit code is never mislabeled; 130/SIGINT is owned by the interrupt-marker path.
_SIGNAL_EXIT_NOTES: dict[int, str] = {
    1: "SIGHUP (hangup — the terminal or controlling process went away)",
    3: "SIGQUIT (quit from keyboard)",
    4: "SIGILL (illegal instruction — corrupt binary or wrong architecture)",
    6: "SIGABRT (abort — assertion failure, fatal runtime error, or libc abort)",
    7: "SIGBUS (bus error — misaligned or unmapped memory access)",
    8: "SIGFPE (fatal arithmetic error, e.g. integer division by zero)",
    9: "SIGKILL — often the kernel OOM killer on memory exhaustion, or an explicit kill -9",
    11: "SIGSEGV (segmentation fault — the program crashed)",
    13: "SIGPIPE (wrote to a closed pipe — e.g. output piped to a reader that exited)",
    15: "SIGTERM (terminated — kill/timeout or shutdown requested it to stop)",
    24: "SIGXCPU (CPU time limit exceeded)",
    25: "SIGXFSZ (file size limit exceeded)",
}


def interpret_signal_exit(exit_code: int) -> str | None:
    """Note for a signal-termination exit code, or None.

    Negative codes are definite (subprocess semantics); ``128+signum`` is the shell
    convention and a program *can* exit 139 itself, so those notes say "usually".
    """
    if exit_code < 0:
        signum = -exit_code
        if signum == 2:  # SIGINT — the interrupt-marker path owns rc=130
            return None
        if note := _SIGNAL_EXIT_NOTES.get(signum):
            return f"Command terminated by signal {signum}: {note}"
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = f"signal {signum}"
        return f"Command terminated by {name} (signal {signum})"
    if exit_code > 128 and (note := _SIGNAL_EXIT_NOTES.get(exit_code - 128)):
        return (f"Exit code {exit_code} usually means the command was "
                f"terminated by signal {exit_code - 128}: {note}")
    return None


# Informational non-zero exit codes per base command.
_EXIT_CODE_SEMANTICS: dict[str, dict[int, str]] = {
    **{key: {1: "No matches found (not an error)"} for key in ("grep", "egrep", "fgrep", "rg", "ag", "ack")},
    **{key: {1: "Files differ (expected, not an error)"} for key in ("diff", "colordiff")},
    **{key: {1: "Condition evaluated to false (expected, not an error)"} for key in ("test", "[")},
    "find": {1: "Some directories were inaccessible (partial results may still be valid)"},
    "curl": {6: "Could not resolve host", 7: "Failed to connect to host",
             22: "HTTP response code indicated error (e.g. 404, 500)", 28: "Operation timed out"},
    "git": {1: "Non-zero exit (often normal — e.g. 'git diff' returns 1 when files differ)"},
}

# Exit-code-only hints for codes the per-command table does not cover.
_EXIT_CODE_HINTS: dict[int, str] = {
    126: "Exit 126: the file was found but is not executable — `chmod +x` it or invoke it via its interpreter (e.g. `bash script.sh`).",
    124: "Exit 124: the command hit its timeout. Raise the timeout, or run it as a background process and wait for completion.",
}


def interpret_exit_code(command: str, exit_code: int) -> str | None:
    """Note for a non-zero exit code that is informational rather than an error.

    Covers signal deaths and per-command conventions (``grep`` 1 = "no matches",
    ``diff`` 1 = "files differ") so the model does not burn turns investigating them.
    None for 0 or an unclassified real error.
    """
    if exit_code == 0:
        return None
    if (signal_note := interpret_signal_exit(exit_code)) is not None:
        return signal_note
    # The last command of a pipeline/chain determines the exit code; base command =
    # its first word that isn't a VAR=val assignment, basename'd.
    segments = re.split(r"\s*(?:\|\||&&|[|;])\s*", command)
    last_segment = (segments[-1] if segments else command).strip()
    base_cmd = next((word.split("/")[-1] for word in last_segment.split()
                     if "=" not in word or word.startswith("-")), "")
    return _EXIT_CODE_SEMANTICS.get(base_cmd, {}).get(exit_code)


# --- Output-pattern recovery hints (Source: upstream agent@1bddac5b8c (MIT)) ---
# Only fires on non-zero exit; first match wins, patterns ordered by observed production
# frequency; scans only the first ``_SCAN_CHARS`` so hints key on error headers, not deep
# context. Hints state the *next action* in 1-2 sentences; pure function, no I/O.
_SCAN_CHARS = 4000

_MISSING_COMMAND_HINTS = {
    "python": "This system has no bare `python` — use `python3`, or the project venv's "
              "interpreter (e.g. .venv/bin/python).",
    "pip": "This system has no bare `pip` — use `pip3`, `python3 -m pip`, or the project venv's "
           "pip (e.g. .venv/bin/pip).",
}


def _missing_command_hint(missing: str) -> str:
    return _MISSING_COMMAND_HINTS.get(missing) or (
        f"`{missing}` is not installed or not on PATH. Verify with `which {missing}`; install it "
        "or use an absolute path instead of retrying the same command.")


def _regex_hint(pattern: str, message: str | Callable[[str], str], flags: int = 0):
    """Hint firing when *pattern* matches; {0} = first group, or ``message(group1)``."""
    rx = re.compile(pattern, flags)

    def hint(command: str, output: str) -> str | None:
        match = rx.search(output)
        if match:
            return message(match.group(1)) if callable(message) else message.format(*match.groups())
        return None

    return hint


# Ordered by production frequency — first match wins.
_OUTPUT_HINTS: list[Callable[[str, str], str | None]] = [
    _regex_hint(r'Unknown JSON field: "?(\w+)',
                "The installed gh does not support the JSON field '{0}'. The valid field list is "
                "printed in the output above — retry using only fields from that list."),
    _regex_hint(r"^CONFLICT |Automatic merge failed|needs merge",
                "Git merge conflict. Do not retry this command. Resolve the conflicted files "
                "listed above (edit, then `git add`), then continue (`git rebase --continue` / "
                "commit the merge) — or abort with `--abort`.", re.MULTILINE),
    _regex_hint(r"(?:bash: line \d+: |bash: |sh: \d*:? ?)?([\w.+-]+): command not found",
                _missing_command_hint),
    # Almost always a venv-activation slip, not a missing dependency.
    _regex_hint(r"(?:ModuleNotFoundError|ImportError): No module named '?([\w.]+)",
                "Python cannot import '{0}'. Most often the wrong interpreter is running: "
                "activate the project venv (e.g. `source .venv/bin/activate`) or invoke its python "
                "directly. Only pip install if the package is genuinely absent from that venv."),
    _regex_hint(r"(?:fatal|error):.*?'([^']+)' already exists",
                "'{0}' already exists — retrying unchanged will keep failing. Reuse it, choose "
                "another name, or delete it first if it is genuinely stale."),
    _regex_hint(r"API rate limit|was submitted too quickly",
                "GitHub API rate limit hit — immediate retries will keep failing. Continue with "
                "other work and retry this operation later."),
    _regex_hint(r"Permission denied|EACCES",
                "Permission denied. Check ownership/mode of the target path (`ls -la`); prefer a "
                "user-writable location. Only escalate to sudo if the task genuinely requires it."),
]

# The per-command wrapper runs ``cd -- <cwd> || exit 126`` before the command when it
# may not fall back (an explicit workdir), so a 126 whose last line is the shell's error
# for that ``cd`` means the command never ran: the working directory is the problem, and
# the chmod hint above sends the model after the wrong file. The shell path may start
# with a drive letter, and bash localizes "line N: ".
_WRAPPER_CD_FAILURE = re.compile(r"(?:[A-Za-z]:)?[^:\n]*: (?:[^:\n]+ \d+ ?: )?cd: (.+): ([^:\n]+)")


def _wrapper_cd_hint(output: str) -> str | None:
    last_line = (output or "")[-_SCAN_CHARS:].rstrip().rsplit("\n", 1)[-1]
    match = _WRAPPER_CD_FAILURE.fullmatch(last_line)
    if not match:
        return None
    return (f"The command never ran: Atlas could not enter its working directory {match.group(1)} "
            f"({match.group(2)}) before running it, so a `cd` inside the command cannot help. Pass "
            "``cwd`` set to an accessible directory (on each call while this one stays unusable).")


# Masked-success detection: `cargo build 2>&1 | tail -20` exits with tail's 0 (no
# pipefail) and `cargo build || echo FAILED` with echo's 0, so the model can conclude a
# build passed while the output says it failed. Conservative: BOTH a masking command
# shape AND a strong tool-specific failure shape must hold, and read-only heads are
# excluded because their output legitimately contains error text. Advisory only —
# exit_code is never changed.
_PASSTHROUGH_CONSUMERS = r"(?:tail|head|cat|tee|less|more|wc|sort|uniq)"

_MASKING_SHAPES: list[tuple[re.Pattern[str], str]] = [
    # Top-level `... | tail -20` (not `||`); consumer must be the LAST segment.
    (re.compile(r"(?<!\|)\|(?!\|)\s*" + _PASSTHROUGH_CONSUMERS + r"\b[^|]*$"),
     "exit_code 0 here is the status of the last pipeline command (tail/head/cat/...), NOT of "
     "the command before the pipe — and the output contains failure indicators. Treat this run "
     "as FAILED until proven otherwise: re-run the command WITHOUT the pipe (output is "
     "auto-truncated and the full text is saved to a file, so piping through tail/head is never "
     "needed) to get the real exit code."),
    # `cmd || echo ...` / `cmd || true` — fallback swallows the failure status.
    (re.compile(r"\|\|\s*(?:echo\b|printf\b|true\b|:\s|:$)"),
     "exit_code 0 here is the status of the `||` fallback (echo/true), NOT of the command "
     "before it — and the output contains failure indicators. Treat this run as FAILED until "
     "proven otherwise: re-run the command bare to get its real exit code."),
]

_READONLY_HEADS = frozenset({
    "grep", "rg", "ag", "find", "ls", "cat", "head", "tail", "jq", "awk",
    "sed", "strings", "zcat", "journalctl", "dmesg", "echo", "printf"})

# Strong failure shapes keyed to specific tools so that error-mentioning *content*
# (diffs, logs, commit messages) rarely matches.
_FAILURE_SHAPES = re.compile(
    r"(?:"
    r"error\[E\d+\]"                          # rustc
    r"|error: could not compile"              # cargo
    r"|error: aborting due to"                # rustc summary
    r"|Traceback \(most recent call last\)"   # python
    r"|(?m:^(?:=+ )?\d+ failed)"              # pytest summary
    r"|(?m:^FAILED (?:\S+::|\S+\.py))"        # pytest per-test lines
    r"|compilation terminated\."              # gcc/clang
    r"|npm ERR!"                              # npm
    r"|BUILD FAILED|Build FAILED"             # gradle/msbuild/echoed fallbacks
    r"|FAILED: "                              # ninja
    r"|(?m:^make(?:\[\d+\])?: \*\*\*)"        # make
    r")")


def _first_token(command: str) -> str:
    """Basename of the command head, skipping leading env-var assignments."""
    for token in (command or "").strip().split():
        if "=" not in token or token.startswith(("=", "./", "/")):
            return token.rsplit("/", 1)[-1]
    return ""


def annotate_masked_success(command: str, output: str) -> str | None:
    """Warning note when an exit-0 result likely masks a failure (caller gates on 0)."""
    cmd = command or ""
    window = (output or "")[:_SCAN_CHARS]
    if (not cmd or not window or _first_token(cmd) in _READONLY_HEADS
            or not _FAILURE_SHAPES.search(window)):
        return None
    return next((note for rx, note in _MASKING_SHAPES if rx.search(cmd)), None)


def annotate_failure(command: str, exit_code: int, output: str) -> str | None:
    """One short recovery hint for a failed command, or None (exit 0)."""
    if exit_code == 0:
        return None
    if exit_code == 126 and (hint := _wrapper_cd_hint(output)):
        return hint
    window = (output or "")[:_SCAN_CHARS]
    for fn in _OUTPUT_HINTS if window else ():
        try:
            if hint := fn(command or "", window):
                return hint
        except (re.error, IndexError, KeyError):
            continue
    return _EXIT_CODE_HINTS.get(exit_code)


def annotate_exit_code_fields(
    data: dict[str, Any], command: str, exit_code: int | None, output: str = "",
) -> None:
    """Attach optional ``exit_code_meaning`` / ``hint`` keys to a result dict in place.

    Pure annotation: nothing is added for a plain success, and no existing key (notably
    ``is_error``) is touched. Re-annotating (e.g. a timeout that reports 124 over the
    kill code) replaces the earlier meaning/hint instead of stacking them.
    """
    data.pop("exit_code_meaning", None)
    data.pop("hint", None)
    if exit_code is None:
        return
    meaning = interpret_exit_code(command, exit_code)
    if meaning:
        data["exit_code_meaning"] = meaning
    hint = (annotate_masked_success(command, output) if exit_code == 0
            else None if meaning else annotate_failure(command, exit_code, output))
    if hint:
        data["hint"] = hint


def git_command_timeout(action: str, requested: Any = None) -> float:
    """Bound git provider operations with short read deadlines and a push hook budget."""
    if requested is None:
        return {"diff": 20.0, "push": 600.0}.get(action, 15.0)
    if isinstance(requested, bool):
        raise ValueError("Git timeout must be a finite positive number of seconds")
    try:
        timeout = float(requested)
    except (TypeError, ValueError) as exc:
        raise ValueError("Git timeout must be a finite positive number of seconds") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Git timeout must be a finite positive number of seconds")
    return timeout


def _decode_process_output(raw: bytes) -> str:
    """Decode UTF-8 first, then detect a local command's legacy encoding."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes

        match = from_bytes(raw).best()
        if match is not None and match.encoding:
            encoding = match.encoding
            if encoding.casefold().replace("-", "") in {"ibm866", "cp866"}:
                punctuation = {0x91, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x99}
                if all(byte < 0x80 or byte in punctuation for byte in raw):
                    encoding = "cp1252"
            return raw.decode(encoding, errors="replace")
    except (ImportError, LookupError, ValueError):
        pass
    return raw.decode("utf-8", errors="replace")


def _read_text(item: dict[str, Any]) -> str:
    """One file read as the model should see it: a header line, then numbered lines.

    The old ``str(data)`` repr squeezed a file into one escaped Python string, so
    models copied ``\\n`` and escaped quotes into edit old_strings. Numbers use the
    ``N<TAB>`` form that the kernel editor strips from old_string automatically.
    """
    path = item.get("path", "")
    if "error" in item:
        return f"== {path}\nerror: {item['error']}"
    size = f"{item.get('total_size', item.get('size', 0))} bytes"
    if item.get("already_read_unchanged"):
        hint = str(item.get("dedup_hint") or "Unchanged content was already read in this conversation.")
        fingerprint = str(item.get("sha256") or "")
        digest = f" SHA-256: {fingerprint}." if fingerprint else ""
        return f"== {path} ({size}; unchanged read deduplicated)\n{hint}{digest}"
    if item.get("encoding") == "base64":
        return f"== {path} (binary, {size}, base64)\n{item.get('content', '')}"
    notes = [size]
    if "byte_offset" in item:
        notes.append(f"bytes from {item['byte_offset']}")
        if item.get("truncated"):
            notes.append(f"more from byte_offset={item.get('next_byte_offset')}")
        return f"== {path} ({', '.join(notes)})\n{item.get('content', '')}"
    start = int(item.get("offset") or 1)
    if item.get("truncated"):
        notes.append(f"more from offset={item.get('next_offset')}")
    lines = str(item.get("content", "")).split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    body = "\n".join(f"{start + index}\t{line.rstrip(chr(13))}" for index, line in enumerate(lines))
    return f"== {path} ({', '.join(notes)})\n{body}" if body else f"== {path} ({', '.join(notes)}, empty)"


def _file_result_text(args: dict[str, Any], data: dict[str, Any]) -> str:
    if args.get("action") == "read":
        if isinstance(data.get("files"), list):
            return "\n\n".join(_read_text(item) for item in data["files"])
        return _read_text(data)
    return json.dumps(data, ensure_ascii=False, indent=1, default=str)


def _trim_partial_char(raw: bytes, encoding: str) -> bytes:
    """Drop a multi-byte character cut in half at the end of a byte page."""
    if encoding.lower().replace("-", "").replace("_", "") not in ("utf8", "utf8sig"):
        return raw
    for back in range(1, min(4, len(raw)) + 1):
        lead = raw[-back]
        if lead & 0xC0 != 0x80:  # found the start byte of the last character
            width = 1 if lead < 0x80 else 2 if lead >> 5 == 0b110 else 3 if lead >> 4 == 0b1110 else 4
            return raw[:-back] if width > back else raw
    return raw


@functools.lru_cache(maxsize=32)
def _probe_shell(path: str) -> bool:
    """Validate a shell executable without invoking an intermediate shell."""
    candidate = Path(path)
    if not candidate.is_file():
        return False
    if os.name != "nt" and os.access(path, os.X_OK):
        return True
    try:
        subprocess.run(
            [path, "--version"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=1.0, check=True,
            creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),
        )
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def _find_git_bash() -> str | None:
    """Find MSYS/Git Bash, preferring the installation paired with Git on PATH."""
    candidates: list[Path] = []
    git = shutil.which("git.exe") or shutil.which("git")
    if git:
        git_root = Path(git).resolve().parent.parent
        candidates.extend((git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"))
    for candidate in (shutil.which("bash.exe"), shutil.which("bash")):
        if candidate:
            candidates.append(Path(candidate))
    for candidate in candidates:
        normalized = str(candidate).lower().replace("/", "\\")
        if os.name == "nt" and ("\\windowsapps\\" in normalized or "\\system32\\" in normalized):
            continue
        resolved = shutil.which(str(candidate)) or str(candidate)
        if _probe_shell(resolved):
            return resolved
    return None


def _find_posix_shell(name: str) -> str | None:
    candidate = shutil.which(name)
    if candidate and _probe_shell(candidate):
        return candidate
    for directory in ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"):
        fallback = str(Path(directory) / name)
        if _probe_shell(fallback):
            return fallback
    return None


def _effective_shell(shell: str, git_bash: str | None, *, windows: bool) -> tuple[str, str | None]:
    if shell == "auto":
        # Honor an installed Atlas preference first, then the user's supported
        # SHELL preference on POSIX, then a stable platform candidate order.
        from atlas.config import get_config

        configured = str(get_config().get("local_execution.default_shell", "") or "").strip().lower()
        preferred = configured or os.environ.get("ATLAS_DEFAULT_SHELL", "").strip().lower()
        user_shell_path = ""
        if not windows and not preferred:
            user_shell_path = os.environ.get("SHELL", "").strip()
            user_shell = Path(user_shell_path).name.casefold()
            preferred = user_shell if user_shell in {"bash", "zsh"} else ""
        if preferred in {"bash", "powershell", "cmd", "zsh"}:
            if (not configured and not windows and user_shell_path
                    and Path(user_shell_path).name.casefold() == preferred
                    and _probe_shell(user_shell_path)):
                return preferred, user_shell_path
            if preferred == "bash" and windows and git_bash:
                return "bash", git_bash
            if preferred == "bash" and not windows:
                resolved = _find_posix_shell("bash")
                if resolved:
                    return "bash", resolved
            if preferred == "zsh" and not windows and _find_posix_shell("zsh"):
                return "zsh", None
            if preferred == "powershell" and (shutil.which("powershell.exe") or shutil.which("pwsh")):
                return "powershell", None
            if preferred == "cmd" and (os.environ.get("COMSPEC") or shutil.which("cmd.exe")):
                return "cmd", None
        if preferred:
            log.warning("local_execution.invalid_shell_preference", shell=preferred)
        if windows:
            return ("bash", git_bash) if git_bash else ("powershell", None)
        for candidate in ("zsh", "bash"):
            resolved = _find_posix_shell(candidate)
            if resolved:
                return candidate, resolved
        raise ValueError("No usable shell was found (looked for zsh, bash); install one or set local_execution.default_shell.")
    if shell == "bash":
        if windows and not git_bash:
            raise ValueError("Git Bash is not installed; choose PowerShell or cmd explicitly.")
        resolved = git_bash if windows else _find_posix_shell("bash")
        if not resolved:
            raise ValueError("bash executable was not found or is not executable")
        return "bash", resolved
    if shell == "zsh":
        if windows:
            raise ValueError("zsh is supported only on POSIX hosts; choose an installed Windows shell.")
        resolved = _find_posix_shell("zsh")
        if not resolved:
            raise ValueError("zsh executable was not found or is not executable")
        return "zsh", resolved
    return shell, None


def _shell_identity(shell: str = "auto") -> tuple[str, str]:
    """Resolve a user-facing shell label and executable path without starting it."""
    selected, resolved = _effective_shell(shell, _find_git_bash(), windows=os.name == "nt")
    if selected == "bash" and resolved:
        path = resolved
    elif selected in {"bash", "zsh"}:
        path = resolved or shutil.which(selected) or selected
    elif selected == "powershell":
        path = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
    elif selected == "cmd":
        path = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
    else:
        path = selected
    return selected, str(Path(path).resolve()) if Path(path).exists() else path


def _tool(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


LOCAL_TOOLS = [
    _tool(
        "local_shell",
        (
            "Run a shell command on this machine and return its output.\n"
            "- Relative paths use the active session workspace; with no selected workspace they use Atlas's "
            "configured/launch working directory shown in the environment. Provide cwd explicitly if needed.\n"
            "- shell: on Windows prefer \"bash\" (Git Bash, POSIX syntax: forward slashes, $VAR, &&). "
            "Use \"powershell\" only for PowerShell cmdlets, and then write PowerShell syntax only.\n"
            "- Never pass multi-line code inline (python -c, node -e, heredocs inside quotes): nested "
            "quotes are the most common cause of failures here. Run it in one call instead: local_exec "
            "with executable=\"python\", args=[\"-\"], stdin=<the code> (node: args=[\"-\"]). Write a "
            "script file only when you will run it again.\n"
            "- Quote paths that contain spaces. Don't nest one shell's quoting inside another's.\n"
            "- For a program with many or complex arguments use local_exec (argv array, no quoting).\n"
            "- Set cwd instead of chaining cd. Use detached or local_process for servers and anything "
            "long-running.\n"
            "- A nonzero exit code is a result, not a crash: read the output before deciding what to do.\n"
            "- Don't use this to read, search or edit files when a dedicated tool exists "
            "(local_file read/list/glob/search, grep, glob, edit, write)."
        ),
        {
            "shell": {"type": "string", "enum": ["auto", "powershell", "cmd", "bash"], "default": "auto"},
            "command": {"type": "string"},
            "cwd": {"type": "string"},
            "env": {"type": "object", "additionalProperties": {
                "type": ["string", "null"],
                "description": "String overrides a variable; {{secret:NAME}} resolves a saved secret handle at launch. null removes it from the inherited environment.",
            }},
            "stdin": {"type": "string"},
            "timeout": {"type": "number"},
            "max_output_bytes": {"type": "integer", "minimum": 1},
            "yield_time_ms": {"type": "integer", "minimum": 250, "maximum": 30000},
            "detached": {"type": "boolean"},
            "keep_stdin": {"type": "boolean"},
            "pty": {"type": "boolean"},
            "sandbox_permissions": {"type": "string", "enum": [
                "read-only", "workspace-write", "danger-full-access",
            ]},
            "justification": {"type": "string"},
        },
        ["command"],
    ),
    _tool(
        "local_exec",
        (
            "Run an installed program directly with an argv array, without any shell. Each "
            "argument is passed as-is, so there is no quoting or escaping to get wrong. Prefer this "
            "over local_shell when arguments contain spaces, quotes or JSON (e.g. executable=\"python\", "
            "args=[\"script.py\", \"--name\", \"a b\"]). Works for python, node, npm, npx, git and any "
            "other executable on PATH. Shell features (pipes, redirects, globs, &&) are not available.\n"
            "- Relative paths use the active session workspace; with no selected workspace they use Atlas's "
            "configured/launch working directory shown in the environment. Provide cwd explicitly if needed.\n"
            "- One-off multi-line code: executable=\"python\" (or \"node\"), args=[\"-\"], stdin=<the "
            "code>. It runs in this single call with no quoting and no file to write first."
        ),
        {
            "executable": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "cwd": {"type": "string"},
            "env": {"type": "object", "additionalProperties": {
                "type": ["string", "null"],
                "description": "String overrides a variable; {{secret:NAME}} resolves a saved secret handle at launch. null removes it from the inherited environment.",
            }},
            "stdin": {"type": "string"},
            "timeout": {"type": "number"},
            "max_output_bytes": {"type": "integer", "minimum": 1},
            "detached": {"type": "boolean"},
            "sandbox_permissions": {"type": "string", "enum": [
                "read-only", "workspace-write", "danger-full-access",
            ]},
            "justification": {"type": "string"},
        },
        ["executable"],
    ),
    _tool(
        "local_process",
        (
            "Start, inspect, read full stdout/stderr logs, wait for, cancel, or list processes "
            "started by Atlas, and write, submit, close stdin, or hand off a running process."
        ),
        {
            "action": {
                "type": "string",
                "enum": [
                    "start", "status", "read", "wait", "cancel", "list",
                    "write_stdin", "submit_stdin", "close_stdin", "handoff",
                ],
            },
            "execution_id": {"type": "string"},
            "executable": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "shell": {"type": "string", "enum": ["auto", "powershell", "cmd", "bash"]},
            "command": {"type": "string"},
            "cwd": {"type": "string"},
            "env": {"type": "object", "additionalProperties": {
                "type": ["string", "null"],
                "description": "String overrides a variable; {{secret:NAME}} resolves a saved secret handle at launch. null removes it from the inherited environment.",
            }},
            "stdin": {"type": "string"},
            "timeout": {"type": "number"},
            "max_output_bytes": {"type": "integer", "minimum": 1},
            "yield_time_ms": {"type": "integer", "minimum": 250, "maximum": 30000},
            "detached": {"type": "boolean"},
            "keep_stdin": {"type": "boolean"},
            "pty": {"type": "boolean"},
            "data": {"type": "string"},
            "stream": {"type": "string", "enum": ["stdout", "stderr"]},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
            "idle_timeout": {"type": "number", "minimum": 0.1, "maximum": 30},
            "sandbox_permissions": {"type": "string", "enum": [
                "read-only", "workspace-write", "danger-full-access",
            ]},
            "justification": {"type": "string"},
        },
        ["action"],
    ),
    _tool(
        "job_list",
        "List background shell and registered subagent jobs owned by this run.",
        {},
        [],
    ),
    _tool(
        "job_output",
        "Read the bounded output ring for a background job owned by this run.",
        {
            "job_id": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 262144},
        },
        ["job_id"],
    ),
    _tool(
        "job_kill",
        "Cancel a running background job owned by this run.",
        {"job_id": {"type": "string"}},
        ["job_id"],
    ),
    _tool(
        "local_file",
        (
            "Read files and manage files or directories at any local path: read, list, glob, search, "
            "stat, mkdir, copy, move, delete, plus write/append.\n"
            "- Relative paths use the active session workspace; with no selected workspace they use Atlas's "
            "configured/launch working directory shown in the environment. Provide cwd explicitly if needed.\n"
            "- To change a text file, read it here first, then use edit (targeted replacement) or "
            "write (whole file). Use write/append here only when edit and write are not offered.\n"
            "- Need several files? Pass them all in paths (up to 20) in one read call instead of "
            "reading one file per turn. Reads show numbered lines (N<TAB>text); don't copy the "
            "numbers into edits.\n"
            "- Large files: read a range with offset/limit instead of the whole file."
        ),
        {
            "action": {
                "type": "string",
                "enum": [
                    "read",
                    "write",
                    "append",
                    "patch",
                    "mkdir",
                    "copy",
                    "move",
                    "delete",
                    "list",
                    "glob",
                    "search",
                    "stat",
                ],
            },
            "path": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}, "maxItems": _MAX_BATCH_READ,
                      "description": "read only: several whole files in one call (instead of path)."},
            "destination": {"type": "string"},
            "cwd": {"type": "string"},
            "content": {"type": "string"},
            "patch": {
                "type": "string",
                "description": (
                    "patch only: unified-diff hunks ('@@ -a,b +c,d @@'). Applied "
                    "atomically; a context mismatch or a second candidate match is "
                    "refused and the file is left untouched."
                ),
            },
            "encoding": {"type": "string"},
            "offset": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_READ_LINES},
            "byte_offset": {"type": "integer", "minimum": 0},
            "byte_limit": {"type": "integer", "minimum": 1, "maximum": _MAX_READ_PAGE_BYTES},
            "binary": {"type": "boolean"},
            "dedupe_unchanged": {"type": "boolean", "default": False,
                                 "description": "For complete reads, return a fingerprint and a short already-read hint instead of repeating unchanged content."},
            "pdf_pages": {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 8,
                          "description": "Read selected 1-based pages of a PDF (up to 8 per call)."},
            "pdf_multimodal": {"type": "boolean", "default": False,
                               "description": "Include extractable PDF page images in the native image multimodal envelope when supported; text remains available as fallback."},
            "recursive": {"type": "boolean"},
            "pattern": {"type": "string"},
            "query": {"type": "string"},
        },
        ["action"],
    ),
    _tool(
        "local_edit",
        (
            "Make a precise string-replacement edit in an existing text file. "
            "You must local_file-read the file first; old_string must match exactly "
            "and uniquely unless replace_all is set."
        ),
        {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"},
            "encoding": {"type": "string"},
            "cwd": {"type": "string"},
        },
        ["path", "old_string", "new_string"],
    ),
    _tool(
        "local_edit_batch",
        "Validate exact replacements in multiple workspace files, then apply them as one rollback-capable batch.",
        {"edits": {"type": "array", "minItems": 1, "maxItems": 32, "items": {
            "type": "object", "properties": {
                "path": {"type": "string"}, "old_string": {"type": "string"},
                "new_string": {"type": "string"}, "replace_all": {"type": "boolean"},
                "encoding": {"type": "string"},
            }, "required": ["path", "old_string", "new_string"], "additionalProperties": False,
        }}}, ["edits"],
    ),
    _tool(
        "local_git",
        (
            "Use the installed Git CLI in any local repository. Supports status, diff, log, "
            "branch, add, commit, pull, fetch, and push."
        ),
        {
            "action": {
                "type": "string",
                "enum": [
                    "status",
                    "diff",
                    "log",
                    "branch",
                    "add",
                    "commit",
                    "pull",
                    "fetch",
                    "push",
                ],
            },
            "repo": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "message": {"type": "string"},
            "paths": {"type": "array", "items": {"type": "string"}},
            "timeout": {"type": "number"},
        },
        ["action", "repo"],
    ),
]

TERMINAL_TOOLS = [
    _tool("terminal_open", "Open an owner-scoped PowerShell terminal in the selected local workspace.", {
        "type": {"type": "string", "enum": ["powershell"]},
        "cwd": {"type": "string"},
        "name": {"type": "string", "maxLength": 80},
    }, ["type", "cwd"]),
    _tool("terminal_send", "Send text to an owned terminal session and wait briefly for output.", {
        "sessionId": {"type": "string"}, "text": {"type": "string", "maxLength": 16000},
        "submit": {"type": "boolean", "default": True},
        "timeout": {"type": "number", "minimum": 0.1, "maximum": 10},
    }, ["sessionId", "text"]),
    _tool("terminal_read", "Read bounded output from an owned terminal session.", {
        "sessionId": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
        "count": {"type": "integer", "minimum": 1, "maximum": 65536},
    }, ["sessionId"]),
    _tool("terminal_signal", "Interrupt an owned terminal session with Ctrl+C.", {
        "sessionId": {"type": "string"},
        "signal": {"type": "string", "enum": ["interrupt"]},
    }, ["sessionId", "signal"]),
    _tool("terminal_close", "Close an owned terminal session and reap its process tree.", {
        "sessionId": {"type": "string"},
    }, ["sessionId"]),
    _tool("terminal_list", "List terminal sessions owned by the current conversation agent.", {}, []),
]


class _PtyReader:
    def __init__(self, process: Any) -> None:
        self.process = process

    async def read(self, size: int) -> bytes:
        try:
            value = await asyncio.to_thread(self.process.read, size)
        except (EOFError, OSError, ValueError):
            if self.process.isalive():
                raise
            return b""
        return value.encode("utf-8")


class _PtyWriter:
    def __init__(self, process: Any) -> None:
        self.process = process
        self._pending = bytearray()
        self._closing = False

    def write(self, data: bytes) -> None:
        if self._closing:
            raise ValueError("PTY stdin is closed")
        self._pending.extend(data)

    async def drain(self) -> None:
        payload = bytes(self._pending).decode("utf-8", errors="replace")
        self._pending.clear()
        if payload:
            await asyncio.to_thread(self.process.write, payload)

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True

    async def wait_closed(self) -> None:
        if self._closing:
            await asyncio.to_thread(self.process.sendcontrol, "z")
            await asyncio.to_thread(self.process.write, "\r")


class _AsyncPtyProcess:
    def __init__(self, process: Any) -> None:
        self._pty = process
        self.pid = process.pid
        self.returncode: int | None = None
        self.stdin = _PtyWriter(process)
        self.stdout = _PtyReader(process)
        self.stderr = None

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = await asyncio.to_thread(self._pty.wait)
        return self.returncode or 0

    def send_signal(self, _signal: int) -> None:
        self._pty.sendintr()


@dataclass
class LocalProcess:
    execution_id: str
    process: Any
    command: str
    cwd: str
    started_monotonic: float
    started_at: str
    owner_run_id: str | None
    detached: bool
    pty: bool = False
    last_output_monotonic: float = 0.0
    exit_code_command: str = ""
    #: True when the record was started from an explicit executable + argv
    #: (``local_exec``): a nonzero exit is the program's own return code, not
    #: a failure of the tool, so it must surface as data rather than is_error.
    direct_exec: bool = False
    shell_name: str = "none (direct argv)"
    shell_path: str = ""
    state: str = "running"
    exit_code: int | None = None
    stdout_path: Path = field(default_factory=Path)
    stderr_path: Path = field(default_factory=Path)
    stdout_size: int = 0
    stderr_size: int = 0
    output_bytes_total: int = 0
    output_bytes_dropped: int = 0
    output_truncated: bool = False
    log_bytes_stored: int = 0
    max_log_bytes: int = MAX_PROCESS_LOG_BYTES
    truncation_marker_written: bool = False
    cancel_note: str = ""
    pump_tasks: list[asyncio.Task[None]] = field(default_factory=list)
    wait_task: asyncio.Task[None] | None = None
    cancelled: bool = False
    handoff_note: str = ""
    notification_callback: Any = None
    conversation_id: str = ""
    terminal_owner_id: str | None = None
    terminal_session_id: str | None = None
    terminal_workspace_root: str | None = None
    notification_task: asyncio.Task[None] | None = None
    notification_sequence: int = 0
    notify_on_complete: bool = False
    watch_patterns: list[str] = field(default_factory=list)
    watch_tail: str = ""
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: Windows kill-on-close Job Object holding this process tree, when the
    #: host could create one.  ``None`` on POSIX/assignment failure; the
    #: process-group fallback still applies.
    job_handle: Any = None
    #: Sandbox facts for a confined child: the mode that ran and whether the
    #: argv was actually wrapped by a provider.  ``None`` for unconfined runs.
    sandbox_mode: str | None = None
    sandbox_confined: bool = False
    sandbox_workdir: str = ""
    #: Why a confining mode ran without kernel confinement (capability boundary).
    sandbox_note: str = ""

    def summary(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "pid": self.process.pid,
            "command": self.command,
            "cwd": self.cwd,
            "shell": (
                f"Shell: {self.shell_name} ({self.shell_path})" if self.shell_path
                else f"Shell: {self.shell_name}"
            ),
            "state": self.state,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "duration_seconds": round(time.monotonic() - self.started_monotonic, 3),
            "detached": self.detached,
            "pty": self.pty,
            "handoff_note": self.handoff_note,
            "output_bytes_total": self.output_bytes_total,
            "output_bytes_dropped": self.output_bytes_dropped,
            "output_truncated": self.output_truncated,
            "cancel_note": self.cancel_note,
        }


def _process_owner_allowed(record: LocalProcess, run_id: str | None) -> bool:
    """Unowned/handoff processes are shared; a live run owns its own handles."""
    if record.terminal_owner_id is not None:
        return False
    owner = record.owner_run_id
    return owner is None or (run_id is not None and owner == run_id)


def _wait_reason(record: LocalProcess, *, timed_out: bool = False) -> str:
    """Classify a terminal wait result using the DSH closed reason set."""
    if timed_out:
        return "timeout"
    if record.state != "running":
        return "session_exit"
    return "stdin_read" if record.pty else "inferred_idle"


def _unique_normalized_edit_match(content: str, requested: str) -> tuple[list[int], str | None]:
    """Return line numbers and exact source block for a unique whitespace-only match."""
    def normalized_lines(value: str) -> list[str]:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        return [line.expandtabs(4).strip() for line in value.splitlines()]

    wanted = normalized_lines(requested)
    if not wanted or not any(wanted):
        return [], None
    source_lines = content.splitlines(keepends=True)
    source_keys = [line.rstrip("\r\n").expandtabs(4).strip() for line in source_lines]
    starts = [index for index in range(len(source_keys) - len(wanted) + 1)
              if source_keys[index:index + len(wanted)] == wanted]
    if not starts:
        return [], None
    if len(starts) != 1:
        return [index + 1 for index in starts], None
    start = starts[0]
    offsets = [0]
    for line in source_lines:
        offsets.append(offsets[-1] + len(line))
    return [start + 1], content[offsets[start]:offsets[start + len(wanted)]]


class LocalExecutionRuntime:
    """Owns only processes it starts and exposes arbitrary-path local tools."""

    def __init__(self, output_callback: OutputCallback | None = None) -> None:
        self.permission_mode = get_config().local_execution_permission_mode
        self.output_callback = output_callback
        self._processes: dict[str, LocalProcess] = {}
        self._terminal_sessions: dict[str, str] = {}
        self._closed = False
        # Session-scoped read/modify versions live in atlas.fs (single
        # implementation shared with the patch engine and the editor facade).
        self._observations = fs_observation.ObservationPolicy()
        self._read_fingerprints: dict[tuple[str, str, str], tuple[str, str]] = {}

    @staticmethod
    def _file_version(path: Path) -> dict[str, Any]:
        return fs_observation.file_version(path).as_dict()

    @staticmethod
    def _observation_identity(path: Path, args: dict[str, Any]) -> tuple[str, str]:
        return str(args.get("_atlas_conversation_id") or ""), str(path)

    def _record_observation(self, path: Path, args: dict[str, Any], token: Any) -> None:
        session_id, resolved = self._observation_identity(path, args)
        self._observations.record(session_id, resolved, token)

    def _get_observation(self, path: Path, args: dict[str, Any]) -> dict[str, Any] | None:
        session_id, resolved = self._observation_identity(path, args)
        observed = self._observations.get(session_id, resolved)
        return None if observed is None else observed.as_dict()

    def _require_current_observation(
        self, path: Path, args: dict[str, Any], *, allow_unobserved_create: bool = False,
    ) -> dict[str, Any]:
        session_id, resolved = self._observation_identity(path, args)
        try:
            token = self._observations.require_current(
                session_id, resolved, allow_unobserved_create=allow_unobserved_create,
            )
        except fs_observation.NotObservedError as exc:
            # Preserve the historical ValueError contract for callers/tests that
            # distinguish argument-shaped failures from state-shaped ones.
            raise ValueError(str(exc)) from exc
        return token.as_dict()

    def _require_not_stale(self, path: Path, args: dict[str, Any]) -> dict[str, Any]:
        """Patch guard: refuse only a *recorded* observation that no longer matches."""
        session_id, resolved = self._observation_identity(path, args)
        return self._observations.require_not_stale(session_id, resolved).as_dict()

    def get_tools_for_llm(self) -> list[dict[str, Any]]:
        tools = copy.deepcopy(LOCAL_TOOLS)
        if os.name == "nt":
            try:
                import winpty  # noqa: F401
            except ImportError:
                pass
            else:
                tools.extend(copy.deepcopy(TERMINAL_TOOLS))
        try:
            shell_name, shell_path = _shell_identity()
        except (OSError, RuntimeError, ValueError):
            shell_name, shell_path = ("unknown", "unavailable")
        try:
            cwd = self._agent_cwd()
            home = Path.home().resolve()
        except (OSError, RuntimeError):
            cwd = Path.cwd().resolve()
            home = None
        home_default = home is not None and cwd == home
        for tool in tools:
            function = tool.get("function") or {}
            shell_schema = ((function.get("parameters") or {}).get("properties") or {}).get("shell")
            if os.name != "nt" and isinstance(shell_schema, dict):
                shell_schema["enum"] = [*shell_schema.get("enum", []), "zsh"]
            if function.get("name") not in {
                "local_shell", "local_exec", "local_process", "local_file", "local_edit",
            }:
                continue
            if home_default:
                detail = (
                    f"Current Atlas working directory: {cwd}. No project/workspace is selected; "
                    "relative paths and commands without cwd are rejected here. Select a workspace "
                    "or provide an explicit cwd (or an absolute file path).\n"
                )
            else:
                detail = (
                    f"Current Atlas working directory: {cwd}. Relative paths use the active session "
                    "workspace when selected, otherwise this directory.\n"
                )
            function["description"] = detail + str(function.get("description") or "")
            if function.get("name") in {"local_shell", "local_process"}:
                function["description"] = (
                    f"Shell: {shell_name} ({shell_path}). This is the actual default shell for this run; "
                    "use syntax for this shell unless an explicit shell argument selects another one.\n"
                    + function["description"]
                )
        return tools

    @staticmethod
    def _agent_cwd() -> Path:
        """Use the same configured/session cwd as Atlas's CLI and environment prompt."""
        try:
            from atlas.engine.kernel.toolkit.runtime_cwd import resolve_agent_cwd

            return resolve_agent_cwd().expanduser().resolve()
        except ImportError:
            return Path.cwd().resolve()

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
        output_callback: OutputCallback | None = None,
        event_callback: Any = None,
        cancel_event: Any = None,
        terminal_owner_id: str | None = None,
        approval: Any = None,
    ) -> dict[str, Any]:
        from atlas import secrets_store
        args = dict(arguments or {})
        explicit_sandbox_request = "sandbox_permissions" in args
        if explicit_sandbox_request:
            from atlas.safety.sandbox_escalation import (
                SandboxEscalationError,
                approve_escalation,
                escalation_request_from_arguments,
            )
            from atlas.safety.sandbox_policy import SandboxPolicyError

            if name not in {"local_shell", "local_exec", "local_git"}:
                return self._error("Per-call sandbox permissions require a local execution tool.")

            async def ask(payload: dict[str, Any]) -> Any:
                command = {key: args[key] for key in (
                    "command", "cmd", "executable", "args", "cwd", "repo", "action",
                ) if key in args}
                arguments = _redact_nested(
                    {**command, **payload["arguments"], "_approval_no_always": True},
                    secrets_store.redact,
                )
                return await approval(
                    "escalation", name, arguments, secrets_store.redact(payload["reason"]),
                    payload["risk"], payload["operation"],
                )

            try:
                request = escalation_request_from_arguments(
                    args, effective_mode=self._sandbox_policy(args).mode,
                )
                if request is None:
                    return self._error("Sandbox permission request requires a mode and justification.")
                args["_atlas_sandbox_mode"] = await approve_escalation(
                    request, approver=ask if approval is not None else None,
                    agent=approval, call_id=f"sandbox:{name}", tool_name=name,
                    signal=cancel_event,
                )
            except (SandboxEscalationError, SandboxPolicyError) as exc:
                return self._error(secrets_store.redact(str(exc)))
            if cancel_event is not None and cancel_event.is_set():
                return self._error("Sandbox permission request was cancelled.")
            args.pop("sandbox_permissions")
            args.pop("justification")
        project_id = args.pop("_atlas_project_id", None)
        if isinstance(args.get("env"), dict):
            try:
                args["env"] = secrets_store.resolve_env(args["env"], project_id)
            except ValueError as exc:
                return self._error(str(exc))
        original_callback = output_callback
        if original_callback is not None:
            async def safe_output(*items: Any, **kwargs: Any) -> Any:
                if items and isinstance(items[0], str): items = (secrets_store.redact(items[0]), *items[1:])
                if "text" in kwargs: kwargs["text"] = secrets_store.redact(kwargs["text"])
                return await original_callback(*items, **kwargs)
            output_callback = safe_output
        result = await self._call_tool_unredacted(name, args, run_id=run_id, output_callback=output_callback,
            event_callback=event_callback, cancel_event=cancel_event,
            terminal_owner_id=terminal_owner_id, approval=approval)
        if not explicit_sandbox_request:
            result = await self._maybe_escalate(
                name, args, result,
                run_id=run_id, output_callback=output_callback,
                event_callback=event_callback, cancel_event=cancel_event,
                approval=approval,
            )
        return _redact_nested(result, secrets_store.redact)

    async def _call_tool_unredacted(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        run_id: str | None = None,
        output_callback: OutputCallback | None = None,
        event_callback: Any = None,
        cancel_event: Any = None,
        terminal_owner_id: str | None = None,
        approval: Any = None,
    ) -> dict[str, Any]:
        args = dict(arguments or {})
        output_callback = output_callback or self.output_callback
        if self.permission_mode != "full_access":
            return self._error(
                f"Local execution is disabled by permission_mode={self.permission_mode!r}."
            )
        if self._closed:
            return self._error("Local execution runtime is shutting down.")
        try:
            if name.startswith("terminal_"):
                if os.name != "nt":
                    return self._error("Atlas local terminals require Windows PTY support.")
                try:
                    import winpty  # noqa: F401
                except ImportError:
                    return self._error("Atlas local terminals require pywinpty.")
                return await self._terminal_operation(
                    name, args, terminal_owner_id=terminal_owner_id, approval=approval,
                )
            # Match CLI agents: use the session's declared workspace when one
            # exists, otherwise use Atlas's configured/launch working directory.
            # A desktop backend launched in the user's home is not a project
            # selection; reject implicit relative paths there so they cannot
            # silently read or execute against C:\Users\<user>.
            uses_cwd = name in {"local_shell", "local_exec"}
            uses_cwd = uses_cwd or (name == "local_process" and args.get("action") == "start")
            if name in {"local_file", "local_edit", "local_edit_batch"}:
                raw_paths = args.get("paths") if name == "local_file" else None
                if name == "local_edit_batch":
                    candidates = [item.get("path") for item in args.get("edits", [])
                                  if isinstance(item, dict)]
                else:
                    candidates = raw_paths if isinstance(raw_paths, list) else [args.get("path")]
                uses_cwd = any(
                    bool(value) and not Path(os.path.expandvars(os.path.expanduser(str(value)))).is_absolute()
                    for value in candidates
                )
            if uses_cwd and not str(args.get("cwd") or "").strip():
                workspace = self._workspace_root(args)
                if workspace is not None:
                    args["cwd"] = str(workspace)
                else:
                    args["cwd"] = str(self._default_cwd())
            self._validate_execution_args(name, args)
            precheck_denial = await self._precheck_gate(name, args, approval)
            if precheck_denial is not None:
                return precheck_denial
            if name == "local_file" and args.get("action") == "read" and args.get("paths"):
                data = await asyncio.to_thread(self._read_many, args)
                return {
                    "data": data,
                    "content": [{"type": "text", "text": _file_result_text(args, data)}],
                    "is_error": all("error" in item for item in data["files"]),
                }
            if name == "local_file":
                data = await asyncio.to_thread(
                    self._file_operation, args,
                    cancel_check=(cancel_event.is_set if cancel_event is not None else None),
                )
                if data.get("_multimodal"):
                    return {"data": data, "content": data["content"], "is_error": False}
                return {
                    "data": data,
                    "content": [{"type": "text", "text": _file_result_text(args, data)}],
                    "is_error": False,
                }
            elif name == "local_edit":
                data = await asyncio.to_thread(self._edit_operation, args)
            elif name == "local_edit_batch":
                data = await asyncio.to_thread(self._edit_batch_operation, args)
            elif name == "local_git":
                data = await self._git_operation(args, run_id, output_callback)
            elif name == "local_shell":
                process = await self._start_from_shell(args, run_id, output_callback)
                self._configure_notifications(
                    process, args, event_callback, str(args.get("_atlas_conversation_id") or ""),
                )
                return await self._execute_or_detach(process, args)
            elif name == "local_exec":
                process = await self._start_from_exec(args, run_id, output_callback)
                self._configure_notifications(
                    process, args, event_callback, str(args.get("_atlas_conversation_id") or ""),
                )
                return await self._execute_or_detach(process, args)
            elif name == "local_process":
                return await self._process_operation(args, run_id, output_callback, event_callback)
            else:
                return self._error(f"Unknown local tool: {name}")
            return {
                "data": data,
                "content": [{"type": "text", "text": str(data)}],
                "is_error": bool(data.get("is_error")) if name == "local_git" else False,
            }
        except asyncio.CancelledError:
            raise
        except SearchCancelledError:
            raise asyncio.CancelledError
        except (
            subprocess.SubprocessError,
            sqlite3.Error,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            ImportError,
            AssertionError,
        ) as exc:
            structured = self._structured_sandbox_failure(exc, args)
            if structured is not None:
                return structured
            log.warning("local_execution.tool_failed", tool=name, error=str(exc))
            return self._error(f"{type(exc).__name__}: {exc}")

    async def _terminal_operation(
        self, name: str, args: dict[str, Any], *, terminal_owner_id: str | None,
        approval: Any = None,
    ) -> dict[str, Any]:
        if not terminal_owner_id:
            raise PermissionError("Terminal tools require a trusted conversation owner.")
        if name == "terminal_list":
            sessions = [
                self._terminal_summary(record)
                for record in self._processes.values()
                if record.terminal_owner_id == terminal_owner_id
            ]
            return self._terminal_result({"sessions": sessions})
        if name == "terminal_open":
            if args.get("type") != "powershell":
                raise ValueError("Only the PowerShell terminal type is supported on this host.")
            raw_cwd = args.get("cwd")
            if not isinstance(raw_cwd, str) or not raw_cwd.strip() or raw_cwd.startswith("ssh://"):
                raise ValueError("terminal_open requires an existing local workspace directory.")
            cwd = Path(os.path.expandvars(os.path.expanduser(raw_cwd))).resolve()
            if not cwd.is_dir():
                raise NotADirectoryError(f"Terminal workspace does not exist: {cwd}")
            policy = self._sandbox_policy(args)
            if policy.mode == "read-only":
                # A PTY is an unrestricted interactive shell; it cannot carry a
                # read-only token in this executor, so opening one would hand the
                # model a write path the policy says it must not have.
                raise PermissionError(
                    "terminal_open is not available under read-only: an interactive "
                    "PowerShell cannot enforce the read-only policy."
                )
            executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe") or "powershell.exe"
            argv = [executable, "-NoLogo", "-NoProfile", "-NoExit"]
            spawn_env = None
            provider = self._confine_provider(policy)
            if provider is not None:
                cwd = Path(self._shell_executor("powershell").validate_workdir(str(cwd), policy))
                confined = await provider.confine([*argv, "-Command", "-"], policy)
                if confined.enforcement != "full":
                    raise RuntimeError(f"Cannot enforce {policy.mode} for the terminal.")
                argv = list(confined.argv)
                spawn_env = self._runner_env()
            session_id = f"pty-{uuid.uuid4().hex}"
            spawn = asyncio.create_task(self._spawn(
                argv, cwd, spawn_env, None,
                True, None, None, keep_stdin=True, pty=provider is None,
                max_log_bytes=MAX_TERMINAL_LOG_BYTES,
                terminal_owner_id=terminal_owner_id,
                terminal_session_id=session_id,
            ))
            try:
                record = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                try:
                    record = await asyncio.wait_for(asyncio.shield(spawn), timeout=5)
                except TimeoutError:
                    def reap_late(task: asyncio.Task[LocalProcess]) -> None:
                        if task.cancelled():
                            return
                        try:
                            late_record = task.result()
                        except (
                            subprocess.SubprocessError,
                            OSError,
                            RuntimeError,
                            ValueError,
                            TypeError,
                            KeyError,
                            AttributeError,
                        ):
                            return
                        asyncio.create_task(self._cancel_process(late_record))
                    spawn.add_done_callback(reap_late)
                    raise
                await self._cancel_process(record)
                raise
            record.sandbox_mode = policy.mode
            record.sandbox_confined = provider is not None
            record.terminal_workspace_root = policy.workspace_root
            self._terminal_sessions[session_id] = record.execution_id
            return self._terminal_result(self._terminal_summary(record))

        session_id = str(args.get("sessionId") or "")
        execution_id = self._terminal_sessions.get(session_id)
        record = self._processes.get(execution_id or "")
        if record is None or record.terminal_session_id != session_id:
            raise ValueError("Unknown terminal session.")
        if record.terminal_owner_id != terminal_owner_id:
            raise PermissionError("This terminal session belongs to a different agent.")
        if name == "terminal_read":
            offset = max(0, int(args.get("offset", 0)))
            count = max(1, min(int(args.get("count", 65536)), 65536))
            output = self._read_log(record, "stdout", offset, count)
            return self._terminal_result({
                "sessionId": session_id, "state": record.state,
                "offset": offset, "nextOffset": output["next_offset"],
                "text": output["text"], "truncated": record.output_truncated,
            })
        if name == "terminal_send":
            if record.state != "running":
                raise ValueError("Terminal session has exited.")
            text = args.get("text")
            if not isinstance(text, str) or len(text) > 16000:
                raise ValueError("terminal_send text must be at most 16000 characters.")
            policy = self._sandbox_policy(args)
            if policy.mode == "read-only":
                raise PermissionError(
                    "terminal_send is not available under read-only: the session's "
                    "interactive shell cannot accept commands in this mode."
                )
            if policy.mode == "workspace-write" and (
                not record.sandbox_confined or record.sandbox_mode != policy.mode
                or record.terminal_workspace_root != policy.workspace_root
            ):
                raise PermissionError("Open a terminal for the current workspace and sandbox policy before sending commands.")
            from atlas.safety.shell_sandbox import precheck_command

            advisory = precheck_command(text, shell="pwsh", workdir=record.cwd)
            # Check regardless of ``submit``: the text itself may contain a
            # newline, which the PTY executes without a separate submit.
            if advisory.requires_approval and str(
                advisory.severity or "high"
            ) in {"high", "critical"}:
                denial = await self._precheck_gate(
                    "terminal_send",
                    {
                        "command": text,
                        "cwd": record.cwd,
                        "shell": "powershell",
                        "_atlas_sandbox_mode": policy.mode,
                    },
                    approval,
                )
                if denial is not None:
                    denial["data"]["terminal_session_id"] = session_id
                    denial["data"]["terminal_blocked"] = True
                    return denial
            before = record.stdout_size
            action = "submit_stdin" if args.get("submit", True) else "write_stdin"
            await self._write_process_stdin(record, action, text)
            try:
                timeout = float(args.get("timeout", 4))
            except (TypeError, ValueError) as exc:
                raise ValueError("terminal_send timeout must be between 0.1 and 10 seconds.") from exc
            if not 0.1 <= timeout <= 10:
                raise ValueError("terminal_send timeout must be between 0.1 and 10 seconds.")
            deadline = time.monotonic() + timeout
            while record.stdout_size <= before and record.state == "running":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.05, remaining))
            output = self._read_log(record, "stdout", before, 65536)
            data = {
                "sessionId": session_id, "state": record.state,
                "offset": before, "nextOffset": output["next_offset"],
                "text": output["text"], "waitReason": (
                    "output" if output["next_offset"] > before else
                    "session_exit" if record.state != "running" else "timeout"
                ),
            }
            if advisory is not None and advisory.requires_approval:
                data["sandbox_precheck"] = advisory.as_payload()
            return self._terminal_result(data)
        if name == "terminal_signal":
            if args.get("signal") != "interrupt":
                raise ValueError("Only the interrupt signal is supported.")
            if record.state == "running":
                record.process.send_signal(signal.CTRL_BREAK_EVENT)
            return self._terminal_result({"sessionId": session_id, "state": record.state})
        if name == "terminal_close":
            await self._cancel_process(record)
            return self._terminal_result({
                "sessionId": session_id, "state": record.state,
                "closed": record.state != "running",
            })
        raise ValueError(f"Unknown terminal tool: {name}")

    @staticmethod
    def _terminal_summary(record: LocalProcess) -> dict[str, Any]:
        return {
            "sessionId": record.terminal_session_id,
            "name": "PowerShell",
            "cwd": record.cwd,
            "state": record.state,
            "startedAt": record.started_at,
            "sandboxMode": record.sandbox_mode,
            "sandboxWrapped": record.sandbox_confined,
        }

    @staticmethod
    def _terminal_result(data: dict[str, Any]) -> dict[str, Any]:
        return {"data": data, "content": [{"type": "text", "text": str(data)}], "is_error": False}

    @staticmethod
    def _validate_execution_args(name: str, args: dict[str, Any]) -> None:
        if name not in {"local_shell", "local_exec", "local_process"}:
            return
        for key in ("timeout", "heartbeat"):
            if key not in args or args[key] in (None, ""):
                continue
            if isinstance(args[key], bool):
                raise ValueError(f"{key} must be a finite non-negative number")
            try:
                value = float(args[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a finite non-negative number") from exc
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{key} must be a finite non-negative number")
        if (
            name in {"local_shell", "local_process"}
            and args.get("shell") not in {None, "auto", "powershell", "cmd", "bash", "zsh"}
        ):
            raise ValueError(f"Unsupported shell: {args['shell']}")
        if name == "local_shell" and not str(args.get("command") or "").strip():
            # 空命令不是可执行的工具调用：与其静默启动一个空 shell（退出码 0、
            # 无输出、看起来"成功"），不如在真实执行前按参数校验失败拒绝 ——
            # 这样异常工具走 execute_tools_node 的 error result 路径（UM02/T02.2
            # "异常和取消也记录"判据的场景载体），而不是伪造一次成功执行。
            raise ValueError("local_shell requires a non-empty command")
        command = str(args.get("command") or "")
        inline = _INLINE_CODE.search(command)
        if name in {"local_shell", "local_process"} and inline and "\n" in command[inline.end():]:
            # FEEL-1: multi-line code inside python -c / node -e was the biggest source of
            # shell syntax and quoting failures. Refuse it with the fix instead of running it.
            raise ValueError(
                "Inline multi-line code is refused (python -c / node -e with several lines breaks "
                "on shell quoting). Run it in one call with local_exec: executable=\"python\" (or "
                "\"node\"), args=[\"-\"], stdin=<the code>. To keep it for reuse, write it to a "
                f"file such as {Path(tempfile.gettempdir()) / 'atlas-scripts' / 'task.py'} and run that."
            )
        patterns = args.get("watch_patterns", [])
        if patterns is not None and (
            not isinstance(patterns, list) or not all(isinstance(item, str) for item in patterns)
        ):
            raise ValueError("watch_patterns must be a list of strings")
        notify = args.get("notify")
        if notify is not None and not isinstance(notify, (bool, list)):
            raise ValueError("notify must be a boolean or list of strings")
        if isinstance(notify, list) and not all(isinstance(item, str) for item in notify):
            raise ValueError("notify patterns must be strings")

    def _configure_notifications(
        self, record: LocalProcess, args: dict[str, Any], callback: Any, conversation_id: str = "",
    ) -> None:
        record.notification_callback = callback
        record.conversation_id = conversation_id
        notify = args.get("notify")
        record.notify_on_complete = bool(args.get("notify_on_complete"))
        record.watch_patterns = list(args.get("watch_patterns") or [])
        if isinstance(notify, bool):
            record.notify_on_complete = notify
        elif isinstance(notify, list):
            # Extend (not clobber): explicit watch_patterns and notify:[...] compose.
            record.watch_patterns = record.watch_patterns + [str(item) for item in notify]
        heartbeat = float(args.get("heartbeat") or 0)
        if heartbeat > 0 and (callback is not None or conversation_id):
            record.notify_on_complete = True
            record.notification_task = asyncio.create_task(self._heartbeat(record, heartbeat))

    async def _notify(self, record: LocalProcess, reason: str, text: str = "") -> None:
        record.notification_sequence += 1
        source_id = f"{record.execution_id}:{reason}:{record.notification_sequence}"
        event = {
            "type": "process.completed" if reason == "completion" else "process.notification",
            "data": {**record.summary(), "reason": reason, "text": text, "source_id": source_id},
            }
        callback_failed = False
        if record.notification_callback is not None:
            try:
                result = record.notification_callback(event)
                if asyncio.iscoroutine(result):
                    await result
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                AssertionError,
            ):
                callback_failed = True
                log.warning(
                    "local_execution.notification_callback_failed",
                    execution_id=record.execution_id,
                )
        if record.conversation_id and (record.notification_callback is None or callback_failed):
            try:
                from atlas.engine.notifications import publish_notification

                publish_notification(
                    record.conversation_id,
                    kind=event["type"],
                    content=json.dumps(event["data"], ensure_ascii=False),
                    source_id=source_id,
                )
            except (
                ImportError,
                sqlite3.Error,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
            ):
                log.warning(
                    "local_execution.notification_persist_failed",
                    execution_id=record.execution_id,
                )

    async def _heartbeat(self, record: LocalProcess, seconds: float) -> None:
        while record.state == "running":
            await asyncio.sleep(seconds)
            if record.state == "running":
                await self._notify(record, "heartbeat", "后台进程仍在运行。")

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return {
            "data": {"error": message},
            "content": [{"type": "text", "text": message}],
            "is_error": True,
        }

    @staticmethod
    def _denial_result(diagnosis: Any, detail: str, subject: str = "command") -> dict[str, Any]:
        """A tool-result-shaped refusal carrying the structured diagnosis."""
        from atlas.safety.sandbox_escalation import (
            escalation_hint_marker,
            sandbox_denial_marker,
        )

        mode = diagnosis.mode or "workspace-write"
        text = f"{detail}\n{sandbox_denial_marker(mode)}"
        if diagnosis.can_escalate:
            text += f"\n{escalation_hint_marker(subject)}"
        data = {
            "error": detail,
            "sandbox_denied": True,
            "sandbox_permissions": mode,
            "sandbox_enforced": mode != "danger-full-access",
            "sandbox_diagnosis": diagnosis.as_dict(),
            "can_escalate": bool(diagnosis.can_escalate),
            "escalation_target": diagnosis.escalation_target,
        }
        return {
            "data": data,
            "content": [{"type": "text", "text": text}],
            "is_error": True,
        }

    def _structured_sandbox_failure(
        self, error: BaseException, args: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Convert a raised sandbox refusal into a structured result, or ``None``."""
        from atlas.safety.fs_sandbox import FsSandboxDenied
        from atlas.safety.sandbox_escalation import (
            SandboxPreparationError,
            denial_diagnosis,
            diagnose_acl_preparation_failure,
            runner_unavailable_diagnosis,
        )
        from atlas.safety.shell_sandbox import SandboxUnavailableError, SandboxWorkdirDenied

        if isinstance(error, FsSandboxDenied):
            diagnosis = denial_diagnosis(
                mode=error.mode,
                blocked_path=error.blocked_path,
                detail=str(error),
                subject="operation",
            )
            return self._denial_result(diagnosis, str(error), subject="operation")
        if isinstance(error, SandboxWorkdirDenied):
            diagnosis = denial_diagnosis(
                mode=error.mode,
                blocked_path=error.workdir,
                detail=error.detail,
                subject="command",
            )
            return self._denial_result(diagnosis, str(error))
        if isinstance(error, SandboxPreparationError):
            mode = str(args.get("_atlas_sandbox_mode") or "workspace-write")
            diagnosis = diagnose_acl_preparation_failure(
                error, mode=mode, blocked_path=str(self._workspace_root(args) or "")
            )
            return self._denial_result(diagnosis, str(error))
        if isinstance(error, SandboxUnavailableError):
            diagnosis = runner_unavailable_diagnosis(
                str(error), mode=error.mode, blocked_path=str(self._workspace_root(args) or "")
            )
            return self._denial_result(diagnosis, str(error))
        return None

    async def _precheck_gate(
        self, name: str, args: dict[str, Any], approval: Any,
    ) -> dict[str, Any] | None:
        """Run the static high-risk precheck and route a hit to approval.

        The precheck is static (no child exists yet), so a ``high``/``critical``
        label is asked about *before* anything executes.  Without an approval
        channel the call fails closed: silence is not consent.
        """
        from atlas.approval_outcome import normalize
        from atlas.safety.sandbox_escalation import sandbox_denial_marker
        from atlas.safety.shell_sandbox import precheck_command

        if name in {"local_shell", "local_process", "terminal_send"}:
            command = str(args.get("command") or "")
            shell = str(args.get("shell") or "auto")
        elif name == "local_exec":
            command = " ".join(
                [str(args.get("executable") or ""), *[str(item) for item in args.get("args", [])]]
            )
            shell = "pwsh" if os.name == "nt" else "bash"
        else:
            return None
        if name == "local_process" and args.get("action") != "start":
            return None
        workdir = str(self._path(args.get("cwd")) if args.get("cwd") else Path.cwd())
        result = precheck_command(command, shell=shell, workdir=workdir)
        if not result.requires_approval:
            return None
        severity = str(result.severity or "high")
        if severity not in {"high", "critical"}:
            return None
        labels = ", ".join(result.labels)
        reason = (
            f"High-risk {name} command precheck flagged: {labels}. "
            "Approve only if this exact command is intended."
        )
        outcome = "unavailable"
        if approval is not None:
            try:
                outcome = await approval(
                    "precheck", name, dict(args), reason, severity, "sandbox_precheck",
                )
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                AssertionError,
            ) as exc:  # approval failure is a denial
                log.warning("local_execution.precheck_approval_failed",
                            error=f"{type(exc).__name__}: {exc}")
                outcome = "unavailable"
        normalized = normalize(outcome)
        if normalized == "allowed-once":
            return None
        mode = str(args.get("_atlas_sandbox_mode") or "workspace-write")
        detail = (
            f"High-risk command blocked by static precheck ({labels}); "
            f"approval outcome: {normalized}."
        )
        payload = {
            "error": detail,
            "sandbox_precheck": result.as_payload(),
            "sandbox_approval_outcome": normalized,
            "sandbox_permissions": mode,
            "sandbox_enforced": mode != "danger-full-access",
        }
        return {
            "data": payload,
            "content": [{
                "type": "text",
                "text": detail + "\n" + sandbox_denial_marker(mode),
            }],
            "is_error": True,
        }

    async def _maybe_escalate(
        self,
        name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        *,
        run_id: str | None,
        output_callback: OutputCallback | None,
        event_callback: Any,
        cancel_event: Any,
        approval: Any,
    ) -> dict[str, Any]:
        """One sanctioned escalation retry after a policy denial.

        The retry is a *new call* with a wider policy and its own one-shot
        approval; a rejection is embedded in the original refusal rather than
        executed.
        """
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, dict) or not data.get("sandbox_denied"):
            return result
        if not data.get("can_escalate") or approval is None:
            return result
        target = data.get("escalation_target")
        if target not in {"workspace-write", "danger-full-access"}:
            return result
        mode = str(data.get("sandbox_permissions") or args.get("_atlas_sandbox_mode")
                   or "workspace-write")
        subject = "operation" if name.startswith(("local_file", "local_edit")) else "command"
        from atlas.safety.sandbox_escalation import (
            EscalationRequest,
            SandboxEscalationError,
            approve_escalation,
        )

        request = EscalationRequest(
            requested_mode=target,
            justification=(
                f"The sandbox denied this {subject} under {mode} mode; retry it once "
                f"with {target} after approval."
            ),
            effective_mode=mode,
            subject=subject,
        )

        class _CallableApprover:
            async def request(self, payload: dict[str, Any]) -> Any:
                return await approval(
                    "escalation",
                    payload["tool_name"],
                    payload["arguments"],
                    payload["reason"],
                    payload["risk"],
                    "sandbox_escalation",
                )

        try:
            granted = await approve_escalation(
                request,
                approver=_CallableApprover(),
                agent=approval,
                call_id=f"sandbox:{name}",
                tool_name=name,
            )
        except SandboxEscalationError as exc:
            data["escalation_error"] = exc.code
            data["escalation_detail"] = str(exc)
            return result
        retry_args = dict(args)
        retry_args["_atlas_sandbox_mode"] = granted
        retried = await self._call_tool_unredacted(
            name,
            retry_args,
            run_id=run_id,
            output_callback=output_callback,
            event_callback=event_callback,
            cancel_event=cancel_event,
            approval=None,
        )
        if isinstance(retried.get("data"), dict):
            retried["data"]["escalated_from"] = mode
            retried["data"]["sandbox_permissions"] = granted
            retried["data"]["escalated"] = True
        return retried

    @staticmethod
    def _shell_executor(shell: str):
        """The bash/pwsh executor for this shell family."""
        from atlas.safety.shell_sandbox import SandboxBashExecutor, SandboxPwshExecutor

        if shell in {"powershell", "pwsh"}:
            return SandboxPwshExecutor(allow_unconfined=True)
        return SandboxBashExecutor(allow_unconfined=True)

    @staticmethod
    def _runner_env() -> dict[str, str]:
        """Extra env a confined runner child needs (module import path + preinstalled tools)."""
        from atlas.safety.sandbox_provider import core_pythonpath

        env: dict[str, str] = {}
        core = core_pythonpath()
        if core:
            env["PYTHONPATH"] = core
        try:
            from atlas.tools.preinstalled.env import agent_path_value

            path = agent_path_value()
            if path != os.environ.get("PATH", ""):
                env["PATH"] = path
        except (ImportError, OSError, ValueError, RuntimeError):
            log.debug("local_execution.preinstalled_path_unavailable", exc_info=True)
        return env

    def _edit_operation(self, args: dict[str, Any]) -> dict[str, Any]:
        """Precise string-replacement edit: read-before-edit + uniqueness.

        Delegates the match/uniqueness/line-ending/atomic-publication contract to
        :mod:`atlas.fs.str_replace`; this method keeps the tool argument contract
        (fence, workspace-root protection, observation bookkeeping).
        """
        path = self._path(args.get("path"), args.get("cwd"))
        workspace = self._workspace_root(args)
        self._ensure_workspace_path(path, workspace)
        fenced = self._filesystem(args)
        path = Path(fenced.check_target(path, operation="edit").target_key)
        old_string = str(args.get("old_string", ""))
        new_string = str(args.get("new_string", ""))
        replace_all = bool(args.get("replace_all", False))
        if not old_string:
            raise ValueError("old_string is required (use local_file write for new files)")
        expected = self._require_current_observation(path, args)
        encoding = _normalized_encoding(args.get("encoding"))
        fuzzy_match_lines: list[int] = []
        try:
            outcome = fs_replace.edit_file(
                path, old_string, new_string,
                replace_all=replace_all,
                encoding=encoding,
                expected=expected,
                workspace_root=workspace,
            )
        except ValueError as exc:
            if "old_string not found" not in str(exc) or replace_all:
                raise
            # Only retry when trimming line-edge whitespace and expanding tabs
            # yields one contiguous match. Multiple matches are a hard refusal.
            snapshot = fs_replace.read_for_edit(path, encoding)
            fuzzy_match_lines, candidate = _unique_normalized_edit_match(snapshot.text, old_string)
            if len(fuzzy_match_lines) > 1:
                raise ValueError(
                    "old_string only matches after whitespace normalization at multiple locations "
                    f"(lines {', '.join(map(str, fuzzy_match_lines))}); add more context"
                ) from exc
            if candidate is None:
                raise
            outcome = fs_replace.edit_file(
                path, candidate, new_string,
                replace_all=False,
                encoding=encoding,
                expected=expected,
                workspace_root=workspace,
            )
        self._record_observation(path, args, outcome.version)
        result = {
            "path": str(path),
            "replacements": outcome.replacements,
            "size": outcome.bytes_written,
        }
        if fuzzy_match_lines:
            result["normalized_match"] = True
            result["matched_line"] = fuzzy_match_lines[0]
        return result

    def _edit_batch_operation(self, args: dict[str, Any]) -> dict[str, Any]:
        """Validate every target and replacement before atomically replacing files."""
        edits = args.get("edits")
        if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
            raise ValueError("edits must contain between 1 and 32 changes")
        workspace = self._workspace_root(args)
        cwd = workspace or Path(args.get("cwd") or Path.cwd())
        fenced = self._filesystem(args)
        pending: list[fs_replace.PendingEdit] = []
        seen: set[Path] = set()
        for edit in edits:
            if not isinstance(edit, dict):
                raise ValueError("Each edit must be an object")
            path = self._path(edit.get("path"), str(cwd))
            self._ensure_workspace_path(path, workspace)
            path = Path(fenced.check_target(path, operation="edit").target_key)
            if path in seen:
                raise ValueError(f"Duplicate edit target: {path}")
            seen.add(path)
            expected = self._require_current_observation(path, args)
            old = str(edit.get("old_string", ""))
            if not old:
                raise ValueError("old_string must not be empty")
            pending.append(fs_replace.PendingEdit(
                path=path,
                old_string=old,
                new_string=str(edit.get("new_string", "")),
                replace_all=bool(edit.get("replace_all", False)),
                encoding=_normalized_encoding(edit.get("encoding")),
                expected=expected,
            ))
        outcome = fs_replace.edit_files_batch(pending, workspace_root=workspace)
        for edit in pending:
            self._record_observation(edit.path, args, self._file_version(edit.path))
        return outcome.as_payload()

    @staticmethod
    def _workspace_root(args: dict[str, Any]) -> Path | None:
        raw = args.get("_atlas_workspace")
        if not isinstance(raw, str) or not raw.strip() or raw.startswith("ssh://"):
            return None
        return Path(raw).expanduser().resolve()

    def _sandbox_policy(self, args: dict[str, Any]):
        """The per-call policy: mode + workspace root + explicit grants.

        A call without a selected workspace keeps Atlas' historical full-access
        behaviour (the approval layer still gates writes); a call with one runs
        ``workspace-write`` unless the caller passes an explicit mode.  This is
        the same mode mapping the permission presets use, so a session's
        sandbox setting and its file fence cannot disagree.
        """
        from atlas.safety.sandbox_policy import resolve_execution_policy

        workspace = self._workspace_root(args)
        mode = str(args.get("_atlas_sandbox_mode") or "").strip()
        if not mode:
            mode = "workspace-write" if workspace is not None else "danger-full-access"
        root = str(workspace) if workspace is not None else str(Path.cwd().resolve())
        additional = args.get("_atlas_additional_roots") or ()
        return resolve_execution_policy(mode, root, additional)

    def _filesystem(self, args: dict[str, Any]):
        """A policy-fenced filesystem for this call."""
        from atlas.safety.fs_sandbox import SandboxedFileSystem

        temp_roots = args.get("_atlas_temp_roots")
        return SandboxedFileSystem(
            policy=self._sandbox_policy(args),
            base=str(args.get("cwd") or "") or None,
            temp_roots=None if temp_roots is None else tuple(str(item) for item in temp_roots),
        )

    def _confine_provider(self, policy):
        """Resolve this host's confinement provider for *policy*, or ``None``."""
        if policy.mode == "danger-full-access":
            return None
        from atlas.safety.sandbox_provider import resolve_sandbox_provider

        return resolve_sandbox_provider(policy)

    @staticmethod
    def _default_cwd() -> Path:
        """Return Atlas's configured cwd or launch cwd, refusing an implicit home cwd."""
        cwd = LocalExecutionRuntime._agent_cwd()
        try:
            home = Path.home().resolve()
        except OSError:
            home = None
        if home is not None and cwd == home:
            raise ValueError(
                f"No project or workspace is selected. Atlas's current working directory is {cwd}, "
                "which is the user home directory; select a workspace or provide an explicit cwd "
                "(or absolute file path) before using relative paths."
            )
        if not cwd.is_dir():
            raise NotADirectoryError(f"Atlas current working directory does not exist: {cwd}")
        return cwd

    @staticmethod
    def _ensure_workspace_path(path: Path, workspace: Path | None) -> None:
        # Atlas runs unsandboxed like a CLI agent: approval is the permission
        # layer's job, so a missing or different workspace no longer blocks
        # writes (it forced the model into base64-through-shell workarounds).
        if workspace is not None and path == workspace:
            raise PermissionError("Mutating the workspace root itself is not allowed")

    @staticmethod
    def _path(raw: str | None, cwd: str | None = None) -> Path:
        if not raw:
            raise ValueError("path is required")
        expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not expanded.is_absolute():
            expanded = Path(cwd or os.getcwd()) / expanded
        return expanded.resolve()

    def _read_many(self, args: dict[str, Any]) -> dict[str, Any]:
        """Read several whole files in one call; one bad path doesn't fail the others."""
        paths = args.get("paths")
        if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
            raise ValueError("paths must be a list of file paths")
        if len(paths) > _MAX_BATCH_READ:
            raise ValueError(f"paths is limited to {_MAX_BATCH_READ} files per call")
        files: list[dict[str, Any]] = []
        for raw in paths:
            single = {key: value for key, value in args.items()
                      if key not in {"paths", "offset", "limit", "byte_offset", "byte_limit"}}
            single["path"] = raw
            try:
                files.append(self._file_operation(single))
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ) as exc:  # reported per file
                files.append({"path": raw, "error": f"{type(exc).__name__}: {exc}"})
        return {"files": files}

    def _file_operation(
        self, args: dict[str, Any], *, cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        action = args["action"]
        if not str(args.get("path") or "").strip():
            raise ValueError("local_file requires path (or paths for a multi-file read)")
        raw_path = self._path(args.get("path"), args.get("cwd"))
        encoding = _normalized_encoding(args.get("encoding"))
        workspace = self._workspace_root(args)
        fenced = self._filesystem(args)
        # Reads are unfenced by policy but still canonicalized, so the path the
        # caller spelled and the path the observation/metadata is recorded for
        # are the same physical target (junction aliases collapse).
        if action in {"read", "list", "glob", "search", "stat"}:
            path = Path(fenced.canonical_target(raw_path).target_key)
        else:
            path = Path(fenced.check_target(raw_path, operation=action).target_key)
        if action == "read":
            if not path.exists():
                self._record_observation(path, args, {"exists": False})
                raise FileNotFoundError(f"File not found: {path}")
            version_before = self._file_version(path)
            total_size = path.stat().st_size if path.is_file() else 0
            if path.is_file() and path.suffix.casefold() == ".pdf":
                return self._read_pdf(path, args, version_before, total_size)
            if args.get("byte_offset") is not None or args.get("byte_limit") is not None:
                if not path.is_file():
                    raise ValueError("Byte-range reads require a file")
                byte_offset = int(args.get("byte_offset", 0))
                byte_limit = min(int(args.get("byte_limit", _MAX_READ_PAGE_BYTES)), _MAX_READ_PAGE_BYTES)
                with path.open("rb") as stream:
                    stream.seek(byte_offset)
                    raw = stream.read(byte_limit + 1)
                truncated = len(raw) > byte_limit
                raw = raw[:byte_limit]
                if truncated and not args.get("binary"):
                    raw = _trim_partial_char(raw, encoding)
                next_offset = byte_offset + len(raw)
                complete = not truncated and next_offset >= path.stat().st_size
            elif args.get("offset") is not None or args.get("limit") is not None:
                if not path.is_file() or args.get("binary"):
                    raise ValueError("Line-range reads require a text file")
                offset = max(1, int(args.get("offset", 1)))
                limit = min(int(args.get("limit", _MAX_READ_LINES)), _MAX_READ_LINES)
                chunks: list[str] = []
                byte_count = 0
                truncated = False
                with path.open("r", encoding=encoding, newline="") as stream:
                    for number, line in enumerate(stream, 1):
                        if number < offset:
                            continue
                        encoded_size = len(line.encode(encoding))
                        if len(chunks) >= limit or byte_count + encoded_size > _MAX_READ_PAGE_BYTES:
                            truncated = True
                            break
                        chunks.append(line)
                        byte_count += encoded_size
                raw = "".join(chunks).encode(encoding)
                next_offset = offset + len(chunks)
                complete = not truncated
            else:
                if args.get("binary"):
                    if total_size > _MAX_READ_BYTES:
                        raise ValueError(
                            f"Binary file is {total_size} bytes; default read is limited to "
                            f"{_MAX_READ_BYTES} bytes. Use byte_offset/byte_limit to page it."
                        )
                    with path.open("rb") as stream:
                        raw = stream.read(_MAX_READ_BYTES + 1)
                    if len(raw) > _MAX_READ_BYTES:
                        raise ValueError(f"File grew beyond the {_MAX_READ_BYTES}-byte default read limit")
                    truncated = False
                    next_offset = None
                    complete = True
                else:
                    # Bound default text reads by both lines and bytes, then give the
                    # caller a precise continuation point for large source files.
                    chunks = []
                    byte_count = 0
                    truncated = False
                    with path.open("r", encoding=encoding, newline="") as stream:
                        for line in stream:
                            encoded_size = len(line.encode(encoding))
                            if (len(chunks) >= _MAX_READ_LINES
                                    or byte_count + encoded_size > _MAX_READ_PAGE_BYTES):
                                truncated = True
                                break
                            chunks.append(line)
                            byte_count += encoded_size
                    raw = "".join(chunks).encode(encoding)
                    next_offset = len(chunks) + 1 if truncated else None
                    complete = not truncated
            version_after = self._file_version(path)
            if version_before != version_after:
                raise RuntimeError(f"File changed while being observed: {path}")
            if complete and int(args.get("offset", 1)) == 1 and int(args.get("byte_offset", 0)) == 0:
                self._record_observation(path, args, version_after)
            result = {
                "path": str(path),
                "size": len(raw),
                "total_size": total_size,
                "content": base64.b64encode(raw).decode("ascii")
                if args.get("binary")
                else raw.decode(encoding, errors="replace"),
                "encoding": "base64" if args.get("binary") else encoding,
                "truncated": truncated,
                "complete": complete,
            }
            if complete and args.get("dedupe_unchanged"):
                fingerprint = hashlib.sha256(raw).hexdigest()
                identity = self._observation_identity(path, args)
                read_key = (identity[0], identity[1], f"text:{encoding}")
                version_key = json.dumps(version_after, sort_keys=True, separators=(",", ":"))
                previous = self._read_fingerprints.get(read_key)
                result["sha256"] = fingerprint
                result["already_read_unchanged"] = previous == (fingerprint, version_key)
                if previous == (fingerprint, version_key):
                    result["content"] = ""
                    result["dedup_hint"] = "This exact file content was already read in this conversation and has not changed; reuse the prior observation unless you need to inspect it again."
                else:
                    self._read_fingerprints[read_key] = (fingerprint, version_key)
                    if len(self._read_fingerprints) > 512:
                        self._read_fingerprints.pop(next(iter(self._read_fingerprints)))
            if args.get("byte_offset") is not None or args.get("byte_limit") is not None:
                result.update({"byte_offset": byte_offset, "next_byte_offset": next_offset})
            elif args.get("offset") is not None or args.get("limit") is not None:
                result.update({"offset": offset, "next_offset": next_offset})
            elif not args.get("binary") and truncated:
                result.update({"offset": 1, "next_offset": next_offset})
            return result
        if action == "patch":
            patch_text = str(args.get("patch") or "")

            def guard(target: Path, verb: str) -> None:
                """Policy fence + workspace boundary + stale-observation check."""
                checked = Path(fenced.check_target(target, operation=verb).target_key)
                self._ensure_workspace_path(checked, workspace)
                if checked.exists() and verb != "move-destination":
                    self._require_not_stale(checked, args)

            dry_run = bool(args.get("dry_run"))
            report = fs_patch.apply_patch_input(
                path, patch_text,
                encoding=encoding,
                dry_run=dry_run,
                workspace_root=workspace,
                guard=guard,
            )
            if not dry_run:
                affected = (
                    [path] if report.get("format") != "codex"
                    else [Path(item) for item in report.get("affected_paths", [])]
                )
                for item in affected:
                    token: Any = self._file_version(item) if item.exists() else {"exists": False}
                    self._record_observation(item, args, token)
            return report
        if action in ("write", "append"):
            self._ensure_workspace_path(path, workspace)
            path.parent.mkdir(parents=True, exist_ok=True)
            expected = self._require_current_observation(
                path, args, allow_unobserved_create=(action == "write"),
            )
            payload = str(args.get("content", "")).encode(encoding)
            if action == "append":
                fs_patch.append_bytes(path, payload, expected=expected)
            elif expected.get("exists"):
                # Recheck immediately before publication: an external edit
                # between validation and replace must be a stale refusal.
                self._require_current_observation(path, args)
                fs_patch.atomic_write_file(path, payload)
            else:
                fs_patch.create_file_exclusive(path, payload)
            self._record_observation(path, args, self._file_version(path))
            return {"path": str(path), "size": path.stat().st_size}
        if action == "mkdir":
            self._ensure_workspace_path(path, workspace)
            path.mkdir(parents=True, exist_ok=True)
            return {"path": str(path), "is_dir": True}
        if action in ("copy", "move"):
            destination = Path(
                fenced.check_target(
                    self._path(args.get("destination"), args.get("cwd")),
                    operation="copy-destination" if action == "copy" else "move-destination",
                ).target_key
            )
            self._ensure_workspace_path(path, workspace)
            self._ensure_workspace_path(destination, workspace)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if action == "copy":
                if path.is_file():
                    result = shutil.copy2(path, destination)
                elif path.is_dir():
                    result = shutil.copytree(path, destination, dirs_exist_ok=True)
                else:
                    raise ValueError("Copy source must be an existing file or directory")
            else:
                result = shutil.move(str(path), str(destination))
            return {
                "path": str(path),
                "destination": str(destination),
                "result": str(result or destination),
            }
        if action == "delete":
            self._ensure_workspace_path(path, workspace)
            if path.is_dir() and not path.is_symlink():
                if args.get("recursive", True):
                    shutil.rmtree(path)
                else:
                    path.rmdir()
            else:
                path.unlink()
            return {"path": str(path), "deleted": True}
        if action == "list":
            return {
                "path": str(path),
                "entries": [
                    {"name": item.name, "path": str(item), "is_dir": item.is_dir()}
                    for item in sorted(path.iterdir(), key=lambda item: item.name.casefold())
                ],
            }
        if action == "glob":
            pattern = args.get("pattern", "*")
            matches = glob_module.glob(str(path / pattern), recursive=True)
            return {"path": str(path), "matches": matches}
        if action == "search":
            query = str(args.get("query", ""))
            return search_files(
                path, query, timeout_seconds=_file_search_timeout_seconds(),
                max_results=_MAX_SEARCH_RESULTS, encoding=encoding,
                cancel_check=cancel_check,
            )
        if action == "stat":
            if not path.exists():
                return {"path": str(path), "exists": False}
            stat = path.stat()
            return {
                "path": str(path),
                "exists": True,
                "is_file": path.is_file(),
                "is_dir": path.is_dir(),
                "size": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            }
        raise ValueError(f"Unsupported file action: {action}")

    def _read_pdf(self, path: Path, args: dict[str, Any], version_before: dict[str, Any], total_size: int) -> dict[str, Any]:
        """Extract selected PDF pages, optionally returning embedded page images multimodally."""
        requested = args.get("pdf_pages")
        if requested is not None:
            if (not isinstance(requested, list) or len(requested) == 0 or len(requested) > 8
                    or any(isinstance(page, bool) or not isinstance(page, int) or page < 1 for page in requested)
                    or len(set(requested)) != len(requested)):
                raise ValueError("pdf_pages must be a non-empty list of unique 1-based page numbers (maximum 8)")
        from pypdf import PdfReader

        reader = PdfReader(str(path), strict=False)
        page_numbers = requested if requested is not None else list(range(1, min(len(reader.pages), 8) + 1))
        invalid = [number for number in page_numbers if number > len(reader.pages)]
        if invalid:
            raise ValueError(f"PDF page numbers out of range: {invalid}; document has {len(reader.pages)} pages")
        page_results: list[dict[str, Any]] = []
        image_parts: list[dict[str, Any]] = []
        for number in page_numbers:
            page = reader.pages[number - 1]
            text = page.extract_text() or ""
            page_results.append({"page": number, "text": text})
            if args.get("pdf_multimodal"):
                try:
                    for image in page.images:
                        image_data = image.data
                        ext = Path(image.name).suffix.casefold().lstrip(".")
                        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext)
                        if mime is not None and image_data:
                            image_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(image_data).decode('ascii')}"}})
                except Exception:
                    # Unsupported/malformed embedded images must leave text extraction usable.
                    pass
        version_after = self._file_version(path)
        if version_before != version_after:
            raise RuntimeError(f"File changed while being observed: {path}")
        self._record_observation(path, args, version_after)
        text = "\n\n".join(f"[PDF page {page['page']}]\n{page['text']}" for page in page_results)
        result: dict[str, Any] = {
            "path": str(path), "size": len(text.encode("utf-8")), "total_size": total_size,
            "content": text, "encoding": "utf-8", "truncated": len(reader.pages) > len(page_numbers),
            "complete": len(page_numbers) == len(reader.pages), "total_pages": len(reader.pages),
            "pages": page_results, "page_numbers": page_numbers,
        }
        if args.get("pdf_multimodal") and image_parts:
            result["_multimodal"] = True
            result["text_summary"] = f"PDF {path.name}: extracted {len(page_numbers)} page(s), with {len(image_parts)} embedded image(s)."
            result["content"] = [{"type": "text", "text": result["text_summary"] + "\n\n" + text}, *image_parts]
        return result

    async def _git_operation(
        self,
        args: dict[str, Any],
        run_id: str | None,
        callback: OutputCallback | None,
    ) -> dict[str, Any]:
        action = args["action"]
        policy = self._sandbox_policy(args)
        workspace = self._workspace_root(args)
        if policy.mode == "read-only" and action not in _GIT_READ_ONLY_ACTIONS:
            raise PermissionError(
                f"local_git action {action!r} is not allowed under read-only; "
                "only status/diff/log/branch/show are available."
            )
        if workspace is not None:
            repo_candidate = self._path(args["repo"]).resolve()
            workspace_candidate = workspace.resolve()
            same = os.path.normcase(str(repo_candidate)) == os.path.normcase(
                str(workspace_candidate)
            )
            if not same and not repo_candidate.is_relative_to(workspace_candidate):
                raise PermissionError(
                    f"Git repository {repo_candidate} is outside the active workspace "
                    f"{workspace_candidate}."
                )
        raw_extra = args.get("args", [])
        raw_paths = args.get("paths", [])
        if not isinstance(raw_extra, (list, tuple)):
            raise ValueError("Git args must be an array of strings")
        if not isinstance(raw_paths, (list, tuple)):
            raise ValueError("Git paths must be an array of strings")
        extra_args = [str(item) for item in raw_extra]
        path_args = [str(item) for item in raw_paths]
        for token in [*extra_args, *path_args]:
            lowered = token.casefold()
            if lowered.startswith(tuple(_GIT_FORBIDDEN_OPTIONS)) or lowered.startswith("-c"):
                raise ValueError(
                    f"Git option {token!r} is refused: it can redirect Git into "
                    "executing code or writing outside the repository."
                )
        base_args: dict[str, list[str]] = {
            "status": ["status", "--short", "--branch"],
            "diff": ["diff"],
            "log": ["log", "-10", "--oneline", "--decorate"],
            "branch": (
                ["branch", "--list"] if policy.mode == "read-only"
                else ["branch", "--show-current"]
            ),
            "show": ["show"],
            "add": ["add"],
            "commit": ["commit", "-m", str(args.get("message", "Atlas change"))],
            "pull": ["pull"],
            "fetch": ["fetch"],
            "push": ["push"],
        }
        if action not in base_args:
            raise ValueError(f"Unsupported Git action: {action}")
        command = base_args[action]
        if action == "add":
            # ``--`` terminates option parsing so a path that looks like a
            # switch (or was produced from an untrusted name) cannot inject one.
            command.extend(["--", *path_args] if path_args else ["--", "."])
        command.extend(extra_args)
        if action in {"diff", "show", "log"}:
            # Attribute-scoped diff drivers named by the repository (.gitattributes
            # ``* diff=evil`` + .git/config ``textconv=``/``command=``) execute arbitrary
            # programs on a plain diff; --no-ext-diff kills ``command=`` and
            # --no-textconv kills ``textconv=``. Idempotent, placed before any ``--``.
            from atlas.tools.git_diff_hardening import harden_git_argv

            command = harden_git_argv(command)
        repo = self._path(args["repo"])
        timeout = git_command_timeout(action, args.get("timeout"))
        invocation = {
            **{key: value for key, value in args.items() if key.startswith("_atlas_")},
            "executable": "git", "args": command, "cwd": str(repo),
            "env": _git_child_env_overrides(),
        }
        cleared = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
        if action == "push":
            branch = await self._start_from_exec(
                {**invocation, "args": ["symbolic-ref", "--quiet", "--short", "HEAD"]},
                run_id, None, clear_env_prefixes=cleared,
            )
            branch_result = (await self._wait_result(branch, 3.0))["data"]
            if branch_result.get("timed_out"):
                raise TimeoutError("Timed out checking the current Git branch before push.")
            if branch_result.get("exit_code") != 0 or not branch_result["stdout"].strip():
                raise ValueError("Git push requires a non-empty local branch; detached HEAD was not pushed.")
        process = await self._start_from_exec(
            invocation, run_id, callback, clear_env_prefixes=cleared,
        )
        waited = await self._wait_result(process, timeout)
        result = waited["data"]
        result["action"] = action
        result["repo"] = str(repo)
        result["is_error"] = command_exit_is_error(
            "git " + " ".join(command), result.get("exit_code"),
        )
        return result

    async def _start_from_shell(
        self, args: dict[str, Any], run_id: str | None, callback: OutputCallback | None
    ) -> LocalProcess:
        shell = str(args.get("shell") or "auto").strip().lower()
        command = str(args["command"])
        use_pty = bool(args.get("pty"))
        cwd = self._path(args.get("cwd")) if args.get("cwd") else Path.cwd()
        policy = self._sandbox_policy(args)
        confining = policy.mode != "danger-full-access"
        if os.name == "nt" and confining:
            # A restricted-token child cannot host MSYS/Git Bash (it needs a
            # writable BaseNamedObjects shared-memory section).  Under a
            # confining policy "auto" therefore resolves to the shell the
            # kernel boundary actually supports instead of silently falling
            # back to an unconfined Git Bash.
            if shell == "auto":
                shell = "powershell"
            elif shell in {"bash", "zsh"}:
                raise ValueError(
                    f"shell={shell!r} cannot run under the Windows restricted-token "
                    f"sandbox (mode={policy.mode}). Use shell=\"powershell\" or "
                    "\"cmd\" for a confined command, or request a danger-full-access "
                    "escalation explicitly."
                )
        shell, resolved_bash = _effective_shell(
            shell, _find_git_bash(), windows=os.name == "nt",
        )
        if shell == "powershell":
            shell_path = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
        elif shell == "cmd":
            shell_path = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
        else:
            shell_path = resolved_bash or shutil.which(shell) or shell
        if shell == "powershell":
            executable = shutil.which("powershell.exe") or shutil.which("pwsh")
            if not executable:
                raise ValueError("PowerShell was not found; choose an installed shell explicitly.")
            utf8 = (
                "$utf8 = [Text.UTF8Encoding]::new(); "
                "[Console]::OutputEncoding = $utf8; $OutputEncoding = $utf8; "
            )
            argv = [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                utf8 + command,
            ]
        elif shell == "cmd":
            executable = os.environ.get("COMSPEC") or shutil.which("cmd.exe")
            if not executable:
                raise ValueError("cmd.exe was not found on this Windows host.")
            argv = [
                executable,
                "/d",
                "/s",
                "/c",
                f"chcp 65001>nul & {command}",
            ]
        elif shell in {"bash", "zsh"}:
            executable = resolved_bash or _find_posix_shell(shell) or shutil.which(shell)
            if not executable:
                raise ValueError(f"{shell} executable was not found")
            argv = [executable, "-lc", command]
        else:
            raise ValueError(f"Unsupported shell: {shell}")
        prepared = None
        provider = self._confine_provider(policy)
        unconfined_reason = ""
        spawn_env = (
            {**(args.get("env") or {}), "SHELL": shell_path}
            if shell in {"bash", "zsh"} else args.get("env")
        )
        if provider is not None or policy.mode != "danger-full-access":
            if provider is not None and use_pty:
                raise ValueError(
                    "PTY-backed processes cannot run under a confining sandbox; "
                    "use pty=false, or danger-full-access explicitly."
                )
            from atlas.safety.shell_sandbox import ShellExecSpec

            prepared = await self._shell_executor(shell).prepare(
                ShellExecSpec(
                    command=command,
                    workdir=str(cwd),
                    sandbox_policy=policy,
                    env=dict(spawn_env) if isinstance(spawn_env, dict) else None,
                ),
                confine=provider.confine if provider is not None else None,
                argv=argv,
            )
            if prepared.confined:
                argv = list(prepared.argv)
                spawn_env = {**self._runner_env(), **dict(prepared.env or {})}
                cwd = Path(prepared.workdir)
        record = await self._spawn(
            argv,
            cwd,
            spawn_env,
            args.get("stdin"),
            bool(args.get("detached")),
            run_id,
            callback,
            bool(args.get("keep_stdin")),
            use_pty and prepared is None,
        )
        record.exit_code_command = command
        record.shell_name = shell
        record.shell_path = str(Path(shell_path).resolve()) if Path(shell_path).exists() else shell_path
        if prepared is not None:
            record.sandbox_mode = policy.mode
            record.sandbox_confined = prepared.confined
            record.sandbox_workdir = prepared.workdir
        elif policy.mode != "danger-full-access":
            record.sandbox_mode = policy.mode
            record.sandbox_confined = False
            record.sandbox_workdir = str(cwd)
        record.sandbox_note = unconfined_reason
        return record

    async def _start_from_exec(
        self, args: dict[str, Any], run_id: str | None, callback: OutputCallback | None,
        *, clear_env_prefixes: tuple[str, ...] = (),
    ) -> LocalProcess:
        executable = os.path.expandvars(os.path.expanduser(str(args["executable"])))
        command_args = [str(item) for item in args.get("args", [])]
        resolved = shutil.which(executable) or executable
        suffix = Path(resolved).suffix.lower()
        if os.name == "nt" and suffix in {".cmd", ".bat"}:
            argv = self._windows_batch_argv(resolved, command_args)
        else:
            argv = [resolved, *command_args]
        cwd = self._path(args.get("cwd")) if args.get("cwd") else Path.cwd()
        policy = self._sandbox_policy(args)
        provider = self._confine_provider(policy)
        spawn_env = args.get("env")
        confined = False
        if provider is not None:
            use_pty = bool(args.get("pty"))
            if use_pty:
                raise ValueError(
                    "PTY-backed processes cannot run under a confining sandbox; "
                    "use pty=false, or danger-full-access explicitly."
                )
            workdir = self._shell_executor("bash").validate_workdir(str(cwd), policy)
            confined_argv = await provider.confine(tuple(argv), policy)
            argv = list(confined_argv.argv)
            spawn_env = {**self._runner_env(), **(args.get("env") or {})}
            cwd = Path(workdir)
            confined = True
        record = await self._spawn(
            argv,
            cwd,
            spawn_env,
            args.get("stdin"),
            bool(args.get("detached")),
            run_id,
            callback,
            bool(args.get("keep_stdin")),
            bool(args.get("pty")) and not confined,
            clear_env_prefixes=clear_env_prefixes,
        )
        record.exit_code_command = " ".join([executable, *command_args])
        record.direct_exec = True
        if policy.mode != "danger-full-access":
            record.sandbox_mode = policy.mode
            record.sandbox_confined = confined
            record.sandbox_workdir = str(cwd)
        return record

    @staticmethod
    def _windows_batch_argv(executable: str, args: list[str]) -> list[str]:
        """Launch a Windows batch command with Windows argv quoting rules."""
        payload = base64.b64encode(
            json.dumps({"executable": executable, "args": args}).encode("utf-8")
        ).decode("ascii")
        script = (
            "$utf8 = [Text.UTF8Encoding]::new(); "
            "[Console]::OutputEncoding = $utf8; $OutputEncoding = $utf8; "
            f"$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) "
            "| ConvertFrom-Json; & $payload.executable @($payload.args); "
            "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }"
        )
        encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        shell = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
        return [
            shell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded_script,
        ]

    async def _spawn(
        self,
        argv: list[str],
        cwd: Path,
        env: dict[str, str] | None,
        stdin: str | None,
        detached: bool,
        run_id: str | None,
        callback: OutputCallback | None,
        keep_stdin: bool = False,
        pty: bool = False,
        clear_env_prefixes: tuple[str, ...] = (),
        max_log_bytes: int = MAX_PROCESS_LOG_BYTES,
        terminal_owner_id: str | None = None,
        terminal_session_id: str | None = None,
    ) -> LocalProcess:
        # Resolve the effective directory once, immediately before process
        # creation. This makes relative paths, environment variables, and `~`
        # behave the same for shell and argv execution.
        cwd = Path(os.path.expandvars(os.path.expanduser(str(cwd)))).resolve()
        if not cwd.is_dir():
            raise NotADirectoryError(f"Process working directory does not exist: {cwd}")
        from atlas.engine.tools.child_process_env import child_process_env

        process_env = child_process_env(env, strict_inheritance=True)
        prefixes = tuple(item.casefold() for item in clear_env_prefixes)
        for key in tuple(process_env):
            if key.casefold().startswith(prefixes):
                process_env.pop(key, None)
        process_env.setdefault("PYTHONUTF8", "1")
        process_env.setdefault("PYTHONIOENCODING", "utf-8")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        if pty:
            if os.name != "nt":
                raise ValueError("PTY-backed terminals are available only on Windows.")
            try:
                from winpty import PtyProcess
            except ImportError as exc:
                raise ValueError("pywinpty is required for PTY-backed terminals.") from exc
            native_process = await asyncio.to_thread(
                PtyProcess.spawn, argv, cwd=str(cwd), env=process_env,
            )
            proc = _AsyncPtyProcess(native_process)
        else:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=process_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
        execution_id = str(uuid.uuid4())
        stdout_file = tempfile.NamedTemporaryFile(prefix=f"atlas-{execution_id}-out-", delete=False)
        stderr_file = tempfile.NamedTemporaryFile(prefix=f"atlas-{execution_id}-err-", delete=False)
        stdout_path, stderr_path = Path(stdout_file.name), Path(stderr_file.name)
        stdout_file.close()
        stderr_file.close()
        record = LocalProcess(
            execution_id=execution_id,
            process=proc,
            command=" ".join(argv),
            cwd=str(cwd),
            started_monotonic=time.monotonic(),
            started_at=datetime.now(UTC).isoformat(),
            owner_run_id=run_id,
            detached=detached,
            pty=pty,
            max_log_bytes=max(0, int(max_log_bytes)),
            terminal_owner_id=terminal_owner_id,
            terminal_session_id=terminal_session_id,
            last_output_monotonic=time.monotonic(),
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        self._processes[execution_id] = record
        if os.name == "nt":
            record.job_handle = self._attach_job(record)
        record.pump_tasks = [
            asyncio.create_task(self._pump(record, "stdout", proc.stdout, callback)),
            asyncio.create_task(self._pump(record, "stderr", proc.stderr, callback)),
        ]
        async def _feed_stdin() -> None:
            if stdin is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin.encode("utf-8"))
                    await proc.stdin.drain()
                except (OSError, RuntimeError, ValueError):
                    pass
            if proc.stdin and not keep_stdin:
                try:
                    proc.stdin.close()
                    await proc.stdin.wait_closed()
                except (OSError, RuntimeError, ValueError):
                    pass
        if stdin is not None or (proc.stdin and not keep_stdin):
            asyncio.create_task(_feed_stdin())
        record.wait_task = asyncio.create_task(self._watch(record))
        log.info(
            "local_execution.started",
            execution_id=execution_id,
            pid=proc.pid,
            cwd=str(cwd),
            detached=detached,
        )
        return record

    @staticmethod
    def _attach_job(record: LocalProcess) -> Any:
        """Put a freshly started process tree in a kill-on-close Job Object.

        Best effort by design: a host where the job cannot be created (or the
        process already belongs to a non-breakaway job) still gets the existing
        ``taskkill /T /F`` fallback, but the caller can see the degradation in
        the log instead of believing containment is guaranteed.
        """
        try:
            from atlas.windows_job_sandbox import create_job_object

            job = create_job_object(f"atlas-{record.execution_id}")
            try:
                job.assign(record.process.pid)
            except Exception:
                job.close()
                raise
            return job
        except (
            ImportError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:  # fallback is the taskkill path
            log.debug(
                "local_execution.job_assignment_unavailable",
                execution_id=record.execution_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None

    @staticmethod
    def _release_job(record: LocalProcess) -> None:
        job, record.job_handle = record.job_handle, None
        if job is None:
            return
        try:
            from atlas.windows_job_sandbox import close_job

            close_job(job)
        except (
            ImportError,
            OSError,
            RuntimeError,
            TypeError,
            AttributeError,
        ):  # cleanup must not mask the result
            log.debug("local_execution.job_close_failed", execution_id=record.execution_id)

    async def _pump(
        self,
        record: LocalProcess,
        name: str,
        reader: asyncio.StreamReader | None,
        callback: OutputCallback | None,
    ) -> None:
        if reader is None:
            return
        path = record.stdout_path if name == "stdout" else record.stderr_path
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        from atlas.secrets_store import StreamingRedactor
        redactor = StreamingRedactor()
        while chunk := await reader.read(4096):
            record.last_output_monotonic = time.monotonic()
            record.output_bytes_total += len(chunk)
            text = redactor.feed(decoder.decode(chunk))
            safe_chunk = text.encode("utf-8")
            remaining = max(0, record.max_log_bytes - record.log_bytes_stored)
            stored = safe_chunk[:remaining]
            dropped = len(safe_chunk) - len(stored)
            if stored:
                with path.open("ab") as stream:
                    stream.write(stored)
                record.log_bytes_stored += len(stored)
                if name == "stdout":
                    record.stdout_size += len(stored)
                else:
                    record.stderr_size += len(stored)
            if dropped:
                record.output_bytes_dropped += dropped
                record.output_truncated = True
                marker_room = record.max_log_bytes - record.log_bytes_stored
                if not record.truncation_marker_written and marker_room:
                    marker = _LOG_TRUNCATION_MARKER[:marker_room]
                    with path.open("ab") as stream:
                        stream.write(marker)
                    record.log_bytes_stored += len(marker)
                    if name == "stdout":
                        record.stdout_size += len(marker)
                    else:
                        record.stderr_size += len(marker)
                    record.truncation_marker_written = True
            if record.watch_patterns:
                watched = record.watch_tail + text
                matches = [pattern for pattern in record.watch_patterns if pattern in watched]
                if matches:
                    await self._notify(record, "watch", watched[-4096:])
                    record.watch_patterns = [pattern for pattern in record.watch_patterns if pattern not in matches]
                record.watch_tail = watched[-4096:]
            if callback is not None:
                try:
                    result = callback(record.execution_id, name, text)
                    if asyncio.iscoroutine(result):
                        await result
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    AssertionError,
                ):
                    log.debug(
                        "local_execution.output_callback_failed", execution_id=record.execution_id
                    )
        remainder = redactor.feed(decoder.decode(b"", final=True), final=True)
        if remainder:
            safe_remainder = remainder.encode("utf-8")
            remaining = max(0, record.max_log_bytes - record.log_bytes_stored)
            stored = safe_remainder[:remaining]
            if stored:
                with path.open("ab") as stream: stream.write(stored)
                record.log_bytes_stored += len(stored)
                if name == "stdout": record.stdout_size += len(stored)
                else: record.stderr_size += len(stored)
            if callback is not None:
                try:
                    result = callback(record.execution_id, name, remainder)
                    if asyncio.iscoroutine(result):
                        await result
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    AssertionError,
                ):
                    log.debug(
                        "local_execution.output_callback_failed", execution_id=record.execution_id
                    )

    async def _watch(self, record: LocalProcess) -> None:
        try:
            record.exit_code = await record.process.wait()
            native_pty = getattr(record.process, "_pty", None)
            if native_pty is not None:
                await asyncio.wait(record.pump_tasks, timeout=0.5)
                for socket_name in ("fileobj", "_server"):
                    pty_socket = getattr(native_pty, socket_name, None)
                    if pty_socket is None:
                        continue
                    try:
                        pty_socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        pty_socket.close()
                    except OSError:
                        pass
                await asyncio.to_thread(native_pty.close)
            await asyncio.gather(*record.pump_tasks)
            if record.cancelled:
                record.state = "cancelled"
            elif record.exit_code == 0:
                record.state = "exited"
            else:
                record.state = "exited"
            if record.notification_task is not None:
                record.notification_task.cancel()
                await asyncio.gather(record.notification_task, return_exceptions=True)
            if record.notify_on_complete:
                await self._notify(record, "completion")
        except asyncio.CancelledError:
            raise
        except Exception:
            record.state = "failed"
            raise
        finally:
            if record.state != "running":
                self._release_job(record)

    async def _wait_result(
        self, record: LocalProcess, timeout: float | None = None,
        idle_timeout: float | None = None,
    ) -> dict[str, Any]:
        if idle_timeout is not None:
            try:
                idle_seconds = float(idle_timeout)
            except (TypeError, ValueError) as exc:
                raise ValueError("idle_timeout must be between 0.1 and 30 seconds") from exc
            if not 0.1 <= idle_seconds <= 30:
                raise ValueError("idle_timeout must be between 0.1 and 30 seconds")
            while not record.wait_task.done():
                remaining = idle_seconds - (time.monotonic() - record.last_output_monotonic)
                if remaining <= 0:
                    break
                await asyncio.wait({record.wait_task}, timeout=remaining)
            if not record.wait_task.done():
                if timeout is not None and float(timeout) <= idle_seconds:
                    await self._cancel_process(record)
                    result = self._result(record)
                    result["timed_out"] = True
                    result["outcome"] = "timed_out"
                    result["data"].update({"state": "timed_out", "timed_out": True,
                                           "exit_code": 124, "waitReason": "timeout"})
                    annotate_exit_code_fields(
                        result["data"], record.exit_code_command or record.command, 124,
                        (result["data"].get("stdout") or "") + (result["data"].get("stderr") or ""),
                    )
                    result["is_error"] = True
                    return result
                result = self._result(record)
                result["data"]["waitReason"] = _wait_reason(record)
                result["data"]["state"] = record.state
                return result
        try:
            if timeout is None:
                await record.wait_task
            else:
                await asyncio.wait_for(asyncio.shield(record.wait_task), timeout=float(timeout))
        except TimeoutError:
            await self._cancel_process(record)
            result = self._result(record)
            result["timed_out"] = True
            result["outcome"] = "timed_out"
            result["data"].update({"state": "timed_out", "timed_out": True,
                                   "exit_code": 124, "waitReason": "timeout"})
            annotate_exit_code_fields(
                result["data"], record.exit_code_command or record.command, 124,
                (result["data"].get("stdout") or "") + (result["data"].get("stderr") or ""),
            )
            result["content"] = [{
                "type": "text",
                "text": f"Process timed out after {float(timeout):g}s.\n{result['content'][0]['text']}",
            }]
            result["is_error"] = True
            return result
        except asyncio.CancelledError:
            await self._cancel_process(record)
            raise
        result = self._result(record)
        result["data"]["waitReason"] = _wait_reason(record)
        return result

    def _read_log(
        self, record: LocalProcess, stream: str, offset: int = 0, limit: int = 65536
    ) -> dict[str, Any]:
        if stream not in {"stdout", "stderr"}:
            raise ValueError("stream must be stdout or stderr")
        path = record.stdout_path if stream == "stdout" else record.stderr_path
        with path.open("rb") as file:
            file.seek(max(0, offset))
            content = file.read(max(1, min(limit, 65536)))
            next_offset = file.tell()
        return {
            "execution_id": record.execution_id,
            "stream": stream,
            "offset": offset,
            "next_offset": next_offset,
            "text": _decode_process_output(content),
            "total_bytes": path.stat().st_size,
            "complete": next_offset >= path.stat().st_size,
        }

    def _result(self, record: LocalProcess) -> dict[str, Any]:
        stdout = self._read_log(record, "stdout", max(0, record.stdout_size - 65536), 65536)
        stderr = self._read_log(record, "stderr", max(0, record.stderr_size - 65536), 65536)
        data = record.summary()
        data.update(
            {
                "stdout": stdout["text"],
                "stderr": stderr["text"],
                "stdout_truncated": record.stdout_size > 65536,
                "stderr_truncated": record.stderr_size > 65536,
                "output_bytes_total": record.output_bytes_total,
                "output_bytes_dropped": record.output_bytes_dropped,
                "output_truncated": record.output_truncated,
                "outcome": (
                    "cancelled" if record.cancelled else
                    "failed" if record_exit_is_error(
                        record, record.exit_code,
                    ) else "completed"
                ),
            }
        )
        annotate_exit_code_fields(
            data, record.exit_code_command or record.command, record.exit_code,
            (stdout["text"] or "") + (stderr["text"] or ""),
        )
        if record.sandbox_confined and record.sandbox_mode:
            data["sandbox_permissions"] = record.sandbox_mode
            data["sandbox_enforced"] = True
            diagnosis = self._confined_diagnosis(record, stderr["text"])
            if diagnosis is not None:
                payload = self._denial_result(
                    diagnosis,
                    f"Sandbox denied the command under {record.sandbox_mode} mode: "
                    f"{diagnosis.detail or 'exit ' + str(record.exit_code)}",
                )
                payload["data"].update({
                    "exit_code": record.exit_code,
                    "stdout": stdout["text"],
                    "stderr": stderr["text"],
                })
                annotate_exit_code_fields(
                    payload["data"], record.exit_code_command or record.command, record.exit_code,
                    (stdout["text"] or "") + (stderr["text"] or ""),
                )
                return payload
        elif record.sandbox_mode:
            # A confining mode ran without a restricted token: report the
            # requested mode, the actual enforcement, and why.  Never claim
            # enforcement that did not happen.
            data["sandbox_permissions"] = record.sandbox_mode
            data["sandbox_enforced"] = False
            if record.sandbox_note:
                data["sandbox_note"] = record.sandbox_note
        failed = record.cancelled or record_exit_is_error(record, record.exit_code)
        return {"data": data, "content": [{"type": "text", "text": str(data)}], "is_error": failed}

    @staticmethod
    def _confined_diagnosis(record: LocalProcess, stderr: str):
        """Classify a settled confined child using the escalation vocabulary."""
        from atlas.safety.sandbox_escalation import diagnose_process_result

        return diagnose_process_result(
            record.exit_code,
            stderr,
            mode=record.sandbox_mode or "workspace-write",
            blocked_path=record.sandbox_workdir or record.cwd,
            subject="command",
        )

    async def _execute_or_detach(
        self, record: LocalProcess, args: dict[str, Any]
    ) -> dict[str, Any]:
        if args.get("detached"):
            data = record.summary()
            return {
                "data": data,
                "content": [{"type": "text", "text": str(data)}],
                "is_error": False,
            }
        from atlas.engine.kernel.exec import command_timeout

        command = str(args.get("command") or args.get("executable") or "")
        timeout = command_timeout(command, args.get("timeout"))
        return await self._wait_result(record, timeout)

    async def _process_operation(
        self, args: dict[str, Any], run_id: str | None, callback: OutputCallback | None,
        event_callback: Any = None,
    ) -> dict[str, Any]:
        action = args["action"]
        if action == "list":
            data = {
                "processes": [
                    item.summary() for item in self._processes.values()
                    if item.state == "running" and (
                        item.terminal_owner_id is None
                    ) and (
                        item.owner_run_id is None or item.owner_run_id == run_id
                    )
                ]
            }
            return {
                "data": data,
                "content": [{"type": "text", "text": str(data)}],
                "is_error": False,
            }
        if action == "start":
            args.setdefault("detached", True)
            record = await (
                self._start_from_shell(args, run_id, callback)
                if args.get("shell")
                else self._start_from_exec(args, run_id, callback)
            )
            self._configure_notifications(
                record, args, event_callback, str(args.get("_atlas_conversation_id") or ""),
            )
            data = record.summary()
        else:
            record = self._processes.get(str(args.get("execution_id", "")))
            if record is None:
                return self._error("Unknown Atlas execution_id.")
            if not _process_owner_allowed(record, run_id):
                return self._error("This Atlas process belongs to a different run.")
            if action == "status":
                data = record.summary()
                if args.get("_native_poll"):
                    offset = int(args.get("offset", 0))
                    limit = int(args.get("limit", 100))
                    stdout = self._read_log_lines(record, "stdout", offset, limit)
                    stderr = self._read_log_lines(record, "stderr", offset, limit)
                    data.update({
                        "stdout": stdout["text"], "stderr": stderr["text"],
                        "new_output": stdout["text"], "new_stderr": stderr["text"],
                        "stdout_next_offset": stdout["next_offset"],
                        "stderr_next_offset": stderr["next_offset"],
                        "next_offset": max(stdout["next_offset"], stderr["next_offset"]),
                    })
            elif action == "read":
                if args.get("_line_offsets"):
                    data = self._read_log_lines(
                        record, args.get("stream", "stdout"),
                        int(args.get("offset", 0)), int(args.get("limit", 100)),
                    )
                else:
                    data = self._read_log(
                        record, args.get("stream", "stdout"),
                        int(args.get("offset", 0)), int(args.get("limit", 65536)),
                    )
            elif action == "wait":
                return await self._wait_result(
                    record, args.get("timeout"), args.get("idle_timeout"),
                )
            elif action == "cancel":
                if record.state != "running":
                    raise ValueError("Only a running process can be cancelled.")
                await self._cancel_process(record)
                data = record.summary()
            elif action in {"write_stdin", "submit_stdin", "close_stdin"}:
                data = await self._write_process_stdin(record, action, str(args.get("data", "")))
            elif action == "handoff":
                if record.state != "running":
                    raise ValueError("Only a running process can be handed off.")
                record.detached = True
                record.owner_run_id = None
                record.handoff_note = str(args.get("data", "")).strip()
                record.notification_callback = event_callback
                record.conversation_id = str(args.get("_atlas_conversation_id") or "")
                record.notify_on_complete = True
                data = record.summary()
            else:
                raise ValueError(f"Unsupported process action: {action}")
        return {"data": data, "content": [{"type": "text", "text": str(data)}], "is_error": False}

    def _read_log_lines(
        self, record: LocalProcess, stream: str, offset: int = 0, limit: int = 100,
    ) -> dict[str, Any]:
        if stream not in {"stdout", "stderr"}:
            raise ValueError("stream must be stdout or stderr")
        path = record.stdout_path if stream == "stdout" else record.stderr_path
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(0, offset)
        end = min(len(lines), start + max(1, min(limit, 10000)))
        return {
            "execution_id": record.execution_id, "stream": stream,
            "offset": start, "next_offset": end, "text": "\n".join(lines[start:end]),
            "total_lines": len(lines), "complete": end >= len(lines),
        }

    async def _write_process_stdin(
        self, record: LocalProcess, action: str, data: str,
    ) -> dict[str, Any]:
        async with record.stdin_lock:
            return await self._write_process_stdin_locked(record, action, data)

    async def _write_process_stdin_locked(
        self, record: LocalProcess, action: str, data: str,
    ) -> dict[str, Any]:
        writer = record.process.stdin
        if writer is None or writer.is_closing():
            raise ValueError(
                "Process stdin is closed. Start it with keep_stdin=true (or pty=true on Windows) "
                "before sending input."
            )
        if record.state != "running":
            raise ValueError("Process has already exited; stdin is unavailable.")
        if action == "close_stdin":
            writer.close()
            await writer.wait_closed()
            return {"execution_id": record.execution_id, "action": action, "closed": True}
        payload = data
        if action == "submit_stdin":
            payload += "\r\n" if os.name == "nt" else "\n"
        encoded = payload.encode("utf-8")
        writer.write(encoded)
        await writer.drain()
        return {
            "execution_id": record.execution_id,
            "action": action,
            "bytes_written": len(encoded),
        }

    async def _cancel_process(self, record: LocalProcess) -> None:
        if record.state != "running":
            self._release_job(record)
            return
        record.cancelled = True
        record.cancel_note = (
            "Command was interrupted and may have partially changed files or external state. "
            "Check its output and workspace before retrying."
        )
        try:
            if os.name == "nt":
                if record.job_handle is not None:
                    from atlas.windows_job_sandbox import terminate_job

                    # KILL_ON_JOB_CLOSE makes this the whole tree, including
                    # grandchildren that already left the process group.
                    terminate_job(record.job_handle, 1)
                else:
                    record.process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(record.process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        try:
            await asyncio.wait_for(asyncio.shield(record.wait_task), timeout=2.0)
        except TimeoutError:
            if os.name == "nt":
                try:
                    killer = await asyncio.create_subprocess_exec(
                        "taskkill.exe", "/PID", str(record.process.pid), "/T", "/F",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    return_code = await asyncio.wait_for(killer.wait(), timeout=2.0)
                    if return_code != 0:
                        log.warning("local_execution.tree_termination_failed",
                                    execution_id=record.execution_id, return_code=return_code)
                        process = getattr(record.process, "_process", record.process)
                        process.kill()
                except (OSError, TimeoutError) as exc:
                    log.warning("local_execution.tree_termination_failed",
                                execution_id=record.execution_id, error=type(exc).__name__)
                    if "killer" in locals() and killer.returncode is None:
                        killer.kill()
                    process = getattr(record.process, "_process", record.process)
                    try:
                        process.kill()
                    except (ProcessLookupError, OSError):
                        pass
            else:
                try:
                    os.killpg(record.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await record.wait_task
        self._release_job(record)
        record.state = "cancelled"

    async def cancel_run(self, run_id: str) -> None:
        await asyncio.gather(
            *(
                self._cancel_process(process)
                for process in self._processes.values()
                if process.owner_run_id == run_id
                and not process.detached
                and process.state == "running"
            ),
            return_exceptions=False,
        )

    async def shutdown(self) -> None:
        self._closed = True
        await asyncio.gather(
            *(
                self._cancel_process(process)
                for process in self._processes.values()
                if process.state == "running"
            ),
            return_exceptions=False,
        )
        for process in self._processes.values():
            for path in (process.stdout_path, process.stderr_path):
                path.unlink(missing_ok=True)
