"""Static admission validation for a plugin package.

Runs before an install is applied and before a package is loaded. The module
never imports or executes plugin code: Python sources are parsed with
:mod:`ast`, manifests and locale catalogs are read as JSON, and the tree walk
does not follow symbolic links.

The checks answer three questions:

* **Can this package shadow Atlas itself?** A top-level ``atlas.py``/``atlas``
  package, an import hook (``sitecustomize.py``, ``usercustomize.py``,
  ``*.pth``, ``pip.ini``) or a dynamic core import would let installed code
  replace the runtime instead of extending it.
* **Does it reach into private core API?** ``import atlas._x``,
  ``from atlas._x import ...`` and ``from atlas.x import _y`` are reported; the
  public surface (``import atlas``, ``from atlas import plugins``) is allowed.
* **Does the manifest describe a package Atlas can load?** Name/version shape,
  component and entry paths inside the package, locale layout/schema and the
  Desktop declaration are all checked against the contract in
  ``atlas.plugins.runtime``.

Findings are machine-readable (``code`` is stable, ``message`` is for humans).
Errors fail the package closed; warnings are surfaced for confirmation.
"""

from __future__ import annotations

import ast
import json
import ntpath
import os
import posixpath
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

MANIFEST_NAMES = (".zcode-plugin/plugin.json", ".claude-plugin/plugin.json", "plugin.json")
COMPONENT_MARKERS = ("skills", "commands", "agents", "hooks", ".mcp.json")

#: VCS/cache trees never belong to a reviewable plugin surface.
SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
})

#: Files that install a Python import hook when they land on ``sys.path``.
_IMPORT_HOOK_NAMES = frozenset({
    "sitecustomize.py", "usercustomize.py", "pip.ini", "easy-install.pth",
})

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_LOCALE_NAME_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2,4})?$")
_COMMAND_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
_ENTRY_KEY_RE = re.compile(r"^(?:entry|entries|main|entrypoint|entrypoints)$", re.IGNORECASE)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

_DESKTOP_KEYS = frozenset(
    {"window", "commands", "menubar", "tray", "shortcuts", "minAppVersion"}
)
_DYNAMIC_IMPORT_CALLS = frozenset({
    "importlib.import_module",
    "importlib.__import__",
    "import_module",
    "__import__",
    "builtins.__import__",
})

#: Per-code finding cap: enough for review, bounded even for a hostile tree.
_MAX_FINDINGS_PER_CODE = 20


@dataclass(frozen=True)
class ValidationFinding:
    """One machine-readable admission finding."""

    severity: Literal["error", "warning"]
    code: str
    message: str
    path: str = ""
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationResult:
    """The findings for one package; ``ok`` means no error was found."""

    ok: bool
    findings: tuple[ValidationFinding, ...]

    @property
    def errors(self) -> tuple[ValidationFinding, ...]:
        return tuple(item for item in self.findings if item.severity == "error")

    @property
    def warnings(self) -> tuple[ValidationFinding, ...]:
        return tuple(item for item in self.findings if item.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "findings": [finding.to_dict() for finding in self.findings],
            "summary": {"errors": len(self.errors), "warnings": len(self.warnings)},
        }


@dataclass(frozen=True)
class _TreeEntry:
    path: Path
    rel: str
    size: int


class _Collector:
    """Ordered findings with a per-code cap."""

    def __init__(self) -> None:
        self._findings: list[ValidationFinding] = []
        self._counts: dict[str, int] = {}

    def error(
        self, code: str, message: str, path: str = "", line: int | None = None,
    ) -> None:
        self._add("error", code, message, path, line)

    def warning(
        self, code: str, message: str, path: str = "", line: int | None = None,
    ) -> None:
        self._add("warning", code, message, path, line)

    def _add(
        self, severity: Literal["error", "warning"], code: str, message: str,
        path: str, line: int | None,
    ) -> None:
        count = self._counts.get(code, 0)
        self._counts[code] = count + 1
        if count >= _MAX_FINDINGS_PER_CODE:
            return
        self._findings.append(
            ValidationFinding(severity=severity, code=code, message=message, path=path, line=line)
        )

    def result(self) -> ValidationResult:
        findings = tuple(self._findings)
        return ValidationResult(
            ok=not any(item.severity == "error" for item in findings),
            findings=findings,
        )


