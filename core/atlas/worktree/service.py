"""Safety-checked worktree lifecycle built on the existing ``WorktreeService``.

The legacy service stays the only implementation of creation and removal, so
``api/run_drive.py`` and ``engine/kernel/loop.py`` keep importing and calling it
exactly as before. This manager adds what those callers must not have to think
about:

* a pinned baseline is resolved to a commit before a branch is created;
* every path that can be removed must live under the managed pool, contain no
  symlink component, and never be the primary checkout;
* a dirty worktree (tracked or untracked changes) is refused unless the caller
  explicitly opts into ``allow_dirty``;
* deleting the branch requires it to be merged into the baseline;
* status, diff and merge preflight are read-only queries.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atlas.task_artifacts import WorktreeService

from .errors import (
    WorktreeBranchUnmergedError,
    WorktreeCommandError,
    WorktreeDirtyError,
    WorktreeError,
    WorktreeNotFoundError,
    WorktreePathError,
)
from .types import (
    CleanupResult,
    MergePreflight,
    TreeChange,
    WorktreeDiff,
    WorktreeRecord,
    WorktreeStatus,
)

__all__ = ["WorktreeManager"]

_CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}\Z")
_MAX_UNTRACKED_BYTES = 2 * 1024 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_env() -> dict[str, str]:
    """Scrubbed, non-interactive environment for every internal git child."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    for key in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    return env


