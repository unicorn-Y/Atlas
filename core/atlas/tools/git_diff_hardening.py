"""Hardened git invocations for diff-rendering commands.

Source: upstream agent@1bddac5b8c (MIT).

A repository can name an attribute-scoped diff driver in ``.gitattributes``
(``* diff=evil``) and point it at an arbitrary program through ``.git/config``
(``[diff "evil"] command=...`` or ``textconv=...``). Because the attacker chooses the
name, ``GIT_CONFIG_KEY_n`` overrides cannot enumerate it — only the command-line flags
can: ``--no-ext-diff`` kills ``command=`` and ``--no-textconv`` kills ``textconv=``,
and each alone leaves the other live. ``harden_git_argv`` appends both to diff-rendering
subcommands (idempotently, before any pathspec ``--``).

Repository-named clean/smudge/process filters are the other automatic-execution
surface (``diff``/``ls-files`` run them for a stat-dirty file). They *can* be found by
name, so :func:`noninteractive_repo_git_env` discovers the effective filter keys for the
checkout and neutralizes them in the isolated environment; when discovery cannot be
trusted (probe failure, repo-local ``include``/``includeIf`` that would need a second
walk, too many keys) it returns ``None`` and the caller must refuse to spawn git rather
than run with partial hardening.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

#: Flags that neutralize attribute-scoped diff drivers. Order is the argument order.
NO_DRIVER_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")

#: Only these subcommands accept :data:`NO_DRIVER_DIFF_FLAGS`; ``status`` and friends
#: reject them (``unknown option``), so the helper gates on this set.
_DIFF_RENDERING_SUBCOMMANDS = frozenset({"diff", "show", "log", "blame"})

#: Options that consume the FOLLOWING token, so that value is never mistaken for the
#: subcommand (``-C diff`` is a path; ``-c diff=x`` is a config pair).
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}

#: Stand-in reason for a git call refused because filter discovery could not be trusted.
FILTER_DISCOVERY_FAILED = "git filter discovery failed"

#: Variables that point git at a repository other than its cwd (credential/ssh ones stay).
_GIT_LOCATION_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)

#: Config keys neutralized in every spawned child. Repository-chosen driver names are
#: handled separately by the filter-discovery pass below.
_GIT_CONFIG_OVERRIDES = {
    "credential.helper": "",
    "core.askPass": "",
    "core.fsmonitor": "false",
    "core.untrackedCache": "false",
    "core.hooksPath": os.devnull,
    "core.pager": "cat",
    "core.editor": "true",
    "sequence.editor": "true",
    "diff.external": "",
    # ssh bypasses stdin=DEVNULL/GIT_TERMINAL_PROMPT and opens /dev/tty directly; an
    # unknown host key would prompt there. BatchMode fails instead; a working agent
    # still authenticates.
    "core.sshCommand": "ssh -o BatchMode=yes",
}

_GIT_CONFIG_INJECT_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
_DISCOVERY_KEYS_REGEXP = r"^(filter\..*\.(clean|smudge|process)|include\.path|includeif\..*\.path)$"
_FILTER_COMMAND_KEY = re.compile(r"^filter\..+\.(?:clean|smudge|process)$", re.IGNORECASE)
_INCLUDE_KEY = re.compile(r"^include(?:if\..*)?\.path$", re.IGNORECASE)
#: Each discovered filter key costs two env entries; a repo with tens of thousands of
#: filters would make every spawn fail with E2BIG, so refuse past a generous cap.
_MAX_FILTER_KEYS = 256
_PROBE_TIMEOUT_S = 2.0

_safe_directory_cache: dict[tuple, list[str]] = {}


def harden_git_argv(argv: Sequence[str]) -> list[str]:
    """Copy of subcommand-first git *args* with :data:`NO_DRIVER_DIFF_FLAGS` inserted.

    The flags go right after the diff-rendering subcommand (therefore before any
    pathspec ``--``) and only the missing ones are added, so the call is idempotent and
    a caller that already passed one flag keeps its argument order. A leading ``"git"``
    (or ``"git.exe"``) is accepted and left in place; non-diff subcommands are returned
    unchanged.
    """
    out = list(argv)
    start = 1 if out and str(out[0]).casefold() in ("git", "git.exe") else 0
    index = start
    while index < len(out):
        token = str(out[index])
        if token in _GIT_VALUE_OPTS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if token not in _DIFF_RENDERING_SUBCOMMANDS:
            return out
        # Search only up to the pathspec separator: a path may legitimately be named
        # ``--no-textconv``.
        separator = out.index("--") if "--" in out[index + 1:] else len(out)
        present = set(str(item) for item in out[index + 1:separator])
        missing = [flag for flag in NO_DRIVER_DIFF_FLAGS if flag not in present]
        if not missing:
            return out
        return out[: index + 1] + missing + out[index + 1:]
    return out


def _run_git(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: float = _PROBE_TIMEOUT_S,
) -> subprocess.CompletedProcess[str] | None:
    """Bounded, non-interactive git probe; ``None`` on spawn failure or timeout."""
    try:
        return subprocess.run(
            ["git", *argv], capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=timeout, check=False, env=dict(env),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _safe_directory_cache_key(base: Mapping[str, str]) -> tuple:
    return (
        base.get("GIT_CONFIG_GLOBAL"), base.get("GIT_CONFIG_SYSTEM"),
        base.get("GIT_CONFIG_NOSYSTEM"), base.get("HOME"), base.get("XDG_CONFIG_HOME"),
    )


def _user_safe_directories(base: Mapping[str, str]) -> list[str]:
    """The user's configured ``safe.directory`` values, in git's own effective order.

    Read before global/system config is blanked: git accepts ``safe.directory`` only
    from those scopes, so without re-injection every hardened call would fail
    "detected dubious ownership" on an NFS/shared checkout. Best effort — any failure
    yields no entries. Cached per config-selecting environment.
    """
    key = _safe_directory_cache_key(base)
    cached = _safe_directory_cache.get(key)
    if cached is not None:
        return list(cached)
    env = dict(base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    for name in list(env):
        if name == "GIT_CONFIG_PARAMETERS" or name.startswith(_GIT_CONFIG_INJECT_PREFIXES):
            env.pop(name, None)
    env.pop("GIT_CONFIG_COUNT", None)
    values: list[str] = []
    for scope in ("--system", "--global"):
        completed = _run_git(
            ["config", scope, "-z", "--get-all", "safe.directory"], env=env, timeout=5.0)
        if completed is None or completed.returncode != 0:
            continue
        records = completed.stdout.split("\0")
        if records and records[-1] == "":
            records.pop()
        values.extend(records)
    _safe_directory_cache[key] = list(values)
    return values


def _noninteractive_git_env(base: Mapping[str, str]) -> dict[str, str]:
    """Copy of *base* with prompting, config injection and dangerous config disabled."""
    env = dict(base)
    safe_directories = _user_safe_directories(base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env.setdefault("GIT_ASKPASS", os.devnull)
    env.setdefault("SSH_ASKPASS", os.devnull)
    env.setdefault("SSH_ASKPASS_REQUIRE", "never")
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for name in list(env):
        if name == "GIT_CONFIG_PARAMETERS" or name.startswith(_GIT_CONFIG_INJECT_PREFIXES):
            env.pop(name, None)
    env.pop("GIT_CONFIG_COUNT", None)
    for name in _GIT_LOCATION_ENV:
        env.pop(name, None)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_EDITOR"] = "true"
    overrides = list(_GIT_CONFIG_OVERRIDES.items())
    # safe.directory is honoured only from global/system config (git rejects it from
    # repo-level config so a hostile repo cannot self-authorise) and both are blanked
    # above. Replay the user's own ordered values, reset markers included.
    overrides.extend(("safe.directory", value) for value in safe_directories)
    _set_config_overrides(env, 0, overrides)
    return env


def _set_config_overrides(
    env: dict[str, str], start: int, overrides: Sequence[tuple[str, str]],
) -> None:
    for offset, (key, value) in enumerate(overrides):
        env[f"GIT_CONFIG_KEY_{start + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{start + offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(start + len(overrides))


def noninteractive_repo_git_env(
    cwd: str | os.PathLike, base: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Harden internal git for one repository, including repository-named filters.

    Returns the isolated environment, or ``None`` when the repository's configuration
    cannot be read/fully enumerated — the caller must then refuse to spawn git
    (fail-closed) instead of running with only the static hardening. Repo-local
    ``include``/``includeIf`` entries are refused because they would need a second,
    unbounded walk; a filter-command count past :data:`_MAX_FILTER_KEYS` is refused for
    the same reason.
    """
    base_env = dict(base if base is not None else os.environ)
    env = _noninteractive_git_env(base_env)
    completed = _run_git(
        ["-C", str(cwd), "config", "--includes", "--show-origin", "-z", "--get-regexp",
         _DISCOVERY_KEYS_REGEXP],
        env=env,
    )
    if completed is None or completed.returncode not in (0, 1):
        return None
    fields = completed.stdout.split("\0")
    if len(fields) % 2 == 0:
        return None  # an origin/entry pair is missing: do not trust the listing
    names: list[str] = []
    for origin, entry in zip(fields[0::2], fields[1::2]):
        del origin  # the origin file is not needed once includes are refused outright
        key = entry.partition("\n")[0]
        if _INCLUDE_KEY.fullmatch(key):
            return None  # repo-local include would need another walk to enumerate
        names.append(key)

    keys: list[str] = []
    seen: set[str] = set()
    for raw in names:
        key = raw.strip()
        # Dedup on the exact name git prints: section and variable are lowercased,
        # the subsection keeps its case, so [filter "Evil"] is not [filter "evil"].
        if not key or key in seen or not _FILTER_COMMAND_KEY.fullmatch(key):
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) > _MAX_FILTER_KEYS:
            return None

    start = int(env.get("GIT_CONFIG_COUNT", "0"))
    overrides: list[tuple[str, str]] = [(key, "") for key in keys]
    overrides += [(key.rsplit(".", 1)[0] + ".required", "false") for key in keys]
    if keys:
        # With the filters emptied a stat refresh hashes raw bytes: status/diff must not
        # write it back to the index, or a file only the clean filter changes reads clean.
        overrides.append(("diff.autoRefreshIndex", "false"))
        env["GIT_OPTIONAL_LOCKS"] = "0"
    _set_config_overrides(env, start, overrides)
    return env