def validate_plugin_package(
    root: Path,
    *,
    manifest: dict[str, Any] | None = None,
    max_files: int = 5000,
    max_file_bytes: int = 2_000_000,
) -> ValidationResult:
    """Statically validate one plugin package directory.

    ``manifest`` overrides the manifest on disk (the caller may have parsed a
    marketplace entry). The scan is fail-closed: too many files, an oversized
    file, an unreadable entry or a symlink leaving the package is an error, and
    no plugin code is imported or executed.
    """
    package = Path(root).expanduser()
    report = _Collector()
    if not package.is_dir():
        report.error("package_missing", "插件目录不存在或不可读", str(package))
        return report.result()
    if max_files <= 0 or max_file_bytes <= 0:
        report.error("scan_budget_exceeded", "扫描预算必须为正数", str(package))
        return report.result()
    walked = _walk_package(package, max_files=max_files, report=report)
    if walked is None:
        return report.result()
    files, symlinks = walked
    _check_symlinks(package, symlinks, report)
    oversized = False
    for entry in files:
        if entry.size > max_file_bytes:
            report.error(
                "scan_budget_exceeded",
                f"文件 {entry.rel} 大小为 {entry.size} 字节，超过单文件上限 {max_file_bytes}",
                entry.rel,
            )
            oversized = True
    if oversized:
        return report.result()
    _check_layout(files, report)
    for entry in files:
        if entry.rel.endswith(".py"):
            _check_python_source(entry, report)

    manifest_path, effective = _load_manifest(package, manifest, report)
    if effective is not None:
        _check_manifest(effective, package, manifest_path, report)
    _check_locales(package, effective or {}, report)
    return report.result()


def validate_manifest_only(manifest_path: Path) -> ValidationResult:
    """Validate a manifest file alone (no tree walk, no locale-directory checks)."""
    path = Path(manifest_path).expanduser()
    report = _Collector()
    root = path.parent.parent if path.parent.name == ".claude-plugin" else path.parent
    document = _read_manifest_file(path, report)
    if document is None:
        return report.result()
    _check_manifest(document, root, path, report)
    return report.result()


# -- tree walking -------------------------------------------------------------------------


def _walk_package(
    root: Path, *, max_files: int, report: _Collector,
) -> tuple[list[_TreeEntry], list[tuple[Path, str]]] | None:
    files: list[_TreeEntry] = []
    symlinks: list[tuple[Path, str]] = []
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            report.error(
                "scan_failed", f"无法列目录 {prefix or '.'}: {type(exc).__name__}", prefix,
            )
            continue
        for entry in entries:
            rel = f"{prefix}{entry.name}"
            try:
                if entry.is_symlink():
                    symlinks.append((Path(entry.path), rel))
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIP_DIRS:
                        continue
                    stack.append((Path(entry.path), rel + "/"))
                    continue
                if entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    files.append(_TreeEntry(Path(entry.path), rel, stat.st_size))
                    if len(files) > max_files:
                        report.error(
                            "scan_budget_exceeded",
                            f"包内文件数超过上限 {max_files}，拒绝继续扫描",
                            rel,
                        )
                        return None
            except OSError as exc:
                report.error(
                    "scan_failed", f"无法检查 {rel}: {type(exc).__name__}", rel,
                )
    files.sort(key=lambda item: item.rel)
    symlinks.sort(key=lambda item: item[1])
    return files, symlinks


