"""Recover a git checkout from an interrupted operation, before the damage becomes permanent.

A killed ``git fetch`` strands ``shallow.lock`` (every later fetch fails with "File exists"), a
killed ``git gc``/``repack`` strands ``tmp_pack_*`` files nothing removes, a killed commit-graph
writer strands an object-store lock that stops the graph refreshing forever, and a killed
``git fetch --depth 1`` can leave a commit whose parent was never received while its shallow
boundary was pruned away — a repository no later walk, fetch or ``gc`` can repair on its own.

The rules here are deliberately blunt:

* nothing younger than the age floor is touched, and the floor can only be raised: a live writer's
  lock ages like an abandoned one, so age alone never proves abandonment;
* if a git process *may* be running the whole sweep is skipped.  The probe is real (``ps`` on
  POSIX, ``tasklist`` on Windows) and fails closed: a probe that cannot answer counts as running;
* a shallow boundary is appended only after ``rev-list --missing=print`` proves that a *parent
  commit* of a reachable tip really is absent, and every write is followed by a walk that must
  still succeed — otherwise the original file is restored byte for byte;
* the commit-graph refresh is bounded by a per-clone slot (``.git/atlas-maintenance.json``) and a
  wall-clock budget, and a timeout kills the whole process tree so a forked ``pack-objects`` cannot
  outlive the pass that started it.

All functions are safe to call unattended: they return what they did and never raise for a single
unreadable entry.
"""

from __future__ import annotations

import contextlib
import csv
import json
import logging
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "GIT_LOCK_NAMES",
    "OBJECT_STORE_LOCK_NAMES",
    "STALE_LOCK_MIN_AGE_SECONDS",
    "CommitGraphResult",
    "clear_stale_git_locks",
    "clear_stale_tmp_packs",
    "git_process_running",
    "heal_shallow_history",
    "prune_stale_shallow_grafts",
    "refresh_commit_graph",
    "repair_broken_shallow_boundaries",
]

log = logging.getLogger(__name__)

STALE_LOCK_MIN_AGE_SECONDS = 10 * 60.0
STALE_TMP_PACK_MIN_AGE_SECONDS = STALE_LOCK_MIN_AGE_SECONDS
GIT_LOCK_NAMES = ("shallow.lock", "index.lock", "HEAD.lock", "MERGE_HEAD.lock")
OBJECT_STORE_LOCK_NAMES = (
    "objects/info/commit-graph.lock",
    "objects/info/commit-graphs/commit-graph-chain.lock",
    "objects/pack/multi-pack-index.lock",
    "objects/pack/multi-pack-index.d/multi-pack-index-chain.lock",
)
TMP_PACK_PREFIXES = ("tmp_pack_", "tmp_idx_", "tmp_rev_", "tmp_mtimes_", ".tmp-")
TMP_GRAPH_PREFIX = "tmp_graph_"

_MAINTENANCE_STATE = "atlas-maintenance.json"
_MAINTENANCE_LOCK = "atlas-maintenance.lock"
_COMMIT_GRAPH_SLOT_HOURS = 6.0
_COMMIT_GRAPH_BUDGET_SECONDS = 600.0
_KILL_GRACE_SECONDS = 5.0
_SHALLOW_REPAIR_CANDIDATES = 50

ProcessLister = Callable[[], Sequence[str]]


# --------------------------------------------------------------------------- configuration


def _config_float(key: str, default: float) -> float:
    try:
        from atlas.config import get_config

        value = get_config().get(key, default)
        return float(value)
    except Exception:  # noqa: BLE001 - configuration must never abort maintenance
        return default


# --------------------------------------------------------------------------- process probe


