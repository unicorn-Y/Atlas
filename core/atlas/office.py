"""Create, read, and safely preview Office files without executing embedded content."""

from __future__ import annotations

import base64
import html
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree

MAX_PREVIEW_BYTES = 10 * 1024 * 1024

# Bounds for the dependency-free OOXML reader. The uploaded file itself is capped by
# ``MAX_PREVIEW_BYTES``; these stop a small zip from expanding into a huge one, and
# cap how much text an Office package can push into the preview HTML.
MAX_OOXML_MEMBERS = 512
MAX_OOXML_MEMBER_BYTES = 16 * 1024 * 1024
MAX_OOXML_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_OOXML_TEXT_CHARS = 200_000
MAX_PREVIEW_SLIDES = 200

# Legacy BIFF workbooks can legally contain very many rows/sheets; the preview keeps
# the same 500-row budget as the xlsx path and bounds the sheet count.
MAX_XLS_ROWS = 500
MAX_XLS_COLUMNS = 256
MAX_XLS_SHEETS = 100

_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_W = f"{{{_WORD_NS}}}"
_A = f"{{{_DRAWING_NS}}}"
_P = f"{{{_PRESENTATION_NS}}}"
_SLIDE_PART = re.compile(r"ppt/slides/slide([0-9]+)\.xml")


class OfficeDependencyMissingError(ValueError):
    """A declared Office parser is absent and no built-in fallback could render the file."""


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
    """Render untrusted Office/PDF input in a credential-free child and discard its temp tree."""
    normalized = suffix.casefold()
    if normalized not in {".docx", ".xlsx", ".xls", ".pptx", ".pdf"}:
        raise ValueError(
            "Only Office documents (docx/xlsx/xls/pptx) and PDF files can use this preview"
        )
    if len(raw) > MAX_PREVIEW_BYTES:
        raise ValueError("Document preview is limited to 10 MB")
    worker = Path(__file__).resolve().parents[1] / "scripts" / "isolated_preview_worker.py"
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


def _target(root: str, value: str) -> Path:
    base = Path(root).expanduser().resolve()
    candidate = Path(value).expanduser()
    candidate = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    if candidate == base or base not in candidate.parents:
        raise ValueError("Office files must stay inside the workspace")
    return candidate


def _image(root: str, value: str) -> Path:
    path = _target(root, value)
    if not path.is_file():
        raise ValueError(f"Image file not found: {value}")
    return path


def create_document(root: str, spec: dict[str, Any]) -> dict[str, Any]:
    from docx import Document
    from docx.shared import Inches

    target = _target(root, str(spec["path"]))
    target.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    document.core_properties.title = str(spec.get("title") or "")
    for block in spec.get("blocks", []):
        kind = block.get("type")
        if kind == "heading":
            document.add_heading(str(block.get("text", "")), level=int(block.get("level", 1)))
        elif kind == "paragraph":
            document.add_paragraph(str(block.get("text", "")))
        elif kind == "bullets":
            for item in block.get("items", []):
                document.add_paragraph(str(item), style="List Bullet")
        elif kind == "table":
            rows = block.get("rows", [])
            if rows:
                table = document.add_table(rows=0, cols=max(len(row) for row in rows))
                table.style = "Table Grid"
                for row in rows:
                    cells = table.add_row().cells
                    for index, value in enumerate(row):
                        cells[index].text = str(value)
        elif kind == "image":
            image_path = _image(root, str(block.get("path", "")))
            document.add_picture(str(image_path), width=Inches(float(block.get("width", 5))))
        else:
            raise ValueError(f"Unsupported document block: {kind}")
    document.save(target)
    return {"path": str(target), "kind": "document", "bytes": target.stat().st_size}


def create_spreadsheet(root: str, spec: dict[str, Any]) -> dict[str, Any]:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    target = _target(root, str(spec["path"]))
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.remove(workbook.active)
    for sheet_spec in spec.get("sheets", []):
        sheet = workbook.create_sheet(str(sheet_spec.get("name") or "Sheet"))
        header = bool(sheet_spec.get("header", False))
        for row_number, row in enumerate(sheet_spec.get("rows", []), 1):
            for column_number, value in enumerate(row, 1):
                cell = sheet.cell(row=row_number, column=column_number, value=value)
                if header and row_number == 1:
                    cell.font = Font(bold=True)
        if header:
            sheet.freeze_panes = "A2"
        for index, width in enumerate(sheet_spec.get("column_widths", []), 1):
            sheet.column_dimensions[get_column_letter(index)].width = float(width)
    workbook.save(target)
    return {"path": str(target), "kind": "spreadsheet", "bytes": target.stat().st_size}


