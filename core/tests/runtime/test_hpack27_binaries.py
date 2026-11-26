"""HPACK-27: llama.cpp binary validation on real files.

The positive case is a real native executable (a copy of the running
interpreter, renamed like a llama.cpp release artifact) — not a fake. All
negative cases are real bytes on disk: text renamed to ``llama-server.exe``,
a directory, a ``b"MZ fake"`` pseudo-PE, an allowlist miss, ``..`` and UNC
paths. Format sniffing for the POSIX branches is exercised on real headers
without executing them.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path

import pytest

from atlas.engine.local_runtime.binaries import (
    ALLOWED_BINARY_NAMES,
    BinaryValidationError,
    _name_allowed,
    detect_format,
    validate_llama_binary,
)

pytestmark = pytest.mark.unit


def _real_binary(tmp_path: Path, name: str = "llama-server.exe") -> Path:
    target = tmp_path / name
    shutil.copyfile(sys.executable, target)
    return target


def _expected_platform_formats() -> tuple[str, ...]:
    if os.name == "nt":
        return ("pe",)
    if sys.platform == "darwin":
        return ("macho",)
    return ("elf",)


def test_accepts_copy_of_real_executable_as_llama_server(tmp_path: Path) -> None:
    path = _real_binary(tmp_path)
    spec = validate_llama_binary(path)
    assert spec.format in _expected_platform_formats()
    assert spec.resolved_path == path.resolve()
    assert spec.resolved_path.is_absolute()
    assert spec.name == path.name
    assert spec.size == path.stat().st_size


def test_facts_digest_and_size_are_correct(tmp_path: Path) -> None:
    path = _real_binary(tmp_path)
    spec = validate_llama_binary(path)
    expected = hashlib.sha256()
    with open(path, "rb") as handle:
        expected.update(handle.read(1 << 20))
    assert spec.digest == expected.hexdigest()
    assert spec.size == os.stat(path).st_size
    facts = spec.to_dict()
    assert facts["digest"] == spec.digest
    assert facts["size"] == spec.size
    assert facts["format"] == spec.format
    assert str(path.resolve()) == facts["resolved_path"]


def test_rejects_text_file_named_like_binary(tmp_path: Path) -> None:
    path = tmp_path / "llama-server.exe"
    path.write_text("#!/bin/sh\nexec true\n", encoding="utf-8")
    with pytest.raises(BinaryValidationError, match="不是可执行二进制"):
        validate_llama_binary(path)


def test_rejects_directory_even_with_allowed_name(tmp_path: Path) -> None:
    directory = tmp_path / "llama-server.exe"
    directory.mkdir()
    with pytest.raises(BinaryValidationError, match="普通文件"):
        validate_llama_binary(directory)


def test_rejects_fake_mz_header(tmp_path: Path) -> None:
    path = tmp_path / "llama-server.exe"
    path.write_bytes(b"MZ fake")
    with pytest.raises(BinaryValidationError, match="不是可执行二进制"):
        validate_llama_binary(path)


def test_rejects_mz_header_without_pe_signature(tmp_path: Path) -> None:
    header = bytearray(64)
    header[0:2] = b"MZ"
    header[0x3C:0x40] = (0x40).to_bytes(4, "little")  # e_lfanew → EOF
    path = tmp_path / "llama-server.exe"
    path.write_bytes(bytes(header))
    assert detect_format(path) is None
    with pytest.raises(BinaryValidationError, match="不是可执行二进制"):
        validate_llama_binary(path)


def test_rejects_name_outside_allowlist(tmp_path: Path) -> None:
    path = _real_binary(tmp_path, "evil.exe")
    with pytest.raises(BinaryValidationError, match="白名单"):
        validate_llama_binary(path)
    assert "llama-server" in ALLOWED_BINARY_NAMES


def test_accepts_versioned_release_name(tmp_path: Path) -> None:
    path = _real_binary(tmp_path, "llama-server-b6000.exe")
    spec = validate_llama_binary(path)
    assert spec.name == "llama-server-b6000.exe"


def test_accepts_cli_and_source_tree_names(tmp_path: Path) -> None:
    for name in ("llama-cli.exe", "main.exe", "server.exe"):
        path = _real_binary(tmp_path, name)
        assert validate_llama_binary(path).name == name


def test_rejects_dotdot_component(tmp_path: Path) -> None:
    path = _real_binary(tmp_path)
    sneaky = str(tmp_path / "sub" / ".." / path.name)
    with pytest.raises(BinaryValidationError, match=r"\.\."):
        validate_llama_binary(sneaky)


def test_rejects_unc_network_path() -> None:
    with pytest.raises(BinaryValidationError, match="UNC"):
        validate_llama_binary(r"\\server\share\llama-server.exe")


def test_rejects_relative_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _real_binary(tmp_path)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(BinaryValidationError, match="绝对路径"):
        validate_llama_binary("llama-server.exe")


def test_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(BinaryValidationError, match="不存在"):
        validate_llama_binary(tmp_path / "llama-server.exe")


def test_posix_formats_are_sniffed_without_execution(tmp_path: Path) -> None:
    elf = tmp_path / "elf-sample"
    elf.write_bytes(b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 60)
    assert detect_format(elf) == "elf"

    macho = tmp_path / "macho-sample"
    macho.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 60)
    assert detect_format(macho) == "macho"

    # The platform gate itself: Windows accepts only PE, POSIX accepts ELF/Mach-O.
    gate = tmp_path / "server.exe"
    gate.write_bytes(b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 60)
    if os.name == "nt":
        with pytest.raises(BinaryValidationError, match="当前平台需要 pe"):
            validate_llama_binary(gate)
    else:
        assert validate_llama_binary(gate).format == "elf"


def test_allowlist_override_is_honoured(tmp_path: Path) -> None:
    path = _real_binary(tmp_path, "custom-engine.exe")
    with pytest.raises(BinaryValidationError):
        validate_llama_binary(path)
    spec = validate_llama_binary(path, allowed_names=("custom-engine.exe",))
    assert spec.name == "custom-engine.exe"


def test_symlink_to_outside_allowlist_is_rejected(tmp_path: Path) -> None:
    target = _real_binary(tmp_path, "evil-target.exe")
    link = tmp_path / "llama-server.exe"
    if os.name == "nt":
        # File symlinks need developer mode on Windows. Assert the underlying
        # resolved-name policy directly: validation is keyed on the resolved
        # file name, never on the name the link was given.
        assert _name_allowed("llama-server.exe", None)
        assert not _name_allowed(target.name, None)
        try:
            link.symlink_to(target)
        except OSError:
            return
    else:
        link.symlink_to(target)
    try:
        with pytest.raises(BinaryValidationError, match="白名单"):
            validate_llama_binary(link)
    finally:
        if link.exists() or link.is_symlink():
            link.unlink()