def _check_symlinks(
    root: Path, symlinks: Sequence[tuple[Path, str]], report: _Collector,
) -> None:
    try:
        resolved_root = Path(os.path.realpath(root))
    except OSError as exc:
        report.error("scan_failed", f"无法解析插件目录: {type(exc).__name__}", str(root))
        return
    for path, rel in symlinks:
        try:
            target = Path(os.path.realpath(path))
        except OSError as exc:
            report.error("scan_failed", f"无法解析符号链接 {rel}: {type(exc).__name__}", rel)
            continue
        try:
            target.relative_to(resolved_root)
        except ValueError:
            report.error("symlink_escape", f"符号链接 {rel} 指向插件目录之外", rel)


# -- layout + import hooks ----------------------------------------------------------------


def _check_layout(files: Sequence[_TreeEntry], report: _Collector) -> None:
    for entry in files:
        parts = entry.rel.split("/")
        name = parts[-1]
        if len(parts) == 1 and name == "atlas.py":
            report.error(
                "core_module_override", "包内顶层 atlas.py 会遮蔽 Atlas 核心模块", entry.rel,
            )
            continue
        if len(parts) > 1 and parts[0] == "atlas" and name.endswith(".py"):
            report.error(
                "core_module_override",
                "包内 atlas/ Python 模块会遮蔽 Atlas 核心包",
                entry.rel,
            )
            continue
        lowered = name.lower()
        if lowered in _IMPORT_HOOK_NAMES or lowered.endswith(".pth"):
            report.error(
                "import_hook_injection",
                f"{name} 会在解释器启动时注入导入钩子",
                entry.rel,
            )


# -- python source ------------------------------------------------------------------------


def _check_python_source(entry: _TreeEntry, report: _Collector) -> None:
    try:
        source = entry.path.read_text(encoding="utf-8-sig", errors="replace")
    except (OSError, UnicodeError) as exc:
        report.error("scan_failed", f"无法读取 {entry.rel}: {type(exc).__name__}", entry.rel)
        return
    try:
        tree = ast.parse(source, filename=entry.rel)
    except SyntaxError as exc:
        report.error(
            "python_parse_failed",
            f"Python 源码无法解析: {exc.msg}",
            entry.rel,
            exc.lineno,
        )
        return
    except (ValueError, RecursionError) as exc:
        report.error(
            "python_parse_failed", f"Python 源码无法解析: {type(exc).__name__}", entry.rel,
        )
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_imported_module(alias.name, entry.rel, node.lineno, report)
        elif isinstance(node, ast.ImportFrom):
            _check_from_import(node, entry.rel, report)
        elif isinstance(node, ast.Call):
            _check_dynamic_import(node, entry.rel, report)


def _check_imported_module(name: str, rel: str, line: int, report: _Collector) -> None:
    parts = name.split(".")
    if parts[0] != "atlas" or len(parts) < 2:
        return
    private = next((part for part in parts[1:] if part.startswith("_")), None)
    if private is not None:
        report.error(
            "private_api_import",
            f"导入了 Atlas 私有模块 {name!r}（{private!r} 以下划线开头）",
            rel,
            line,
        )


def _check_from_import(node: ast.ImportFrom, rel: str, report: _Collector) -> None:
    if node.level:
        return  # relative import: the plugin's own module
    module = node.module or ""
    if module == "__future__":
        return
    _check_imported_module(module, rel, node.lineno, report)
    if module.split(".")[0] != "atlas":
        return
    for alias in node.names:
        if alias.name in {"*", "__all__"}:
            continue
        if alias.name.startswith("_"):
            report.error(
                "private_api_import",
                f"导入了 Atlas 私有名称 {module}.{alias.name}",
                rel,
                node.lineno,
            )


def _check_dynamic_import(node: ast.Call, rel: str, report: _Collector) -> None:
    if _dotted_name(node.func) not in _DYNAMIC_IMPORT_CALLS:
        return
    if not node.args:
        return
    target = node.args[0]
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        name = target.value
        if name == "atlas" or name.startswith("atlas."):
            report.error(
                "dynamic_core_import",
                f"动态导入了 Atlas 模块 {name!r}",
                rel,
                node.lineno,
            )
        return
    report.warning(
        "dynamic_import",
        "动态导入的目标不是字符串字面量，无法静态审查",
        rel,
        node.lineno,
    )


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


