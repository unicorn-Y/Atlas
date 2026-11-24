"""Structured, per-session workspace change tracking.

DSH's ``workspace-changes`` package snapshots the work tree at turn boundaries
and reports added/modified/deleted files with line counts. Atlas needs the same
contract in-process, without mutating the user's repository:

* snapshots are written to a **private** object store under the recorder's data
  directory (``GIT_OBJECT_DIRECTORY`` plus the repository as a read-only
  alternate), so the repository index, refs and work tree are untouched;
* each session owns an isolated baseline, object store and diff cursor;
* summaries classify added/modified/deleted/renamed files and count lines from
  ``git diff-tree --numstat``; untracked files are counted by reading them;
* file comparisons are served from the private trees as structured hunks;
* a non-git workspace falls back to a bounded content-hash scan.

Nothing here executes repository content; git children run non-interactively
with a scrubbed environment.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = [
    "ChangesSummary",
    "ChangedFile",
    "WorkspaceChangeError",
    "WorkspaceChangeRecorder",
]

SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_SKIP_DIRS = frozenset(
    {".git", ".atlas", "node_modules", "vendor", ".venv", "venv", "__pycache__",
     "dist", "build", "coverage", ".next", ".idea", ".vscode"}
)
_MAX_FALLBACK_FILES = 5000


class WorkspaceChangeError(RuntimeError):
    """A snapshot or diff operation failed."""

    def __init__(self, message: str, code: str = "WORKSPACE_CHANGES_FAILED") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ChangedFile:
    """One file changed between a session's baseline and its current state."""

    path: str
    display: str
    status: str  # added | modified | deleted | renamed | untracked | typechanged
    added: int = 0
    deleted: int = 0
    binary: bool = False
    old_path: str | None = None


@dataclass
class ChangesSummary:
    """A session's workspace delta, computed from private snapshots."""

    session_id: str
    workspace: str
    before: str
    after: str
    git: bool
    files: list[ChangedFile] = field(default_factory=list)
    total: int = 0
    added: int = 0
    deleted: int = 0
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "before": self.before,
            "after": self.after,
            "git": self.git,
            "total": self.total,
            "added": self.added,
            "deleted": self.deleted,
            "truncated": self.truncated,
            "files": [
                {
                    **asdict(change),
                    "display": change.display,
                }
                for change in self.files
            ],
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in (base or os.environ).items()
        if not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CEILING_DIRECTORIES",
        "GIT_PREFIX", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE",
    ):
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


def _run(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=stdin,
        timeout=timeout,
        stdin=subprocess.DEVNULL if stdin is None else None,
        env=dict(env) if env is not None else _git_env(),
        check=False,
    )
    if check and result.returncode != 0:
        raise WorkspaceChangeError(
            f"{' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}",
            "WORKSPACE_CHANGES_COMMAND_FAILED",
        )
    return result


