"""Named ``.dwf.ts`` workflow definitions.

ZCode stores a reusable dynamic workflow as one TypeScript file with a
``/* zcode-workflow`` metadata block.  Atlas uses the same extension and block
format (also accepting ``/* atlas-workflow``) so definitions remain portable:

* the directory scan is the registry -- there is no index or cache;
* project definitions win over global ones on lookup;
* the name is the file stem, never repeated in metadata;
* argument declarations are strict and defaults are filled on load.

The module deliberately has no dependency on the compiler; callers typecheck
the body before saving or running it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "SavedWorkflow",
    "SavedWorkflowError",
    "SavedWorkflowMeta",
    "default_global_workflows_root",
    "delete_saved_workflow",
    "list_saved_workflows",
    "load_saved_workflow",
    "parse_saved_source",
    "render_saved_source",
    "save_saved_workflow",
    "validate_saved_arguments",
    "workflow_roots",
]

_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_META_OPEN_RE = re.compile(r"^\s*/\*\s*(?:zcode|atlas)-workflow\s*$")
_META_CLOSE = "*/"
_ALLOWED_TYPES = {"string", "number", "boolean", "json"}
_ALLOWED_META_KEYS = {"description", "whenToUse", "when_to_use", "args"}
_ALLOWED_ARG_KEYS = {"type", "description", "required", "default"}
MAX_SAVED_SCRIPT_BYTES = 2_000_000


class SavedWorkflowError(ValueError):
    """A saved workflow is malformed, missing, or fails argument validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class SavedWorkflowMeta:
    description: str
    when_to_use: str | None = None
    args: dict[str, dict[str, Any]] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"description": self.description}
        if self.when_to_use:
            payload["whenToUse"] = self.when_to_use
        if self.args:
            payload["args"] = {name: dict(spec) for name, spec in self.args.items()}
        return payload


@dataclass(frozen=True)
class SavedWorkflow:
    name: str
    scope: str
    path: str
    meta: SavedWorkflowMeta
    script: str
    line_offset: int

    def public(self, *, include_script: bool = False) -> dict[str, Any]:
        payload = {
            "name": self.name,
            "scope": self.scope,
            "path": self.path,
            **self.meta.public(),
            "lineOffset": self.line_offset,
        }
        if include_script:
            payload["script"] = self.script
        return payload


def normalize_saved_name(raw: str) -> str:
    name = str(raw or "").strip()
    if not _NAME_RE.fullmatch(name) or set(name) == {"."}:
        raise SavedWorkflowError(
            "invalid_name",
            "workflow name must be 1-64 characters of letters, digits, '_', '.' or '-', and not only dots",
        )
    return name


def default_global_workflows_root() -> Path:
    """`<DATA_ROOT>/workflows`, the machine-wide definition directory."""

    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT).expanduser().resolve() / "workflows"


def workflow_roots(workspace: str | Path | None) -> dict[str, Path]:
    roots: dict[str, Path] = {"global": default_global_workflows_root()}
    if workspace:
        root = Path(workspace).expanduser().resolve()
        roots["project"] = root / ".atlas" / "workflows"
    return roots


def _scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if text[:1] in {"'", '"'} and text[-1:] == text[:1] and len(text) >= 2:
        return text[1:-1]
    lowered = text.lower()
    if lowered in {"null", "none", "~"}:
        return None
    if lowered in {"true", "yes"}:
        return True
    if lowered in {"false", "no"}:
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?(?:\d+\.\d*|\d*\.\d+)", text):
        return float(text)
    if text.startswith("[") or text.startswith("{"):
        try:
            return json.loads(text)
        except ValueError as exc:
            raise SavedWorkflowError("invalid_metadata", f"invalid JSON value: {text}") from exc
    return text


def _split_pair(line: str, *, where: str) -> tuple[str, str]:
    if ":" not in line:
        raise SavedWorkflowError("invalid_metadata", f"{where}: expected 'key: value'")
    key, _, value = line.partition(":")
    key = key.strip()
    if not key:
        raise SavedWorkflowError("invalid_metadata", f"{where}: empty key")
    return key, value.strip()


