"""Remote sandbox mount registry for credential files, skill trees and caches.

Sandboxes (Docker, Modal, SSH, Singularity) start with no host files. Skills
declare service tokens through ``required_credential_files``; this module turns
those declarations into read-only mount/sync entries.

Security contract:

* Only skill service tokens are mountable — ``skill:<name>/...`` or
  ``skills/<name>/...``. Master credential stores (``.env``, ``auth.json``,
  ``mcp-tokens*``, ``.netrc``, ``id_rsa*``, ``credentials*``, ``*.pem``,
  ``*.key``, ``config.toml``, ...) are refused even when they sit inside the
  home and even when a skill asks for them.
* Every host path is resolved under the engine home and must still be inside it
  after following symlinks; absolute paths and ``..`` escapes are refused.
* A skills directory containing symlinks is replaced by a symlink-free temporary
  copy (regular files only, bookkeeping dirs pruned) before it is mounted.
* Registrations live in a :class:`contextvars.ContextVar`, so concurrent
  sessions cannot see each other's credential files.
"""

from __future__ import annotations

import atexit
import logging
import os
import posixpath
import shutil
import stat
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from atlas.engine.atlas_constants import get_atlas_dir, get_atlas_home

logger = logging.getLogger(__name__)

# Only skill service tokens may be mounted. Two accepted spellings, documented
# here as the whitelist; the matcher below is the executable form.
_MOUNTABLE_SERVICE_TOKENS = frozenset({"skill:<name>", "skills/<name>/..."})
_SERVICE_TOKEN_PREFIXES = ("skill:", "skills/")

# Master credential stores are never mountable, regardless of who asks.
_MASTER_SECRET_BASENAMES = frozenset({
    ".env", "auth.json", ".netrc", "config.toml", "config.yaml", "state.db",
    "auth.yaml", "secrets.json", "credentials.json", "vault.json",
})
_MASTER_SECRET_PREFIXES = ("mcp-tokens", "credentials", "id_rsa", "id_ed25519",
                           "id_dsa", "id_ecdsa", "service-account")
_MASTER_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_MASTER_SECRET_DIRS = frozenset({"vault", "secrets", "mcp-tokens", ".ssh"})

_EXCLUDED_SKILL_DIRS = frozenset({
    ".hub", ".archive", ".curator_backups", "node_modules", ".git", ".venv",
    "__pycache__", ".mypy_cache", ".pytest_cache",
})

_MEDIA_CACHE_MAX_AGE_HOURS = 24 * 7

_CACHE_DIRS: tuple[tuple[str, str], ...] = (
    ("cache/documents", "cache/documents"),
    ("cache/images", "cache/images"),
    ("cache/audio", "cache/audio"),
    ("cache/videos", "cache/videos"),
    ("cache/screenshots", "cache/screenshots"),
    ("cache/web", "cache/web"),
    ("cache/generated", "cache/generated"),
    ("cache/spillover", "cache/spillover"),
    ("cache/pruned", "cache/pruned"),
    ("images", "images"),
    ("attachments", "attachments"),
    ("composer-pastes", "composer-pastes"),
)

_HOME_RELATIVE_BACKENDS = frozenset({"ssh", "daytona", "vercel_sandbox"})

# Session-scoped registry: ContextVar keeps concurrent sessions isolated.
_registered_files_var: ContextVar[Optional[dict[str, str]]] = ContextVar(
    "_atlas_registered_credential_files", default=None)
_safe_skills_tempdir: Optional[Path] = None


class Mount(dict):
    """One ``host_path``/``container_path`` mount entry (dict-shaped for consumers)."""

    def __init__(self, host_path: str | Path, container_path: str, kind: str = "file") -> None:
        super().__init__(host_path=str(host_path), container_path=container_path, kind=kind)

    @property
    def host_path(self) -> str:
        return str(self["host_path"])

    @property
    def container_path(self) -> str:
        return str(self["container_path"])


def _get_registered() -> dict[str, str]:
    value = _registered_files_var.get()
    if value is None:
        value = {}
        _registered_files_var.set(value)
    return value


def clear_credential_files() -> None:
    """Reset the session-scoped registry (for example on session reset)."""
    _get_registered().clear()


def _mount(host_path: str | Path, container_path: str, kind: str = "file") -> Mount:
    return Mount(host_path, container_path, kind)


