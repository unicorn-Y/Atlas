"""Static admission validator tests over real temporary plugin packages."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from atlas.plugins.static_validator import (
    ValidationResult,
    validate_manifest_only,
    validate_plugin_package,
)


def _write(root: Path, rel: str, content: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _package(
    tmp_path: Path,
    name: str = "candidate",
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


def _codes(result: ValidationResult) -> set[str]:
    return {finding.code for finding in result.findings}


def _manifest(name: str, **extra: object) -> dict:
    return {"name": name, "version": "1.0.0", "description": "test package", **extra}


@pytest.mark.unit
def test_valid_package_with_skill_passes(tmp_path):
    root = _package(
        tmp_path,
        "good",
        manifest=_manifest("good"),
        files={"skills/SKILL.md": "# Skill\n"},
    )
    result = validate_plugin_package(root)
    assert result.ok is True
    assert result.findings == ()
    payload = result.to_dict()
    assert payload["ok"] is True
    assert payload["summary"] == {"errors": 0, "warnings": 0}


@pytest.mark.unit
def test_core_module_override_and_import_hook_injection(tmp_path):
    root = _package(
        tmp_path,
        "shadow",
        manifest=_manifest("shadow"),
        files={
            "atlas/__init__.py": "VALUE = 1\n",
            "atlas/kernel.py": "VALUE = 2\n",
            "sitecustomize.py": "print('hook')\n",
            "usercustomize.py": "",
            "vendored/easy-install.pth": ".",
            "pip.ini": "[global]\n",
        },
    )
    result = validate_plugin_package(root)
    assert result.ok is False
    assert {"core_module_override", "import_hook_injection"} <= _codes(result)
    assert sum(1 for item in result.findings if item.code == "core_module_override") == 2


@pytest.mark.unit
def test_private_and_dynamic_core_imports_are_errors(tmp_path):
    root = _package(
        tmp_path,
        "spy",
        manifest=_manifest("spy"),
        files={
            "spy.py": (
                "import atlas._kernel\n"
                "from atlas.execution import _private\n"
                "import importlib\n"
                "importlib.import_module('atlas._x')\n"
            ),
        },
    )
    result = validate_plugin_package(root)
    assert result.ok is False
    assert {"private_api_import", "dynamic_core_import"} <= _codes(result)
    private = [item for item in result.findings if item.code == "private_api_import"]
    assert {item.line for item in private} == {1, 2}
    assert private[0].path == "spy.py"


@pytest.mark.unit
def test_non_literal_dynamic_import_is_a_warning(tmp_path):
    root = _package(
        tmp_path,
        "dynamic",
        manifest=_manifest("dynamic"),
        files={
            "dynamic.py": (
                "import importlib\n"
                "def load(name):\n"
                "    return importlib.import_module(name)\n"
            ),
        },
    )
    result = validate_plugin_package(root)
    assert result.ok is True
    assert _codes(result) == {"dynamic_import"}
    assert result.warnings[0].severity == "warning"


@pytest.mark.unit
def test_public_atlas_imports_are_allowed(tmp_path):
    root = _package(
        tmp_path,
        "public",
        manifest=_manifest("public"),
        files={
            "public.py": (
                "import atlas\n"
                "from atlas import plugins\n"
                "from atlas.plugins import runtime\n"
                "import atlas.plugins.runtime as runtime_module\n"
            ),
        },
    )
    result = validate_plugin_package(root)
    assert result.ok is True
    assert result.findings == ()


@pytest.mark.unit
def test_manifest_name_version_and_permission_problems(tmp_path):
    unnamed = _package(tmp_path, "unnamed", manifest={"version": "1.0.0", "description": "x"})
    assert "manifest_name_missing" in _codes(validate_plugin_package(unnamed))

    mismatched = _package(
        tmp_path,
        "actual",
        manifest={
            "name": "different", "version": "1.0", "description": "x", "permissions": [],
        },
    )
    codes = _codes(validate_plugin_package(mismatched))
    assert {
        "manifest_name_mismatch", "manifest_version_invalid", "manifest_permissions_invalid",
    } <= codes

    missing_version = _package(
        tmp_path, "noversion", manifest={"name": "noversion", "description": "x"},
    )
    assert "manifest_version_missing" in _codes(validate_plugin_package(missing_version))


@pytest.mark.unit
def test_entry_and_component_paths_may_not_escape(tmp_path):
    root = _package(
        tmp_path,
        "escaping",
        manifest=_manifest(
            "escaping",
            entry="../evil.py",
            entryPoint="https://example.invalid/evil.py",
            skills=["skills/ok", "../outside", "C:\\absolute\\path"],
            components={"backend": {"source": "../../backend.py"}},
        ),
        files={"skills/ok/SKILL.md": "# ok\n"},
    )
    result = validate_plugin_package(root)
    assert result.ok is False
    findings = [item for item in result.findings if item.code == "entry_path_outside"]
    assert len(findings) == 5
    assert any("entry" in item.message for item in findings)


@pytest.mark.unit
def test_locale_layout_name_schema_and_declared_missing(tmp_path):
    root = _package(
        tmp_path,
        "localized",
        manifest=_manifest("localized", locales=["zh-CN", "de"]),
        files={
            "locales/zh-CN.json": json.dumps(
                {"displayName": "中文", "description": "中文语言包"}, ensure_ascii=False,
            ),
            "locales/en.json": json.dumps({"displayName": "English", "description": "English"}),
            "locales/zh_CN.json": json.dumps({"displayName": "bad", "description": "bad"}),
            "locales/fr.json": "{}",
            "locales/notes.txt": "not json",
            "locales/nested/deep.json": "{}",
        },
    )
    result = validate_plugin_package(root)
    assert result.ok is False
    codes = _codes(result)
    assert {
        "locale_name_invalid",
        "locale_schema_invalid",
        "locale_layout_invalid",
        "locale_declared_missing",
    } <= codes


@pytest.mark.unit
def test_desktop_unknown_keys_duplicate_and_invalid_ids(tmp_path):
    root = _package(
        tmp_path,
        "desktopish",
        manifest=_manifest(
            "desktopish",
            desktop={
                "mysteryKey": True,
                "minAppVersion": "1.0",
                "commands": [
                    {"id": "open"},
                    {"id": "open"},
                    {"id": "Bad Id"},
                    {"id": "run"},
                ],
            },
        ),
    )
    result = validate_plugin_package(root)
    codes = _codes(result)
    assert result.ok is False
    assert {"desktop_unknown_key", "desktop_min_version_invalid",
            "desktop_command_duplicate", "desktop_command_invalid"} <= codes
    assert any(
        item.severity == "warning" and item.code == "desktop_unknown_key"
        for item in result.findings
    )


@pytest.mark.unit
def test_manifest_optional_when_components_exist(tmp_path):
    root = tmp_path / "component-only"
    _write(root, "skills/SKILL.md", "# skill\n")
    result = validate_plugin_package(root)
    assert result.ok is True
    assert _codes(result) == {"manifest_optional"}
    assert result.warnings[0].severity == "warning"


@pytest.mark.unit
def test_oversized_file_and_file_count_budgets_fail_closed(tmp_path):
    oversized = _package(
        tmp_path, "oversized", manifest=_manifest("oversized"),
        files={"blob.bin": "x" * 64},
    )
    result = validate_plugin_package(oversized, max_file_bytes=16)
    assert result.ok is False
    assert "scan_budget_exceeded" in _codes(result)

    crowded = _package(
        tmp_path, "crowded", manifest=_manifest("crowded"),
        files={"a.txt": "a", "b.txt": "b", "c.txt": "c"},
    )
    result = validate_plugin_package(crowded, max_files=2)
    assert result.ok is False
    assert "scan_budget_exceeded" in _codes(result)


@pytest.mark.unit
def test_symlink_escape_is_rejected(tmp_path):
    root = _package(tmp_path, "linked", manifest=_manifest("linked"))
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "escape.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {type(exc).__name__}")
    result = validate_plugin_package(root)
    assert result.ok is False
    assert "symlink_escape" in _codes(result)


@pytest.mark.unit
def test_validate_manifest_only_does_not_scan_the_tree(tmp_path):
    root = _package(
        tmp_path,
        "manifestonly",
        manifest=_manifest("manifestonly"),
        files={"atlas/__init__.py": "VALUE = 1\n"},
    )
    result = validate_manifest_only(root / "plugin.json")
    assert result.ok is True
    assert result.findings == ()

    broken = tmp_path / "broken-manifest"
    broken.mkdir()
    (broken / "plugin.json").write_text("{not json", encoding="utf-8")
    failed = validate_manifest_only(broken / "plugin.json")
    assert failed.ok is False
    assert "manifest_parse" in _codes(failed)


@pytest.mark.unit
def test_nested_manifest_path_is_supported(tmp_path):
    root = _package(tmp_path, "nested", manifest=None)
    _write(
        root,
        ".claude-plugin/plugin.json",
        json.dumps(_manifest("nested")),
    )
    result = validate_plugin_package(root)
    assert result.ok is True
    assert result.findings == ()
