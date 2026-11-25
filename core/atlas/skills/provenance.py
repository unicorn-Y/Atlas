"""Append-only provenance ledger for installed skills (``skills-provenance.jsonl``).

Each line is one self-describing JSON record.  ``prev`` holds the sha256 of the
previous raw line (empty for the first record), forming a hash chain so casual
in-place edits are detectable by :meth:`SkillProvenanceLedger.verify_chain`.
Records are never rewritten or deleted: an uninstall appends a new event while
:meth:`classify` keeps reporting the source of the last install/update.

Corruption fails closed: :meth:`entries` raises :class:`LedgerCorruptError`
rather than silently skipping a bad line.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LEDGER_FILENAME = "skills-provenance.jsonl"
PROVENANCE_SOURCES = ("hub", "github", "local", "manual", "bundled")
PROVENANCE_EVENTS = ("install", "update", "uninstall", "verify")

_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class LedgerCorruptError(RuntimeError):
    """The provenance ledger exists but cannot be trusted."""


@dataclass(frozen=True)
class ProvenanceRecord:
    """One immutable ledger row."""

    name: str
    event: str
    source: str
    source_url: str
    revision: str
    digest: str
    actor: str
    recorded_at: str
    prev: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "event": self.event,
            "source": self.source,
            "source_url": self.source_url,
            "revision": self.revision,
            "digest": self.digest,
            "actor": self.actor,
            "recorded_at": self.recorded_at,
            "prev": self.prev,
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


def _parse_record(line: bytes, index: int) -> ProvenanceRecord:
    try:
        decoded = line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerCorruptError(f"provenance ledger line {index + 1} is not UTF-8") from exc
    try:
        payload = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise LedgerCorruptError(
            f"provenance ledger line {index + 1} is not valid JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise LedgerCorruptError(f"provenance ledger line {index + 1} is not an object")
    fields = (
        "name", "event", "source", "source_url", "revision", "digest",
        "actor", "recorded_at", "prev",
    )
    values: dict[str, str] = {}
    for field in fields:
        value = payload.get(field)
        if not isinstance(value, str):
            raise LedgerCorruptError(
                f"provenance ledger line {index + 1} has a missing or non-string {field}"
            )
        values[field] = value
    if _NAME_RE.fullmatch(values["name"]) is None:
        raise LedgerCorruptError(
            f"provenance ledger line {index + 1} has an invalid skill name"
        )
    if values["event"] not in PROVENANCE_EVENTS:
        raise LedgerCorruptError(
            f"provenance ledger line {index + 1} has an invalid event"
        )
    if values["source"] not in PROVENANCE_SOURCES:
        raise LedgerCorruptError(
            f"provenance ledger line {index + 1} has an invalid source"
        )
    return ProvenanceRecord(**values)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        chunk = os.write(fd, view[written:])
        if chunk <= 0:
            raise OSError("provenance ledger append made no progress")
        written += chunk


class SkillProvenanceLedger:
    """Append-only, hash-chained provenance history rooted at a skills directory."""

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self.path = self.root / LEDGER_FILENAME
        self._clock = clock

    def _raw_lines(self) -> list[bytes]:
        if not self.path.exists():
            return []
        raw = self.path.read_bytes()
        if not raw:
            return []
        lines = raw.split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()
        return lines

    def append(
        self,
        name: str,
        event: str,
        *,
        source: str,
        source_url: str = "",
        revision: str = "",
        digest: str = "",
        actor: str = "user",
    ) -> ProvenanceRecord:
        """Append one record and return it; fsyncs before releasing the lock."""
        _validate_name(name)
        if event not in PROVENANCE_EVENTS:
            raise ValueError(f"invalid provenance event: {event!r}")
        if source not in PROVENANCE_SOURCES:
            raise ValueError(f"invalid provenance source: {source!r}")
        for field_name, value in (
            ("source_url", source_url),
            ("revision", revision),
            ("digest", digest),
            ("actor", actor),
        ):
            if not isinstance(value, str):
                raise ValueError(f"{field_name} must be a string")
        if not actor.strip():
            raise ValueError("actor must not be empty")
        with _lock_for(self.path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            prev = ""
            separator = b""
            if self.path.exists():
                raw = self.path.read_bytes()
                if raw:
                    separator = b"" if raw.endswith(b"\n") else b"\n"
                    lines = raw.split(b"\n")
                    if lines and lines[-1] == b"":
                        lines.pop()
                    if not lines:
                        raise LedgerCorruptError("provenance ledger contains no parseable line")
                    _parse_record(lines[-1], len(lines) - 1)
                    prev = hashlib.sha256(lines[-1]).hexdigest()
            record = ProvenanceRecord(
                name=name,
                event=event,
                source=source,
                source_url=source_url,
                revision=revision,
                digest=digest,
                actor=actor,
                recorded_at=datetime.fromtimestamp(self._clock(), UTC).isoformat(),
                prev=prev,
            )
            payload = json.dumps(
                record.to_dict(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8")
            fd = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
                0o644,
            )
            try:
                _write_all(fd, separator + payload + b"\n")
                os.fsync(fd)
            finally:
                os.close(fd)
            return record

    def entries(self, name: str | None = None) -> list[ProvenanceRecord]:
        """All records in file order, optionally filtered by exact skill name."""
        if name is not None:
            _validate_name(name)
        with _lock_for(self.path):
            lines = self._raw_lines()
        records = [_parse_record(line, index) for index, line in enumerate(lines)]
        if name is None:
            return records
        return [record for record in records if record.name == name]

    def latest(self, name: str) -> ProvenanceRecord | None:
        """Most recent record for *name* (including uninstall events)."""
        records = self.entries(name)
        return records[-1] if records else None

    def classify(self, name: str) -> str:
        """Source of the last install/update for *name*; ``unknown`` when never installed."""
        source = "unknown"
        for record in self.entries(name):
            if record.event in {"install", "update"} and record.source in PROVENANCE_SOURCES:
                source = record.source
        return source

    def verify_chain(self) -> dict[str, Any]:
        """Validate record shape and the ``prev`` hash chain."""
        with _lock_for(self.path):
            lines = self._raw_lines()
        parsed = 0
        for index, line in enumerate(lines):
            try:
                record = _parse_record(line, index)
            except LedgerCorruptError:
                return {"ok": False, "entries": index, "broken_at": index}
            expected = "" if index == 0 else hashlib.sha256(lines[index - 1]).hexdigest()
            if record.prev != expected:
                return {"ok": False, "entries": index, "broken_at": index}
            parsed += 1
        return {"ok": True, "entries": parsed, "broken_at": None}

    def export(self) -> dict[str, Any]:
        """Audit-friendly view: latest record and classification per skill."""
        records = self.entries()
        latest: dict[str, ProvenanceRecord] = {}
        classifications: dict[str, str] = {}
        for record in records:
            latest[record.name] = record
            if record.event in {"install", "update"} and record.source in PROVENANCE_SOURCES:
                classifications[record.name] = record.source
        skills = {
            name: {
                "classification": classifications.get(name, "unknown"),
                "latest": latest[name].to_dict(),
            }
            for name in sorted(latest)
        }
        return {
            "version": 1,
            "entries": len(records),
            "skills": skills,
            "chain": self.verify_chain(),
        }
