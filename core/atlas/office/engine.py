"""Low-level LibreOffice/desktop engine used by the unified :mod:`atlas.office` service.

The package entry point is :mod:`atlas.office` (``office_kit.convert``,
``recalculate``, ``render_images`` and ``inspect``). This module only owns the
OS-process details:

* finding ``soffice`` (and reporting every path it probed), and
* running a headless conversion with a throwaway profile and an allow-listed
  environment so Atlas credentials never reach the child process.

``atlas.libreoffice`` remains importable as a compatibility alias of this
module; the model tools and the CLI still call its legacy function names, and
those now delegate to :mod:`atlas.office.kit`. A persistent UNO listener is
deliberately not used: it leaves a background process owning a profile
directory, and a crash there would take the backend down with it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger(__name__)

_TIMEOUT_SECONDS = 180

_CANDIDATES = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
    "/usr/bin/libreoffice",
)

#: Extension -> target it can be exported to. LibreOffice's own filter names are
#: used only where the plain extension is ambiguous.
_EXPORTABLE = {
    ".docx": "pdf",
    ".doc": "pdf",
    ".odt": "pdf",
    ".rtf": "pdf",
    ".xlsx": "pdf",
    ".xls": "pdf",
    ".ods": "pdf",
    ".pptx": "pdf",
    ".ppt": "pdf",
    ".odp": "pdf",
    ".csv": "pdf",
}

_RENDERABLE = (".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp")

#: Output extensions the explicit-path export accepts. The extension is the
#: format request: LibreOffice is asked for exactly this filter, so a typo in
#: the output name fails here instead of producing a surprise container.
_CONVERT_TARGETS = frozenset({
    "pdf", "docx", "doc", "odt", "rtf", "txt", "html",
    "xlsx", "xls", "ods", "csv", "pptx", "ppt", "odp",
    "png", "jpg",
})


def find_soffice() -> str | None:
    """Locate the LibreOffice binary, honoring an explicit override first."""
    override = os.environ.get("ATLAS_SOFFICE") or os.environ.get("SOFFICE_PATH")
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for raw in _CANDIDATES:
        candidate = Path(raw)
        if candidate.is_file():
            return str(candidate)
    return None


def is_available() -> bool:
    return find_soffice() is not None


def status() -> dict[str, Any]:
    """What this module can do on this machine right now."""
    binary = find_soffice()
    engine = _formula_engine()
    excel_available, excel_reason = excel_com_available()
    rasteriser = _rasteriser()
    return {
        "available": binary is not None,
        "binary": binary,
        "formula_engine": engine,
        "excel_com": {"available": excel_available, "reason": excel_reason},
        "rasteriser": rasteriser[1] if rasteriser else None,
        "can_export_pdf": binary is not None,
        "can_recalculate": binary is not None or excel_available,
        "can_render": binary is not None or rasteriser is not None,
        "hint": (
            None
            if binary
            else "未安装 LibreOffice：设置 ATLAS_SOFFICE 指向 soffice.exe，"
            "或从 https://www.libreoffice.org/download/ 安装后重试。"
        ),
    }


def probe() -> dict[str, Any]:
    """Report the exact binary lookup performed, for actionable ``engine_unavailable`` errors.

    The service embeds this in the error so a caller can see both the override it
    honoured and every fixed path that was checked, instead of "engine missing".
    """
    override = os.environ.get("ATLAS_SOFFICE") or os.environ.get("SOFFICE_PATH")
    binary = find_soffice()
    return {
        "engine": "libreoffice",
        "available": binary is not None,
        "binary": binary,
        "environment_override": override,
        "path_lookup": {
            "soffice": shutil.which("soffice"),
            "libreoffice": shutil.which("libreoffice"),
        },
        "candidates": [{"path": raw, "exists": Path(raw).is_file()} for raw in _CANDIDATES],
        "command": [
            binary or "soffice", "--headless", "--norestore",
            "--convert-to", "<format>", "--outdir", "<directory>", "<file>",
        ],
        "hint": (
            None
            if binary
            else "未安装 LibreOffice：设置 ATLAS_SOFFICE 指向 soffice.exe，"
            "或从 https://www.libreoffice.org/download/ 安装后重试。"
        ),
    }


def excel_com_available() -> tuple[bool, str]:
    """Whether Excel COM automation can be attempted, and why not when it cannot."""
    if os.name != "nt":
        return False, "Excel COM automation is Windows-only"
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "Excel.Application"):
            pass
    except (ImportError, OSError) as exc:
        return False, f"Excel.Application is not registered: {exc}"
    try:
        import win32com.client  # noqa: F401 - probing importability is the point
    except (ImportError, OSError) as exc:
        return False, f"pywin32 is unavailable: {exc}"
    return True, "Excel.Application is registered"


def _formula_engine() -> str | None:
    for name in ("formulas", "pycel"):
        try:
            __import__(name)
            return name
        except (ImportError, AttributeError, OSError, RuntimeError, ValueError, TypeError) as exc:
            log.debug("libreoffice.formula_engine_absent", module=name, error=str(exc))
            continue
    return None


def _run(
    arguments: list[str], *, timeout: int = _TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Run soffice without inheriting Atlas credentials into its environment."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "HOME",
            "USERPROFILE",
            "LANG",
            "LC_ALL",
        }
    }
    # Each conversion gets a throwaway profile: a shared one deadlocks when two
    # conversions run at once, which is exactly what parallel tool calls do.
    with tempfile.TemporaryDirectory(prefix="atlas-lo-profile-") as profile:
        env["HOME"] = profile
        env["USERPROFILE"] = profile
        command = [*arguments[:1], f"-env:UserInstallation=file:///{profile.replace(os.sep, '/')}",
                   *arguments[1:]] if arguments else arguments
        return subprocess.run(  # noqa: S603 - fixed binary, argument list, no shell
            command,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )


def convert(
    source: str, *, target: str = "pdf", out_dir: str | None = None,
    timeout: int = _TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Convert ``source`` to ``target`` and return the produced file.

    ``target`` is a LibreOffice filter extension: ``pdf``, ``docx``, ``xlsx``,
    ``csv``, ``png``. This is the low-level primitive used by
    :func:`atlas.office.kit.convert` and by recalculation's format round-trip.
    """
    path = Path(source)
    if not path.is_file():
        return {"ok": False, "error": f"文件不存在：{source}"}

    binary = find_soffice()
    if binary is None:
        return {
            "ok": False,
            "error": "未安装 LibreOffice，无法转换。",
            **status(),
        }

    destination = Path(out_dir) if out_dir else path.parent
    destination.mkdir(parents=True, exist_ok=True)

    try:
        completed = _run(
            [binary, "--headless", "--norestore", "--convert-to", target,
             "--outdir", str(destination), str(path)],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"转换超时（>{timeout}s）"}
    except OSError as exc:
        return {"ok": False, "error": f"启动 LibreOffice 失败：{exc}"}

    produced = destination / f"{path.stem}.{target}"
    if not produced.is_file():
        detail = (completed.stderr or completed.stdout or "").strip()[:400]
        return {
            "ok": False,
            "error": "LibreOffice 没有产出文件。",
            "exit_code": completed.returncode,
            "detail": detail,
        }
    return {
        "ok": True,
        "source": str(path),
        "path": str(produced),
        "bytes": produced.stat().st_size,
        "target": target,
    }


