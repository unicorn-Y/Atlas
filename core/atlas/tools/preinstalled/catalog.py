"""Catalog of tools Atlas can download and manage under its data directory.

A catalog entry is intentionally declarative: name, version, download URL and
archive file name, optional SHA-256, extraction layout, executable (detection
command) and the relative directories that should be added to ``PATH``.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlparse

__all__ = [
    "CatalogError",
    "PreinstalledToolSpec",
    "default_catalog",
    "validate_catalog",
    "validate_download_url",
]

_SAFE_TOOL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,200}$")
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_ARCHIVE_FORMATS = frozenset({"zip", "tar.gz"})
_PLATFORMS = frozenset({"win32", "darwin", "linux"})

DEFAULT_CDN_BASE_URL = "https://cdn-zcode.z.ai/zcode/preinstalled-tools"
CDN_ENV_VAR = "ATLAS_PREINSTALLED_TOOLS_BASE_URL"


class CatalogError(ValueError):
    """The preinstalled-tool catalog is invalid or unsafe."""


def _require_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{field_name} 不能为空")
    if "\x00" in value:
        raise CatalogError(f"{field_name} 不能包含 NUL 字符")
    return value


def _validate_relative_path(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if allow_empty and value in {"", "."}:
        return ""
    text = _require_text(value, field_name)
    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise CatalogError(f"{field_name} 必须是相对路径：{text!r}")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"..", "."} for part in parts):
        raise CatalogError(f"{field_name} 包含不安全的路径片段：{text!r}")
    return normalized


def validate_download_url(url: object) -> str:
    """Return *url* when it is a credential-free HTTPS URL, else raise."""
    text = _require_text(url, "download_url")
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https":
        raise CatalogError(f"下载 URL 必须使用 https，收到：{parsed.scheme or '(空)'}")
    if not parsed.hostname:
        raise CatalogError(f"下载 URL 缺少主机名：{text!r}")
    if parsed.username or parsed.password:
        raise CatalogError("下载 URL 不能内嵌用户名或密码")
    return text


@dataclass(frozen=True)
class PreinstalledToolSpec:
    """One managed tool version and its download/extraction contract."""

    name: str
    display_name: str
    version: str
    url: str
    filename: str
    sha256: str | None = None
    size_bytes: int | None = None
    archive_format: str = "zip"
    strip_components: int = 0
    executable: str = ""
    detect_args: tuple[str, ...] = ("--version",)
    path_entries: tuple[str, ...] = ("bin",)
    description: str = ""
    homepage: str | None = None
    platforms: tuple[str, ...] = ("win32",)
    arch: str = "x64"
    env: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def supports(self, platform: str | None = None) -> bool:
        return (platform or sys.platform) in self.platforms

    @property
    def resource_id(self) -> str:
        platform = self.platforms[0] if len(self.platforms) == 1 else "any"
        return f"{self.name}-{self.version}-{platform}-{self.arch}"


def _validate_spec(spec: PreinstalledToolSpec) -> None:
    if not isinstance(spec, PreinstalledToolSpec):
        raise CatalogError(f"catalog 条目必须是 PreinstalledToolSpec，收到 {type(spec).__name__}")
    if not _SAFE_TOOL_NAME.fullmatch(spec.name):
        raise CatalogError(
            f"工具名不合法：{spec.name!r}（仅允许小写字母、数字、点、下划线、连字符）"
        )
    _require_text(spec.display_name, f"{spec.name}.display_name")
    if not _SAFE_VERSION.fullmatch(spec.version):
        raise CatalogError(f"{spec.name}.version 不合法：{spec.version!r}")
    validate_download_url(spec.url)
    filename = _require_text(spec.filename, f"{spec.name}.filename")
    if (
        filename != os.path.basename(filename)
        or "\\" in filename
        or not _SAFE_FILENAME.fullmatch(filename)
    ):
        raise CatalogError(f"{spec.name}.filename 必须是安全的纯文件名：{filename!r}")
    if spec.sha256 is not None and not _SHA256.fullmatch(spec.sha256):
        raise CatalogError(f"{spec.name}.sha256 必须是 64 位十六进制字符串")
    if spec.size_bytes is not None:
        if (
            isinstance(spec.size_bytes, bool)
            or not isinstance(spec.size_bytes, int)
            or spec.size_bytes <= 0
        ):
            raise CatalogError(f"{spec.name}.size_bytes 必须是正整数")
    if spec.archive_format not in _ARCHIVE_FORMATS:
        raise CatalogError(f"{spec.name}.archive_format 仅支持 {sorted(_ARCHIVE_FORMATS)}")
    if (
        isinstance(spec.strip_components, bool)
        or not isinstance(spec.strip_components, int)
        or spec.strip_components < 0
    ):
        raise CatalogError(f"{spec.name}.strip_components 必须是非负整数")
    if spec.executable:
        _validate_relative_path(spec.executable, f"{spec.name}.executable")
    if not spec.path_entries:
        raise CatalogError(f"{spec.name}.path_entries 至少需要一项")
    for entry in spec.path_entries:
        _validate_relative_path(entry, f"{spec.name}.path_entries", allow_empty=True)
    if not spec.detect_args:
        raise CatalogError(f"{spec.name}.detect_args 至少需要一项")
    for argument in spec.detect_args:
        _require_text(argument, f"{spec.name}.detect_args")
    if not spec.platforms:
        raise CatalogError(f"{spec.name}.platforms 不能为空")
    for platform in spec.platforms:
        if platform not in _PLATFORMS:
            raise CatalogError(f"{spec.name}.platforms 含未知平台：{platform!r}")
    if not _SAFE_VERSION.fullmatch(spec.arch):
        raise CatalogError(f"{spec.name}.arch 不合法：{spec.arch!r}")
    if spec.homepage is not None:
        _require_text(spec.homepage, f"{spec.name}.homepage")
    for variable in spec.env:
        if (
            not isinstance(variable, tuple)
            or len(variable) != 2
            or not isinstance(variable[0], str)
            or not isinstance(variable[1], str)
        ):
            raise CatalogError(f"{spec.name}.env 必须是 (name, value) 字符串对")


def validate_catalog(catalog: Iterable[PreinstalledToolSpec]) -> tuple[PreinstalledToolSpec, ...]:
    """Validate every entry and reject duplicate tool names."""
    specs = tuple(catalog)
    seen: set[str] = set()
    for spec in specs:
        _validate_spec(spec)
        if spec.name in seen:
            raise CatalogError(f"catalog 中工具名重复：{spec.name}")
        seen.add(spec.name)
    return specs


def _cdn_base_url() -> str:
    return os.environ.get(CDN_ENV_VAR, DEFAULT_CDN_BASE_URL).rstrip("/")


def default_catalog(
    *,
    base_url: str | None = None,
    platform: str | None = None,
    arch: str | None = None,
) -> tuple[PreinstalledToolSpec, ...]:
    """The five tools shipped by the desktop preinstalled-tools contract.

    ``platform`` defaults to the current platform; entries for other platforms
    are filtered out, leaving an empty catalog rather than unusable targets.
    """
    base = (base_url or _cdn_base_url()).rstrip("/")
    specs = (
        PreinstalledToolSpec(
            name="python",
            display_name="Python",
            version="3.12.16",
            url=f"{base}/python-3.12.16-windows-x64-r1.zip",
            filename="python-3.12.16-windows-x64-r1.zip",
            archive_format="zip",
            executable="python.exe",
            detect_args=("-c", "import sys; print(sys.version.split()[0])"),
            path_entries=("",),
            description="Atlas 受管的 Python 运行时，供技能与脚本使用。",
            homepage="https://www.python.org/",
            platforms=("win32",),
            arch="x64",
        ),
        PreinstalledToolSpec(
            name="qpdf",
            display_name="qpdf",
            version="12.4.2",
            url=f"{base}/qpdf-12.4.2-windows-x64-r1.zip",
            filename="qpdf-12.4.2-windows-x64-r1.zip",
            archive_format="zip",
            executable="bin/qpdf.exe",
            detect_args=("--version",),
            path_entries=("bin",),
            description="PDF 结构转换与修复工具。",
            homepage="https://qpdf.sourceforge.io/",
            platforms=("win32",),
            arch="x64",
        ),
        PreinstalledToolSpec(
            name="pandoc",
            display_name="Pandoc",
            version="3.1.12.2",
            url=f"{base}/pandoc-3.1.12.2-windows-x64-r1.zip",
            filename="pandoc-3.1.12.2-windows-x64-r1.zip",
            archive_format="zip",
            executable="pandoc.exe",
            detect_args=("--version",),
            path_entries=("",),
            description="文档格式转换工具。",
            homepage="https://pandoc.org/",
            platforms=("win32",),
            arch="x64",
        ),
        PreinstalledToolSpec(
            name="poppler",
            display_name="Poppler",
            version="26.10.0",
            url=f"{base}/poppler-26.10.0-windows-x64-r2.zip",
            filename="poppler-26.10.0-windows-x64-r2.zip",
            archive_format="zip",
            executable="bin/pdftoppm.exe",
            detect_args=("-v",),
            path_entries=("bin",),
            description="PDF 渲染与文本提取工具集（pdftoppm/pdftotext/pdfinfo）。",
            homepage="https://poppler.freedesktop.org/",
            platforms=("win32",),
            arch="x64",
        ),
        PreinstalledToolSpec(
            name="libreoffice",
            display_name="LibreOffice",
            version="26.8.1",
            url=f"{base}/libreoffice-26.8.1-windows-x64-r2.zip",
            filename="libreoffice-26.8.1-windows-x64-r2.zip",
            archive_format="zip",
            executable="program/soffice.exe",
            detect_args=("--version",),
            path_entries=("program",),
            description="文档/表格/演示文稿的无头转换运行时。",
            homepage="https://www.libreoffice.org/",
            platforms=("win32",),
            arch="x64",
        ),
    )
    selected_platform = platform or sys.platform
    selected_arch = (arch or "x64").lower()
    return tuple(
        spec
        for spec in specs
        if selected_platform in spec.platforms and spec.arch.lower() == selected_arch
    )
