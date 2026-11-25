"""Deterministic checksum lockfile for installed skills (``skills.lock.json``).

This is deliberately NOT the upstream "user locked skill" marker: a lock entry
records the exact per-file sha256 map of an installed skill tree so a later
verification can distinguish a clean tree (``ok``), a deleted file
(``missing``), an edited file (``modified``) and a file that appeared after
install (``extra``).  Corrupt, version-mismatched or path-unsafe lock files fail
closed with :class:`LockfileCorruptError`; a missing lock file is the only state
treated as "no skills locked yet".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOCK_FILENAME = "skills.lock.json"
LOCK_VERSION = 1
DEFAULT_IGNORE = ("__pycache__", ".git", "node_modules", ".venv", "venv")

_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class LockfileCorruptError(RuntimeError):
    """The lock file exists but cannot be trusted; never treat it as empty."""


@dataclass(frozen=True)
class LockEntry:
    """Checksum record for one installed skill directory."""

    name: str
    version: str
    source: str
    revision: str
    digest: str
    files: dict[str, str]
    installed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "revision": self.revision,
            "digest": self.digest,
            "files": {path: self.files[path] for path in sorted(self.files)},
            "installed_at": self.installed_at,
        }


@dataclass(frozen=True)
class LockVerification:
    """Difference between a lock entry and the current skill tree."""

    ok: bool
    missing: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "missing": list(self.missing),
            "modified": list(self.modified),
            "extra": list(self.extra),
        }


def _lock_for(path: Path) -> threading.RLock:
    key = os.path.abspath(str(path))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _validate_name(name: str) -> str:
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid skill name: {name!r}")
    return name


def _validate_relative_path(path: str) -> str:
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise ValueError(f"unsafe relative path: {path!r}")
    if path.startswith("/") or ":" in path:
        raise ValueError(f"unsafe relative path: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"unsafe relative path: {path!r}")
    return path


def _validate_digest(value: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValueError("digest must be a lowercase sha256 hex string")
    return value


def _digest_from_pairs(pairs: Iterable[tuple[str, str]]) -> str:
    digest = hashlib.sha256()
    for relative, file_digest in pairs:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(bytes.fromhex(file_digest))
        digest.update(b"\n")
    return digest.hexdigest()


def file_sha256(path: Path) -> str:
    """Return the sha256 hex digest of one file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _is_redirect(path: Path) -> bool:
    """True for a symlink or a Windows directory junction."""
    if path.is_symlink():
        return True
    return bool(getattr(path, "is_junction", lambda: False)())


def _walk_files(root: Path, *, strict: bool, ignore: tuple[str, ...]) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"skill tree root is not a directory: {root}")
    files: list[Path] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(directory)
        safe_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in ignore:
                continue
            candidate = current / dirname
            if _is_redirect(candidate):
                if strict:
                    raise LockfileCorruptError(
                        "skill tree contains a symlinked directory; refusing a checksum entry"
                    )
                continue
            safe_dirs.append(dirname)
        dirnames[:] = safe_dirs
        for filename in sorted(filenames):
            candidate = current / filename
            if _is_redirect(candidate):
                if strict:
                    raise LockfileCorruptError(
                        "skill tree contains a symlinked file; refusing a checksum entry"
                    )
                continue
            files.append(candidate)
    return files


def tree_digest(
    root: Path, *, ignore: tuple[str, ...] = DEFAULT_IGNORE
) -> str:
    """Deterministic digest over relative POSIX paths and per-file content hashes.

    Files are sorted by their relative POSIX path; each contributes
    ``<path>\\0<sha256-bytes>\\n`` to an outer sha256.  Symlinks are not followed
    and are omitted (the install/record path rejects them separately).
    """
    pairs = [
        (path.relative_to(root).as_posix(), file_sha256(path))
        for path in _walk_files(root, strict=False, ignore=ignore)
    ]
    pairs.sort(key=lambda item: item[0])
    return _digest_from_pairs(pairs)


