"""DOCX review workflow: comments and tracked changes without Word.

python-docx can create, read, replace and export documents but it has no API for
comments or revisions. This module edits the OOXML parts directly with ``lxml``
(already required by python-docx) while preserving every other ZIP member, so a
document round-trips through Atlas with its styles, numbering and relationships
intact.

Public operations are workspace-scoped like :mod:`atlas.office.kit` and return a
dict instead of raising for expected failures::

    {"status": "ok", ...}
    {"status": "error", "code": "...", "message": "..."}

Supported actions:

* comments — ``list``, ``add`` (paragraph-anchored, optional quote match);
* revisions — ``list``, ``insert``, ``delete`` (tracked), ``accept``, ``reject``.

Only the main document part is rewritten for revisions; comments also touch
``comments.xml``, the document relationships and ``[Content_Types].xml``.
"""

from __future__ import annotations

import os
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_TEXT_CHARS = 4_000

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_COMMENTS_CT = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"
)
_COMMENTS_REL = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"
)
_CONTENT_TYPES = "[Content_Types].xml"
_DOCUMENT = "word/document.xml"
_COMMENTS = "word/comments.xml"
_DOCUMENT_RELS = "word/_rels/document.xml.rels"

_ERROR_CODES = frozenset({
    "invalid_path", "input_missing", "unsupported_format", "invalid_request",
    "invalid_document", "not_found", "failed",
})


class DocxReviewError(ValueError):
    """A classified request failure (never crosses the API boundary as a 500)."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"status": "error", "code": code, "message": message, **extra}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve(source: str | os.PathLike[str], root: str | None) -> Path:
    raw = Path(source).expanduser()
    if any(part == ".." for part in raw.parts):
        raise DocxReviewError("invalid_path", "path must not contain '..'")
    if root is not None:
        base = Path(root).expanduser()
        if not base.is_absolute():
            raise DocxReviewError("invalid_path", "root must be an absolute directory")
        base = base.resolve()
        candidate = raw.resolve() if raw.is_absolute() else (base / raw).resolve()
        if candidate != base and base not in candidate.parents:
            raise DocxReviewError("invalid_path", "document escapes the workspace root")
    else:
        candidate = raw.resolve()
    if not candidate.is_file():
        raise DocxReviewError("input_missing", f"document not found: {candidate}")
    if candidate.suffix.casefold() != ".docx":
        raise DocxReviewError("unsupported_format", "only .docx supports comments and tracked changes")
    return candidate


def _load_lxml() -> Any:
    try:
        from lxml import etree
    except ImportError as exc:  # python-docx normally brings lxml with it
        raise DocxReviewError(
            "failed", "lxml is required for DOCX review editing; pip install lxml",
        ) from exc
    return etree


def _w(tag: str) -> str:
    return f"{{{_W_NS}}}{tag}"


class _Parts:
    """One DOCX package held in memory so a failed edit leaves the source alone."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.etree = _load_lxml()
        self.parser = self.etree.XMLParser(resolve_entities=False, remove_blank_text=False)
        try:
            with zipfile.ZipFile(path) as archive:
                self.order = [info.filename for info in archive.infolist()]
                self.infos = {info.filename: info for info in archive.infolist()}
                self.parts = {name: archive.read(name) for name in self.order}
        except (zipfile.BadZipFile, OSError) as exc:
            raise DocxReviewError("invalid_document", f"invalid DOCX container: {exc}") from exc
        if _DOCUMENT not in self.parts:
            raise DocxReviewError("invalid_document", "DOCX is missing word/document.xml")

    def xml(self, name: str) -> Any:
        data = self.parts.get(name)
        if data is None:
            raise DocxReviewError("invalid_document", f"DOCX is missing {name}")
        try:
            return self.etree.fromstring(data, self.parser)
        except self.etree.XMLSyntaxError as exc:
            raise DocxReviewError("invalid_document", f"invalid {name}: {exc}") from exc

    def put_xml(self, name: str, root: Any) -> None:
        self.parts[name] = self.etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True,
        )
        if name not in self.order:
            self.order.append(name)

    def add(self, name: str, data: bytes) -> None:
        if name not in self.parts:
            self.order.append(name)
        self.parts[name] = data

    def save(self, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination == self.path:
            handle = tempfile.NamedTemporaryFile(
                delete=False, suffix=".docx", dir=str(destination.parent),
            )
            handle.close()
            staging = Path(handle.name)
        else:
            staging = destination
        try:
            with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED) as archive:
                for name in self.order:
                    info = self.infos.get(name)
                    if info is not None:
                        archive.writestr(info, self.parts[name])
                    else:
                        archive.writestr(name, self.parts[name])
            if staging != destination:
                os.replace(staging, destination)
        finally:
            if staging != destination:
                staging.unlink(missing_ok=True)


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _paragraph_text(paragraph: Any) -> str:
    pieces: list[str] = []
    for node in paragraph.iter():
        tag = _local(node.tag)
        if tag in {"t", "delText"}:
            pieces.append(node.text or "")
        elif tag == "tab":
            pieces.append("\t")
        elif tag in {"br", "cr"}:
            pieces.append("\n")
    return "".join(pieces)