# -- manifest -----------------------------------------------------------------------------


def _load_manifest(
    root: Path, manifest: dict[str, Any] | None, report: _Collector,
) -> tuple[Path | None, dict[str, Any] | None]:
    on_disk = next((root / name for name in MANIFEST_NAMES if (root / name).is_file()), None)
    if manifest is not None:
        if not isinstance(manifest, dict):
            report.error("manifest_type", "manifest 顶层必须是 JSON 对象", _rel(on_disk, root))
            return on_disk, None
        return on_disk, dict(manifest)
    if on_disk is None:
        if any((root / marker).exists() for marker in COMPONENT_MARKERS):
            report.warning(
                "manifest_optional",
                "未找到 plugin.json；Atlas 会按默认目录发现 "
                "skills/commands/agents/hooks/.mcp.json 组件",
            )
        else:
            report.error(
                "manifest_missing",
                "未找到 plugin.json 或 .claude-plugin/plugin.json",
            )
        return None, None
    document = _read_manifest_file(on_disk, report)
    return on_disk, document


def _read_manifest_file(path: Path, report: _Collector) -> dict[str, Any] | None:
    label = path.name if path.parent.name != ".claude-plugin" else f".claude-plugin/{path.name}"
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        report.error("manifest_parse", f"无法读取清单: {type(exc).__name__}", label)
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        report.error("manifest_parse", f"清单 JSON 无效: {exc.msg}", label, exc.lineno)
        return None
    except RecursionError:
        report.error("manifest_parse", "清单 JSON 嵌套过深", label)
        return None
    if not isinstance(document, dict):
        report.error("manifest_type", "清单顶层必须是 JSON 对象", label)
        return None
    return document


def _check_manifest(
    manifest: Mapping[str, Any],
    root: Path,
    manifest_path: Path | None,
    report: _Collector,
) -> None:
    label = _rel(manifest_path, root)
    name = manifest.get("name")
    if name is None:
        report.error("manifest_name_missing", "清单缺少 name 字段", label)
    elif not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        report.error(
            "manifest_name_invalid",
            "name 必须匹配 ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$",
            label,
        )
    elif root.name and name != root.name:
        report.error(
            "manifest_name_mismatch",
            f"清单 name {name!r} 与目录名 {root.name!r} 不一致",
            label,
        )
    version = manifest.get("version")
    if version is None:
        report.warning("manifest_version_missing", "清单缺少 version 字段", label)
    elif not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        report.error("manifest_version_invalid", "version 必须是 semver 字符串（如 1.2.3）", label)
    description = manifest.get("description")
    if description is None:
        report.warning("manifest_description_missing", "清单缺少 description 字段", label)
    elif not isinstance(description, str):
        report.error("manifest_description_invalid", "description 必须是字符串", label)
    permissions = manifest.get("permissions")
    if permissions is not None and not isinstance(permissions, dict):
        report.error("manifest_permissions_invalid", "permissions 必须是对象", label)
    tools = manifest.get("tools")
    if tools is not None and (
        not isinstance(tools, list) or any(not isinstance(item, str) for item in tools)
    ):
        report.error("manifest_tools_invalid", "tools 必须是字符串数组", label)
    _check_entry_paths(manifest, label, report)
    _check_component_paths(manifest, label, report)
    _check_desktop(manifest, label, report)


