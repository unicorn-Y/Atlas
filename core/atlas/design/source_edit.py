"""Safe, minimal CSS-variable write-back for element-inspector suggestions.

The inspector is read-only; this module is the only design component that writes
project files. Its safety model is deliberately narrow:

* **Only stylesheet files** inside the authorized project root are edited. The
  relative path is resolved and re-checked against the root, symlinks are
  refused, and the suffix must be one of :data:`STYLESHEET_EXTENSIONS`.
* **Only declaration values are rewritten**, and the replacement text is built
  here from a validated CSS property name plus a validated CSS custom property
  name: ``<property>: var(--<token>)``. Requests cannot supply replacement text,
  so no script, ``url()``, ``expression()`` or other arbitrary value can ever be
  written.
* **One span per edit.** The matching declaration's value span is replaced; the
  rest of the line, indentation and file stay byte-identical. The returned
  ``patch`` is a unified diff of that minimal change.
* **Apply is hash-gated.** A dry run returns ``original_text``/``sha256`` and a
  confirmation token derived from the exact plan (root, relative paths,
  original/new hashes and replacements). Apply re-reads the files, rebuilds the
  plan and compares the token with :func:`hmac.compare_digest`; any change on
  disk after the preview invalidates it. Optional ``expected_sha256`` values are
  checked as well.
* **Atomic + backed up + reversible.** Writes go through
  :func:`atlas.atomic_io.atomic_write_text` (temp file + ``os.replace``), every
  original is copied to a transaction directory first, and a post-write hash
  mismatch restores the original. Multi-file plans are all-or-nothing.

Nothing in this module imports, evaluates or executes project code.
"""
from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

from .element_inspector import _colors_equal, _normalize_value
from .tokens_importer import _project_root

MAX_FILE_BYTES = 400_000
MAX_EDITS = 50
MAX_FILES = 20
STYLESHEET_EXTENSIONS = {".css", ".scss", ".sass", ".less"}
FORBIDDEN_PROPERTIES = {"content", "behavior", "-moz-binding", "src"}
BACKUP_ENV = "ATLAS_DESIGN_BACKUP_ROOT"

_PROPERTY_RE = re.compile(r"^-?[A-Za-z][A-Za-z0-9-]{0,60}$")
_TOKEN_RE = re.compile(r"^--[A-Za-z0-9_-]{1,80}$")
_TRANSACTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DECLARATION_RE = re.compile(
    r"(?P<property>-{0,2}[A-Za-z][A-Za-z0-9-]{0,60})\s*:\s*(?P<value>[^;{}\n]+?)(?P<terminator>;|$)",
)
_COMMENT_START = "/*"
_COMMENT_END = "*/"

# Process-local signing key: a token only confirms a plan previewed by this
# process. Restarting the backend invalidates stale previews, which is the
# conservative behavior for a write path.
_CONFIRM_SECRET = secrets.token_urlsafe(32).encode("utf-8")


