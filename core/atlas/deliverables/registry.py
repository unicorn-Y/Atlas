"""Resolve, classify, and persist the files an agent presents to a user.

Kinds are a small closed set: ``document``, ``code``, ``image``, ``data``,
``archive``, and ``other``. ``.json`` is intentionally classified as ``data``
rather than ``code``: in Atlas it is machine output far more often than
hand-authored source, while ``.yaml``/``.toml`` stay ``code`` because they are
edited as configuration source.
"""

from __future__ import annotations

import hashlib
import mimetypes
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.deliverables.store import DeliverableStore

_DOCUMENT_SUFFIXES = frozenset(
    {
        ".pdf",
        ".doc",
        ".docx",
        ".txt",
        ".md",
        ".markdown",
        ".rtf",
        ".odt",
        ".pptx",
        ".ppt",
        ".odp",
    }
)
_CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".yaml",
        ".yml",
        ".toml",
        ".sh",
        ".bash",
        ".ps1",
        ".html",
        ".htm",
        ".css",
        ".sql",
    }
)
_IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff", ".ico"}
)
_DATA_SUFFIXES = frozenset(
    {
        ".csv",
        ".tsv",
        ".json",
        ".jsonl",
        ".xml",
        ".xlsx",
        ".xls",
        ".parquet",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)
_ARCHIVE_SUFFIXES = frozenset({".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".bz2", ".xz"})

_STATUS_CODES = {
    "not_found": 404,
    "invalid_path": 400,
    "outside_workspace": 403,
    "exists": 409,
}

def classify_kind(path: str) -> str:
    """Classify a file path into one of the deliverable kinds."""
    suffix = Path(str(path)).suffix.lower()
    if suffix in _DOCUMENT_SUFFIXES:
        return "document"
    if suffix in _CODE_SUFFIXES:
        return "code"
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    if suffix in _DATA_SUFFIXES:
        return "data"
    if suffix in _ARCHIVE_SUFFIXES:
        return "archive"
    return "other"


def mime_for(path: str) -> str:
    """Guess a MIME type, falling back to ``application/octet-stream``."""
    guessed, _encoding = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


class DeliverableError(Exception):
    """A registry failure with a stable machine code and HTTP status."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.status_code = _STATUS_CODES.get(code, 400)
        super().__init__(message or code)


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _resolve_path(raw: str | Path, workspace: str | Path | None) -> Path:
    text = str(raw or "").strip()
    if not text:
        raise DeliverableError("invalid_path", "path is required")
    root: Path | None = None
    if workspace is not None and str(workspace).strip():
        try:
            root = Path(str(workspace)).expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise DeliverableError("invalid_path", "workspace is not usable") from exc
    try:
        candidate = Path(text).expanduser()
    except RuntimeError as exc:
        raise DeliverableError("invalid_path", "could not expand the user home") from exc
    if not candidate.is_absolute():
        if root is None:
            candidate = candidate.resolve(strict=False)
        else:
            candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise DeliverableError("invalid_path", f"could not resolve path: {text}") from exc
    if root is not None and not resolved.is_relative_to(root):
        raise DeliverableError(
            "outside_workspace", f"path is outside the workspace: {resolved}"
        )
    return resolved


def _file_facts(path: Path) -> tuple[bool, int | None, str]:
    """Return ``(exists, size, sha256)`` for a regular file, tolerating races."""
    try:
        if not path.is_file():
            return False, None, ""
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return True, size, digest.hexdigest()
    except OSError:
        return False, None, ""


class DeliverableRegistry:
    """Per-conversation index of deliverables backed by a :class:`DeliverableStore`."""

    def __init__(self, store: DeliverableStore | None = None) -> None:
        self._store = store if store is not None else DeliverableStore()

    def register(
        self,
        conversation_id: str,
        path: str,
        *,
        run_id: str = "",
        title: str = "",
        summary: str = "",
        kind: str | None = None,
        source_tool: str = "",
        presented: bool = False,
        workspace: str | Path | None = None,
    ) -> dict[str, Any]:
        """Resolve and persist one deliverable, deduplicating by conversation and path."""
        conversation = str(conversation_id or "").strip()
        if not conversation:
            raise DeliverableError("invalid_path", "conversation_id is required")
        resolved = _resolve_path(path, workspace)
        normalized = str(resolved)
        previous = self._store.find_by_path(conversation, normalized) or {}
        deliverable_id = str(previous.get("deliverable_id") or "")
        if not deliverable_id:
            digest = hashlib.sha1(
                f"{conversation}\0{normalized}".encode()
            ).hexdigest()
            deliverable_id = digest[:20]

        exists, size, sha256 = _file_facts(resolved)
        chosen_title = str(title or "").strip() or str(previous.get("title") or "").strip()
        if not chosen_title:
            chosen_title = resolved.name or normalized
        chosen_summary = str(summary or "").strip() or str(previous.get("summary") or "")
        chosen_kind = str(kind or "").strip().lower() or str(previous.get("kind") or "")
        if not chosen_kind:
            chosen_kind = classify_kind(normalized)
        now = _stamp()
        record = {
            "deliverable_id": deliverable_id,
            "conversation_id": conversation,
            "run_id": str(run_id or previous.get("run_id") or ""),
            "path": normalized,
            "title": chosen_title,
            "summary": chosen_summary,
            "kind": chosen_kind,
            "mime": mime_for(normalized),
            "size": size,
            "sha256": sha256,
            "source_tool": str(source_tool or previous.get("source_tool") or ""),
            "presented": 1 if presented or previous.get("presented") else 0,
            "exists_on_disk": 1 if exists else 0,
            "created_at": str(previous.get("created_at") or now),
            "updated_at": now,
        }
        return self._store.upsert(record)

    def present(
        self,
        conversation_id: str,
        path: str,
        *,
        run_id: str = "",
        title: str = "",
        summary: str = "",
        kind: str | None = None,
        source_tool: str = "",
        workspace: str | Path | None = None,
    ) -> dict[str, Any]:
        """Register a deliverable and mark it as presented to the user."""
        return self.register(
            conversation_id,
            path,
            run_id=run_id,
            title=title,
            summary=summary,
            kind=kind,
            source_tool=source_tool,
            presented=True,
            workspace=workspace,
        )

    def list(
        self,
        conversation_id: str,
        *,
        refresh: bool = True,
        workspace: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        """List a conversation's deliverables, optionally re-stat'ing each file."""
        conversation = str(conversation_id or "").strip()
        if not conversation:
            return []
        records = self._store.list_for_conversation(conversation)
        if not refresh:
            return records
        root: Path | None = None
        if workspace is not None and str(workspace).strip():
            try:
                root = Path(str(workspace)).expanduser().resolve(strict=False)
            except (OSError, RuntimeError):
                root = None
        listed: list[dict[str, Any]] = []
        for record in records:
            if root is not None:
                try:
                    resolved = Path(str(record.get("path") or "")).resolve(strict=False)
                except (OSError, RuntimeError):
                    resolved = None
                if resolved is not None and not resolved.is_relative_to(root):
                    listed.append(self._mark_unavailable(record))
                    continue
            listed.append(self.refresh(record))
        return listed

    def _mark_unavailable(self, record: dict[str, Any]) -> dict[str, Any]:
        if (
            not record.get("exists_on_disk")
            and record.get("size") is None
            and not record.get("sha256")
        ):
            return record
        record = {**record, "exists_on_disk": 0, "size": None, "sha256": ""}
        record["updated_at"] = _stamp()
        return self._store.upsert(record)

    def refresh(self, record: dict[str, Any]) -> dict[str, Any]:
        """Re-compute existence, size, and checksum for a stored record."""
        path = str(record.get("path") or "").strip()
        if not path:
            raise DeliverableError("invalid_path", "record has no path")
        try:
            resolved = Path(path).expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            exists, size, sha256 = False, None, ""
        else:
            exists, size, sha256 = _file_facts(resolved)
        changed = (
            bool(record.get("exists_on_disk")) != exists
            or record.get("size") != size
            or str(record.get("sha256") or "") != sha256
        )
        if not changed:
            return record
        updated = {
            **record,
            "exists_on_disk": 1 if exists else 0,
            "size": size,
            "sha256": sha256,
            "updated_at": _stamp(),
        }
        return self._store.upsert(updated)

    def get(self, deliverable_id: str) -> dict[str, Any] | None:
        return self._store.get(deliverable_id)

    def delete(self, deliverable_id: str) -> bool:
        return self._store.delete(deliverable_id)


_registry: DeliverableRegistry | None = None


def set_registry(registry: DeliverableRegistry) -> None:
    """Install the process-wide registry used by the tracker's default instance."""
    global _registry
    _registry = registry


def get_registry() -> DeliverableRegistry:
    """Return the process-wide registry, constructing the default lazily."""
    global _registry
    if _registry is None:
        _registry = DeliverableRegistry()
    return _registry


def reset_registry() -> None:
    """Forget the process-wide registry so the next access constructs a new one."""
    global _registry
    _registry = None