def _sheet_index_for(path: Path, sheet: str) -> int:
    """Resolve an exact worksheet name to LibreOffice's one-based sheet number.

    ``--convert-to csv`` selects a sheet by ordinal, not by name, so the name
    the caller gave has to be resolved against the real workbook first. Only
    reader formats Atlas can already open are inspected; anything else is a
    named refusal instead of a silently wrong sheet.
    """
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        try:
            import openpyxl
        except ImportError as exc:  # pragma: no cover - openpyxl is a hard dep
            raise ValueError("无法读取工作表列表：openpyxl 不可用") from exc
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            names = [str(name) for name in workbook.sheetnames]
        finally:
            workbook.close()
    elif suffix == ".xls":
        try:
            import xlrd
        except ImportError as exc:
            raise ValueError("无法读取工作表列表：xlrd 不可用（.xls）") from exc
        names = [str(name) for name in xlrd.open_workbook(str(path)).sheet_names()]
    else:
        raise ValueError(
            f"工作表选择只支持 .xlsx/.xls 输入；{suffix or '（无扩展名）'} 请先转成 xlsx 或整本导出"
        )
    if sheet not in names:
        raise ValueError(f"工作表不存在：{sheet}；可用：{', '.join(names) or '（无）'}")
    return names.index(sheet) + 1