def _parse_metadata(lines: list[str]) -> SavedWorkflowMeta:
    top: dict[str, Any] = {}
    args: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        if line[:1].isspace():
            raise SavedWorkflowError("invalid_metadata", f"metadata line {index + 1}: unexpected indentation")
        key, value = _split_pair(line, where=f"metadata line {index + 1}")
        if key not in _ALLOWED_META_KEYS:
            raise SavedWorkflowError("invalid_metadata", f"unknown workflow metadata key: {key}")
        if key == "args":
            if value:
                raise SavedWorkflowError("invalid_metadata", "args must be a mapping")
            index += 1
            current: str | None = None
            while index < len(lines):
                row = lines[index]
                if not row.strip():
                    index += 1
                    continue
                if not row[:1].isspace():
                    break
                indent = len(row) - len(row.lstrip(" "))
                stripped = row.strip()
                if indent <= 2:
                    current, value = _split_pair(stripped, where=f"args line {index + 1}")
                    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", current):
                        raise SavedWorkflowError("invalid_metadata", f"invalid argument name: {current}")
                    if value:
                        raise SavedWorkflowError("invalid_metadata", f"argument {current} must be a mapping")
                    args[current] = {}
                elif indent <= 4 and current is not None:
                    field_name, field_value = _split_pair(stripped, where=f"argument {current}")
                    if field_name not in _ALLOWED_ARG_KEYS:
                        raise SavedWorkflowError(
                            "invalid_metadata", f"unknown key {field_name!r} in argument {current}"
                        )
                    if field_name == "type":
                        type_name = str(_scalar(field_value) or "")
                        if type_name not in _ALLOWED_TYPES:
                            raise SavedWorkflowError(
                                "invalid_metadata",
                                f"argument {current} type must be one of {', '.join(sorted(_ALLOWED_TYPES))}",
                            )
                        args[current]["type"] = type_name
                    elif field_name == "required":
                        args[current]["required"] = bool(_scalar(field_value))
                    elif field_name == "default":
                        args[current]["default"] = _scalar(field_value)
                    else:
                        args[current]["description"] = str(_scalar(field_value) or "")
                else:
                    raise SavedWorkflowError("invalid_metadata", f"unexpected indentation in argument {current}")
                index += 1
            for name, spec in args.items():
                if "type" not in spec:
                    raise SavedWorkflowError("invalid_metadata", f"argument {name} has no type")
            continue
        if key in top:
            raise SavedWorkflowError("invalid_metadata", f"duplicate metadata key: {key}")
        top[key] = _scalar(value)
        index += 1
    description = top.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SavedWorkflowError("invalid_metadata", "workflow metadata needs a non-empty description")
    when_to_use = top.get("whenToUse", top.get("when_to_use"))
    if when_to_use is not None and not isinstance(when_to_use, str):
        raise SavedWorkflowError("invalid_metadata", "whenToUse must be a string")
    return SavedWorkflowMeta(
        description=description.strip(),
        when_to_use=str(when_to_use).strip() if when_to_use else None,
        args=args,
    )


def parse_saved_source(text: str) -> tuple[SavedWorkflowMeta, str, int]:
    """Split a saved file into metadata, TypeScript body and line offset."""

    if not isinstance(text, str) or not text.strip():
        raise SavedWorkflowError("missing_frontmatter", "saved workflow is empty")
    lines = text.splitlines()
    if not _META_OPEN_RE.match(lines[0]):
        raise SavedWorkflowError(
            "missing_frontmatter",
            "saved workflow must start with a /* zcode-workflow metadata block",
        )
    close = next((index for index, line in enumerate(lines[1:], start=1) if line.strip() == _META_CLOSE), None)
    if close is None:
        raise SavedWorkflowError("unterminated_frontmatter", "metadata block is not closed with */")
    meta = _parse_metadata(lines[1:close])
    body = "\n".join(lines[close + 1 :])
    # Preserve the file's final newline shape without letting a leading blank
    # line inflate every diagnostic by one.
    if text.endswith(("\n", "\r")) and body and not body.endswith("\n"):
        body += "\n"
    body = body.lstrip("\r\n")
    if not body.strip():
        raise SavedWorkflowError("invalid_metadata", "saved workflow has no script body")
    return meta, body, close + 1


def render_saved_source(meta: SavedWorkflowMeta, script: str) -> str:
    """Serialize one definition in the canonical block-comment shape."""

    body = str(script or "")
    if not body.strip():
        raise SavedWorkflowError("invalid_script", "workflow script is empty")
    if _META_OPEN_RE.match(body.splitlines()[0] if body.splitlines() else ""):
        raise SavedWorkflowError("invalid_script", "script must be the body, without a metadata block")
    lines = ["/* zcode-workflow", f"description: {_yaml_scalar(meta.description)}"]
    if meta.when_to_use:
        lines.append(f"whenToUse: {_yaml_scalar(meta.when_to_use)}")
    if meta.args:
        lines.append("args:")
        for name, spec in meta.args.items():
            lines.append(f"  {name}:")
            lines.append(f"    type: {spec['type']}")
            if "required" in spec:
                lines.append(f"    required: {'true' if spec['required'] else 'false'}")
            if "default" in spec:
                lines.append(f"    default: {_yaml_scalar(spec['default'])}")
            if spec.get("description"):
                lines.append(f"    description: {_yaml_scalar(spec['description'])}")
    lines.append("*/")
    return "\n".join(lines) + "\n" + body.rstrip("\r\n") + "\n"


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value)
    if not text or re.fullmatch(r"[A-Za-z0-9_./ -]+", text) is None or text.strip() != text:
        return json.dumps(text, ensure_ascii=False)
    return text