def _collect_tree(root: Path) -> tuple[dict[str, str], str]:
    root = Path(root)
    files: dict[str, str] = {}
    folded: set[str] = set()
    for path in _walk_files(root, strict=True, ignore=DEFAULT_IGNORE):
        relative = path.relative_to(root).as_posix()
        _validate_relative_path(relative)
        key = relative.casefold()
        if key in folded:
            raise LockfileCorruptError(
                "skill tree contains two paths that collide case-insensitively"
            )
        folded.add(key)
        files[relative] = file_sha256(path)
    ordered = {path: files[path] for path in sorted(files)}
    return ordered, _digest_from_pairs(ordered.items())


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SkillLockfile:
    """Read/write ``<skills_root>/skills.lock.json`` with atomic replacement."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.path = self.root / LOCK_FILENAME

    # -- serialization ---------------------------------------------------
    def _entry_to_row(self, entry: LockEntry) -> dict[str, Any]:
        _validate_name(entry.name)
        if not isinstance(entry.version, str):
            raise ValueError("lock entry version must be a string")
        if not isinstance(entry.source, str):
            raise ValueError("lock entry source must be a string")
        if not isinstance(entry.revision, str):
            raise ValueError("lock entry revision must be a string")
        if not isinstance(entry.installed_at, str):
            raise ValueError("lock entry installed_at must be a string")
        digest = _validate_digest(entry.digest)
        if not isinstance(entry.files, Mapping):
            raise ValueError("lock entry files must be a mapping")
        files: dict[str, str] = {}
        folded: set[str] = set()
        for relative, file_digest in entry.files.items():
            _validate_relative_path(relative)
            _validate_digest(file_digest)
            key = relative.casefold()
            if key in folded:
                raise ValueError("lock entry files collide case-insensitively")
            folded.add(key)
            files[relative] = file_digest
        return {
            "name": entry.name,
            "version": entry.version,
            "source": entry.source,
            "revision": entry.revision,
            "digest": digest,
            "files": {path: files[path] for path in sorted(files)},
            "installed_at": entry.installed_at,
        }

    def _row_to_entry(self, name: str, row: Any) -> LockEntry:
        if not isinstance(row, dict):
            raise LockfileCorruptError(f"lock entry for {name!r} is not an object")
        if row.get("name") != name:
            raise LockfileCorruptError(
                f"lock entry key {name!r} does not match its embedded name"
            )
        fields: dict[str, Any] = {}
        for field in ("version", "source", "revision", "digest", "installed_at"):
            value = row.get(field)
            if not isinstance(value, str):
                raise LockfileCorruptError(
                    f"lock entry {name!r} has a missing or non-string {field}"
                )
            fields[field] = value
        try:
            _validate_digest(fields["digest"])
        except ValueError as exc:
            raise LockfileCorruptError(f"lock entry {name!r} has an invalid digest") from exc
        raw_files = row.get("files")
        if not isinstance(raw_files, dict):
            raise LockfileCorruptError(f"lock entry {name!r} has no files mapping")
        files: dict[str, str] = {}
        folded: set[str] = set()
        for relative, file_digest in raw_files.items():
            try:
                _validate_relative_path(relative)
                _validate_digest(file_digest)
            except ValueError as exc:
                raise LockfileCorruptError(
                    f"lock entry {name!r} contains an unsafe file path or digest"
                ) from exc
            key = relative.casefold()
            if key in folded:
                raise LockfileCorruptError(
                    f"lock entry {name!r} contains case-colliding paths"
                )
            folded.add(key)
            files[relative] = file_digest
        return LockEntry(
            name=name,
            version=fields["version"],
            source=fields["source"],
            revision=fields["revision"],
            digest=fields["digest"],
            files={path: files[path] for path in sorted(files)},
            installed_at=fields["installed_at"],
        )

    def _entries_from_data(self, data: Any) -> dict[str, LockEntry]:
        if not isinstance(data, dict):
            raise LockfileCorruptError("lock file root must be a JSON object")
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise LockfileCorruptError("lock file has no integer version")
        if version != LOCK_VERSION:
            raise LockfileCorruptError(
                f"unsupported lock file version {version}; expected {LOCK_VERSION}"
            )
        raw_entries = data.get("skills")
        if not isinstance(raw_entries, dict):
            raise LockfileCorruptError("lock file has no skills mapping")
        entries: dict[str, LockEntry] = {}
        for name, row in raw_entries.items():
            try:
                _validate_name(name)
            except ValueError as exc:
                raise LockfileCorruptError(
                    "lock file contains an invalid skill entry name"
                ) from exc
            entries[name] = self._row_to_entry(name, row)
        return {name: entries[name] for name in sorted(entries)}

    # -- public API ------------------------------------------------------
    def load(self) -> dict[str, LockEntry]:
        """Return every entry; a missing file is empty, a corrupt file raises."""
        with _lock_for(self.path):
            if not self.path.exists():
                return {}
            try:
                raw = self.path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise LockfileCorruptError(
                    f"lock file could not be read: {self.path}"
                ) from exc
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise LockfileCorruptError(
                    f"lock file is not valid JSON: {self.path}"
                ) from exc
            return self._entries_from_data(data)

    def save(
        self, entries: Mapping[str, LockEntry] | Iterable[LockEntry], *, atomic: bool = True
    ) -> None:
        if isinstance(entries, Mapping):
            items = list(entries.items())
        else:
            items = [(entry.name, entry) for entry in entries]
        rows: dict[str, Any] = {}
        for name, entry in items:
            if not isinstance(entry, LockEntry):
                raise ValueError("save() expects LockEntry values")
            if entry.name != name:
                raise ValueError("lock entry keys must match entry.name")
            rows[name] = self._entry_to_row(entry)
        payload = {
            "version": LOCK_VERSION,
            "skills": {name: rows[name] for name in sorted(rows)},
        }
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        with _lock_for(self.path):
            self.root.mkdir(parents=True, exist_ok=True)
            if not atomic:
                self.path.write_text(text, encoding="utf-8", newline="")
                return
            temporary = self.path.with_name(
                f".{self.path.name}.{uuid.uuid4().hex}.tmp"
            )
            try:
                with temporary.open("wb") as handle:
                    handle.write(text.encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            except OSError:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
                raise

    def upsert(self, entry: LockEntry) -> None:
        """Insert or replace one entry and persist immediately."""
        _validate_name(entry.name)
        with _lock_for(self.path):
            current = self.load()
            current[entry.name] = entry
            self.save(current)

    def remove(self, name: str) -> bool:
        """Remove one entry and persist; return whether it existed."""
        _validate_name(name)
        with _lock_for(self.path):
            current = self.load()
            if name not in current:
                return False
            del current[name]
            self.save(current)
            return True

    def record(
        self,
        root_dir: Path,
        *,
        name: str,
        version: str,
        source: str,
        revision: str,
    ) -> LockEntry:
        """Hash an installed skill tree and upsert its lock entry."""
        _validate_name(name)
        files, digest = _collect_tree(Path(root_dir))
        entry = LockEntry(
            name=name,
            version=version,
            source=source,
            revision=revision,
            digest=digest,
            files=files,
            installed_at=_now(),
        )
        self.upsert(entry)
        return entry

    def verify(self, name: str, root_dir: Path) -> LockVerification:
        """Compare one lock entry against the current skill directory."""
        entries = self.load()
        entry = entries.get(name)
        if entry is None:
            return LockVerification(ok=False, missing=(name,))
        root = Path(root_dir)
        if not root.is_dir():
            return LockVerification(ok=False, missing=(name,))
        actual, digest = _collect_tree(root)
        expected = entry.files
        missing = tuple(sorted(set(expected) - set(actual)))
        extra = tuple(sorted(set(actual) - set(expected)))
        modified = tuple(sorted(
            relative for relative in set(expected) & set(actual)
            if expected[relative] != actual[relative]
        ))
        if not missing and not modified and not extra and digest != entry.digest:
            modified = ("<digest>",)
        return LockVerification(
            ok=not (missing or modified or extra),
            missing=missing,
            modified=modified,
            extra=extra,
        )

    def verify_all(self, skills_root: Path) -> dict[str, LockVerification]:
        """Verify every lock entry against ``skills_root/<name>``."""
        skills_root = Path(skills_root)
        return {
            name: self.verify(name, skills_root / name)
            for name in sorted(self.load())
        }

    def entries(self) -> list[dict[str, Any]]:
        """Stable, JSON-safe rows sorted by skill name."""
        loaded = self.load()
        return [loaded[name].to_dict() for name in sorted(loaded)]
