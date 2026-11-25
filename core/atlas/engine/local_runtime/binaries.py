"""Validation of a locally installed ``llama.cpp`` executable.

Atlas runs a binary the user points at, so the binary is untrusted input: the path
must be an absolute regular file, the bytes must be a native executable for this
platform (PE on Windows, ELF/Mach-O on POSIX — a text file renamed to
``llama-server.exe`` is rejected), and the file name must match the llama.cpp
release allowlist. Validation never executes the binary: it only stats the file
and reads the first megabyte for a digest.

The policy is deliberately not "must live under Program Files": per-user installs
under ``%LOCALAPPDATA%`` are common. Instead:

* ``..`` path components are rejected outright (the caller's intent is a path,
  not a traversal);
* UNC/network paths are rejected (a runtime binary must be local);
* the resolved path (after ``Path.resolve``) must itself be a regular file and its
  resolved name must be in the allowlist, so a symlink named ``llama-server``
  pointing at an arbitrary ``evil.exe`` is refused;
* a resolved path that changed identity between validation and spawn is the
  caller's risk (we return the resolved path it must spawn).
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

# Release artifacts ship as llama-server[.exe] / llama-cli[.exe]; some builds are
# unpacked from source trees as main[.exe] / server[.exe].
ALLOWED_BINARY_NAMES = frozenset({
    "llama-server", "llama-server.exe",
    "llama-cli", "llama-cli.exe",
    "main", "main.exe",
    "server", "server.exe",
})

# llama-server-b6000.exe / llama-cli-b6000 / server-b1234.exe style names.
_VERSIONED_NAME_RE = re.compile(
    r"^(?:llama-(?:server|cli)|main|server)(?:[-.][A-Za-z0-9][A-Za-z0-9._-]*)?(?:\.exe)?$",
    re.IGNORECASE,
)

_DIGEST_LIMIT = 1 << 20  # first 1 MiB is plenty to fingerprint a multi-MB binary
_PE_E_LFANEW_LIMIT = 16 << 20  # a PE signature pointer beyond this is not a real header

_MACHO_MAGICS = frozenset({
    b"\xfe\xed\xfa\xce",  # 32-bit big-endian
    b"\xce\xfa\xed\xfe",  # 32-bit little-endian
    b"\xfe\xed\xfa\xcf",  # 64-bit big-endian
    b"\xcf\xfa\xed\xfe",  # 64-bit little-endian
    b"\xca\xfe\xba\xbe",  # fat binary, big-endian
    b"\xbe\xba\xfe\xca",  # fat binary, little-endian
})

_FORMAT_PE = "pe"
_FORMAT_ELF = "elf"
_FORMAT_MACHO = "macho"


class BinaryValidationError(ValueError):
    """The configured path is not a usable llama.cpp executable (HTTP 422)."""


@dataclass(frozen=True)
class BinarySpec:
    """Facts gathered from a validated binary; the binary is never executed."""

    resolved_path: Path
    name: str
    size: int
    digest: str          # sha256 of the first 1 MiB (hex)
    format: str          # "pe" | "elf" | "macho"

    @property
    def path(self) -> Path:
        """Alias for :attr:`resolved_path` (the path that must be spawned)."""
        return self.resolved_path

    @property
    def sha256(self) -> str:
        """Alias for :attr:`digest` (first-1-MiB sha256)."""
        return self.digest

    def to_dict(self) -> dict[str, object]:
        return {
            "resolved_path": str(self.resolved_path),
            "name": self.name,
            "size": self.size,
            "digest": self.digest,
            "format": self.format,
        }


def detect_format(path: str | os.PathLike[str]) -> str | None:
    """Sniff the native executable format, or ``None`` when the bytes are not one.

    PE validation follows the real structure: ``MZ`` at offset 0 and ``PE\\0\\0``
    at the offset stored in ``e_lfanew`` (0x3C). ``b"MZ fake"`` therefore fails.
    """
    try:
        with open(path, "rb") as handle:
            header = handle.read(64)
            if len(header) < 4:
                return None
            if header[:2] == b"MZ":
                if len(header) < 0x40:
                    return None
                e_lfanew = int.from_bytes(header[0x3C:0x40], "little")
                if e_lfanew < 0x40 or e_lfanew > _PE_E_LFANEW_LIMIT:
                    return None
                handle.seek(e_lfanew)
                return _FORMAT_PE if handle.read(4) == b"PE\0\0" else None
            if header[:4] == b"\x7fELF":
                return _FORMAT_ELF
            if header[:4] in _MACHO_MAGICS:
                return _FORMAT_MACHO
            return None
    except OSError:
        return None


def _expected_formats() -> tuple[str, ...]:
    if os.name == "nt":
        return (_FORMAT_PE,)
    if sys.platform == "darwin":
        return (_FORMAT_MACHO,)
    return (_FORMAT_ELF,)


def _reject_unc(raw: str) -> None:
    normalised = raw.replace("/", "\\")
    if normalised.startswith("\\\\"):
        raise BinaryValidationError("llama.cpp 可执行文件不能位于 UNC 网络路径。")


def _reject_dotdot(raw: str) -> None:
    for part in re.split(r"[\\/]+", raw):
        if part == "..":
            raise BinaryValidationError("llama.cpp 可执行文件路径不能包含 '..'。")


def _name_allowed(name: str, allowed_names: Iterable[str] | None) -> bool:
    candidates = {candidate.lower() for candidate in (allowed_names or ALLOWED_BINARY_NAMES)}
    lowered = name.lower()
    if lowered in candidates:
        return True
    return bool(_VERSIONED_NAME_RE.fullmatch(lowered))


def _is_regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and path.is_file()
    except OSError:
        return False


def _digest_first_mib(path: Path) -> str:
    digest = hashlib.sha256()
    remaining = _DIGEST_LIMIT
    with open(path, "rb") as handle:
        while remaining > 0:
            chunk = handle.read(min(65536, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def validate_llama_binary(
    path: str | os.PathLike[str] | None,
    *,
    allowed_names: Iterable[str] | None = None,
) -> BinarySpec:
    """Validate *path* as a llama.cpp executable and return its facts.

    Raises :class:`BinaryValidationError` with a diagnosable message; the adapter
    maps that to HTTP 422. No process is started and no configuration is written.
    """
    if path is None:
        raise BinaryValidationError("未配置 llama.cpp 可执行文件路径。")
    raw = str(path).strip()
    if not raw:
        raise BinaryValidationError("llama.cpp 可执行文件路径为空。")
    _reject_unc(raw)
    _reject_dotdot(raw)

    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise BinaryValidationError("llama.cpp 可执行文件必须使用绝对路径。")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise BinaryValidationError(f"llama.cpp 可执行文件不存在：{candidate}") from exc
    except OSError as exc:
        raise BinaryValidationError(
            f"无法解析 llama.cpp 可执行文件路径：{candidate}（{exc}）") from exc

    if not _is_regular_file(resolved):
        raise BinaryValidationError(f"llama.cpp 可执行文件必须是普通文件：{resolved}")
    if not _name_allowed(resolved.name, allowed_names):
        raise BinaryValidationError(
            f"文件名 {resolved.name!r} 不在 llama.cpp 可执行文件白名单内"
            "（llama-server、llama-cli、main、server 或带版本后缀的同名文件）。"
        )

    detected = detect_format(resolved)
    if detected is None:
        raise BinaryValidationError(f"文件不是可执行二进制：{resolved}")
    expected = _expected_formats()
    if detected not in expected:
        raise BinaryValidationError(
            f"llama.cpp 可执行文件格式为 {detected}，当前平台需要 {'/'.join(expected)}。"
        )

    try:
        size = resolved.stat().st_size
        digest = _digest_first_mib(resolved)
    except OSError as exc:
        raise BinaryValidationError(f"无法读取 llama.cpp 可执行文件：{resolved}（{exc}）") from exc

    return BinarySpec(
        resolved_path=resolved,
        name=resolved.name,
        size=size,
        digest=digest,
        format=detected,
    )
