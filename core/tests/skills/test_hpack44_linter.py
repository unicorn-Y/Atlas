"""HPACK-44 Skill Linter tests: frontmatter, body, references and script checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.skills.linter import lint_content, lint_skill

pytestmark = pytest.mark.unit

_DESCRIPTION = "A safe demonstration skill used by the linter tests."
_BODY = (
    "# Demo Skill\n\n"
    "Use this skill whenever you need to demonstrate the linter behaviour.\n\n"
    "See `scripts/ok.py` and [the guide](references/guide.md).\n"
)


def _content(name: str = "demo-skill", *, version: str = "1.2.3",
             description: str = _DESCRIPTION, body: str = _BODY,
             extra: str = "") -> str:
    version_line = f"version: {version}\n" if version else ""
    return (
        "---\n"
        f"name: {name}\n"
        f"{version_line}"
        f"description: {description}\n"
        f"{extra}"
        "---\n"
        f"{body}"
    )


def _skill_dir(tmp_path: Path, name: str = "demo-skill") -> Path:
    root = tmp_path / name
    (root / "scripts").mkdir(parents=True)
    (root / "references").mkdir()
    (root / "SKILL.md").write_text(_content(name), encoding="utf-8", newline="")
    (root / "scripts" / "ok.py").write_text("print('ok')\n", encoding="utf-8", newline="")
    (root / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8", newline="")
    return root


def _rules(result) -> set[str]:
    return {finding.rule for finding in result.findings}


def test_valid_skill_is_ok(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    result = lint_skill(root / "SKILL.md")
    assert result.ok is True
    assert result.errors == ()
    assert result.frontmatter["name"] == "demo-skill"
    assert result.to_dict()["ok"] is True
    assert lint_content(_content(), skill_dir=root).ok is True


def test_missing_frontmatter_is_error() -> None:
    result = lint_content("# Just a body\n\nNo YAML frontmatter here at all, sorry.\n")
    assert result.ok is False
    assert "frontmatter_missing" in _rules(result)


def test_missing_name_is_error() -> None:
    content = "---\ndescription: A safe demonstration skill used by linter tests.\n---\n" + _BODY
    result = lint_content(content)
    assert result.ok is False
    assert "name_required" in _rules(result)


def test_name_must_match_directory(tmp_path: Path) -> None:
    root = tmp_path / "other-name"
    root.mkdir()
    result = lint_content(_content("demo-skill"), skill_dir=root)
    assert result.ok is False
    assert "name_dir_mismatch" in _rules(result)


def test_short_description_is_error() -> None:
    result = lint_content(_content(description="too short"))
    assert result.ok is False
    assert "description_length" in _rules(result)


def test_placeholder_description_is_error() -> None:
    result = lint_content(_content(description="TODO write a real description here."))
    assert result.ok is False
    assert "description_placeholder" in _rules(result)


def test_invalid_semver_is_error() -> None:
    result = lint_content(_content(version="1.0"))
    assert result.ok is False
    assert "version_invalid" in _rules(result)


def test_unknown_frontmatter_key_is_warning_only(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    content = _content(extra="bogus_key: true\n")
    (root / "SKILL.md").write_text(content, encoding="utf-8", newline="")
    result = lint_skill(root / "SKILL.md")
    assert result.ok is True
    assert "unknown_frontmatter_key" in {finding.rule for finding in result.warnings}


def test_missing_referenced_file_is_error(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    body = _BODY + "\nRun `scripts/missing.py` before continuing.\n"
    (root / "SKILL.md").write_text(_content(body=body), encoding="utf-8", newline="")
    result = lint_skill(root / "SKILL.md")
    assert result.ok is False
    assert "missing_referenced_file" in _rules(result)


def test_broken_python_script_is_error(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    (root / "scripts" / "bad.py").write_text("def broken(:\n", encoding="utf-8", newline="")
    result = lint_skill(root / "SKILL.md")
    assert result.ok is False
    assert "script_syntax_error" in _rules(result)


def test_crlf_shell_script_is_warning(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    (root / "scripts" / "run.sh").write_bytes(b"#!/bin/sh\r\necho hi\r\n")
    result = lint_skill(root / "SKILL.md")
    assert result.ok is True
    assert "crlf_shell_script" in {finding.rule for finding in result.warnings}


def test_oversized_skill_is_warning(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    body = "# Huge Skill\n\n" + ("filler words " * 6000)
    (root / "SKILL.md").write_text(
        _content(body=body), encoding="utf-8", newline=""
    )
    result = lint_skill(root / "SKILL.md")
    assert result.ok is True
    assert "oversized_skill" in {finding.rule for finding in result.warnings}


def test_body_placeholders_are_warnings(tmp_path: Path) -> None:
    root = _skill_dir(tmp_path)
    body = _BODY + "\nTODO: fill this section in.\n\nValue: {{missing_value}}\n"
    (root / "SKILL.md").write_text(_content(body=body), encoding="utf-8", newline="")
    result = lint_skill(root / "SKILL.md")
    assert result.ok is True
    rules = {finding.rule for finding in result.warnings}
    assert {"todo_placeholder", "unreplaced_placeholder"} <= rules


def test_missing_skill_md_is_error(tmp_path: Path) -> None:
    result = lint_skill(tmp_path / "SKILL.md")
    assert result.ok is False
    assert "skill_md_missing" in _rules(result)
