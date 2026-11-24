"""PTC (programmatic orchestration) workflow support.

DSH's ``workflow-ptc`` package executes a model-written script inside a confined
process: the script declares a meta block, phases, and ``agent()`` /
``parallel()`` / ``pipeline()`` calls, and the host journals progress in order.
Atlas runs Python, not JavaScript, so this module adapts the same contract to
the restricted script vocabulary in :mod:`atlas.workflow.script`:

* meta validation is a named, machine-routable failure (``PTC_META_INVALID``);
* phases become durable ``workflow_phase`` observation events, emitted in
  script order before the first node of each phase starts;
* ``args["key"]`` values are passed through verbatim as plain data;
* agent/item caps are enforced before any subagent is started;
* the compiled graph carries durable node idempotency keys, so the scheduler
  resumes it without re-running committed nodes.

No script text is evaluated by Python: the compiler only understands the
restricted AST forms ``script.parse_script`` accepts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping
from uuid import uuid4

from .graph import ensure_idempotency_keys, validate_graph
from .script import MAX_STEPS, ScriptError, parse_script
from .types import WorkflowGraph, WorkflowNode, WorkflowPhase, WorkflowResult

__all__ = [
    "PTC_ERROR_CODES",
    "PtcError",
    "WorkflowMeta",
    "compile_ptc_workflow",
    "default_ptc_limits",
    "run_ptc_workflow",
    "validate_meta",
]

PTC_ERROR_CODES = (
    "PTC_META_INVALID",
    "PTC_SCRIPT_PARSE",
    "PTC_INVALID_ARGUMENT",
    "PTC_AGENT_CAP",
    "PTC_ITEM_CAP",
)


class PtcError(ValueError):
    """A PTC request failed with a stable, machine-routable code."""

    def __init__(self, message: str, code: str = "PTC_INVALID_ARGUMENT") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class WorkflowMeta:
    """The validated identity block of a PTC workflow."""

    name: str
    description: str
    when_to_use: str | None = None
    phases: list[WorkflowPhase] = field(default_factory=list)


def _meta_error(message: str) -> PtcError:
    return PtcError(f"invalid workflow meta: {message}", "PTC_META_INVALID")


def validate_meta(value: Any) -> WorkflowMeta:
    """Validate a caller-provided meta mapping and return a normalized copy.

    Unknown fields are rejected by name, exactly as DSH's ``workflow-ptc`` meta
    validator does, so a typo cannot silently disable a phase or provider hint.
    """
    if isinstance(value, WorkflowMeta):
        value = {
            "name": value.name,
            "description": value.description,
            **({"whenToUse": value.when_to_use} if value.when_to_use is not None else {}),
            "phases": [
                {
                    "title": phase.title,
                    **({"detail": phase.detail} if phase.detail is not None else {}),
                    **({"provider": phase.provider} if phase.provider is not None else {}),
                    **({"model": phase.model} if phase.model is not None else {}),
                }
                for phase in value.phases
            ],
        }
    if not isinstance(value, Mapping):
        raise _meta_error("meta must be an object")
    known = {"name", "description", "whenToUse", "phases"}
    violations: list[str] = []
    for key in value:
        if key not in known:
            violations.append(f"meta.{key} is not a recognized field (name/description/whenToUse/phases)")
    name = value.get("name")
    if not isinstance(name, str) or not name.strip():
        violations.append("meta.name must be a non-empty string")
    description = value.get("description")
    if not isinstance(description, str) or not description.strip():
        violations.append("meta.description must be a non-empty string")
    when_to_use = value.get("whenToUse")
    if when_to_use is not None and not isinstance(when_to_use, str):
        violations.append("meta.whenToUse must be a string")
    phases: list[WorkflowPhase] = []
    raw_phases = value.get("phases")
    if raw_phases is not None:
        if not isinstance(raw_phases, list):
            violations.append("meta.phases must be an array")
        else:
            for index, raw in enumerate(raw_phases):
                if not isinstance(raw, Mapping):
                    violations.append(f"meta.phases[{index}] must be an object")
                    continue
                for key in raw:
                    if key not in {"title", "detail", "provider", "model"}:
                        violations.append(f"meta.phases[{index}].{key} is not a recognized field")
                title = raw.get("title")
                if not isinstance(title, str) or not title.strip():
                    violations.append(f"meta.phases[{index}].title must be a non-empty string")
                optional: dict[str, str] = {}
                for key in ("detail", "provider", "model"):
                    candidate = raw.get(key)
                    if candidate is None:
                        continue
                    if not isinstance(candidate, str):
                        violations.append(f"meta.phases[{index}].{key} must be a string")
                    else:
                        optional[key] = candidate
                if isinstance(title, str) and title.strip() and not violations:
                    phases.append(WorkflowPhase(title=title.strip(), **optional))
    if violations:
        raise _meta_error("; ".join(violations))
    return WorkflowMeta(
        name=str(name).strip(),
        description=str(description).strip(),
        when_to_use=when_to_use,
        phases=phases,
    )


def default_ptc_limits() -> dict[str, int]:
    """Default caps for a PTC run; callers may lower them, never exceed MAX_STEPS."""
    return {
        "max_agents": 64,
        "max_items_per_call": 64,
        "max_concurrent_agents": 4,
    }


def compile_ptc_workflow(
    meta: Any,
    script: str,
    *,
    workspace: str,
    args: Mapping[str, Any] | None = None,
    model: str | None = None,
    workflow_id: str | None = None,
    max_agents: int = 64,
    max_items_per_call: int = 64,
    max_attempts: int = 3,
    failure_threshold: int = 3,
    goal: str | None = None,
) -> WorkflowGraph:
    """Compile a PTC script and meta block into a durable, validated DAG.

    Raises :class:`PtcError` with ``PTC_META_INVALID`` / ``PTC_SCRIPT_PARSE`` /
    ``PTC_AGENT_CAP`` / ``PTC_ITEM_CAP``; never leaves a partially compiled run.
    """
    if not isinstance(workspace, str) or not workspace.strip():
        raise PtcError("PTC workflow requires a workspace", "PTC_INVALID_ARGUMENT")
    if not isinstance(max_agents, int) or isinstance(max_agents, bool) or not 1 <= max_agents <= MAX_STEPS:
        raise PtcError(f"PTC max_agents must be between 1 and {MAX_STEPS}", "PTC_INVALID_ARGUMENT")
    if not isinstance(max_items_per_call, int) or isinstance(max_items_per_call, bool) or not 1 <= max_items_per_call <= MAX_STEPS:
        raise PtcError(f"PTC max_items_per_call must be between 1 and {MAX_STEPS}", "PTC_INVALID_ARGUMENT")
    if not isinstance(max_attempts, int) or max_attempts < 1 or failure_threshold < 1:
        raise PtcError("PTC retry thresholds must be positive", "PTC_INVALID_ARGUMENT")

    normalized_meta = validate_meta(meta)
    if args is not None and not isinstance(args, Mapping):
        raise PtcError("PTC args must be a mapping of plain data", "PTC_INVALID_ARGUMENT")
    # Only string values are addressable by the restricted script vocabulary.
    script_args = {
        str(key): value for key, value in (args or {}).items()
    }
    try:
        plan = parse_script(script, args=script_args, max_items=max_items_per_call)
    except ScriptError as exc:
        message = str(exc)
        code = "PTC_ITEM_CAP" if "item cap" in message else "PTC_SCRIPT_PARSE"
        raise PtcError(f"PTC script rejected: {message}", code) from exc
    if len(plan.nodes) > max_agents:
        raise PtcError(
            f"PTC script started {len(plan.nodes)} agents — over the total cap ({max_agents})",
            "PTC_AGENT_CAP",
        )

    nodes: list[WorkflowNode] = []
    for index, item in enumerate(plan.nodes, start=1):
        task_goal = str(item["goal"])
        nodes.append(
            WorkflowNode(
                id=str(item["id"]),
                goal=task_goal,
                title=_snippet(task_goal),
                label=f"{normalized_meta.name} #{index}",
                depends_on=list(item.get("depends_on") or []),
                phase=item.get("phase"),
                metadata={"ptc": True, **({"group": item["group"]} if item.get("group") else {})},
            )
        )
    graph = WorkflowGraph(
        goal=goal or normalized_meta.description,
        nodes=nodes,
        workspace=workspace,
        workflow_id=workflow_id or str(uuid4()),
        model=model,
        max_attempts=max_attempts,
        failure_threshold=failure_threshold,
        kind="ptc",
        phases=list(normalized_meta.phases),
        args=dict(args or {}),
    )
    try:
        validate_graph(graph)
    except ValueError as exc:
        raise PtcError(f"PTC graph is invalid: {exc}", "PTC_INVALID_ARGUMENT") from exc
    return ensure_idempotency_keys(graph)


async def run_ptc_workflow(
    meta: Any,
    script: str,
    runner: Any,
    *,
    workspace: str,
    args: Mapping[str, Any] | None = None,
    max_parallel: int = 4,
    on_event: Any = None,
    journal: Any = None,
    model: str | None = None,
    workflow_id: str | None = None,
    max_agents: int = 64,
    max_items_per_call: int = 64,
) -> WorkflowResult:
    """Compile and execute a PTC workflow through the single scheduler entry point."""
    from .scheduler import run_workflow

    graph = compile_ptc_workflow(
        meta,
        script,
        workspace=workspace,
        args=args,
        model=model,
        workflow_id=workflow_id,
        max_agents=max_agents,
        max_items_per_call=max_items_per_call,
    )
    return await run_workflow(
        graph,
        runner,
        max_parallel=max_parallel,
        on_event=on_event if on_event is not None else (lambda _event: None),
        journal=journal,
    )


def _snippet(text: str, limit: int = 60) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else f"{line[: limit - 1]}…"
