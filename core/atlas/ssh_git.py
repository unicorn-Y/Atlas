"""Remote Git operations for ``ssh://`` workspaces.

Every command is a fixed argv list executed as ``git -C <remote-root> ...``.
The root and each argument are quoted for the remote shell (POSIX ``shlex`` or
PowerShell via ``-EncodedCommand``), so request values can never become shell
syntax.  Paths are validated with the same lexical rules the local stage route
uses; outputs are capped and commands carry explicit deadlines.
"""

from __future__ import annotations

import difflib
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Any, Sequence

from atlas.ssh import (
    RemoteWorkspaceFileTooLarge,
    SSHWorkspaceManager,
)

DEFAULT_TIMEOUT_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 15.0
STAGE_TIMEOUT_SECONDS = 60.0
COMMIT_TIMEOUT_SECONDS = 120.0

MAX_GIT_STDOUT_BYTES = 4 * 1024 * 1024
MAX_GIT_STDERR_BYTES = 64 * 1024
MAX_STATUS_BYTES = 2 * 1024 * 1024
MAX_DIFF_BYTES = 1_000_000
MAX_UNTRACKED_FILES = 50
MAX_UNTRACKED_FILE_BYTES = 256 * 1024
MAX_UNTRACKED_TOTAL_BYTES = 1_000_000
MAX_STAGE_PATHS = 500
MAX_COMMIT_MESSAGE_CHARS = 20_000

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:/")