class WorkspaceChangeRecorder:
    """Own isolated workspace snapshots for each session."""

    def __init__(
        self,
        base_dir: str | Path,
        *,
        max_files: int = 500,
        max_file_bytes: int = 2 * 1024 * 1024,
        timeout: int = 60,
    ) -> None:
        self.base_dir = Path(base_dir).expanduser().resolve()
        self.max_files = max(1, int(max_files))
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self.timeout = max(1, int(timeout))
        self._states: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------- public

    def begin(self, session_id: str, workspace: str | Path) -> dict[str, Any]:
        """Capture the session's baseline tree; raises when ``workspace`` is unusable."""
        state = self._state(session_id, workspace)
        state["baseline"] = self._capture(state)
        state["latest"] = state["baseline"]
        self._persist(state)
        return {
            "session_id": session_id,
            "workspace": state["workspace"],
            "git": state["git"],
            "baseline": state["baseline"]["id"],
            "captured_at": state["baseline"]["captured_at"],
        }

    def summary(
        self,
        session_id: str,
        workspace: str | Path | None = None,
        *,
        advance: bool = False,
    ) -> ChangesSummary:
        """Compare the session's baseline with its current workspace.

        ``advance=True`` moves the baseline to the new snapshot, turning the
        method into a per-turn delta; the default keeps the original baseline
        so a caller can ask repeatedly for the session-wide change set.
        """
        state = self._state(session_id, workspace)
        if not state.get("baseline"):
            state["baseline"] = self._capture(state)
        latest = self._capture(state)
        state["latest"] = latest
        summary = self._compare(state, state["baseline"], latest)
        if advance:
            state["baseline"] = latest
        self._persist(state)
        return summary

    def diff(self, session_id: str, path: str, *, workspace: str | Path | None = None) -> dict[str, Any]:
        """Serve one file's structured comparison between baseline and latest snapshot."""
        state = self._state(session_id, workspace)
        baseline = state.get("baseline") or self._capture(state)
        latest = state.get("latest") or self._capture(state)
        rel = self._relative_path(state, path)
        if state["git"]:
            return self._git_file_diff(state, baseline["id"], latest["id"], rel)
        return self._fallback_file_diff(state, baseline, latest, rel)

    def discard(self, session_id: str) -> None:
        """Forget a session's baseline and remove its private object store."""
        state = self._states.pop(session_id, None)
        if state is not None:
            scratch = Path(state["scratch"])
            self._remove_tree(scratch)
            index = self._index_path(session_id)
            try:
                index.unlink()
            except OSError:
                pass

    def sessions(self) -> list[dict[str, Any]]:
        return [
            {
                "session_id": session_id,
                "workspace": state["workspace"],
                "git": state["git"],
                "baseline": (state.get("baseline") or {}).get("id"),
            }
            for session_id, state in sorted(self._states.items())
        ]

    # ---------------------------------------------------------------- state ops

    def _state(self, session_id: str, workspace: str | Path | None) -> dict[str, Any]:
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            raise WorkspaceChangeError(
                "session_id must be 1-128 characters of letters, digits, '_', '.', ':' or '-'",
                "WORKSPACE_CHANGES_INVALID_ARGUMENT",
            )
        state = self._states.get(session_id)
        if state is None:
            if workspace is None:
                raise WorkspaceChangeError(
                    f"session {session_id!r} has no snapshot yet; call begin() with a workspace first",
                    "WORKSPACE_CHANGES_NOT_STARTED",
                )
            path = Path(workspace).expanduser()
            try:
                resolved = path.resolve(strict=True)
            except OSError as exc:
                raise WorkspaceChangeError(
                    f"workspace does not exist: {path}", "WORKSPACE_CHANGES_INVALID_ARGUMENT"
                ) from exc
            if not resolved.is_dir():
                raise WorkspaceChangeError(
                    f"workspace is not a directory: {resolved}", "WORKSPACE_CHANGES_INVALID_ARGUMENT"
                )
            scratch = self._scratch_dir(session_id)
            state = {
                "session_id": session_id,
                "workspace": str(resolved),
                "scratch": str(scratch),
                "git": False,
                "git_root": "",
                "git_dir": "",
                "objects": "",
                "baseline": None,
                "latest": None,
                "fallback_baseline": None,
                "fallback_latest": None,
            }
            located = self._locate_git(resolved)
            if located is not None:
                root, git_dir, objects = located
                state.update(
                    {"git": True, "git_root": str(root), "git_dir": str(git_dir), "objects": str(objects)}
                )
            self._states[session_id] = state
            loaded = self._load_persisted(session_id)
            if loaded is not None:
                for key in ("baseline", "latest", "fallback_baseline", "fallback_latest"):
                    if key in loaded:
                        state[key] = loaded[key]
        elif workspace is not None:
            resolved = Path(workspace).expanduser().resolve(strict=False)
            if str(resolved) != state["workspace"]:
                raise WorkspaceChangeError(
                    f"session {session_id!r} is bound to {state['workspace']}, not {resolved}",
                    "WORKSPACE_CHANGES_WORKSPACE_MISMATCH",
                )
        return state

    def _scratch_dir(self, session_id: str) -> Path:
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
        return self.base_dir / "workspace-changes" / digest

    def _index_path(self, session_id: str) -> Path:
        return self._scratch_dir(session_id) / "session.json"

    def _persist(self, state: dict[str, Any]) -> None:
        scratch = Path(state["scratch"])
        scratch.mkdir(parents=True, exist_ok=True)
        payload = {
            key: state.get(key)
            for key in ("session_id", "workspace", "git", "baseline", "latest",
                        "fallback_baseline", "fallback_latest")
        }
        self._atomic_json(self._index_path(state["session_id"]), payload)

    def _load_persisted(self, session_id: str) -> dict[str, Any] | None:
        try:
            value = json.loads(self._index_path(session_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _atomic_json(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_path = tempfile.mkstemp(prefix=".changes-", dir=str(path.parent))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def _remove_tree(self, path: Path) -> None:
        import shutil

        try:
            shutil.rmtree(path)
        except OSError:
            pass

    # ------------------------------------------------------------ git snapshots

    def _locate_git(self, workspace: Path) -> tuple[Path, Path, Path] | None:
        result = _run(
            ["git", "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-path", "objects"],
            cwd=workspace,
            check=False,
        )
        if result.returncode != 0 or "not a git repository" in result.stderr.lower():
            return None
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(lines) < 3:
            return None
        root = Path(lines[0]).resolve(strict=False)
        git_dir = Path(lines[1]).resolve(strict=False)
        # ``--git-path objects`` may be relative to the command's cwd; resolving
        # against the process cwd would point at the wrong repository.
        objects = (workspace / lines[2]).resolve(strict=False)
        if not root.is_dir() or not git_dir.is_dir():
            return None
        return root, git_dir, objects

    def _capture(self, state: dict[str, Any]) -> dict[str, Any]:
        if state["git"]:
            return self._capture_git(state)
        return self._capture_fallback(state)

    def _git_env_for(self, state: dict[str, Any], index: Path | None = None) -> dict[str, str]:
        scratch = Path(state["scratch"])
        objects = scratch / "objects"
        objects.mkdir(parents=True, exist_ok=True)
        env = _git_env()
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(state["objects"])
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        return env

    def _capture_git(self, state: dict[str, Any]) -> dict[str, Any]:
        root = Path(state["git_root"])
        scratch = Path(state["scratch"])
        scratch.mkdir(parents=True, exist_ok=True)
        index = scratch / f"index-{os.getpid()}-{hashlib.sha1(_utc_now().encode()).hexdigest()[:8]}"
        repo_index = Path(state["git_dir"]) / "index"
        if repo_index.exists():
            import shutil

            shutil.copyfile(repo_index, index)
        env = self._git_env_for(state, index)
        excludes: list[str] = []
        try:
            if scratch.resolve(strict=False).is_relative_to(root):
                rel = scratch.resolve(strict=False).relative_to(root).as_posix()
                excludes = [f":(exclude){rel}"]
        except (OSError, ValueError):
            excludes = []
        try:
            added = _run(
                ["git", "add", "--all", "--ignore-errors", "--", ".", *excludes],
                cwd=root,
                env=env,
                check=False,
                timeout=self.timeout,
            )
            if added.returncode not in {0, 1}:
                raise WorkspaceChangeError(
                    f"git add for snapshot failed: {added.stderr.strip()}",
                    "WORKSPACE_CHANGES_COMMAND_FAILED",
                )
            tree = _run(
                ["git", "write-tree"], cwd=root, env=env, timeout=self.timeout
            ).stdout.strip()
            if not tree:
                raise WorkspaceChangeError("git write-tree returned no tree id", "WORKSPACE_CHANGES_FAILED")
            return {"id": tree, "captured_at": _utc_now(), "kind": "git"}
        finally:
            try:
                index.unlink()
            except OSError:
                pass

    def _compare(self, state: dict[str, Any], before: Mapping[str, Any], after: Mapping[str, Any]) -> ChangesSummary:
        if state["git"]:
            changes = self._git_changes(state, str(before["id"]), str(after["id"]))
            git = True
        else:
            changes = self._fallback_changes(state, before, after)
            git = False
        files = sorted(changes, key=lambda change: change.display)
        truncated = len(files) > self.max_files
        shown = files[: self.max_files]
        return ChangesSummary(
            session_id=state["session_id"],
            workspace=state["workspace"],
            before=str(before.get("id") or ""),
            after=str(after.get("id") or ""),
            git=git,
            files=shown,
            total=len(files),
            added=sum(change.added for change in files),
            deleted=sum(change.deleted for change in files),
            truncated=truncated,
        )

    def _git_changes(self, state: dict[str, Any], before: str, after: str) -> list[ChangedFile]:
        if before == after:
            return []
        root = Path(state["git_root"])
        env = self._git_env_for(state)
        numstat_result = _run(
            ["git", "diff-tree", "-r", "-M", "-z", "--numstat", before, after],
            cwd=root,
            env=env,
            timeout=self.timeout,
        )
        status_result = _run(
            ["git", "diff-tree", "-r", "-M", "-z", "--name-status", before, after],
            cwd=root,
            env=env,
            timeout=self.timeout,
        )
        counts = _parse_numstat(numstat_result.stdout)
        statuses = _parse_name_status(status_result.stdout)
        changes: dict[str, ChangedFile] = {}
        for item in statuses:
            path = item["path"]
            count = counts.get(path, {})
            changes[path] = ChangedFile(
                path=path,
                display=_display(state, path),
                status=_map_status(item["status"]),
                added=int(count.get("added", 0)),
                deleted=int(count.get("deleted", 0)),
                binary=bool(count.get("binary", False)),
                old_path=item.get("old_path"),
            )
        return list(changes.values())

    def _git_file_diff(
        self, state: dict[str, Any], before: str, after: str, path: str
    ) -> dict[str, Any]:
        root = Path(state["git_root"])
        env = self._git_env_for(state)
        before_size = self._blob_size(state, before, path)
        after_size = self._blob_size(state, after, path)
        if max(before_size, after_size) > self.max_file_bytes:
            return {
                "kind": "oversized",
                "path": path,
                "display": _display(state, path),
                "before": before_size >= 0,
                "after": after_size >= 0,
            }
        env["GIT_LITERAL_PATHSPECS"] = "1"
        result = _run(
            ["git", "diff-tree", "-r", "-p", "-U3", "--no-color", "--no-ext-diff", before, after, "--", path],
            cwd=root,
            env=env,
            check=False,
            timeout=self.timeout,
        )
        if "Binary files" in result.stdout or before_size == -2 or after_size == -2:
            return {
                "kind": "binary",
                "path": path,
                "display": _display(state, path),
                "before": before_size >= 0,
                "after": after_size >= 0,
            }
        hunks, added, deleted = _parse_patch(result.stdout)
        return {
            "kind": "text",
            "path": path,
            "display": _display(state, path),
            "before": before_size >= 0,
            "after": after_size >= 0,
            "hunks": hunks,
            "added": added,
            "deleted": deleted,
            "coarse": False,
        }

    def _blob_size(self, state: dict[str, Any], tree: str, path: str) -> int:
        """Return blob size, -1 for absent, -2 for a binary-ish entry (gitlink/tree)."""
        root = Path(state["git_root"])
        env = self._git_env_for(state)
        env["GIT_LITERAL_PATHSPECS"] = "1"
        result = _run(
            ["git", "cat-file", "-s", f"{tree}:{path}"],
            cwd=root,
            env=env,
            check=False,
            timeout=self.timeout,
        )
        if result.returncode != 0:
            return -1
        try:
            return int(result.stdout.strip())
        except ValueError:
            return -2

    # -------------------------------------------------------- fallback (non-git)

    def _capture_fallback(self, state: dict[str, Any]) -> dict[str, Any]:
        workspace = Path(state["workspace"])
        snapshot: dict[str, dict[str, Any]] = {}
        for rel, absolute in self._fallback_files(workspace):
            try:
                size = absolute.stat().st_size
                if size > self.max_file_bytes:
                    snapshot[rel] = {"size": size, "sha1": "", "binary": False, "text": None}
                    continue
                data = absolute.read_bytes()
            except OSError:
                continue
            binary = b"\0" in data[:8000]
            snapshot[rel] = {
                "size": size,
                "sha1": hashlib.sha1(data).hexdigest(),
                "binary": binary,
                "text": None if binary else data.decode("utf-8", errors="replace"),
            }
        digest = hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]
        return {"id": f"fallback-{digest}", "captured_at": _utc_now(), "kind": "fallback", "files": snapshot}

    def _fallback_files(self, workspace: Path) -> Iterable[tuple[str, Path]]:
        count = 0
        for root, dirs, files in os.walk(workspace):
            dirs[:] = sorted(name for name in dirs if name not in _SKIP_DIRS)
            for name in sorted(files):
                absolute = Path(root) / name
                try:
                    rel = absolute.relative_to(workspace).as_posix()
                except ValueError:
                    continue
                yield rel, absolute
                count += 1
                if count >= _MAX_FALLBACK_FILES:
                    return

    def _fallback_changes(
        self, state: dict[str, Any], before: Mapping[str, Any], after: Mapping[str, Any]
    ) -> list[ChangedFile]:
        old = before.get("files") if isinstance(before.get("files"), dict) else {}
        new = after.get("files") if isinstance(after.get("files"), dict) else {}
        changes: list[ChangedFile] = []
        for path in sorted(set(old) | set(new)):
            old_entry = old.get(path)
            new_entry = new.get(path)
            display = _display(state, path)
            if old_entry is None:
                added, binary = _line_count(new_entry)
                changes.append(ChangedFile(path=path, display=display, status="untracked", added=added, binary=binary))
                continue
            if new_entry is None:
                deleted, binary = _line_count(old_entry)
                changes.append(ChangedFile(path=path, display=display, status="deleted", deleted=deleted, binary=binary))
                continue
            if old_entry.get("sha1") == new_entry.get("sha1"):
                continue
            added, deleted, binary = _text_diff_counts(old_entry, new_entry)
            changes.append(
                ChangedFile(
                    path=path, display=display, status="modified",
                    added=added, deleted=deleted, binary=binary,
                )
            )
        return changes

    def _fallback_file_diff(
        self, state: dict[str, Any], before: Mapping[str, Any], after: Mapping[str, Any], path: str
    ) -> dict[str, Any]:
        old = (before.get("files") or {}).get(path) if isinstance(before.get("files"), dict) else None
        new = (after.get("files") or {}).get(path) if isinstance(after.get("files"), dict) else None
        display = _display(state, path)
        if (old and old.get("binary")) or (new and new.get("binary")):
            return {"kind": "binary", "path": path, "display": display,
                    "before": old is not None, "after": new is not None}
        if max(
            int((old or {}).get("size") or 0), int((new or {}).get("size") or 0)
        ) > self.max_file_bytes:
            return {"kind": "oversized", "path": path, "display": display,
                    "before": old is not None, "after": new is not None}
        old_text = (old or {}).get("text") or ""
        new_text = (new or {}).get("text") or ""
        hunks, added, deleted = _unified_hunks(old_text, new_text)
        return {
            "kind": "text",
            "path": path,
            "display": display,
            "before": old is not None,
            "after": new is not None,
            "hunks": hunks,
            "added": added,
            "deleted": deleted,
            "coarse": False,
        }

    def _relative_path(self, state: dict[str, Any], path: str) -> str:
        candidate = Path(path)
        if candidate.is_absolute():
            try:
                return candidate.resolve(strict=False).relative_to(
                    Path(state["workspace"]).resolve(strict=False)
                ).as_posix()
            except (OSError, ValueError) as exc:
                raise WorkspaceChangeError(
                    f"path is outside the session workspace: {path}",
                    "WORKSPACE_CHANGES_INVALID_ARGUMENT",
                ) from exc
        return candidate.as_posix()


# ---------------------------------------------------------------- diff helpers

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _display(state: Mapping[str, Any], path: str) -> str:
    """Slash-separated path relative to the session workspace (already relative)."""
    return Path(path).as_posix()


def _map_status(status: str) -> str:
    return {
        "A": "added",
        "M": "modified",
        "D": "deleted",
        "R": "renamed",
        "C": "renamed",
        "T": "typechanged",
    }.get(status[:1], "modified")


def _line_count(entry: Mapping[str, Any] | None) -> tuple[int, bool]:
    if not entry:
        return 0, False
    if entry.get("binary") or entry.get("text") is None:
        return 0, bool(entry.get("binary"))
    text = str(entry.get("text") or "")
    if not text:
        return 0, False
    return text.count("\n") + (0 if text.endswith("\n") else 1), False


def _text_diff_counts(old: Mapping[str, Any], new: Mapping[str, Any]) -> tuple[int, int, bool]:
    if old.get("binary") or new.get("binary") or old.get("text") is None or new.get("text") is None:
        return 0, 0, bool(old.get("binary") or new.get("binary"))
    added = deleted = 0
    for line in difflib.unified_diff(
        str(old.get("text") or "").splitlines(), str(new.get("text") or "").splitlines(), lineterm=""
    ):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            deleted += 1
    return added, deleted, False


def _unified_hunks(old_text: str, new_text: str, context: int = 3) -> tuple[list[dict[str, Any]], int, int]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    groups = list(matcher.get_grouped_opcodes(context))
    hunks: list[dict[str, Any]] = []
    added = deleted = 0
    for group in groups:
        old_start = group[0][1]
        old_end = group[-1][2]
        new_start = group[0][3]
        new_end = group[-1][4]
        body: list[str] = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                body.extend(f" {line}" for line in old_lines[i1:i2])
            elif tag in ("replace", "delete"):
                body.extend(f"-{line}" for line in old_lines[i1:i2])
                deleted += i2 - i1
                if tag == "replace":
                    body.extend(f"+{line}" for line in new_lines[j1:j2])
                    added += j2 - j1
            elif tag == "insert":
                body.extend(f"+{line}" for line in new_lines[j1:j2])
                added += j2 - j1
        hunks.append(
            {
                "oldStart": old_start + 1,
                "oldLines": old_end - old_start,
                "newStart": new_start + 1,
                "newLines": new_end - new_start,
                "lines": body,
            }
        )
    return hunks, added, deleted


def _parse_patch(patch: str) -> tuple[list[dict[str, Any]], int, int]:
    hunks: list[dict[str, Any]] = []
    matches = list(_HUNK.finditer(patch))
    added = deleted = 0
    for index, match in enumerate(matches):
        start = patch.find("\n", match.end())
        end = matches[index + 1].start() if index + 1 < len(matches) else len(patch)
        body_text = patch[start + 1 : end] if start >= 0 else ""
        lines = [
            line
            for line in body_text.splitlines()
            if line[:1] in {"+", "-", " "}
        ]
        added += sum(1 for line in lines if line.startswith("+"))
        deleted += sum(1 for line in lines if line.startswith("-"))
        hunks.append(
            {
                "oldStart": int(match.group(1)),
                "oldLines": int(match.group(2) or 1),
                "newStart": int(match.group(3)),
                "newLines": int(match.group(4) or 1),
                "lines": lines,
            }
        )
    return hunks, added, deleted


def _parse_numstat(output: str) -> dict[str, dict[str, Any]]:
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
        if path == "" and index + 1 < len(fields):
            path = fields[index + 1]
            index += 2
        binary = added == "-"
        try:
            entries[path] = {
                "added": 0 if binary else int(added),
                "deleted": 0 if binary else int(deleted),
                "binary": binary,
            }
        except ValueError:
            entries[path] = {"added": 0, "deleted": 0, "binary": binary}
    return entries


def _parse_name_status(output: str) -> list[dict[str, str]]:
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
            entries.append(
                {"status": status[0], "path": fields[index + 1], "old_path": fields[index]}
            )
            index += 2
        else:
            if index >= len(fields):
                break
            entries.append({"status": status[0], "path": fields[index]})
            index += 1
    return entries
