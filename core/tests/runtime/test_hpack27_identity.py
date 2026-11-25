"""HPACK-27: stable GGUF model identity.

Real GGUF headers (magic + version + bytes) are written to disk; no model is
loaded. The identity must be content-derived, so the same bytes at two paths
share an id, one byte of change yields a new id, and the full path never appears
in the model id.
"""
from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

import pytest

from atlas.engine.local_runtime.identity import (
    GGUFIdentityError,
    model_identity,
)

pytestmark = pytest.mark.unit


def _make_gguf(path: Path, *, version: int = 3, payload: bytes = b"\x00" * 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<I", version) + payload)
    return path


def _expected_small_digest(data: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(struct.pack("<Q", len(data)))
    digest.update(data)
    return digest.hexdigest()


def test_identity_is_stable_across_calls(tmp_path: Path) -> None:
    model = _make_gguf(tmp_path / "qwen2.5-3b-q4.gguf")
    first = model_identity(model)
    second = model_identity(model)
    assert first == second
    assert first.digest == first.digest8 + first.digest[len(first.digest8):]
    assert first.model_id == f"llama-cpp:{first.stem}-{first.digest8}"
    assert first.version == 3
    assert first.size == model.stat().st_size


def test_digest_matches_documented_algorithm(tmp_path: Path) -> None:
    model = _make_gguf(tmp_path / "tiny.gguf", payload=b"\x11" * 4096)
    ident = model_identity(model)
    assert ident.digest == _expected_small_digest(model.read_bytes())
    assert len(ident.digest) == 64
    assert len(ident.digest8) == 8


def test_one_byte_change_changes_digest_and_id(tmp_path: Path) -> None:
    model = _make_gguf(tmp_path / "m.gguf")
    before = model_identity(model)
    data = bytearray(model.read_bytes())
    data[8] ^= 0xFF  # first content byte after magic+version
    model.write_bytes(bytes(data))
    after = model_identity(model)
    assert before.digest != after.digest
    assert before.model_id != after.model_id


def test_same_content_at_different_paths_shares_identity(tmp_path: Path) -> None:
    left = _make_gguf(tmp_path / "a" / "shared-name.gguf")
    right = _make_gguf(tmp_path / "b" / "shared-name.gguf")
    assert left.read_bytes() == right.read_bytes()
    left_id = model_identity(left)
    right_id = model_identity(right)
    assert left_id.digest == right_id.digest
    assert left_id.model_id == right_id.model_id
    assert left_id.path != right_id.path


def test_model_id_never_contains_the_full_path(tmp_path: Path) -> None:
    model = _make_gguf(tmp_path / "safe" / "name.gguf")
    ident = model_identity(model)
    assert str(model) not in ident.model_id
    assert str(tmp_path) not in ident.model_id
    assert str(ident.path) not in ident.model_id
    assert ident.model_id.startswith("llama-cpp:")
    assert "/" not in ident.model_id and "\\" not in ident.model_id


def test_large_file_digest_uses_head_and_tail(tmp_path: Path) -> None:
    path = tmp_path / "large.gguf"
    head = b"GGUF" + struct.pack("<I", 3) + b"H" * (64 * 1024)
    middle = b"M" * (128 * 1024)
    tail = b"T" * (64 * 1024)
    path.write_bytes(head + middle + tail)
    data = path.read_bytes()
    expected = hashlib.sha256()
    expected.update(struct.pack("<Q", len(data)))
    expected.update(data[:64 * 1024])
    expected.update(data[-64 * 1024:])
    ident = model_identity(path)
    assert ident.digest == expected.hexdigest()
    assert ident.size == len(data)

    # Documented blind spot: a middle-byte flip outside head/tail is not seen.
    before = model_identity(path)
    mutable = bytearray(data)
    mutable[100 * 1024] ^= 0xFF
    path.write_bytes(bytes(mutable))
    assert model_identity(path).digest == before.digest

    # A header byte is seen.
    mutable[8] ^= 0xFF
    path.write_bytes(bytes(mutable))
    assert model_identity(path).digest != before.digest


def test_rejects_non_gguf_bytes(tmp_path: Path) -> None:
    path = tmp_path / "not-real.gguf"
    path.write_bytes(b"NOPE" + struct.pack("<I", 3) + b"\x00" * 64)
    with pytest.raises(GGUFIdentityError, match="魔数"):
        model_identity(path)


def test_rejects_unsupported_version(tmp_path: Path) -> None:
    path = _make_gguf(tmp_path / "v9.gguf", version=9)
    with pytest.raises(GGUFIdentityError, match="版本"):
        model_identity(path)


def test_rejects_truncated_header(tmp_path: Path) -> None:
    path = tmp_path / "short.gguf"
    path.write_bytes(b"GGUF\x03")
    with pytest.raises(GGUFIdentityError, match="GGUF"):
        model_identity(path)


def test_rejects_non_gguf_extension(tmp_path: Path) -> None:
    path = _make_gguf(tmp_path / "model.bin")
    with pytest.raises(GGUFIdentityError, match=r"\.gguf"):
        model_identity(path)


def test_rejects_missing_and_directory(tmp_path: Path) -> None:
    with pytest.raises(GGUFIdentityError, match="不存在"):
        model_identity(tmp_path / "ghost.gguf")
    directory = tmp_path / "dir.gguf"
    directory.mkdir()
    with pytest.raises(GGUFIdentityError, match="普通文件"):
        model_identity(directory)


def test_identity_is_independent_of_environment_and_binary(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    model = _make_gguf(tmp_path / "env.gguf")
    before = model_identity(model).model_id
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    after = model_identity(model).model_id
    assert before == after
    assert "sk-test-secret" not in after