def _default_process_lister() -> list[str]:
    """One command line (POSIX) or image name (Windows) per running process.

    Raises when the platform probe fails; callers treat that as "git may be running".
    """
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            raise OSError(f"tasklist exited {result.returncode}")
        names: list[str] = []
        for row in csv.reader(result.stdout.splitlines()):
            if row and row[0].strip():
                names.append(row[0].strip())
        return names
    result = subprocess.run(
        ["ps", "-A", "-o", "pid=,args="],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise OSError(f"ps exited {result.returncode}")
    commands: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            commands.append(parts[1])
    return commands


def _is_git_command(command: str) -> bool:
    """Whether a command line/image name is git or one of the dashed helpers it launches."""
    text = command.strip()
    if not text:
        return False
    executable = Path(text.split()[0].replace("\\", "/")).name.lower()
    if executable in ("git", "git.exe"):
        return True
    return executable.startswith("git-")


def git_process_running(process_lister: ProcessLister | None = None) -> bool:
    """Whether any git process may be running; an unanswerable probe counts as running."""
    lister = process_lister or _default_process_lister
    try:
        commands = lister()
    except (OSError, subprocess.SubprocessError):
        log.debug("git process probe failed; treating git as running", exc_info=True)
        return True
    except Exception:  # noqa: BLE001 - an injected lister is untrusted; fail closed
        return True
    return any(_is_git_command(command) for command in commands)


# --------------------------------------------------------------------------- git plumbing


def _git_env() -> dict[str, str]:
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
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "LC_ALL": "C"})
    return env


def _git(
    args: list[str],
    cwd: str | Path,
    *,
    timeout: float = 60.0,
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


def _git_out(args: list[str], cwd: str | Path, *, timeout: float = 60.0) -> str | None:
    try:
        result = _git(args, cwd, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _git_lines(args: list[str], cwd: str | Path, *, timeout: float = 60.0) -> list[str] | None:
    output = _git_out(args, cwd, timeout=timeout)
    if output is None:
        return None
    return [line.strip() for line in output.splitlines() if line.strip()]


def _git_dirs(repo_root: str | Path) -> tuple[Path, Path]:
    """``(git_dir, common_dir)`` for a checkout or linked worktree; raises when not a repository."""
    git = Path(repo_root) / ".git"
    if git.is_dir():
        return git, git
    if git.is_file():
        text = git.read_text(encoding="utf-8-sig", errors="replace").strip()
        if not text.startswith("gitdir:"):
            raise ValueError(f"{git} is not a gitdir pointer")
        git_dir = (Path(repo_root) / text[len("gitdir:") :].strip()).resolve()
        commondir = git_dir / "commondir"
        if commondir.is_file():
            return git_dir, (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        return git_dir, git_dir
    raise ValueError(f"{repo_root} is not a git checkout")


# --------------------------------------------------------------------------- locks


def _age_floor(min_age_seconds: float) -> float:
    """The configured floor, never below ten minutes."""
    configured = _config_float(
        "worktree.git.lock_min_age_floor_seconds", STALE_LOCK_MIN_AGE_SECONDS
    )
    return max(float(min_age_seconds), configured, STALE_LOCK_MIN_AGE_SECONDS)


def _unlink_stale(path: Path, cutoff: float) -> bool:
    """Remove *path* when it is an old regular file; False when it is young, gone or unremovable."""
    try:
        stat_result = path.stat()
        if not path.is_file() or stat_result.st_mtime >= cutoff:
            return False
    except OSError:
        return False
    if os.name == "nt":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o666)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.warning("could not remove %s: %s", path, exc)
        return False
    return True


def _sweep_candidates(
    candidates: Sequence[Path], cutoff: float
) -> tuple[str, ...]:
    removed: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        if _unlink_stale(path, cutoff):
            log.info("removed stale git debris %s", path)
            removed.append(str(path))
    return tuple(removed)


def clear_stale_git_locks(
    repo_root: str | Path,
    min_age_seconds: float = STALE_LOCK_MIN_AGE_SECONDS,
    *,
    process_lister: ProcessLister | None = None,
) -> tuple[str, ...]:
    """Remove abandoned ``.git`` lock files older than the floor; returns the removed paths.

    Covers ``shallow.lock``/``index.lock``/``HEAD.lock``/``MERGE_HEAD.lock`` and the four
    object-store locks.  Any live git process skips the whole sweep, and an unreadable probe counts
    as live, so a lock held by a running writer is never taken away.
    """
    if git_process_running(process_lister):
        return ()
    try:
        git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError) as exc:
        log.debug("cannot resolve the git directory of %s: %s", repo_root, exc)
        return ()
    cutoff = time.time() - _age_floor(min_age_seconds)
    candidates = [git_dir / name for name in GIT_LOCK_NAMES]
    candidates += [common_dir / name for name in OBJECT_STORE_LOCK_NAMES]
    if common_dir != git_dir:
        candidates.append(common_dir / "shallow.lock")
    return _sweep_candidates(candidates, cutoff)


def clear_stale_tmp_packs(
    repo_root: str | Path,
    min_age_seconds: float = STALE_TMP_PACK_MIN_AGE_SECONDS,
    *,
    process_lister: ProcessLister | None = None,
) -> tuple[str, ...]:
    """Remove aborted ``tmp_pack_*`` transfers and killed ``tmp_graph_*`` commit-graph writes."""
    if git_process_running(process_lister):
        return ()
    try:
        _git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError) as exc:
        log.debug("cannot resolve the git directory of %s: %s", repo_root, exc)
        return ()
    pack_dir = common_dir / "objects" / "pack"
    graph_dir = common_dir / "objects" / "info" / "commit-graphs"
    cutoff = time.time() - _age_floor(min_age_seconds)
    candidates: list[Path] = []
    for directory, prefixes in ((pack_dir, TMP_PACK_PREFIXES), (graph_dir, (TMP_GRAPH_PREFIX,))):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        candidates.extend(
            entry for entry in entries if entry.name.startswith(prefixes)
        )
    return _sweep_candidates(candidates, cutoff)


