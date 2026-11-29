"""Workspace-scoped Office document sessions for viewer panels and agents.

This module is the dependency-light counterpart to the frontend preview. It owns
one parsed snapshot per workspace document and exposes the contract the viewer
panels and agent tools need:

* stable ``document_id`` (workspace root + relative path), revision from
  ``mtime_ns``/``size`` plus sha256 content, and a bounded parse cache;
* outline and per-unit anchors (``docx p:N`` / ``t:N``, ``pptx slide:N`` /
  ``slide:N/shape:ID`` / table ``R{r}C{c}``, ``xlsx Sheet!A1``, ``pdf page:N``);
* 4 MiB base64 chunk reads with continuation tokens (100 MiB file cap, 512 MiB
  uncompressed ZIP cap, 24 KiB text budget);
* per-viewer ``get_view`` / ``show_in_viewer`` / ``report_view`` state;
* binary save with base-revision conflict detection (atomic replace).

Parsing uses the standard library for DOCX/PPTX XML and openpyxl (when present)
for XLSX. Missing optional parsers never fail ``open`` — the document still has
revision/chunks, just an empty text index.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

MAX_FILE_BYTES = 100 * 1024 * 1024
"""Largest office file the session service accepts."""

MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
"""Largest total ZIP expansion accepted while indexing."""

MAX_ARCHIVE_ENTRIES = 10_000
MAX_MEMBER_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 4 * 1024 * 1024
MAX_CHUNK_BYTES = 4 * 1024 * 1024
TEXT_BUDGET_CHARS = 24 * 1024
CACHE_ENTRIES = 8

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"

_OFFICE_SUFFIXES = {
    ".docx": "document",
    ".doc": "document",
    ".odt": "document",
    ".pptx": "presentation",
    ".ppt": "presentation",
    ".odp": "presentation",
    ".xlsx": "spreadsheet",
    ".xlsm": "spreadsheet",
    ".xls": "spreadsheet",
    ".pdf": "pdf",
}

_ANCHOR_PREFIX = re.compile(r"^(?:docx|pptx|xlsx|pdf)\s*(?:[:/]\s*|\s+)", re.IGNORECASE)
_CELL_RE = re.compile(r"^([A-Za-z]{1,3})([1-9][0-9]{0,6})$")


class DocumentServiceError(RuntimeError):
    """Classified document-session failure; the router maps ``status``."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _error(code: str, message: str, status: int) -> DocumentServiceError:
    return DocumentServiceError(code, message, status)


@dataclass
class DocumentRecord:
    """One parsed document snapshot. ``units`` are the addressable text atoms."""

    document_id: str
    root: str
    path: str
    absolute_path: str
    kind: str
    revision: str
    size: int
    mtime_ns: int
    units: list[dict[str, Any]] = field(default_factory=list)
    outline: list[dict[str, Any]] = field(default_factory=list)
    paragraph_count: int = 0
    table_count: int = 0
    slide_count: int = 0
    slides: dict[int, dict[str, Any]] = field(default_factory=dict)
    sheets: dict[str, int] = field(default_factory=dict)
    page_count: int | None = None
    parsed_at: float = 0.0

    def metadata(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "path": self.path,
            "kind": self.kind,
            "revision": self.revision,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "outline": list(self.outline),
            "anchor_syntax": _anchor_syntax(self.kind),
        }


def _anchor_syntax(kind: str) -> str:
    if kind == "document":
        return "docx p:N (paragraph) or t:N (table)"
    if kind == "presentation":
        return "pptx slide:N[/shape:ID[/table:R{r}C{c}]]"
    if kind == "spreadsheet":
        return "xlsx Sheet1!A1"
    if kind == "pdf":
        return "pdf page:N"
    return ""


def _within(base: Path, candidate: Path) -> bool:
    return candidate == base or base in candidate.parents


def _resolve_target(root: str, value: str, *, must_exist: bool = True) -> tuple[Path, str]:
    base = Path(root).expanduser().resolve()
    candidate = Path(value).expanduser()
    candidate = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    if not _within(base, candidate) or candidate == base:
        raise _error("invalid_path", "Document must stay inside the workspace root", 400)
    if must_exist and not candidate.is_file():
        raise _error("not_found", f"Document not found: {value}", 404)
    relative = candidate.relative_to(base).as_posix()
    return candidate, relative