def _body_paragraphs(root: Any) -> list[Any]:
    body = root.find(_w("body"))
    if body is None:
        return []
    return [child for child in body if child.tag == _w("p")]


def _iter_paragraphs_any(root: Any) -> list[Any]:
    return list(root.iter(_w("p")))


def _paragraph_at(root: Any, index: int, *, label: str = "paragraph") -> Any:
    paragraphs = _body_paragraphs(root)
    if not 1 <= index <= len(paragraphs):
        raise DocxReviewError(
            "invalid_request", f"{label} {index} is outside 1..{len(paragraphs)}",
        )
    return paragraphs[index - 1]


def _find_paragraph(root: Any, quote: str) -> Any:
    needle = quote.strip()
    if not needle:
        raise DocxReviewError("invalid_request", "quote must not be empty")
    matches = [p for p in _iter_paragraphs_any(root) if needle in _paragraph_text(p)]
    if not matches:
        raise DocxReviewError("not_found", f"no paragraph contains {needle[:80]!r}")
    if len(matches) > 1:
        raise DocxReviewError(
            "invalid_request",
            f"{len(matches)} paragraphs contain {needle[:80]!r}; pass paragraph=N instead",
        )
    return matches[0]


def _select_paragraph(root: Any, paragraph: int | None, quote: str | None) -> tuple[Any, int]:
    if paragraph is not None:
        if isinstance(paragraph, bool) or not isinstance(paragraph, int):
            raise DocxReviewError("invalid_request", "paragraph must be a 1-based integer")
        found = _paragraph_at(root, paragraph)
        return found, paragraph
    if quote:
        found = _find_paragraph(root, quote)
        index = _body_paragraphs(root).index(found) + 1 if found in _body_paragraphs(root) else 0
        return found, index
    raise DocxReviewError("invalid_request", "pass paragraph=N or quote=TEXT to locate the change")


def _comment_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DocxReviewError("invalid_request", "comment text must not be empty")
    return value.strip()[:MAX_TEXT_CHARS]


def _max_id(root: Any) -> int:
    highest = 0
    for node in root.iter():
        raw = node.get(_w("id"))
        if raw is None:
            continue
        try:
            highest = max(highest, int(raw))
        except (TypeError, ValueError):
            continue
    return highest


def _comments_root(parts: _Parts) -> Any:
    if _COMMENTS in parts.parts:
        return parts.xml(_COMMENTS)
    etree = parts.etree
    root = etree.Element(_w("comments"), nsmap={"w": _W_NS})
    return root


