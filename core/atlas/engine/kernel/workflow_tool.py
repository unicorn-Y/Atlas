# SPDX-License-Identifier: Apache-2.0
"""AtlasKernel tool adapter for the standalone DAG workflow engine."""

from __future__ import annotations

import asyncio
import copy
import glob as glob_module
import hashlib
import inspect
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from atlas.engine.tool_permissions import tool_allowed
from atlas.engine.kernel.model_call import complete_stream
from atlas.engine.kernel.subagents import KernelWorkflowSubagentRunner
from atlas.workflow import (
    WorkflowGraph,
    WorkflowJournal,
    WorkflowNode,
    WorkflowObserver,
    WorkflowPhase,
    WorkflowResult,
    plan_workflow,
    pause_workflow,
    resume_workflow,
    run_workflow,
)
from atlas.workflow import ts_compiler, ts_facade
from atlas.workflow.graph import node_idempotency_key, validate_graph
from atlas.workflow.script import MAX_STEPS, ScriptError, parse_script


WORKFLOW_TOOL_SPEC: dict[str, Any] = {
    "name": "workflow",
    "description": (
        "Plan a larger task as a dependency graph and execute its ready tasks in parallel. "
        "Each node runs as an isolated Atlas subagent in the current workspace. Use goal for a "
        "new workflow, resume_workflow_id to continue a previously paused workflow, or script "
        "to supply the orchestration yourself with agent(...), parallel([...]), pipeline([...]) "
        "and after(deps, expr)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "The complete task to decompose and execute."},
            "resume_workflow_id": {
                "type": "string",
                "description": "Resume a previously paused workflow by its workflow_id.",
            },
            "scriptHash": {
                "type": "string",
                "description": "Required saved-script hash when resuming a script-authored workflow.",
            },
            "script": {
                "type": "string",
                "description": (
                    "Orchestration script, used instead of letting the planner invent the DAG. "
                    "One statement per line: `a = agent(\"goal\")`, "
                    "`b = parallel([agent(\"x\"), agent(\"y\")])`, "
                    "`c = pipeline([agent(\"x\"), agent(\"y\")])`, "
                    "`d = after(a, agent(\"z\"))`. Only these four call forms are accepted."
                ),
            },
        },
        "additionalProperties": False,
    },
}


#: ZCode's model-facing entry point for a dynamic workflow. The default language
#: is still Atlas's restricted DSL, and the description keeps saying so; a
#: TypeScript script is now accepted explicitly (or auto-detected) and runs
#: through the real compiler plus the controlled Node runtime.
CREATE_WORKFLOW_TOOL_SPEC: dict[str, Any] = {
    "name": "CreateWorkflow",
    "description": (
        "Create and run a dynamic workflow: an orchestration script whose subagent tasks "
        "execute in the current workspace. Atlas's default script language is its restricted "
        "script DSL, not TypeScript; the DSL accepts "
        "`a = agent(\"goal\")`, `b = parallel([agent(\"x\"), agent(\"y\")])`, "
        "`c = pipeline([agent(\"x\"), agent(\"y\")])`, `d = after(a, agent(\"z\"))`, plus "
        "`phase(\"name\")` and `log(\"message\")`. For a ZCode-style TypeScript workflow, pass "
        "`script_language: \"typescript\"` (or `script_path` to a `.ts` file, or write ordinary "
        "TypeScript with `const`/`await`/`interface` and Atlas detects it): the script is "
        "typechecked against the Atlas facade (`agent(name, opts)`, `.ask<T>(prompt)`, "
        "`files.glob/read/write`, `git.*`, `world.run`, `report`, `artifact`, `phase`, `log`) "
        "and executed in a controlled Node runtime where each ask becomes a journaled subagent "
        "task. Use `script` for an inline script, `goal` to let the planner decompose a task, "
        "`name` as the run label (it doubles as the goal when `goal` is omitted), or "
        "`resume_workflow_id` to continue a paused workflow (TypeScript runs replay their "
        "journal). This tool shares the existing `workflow` executor."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {
                "type": "string",
                "description": (
                    "The complete task to decompose and execute. Optional when `name` supplies "
                    "the label or `script` already defines every step."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "Short run label in the user's language. Atlas uses it as the workflow goal "
                    "when `goal` is omitted; it never overrides an explicit goal."
                ),
            },
            "script": {
                "type": "string",
                "description": (
                    "The orchestration script. Atlas DSL by default: one statement per line, "
                    "`a = agent(\"goal\")`, `b = parallel([agent(\"x\"), agent(\"y\")])`, "
                    "`c = pipeline([agent(\"x\"), agent(\"y\")])`, "
                    "`d = after(a, agent(\"z\"))`, `phase(\"Analysis\")`, `log(\"starting\")`. "
                    "With `script_language: \"typescript\"` this is a TypeScript workflow "
                    "script written against the facade."
                ),
            },
            "script_language": {
                "type": "string",
                "enum": ["dsl", "typescript"],
                "description": (
                    "Script language. Omit to use the DSL, or to let a `.ts` script_path / "
                    "TypeScript syntax select the TypeScript compiler."
                ),
            },
            "script_path": {
                "type": "string",
                "description": (
                    "A file inside the active workspace holding the script, read whole. A "
                    "`.ts`/`.mts`/`.cts`/`.tsx` path selects TypeScript. Use this OR `script`."
                ),
            },
            "saved": {
                "type": "object",
                "description": (
                    "Run a saved .dwf.ts definition by name instead of inline script. "
                    "scope disambiguates project vs global; args fills its declared arguments."
                ),
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 64},
                    "scope": {"type": "string", "enum": ["project", "global"]},
                    "args": {"type": "object"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            "args": {
                "type": "object",
                "description": "Arguments for a saved workflow or a path script that declares them.",
            },
            "max_concurrency": {"type": "integer", "minimum": 1},
            "subagent_model": {"type": "string"},
            "resume_workflow_id": {
                "type": "string",
                "description": (
                    "Resume a previously paused workflow by its workflow_id. A TypeScript run "
                    "replays its journal: committed asks and world reads are adopted instead of "
                    "executed again."
                ),
            },
        },
        "additionalProperties": False,
    },
}


#: ZCode-compatible named workflow tools. ``CreateWorkflow`` can run a saved
#: definition by name; ``AmendWorkflow`` starts a new run from an existing one;
#: save/list manage the ``.dwf.ts`` directory scan.
LIST_SAVED_WORKFLOWS_TOOL_SPEC: dict[str, Any] = {
    "name": "ListSavedWorkflows",
    "description": (
        "List reusable dynamic workflow definitions (<name>.dwf.ts) visible from the "
        "current workspace, project scope first then the machine-wide scope. Returns "
        "name, description, whenToUse, argument declarations and scope; never returns "
        "script bodies. Check here before writing a workflow from scratch."
    ),
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}

SAVE_WORKFLOW_TOOL_SPEC: dict[str, Any] = {
    "name": "SaveWorkflow",
    "description": (
        "Save a reusable dynamic workflow as <name>.dwf.ts in the project or global "
        "scope. Never call this unsolicited: suggest saving when a workflow looks "
        "reusable and wait for the user. The script is the TypeScript body only; the "
        "metadata block is generated from description/whenToUse/args. The file is "
        "typechecked before it is written."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 64},
            "description": {"type": "string", "minLength": 1, "maxLength": 2000},
            "whenToUse": {"type": "string", "maxLength": 2000},
            "scope": {"type": "string", "enum": ["project", "global"]},
            "script": {"type": "string", "description": "TypeScript body, no metadata block."},
            "script_path": {"type": "string", "description": "File inside the workspace holding the body."},
            "args": {"type": "object", "description": "Argument declarations keyed by name."},
            "run_id": {"type": "string", "description": "Provenance: run this definition came from."},
        },
        "required": ["name", "description", "scope"],
        "additionalProperties": False,
    },
}

AMEND_WORKFLOW_TOOL_SPEC: dict[str, Any] = {
    "name": "AmendWorkflow",
    "description": (
        "Start a new dynamic workflow run from an existing run's script, optionally "
        "with a revised script and a different concurrency bound. The predecessor is "
        "stopped if it is still live; the new run records it as its predecessor. Use "
        "this instead of CreateWorkflow when revising an existing run."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "minLength": 1},
            "name": {"type": "string", "maxLength": 160},
            "script": {"type": "string", "description": "Revised TypeScript body; omit to keep the predecessor script."},
            "script_path": {"type": "string"},
            "max_concurrency": {"type": "integer", "minimum": 1},
            "subagent_model": {"type": "string"},
        },
        "required": ["run_id"],
        "additionalProperties": False,
    },
}

#: Bound on one EvalWorkflowSnippet source. Parsing a script is cheap, but the
#: tool is model-facing, so a runaway payload must not reach the AST parser.
EVAL_WORKFLOW_SNIPPET_MAX_BYTES = 64 * 1024

#: Wall-clock bounds for one snippet validation (parse only; no subagents).
EVAL_WORKFLOW_SNIPPET_MIN_TIMEOUT_MS = 50
EVAL_WORKFLOW_SNIPPET_DEFAULT_TIMEOUT_MS = 5_000
EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS = 30_000


EVAL_WORKFLOW_SNIPPET_TOOL_SPEC: dict[str, Any] = {
    "name": "EvalWorkflowSnippet",
    "description": (
        "Validate a workflow script snippet without running it. Atlas's DSL snippets return "
        "their compiled nodes, dependency edges and named errors. A TypeScript snippet (a "
        "`.ts` path, `script_language: \"typescript\"`, or ordinary TypeScript syntax) is "
        "typechecked against the Atlas facade and analyzed for facade sites and synthesized "
        "ask schemas. It never creates subagents, never writes a workflow journal, and never "
        "executes a step. Pass `code` inline or `path` to a file inside the active workspace, "
        "never both."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "minLength": 1,
                "maxLength": EVAL_WORKFLOW_SNIPPET_MAX_BYTES,
                "description": "The snippet, inline. This OR `path`, never both.",
            },
            "path": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "A file inside the active workspace holding the snippet, read whole. "
                    "A `.ts` extension selects TypeScript. This OR `code`, never both."
                ),
            },
            "script_language": {
                "type": "string",
                "enum": ["dsl", "typescript"],
                "description": (
                    "Script language. Omit to infer it from a `.ts` path or TypeScript syntax."
                ),
            },
            "timeoutMs": {
                "type": "integer",
                "minimum": EVAL_WORKFLOW_SNIPPET_MIN_TIMEOUT_MS,
                "maximum": EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS,
                "description": (
                    "Wall clock for validation, in ms. Default "
                    f"{EVAL_WORKFLOW_SNIPPET_DEFAULT_TIMEOUT_MS}, at most "
                    f"{EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS}."
                ),
            },
        },
        "additionalProperties": False,
    },
}


