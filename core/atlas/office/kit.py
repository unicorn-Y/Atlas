"""Unified Office kit: convert, recalculate, render page images, and inspect.

This is the Atlas counterpart of the DSH ``packages/document/office-kit``
service. One place owns the orchestration and the contracts:

* :func:`convert` — one document to one output format (PDF, OOXML, ODF, CSV);
* :func:`recalculate` — refresh a workbook's cached formula values with
  LibreOffice first, Excel COM second, and a machine-readable
  ``engine_unavailable`` (with every probed path) when neither exists;
* :func:`render_images` — render selected pages/slides of one document (or every
  page) to PNG, write a manifest, and enforce output-root and timeout rules;
* :func:`inspect` — document shape plus engine availability, formula and
  cached-value counts, and formula error cells.

Every public call returns a dict instead of raising for expected failures::

    {"status": "ok", ...}                     # success
    {"status": "error", "code": "...", ...}   # classified failure

Stable error codes (wire values, mirroring the DSH ``OfficeKitErrorCode`` set
where it fits): ``invalid_path``, ``input_missing``, ``unsupported_format``,
``invalid_request``, ``engine_unavailable``, ``timeout``, ``invalid_document``,
``invalid_output``, ``output_exists``, ``output_too_large``, ``failed``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.office import engine, preview

DEFAULT_DPI = 150
MAX_DPI = 300
MIN_DPI = 24
DEFAULT_MAX_PAGES = 50
DEFAULT_TIMEOUT_SECONDS = 180.0
DEFAULT_MAX_IMAGE_BYTES = 64 * 1024 * 1024

_RECALC_INPUTS = frozenset({".xls", ".xlsx", ".ods"})
_RECALC_FORMATS = frozenset({"xlsx", "ods"})
_RENDER_INPUTS = frozenset({
    ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp", ".pdf",
})
_INSPECT_INPUTS = frozenset({
    ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp", ".pdf",
})
_CONVERT_INPUTS = _RENDER_INPUTS | frozenset({".rtf", ".csv"})

_FORMULA_ERROR = re.compile(
    r"^#(?:NULL!|DIV/0!|VALUE!|REF!|NAME\?|NUM!|N/A|GETTING_DATA|SPILL!|CALC!|FIELD!"
    r"|BLOCKED!|UNKNOWN!|CONNECT!)"
)
_UNSAFE_STEM = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class _EngineUnavailableError(RuntimeError):
    """The machine has no usable engine for the requested operation."""


class _EngineFailureError(RuntimeError):
    """An engine ran but did not produce a usable output."""


class _EngineTimeoutError(RuntimeError):
    """The engine exceeded its deadline."""


class OfficeKitError(ValueError):
    """A classified request failure raised inside the kit (never crosses the API boundary)."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"status": "error", "code": code, "message": message, **extra}


def _stem(path: Path) -> str:
    cleaned = _UNSAFE_STEM.sub("_", path.stem).strip().strip(".")
    return (cleaned[:80] or "document")


# --------------------------------------------------------------------------- #
# Path boundary
# --------------------------------------------------------------------------- #


def _resolved_root(root: str | os.PathLike[str]) -> Path:
    base = Path(root).expanduser()
    if not base.is_absolute():
        raise OfficeKitError("invalid_path", f"root must be an absolute directory: {root}")
    resolved = base.resolve()
    if not resolved.is_dir():
        raise OfficeKitError("invalid_path", f"root is not an existing directory: {root}")
    return resolved


def _resolve_in_root(root: Path, value: str | os.PathLike[str], *, label: str) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute() and any(part == ".." for part in raw.parts):
        raise OfficeKitError("invalid_path", f"{label} must not contain '..': {value}")
    candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise OfficeKitError("invalid_path", f"{label} escapes the allowed root: {value}")
    return candidate


def _resolve_free(value: str | os.PathLike[str], *, label: str) -> Path:
    raw = Path(value).expanduser()
    if any(part == ".." for part in raw.parts):
        raise OfficeKitError("invalid_path", f"{label} must not contain '..': {value}")
    return raw.resolve()