def _comment_element(parts: _Parts, comment_id: int, text: str, author: str, initials: str) -> Any:
    etree = parts.etree
    comment = etree.Element(_w("comment"))
    comment.set(_w("id"), str(comment_id))
    comment.set(_w("author"), author)
    comment.set(_w("date"), _now())
    if initials:
        comment.set(_w("initials"), initials)
    paragraph = etree.SubElement(comment, _w("p"))
    run = etree.SubElement(paragraph, _w("r"))
    node = etree.SubElement(run, _w("t"))
    node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    node.text = text
    return comment


def _existing_comment_ids(parts: _Parts) -> set[int]:
    if _COMMENTS not in parts.parts:
        return set()
    root = parts.xml(_COMMENTS)
    ids = set()
    for comment in root.iter(_w("comment")):
        raw = comment.get(_w("id"))
        if raw and raw.isdigit():
            ids.add(int(raw))
    return ids


def _ensure_comments_registered(parts: _Parts) -> None:
    content_types = parts.xml(_CONTENT_TYPES)
    namespace = content_types.nsmap.get(None, "http://schemas.openxmlformats.org/package/2006/content-types")
    override_tag = f"{{{namespace}}}Override"
    if not any(
        node.get("PartName") == "/word/comments.xml" for node in content_types.iter(override_tag)
    ):
        override = parts.etree.SubElement(content_types, override_tag)
        override.set("PartName", "/word/comments.xml")
        override.set("ContentType", _COMMENTS_CT)
        parts.put_xml(_CONTENT_TYPES, content_types)
    if _DOCUMENT_RELS in parts.parts:
        rels = parts.xml(_DOCUMENT_RELS)
        if not any(node.get("Type") == _COMMENTS_REL for node in rels.iter()):
            used = {node.get("Id") for node in rels.iter() if node.get("Id")}
            number = 1
            while f"rIdComment{number}" in used:
                number += 1
            rel = parts.etree.SubElement(rels, rels.tag.replace("Relationships", "Relationship"))
            rel.set("Id", f"rIdComment{number}")
            rel.set("Type", _COMMENTS_REL)
            rel.set("Target", "comments.xml")
            parts.put_xml(_DOCUMENT_RELS, rels)


def _anchor_comment(parts: _Parts, root: Any, paragraph: Any, comment_id: int) -> None:
    etree = parts.etree
    start = etree.Element(_w("commentRangeStart"))
    start.set(_w("id"), str(comment_id))
    end = etree.Element(_w("commentRangeEnd"))
    end.set(_w("id"), str(comment_id))
    reference_run = etree.Element(_w("r"))
    reference = etree.SubElement(reference_run, _w("commentReference"))
    reference.set(_w("id"), str(comment_id))
    insert_at = 1 if len(paragraph) and paragraph[0].tag == _w("pPr") else 0
    paragraph.insert(insert_at, start)
    paragraph.append(end)
    paragraph.append(reference_run)


def _list_comments(parts: _Parts) -> dict[str, Any]:
    if _COMMENTS not in parts.parts:
        return {"status": "ok", "comments": [], "count": 0}
    root = parts.xml(_COMMENTS)
    comments = []
    for comment in root.iter(_w("comment")):
        text = "\n".join(_paragraph_text(p) for p in comment.iter(_w("p"))).strip()
        comments.append({
            "id": int(comment.get(_w("id")) or 0),
            "author": comment.get(_w("author")) or "",
            "initials": comment.get(_w("initials")) or "",
            "date": comment.get(_w("date")) or "",
            "text": text,
        })
    comments.sort(key=lambda item: item["id"])
    return {"status": "ok", "comments": comments, "count": len(comments)}


