"""Shared helpers for the Atlas PDF skill scripts.

The module centralises the behaviour every script needs: dependency checks
with actionable pip hints, atomic output replacement, page-range parsing and
small PDF/ReportLab utilities.  It contains no CLI entry point of its own.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, NoReturn


class ScriptError(Exception):
    """A user-actionable error that the CLI should print without a traceback."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def run(main: Callable[[], int]) -> int:
    """Execute a script's main function with concise error handling."""

    try:
        return main()
    except ScriptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1
    except Exception as exc:
        if os.environ.get("PDF_SKILL_DEBUG"):
            raise
        print(f"error: {exc}", file=sys.stderr)
        return 1


def require(module_name: str, pip_name: str | None = None, purpose: str = "") -> ModuleType:
    """Import a third-party module or exit with an executable pip hint."""

    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        package = pip_name or module_name
        detail = f" ({purpose})" if purpose else ""
        raise ScriptError(
            f"missing dependency '{package}'{detail}.\n"
            f"Install it with:\n    \"{sys.executable}\" -m pip install {package}",
            exit_code=2,
        ) from exc


def ensure_parent(path: str | os.PathLike[str]) -> Path:
    """Create the output parent directory and return the normalised path."""

    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def atomic_write_bytes(path: str | os.PathLike[str], data: bytes) -> Path:
    """Write *data* to *path* atomically (same-directory temp file + replace)."""

    target = ensure_parent(path)
    with atomic_binary_writer(target) as handle:
        handle.write(data)
    return target


@contextlib.contextmanager
def atomic_binary_writer(path: str | os.PathLike[str]) -> Iterator[BinaryIO]:
    """Yield a binary file object that is promoted to *path* on success."""

    target = ensure_parent(path)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def atomic_text_writer(
    path: str | os.PathLike[str], encoding: str = "utf-8", newline: str = ""
) -> Iterator[Any]:
    """Yield a text file object that is promoted to *path* on success."""

    with atomic_binary_writer(path) as binary:
        wrapper = io.TextIOWrapper(binary, encoding=encoding, newline=newline)
        try:
            yield wrapper
            wrapper.flush()
        finally:
            wrapper.detach()


@contextlib.contextmanager
def atomic_path(path: str | os.PathLike[str], suffix: str = ".pdf") -> Iterator[Path]:
    """Yield a temporary path that replaces *path* when the block succeeds."""

    target = ensure_parent(path)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=suffix, dir=str(target.parent)
    )
    os.close(fd)
    try:
        yield Path(tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def open_pdf(path: str | os.PathLike[str], password: str | None = None) -> Any:
    """Open a PDF with pypdf, handling missing files and encryption."""

    pypdf = require("pypdf", "pypdf", "PDF processing")
    source = Path(path).expanduser()
    if not source.exists():
        raise ScriptError(f"input PDF not found: {source}")
    if source.is_dir():
        raise ScriptError(f"input path is a directory, not a PDF: {source}")
    try:
        reader = pypdf.PdfReader(str(source))
    except Exception as exc:  # pypdf raises several exception types
        raise ScriptError(f"cannot read PDF '{source}': {exc}") from exc

    if reader.is_encrypted:
        if not password:
            raise ScriptError(f"'{source}' is encrypted; pass --password")
        try:
            result = reader.decrypt(password)
        except Exception as exc:
            raise ScriptError(f"cannot decrypt '{source}': {exc}") from exc
        if not result:
            raise ScriptError(f"incorrect password for '{source}'")
    return reader


def write_pdf(writer: Any, path: str | os.PathLike[str]) -> Path:
    """Write a pypdf writer to *path* atomically."""

    target = ensure_parent(path)
    with atomic_binary_writer(target) as handle:
        writer.write(handle)
    return target


def parse_pages(
    spec: str | None,
    page_count: int,
    *,
    flag: str = "--pages",
) -> list[int]:
    """Parse a 1-based page selection such as ``1-3,7`` into 0-based indexes."""

    if page_count <= 0:
        raise ScriptError("input PDF has no pages")
    if spec is None or not str(spec).strip() or str(spec).strip().lower() in {"all", "*"}:
        return list(range(page_count))

    pages: list[int] = []
    for token in str(spec).split(","):
        token = token.strip()
        if not token:
            continue
        if token.isdigit():
            start = end = int(token)
        else:
            match = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", token)
            if not match or (not match.group(1) and not match.group(2)):
                raise ScriptError(
                    f"invalid {flag} entry '{token}' (expected e.g. 1-3,7)"
                )
            start = int(match.group(1)) if match.group(1) else 1
            end = int(match.group(2)) if match.group(2) else page_count
        if start < 1 or end > page_count or start > end:
            raise ScriptError(
                f"{flag} entry '{token}' is out of range "
                f"(document has {page_count} page{'s' if page_count != 1 else ''})"
            )
        for number in range(start, end + 1):
            index = number - 1
            if index not in pages:
                pages.append(index)
    if not pages:
        raise ScriptError(f"{flag} selects no pages")
    return pages


def resolve_page_size(value: Any = "A4", orientation: str = "portrait") -> tuple[float, float]:
    """Resolve a page-size name, ``[width, height]`` pair, or tuple."""

    require("reportlab", "reportlab", "PDF generation")
    from reportlab.lib.pagesizes import (
        A3,
        A4,
        A5,
        LEGAL,
        LETTER,
        TABLOID,
        landscape,
        portrait,
    )

    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ScriptError("page_size must be [width, height]")
        try:
            width, height = float(value[0]), float(value[1])
        except (TypeError, ValueError) as exc:
            raise ScriptError("page_size width and height must be numbers") from exc
        if width <= 0 or height <= 0:
            raise ScriptError("page_size width and height must be positive")
    else:
        key = str(value or "A4").strip().upper().replace(" ", "")
        sizes = {
            "A3": A3,
            "A4": A4,
            "A5": A5,
            "LETTER": LETTER,
            "LEGAL": LEGAL,
            "TABLOID": TABLOID,
        }
        if key not in sizes:
            raise ScriptError(
                f"unknown page_size '{value}' (use A3, A4, A5, LETTER, LEGAL, "
                "TABLOID or [width, height])"
            )
        width, height = sizes[key]

    if str(orientation).lower().startswith("land"):
        return landscape((width, height))
    return portrait((width, height))


def resolve_margins(value: Any = None, default: float = 54.0) -> dict[str, float]:
    """Resolve a margin scalar or mapping into top/right/bottom/left points."""

    if value is None:
        value = default
    if isinstance(value, (int, float)):
        amount = float(value)
        if amount < 0:
            raise ScriptError("margins must be non-negative")
        return {"top": amount, "right": amount, "bottom": amount, "left": amount}
    if isinstance(value, dict):
        result: dict[str, float] = {}
        for side in ("top", "right", "bottom", "left"):
            try:
                result[side] = float(value.get(side, default))
            except (TypeError, ValueError) as exc:
                raise ScriptError(f"margin '{side}' must be a number") from exc
            if result[side] < 0:
                raise ScriptError(f"margin '{side}' must be non-negative")
        return result
    raise ScriptError("margins must be a number or an object with top/right/bottom/left")


_CJK_RE = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U0002ffff]")
_REGISTERED_FONTS: dict[str, str] = {}
_STANDARD_FONTS = {
    "Helvetica",
    "Helvetica-Bold",
    "Helvetica-Oblique",
    "Helvetica-BoldOblique",
    "Times-Roman",
    "Times-Bold",
    "Times-Italic",
    "Times-BoldItalic",
    "Courier",
    "Courier-Bold",
    "Courier-Oblique",
    "Courier-BoldOblique",
}