# --------------------------------------------------------------------------- shallow history


def _shallow_path(common_dir: Path) -> Path | None:
    path = common_dir / "shallow"
    return path if path.is_file() else None


def _write_bytes_atomic(path: Path, content: bytes) -> None:
    tmp = path.with_name(f"{path.name}.atlas-{os.getpid()}")
    try:
        tmp.write_bytes(content)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _missing_parent_commits(worktree: str | Path, sha: str) -> set[str]:
    """Parents of a commit in *sha*'s walk that ``rev-list`` reports as absent.

    ``--missing=print`` marks absent objects with a leading ``?``; a marked object that appears in
    a commit line's parent list is a genuinely missing parent commit, which is the only evidence
    that justifies re-appending a shallow boundary.
    """
    try:
        result = _git(
            ["rev-list", "--parents", "--missing=print", sha], worktree, timeout=120.0
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if result.returncode != 0:
        return set()
    missing: set[str] = set()
    parents: set[str] = set()
    for line in result.stdout.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0].startswith("?"):
            missing.add(tokens[0][1:])
        else:
            parents.update(tokens[1:])
    return missing & parents


def repair_broken_shallow_boundaries(
    repo_root: str | Path, *, process_lister: ProcessLister | None = None
) -> int:
    """Re-append shallow boundaries for reachable tips whose parent commit was never received.

    Returns the number of boundaries appended.  The candidate must be reachable from a ref (HEAD
    or any ref tip), its commit object must exist, and ``rev-list --missing=print`` must show the
    absent object in a parent position.  The file is restored if walking still fails afterwards.
    """
    if git_process_running(process_lister):
        return 0
    try:
        _git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError):
        return 0
    shallow = _shallow_path(common_dir)
    if shallow is None:
        return 0
    probe = _git(["rev-list", "--count", "--all"], repo_root, timeout=120.0)
    if probe.returncode == 0:
        return 0
    try:
        original = shallow.read_bytes()
    except OSError:
        return 0
    existing = {line for line in original.decode("utf-8-sig", "replace").splitlines() if line}
    candidates: list[str] = []
    head = _git_out(["rev-parse", "HEAD"], repo_root, timeout=30.0)
    if head:
        candidates.append(head)
    tips = _git_lines(["for-each-ref", "--format=%(objectname)"], repo_root, timeout=60.0) or []
    for tip in tips:
        if tip not in candidates:
            candidates.append(tip)
    repaired: set[str] = set()
    for sha in candidates[:_SHALLOW_REPAIR_CANDIDATES]:
        if sha in existing:
            continue
        if _git(["cat-file", "-e", f"{sha}^{{commit}}"], repo_root, timeout=30.0).returncode != 0:
            continue
        if _missing_parent_commits(repo_root, sha):
            repaired.add(sha)
    if not repaired:
        return 0
    content = "\n".join(sorted(existing | repaired)) + "\n"
    try:
        _write_bytes_atomic(shallow, content.encode("utf-8"))
    except OSError as exc:
        log.warning("could not append shallow boundaries in %s: %s", repo_root, exc)
        return 0
    check = _git(["rev-list", "--count", "--all"], repo_root, timeout=120.0)
    if check.returncode != 0:
        with contextlib.suppress(OSError):
            _write_bytes_atomic(shallow, original)
        log.warning("shallow repair in %s did not restore the walk; reverted", repo_root)
        return 0
    log.info("restored %d shallow boundary(ies) in %s", len(repaired), repo_root)
    return len(repaired)


