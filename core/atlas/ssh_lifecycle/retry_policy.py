"""Retry safety for one-shot remote commands.

A dropped SSH transport says nothing about whether the remote command already
ran.  Replaying a write (``git push``, ``rm``, a script) can duplicate its side
effects, so only commands that are provably read-only may be retried after the
remote side may have started.

The classifier is deliberately conservative: an allowlisted command name is
not enough (``echo x > f`` and ``find . -delete`` are writes), so shell
operators, redirections and sub-commands are rejected before the command name
is considered.  Opaque wrappers such as ``powershell -EncodedCommand`` are
never retried because their payload cannot be audited safely.
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass

#: Commands that only read; each argument is still screened for operators.
_READ_ONLY_COMMANDS = frozenset({
    "basename", "cat", "dirname", "echo", "head", "id", "ls", "pwd",
    "readlink", "realpath", "stat", "tail", "uname", "wc", "whoami",
})

#: ``git`` sub-commands that do not mutate the working tree or remote state.
_READ_ONLY_GIT_SUBCOMMANDS = frozenset({
    "blame", "branch", "describe", "diff", "grep", "log", "ls-files",
    "rev-parse", "show", "status", "version",
})

#: Options which turn an otherwise read-only git command into a writer or an
#: arbitrary-code escape hatch.
_REJECTED_GIT_OPTIONS = ("--output", "--ext-diff", "--exec-path", "--upload-pack",
                         "--receive-pack", "--config-env", "--git-dir", "--work-tree")

_SHELL_OPERATOR_CHARS = frozenset("<>|&;`$()\n\r\x00")


@dataclass(frozen=True)
class RemoteCommandPolicy:
    """Classification result with a short human-readable reason."""

    idempotent: bool
    reason: str


_NOT_IDEMPOTENT = "command may have side effects; refusing to replay it after a transport failure"
_UNKNOWN = "command could not be classified as read-only"


def classify_remote_command(command: object) -> RemoteCommandPolicy:
    """Return whether ``command`` is safe to replay after a disconnect."""
    text = str(command or "")
    if not text.strip():
        return RemoteCommandPolicy(False, "empty command")
    if "\x00" in text or "\n" in text or "\r" in text:
        return RemoteCommandPolicy(False, "multi-command or control-character payload")

    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return RemoteCommandPolicy(False, _UNKNOWN)
    if not tokens:
        return RemoteCommandPolicy(False, _UNKNOWN)

    # The only accepted composite shape is the internally generated
    # ``cd '<workspace>' && <read-only command>`` prefix.
    if tokens[0] == "cd":
        if len(tokens) == 2:
            return RemoteCommandPolicy(True, "working-directory probe")
        if len(tokens) >= 4 and tokens[2] == "&&":
            tokens = tokens[3:]
        else:
            return RemoteCommandPolicy(False, _NOT_IDEMPOTENT)

    for token in tokens:
        if any(char in _SHELL_OPERATOR_CHARS for char in token):
            return RemoteCommandPolicy(False, "shell operators or expansions are not replayable")

    name = tokens[0]
    lowered = name.casefold()
    if lowered.startswith("powershell") or lowered.endswith(".exe"):
        # Encoded/wrapped host commands cannot be audited from the string.
        return RemoteCommandPolicy(False, "opaque host wrapper")

    if lowered == "git":
        if len(tokens) < 2:
            return RemoteCommandPolicy(False, _UNKNOWN)
        subcommand = tokens[1].casefold()
        if subcommand not in _READ_ONLY_GIT_SUBCOMMANDS:
            return RemoteCommandPolicy(False, _NOT_IDEMPOTENT)
        args = tokens[2:]
        if any(arg.startswith(option) for arg in args for option in _REJECTED_GIT_OPTIONS):
            return RemoteCommandPolicy(False, "git option can write or execute code")
        if subcommand == "branch":
            # ``git branch`` lists; a positional argument creates/deletes.
            if any(not arg.startswith("-") for arg in args):
                return RemoteCommandPolicy(False, _NOT_IDEMPOTENT)
            allowed = {"-a", "-r", "-v", "-vv", "-l", "--list", "--all", "--remotes",
                       "--verbose", "--show-current"}
            if any(arg not in allowed for arg in args):
                return RemoteCommandPolicy(False, _NOT_IDEMPOTENT)
        return RemoteCommandPolicy(True, f"read-only git {subcommand}")

    if lowered == "find":
        mutating = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls"}
        if any(arg in mutating or arg.startswith("-fprint") for arg in tokens[1:]):
            return RemoteCommandPolicy(False, _NOT_IDEMPOTENT)
        return RemoteCommandPolicy(True, "read-only find")

    if lowered == "grep":
        return RemoteCommandPolicy(True, "read-only grep")

    if lowered in _READ_ONLY_COMMANDS:
        return RemoteCommandPolicy(True, f"read-only {lowered}")

    return RemoteCommandPolicy(False, _UNKNOWN)


def is_idempotent_remote_command(command: object) -> bool:
    """Convenience predicate for callers that only need the boolean."""
    return classify_remote_command(command).idempotent