def contains_cjk(text: str) -> bool:
    """Return True when *text* contains CJK characters."""

    return bool(_CJK_RE.search(text or ""))


def resolve_font(spec: str | None = None, text: str = "", bold: bool = False) -> str:
    """Return a usable ReportLab font name, registering a TTF/CID font if needed."""

    require("reportlab", "reportlab", "PDF generation")
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    if spec:
        candidate = Path(spec).expanduser()
        if candidate.is_file():
            key = str(candidate.resolve())
            if key not in _REGISTERED_FONTS:
                name = f"PDFSkillFont{len(_REGISTERED_FONTS)}"
                try:
                    pdfmetrics.registerFont(TTFont(name, str(candidate)))
                except Exception as exc:
                    raise ScriptError(f"cannot load font file '{candidate}': {exc}") from exc
                _REGISTERED_FONTS[key] = name
            return _REGISTERED_FONTS[key]
        if spec in _STANDARD_FONTS:
            return spec
        try:
            pdfmetrics.getFont(spec)
            return spec
        except Exception as exc:
            raise ScriptError(
                f"unknown font '{spec}' (use a standard font name or a .ttf path)"
            ) from exc

    if contains_cjk(text):
        if "STSong-Light" not in _REGISTERED_FONTS:
            try:
                pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            except Exception as exc:
                raise ScriptError(f"cannot register CJK font STSong-Light: {exc}") from exc
            _REGISTERED_FONTS["STSong-Light"] = "STSong-Light"
        return "STSong-Light"

    if bold:
        return "Helvetica-Bold"
    return "Helvetica"


def bold_variant(font_name: str) -> str:
    """Return a bold companion for a standard font, or the same font id."""

    mapping = {
        "Helvetica": "Helvetica-Bold",
        "Times-Roman": "Times-Bold",
        "Courier": "Courier-Bold",
    }
    return mapping.get(font_name, font_name)


def jsonable(value: Any) -> Any:
    """Convert pypdf objects into JSON-serialisable primitives."""

    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def fail(message: str, exit_code: int = 1) -> NoReturn:
    """Raise a ScriptError; kept as a shorthand for scripts."""

    raise ScriptError(message, exit_code)