def _source_path(source: str | os.PathLike[str], root: str | None, allowed: frozenset[str]) -> Path:
    if root is not None:
        candidate = _resolve_in_root(_resolved_root(root), source, label="source path")
    else:
        candidate = _resolve_free(source, label="source path")
    if not candidate.is_file():
        raise OfficeKitError("input_missing", f"source file not found: {candidate}")
    suffix = candidate.suffix.casefold()
    if suffix not in allowed:
        raise OfficeKitError(
            "unsupported_format",
            f"unsupported input format '{suffix or '(none)'}'; "
            f"accepted: {', '.join(sorted(allowed))}",
            supported=sorted(allowed),
        )
    return candidate


def _output_dir(source: Path, out_dir: str | None, root: str | None) -> Path:
    if out_dir is None:
        destination = source.parent
    elif root is not None:
        destination = _resolve_in_root(_resolved_root(root), out_dir, label="output directory")
    else:
        destination = _resolve_free(out_dir, label="output directory")
    if destination.exists() and not destination.is_dir():
        raise OfficeKitError("invalid_path", f"output directory is a file: {destination}")
    return destination


# --------------------------------------------------------------------------- #
# Engine probing
# --------------------------------------------------------------------------- #


def _native_pdf_tools() -> list[dict[str, Any]]:
    """Report and order the PDF rasterisers the kit can actually use."""
    attempts: list[dict[str, Any]] = []
    for module in ("pypdfium2", "fitz"):
        try:
            __import__(module)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            attempts.append({"tool": module, "available": False, "reason": str(exc)})
        else:
            attempts.append({"tool": module, "available": True})
    binary = shutil.which("pdftoppm")
    attempts.append({"tool": "pdftoppm", "available": binary is not None, "binary": binary})
    return attempts


def probe_engines() -> dict[str, Any]:
    """Every engine lookup used by conversion, recalculation, and rendering."""
    excel_available, excel_reason = engine.excel_com_available()
    pdf_tools = _native_pdf_tools()
    return {
        "libreoffice": engine.probe(),
        "excel_com": {
            "engine": "excel-com",
            "available": excel_available,
            "reason": excel_reason,
        },
        "pdf_rasterizer": {
            "engine": next((item["tool"] for item in pdf_tools if item["available"]), None),
            "available": any(item["available"] for item in pdf_tools),
            "attempts": pdf_tools,
        },
    }


# --------------------------------------------------------------------------- #
# Workbook scanning and verification
# --------------------------------------------------------------------------- #


def _workbook_scan(path: Path) -> dict[str, Any]:
    """Read formula cells, their cached values, and formula error cells with openpyxl."""
    from openpyxl import load_workbook

    formulas: dict[tuple[str, str], str] = {}
    workbook = load_workbook(path, data_only=False, read_only=True)
    try:
        sheet_names = [str(name) for name in workbook.sheetnames]
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if isinstance(value, str) and value.startswith("="):
                        formulas[(str(sheet.title), str(cell.coordinate))] = value
    finally:
        workbook.close()
    cached: dict[tuple[str, str], Any] = {}
    errors: list[dict[str, str]] = []
    workbook = load_workbook(path, data_only=True, read_only=True)
    try:
        for sheet in workbook.worksheets:
            name = str(sheet.title)
            for row in sheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if value is None:
                        # Read-only rows pad with EmptyCell objects that have no coordinate.
                        continue
                    key = (name, str(cell.coordinate))
                    if key in formulas:
                        cached[key] = value
                    if isinstance(value, str) and _FORMULA_ERROR.match(value):
                        errors.append({"sheet": name, "cell": str(cell.coordinate), "value": value})
    finally:
        workbook.close()
    return {
        "sheets": sheet_names,
        "formulas": formulas,
        "cached": cached,
        "errors": errors,
        "cached_formula_cells": sum(1 for value in cached.values() if value is not None),
    }