def create_presentation(root: str, spec: dict[str, Any]) -> dict[str, Any]:
    from pptx import Presentation
    from pptx.util import Inches

    target = _target(root, str(spec["path"]))
    target.parent.mkdir(parents=True, exist_ok=True)
    presentation = Presentation()
    for slide_spec in spec.get("slides", []):
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = str(slide_spec.get("title", ""))
        body = slide.placeholders[1].text_frame
        body.clear()
        for index, bullet in enumerate(slide_spec.get("bullets", [])):
            paragraph = body.paragraphs[0] if index == 0 else body.add_paragraph()
            paragraph.text = str(bullet)
            paragraph.level = 0
        if slide_spec.get("image"):
            image = _image(root, str(slide_spec["image"]))
            slide.shapes.add_picture(
                str(image), Inches(7), Inches(1.5), width=Inches(5.5),
            )
        if slide_spec.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(slide_spec["notes"])
    presentation.save(target)
    return {"path": str(target), "kind": "presentation", "bytes": target.stat().st_size}


def read_office(path: str) -> dict[str, Any]:
    source = Path(path)
    suffix = source.suffix.casefold()
    if suffix == ".docx":
        from docx import Document

        document = Document(source)
        return {
            "kind": "document",
            "paragraphs": [paragraph.text for paragraph in document.paragraphs if paragraph.text],
            "tables": [[[cell.text for cell in row.cells] for row in table.rows]
                       for table in document.tables],
        }
    if suffix == ".xlsx":
        from openpyxl import load_workbook

        workbook = load_workbook(source, read_only=True, data_only=False)
        try:
            return {"kind": "spreadsheet", "sheets": [{
                "name": sheet.title,
                "rows": [[str(value) if value is not None else None for value in row]
                         for row in sheet.iter_rows(min_row=1, max_row=200, values_only=True)],
                "truncated": sheet.max_row > 200,
            } for sheet in workbook.worksheets]}
        finally:
            workbook.close()
    if suffix == ".pptx":
        from pptx import Presentation

        presentation = Presentation(source)
        slides = []
        for slide in presentation.slides:
            title = slide.shapes.title.text if slide.shapes.title else ""
            bullets = [
                paragraph.text for shape in slide.shapes if getattr(shape, "has_text_frame", False)
                and shape != slide.shapes.title
                for paragraph in shape.text_frame.paragraphs if paragraph.text
            ]
            slides.append({"title": title, "bullets": bullets})
        return {"kind": "presentation", "slides": slides}
    raise ValueError("Only .docx, .xlsx, and .pptx files are supported")


def _data_url(blob: bytes, content_type: str) -> str:
    return f"data:{content_type};base64,{base64.b64encode(blob).decode('ascii')}"


def _document_images(document: Any) -> list[str]:
    images = []
    for relation in document.part.rels.values():
        if relation.reltype.endswith("/image"):
            content_type = relation.target_part.content_type
            images.append(
                f'<img alt="" src="{_data_url(relation.target_part.blob, content_type)}">'
            )
    return images