def validate_saved_arguments(
    declarations: dict[str, dict[str, Any]], values: Any,
) -> dict[str, Any]:
    """Validate one argument bag against the declaration, filling defaults."""

    supplied = values if isinstance(values, dict) else {}
    if values is not None and not isinstance(values, dict):
        raise SavedWorkflowError("invalid_arguments", "workflow arguments must be an object")
    problems: list[str] = []
    unknown = sorted(set(supplied) - set(declarations))
    if unknown:
        problems.append(f"unknown argument(s): {', '.join(unknown)}")
    resolved: dict[str, Any] = {}
    for name, spec in declarations.items():
        expected = str(spec.get("type") or "")
        if name in supplied:
            value = supplied[name]
        elif "default" in spec:
            value = spec["default"]
        elif spec.get("required"):
            problems.append(f"missing required argument: {name}")
            continue
        else:
            continue
        if not _argument_matches(expected, value):
            problems.append(f"argument {name} must be of type {expected}")
            continue
        resolved[name] = value
    if problems:
        raise SavedWorkflowError("invalid_arguments", "; ".join(problems))
    return resolved


def _argument_matches(expected: str, value: Any) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and value not in {
            float("inf"), float("-inf"),
        }
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "json":
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return False
        return True
    return False


def _read_entry(path: Path, scope: str) -> SavedWorkflow:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SavedWorkflowError("unreadable", str(exc)) from exc
    if len(text.encode("utf-8")) > MAX_SAVED_SCRIPT_BYTES:
        raise SavedWorkflowError("too_large", "saved workflow exceeds the 2 MB limit")
    meta, body, offset = parse_saved_source(text)
    return SavedWorkflow(
        name=path.name[: -len(".dwf.ts")],
        scope=scope,
        path=str(path),
        meta=meta,
        script=body,
        line_offset=offset,
    )


def list_saved_workflows(
    workspace: str | Path | None, *, scope: str | None = None,
) -> dict[str, Any]:
    """Scan both roots (depth one) and return definitions first-wins.

    ``scope`` directs the listing at one root and therefore performs no
    hiding, which is what a global group in a hub needs.
    """

    if scope is not None and scope not in {"project", "global"}:
        raise SavedWorkflowError("invalid_scope", "scope must be project or global")
    roots = workflow_roots(workspace)
    if scope == "project" and "project" not in roots:
        raise SavedWorkflowError("invalid_scope", "a project scope needs a workspace")
    order = [scope] if scope else ["project", "global"]
    seen: set[str] = set()
    workflows: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for current_scope in order:
        root = roots.get(current_scope)
        if root is None or not root.is_dir():
            continue
        for path in sorted(root.glob("*.dwf.ts")):
            if path.is_symlink() or not path.is_file():
                continue
            name = path.name[: -len(".dwf.ts")]
            if not _NAME_RE.fullmatch(name) or set(name) == {"."}:
                invalid.append({"path": str(path), "reason": "invalid_name"})
                continue
            try:
                entry = _read_entry(path, current_scope)
            except SavedWorkflowError as exc:
                invalid.append({"path": str(path), "reason": exc.code})
                continue
            if not scope and name in seen:
                continue
            seen.add(name)
            workflows.append(entry.public())
    workflows.sort(key=lambda item: (str(item.get("name")), str(item.get("path"))))
    return {"workflows": workflows, "invalid": invalid}


