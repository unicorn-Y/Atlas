"""Turn a model-authored orchestration script into a workflow graph.

The `workflow` tool could only accept a goal and let the planner invent a DAG, so
a model had no way to express control flow the planner does not produce. DSH's
script workflow lets the model write `agent(...)`, `parallel([...])` and
`pipeline(...)` and runs exactly that.

This module is the translation layer: a small, explicitly-restricted script
vocabulary is parsed into the same `WorkflowGraph` the planner produces, so the
existing journal, scheduler and node runner execute it unchanged. It also
carries the PTC progress vocabulary (`phase(title)` / `log(message)`) and
literal `args["key"]` parametrization, matching DSH's workflow-ptc meta/phases
contract without evaluating code.

Safety: this is **not** `eval`. The script is parsed as a restricted expression
tree; only a handful of call forms exist, only literals, `args[...]` lookups and
previously-bound names may appear as arguments, and the node count is bounded. A
model that writes anything outside the vocabulary gets a named error, not a
Python traceback.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "ScriptError",
    "ScriptPlan",
    "MAX_STEPS",
    "MAX_ITEMS_PER_CALL",
    "parse_script",
]

#: Upper bound on produced steps. DSH's own limit is far higher; this exists so a
#: runaway script cannot ask Atlas to spawn thousands of subagents.
MAX_STEPS = 256

#: Default upper bound on one ``parallel()`` / ``pipeline()`` call. A PTC caller
#: may lower it, never raise it above :data:`MAX_STEPS`.
MAX_ITEMS_PER_CALL = MAX_STEPS


class ScriptError(ValueError):
    """The script is outside the vocabulary, or asks for something impossible."""


@dataclass
class ScriptPlan:
    """The flat node list a script compiles to."""

    nodes: list[dict[str, Any]] = field(default_factory=list)
    #: Human-readable trace of what the script asked for, useful in the result.
    trace: list[str] = field(default_factory=list)
    #: PTC progress phases in script order (``phase("...")`` calls).
    phases: list[str] = field(default_factory=list)
    #: Narration lines (``log("...")`` calls) in script order.
    logs: list[str] = field(default_factory=list)

    def add(self, node_id: str, goal: str, depends_on: list[str],
            group: str | None = None, phase: str | None = None) -> str:
        if len(self.nodes) >= MAX_STEPS:
            raise ScriptError(f"script exceeds the {MAX_STEPS}-step limit")
        self.nodes.append({
            "id": node_id, "goal": goal,
            "depends_on": list(dict.fromkeys(depends_on)),
            **({"group": group} if group else {}),
            **({"phase": phase} if phase else {}),
        })
        return node_id


def _literal(node: ast.AST, what: str, args: Mapping[str, Any] | None) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "args"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        if args is None or node.slice.value not in args:
            raise ScriptError(f"{what} references unknown args key {node.slice.value!r}")
        return args[node.slice.value]
    raise ScriptError(f"{what} must be a literal string or args[\"key\"], got {type(node).__name__}")


def _string(node: ast.AST, what: str, args: Mapping[str, Any] | None = None) -> str:
    value = _literal(node, what, args)
    if not isinstance(value, str) or not value.strip():
        raise ScriptError(f"{what} must be a non-empty string")
    return value.strip()


def _name_list(node: ast.AST, bound: dict[str, list[str]], what: str) -> list[str]:
    """Resolve a node reference: a bound variable or a literal id."""
    if isinstance(node, ast.Name):
        if node.id not in bound:
            raise ScriptError(f"{what} references unknown name {node.id!r}")
        return bound[node.id]
    if isinstance(node, ast.Constant):
        value = node.value
        if not isinstance(value, str) or not value.strip():
            raise ScriptError(f"{what} must name a step")
        return [value.strip()]
    if isinstance(node, ast.List):
        out: list[str] = []
        for item in node.elts:
            out.extend(_name_list(item, bound, what))
        return out
    raise ScriptError(f"{what} must be a name, a string or a list of them")


def parse_script(
    source: str,
    *,
    args: Mapping[str, Any] | None = None,
    max_items: int | None = None,
) -> ScriptPlan:
    """Compile the restricted script vocabulary into a flat node list.

    Supported forms (one per statement)::

        phase("Analysis")                    # PTC progress group for later steps
        log("starting")                     # narration for observers
        a = agent("goal")                     # one step
        b = parallel([agent("x"), agent("y")])# independent steps in one group
        c = pipeline([agent("x"), agent("y")])# serial chain
        after(a, agent("z"))                  # depends on the named steps

    Arguments may be string literals or ``args["key"]`` lookups; anything else
    is refused by name. ``max_items`` bounds one ``parallel()``/``pipeline()``
    call when the caller (a PTC run) supplies a tighter cap.
    """
    if not isinstance(source, str) or not source.strip():
        raise ScriptError("script is empty")
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise ScriptError(f"script does not parse: {exc.msg} (line {exc.lineno})") from exc
    if max_items is not None and (not isinstance(max_items, int) or max_items < 1):
        raise ScriptError("max_items must be a positive integer")

    plan = ScriptPlan()
    bound: dict[str, list[str]] = {}
    counter = {"n": 0}
    current_phase: dict[str, str | None] = {"title": None}

    def _next_id(prefix: str = "step") -> str:
        counter["n"] += 1
        return f"{prefix}-{counter['n']}"

    def _args() -> Mapping[str, Any] | None:
        return args if isinstance(args, Mapping) else None

    def emit(node: ast.AST, deps: list[str]) -> list[str]:
        """Compile one expression to ids, threading ``deps`` through."""
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "id", None)
            if fn is None:
                raise ScriptError("only bare calls like agent(...) are allowed")
            if fn == "agent":
                if len(node.args) != 1:
                    raise ScriptError("agent() takes exactly one argument")
                goal = _string(node.args[0], "agent() goal", _args())
                return [plan.add(_next_id("agent"), goal, deps, phase=current_phase["title"])]
            if fn == "phase":
                if len(node.args) != 1:
                    raise ScriptError("phase() takes exactly one argument")
                title = _string(node.args[0], "phase() title", _args())
                current_phase["title"] = title
                if title not in plan.phases:
                    plan.phases.append(title)
                plan.trace.append(f"phase({title})")
                return []
            if fn == "log":
                if len(node.args) != 1:
                    raise ScriptError("log() takes exactly one argument")
                message = _string(node.args[0], "log() message", _args())
                plan.logs.append(message)
                plan.trace.append("log()")
                return []
            if fn == "parallel":
                if len(node.args) != 1 or not isinstance(node.args[0], ast.List):
                    raise ScriptError("parallel() takes one list")
                items = node.args[0].elts
                _check_items(items, "parallel()", max_items)
                group = _next_id("group")
                ids: list[str] = []
                for item in items:
                    ids.extend(emit(item, deps))
                for node_id in ids:
                    for entry in plan.nodes:
                        if entry["id"] == node_id:
                            entry["group"] = group
                plan.trace.append(f"parallel({len(ids)} steps)")
                return ids
            if fn == "pipeline":
                if len(node.args) != 1 or not isinstance(node.args[0], ast.List):
                    raise ScriptError("pipeline() takes one list")
                items = node.args[0].elts
                _check_items(items, "pipeline()", max_items)
                current = list(deps)
                ids = []
                for item in items:
                    produced = emit(item, current)
                    ids.extend(produced)
                    current = produced
                plan.trace.append(f"pipeline({len(ids)} steps)")
                return ids
            if fn == "after":
                if len(node.args) != 2:
                    raise ScriptError("after(deps, expr) takes two arguments")
                extra = _name_list(node.args[0], bound, "after()")
                return emit(node.args[1], list(dict.fromkeys([*deps, *extra])))
            raise ScriptError(
                f"unknown call {fn!r}; allowed: agent, parallel, pipeline, after, phase, log"
            )
        raise ScriptError(f"unsupported statement: {type(node).__name__}")

    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                raise ScriptError("assignment must bind a single name")
            ids = emit(statement.value, [])
            bound[statement.targets[0].id] = ids
        elif isinstance(statement, ast.Expr):
            emit(statement.value, [])
        else:
            raise ScriptError(
                f"unsupported statement {type(statement).__name__}; "
                "use assignments or bare calls only"
            )

    if not plan.nodes:
        raise ScriptError("script produced no steps")
    return plan


def _check_items(items: list[ast.AST], call: str, max_items: int | None) -> None:
    if max_items is not None and len(items) > max_items:
        raise ScriptError(
            f"{call} received {len(items)} items — over the {max_items}-item cap"
        )