class RemoteGitError(RuntimeError):
    """A remote git failure with a stable code for HTTP mapping.

    ``code`` is one of ``not-a-repository``, ``invalid-workspace``,
    ``invalid-path``, ``path-escape``, ``too-many-paths``,
    ``selection-mismatch``, ``stale-selection``, ``output-too-large``,
    ``diff-failed``, ``commit-failed``, ``message-too-large``,
    ``git-unavailable`` or ``transport``.
    """

    def __init__(
        self, message: str, *, code: str = "git-error", exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


@dataclass(frozen=True)
class GitTarget:
    """Resolved remote repository location plus the remote shell family."""

    host: str
    root: str
    remote_os: str

    @property
    def uri(self) -> str:
        return f"ssh://{self.host}{self.root}"


@dataclass(frozen=True)
class GitRun:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Cap a decoded string by UTF-8 byte size without splitting a character."""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= int(max_bytes):
        return text, False
    return raw[: int(max_bytes)].decode("utf-8", "ignore"), True


def build_git_command(root: str, args: Sequence[str], *, remote_os: str = "posix") -> str:
    """Build a shell command that passes every value as one literal argument.

    POSIX hosts get ``shlex.quote`` for the root and each argv element.  Windows
    hosts get a PowerShell ``-EncodedCommand`` script, so no value ever reaches
    ``cmd.exe`` parsing either.  ``-C`` is a fixed argument, never user input.
    """
    values = ["-C", str(root), *(str(value) for value in args)]
    if str(remote_os).casefold() == "windows":
        script = "& git " + " ".join(
            SSHWorkspaceManager._powershell_quote(value) for value in values
        )
        return SSHWorkspaceManager._powershell_command(script)
    return "git " + " ".join(shlex.quote(value) for value in values)


def validate_git_paths(paths: Any, *, max_paths: int = MAX_STAGE_PATHS) -> list[str]:
    """Validate repository-relative paths exactly like the local stage route.

    The result is deduplicated and keeps request order.  Every path is still
    passed to git through ``--`` plus per-argument quoting.
    """
    if not isinstance(paths, list):
        raise RemoteGitError("paths must be strings", code="invalid-path")
    if len(paths) > int(max_paths):
        raise RemoteGitError(f"一次最多选择 {int(max_paths)} 个文件", code="too-many-paths")
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in paths:
        if not isinstance(value, str):
            raise RemoteGitError("paths must be strings", code="invalid-path")
        text = value.strip().replace("\\", "/")
        if not text or text == ".":
            raise RemoteGitError("path is required", code="invalid-path")
        if "\x00" in text or "\r" in text or "\n" in text:
            raise RemoteGitError("path contains invalid characters", code="invalid-path")
        if text.startswith("/") or _DRIVE_PREFIX.match(text) or text.startswith("-") or text.startswith("~"):
            raise RemoteGitError(f"path must be relative: {value}", code="invalid-path")
        parts = text.split("/")
        if ".." in parts:
            raise RemoteGitError("path escapes workspace root", code="path-escape")
        normalized = posixpath.normpath(text)
        if normalized in {".", ""} or normalized.startswith("../"):
            raise RemoteGitError("path escapes workspace root", code="path-escape")
        if normalized in seen:
            continue
        seen.add(normalized)
        cleaned.append(normalized)
    if not cleaned:
        raise RemoteGitError("select at least one file", code="invalid-path")
    return cleaned


def parse_porcelain_z(text: str) -> list[dict[str, Any]]:
    """Parse ``git status --porcelain=v1 -z`` into index/worktree records."""
    fields = str(text or "").split("\0")
    records: list[dict[str, Any]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        code, path = record[:2], record[3:]
        orig_path = ""
        if "R" in code or "C" in code:
            if index < len(fields) and fields[index]:
                orig_path = fields[index]
            index += 1
        records.append({"path": path, "orig_path": orig_path, "code": code})
    return records


def parse_porcelain_lines(text: str) -> list[dict[str, str]]:
    """Parse newline-delimited porcelain status into ``{path, code}`` rows."""
    items: list[dict[str, str]] = []
    for line in str(text or "").splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[1]
        items.append({"path": path, "code": code})
    return items


def partition_git_status(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Split status records into staged / unstaged (including untracked) rows."""
    staged: list[dict[str, Any]] = []
    unstaged: list[dict[str, Any]] = []
    untracked: list[dict[str, Any]] = []
    for record in records:
        code = str(record["code"])
        path = str(record["path"])
        index_code, worktree_code = code[:1], code[1:2] or " "
        if code == "??":
            row = {"path": path, "code": code, "status": "untracked"}
            unstaged.append(row)
            untracked.append(row)
            continue
        conflicted = code in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
        status = (
            "conflicted" if conflicted else
            "renamed" if ("R" in code or "C" in code) else
            "added" if "A" in code else
            "deleted" if "D" in code else
            "modified"
        )
        row: dict[str, Any] = {"path": path, "code": code, "status": status}
        if record.get("orig_path"):
            row["orig_path"] = record["orig_path"]
        if index_code not in {" ", "?"}:
            staged.append(dict(row))
        if worktree_code not in {" ", "?"}:
            unstaged.append(dict(row))
    staged.sort(key=lambda item: item["path"].casefold())
    unstaged.sort(key=lambda item: item["path"].casefold())
    untracked.sort(key=lambda item: item["path"].casefold())
    return {
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "clean": not staged and not unstaged,
        "counts": {
            "staged": len(staged), "unstaged": len(unstaged), "untracked": len(untracked),
        },
    }


async def resolve_target(transport: Any, workspace: str) -> GitTarget:
    """Resolve ``ssh://host/path`` into a host alias, root and shell family."""
    try:
        host, root = transport.parse_workspace(workspace)
    except ValueError as exc:
        raise RemoteGitError(str(exc), code="invalid-workspace") from exc
    try:
        remote_os = await transport.remote_os(host)
    except Exception as exc:
        raise RemoteGitError(f"SSH is unavailable: {exc}", code="transport") from exc
    return GitTarget(host=host, root=root, remote_os=str(remote_os or "posix"))


async def execute(
    transport: Any, target: GitTarget, args: Sequence[str], *, timeout: float,
    max_bytes: int = MAX_GIT_STDOUT_BYTES,
) -> GitRun:
    """Run one fixed argv through the remote shell with a deadline and caps."""
    command = build_git_command(target.root, args, remote_os=target.remote_os)
    try:
        result = await transport.run_result(target.host, command, timeout=timeout)
    except Exception as exc:  # connection reset, auth failure, timeout
        raise RemoteGitError(f"SSH git command failed: {exc}", code="transport") from exc
    stdout, truncated = _truncate_utf8(str(result.get("stdout", "") or ""), max_bytes)
    stderr, _ = _truncate_utf8(str(result.get("stderr", "") or ""), MAX_GIT_STDERR_BYTES)
    try:
        exit_code = int(result.get("exit_code") or 0)
    except (TypeError, ValueError):
        exit_code = 1
    return GitRun(exit_code=exit_code, stdout=stdout, stderr=stderr, truncated=truncated)


def _require_success(result: GitRun, action: str, *, code: str = "git-error") -> str:
    if result.exit_code:
        detail = (result.stderr or result.stdout).strip()
        if result.exit_code in {126, 127}:
            raise RemoteGitError(
                detail or "git is unavailable on the remote host",
                code="git-unavailable", exit_code=result.exit_code,
            )
        raise RemoteGitError(
            detail or f"git {action} failed", code=code, exit_code=result.exit_code,
        )
    return result.stdout.strip()


async def ensure_repository(transport: Any, target: GitTarget) -> None:
    """Match the local 400 when the workspace root is not a git repository."""
    result = await execute(
        transport, target, ["rev-parse", "--show-toplevel"],
        timeout=PROBE_TIMEOUT_SECONDS, max_bytes=8192,
    )
    if result.exit_code:
        detail = (result.stderr or result.stdout).strip()
        if result.exit_code in {126, 127}:
            raise RemoteGitError(
                detail or "git is unavailable on the remote host",
                code="git-unavailable", exit_code=result.exit_code,
            )
        raise RemoteGitError(
            detail or "workspace is not a git repository",
            code="not-a-repository", exit_code=result.exit_code,
        )


async def status_snapshot(
    transport: Any, target: GitTarget, *, timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[str, list[dict[str, Any]]]:
    """Return (current branch, porcelain ``-z`` records)."""
    result = await execute(
        transport, target,
        ["-c", "core.quotepath=off", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        timeout=timeout, max_bytes=MAX_STATUS_BYTES,
    )
    if result.truncated:
        raise RemoteGitError(
            "remote git status output exceeded the size limit", code="output-too-large",
        )
    _require_success(result, "status")
    branch = await execute(
        transport, target, ["branch", "--show-current"],
        timeout=PROBE_TIMEOUT_SECONDS, max_bytes=4096,
    )
    current = branch.stdout.strip() if not branch.exit_code else ""
    return current, parse_porcelain_z(result.stdout)


async def status_lines(
    transport: Any, target: GitTarget, *, timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, str]]:
    result = await execute(
        transport, target, ["status", "--porcelain=v1", "--untracked-files=all"],
        timeout=timeout, max_bytes=MAX_STATUS_BYTES,
    )
    if result.truncated:
        raise RemoteGitError(
            "remote git status output exceeded the size limit", code="output-too-large",
        )
    _require_success(result, "status")
    return parse_porcelain_lines(result.stdout)


async def branch_snapshot(
    transport: Any, target: GitTarget, *, timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[str, list[str]]:
    await ensure_repository(transport, target)
    current_result = await execute(
        transport, target, ["branch", "--show-current"], timeout=timeout, max_bytes=4096,
    )
    current = _require_success(current_result, "branch")
    list_result = await execute(
        transport, target, ["branch", "--list", "--format=%(refname:short)"],
        timeout=timeout, max_bytes=MAX_STATUS_BYTES,
    )
    if list_result.truncated:
        raise RemoteGitError("remote git branch list exceeded the size limit", code="output-too-large")
    branches = [
        line for line in _require_success(list_result, "branch").splitlines() if line.strip()
    ]
    return current, branches


async def workspace_snapshot(transport: Any, target: GitTarget) -> dict[str, Any]:
    await ensure_repository(transport, target)
    current, branches = await branch_snapshot(transport, target)
    return {
        "current": current,
        "branches": branches,
        "status": await status_lines(transport, target),
    }


def _select_available(
    paths: Any, available: dict[str, str], *, casefold: bool,
) -> list[str]:
    selected = validate_git_paths(paths)
    lookup = {
        (key.casefold() if casefold else key): key for key in available
    }
    missing = [
        path for path in selected
        if lookup.get(path.casefold() if casefold else path) is None
    ]
    if missing:
        # Same wording as the local route so the UI does not need branching.
        raise RemoteGitError(
            f"这些文件当前不在可操作状态：{', '.join(missing[:10])}",
            code="selection-mismatch",
        )
    return selected


async def stage_action(
    transport: Any, workspace: str, paths: Any, action: str,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Validate against remote status, then stage or unstage through git."""
    if action not in {"stage", "unstage"}:
        raise RemoteGitError(f"Unsupported action: {action}", code="invalid-path")
    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    current, records = await status_snapshot(transport, target)
    partitions = partition_git_status(records)
    rows = partitions["staged"] if action == "unstage" else partitions["unstaged"]
    available = {str(row["path"]): str(row["status"]) for row in rows}
    selected = _select_available(paths, available, casefold=target.remote_os == "windows")

    if action == "stage":
        result = await execute(
            transport, target, ["add", "-A", "--", *selected],
            timeout=STAGE_TIMEOUT_SECONDS,
        )
        _require_success(result, "add")
    else:
        head = await execute(
            transport, target, ["rev-parse", "--verify", "HEAD"],
            timeout=PROBE_TIMEOUT_SECONDS, max_bytes=8192,
        )
        if head.exit_code == 0:
            result = await execute(
                transport, target, ["restore", "--staged", "--", *selected],
                timeout=STAGE_TIMEOUT_SECONDS,
            )
        else:
            # No first commit: dropping the index entry is the only unstage.
            result = await execute(
                transport, target, ["rm", "--cached", "--quiet", "-r", "--", *selected],
                timeout=STAGE_TIMEOUT_SECONDS,
            )
        _require_success(result, "restore")

    fresh_current, fresh_records = await status_snapshot(transport, target)
    return fresh_current, fresh_records, selected


async def ignored_paths(transport: Any, workspace: str) -> list[str]:
    """List paths ignored by git (``ls-files --others --ignored``) on the host."""
    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    result = await execute(
        transport, target,
        ["-c", "core.quotepath=off", "ls-files", "--others", "--ignored",
         "--exclude-standard", "-z"],
        timeout=DEFAULT_TIMEOUT_SECONDS, max_bytes=MAX_STATUS_BYTES,
    )
    if result.truncated:
        raise RemoteGitError("remote ignored-path list exceeded the size limit",
                             code="output-too-large")
    _require_success(result, "ls-files")
    return [item for item in result.stdout.split("\0") if item]


def _validated_rev(value: Any, field: str) -> str:
    """Keep a request-supplied rev from becoming a git option or shell token."""
    text = str(value or "").strip()
    if not text or text.startswith("-"):
        raise RemoteGitError(
            f"{field} must be a non-empty ref not starting with '-'",
            code="invalid-path",
        )
    if any(char in text for char in ("\x00", "\r", "\n", "\t", " ")):
        raise RemoteGitError(f"{field} contains invalid characters", code="invalid-path")
    return text


async def branch_comparison(
    transport: Any, workspace: str, base: Any, head: Any,
) -> dict[str, Any]:
    """Return how far ``head`` is ahead/behind ``base`` (ZCode branch comparison)."""
    base_ref = _validated_rev(base, "base")
    head_ref = _validated_rev(head or "HEAD", "head")
    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    result = await execute(
        transport, target,
        ["rev-list", "--left-right", "--count", f"{base_ref}...{head_ref}"],
        timeout=DEFAULT_TIMEOUT_SECONDS, max_bytes=8192,
    )
    _require_success(result, "rev-list")
    fields = result.stdout.split()
    if len(fields) != 2 or not all(field.isdigit() for field in fields):
        raise RemoteGitError("rev-list returned an unexpected comparison", code="git-error")
    behind, ahead = int(fields[0]), int(fields[1])
    current_result = await execute(
        transport, target, ["branch", "--show-current"],
        timeout=PROBE_TIMEOUT_SECONDS, max_bytes=4096,
    )
    current = current_result.stdout.strip() if not current_result.exit_code else ""
    return {
        "base": base_ref, "head": head_ref,
        "ahead": ahead, "behind": behind, "current": current,
    }


async def discard_paths(
    transport: Any, workspace: str, paths: Any, *, staged: bool = False,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Revert selected worktree changes; optionally unstage them first.

    Tracked files are restored with ``git restore``; untracked files are removed
    with ``git clean`` scoped to the validated paths. Every path must currently
    be in the status state the action applies to, so a stale client cannot
    discard something it did not see.
    """
    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    current, records = await status_snapshot(transport, target)
    partitions = partition_git_status(records)
    rows = list(partitions["unstaged"])
    if staged:
        rows.extend(partitions["staged"])
    codes: dict[str, str] = {}
    for row in rows:
        codes.setdefault(str(row["path"]), str(row["code"]))
    selected = _select_available(paths, codes, casefold=target.remote_os == "windows")

    def _code(path: str) -> str | None:
        key = path.casefold() if target.remote_os == "windows" else path
        if target.remote_os == "windows":
            for candidate, value in codes.items():
                if candidate.casefold() == key:
                    return value
        return codes.get(key)

    if staged:
        unstaged_targets = [path for path in selected if _code(path) != "??"]
        if unstaged_targets:
            restored_index = await execute(
                transport, target, ["restore", "--staged", "--", *unstaged_targets],
                timeout=STAGE_TIMEOUT_SECONDS,
            )
            _require_success(restored_index, "restore")
        # Re-read after unstaging: an added file becomes untracked and must be
        # removed by clean, while a modified file is restored from HEAD.
        current, records = await status_snapshot(transport, target)
        codes = {
            str(record["path"]): str(record["code"]) for record in records
        }
    tracked = [
        path for path in selected
        if _code(path) not in {None, "??"}
    ]
    untracked = [path for path in selected if _code(path) == "??"]
    if tracked:
        restored = await execute(
            transport, target, ["restore", "--worktree", "--", *tracked],
            timeout=STAGE_TIMEOUT_SECONDS,
        )
        _require_success(restored, "restore")
    if untracked:
        cleaned = await execute(
            transport, target, ["clean", "-f", "-d", "--", *untracked],
            timeout=STAGE_TIMEOUT_SECONDS,
        )
        _require_success(cleaned, "clean")
    fresh_current, fresh_records = await status_snapshot(transport, target)
    return fresh_current, fresh_records, selected


async def commit_paths(
    transport: Any, workspace: str, message: Any, paths: Any,
) -> dict[str, Any]:
    """Add the selected paths, commit them, and return hash plus fresh status."""
    if not isinstance(message, str) or not message.strip():
        raise RemoteGitError("commit message is required", code="invalid-path")
    if "\x00" in message:
        raise RemoteGitError("commit message contains invalid characters", code="invalid-path")
    text = message.strip()
    if len(text) > MAX_COMMIT_MESSAGE_CHARS:
        raise RemoteGitError("commit message is too long", code="message-too-large")

    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    _current, records = await status_snapshot(transport, target)
    available = {str(record["path"]) for record in records}
    selected = validate_git_paths(paths)
    lookup = (
        {key.casefold(): key for key in available}
        if target.remote_os == "windows" else {key: key for key in available}
    )
    missing = [
        path for path in selected
        if lookup.get(path.casefold() if target.remote_os == "windows" else path) is None
    ]
    if missing:
        raise RemoteGitError(
            "selected files changed; refresh Git status and try again",
            code="stale-selection",
        )

    add_result = await execute(
        transport, target, ["add", "--", *selected], timeout=STAGE_TIMEOUT_SECONDS,
    )
    _require_success(add_result, "add")
    commit_result = await execute(
        transport, target, ["commit", "-m", text], timeout=COMMIT_TIMEOUT_SECONDS,
    )
    _require_success(commit_result, "commit", code="commit-failed")
    hash_result = await execute(
        transport, target, ["rev-parse", "--short", "HEAD"],
        timeout=PROBE_TIMEOUT_SECONDS, max_bytes=4096,
    )
    commit_hash = _require_success(hash_result, "rev-parse", code="commit-failed")
    return {"commit": commit_hash, "status": await status_lines(transport, target)}


async def worktree_diff(transport: Any, workspace: str) -> dict[str, Any]:
    """Tracked diff versus HEAD plus bounded diffs for untracked text files."""
    target = await resolve_target(transport, workspace)
    await ensure_repository(transport, target)
    status_result = await execute(
        transport, target,
        ["-c", "core.quotepath=off", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        timeout=DEFAULT_TIMEOUT_SECONDS, max_bytes=MAX_STATUS_BYTES,
    )
    if status_result.truncated:
        raise RemoteGitError(
            "remote git status output exceeded the size limit", code="output-too-large",
        )
    _require_success(status_result, "status")
    records = parse_porcelain_z(status_result.stdout)

    tracked_result = await execute(
        transport, target, ["diff", "HEAD", "--no-ext-diff", "--binary"],
        timeout=DEFAULT_TIMEOUT_SECONDS, max_bytes=MAX_DIFF_BYTES,
    )
    if tracked_result.exit_code:
        detail = (tracked_result.stderr or tracked_result.stdout).strip()
        raise RemoteGitError(
            detail or "workspace is not a usable git repository",
            code="diff-failed", exit_code=tracked_result.exit_code,
        )

    rows: list[dict[str, Any]] = []
    remaining = MAX_UNTRACKED_TOTAL_BYTES
    untracked_truncated = False
    for record in records:
        if "?" not in str(record["code"]):
            continue
        if len(rows) >= MAX_UNTRACKED_FILES or remaining <= 0:
            untracked_truncated = True
            break
        path = str(record["path"])
        try:
            absolute = SSHWorkspaceManager._remote_path(target.root, path)
        except ValueError:
            continue
        try:
            raw = await transport.read_bytes(
                target.host, absolute, max_bytes=MAX_UNTRACKED_FILE_BYTES,
            )
        except RemoteWorkspaceFileTooLarge:
            rows.append({
                "path": path, "status": "untracked", "diff": "",
                "truncated": True, "error": "file exceeds the remote diff size limit",
            })
            remaining -= MAX_UNTRACKED_FILE_BYTES
            continue
        except FileNotFoundError:
            rows.append({"path": path, "status": "untracked", "diff": "", "error": "not found"})
            continue
        except Exception as exc:
            rows.append({
                "path": path, "status": "untracked", "diff": "",
                "error": str(exc)[:500],
            })
            continue
        if b"\x00" in raw:
            rows.append({
                "path": path, "status": "untracked", "binary": True,
                "diff": f"Binary file {path} ({len(raw)} bytes)",
            })
            remaining -= len(raw)
            continue
        text = raw.decode("utf-8", errors="replace")
        patch = "".join(difflib.unified_diff(
            [], text.splitlines(keepends=True),
            fromfile="/dev/null", tofile=f"b/{path}",
        ))
        truncated = len(patch) > 200_000 or len(patch.encode("utf-8")) > remaining
        chunk = patch[:200_000]
        remaining -= len(chunk.encode("utf-8"))
        rows.append({
            "path": path, "status": "untracked", "diff": chunk,
            **({"truncated": True} if truncated else {}),
        })

    return {
        "workspace": target.uri,
        "source": "git-worktree",
        "tracked_diff": tracked_result.stdout[:MAX_DIFF_BYTES],
        "tracked_truncated": tracked_result.truncated,
        "untracked": rows,
        "untracked_truncated": untracked_truncated,
    }

async def history_raw(
    transport: Any,
    target: GitTarget,
    *,
    limit: int = 80,
    skip: int = 0,
    source: str = "all",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Return the same graph/commit inputs the local history route uses."""
    await ensure_repository(transport, target)
    requested = int(limit) + 1
    refs = ("--all",) if str(source) == "all" else ()
    graph_result = await execute(
        transport, target,
        ["log", "--graph", "--decorate", *refs, "--date-order", "--oneline",
         f"-n{requested}", f"--skip={int(skip)}"],
        timeout=timeout,
    )
    if graph_result.truncated:
        raise RemoteGitError("remote git graph output exceeded the size limit",
                             code="output-too-large")
    _require_success(graph_result, "log")
    formatted = await execute(
        transport, target,
        ["log", *refs, "--date-order", "--format=%H%x1f%P%x1f%s%x1f%an%x1f%ad",
         "--date=short", f"-n{requested}", f"--skip={int(skip)}"],
        timeout=timeout,
    )
    if formatted.truncated:
        raise RemoteGitError("remote git history output exceeded the size limit",
                             code="output-too-large")
    _require_success(formatted, "log")
    commits: list[dict[str, Any]] = []
    for line in formatted.stdout.splitlines():
        fields = line.split("\x1f", 4)
        if len(fields) == 5:
            commits.append({
                "hash": fields[0],
                "parents": fields[1].split(),
                "subject": fields[2],
                "author": fields[3],
                "date": fields[4],
            })
    has_more = len(commits) > int(limit)
    return {
        "graph": graph_result.stdout.splitlines(),
        "commits": commits[: int(limit)],
        "has_more": has_more,
    }


async def switch_branch(
    transport: Any,
    target: GitTarget,
    *,
    name: str,
    create: bool = False,
    stage_changes: bool = False,
    timeout: float = STAGE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Switch/create one branch on the remote host with the local response shape."""
    await ensure_repository(transport, target)
    checked = await execute(
        transport, target, ["check-ref-format", "--branch", name],
        timeout=PROBE_TIMEOUT_SECONDS, max_bytes=4096,
    )
    _require_success(checked, "check-ref-format")
    if stage_changes:
        _current, records = await status_snapshot(transport, target)
        paths = [
            str(record.get("path") or "")
            for record in records
            if isinstance(record, dict) and record.get("path")
        ]
        if paths:
            added = await execute(
                transport, target, ["add", "--", *paths], timeout=timeout,
            )
            _require_success(added, "add")
    switched = await execute(
        transport, target,
        ["switch", *( ["-c", name] if create else [name] )],
        timeout=timeout,
    )
    _require_success(switched, "switch")
    current_result = await execute(
        transport, target, ["branch", "--show-current"], timeout=timeout, max_bytes=4096,
    )
    current = _require_success(current_result, "branch")
    list_result = await execute(
        transport, target, ["branch", "--list", "--format=%(refname:short)"],
        timeout=timeout, max_bytes=MAX_STATUS_BYTES,
    )
    if list_result.truncated:
        raise RemoteGitError("remote git branch list exceeded the size limit",
                             code="output-too-large")
    branches = [
        line for line in _require_success(list_result, "branch").splitlines() if line.strip()
    ]
    _current, records = await status_snapshot(transport, target)
    return {"current": current, "branches": branches, "status": records}


async def push_branch(
    transport: Any,
    target: GitTarget,
    *,
    timeout: float = COMMIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Push the current branch upstream without force; never rewrite remote history."""
    await ensure_repository(transport, target)
    current_result = await execute(
        transport, target, ["branch", "--show-current"], timeout=PROBE_TIMEOUT_SECONDS,
        max_bytes=4096,
    )
    branch = _require_success(current_result, "branch")
    if not branch:
        raise RemoteGitError("cannot push a detached HEAD", code="selection-mismatch")
    pushed = await execute(
        transport, target, ["push", "-u", "origin", "HEAD"],
        timeout=timeout, max_bytes=MAX_GIT_STDERR_BYTES,
    )
    if pushed.exit_code == 126 or pushed.exit_code == 127:
        raise RemoteGitError(
            (pushed.stderr or pushed.stdout).strip() or "git is unavailable on the remote host",
            code="git-unavailable", exit_code=pushed.exit_code,
        )
    if pushed.exit_code:
        raise RemoteGitError(
            (pushed.stderr or pushed.stdout).strip() or "git push failed",
            code="push-failed", exit_code=pushed.exit_code,
        )
    _current, records = await status_snapshot(transport, target)
    return {"pushed": branch, "status": records}
