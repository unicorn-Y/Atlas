"""Structural and convention linter for ``SKILL.md`` files and bundled scripts.

The linter is intentionally separate from the install-time security audit: it
reports authoring errors (missing frontmatter, name/dir mismatch, broken local
references, unparsable scripts) and advisory warnings (unknown frontmatter keys,
TODO placeholders, CRLF shell scripts, oversized documents).  ``LintResult.ok``
is True exactly when no ``error`` finding was produced; warnings never block by
themselves.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import yaml

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_SEMVER_RE = re.compile(
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z"
)
_PLACEHOLDER_RE = re.compile(r"(?i)\b(?:todo|tbd|lorem(?:\s+ipsum)?)\b")
_TODO_RE = re.compile(r"(?i)\b(?:TODO|FIXME)\b")
_TEMPLATE_RE = re.compile(r"\{\{[^{}\n]{1,120}\}\}")
_MD_LINK_RE = re.compile(r"\]\(\s*([^)\n]+?)\s*\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+\S")
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL
)
_KNOWN_SUBDIRS = frozenset({"scripts", "references", "templates", "assets", "examples"})
_FRONTMATTER_KEYS = frozenset({
    "name", "description", "version", "category", "tags", "triggers",
    "dependencies", "related_skills", "license", "allowed-tools", "metadata",
    "activation", "model", "author",
})
_MAX_SKILL_BYTES = 64 * 1024
_MIN_BODY_CHARS = 40
_MIN_DESCRIPTION_CHARS = 20
_MAX_DESCRIPTION_CHARS = 1024


@dataclass(frozen=True)
class LintFinding:
    """One lint result; ``line`` is 1-based in the original SKILL.md."""

    rule: str
    severity: Literal["error", "warning"]
    message: str
    line: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "message": self.message,
            "line": self.line,
        }


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


@dataclass
class LintResult:
    """Result of linting one SKILL.md."""

    ok: bool
    findings: tuple[LintFinding, ...]
    frontmatter: dict[str, Any]

    @property
    def errors(self) -> tuple[LintFinding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == "error")

    @property
    def warnings(self) -> tuple[LintFinding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == "warning")

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "errors": [finding.to_dict() for finding in self.errors],
            "warnings": [finding.to_dict() for finding in self.warnings],
            "findings": [finding.to_dict() for finding in self.findings],
            "frontmatter": _json_safe(self.frontmatter),
        }


def _error(rule: str, message: str, line: int | None = None) -> LintFinding:
    return LintFinding(rule, "error", message, line)


def _warning(rule: str, message: str, line: int | None = None) -> LintFinding:
    return LintFinding(rule, "warning", message, line)


def _frontmatter_key_line(header: str, key: str) -> int | None:
    for index, line in enumerate(header.splitlines(), start=2):
        if re.match(rf"^{re.escape(key)}\s*:", line):
            return index
    return None


def _body_line(body: str, body_start: int, offset: int) -> int:
    return body_start + body[:offset].count("\n")


def _parse_frontmatter(
    content: str,
) -> tuple[dict[str, Any], str, list[LintFinding], int]:
    """Return ``(frontmatter, body, findings, body_start_line)``."""
    text = content.lstrip("\ufeff")
    if not text.startswith("---"):
        findings = [_error(
            "frontmatter_missing", "SKILL.md must start with a YAML frontmatter block"
        )]
        return {}, text, findings, 1
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        findings = [_error(
            "frontmatter_unclosed",
            "SKILL.md frontmatter opening '---' has no closing '---' line",
            1,
        )]
        return {}, text, findings, 1
    header = match.group(1)
    body = text[match.end():]
    body_start = text[:match.end()].count("\n") + 1
    try:
        parsed = yaml.safe_load(header)
    except yaml.YAMLError as exc:
        line = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line = getattr(mark, "line", 0) + 2
        return {}, body, [
            _error("frontmatter_invalid", "frontmatter is not valid YAML", line)
        ], body_start
    if not isinstance(parsed, dict):
        return {}, body, [
            _error("frontmatter_not_object", "frontmatter must be a YAML mapping/object", 1)
        ], body_start
    return parsed, body, [], body_start


def _check_frontmatter(
    frontmatter: dict[str, Any],
    header: str,
    skill_dir: Path | None,
) -> list[LintFinding]:
    findings: list[LintFinding] = []
    name = frontmatter.get("name")
    name_line = _frontmatter_key_line(header, "name")
    if not isinstance(name, str) or not name.strip():
        findings.append(_error("name_required", "frontmatter 'name' is required", name_line))
    else:
        if _NAME_RE.fullmatch(name) is None:
            findings.append(_error(
                "name_format",
                "name must match ^[a-z0-9][a-z0-9-]{0,63}$ (lowercase letters, digits, hyphens)",
                name_line,
            ))
        if skill_dir is not None and name != skill_dir.name:
            findings.append(_error(
                "name_dir_mismatch",
                f"frontmatter name '{name}' must equal the skill directory name "
                f"'{skill_dir.name}'",
                name_line,
            ))
    description = frontmatter.get("description")
    description_line = _frontmatter_key_line(header, "description")
    if not isinstance(description, str) or not description.strip():
        findings.append(_error(
            "description_required", "frontmatter 'description' is required", description_line
        ))
    else:
        cleaned = description.strip().strip("'\"")
        if not _MIN_DESCRIPTION_CHARS <= len(cleaned) <= _MAX_DESCRIPTION_CHARS:
            findings.append(_error(
                "description_length",
                f"description must be {_MIN_DESCRIPTION_CHARS}..{_MAX_DESCRIPTION_CHARS} "
                f"characters (got {len(cleaned)})",
                description_line,
            ))
        if _PLACEHOLDER_RE.search(cleaned) is not None:
            findings.append(_error(
                "description_placeholder",
                "description still contains a TODO/TBD/lorem placeholder",
                description_line,
            ))
    if "version" in frontmatter:
        version = frontmatter["version"]
        version_line = _frontmatter_key_line(header, "version")
        if not isinstance(version, str) or _SEMVER_RE.fullmatch(version) is None:
            findings.append(_error(
                "version_invalid",
                "version must be MAJOR.MINOR.PATCH semver when present",
                version_line,
            ))
    unknown = sorted(str(key) for key in frontmatter if str(key) not in _FRONTMATTER_KEYS)
    if unknown:
        findings.append(_warning(
            "unknown_frontmatter_key",
            f"unknown frontmatter key(s): {', '.join(unknown)}",
            _frontmatter_key_line(header, unknown[0]),
        ))
    return findings


def _relative_reference(value: str) -> str | None:
    """Return a normalized relative path when *value* is a local skill reference."""
    raw = value.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    if not raw:
        return None
    raw = raw.split()[0]
    if raw.startswith(("http://", "https://", "mailto:", "data:", "#", "//")):
        return None
    if "://" in raw:
        return None
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    raw = unquote(raw).strip()
    if not raw or "\x00" in raw:
        return None
    normalized = raw.replace("\\", "/")
    if normalized.startswith(("/", "~", "$", "%")):
        return None
    if re.match(r"^[A-Za-z]:", normalized) is not None:
        return None
    if any(char in normalized for char in "*?[]{}<>"):
        return None
    parts = normalized.split("/")
    if any(part == "" for part in parts):
        return None
    if normalized.startswith("./") or normalized.startswith("../"):
        return normalized
    if parts[0] in _KNOWN_SUBDIRS:
        return normalized
    return None


def _check_references(
    body: str, body_start: int, skill_dir: Path
) -> list[LintFinding]:
    findings: list[LintFinding] = []
    seen: set[str] = set()
    matches: list[tuple[int, str]] = []
    for match in _MD_LINK_RE.finditer(body):
        matches.append((match.start(), match.group(1)))
    for match in _INLINE_CODE_RE.finditer(body):
        content = match.group(1)
        if " " in content or "\t" in content:
            continue
        matches.append((match.start(), content))
    for offset, value in matches:
        relative = _relative_reference(value)
        if relative is None or relative in seen:
            continue
        seen.add(relative)
        target = skill_dir / relative
        if target.exists():
            continue
        findings.append(_error(
            "missing_referenced_file",
            f"referenced file does not exist: {relative}",
            _body_line(body, body_start, offset),
        ))
    return findings


def _check_script_files(skill_dir: Path) -> list[LintFinding]:
    findings: list[LintFinding] = []
    scripts = skill_dir / "scripts"
    if not scripts.is_dir():
        return findings
    try:
        python_files = sorted(
            path for path in scripts.rglob("*.py")
            if "__pycache__" not in path.parts
        )
        shell_files = sorted(
            path for path in scripts.rglob("*.sh")
            if "__pycache__" not in path.parts
        )
    except OSError:
        return [_warning("script_unreadable", "scripts/ directory could not be walked")]
    for path in python_files:
        relative = path.relative_to(skill_dir).as_posix()
        source: str | None = None
        try:
            source = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            findings.append(_warning(
                "script_unreadable", f"cannot read {relative}: {exc.strerror or exc}"
            ))
        if source is None:
            continue
        try:
            ast.parse(source)
        except SyntaxError as exc:
            findings.append(_error(
                "script_syntax_error",
                f"Python syntax error in {relative}: line {exc.lineno}: {exc.msg}",
            ))
        except (ValueError, RecursionError):
            findings.append(_error(
                "script_syntax_error", f"Python source in {relative} could not be parsed"
            ))
    for path in shell_files:
        relative = path.relative_to(skill_dir).as_posix()
        data: bytes | None = None
        try:
            data = path.read_bytes()
        except OSError as exc:
            findings.append(_warning(
                "script_unreadable", f"cannot read {relative}: {exc.strerror or exc}"
            ))
        if data is not None and b"\r\n" in data:
            findings.append(_warning(
                "crlf_shell_script",
                f"shell script uses CRLF line endings, which break its shebang: {relative}",
            ))
    return findings


def _check_body(body: str, body_start: int) -> list[LintFinding]:
    findings: list[LintFinding] = []
    if not body.strip():
        return [_error("body_empty", "SKILL.md body is empty", body_start)]
    if len(body.strip()) < _MIN_BODY_CHARS:
        findings.append(_error(
            "body_too_short",
            f"SKILL.md body must be at least {_MIN_BODY_CHARS} characters",
            body_start,
        ))
    if _HEADING_RE.search(body) is None:
        findings.append(_error(
            "body_no_heading", "SKILL.md body must contain at least one Markdown heading",
            body_start,
        ))
    seen_template_lines: set[int] = set()
    for match in _TEMPLATE_RE.finditer(body):
        line = _body_line(body, body_start, match.start())
        if line in seen_template_lines:
            continue
        seen_template_lines.add(line)
        findings.append(_warning(
            "unreplaced_placeholder",
            f"unreplaced template placeholder: {match.group(0)}",
            line,
        ))
    seen_todo_lines: set[int] = set()
    for match in _TODO_RE.finditer(body):
        line = _body_line(body, body_start, match.start())
        if line in seen_todo_lines:
            continue
        seen_todo_lines.add(line)
        findings.append(_warning(
            "todo_placeholder", "body still contains a TODO/FIXME note", line,
        ))
    return findings


def lint_content(content: str, *, skill_dir: Path | None = None) -> LintResult:
    """Lint raw SKILL.md content; disk checks run only when *skill_dir* is given."""
    text = content.lstrip("\ufeff")
    if not text.startswith("---"):
        frontmatter, body, findings, body_start = _parse_frontmatter(content)
        header = ""
    else:
        frontmatter, body, findings, body_start = _parse_frontmatter(content)
        match = _FRONTMATTER_RE.match(text)
        header = match.group(1) if match is not None else ""
    if header and not findings:
        findings.extend(_check_frontmatter(frontmatter, header, skill_dir))
    elif not findings:
        findings.extend(_check_frontmatter(frontmatter, "", skill_dir))
    findings.extend(_check_body(body, body_start))
    if skill_dir is not None and skill_dir.is_dir():
        findings.extend(_check_references(body, body_start, skill_dir))
        findings.extend(_check_script_files(skill_dir))
    if len(content.encode("utf-8")) > _MAX_SKILL_BYTES:
        findings.append(_warning(
            "oversized_skill",
            f"SKILL.md is larger than {_MAX_SKILL_BYTES // 1024}KB; move topic depth into "
            "linked reference files",
        ))
    return LintResult(
        ok=not any(finding.severity == "error" for finding in findings),
        findings=tuple(findings),
        frontmatter=frontmatter,
    )


def lint_skill(skill_md: Path) -> LintResult:
    """Lint ``SKILL.md`` on disk, with on-disk name/reference/script checks."""
    skill_md = Path(skill_md)
    if not skill_md.is_file():
        return LintResult(
            ok=False,
            findings=(_error("skill_md_missing", "SKILL.md does not exist"),),
            frontmatter={},
        )
    try:
        content = skill_md.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return LintResult(
            ok=False,
            findings=(_error(
                "skill_md_unreadable", f"cannot read SKILL.md: {exc.strerror or exc}"
            ),),
            frontmatter={},
        )
    return lint_content(content, skill_dir=skill_md.parent)
