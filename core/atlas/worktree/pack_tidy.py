"""Bounded, resumable cleanup of a partial clone's promisor packfiles.

A partial clone downloads objects the moment git needs them, without telling the server what it
already has, so the same trees (and, for history downloads, commits) arrive again and again — each
download its own packfile that nothing removes.  A whole ``git gc`` over that is all-or-nothing:
on a large checkout it runs for tens of minutes, and a run that is killed leaves every byte in
place.  This module instead spends a bounded budget per pass and keeps every unit of work it
finishes:

1. erase a promisor pack only after proving, against the local pack indexes alone, that **every
   object it holds is also in another promisor pack**.  Nothing is lost and nothing depends on the
   remote still serving the object;
2. while more promisor packs than ``target_packs`` remain, merge the smallest ones with
   ``git pack-objects --stdin-packs``; the merged pack holds each object exactly once.

The v2 ``.idx`` files are parsed in place through ``mmap`` (read-only, no git child).  A ``.keep``
pack is never touched, a pack younger than ``min_pack_age_seconds`` may belong to a fetch still in
flight, and a multi-pack-index is dropped before any pack goes so no crash can leave it naming a
deleted pack.  ``.git/atlas-pack-tidy.json`` remembers packs already proven to hold an object no
other pack has, and the merge batch size after a timeout halved it, so no pass repeats work an
earlier pass finished.
"""

from __future__ import annotations

import contextlib
import json
import logging
import mmap
import os
import shutil
import struct
import subprocess
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "PACK_COUNT_TARGET",
    "TIDY_BUDGET_SECONDS",
    "PackTidyResult",
    "tidy_packs",
]

log = logging.getLogger(__name__)

TIDY_BUDGET_SECONDS = 60.0
PACK_COUNT_TARGET = 8
MIN_PACK_AGE_SECONDS = 60.0 * 60.0
MERGE_BATCH_BYTES = 256 * 1024 * 1024

_STATE_FILE = "atlas-pack-tidy.json"
_LOCK_FILE = "atlas-pack-tidy.lock"
_STAGING_DIR = "atlas-pack-tidy-staging"
_STATE_VERSION = 2
_PACK_SUFFIXES = (".pack", ".idx", ".rev", ".bitmap", ".mtimes", ".promisor", ".keep")
_IDX_V2_MAGIC = b"\xfftOc\x00\x00\x00\x02"
_FANOUT_BYTES = 8
_NAMES_OFFSET = _FANOUT_BYTES + 256 * 4


@dataclass(frozen=True)
class PackTidyResult:
    """Outcome of one :func:`tidy_packs` pass."""

    partial_clone: bool = False
    skipped_reason: str | None = None
    erased: int = 0
    freed_bytes: int = 0
    merged: int = 0
    packs_left: int = 0
    out_of_time: bool = False
    kept_unique: tuple[str, ...] = ()


class _Index:
    """A read-only version-2 SHA-1 pack index, searched in place."""

    def __init__(self, path: Path) -> None:
        with open(path, "rb") as handle:
            self._map = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        if self._map[:8] != _IDX_V2_MAGIC:
            self._map.close()
            raise ValueError(f"{path.name}: not a version-2 SHA-1 pack index")
        self.count = struct.unpack_from(">I", self._map, _FANOUT_BYTES + 255 * 4)[0]

    def oids(self) -> Iterator[bytes]:
        for index in range(self.count):
            offset = _NAMES_OFFSET + index * 20
            yield self._map[offset : offset + 20]

    def __contains__(self, oid: bytes) -> bool:
        lo = (
            struct.unpack_from(">I", self._map, _FANOUT_BYTES + (oid[0] - 1) * 4)[0]
            if oid[0]
            else 0
        )
        hi = struct.unpack_from(">I", self._map, _FANOUT_BYTES + oid[0] * 4)[0]
        while lo < hi:
            middle = (lo + hi) // 2
            offset = _NAMES_OFFSET + middle * 20
            name = self._map[offset : offset + 20]
            if name == oid:
                return True
            if name < oid:
                lo = middle + 1
            else:
                hi = middle
        return False

    def close(self) -> None:
        self._map.close()


# --------------------------------------------------------------------------- configuration


def _config_float(key: str, default: float) -> float:
    try:
        from atlas.config import get_config

        return float(get_config().get(key, default))
    except Exception:  # noqa: BLE001 - configuration must never abort a tidy pass
        return default