class _OoxmlPackage:
    """A bounded, read-only view of an OOXML zip; nothing is ever extracted to disk."""

    def __init__(self, raw: bytes) -> None:
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except (OSError, zipfile.BadZipFile) as exc:
            raise ValueError("unsupported: 文件不是有效的 OOXML（ZIP）包") from exc
        try:
            members = archive.infolist()
            if len(members) > MAX_OOXML_MEMBERS:
                raise ValueError("unsupported: 文档包含的包成员过多，已拒绝预览")
            total = 0
            entries: dict[str, zipfile.ZipInfo] = {}
            for member in members:
                name = member.filename.replace("\\", "/")
                path = PurePosixPath(name)
                if (
                    not name
                    or not path.parts
                    or path.is_absolute()
                    or ".." in path.parts
                    or any(part in {"", "."} for part in path.parts)
                    or ":" in path.parts[0]
                ):
                    raise ValueError("unsupported: 文档包含不安全的包内路径")
                if name in entries:
                    raise ValueError("unsupported: 文档包含重复的包成员")
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("unsupported: 文档包含符号链接成员")
                if member.file_size > MAX_OOXML_MEMBER_BYTES:
                    raise ValueError("unsupported: 文档单个包成员超过预览上限")
                total += member.file_size
                if total > MAX_OOXML_UNCOMPRESSED_BYTES:
                    raise ValueError("unsupported: 文档解压后超过预览上限")
                entries[name] = member
        except ValueError:
            archive.close()
            raise
        self._archive = archive
        self._entries = entries
        self.names = list(entries)
        self._remaining = MAX_OOXML_UNCOMPRESSED_BYTES

    def __enter__(self) -> _OoxmlPackage:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._archive.close()

    def read(self, name: str) -> bytes | None:
        """Return one member's bytes, or ``None`` when the package does not contain it."""
        entry = self._entries.get(name)
        if entry is None:
            return None
        # Trust the central directory only up to a point: cap the actual decompressed
        # bytes too, because a hostile header can understate ``file_size``.
        cap = min(MAX_OOXML_MEMBER_BYTES, self._remaining)
        if cap <= 0:
            raise ValueError("unsupported: 文档解压后超过预览上限")
        with self._archive.open(entry) as stream:
            data = stream.read(cap + 1)
        if len(data) > cap:
            raise ValueError("unsupported: 文档解压内容超过预览上限")
        self._remaining -= len(data)
        return data


class _TextBudget:
    """Keep generated preview HTML bounded even for very long documents."""

    def __init__(self) -> None:
        self.remaining = MAX_OOXML_TEXT_CHARS
        self.truncated = False

    def take(self, value: str) -> str:
        if self.remaining <= 0:
            self.truncated = self.truncated or bool(value)
            return ""
        if len(value) > self.remaining:
            value = value[: self.remaining]
            self.truncated = True
        self.remaining -= len(value)
        return value


def _parse_ooxml(raw: bytes) -> ElementTree.Element:
    """Parse an OOXML part without allowing DTDs/entities, matching defusedxml's stance."""
    lowered = raw.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise ValueError("unsupported: OOXML 中包含不允许的 XML 声明")
    try:
        from defusedxml.ElementTree import fromstring
    except ImportError:
        from xml.etree.ElementTree import fromstring
    try:
        return fromstring(raw)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:
        raise ValueError("unsupported: OOXML XML 无法解析") from exc


def _html_text(value: str) -> str:
    return html.escape(value).replace("\n", "<br>")


def _word_text(element: ElementTree.Element) -> str:
    pieces: list[str] = []
    for node in element.iter():
        if node.tag == f"{_W}t":
            pieces.append(node.text or "")
        elif node.tag == f"{_W}tab":
            pieces.append("\t")
        elif node.tag in {f"{_W}br", f"{_W}cr"}:
            pieces.append("\n")
    return "".join(pieces)


def _word_heading_level(paragraph: ElementTree.Element) -> int:
    properties = paragraph.find(f"{_W}pPr")
    if properties is None:
        return 0
    style = properties.find(f"{_W}pStyle")
    if style is not None:
        name = (style.get(f"{_W}val") or "").casefold().replace(" ", "")
        if name == "title":
            return 1
        heading = re.fullmatch(r"heading([1-6])", name)
        if heading:
            return int(heading.group(1))
    outline = properties.find(f"{_W}outlineLvl")
    if outline is not None:
        try:
            level = int(outline.get(f"{_W}val", ""))
        except ValueError:
            return 0
        if 0 <= level <= 5:
            return level + 1
    return 0


def _word_table(table: ElementTree.Element, budget: _TextBudget) -> str:
    rows: list[str] = []
    for row in table.findall(f"{_W}tr"):
        cells: list[str] = []
        for cell in row.findall(f"{_W}tc"):
            paragraphs = [_word_text(paragraph).strip() for paragraph in cell.iter(f"{_W}p")]
            text = budget.take("\n".join(part for part in paragraphs if part))
            cells.append(f"<td>{_html_text(text)}</td>")
        if cells:
            rows.append("<tr>" + "".join(cells) + "</tr>")
    return "<table><tbody>" + "".join(rows) + "</tbody></table>" if rows else ""


