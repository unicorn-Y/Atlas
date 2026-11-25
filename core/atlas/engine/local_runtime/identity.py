"""Stable model identity for a local GGUF file.

The identity must survive a restart, a port change, or swapping the llama.cpp
binary, and must change when the file content changes — while never exposing the
full path as the model id. It is derived from:

* the GGUF magic and version (header sanity),
* the file size,
* sha256 over the first 64 KiB plus the last 64 KiB (whole file when small).

Hashing only the ends is deliberate: a multi-GB model is fingerprinted in
milliseconds and a swapped/re-quantised file (different size, different header,
different tail) is caught. A byte flipped in the untouched middle of a very large
file is the documented blind spot; callers that need stronger guarantees can
compare the full digest of a download against its upstream checksum.
"""
from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass
from pathlib import Path

MAGIC = b"GGUF"
_HEAD_BYTES = 64 * 1024
_TAIL_BYTES = 64 * 1024
_SUPPORTED_VERSIONS = frozenset({1, 2, 3})


class GGUFIdentityError(ValueError):
    """The path is not a usable GGUF model (HTTP 422/404 depending on caller)."""


@dataclass(frozen=True)
class GGUFIdentity:
    """Facts proving *which* local model a request means."""

    path: Path
    stem: str
    version: int
    size: int
    digest: str        # full sha256 hex of size + head + tail
    digest8: str
    model_id: str

    def to_dict(self, *, include_path: bool = True) -> dict[str, object]:
        data: dict[str, object] = {
            "model_id": self.model_id,
            "stem": self.stem,
            "version": self.version,
            "size": self.size,
            "digest": self.digest,
            "digest8": self.digest8,
        }
        if include_path:
            data["path"] = str(self.path)
        return data


def _content_digest(size: int, handle) -> str:
    digest = hashlib.sha256()
    digest.update(struct.pack("<Q", size))
    handle.seek(0)
    head = handle.read(_HEAD_BYTES)
    digest.update(head)
    if size > _HEAD_BYTES:
        if size <= _HEAD_BYTES + _TAIL_BYTES:
            digest.update(handle.read())
        else:
            handle.seek(size - _TAIL_BYTES)
            digest.update(handle.read(_TAIL_BYTES))
    return digest.hexdigest()


def model_identity(path: str | os.PathLike[str] | None) -> GGUFIdentity:
    """Validate *path* as a GGUF model and return its stable identity.

    Raises :class:`GGUFIdentityError` with a diagnosable message; no model data is
    loaded and nothing is written.
    """
    if path is None:
        raise GGUFIdentityError("未配置 GGUF 模型路径。")
    raw = str(path).strip()
    if not raw:
        raise GGUFIdentityError("GGUF 模型路径为空。")
    candidate = Path(raw).expanduser()
    if candidate.suffix.lower() != ".gguf":
        raise GGUFIdentityError(f"模型文件必须使用 .gguf 扩展名：{candidate.name}")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise GGUFIdentityError(f"GGUF 模型文件不存在：{candidate}") from exc
    except OSError as exc:
        raise GGUFIdentityError(f"无法解析 GGUF 模型路径：{candidate}（{exc}）") from exc
    if not resolved.is_file():
        raise GGUFIdentityError(f"GGUF 模型路径必须是普通文件：{resolved}")

    try:
        size = resolved.stat().st_size
        with open(resolved, "rb") as handle:
            header = handle.read(8)
            if len(header) < 8 or header[:4] != MAGIC:
                raise GGUFIdentityError(f"文件不是 GGUF 模型（魔数不是 GGUF）：{resolved.name}")
            (version,) = struct.unpack("<I", header[4:8])
            if version not in _SUPPORTED_VERSIONS:
                raise GGUFIdentityError(f"不支持的 GGUF 版本 {version}：{resolved.name}")
            digest = _content_digest(size, handle)
    except GGUFIdentityError:
        raise
    except OSError as exc:
        raise GGUFIdentityError(f"无法读取 GGUF 模型：{resolved}（{exc}）") from exc

    if size < 8:
        raise GGUFIdentityError(f"GGUF 模型文件过短：{resolved.name}")

    stem = resolved.stem
    digest8 = digest[:8]
    return GGUFIdentity(
        path=resolved,
        stem=stem,
        version=version,
        size=size,
        digest=digest,
        digest8=digest8,
        model_id=f"llama-cpp:{stem}-{digest8}",
    )