class SourceEditError(Exception):
    """A rejected design write-back with an HTTP-friendly status code."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# --------------------------------------------------------------------- helpers
def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mask_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """Blank out ``/* ... */`` spans while preserving character offsets."""
    chars = list(line)
    index = 0
    length = len(chars)
    while index < length:
        if in_comment:
            end = line.find(_COMMENT_END, index)
            if end < 0:
                for position in range(index, length):
                    chars[position] = " "
                return "".join(chars), True
            for position in range(index, end + len(_COMMENT_END)):
                chars[position] = " "
            index = end + len(_COMMENT_END)
            in_comment = False
            continue
        start = line.find(_COMMENT_START, index)
        if start < 0:
            break
        end = line.find(_COMMENT_END, start + len(_COMMENT_START))
        if end < 0:
            for position in range(start, length):
                chars[position] = " "
            return "".join(chars), True
        for position in range(start, end + len(_COMMENT_END)):
            chars[position] = " "
        index = end + len(_COMMENT_END)
    return "".join(chars), in_comment


def _safe_relative_path(raw: str, root: Path) -> tuple[Path, str]:
    """Resolve a project-relative stylesheet path without escaping ``root``."""
    value = str(raw or "").strip()
    if not value or "\x00" in value:
        raise SourceEditError("path is empty or contains NUL")
    if len(value) > 4096:
        raise SourceEditError("path is too long")
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SourceEditError("path must be relative to the project root")
    if ".." in normalized.split("/"):
        raise SourceEditError("path must not traverse outside the project root")
    candidate = (root / normalized)
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise SourceEditError(f"path cannot be resolved: {exc}") from exc
    try:
        inside = resolved == root or resolved.is_relative_to(root)
    except ValueError:
        inside = False
    if not inside:
        raise SourceEditError("path escapes the authorized project root", 403)
    if resolved.suffix.lower() not in STYLESHEET_EXTENSIONS:
        raise SourceEditError(
            "only stylesheet files (.css/.scss/.sass/.less) can be edited",
        )
    if candidate.is_symlink() or resolved.is_symlink():
        raise SourceEditError("symlinked stylesheets are not editable")
    if not resolved.is_file():
        raise SourceEditError("path does not point to a file")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise SourceEditError(f"file cannot be read: {exc}") from exc
    if size > MAX_FILE_BYTES:
        raise SourceEditError(f"file is larger than {MAX_FILE_BYTES} bytes")
    try:
        relative = resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise SourceEditError("path escapes the authorized project root", 403) from exc
    return resolved, relative


def _read_source(path: Path) -> tuple[str, str, bool]:
    """Return ``(text, sha256, had_bom)``; only valid UTF-8 stylesheets pass."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SourceEditError(f"file cannot be read: {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise SourceEditError(f"file is larger than {MAX_FILE_BYTES} bytes")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig" if has_bom else "utf-8")
    except UnicodeDecodeError as exc:
        raise SourceEditError("file is not valid UTF-8 text") from exc
    return text, _sha256(text), has_bom


def _canonical_plan(root: Path, files: list[dict[str, Any]]) -> str:
    material = {
        "root": str(root),
        "files": [
            {
                "path": str(item["path"]),
                "original_sha256": str(item["original_sha256"]),
                "new_sha256": str(item["new_sha256"]),
                "edits": [
                    {
                        "line": int(edit["line"]),
                        "property": str(edit["property"]),
                        "before": str(edit["before"]),
                        "after": str(edit["after"]),
                    }
                    for edit in item["edits"]
                ],
            }
            for item in sorted(files, key=lambda row: str(row["path"]))
        ],
    }
    return json.dumps(material, sort_keys=True, separators=(",", ":"))


def _confirm_token(root: Path, files: list[dict[str, Any]]) -> str:
    return hmac.new(
        _CONFIRM_SECRET, _canonical_plan(root, files).encode("utf-8"), hashlib.sha256,
    ).hexdigest()


def _validate_property(value: Any) -> str:
    prop = str(value or "").strip().lower()
    if not _PROPERTY_RE.match(prop):
        raise SourceEditError(f"invalid CSS property: {prop[:80]!r}")
    if prop in FORBIDDEN_PROPERTIES:
        raise SourceEditError(f"CSS property {prop!r} cannot be rewritten")
    return prop


def _validate_token(value: Any) -> str:
    token = str(value or "").strip()
    if not _TOKEN_RE.match(token):
        raise SourceEditError(f"invalid CSS custom property name: {token[:80]!r}")
    return token


def _normalize_edit(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SourceEditError(f"edit #{index} must be an object")
    line = raw.get("line")
    if line is not None:
        try:
            line = int(line)
        except (TypeError, ValueError) as exc:
            raise SourceEditError(f"edit #{index} line must be an integer") from exc
        if line < 1 or line > 1_000_000:
            raise SourceEditError(f"edit #{index} line is out of range")
    return {
        "index": index,
        "path": str(raw.get("path") or "").strip(),
        "line": line,
        "property": _validate_property(raw.get("property")),
        "token": _validate_token(raw.get("token")),
        "current": str(raw.get("current") or "").strip()[:200],
    }


def _declaration_matches(literal: str, expected: str) -> bool:
    if not expected:
        return True
    if _colors_equal(literal, expected):
        return True
    return _normalize_value(literal) == _normalize_value(expected)


def _find_declaration(
    text: str, edit: dict[str, Any],
) -> tuple[int, int, int, str]:
    """Locate ``(line_number, value_start, value_end, literal)`` for one edit."""
    lines = text.splitlines(keepends=True)
    target_line = edit["line"]
    in_comment = False
    property_name = edit["property"]
    expected = edit["current"]
    property_seen = False
    for number, raw_line in enumerate(lines, start=1):
        masked, in_comment = _mask_comments(raw_line, in_comment)
        if target_line is not None and number != target_line:
            continue
        line_body = raw_line.rstrip("\r\n")
        masked_body = masked[:len(line_body)]
        for match in _DECLARATION_RE.finditer(masked_body):
            if match.group("property").lower() != property_name:
                continue
            property_seen = True
            start, end = match.start("value"), match.end("value")
            literal = line_body[start:end].rstrip()
            if not literal:
                continue
            if not _declaration_matches(literal, expected):
                continue
            return number, start, start + len(literal), literal
        if target_line is not None:
            break
    if property_seen:
        raise SourceEditError(
            f"edit at {edit['path']}:{target_line or '?'} found property "
            f"{property_name!r} but not the expected value {expected!r}",
        )
    location = f"{edit['path']}:{target_line}" if target_line else edit["path"]
    raise SourceEditError(
        f"no {property_name!r} declaration with the expected value was found at {location}",
    )


def _unified_patch(relative: str, before: str, after: str) -> str:
    lines = list(difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=f"a/{relative}",
        tofile=f"b/{relative}",
        n=2,
        lineterm="",
    ))
    return "\n".join(lines) + ("\n" if lines else "")


# ----------------------------------------------------------------------- plans
def _build_plan(project_path: str | Path, edits: list[Any]) -> dict[str, Any]:
    root = _project_root(project_path)
    if not isinstance(edits, list) or not edits:
        raise SourceEditError("at least one edit is required")
    if len(edits) > MAX_EDITS:
        raise SourceEditError(f"at most {MAX_EDITS} edits are accepted")
    normalized = [_normalize_edit(raw, index) for index, raw in enumerate(edits)]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for edit in normalized:
        if not edit["path"]:
            raise SourceEditError(f"edit #{edit['index']} path is empty")
        grouped.setdefault(edit["path"], []).append(edit)
    if len(grouped) > MAX_FILES:
        raise SourceEditError(f"at most {MAX_FILES} files can be edited")

    files: list[dict[str, Any]] = []
    for raw_path in sorted(grouped):
        target, relative = _safe_relative_path(raw_path, root)
        text, original_sha, has_bom = _read_source(target)
        line_edits = sorted(
            grouped[raw_path], key=lambda item: (item["line"] or 0, item["index"]),
        )
        located: list[tuple[int, int, int, str, dict[str, Any]]] = []
        for edit in line_edits:
            line_number, start, end, literal = _find_declaration(text, edit)
            located.append((line_number, start, end, literal, edit))
        # Apply per-line; reject overlapping spans rather than guessing.
        by_line: dict[int, list[tuple[int, int, str, dict[str, Any]]]] = {}
        for line_number, start, end, literal, edit in located:
            by_line.setdefault(line_number, []).append((start, end, literal, edit))
        lines = text.splitlines(keepends=True)
        changes: list[dict[str, Any]] = []
        for line_number in sorted(by_line, reverse=True):
            spans = sorted(by_line[line_number])
            for previous, current in zip(spans, spans[1:]):
                if current[0] < previous[1]:
                    raise SourceEditError(
                        f"overlapping edits at {relative}:{line_number}",
                    )
            raw_line = lines[line_number - 1]
            body = raw_line
            for start, end, literal, edit in sorted(spans, reverse=True):
                replacement = f"var({edit['token']})"
                body = body[:start] + replacement + body[end:]
                changes.append({
                    "line": line_number,
                    "property": edit["property"],
                    "before": literal,
                    "after": replacement,
                })
            lines[line_number - 1] = body
        changes.sort(key=lambda item: (item["line"], item["property"]))
        new_text = "".join(lines)
        files.append({
            "path": relative,
            "original_text": text,
            "original_sha256": original_sha,
            "new_text": new_text,
            "new_sha256": _sha256(new_text),
            "patch": _unified_patch(relative, text, new_text),
            "has_bom": has_bom,
            "edits": changes,
            "changed": new_text != text,
        })

    changed_files = [item for item in files if item["changed"]]
    token = _confirm_token(root, changed_files) if changed_files else ""
    return {
        "root": root,
        "files": files,
        "changed_files": changed_files,
        "changed": bool(changed_files),
        "confirm_token": token,
        "plan_digest": token[:16],
    }


def _public_plan(plan: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "changed": bool(plan["changed"]),
        "confirm_token": str(plan["confirm_token"]),
        "plan_digest": str(plan["plan_digest"]),
        "edit_count": sum(len(item["edits"]) for item in plan["files"]),
        "files": [
            {
                "path": item["path"],
                "line": item["edits"][0]["line"] if item["edits"] else 0,
                "original_sha256": item["original_sha256"],
                "new_sha256": item["new_sha256"],
                "original_text": item["original_text"],
                "patch": item["patch"],
                "changed": item["changed"],
                "edits": item["edits"],
            }
            for item in plan["files"]
        ],
        "files_written": [],
        "limits": {
            "max_file_bytes": MAX_FILE_BYTES,
            "max_edits": MAX_EDITS,
            "max_files": MAX_FILES,
            "stylesheet_extensions": sorted(STYLESHEET_EXTENSIONS),
        },
        "scripts_executed": [],
    }


def plan_source_edits(project_path: str | Path, edits: list[Any]) -> dict[str, Any]:
    """Generate a minimal, non-executed dry-run plan for inspector suggestions."""
    return _public_plan(_build_plan(project_path, edits), dry_run=True)


# ----------------------------------------------------------------------- backup
def _backup_root() -> Path:
    configured = str(os.environ.get(BACKUP_ENV, "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve(strict=False)
    try:
        from atlas.config import DATA_ROOT

        return (DATA_ROOT / "data" / "design-backups").resolve(strict=False)
    except (ImportError, OSError, RuntimeError):
        return (Path.home() / ".atlas" / "design-backups").resolve(strict=False)


def _write_transaction_backup(
    backup_root: Path,
    transaction_id: str,
    root: Path,
    files: list[dict[str, Any]],
) -> Path:
    directory = backup_root / transaction_id
    try:
        (directory / "original").mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise SourceEditError(f"backup directory cannot be created: {exc}", 500) from exc
    for item in files:
        target = directory / "original" / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write_text(target, item["original_text"], mode=None)
        except OSError as exc:
            raise SourceEditError(f"backup write failed: {exc}", 500) from exc
    meta = {
        "transaction_id": transaction_id,
        "project_root": str(root),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "files": [
            {
                "path": item["path"],
                "original_sha256": item["original_sha256"],
                "new_sha256": item["new_sha256"],
                "has_bom": bool(item["has_bom"]),
                "edits": item["edits"],
            }
            for item in files
        ],
    }
    try:
        atomic_write_text(
            directory / "meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
            mode=None,
        )
    except OSError as exc:
        raise SourceEditError(f"backup metadata write failed: {exc}", 500) from exc
    return directory


def _restore_file(path: Path, text: str, *, has_bom: bool) -> None:
    mode: int | None = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    atomic_write_text(path, text, encoding="utf-8-sig" if has_bom else "utf-8", mode=mode)


# ----------------------------------------------------------------------- apply
def apply_source_edits(
    project_path: str | Path,
    edits: list[Any],
    *,
    confirm: str,
    expected_sha256: dict[str, str] | None = None,
    backup_root: str | Path | None = None,
) -> dict[str, Any]:
    """Apply a previously previewed plan after hash and token verification."""
    plan = _build_plan(project_path, edits)
    if not plan["changed"]:
        return {
            "dry_run": False,
            "changed": False,
            "confirmed": False,
            "transaction_id": "",
            "files_written": [],
            "files": _public_plan(plan, dry_run=False)["files"],
            "message": "no declaration would change",
        }
    provided = str(confirm or "").strip()
    if not provided:
        raise SourceEditError(
            "applying changes requires the confirm token from a dry run", 409,
        )
    expected_token = str(plan["confirm_token"])
    if not hmac.compare_digest(provided, expected_token):
        raise SourceEditError(
            "confirm token does not match the current files; re-run the dry run "
            "(the source changed since it was previewed)",
            409,
        )

    hashes = expected_sha256 or {}
    if not isinstance(hashes, dict):
        raise SourceEditError("expected_sha256 must be an object", 422)
    normalized_hashes: dict[str, str] = {}
    for raw_path, raw_sha in hashes.items():
        normalized = str(raw_path or "").replace("\\", "/").strip()
        if normalized:
            normalized_hashes[normalized] = str(raw_sha or "").strip().lower()
    for item in plan["changed_files"]:
        expected = normalized_hashes.get(item["path"])
        if expected is not None and expected and expected != item["original_sha256"]:
            raise SourceEditError(
                f"sha256 mismatch for {item['path']}: expected {expected}, "
                f"file is {item['original_sha256']}",
                409,
            )

    # Re-read just before writing to shrink the time-of-check/time-of-use window.
    for item in plan["changed_files"]:
        target, _relative = _safe_relative_path(item["path"], plan["root"])
        _text, current_sha, _bom = _read_source(target)
        if current_sha != item["original_sha256"]:
            raise SourceEditError(
                f"{item['path']} changed while applying; nothing was written",
                409,
            )

    transaction_id = (
        time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        + "-" + secrets.token_hex(4)
    )
    directory = _write_transaction_backup(
        Path(backup_root).expanduser().resolve(strict=False) if backup_root else _backup_root(),
        transaction_id,
        plan["root"],
        plan["changed_files"],
    )

    written: list[str] = []
    try:
        for item in plan["changed_files"]:
            target, _relative = _safe_relative_path(item["path"], plan["root"])
            mode: int | None = None
            try:
                mode = target.stat().st_mode & 0o777
            except OSError:
                mode = None
            atomic_write_text(
                target,
                item["new_text"],
                encoding="utf-8-sig" if item["has_bom"] else "utf-8",
                mode=mode,
            )
            written.append(item["path"])
            _verified, written_sha, _bom = _read_source(target)
            if written_sha != item["new_sha256"]:
                raise SourceEditError(
                    f"post-write hash mismatch for {item['path']}; rolling back", 500,
                )
    except (SourceEditError, OSError) as exc:
        for relative in reversed(written):
            restore = next(
                row for row in plan["changed_files"] if row["path"] == relative
            )
            target, _path = _safe_relative_path(relative, plan["root"])
            try:
                _restore_file(target, restore["original_text"], has_bom=restore["has_bom"])
            except OSError:
                pass
        if isinstance(exc, SourceEditError):
            raise
        raise SourceEditError(f"write failed and originals were restored: {exc}", 500) from exc

    return {
        "dry_run": False,
        "changed": True,
        "confirmed": True,
        "transaction_id": transaction_id,
        "backup_dir": str(directory),
        "files_written": written,
        "files": [
            {
                "path": item["path"],
                "line": item["edits"][0]["line"] if item["edits"] else 0,
                "original_sha256": item["original_sha256"],
                "new_sha256": item["new_sha256"],
                "patch": item["patch"],
                "edits": item["edits"],
            }
            for item in plan["changed_files"]
        ],
        "scripts_executed": [],
    }


# -------------------------------------------------------------------- rollback
def _validated_transaction_id(raw: str) -> str:
    value = str(raw or "").strip()
    if not _TRANSACTION_RE.match(value):
        raise SourceEditError("invalid transaction id")
    return value


def rollback_source_edits(
    project_path: str | Path,
    transaction_id: str,
    *,
    force: bool = False,
    backup_root: str | Path | None = None,
) -> dict[str, Any]:
    """Restore the originals of one applied transaction (hash-gated by default)."""
    root = _project_root(project_path)
    identifier = _validated_transaction_id(transaction_id)
    directory = (Path(backup_root) if backup_root else _backup_root()) / identifier
    meta_path = directory / "meta.json"
    if not meta_path.is_file():
        raise SourceEditError("unknown transaction id", 404)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SourceEditError(f"backup metadata is unreadable: {exc}", 500) from exc
    if str(meta.get("project_root") or "") != str(root):
        raise SourceEditError("transaction belongs to a different project", 403)
    rows = meta.get("files")
    if not isinstance(rows, list) or not rows:
        raise SourceEditError("transaction has no files", 500)

    restored: list[str] = []
    originals: dict[str, tuple[Path, str, bool]] = {}
    for row in rows:
        relative = str(row.get("path") or "")
        target, checked = _safe_relative_path(relative, root)
        original_path = directory / "original" / checked
        try:
            raw_original = original_path.read_bytes()
            original_text = raw_original.decode(
                "utf-8-sig" if row.get("has_bom") else "utf-8",
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise SourceEditError(f"backup for {checked} is unreadable: {exc}", 500) from exc
        current_text, current_sha, _bom = _read_source(target)
        applied_sha = str(row.get("new_sha256") or "")
        if current_sha != applied_sha and not force:
            raise SourceEditError(
                f"{checked} changed after the design edit; refusing to overwrite it",
                409,
            )
        if _sha256(original_text) != str(row.get("original_sha256") or ""):
            raise SourceEditError(f"backup for {checked} is corrupted", 500)
        originals[checked] = (target, original_text, bool(row.get("has_bom")))
        if current_text == original_text and current_sha == str(row.get("original_sha256")):
            continue
        restored.append(checked)

    for relative in restored:
        target, original_text, has_bom = originals[relative]
        _restore_file(target, original_text, has_bom=has_bom)
        _verified, restored_sha, _bom = _read_source(target)
        original_sha = next(
            str(row.get("original_sha256") or "") for row in rows
            if str(row.get("path") or "") == relative
        )
        if restored_sha != original_sha:
            raise SourceEditError(f"rollback verification failed for {relative}", 500)

    return {
        "transaction_id": identifier,
        "restored": restored,
        "skipped": [str(row.get("path")) for row in rows if str(row.get("path")) not in restored],
        "project_path": str(root),
        "scripts_executed": [],
    }


__all__ = [
    "BACKUP_ENV",
    "FORBIDDEN_PROPERTIES",
    "MAX_EDITS",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "STYLESHEET_EXTENSIONS",
    "SourceEditError",
    "apply_source_edits",
    "plan_source_edits",
    "rollback_source_edits",
]
