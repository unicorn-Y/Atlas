"""Persistent per-server cache of MCP tool schemas.

A server's ``tools/list`` result is written under a stable server name and is
only served back for the same tool fingerprint, so a changed server config or
schema forces a fresh probe. Writes are atomic (temporary file plus
``os.replace``), expired or corrupt entries are treated as misses, and the
server name is validated to prevent path traversal out of the cache root.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

__all__ = ["SchemaCache", "SchemaCacheError"]

#: Cache file format version; a bumped version invalidates older entries.
CACHE_VERSION = 1

#: Mirrors ``atlas.mcp.oauth.sdk_bridge.safe_server_name`` (kept local so this
#: module does not import the MCP SDK).
_SAFE_SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class SchemaCacheError(ValueError):
    """A cache key, path, or payload is invalid."""


def _safe_name(server: str) -> str:
    name = str(server or "")
    if not _SAFE_SERVER_NAME.fullmatch(name) or name in {".", ".."}:
        raise SchemaCacheError(
            "MCP schema cache server name must be a simple identifier "
            "(letters, digits, dot, underscore, hyphen; no path separators)"
        )
    return name


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class SchemaCache:
    """TTL cache of MCP tool manifests, one JSON file per server."""

    def __init__(
        self,
        root: Path,
        *,
        ttl: float = 86400.0,
        clock: Callable[[], float] = time.time,
        max_servers: int = 64,
    ) -> None:
        if not isinstance(root, Path):
            root = Path(root)
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl < 0:
            raise SchemaCacheError("schema cache ttl must be a non-negative number")
        if not isinstance(max_servers, int) or isinstance(max_servers, bool) or max_servers < 1:
            raise SchemaCacheError("schema cache max_servers must be a positive integer")
        if not callable(clock):
            raise SchemaCacheError("schema cache clock must be callable")
        self.root = root
        self.ttl = float(ttl)
        self.clock = clock
        self.max_servers = int(max_servers)

    # -- keys ---------------------------------------------------------------

    @staticmethod
    def fingerprint(tools: list[dict[str, Any]]) -> str:
        """Stable sha256 of a tool list (dict keys sorted, list order kept)."""
        try:
            canonical = json.dumps(
                tools,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        except (TypeError, ValueError) as exc:
            raise SchemaCacheError("tool schemas are not JSON-serializable") from exc
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _path(self, server: str) -> Path:
        return self.root / f"{_safe_name(server)}.json"

    # -- reads --------------------------------------------------------------

    def get(self, server: str, tools_fingerprint: str) -> dict[str, Any] | None:
        """Return a live cache hit, or ``None`` (removing corrupt/stale files)."""
        path = self._path(server)
        if not isinstance(tools_fingerprint, str) or not tools_fingerprint:
            raise SchemaCacheError("schema cache fingerprint must be a non-empty string")
        if not path.is_file():
            return None
        entry = self._read(path)
        if entry is None:
            self._discard(path)
            return None
        if (
            entry.get("version") != CACHE_VERSION
            or entry.get("server") != server
            or entry.get("fingerprint") != tools_fingerprint
            or not isinstance(entry.get("tools"), list)
            or not _is_number(entry.get("cached_at"))
        ):
            self._discard(path)
            return None
        cached_at = float(entry["cached_at"])
        if self.clock() - cached_at >= self.ttl:
            self._discard(path)
            return None
        return {
            "tools": list(entry["tools"]),
            "cached_at": cached_at,
            "fingerprint": tools_fingerprint,
        }

    def latest(self, server: str) -> dict[str, Any] | None:
        """Return the newest live entry for a server without a fingerprint.

        Used while a connection is (re)establishing: the persisted catalog can
        be projected immediately, and a successful ``tools/list`` replaces it.
        """

        path = self._path(server)
        if not path.is_file():
            return None
        entry = self._read(path)
        if (
            entry is None
            or entry.get("version") != CACHE_VERSION
            or entry.get("server") != server
            or not isinstance(entry.get("tools"), list)
            or not _is_number(entry.get("cached_at"))
        ):
            self._discard(path)
            return None
        cached_at = float(entry["cached_at"])
        if self.clock() - cached_at >= self.ttl:
            self._discard(path)
            return None
        return {
            "tools": list(entry["tools"]),
            "cached_at": cached_at,
            "fingerprint": str(entry.get("fingerprint") or ""),
        }

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _discard(self, path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink()

    # -- writes -------------------------------------------------------------

    def put(
        self,
        server: str,
        tools: list[dict[str, Any]],
        *,
        endpoint: str = "",
    ) -> dict[str, Any]:
        """Atomically persist a tool manifest and return the written entry."""
        path = self._path(server)
        if not isinstance(tools, list) or any(not isinstance(item, Mapping) for item in tools):
            raise SchemaCacheError("schema cache tools must be a list of objects")
        entry: dict[str, Any] = {
            "version": CACHE_VERSION,
            "server": server,
            "endpoint": str(endpoint or ""),
            "fingerprint": self.fingerprint(tools),
            "cached_at": float(self.clock()),
            "tools": [dict(item) for item in tools],
        }
        self.root.mkdir(parents=True, exist_ok=True)
        self._write_atomic(path, entry)
        self._evict(keep=path)
        return entry

    def _write_atomic(self, path: Path, entry: Mapping[str, Any]) -> None:
        try:
            raw = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise SchemaCacheError("schema cache entry is not JSON-serializable") from exc
        handle, temporary = tempfile.mkstemp(
            dir=str(self.root), prefix=f".{path.stem}.", suffix=".tmp"
        )
        temp_path = Path(temporary)
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        finally:
            # After a successful replace the temp name is gone; on failure this
            # removes the partial file so readers never observe half a manifest.
            with contextlib.suppress(OSError):
                temp_path.unlink()

    def _entry_timestamp(self, path: Path) -> float:
        entry = self._read(path)
        if entry is not None and _is_number(entry.get("cached_at")):
            return float(entry["cached_at"])
        try:
            return float(path.stat().st_mtime)
        except OSError:
            return 0.0

    def _evict(self, *, keep: Path) -> None:
        files: list[Path] = []
        with contextlib.suppress(OSError):
            files = [path for path in self.root.glob("*.json") if path.is_file()]
        if not files or len(files) <= self.max_servers:
            return
        files.sort(key=self._entry_timestamp)
        keep_resolved = keep.resolve()
        removed = 0
        for path in files:
            if len(files) - removed <= self.max_servers:
                break
            if path.resolve() == keep_resolved:
                continue
            with contextlib.suppress(OSError):
                path.unlink()
                removed += 1

    def invalidate(self, server: str) -> bool:
        """Delete one server's entry; the return value says whether it existed."""
        path = self._path(server)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError:
            return False
        return True

    # -- diagnostics --------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        """Count cached servers and bytes; hit policy is always TTL."""
        servers = 0
        size = 0
        try:
            files = [path for path in self.root.glob("*.json") if path.is_file()]
        except OSError:
            files = []
        for path in files:
            servers += 1
            try:
                file_size = path.stat().st_size
            except OSError:
                file_size = 0
            size += file_size
        return {"servers": servers, "bytes": size, "hit_policy": "ttl"}
