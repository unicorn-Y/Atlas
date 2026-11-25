"""Reclaim Atlas worktree pools without ever deleting work that exists nowhere else.

A worktree is a leased resource: creation is cheap, abandonment is common (a crashed agent, a
killed session, a finished subagent), and each abandoned checkout keeps a full file tree on disk.
Removing one is destructive, so this module only acts on a tree that has been *proven* to hold no
commit absent from the upstream base and whose lock is not held by a live process.

Classification has two phases:

1. a ``stat``-only age filter.  Trees Atlas names itself (``atlas-``, ``subagent-``) age out on the
   configured base tier; a deliberately renamed tree gets three times that, because its name says
   a human owns it.  Nothing else is read in this phase;
2. a parallel, read-only classification of the remaining candidates.  Each verdict is one of
   ``dirty`` / ``unpushed`` / ``squashed`` / ``rebased`` / ``pushed`` / ``live``; the first three
   merged-shaped verdicts are the only reapable ones and they are only reached through positive
   evidence:

   * every local commit is an ancestor of the base (``merge-base --is-ancestor``), or
   * the worktree head is exactly the remote-tracking head of its branch, or
   * the aggregate diff of the local commits is patch-identical to one upstream commit
     (``patch-id``: a squash merge), or
   * every local commit is patch-identical to a distinct upstream commit (``patch-id`` plus
     ``git cherry``: a rebase merge).

Anything unreadable is treated as preserved: a failed ``git status`` is dirty, a failed lock parse
is live, and more than the configured ahead bound is unpushed.  Mutation is serial and always
preceded by an archive: a real ``git bundle`` of the unique commits when any remain, plus a JSON
record naming the tree, head, branch and verdict.  ``dry_run`` is the default.

Only read-only git commands are issued during classification (``status``, ``rev-list``,
``cherry``, ``diff --quiet``, ``merge-base --is-ancestor``, ``patch-id``, ``rev-parse``,
``for-each-ref``, ``merge-base``, ``worktree list --porcelain``).  The candidate set is the
intersection of the pool directory and ``git worktree list``, so the main checkout, a path outside
the pool and a filesystem root can never be selected.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

__all__ = [
    "AUTO_TREE_PREFIXES",
    "LockState",
    "SweepResult",
    "TreeVerdict",
    "Verdict",
    "archive_worktree",
    "classify_worktree",
    "default_pool_dir",
    "prune_tier_hours",
    "resolve_upstream_ref",
    "sweep_pool",
    "worktree_lock_is_live",
]

log = logging.getLogger(__name__)

AUTO_TREE_PREFIXES = ("atlas-", "subagent-")
_HUMAN_TIER_MULTIPLIER = 3.0
_AHEAD_LIMIT_DEFAULT = 20
_WORKERS_DEFAULT = 4
_BASE_HOURS_DEFAULT = 24.0
_CACHE_NAME = "atlas-worktree-merge-cache.json"
_CACHE_MAX = 1000
_UPSTREAM_PATCH_ID_COMMITS = 200
_LOCK_RE = re.compile(r"atlas (?:pid=(\d+)|session=\S+)(?: db=(.+))?", re.DOTALL)


class Verdict(StrEnum):
    """Why a pool tree is (not) reclaimable.  ``squashed``/``rebased``/``pushed`` are merged."""

    DIRTY = "dirty"
    UNPUSHED = "unpushed"
    SQUASHED = "squashed"
    REBASED = "rebased"
    PUSHED = "pushed"
    LIVE = "live"


class LockState(StrEnum):
    """State of the git worktree lock: absent, provably dead, or held/unverifiable."""

    UNLOCKED = "unlocked"
    DEAD = "dead"
    LIVE = "live"


_REAPABLE = frozenset({Verdict.PUSHED, Verdict.SQUASHED, Verdict.REBASED})


@dataclass(frozen=True)
class TreeVerdict:
    """Classification of one pool tree, with the evidence that produced it."""

    path: str
    name: str
    head: str | None
    branch: str | None
    verdict: Verdict
    lock_state: LockState
    age_hours: float
    tier_hours: float
    base_ref: str | None = None
    keep_branch: bool = False
    evidence: tuple[str, ...] = ()

    @property
    def reapable(self) -> bool:
        """Whether the tree may be removed (proof of no unique commits, dead or no lock)."""
        return self.verdict in _REAPABLE


@dataclass(frozen=True)
class SweepResult:
    """Outcome of one :func:`sweep_pool` call."""

    repo_root: str
    pool_dir: str
    dry_run: bool
    examined: int = 0
    candidates: tuple[TreeVerdict, ...] = ()
    preserved: tuple[TreeVerdict, ...] = ()
    planned: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    archived: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    skipped_reason: str | None = None


# --------------------------------------------------------------------------- configuration


def _config_value(key: str, default: object) -> object:
    """``atlas.config`` lookup that never lets a broken configuration abort maintenance."""
    try:
        from atlas.config import get_config

        value = get_config().get(key, default)
    except Exception:  # noqa: BLE001 - configuration must never make a sweep crash
        return default
    return default if value is None else value


def _config_float(key: str, default: float) -> float:
    try:
        return float(_config_value(key, default))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _config_int(key: str, default: int) -> int:
    try:
        return int(_config_value(key, default))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _config_bool(key: str, default: bool) -> bool:
    value = _config_value(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return default


# --------------------------------------------------------------------------- git plumbing


def _git_env() -> dict[str, str]:
    """Scrubbed, non-interactive environment for every internal git child."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    for key in (
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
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