def _is_master_secret(relative_path: str) -> bool:
    """True for credential stores that must never enter a sandbox."""
    normalized = str(relative_path).replace("\\", "/").strip("/")
    parts = [part.lower() for part in Path(normalized).parts]
    if any(part in _MASTER_SECRET_DIRS for part in parts):
        return True
    name = parts[-1] if parts else ""
    if not name:
        return False
    if name in _MASTER_SECRET_BASENAMES:
        return True
    if any(name.startswith(prefix) for prefix in _MASTER_SECRET_PREFIXES):
        return True
    return any(name.endswith(suffix) for suffix in _MASTER_SECRET_SUFFIXES)


def _is_mountable_service_token(relative_path: str) -> bool:
    """Whitelist: only ``skill:``/``skills/`` tokens naming a non-empty skill path."""
    token = str(relative_path).strip().replace("\\", "/")
    if not token.startswith(_SERVICE_TOKEN_PREFIXES):
        return False
    if token.startswith("skill:"):
        token = "skills/" + token[len("skill:"):].lstrip("/")
    remainder = token[len("skills/"):].strip("/") if token.startswith("skills/") else ""
    return bool(remainder)


def _normalize_service_token(token: str) -> Optional[str]:
    """Canonical home-relative path for a skill token, or None when it is not one."""
    raw = str(token).strip()
    if not raw:
        return None
    raw = raw.replace("\\", "/")
    if raw.startswith("skill:"):
        raw = "skills/" + raw[len("skill:"):].lstrip("/")
    if not raw.startswith("skills/"):
        return None
    if any(part == ".." for part in Path(raw).parts):
        logger.warning("credential_files: refused service token with '..': %r", token)
        return None
    normalized = posixpath.normpath(raw).lstrip("/")
    # The canonical path must stay inside the skills namespace.
    if not normalized.startswith("skills/") or normalized == "skills/":
        return None
    return normalized


def _contained_host_path(root: Path, candidate: str | Path) -> Optional[Path]:
    """Resolve *candidate* under *root*, refusing absolute paths, ``..`` and symlink escapes."""
    raw = str(candidate)
    if os.path.isabs(raw):
        logger.warning("credential_files: rejected absolute path %r", raw)
        return None
    if "\x00" in raw:
        logger.warning("credential_files: rejected path with NUL byte")
        return None
    if any(part == ".." for part in Path(raw).parts):
        logger.warning("credential_files: rejected path traversal %r", raw)
        return None
    try:
        root_resolved = root.expanduser().resolve()
        target = (root_resolved / raw).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("credential_files: could not resolve %r (%s)", raw, exc)
        return None
    try:
        target.relative_to(root_resolved)
    except ValueError:
        logger.warning("credential_files: rejected path escaping the home via symlink: %r", raw)
        return None
    return target


def _validate_mountable(relative_path: str) -> Optional[tuple[Path, str]]:
    """(resolved file, canonical relative path) for a mount request, or None when refused."""
    normalized = _normalize_service_token(relative_path)
    if normalized is None:
        logger.warning(
            "credential_files: refused %r — only skill service tokens "
            "(skill:<name>/... or skills/<name>/...) are mountable", relative_path)
        return None
    if _is_master_secret(normalized):
        logger.warning(
            "credential_files: refused %r — it is a master credential store, "
            "never mountable into a sandbox", relative_path)
        return None
    if not _is_mountable_service_token(relative_path):
        return None
    resolved = _contained_host_path(get_atlas_home(), normalized)
    if resolved is None:
        return None
    if not resolved.is_file():
        logger.debug("credential_files: skipping %s (not a regular file)", resolved)
        return None
    return resolved, normalized


def register_credential_file(relative_path: str, container_base: str = "/root/.hermes") -> bool:
    """Register one skill service token for mounting; True when it is a real, allowed file."""
    validated = _validate_mountable(relative_path)
    if validated is None:
        return False
    resolved, normalized = validated
    container_path = f"{container_base.rstrip('/')}/{normalized}"
    _get_registered()[container_path] = str(resolved)
    logger.debug("credential_files: registered %s -> %s", resolved, container_path)
    return True


def register_credential_files(entries: Iterable[Any], container_base: str = "/root/.hermes") -> list[str]:
    """Register skill-frontmatter entries (str or dict with ``path``/``name``); return missing tokens."""
    missing: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            entry = entry.get("path") or entry.get("name") or ""
        if not isinstance(entry, str):
            continue
        token = entry.strip()
        if token and not register_credential_file(token, container_base):
            missing.append(token)
    return missing


