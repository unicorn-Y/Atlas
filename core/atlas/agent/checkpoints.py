"""Workspace-scoped snapshots kept outside repositories.

S3 consolidation (2026-10-03): this store is the single checkpoint implementation.
The per-checkpoint shadow git repo of the W06 design was removed — it was never
read as git (restore copies bytes back; history reads ``files/``), doubled the
storage, cost four ``git`` subprocess calls per snapshot, and made checkpoint
creation crash when the ``git`` binary was missing. Snapshots are plain
byte-exact copies under ``files/`` plus ``manifest.json`` (written last, so a
crashed snapshot is never listed or restored). Snapshots created by older
builds keep restoring: the ``git/``-first lookup order below is retained.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

_CHECKPOINT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _checkpoint_key(checkpoint_id: str) -> str:
    """Accept only the id shape the HTTP/API layer generates and stores."""
    value = str(checkpoint_id or "")
    if not _CHECKPOINT_ID_RE.fullmatch(value):
        raise ValueError("invalid checkpoint id")
    return value


class ShadowGitCheckpointStore:
    """Snapshot explicitly selected workspace paths without touching its .git directory."""

    MAX_CHECKPOINTS = 100
    MAX_STORAGE_BYTES = 1024 * 1024 * 1024

    EXCLUDED_PARTS = {
        ".git", "node_modules", "__pycache__", ".pytest_cache", ".venv", "venv",
        "dist", "build", ".pytest-wave1-temp",
    }
    SENSITIVE_NAMES = {".env", "atlas.toml"}

    @classmethod
    def _excluded_file(cls, path: Path, root: Path) -> bool:
        relative = path.relative_to(root)
        return (
            any(part in cls.EXCLUDED_PARTS for part in relative.parts)
            or path.name in cls.SENSITIVE_NAMES
            or path.name.startswith(".env")
            or path.suffix.casefold() in {".db", ".sqlite", ".sqlite3", ".log"}
        )

    def __init__(self, storage_dir: Path | None = None) -> None:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local"))
        self.storage_dir = (storage_dir or base / "Atlas" / "checkpoints").resolve()

    def create_checkpoint(
        self, workspace: str | Path, paths: list[str], *,
        run_id: str | None = None, conversation_id: str | None = None,
        cancel_event: Event | None = None,
    ) -> dict[str, Any]:
        root = Path(workspace).resolve()
        if not root.is_dir():
            raise ValueError("workspace must be an existing directory")
        if not paths:
            raise ValueError("at least one scoped path is required")
        checkpoint_id = uuid.uuid4().hex
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        snapshot_root = self.storage_dir / checkpoint_id
        files: list[dict[str, Any]] = []
        try:
            for relative in paths:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("workspace checkpoint exceeded its pre-tool time budget")
                candidate = (root / relative).resolve()
                if candidate != root and root not in candidate.parents:
                    raise ValueError("checkpoint path escapes the workspace")
                if self._excluded_file(candidate, root):
                    raise ValueError("checkpoint path is excluded from snapshots")
                if not candidate.exists():
                    files.append({"path": candidate.relative_to(root).as_posix(), "exists": False})
                    continue
                found = [candidate] if candidate.is_file() else sorted(
                    p for p in candidate.rglob("*") if p.is_file()
                    and not self._excluded_file(p, root)
                    and (p.resolve() == root or root in p.resolve().parents)
                )
                for source in found:
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("workspace checkpoint exceeded its pre-tool time budget")
                    relative_path = source.relative_to(root).as_posix()
                    target = snapshot_root / "files" / relative_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    files.append({"path": relative_path, "exists": True})
                if candidate.is_dir():
                    files.append({"path": candidate.relative_to(root).as_posix(), "exists": True,
                                  "directory": True})
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("workspace checkpoint exceeded its pre-tool time budget")
            manifest = {
                "id": checkpoint_id, "workspace": str(root),
                "created_at": datetime.now(UTC).isoformat(), "files": files,
                "run_id": run_id, "conversation_id": conversation_id,
                "scopes": [{
                    "path": Path(relative).as_posix(), "directory": (root / relative).is_dir(),
                } for relative in paths],
            }
            snapshot_root.mkdir(parents=True, exist_ok=True)
            (snapshot_root / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
            )
            self._prune_checkpoints(checkpoint_id)
            return manifest
        except Exception:
            shutil.rmtree(snapshot_root, ignore_errors=True)
            raise

    def manifest_path(self, checkpoint_id: str) -> Path | None:
        """Path to a checkpoint's manifest.json, or None when the id is unknown/unsafe.

        Supported accessor for the storage layout (``<storage_dir>/<id>/manifest.json``)
        so callers such as server.py's history routes need not hard-code it.
        """
        if Path(checkpoint_id).name != checkpoint_id:
            return None
        candidate = self.storage_dir / checkpoint_id / "manifest.json"
        return candidate if candidate.is_file() else None

    def _prune_checkpoints(self, newest_id: str) -> None:
        """Keep recent snapshots under simple count and disk-use limits."""
        snapshots: list[tuple[float, Path, int]] = []
        for manifest_path in self.storage_dir.glob("*/manifest.json"):
            folder = manifest_path.parent
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                size = sum(item.stat().st_size for item in folder.rglob("*") if item.is_file())
                created = datetime.fromisoformat(str(manifest["created_at"]).replace("Z", "+00:00")).timestamp()
                snapshots.append((created, folder, size))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        snapshots.sort(key=lambda item: item[0], reverse=True)
        total = sum(item[2] for item in snapshots)
        remaining = len(snapshots)
        for _, folder, size in reversed(snapshots):
            if remaining <= self.MAX_CHECKPOINTS and total <= self.MAX_STORAGE_BYTES:
                break
            if folder.name == newest_id:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            if not (folder / "manifest.json").exists():
                remaining -= 1
                total -= size

    def list_checkpoints(
        self, workspace: str | Path | None = None, run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        root = Path(workspace).resolve() if workspace is not None else None
        items = []
        if not self.storage_dir.is_dir():
            return items
        for manifest_path in sorted(self.storage_dir.glob("*/manifest.json"), reverse=True):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if ((root is None or Path(manifest["workspace"]).resolve() == root)
                    and (run_id is None or manifest.get("run_id") == run_id)):
                items.append({"id": manifest["id"], "workspace": manifest["workspace"],
                              "created_at": manifest["created_at"],
                              "run_id": manifest.get("run_id"),
                              "conversation_id": manifest.get("conversation_id"),
                              "files": [{"path": item["path"],
                                         "exists": bool(item.get("exists")),
                                         "directory": bool(item.get("directory", False))}
                                        for item in manifest["files"]],
                              "file_count": sum(not i.get("directory") for i in manifest["files"])})
        return items

    def restore_checkpoint(
        self, checkpoint_id: str, workspace: str | Path | None = None,
    ) -> dict[str, Any]:
        snapshot = self.storage_dir / checkpoint_id
        manifest_path = snapshot / "manifest.json"
        if not manifest_path.is_file() or Path(checkpoint_id).name != checkpoint_id:
            raise KeyError(checkpoint_id)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        root = Path(workspace or manifest["workspace"]).resolve()
        restored: list[str] = []
        saved_files = {item["path"] for item in manifest["files"] if item["exists"]}
        for scope in manifest.get("scopes", []):
            if not scope.get("directory"):
                continue
            scoped_root = (root / scope["path"]).resolve()
            if scoped_root.is_dir() and root in scoped_root.parents:
                for existing in scoped_root.rglob("*"):
                    relative_existing = existing.relative_to(root).as_posix()
                    if (
                        existing.is_file()
                        and not self._excluded_file(existing, root)
                        and relative_existing not in saved_files
                    ):
                        existing.unlink()
        for item in manifest["files"]:
            relative = Path(item["path"])
            target = (root / relative).resolve()
            if target != root and root not in target.parents:
                raise ValueError("checkpoint manifest path escapes the workspace")
            if item.get("directory"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not item["exists"]:
                if target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
                restored.append(item["path"])
                continue
            source = snapshot / "git" / relative
            if not source.is_file():
                source = snapshot / "files" / relative
            if not source.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            restored.append(item["path"])
        return {"id": checkpoint_id, "restored": restored, "workspace": str(root)}

    def delete_checkpoint(
        self, checkpoint_id: str, workspace: str | Path | None = None,
    ) -> bool:
        """Remove one checkpoint directory; unknown ids are a no-op.

        A ``workspace`` argument scopes the delete the same way list/restore do,
        so a caller cannot delete another workspace's snapshot by id alone.
        """
        if not _CHECKPOINT_ID_RE.fullmatch(str(checkpoint_id or "")):
            raise ValueError("invalid checkpoint id")
        snapshot = self.storage_dir / _checkpoint_key(checkpoint_id)
        manifest_path = snapshot / "manifest.json"
        if not manifest_path.is_file():
            return False
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if workspace is not None:
            root = Path(workspace).resolve()
            if Path(manifest["workspace"]).resolve() != root:
                raise ValueError("checkpoint belongs to a different workspace")
        shutil.rmtree(snapshot)
        return True

    def diff_checkpoint(
        self, checkpoint_id: str, workspace: str | Path | None = None,
        *, max_diff_bytes: int = 200_000,
    ) -> dict[str, Any]:
        """Compare the checkpoint's bytes with the workspace's current files.

        Returns one row per snapshotted file with ``status`` (added/deleted/
        modified/unchanged), both sha256 values and a bounded unified diff for
        UTF-8 text. Binary or oversized files keep their hashes but no diff.
        """
        if not _CHECKPOINT_ID_RE.fullmatch(str(checkpoint_id or "")):
            raise ValueError("invalid checkpoint id")
        snapshot = self.storage_dir / _checkpoint_key(checkpoint_id)
        manifest_path = snapshot / "manifest.json"
        if not manifest_path.is_file():
            raise KeyError(checkpoint_id)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        root = Path(workspace or manifest["workspace"]).resolve()
        changes: list[dict[str, Any]] = []
        counts = {"added": 0, "deleted": 0, "modified": 0, "unchanged": 0}
        for item in manifest.get("files", []):
            if item.get("directory"):
                continue
            relative = Path(str(item["path"]))
            target = (root / relative).resolve()
            if target != root and root not in target.parents:
                raise ValueError("checkpoint manifest path escapes the workspace")
            source = snapshot / "git" / relative
            if not source.is_file():
                source = snapshot / "files" / relative
            before: bytes | None = None
            if item.get("exists") and source.is_file():
                before = source.read_bytes()
            after: bytes | None = None
            if target.is_file():
                after = target.read_bytes()
            if before is None and after is None:
                continue
            status = (
                "added" if before is None
                else "deleted" if after is None
                else "unchanged" if before == after
                else "modified"
            )
            counts[status] += 1
            before_sha = hashlib.sha256(before).hexdigest() if before is not None else None
            after_sha = hashlib.sha256(after).hexdigest() if after is not None else None
            row: dict[str, Any] = {
                "path": relative.as_posix(),
                "status": status,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "before_bytes": None if before is None else len(before),
                "after_bytes": None if after is None else len(after),
                "binary": False,
                "diff": "",
                "truncated": False,
            }
            if status != "unchanged":
                check = before if after is None else after
                if (check is not None and b"\x00" not in check
                        and (before is None or b"\x00" not in before)
                        and len(check) <= 1024 * 1024):
                    before_text = (before or b"").decode("utf-8", errors="replace")
                    after_text = (after or b"").decode("utf-8", errors="replace")
                    patch = "".join(difflib.unified_diff(
                        before_text.splitlines(keepends=True),
                        after_text.splitlines(keepends=True),
                        fromfile=f"a/{relative.as_posix()}" if before is not None else "/dev/null",
                        tofile=f"b/{relative.as_posix()}" if after is not None else "/dev/null",
                    ))
                    row["diff"] = patch[:max_diff_bytes]
                    row["truncated"] = len(patch) > max_diff_bytes
                else:
                    row["binary"] = True
            changes.append(row)
        return {
            "id": checkpoint_id,
            "workspace": str(root),
            "created_at": manifest.get("created_at"),
            "changes": changes,
            "summary": counts,
        }