def _verify_recalculation(source: Path, output: Path) -> dict[str, Any]:
    """Compare cached formula results before and after an engine recalculation."""
    if output.suffix.casefold() != ".xlsx":
        return {
            "reader": None,
            "skipped": True,
            "reason": f"read-back verification supports .xlsx outputs, not {output.suffix}",
            "formula_cells": 0,
            "updated": 0,
            "errors": [],
        }
    try:
        after = _workbook_scan(output)
        if source.suffix.casefold() == ".xlsx":
            before = _workbook_scan(source)
            before_cached = before["cached"]
            before_formulas = before["formulas"]
        else:
            before_cached = {}
            before_formulas = after["formulas"]
    except Exception as exc:  # noqa: BLE001 - any parser failure makes the output unusable
        raise _EngineFailureError(f"recalculated workbook could not be read back: {exc}") from exc
    updated = sum(
        1
        for key, value in after["cached"].items()
        if value is not None and value != before_cached.get(key)
    )
    return {
        "reader": "openpyxl",
        "skipped": False,
        "formula_cells": len(after["formulas"]),
        "formulas_preserved": set(after["formulas"]) == set(before_formulas),
        "cached_before": sum(1 for value in before_cached.values() if value is not None),
        "cached_after": after["cached_formula_cells"],
        "updated": updated,
        "errors": after["errors"],
    }


# --------------------------------------------------------------------------- #
# Conversion
# --------------------------------------------------------------------------- #


_CONVERT_CODE_MAP = {
    "input-missing": "input_missing",
    "unsupported-output": "unsupported_format",
    "output-exists": "output_exists",
    "sheet-unsupported": "invalid_request",
    "sheet-not-found": "invalid_request",
    "engine-missing": "engine_unavailable",
    "timeout": "timeout",
    "failed": "failed",
}