def prune_stale_shallow_grafts(
    repo_root: str | Path, *, process_lister: ProcessLister | None = None
) -> int:
    """Drop ``.git/shallow`` lines that no live ref tip still names.

    Every ``git fetch --depth 1`` appends a graft and never removes the previous one, and a stale
    graft breaks ``merge-base`` walks.  Only lines naming a current ref tip (HEAD, FETCH_HEAD or
    ``for-each-ref``) are kept; the original file is restored if any walk then fails.
    """
    if git_process_running(process_lister):
        return 0
    try:
        _git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError):
        return 0
    shallow = _shallow_path(common_dir)
    if shallow is None:
        return 0
    try:
        original = shallow.read_bytes()
    except OSError:
        return 0
    lines = [line for line in original.decode("utf-8-sig", "replace").splitlines() if line]
    if not lines:
        return 0
    tips: set[str] = set()
    head = _git_out(["rev-parse", "HEAD"], repo_root, timeout=30.0)
    if head:
        tips.add(head)
    fetch_head = _git_out(["rev-parse", "--verify", "--quiet", "FETCH_HEAD"], repo_root,
                          timeout=30.0)
    if fetch_head:
        tips.add(fetch_head)
    ref_tips = _git_lines(["for-each-ref", "--format=%(objectname)"], repo_root, timeout=60.0)
    tips.update(ref_tips or [])
    keep = {line for line in lines if line in tips}
    if len(keep) == len(lines):
        return 0
    content = "\n".join(sorted(keep)) + "\n" if keep else ""
    try:
        _write_bytes_atomic(shallow, content.encode("utf-8"))
    except OSError as exc:
        log.warning("could not prune shallow grafts in %s: %s", repo_root, exc)
        return 0
    for args in (["rev-list", "--count", "HEAD"], ["rev-list", "--count", "--all"]):
        if _git(args, repo_root, timeout=120.0).returncode != 0:
            with contextlib.suppress(OSError):
                _write_bytes_atomic(shallow, original)
            log.warning("shallow graft prune in %s broke a walk; reverted", repo_root)
            return 0
    log.info("pruned %d stale shallow graft(s) in %s", len(lines) - len(keep), repo_root)
    return len(lines) - len(keep)