def _iter_manifest_pairs(
    value: Any, trail: tuple[str, ...] = (),
) -> Iterator[tuple[tuple[str, ...], Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            child = (*trail, str(key))
            yield child, item
            yield from _iter_manifest_pairs(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_manifest_pairs(item, (*trail, str(index)))


def _check_entry_paths(manifest: Mapping[str, Any], label: str, report: _Collector) -> None:
    seen: set[tuple[tuple[str, ...], str]] = set()
    for trail, value in _iter_manifest_pairs(manifest):
        if not trail:
            continue
        key = trail[-1]
        is_entry = bool(_ENTRY_KEY_RE.fullmatch(key))
        is_component_source = (
            len(trail) >= 3 and trail[0] == "components" and key == "source"
        )
        if not (is_entry or is_component_source):
            continue
        if not isinstance(value, str):
            report.error(
                "entry_path_outside",
                f"{'.'.join(trail)} 必须是指向包内的相对路径字符串",
                label,
            )
            continue
        signature = (trail, value)
        if signature in seen:
            continue
        seen.add(signature)
        if _path_escapes_package(value):
            report.error(
                "entry_path_outside",
                f"{'.'.join(trail)} 指向包外或不是相对路径: {value!r}",
                label,
            )


def _check_component_paths(manifest: Mapping[str, Any], label: str, report: _Collector) -> None:
    for field in ("skills", "commands", "agents"):
        if field not in manifest:
            continue
        value = manifest[field]
        if isinstance(value, str):
            _check_component_path(field, value, label, report)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, str):
                    _check_component_path(f"{field}[{index}]", item, label, report)
                else:
                    report.error(
                        "manifest_component_invalid",
                        f"{field}[{index}] 必须是路径字符串",
                        label,
                    )
        elif isinstance(value, dict):
            if field != "commands":
                report.error(
                    "manifest_component_invalid",
                    f"{field} 必须是路径或路径数组",
                    label,
                )
                continue
            for command_name, spec in value.items():
                if isinstance(spec, str):
                    _check_component_path(f"commands.{command_name}", spec, label, report)
                    continue
                if not isinstance(spec, dict):
                    report.error(
                        "manifest_component_invalid",
                        f"命令 {command_name!r} 的定义必须是对象或路径",
                        label,
                    )
                    continue
                source = spec.get("source")
                if isinstance(source, str):
                    _check_component_path(f"commands.{command_name}.source", source, label, report)
                elif not isinstance(spec.get("content"), str):
                    report.error(
                        "manifest_component_invalid",
                        f"命令 {command_name!r} 需要 source 路径或 content 文本",
                        label,
                    )
        else:
            report.error(
                "manifest_component_invalid",
                f"{field} 必须是路径、路径数组或（commands）映射",
                label,
            )


def _check_component_path(field: str, value: str, label: str, report: _Collector) -> None:
    if _path_escapes_package(value):
        report.error(
            "entry_path_outside",
            f"{field} 指向包外或不是相对路径: {value!r}",
            label,
        )


def _path_escapes_package(value: str) -> bool:
    """Whether a manifest path is absolute, URL-scheme, drive-qualified or uses ``..``."""
    candidate = value.strip()
    if not candidate or "\x00" in candidate:
        return True
    if ntpath.isabs(candidate) or posixpath.isabs(candidate):
        return True
    if _DRIVE_RE.match(candidate) or _URL_SCHEME_RE.match(candidate):
        return True
    if candidate.startswith(("\\\\", "//")):
        return True
    parts = [part for part in re.split(r"[\\/]+", candidate) if part]
    return any(part == ".." for part in parts)


# -- locales ------------------------------------------------------------------------------


def _check_locales(
    root: Path, manifest: Mapping[str, Any], report: _Collector,
) -> None:
    locales_dir = root / "locales"
    present: set[str] = set()
    if locales_dir.is_dir():
        try:
            entries = sorted(locales_dir.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            report.error("scan_failed", f"无法列 locales/: {type(exc).__name__}", "locales")
            entries = []
        for entry in entries:
            rel = f"locales/{entry.name}"
            if entry.is_symlink() or entry.is_dir():
                report.error(
                    "locale_layout_invalid", "locales/ 下只允许 <lang>.json 文件", rel,
                )
                continue
            if entry.suffix != ".json":
                report.error(
                    "locale_layout_invalid", "locales/ 下的文件必须使用 .json 扩展名", rel,
                )
                continue
            language = entry.stem
            if not _LOCALE_NAME_RE.fullmatch(language):
                report.error(
                    "locale_name_invalid",
                    f"语言标识 {language!r} 无效（示例: zh-CN, en, pt-BR）",
                    rel,
                )
                continue
            present.add(f"{language}.json")
            _check_locale_document(entry, rel, report)
    declared = manifest.get("locales")
    if declared is None:
        return
    if not isinstance(declared, list):
        report.error("locale_schema_invalid", "manifest locales 必须是数组", _manifest_label(root))
        return
    for item in declared:
        if not isinstance(item, str) or not _LOCALE_NAME_RE.fullmatch(item):
            report.error(
                "locale_name_invalid",
                f"manifest locales 中的 {item!r} 不是合法语言标识",
                _manifest_label(root),
            )
            continue
        if f"{item}.json" not in present:
            report.error(
                "locale_declared_missing",
                f"manifest 声明了语言 {item!r}，但 locales/{item}.json 不存在",
                _manifest_label(root),
            )


def _check_locale_document(path: Path, rel: str, report: _Collector) -> None:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        report.error("locale_schema_invalid", f"无法读取: {type(exc).__name__}", rel)
        return
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        report.error("locale_schema_invalid", f"JSON 无效: {exc.msg}", rel, exc.lineno)
        return
    except RecursionError:
        report.error("locale_schema_invalid", "语言包 JSON 嵌套过深", rel)
        return
    if not isinstance(document, dict):
        report.error("locale_schema_invalid", "语言包顶层必须是 JSON 对象", rel)
        return
    for field in ("displayName", "description"):
        if not isinstance(document.get(field), str):
            report.error("locale_schema_invalid", f"语言包缺少字符串字段 {field}", rel)


# -- desktop ------------------------------------------------------------------------------


def _check_desktop(manifest: Mapping[str, Any], label: str, report: _Collector) -> None:
    for key in ("desktop", "desktopEntry"):
        value = manifest.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            report.error("desktop_invalid", f"{key} 必须是对象", label)
            continue
        for unknown in sorted(set(value) - _DESKTOP_KEYS):
            report.warning(
                "desktop_unknown_key",
                f"{key}.{unknown} 不是受支持的 Desktop 声明键",
                label,
            )
        minimum = value.get("minAppVersion")
        if minimum is not None and (
            not isinstance(minimum, str) or not _VERSION_RE.fullmatch(minimum)
        ):
            report.error(
                "desktop_min_version_invalid",
                f"{key}.minAppVersion 必须是 semver 字符串",
                label,
            )
        commands = value.get("commands")
        if commands is None:
            continue
        if not isinstance(commands, list):
            report.error("desktop_command_invalid", f"{key}.commands 必须是数组", label)
            continue
        seen: set[str] = set()
        for index, command in enumerate(commands):
            if not isinstance(command, dict):
                report.error(
                    "desktop_command_invalid",
                    f"{key}.commands[{index}] 必须是对象",
                    label,
                )
                continue
            command_id = command.get("id")
            if not isinstance(command_id, str) or not _COMMAND_ID_RE.fullmatch(command_id):
                report.error(
                    "desktop_command_invalid",
                    f"{key}.commands[{index}].id 必须匹配 ^[a-z0-9][a-z0-9.-]*$",
                    label,
                )
                continue
            if command_id in seen:
                report.error(
                    "desktop_command_duplicate",
                    f"{key} 中的命令 id {command_id!r} 重复",
                    label,
                )
            seen.add(command_id)


# -- helpers ------------------------------------------------------------------------------


def _rel(path: Path | None, root: Path) -> str:
    if path is None:
        return ""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _manifest_label(root: Path) -> str:
    for name in MANIFEST_NAMES:
        if (root / name).is_file():
            return name
    return "plugin.json"


__all__ = [
    "COMPONENT_MARKERS",
    "MANIFEST_NAMES",
    "SKIP_DIRS",
    "ValidationFinding",
    "ValidationResult",
    "validate_manifest_only",
    "validate_plugin_package",
]