def _revision_rows(root: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for node in root.iter(_w("ins"), _w("del")):
        kind = "insert" if node.tag == _w("ins") else "delete"
        author = node.get(_w("author")) or node.get(_w("author")) or ""
        date = node.get(_w("date")) or ""
        text = "\n".join(_paragraph_text(p) for p in node.iter(_w("p"))).strip()
        if not text:
            text = "".join(
                child.text or "" for child in node.iter(_w("t"), _w("delText"))
            ).strip()
        rows.append({
            "id": int(node.get(_w("id")) or 0),
            "kind": kind,
            "author": author,
            "date": date,
            "text": text[:MAX_TEXT_CHARS],
        })
    rows.sort(key=lambda item: (item["id"], item["kind"]))
    return rows


def _list_revisions(parts: _Parts) -> dict[str, Any]:
    root = parts.xml(_DOCUMENT)
    rows = _revision_rows(root)
    return {
        "status": "ok",
        "revisions": rows,
        "count": len(rows),
        "insertions": sum(1 for row in rows if row["kind"] == "insert"),
        "deletions": sum(1 for row in rows if row["kind"] == "delete"),
    }


def _add_comment(
    parts: _Parts, *, paragraph: int | None, quote: str | None, text: str,
    author: str, initials: str,
) -> dict[str, Any]:
    document = parts.xml(_DOCUMENT)
    target, index = _select_paragraph(document, paragraph, quote)
    comments = _comments_root(parts)
    used = _existing_comment_ids(parts)
    comment_id = 1
    while comment_id in used:
        comment_id += 1
    comments.append(_comment_element(parts, comment_id, text, author, initials))
    _anchor_comment(parts, document, target, comment_id)
    _ensure_comments_registered(parts)
    parts.put_xml(_COMMENTS, comments)
    parts.put_xml(_DOCUMENT, document)
    return {
        "status": "ok", "comment": {"id": comment_id, "author": author, "text": text},
        "paragraph": index or None, "quote": quote or None, "count": len(used) + 1,
    }


def _insert_run(parts: _Parts, text: str, author: str, revision_id: int) -> Any:
    etree = parts.etree
    wrapper = etree.Element(_w("ins"))
    wrapper.set(_w("id"), str(revision_id))
    wrapper.set(_w("author"), author)
    wrapper.set(_w("date"), _now())
    run = etree.SubElement(wrapper, _w("r"))
    node = etree.SubElement(run, _w("t"))
    node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    node.text = text
    return wrapper


def _mark_deleted(parts: _Parts, paragraph: Any, author: str, revision_id: int) -> Any:
    etree = parts.etree
    wrapper = etree.Element(_w("del"))
    wrapper.set(_w("id"), str(revision_id))
    wrapper.set(_w("author"), author)
    wrapper.set(_w("date"), _now())
    for run in [child for child in paragraph if child.tag == _w("r")]:
        paragraph.remove(run)
        for node in run.iter(_w("t")):
            node.tag = _w("delText")
        wrapper.append(run)
    paragraph.append(wrapper)
    return wrapper


def _tracked_change(
    parts: _Parts, *, action: str, paragraph: int | None, quote: str | None,
    text: str | None, author: str,
) -> dict[str, Any]:
    document = parts.xml(_DOCUMENT)
    target, index = _select_paragraph(document, paragraph, quote)
    revision_id = _max_id(document) + 1
    if action == "insert":
        if not isinstance(text, str) or not text:
            raise DocxReviewError("invalid_request", "text is required for a tracked insertion")
        wrapper = _insert_run(parts, text[:MAX_TEXT_CHARS], author, revision_id)
        target.append(wrapper)
        result_text = text[:MAX_TEXT_CHARS]
    else:
        wrapper = _mark_deleted(parts, target, author, revision_id)
        result_text = _paragraph_text(wrapper)
    parts.put_xml(_DOCUMENT, document)
    return {
        "status": "ok",
        "revision": {
            "id": revision_id, "kind": action, "author": author,
            "date": wrapper.get(_w("date")), "text": result_text,
        },
        "paragraph": index or None, "quote": quote or None,
        "count": len(_revision_rows(document)),
    }


def _resolve_revision(parts: _Parts, decision: str) -> dict[str, Any]:
    root = parts.xml(_DOCUMENT)
    etree = parts.etree
    changed = 0
    for node in list(root.iter(_w("ins"), _w("del"))):
        parent = node.getparent()
        if parent is None:
            continue
        kind = "insert" if node.tag == _w("ins") else "delete"
        if kind == "insert":
            if decision == "accept":
                position = parent.index(node)
                for child in list(node):
                    node.remove(child)
                    parent.insert(position, child)
                    position += 1
                parent.remove(node)
                changed += 1
            else:
                parent.remove(node)
                changed += 1
        else:
            if decision == "accept":
                parent.remove(node)
                changed += 1
            else:
                position = parent.index(node)
                for child in list(node):
                    for text_node in child.iter(_w("delText")):
                        text_node.tag = _w("t")
                    node.remove(child)
                    parent.insert(position, child)
                    position += 1
                parent.remove(node)
                changed += 1
    parts.put_xml(_DOCUMENT, root)
    return {"status": "ok", "decision": decision, "resolved": changed,
            "revisions": len(_revision_rows(root))}


def review_docx(
    source: str | os.PathLike[str],
    action: str,
    *,
    root: str | None = None,
    out_path: str | None = None,
    paragraph: int | None = None,
    quote: str | None = None,
    text: str | None = None,
    author: str = "Atlas",
    initials: str = "AT",
) -> dict[str, Any]:
    """List or edit DOCX comments and tracked changes.

    ``out_path`` defaults to the source (in-place atomic replace). Pass a
    different path to keep the original untouched.
    """
    try:
        path = _resolve(source, root)
        normalized = str(action or "").strip().lower()
        if normalized not in {
            "list", "list_revisions", "add", "insert", "delete", "accept", "reject",
        }:
            raise DocxReviewError(
                "invalid_request",
                "action must be list, add, insert, delete, accept, or reject",
            )
        if not isinstance(author, str) or not author.strip() or len(author) > 80:
            raise DocxReviewError("invalid_request", "author must be 1..80 characters")
        if root is not None and out_path is not None:
            destination = _resolve_destination(out_path, Path(root).expanduser().resolve())
        elif out_path is not None:
            destination = Path(out_path).expanduser()
            if any(part == ".." for part in destination.parts):
                raise DocxReviewError("invalid_path", "out_path must not contain '..'")
            destination = destination.resolve()
        else:
            destination = path
        if destination.suffix.casefold() != ".docx":
            raise DocxReviewError("invalid_request", "out_path must end in .docx")
    except DocxReviewError as exc:
        return _failure(exc.code, str(exc), **exc.details)

    parts = _Parts(path)
    try:
        if normalized == "list":
            return _list_comments(parts)
        if normalized == "list_revisions":
            return _list_revisions(parts)
        if normalized == "add":
            outcome = _add_comment(
                parts, paragraph=paragraph, quote=quote,
                text=_comment_text(text), author=author[:80], initials=initials[:16],
            )
        elif normalized in {"insert", "delete"}:
            outcome = _tracked_change(
                parts, action=normalized, paragraph=paragraph, quote=quote,
                text=text, author=author[:80],
            )
        else:
            outcome = _resolve_revision(parts, normalized)
    except DocxReviewError as exc:
        return _failure(exc.code, str(exc), source=str(path), **exc.details)

    if normalized != "list":
        parts.save(destination)
        outcome["path"] = str(destination)
        outcome["source"] = str(path)
    return outcome


def _resolve_destination(value: str, root: Path) -> Path:
    raw = Path(value).expanduser()
    if any(part == ".." for part in raw.parts):
        raise DocxReviewError("invalid_path", "out_path must not contain '..'")
    candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise DocxReviewError("invalid_path", "out_path escapes the workspace root")
    return candidate


def list_comments(source: str | os.PathLike[str], *, root: str | None = None) -> dict[str, Any]:
    """Return every comment in a DOCX."""
    return review_docx(source, "list", root=root)


def list_revisions(source: str | os.PathLike[str], *, root: str | None = None) -> dict[str, Any]:
    """Return every tracked insertion/deletion in a DOCX."""
    return review_docx(source, "list_revisions", root=root)


__all__ = [
    "DocxReviewError", "list_comments", "list_revisions", "review_docx",
]