def _config_service_tokens() -> list[str]:
    """``terminal.credential_files`` entries from Atlas TOML (skill tokens only)."""
    try:
        from atlas.engine.config import load_config

        terminal = (load_config() or {}).get("terminal")
        raw = terminal.get("credential_files") if isinstance(terminal, dict) else None
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        logger.debug("credential_files: terminal config unavailable: %s", exc)
        return []
    values = raw if isinstance(raw, (list, tuple)) else [raw] if isinstance(raw, str) else []
    return [str(item).strip() for item in values if str(item or "").strip()]


def get_credential_file_mounts(service_tokens: Optional[Iterable[str]] = None,
                               container_base: str = "/root/.hermes") -> list[Mount]:
    """Skill-registered + explicitly supplied + configured credential files.

    ``service_tokens`` is an optional session-scoped list (for example one
    skill's ``required_credential_files``); it is validated with the same
    whitelist and never mutates the session registry.
    """
    mounts: dict[str, str] = {
        container_path: host_path
        for container_path, host_path in _get_registered().items()
        if Path(host_path).is_file()
    }
    transient: list[str] = list(service_tokens or [])
    transient.extend(_config_service_tokens())
    for token in transient:
        validated = _validate_mountable(token)
        if validated is None:
            continue
        resolved, normalized = validated
        mounts.setdefault(f"{container_base.rstrip('/')}/{normalized}", str(resolved))
    return [_mount(host_path, container_path) for container_path, host_path in mounts.items()]


# --- Skills directory mounts ---


def _skill_dir_roots(container_base: str) -> Iterator[tuple[Path, str]]:
    """Yield ``(host_dir, container_root)`` for every existing skills directory."""
    base = container_base.rstrip("/")
    home = get_atlas_home()
    roots: list[tuple[Path, str]] = []
    home_skills = home / "skills"
    if home_skills.is_dir():
        roots.append((home_skills, f"{base}/skills"))
    candidates: list[Path] = []
    try:
        from atlas.skills import SKILLS_DIR

        candidates.append(Path(SKILLS_DIR))
    except (ImportError, AttributeError, OSError, RuntimeError) as exc:
        logger.debug("credential_files: bundled skills dir unavailable: %s", exc)
    try:
        from atlas.library.runtime import library_skills_dir

        candidates.append(library_skills_dir())
    except (ImportError, AttributeError, OSError, RuntimeError) as exc:
        logger.debug("credential_files: library skills dir unavailable: %s", exc)
    seen = {path.resolve() for path, _ in roots}
    for index, candidate in enumerate(candidates):
        try:
            if not candidate.is_dir():
                continue
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append((candidate, f"{base}/external_skills/{index}"))
    yield from roots