def _git(
    args: list[str],
    cwd: str | Path,
    *,
    timeout: float = 30.0,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        input=input_text,
        stdin=None if input_text is not None else subprocess.DEVNULL,
        env=_git_env(),
        check=False,
    )


def _git_out(args: list[str], cwd: str | Path, *, timeout: float = 30.0) -> str | None:
    """Standard output of a read-only git query, or None when it failed."""
    try:
        result = _git(args, cwd, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _git_lines(args: list[str], cwd: str | Path, *, timeout: float = 30.0) -> list[str] | None:
    output = _git_out(args, cwd, timeout=timeout)
    if output is None:
        return None
    return [line for line in output.splitlines() if line.strip()]


# --------------------------------------------------------------------------- paths


def default_pool_dir(repo_root: str | Path) -> Path:
    """The pool directory :class:`atlas.worktree.WorktreeManager` creates trees in."""
    repo = Path(repo_root).expanduser().resolve()
    return (repo.parent / ".atlas-worktrees" / repo.name).resolve(strict=False)


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path))).replace("\\", "/").rstrip("/")


def _common_git_dir(repo_root: str | Path) -> Path:
    """The git directory holding the object store, or raise ``ValueError`` when not a checkout."""
    git = Path(repo_root) / ".git"
    if git.is_dir():
        return git
    if git.is_file():
        text = git.read_text(encoding="utf-8-sig", errors="replace").strip()
        if not text.startswith("gitdir:"):
            raise ValueError(f"{git} is not a gitdir pointer")
        target = text[len("gitdir:") :].strip()
        git_dir = (Path(repo_root) / target).resolve()
        commondir = git_dir / "commondir"
        if commondir.is_file():
            return (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        return git_dir
    raise ValueError(f"{repo_root} is not a git checkout")


# --------------------------------------------------------------------------- tiers


def prune_tier_hours(name: str, base_hours: float = _BASE_HOURS_DEFAULT) -> float:
    """Idle hours before a tree may be reclaimed: the base for Atlas-made trees, 3x otherwise."""
    if name.startswith(AUTO_TREE_PREFIXES):
        return float(base_hours)
    return float(base_hours) * _HUMAN_TIER_MULTIPLIER


def _inside_tree(worktree_path: str | Path):
    """``inside(cwd)``: whether *cwd* is the tree or below it (native path identity)."""
    tree = Path(worktree_path)
    roots = {_norm(tree), _norm(tree.resolve(strict=False))}

    def inside(cwd: object) -> bool:
        if not cwd:
            return False
        key = _norm(str(cwd))
        return any(key == root or key.startswith(root + "/") for root in roots)

    return inside


# --------------------------------------------------------------------------- process probes


def process_exists(pid: int) -> bool:
    """Whether *pid* is a live process; an unverifiable answer counts as live."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        if os.name != "posix":
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    try:
        return bool(psutil.pid_exists(pid))
    except Exception:  # noqa: BLE001 - psutil.Error is not importable lazily; assume alive
        return True


# --------------------------------------------------------------------------- lock semantics


def _worktree_admin_dir(repo_root: str | Path, worktree_path: str | Path) -> Path:
    """The tree's admin directory under ``<common>/worktrees``; raises when it cannot be proven."""
    tree = Path(worktree_path)
    pointer = tree / ".git"
    if not pointer.is_file():
        raise ValueError(f"{tree} is not a linked worktree")
    text = pointer.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not text.startswith("gitdir:"):
        raise ValueError(f"{pointer} is not a gitdir pointer")
    admin = (tree / text[len("gitdir:") :].strip()).resolve()
    common = _common_git_dir(repo_root).resolve()
    if admin.parent != (common / "worktrees").resolve():
        raise ValueError(f"{tree} belongs to another repository")
    return admin


def _lock_reason(repo_root: str | Path, worktree_path: str | Path) -> str | None:
    """The raw lock reason (``None`` when unlocked); raises when the admin dir is unusable."""
    admin = _worktree_admin_dir(repo_root, worktree_path)
    locked = admin / "locked"
    try:
        return locked.read_text(encoding="utf-8-sig", errors="replace").strip(" \t\n\v\f\r")
    except FileNotFoundError:
        return None


def _store_has_resumable_session(db_path: str, worktree_path: str | Path) -> bool:
    """Whether the store still holds an unfinished session working inside the tree.

    Any unreadable store answers True: the tree must then be treated as live.
    """
    path = Path(db_path)
    if path.is_dir():
        path = path / "state.db"
    if not path.is_file():
        return True
    inside = _inside_tree(worktree_path)
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=0.25) as connection:
            rows = connection.execute(
                "SELECT cwd, git_repo_root FROM sessions WHERE ended_at IS NULL LIMIT 2000"
            ).fetchall()
    except sqlite3.Error:
        return True
    except (OSError, ValueError):
        return True
    return any(inside(row[0]) or inside(row[1]) for row in rows)