def _document_id(root: str, relative: str) -> str:
    digest = hashlib.sha256(f"{root}\0{relative}".encode("utf-8")).hexdigest()
    return digest[:24]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _open_zip(path: Path) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise _error("invalid_document", f"Invalid Office container: {exc}", 422) from exc
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise _error("too_large", "Office archive has too many entries", 413)
    total = 0
    for info in infos:
        if info.file_size > MAX_MEMBER_BYTES:
            raise _error("too_large", f"Office archive member is too large: {info.filename}", 413)
        total += info.file_size
    if total > MAX_UNCOMPRESSED_BYTES:
        raise _error("too_large", "Office archive expands beyond the 512 MB preview limit", 413)
    return archive


def _read_member(archive: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        return archive.read(name)
    except KeyError:
        return None
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise _error("invalid_document", f"Cannot read {name}: {exc}", 422) from exc


def _xml(data: bytes) -> ElementTree.Element:
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise _error("invalid_document", f"Invalid Office XML: {exc}", 422) from exc


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(parent: ElementTree.Element, local: str) -> ElementTree.Element | None:
    return next((item for item in parent if _local(item.tag) == local), None)


def _attribute(element: ElementTree.Element, local: str) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == local:
            return value
    return None


def _word_text(paragraph: ElementTree.Element) -> str:
    parts: list[str] = []
    for node in paragraph.iter():
        tag = _local(node.tag)
        if tag == "t":
            parts.append(node.text or "")
        elif tag == "tab":
            parts.append("\t")
        elif tag in {"br", "cr"}:
            parts.append("\n")
    return "".join(parts).strip()


def _style_names(data: bytes | None) -> dict[str, str]:
    if data is None:
        return {}
    try:
        root = _xml(data)
    except DocumentServiceError:
        return {}
    names: dict[str, str] = {}
    for style in root:
        if _local(style.tag) != "style":
            continue
        style_id = _attribute(style, "styleId")
        name = _child(style, "name")
        if style_id and name is not None:
            names[style_id] = _attribute(name, "val") or style_id
    return names


def _docx_heading(paragraph: ElementTree.Element, styles: dict[str, str]) -> int | None:
    ppr = _child(paragraph, "pPr")
    if ppr is None:
        return None
    outline = _child(ppr, "outlineLvl")
    if outline is not None:
        try:
            return min(9, int(_attribute(outline, "val") or "0") + 1)
        except ValueError:
            pass
    style = _child(ppr, "pStyle")
    if style is None:
        return None
    style_id = _attribute(style, "val") or ""
    name = styles.get(style_id, style_id)
    match = re.search(r"heading\s*([1-9])", name, re.IGNORECASE)
    return int(match.group(1)) if match else None


def _parse_docx(path: Path) -> dict[str, Any]:
    try:
        with _open_zip(path) as archive:
            document_xml = _read_member(archive, "word/document.xml")
            styles_xml = _read_member(archive, "word/styles.xml")
    except zipfile.BadZipFile as exc:  # pragma: no cover - _open_zip handles most
        raise _error("invalid_document", f"Invalid DOCX container: {exc}", 422) from exc
    if document_xml is None:
        raise _error("invalid_document", "DOCX is missing word/document.xml", 422)
    root = _xml(document_xml)
    body = _child(root, "body")
    if body is None:
        raise _error("invalid_document", "DOCX has no document body", 422)
    styles = _style_names(styles_xml)
    units: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    paragraph_index = 0
    table_index = 0
    for child in body:
        tag = _local(child.tag)
        if tag == "p":
            paragraph_index += 1
            text = _word_text(child)
            if text:
                heading = _docx_heading(child, styles)
                units.append({"anchor": f"p:{paragraph_index}", "text": text, "kind": "paragraph"})
                if heading is not None:
                    outline.append({"anchor": f"p:{paragraph_index}", "title": text[:200], "level": heading})
        elif tag == "tbl":
            table_index += 1
            rows: list[list[str]] = []
            for row in child:
                if _local(row.tag) != "tr":
                    continue
                cells = []
                for cell in row:
                    if _local(cell.tag) != "tc":
                        continue
                    cell_text = "\n".join(part for part in (_word_text(p) for p in cell if _local(p.tag) == "p") if part)
                    cells.append(cell_text)
                if cells:
                    rows.append(cells)
            if rows:
                units.append({
                    "anchor": f"t:{table_index}",
                    "text": "\n".join("\t".join(cells) for cells in rows),
                    "kind": "table",
                })
    return {
        "units": units, "outline": outline,
        "paragraph_count": paragraph_index, "table_count": table_index,
    }


def _pptx_text(paragraph: ElementTree.Element) -> str:
    parts: list[str] = []
    for node in paragraph.iter():
        if node.tag == f"{_A}t":
            parts.append(node.text or "")
        elif node.tag == f"{_A}br":
            parts.append("\n")
    return "".join(parts).strip()


def _pptx_shape_text(shape: ElementTree.Element) -> str:
    tx_body = shape.find(f"{_P}txBody")
    if tx_body is None:
        tx_body = shape.find(f"{_A}txBody")
    if tx_body is None:
        return ""
    return "\n".join(text for text in (_pptx_text(p) for p in tx_body.findall(f"{_A}p")) if text)


def _parse_pptx(path: Path) -> dict[str, Any]:
    try:
        with _open_zip(path) as archive:
            names = sorted(
                (name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
                key=lambda name: int(re.search(r"(\d+)\.xml$", name).group(1)),  # type: ignore[union-attr]
            )
            slide_data = [(name, _read_member(archive, name)) for name in names]
    except zipfile.BadZipFile as exc:  # pragma: no cover
        raise _error("invalid_document", f"Invalid PPTX container: {exc}", 422) from exc
    units: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    slides: dict[int, dict[str, Any]] = {}
    slide_unit_index: dict[int, int] = {}
    for index, (_name, data) in enumerate(slide_data, 1):
        if data is None:
            continue
        root = _xml(data)
        slide_texts: list[str] = []
        shapes: dict[str, dict[str, Any]] = {}
        title = ""
        for shape in root.iter(f"{_P}sp"):
            c_nv_pr = shape.find(f".//{_P}cNvPr")
            shape_id = c_nv_pr.get("id") if c_nv_pr is not None else None
            text = _pptx_shape_text(shape)
            if shape_id:
                shapes[shape_id] = {"table": None}
            if text:
                slide_texts.append(text)
                if shape_id:
                    units.append({"anchor": f"slide:{index}/shape:{shape_id}", "text": text, "kind": "shape"})
                ph = shape.find(f".//{_P}ph")
                if not title and ph is not None and ph.get("type") in {"title", "ctrTitle"}:
                    title = text
        for tag in (f"{_P}pic", f"{_P}cxnSp"):
            for shape in root.iter(tag):
                c_nv_pr = shape.find(f".//{_P}cNvPr")
                shape_id = c_nv_pr.get("id") if c_nv_pr is not None else None
                if shape_id:
                    shapes[shape_id] = {"table": None}
        for frame in root.iter(f"{_P}graphicFrame"):
            c_nv_pr = frame.find(f".//{_P}cNvPr")
            shape_id = c_nv_pr.get("id") if c_nv_pr is not None else None
            table = frame.find(f".//{_A}tbl")
            rows = table.findall(f"{_A}tr") if table is not None else []
            row_count = len(rows)
            column_count = 0
            for row in rows:
                column_count = max(column_count, len(row.findall(f"{_A}tc")))
            if shape_id:
                shapes[shape_id] = {"table": (row_count, column_count) if table is not None else None}
            if table is not None:
                cells_text = []
                for row in rows:
                    cells = [" ".join(text for text in (_pptx_text(p) for p in cell.iter(f"{_A}p")) if text)
                             for cell in row.findall(f"{_A}tc")]
                    cells_text.append("\t".join(cells))
                text = "\n".join(cells_text).strip()
                if text:
                    slide_texts.append(text)
                    if shape_id:
                        units.append({"anchor": f"slide:{index}/shape:{shape_id}", "text": text, "kind": "table"})
        slide_text = "\n".join(slide_texts).strip()
        slide_title = title or (slide_text.split("\n", 1)[0][:200] if slide_text else f"Slide {index}")
        slide_unit_index[index] = len(units)
        units.append({"anchor": f"slide:{index}", "text": slide_text, "kind": "slide"})
        outline.append({"anchor": f"slide:{index}", "title": slide_title, "level": 1})
        slides[index] = {"shapes": shapes, "title": slide_title}
    return {"units": units, "outline": outline, "slide_count": len(slide_data), "slides": slides,
            "slide_unit_index": slide_unit_index}


def _parse_xlsx(path: Path) -> dict[str, Any]:
    units: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    sheets: dict[str, int] = {}
    try:
        from openpyxl import load_workbook
    except ImportError:
        return {"units": [], "outline": [], "sheets": {}}
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises many concrete types
        raise _error("invalid_document", f"Cannot open workbook: {exc}", 422) from exc
    try:
        for sheet in workbook.worksheets:
            sheets[sheet.title] = int(sheet.max_row or 0)
            outline.append({"anchor": f"{sheet.title}!A1", "title": sheet.title, "level": 1})
            rows = 0
            for row_number, values in enumerate(sheet.iter_rows(values_only=True), 1):
                rows += 1
                if rows > 20_000:
                    break
                cells = ["" if value is None else str(value) for value in values]
                while cells and cells[-1] == "":
                    cells.pop()
                text = "\t".join(cells).strip()
                if text:
                    units.append({"anchor": f"{sheet.title}!A{row_number}", "text": text, "kind": "row"})
    finally:
        workbook.close()
    return {"units": units, "outline": outline, "sheets": sheets}


def _parse_pdf(path: Path) -> dict[str, Any]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"units": [], "outline": [], "page_count": None}
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise _error("invalid_document", f"Cannot open PDF: {exc}", 422) from exc
    units: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    for index, page in enumerate(reader.pages, 1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if text:
            units.append({"anchor": f"page:{index}", "text": text, "kind": "page"})
        outline.append({"anchor": f"page:{index}", "title": f"Page {index}", "level": 1})
    return {"units": units, "outline": outline, "page_count": len(reader.pages)}


def _parse_document(path: Path, suffix: str) -> dict[str, Any]:
    if suffix == ".docx":
        return _parse_docx(path)
    if suffix == ".pptx":
        return _parse_pptx(path)
    if suffix in {".xlsx", ".xlsm"}:
        return _parse_xlsx(path)
    if suffix == ".pdf":
        return _parse_pdf(path)
    # Legacy or ODF: chunks remain readable, text index is empty until a
    # dedicated parser lands.
    return {"units": [], "outline": []}


def _strip_prefix(raw: str) -> str:
    return _ANCHOR_PREFIX.sub("", raw.strip())


class DocumentService:
    """One process-wide session store; tests may construct isolated instances."""

    def __init__(self, *, max_records: int = CACHE_ENTRIES) -> None:
        self._lock = threading.RLock()
        self._records: OrderedDict[str, DocumentRecord] = OrderedDict()
        self._views: dict[str, dict[str, Any]] = {}
        self._revision_cache: dict[tuple[str, int, int], str] = {}
        self._max_records = max_records

    # -- open / read ----------------------------------------------------
    def open_document(self, root: str, path: str, viewer_id: str = "default") -> dict[str, Any]:
        target, relative = _resolve_target(root, path)
        base = str(Path(root).expanduser().resolve())
        suffix = target.suffix.casefold()
        if suffix not in _OFFICE_SUFFIXES:
            raise _error("unsupported_format", f"Unsupported document format: {suffix}", 415)
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            raise _error("too_large", "Document exceeds the 100 MB session limit", 413)
        stat = target.stat()
        key = (str(target), stat.st_mtime_ns, stat.st_size)
        with self._lock:
            revision = self._revision_cache.get(key)
        if revision is None:
            revision = _sha256_file(target)
            with self._lock:
                self._revision_cache[key] = revision
        document_id = _document_id(base, relative)
        with self._lock:
            existing = self._records.get(document_id)
            if existing is not None and existing.revision == revision and existing.mtime_ns == stat.st_mtime_ns:
                record = existing
                self._records.move_to_end(document_id)
            else:
                record = DocumentRecord(
                    document_id=document_id, root=base, path=relative, absolute_path=str(target),
                    kind=_OFFICE_SUFFIXES[suffix], revision=revision, size=size, mtime_ns=stat.st_mtime_ns,
                    parsed_at=time.time(),
                )
                try:
                    parsed = _parse_document(target, suffix)
                except DocumentServiceError:
                    raise
                except Exception as exc:
                    raise _error("invalid_document", f"Cannot parse document: {exc}", 422) from exc
                record.units = parsed.get("units", [])
                record.outline = parsed.get("outline", [])
                record.paragraph_count = int(parsed.get("paragraph_count", 0))
                record.table_count = int(parsed.get("table_count", 0))
                record.slide_count = int(parsed.get("slide_count", 0))
                record.slides = parsed.get("slides", {})
                record.sheets = parsed.get("sheets", {})
                record.page_count = parsed.get("page_count")
                self._records[document_id] = record
                self._records.move_to_end(document_id)
                while len(self._records) > self._max_records:
                    self._records.popitem(last=False)
            # Remember the slide-first index so shape anchors resolve to a unit.
            slide_indices = getattr(record, "_slide_unit_index", None)
            if slide_indices is None and record.kind == "presentation":
                slide_indices = {}
                for index, unit in enumerate(record.units):
                    match = re.fullmatch(r"slide:(\d+)", str(unit.get("anchor", "")))
                    if match:
                        slide_indices[int(match.group(1))] = index
                record.__dict__["_slide_unit_index"] = slide_indices
        viewer = self.get_view(viewer_id, document_id)
        if viewer.get("document_id") != document_id:
            viewer = self.show_in_viewer(viewer_id, document_id)
        return {**record.metadata(), "viewer": viewer}

    def _record(self, document_id: str) -> DocumentRecord:
        with self._lock:
            record = self._records.get(document_id)
        if record is None:
            raise _error("document_not_found", "Document session has expired; open it again", 404)
        return record

    def read_chunk(
        self, document_id: str | None = None, *, offset: int = 0, max_bytes: int = CHUNK_BYTES,
        token: str | None = None,
    ) -> dict[str, Any]:
        if token:
            parts = token.split(":")
            if len(parts) != 3:
                raise _error("invalid_token", "Malformed chunk continuation token", 422)
            document_id, offset_text, revision = parts
            try:
                offset = int(offset_text)
            except ValueError as exc:
                raise _error("invalid_token", "Malformed chunk offset", 422) from exc
            record = self._record(document_id)
            if record.revision != revision:
                raise _error("stale_revision", "Document changed since this chunk token was issued", 409)
        if document_id is None:
            raise _error("invalid_request", "document_id or token is required", 422)
        record = self._record(document_id)
        if not isinstance(offset, int) or offset < 0:
            raise _error("invalid_request", "offset must be a non-negative integer", 422)
        if not isinstance(max_bytes, int) or max_bytes <= 0:
            raise _error("invalid_request", "max_bytes must be a positive integer", 422)
        max_bytes = min(max_bytes, MAX_CHUNK_BYTES)
        path = Path(record.absolute_path)
        total = record.size
        with path.open("rb") as handle:
            handle.seek(min(offset, total))
            data = handle.read(max_bytes)
        next_offset = min(total, offset + len(data))
        return {
            "document_id": record.document_id,
            "revision": record.revision,
            "offset": offset,
            "next_offset": next_offset,
            "eof": next_offset >= total,
            "total_bytes": total,
            "max_chunk_bytes": MAX_CHUNK_BYTES,
            "next_token": None if next_offset >= total else f"{record.document_id}:{next_offset}:{record.revision}",
            "data_base64": base64.b64encode(data).decode("ascii"),
        }

    def read_text(self, document_id: str, *, anchor: str | None = None, max_chars: int = TEXT_BUDGET_CHARS) -> dict[str, Any]:
        record = self._record(document_id)
        start = 0
        start_anchor: str | None = None
        if anchor:
            start_anchor, start = self._resolve_anchor(record, anchor)
        budget = max(0, min(int(max_chars), TEXT_BUDGET_CHARS))
        pieces: list[str] = []
        used = 0
        for unit in record.units[start:]:
            text = str(unit.get("text", ""))
            if not text:
                continue
            if used + len(text) > budget:
                pieces.append(text[: max(0, budget - used)])
                used = budget
                break
            pieces.append(text)
            used += len(text)
        return {
            "document_id": record.document_id,
            "revision": record.revision,
            "anchor": start_anchor or (record.units[start].get("anchor") if start < len(record.units) else None),
            "text": "\n\n".join(pieces),
            "truncated": used >= budget,
            "max_chars": TEXT_BUDGET_CHARS,
        }

    def search_document(self, document_id: str, query: str, *, limit: int = 20) -> dict[str, Any]:
        record = self._record(document_id)
        needle = query.strip().casefold()
        if not needle:
            raise _error("invalid_request", "query must not be empty", 422)
        limit = max(1, min(int(limit), 100))
        matches: list[dict[str, Any]] = []
        for unit in record.units:
            text = str(unit.get("text", ""))
            position = text.casefold().find(needle)
            if position < 0:
                continue
            start = max(0, position - 80)
            snippet = text[start:position + len(query) + 120]
            matches.append({
                "anchor": unit.get("anchor"),
                "kind": unit.get("kind"),
                "snippet": ("…" if start > 0 else "") + snippet + ("…" if position + len(query) + 120 < len(text) else ""),
            })
            if len(matches) >= limit:
                break
        return {"document_id": record.document_id, "revision": record.revision, "query": query, "matches": matches}

    # -- viewer state ---------------------------------------------------
    def get_view(self, viewer_id: str = "default", document_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = self._views.get(viewer_id)
        if state is None or (document_id is not None and state.get("document_id") != document_id):
            return {"viewer_id": viewer_id}
        return dict(state)

    def show_in_viewer(
        self, viewer_id: str, document_id: str, *, anchor: str | None = None, revision: str | None = None,
    ) -> dict[str, Any]:
        record = self._record(document_id)
        if revision is not None and revision != record.revision:
            raise _error("stale_revision", "Document changed; reopen before showing this anchor", 409)
        if anchor is None:
            anchor = record.outline[0]["anchor"] if record.outline else (record.units[0]["anchor"] if record.units else None)
        else:
            anchor, _ = self._resolve_anchor(record, anchor)
        state = {
            "viewer_id": viewer_id, "document_id": record.document_id, "path": record.path,
            "revision": record.revision, "anchor": anchor, "updated_at": time.time(),
        }
        with self._lock:
            self._views[viewer_id] = state
        return dict(state)

    def report_view(
        self, viewer_id: str, document_id: str, *, anchor: str | None = None,
        page: int | None = None, selection: str | None = None,
    ) -> dict[str, Any]:
        record = self._record(document_id)
        if anchor is None and page is not None:
            anchor = f"page:{int(page)}"
        if anchor is not None:
            anchor, _ = self._resolve_anchor(record, anchor)
        state = {
            "viewer_id": viewer_id, "document_id": record.document_id, "path": record.path,
            "revision": record.revision, "anchor": anchor,
            "selection": (selection or "")[:4000] or None,
            "updated_at": time.time(),
        }
        with self._lock:
            self._views[viewer_id] = state
        return dict(state)

    # -- revision / save ------------------------------------------------
    def check_document(self, document_id: str) -> dict[str, Any]:
        record = self._record(document_id)
        path = Path(record.absolute_path)
        if not path.is_file():
            return {"document_id": document_id, "missing": True, "changed": True, "revision": None}
        stat = path.stat()
        changed = stat.st_mtime_ns != record.mtime_ns or stat.st_size != record.size
        revision = record.revision
        if changed:
            key = (str(path), stat.st_mtime_ns, stat.st_size)
            with self._lock:
                revision = self._revision_cache.get(key)
            if revision is None:
                revision = _sha256_file(path)
                with self._lock:
                    self._revision_cache[key] = revision
            changed = revision != record.revision
        return {
            "document_id": document_id, "changed": changed,
            "revision": revision, "previous_revision": record.revision,
        }

    def save_document(
        self, root: str, path: str, data: bytes, *, base_revision: str | None, create: bool = False,
    ) -> dict[str, Any]:
        target, _relative = _resolve_target(root, path, must_exist=False)
        suffix = target.suffix.casefold()
        if suffix not in _OFFICE_SUFFIXES:
            raise _error("unsupported_format", f"Unsupported document format: {suffix}", 415)
        if len(data) > MAX_FILE_BYTES:
            raise _error("too_large", "Document exceeds the 100 MB session limit", 413)
        exists = target.exists()
        if exists and not create:
            if not base_revision:
                raise _error("invalid_request", "base_revision is required when overwriting an existing document", 422)
            current = _sha256_file(target)
            if current != base_revision:
                raise _error("stale_revision", "Document changed on disk; reopen before saving", 409)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        revision = hashlib.sha256(data).hexdigest()
        stat = target.stat()
        with self._lock:
            self._revision_cache[(str(target), stat.st_mtime_ns, stat.st_size)] = revision
        return {"path": target.as_posix(), "revision": revision, "size": len(data), "saved": True}

    # -- anchor validation ---------------------------------------------
    def _resolve_anchor(self, record: DocumentRecord, raw: str) -> tuple[str, int]:
        text = _strip_prefix(raw)
        if record.kind == "document":
            match = re.fullmatch(r"p:(\d+)", text, re.IGNORECASE)
            if match:
                index = int(match.group(1))
                if not 1 <= index <= record.paragraph_count:
                    raise _error("invalid_anchor", f"Paragraph anchor out of range: {raw}", 422)
                return f"p:{index}", self._unit_index(record, f"p:{index}")
            match = re.fullmatch(r"t:(\d+)", text, re.IGNORECASE)
            if match:
                index = int(match.group(1))
                if not 1 <= index <= record.table_count:
                    raise _error("invalid_anchor", f"Table anchor out of range: {raw}", 422)
                return f"t:{index}", self._unit_index(record, f"t:{index}")
            raise _error("invalid_anchor", f"Expected a Word p:N or t:N anchor, got {raw}", 422)
        if record.kind == "presentation":
            match = re.fullmatch(r"slide:(\d+)(?:/shape:([^/]+))?(?:/table:R(\d+)C(\d+))?", text, re.IGNORECASE)
            if not match:
                raise _error("invalid_anchor", f"Expected a PPTX slide:N[/shape:ID] anchor, got {raw}", 422)
            slide = int(match.group(1))
            if not 1 <= slide <= max(record.slide_count, max(record.slides, default=0)):
                raise _error("invalid_anchor", f"Slide anchor out of range: {raw}", 422)
            shape_id = match.group(2)
            if shape_id is not None:
                shape = record.slides.get(slide, {}).get("shapes", {}).get(shape_id)
                if shape is None:
                    raise _error("invalid_anchor", f"Shape {shape_id} does not exist on slide {slide}", 422)
                if match.group(3) is not None and match.group(4) is not None:
                    table = shape.get("table")
                    row, column = int(match.group(3)), int(match.group(4))
                    if table is None:
                        raise _error("invalid_anchor", f"Shape {shape_id} is not a table", 422)
                    if not (1 <= row <= table[0] and 1 <= column <= table[1]):
                        raise _error("invalid_anchor", f"Table cell R{row}C{column} is out of range", 422)
                    return f"slide:{slide}/shape:{shape_id}/table:R{row}C{column}", self._slide_unit(record, slide)
            anchor = f"slide:{slide}" + (f"/shape:{shape_id}" if shape_id is not None else "")
            return anchor, self._slide_unit(record, slide)
        if record.kind == "spreadsheet":
            match = re.fullmatch(r"(?:'((?:[^']|'')+)'|([^!]+))!([A-Za-z]{1,3}[1-9][0-9]{0,6})", text)
            if not match:
                raise _error("invalid_anchor", f"Expected an Excel Sheet!A1 anchor, got {raw}", 422)
            sheet = (match.group(1) or match.group(2) or "").replace("''", "'")
            actual = next((name for name in record.sheets if name.casefold() == sheet.casefold()), None)
            if actual is None:
                raise _error("invalid_anchor", f"Worksheet not found: {sheet}", 422)
            cell = match.group(3).upper()
            quote = f"'{actual.replace(chr(39), chr(39) * 2)}'" if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff]+", actual) else actual
            anchor = f"{quote}!{cell}"
            return anchor, self._unit_index(record, f"{actual}!A{_CELL_RE.fullmatch(cell).group(2)}")  # type: ignore[union-attr]
        if record.kind == "pdf":
            match = re.fullmatch(r"page:(\d+)", text, re.IGNORECASE)
            if not match:
                raise _error("invalid_anchor", f"Expected a PDF page:N anchor, got {raw}", 422)
            page = int(match.group(1))
            if record.page_count is not None and not 1 <= page <= record.page_count:
                raise _error("invalid_anchor", f"PDF page out of range: {raw}", 422)
            return f"page:{page}", self._unit_index(record, f"page:{page}")
        raise _error("invalid_anchor", f"Unsupported anchor for {record.kind}: {raw}", 422)

    @staticmethod
    def _unit_index(record: DocumentRecord, anchor: str) -> int:
        for index, unit in enumerate(record.units):
            if unit.get("anchor") == anchor:
                return index
        return 0

    @staticmethod
    def _slide_unit(record: DocumentRecord, slide: int) -> int:
        indices: dict[int, int] = record.__dict__.get("_slide_unit_index", {})
        if slide in indices:
            return indices[slide]
        for index, unit in enumerate(record.units):
            if unit.get("anchor") == f"slide:{slide}":
                return index
        return 0

    # -- listing --------------------------------------------------------
    def list_documents(self, viewer_id: str = "default") -> dict[str, Any]:
        with self._lock:
            documents = [record.metadata() for record in self._records.values()]
            view = self._views.get(viewer_id)
        return {"viewer_id": viewer_id, "viewer": dict(view) if view else {"viewer_id": viewer_id}, "documents": documents}


def _default_service() -> DocumentService:
    global _SERVICE
    try:
        return _SERVICE
    except NameError:
        _SERVICE = DocumentService()
        return _SERVICE


def reset_document_service() -> DocumentService:
    """Replace the process-wide service (tests / app restarts)."""
    global _SERVICE
    _SERVICE = DocumentService()
    return _SERVICE


def open_document(root: str, path: str, viewer_id: str = "default") -> dict[str, Any]:
    return _default_service().open_document(root, path, viewer_id)


def read_chunk(document_id: str | None = None, *, offset: int = 0, max_bytes: int = CHUNK_BYTES, token: str | None = None) -> dict[str, Any]:
    return _default_service().read_chunk(document_id, offset=offset, max_bytes=max_bytes, token=token)


def read_text(document_id: str, *, anchor: str | None = None, max_chars: int = TEXT_BUDGET_CHARS) -> dict[str, Any]:
    return _default_service().read_text(document_id, anchor=anchor, max_chars=max_chars)


def search_document(document_id: str, query: str, *, limit: int = 20) -> dict[str, Any]:
    return _default_service().search_document(document_id, query, limit=limit)


def get_view(viewer_id: str = "default", document_id: str | None = None) -> dict[str, Any]:
    return _default_service().get_view(viewer_id, document_id)


def show_in_viewer(viewer_id: str, document_id: str, *, anchor: str | None = None, revision: str | None = None) -> dict[str, Any]:
    return _default_service().show_in_viewer(viewer_id, document_id, anchor=anchor, revision=revision)


def report_view(viewer_id: str, document_id: str, *, anchor: str | None = None, page: int | None = None, selection: str | None = None) -> dict[str, Any]:
    return _default_service().report_view(viewer_id, document_id, anchor=anchor, page=page, selection=selection)


def check_document(document_id: str) -> dict[str, Any]:
    return _default_service().check_document(document_id)


def save_document(root: str, path: str, data: bytes, *, base_revision: str | None, create: bool = False) -> dict[str, Any]:
    return _default_service().save_document(root, path, data, base_revision=base_revision, create=create)


def list_documents(viewer_id: str = "default") -> dict[str, Any]:
    return _default_service().list_documents(viewer_id)