def _is_link_like(path: Path) -> bool:
    """True for symlinks and Windows reparse points (junctions, mounted-folder links).

    ``Path.is_symlink()`` is False for directory junctions, yet resolving one
    walks outside its parent — so the sanitized skills copy must treat both as
    links and copy regular files only.
    """
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except (OSError, RuntimeError):
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _walk_skill_tree(root: Path) -> Iterator[tuple[Path, list[Path]]]:
    """Yield ``(dir, regular non-symlink files)`` pruning bookkeeping directories."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _EXCLUDED_SKILL_DIRS
            and not _is_link_like(Path(dirpath) / name))
        base = Path(dirpath)
        yield base, [item for item in (base / name for name in filenames)
                     if not _is_link_like(item) and item.is_file()]


def _iter_link_like(root: Path) -> Iterator[Path]:
    """Yield every symlink/reparse point under *root* without descending into one."""
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for name in dirnames:
            candidate = base / name
            if _is_link_like(candidate):
                yield candidate
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            candidate = base / name
            if _is_link_like(candidate):
                yield candidate


def _safe_skills_path(skills_dir: Path) -> Path:
    """Return *skills_dir* when symlink-free, else a sanitized temporary copy."""
    global _safe_skills_tempdir

    symlinks = list(_iter_link_like(skills_dir))
    if not symlinks:
        return skills_dir
    for link in symlinks:
        try:
            target = os.readlink(link)
        except OSError:
            target = "<unreadable>"
        logger.warning("credential_files: skipping symlink in skills dir: %s -> %s", link, target)

    if _safe_skills_tempdir and _safe_skills_tempdir.is_dir():
        shutil.rmtree(_safe_skills_tempdir, ignore_errors=True)
    safe_dir = _safe_skills_tempdir = Path(tempfile.mkdtemp(prefix="atlas-skills-safe-"))
    for base, files in _walk_skill_tree(skills_dir):
        (safe_dir / base.relative_to(skills_dir)).mkdir(parents=True, exist_ok=True)
        for item in files:
            shutil.copy2(str(item), str(safe_dir / item.relative_to(skills_dir)))
    atexit.register(lambda: safe_dir.is_dir() and shutil.rmtree(safe_dir, ignore_errors=True))
    logger.info("credential_files: created symlink-safe skills copy at %s", safe_dir)
    return safe_dir


def get_skills_directory_mount(container_base: str = "/root/.hermes") -> list[Mount]:
    """Directory mounts for every skill root (symlink-free copies when needed)."""
    return [_mount(_safe_skills_path(host_dir), container_root, kind="dir")
            for host_dir, container_root in _skill_dir_roots(container_base)]


def iter_skills_files(container_base: str = "/root/.hermes") -> list[Mount]:
    """Per-file entries for every skill root (for backends that upload individually)."""
    entries: list[Mount] = []
    for host_dir, container_root in _skill_dir_roots(container_base):
        root = _safe_skills_path(host_dir)
        if root != host_dir:
            # The sanitized copy is the mount source for file-sync backends too.
            for base, files in _walk_skill_tree(root):
                for item in files:
                    entries.append(_mount(
                        item, f"{container_root}/{item.relative_to(root).as_posix()}"))
            continue
        for base, files in _walk_skill_tree(host_dir):
            for item in files:
                entries.append(_mount(
                    item, f"{container_root}/{item.relative_to(host_dir).as_posix()}"))
    return entries


# --- Cache directory mounts ---


def _cache_dir_roots(container_base: str, *, create_missing: bool) -> Iterator[tuple[Path, str]]:
    base = container_base.rstrip("/")
    for new_subpath, old_name in _CACHE_DIRS:
        host_dir = get_atlas_dir(new_subpath, old_name)
        if not host_dir.is_dir():
            if not create_missing:
                continue
            try:
                host_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
        yield host_dir, f"{base}/{new_subpath}"


def get_cache_directory_mounts(container_base: str = "/root/.hermes") -> list[Mount]:
    """Bind-mount entries for every cache directory."""
    return [_mount(host, container, kind="dir")
            for host, container in _cache_dir_roots(container_base, create_missing=True)]


def iter_cache_files(container_base: str = "/root/.hermes") -> list[Mount]:
    """Per-file cache entries; skips symlinks and ages out generated media."""
    generated_root = f"{container_base.rstrip('/')}/cache/generated"
    cutoff = time.time() - _MEDIA_CACHE_MAX_AGE_HOURS * 3600
    entries: list[Mount] = []
    for host_dir, container_root in _cache_dir_roots(container_base, create_missing=False):
        for item in host_dir.rglob("*"):
            try:
                info = item.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if container_root == generated_root and info.st_mtime < cutoff:
                continue
            entries.append(_mount(item, f"{container_root}/{item.relative_to(host_dir).as_posix()}"))
    return entries


def map_cache_path_to_container(host_path: str, container_base: str = "/root/.hermes") -> Optional[str]:
    """POSIX container path for a host path under a cache directory, else None."""
    try:
        real = Path(host_path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    for mount in get_cache_directory_mounts(container_base=container_base):
        try:
            root = Path(mount["host_path"]).resolve()
        except (OSError, RuntimeError):
            continue
        try:
            relative = real.relative_to(root)
        except ValueError:
            continue
        return posixpath.join(mount["container_path"], relative.as_posix())
    return None


def _terminal_backend() -> str:
    from atlas.tools.terminal_scope import terminal_env

    return (terminal_env("TERMINAL_ENV", "local") or "local").strip().lower()


def to_agent_visible_cache_path(host_path: str, container_base: str = "/root/.hermes") -> str:
    """Translate a host cache path to where the active backend sees it.

    Local backends keep the host path. Docker/Modal bind-mount at
    ``/root/.hermes``; SSH-style backends sync under the remote user's home
    (``~/.hermes`` is shell-expanded by the remote shell).
    """
    backend = _terminal_backend()
    if backend in _HOME_RELATIVE_BACKENDS:
        base = "~/.hermes"
    elif backend in ("docker", "modal"):
        base = container_base
    else:
        return str(host_path)
    mapped = map_cache_path_to_container(str(host_path), container_base=base)
    return mapped if mapped is not None else str(host_path)


__all__ = [
    "Mount",
    "clear_credential_files",
    "get_cache_directory_mounts",
    "get_credential_file_mounts",
    "get_skills_directory_mount",
    "iter_cache_files",
    "iter_skills_files",
    "map_cache_path_to_container",
    "register_credential_file",
    "register_credential_files",
    "to_agent_visible_cache_path",
]