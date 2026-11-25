"""Give root-written Docker sandbox files back to the host user.

Source: upstream agent@1bddac5b8c (MIT).

The Docker backend runs the image's default user (root) unless a host user is
requested, so everything a container writes into a bind-mounted sandbox directory lands
on the host owned by uid 0: the user cannot delete it, the next git run reports dubious
ownership, and a setuid/setgid bit set inside the container survives onto the host.

Reclaiming needs a container that mounts the same volumes as root and has just enough
capabilities to chown: a throwaway of the same image with ``--volumes-from``,
``--cap-drop ALL`` and only ``CHOWN``/``DAC_OVERRIDE`` added. The exact paths a hand-back
changed are recorded next to the sandbox so a later container can give exactly those
back to root (and leave files the user added in between alone). A privilege strip clears
setuid/setgid bits from the sandbox tree while preserving every other permission bit.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

#: File beside a sandbox directory listing paths whose owner was handed back.
RECLAIM_RECORD = ".atlas-owner-reclaim"
#: Capabilities the throwaway needs: chown(2) plus overriding the file mode check.
_THROWAWAY_CAPS = ("CHOWN", "DAC_OVERRIDE")
_SAFE_ENV = ("PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LD_PRELOAD=", "LD_LIBRARY_PATH=")
DEFAULT_TIMEOUT_S = 10.0


def _docker_binary(docker_exe: str | None = None) -> str | None:
    """Absolute path to the docker CLI, or ``None`` when it is not installed."""
    candidate = docker_exe or os.environ.get("ATLAS_DOCKER") or "docker"
    return shutil.which(candidate)


def _validated_paths(paths: Iterable[str | os.PathLike]) -> list[str]:
    cleaned: list[str] = []
    for raw in paths:
        value = str(raw)
        if not value.startswith("/"):
            raise ValueError(f"reclaim paths must be absolute container paths: {value!r}")
        parts = value.split("/")
        if ".." in parts:
            raise ValueError(f"reclaim paths must not traverse upwards: {value!r}")
        if value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise ValueError("reclaim needs at least one path")
    return cleaned


def reclaim_argv(
    container_id: str,
    image: str,
    paths: Iterable[str | os.PathLike],
    host_uid: int,
    host_gid: int,
    *,
    docker_exe: str = "docker",
    name: str | None = None,
) -> list[str]:
    """The throwaway-container argv that chowns *paths* back to ``host_uid:host_gid``.

    ``--volumes-from`` mounts exactly the volumes of the sandbox container, so host
    data outside its sandbox directories is never reachable. Capabilities are dropped
    wholesale and only ``CHOWN``/``DAC_OVERRIDE`` are added; ``no-new-privileges`` and a
    reset PATH/loader environment keep a planted binary from gaining host power.
    """
    if not container_id:
        raise ValueError("reclaim needs the sandbox container id (--volumes-from source)")
    if not image:
        raise ValueError("reclaim needs the sandbox image to run the throwaway")
    uid, gid = int(host_uid), int(host_gid)
    if uid < 0 or gid < 0:
        raise ValueError("host uid/gid must be non-negative")
    targets = _validated_paths(paths)
    container_name = name or f"atlas-owner-reclaim-{secrets.token_hex(4)}"
    argv = [
        docker_exe, "run", "--rm", "--network", "none", "--user", "0:0",
        "--cap-drop", "ALL",
    ]
    for capability in _THROWAWAY_CAPS:
        argv += ["--cap-add", capability]
    argv += [
        "--security-opt", "no-new-privileges", "--pids-limit", "64",
        "--name", container_name, "--volumes-from", container_id,
    ]
    for entry in _SAFE_ENV:
        argv += ["-e", entry]
    argv += ["--entrypoint", "", image, "/bin/chown", "-R", f"{uid}:{gid}", "--", *targets]
    return argv


def reclaim_ownership(
    paths: Sequence[str | os.PathLike],
    host_uid: int,
    host_gid: int,
    image: str,
    *,
    container_id: str | None = None,
    docker_exe: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    dry_run: bool = False,
    name: str | None = None,
) -> dict[str, Any]:
    """Reclaim root-owned sandbox files for the host user.

    Returns a status dict (``status`` is ``planned``/``ok``/``failed``/``skipped``)
    whose ``argv`` is always populated when the arguments were valid. A missing docker
    CLI, a non-Linux/WSL host, or a missing container id yields ``skipped`` with a
    ``reason`` instead of raising: teardown must never fail because reclaim cannot run.
    """
    container_id = container_id or os.environ.get("ATLAS_DOCKER_CONTAINER") or ""
    if not container_id:
        raise ValueError("reclaim needs the sandbox container id (--volumes-from source)")
    if not image:
        raise ValueError("reclaim needs the sandbox image to run the throwaway")
    requested = docker_exe or os.environ.get("ATLAS_DOCKER") or "docker"
    argv = reclaim_argv(
        container_id, image, paths, host_uid, host_gid, docker_exe=requested, name=name)
    resolved = _docker_binary(docker_exe)
    if resolved is None:
        return {
            "status": "skipped", "reason": f"docker CLI not found: {requested!r}", "argv": argv,
        }
    argv[0] = resolved
    if sys.platform != "linux" and not os.environ.get("WSL_DISTRO_NAME"):
        return {
            "status": "skipped", "argv": argv,
            "reason": "ownership reclaim applies to Linux/WSL Docker hosts; "
                      "Docker Desktop maps bind-mount ownership itself",
        }
    if dry_run:
        return {"status": "planned", "argv": argv}
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=max(1.0, float(timeout_s)), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "failed", "argv": argv, "reason": str(exc)}
    if completed.returncode != 0:
        return {
            "status": "failed", "argv": argv, "returncode": completed.returncode,
            "reason": (completed.stderr or completed.stdout or "").strip()[:500],
        }
    return {"status": "ok", "argv": argv, "returncode": 0}


def reclaim_record_path(root: str | os.PathLike) -> Path:
    """The record file for one sandbox root (a directory)."""
    return Path(root) / RECLAIM_RECORD


def load_reclaim_paths(root: str | os.PathLike) -> list[str]:
    """Paths recorded as handed back (and not yet reclaimed), in insertion order."""
    record = reclaim_record_path(root)
    try:
        data = record.read_bytes()
    except OSError:
        return []
    paths: list[str] = []
    for chunk in data.split(b"\0"):
        if not chunk:
            continue
        value = chunk.decode("utf-8", "surrogateescape")
        if value not in paths:
            paths.append(value)
    return paths


def record_reclaim_paths(root: str | os.PathLike, paths: Iterable[str | os.PathLike]) -> int:
    """Append not-yet-recorded *paths* to the sandbox record; returns how many were added.

    Appending (never truncating) keeps an unreclaimed earlier record applicable: a
    later container still has to give those paths back to root.
    """
    known = set(load_reclaim_paths(root))
    added: list[str] = []
    for raw in paths:
        value = str(raw)
        if value and value not in known:
            known.add(value)
            added.append(value)
    if not added:
        return 0
    record = reclaim_record_path(root)
    record.parent.mkdir(parents=True, exist_ok=True)
    with record.open("ab") as handle:
        handle.write(b"".join(item.encode("utf-8", "surrogateescape") + b"\0" for item in added))
    return len(added)


def clear_reclaim_paths(root: str | os.PathLike) -> None:
    reclaim_record_path(root).unlink(missing_ok=True)


def strip_sandbox_privileges(root: str | os.PathLike, *, dry_run: bool = False) -> int:
    """Clear setuid/setgid bits from *root* and every entry below it.

    Every other permission bit is preserved (``chmod ug-s`` semantics), symlinks are
    never followed, and a directory that cannot be read is skipped. Returns the number
    of entries whose bits were (or, with *dry_run*, would be) cleared. A no-op off
    POSIX, where these bits do not exist.
    """
    if os.name == "nt":
        return 0
    base = Path(root)
    if not base.is_dir():
        return 0
    stripped = 0
    stack = [base]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if info.st_mode & 0o6000:
                if not dry_run:
                    try:
                        os.chmod(entry.path, stat.S_IMODE(info.st_mode) & ~0o6000)
                    except OSError:
                        continue
                stripped += 1
            if stat.S_ISDIR(info.st_mode):
                stack.append(Path(entry.path))
    # The root itself is a sandbox directory too; it is normally 0o755.
    try:
        root_info = os.lstat(base)
        if stat.S_ISDIR(root_info.st_mode) and root_info.st_mode & 0o6000:
            if not dry_run:
                os.chmod(base, stat.S_IMODE(root_info.st_mode) & ~0o6000)
            stripped += 1
    except OSError:
        pass
    return stripped