def convert(
    source: str | os.PathLike[str],
    *,
    target: str = "pdf",
    out_dir: str | None = None,
    root: str | None = None,
    sheet: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Export ``source`` to ``target`` (its file extension) in ``out_dir``."""
    try:
        src = _source_path(source, root, _CONVERT_INPUTS)
        format_name = target.casefold().lstrip(".")
        if format_name not in engine._CONVERT_TARGETS:
            raise OfficeKitError(
                "unsupported_format",
                f"unsupported output format '{target}'; accepted: "
                f"{', '.join(sorted(engine._CONVERT_TARGETS))}",
            )
        destination_dir = _output_dir(src, out_dir, root)
        destination = destination_dir / f"{_stem(src)}.{format_name}"
        if destination.exists():
            raise OfficeKitError("output_exists", f"output file already exists: {destination}")
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OfficeKitError as exc:
        return _failure(exc.code, str(exc), **exc.details)
    except OSError as exc:
        return _failure("invalid_path", f"output directory could not be created: {exc}")

    probed = probe_engines()
    if not probed["libreoffice"]["available"]:
        return _failure(
            "engine_unavailable",
            "LibreOffice is not installed; conversion needs soffice.",
            source=str(src),
            probed=probed,
        )
    result = engine.convert_to_path(
        str(src), str(destination), sheet=sheet, timeout=int(timeout),
    )
    if not result.get("ok"):
        code = _CONVERT_CODE_MAP.get(str(result.get("code") or "failed"), "failed")
        return _failure(
            code,
            str(result.get("error") or "conversion failed"),
            source=str(src),
            probed=probed,
            detail={key: value for key, value in result.items() if key not in {"ok", "error"}},
        )
    return {
        "status": "ok",
        "engine": "libreoffice",
        "source": str(src),
        "output_path": str(destination),
        "format": format_name,
        "bytes": int(result.get("bytes") or destination.stat().st_size),
        "missing_fonts": list(result.get("missingFonts") or []),
    }


# --------------------------------------------------------------------------- #
# Recalculation
# --------------------------------------------------------------------------- #


def _require_convert(result: dict[str, Any], stage: str) -> Path:
    if result.get("ok"):
        return Path(str(result["path"]))
    message = str(result.get("error") or "conversion failed")
    if "转换超时" in message:
        raise _EngineTimeoutError(message)
    if result.get("available") is False or "未安装 LibreOffice" in message:
        raise _EngineUnavailableError(message)
    raise _EngineFailureError(f"{stage}: {message}")


def _libreoffice_recalculate(
    source: Path, destination: Path, format_name: str, timeout: float,
) -> None:
    """Round-trip through the other spreadsheet family so the engine recomputes.

    LibreOffice refuses ``xlsx -> xlsx`` into the same directory, and a plain
    same-format export can reuse cached values. A same-format recalculation
    (``.xlsx -> .xlsx``) therefore pivots through ods; an ods source pivots
    through xlsx. A cross-format request already changes the container, so one
    export is enough and the output keeps the requested format.
    """
    source_suffix = source.suffix.casefold()
    if format_name == "xlsx":
        pivot: str | None = "ods"
    elif source_suffix == ".ods":
        pivot = "xlsx"
    else:
        pivot = None
    with tempfile.TemporaryDirectory(prefix="atlas-lo-recalc-a-") as first_dir:
        if pivot is None:
            produced = _require_convert(
                engine.convert(str(source), target=format_name, out_dir=first_dir,
                                timeout=int(timeout)),
                "recalculation export",
            )
            shutil.move(str(produced), str(destination))
            return
        first = _require_convert(
            engine.convert(str(source), target=pivot, out_dir=first_dir, timeout=int(timeout)),
            "first recalculation step",
        )
        with tempfile.TemporaryDirectory(prefix="atlas-lo-recalc-b-") as second_dir:
            second = _require_convert(
                engine.convert(str(first), target=format_name, out_dir=second_dir,
                                timeout=int(timeout)),
                "second recalculation step",
            )
            shutil.move(str(second), str(destination))


def _excel_com_recalculate(
    source: Path, destination: Path, format_name: str, timeout: float,
) -> None:
    """Recalculate through Excel automation when LibreOffice is absent."""
    available, reason = engine.excel_com_available()
    if not available:
        raise _EngineUnavailableError(reason)
    import win32com.client

    file_format = {"xlsx": 51, "ods": 60}[format_name]
    application = None
    workbook = None
    try:
        application = win32com.client.DispatchEx("Excel.Application")
        application.Visible = False
        application.DisplayAlerts = False
        workbook = application.Workbooks.Open(str(source), UpdateLinks=0)
        application.CalculateFullRebuild()
        workbook.SaveAs(str(destination), FileFormat=file_format)
    except Exception as exc:  # noqa: BLE001 - COM raises dynamic pywintypes errors
        raise _EngineFailureError(f"Excel COM recalculation failed: {exc}") from exc
    finally:
        if workbook is not None:
            with contextlib.suppress(Exception):
                workbook.Close(SaveChanges=False)
        if application is not None:
            with contextlib.suppress(Exception):
                application.Quit()


def recalculate(
    source: str | os.PathLike[str],
    *,
    out_dir: str | None = None,
    root: str | None = None,
    format: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    engines: Mapping[str, Callable[[Path, Path, str, float], None]] | None = None,
) -> dict[str, Any]:
    """Recalculate every formula of one workbook and save the same format.

    Engines are tried in capability order (LibreOffice, then Excel COM). The
    recalculation is verified by reading the output back with ``data_only=True``;
    cells whose cached value appeared or changed are counted in
    ``updated_cells`` and formula error cells are listed in ``errors``.
    ``engines`` injects deterministic backends for tests.
    """
    try:
        src = _source_path(source, root, _RECALC_INPUTS)
        default_format = "xlsx" if src.suffix.casefold() == ".xls" else src.suffix.casefold()[1:]
        format_name = (format or default_format).casefold().lstrip(".")
        if format_name not in _RECALC_FORMATS:
            raise OfficeKitError(
                "invalid_request",
                f"recalculation format must be xlsx or ods, not '{format_name}'",
            )
        destination_dir = _output_dir(src, out_dir, root)
        destination = destination_dir / f"{_stem(src)}-recalculated.{format_name}"
        if destination.exists():
            raise OfficeKitError("output_exists", f"output file already exists: {destination}")
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OfficeKitError as exc:
        return _failure(exc.code, str(exc), **exc.details)
    except OSError as exc:
        return _failure("invalid_path", f"output directory could not be created: {exc}")

    if engines is not None:
        probed: dict[str, Any] = {"injected": sorted(engines)}
        candidates: list[tuple[str, Callable[[Path, Path, str, float], None]]] = list(
            engines.items()
        )
    else:
        probed = probe_engines()
        candidates = []
        if probed["libreoffice"]["available"]:
            candidates.append(("libreoffice", _libreoffice_recalculate))
        if probed["excel_com"]["available"]:
            candidates.append(("excel_com", _excel_com_recalculate))
    if not candidates:
        return _failure(
            "engine_unavailable",
            "每次重算都需要 LibreOffice（soffice）或可用的 Excel COM；两者都未探测到。",
            source=str(src),
            output_path=str(destination),
            probed=probed,
        )

    attempts: list[dict[str, Any]] = []
    for name, backend in candidates:
        try:
            backend(src, destination, format_name, float(timeout))
        except _EngineUnavailableError as exc:
            attempts.append({"engine": name, "code": "engine_unavailable", "message": str(exc)})
            continue
        except _EngineTimeoutError as exc:
            destination.unlink(missing_ok=True)
            return _failure("timeout", str(exc), engine=name, source=str(src),
                            output_path=str(destination), probed=probed)
        except subprocess.TimeoutExpired as exc:
            destination.unlink(missing_ok=True)
            return _failure(
                "timeout",
                f"{name} recalculation exceeded its {timeout}s deadline: {exc}",
                engine=name,
                source=str(src),
                output_path=str(destination),
                probed=probed,
            )
        except (OSError, _EngineFailureError, RuntimeError) as exc:
            destination.unlink(missing_ok=True)
            attempts.append({"engine": name, "code": "failed", "message": str(exc)})
            continue
        if not destination.is_file() or destination.stat().st_size == 0:
            destination.unlink(missing_ok=True)
            attempts.append({
                "engine": name,
                "code": "invalid_output",
                "message": "engine reported success but produced no workbook",
            })
            continue
        try:
            verification = _verify_recalculation(src, destination)
        except _EngineFailureError as exc:
            destination.unlink(missing_ok=True)
            attempts.append({"engine": name, "code": "invalid_output", "message": str(exc)})
            continue
        return {
            "status": "ok",
            "engine": name,
            "source": str(src),
            "output_path": str(destination),
            "format": format_name,
            "bytes": destination.stat().st_size,
            "updated_cells": verification.get("updated", 0),
            "formula_cells": verification.get("formula_cells", 0),
            "errors": verification.get("errors", []),
            "verification": verification,
            "probed": probed,
            "missing_fonts": [],
        }
    code = "engine_unavailable" if attempts and all(
        item["code"] == "engine_unavailable" for item in attempts
    ) else "failed"
    return _failure(
        code,
        "没有引擎能完成重算。",
        source=str(src),
        output_path=str(destination),
        probed=probed,
        attempts=attempts,
    )


# --------------------------------------------------------------------------- #
# Page rendering
# --------------------------------------------------------------------------- #


def _pdf_page_count(path: Path) -> int:
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path), strict=False).pages)
    except Exception as exc:  # noqa: BLE001 - fall through to the other readers
        first_error = exc
    try:
        import pypdfium2

        document = pypdfium2.PdfDocument(str(path))
        try:
            return len(document)
        finally:
            document.close()
    except Exception:  # noqa: BLE001, S110 - fall through to the next reader
        pass
    try:
        import fitz

        with fitz.open(str(path)) as document:
            return int(document.page_count)
    except Exception:  # noqa: BLE001
        raise OfficeKitError(
            "invalid_document", f"PDF page count could not be read: {first_error}"
        ) from first_error


def _png_dimensions(path: Path) -> tuple[int, int]:
    data = path.read_bytes()[:24]
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise OfficeKitError("invalid_output", f"renderer did not produce a PNG: {path}")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


class NativeRenderer:
    """PDF rasterisation with pypdfium2, PyMuPDF, or Poppler's ``pdftoppm``."""

    name = "native"

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self.timeout = float(timeout)
        self.pdfium = None
        self.fitz = None
        self.pdftoppm = None
        for module in ("pypdfium2", "fitz"):
            try:
                imported = __import__(module)
            except (ImportError, OSError, RuntimeError, ValueError, TypeError):
                continue
            if module == "pypdfium2":
                self.pdfium = imported
                self.name = "pypdfium2"
            else:
                self.fitz = imported
                self.name = "pymupdf"
            break
        if self.pdfium is None and self.fitz is None:
            self.pdftoppm = shutil.which("pdftoppm")
            if self.pdftoppm:
                self.name = "pdftoppm"

    def prepare(self, source: Path, scratch: Path) -> Path:
        if source.suffix.casefold() == ".pdf":
            return source
        binary = engine.find_soffice()
        if binary is None:
            raise _EngineUnavailableError(
                "Office 页面渲染需要 LibreOffice 先把文档导出为 PDF；本机未找到 soffice。"
            )
        result = engine.convert(str(source), target="pdf", out_dir=str(scratch),
                                timeout=int(self.timeout))
        return _require_convert(result, "PDF export for rendering")

    def page_count(self, pdf: Path) -> int:
        return _pdf_page_count(pdf)

    def render_page(self, pdf: Path, page: int, dpi: int, out_path: Path) -> tuple[int, int]:
        if self.pdfium is not None:
            document = self.pdfium.PdfDocument(str(pdf))
            try:
                bitmap = document[page - 1].render(scale=dpi / 72)
                image = bitmap.to_pil()
                image.save(str(out_path), format="PNG")
            finally:
                with contextlib.suppress(Exception):
                    document.close()
            return _png_dimensions(out_path)
        if self.fitz is not None:
            with self.fitz.open(str(pdf)) as document:
                pixmap = document[page - 1].get_pixmap(dpi=dpi)
                pixmap.save(str(out_path))
            return _png_dimensions(out_path)
        if self.pdftoppm:
            prefix = out_path.with_suffix("")
            completed = subprocess.run(  # noqa: S603 - fixed binary and argument list
                [self.pdftoppm, "-f", str(page), "-l", str(page), "-r", str(dpi),
                 "-png", "-singlefile", str(pdf), str(prefix)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=self.timeout, check=False,
            )
            if not out_path.is_file():
                detail = (completed.stderr or completed.stdout or "").strip()[:300]
                raise _EngineFailureError(f"pdftoppm did not produce page {page}: {detail}")
            return _png_dimensions(out_path)
        raise _EngineUnavailableError(
            "没有可用的 PDF 光栅化器：pypdfium2、PyMuPDF 和 pdftoppm 均未探测到。"
        )


def _parse_pages(pages: Sequence[int] | str | None) -> list[int] | None:
    if pages is None:
        return None
    if isinstance(pages, str):
        parsed: list[int] = []
        for chunk in pages.split(","):
            chunk = chunk.strip()
            if not chunk:
                raise OfficeKitError("invalid_request", f"invalid page selection: {pages!r}")
            if "-" in chunk:
                start_text, _, end_text = chunk.partition("-")
                try:
                    start, end = int(start_text), int(end_text)
                except ValueError as exc:
                    raise OfficeKitError(
                        "invalid_request", f"invalid page range: {chunk!r}"
                    ) from exc
                if start > end:
                    raise OfficeKitError("invalid_request", f"descending page range: {chunk!r}")
                parsed.extend(range(start, end + 1))
            else:
                try:
                    parsed.append(int(chunk))
                except ValueError as exc:
                    raise OfficeKitError(
                        "invalid_request", f"invalid page number: {chunk!r}"
                    ) from exc
        pages = parsed
    if isinstance(pages, bool) or not isinstance(pages, Iterable):
        raise OfficeKitError("invalid_request", "pages must be a list of one-based numbers")
    result = [int(page) for page in pages]
    if not result or any(page < 1 for page in result):
        raise OfficeKitError("invalid_request", "pages must list distinct one-based page numbers")
    if len(set(result)) != len(result):
        raise OfficeKitError("invalid_request", "pages must not repeat a page number")
    return result


def _validate_dpi(dpi: int) -> int:
    if isinstance(dpi, bool) or not isinstance(dpi, int):
        raise OfficeKitError("invalid_request", "dpi must be an integer")
    if not MIN_DPI <= dpi <= MAX_DPI:
        raise OfficeKitError(
            "invalid_request", f"dpi must be between {MIN_DPI} and {MAX_DPI}"
        )
    return dpi


def _render_output_dir(source: Path, out_dir: str | None, root: str | None) -> Path:
    if out_dir is None:
        base = _resolved_root(root) if root is not None else source.parent
        destination = base / f"{_stem(source)}-images"
        if root is not None and destination != base and base not in destination.parents:
            raise OfficeKitError("invalid_path", "render output escapes the allowed root")
    elif root is not None:
        destination = _resolve_in_root(
            _resolved_root(root), out_dir, label="render output directory",
        )
    else:
        destination = _resolve_free(out_dir, label="render output directory")
    if destination == source or destination in source.parents or destination == source.parent:
        raise OfficeKitError(
            "invalid_path", "render output directory must be a dedicated directory",
        )
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise OfficeKitError(
            "output_exists", f"render output directory is not empty: {destination}",
        )
    return destination


def render_images(
    source: str | os.PathLike[str],
    *,
    out_dir: str | None = None,
    root: str | None = None,
    pages: Sequence[int] | str | None = None,
    dpi: int = DEFAULT_DPI,
    max_pages: int = DEFAULT_MAX_PAGES,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    renderer: Any | None = None,
) -> dict[str, Any]:
    """Render selected pages/slides of one document to PNG and write a manifest.

    ``renderer`` accepts an object with ``prepare(source, scratch)``,
    ``page_count(pdf)``, and ``render_page(pdf, page, dpi, path)`` for tests and
    alternative backends; the default :class:`NativeRenderer` is used otherwise.
    The output directory must be a dedicated directory inside ``root``; on any
    failure every partial image and the manifest are removed.
    """
    probe = probe_engines()
    try:
        src = _source_path(source, root, _RENDER_INPUTS)
        dpi = _validate_dpi(dpi)
        selection = _parse_pages(pages)
        if max_pages < 1:
            raise OfficeKitError("invalid_request", "max_pages must be positive")
        destination_dir = _render_output_dir(src, out_dir, root)
    except OfficeKitError as exc:
        return _failure(exc.code, str(exc), **exc.details)

    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _failure("invalid_path", f"render output directory could not be created: {exc}")

    native = renderer or NativeRenderer(timeout=float(timeout))
    engine_name = str(getattr(native, "name", type(native).__name__))
    deadline = time.monotonic() + float(timeout)
    try:
        with tempfile.TemporaryDirectory(prefix="atlas-render-") as scratch:
            pdf = native.prepare(src, Path(scratch))
            page_count = int(native.page_count(pdf))
            selected = selection or list(range(1, page_count + 1))
            if any(page > page_count for page in selected):
                raise OfficeKitError(
                    "invalid_request",
                    f"page selection exceeds the document's {page_count} pages",
                )
            if len(selected) > max_pages:
                raise OfficeKitError(
                    "output_too_large",
                    f"page selection has {len(selected)} images, above the {max_pages} limit",
                )
            images: list[dict[str, Any]] = []
            total = 0
            for page in selected:
                if time.monotonic() >= deadline:
                    raise _EngineTimeoutError(f"rendering exceeded its {timeout}s deadline")
                target = destination_dir / f"page-{page:03d}.png"
                width, height = native.render_page(pdf, page, dpi, target)
                size = target.stat().st_size
                total += size
                if total > max_bytes:
                    raise OfficeKitError(
                        "output_too_large",
                        f"rendered images total {total} bytes, above the {max_bytes}-byte limit",
                    )
                images.append({
                    "page": page,
                    "path": str(target),
                    "width": int(width),
                    "height": int(height),
                    "bytes": size,
                })
            manifest = {
                "source": str(src),
                "engine": engine_name,
                "dpi": dpi,
                "page_count": page_count,
                "generated_at": datetime.now(UTC).isoformat(),
                "images": [
                    {
                        "page": image["page"],
                        "file": Path(image["path"]).name,
                        "path": image["path"],
                        "width": image["width"],
                        "height": image["height"],
                        "bytes": image["bytes"],
                    }
                    for image in images
                ],
            }
            manifest_path = destination_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
            )
    except _EngineUnavailableError as exc:
        shutil.rmtree(destination_dir, ignore_errors=True)
        return _failure(
            "engine_unavailable", str(exc), source=str(src), probed=probe,
        )
    except (_EngineTimeoutError, subprocess.TimeoutExpired) as exc:
        shutil.rmtree(destination_dir, ignore_errors=True)
        return _failure("timeout", f"rendering exceeded its {timeout}s deadline: {exc}",
                        source=str(src), probed=probe)
    except OfficeKitError as exc:
        shutil.rmtree(destination_dir, ignore_errors=True)
        return _failure(exc.code, str(exc), source=str(src), probed=probe, **exc.details)
    except (_EngineFailureError, OSError, ValueError) as exc:
        shutil.rmtree(destination_dir, ignore_errors=True)
        return _failure("failed", f"{type(exc).__name__}: {exc}", source=str(src), probed=probe)
    return {
        "status": "ok",
        "engine": engine_name,
        "source": str(src),
        "output_dir": str(destination_dir),
        "page_count": page_count,
        "dpi": dpi,
        "images": images,
        "manifest_path": str(destination_dir / "manifest.json"),
        "missing_fonts": [],
        "probed": probe,
    }


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #


def _inspect_spreadsheet(source: Path, info: dict[str, Any]) -> None:
    scan = _workbook_scan(source)
    info.update({
        "kind": "spreadsheet",
        "sheet_count": len(scan["sheets"]),
        "sheets": scan["sheets"],
        "formula_cells": len(scan["formulas"]),
        "cached_formula_cells": scan["cached_formula_cells"],
        "error_cells": scan["errors"],
        "has_cached_values": scan["cached_formula_cells"] > 0,
    })


def _inspect_legacy_xls(source: Path, info: dict[str, Any]) -> None:
    import xlrd

    workbook = xlrd.open_workbook(str(source), on_demand=True)
    try:
        info.update({
            "kind": "spreadsheet",
            "sheet_count": len(workbook.sheet_names()),
            "sheets": [str(name) for name in workbook.sheet_names()],
            "formula_cells": None,
            "error_cells": [],
            "note": "legacy BIFF: cached values only; formulas are not exposed",
        })
    finally:
        workbook.release_resources()


def inspect(path: str | os.PathLike[str], *, root: str | None = None) -> dict[str, Any]:
    """Describe one document and the engines this machine can use on it."""
    try:
        source = _source_path(path, root, _INSPECT_INPUTS)
    except OfficeKitError as exc:
        return _failure(exc.code, str(exc), **exc.details)
    info: dict[str, Any] = {
        "status": "ok",
        "path": str(source),
        "format": source.suffix.casefold().lstrip("."),
        "bytes": source.stat().st_size,
        "page_count": None,
        "engines": probe_engines(),
    }
    suffix = source.suffix.casefold()
    try:
        if suffix == ".xlsx":
            _inspect_spreadsheet(source, info)
        elif suffix == ".xls":
            _inspect_legacy_xls(source, info)
        elif suffix == ".docx":
            document = preview.read_office(str(source))
            info.update({
                "kind": "document",
                "paragraphs": len(document["paragraphs"]),
                "tables": len(document["tables"]),
            })
        elif suffix == ".pptx":
            document = preview.read_office(str(source))
            slides = document.get("slides", [])
            info.update({"kind": "presentation", "page_count": len(slides)})
        elif suffix == ".pdf":
            info.update({"kind": "pdf", "page_count": _pdf_page_count(source)})
        else:
            info["kind"] = "binary"
    except Exception as exc:  # noqa: BLE001 - unparsable input is a classified failure
        return _failure(
            "invalid_document",
            f"document could not be inspected: {type(exc).__name__}: {exc}",
            path=str(source),
        )
    return info