def worktree_lock_is_live(
    repo_root: str | Path, worktree_path: str | Path, *, timeout: float = 10.0
) -> LockState:
    """Classify the tree's lock: ``unlocked``, provably ``dead``, or (fail-safe) ``live``.

    Atlas locks with ``atlas pid=<pid> [db=<store>]``.  A live pid or an unfinished session inside
    the tree keeps it.  A reason this version cannot parse is treated as live; a foreign (non
    ``atlas``) reason is a leftover from another tool and does not claim the tree.
    """
    try:
        reason = _lock_reason(repo_root, worktree_path)
    except (OSError, ValueError):
        return LockState.LIVE
    if reason is None:
        return LockState.UNLOCKED
    if not reason.startswith("atlas "):
        # A lock this module did not write is a human or third-party signal: never steal it.
        return LockState.LIVE
    match = _LOCK_RE.fullmatch(reason)
    if match is None:
        return LockState.LIVE
    pid_text, db_path = match.groups()
    if pid_text is not None:
        pid = int(pid_text)
        if pid == os.getpid() or process_exists(pid):
            return LockState.LIVE
    if db_path is not None:
        live = _store_has_resumable_session(db_path, worktree_path)
        return LockState.LIVE if live else LockState.DEAD
    if pid_text is not None:
        return LockState.DEAD
    return LockState.LIVE  # a session lock with no store cannot be verified


# --------------------------------------------------------------------------- upstream