def _word_blocks(
    container: ElementTree.Element, budget: _TextBudget, depth: int = 0,
) -> list[str]:
    if depth > 32:  # content-control wrappers can nest; don't recurse without bound
        return []
    blocks: list[str] = []
    for child in container:
        if child.tag == f"{_W}p":
            text = budget.take(_word_text(child).strip())
            if not text:
                continue
            level = _word_heading_level(child)
            blocks.append(f"<h{level}>{_html_text(text)}</h{level}>" if level
                          else f"<p>{_html_text(text)}</p>")
        elif child.tag == f"{_W}tbl":
            table = _word_table(child, budget)
            if table:
                blocks.append(table)
        elif child.tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                blocks.extend(_word_blocks(content, budget, depth + 1))
    return blocks


def _docx_fallback(raw: bytes) -> list[str]:
    """Extract paragraphs, headings, and tables from ``word/document.xml`` using stdlib only."""
    with _OoxmlPackage(raw) as package:
        document = package.read("word/document.xml")
    if document is None:
        raise ValueError("unsupported: DOCX 包中缺少 word/document.xml")
    body = _parse_ooxml(document).find(f"{_W}body")
    if body is None:
        raise ValueError("unsupported: DOCX 缺少正文结构")
    budget = _TextBudget()
    blocks = _word_blocks(body, budget)
    if not blocks:
        raise ValueError("unsupported: 文档中没有可提取的文本")
    if budget.truncated:
        blocks.append('<p class="note">文本内容过长，预览已截断。</p>')
    return blocks


def _slide_text(paragraph: ElementTree.Element) -> str:
    pieces: list[str] = []
    for node in paragraph.iter():
        if node.tag == f"{_A}t":
            pieces.append(node.text or "")
        elif node.tag == f"{_A}br":
            pieces.append("\n")
    return "".join(pieces)


def _pptx_slide_sections(
    slide: ElementTree.Element, number: int, budget: _TextBudget,
) -> list[str]:
    title_text = ""
    title_id = "0"
    bodies: list[tuple[str, str, str]] = []
    for shape in slide.iter():
        if shape.tag not in {f"{_P}sp", f"{_P}graphicFrame"}:
            continue
        paragraphs = [_slide_text(paragraph).strip() for paragraph in shape.iter(f"{_A}p")]
        text = "\n".join(part for part in paragraphs if part)
        if not text:
            continue
        identity = shape.find(f".//{_P}cNvPr")
        placeholder = shape.find(f".//{_P}ph")
        shape_id = (identity.get("id") if identity is not None else "") or "0"
        shape_name = (identity.get("name") if identity is not None else "") or f"元素 {shape_id}"
        kind = (placeholder.get("type") if placeholder is not None else "") or ""
        if kind in {"title", "ctrTitle"} and not title_text:
            title_text, title_id = text, shape_id
        else:
            bodies.append((shape_id, shape_name, text))
    if not title_text:
        title_text = f"Slide {number}"
    title_html = _html_text(budget.take(title_text))
    parts = [
        f'<section class="slide" data-slide="{number}">'
        f'<h2 data-shape-id="{html.escape(title_id, quote=True)}">{title_html}</h2>'
    ]
    for shape_id, shape_name, text in bodies:
        text = budget.take(text)
        if not text:
            continue
        parts.append(
            f'<div data-shape-id="{html.escape(shape_id, quote=True)}" '
            f'data-shape-name="{html.escape(shape_name, quote=True)}">'
        )
        for line in text.split("\n"):
            if line.strip():
                parts.append(f"<p>{_html_text(line.strip())}</p>")
        parts.append("</div>")
    parts.append("</section>")
    return parts


def _pptx_fallback(raw: bytes) -> list[str]:
    """Read ``ppt/slides/slideN.xml`` in numeric order and expose each slide's text."""
    with _OoxmlPackage(raw) as package:
        slides = sorted(
            (int(match.group(1)), name)
            for name in package.names
            if (match := _SLIDE_PART.fullmatch(name))
        )
        if not slides:
            raise ValueError("unsupported: PPTX 包中没有幻灯片")
        budget = _TextBudget()
        sections: list[str] = []
        for number, (_part_number, name) in enumerate(slides[:MAX_PREVIEW_SLIDES], 1):
            payload = package.read(name)
            if payload is not None:
                sections.extend(_pptx_slide_sections(_parse_ooxml(payload), number, budget))
    if len(slides) > MAX_PREVIEW_SLIDES:
        sections.append(f'<p class="note">演示文稿页数过多，仅显示前 {MAX_PREVIEW_SLIDES} 页。</p>')
    if budget.truncated:
        sections.append('<p class="note">文本内容过长，预览已截断。</p>')
    return sections


