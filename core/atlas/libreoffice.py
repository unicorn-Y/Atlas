"""Document conversion, reclaculation and rendering through LibreOffice.

``atlas.office`` already creates, reads and previews Office files. What it cannot
do is the three things that actually require a real office engine:

* **export to PDF** — the format people send to each other;
* **recalculate formulas** — an ``.xlsx`` written by openpyxl has *no* cached
  values, so every formula cell reads as empty until something opens it;
* **render to an image** — checking that a layout actually looks right.

LibreOffice's headless mode does all three. It is an optional dependency: the
machine may not have it. So every entry point reports ``available: False`` with
an actionable hint instead of raising, and formula recalculation degrades to a
pure-Python path when a formula engine is installed (``formulas`` or ``pycel``).

Why a subprocess and not UNO: ``soffice --headless --convert-to`` needs no
Python-version match, no Python bootstrap, and no long-lived listener. The
per-conversion cost (~1 s) is fine for a tool an agent calls occasionally, and a
crash cannot take the backend down with it. A persistent listener is deliberately
not used — it leaves a background process owning a profile directory, and Atlas
has a rule against unowned background processes.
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
    return {
        "available": binary is not None,
        "binary": binary,
        "formula_engine": engine,
        "can_export_pdf": binary is not None,
        "can_recalculate": binary is not None or engine is not None,
        "can_render": binary is not None,
        "hint": (
            None
            if binary
            else "未安装 LibreOffice：设置 ATLAS_SOFFICE 指向 soffice.exe，"
            "或从 https://www.libreoffice.org/download/ 安装后重试。"
        ),
    }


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


def convert(source: str, *, target: str = "pdf", out_dir: str | None = None) -> dict[str, Any]:
    """Convert ``source`` to ``target`` and return the produced file.

    ``target`` is a LibreOffice filter extension: ``pdf``, ``docx``, ``xlsx``,
    ``csv``, ``png``.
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
             "--outdir", str(destination), str(path)]
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"转换超时（>{_TIMEOUT_SECONDS}s）"}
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
            "error": f"不支持导出为 {dst.suffix or '（无扩展名）'}；支持：{', '.join(sorted(_CONVERT_TARGETS))}",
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
    """Render one page/slide of a document to PNG for visual checking."""
    path = Path(source)
    if path.suffix.lower() not in _RENDERABLE:
        return {
            "ok": False,
            "error": f"不支持渲染的类型：{path.suffix or '（无扩展名）'}",
            "supported": list(_RENDERABLE),
        }

    # Rendering a document page needs PDF as a hop for non-PDF inputs: LibreOffice
    # exports the whole document to PDF, then a single page is rasterised.
    with tempfile.TemporaryDirectory(prefix="atlas-lo-render-") as scratch:
        pdf_source = path
        if path.suffix.lower() != ".pdf":
            exported = export_pdf(str(path), out_dir=scratch)
            if not exported.get("ok"):
                return exported
            pdf_source = Path(exported["path"])

        destination = Path(out_dir) if out_dir else path.parent
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / f"{path.stem}-p{page}.png"

        rasteriser = _rasteriser()
        if rasteriser is None:
            return {
                "ok": False,
                "error": "缺少把 PDF 转成图片的工具（pdftoppm 或 PyMuPDF）。",
                "binary": find_soffice(),
            }
        command, kind = rasteriser
        if kind == "pdftoppm":
            result = subprocess.run(  # noqa: S603 - fixed binary, argument list
                [*command, "-f", str(page), "-l", str(page), "-png", "-singlefile",
                 str(pdf_source), str(target.with_suffix(""))],
                capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=_TIMEOUT_SECONDS, check=False,
            )
            if not target.is_file():
                return {"ok": False, "error": "pdftoppm 没有产出图片。",
                        "detail": (result.stderr or "")[:300]}
        else:
            import fitz  # PyMuPDF

            with fitz.open(str(pdf_source)) as document:
                if not 1 <= page <= document.page_count:
                    return {"ok": False, "error": f"页码超出范围（1..{document.page_count}）"}
                pixmap = document[page - 1].get_pixmap()
                pixmap.save(str(target))
        return {"ok": True, "path": str(target), "bytes": target.stat().st_size, "page": page}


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
    """Force LibreOffice to recompute formulas and save the cached values.

    This is the one operation with no pure-Python substitute for arbitrary
    workbooks: ``openpyxl`` reads the *cached* value, and a file written by
    ``openpyxl`` has none. Opening and re-saving in LibreOffice fills them in.
    """
    path = Path(source)
    if not path.is_file():
        return {"ok": False, "error": f"文件不存在：{source}"}
    if path.suffix.lower() not in {".xlsx", ".xls", ".ods", ".csv"}:
        return {"ok": False, "error": "只有表格文件需要重算。"}

    binary = find_soffice()
    if binary is None:
        return _recalculate_with_formulas(path, out_dir=out_dir)

    destination = Path(out_dir) if out_dir else path.parent
    destination.mkdir(parents=True, exist_ok=True)

    # Converting xlsx -> xlsx in place is rejected by LibreOffice, so round-trip
    # through ods in a scratch dir and convert back. Both steps recompute.
    with tempfile.TemporaryDirectory(prefix="atlas-lo-recalc-") as scratch:
        first = convert(str(path), target="ods", out_dir=scratch)
        if not first.get("ok"):
            return first
        second = convert(first["path"], target=path.suffix.lstrip("."), out_dir=str(destination))
        if not second.get("ok"):
            return second
        return {
            "ok": True,
            "path": second["path"],
            "bytes": second["bytes"],
            "recalculated_by": "libreoffice",
        }


def _recalculate_with_formulas(path: Path, *, out_dir: str | None = None) -> dict[str, Any]:
    """Fallback recompute using the pure-Python ``formulas`` engine.

    LibreOffice is the correct tool for this, but it is a ~400 MB install. When it
    is absent this path still fills in the caches so ``openpyxl`` (and anything
    else reading cached values) sees numbers instead of ``None``. ``formulas``
    models the workbook as a dependency graph and evaluates it, which is exactly
    the semantics we want — the tradeoff is a slower start and coverage that is
    good but not identical to LibreOffice for exotic functions.
    """
    engine = _formula_engine()
    if engine != "formulas":
        if engine is None:
            return {
                "ok": False,
                "error": "重算需要 LibreOffice 或 formulas，当前都没有。",
                **status(),
            }
        return {"ok": False, "error": f"检测到 {engine}，但它不能写回缓存值；请安装 LibreOffice。"}

    try:
        import formulas
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError, TypeError) as exc:
        return {"ok": False, "error": f"formulas 导入失败：{exc}"}

    destination = Path(out_dir) if out_dir else path.parent
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / f"{path.stem}-recalculated{path.suffix}"

    try:
        workbook = formulas.ExcelModel().loads(str(path)).finish()
        # ``calculate`` returns the solved cell map; ``write`` persists it.
        workbook.calculate()
        workbook.write(dirpath=str(destination), filename=target.name)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        ImportError,
    ) as exc:
        return {"ok": False, "error": f"formulas 重算失败：{type(exc).__name__}: {exc}"}

    if not target.is_file():
        return {"ok": False, "error": "formulas 没有写出文件。"}
    return {
        "ok": True,
        "path": str(target),
        "bytes": target.stat().st_size,
        "recalculated_by": "formulas",
    }


def describe() -> dict[str, Any]:
    """Tool-facing capability summary."""
    return status()