def normalize_create_workflow_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Map ZCode's ``CreateWorkflow`` arguments onto ``execute_workflow_tool``.

    ZCode calls its label ``name``; Atlas' executor keys off ``goal``. The label
    doubles as the goal when no goal arrives, so a ZCode-shaped inline-script
    call (``name`` + ``script``) still runs instead of failing the
    exactly-one-of-goal-or-resume check.

    ``script_language`` and ``script_path`` are passed through only when they
    are present, so the original DSL-shaped calls normalize byte-identically.
    """
    if not isinstance(arguments, Mapping):
        raise ValueError("CreateWorkflow arguments must be an object")
    normalized: dict[str, Any] = {}
    goal = str(arguments.get("goal") or "").strip()
    name = str(arguments.get("name") or "").strip()
    resume_id = str(arguments.get("resume_workflow_id") or "").strip()
    script = str(arguments.get("script") or "").strip()
    if script:
        normalized["script"] = script
    script_path = str(arguments.get("script_path") or "").strip()
    if script_path:
        normalized["script_path"] = script_path
    language = str(arguments.get("script_language") or "").strip().lower()
    if language:
        normalized["script_language"] = _normalize_script_language(language)
    if not goal:
        goal = name
    if goal:
        normalized["goal"] = goal
    if resume_id:
        normalized["resume_workflow_id"] = resume_id
    script_hash = str(arguments.get("scriptHash") or "").strip()
    if script_hash:
        # Not part of the ZCode surface; accepted because a resumed
        # script-authored workflow still needs its saved-script fingerprint.
        normalized["scriptHash"] = script_hash
    saved = arguments.get("saved")
    if isinstance(saved, Mapping):
        normalized["saved"] = {
            key: saved[key]
            for key in ("name", "scope", "args", "path")
            if key in saved
        }
    args = arguments.get("args")
    if isinstance(args, Mapping):
        normalized["args"] = dict(args)
    for key in ("max_concurrency", "subagent_model"):
        value = arguments.get(key)
        if value is not None:
            normalized[key] = value
    return normalized


def _normalize_script_language(value: str) -> str:
    language = str(value or "").strip().lower()
    if language in {"typescript", "ts"}:
        return "typescript"
    if language in {"dsl", "script", "atlas"}:
        return "dsl"
    raise ValueError(
        "script_language must be 'dsl' or 'typescript'"
    )


def _resolve_script_language(
    explicit: str | None,
    script_path: str,
    source: str,
) -> str:
    """Explicit language wins; then a ``.ts`` file; then inline TypeScript syntax."""
    if explicit:
        return _normalize_script_language(explicit)
    from_path = ts_facade.script_language_from_path(script_path) if script_path else None
    if from_path:
        return from_path
    return "typescript" if ts_compiler.looks_like_typescript(source) else "dsl"


def _workflow_is_typescript(graph: WorkflowGraph) -> bool:
    args = graph.args if isinstance(graph.args, dict) else {}
    language = str(args.get("scriptLanguage") or args.get("script_language") or "").lower()
    return graph.kind in {"typescript", "ts"} or language == "typescript"


def _workflow_tool_allowed(tool_name: str, allow: Any, deny: Any) -> bool:
    """Apply the allow/deny predicate to a shared workflow capability.

    ``workflow`` and ``CreateWorkflow`` are the same executor. An allow-list
    naming either one permits the capability, but a deny entry for either one
    blocks both (subagents deny ``workflow`` to prevent nesting, and that must
    also cover the alias).
    """
    deny = tuple(deny or ())
    if not tool_allowed(tool_name, None, deny):
        return False
    if tool_name != "workflow" and not tool_allowed("workflow", None, deny):
        return False
    if allow is None:
        return True
    return tool_allowed(tool_name, allow, ()) or tool_allowed("workflow", allow, ())


_TS_WORLD_REQUEST_TYPES = {
    "files.glob",
    "files.read",
    "files.write",
    "git.status",
    "git.diff",
    "git.changedFiles",
    "git.log",
    "world.run",
}
_TS_ARTIFACT_REQUEST_TYPES = {"artifact.file", "artifact.markdown"}
_TS_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_TS_MAX_FILE_READ_BYTES = 1024 * 1024
_TS_MAX_FILE_WRITE_BYTES = 1024 * 1024
_TS_MAX_FILE_ARTIFACT_BYTES = 20 * 1024 * 1024
_TS_MAX_MARKDOWN_ARTIFACT_BYTES = 256 * 1024
_TS_MAX_GIT_OUTPUT_BYTES = 512 * 1024
_TS_MAX_WORLD_OUTPUT_BYTES = 16 * 1024 * 1024
_TS_MAX_REPORT_ITEMS = 65_536
_TS_MAX_REPORT_ITEM_BYTES = 1024 * 1024
_TS_MAX_ARTIFACTS = 32
_TS_MAX_ARTIFACT_VERSIONS = 16
_TS_MAX_WORLD_TIMEOUT_MS = 10 * 60 * 1000

_TS_TOOLCHAIN_ERROR_CODES = {"node_unavailable", "typescript_api_unavailable"}


def _ts_rejection(
    message: str,
    *,
    diagnostics: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    sites: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A compile/analysis rejection in the shape existing callers already read."""
    return {
        "content": f"workflow script rejected: {message}" if message else "workflow script rejected",
        "is_error": True,
        "outcome": "failed",
        "status": "failed",
        "language": "typescript",
        "diagnostics": list(diagnostics or []),
        "errors": list(errors or []),
        "sites": list(sites or []),
        "nodes": [],
    }


def _ts_toolchain_rejection(exc: Exception) -> dict[str, Any]:
    return {
        "content": f"TypeScript workflow unavailable: {exc}",
        "is_error": True,
        "outcome": "failed",
        "status": "failed",
        "language": "typescript",
        "diagnostics": [],
        "errors": [{"code": getattr(exc, "code", "node_unavailable"), "message": str(exc)}],
        "sites": [],
        "nodes": [],
    }


def _ts_within(root: Path, candidate: Path) -> bool:
    try:
        common = os.path.commonpath([str(root), str(candidate)])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(str(root))


def _ts_resolve_workspace_path(root: Path, raw: Any, *, what: str = "path") -> Path:
    value = str(raw or "").strip()
    if not value:
        raise ts_facade.TsHostError("invalid_path", f"{what} must be a non-empty string")
    candidate = Path(value).expanduser()
    resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not _ts_within(root, resolved):
        raise ts_facade.TsHostError(
            "path_outside_workspace", f"{what} must stay inside the active workspace: {value}"
        )
    return resolved


def _ts_options(message: Mapping[str, Any]) -> dict[str, Any]:
    options = message.get("options")
    return dict(options) if isinstance(options, dict) else {}


def _ts_int_option(options: Mapping[str, Any], key: str, default: int, minimum: int, maximum: int) -> int:
    raw = options.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ts_facade.TsHostError("invalid_option", f"{key} must be a number")
    return max(minimum, min(int(raw), maximum))


def _ts_files_glob(root: Path, message: Mapping[str, Any]) -> list[str]:
    pattern = str(message.get("pattern") or "").strip()
    if not pattern:
        raise ts_facade.TsHostError("invalid_glob", "files.glob requires a pattern")
    if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise ts_facade.TsHostError(
            "path_outside_workspace", "files.glob patterns must stay inside the workspace"
        )
    limit = _ts_int_option(_ts_options(message), "maxResults", 2000, 1, 2000)
    matches = glob_module.glob(str(root / pattern), recursive=True)
    found: list[str] = []
    for match in matches:
        candidate = Path(match)
        if not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not _ts_within(root, resolved):
            continue
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            continue
        found.append(relative.as_posix())
    return sorted(dict.fromkeys(found))[:limit]


def _ts_files_read(root: Path, message: Mapping[str, Any]) -> str:
    path = _ts_resolve_workspace_path(root, message.get("path"), what="files.read path")
    if not path.is_file():
        raise ts_facade.TsHostError("file_not_found", f"files.read path does not exist: {message.get('path')}")
    limit = _ts_int_option(
        _ts_options(message), "maxBytes", _TS_MAX_FILE_READ_BYTES, 1, _TS_MAX_FILE_READ_BYTES
    )
    size = path.stat().st_size
    if size > limit:
        raise ts_facade.TsHostError(
            "file_too_large", f"files.read file is {size} bytes, over the {limit}-byte limit"
        )
    return path.read_bytes().decode("utf-8", "replace")