def _office_html(sections: list[str]) -> str:
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"><style>"
        "body{font:15px system-ui,sans-serif;max-width:960px;margin:2rem auto;"
        "padding:0 1rem;color:#20242a}"
        "table{border-collapse:collapse;margin:1rem 0;width:100%}"
        "td{border:1px solid #bbb;padding:.4rem}"
        "img{max-width:100%;height:auto}.slide{border-bottom:1px solid #bbb;padding:1rem 0}"
        ".note{color:#795500;background:#fff4ce;padding:.6rem;border-radius:.4rem}"
        "</style></head><body>" + "".join(sections) + "</body></html>"
    )


def _xls_number(value: float) -> str:
    """Render a BIFF numeric cell close to how Excel shows it, without a format table."""
    if value != value or value in {float("inf"), float("-inf")}:
        return str(value)
    if value.is_integer() and abs(value) < 1e16:
        return str(int(value))
    return f"{value:.15g}"


def _xls_cell_text(cell: Any, xlrd: Any, datemode: int) -> str:
    kind = cell.ctype
    if kind in {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK}:
        return ""
    if kind == xlrd.XL_CELL_TEXT:
        return str(cell.value)
    if kind == xlrd.XL_CELL_NUMBER:
        return _xls_number(float(cell.value))
    if kind == xlrd.XL_CELL_DATE:
        try:
            stamp = xlrd.xldate_as_datetime(cell.value, datemode)
        except (xlrd.XLDateError, ValueError, OverflowError):
            return _xls_number(float(cell.value))
        if (stamp.hour, stamp.minute, stamp.second, stamp.microsecond) == (0, 0, 0, 0):
            return stamp.strftime("%Y-%m-%d")
        return stamp.strftime("%Y-%m-%d %H:%M:%S")
    if kind == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    if kind == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value, "#ERROR")
    return str(cell.value)


def _xls_sections(raw: bytes) -> list[str]:
    """Read a legacy BIFF workbook with xlrd; only cached values are shown, never formulas."""
    import xlrd

    try:
        # xlrd diagnoses damaged OLE containers by printing to ``logfile`` (stdout by
        # default); the isolated worker reserves stdout for its JSON result.
        workbook = xlrd.open_workbook(
            file_contents=raw, on_demand=True, logfile=io.StringIO(),
        )
    except Exception as exc:
        detail = str(exc)
        if "encrypt" in detail.casefold():
            raise ValueError("该 .xls 工作簿已加密，无法预览；请先移除密码后重试。") from exc
        raise ValueError("unsupported: .xls 文件损坏或格式不受支持，无法预览。") from exc
    sections: list[str] = []
    try:
        names = workbook.sheet_names()
        budget = _TextBudget()
        for name in names[:MAX_XLS_SHEETS]:
            sheet = workbook.sheet_by_name(name)
            sections.append(f"<section><h2>{html.escape(str(name))}</h2><table><tbody>")
            for row_index in range(min(sheet.nrows, MAX_XLS_ROWS)):
                cells = sheet.row(row_index)[:MAX_XLS_COLUMNS]
                rendered = [
                    html.escape(budget.take(_xls_cell_text(cell, xlrd, workbook.datemode)))
                    for cell in cells
                ]
                sections.append(
                    "<tr>" + "".join(f"<td>{value}</td>" for value in rendered) + "</tr>"
                )
            if sheet.nrows > MAX_XLS_ROWS:
                sections.append(f"<tr><td>Preview limited to {MAX_XLS_ROWS} rows</td></tr>")
            sections.append("</tbody></table></section>")
        if len(names) > MAX_XLS_SHEETS:
            sections.append(f'<p class="note">工作表过多，仅显示前 {MAX_XLS_SHEETS} 个。</p>')
        if budget.truncated:
            sections.append('<p class="note">文本内容过长，预览已截断。</p>')
    except Exception as exc:
        raise ValueError("unsupported: .xls 文件损坏或格式不受支持，无法预览。") from exc
    finally:
        workbook.release_resources()
    return sections


