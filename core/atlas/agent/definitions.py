# Format mapping based on official OpenHands, Claude Code, OpenCode, Codex, and
# GitHub Copilot agent-file documentation; Atlas-specific parsing and built-ins.
# Sources: docs.openhands.dev/sdk/guides/agent-file-based,
# code.claude.com/docs/en/sub-agents, opencode.ai/v2/docs/agents,
# github.com/openai/codex/blob/main/codex-rs/config/src/config_toml.rs,
# docs.github.com/en/copilot/reference/custom-agents-configuration.
"""Agent type definitions and import adapters for supported agent-file formats."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import yaml


BUILTINS: dict[str, dict[str, Any]] = {
    "explore": {"description": "快速调查代码或资料，回结论和证据位置", "tools": ["local_file", "git_*", "mcp__git__*"], "model": "fast", "role": "leaf", "permission_mode": "read_only"},
    "researcher": {"description": "网上调研，回带出处的结论", "tools": ["web_search", "web_fetch"], "model": "inherit", "role": "leaf", "permission_mode": "read_only"},
    "plan": {"description": "给实施方案，不动手", "tools": ["local_file", "git_*", "mcp__git__*"], "model": "inherit", "role": "leaf", "permission_mode": "read_only"},
    "oracle": {"description": "深度分析难 bug、架构取舍和方案", "tools": ["local_file", "git_*", "mcp__git__*"], "model": "strong", "role": "leaf", "permission_mode": "read_only"},
    "verifier": {"description": "对照成功标准验收并说明原因", "tools": ["local_file", "git_*", "mcp__git__*", "run_checks", "local_process"], "model": "inherit", "role": "leaf", "permission_mode": "ask_writes"},
    "general": {"description": "通用子 Agent", "tools": None, "model": "inherit", "role": "leaf"},
}

_NAME = re.compile(r"^[a-z0-9-]+(?::[a-z0-9-]+)?$")
_KNOWN = {"name", "description", "tools", "model", "role", "permission_mode", "skills", "mcp", "max_turns", "output_schema", "mode", "prompt", "developer_instructions", "sandbox_mode", "approval_policy", "nickname_candidates", "memory", "color"}
_MEMORY_SCOPES = {"user", "project", "local", "none"}
_MEMORY_TOOLS = ("agent_memory_read", "agent_memory_write")
_MCP_CONFIG_FIELDS = {"name", "command", "args", "env", "url", "headers", "transport", "cwd", "timeout"}


def memory_namespace(agent_name: str, scope: str, *, workspace: str | Path | None = None) -> str | None:
    """Return the Atlas memory-library id for one named agent/scope pair.

    The memory library hashes this id into its existing per-agent page, so no
    separate storage format or path convention is introduced here.
    """
    clean_scope = str(scope or "none").strip().lower()
    if clean_scope not in _MEMORY_SCOPES:
        raise ValueError(f"memory must be one of {', '.join(sorted(_MEMORY_SCOPES))}")
    if clean_scope == "none":
        return None
    name = str(agent_name or "").strip().lower()
    if not name:
        raise ValueError("agent name is required for a memory namespace")
    if clean_scope == "user":
        return f"subagent:{name}:user"
    if clean_scope == "project":
        return f"subagent:{name}:project"
    root = str(Path(workspace).expanduser().resolve()) if workspace else "default"
    return f"subagent:{name}:local:{root}"


def memory_summary(library: Any, agent_name: str, scope: str, *, workspace: str | Path | None = None,
                   limit: int = 8) -> str:
    """Read a compact, agent-private memory summary from Atlas's memory library."""
    namespace = memory_namespace(agent_name, scope, workspace=workspace)
    if namespace is None or library is None:
        return ""
    result = library.agent_memory_read(namespace, "", max(1, min(20, int(limit))))
    rows = result.get("agent_scope", []) if isinstance(result, dict) else []
    return "\n".join(str(row) for row in rows if str(row).strip())


def _validated_mcp(raw: Any, warnings: list[str]) -> list[Any]:
    if raw is None:
        return []
    values = raw if isinstance(raw, list) else [raw]
    result: list[Any] = []
    for index, value in enumerate(values):
        label = f"mcp[{index}]"
        if isinstance(value, str) and value.strip():
            result.append(value.strip())
            continue
        if not isinstance(value, dict):
            warnings.append(f"{label} must be a non-empty server reference or config object")
            continue
        unknown = sorted(set(value) - _MCP_CONFIG_FIELDS)
        if unknown:
            warnings.append(f"{label} has unsupported field(s): {', '.join(unknown)}")
        if not isinstance(value.get("name"), str) or not value["name"].strip():
            warnings.append(f"{label}.name is required")
        if "command" in value and not isinstance(value["command"], str):
            warnings.append(f"{label}.command must be a string")
        if "args" in value and (not isinstance(value["args"], list) or not all(isinstance(x, str) for x in value["args"])):
            warnings.append(f"{label}.args must be a list of strings")
        if "env" in value and (not isinstance(value["env"], dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value["env"].items())):
            warnings.append(f"{label}.env must be a string-to-string mapping")
        if "headers" in value and (not isinstance(value["headers"], dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value["headers"].items())):
            warnings.append(f"{label}.headers must be a string-to-string mapping")
        if "url" in value and not isinstance(value["url"], str):
            warnings.append(f"{label}.url must be a string")
        if not unknown and isinstance(value.get("name"), str) and value["name"].strip():
            result.append(dict(value))
    return result