def resolve_upstream_ref(
    repo_root: str | Path, worktree_path: str | Path | None = None, *, timeout: float = 10.0
) -> str | None:
    """The ref local work is compared against, or None when no distinct ref can be named.

    Remote tracking refs win.  Without a remote the *main checkout's* branch is the upstream: the
    candidate tree's own branch must never be used, since ``branch..HEAD`` would then prove
    nothing.  None is not a fallback to ``HEAD`` on purpose: an unnamed base must read as
    unpushed, never as merged.
    """
    probe = worktree_path or repo_root
    origin_head = _git_out(
        ["rev-parse", "--abbrev-ref", "refs/remotes/origin/HEAD"], probe, timeout=timeout
    )
    if origin_head and origin_head != "HEAD":
        return origin_head
    remote_branches = _git_lines(
        ["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/"],
        probe,
        timeout=timeout,
    )
    for branch in remote_branches or []:
        if not branch.endswith("/HEAD"):
            return branch
    tree_branch = None
    if worktree_path is not None:
        tree_branch = _git_out(
            ["rev-parse", "--abbrev-ref", "HEAD"], worktree_path, timeout=timeout
        )
    trunk = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], repo_root, timeout=timeout)
    if trunk and trunk != "HEAD" and trunk != tree_branch:
        return trunk
    for candidate in ("main", "master"):
        if _git_out(["rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"], repo_root,
                    timeout=timeout):
            if candidate != tree_branch:
                return candidate
    return None


# --------------------------------------------------------------------------- probes