def load_saved_workflow(
    workspace: str | Path | None,
    name: str,
    *,
    scope: str | None = None,
    args: Any = None,
) -> dict[str, Any]:
    """Resolve one definition and validate/fill its arguments."""

    normalized = normalize_saved_name(name)
    if scope is not None and scope not in {"project", "global"}:
        raise SavedWorkflowError("invalid_scope", "scope must be project or global")
    roots = workflow_roots(workspace)
    if scope == "project" and "project" not in roots:
        raise SavedWorkflowError("invalid_scope", "a project scope needs a workspace")
    order = [scope] if scope else ["project", "global"]
    found: list[SavedWorkflow] = []
    for current_scope in order:
        root = roots.get(current_scope)
        if root is None:
            continue
        path = root / f"{normalized}.dwf.ts"
        if path.is_file() and not path.is_symlink():
            found.append(_read_entry(path, current_scope))
    if not found:
        listing = list_saved_workflows(workspace)
        known = ", ".join(
            f"{item['name']} ({item['scope']})" for item in listing["workflows"]
        ) or "none"
        raise SavedWorkflowError(
            "not_found", f"no saved workflow named {normalized!r}; known workflows: {known}"
        )
    entry = found[0]
    resolved = validate_saved_arguments(entry.meta.args, args)
    return {
        **entry.public(include_script=True),
        "args": resolved,
    }


def save_saved_workflow(
    workspace: str | Path | None,
    *,
    name: str,
    description: str,
    script: str,
    scope: str,
    when_to_use: str | None = None,
    args: dict[str, dict[str, Any]] | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Write one definition; the caller is responsible for typechecking."""

    normalized = normalize_saved_name(name)
    if scope not in {"project", "global"}:
        raise SavedWorkflowError("invalid_scope", "scope must be project or global")
    if scope == "project" and not workspace:
        raise SavedWorkflowError("invalid_scope", "saving to the project needs a workspace")
    roots = workflow_roots(workspace)
    root = roots[scope]
    declarations: dict[str, dict[str, Any]] = {}
    for arg_name, raw in (args or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", str(arg_name)):
            raise SavedWorkflowError("invalid_metadata", f"invalid argument name: {arg_name}")
        if not isinstance(raw, dict):
            raise SavedWorkflowError("invalid_metadata", f"argument {arg_name} must be an object")
        type_name = str(raw.get("type") or "")
        if type_name not in _ALLOWED_TYPES:
            raise SavedWorkflowError("invalid_metadata", f"argument {arg_name} has an invalid type")
        spec: dict[str, Any] = {"type": type_name}
        if "required" in raw:
            spec["required"] = bool(raw["required"])
        if "default" in raw:
            if not _argument_matches(type_name, raw["default"]):
                raise SavedWorkflowError(
                    "invalid_metadata", f"argument {arg_name} default does not match its type"
                )
            spec["default"] = raw["default"]
        if raw.get("description"):
            spec["description"] = str(raw["description"])[:1000]
        declarations[str(arg_name)] = spec
    meta = SavedWorkflowMeta(
        description=str(description or "").strip(),
        when_to_use=str(when_to_use).strip() if when_to_use else None,
        args=declarations,
    )
    if not meta.description:
        raise SavedWorkflowError("invalid_metadata", "description is required")
    content = render_saved_source(meta, script)
    if len(content.encode("utf-8")) > MAX_SAVED_SCRIPT_BYTES:
        raise SavedWorkflowError("too_large", "saved workflow exceeds the 2 MB limit")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise SavedWorkflowError("unsafe_target", "the workflows directory is a symbolic link")
    target = root / f"{normalized}.dwf.ts"
    existed = target.exists()
    if existed and not overwrite:
        raise SavedWorkflowError("target_exists", "a workflow with this name already exists")
    shadowing: str | None = None
    other_scope = "global" if scope == "project" else "project"
    other_root = roots.get(other_scope)
    if other_root is not None and (other_root / f"{normalized}.dwf.ts").is_file():
        shadowing = "hides_global" if scope == "project" else "hidden_by_project"
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(target)
    return {
        "name": normalized,
        "scope": scope,
        "path": str(target),
        "overwritten": existed,
        "shadowing": shadowing,
        **meta.public(),
    }


def delete_saved_workflow(
    workspace: str | Path | None, name: str, *, scope: str,
) -> dict[str, Any]:
    normalized = normalize_saved_name(name)
    if scope not in {"project", "global"}:
        raise SavedWorkflowError("invalid_scope", "scope must be project or global")
    roots = workflow_roots(workspace)
    root = roots.get(scope)
    if root is None:
        raise SavedWorkflowError("invalid_scope", "a project scope needs a workspace")
    target = root / f"{normalized}.dwf.ts"
    if target.is_symlink():
        raise SavedWorkflowError("unsafe_target", "refusing to delete a symbolic link")
    if not target.is_file():
        raise SavedWorkflowError("not_found", f"no saved workflow named {normalized!r} in {scope}")
    target.unlink()
    return {"name": normalized, "scope": scope, "path": str(target), "deleted": True}