def _markdown(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError("missing YAML frontmatter")
    _, front, body = raw.split("---", 2)
    data = yaml.safe_load(front) or {}
    if not isinstance(data, dict):
        raise ValueError("frontmatter must be a mapping")
    data["prompt"] = body.strip()
    return data


def _normalize(name: str, raw: dict[str, Any], source: str, path: Path | None,
               trusted: bool, workspace: Path | None = None) -> dict[str, Any]:
    warnings = [f"unknown field: {key}" for key in raw if key not in _KNOWN]
    candidate = str(raw.get("name") or name)
    description = str(raw.get("description") or "").strip()
    if not _NAME.fullmatch(candidate):
        warnings.append("invalid name; skipped")
    if not description:
        warnings.append("missing description; skipped")
    tools = raw.get("tools")
    if isinstance(tools, str):
        tools = [item.strip() for item in tools.split(",") if item.strip()]
    if isinstance(tools, dict):
        tools = [key for key, enabled in tools.items() if enabled is True]
    if tools is not None and not isinstance(tools, list):
        warnings.append("tools must be a list, comma-separated string, or boolean map")
        tools = None
    memory = raw.get("memory", "none")
    if not isinstance(memory, str) or memory.strip().lower() not in _MEMORY_SCOPES:
        warnings.append("invalid memory; expected user, project, local, or none")
        memory = "none"
    else:
        memory = memory.strip().lower()
    if memory != "none" and tools is not None:
        tools = list(dict.fromkeys([*tools, *_MEMORY_TOOLS]))
    color = raw.get("color")
    if color is not None and (not isinstance(color, str) or not color.strip()):
        warnings.append("color must be a non-empty string; ignored")
        color = None
    elif isinstance(color, str):
        color = color.strip()
    mcp = _validated_mcp(raw.get("mcp", []), warnings)
    role = raw.get("role", "leaf")
    if role not in {"leaf", "orchestrator"}:
        warnings.append("invalid role; using leaf")
        role = "leaf"
    model = raw.get("model", "inherit")
    if model not in {"inherit", "fast", "strong"} and not isinstance(model, str):
        warnings.append("invalid model; using inherit")
        model = "inherit"
    permission_mode = raw.get("permission_mode")
    if permission_mode is not None:
        from atlas.permission_modes import is_valid_permission_mode, normalize_permission_mode

        if not is_valid_permission_mode(permission_mode):
            warnings.append("invalid permission_mode; ignored")
            permission_mode = None
        else:
            permission_mode = normalize_permission_mode(permission_mode)
    prompt = str(raw.get("prompt", raw.get("developer_instructions", "")))
    return {"name": candidate, "description": description, "tools": tools,
            "model": model, "role": role,
            "permission_mode": permission_mode,
            "skills": raw.get("skills", []), "mcp": mcp,
            "memory": memory,
            "memory_namespace": memory_namespace(candidate, memory, workspace=workspace),
            "color": color,
            "max_turns": raw.get("max_turns"), "output_schema": raw.get("output_schema"),
            "prompt": prompt, "source": source,
            "path": str(path) if path else None, "trusted": trusted,
            "warnings": warnings}


def list_agent_types(data_root: Path, workspace: Path | None = None,
                     workspace_trusted: bool = False,
                     plugin_agent_dirs: tuple[Path, ...] | list[Path] = ()) -> list[dict[str, Any]]:
    """Load built-ins then user/workspace imports; later definitions replace earlier."""
    entries = {name: _normalize(name, {"name": name, **value}, "builtin", None, True)
               for name, value in BUILTINS.items()}
    paths: list[tuple[Path, str, str]] = []
    paths.extend((p, "codex", "toml") for p in sorted((Path.home() / ".codex/agents").glob("*.toml")))
    paths.extend((p, "copilot", "markdown") for p in sorted((Path.home() / ".copilot/agents").glob("*.agent.md")))
    paths.extend((p, "user", "markdown") for p in sorted((data_root / "agents").glob("*.md")))
    if workspace:
        paths.extend((p, "claude", "markdown") for p in sorted((workspace / ".claude/agents").glob("*.md")))
        paths.extend((p, "opencode", "markdown") for parent in (".opencode/agent", ".opencode/agents") for p in sorted((workspace / parent).glob("*.md")))
        paths.extend((p, "copilot", "markdown") for p in sorted((workspace / ".github/agents").glob("*.agent.md")))
        paths.extend((p, "codex", "toml") for p in sorted((workspace / ".codex/agents").glob("*.toml")))
        paths.extend((p, "workspace", "markdown") for p in sorted((workspace / ".atlas/agents").glob("*.md")))
    for agents_dir in plugin_agent_dirs:
        plugin_name = Path(agents_dir).parent.name.lower()
        paths.extend((p, f"plugin:{plugin_name}", "markdown")
                     for p in sorted(Path(agents_dir).glob("*.md")))
    for path, source, kind in paths:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8")) if kind == "toml" else _markdown(path)
            if source == "opencode" and raw.get("mode") == "primary":
                continue
            name = str(raw.get("name") or path.name.split(".")[0]).lower()
            if source.startswith("plugin:"):
                # Namespace plugin agents by their plugin in the returned name
                # too, not just the entries key.
                name = f"{source.split(':', 1)[1]}:{name}"
                raw = {**raw, "name": name}
            in_workspace = bool(workspace and path.resolve().is_relative_to(workspace.resolve()))
            normalized = _normalize(
                name, raw, source, path, not in_workspace or workspace_trusted,
                workspace=workspace,
            )
            if "skipped" not in " ".join(normalized["warnings"]):
                entries[name] = normalized
        except (OSError, ValueError, yaml.YAMLError) as exc:
            name = path.stem.lower()
            entries[name] = _normalize(name, {"description": f"读取失败: {exc}"}, source, path, False)
            entries[name]["warnings"].append("definition could not be parsed")
    return list(entries.values())