def _worktree_is_dirty(
    worktree_path: str | Path, repo_root: str | Path, *, timeout: float = 15.0
) -> bool:
    """Whether the tree has staged, unstaged or untracked work.  Unreadable counts as dirty.

    Untracked ``.worktreeinclude`` directory links pointing back into the source repository are
    scaffolding this module created, not work; counting them would pin every such tree forever.
    """
    root = Path(repo_root).resolve(strict=False)
    worktree = Path(worktree_path)
    try:
        result = _git(
            ["status", "--porcelain", "-z", "--untracked-files=normal"], worktree, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if result.returncode != 0:
        return True
    entries = [entry for entry in result.stdout.split("\0") if entry]
    if any(not entry.startswith("?? ") for entry in entries):
        return True
    for entry in entries:
        relative = entry[3:].rstrip("/")
        candidate = worktree / relative
        try:
            include_link = candidate.is_symlink() and candidate.resolve(
                strict=False
            ).is_relative_to(root)
        except (OSError, ValueError):
            return True
        if not include_link:
            return True
    for args in (["diff", "--quiet"], ["diff", "--cached", "--quiet"]):
        try:
            probe = _git(args, worktree, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return True
        if probe.returncode != 0:
            return True
    return False


def _patch_ids(
    cwd: str | Path, rev_args: list[str], *, timeout: float = 60.0
) -> dict[str, str] | None:
    """``{patch-id: commit}`` for ``git log -p`` over *rev_args*; None when it cannot be read."""
    try:
        log_result = _git(["log", "-p", "--no-color", "--format=commit %H", *rev_args], cwd,
                          timeout=timeout)
        if log_result.returncode != 0:
            return None
        if not log_result.stdout.strip():
            return {}
        patch_result = subprocess.run(
            ["git", "patch-id", "--stable"],
            cwd=str(cwd),
            input=log_result.stdout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if patch_result.returncode != 0:
        return None
    mapping: dict[str, str] = {}
    for line in patch_result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            mapping[parts[0]] = parts[1]
    return mapping


def _aggregate_patch_id(
    cwd: str | Path, base: str, head: str, *, timeout: float = 60.0
) -> str | None:
    """Patch-id of the combined ``base...head`` diff (what a squash merge would land)."""
    try:
        diff_result = _git(["diff", f"{base}...{head}"], cwd, timeout=timeout)
        if diff_result.returncode != 0 or not diff_result.stdout.strip():
            return None
        patch_result = subprocess.run(
            ["git", "patch-id", "--stable"],
            cwd=str(cwd),
            input=diff_result.stdout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if patch_result.returncode != 0:
        return None
    first = patch_result.stdout.split()
    return first[0] if first else None


def _cache_path(repo_root: str | Path) -> Path:
    return _common_git_dir(repo_root) / _CACHE_NAME


def load_merge_cache(repo_root: str | Path) -> dict[str, str]:
    """Patch-equivalence verdicts memoized on ``base..head`` from an earlier sweep."""
    try:
        document = json.loads(_cache_path(repo_root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    verdicts = document.get("verdicts") if isinstance(document, dict) else None
    if not isinstance(verdicts, dict):
        return {}
    allowed = {Verdict.SQUASHED.value, Verdict.REBASED.value, Verdict.UNPUSHED.value}
    return {key: value for key, value in verdicts.items() if value in allowed}


def save_merge_cache(repo_root: str | Path, verdicts: dict[str, str]) -> None:
    """Atomically persist the newest verdicts; a failure only costs a recomputation."""
    path = _cache_path(repo_root)
    items = list(verdicts.items())[-_CACHE_MAX:]
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(
            json.dumps({"version": 1, "verdicts": dict(items)}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        log.debug("could not persist the worktree merge cache in %s", path, exc_info=True)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


# --------------------------------------------------------------------------- classification


def _identical_upstream_branch(
    repo_root: str | Path, worktree_path: str | Path, head: str, timeout: float
) -> bool:
    """The branch head is exactly what ``origin/<branch>`` holds (redundant but safe to reap)."""
    branch = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], worktree_path, timeout=timeout)
    if not branch or branch == "HEAD":
        return False
    remote = _git_out(["rev-parse", f"refs/remotes/origin/{branch}"], worktree_path,
                      timeout=timeout)
    return bool(remote) and remote == head


def _patch_verdict(
    worktree_path: str | Path,
    base: str,
    head: str,
    *,
    timeout: float,
    max_ahead: int,
    cache: dict[str, str] | None,
) -> tuple[Verdict, tuple[str, ...]]:
    """``squashed`` / ``rebased`` / ``unpushed`` from local patch evidence on a stale-base tree."""
    cache_key = f"{base}..{head}:{max_ahead}"
    if cache is not None and cache_key in cache:
        verdict = Verdict(cache[cache_key])
        return verdict, (f"cached:{verdict.value}",)

    merge_base = _git_out(["merge-base", base, head], worktree_path, timeout=timeout)
    if not merge_base:
        return Verdict.UNPUSHED, ("merge-base-unavailable",)
    upstream = _patch_ids(
        worktree_path,
        ["--max-count", str(_UPSTREAM_PATCH_ID_COMMITS), base, f"^{merge_base}"],
        timeout=timeout,
    )
    local = _patch_ids(worktree_path, [f"{base}..{head}"], timeout=timeout)
    aggregate = _aggregate_patch_id(worktree_path, base, head, timeout=timeout)
    evidence: list[str] = []
    if upstream is not None and local is not None:
        cherry = _git_lines(["cherry", base, head], worktree_path, timeout=timeout)
        if cherry:
            evidence.append(f"cherry:{len([c for c in cherry if c.startswith('-')])}equivalent")
        verdict = Verdict.UNPUSHED
        if aggregate is not None and aggregate in upstream:
            verdict = Verdict.SQUASHED
            evidence.append("patch-id:aggregate")
        elif local and all(patch in upstream for patch in local):
            verdict = Verdict.REBASED
            evidence.append("patch-id:per-commit")
    else:
        verdict = Verdict.UNPUSHED
        evidence.append("patch-id-unavailable")
    if cache is not None:
        cache[cache_key] = verdict.value
    return verdict, tuple(evidence)


def classify_worktree(
    repo_root: str | Path,
    worktree_path: str | Path,
    *,
    base_ref: str | None = None,
    base_hours: float | None = None,
    max_ahead: int | None = None,
    cache: dict[str, str] | None = None,
    now: float | None = None,
) -> TreeVerdict:
    """Read-only classification of one pool tree.  Never mutates the repository."""
    repo = Path(repo_root)
    tree = Path(worktree_path)
    base_hours_value = _BASE_HOURS_DEFAULT if base_hours is None else float(base_hours)
    ahead_limit = _AHEAD_LIMIT_DEFAULT if max_ahead is None else int(max_ahead)
    moment = time.time() if now is None else float(now)
    try:
        mtime = tree.stat().st_mtime
    except OSError:
        mtime = moment
    tier = prune_tier_hours(tree.name, base_hours_value)
    head = _git_out(["rev-parse", "HEAD"], tree)
    branch = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], tree)
    branch_name = branch if branch and branch != "HEAD" else None
    evidence: tuple[str, ...] = ()
    verdict: Verdict
    keep_branch = False
    base = base_ref or resolve_upstream_ref(repo, tree)

    if _worktree_is_dirty(tree, repo):
        verdict = Verdict.DIRTY
        evidence = ("status:dirty",)
    elif head is None or base is None:
        verdict = Verdict.UNPUSHED
        evidence = ("head-or-base-unavailable",)
    else:
        ahead_text = _git_out(["rev-list", "--count", f"{base}..{head}"], tree)
        ancestor = _git(["merge-base", "--is-ancestor", head, base], tree)
        contained = ancestor.returncode == 0
        try:
            ahead = int(ahead_text or "")
        except ValueError:
            ahead = -1
        if contained or ahead == 0:
            verdict = Verdict.PUSHED
            evidence = ("ancestor:head",) if contained else ("rev-list:no-ahead",)
        elif ahead < 0:
            verdict = Verdict.UNPUSHED
            evidence = ("rev-list-unavailable",)
        elif ahead > ahead_limit:
            verdict = Verdict.UNPUSHED
            evidence = (f"ahead:{ahead}>{ahead_limit}",)
        elif _identical_upstream_branch(repo, tree, head, 15.0):
            verdict = Verdict.PUSHED
            keep_branch = True
            evidence = ("remote-head:exact",)
        else:
            local_shas = _git_lines(["rev-list", f"{base}..{head}"], tree) or []
            all_merged = bool(local_shas) and all(
                _git(["merge-base", "--is-ancestor", sha, base], tree).returncode == 0
                for sha in local_shas
            )
            if all_merged:
                verdict = Verdict.PUSHED
                evidence = ("ancestor:all-local",)
            else:
                verdict, evidence = _patch_verdict(
                    tree,
                    base,
                    head,
                    timeout=60.0,
                    max_ahead=ahead_limit,
                    cache=cache,
                )

    if verdict in _REAPABLE:
        lock_state = worktree_lock_is_live(repo, tree)
        if lock_state == LockState.LIVE:
            verdict = Verdict.LIVE
    else:
        try:
            lock_state = (
                LockState.UNLOCKED if _lock_reason(repo, tree) is None
                else worktree_lock_is_live(repo, tree)
            )
        except (OSError, ValueError):
            lock_state = LockState.LIVE

    return TreeVerdict(
        path=str(tree),
        name=tree.name,
        head=head,
        branch=branch_name,
        verdict=verdict,
        lock_state=lock_state,
        age_hours=max(0.0, (moment - mtime) / 3600.0),
        tier_hours=tier,
        base_ref=base,
        keep_branch=keep_branch,
        evidence=evidence,
    )


# --------------------------------------------------------------------------- archiving


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def archive_worktree(
    repo_root: str | Path,
    worktree_path: str | Path,
    verdict: TreeVerdict | None = None,
    *,
    archive_dir: str | Path,
    reason: str = "pool-sweep",
    timeout: float = 120.0,
) -> Path:
    """Record a restorable snapshot before a tree is removed; returns the evidence file.

    The bundle carries the commits reachable from the tree's head and from no other ref, so it
    holds exactly the work a deletion could lose and stays small.  A tree with no unique commits
    produces an empty bundle (git refuses it); the JSON record then documents that the head is
    already reachable elsewhere.  Raises when the directory or the record cannot be written.
    """
    repo = Path(repo_root)
    tree = Path(worktree_path)
    destination = Path(archive_dir)
    destination.mkdir(parents=True, exist_ok=True)
    head = (verdict.head if verdict else None) or _git_out(["rev-parse", "HEAD"], tree)
    branch = (verdict.branch if verdict else None) or _git_out(
        ["rev-parse", "--abbrev-ref", "HEAD"], tree
    )
    branch = branch if branch and branch != "HEAD" else None
    stem = f"{tree.name}-{(head or 'unknown')[:12]}-{_utc_stamp()}"
    bundle_path = destination / f"{stem}.bundle"
    bundle_error: str | None = None
    bundle_written: str | None = None
    if head:
        refs = _git_lines(["for-each-ref", "--format=%(refname)"], repo) or []
        branch_ref = f"refs/heads/{branch}" if branch else None
        excluded = [ref for ref in refs if ref != branch_ref]
        # A bundle head must be a ref, not a raw sha: ``git bundle`` selects no commits for a sha.
        head_arg = branch_ref or "HEAD"
        args = ["bundle", "create", str(bundle_path), head_arg, *(f"^{ref}" for ref in excluded)]
        try:
            result = _git(args, repo, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            bundle_error = f"bundle spawn failed: {exc}"
        else:
            if result.returncode == 0 and bundle_path.is_file() and bundle_path.stat().st_size:
                bundle_written = str(bundle_path)
            else:
                bundle_error = (result.stderr or result.stdout).strip()[-300:] or "empty bundle"
                with contextlib.suppress(FileNotFoundError):
                    bundle_path.unlink()
    else:
        bundle_error = "no head to archive"
    record = {
        "version": 1,
        "name": tree.name,
        "path": str(tree.resolve(strict=False)),
        "head": head,
        "branch": branch,
        "verdict": verdict.verdict.value if verdict else None,
        "lock_state": verdict.lock_state.value if verdict else None,
        "evidence": list(verdict.evidence) if verdict else [],
        "reason": reason,
        "created_at": datetime.now(UTC).isoformat(),
        "bundle": bundle_written,
        "bundle_error": None if bundle_written else bundle_error,
    }
    evidence_path = destination / f"{stem}.json"
    tmp = evidence_path.with_name(f"{evidence_path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, evidence_path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return evidence_path


# --------------------------------------------------------------------------- sweep


def _listed_worktrees(repo_root: str | Path) -> dict[str, str]:
    """``{normalized path: path}`` from ``git worktree list --porcelain``; empty when unreadable."""
    output = _git_out(["worktree", "list", "--porcelain"], repo_root, timeout=30.0)
    if output is None:
        return {}
    listed: dict[str, str] = {}
    for line in output.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip()
            if path:
                listed[_norm(path)] = path
    return listed


def _unsafe_pool(pool: Path, repo: Path) -> str | None:
    """Why *pool* must not be swept at all, or None."""
    if pool == Path(pool.anchor):
        return "pool is a filesystem root"
    try:
        if pool == Path.home().resolve():
            return "pool is the user home"
    except OSError:
        return "pool cannot be resolved"
    try:
        if repo == pool or repo.is_relative_to(pool):
            return "pool contains the main checkout"
    except OSError:
        return "pool cannot be resolved"
    return None


def _aged_candidates(
    pool: Path, listed: dict[str, str], *, base_hours: float, now: float
) -> list[tuple[Path, float, float]]:
    """Phase 1: stat-only age filter -> ``[(entry, mtime, tier_hours)]``."""
    try:
        entries = sorted(pool.iterdir())
    except OSError:
        return []
    candidates: list[tuple[Path, float, float]] = []
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if _norm(entry) not in listed:
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        tier = prune_tier_hours(entry.name, base_hours)
        if mtime > now - tier * 3600:
            continue
        candidates.append((entry, mtime, tier))
    return candidates


def sweep_pool(
    repo_root: str | Path,
    pool_dir: str | Path | None = None,
    *,
    base_hours: float | None = None,
    now: float | None = None,
    dry_run: bool | None = None,
    archive: bool | None = None,
    archive_dir: str | Path | None = None,
    max_workers: int | None = None,
    max_ahead: int | None = None,
) -> SweepResult:
    """Classify and (unless *dry_run*) reclaim provably redundant worktrees in *pool_dir*.

    ``dry_run``, ``archive`` and the tier/worker bounds default to the ``worktree.prune.*`` keys.
    Only entries that both live in the pool and are registered worktrees of *repo_root* are
    touched; a tree is removed only when its verdict is merged-shaped and its lock is not live.
    """
    repo = Path(repo_root).expanduser().resolve()
    pool = (
        Path(pool_dir).expanduser().resolve()
        if pool_dir is not None
        else default_pool_dir(repo)
    )
    base = (
        _config_float("worktree.prune.base_hours", _BASE_HOURS_DEFAULT)
        if base_hours is None
        else float(base_hours)
    )
    moment = time.time() if now is None else float(now)
    planning_only = (
        _config_bool("worktree.prune.dry_run", True) if dry_run is None else bool(dry_run)
    )
    archive_enabled = _config_bool("worktree.prune.archive", True) if archive is None else bool(
        archive
    )
    workers = (
        _config_int("worktree.prune.workers", _WORKERS_DEFAULT)
        if max_workers is None
        else int(max_workers)
    )
    ahead_limit = (
        _config_int("worktree.prune.max_ahead_commits", _AHEAD_LIMIT_DEFAULT)
        if max_ahead is None
        else int(max_ahead)
    )
    destination = (
        Path(archive_dir).expanduser()
        if archive_dir is not None
        else (pool.parent / "atlas-worktree-archive")
    )

    if not pool.is_dir():
        return SweepResult(
            repo_root=str(repo),
            pool_dir=str(pool),
            dry_run=planning_only,
            skipped_reason="pool directory does not exist",
        )
    unsafe = _unsafe_pool(pool, repo)
    if unsafe is not None:
        return SweepResult(
            repo_root=str(repo),
            pool_dir=str(pool),
            dry_run=planning_only,
            skipped_reason=unsafe,
        )
    listed = _listed_worktrees(repo)
    if not listed:
        return SweepResult(
            repo_root=str(repo),
            pool_dir=str(pool),
            dry_run=planning_only,
            skipped_reason="git worktree list is unavailable",
        )
    repo_key = _norm(repo)
    listed.pop(repo_key, None)
    aged = [item for item in _aged_candidates(pool, listed, base_hours=base, now=moment)
            if _norm(item[0]) != repo_key]
    cache = load_merge_cache(repo)
    cache_before = dict(cache)

    def classify(item: tuple[Path, float, float]) -> TreeVerdict:
        entry, mtime, tier = item
        try:
            verdict = classify_worktree(
                repo,
                entry,
                base_hours=base,
                max_ahead=ahead_limit,
                cache=cache,
                now=moment,
            )
        except Exception:  # noqa: BLE001 - one unreadable tree must not abort the sweep
            log.warning("worktree classification failed for %s", entry, exc_info=True)
            verdict = TreeVerdict(
                path=str(entry),
                name=entry.name,
                head=None,
                branch=None,
                verdict=Verdict.UNPUSHED,
                lock_state=LockState.LIVE,
                age_hours=max(0.0, (moment - mtime) / 3600.0),
                tier_hours=tier,
                evidence=("classification-error",),
            )
        return verdict

    worker_count = max(1, min(workers, len(aged) or 1))
    if worker_count > 1:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="atlas-wt-prune"
        ) as pool_executor:
            verdicts = list(pool_executor.map(classify, aged))
    else:
        verdicts = [classify(item) for item in aged]
    if cache != cache_before:
        save_merge_cache(repo, cache)

    planned = tuple(item.path for item in verdicts if item.reapable)
    preserved = tuple(item for item in verdicts if not item.reapable)
    if planning_only:
        return SweepResult(
            repo_root=str(repo),
            pool_dir=str(pool),
            dry_run=True,
            examined=len(aged),
            candidates=tuple(verdicts),
            preserved=preserved,
            planned=planned,
        )

    removed: list[str] = []
    archived: list[str] = []
    errors: list[str] = []
    for item in verdicts:
        if not item.reapable:
            continue
        if archive_enabled:
            try:
                archived.append(str(archive_worktree(repo, item.path, item,
                                                     archive_dir=destination)))
            except (OSError, ValueError) as exc:
                errors.append(f"archive failed for {item.path}: {exc}")
                continue
        if item.lock_state == LockState.DEAD:
            unlock = _git(["worktree", "unlock", item.path], repo, timeout=30.0)
            if unlock.returncode != 0:
                errors.append(f"unlock failed for {item.path}: {unlock.stderr.strip()[-200:]}")
                continue
        removal = _git(["worktree", "remove", item.path], repo, timeout=120.0)
        if removal.returncode != 0:
            errors.append(f"remove failed for {item.path}: {removal.stderr.strip()[-200:]}")
            continue
        if Path(item.path).exists():
            errors.append(f"git reported success but {item.path} still exists")
            continue
        removed.append(item.path)

    return SweepResult(
        repo_root=str(repo),
        pool_dir=str(pool),
        dry_run=False,
        examined=len(aged),
        candidates=tuple(verdicts),
        preserved=preserved,
        planned=planned,
        removed=tuple(removed),
        archived=tuple(archived),
        errors=tuple(errors),
    )
