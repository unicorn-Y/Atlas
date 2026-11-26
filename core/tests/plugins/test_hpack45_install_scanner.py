"""InstallScanner decision tests (allow / confirm / block, digest stability, fail-closed)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.plugins.install_scanner import InstallBlocked, InstallScanner, ScanDecision
from atlas.plugins.static_validator import ValidationFinding, ValidationResult


def _write(root: Path, rel: str, content: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _package(
    tmp_path: Path,
    name: str,
    *,
    manifest: dict | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        _write(root, "plugin.json", json.dumps(manifest, ensure_ascii=False))
    for rel, content in (files or {}).items():
        _write(root, rel, content)
    return root


def _manifest(name: str) -> dict:
    return {"name": name, "version": "1.0.0", "description": "scan candidate"}


@pytest.mark.unit
def test_clean_package_is_allowed_with_stable_digest(tmp_path):
    root = _package(
        tmp_path, "clean", manifest=_manifest("clean"),
        files={"skills/SKILL.md": "# Skill\n"},
    )
    scanner = InstallScanner()
    decision = scanner.scan_package(root)
    assert isinstance(decision, ScanDecision)
    assert decision.action == "allow"
    assert decision.findings == ()
    assert decision.package == "clean"
    assert len(decision.digest) == 64
    assert decision.digest == scanner.scan_package(root).digest

    again = scanner.scan_package(root)
    _write(root, "skills/SKILL.md", "# Skill changed\n")
    changed = scanner.scan_package(root)
    assert changed.digest != again.digest
    assert scanner.rescan_after_install(root).action == "allow"
    payload = decision.to_dict()
    assert payload["action"] == "allow"
    assert payload["codes"] == []


@pytest.mark.unit
def test_warning_only_package_needs_confirmation(tmp_path):
    root = tmp_path / "components-only"
    _write(root, "skills/SKILL.md", "# Skill\n")
    decision = InstallScanner().scan_package(root)
    assert decision.action == "confirm"
    assert decision.codes == ("manifest_optional",)
    InstallScanner.assert_installable(decision)


@pytest.mark.unit
def test_error_package_is_blocked_and_install_blocked_carries_codes(tmp_path):
    root = _package(
        tmp_path, "shadow", manifest=_manifest("shadow"),
        files={"atlas/__init__.py": "VALUE = 1\n"},
    )
    scanner = InstallScanner()
    decision = scanner.scan_package(root)
    assert decision.action == "block"
    assert "core_module_override" in decision.codes
    with pytest.raises(InstallBlocked) as info:
        scanner.assert_installable(decision)
    message = str(info.value)
    assert "core_module_override" in message
    assert "shadow" in message
    assert "VALUE = 1" not in message
    assert info.value.codes == decision.codes


@pytest.mark.unit
def test_a_crashing_validator_fails_closed(tmp_path):
    root = _package(tmp_path, "boom", manifest=_manifest("boom"))

    def exploding_validator(root: Path, **_kwargs: object) -> ValidationResult:
        raise RuntimeError("validator crashed")

    decision = InstallScanner(validators=(exploding_validator,)).scan_package(root)
    assert decision.action == "block"
    assert decision.codes == ("validator_failed",)
    assert decision.findings[0].severity == "error"


@pytest.mark.unit
def test_validator_returning_failure_without_findings_fails_closed(tmp_path):
    root = _package(tmp_path, "silent", manifest=_manifest("silent"))

    def silent_failure(root: Path, **_kwargs: object) -> ValidationResult:
        return ValidationResult(ok=False, findings=())

    decision = InstallScanner(validators=(silent_failure,)).scan_package(root)
    assert decision.action == "block"
    assert decision.codes == ("validator_failed",)


@pytest.mark.unit
def test_explicit_manifest_overrides_the_file_on_disk(tmp_path):
    root = _package(tmp_path, "override", manifest={"name": "WRONG", "version": "nope"})
    decision = InstallScanner().scan_package(root, manifest=_manifest("override"))
    assert decision.action == "allow"
    assert decision.findings == ()


@pytest.mark.unit
def test_warning_and_error_findings_from_multiple_validators_merge(tmp_path):
    root = _package(tmp_path, "merge", manifest=_manifest("merge"))

    def warning_only(root: Path, **_kwargs: object) -> ValidationResult:
        return ValidationResult(
            ok=True,
            findings=(ValidationFinding("warning", "custom_warning", "custom"),),
        )

    decision = InstallScanner(validators=(warning_only,)).scan_package(root)
    assert decision.action == "confirm"
    assert decision.codes == ("custom_warning",)