def heal_shallow_history(
    repo_root: str | Path, branch: str | None = None, *, timeout: float = 900.0
) -> bool:
    """Unshallow a depth-limited checkout so ancestry verdicts stop misreading old trees.

    Returns True when the fetch removed the shallow boundary, False when the checkout was already
    complete or has no remote.  Raises when the fetch fails.
    """
    try:
        _git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError):
        return False
    if _shallow_path(common_dir) is None:
        return False
    remotes = _git_lines(["remote"], repo_root, timeout=30.0) or []
    if not remotes:
        return False
    remote = "origin" if "origin" in remotes else remotes[0]
    attempts: list[list[str]] = []
    refspec = [f"refs/heads/{branch}"] if branch else []
    for extra in (["--filter=blob:none"], []):
        attempts.append(["fetch", remote, "--unshallow", *extra, *refspec])
    last_error = ""
    for args in attempts:
        try:
            result = _git(args, repo_root, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
            continue
        if result.returncode == 0:
            return _shallow_path(common_dir) is None
        last_error = result.stderr.strip()[-300:]
    raise RuntimeError(f"could not unshallow {repo_root}: {last_error}")


# --------------------------------------------------------------------------- commit-graph


@dataclass(frozen=True)
class CommitGraphResult:
    """Outcome of one :func:`refresh_commit_graph` call."""

    ran: bool
    reason: str
    git_dir: str
    seconds: float = 0.0
    graph_on_disk: bool = False


@contextmanager
def _maintenance_lock(lock_path: Path, timeout: float = 5.0) -> Iterator[bool]:
    """Exclusive lock for the maintenance state; yields False when it cannot be taken."""
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    log.debug("maintenance lock %s is busy: %s", lock_path, exc)
                    break
                time.sleep(0.01)
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_state(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _write_state(path: Path, state: dict) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("could not persist maintenance state in %s", path, exc_info=True)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def _graph_on_disk(git_dir: Path) -> bool:
    info = git_dir / "objects" / "info"
    try:
        layers = (info / "commit-graphs" / "commit-graph-chain").read_text(
            encoding="utf-8", errors="replace"
        ).split()
    except OSError:
        return (info / "commit-graph").is_file()
    return bool(layers) and all(
        (info / "commit-graphs" / f"graph-{layer}.graph").is_file() for layer in layers
    )


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """End *proc* and every descendant it forked (a repack forks ``pack-objects``)."""
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=30,
                check=False,
            )
    else:
        with contextlib.suppress(OSError, ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    try:
        proc.wait(timeout=_KILL_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name != "nt":
        with contextlib.suppress(OSError, ProcessLookupError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.kill()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.wait(timeout=_KILL_GRACE_SECONDS)


def _run_bounded(
    args: list[str], cwd: str | Path, timeout: float, env: dict[str, str] | None = None
) -> tuple[int | None, str]:
    """Run git with a hard wall-clock bound; returns ``(exit code or None on timeout, stderr)``."""
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env or _git_env(),
        **kwargs,
    )
    try:
        _stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        _stdout, stderr = proc.communicate()
        return None, stderr.decode("utf-8", "replace") if stderr else "timed out"
    return proc.returncode, stderr.decode("utf-8", "replace") if stderr else ""


def refresh_commit_graph(
    repo_root: str | Path,
    *,
    slot_hours: float | None = None,
    budget_seconds: float | None = None,
    now: float | None = None,
) -> CommitGraphResult:
    """Write a split commit-graph at most once per slot; never blocks on a running writer.

    The slot is claimed under a file lock before git starts, so concurrent launches of the same
    clone yield exactly one writer.  ``--no-changed-paths`` keeps the write off tree objects (a
    partial clone would otherwise lazy-fetch them), and the budget kills the whole process tree.
    """
    try:
        _git_dir, common_dir = _git_dirs(repo_root)
    except (OSError, ValueError) as exc:
        return CommitGraphResult(False, f"not a git checkout: {exc}", "")
    if not (common_dir / "objects").is_dir():
        return CommitGraphResult(False, "no object store", str(common_dir))
    slot = (
        _config_float("worktree.git.commit_graph_slot_hours", _COMMIT_GRAPH_SLOT_HOURS)
        if slot_hours is None
        else float(slot_hours)
    )
    budget = (
        _config_float("worktree.git.commit_graph_budget_seconds", _COMMIT_GRAPH_BUDGET_SECONDS)
        if budget_seconds is None
        else float(budget_seconds)
    )
    moment = time.time() if now is None else float(now)
    state_path = common_dir / _MAINTENANCE_STATE
    with _maintenance_lock(common_dir / _MAINTENANCE_LOCK) as acquired:
        if not acquired:
            return CommitGraphResult(False, "maintenance slot busy", str(common_dir))
        state = _read_state(state_path)
        section = state.get("commit_graph")
        last_run = section.get("last_run") if isinstance(section, dict) else None
        try:
            last = float(last_run) if last_run is not None else None
        except (TypeError, ValueError):
            last = None
        if last is not None and moment - last < slot * 3600:
            return CommitGraphResult(
                False, "slot_wait", str(common_dir), graph_on_disk=_graph_on_disk(common_dir)
            )
        state["commit_graph"] = {
            "last_run": moment,
            "pid": os.getpid(),
            "started_at": moment,
        }
        _write_state(state_path, state)
    started = time.monotonic()
    code, stderr = _run_bounded(
        ["commit-graph", "write", "--reachable", "--split", "--no-changed-paths"],
        repo_root,
        budget,
        env={**_git_env(), "GIT_NO_LAZY_FETCH": "1"},
    )
    elapsed = time.monotonic() - started
    with _maintenance_lock(common_dir / _MAINTENANCE_LOCK) as acquired:
        if acquired:
            state = _read_state(state_path)
            section = state.get("commit_graph")
            if isinstance(section, dict):
                section["finished_at"] = time.time()
                section["exit_code"] = code
                section["seconds"] = elapsed
                if code != 0:
                    section["error"] = stderr.strip()[-300:]
                state["commit_graph"] = section
                _write_state(state_path, state)
    graph = _graph_on_disk(common_dir)
    if code is None:
        return CommitGraphResult(True, "timeout", str(common_dir), elapsed, graph)
    if code != 0:
        return CommitGraphResult(True, "write_failed", str(common_dir), elapsed, graph)
    return CommitGraphResult(
        True, "written" if graph else "written_no_graph", str(common_dir), elapsed, graph
    )