def _ts_files_write(root: Path, message: Mapping[str, Any]) -> dict[str, Any]:
    path = _ts_resolve_workspace_path(root, message.get("path"), what="files.write path")
    content = message.get("content")
    if not isinstance(content, str):
        raise ts_facade.TsHostError("invalid_value", "files.write content must be a string")
    data = content.encode("utf-8")
    if len(data) > _TS_MAX_FILE_WRITE_BYTES:
        raise ts_facade.TsHostError(
            "file_too_large",
            f"files.write content is {len(data)} bytes, over the {_TS_MAX_FILE_WRITE_BYTES}-byte limit",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        relative = str(path)
    return {"path": relative, "bytes": len(data)}


async def _ts_run_git(root: Path, args: list[str]) -> str:
    try:
        outcome = await ts_facade.run_capped_process(
            ["git", *args],
            cwd=root,
            env=dict(os.environ),
            timeout_s=30.0,
            max_output_bytes=_TS_MAX_GIT_OUTPUT_BYTES,
        )
    except FileNotFoundError as exc:
        raise ts_facade.TsHostError("git_unavailable", "git is not available on this machine") from exc
    if outcome.timed_out:
        raise ts_facade.TsHostError("git_timeout", "git command timed out")
    if outcome.overflow:
        raise ts_facade.TsHostError(
            "output_limit_exceeded",
            f"git command produced over {_TS_MAX_GIT_OUTPUT_BYTES} bytes",
        )
    if outcome.returncode not in (0, None):
        stderr = outcome.stderr.decode("utf-8", "replace").strip()
        raise ts_facade.TsHostError(
            "git_failed", f"git exited {outcome.returncode}: {stderr[:500]}"
        )
    return outcome.stdout.decode("utf-8", "replace")


def _ts_parse_git_status(text: str) -> dict[str, Any]:
    branch: str | None = None
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            head = line[3:].strip()
            branch = head.split("...")[0].strip() or None
            continue
        if len(line) < 3:
            continue
        index_status, worktree_status = line[0], line[1]
        path = line[3:].strip()
        if line.startswith("??"):
            untracked.append(path)
            continue
        if index_status not in {" ", "?", "!"}:
            staged.append(path)
        if worktree_status not in {" ", "?", "!"}:
            unstaged.append(path)
    return {
        "branch": branch,
        "clean": not staged and not unstaged and not untracked,
        "staged": sorted(dict.fromkeys(staged)),
        "unstaged": sorted(dict.fromkeys(unstaged)),
        "untracked": sorted(dict.fromkeys(untracked)),
    }


async def _ts_execute_world(message: Mapping[str, Any], workspace: Path) -> Any:
    """Answer one world-read/write request without exposing a filesystem handle."""
    kind = str(message.get("type") or "")
    if kind == "files.glob":
        return await asyncio.to_thread(_ts_files_glob, workspace, message)
    if kind == "files.read":
        return await asyncio.to_thread(_ts_files_read, workspace, message)
    if kind == "files.write":
        return await asyncio.to_thread(_ts_files_write, workspace, message)
    if kind == "git.status":
        return _ts_parse_git_status(await _ts_run_git(workspace, ["status", "--porcelain=v1", "-b"]))
    if kind == "git.diff":
        args = ["diff"]
        base = str(message.get("base") or "").strip()
        if base:
            args.append(base)
        path = str(message.get("path") or "").strip()
        if path:
            resolved = _ts_resolve_workspace_path(workspace, path, what="git.diff path")
            try:
                relative = resolved.relative_to(workspace).as_posix()
            except ValueError:
                relative = path
            args.extend(["--", relative])
        return await _ts_run_git(workspace, args)
    if kind == "git.changedFiles":
        base = str(message.get("base") or "").strip()
        diff_args = ["diff", "--name-only"]
        if base:
            diff_args.append(base)
        tracked = [line for line in (await _ts_run_git(workspace, diff_args)).splitlines() if line.strip()]
        untracked = [
            line
            for line in (
                await _ts_run_git(workspace, ["ls-files", "--others", "--exclude-standard"])
            ).splitlines()
            if line.strip()
        ]
        return sorted(dict.fromkeys([*tracked, *untracked]))
    if kind == "git.log":
        raw_count = message.get("count")
        try:
            count = 20 if raw_count is None else max(1, min(int(raw_count), 100))
        except (TypeError, ValueError) as exc:
            raise ts_facade.TsHostError("invalid_option", "git.log count must be a number") from exc
        text = await _ts_run_git(
            workspace,
            ["log", f"-n{count}", "--pretty=format:%H%x1f%s%x1f%an%x1f%aI"],
        )
        commits = []
        for line in text.splitlines():
            parts = line.split("\x1f")
            if len(parts) < 4:
                continue
            commits.append(
                {"hash": parts[0], "subject": parts[1], "author": parts[2], "date": parts[3]}
            )
        return commits
    if kind == "world.run":
        return await _ts_world_run(workspace, message)
    raise ts_facade.TsHostError("unknown_request", f"unknown world request: {kind}")


async def _ts_world_run(workspace: Path, message: Mapping[str, Any]) -> dict[str, Any]:
    command = str(message.get("command") or "").strip()
    if not command:
        raise ts_facade.TsHostError("invalid_command", "world.run requires a command")
    raw_args = message.get("args")
    args = [str(item) for item in raw_args] if isinstance(raw_args, list) else []
    options = _ts_options(message)
    timeout_ms = _ts_int_option(options, "timeoutMs", 300_000, 1_000, _TS_MAX_WORLD_TIMEOUT_MS)
    try:
        outcome = await ts_facade.run_capped_process(
            [command, *args],
            cwd=workspace,
            env=dict(os.environ),
            timeout_s=timeout_ms / 1000,
            max_output_bytes=_TS_MAX_WORLD_OUTPUT_BYTES,
        )
    except FileNotFoundError as exc:
        raise ts_facade.TsHostError(
            "spawn_failed", f"world.run could not start {command!r}: {exc}"
        ) from exc
    except PermissionError as exc:
        raise ts_facade.TsHostError(
            "spawn_failed", f"world.run was denied starting {command!r}: {exc}"
        ) from exc
    if outcome.timed_out:
        raise ts_facade.TsHostError(
            "world_run_timeout", f"world.run timed out after {timeout_ms} ms"
        )
    if outcome.overflow:
        raise ts_facade.TsHostError(
            "output_limit_exceeded",
            f"world.run produced over {_TS_MAX_WORLD_OUTPUT_BYTES} bytes",
        )
    return {
        "exitCode": int(outcome.returncode or 0),
        "stdout": outcome.stdout.decode("utf-8", "replace"),
        "stderr": outcome.stderr.decode("utf-8", "replace"),
    }


def _ts_json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _ts_decode_commit(commit: Mapping[str, Any]) -> Any:
    raw = commit.get("output")
    metadata = commit.get("metadata") if isinstance(commit.get("metadata"), dict) else {}
    if metadata.get("payload") == "json":
        if not isinstance(raw, str):
            return raw
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return "" if raw is None else str(raw)


def _ts_node_metadata(result: Any, *, payload: str, site: Mapping[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    raw = getattr(result, "metadata", None)
    if isinstance(raw, dict):
        for key in ("session_id", "changed_files", "changed_files_complete", "tokens"):
            if key in raw:
                metadata[key] = raw[key]
    metadata.update(
        {
            "payload": payload,
            "site_kind": str(site.get("kind") or ""),
            "site_id": str(site.get("id") or ""),
        }
    )
    return metadata


def _ts_ask_instructions(system: Any, schema: Mapping[str, Any] | None) -> str:
    parts = [
        "You are a subagent executing one task inside an Atlas dynamic workflow.",
        "Complete the task below and answer for the user.",
    ]
    persona = str(system or "").strip()
    if persona:
        parts.extend(["", "Persona:", persona])
    if schema is not None:
        encoded = json.dumps(dict(schema), ensure_ascii=False, indent=2)
        if len(encoded.encode("utf-8")) > ts_facade.MAX_ASK_SCHEMA_BYTES:
            raise ts_facade.TsHostError("schema_too_large", "ask schema exceeds the size limit")
        parts.extend(
            [
                "",
                "Return ONLY one JSON value that validates against this JSON Schema.",
                "Do not wrap it in prose or markdown fences. Extra properties are rejected.",
                encoded,
            ]
        )
    return "\n".join(parts)


async def _execute_typescript_workflow(
    *,
    agent: Any,
    runtime: Any,
    journal: WorkflowJournal,
    source: str,
    goal: str,
    workspace: str,
    workflow_id: str,
    resume: bool,
    conversation_id: str,
    exec_manager: Any,
    pause_event: Any,
    cancel_event: Any,
    emit_event: Callable[[dict[str, Any]], Any],
    run_timeout_s: float,
    compile_timeout_s: float,
    extra_args: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile, journal and execute one TypeScript workflow script."""
    saved_graph: WorkflowGraph | None = None
    if resume:
        try:
            saved_graph = await asyncio.to_thread(journal.load_graph, workflow_id)
        except KeyError:
            return _ts_rejection(f"unknown workflow id: {workflow_id}")
        if not _workflow_is_typescript(saved_graph):
            return _ts_rejection("the saved workflow is an Atlas DSL workflow, not TypeScript")
        saved_source = str(saved_graph.args.get("script") or "")
        if saved_source:
            source = saved_source
        if not source.strip():
            return _ts_rejection("the saved workflow has no script to resume")
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        saved_hash = str(saved_graph.args.get("scriptHash") or "")
        if saved_hash and saved_hash != source_hash:
            return _ts_rejection("workflow scriptHash does not match the saved workflow")
        goal = goal or saved_graph.goal
    if not source.strip():
        return _ts_rejection("no TypeScript script was supplied")
    if len(source.encode("utf-8")) > ts_facade.MAX_SCRIPT_BYTES:
        return _ts_rejection(
            f"script is {len(source.encode('utf-8'))} bytes, over the "
            f"{ts_facade.MAX_SCRIPT_BYTES}-byte limit"
        )

    project = ts_facade.TsProject(source)
    try:
        check = await project.typecheck(timeout_s=compile_timeout_s)
        if not check.ok:
            diagnostics = [item.to_dict() for item in check.diagnostics]
            message = "; ".join(item.render() for item in check.diagnostics[:8])
            return _ts_rejection(
                message or check.error or "TypeScript typecheck failed",
                diagnostics=diagnostics,
                errors=[{"code": check.error_code or "typecheck_failed", "message": check.error or ""}],
            )

        try:
            analysis = await asyncio.to_thread(
                ts_compiler.analyze_typescript,
                source,
                timeout_s=compile_timeout_s,
            )
        except ts_facade.TsUnavailable as exc:
            return _ts_toolchain_rejection(exc)
        if not analysis.ok:
            return _ts_rejection(
                analysis.rendered() or analysis.error or "TypeScript analysis failed",
                diagnostics=list(analysis.diagnostics),
                errors=list(analysis.errors),
                sites=list(analysis.sites),
            )
        if any(site.get("kind") == "ask" and site.get("typeText") and not site.get("schema")
               for site in analysis.sites):
            return _ts_rejection(
                "an ask<T> result type could not be turned into a JSON Schema",
                errors=[{"code": "unsupported_type", "message": "unsupported ask result type"}],
                sites=list(analysis.sites),
            )

        lowered = ts_facade.lower_source(source, analysis.sites)
        compiled = await project.emit(lowered, timeout_s=compile_timeout_s)
        if not compiled.ok:
            return _ts_rejection(
                compiled.error or "TypeScript compile failed",
                diagnostics=[item.to_dict() for item in compiled.diagnostics],
                errors=[{"code": compiled.error_code or "compile_failed", "message": compiled.error or ""}],
                sites=list(analysis.sites),
            )

        if saved_graph is None:
            graph = WorkflowGraph(
                goal=goal or "TypeScript workflow",
                workspace=workspace,
                workflow_id=workflow_id,
                nodes=[],
                kind="typescript",
                phases=[WorkflowPhase(title=title) for title in analysis.phases],
                args={
                    "script": source,
                    "scriptLanguage": "typescript",
                    "scriptHash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                    **dict(extra_args or {}),
                },
            )
        else:
            graph = saved_graph
            graph.args = {
                **graph.args,
                "script": source,
                "scriptLanguage": "typescript",
                "scriptHash": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                **dict(extra_args or {}),
            }
            for title in analysis.phases:
                if not any(phase.title == title for phase in graph.phases):
                    graph.phases.append(WorkflowPhase(title=title))
        try:
            validate_graph(graph)
        except ValueError as exc:
            return _ts_rejection(str(exc), sites=list(analysis.sites))
        try:
            current, prior_status, _pause_requested, created = await asyncio.to_thread(
                journal.ensure_graph, graph, resume=resume
            )
        except (KeyError, ValueError) as exc:
            return _ts_rejection(str(exc), sites=list(analysis.sites))
        graph = current
        if conversation_id:
            await asyncio.to_thread(
                journal.bind_context, workflow_id, conversation_id, kind="workflow"
            )

        observer = WorkflowObserver(journal, workflow_id, emit_event)
        if created and not resume:
            await observer.emit(
                graph,
                "workflow_started",
                message="TypeScript workflow started.",
                payload={
                    "language": "typescript",
                    "sites": len(analysis.sites),
                    "phases": analysis.phases,
                },
                status="running",
            )
        else:
            await observer.emit(
                graph,
                "workflow_resumed",
                message="TypeScript workflow resumed from its journal.",
                payload={
                    "language": "typescript",
                    "prior_status": prior_status,
                    "sites": len(analysis.sites),
                },
                status="running",
            )

        site_map = analysis.site_map()
        schemas = analysis.ask_schemas()
        runner = KernelWorkflowSubagentRunner(agent, runtime, workflow_id)
        counters: dict[str, int] = {}
        phase_state = {"title": None}
        reports: list[Any] = []
        phases: list[str] = [phase.title for phase in graph.phases]
        logs: list[str] = []
        artifacts: list[dict[str, Any]] = []
        versions: dict[str, int] = {}
        artifact_families: dict[str, str] = {}
        artifact_refs: dict[tuple[str, str], dict[str, Any]] = {}
        primary_id: dict[str, str | None] = {"value": None}
        prior_keys: set[tuple[Any, ...]] = set()
        prior_artifacts: dict[str, dict[str, Any]] = {}
        for event in await asyncio.to_thread(journal.events, workflow_id):
            kind = str(event.get("type") or "")
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if kind == "workflow_report":
                prior_keys.add(
                    ("report", payload.get("site_id"), _ts_json_text(payload.get("item")))
                )
            elif kind == "workflow_log":
                prior_keys.add(("log", payload.get("site_id"), str(payload.get("message") or "")))
            elif kind == "workflow_phase":
                prior_keys.add(("phase", str(payload.get("title") or "")))
            elif kind == "workflow_artifact":
                artifact_id = str(payload.get("id") or "")
                version = int(payload.get("version") or 0)
                if artifact_id:
                    versions[artifact_id] = max(versions.get(artifact_id, 0), version)
                    prior_artifacts[artifact_id] = dict(payload)
                    artifact_refs[(str(payload.get("site_id") or ""), artifact_id)] = {
                        "id": artifact_id,
                        "version": version,
                    }
                    family = str(payload.get("kind") or "")
                    if family:
                        artifact_families[artifact_id] = family
                    if payload.get("primary"):
                        primary_id["value"] = artifact_id

        cancel_scope: dict[str, Any] = {"cancelled": False, "kill": None}

        async def checkpoint() -> None:
            if cancel_scope["cancelled"] or (
                cancel_event is not None and cancel_event.is_set()
            ):
                raise ts_facade.TsStop("cancelled", "cancelled", "workflow stopped by user")
            try:
                pause_requested = await asyncio.to_thread(journal.pause_requested, workflow_id)
            except KeyError:
                pause_requested = False
            if pause_requested:
                raise ts_facade.TsStop("paused", "paused", "workflow paused")
            if pause_event is not None and not pause_event.is_set():
                await _wait_for_planner_resume(pause_event, cancel_event)

        def ensure_node(
            instance_id: str, site: Mapping[str, Any], phase: str | None
        ) -> WorkflowNode:
            node = next((item for item in graph.nodes if item.id == instance_id), None)
            if node is None:
                node = WorkflowNode(
                    id=instance_id,
                    goal=str(site.get("prompt") or site.get("label") or instance_id)[:500],
                    title=str(site.get("agentName") or site.get("name") or site.get("kind"))[:120],
                    phase=phase,
                    label=str(site.get("label") or ""),
                )
                node.idempotency_key = node_idempotency_key(workflow_id, instance_id)
                graph.nodes.append(node)
            if not node.idempotency_key:
                node.idempotency_key = node_idempotency_key(workflow_id, instance_id)
            return node

        def next_instance(site: Mapping[str, Any]) -> tuple[str, WorkflowNode]:
            site_id = str(site["id"])
            counters[site_id] = counters.get(site_id, 0) + 1
            instance_id = f"{site_id}@{counters[site_id]}"
            return instance_id, ensure_node(instance_id, site, phase_state["title"])

        def site_for(message: Mapping[str, Any], expected: set[str]) -> dict[str, Any]:
            site_id = str(message.get("siteId") or "")
            site = site_map.get(site_id)
            if site is None:
                raise ts_facade.TsHostError(
                    "unknown_site",
                    f"workflow request names an unknown facade site: {site_id or '<missing>'}",
                )
            kind = str(site.get("kind") or "")
            if kind not in expected:
                raise ts_facade.TsHostError(
                    "site_kind_mismatch",
                    f"site {site_id} is a {kind} site, not a {'/'.join(sorted(expected))} site",
                )
            return site

        async def handle_ask(message: Mapping[str, Any]) -> Any:
            await checkpoint()
            site = site_for(message, {"ask"})
            site_id = str(site["id"])
            instance_id, node = next_instance(site)
            commit = await asyncio.to_thread(journal.node_commit, workflow_id, instance_id)
            if commit is not None:
                node.status = "completed"
                node.error = None
                node.output = commit.get("output")
                metadata = commit.get("metadata") if isinstance(commit.get("metadata"), dict) else {}
                node.metadata = dict(metadata)
                await observer.emit(
                    graph,
                    "node_adopted",
                    node_id=instance_id,
                    message=f"Ask adopted from its journal: {site.get('label') or instance_id}",
                    payload={
                        "site_id": site_id,
                        "attempt": node.attempts,
                        "committed_at": commit.get("committed_at"),
                    },
                    status="running",
                )
                return _ts_decode_commit(commit)

            node.status = "active"
            node.attempts = max(0, node.attempts) + 1
            await observer.emit(
                graph,
                "node_started",
                node_id=instance_id,
                message=f"Ask started: {site.get('label') or instance_id}",
                payload={
                    "site_id": site_id,
                    "site_kind": "ask",
                    "attempt": node.attempts,
                    "phase": node.phase,
                    "agent": str(message.get("agent") or ""),
                },
                status="running",
            )
            schema = schemas.get(site_id)
            if site.get("typeText") and not schema:
                message_text = f"ask site {site_id} has no synthesized schema"
                node.status = "failed"
                node.error = message_text
                await observer.emit(
                    graph,
                    "node_failed",
                    node_id=instance_id,
                    message=message_text,
                    payload={"site_id": site_id, "code": "unsupported_type"},
                    status="running",
                )
                raise ts_facade.TsHostError("unsupported_type", message_text)

            prompt = str(message.get("prompt") or "")
            if len(prompt.encode("utf-8")) > ts_facade.MAX_ASK_PROMPT_BYTES:
                node.status = "failed"
                node.error = "ask prompt exceeds the size limit"
                await observer.emit(
                    graph,
                    "node_failed",
                    node_id=instance_id,
                    message=node.error,
                    payload={"site_id": site_id, "code": "prompt_too_large"},
                    status="running",
                )
                raise ts_facade.TsHostError("prompt_too_large", node.error)
            try:
                context = _ts_ask_instructions(message.get("system"), schema)
            except ts_facade.TsHostError as exc:
                node.status = "failed"
                node.error = str(exc)
                await observer.emit(
                    graph,
                    "node_failed",
                    node_id=instance_id,
                    message=node.error,
                    payload={"site_id": site_id, "code": exc.code},
                    status="running",
                )
                raise
            model = message.get("model")
            if not isinstance(model, str) or not model.strip():
                model = None
            else:
                model = model.strip()[:200]

            try:
                result = await runner.run(
                    goal=prompt,
                    context=context,
                    workspace=workspace,
                    model=model,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a failed ask is a named rejection
                detail = f"{type(exc).__name__}: {exc}"
                node.status = "failed"
                node.error = detail
                await observer.emit(
                    graph,
                    "node_failed",
                    node_id=instance_id,
                    message=detail,
                    payload={"site_id": site_id, "code": "subagent_failed"},
                    status="running",
                )
                raise ts_facade.TsHostError("subagent_failed", detail) from exc

            response = getattr(result, "response", "")
            if not isinstance(response, str):
                response = "" if response is None else str(response)
            if schema is not None:
                try:
                    value = ts_facade.validate_ask_result(schema, response)
                except ts_facade.TsHostError as exc:
                    node.status = "failed"
                    node.error = str(exc)
                    await observer.emit(
                        graph,
                        "node_failed",
                        node_id=instance_id,
                        message=str(exc),
                        payload={
                            "site_id": site_id,
                            "code": exc.code,
                            "details": exc.details,
                        },
                        status="running",
                    )
                    raise
                stored = _ts_json_text(value)
                payload_kind = "json"
            else:
                value = response
                stored = response
                payload_kind = "text"

            metadata = _ts_node_metadata(result, payload=payload_kind, site=site)
            node.status = "completed"
            node.error = None
            node.output = stored
            node.metadata = metadata
            commit = {
                "node_id": instance_id,
                "idempotency_key": node.idempotency_key,
                "attempt": node.attempts,
                "output": stored,
                "metadata": metadata,
            }
            await observer.emit(
                graph,
                "node_completed",
                node_id=instance_id,
                message=f"Ask completed: {site.get('label') or instance_id}",
                payload={
                    "site_id": site_id,
                    "model": getattr(result, "model", None),
                    "metadata": metadata,
                },
                status="running",
                node_commit=commit,
            )
            return value

        async def handle_world(message: Mapping[str, Any]) -> Any:
            await checkpoint()
            kind = str(message.get("type") or "")
            site = site_for(message, {"world-read", "world-write"})
            if str(site.get("name") or "") and str(site.get("name")) != kind:
                raise ts_facade.TsHostError(
                    "site_kind_mismatch",
                    f"site {site.get('id')} is {site.get('name')}, not {kind}",
                )
            instance_id, node = next_instance(site)
            commit = await asyncio.to_thread(journal.node_commit, workflow_id, instance_id)
            if commit is not None:
                node.status = "completed"
                node.error = None
                node.output = commit.get("output")
                metadata = commit.get("metadata") if isinstance(commit.get("metadata"), dict) else {}
                node.metadata = dict(metadata)
                await observer.emit(
                    graph,
                    "node_adopted",
                    node_id=instance_id,
                    message=f"World read adopted from its journal: {site.get('name')}",
                    payload={"site_id": site.get("id"), "kind": kind},
                    status="running",
                )
                return _ts_decode_commit(commit)

            node.status = "active"
            node.attempts = max(0, node.attempts) + 1
            await observer.emit(
                graph,
                "node_started",
                node_id=instance_id,
                message=f"World read started: {site.get('name')}",
                payload={"site_id": site.get("id"), "kind": kind, "attempt": node.attempts},
                status="running",
            )
            try:
                value = await _ts_execute_world(message, Path(workspace).resolve())
            except ts_facade.TsHostError as exc:
                node.status = "failed"
                node.error = str(exc)
                await observer.emit(
                    graph,
                    "node_failed",
                    node_id=instance_id,
                    message=str(exc),
                    payload={"site_id": site.get("id"), "kind": kind, "code": exc.code},
                    status="running",
                )
                raise
            stored = _ts_json_text(value)
            metadata = {
                "payload": "json",
                "site_kind": str(site.get("kind") or ""),
                "site_id": str(site.get("id") or ""),
                "world": kind,
            }
            node.status = "completed"
            node.error = None
            node.output = stored
            node.metadata = metadata
            commit = {
                "node_id": instance_id,
                "idempotency_key": node.idempotency_key,
                "attempt": node.attempts,
                "output": stored,
                "metadata": metadata,
            }
            await observer.emit(
                graph,
                "node_completed",
                node_id=instance_id,
                message=f"World read completed: {site.get('name')}",
                payload={"site_id": site.get("id"), "kind": kind, "metadata": metadata},
                status="running",
                node_commit=commit,
            )
            return value

        async def handle_artifact(message: Mapping[str, Any]) -> Any:
            await checkpoint()
            kind = str(message.get("type") or "")
            if kind not in _TS_ARTIFACT_REQUEST_TYPES:
                raise ts_facade.TsHostError("unknown_request", f"unknown artifact request: {kind}")
            site = site_for(message, {"artifact"})
            artifact_id = str(message.get("id") or "").strip()
            if not _TS_ARTIFACT_ID_RE.match(artifact_id):
                raise ts_facade.TsHostError(
                    "invalid_artifact_id",
                    "artifact ids are 1-64 characters of [A-Za-z0-9_.-]",
                )
            family = "file" if kind == "artifact.file" else "markdown"
            previous_family = artifact_families.get(artifact_id)
            if previous_family and previous_family != family:
                raise ts_facade.TsHostError(
                    "artifact_id_conflict",
                    f"artifact id {artifact_id!r} already belongs to a {previous_family} artifact",
                )
            replay_key = (str(site.get("id") or ""), artifact_id)
            if replay_key in artifact_refs:
                ref = artifact_refs[replay_key]
                if not any(item.get("id") == artifact_id for item in artifacts):
                    prior = prior_artifacts.get(artifact_id) or {
                        "id": artifact_id,
                        "kind": family,
                        "version": ref["version"],
                    }
                    artifacts.append(dict(prior))
                return {"id": artifact_id, "version": int(ref["version"])}
            if artifact_id not in artifact_families:
                if len(artifact_families) >= _TS_MAX_ARTIFACTS:
                    raise ts_facade.TsHostError(
                        "artifact_cap_exceeded",
                        f"a run publishes at most {_TS_MAX_ARTIFACTS} artifacts",
                    )
                version = 1
            else:
                version = versions.get(artifact_id, 0) + 1
                if version > _TS_MAX_ARTIFACT_VERSIONS:
                    raise ts_facade.TsHostError(
                        "artifact_version_cap_exceeded",
                        f"an artifact id has at most {_TS_MAX_ARTIFACT_VERSIONS} versions",
                    )
            options = _ts_options(message)
            primary = bool(options.get("primary"))
            if primary and primary_id["value"] not in {None, artifact_id}:
                raise ts_facade.TsHostError(
                    "duplicate_primary_artifact",
                    f"artifact {artifact_id!r} cannot be primary; "
                    f"{primary_id['value']!r} already is",
                )
            if family == "file":
                path = _ts_resolve_workspace_path(
                    Path(workspace).resolve(), message.get("path"), what="artifact.file path"
                )
                if not path.is_file():
                    raise ts_facade.TsHostError(
                        "file_not_found", f"artifact.file path does not exist: {message.get('path')}"
                    )
                size = path.stat().st_size
                if size > _TS_MAX_FILE_ARTIFACT_BYTES:
                    raise ts_facade.TsHostError(
                        "file_too_large",
                        f"artifact file is {size} bytes, over the "
                        f"{_TS_MAX_FILE_ARTIFACT_BYTES}-byte limit",
                    )
                try:
                    relative = path.relative_to(Path(workspace).resolve()).as_posix()
                except ValueError:
                    relative = str(path)
                record = {
                    "id": artifact_id,
                    "kind": "file",
                    "version": version,
                    "path": relative,
                    "bytes": size,
                    "title": str(options.get("title") or artifact_id)[:120],
                    "description": str(options.get("description") or "")[:500],
                    "primary": primary,
                }
            else:
                content = message.get("content")
                if not isinstance(content, str):
                    raise ts_facade.TsHostError(
                        "invalid_value", "artifact.markdown content must be a string"
                    )
                encoded = content.encode("utf-8")
                if len(encoded) > _TS_MAX_MARKDOWN_ARTIFACT_BYTES:
                    raise ts_facade.TsHostError(
                        "file_too_large",
                        f"artifact markdown is {len(encoded)} bytes, over the "
                        f"{_TS_MAX_MARKDOWN_ARTIFACT_BYTES}-byte limit",
                    )
                record = {
                    "id": artifact_id,
                    "kind": "markdown",
                    "version": version,
                    "content": content,
                    "bytes": len(encoded),
                    "title": str(options.get("title") or artifact_id)[:120],
                    "description": str(options.get("description") or "")[:500],
                    "primary": primary,
                }
            if primary:
                primary_id["value"] = artifact_id
            artifact_families[artifact_id] = family
            versions[artifact_id] = version
            artifact_refs[replay_key] = {"id": artifact_id, "version": version}
            artifacts[:] = [item for item in artifacts if item.get("id") != artifact_id]
            artifacts.append(record)
            event_key = ("artifact", str(site.get("id") or ""), artifact_id, version)
            if event_key not in prior_keys:
                await observer.emit(
                    graph,
                    "workflow_artifact",
                    message=f"Artifact published: {artifact_id}",
                    payload={
                        "site_id": site.get("id"),
                        "id": artifact_id,
                        "kind": family,
                        "version": version,
                        "path": record.get("path"),
                        "bytes": record["bytes"],
                        "title": record["title"],
                        "description": record["description"],
                        "primary": primary,
                    },
                    status="running",
                )
            return {"id": artifact_id, "version": version}

        async def handle_event(message: Mapping[str, Any]) -> None:
            kind = str(message.get("type") or "")
            site_id = message.get("siteId")
            if kind == "phase":
                name = str(message.get("name") or "").strip()
                if not name or len(name) > 128:
                    raise ts_facade.TsHostError(
                        "invalid_phase", "phase names are 1-128 characters"
                    )
                phase_state["title"] = name
                if name not in phases:
                    phases.append(name)
                if not any(phase.title == name for phase in graph.phases):
                    graph.phases.append(WorkflowPhase(title=name))
                if ("phase", name) not in prior_keys:
                    await observer.emit(
                        graph,
                        "workflow_phase",
                        message=f"Phase started: {name}",
                        payload={"title": name, "site_id": site_id},
                        status="running",
                    )
                return
            if kind == "log":
                text = str(message.get("message") or "")
                if len(text) > 4096:
                    raise ts_facade.TsHostError("log_too_large", "log lines are at most 4096 characters")
                logs.append(text)
                if ("log", site_id, text) not in prior_keys:
                    await observer.emit(
                        graph,
                        "workflow_log",
                        message=text,
                        payload={"message": text, "site_id": site_id},
                        status="running",
                    )
                return
            if kind == "report":
                if len(reports) >= _TS_MAX_REPORT_ITEMS:
                    raise ts_facade.TsHostError(
                        "report_cap_exceeded",
                        f"a run reports at most {_TS_MAX_REPORT_ITEMS} items",
                    )
                item = message.get("item")
                if len(_ts_json_text(item).encode("utf-8")) > _TS_MAX_REPORT_ITEM_BYTES:
                    raise ts_facade.TsHostError(
                        "report_item_too_large",
                        f"a reported item is at most {_TS_MAX_REPORT_ITEM_BYTES} bytes",
                    )
                reports.append(item)
                if ("report", site_id, _ts_json_text(item)) not in prior_keys:
                    await observer.emit(
                        graph,
                        "workflow_report",
                        message="Workflow reported an item.",
                        payload={
                            "site_id": site_id,
                            "item": item,
                            "artifact_id": message.get("artifactId"),
                        },
                        status="running",
                    )
                return
            raise ts_facade.TsHostError("unknown_event", f"unknown workflow event: {kind}")

        async def handler(message: dict[str, Any]) -> Any:
            if message.get("event"):
                await handle_event(message)
                return None
            kind = str(message.get("type") or "")
            if kind == "ask":
                return await handle_ask(message)
            if kind in _TS_WORLD_REQUEST_TYPES:
                return await handle_world(message)
            if kind in _TS_ARTIFACT_REQUEST_TYPES:
                return await handle_artifact(message)
            if kind == "actor":
                return None
            raise ts_facade.TsHostError("unknown_request", f"unknown workflow request: {kind}")

        registered_job = False
        if exec_manager is not None:
            def kill_workflow() -> dict[str, str]:
                cancel_scope["cancelled"] = True
                killer = cancel_scope.get("kill")
                if callable(killer):
                    try:
                        killer()
                    except Exception:  # noqa: BLE001 - best-effort process kill
                        pass
                return {"state": "cancelled"}

            try:
                exec_manager.register_background_job(
                    workflow_id,
                    label=goal or f"TypeScript workflow {workflow_id}",
                    kind="workflow",
                    kill=kill_workflow,
                )
                registered_job = True
            except Exception:  # noqa: BLE001 - the run still executes without a job card
                registered_job = False

        def on_process(process: Any) -> None:
            cancel_scope["kill"] = process.kill

        try:
            try:
                run_result = await ts_facade.run_ts_script(
                    project,
                    schemas=schemas,
                    handler=handler,
                    timeout_s=run_timeout_s,
                    on_process=on_process,
                )
            except asyncio.CancelledError:
                await observer.emit(
                    graph,
                    "workflow_cancelled",
                    message="TypeScript workflow stopped.",
                    status="cancelled",
                )
                if exec_manager is not None and registered_job:
                    exec_manager.settle_background_job(workflow_id, state="cancelled")
                raise
        finally:
            project.cleanup()

        if cancel_scope["cancelled"]:
            run_result = ts_facade.TsRunResult(
                status="cancelled",
                error="TypeScript workflow stopped by user.",
                error_code="cancelled",
                reports=run_result.reports,
                phases=run_result.phases,
                logs=run_result.logs,
                duration_ms=run_result.duration_ms,
            )
        for node in graph.nodes:
            if node.status == "active":
                node.status = "failed"
                node.error = run_result.error or "workflow runtime ended"
        final_status = run_result.status
        if final_status == "completed":
            await observer.emit(
                graph,
                "workflow_completed",
                message="TypeScript workflow completed.",
                payload={
                    "status": "completed",
                    "asks": len(graph.nodes),
                    "reports": len(reports),
                    "artifacts": len(artifacts),
                },
                status="completed",
            )
        elif final_status == "paused":
            await observer.emit(
                graph,
                "workflow_paused",
                message="TypeScript workflow paused.",
                payload={"reason": run_result.error_code or "requested"},
                status="paused",
            )
        elif final_status == "cancelled":
            await observer.emit(
                graph,
                "workflow_cancelled",
                message=run_result.error or "TypeScript workflow stopped.",
                status="cancelled",
            )
        else:
            final_status = "failed"
            await observer.emit(
                graph,
                "workflow_completed",
                message=run_result.error or "TypeScript workflow failed.",
                payload={"status": "failed", "error": run_result.error},
                status="failed",
            )

        if exec_manager is not None and registered_job:
            try:
                exec_manager.append_job_output(
                    workflow_id,
                    json.dumps(
                        {"status": final_status, "error": run_result.error},
                        ensure_ascii=False,
                    ) + "\n",
                )
                exec_manager.settle_background_job(
                    workflow_id, state="failed" if final_status == "failed" else "completed"
                )
            except Exception:  # noqa: BLE001 - the run result is already durable
                pass

        try:
            await _complete_workflow_group(
                runtime,
                WorkflowResult(
                    workflow_id=workflow_id,
                    status=final_status,
                    graph=graph,
                    error=run_result.error,
                ),
            )
        except Exception:  # noqa: BLE001 - group UI is not the run result
            pass

        return {
            "workflow_id": workflow_id,
            "status": final_status,
            "error": run_result.error,
            "language": "typescript",
            "result": run_result.result,
            "sites": list(analysis.sites),
            "schemas": schemas,
            "phases": phases,
            "reports": reports,
            "artifacts": artifacts,
            "logs": logs,
            "duration_ms": run_result.duration_ms,
            "nodes": [
                {
                    "id": node.id,
                    "title": node.title,
                    "goal": node.goal,
                    "status": node.status,
                    "attempts": node.attempts,
                    "error": node.error,
                    "output": node.output,
                    "metadata": node.metadata,
                }
                for node in graph.nodes
            ],
        }
    finally:
        project.cleanup()


async def _request_workflow_confirmation(
    runtime: Any,
    tool_name: str,
    preview: Mapping[str, Any],
) -> tuple[bool, str]:
    """Raise the workflow confirmation through the run's approval transport.

    ZCode asks in every permission mode. Atlas therefore sends a forced ask:
    the approval payload carries the phase timeline and script, and the host
    decides whether a session grant already covers the tool. When no approval
    callback is wired (headless / TUI bypass) the run proceeds without a
    window, matching the reference clients.
    """

    if bool(getattr(runtime, "workflow_confirmation_bypass", False)):
        return True, ""
    callback = getattr(runtime, "approval_callback", None)
    if not callable(callback):
        return True, ""
    request_id = f"approval:workflow-{uuid.uuid4().hex[:12]}"
    payload = {
        "_approval_force": True,
        "_approval_reason": (
            f"Agent 请求运行工作流「{preview.get('name') or tool_name}」；"
            f"{preview.get('phaseCount') or 0} 个阶段。"
        ),
        "workflow_preview": dict(preview),
    }
    try:
        answer = callback(request_id, tool_name, payload)
        if inspect.isawaitable(answer):
            answer = await answer
    except Exception as exc:  # noqa: BLE001 - a broken transport fails closed
        return False, f"workflow confirmation failed: {exc}"
    from atlas.safety.permission_broker import decision_from_answer

    decision = decision_from_answer(answer, request_id=request_id)
    if decision.outcome == "allowed-once":
        return True, decision.reason
    return False, decision.reason


async def execute_workflow_tool(
    agent: Any,
    runtime: Any,
    arguments: Mapping[str, Any],
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
    tool_name: str = "workflow",
) -> dict[str, Any]:
    """Plan and execute a DAG using the caller's model, policy and run signals."""
    if not isinstance(arguments, Mapping):
        raise ValueError("Workflow arguments must be an object")
    if not _workflow_tool_allowed(
        tool_name,
        getattr(runtime, "tool_allow", None),
        getattr(runtime, "tool_deny", ()),
    ):
        raise PermissionError(f"{tool_name} is not allowed in this run")
    if bool(getattr(runtime, "read_only", False)) or getattr(runtime, "mode", "act") == "plan":
        raise PermissionError("Workflow execution is unavailable in read-only plan mode")

    workspace = str(getattr(runtime, "workspace", "") or "").strip()
    if not workspace:
        raise ValueError("Workflow execution requires an active workspace")
    goal = str(arguments.get("goal") or "").strip()
    resume_id = str(arguments.get("resume_workflow_id") or "").strip()
    saved_source = arguments.get("saved") if isinstance(arguments.get("saved"), Mapping) else None
    if saved_source is not None:
        if resume_id:
            raise ValueError("saved cannot be combined with resume_workflow_id")
        from atlas.workflow.saved import SavedWorkflowError, load_saved_workflow

        try:
            loaded = load_saved_workflow(
                workspace,
                str(saved_source.get("name") or ""),
                scope=str(saved_source.get("scope") or "") or None,
                args=arguments.get("args", saved_source.get("args")),
            )
        except SavedWorkflowError as exc:
            return {
                "content": f"saved workflow rejected: {exc}",
                "is_error": True,
                "outcome": "failed",
                "error": {"code": exc.code, "message": str(exc)},
            }
        arguments = {
            **dict(arguments),
            "script": str(loaded["script"]),
            "script_language": "typescript",
            "script_path": str(loaded["path"]),
            "name": str(arguments.get("name") or loaded["name"]),
            "_saved": {
                "name": loaded["name"],
                "scope": loaded["scope"],
                "path": loaded["path"],
                "args": loaded.get("args") or {},
            },
        }
        goal = goal or str(loaded["name"])
    if bool(goal) == bool(resume_id):
        raise ValueError("Provide exactly one of goal or resume_workflow_id")

    from atlas.config import get_config

    config = get_config()
    try:
        max_parallel = int(config.get("engine.workflow_max_parallel", 4))
    except (TypeError, ValueError) as exc:
        raise ValueError("engine.workflow_max_parallel must be a positive integer") from exc
    if max_parallel < 1:
        raise ValueError("engine.workflow_max_parallel must be a positive integer")
    configured_retries = config.get("engine.model_retries")
    max_retries = int(configured_retries) if configured_retries is not None else None

    selected_model = str(
        getattr(runtime, "model", None) or agent._model_mgr.current_model
    )
    cancel_event = getattr(runtime, "cancel_event", None)
    pause_event = getattr(runtime, "pause_event", None)
    journal = WorkflowJournal()

    async def call_planner(*, prompt: str, model: str | None) -> str:
        await _wait_for_planner_resume(pause_event, cancel_event)

        async def hold_while_paused(_text: str) -> None:
            await _wait_for_planner_resume(pause_event, cancel_event)

        result = await complete_stream(
            agent,
            model or selected_model,
            [{"role": "user", "content": prompt}],
            [],
            reasoning_effort=getattr(runtime, "reasoning_effort", None),
            max_output_tokens=int(config.get("engine.workflow_planner_max_tokens", 4096)),
            cancel_event=cancel_event,
            max_retries=max_retries,
            fallback_models=list(getattr(runtime, "fallback_models", []) or []),
            on_text=hold_while_paused,
            usage_budget=getattr(runtime, "kernel_usage_budget", None),
        )
        await _wait_for_planner_resume(pause_event, cancel_event)
        usage = _planner_usage(result)
        if usage_callback is not None:
            await _maybe_await(usage_callback(usage))
        return result.text

    conversation_id = str(getattr(runtime, "conversation_id", "") or "")
    exec_manager = getattr(runtime, "exec_manager", None)

    async def emit_runtime_event(event: dict[str, Any]) -> None:
        """Fan one journaled workflow event to the run card and background job."""
        wfid = str(event.get("workflow_id") or "")
        if exec_manager is not None and wfid:
            exec_manager.append_job_output(wfid, json.dumps(event, ensure_ascii=False) + "\n")
        await _workflow_event(runtime, event)

    def config_number(key: str, default: float, minimum: float, maximum: float) -> float:
        raw = config.get(key, default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return default
        return min(max(value, minimum), maximum)

    ts_run_timeout_s = config_number("engine.workflow_ts_timeout_s", 1800.0, 10.0, 86_400.0)
    ts_compile_timeout_s = config_number("engine.workflow_ts_compile_timeout_s", 30.0, 5.0, 300.0)

    script_path = str(arguments.get("script_path") or "").strip()
    script_source = str(arguments.get("script") or "").strip()
    if script_source and script_path:
        raise ValueError("Provide exactly one of script or script_path")
    if script_path:
        script_source = _read_snippet_file(runtime, script_path)
    explicit_language = str(arguments.get("script_language") or "").strip() or None
    language = _resolve_script_language(explicit_language, script_path, script_source)

    if (
        script_source
        and not resume_id
        and not bool(arguments.get("_workflow_confirmed"))
    ):
        from atlas.workflow.preview import build_workflow_preview

        preview = build_workflow_preview(
            name=str(arguments.get("name") or goal or Path(script_path or "").stem or "Workflow"),
            source=script_source,
            language=language,
            script_path=script_path or None,
            saved=arguments.get("_saved") if isinstance(arguments.get("_saved"), dict) else (
                arguments.get("saved") if isinstance(arguments.get("saved"), dict) else None
            ),
            args=arguments.get("args") if isinstance(arguments.get("args"), dict) else None,
            max_concurrency=(
                int(arguments["max_concurrency"])
                if isinstance(arguments.get("max_concurrency"), int) else None
            ),
            subagent_model=str(arguments.get("subagent_model") or "") or None,
            predecessor=arguments.get("_predecessor") if isinstance(arguments.get("_predecessor"), dict) else None,
        )
        # A DSL script that cannot parse has no window: the compiler's error is
        # the next thing the model sees.
        if preview.get("valid") or language != "dsl":
            allowed, feedback = await _request_workflow_confirmation(runtime, tool_name, preview)
            if not allowed:
                message = "The workflow run was not approved by the user."
                if feedback:
                    message += f"\nUser feedback: {feedback}"
                return {
                    "content": message,
                    "is_error": True,
                    "outcome": "failed",
                    "status": "rejected",
                    "workflow": preview,
                    "feedback": feedback,
                }

    extra_args = {
        key: arguments[key]
        for key in ("_predecessor", "max_concurrency", "subagent_model", "args")
        if arguments.get(key) is not None
    }
    if arguments.get("_saved") is not None:
        extra_args["saved"] = arguments["_saved"]

    saved_graph: WorkflowGraph | None = None
    if resume_id:
        saved_graph = await asyncio.to_thread(journal.load_graph, resume_id)
        if _workflow_is_typescript(saved_graph):
            saved_source = str(saved_graph.args.get("script") or "")
            if script_source:
                if language != "typescript":
                    raise ValueError(
                        "workflow was saved as TypeScript; resume it with a TypeScript script"
                    )
                requested_hash = hashlib.sha256(script_source.encode("utf-8")).hexdigest()
                saved_hash = str(saved_graph.args.get("scriptHash") or "")
                if saved_hash and saved_hash != requested_hash:
                    raise ValueError("workflow scriptHash does not match the saved workflow")
                source = script_source
            else:
                source = saved_source
            return await _execute_typescript_workflow(
                agent=agent,
                runtime=runtime,
                journal=journal,
                source=source,
                goal=goal,
                workspace=workspace,
                workflow_id=resume_id,
                resume=True,
                conversation_id=conversation_id,
                exec_manager=exec_manager,
                pause_event=pause_event,
                cancel_event=cancel_event,
                emit_event=emit_runtime_event,
                run_timeout_s=ts_run_timeout_s,
                compile_timeout_s=ts_compile_timeout_s,
                extra_args=extra_args,
            )
        if language == "typescript":
            raise ValueError("workflow was saved in the DSL, not TypeScript")
    elif language == "typescript":
        if not script_source:
            return _ts_rejection("no TypeScript script was supplied")
        return await _execute_typescript_workflow(
            agent=agent,
            runtime=runtime,
            journal=journal,
            source=script_source,
            goal=goal or "TypeScript workflow",
            workspace=workspace,
            workflow_id=str(uuid.uuid4()),
            resume=False,
            conversation_id=conversation_id,
            exec_manager=exec_manager,
            pause_event=pause_event,
            cancel_event=cancel_event,
            emit_event=emit_runtime_event,
            run_timeout_s=ts_run_timeout_s,
            compile_timeout_s=ts_compile_timeout_s,
            extra_args=extra_args,
        )

    if not resume_id:
        if script_source:
            # A model-authored script takes precedence over the planner: the model
            # asked for that exact control flow, and re-planning would silently
            # discard the structure it wanted.
            try:
                compiled = parse_script(script_source)
            except ScriptError as exc:
                return {
                    "content": f"workflow script rejected: {exc}",
                    "is_error": True, "outcome": "failed",
                }
            graph = WorkflowGraph(
                goal=goal or "scripted workflow",
                workspace=workspace or "",
                workflow_id=str(uuid.uuid4()),
                nodes=[
                    WorkflowNode(id=node["id"], goal=node["goal"],
                                 depends_on=list(node.get("depends_on") or []))
                    for node in compiled.nodes
                ],
            )
            graph.args["scriptHash"] = hashlib.sha256(script_source.encode("utf-8")).hexdigest()
            validate_graph(graph)
            workflow_id = graph.workflow_id
        else:
            graph = await plan_workflow(
                goal,
                workspace=workspace,
                call_model=call_planner,
                model=selected_model,
            )
            graph.workflow_id = str(uuid.uuid4())
            workflow_id = graph.workflow_id
    else:
        workflow_id = resume_id
        saved_graph = await asyncio.to_thread(journal.load_graph, workflow_id)
        saved_args = saved_graph.args if isinstance(saved_graph.args, dict) else {}
        saved_hash = str(saved_args.get("scriptHash") or "").strip()
        requested_hash = str(arguments.get("scriptHash") or "").strip()
        if saved_hash and requested_hash != saved_hash:
            raise ValueError("workflow scriptHash does not match the saved workflow")

    workflow_task: asyncio.Task[Any] | None = None
    workflow_registered = False

    async def on_workflow_event(event: dict[str, Any]) -> None:
        if conversation_id and event.get("type") in {"workflow_started", "workflow_resumed"}:
            journal.bind_context(workflow_id, conversation_id, kind="expert")
        await emit_runtime_event(event)

    resume_existing = bool(resume_id)
    while True:
        runner = KernelWorkflowSubagentRunner(agent, runtime, workflow_id)
        if exec_manager is not None and not workflow_registered:
            def cancel_workflow() -> dict[str, str]:
                if workflow_task is not None and not workflow_task.done():
                    workflow_task.cancel()
                    return {"state": "cancelled"}
                return {"state": "completed"}

            exec_manager.register_background_job(
                workflow_id, label=goal or f"Resume workflow {workflow_id}",
                kind="workflow", kill=cancel_workflow,
            )
            workflow_registered = True
        execute_workflow = (
            resume_workflow(
                workflow_id,
                runner,
                max_parallel=max_parallel,
                on_event=on_workflow_event,
                planner=call_planner,
                journal=journal,
            )
            if resume_existing else run_workflow(
                graph,
                runner,
                max_parallel=max_parallel,
                on_event=on_workflow_event,
                planner=call_planner,
                journal=journal,
            )
        )
        workflow_task = asyncio.create_task(_run_with_pause_bridge(
            execute_workflow,
            workflow_id=workflow_id,
            journal=journal,
            pause_event=pause_event,
            cancel_event=cancel_event,
        ))
        try:
            result = await workflow_task
        except asyncio.CancelledError:
            if exec_manager is not None:
                exec_manager.settle_background_job(workflow_id, state="cancelled")
            raise
        except Exception:
            if exec_manager is not None:
                exec_manager.settle_background_job(workflow_id, state="failed")
            raise
        if result.status != "paused" or not journal.pause_requested(workflow_id):
            break
        await _wait_for_planner_resume(pause_event, cancel_event)
        resume_existing = True

    if exec_manager is not None:
        final_state = "failed" if result.status in {"failed", "error"} else "completed"
        exec_manager.append_job_output(
            workflow_id, json.dumps({"status": result.status, "error": result.error}, ensure_ascii=False) + "\n",
        )
        exec_manager.settle_background_job(workflow_id, state=final_state)

    await _complete_workflow_group(runtime, result)
    return {
        "workflow_id": result.workflow_id,
        "status": result.status,
        "error": result.error,
        "nodes": [
            {
                "id": node.id,
                "title": node.title,
                "goal": node.goal,
                "status": node.status,
                "attempts": node.attempts,
                "error": node.error,
                "output": node.output,
                "metadata": node.metadata,
            }
            for node in result.graph.nodes
        ],
    }


async def execute_create_workflow_tool(
    agent: Any,
    runtime: Any,
    arguments: Mapping[str, Any],
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """ZCode-compatible ``CreateWorkflow`` entry that shares the workflow executor."""
    normalized = normalize_create_workflow_arguments(arguments)
    return await execute_workflow_tool(
        agent,
        runtime,
        normalized,
        usage_callback=usage_callback,
        tool_name="CreateWorkflow",
    )


def _saved_tool_workspace(runtime: Any) -> str:
    workspace = str(getattr(runtime, "workspace", "") or "").strip()
    if not workspace:
        raise ValueError("This action requires an active workspace.")
    if workspace.startswith("ssh://"):
        raise ValueError("Saved workflows support local workspaces only.")
    return workspace


def _read_saved_tool_script(runtime: Any, arguments: Mapping[str, Any]) -> tuple[str, str]:
    inline = str(arguments.get("script") or "")
    path = str(arguments.get("script_path") or "").strip()
    if bool(inline.strip()) == bool(path):
        raise ValueError("Provide exactly one of script or script_path")
    if path:
        return _read_snippet_file(runtime, path), path
    return inline, ""


async def execute_list_saved_workflows_tool(
    agent: Any,
    runtime: Any,
    arguments: Mapping[str, Any],
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """List ``.dwf.ts`` definitions without reading their script bodies."""

    del usage_callback, arguments
    from atlas.workflow.saved import SavedWorkflowError, list_saved_workflows

    try:
        workspace = _saved_tool_workspace(runtime)
        listing = list_saved_workflows(workspace)
    except (OSError, ValueError, SavedWorkflowError) as exc:
        return {"content": str(exc), "is_error": True, "outcome": "failed"}
    return {
        "content": json.dumps(listing, ensure_ascii=False),
        "data": listing,
        "outcome": "completed",
    }


async def execute_save_workflow_tool(
    agent: Any,
    runtime: Any,
    arguments: Mapping[str, Any],
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Typecheck and write one named definition with its metadata block."""

    del usage_callback, agent
    from atlas.workflow.saved import SavedWorkflowError, save_saved_workflow

    try:
        if bool(getattr(runtime, "read_only", False)) or getattr(runtime, "mode", "act") == "plan":
            raise PermissionError("Saving a workflow is unavailable in read-only plan mode.")
        workspace = _saved_tool_workspace(runtime)
        source, script_path = _read_saved_tool_script(runtime, arguments)
        if not source.strip():
            raise ValueError("A workflow script body is required.")
        if ts_facade.toolchain_available():
            check = await ts_facade.typecheck_source(source, timeout_s=30.0)
            if not check.ok:
                diagnostics = [item.to_dict() for item in check.diagnostics]
                return {
                    "content": "saved workflow rejected: TypeScript typecheck failed: "
                               + "; ".join(item.render() for item in check.diagnostics[:8]),
                    "is_error": True,
                    "outcome": "failed",
                    "diagnostics": diagnostics,
                }
        result = await asyncio.to_thread(
            save_saved_workflow,
            workspace,
            name=str(arguments.get("name") or ""),
            description=str(arguments.get("description") or ""),
            script=source,
            scope=str(arguments.get("scope") or ""),
            when_to_use=str(arguments.get("whenToUse") or "") or None,
            args=arguments.get("args") if isinstance(arguments.get("args"), dict) else None,
            overwrite=True,
        )
        result["scriptPath"] = script_path or None
        return {"content": json.dumps(result, ensure_ascii=False), "data": result, "outcome": "completed"}
    except (OSError, ValueError, TypeError, SavedWorkflowError, ts_facade.TsUnavailable) as exc:
        return {"content": str(exc), "is_error": True, "outcome": "failed"}


async def execute_amend_workflow_tool(
    agent: Any,
    runtime: Any,
    arguments: Mapping[str, Any],
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Start a new run from an existing TypeScript run's script."""

    if not isinstance(arguments, Mapping):
        raise ValueError("AmendWorkflow arguments must be an object")
    if not _workflow_tool_allowed(
        "AmendWorkflow",
        getattr(runtime, "tool_allow", None),
        getattr(runtime, "tool_deny", ()),
    ):
        raise PermissionError("AmendWorkflow is not allowed in this run")
    if bool(getattr(runtime, "read_only", False)) or getattr(runtime, "mode", "act") == "plan":
        raise PermissionError("Workflow execution is unavailable in read-only plan mode")
    run_id = str(arguments.get("run_id") or "").strip()
    if not run_id:
        raise ValueError("run_id is required")
    workspace = str(getattr(runtime, "workspace", "") or "").strip()
    if not workspace or workspace.startswith("ssh://"):
        return {"content": "AmendWorkflow requires a local workspace.", "is_error": True, "outcome": "failed"}
    journal = WorkflowJournal()
    try:
        predecessor = await asyncio.to_thread(journal.load_graph, run_id)
        predecessor_status = await asyncio.to_thread(journal.status, run_id)
    except KeyError:
        return {"content": f"Unknown workflow run: {run_id}", "is_error": True, "outcome": "failed"}
    if not _workflow_is_typescript(predecessor):
        return {
            "content": "AmendWorkflow supports TypeScript workflow runs; this run was authored in the Atlas DSL.",
            "is_error": True,
            "outcome": "failed",
        }
    script_source = str(arguments.get("script") or "")
    script_path = str(arguments.get("script_path") or "").strip()
    if bool(script_source.strip()) and script_path:
        raise ValueError("Provide at most one of script or script_path")
    if script_path:
        script_source = _read_snippet_file(runtime, script_path)
    inherited = not script_source.strip()
    if inherited:
        script_source = str(predecessor.args.get("script") or "")
    if not script_source.strip():
        return {"content": "The predecessor run has no stored script to amend.", "is_error": True, "outcome": "failed"}
    name = str(arguments.get("name") or predecessor.goal or "Workflow")
    from atlas.workflow.preview import build_workflow_preview

    preview = build_workflow_preview(
        name=name,
        source=script_source,
        language="typescript",
        script_path=script_path or None,
        max_concurrency=(
            int(arguments["max_concurrency"]) if isinstance(arguments.get("max_concurrency"), int) else None
        ),
        subagent_model=str(arguments.get("subagent_model") or "") or None,
        predecessor={
            "run_id": run_id,
            "status": predecessor_status,
            "script_inherited": inherited,
            "will_stop": predecessor_status in {"running", "paused"},
        },
    )
    if not bool(arguments.get("_workflow_confirmed")):
        allowed, feedback = await _request_workflow_confirmation(runtime, "AmendWorkflow", preview)
        if not allowed:
            message = "The workflow run was not approved by the user."
            if feedback:
                message += f"\nUser feedback: {feedback}"
            return {
                "content": message, "is_error": True, "outcome": "failed",
                "status": "rejected", "workflow": preview, "feedback": feedback,
            }
    if predecessor_status in {"running", "paused"}:
        try:
            await asyncio.to_thread(journal.request_cancel, run_id)
        except (KeyError, OSError, ValueError):
            pass
    from atlas.config import get_config

    config = get_config()

    def number(key: str, default: float, minimum: float, maximum: float) -> float:
        value = config.get(key, default)
        try:
            return min(max(float(value), minimum), maximum)
        except (TypeError, ValueError):
            return default

    extra_args: dict[str, Any] = {
        "_predecessor": preview.get("predecessor"),
    }
    if arguments.get("max_concurrency") is not None:
        extra_args["max_concurrency"] = arguments["max_concurrency"]
    if arguments.get("subagent_model"):
        extra_args["subagent_model"] = arguments["subagent_model"]

    async def emit_amend_event(event: dict[str, Any]) -> None:
        exec_manager = getattr(runtime, "exec_manager", None)
        if exec_manager is not None and event.get("workflow_id"):
            exec_manager.append_job_output(
                str(event["workflow_id"]), json.dumps(event, ensure_ascii=False) + "\n",
            )
        await _workflow_event(runtime, event)

    return await _execute_typescript_workflow(
        agent=agent,
        runtime=runtime,
        journal=journal,
        source=script_source,
        goal=name,
        workspace=workspace,
        workflow_id=str(uuid.uuid4()),
        resume=False,
        conversation_id=str(getattr(runtime, "conversation_id", "") or ""),
        exec_manager=getattr(runtime, "exec_manager", None),
        pause_event=getattr(runtime, "pause_event", None),
        cancel_event=getattr(runtime, "cancel_event", None),
        emit_event=emit_amend_event,
        run_timeout_s=number("engine.workflow_ts_timeout_s", 1800.0, 10.0, 86_400.0),
        compile_timeout_s=number("engine.workflow_ts_compile_timeout_s", 30.0, 5.0, 300.0),
        extra_args=extra_args,
    )


def _snippet_error(
    code: str,
    message: str,
    *,
    line: int | None = None,
    duration_ms: float = 0.0,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    diagnostic: dict[str, Any] = {"severity": "error", "message": message}
    if line is not None:
        error["line"] = line
        diagnostic["line"] = line
    return {
        "ok": False,
        "nodes": [],
        "edges": [],
        "errors": [error],
        "diagnostics": [diagnostic],
        "response": message,
        "durationMs": max(0, int(duration_ms)),
    }


def _snippet_line(message: str) -> int | None:
    match = re.search(r"\(line (\d+)\)", message)
    return int(match.group(1)) if match else None


def _snippet_timeout_ms(arguments: Mapping[str, Any]) -> int:
    raw = arguments.get("timeoutMs")
    if raw is None:
        return EVAL_WORKFLOW_SNIPPET_DEFAULT_TIMEOUT_MS
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("timeoutMs must be an integer number of milliseconds")
    value = int(raw)
    if not (EVAL_WORKFLOW_SNIPPET_MIN_TIMEOUT_MS <= value <= EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS):
        raise ValueError(
            "timeoutMs must be between "
            f"{EVAL_WORKFLOW_SNIPPET_MIN_TIMEOUT_MS} and {EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS}"
        )
    return value


def _read_snippet_file(runtime: Any, raw_path: str) -> str:
    workspace = str(getattr(runtime, "workspace", "") or "").strip()
    if not workspace:
        raise ValueError("path requires an active workspace")
    root = Path(workspace).expanduser().resolve()
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("snippet path must stay inside the active workspace") from exc
    if not resolved.is_file():
        raise ValueError(f"snippet file does not exist: {raw_path}")
    size = resolved.stat().st_size
    if size > EVAL_WORKFLOW_SNIPPET_MAX_BYTES:
        raise ValueError(
            f"snippet file is {size} bytes, over the "
            f"{EVAL_WORKFLOW_SNIPPET_MAX_BYTES}-byte limit"
        )
    return resolved.read_text(encoding="utf-8")


async def _eval_typescript_snippet(source: str, timeout_ms: int) -> dict[str, Any]:
    """Typecheck and analyze a TypeScript snippet without executing it."""
    started = time.monotonic()
    try:
        analysis = await asyncio.to_thread(
            ts_compiler.analyze_typescript,
            source,
            timeout_s=max(0.05, timeout_ms / 1000),
        )
    except ts_facade.TsUnavailable as exc:
        return {
            "ok": False,
            "language": "typescript",
            "nodes": [],
            "edges": [],
            "sites": [],
            "schemas": {},
            "phases": [],
            "logs": [],
            "diagnostics": [],
            "errors": [{"code": getattr(exc, "code", "node_unavailable"), "message": str(exc)}],
            "response": f"TypeScript snippet could not be checked: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - never leak an analyzer traceback to the model
        return {
            "ok": False,
            "language": "typescript",
            "nodes": [],
            "edges": [],
            "sites": [],
            "schemas": {},
            "phases": [],
            "logs": [],
            "diagnostics": [],
            "errors": [{"code": "analyzer_failed", "message": f"{type(exc).__name__}: {exc}"}],
            "response": f"TypeScript snippet rejected: {type(exc).__name__}: {exc}",
            "durationMs": int((time.monotonic() - started) * 1000),
        }

    duration_ms = int((time.monotonic() - started) * 1000)
    errors = list(analysis.errors)
    if not analysis.ok and not errors and analysis.error:
        errors = [{"code": analysis.error_code or "analyzer_failed", "message": analysis.error}]
    if not analysis.ok and not errors and analysis.diagnostics:
        errors = [{"code": "typecheck_failed", "message": analysis.rendered()}]
    if analysis.ok:
        sites = len(analysis.sites)
        asks = sum(1 for site in analysis.sites if site.get("kind") == "ask")
        response = (
            f"TypeScript snippet validated: {sites} facade site(s), {asks} ask(s), "
            f"{len(analysis.schemas)} synthesized schema(s), "
            f"{len(analysis.phases)} phase(s). Nothing was executed; no subagent ran "
            "and no journal was written."
        )
    else:
        response = "TypeScript snippet rejected: " + (analysis.rendered() or "unknown error")
    return {
        "ok": analysis.ok,
        "language": "typescript",
        "nodes": [],
        "edges": [],
        "sites": list(analysis.sites),
        "schemas": dict(analysis.schemas),
        "phases": list(analysis.phases),
        "logs": list(analysis.logs),
        "diagnostics": list(analysis.diagnostics),
        "errors": errors,
        "response": response,
        "durationMs": duration_ms,
    }


async def execute_eval_workflow_snippet_tool(
    agent: Any = None,
    runtime: Any = None,
    arguments: Mapping[str, Any] | None = None,
    *,
    usage_callback: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Validate a script snippet without running it.

    This is a scratch tool: it reuses :func:`atlas.workflow.script.parse_script`
    and therefore the same AST restrictions as a real workflow script, then
    returns the compiled nodes and dependency edges. It never creates a
    subagent, never touches the workflow journal, and never requires a model.
    """
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ValueError("EvalWorkflowSnippet arguments must be an object")
    if runtime is not None and not tool_allowed(
        "EvalWorkflowSnippet",
        getattr(runtime, "tool_allow", None),
        getattr(runtime, "tool_deny", ()),
    ):
        raise PermissionError("EvalWorkflowSnippet is not allowed in this run")

    try:
        timeout_ms = _snippet_timeout_ms(arguments)
    except ValueError as exc:
        return _snippet_error("invalid_timeout", str(exc))

    code = arguments.get("code")
    if code is None:
        # Atlas-authored callers use `script` for the same payload; accepting it
        # keeps hook and transcript readers from seeing an empty source.
        code = arguments.get("script")
    raw_path = str(arguments.get("path") or "").strip()
    has_code = code is not None and str(code).strip() != ""
    if has_code and raw_path:
        return _snippet_error(
            "source_conflict",
            "Provide exactly one snippet source: `code` or `path`, never both.",
        )
    if not has_code and not raw_path:
        return _snippet_error(
            "source_missing",
            "No snippet source arrived. Pass `code` inline or `path` to a file.",
        )
    if raw_path:
        try:
            source = _read_snippet_file(runtime, raw_path)
        except (OSError, ValueError) as exc:
            return _snippet_error("invalid_path", str(exc))
    else:
        if not isinstance(code, str):
            return _snippet_error("invalid_source", "`code` must be a string")
        source = code

    size = len(source.encode("utf-8"))
    if size > EVAL_WORKFLOW_SNIPPET_MAX_BYTES:
        return _snippet_error(
            "source_too_large",
            f"snippet is {size} bytes, over the "
            f"{EVAL_WORKFLOW_SNIPPET_MAX_BYTES}-byte limit",
        )

    explicit_language = str(arguments.get("script_language") or "").strip() or None
    language = _resolve_script_language(explicit_language, raw_path, source)
    if language == "typescript":
        return await _eval_typescript_snippet(source, timeout_ms)

    started = time.monotonic()
    try:
        plan = await asyncio.wait_for(
            asyncio.to_thread(parse_script, source, max_items=MAX_STEPS),
            timeout=timeout_ms / 1000,
        )
    except asyncio.TimeoutError:
        return _snippet_error(
            "timeout",
            f"snippet validation timed out after {timeout_ms} ms",
            duration_ms=(time.monotonic() - started) * 1000,
        )
    except ScriptError as exc:
        message = f"snippet rejected: {exc}"
        return _snippet_error(
            "script_error",
            message,
            line=_snippet_line(message),
            duration_ms=(time.monotonic() - started) * 1000,
        )
    except Exception as exc:  # noqa: BLE001 - never leak a parser traceback to the model
        message = f"snippet rejected: {type(exc).__name__}: {exc}"
        return _snippet_error(
            "script_error",
            message,
            duration_ms=(time.monotonic() - started) * 1000,
        )
    duration_ms = (time.monotonic() - started) * 1000

    nodes = [
        {key: node[key] for key in ("id", "goal", "depends_on", "group", "phase") if key in node}
        for node in plan.nodes
    ]
    edges = [
        {"from": dependency, "to": node["id"]}
        for node in plan.nodes
        for dependency in node.get("depends_on") or []
    ]
    return {
        "ok": True,
        "nodes": nodes,
        "edges": edges,
        "errors": [],
        "diagnostics": [],
        "phases": list(plan.phases),
        "logs": list(plan.logs),
        "trace": list(plan.trace),
        "response": (
            f"Snippet validated: {len(nodes)} node(s), {len(edges)} edge(s). "
            "Nothing was executed; no subagent ran and no journal was written."
        ),
        "durationMs": max(0, int(duration_ms)),
    }


async def _run_with_pause_bridge(
    initial: Any,
    *,
    workflow_id: str,
    journal: WorkflowJournal,
    pause_event: Any,
    cancel_event: Any,
) -> WorkflowResult:
    """Translate the run's cleared pause event into a journaled workflow pause."""
    task = asyncio.create_task(initial)
    watcher = asyncio.create_task(
        _watch_pause(workflow_id, journal, pause_event, cancel_event),
    ) if pause_event is not None else None
    try:
        return await task
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


async def _watch_pause(
    workflow_id: str,
    journal: WorkflowJournal,
    pause_event: Any,
    cancel_event: Any,
) -> None:
    """Watch the legacy clear/set Event, which has no wait-for-clear operation."""
    requested = False
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return
        if not pause_event.is_set() and not requested:
            try:
                await asyncio.to_thread(pause_workflow, workflow_id, journal=journal)
            except KeyError:
                pass
            else:
                requested = True
        elif pause_event.is_set() and requested:
            try:
                await asyncio.to_thread(journal.clear_pause_request, workflow_id)
            except KeyError:
                pass
            requested = False
        await asyncio.sleep(0.05)


async def _workflow_event(runtime: Any, event: dict[str, Any]) -> None:
    kind = str(event.get("type") or "workflow")
    if kind == "workflow_started":
        text = "工作流已启动，正在执行依赖就绪的子任务。"
    elif kind == "workflow_resumed":
        text = "工作流已恢复。"
    elif kind == "node_started":
        text = str(event.get("message") or "工作流子任务已启动。")
    elif kind == "node_completed":
        text = str(event.get("message") or "工作流子任务已完成。")
    elif kind == "node_failed":
        text = str(event.get("message") or "工作流子任务失败，正在处理依赖或重试。")
    elif kind == "planner_started":
        text = "工作流正在细化后续任务。"
    elif kind == "workflow_paused":
        text = "工作流已暂停，等待运行恢复。"
    elif kind == "workflow_completed":
        text = "工作流节点已完成。"
    else:
        return
    await _queue_runtime_event(runtime, {"type": "run_status", "status": "running", "text": text})


async def _complete_workflow_group(runtime: Any, result: WorkflowResult) -> None:
    callback = getattr(runtime, "subtask_group_completed", None)
    ordered = result.graph.nodes
    summary = f"工作流 {result.workflow_id} 状态：{result.status}。"
    payload = {
        "subtask_id": result.workflow_id,
        "group_id": result.workflow_id,
        "status": result.status,
        "summary": summary,
        "results": [
            {
                "index": index,
                "title": node.title or node.id,
                "status": node.status,
                "summary": node.output or node.error or "",
                "changed_files": list(node.metadata.get("changed_files") or []),
                "metadata": node.metadata,
            }
            for index, node in enumerate(ordered)
        ],
    }
    if callable(callback):
        await _maybe_await(callback(payload))
    else:
        await _queue_runtime_event(runtime, {"type": "subtask.group_completed", **payload})


async def _queue_runtime_event(runtime: Any, event: dict[str, Any]) -> None:
    queue = getattr(runtime, "event_queue", None)
    if queue is not None:
        await queue.put(event)


def _planner_usage(result: Any) -> dict[str, Any]:
    usage = dict(getattr(result, "usage", {}) or {})
    def integer(*keys: str) -> int:
        for key in keys:
            if usage.get(key) is not None:
                try:
                    return max(0, int(usage[key]))
                except (TypeError, ValueError):
                    return 0
        return 0

    return {
        "request_id": uuid.uuid4().hex,
        "purpose": "workflow_planner",
        "model": getattr(result, "model", None),
        "provider": getattr(result, "provider", None),
        "input_tokens": integer("prompt_tokens", "input_tokens", "input"),
        "output_tokens": integer("completion_tokens", "output_tokens", "output"),
        "duration_ms": getattr(result, "duration_ms", None),
        "usage_available": bool(usage),
        **{key: value for key, value in usage.items() if key not in {
            "prompt_tokens", "input_tokens", "input", "completion_tokens", "output_tokens", "output",
        }},
    }


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _wait_for_planner_resume(pause_event: Any, cancel_event: Any) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError
    if pause_event is None or pause_event.is_set():
        return
    pause_waiter = asyncio.create_task(pause_event.wait())
    waiters = {pause_waiter}
    if cancel_event is not None:
        waiters.add(asyncio.create_task(cancel_event.wait()))
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError


def _model_tool_schema(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": str(spec["name"]),
            "description": str(spec["description"]),
            "parameters": copy.deepcopy(spec["parameters"]),
        },
    }


def workflow_alias_tool_schemas() -> list[dict[str, Any]]:
    """Return model-facing schemas for the ZCode-compatible workflow tools.

    Wiring is one line in ``kernel_tool_schemas`` (engine/kernel/tools.py) plus a
    dispatch branch in ``AtlasKernel`` (engine/kernel/loop.py). Aliases must also
    respect the read-only filter, exactly like the existing ``workflow`` tool.
    """
    return [
        _model_tool_schema(CREATE_WORKFLOW_TOOL_SPEC),
        _model_tool_schema(AMEND_WORKFLOW_TOOL_SPEC),
        _model_tool_schema(SAVE_WORKFLOW_TOOL_SPEC),
        _model_tool_schema(LIST_SAVED_WORKFLOWS_TOOL_SPEC),
        _model_tool_schema(EVAL_WORKFLOW_SNIPPET_TOOL_SPEC),
    ]


#: Name -> executor, for a registry/dispatch table that wants the aliases.
WORKFLOW_TOOL_EXECUTORS: dict[str, Callable[..., Any]] = {
    "workflow": execute_workflow_tool,
    "CreateWorkflow": execute_create_workflow_tool,
    "AmendWorkflow": execute_amend_workflow_tool,
    "SaveWorkflow": execute_save_workflow_tool,
    "ListSavedWorkflows": execute_list_saved_workflows_tool,
    "EvalWorkflowSnippet": execute_eval_workflow_snippet_tool,
}


__all__ = [
    "WORKFLOW_TOOL_SPEC",
    "CREATE_WORKFLOW_TOOL_SPEC",
    "AMEND_WORKFLOW_TOOL_SPEC",
    "SAVE_WORKFLOW_TOOL_SPEC",
    "LIST_SAVED_WORKFLOWS_TOOL_SPEC",
    "EVAL_WORKFLOW_SNIPPET_TOOL_SPEC",
    "EVAL_WORKFLOW_SNIPPET_MAX_BYTES",
    "EVAL_WORKFLOW_SNIPPET_MIN_TIMEOUT_MS",
    "EVAL_WORKFLOW_SNIPPET_DEFAULT_TIMEOUT_MS",
    "EVAL_WORKFLOW_SNIPPET_MAX_TIMEOUT_MS",
    "WORKFLOW_TOOL_EXECUTORS",
    "workflow_alias_tool_schemas",
    "normalize_create_workflow_arguments",
    "execute_workflow_tool",
    "execute_create_workflow_tool",
    "execute_amend_workflow_tool",
    "execute_save_workflow_tool",
    "execute_list_saved_workflows_tool",
    "execute_eval_workflow_snippet_tool",
]