class WorktreeManager:
    """Create, inspect, diff, preflight and safely clean isolated Git worktrees."""

    def __init__(self, base_dir: str | Path, *, pool_dirname: str = ".atlas-worktrees") -> None:
        if (
            not isinstance(pool_dirname, str)
            or not pool_dirname.strip()
            or pool_dirname in {".", ".."}
            or "/" in pool_dirname
            or "\\" in pool_dirname
        ):
            raise ValueError("pool_dirname must be one relative directory name")
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.pool_dirname = pool_dirname
        # The legacy object keeps its exact public signature; delegation is
        # what guarantees existing callers are unaffected.
        self._legacy = WorktreeService(self.base_dir)

    @property
    def legacy(self) -> WorktreeService:
        """The wrapped legacy service (same object count as before, API unchanged)."""
        return self._legacy

    # ------------------------------------------------------------------ create

    def create(
        self,
        workspace: str | Path,
        conversation_id: str,
        *,
        base: str | None = None,
        name: str | None = None,
    ) -> WorktreeRecord:
        """Create an isolated worktree from a pinned baseline commit.

        ``base`` accepts a local commit, branch or tag; it is resolved to a full
        commit id first, so the checkout cannot drift if the ref moves later.
        ``name`` is a lowercase hyphenated suffix for the branch and directory.
        """
        repo = self._workspace(workspace)
        if not isinstance(conversation_id, str) or not _CONVERSATION_ID.fullmatch(conversation_id):
            raise WorktreeError(
                "conversation_id must be 1-64 characters of letters, digits, '_' or '-'",
                "WORKTREE_INVALID_ARGUMENT",
            )
        if name is not None and (not isinstance(name, str) or not _NAME.fullmatch(name)):
            raise WorktreeError(
                "worktree name must be 1-24 lowercase letters, digits or hyphens",
                "WORKTREE_INVALID_ARGUMENT",
            )
        base_commit = self._resolve_commit(repo, base, what="worktree base")
        base_branch = self._current_branch(repo) or "HEAD"
        short_id = conversation_id.replace("-", "")[:8]
        branch = f"atlas/{short_id}-{name}" if name else f"atlas/{short_id}"
        expected = self._pool_root(repo) / short_id
        if expected.exists():
            raise WorktreeError(
                f"worktree path already exists: {expected}", "WORKTREE_ALREADY_EXISTS"
            )
        branch_check = self._git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        if branch_check.returncode == 0:
            raise WorktreeError(
                f"worktree branch already exists: {branch}", "WORKTREE_ALREADY_EXISTS"
            )
        base_dirty = bool(self._status_entries(repo))
        try:
            created = self._legacy.create(repo, conversation_id, base_commit, name)
        except (ValueError, RuntimeError, OSError) as exc:
            raise WorktreeCommandError(f"worktree creation failed: {exc}") from exc
        path = Path(str(created.get("worktree_path") or "")).expanduser().resolve(strict=False)
        if path != expected.resolve(strict=False):
            raise WorktreePathError(
                f"WorktreeService created an unexpected path {path}; expected {expected}. "
                "The checkout was retained for inspection.",
                "WORKTREE_PATH_UNSAFE",
            )
        if not path.is_dir():
            raise WorktreeCommandError(f"worktree creation reported success but {path} is missing")
        head = self._git(path, "rev-parse", "HEAD").stdout.strip()
        record = WorktreeRecord(
            path=str(path),
            branch=branch,
            base_branch=base_branch,
            base_commit=head or base_commit,
            repository_root=str(repo),
            conversation_id=conversation_id,
            base_dirty=base_dirty,
        )
        self._save_metadata(str(path), record)
        return record

    # -------------------------------------------------------------------- list

    def list(self, workspace: str | Path) -> list[dict[str, Any]]:
        """List every worktree of the repository, marking the primary checkout."""
        repo = self._workspace(workspace)
        entries = self._registered(repo)
        rows: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            path = Path(entry["path"]).expanduser().resolve(strict=False)
            dirty_entries = self._status_entries(path) if path.is_dir() else []
            rows.append(
                {
                    "path": str(path),
                    "head": entry.get("head", ""),
                    "branch": entry.get("branch", ""),
                    "detached": entry.get("detached", False),
                    "locked": entry.get("locked", False),
                    "prunable": entry.get("prunable", False),
                    "main": index == 0,
                    "managed": self._is_inside_pool(path, repo),
                    "dirty": bool(dirty_entries),
                }
            )
        return rows

    # ------------------------------------------------------------------ status

    def status(self, workspace: str | Path, path: str | Path, *, base: str | None = None) -> WorktreeStatus:
        """Report branch, baseline drift and dirty files of one managed worktree."""
        repo = self._workspace(workspace)
        target = self._managed_path(repo, path)
        branch = self._current_branch(target)
        base_value = base or self._recorded_base(str(target)) or self._main_branch(repo)
        base_commit = self._resolve_commit(repo, base_value, what="status base", optional=True)
        entries = self._status_entries(target)
        changed = [entry["path"] for entry in entries]
        untracked = [entry["path"] for entry in entries if entry["status"] == "??"]
        ahead = behind = 0
        head = self._git(target, "rev-parse", "HEAD").stdout.strip()
        if base_commit and head:
            counts = self._git(
                target, "rev-list", "--left-right", "--count", f"{base_commit}...HEAD"
            ).stdout.split()
            if len(counts) == 2:
                behind, ahead = int(counts[0]), int(counts[1])
        return WorktreeStatus(
            path=str(target),
            branch=branch,
            base_branch=str(base_value or ""),
            head=head,
            ahead=ahead,
            behind=behind,
            dirty=bool(entries),
            changed_files=changed,
            untracked_files=untracked,
            main=target == repo,
        )

    # -------------------------------------------------------------------- diff

    def diff(self, workspace: str | Path, path: str | Path, *, base: str | None = None) -> WorktreeDiff:
        """Summarize committed and uncommitted changes of a worktree against its baseline."""
        repo = self._workspace(workspace)
        target = self._managed_path(repo, path)
        base_value = base or self._recorded_base(str(target)) or self._main_branch(repo)
        base_commit = self._resolve_commit(repo, base_value, what="diff base")
        if not base_commit:
            raise WorktreeError("worktree diff needs a resolvable baseline", "WORKTREE_INVALID_ARGUMENT")
        branch = self._current_branch(target)
        changes: dict[str, TreeChange] = {}
        statuses = self._name_status(target, base_commit)
        numstat = self._numstat(target, base_commit)
        for item in statuses:
            status = _map_status(item["status"])
            counts = numstat.get(item["path"], {})
            changes[item["path"]] = TreeChange(
                path=item["path"],
                status=status,
                added=int(counts.get("added", 0)),
                deleted=int(counts.get("deleted", 0)),
                binary=bool(counts.get("binary", False)),
                old_path=item.get("old_path"),
            )
        for entry in self._status_entries(target):
            if entry["status"] not in {"??", "A"}:
                continue
            rel = entry["path"]
            if rel in changes:
                continue
            added, binary = self._count_untracked_lines(target / rel)
            changes[rel] = TreeChange(path=rel, status="untracked", added=added, binary=binary)
        files = sorted(changes.values(), key=lambda change: change.path)
        return WorktreeDiff(
            path=str(target),
            base=base_commit,
            branch=branch,
            files=files,
            total=len(files),
            added=sum(change.added for change in files),
            deleted=sum(change.deleted for change in files),
        )

    # ------------------------------------------------------------ merge precheck

    def merge_check(
        self, workspace: str | Path, path: str | Path, *, base: str | None = None
    ) -> MergePreflight:
        """Answer whether merging the worktree branch would conflict, without mutating anything."""
        repo = self._workspace(workspace)
        target = self._managed_path(repo, path)
        branch = self._current_branch(target)
        base_value = base or self._recorded_base(str(target)) or self._main_branch(repo)
        base_commit = self._resolve_commit(repo, base_value, what="merge base", optional=True)
        base_dirty = bool(self._status_entries(repo))
        if not branch:
            return MergePreflight(
                mergeable=False,
                branch="",
                base=base_commit or "",
                ahead=0,
                behind=0,
                conflicts=[],
                base_dirty=base_dirty,
                reason="worktree is on a detached HEAD",
            )
        if not base_commit:
            return MergePreflight(
                mergeable=False,
                branch=branch,
                base="",
                ahead=0,
                behind=0,
                conflicts=[],
                base_dirty=base_dirty,
                reason="baseline commit could not be resolved",
            )
        ahead = behind = 0
        counts = self._git(
            repo, "rev-list", "--left-right", "--count", f"{base_commit}...{branch}"
        ).stdout.split()
        if len(counts) == 2:
            behind, ahead = int(counts[0]), int(counts[1])
        conflicts, supported = self._merge_conflicts(repo, base_commit, branch)
        return MergePreflight(
            mergeable=supported and not conflicts,
            branch=branch,
            base=base_commit,
            ahead=ahead,
            behind=behind,
            conflicts=conflicts,
            base_dirty=base_dirty,
            reason=(
                None
                if supported and not conflicts
                else ("merge conflict" if conflicts else "git merge-tree is unavailable")
            ),
        )

    # ----------------------------------------------------------------- cleanup

    def cleanup(
        self,
        workspace: str | Path,
        path: str | Path,
        *,
        branch: str | None = None,
        keep_branch: bool = True,
        allow_dirty: bool = False,
        base: str | None = None,
    ) -> CleanupResult:
        """Remove a managed worktree only when it is safe; never the primary checkout.

        A dirty worktree is refused unless ``allow_dirty`` is explicit. Deleting
        the branch additionally requires it to be fully merged into the
        baseline; by default the branch is kept.
        """
        repo = self._workspace(workspace)
        target = self._managed_path(repo, path)
        entries = self._registered(repo)
        primary = Path(entries[0]["path"]).resolve(strict=False) if entries else repo
        if target == repo or target == primary:
            raise WorktreeError(
                "refusing to remove the primary checkout", "WORKTREE_PRIMARY_CHECKOUT"
            )
        if not any(
            Path(entry["path"]).resolve(strict=False) == target for entry in entries
        ):
            raise WorktreeNotFoundError(f"{target} is not a registered worktree")
        current_branch = self._current_branch(target)
        branch_name = branch if branch is not None else current_branch
        if branch is not None and current_branch and branch != current_branch:
            raise WorktreeError(
                f"worktree is on branch {current_branch!r}, not {branch!r}",
                "WORKTREE_INVALID_ARGUMENT",
            )
        dirty = self._status_entries(target)
        unmerged = self._git(
            target, "diff", "--name-only", "--diff-filter=U", check=False
        ).stdout.strip()
        if (dirty or unmerged) and not allow_dirty:
            detail = ", ".join(entry["path"] for entry in dirty[:10]) or unmerged
            raise WorktreeDirtyError(
                f"worktree {target} has uncommitted changes ({detail}); commit or discard them "
                "or pass allow_dirty=True to force removal",
                "WORKTREE_DIRTY",
            )
        base_value = base or self._recorded_base(str(target)) or self._main_branch(repo)
        base_commit = self._resolve_commit(repo, base_value, what="cleanup base", optional=True)
        deleted = False
        if not keep_branch and branch_name:
            if not base_commit:
                raise WorktreeBranchUnmergedError(
                    "cannot delete a branch without a resolvable baseline: the commits may be unmerged",
                    "WORKTREE_BRANCH_UNMERGED",
                )
            merged = self._git(
                repo, "merge-base", "--is-ancestor", branch_name, base_commit, check=False
            )
            if merged.returncode != 0:
                raise WorktreeBranchUnmergedError(
                    f"branch {branch_name!r} has commits not merged into {base_commit}; "
                    "keep_branch=True preserves them",
                    "WORKTREE_BRANCH_UNMERGED",
                )
            deleted = True
        try:
            self._legacy.remove(
                repo,
                target,
                branch_name or "",
                force=allow_dirty,
                keep_branch=not deleted,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            message = str(exc)
            if "uncommitted" in message:
                raise WorktreeDirtyError(message, "WORKTREE_DIRTY") from exc
            raise WorktreeCommandError(f"worktree removal failed: {message}") from exc
        self._forget_metadata(str(target))
        return CleanupResult(
            path=str(target),
            removed=not target.exists(),
            branch=branch_name or "",
            branch_deleted=deleted,
        )

    # ------------------------------------------------------------------ helpers

    def _workspace(self, workspace: str | Path) -> Path:
        path = Path(workspace).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise WorktreeError(f"workspace does not exist: {path}", "WORKTREE_INVALID_ARGUMENT") from exc
        if not resolved.is_dir():
            raise WorktreeError(f"workspace is not a directory: {resolved}", "WORKTREE_INVALID_ARGUMENT")
        root = self._git(resolved, "rev-parse", "--show-toplevel", check=False).stdout.strip()
        if not root:
            raise WorktreeError(
                f"workspace is not a git repository: {resolved}", "WORKTREE_INVALID_ARGUMENT"
            )
        root_path = Path(root).resolve(strict=False)
        if root_path != resolved:
            raise WorktreeError(
                f"workspace must be the repository root ({root_path}), got {resolved}",
                "WORKTREE_INVALID_ARGUMENT",
            )
        return resolved

    def _pool_root(self, repo: Path) -> Path:
        return (repo.parent / self.pool_dirname / repo.name).resolve(strict=False)

    def _is_inside_pool(self, path: Path, repo: Path) -> bool:
        try:
            return path.resolve(strict=False).is_relative_to(self._pool_root(repo))
        except (OSError, ValueError):
            return False

    def _managed_path(self, repo: Path, path: str | Path) -> Path:
        """Resolve and validate a worktree path: inside the pool, no symlink escape."""
        try:
            target = Path(path).expanduser().resolve(strict=False)
        except (OSError, ValueError) as exc:
            raise WorktreePathError(f"invalid worktree path: {path}", "WORKTREE_PATH_UNSAFE") from exc
        pool = self._pool_root(repo)
        if target in {repo, pool} or not target.is_relative_to(pool):
            raise WorktreePathError(
                f"worktree path must be inside the managed pool {pool}, got {target}",
                "WORKTREE_PATH_UNSAFE",
            )
        if repo.is_relative_to(target):
            raise WorktreePathError(
                f"worktree path {target} contains the repository root", "WORKTREE_PATH_UNSAFE"
            )
        current = pool
        for part in target.relative_to(pool).parts:
            current = current / part
            if current.exists() and current.is_symlink():
                raise WorktreePathError(
                    f"worktree path contains a symbolic link: {current}", "WORKTREE_PATH_UNSAFE"
                )
        return target

    def _resolve_commit(
        self, repo: Path, value: str | None, *, what: str, optional: bool = False
    ) -> str:
        if value is None or not str(value).strip():
            if optional:
                return ""
            raise WorktreeError(f"{what} is required", "WORKTREE_INVALID_ARGUMENT")
        candidate = str(value).strip()
        if candidate.startswith("-"):
            raise WorktreeError(f"{what} must not start with '-': {candidate}", "WORKTREE_INVALID_ARGUMENT")
        result = self._git(
            repo,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{candidate}^{{commit}}",
            check=False,
        )
        if result.returncode != 0:
            if optional:
                return ""
            raise WorktreeError(
                f"{what} is not a local commit, branch or tag: {candidate}",
                "WORKTREE_INVALID_ARGUMENT",
            )
        return result.stdout.strip()

    def _current_branch(self, repo: Path) -> str:
        result = self._git(repo, "symbolic-ref", "--short", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _main_branch(self, repo: Path) -> str:
        branch = self._current_branch(repo)
        if branch:
            return branch
        result = self._git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else "HEAD"

    def _registered(self, repo: Path) -> list[dict[str, Any]]:
        result = self._git(repo, "worktree", "list", "--porcelain")
        entries: list[dict[str, Any]] = []
        current: dict[str, Any] = {}
        for line in [*result.stdout.splitlines(), ""]:
            if not line:
                if current:
                    entries.append(current)
                    current = {}
                continue
            key, _, value = line.partition(" ")
            if key == "worktree":
                current["path"] = value
            elif key == "HEAD":
                current["head"] = value
            elif key == "branch":
                current["branch"] = value.removeprefix("refs/heads/")
            elif key in {"detached", "bare", "locked", "prunable"}:
                current[key] = True
        return entries

    def _status_entries(self, repo: Path) -> list[dict[str, str]]:
        result = self._git(
            repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", check=False
        )
        if result.returncode != 0:
            return []
        return _parse_status_z(result.stdout)

    def _name_status(self, repo: Path, base_commit: str) -> list[dict[str, str]]:
        result = self._git(repo, "diff", "--name-status", "-M", "-z", base_commit, check=False)
        if result.returncode != 0:
            return []
        return _parse_name_status_z(result.stdout)

    def _numstat(self, repo: Path, base_commit: str) -> dict[str, dict[str, Any]]:
        result = self._git(repo, "diff", "--numstat", "-M", "-z", base_commit, check=False)
        if result.returncode != 0:
            return {}
        return _parse_numstat_z(result.stdout)

    def _count_untracked_lines(self, path: Path) -> tuple[int, bool]:
        try:
            size = path.stat().st_size
            if size > _MAX_UNTRACKED_BYTES:
                return 0, False
            data = path.read_bytes()
        except OSError:
            return 0, False
        if b"\0" in data[:8000]:
            return 0, True
        if not data:
            return 0, False
        return data.count(b"\n") + (0 if data.endswith(b"\n") else 1), False

    def _merge_conflicts(self, repo: Path, base_commit: str, branch: str) -> tuple[list[str], bool]:
        modern = self._git(
            repo,
            "merge-tree",
            "--write-tree",
            "--name-only",
            base_commit,
            branch,
            check=False,
        )
        if modern.returncode in {0, 1}:
            lines = [line for line in modern.stdout.splitlines() if line.strip()]
            # The first line is the resulting tree id (or an error); the rest
            # are conflicted paths under --name-only.
            conflicts = lines[1:] if modern.returncode == 1 else []
            return conflicts, True
        merge_base = self._git(repo, "merge-base", base_commit, branch, check=False)
        if merge_base.returncode != 0:
            return [], False
        legacy = self._git(
            repo, "merge-tree", merge_base.stdout.strip(), base_commit, branch, check=False
        )
        if legacy.returncode != 0:
            return [], False
        conflicts = sorted(
            {
                line.split(":", 1)[-1].strip()
                for line in legacy.stdout.splitlines()
                if "changed in both" in line or "CONFLICT" in line
            }
        )
        return [item for item in conflicts if item], True

    def _git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            stdin=subprocess.DEVNULL,
            env=_git_env(),
            check=False,
        )
        if check and result.returncode != 0:
            raise WorktreeCommandError(
                f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        return result

    # ------------------------------------------------------------------ metadata

    def _metadata_path(self) -> Path:
        return self.base_dir / "worktree-manager.json"

    def _load_metadata(self) -> dict[str, Any]:
        try:
            value = json.loads(self._metadata_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"worktrees": {}}
        if not isinstance(value, dict) or not isinstance(value.get("worktrees"), dict):
            return {"worktrees": {}}
        return value

    def _save_metadata(self, key: str, record: WorktreeRecord) -> None:
        data = self._load_metadata()
        data["worktrees"][str(Path(key).resolve(strict=False))] = {
            "branch": record.branch,
            "base_branch": record.base_branch,
            "base_commit": record.base_commit,
            "repository_root": record.repository_root,
            "conversation_id": record.conversation_id,
            "created_at": _utc_now(),
        }
        self._write_metadata(data)

    def _forget_metadata(self, key: str) -> None:
        data = self._load_metadata()
        if data["worktrees"].pop(str(Path(key).resolve(strict=False)), None) is not None:
            self._write_metadata(data)

    def _write_metadata(self, data: dict[str, Any]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        path = self._metadata_path()
        handle, temp_path = tempfile.mkstemp(prefix=".worktree-manager-", dir=str(self.base_dir))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def _recorded_base(self, path: str) -> str:
        record = self._load_metadata()["worktrees"].get(str(Path(path).resolve(strict=False)))
        if isinstance(record, dict) and isinstance(record.get("base_commit"), str):
            return str(record["base_commit"])
        return ""


# ----------------------------------------------------------------- parsing helpers


def _parse_status_z(output: str) -> list[dict[str, str]]:
    fields = output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        status, path = record[:2], record[3:]
        entry = {"status": status, "path": path}
        if status[0] in {"R", "C"} and index < len(fields):
            entry["old_path"] = fields[index]
            index += 1
        entries.append(entry)
    return entries


def _parse_name_status_z(output: str) -> list[dict[str, str]]:
    fields = output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(fields):
        status = fields[index]
        index += 1
        if not status:
            continue
        if status[0] in {"R", "C"}:
            if index + 1 >= len(fields):
                break
            old_path, path = fields[index], fields[index + 1]
            index += 2
            entries.append({"status": status[0], "path": path, "old_path": old_path})
        else:
            if index >= len(fields):
                break
            entries.append({"status": status[0], "path": fields[index]})
            index += 1
    return entries


def _parse_numstat_z(output: str) -> dict[str, dict[str, Any]]:
    fields = output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    entries: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        first = record.find("\t")
        second = record.find("\t", first + 1)
        if first < 0 or second < 0:
            continue
        added, deleted = record[:first], record[first + 1 : second]
        path = record[second + 1 :]
        old_path = None
        if path == "" and index + 1 < len(fields):
            old_path, path = fields[index], fields[index + 1]
            index += 2
        binary = added == "-"
        try:
            added_value = 0 if binary else int(added)
            deleted_value = 0 if binary else int(deleted)
        except ValueError:
            added_value = deleted_value = 0
        entries[path] = {
            "added": added_value,
            "deleted": deleted_value,
            "binary": binary,
            **({"old_path": old_path} if old_path else {}),
        }
    return entries


def _map_status(status: str) -> str:
    return {
        "A": "added",
        "M": "modified",
        "D": "deleted",
        "R": "renamed",
        "C": "renamed",
        "T": "typechanged",
    }.get(status[:1], "modified")