def render_office(raw: bytes, suffix: str) -> str:
    if len(raw) > MAX_PREVIEW_BYTES:
        raise ValueError("Office preview is limited to 10 MB")
    suffix = suffix.casefold()
    sections: list[str] = []
    if suffix == ".docx":
        try:
            from docx import Document
        except ImportError:
            try:
                sections.extend(_docx_fallback(raw))
            except ValueError as exc:
                raise OfficeDependencyMissingError(
                    "dependency_missing: 当前环境未安装 python-docx，"
                    f"内置 DOCX 文本降级无法读取该文件（{exc}）"
                ) from exc
        else:
            document = Document(io.BytesIO(raw))
            for paragraph in document.paragraphs:
                text = html.escape(paragraph.text)
                if not text:
                    continue
                style = paragraph.style.name.casefold()
                if style.startswith("heading"):
                    try:
                        level = min(6, max(1, int(style.removeprefix("heading "))))
                    except ValueError:
                        level = 2
                    sections.append(f"<h{level}>{text}</h{level}>")
                else:
                    sections.append(f"<p>{text}</p>")
            for table in document.tables:
                sections.append("<table><tbody>")
                for row in table.rows:
                    sections.append("<tr>" + "".join(
                        f"<td>{html.escape(cell.text)}</td>" for cell in row.cells
                    ) + "</tr>")
                sections.append("</tbody></table>")
            sections.extend(_document_images(document))
    elif suffix == ".xlsx":
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise OfficeDependencyMissingError(
                "dependency_missing: 当前环境未安装 openpyxl，无法预览 .xlsx 文件"
            ) from exc

        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
        try:
            for sheet in workbook.worksheets:
                sections.append(f"<section><h2>{html.escape(sheet.title)}</h2><table><tbody>")
                for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    if row_number > 500:
                        sections.append("<tr><td>Preview limited to 500 rows</td></tr>")
                        break
                    sections.append("<tr>" + "".join(
                        f"<td>{html.escape(str(value)) if value is not None else ''}</td>"
                        for value in row
                    ) + "</tr>")
                sections.append("</tbody></table></section>")
        finally:
            workbook.close()
    elif suffix == ".xls":
        try:
            import xlrd  # noqa: F401 - imported here so a missing package maps to a product message
        except ImportError as exc:
            raise OfficeDependencyMissingError(
                "dependency_missing: 当前环境未安装 xlrd，无法预览 .xls 文件"
            ) from exc
        sections.extend(_xls_sections(raw))
    elif suffix == ".pptx":
        try:
            from pptx import Presentation
        except ImportError:
            try:
                sections.extend(_pptx_fallback(raw))
            except ValueError as exc:
                raise OfficeDependencyMissingError(
                    "dependency_missing: 当前环境未安装 python-pptx，"
                    f"内置 PPTX 文本降级无法读取该文件（{exc}）"
                ) from exc
        else:
            presentation = Presentation(io.BytesIO(raw))
            for index, slide in enumerate(presentation.slides, 1):
                title_shape = slide.shapes.title
                title = title_shape.text if title_shape else f"Slide {index}"
                title_id = title_shape.shape_id if title_shape else 0
                sections.append(
                    f"<section class=\"slide\" data-slide=\"{index}\">"
                    f"<h2 data-shape-id=\"{title_id}\">{html.escape(title)}</h2>"
                )
                for shape in slide.shapes:
                    if shape == title_shape:
                        continue
                    sections.append(
                        f"<div data-shape-id=\"{shape.shape_id}\" "
                        f"data-shape-name=\"{html.escape(shape.name, quote=True)}\">"
                    )
                    if getattr(shape, "has_text_frame", False):
                        for paragraph in shape.text_frame.paragraphs:
                            if paragraph.text:
                                sections.append(f"<p>{html.escape(paragraph.text)}</p>")
                    if getattr(shape, "shape_type", None) == 13:
                        image = shape.image
                        mime = mimetypes.guess_type("image." + image.ext)[0] or "image/png"
                        sections.append(f'<img alt="" src="{_data_url(image.blob, mime)}">')
                    sections.append("</div>")
                sections.append("</section>")
    else:
        raise ValueError("Only .docx, .xlsx, .xls, and .pptx files can be previewed")
    return _office_html(sections)
