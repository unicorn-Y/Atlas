"""Atlas Office package: one entry for preview, conversion, recalculation, and rendering.

The legacy single-file ``atlas.office`` module was folded into this package so
there is exactly one import surface:

* :mod:`atlas.office.preview` — dependency-light create/read/preview of OOXML
  and BIFF files (no macros, bounded zip readers);
* :mod:`atlas.office.engine` — LibreOffice process plumbing and binary lookup;
* :mod:`atlas.office.kit` — the unified ``office_kit`` service mirroring the DSH
  ``office-kit`` contract (``convert``, ``recalculate``, ``render_images``,
  ``inspect``);
* :mod:`atlas.office.document_service` — workspace-scoped document sessions with
  outline/search anchors, 4 MiB chunk reads, viewer state, and save conflicts.

``atlas.libreoffice`` is kept as a true module alias of
:mod:`atlas.office.engine` for the CLI and tool callers that still import it;
no conversion logic lives there any more.
"""

from __future__ import annotations

import json as json
import os as os
import shutil as shutil
import subprocess as subprocess
import sys as sys
import tempfile as tempfile
from pathlib import Path

from atlas.office import kit as office_kit
from atlas.office.docx_review import list_comments, list_revisions, review_docx
from atlas.office.kit import (
    DEFAULT_DPI,
    MAX_DPI,
    convert,
    inspect,
    recalculate,
    render_images,
)
from atlas.office.pptx_design import (
    DESIGN_TEMPLATES,
    EXTERNAL_DESIGN_ASSETS,
    DesignPalette,
    DesignTemplate,
    PptxDesignError,
    apply_template,
    create_presentation_from_template,
    get_template,
    list_templates,
    read_design,
)
from atlas.office.xlsx_charts import (
    CHART_TYPES,
    EXTERNAL_CHART_ASSETS,
    ChartSeries,
    ChartSpec,
    XlsxChartError,
    add_chart,
    list_charts,
    render_svg,
)
from atlas.office.preview import (
    MAX_OOXML_MEMBER_BYTES,
    MAX_OOXML_MEMBERS,
    MAX_OOXML_TEXT_CHARS,
    MAX_OOXML_UNCOMPRESSED_BYTES,
    MAX_PREVIEW_BYTES,
    MAX_PREVIEW_SLIDES,
    MAX_XLS_COLUMNS,
    MAX_XLS_ROWS,
    MAX_XLS_SHEETS,
    OfficeDependencyMissingError,
    create_document,
    create_presentation,
    create_spreadsheet,
    read_office,
    render_office,
)

#: Deep vendor assets Atlas intentionally does not reimplement. Everything in
#: this module tree is Atlas-native; these entries name the EXTERNAL boundary.
EXTERNAL_OFFICE_ASSETS: dict[str, tuple[str, ...]] = {
    "xlsx_charts": EXTERNAL_CHART_ASSETS,
    "pptx_design": EXTERNAL_DESIGN_ASSETS,
    "rendering": (
        "LibreOffice headless conversion/render fidelity",
        "Microsoft Excel COM recalculation",
        "Office/suite native UI editing surfaces",
    ),
    "docx_review": (
        "Word track-changes UI and compare/merge engine",
    ),
}

__all__ = [
    "CHART_TYPES",
    "DESIGN_TEMPLATES",
    "EXTERNAL_CHART_ASSETS",
    "EXTERNAL_DESIGN_ASSETS",
    "EXTERNAL_OFFICE_ASSETS",
    "ChartSeries",
    "ChartSpec",
    "DesignPalette",
    "DesignTemplate",
    "PptxDesignError",
    "XlsxChartError",
    "add_chart",
    "apply_template",
    "create_presentation_from_template",
    "get_template",
    "list_charts",
    "list_templates",
    "read_design",
    "render_svg",
    "DEFAULT_DPI",
    "MAX_DPI",
    "MAX_OOXML_MEMBERS",
    "MAX_OOXML_MEMBER_BYTES",
    "MAX_OOXML_TEXT_CHARS",
    "MAX_OOXML_UNCOMPRESSED_BYTES",
    "MAX_PREVIEW_BYTES",
    "MAX_PREVIEW_SLIDES",
    "MAX_XLS_COLUMNS",
    "MAX_XLS_ROWS",
    "MAX_XLS_SHEETS",
    "OfficeDependencyMissingError",
    "convert",
    "create_document",
    "create_presentation",
    "create_spreadsheet",
    "inspect",
    "list_comments",
    "list_revisions",
    "office_kit",
    "read_office",
    "recalculate",
    "render_images",
    "render_isolated_preview",
    "render_office",
    "review_docx",
]


def _preview_worker_env(temp_root: Path) -> dict[str, str]:
    """Give the renderer only the OS variables it needs, never Atlas config or credentials."""
    allowed = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
    env = {key: os.environ[key] for key in allowed if os.environ.get(key)}
    env.update({
        "TEMP": str(temp_root), "TMP": str(temp_root), "TMPDIR": str(temp_root),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


def render_isolated_preview(raw: bytes, suffix: str) -> tuple[str, str]:
    """Render untrusted Office/PDF input in a credential-free child and discard its temp tree.

    Kept in the package ``__init__`` on purpose: the existing preview tests patch
    ``atlas.office.subprocess`` to force a worker without an optional dependency,
    and that seam only exists when this function's globals are the package's.
    """
    normalized = suffix.casefold()
    if normalized not in {".docx", ".xlsx", ".xls", ".pptx", ".pdf"}:
        raise ValueError(
            "Only Office documents (docx/xlsx/xls/pptx) and PDF files can use this preview"
        )
    if len(raw) > MAX_PREVIEW_BYTES:
        raise ValueError("Document preview is limited to 10 MB")
    # ``__file__`` is atlas/office/__init__.py; the worker lives in <core>/scripts.
    worker = Path(__file__).resolve().parents[2] / "scripts" / "isolated_preview_worker.py"
    with tempfile.TemporaryDirectory(prefix="atlas-preview-") as temporary:
        root = Path(temporary)
        source = root / ("input" + normalized)
        source.write_bytes(raw)
        renderer = shutil.which("pdftoppm") if normalized == ".pdf" else None
        try:
            result = subprocess.run(
                [sys.executable, "-I", str(worker), str(source), normalized, renderer or ""],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=45, check=False, env=_preview_worker_env(root), cwd=root,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("隔离渲染超时；可尝试纯文本提取或用外部程序打开。") from exc
        if result.returncode != 0:
            try:
                detail = json.loads(result.stdout).get("error", "")
            except (ValueError, AttributeError):
                detail = ""
            raise ValueError(str(detail or "隔离渲染失败；可尝试纯文本提取或用外部程序打开。"))
        try:
            payload = json.loads(result.stdout)
            return str(payload["html"]), str(payload.get("mode", "isolated"))
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("隔离渲染返回了无效结果；可尝试纯文本提取。") from exc