def git_diff_command(
    cwd: str | os.PathLike, *args: str, base: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]] | None:
    """A runnable ``(argv, env)`` pair for a diff-rendering git command, or ``None``.

    ``None`` means the call must not be spawned: git is not installed, or the
    repository's configuration could not be trusted (see
    :func:`noninteractive_repo_git_env`). The argv carries the hardened flags; the env
    carries the isolated config, so both layers are always applied together.
    """
    base_env = dict(base if base is not None else os.environ)
    if "PATH" in base_env:
        git_executable = shutil.which("git", path=base_env.get("PATH") or "")
    else:
        git_executable = shutil.which("git")
    if git_executable is None:
        return None
    env = noninteractive_repo_git_env(cwd, base_env)
    if env is None:
        return None
    argv = [git_executable, "-c", "core.quotePath=false", *harden_git_argv(args)]
    return argv, env


def repo_root(path: str | os.PathLike) -> Path | None:
    """The worktree root for *path* under the hardened environment, or ``None``."""
    env = noninteractive_repo_git_env(path)
    if env is None:
        return None
    completed = _run_git(["-C", str(path), "rev-parse", "--show-toplevel"], env=env)
    if completed is None or completed.returncode != 0:
        return None
    return Path(completed.stdout.rstrip("\r\n"))