def _config_int(key: str, default: int) -> int:
    try:
        from atlas.config import get_config

        return int(get_config().get(key, default))
    except Exception:  # noqa: BLE001 - configuration must never abort a tidy pass
        return default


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
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
            "GIT_NO_LAZY_FETCH": "1",
            "LC_ALL": "C",
        }
    )
    return env


def _git(
    args: list[str],
    cwd: str | Path,
    *,
    timeout: float = 120.0,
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


def _common_git_dir(repo_root: str | Path) -> Path:
    git = Path(repo_root) / ".git"
    if git.is_dir():
        return git
    if git.is_file():
        text = git.read_text(encoding="utf-8-sig", errors="replace").strip()
        if not text.startswith("gitdir:"):
            raise ValueError(f"{git} is not a gitdir pointer")
        git_dir = (Path(repo_root) / text[len("gitdir:") :].strip()).resolve()
        commondir = git_dir / "commondir"
        if commondir.is_file():
            return (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        return git_dir
    raise ValueError(f"{repo_root} is not a git checkout")


# --------------------------------------------------------------------------- pack helpers


def _promisor_packs(pack_dir: Path) -> list[Path]:
    return [
        pack
        for pack in pack_dir.glob("pack-*.pack")
        if pack.with_suffix(".promisor").exists() and pack.with_suffix(".idx").exists()
    ]


def _pinned(pack: Path) -> bool:
    """Whether a ``.keep`` file pins the pack (git refuses to remove those, and so do we)."""
    return pack.with_suffix(".keep").exists()


def _unlink(part: Path) -> None:
    if os.name == "nt":
        with contextlib.suppress(OSError):
            os.chmod(part, 0o666)
    part.unlink()


def _drop_multi_pack_index(pack_dir: Path) -> None:
    """Remove the indexes that name packs before any pack disappears; git rebuilds them."""
    with contextlib.suppress(FileNotFoundError):
        (pack_dir / "multi-pack-index").unlink()
    layers = pack_dir / "multi-pack-index.d"
    with contextlib.suppress(FileNotFoundError):
        (layers / "multi-pack-index-chain").unlink()
    if layers.is_dir():
        for layer in layers.glob("*"):
            with contextlib.suppress(OSError):
                _unlink(layer)
        with contextlib.suppress(OSError):
            layers.rmdir()


def _remove_pack(pack: Path) -> int:
    """Delete one pack payload first, then its metadata; returns the freed bytes."""
    _drop_multi_pack_index(pack.parent)
    freed = 0
    for suffix in _PACK_SUFFIXES:
        part = pack.with_suffix(suffix)
        try:
            size = part.stat().st_size
            _unlink(part)
        except FileNotFoundError:
            continue
        freed += size
    return freed


def _sweep_remnants(pack_dir: Path, cutoff: float) -> None:
    """Finish deletions an earlier pass could not complete (payload already gone, metadata left)."""
    for part in pack_dir.glob("pack-*.*"):
        try:
            if (
                part.suffix in _PACK_SUFFIXES[1:]
                and not part.with_suffix(".pack").exists()
                and part.stat().st_mtime < cutoff
            ):
                _remove_pack(part)
        except OSError:
            log.debug("pack remnant %s is still in use", part.name, exc_info=True)


def _load_state(pack_dir: Path) -> dict:
    path = pack_dir.parent.parent / _STATE_FILE
    default_batch = _config_int("worktree.pack_tidy.merge_batch_bytes", MERGE_BATCH_BYTES)
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        if document.get("v") != _STATE_VERSION:
            raise ValueError("state from another version")
        kept = {str(name) for name in document.get("kept", [])}
        seen = {str(name) for name in document.get("seen", [])}
        merge_bytes = int(document.get("merge_bytes", default_batch))
    except (OSError, ValueError, TypeError, AttributeError):
        kept, seen, merge_bytes = set(), set(), default_batch
    live = {pack.stem for pack in pack_dir.glob("pack-*.pack")}
    if live - seen:
        kept = set()  # a pack this pass has never seen may hold the other copy
    return {"kept": kept, "merge_bytes": merge_bytes}


def _save_state(pack_dir: Path, state: dict) -> None:
    live = {pack.stem for pack in pack_dir.glob("pack-*.pack")}
    live_sorted = sorted(live)
    document = {
        "v": _STATE_VERSION,
        "kept": sorted(state["kept"] & live),
        "seen": live_sorted,
        "merge_bytes": state["merge_bytes"],
    }
    path = pack_dir.parent.parent / _STATE_FILE
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(document), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        log.debug("could not record pack tidy state in %s", path, exc_info=True)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


# --------------------------------------------------------------------------- proof and erase


def _is_redundant(oids: Iterator[bytes], others: Sequence[_Index], deadline: float) -> bool | None:
    """Whether every oid is in one of *others*; None when the deadline passed first."""
    hit = 0
    for number, oid in enumerate(oids):
        if number % 1024 == 0 and time.monotonic() > deadline:
            return None
        if oid in others[hit]:
            continue
        for index, other in enumerate(others):
            if index != hit and oid in other:
                hit = index
                break
        else:
            return False
    return True


def _erase_redundant_packs(
    pack_dir: Path, deadline: float, state: dict, cutoff: float
) -> tuple[int, int, bool]:
    """Erase packs whose every object lives in another promisor pack; returns counters."""
    sizes: dict[Path, int] = {}
    candidates: list[Path] = []
    for pack in _promisor_packs(pack_dir):
        try:
            stat_result = pack.stat()
        except OSError:
            continue
        sizes[pack] = stat_result.st_size
        if (
            pack.stem not in state["kept"]
            and stat_result.st_mtime < cutoff
            and not _pinned(pack)
        ):
            candidates.append(pack)
    if not candidates:
        return 0, 0, False
    indexes: dict[str, _Index] = {}
    erased = 0
    freed = 0
    out_of_time = False
    try:
        for pack in sizes:
            try:
                indexes[pack.stem] = _Index(pack.with_suffix(".idx"))
            except (OSError, ValueError):
                log.debug("pack index %s is unreadable", pack.name, exc_info=True)
        every_index_read = len(indexes) == len(sizes)
        by_size = sorted(sizes, key=lambda item: sizes[item], reverse=True)
        for pack in sorted(candidates, key=lambda item: sizes[item]):
            if pack.stem not in indexes:
                continue
            others = [
                indexes[other.stem]
                for other in by_size
                if other.stem != pack.stem and other.stem in indexes
            ]
            verdict = (
                _is_redundant(indexes[pack.stem].oids(), others, deadline) if others else False
            )
            if verdict is None:
                out_of_time = True
                break
            if not verdict:
                if every_index_read:
                    state["kept"].add(pack.stem)
                continue
            indexes.pop(pack.stem).close()
            try:
                freed += _remove_pack(pack)
                erased += 1
            except OSError as exc:
                log.warning("could not erase redundant pack %s: %s", pack.name, exc)
    finally:
        for index in indexes.values():
            index.close()
    return erased, freed, out_of_time


# --------------------------------------------------------------------------- merge


def _merge_packs(
    repo_root: Path, pack_dir: Path, staging: Path, batch: Sequence[Path], timeout: float
) -> int | None:
    """Merge *batch* into ``staging/pack`` with ``--stdin-packs``; None on timeout or failure."""
    try:
        result = _git(
            ["-c", "pack.packSizeLimit=0", "pack-objects", "-q", "--stdin-packs",
             str(staging / "pack")],
            repo_root,
            timeout=timeout,
            input_text="".join(f"{pack.name}\n" for pack in batch),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        log.warning("merging %d packs failed: %s", len(batch), result.stderr.strip()[-300:])
        return None
    return result.returncode


def _merge_smallest_packs(
    repo_root: Path,
    pack_dir: Path,
    deadline: float,
    state: dict,
    target: int,
    cutoff: float,
) -> tuple[int, bool]:
    """Merge the smallest promisor packs until the count is at most *target*; returns counters."""
    staging = pack_dir.parent.parent / _STAGING_DIR
    merged = 0
    out_of_time = False
    while True:
        packs = sorted(
            (pack.stat().st_size, pack)
            for pack in _promisor_packs(pack_dir)
            if not _pinned(pack) and pack.stat().st_mtime < cutoff
        )
        if len(_promisor_packs(pack_dir)) <= target or len(packs) < 2:
            return merged, out_of_time
        batch: list[Path] = []
        total = 0
        for size, pack in packs:
            if len(batch) >= 2 and total + size > state["merge_bytes"]:
                break
            batch.append(pack)
            total += size
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return merged, True
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            if _merge_packs(repo_root, pack_dir, staging, batch, remaining) is None:
                state["merge_bytes"] = max(state["merge_bytes"] // 2, 1)
                return merged, True
            outputs = list(staging.glob("pack-*.idx"))
            if len(outputs) != 1:
                log.warning("merge of %d packs produced %d outputs", len(batch), len(outputs))
                return merged, False
            new_pack = outputs[0].with_suffix("")
            with contextlib.suppress(OSError):
                (pack_dir / f"{new_pack.name}.promisor").write_bytes(
                    b"".join(pack.with_suffix(".promisor").read_bytes() for pack in batch
                             if pack.with_suffix(".promisor").exists())
                )
            if new_pack.with_suffix(".rev").exists():
                os.replace(new_pack.with_suffix(".rev"), pack_dir / f"{new_pack.name}.rev")
            os.replace(new_pack.with_suffix(".idx"), pack_dir / f"{new_pack.name}.idx")
            os.replace(new_pack.with_suffix(".pack"), pack_dir / f"{new_pack.name}.pack")
            for pack in batch:
                if pack.stem != new_pack.name:
                    try:
                        _remove_pack(pack)
                    except OSError as exc:
                        log.warning("could not retire merged pack %s: %s", pack.name, exc)
            merged += len(batch)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


# --------------------------------------------------------------------------- lock


def _take_lock(git_dir: Path) -> int | None:
    """A kernel lock on the tidy lock file, or None while another tidy holds it."""
    fd = os.open(git_dir / _LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        log.debug("pack tidy lock in %s is already held", git_dir, exc_info=True)
    os.close(fd)
    return None


def _is_partial_clone(repo_root: Path, pack_dir: Path) -> bool:
    if any(pack.with_suffix(".promisor").exists() for pack in pack_dir.glob("pack-*.pack")):
        return True
    try:
        probe = _git(["config", "--get", "remote.origin.promisor"], repo_root, timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and probe.stdout.strip().lower() == "true"


def tidy_packs(
    repo_root: str | Path,
    budget_seconds: float | None = None,
    target_packs: int | None = None,
    *,
    min_pack_age_seconds: float | None = None,
    now: float | None = None,
) -> PackTidyResult:
    """Spend at most *budget_seconds* erasing redundant and merging small promisor packs.

    Never raises: a lock held elsewhere, an unreadable index or a non-partial clone all return a
    result explaining what happened, and every finished unit stays finished for the next pass.
    """
    root = Path(repo_root).expanduser()
    try:
        git_dir = _common_git_dir(root)
    except (OSError, ValueError) as exc:
        return PackTidyResult(skipped_reason=f"not a git checkout: {exc}")
    pack_dir = git_dir / "objects" / "pack"
    if not pack_dir.is_dir():
        return PackTidyResult(skipped_reason="no pack directory")
    if not _is_partial_clone(root, pack_dir):
        return PackTidyResult(skipped_reason="not a partial clone")
    budget = (
        _config_float("worktree.pack_tidy.budget_seconds", TIDY_BUDGET_SECONDS)
        if budget_seconds is None
        else float(budget_seconds)
    )
    target = (
        _config_int("worktree.pack_tidy.target_packs", PACK_COUNT_TARGET)
        if target_packs is None
        else int(target_packs)
    )
    min_age = (
        _config_float("worktree.pack_tidy.min_pack_age_seconds", MIN_PACK_AGE_SECONDS)
        if min_pack_age_seconds is None
        else float(min_pack_age_seconds)
    )
    moment = time.time() if now is None else float(now)
    cutoff = moment - min_age
    lock = _take_lock(git_dir)
    if lock is None:
        return PackTidyResult(partial_clone=True, skipped_reason="another tidy holds the lock")
    erased = freed = merged = 0
    out_of_time = False
    kept_unique: tuple[str, ...] = ()
    try:
        state = _load_state(pack_dir)
        try:
            deadline = time.monotonic() + budget
            _sweep_remnants(pack_dir, cutoff)
            erased, freed, out_of_time = _erase_redundant_packs(pack_dir, deadline, state, cutoff)
            if not out_of_time:
                merged, out_of_time = _merge_smallest_packs(
                    root, pack_dir, deadline, state, target, cutoff
                )
        finally:
            _save_state(pack_dir, state)
        kept_unique = tuple(sorted(state["kept"]))
    except Exception:  # noqa: BLE001 - a tidy must never break the caller; state is best-effort
        log.warning("pack tidy failed in %s", root, exc_info=True)
    finally:
        os.close(lock)
    packs_left = len(list(pack_dir.glob("pack-*.pack")))
    return PackTidyResult(
        partial_clone=True,
        erased=erased,
        freed_bytes=freed,
        merged=merged,
        packs_left=packs_left,
        out_of_time=out_of_time,
        kept_unique=kept_unique,
    )