def convert_to_path(
    source: str,
    output: str,
    *,
    sheet: str | None = None,
    timeout: int = _TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Export ``source`` to the exact ``output`` path, format from its suffix.

    This is the explicit-path variant of :func:`convert`: the caller names the
    destination, so an existing file is never overwritten and a failed run
    leaves no partial file behind. ``sheet`` selects one worksheet for CSV
    export (LibreOffice selects sheets by number, so the name is resolved
    first). Returns ``{ok, code, error}`` on failure and the saved result on
    success.
    """
    src = Path(source)
    dst = Path(output)
    if not src.is_file():
        return {"ok": False, "code": "input-missing", "error": f"文件不存在：{source}"}
    target = dst.suffix.lower().lstrip(".")
    if not target or target not in _CONVERT_TARGETS:
        return {
            "ok": False,
            "code": "unsupported-output",
            "error": (
                f"不支持导出为 {dst.suffix or '（无扩展名）'}；"
                f"支持：{', '.join(sorted(_CONVERT_TARGETS))}"
            ),
        }
    if dst.exists():
        return {"ok": False, "code": "output-exists", "error": f"输出文件已存在：{output}"}

    filter_argument = target
    if sheet is not None:
        if target != "csv":
            return {
                "ok": False,
                "code": "sheet-unsupported",
                "error": f"--sheet 只用于 CSV 导出，当前输出格式是 {target}",
            }
        try:
            index = _sheet_index_for(src, sheet)
        except ValueError as exc:
            return {"ok": False, "code": "sheet-not-found", "error": str(exc)}
        filter_argument = (
            "csv:Text - txt - csv (StarCalc):44,34,76,1,,0,false,true,true,false,false,"
            f"{index}"
        )

    binary = find_soffice()
    if binary is None:
        return {
            "ok": False,
            "code": "engine-missing",
            "error": "未安装 LibreOffice，无法转换。",
            **status(),
        }
    dst.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="atlas-lo-convert-") as scratch:
        try:
            completed = _run(
                [binary, "--headless", "--norestore", "--convert-to", filter_argument,
                 "--outdir", scratch, str(src)],
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "code": "timeout", "error": f"转换超时（>{timeout}s）"}
        except OSError as exc:
            return {"ok": False, "code": "failed", "error": f"启动 LibreOffice 失败：{exc}"}

        produced = Path(scratch) / f"{src.stem}.{target}"
        if not produced.is_file():
            detail = (completed.stderr or completed.stdout or "").strip()[:400]
            return {
                "ok": False,
                "code": "failed",
                "error": "LibreOffice 没有产出文件。",
                "exit_code": completed.returncode,
                "detail": detail,
            }
        if dst.exists():
            return {"ok": False, "code": "output-exists", "error": f"输出文件已存在：{output}"}
        try:
            shutil.move(str(produced), str(dst))
        except OSError as exc:
            return {"ok": False, "code": "failed", "error": f"保存输出失败：{exc}"}

    return {
        "ok": True,
        "backend": "native",
        "outputPath": str(dst),
        "missingFonts": [],
        "source": str(src),
        "bytes": dst.stat().st_size,
        "target": target,
    }


def export_pdf(source: str, *, out_dir: str | None = None) -> dict[str, Any]:
    """Export a Word/Excel/PowerPoint file to PDF."""
    suffix = Path(source).suffix.lower()
    if suffix not in _EXPORTABLE:
        return {
            "ok": False,
            "error": f"不支持导出为 PDF 的类型：{suffix or '（无扩展名）'}",
            "supported": sorted(_EXPORTABLE),
        }
    return convert(source, target="pdf", out_dir=out_dir)


def render(source: str, *, page: int = 1, out_dir: str | None = None) -> dict[str, Any]:
    """Render one page/slide of a document to PNG for visual checking.

    Legacy single-page facade over :func:`atlas.office.kit.render_images`; the
    model tool still calls this name while the unified service owns the
    orchestration, manifest, and path-boundary rules.
    """
    from atlas.office.kit import render_images

    result = render_images(source, out_dir=out_dir, pages=[page])
    if result.get("status") != "ok":
        return {
            "ok": False,
            "code": result.get("code"),
            "error": result.get("message", ""),
            "detail": result.get("probed"),
        }
    image = result["images"][0]
    return {"ok": True, "path": image["path"], "bytes": image["bytes"], "page": page}


def _rasteriser() -> tuple[list[str], str] | None:
    binary = shutil.which("pdftoppm")
    if binary:
        return ([binary], "pdftoppm")
    try:
        import fitz  # noqa: F401

        return ([], "pymupdf")
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError, TypeError):
        return None


def recalculate(source: str, *, out_dir: str | None = None) -> dict[str, Any]:
    """Force a workbook engine to recompute formulas and save the cached values.

    Legacy facade over :func:`atlas.office.kit.recalculate`, which owns engine
    probing (LibreOffice then Excel COM), the same-format round-trip, and the
    read-back verification of the recalculated cells.
    """
    from atlas.office.kit import recalculate as recalculate_workbook

    result = recalculate_workbook(source, out_dir=out_dir)
    if result.get("status") != "ok":
        return {
            "ok": False,
            "code": result.get("code"),
            "error": result.get("message", ""),
            "detail": result.get("probed"),
        }
    return {
        "ok": True,
        "path": result["output_path"],
        "bytes": result["bytes"],
        "recalculated_by": result["engine"],
        "updated_cells": result.get("updated_cells", 0),
        "errors": result.get("errors", []),
    }


def describe() -> dict[str, Any]:
    """Tool-facing capability summary."""
    return status()
