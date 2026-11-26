"""HPACK-43: tool schema cache with TTL, fingerprints, eviction, atomic writes."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from atlas.mcp.schema_cache import SchemaCache, SchemaCacheError

TOOLS: list[dict[str, Any]] = [
    {"name": "read_file", "description": "Read a file", "inputSchema": {"type": "object"}},
    {"name": "write_file", "description": "Write a file", "inputSchema": {"type": "object"}},
]


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.mark.unit
def test_put_get_and_fingerprint_stability(tmp_path: Path) -> None:
    clock = _Clock()
    cache = SchemaCache(tmp_path, ttl=100.0, clock=clock)
    entry = cache.put("filesystem", TOOLS, endpoint="https://mcp.example/fs")
    assert entry["version"] == 1
    assert entry["server"] == "filesystem"
    assert entry["endpoint"] == "https://mcp.example/fs"
    assert entry["cached_at"] == 1000.0
    assert entry["fingerprint"] == cache.fingerprint(TOOLS)

    hit = cache.get("filesystem", entry["fingerprint"])
    assert hit is not None
    assert hit["tools"] == TOOLS
    assert hit["cached_at"] == 1000.0
    assert hit["fingerprint"] == entry["fingerprint"]

    reordered = [dict(reversed(item.items())) for item in TOOLS]
    assert cache.fingerprint(reordered) == entry["fingerprint"]
    assert cache.fingerprint([TOOLS[1], TOOLS[0]]) != entry["fingerprint"]

    assert cache.get("filesystem", "different-fingerprint") is None
    assert cache.get("missing-server", entry["fingerprint"]) is None

    stats = cache.stats()
    assert stats["servers"] == 0
    assert stats["bytes"] == 0
    assert stats["hit_policy"] == "ttl"
    cache.put("filesystem", TOOLS)
    stats = cache.stats()
    assert stats["servers"] == 1
    assert stats["bytes"] > 0


@pytest.mark.unit
def test_ttl_expiry_and_corrupt_file_self_heal(tmp_path: Path) -> None:
    clock = _Clock()
    cache = SchemaCache(tmp_path, ttl=10.0, clock=clock)
    entry = cache.put("srv", TOOLS)
    clock.now += 9.0
    assert cache.get("srv", entry["fingerprint"]) is not None
    clock.now += 2.0
    assert cache.get("srv", entry["fingerprint"]) is None
    assert not (tmp_path / "srv.json").exists()

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert cache.get("corrupt", "whatever") is None
    assert not corrupt.exists()

    wrong_shape = tmp_path / "shape.json"
    wrong_shape.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    assert cache.get("shape", "whatever") is None
    assert not wrong_shape.exists()

    old_version = tmp_path / "version.json"
    old_version.write_text(
        json.dumps(
            {
                "version": 99,
                "server": "version",
                "fingerprint": "whatever",
                "cached_at": clock.now,
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    assert cache.get("version", "whatever") is None
    assert not old_version.exists()


@pytest.mark.unit
@pytest.mark.parametrize("server", ["../evil", "..\\evil", "a/b", "..", ".", ""])
def test_unsafe_server_names_are_refused(tmp_path: Path, server: str) -> None:
    cache = SchemaCache(tmp_path)
    with pytest.raises(SchemaCacheError):
        cache.put(server, TOOLS)
    with pytest.raises(SchemaCacheError):
        cache.get(server, "x")
    with pytest.raises(SchemaCacheError):
        cache.invalidate(server)


@pytest.mark.unit
def test_invalidate(tmp_path: Path) -> None:
    cache = SchemaCache(tmp_path)
    cache.put("srv", TOOLS)
    assert cache.invalidate("srv") is True
    assert cache.invalidate("srv") is False
    assert cache.stats()["servers"] == 0


@pytest.mark.unit
def test_eviction_keeps_newest_up_to_max_servers(tmp_path: Path) -> None:
    clock = _Clock()
    cache = SchemaCache(tmp_path, ttl=1000.0, clock=clock, max_servers=2)
    cache.put("oldest", TOOLS)
    clock.now += 1.0
    cache.put("middle", TOOLS)
    clock.now += 1.0
    cache.put("newest", TOOLS)
    names = {path.stem for path in tmp_path.glob("*.json")}
    assert names == {"middle", "newest"}
    assert cache.get("oldest", cache.fingerprint(TOOLS)) is None
    assert cache.get("newest", cache.fingerprint(TOOLS)) is not None


@pytest.mark.unit
def test_concurrent_puts_leave_only_whole_files(tmp_path: Path) -> None:
    cache = SchemaCache(tmp_path, ttl=1000.0)
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait(timeout=5)
        try:
            cache.put(f"server-{index}", TOOLS)
        except BaseException as exc:  # noqa: BLE001 - reported by the test assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 4
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["version"] == 1
        assert data["server"] == path.stem
        assert data["tools"] == TOOLS
    fingerprints = {
        cache.get(f"server-{index}", cache.fingerprint(TOOLS)) is not None
        for index in range(4)
    }
    assert fingerprints == {True}


@pytest.mark.unit
def test_constructor_and_payload_validation(tmp_path: Path) -> None:
    with pytest.raises(SchemaCacheError):
        SchemaCache(tmp_path, ttl=-1)
    with pytest.raises(SchemaCacheError):
        SchemaCache(tmp_path, max_servers=0)
    with pytest.raises(SchemaCacheError):
        SchemaCache(tmp_path, clock=None)  # type: ignore[arg-type]
    cache = SchemaCache(tmp_path)
    with pytest.raises(SchemaCacheError):
        cache.put("srv", "not a list")  # type: ignore[arg-type]
    with pytest.raises(SchemaCacheError):
        cache.put("srv", ["not an object"])  # type: ignore[list-item]
    with pytest.raises(SchemaCacheError):
        cache.fingerprint([{"bad": object()}])  # type: ignore[list-item]
    with pytest.raises(SchemaCacheError):
        cache.get("srv", "")


@pytest.mark.unit
def test_atomic_write_never_leaves_temp_files(tmp_path: Path) -> None:
    cache = SchemaCache(tmp_path)
    cache.put("srv", TOOLS)
    assert list(tmp_path.glob("*.tmp")) == []
    assert [path.name for path in tmp_path.iterdir()] == ["srv.json"]
