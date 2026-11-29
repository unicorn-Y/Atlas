"""Restricted option-map DSL for provider request shaping (SUP-H01).

ZCode's model-option-map package compiles a restricted CEL expression into a
JSON object that is merged into the provider request body (``reasoningLevel``
and ``maxOutputTokens`` are the two standard variables). Atlas historically
hard-coded this mapping per provider family in
:mod:`atlas.models.providers.profile`; this module adds the data-driven path
for models/routes the built-in families do not cover.

The DSL is deliberately small and safe:

* literals: strings, numbers, booleans, null, lists and objects;
* variables: any name supplied in ``variables`` (``reasoningLevel`` and
  ``maxOutputTokens`` are the conventional ones);
* operators: ``+ - * / %``, comparisons, ``and/or/not`` (``&&/||/!`` are
  translated), ``in``, indexing and inline ``cond ? a : b`` ternaries;
* functions: ``default(value, fallback)``, ``str``, ``int``, ``lower``,
  ``upper``, ``len``.

Nothing is evaluated with :func:`eval`; only an allow-listed AST is walked.
A string value is treated as an expression only when it is prefixed with
``=`` or wrapped in ``${...}``. Everything else stays a literal, so normal
JSON option maps keep working unchanged.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any, Mapping


class OptionMapError(ValueError):
    """A malformed or unsafe option-map expression."""


_ALLOWED_FUNCTIONS = {
    "default": lambda value, fallback: fallback if value is None or value == "" else value,
    "str": str,
    "int": int,
    "lower": lambda value: str(value).lower(),
    "upper": lambda value: str(value).upper(),
    "len": len,
}

_ALLOWED_NODES = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Dict,
    ast.List,
    ast.Tuple,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Call,
    ast.Subscript,
    ast.Slice,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.USub,
    ast.UAdd,
    ast.Not,
    ast.And,
    ast.Or,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
)

_EXPR_PREFIX = "="
_TEMPLATE_RE = re.compile(r"^\$\{\s*(.*?)\s*\}$", re.DOTALL)


def _translate_cel(expression: str) -> str:
    """Translate the small CEL surface (&&, ||, !, true/false/null, ?:) to Python."""
    text = str(expression)
    text = text.replace("&&", " and ").replace("||", " or ")
    text = re.sub(r"(?<![=!<>])!(?!=)", " not ", text)
    text = re.sub(r"\btrue\b", "True", text)
    text = re.sub(r"\bfalse\b", "False", text)
    text = re.sub(r"\bnull\b", "None", text)
    return _translate_ternary(text)


def _find_top_level(text: str, needle: str, start: int = 0) -> int:
    """Index of *needle* outside quotes and brackets, or -1."""
    depth = 0
    quote: str | None = None
    escaped = False
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(needle, index):
            return index
        index += 1
    return -1


def _translate_ternary(text: str) -> str:
    """Convert the outermost CEL ternary to a Python conditional expression."""
    question = _find_top_level(text, "?")
    if question < 0:
        return text
    colon = _find_top_level(text, ":", question + 1)
    if colon < 0:
        raise OptionMapError(f"ternary expression is missing ':': {text!r}")
    condition = text[:question].strip()
    when_true = text[question + 1:colon].strip()
    when_false = text[colon + 1:].strip()
    if not condition or not when_true or not when_false:
        raise OptionMapError(f"incomplete ternary expression: {text!r}")
    return f"({_translate_ternary(when_true)} if {condition} else {_translate_ternary(when_false)})"


class _Evaluator(ast.NodeVisitor):
    def __init__(self, variables: Mapping[str, Any]) -> None:
        self._variables = dict(variables)

    def evaluate(self, expression: str) -> Any:
        try:
            tree = ast.parse(_translate_cel(expression), mode="eval")
        except SyntaxError as exc:
            raise OptionMapError(f"invalid option-map expression: {expression!r}") from exc
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED_NODES):
                raise OptionMapError(
                    f"unsupported option-map expression element: {type(node).__name__}"
                )
        return self.visit(tree.body)

    # -- nodes -----------------------------------------------------------
    def visit_Constant(self, node: ast.Constant) -> Any:
        if isinstance(node.value, (str, int, float, bool)) or node.value is None:
            return node.value
        raise OptionMapError(f"unsupported literal: {node.value!r}")

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id in self._variables:
            return self._variables[node.id]
        if node.id in {"True", "False", "None"}:
            return {"True": True, "False": False, "None": None}[node.id]
        raise OptionMapError(f"unknown option-map variable: {node.id}")

    def visit_Dict(self, node: ast.Dict) -> dict:
        result: dict[str, Any] = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                raise OptionMapError("dict unpacking is not supported in option maps")
            key_value = self.visit(key)
            if not isinstance(key_value, str):
                raise OptionMapError("option-map object keys must be strings")
            result[key_value] = self.visit(value)
        return result

    def visit_List(self, node: ast.List) -> list:
        return [self.visit(item) for item in node.elts]

    def visit_Tuple(self, node: ast.Tuple) -> list:
        return [self.visit(item) for item in node.elts]

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self.visit(node.left)
        right = self.visit(node.right)
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Mod):
                return left % right
        except TypeError as exc:
            raise OptionMapError(f"invalid operands for {type(node.op).__name__}") from exc
        raise OptionMapError(f"unsupported operator: {type(node.op).__name__}")

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        value = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub):
            return -value
        if isinstance(node.op, ast.UAdd):
            return +value
        raise OptionMapError(f"unsupported unary operator: {type(node.op).__name__}")

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:
        values = [self.visit(value) for value in node.values]
        if isinstance(node.op, ast.And):
            result: Any = True
            for value in values:
                result = value
                if not value:
                    return result
            return result
        result = False
        for value in values:
            result = value
            if value:
                return result
        return result

    def visit_Compare(self, node: ast.Compare) -> bool:
        left = self.visit(node.left)
        for operator, comparator in zip(node.ops, node.comparators):
            right = self.visit(comparator)
            if isinstance(operator, ast.Eq):
                ok = left == right
            elif isinstance(operator, ast.NotEq):
                ok = left != right
            elif isinstance(operator, ast.Lt):
                ok = left < right
            elif isinstance(operator, ast.LtE):
                ok = left <= right
            elif isinstance(operator, ast.Gt):
                ok = left > right
            elif isinstance(operator, ast.GtE):
                ok = left >= right
            elif isinstance(operator, ast.In):
                ok = left in right
            elif isinstance(operator, ast.NotIn):
                ok = left not in right
            else:
                raise OptionMapError(f"unsupported comparison: {type(operator).__name__}")
            if not ok:
                return False
            left = right
        return True

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        return self.visit(node.body) if self.visit(node.test) else self.visit(node.orelse)

    def visit_Call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCTIONS:
            name = node.func.id if isinstance(node.func, ast.Name) else type(node.func).__name__
            raise OptionMapError(f"unsupported option-map function: {name}")
        if node.keywords:
            raise OptionMapError("keyword arguments are not supported in option maps")
        args = [self.visit(argument) for argument in node.args]
        try:
            return _ALLOWED_FUNCTIONS[node.func.id](*args)
        except TypeError as exc:
            raise OptionMapError(f"invalid arguments for {node.func.id}()") from exc

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        value = self.visit(node.value)
        key = self.visit(node.slice)
        try:
            return value[key]
        except (KeyError, IndexError, TypeError) as exc:
            raise OptionMapError(f"invalid option-map index: {key!r}") from exc

    def visit_Slice(self, node: ast.Slice) -> slice:
        lower = self.visit(node.lower) if node.lower is not None else None
        upper = self.visit(node.upper) if node.upper is not None else None
        step = self.visit(node.step) if node.step is not None else None
        return slice(lower, upper, step)

    def generic_visit(self, node: ast.AST) -> Any:
        raise OptionMapError(f"unsupported option-map expression element: {type(node).__name__}")


def _is_expression_string(value: str) -> bool:
    return value.startswith(_EXPR_PREFIX) or bool(_TEMPLATE_RE.match(value))


def _expression_source(value: str) -> str:
    template = _TEMPLATE_RE.match(value)
    if template:
        return template.group(1)
    return value[len(_EXPR_PREFIX):].strip()


def evaluate_expression(expression: str, variables: Mapping[str, Any]) -> Any:
    """Evaluate one restricted expression against *variables*."""
    return _Evaluator(variables).evaluate(expression)


def _validate_expression_syntax(expression: str) -> None:
    """Parse and allow-list-check an expression without evaluating variable names."""
    try:
        tree = ast.parse(_translate_cel(expression), mode="eval")
    except SyntaxError as exc:
        raise OptionMapError(f"invalid option-map expression: {expression!r}") from exc
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise OptionMapError(
                f"unsupported option-map expression element: {type(node).__name__}"
            )


def _compile_value(value: Any) -> Any:
    if isinstance(value, dict):
        if len(value) == 1 and ("expr" in value or "expression" in value):
            expression = value.get("expr", value.get("expression"))
            if not isinstance(expression, str) or not expression.strip():
                raise OptionMapError("option-map expression must be a non-empty string")
            _validate_expression_syntax(expression)
            return _CompiledExpression(expression)
        return {str(key): _compile_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_compile_value(item) for item in value]
    if isinstance(value, str) and _is_expression_string(value):
        expression = _expression_source(value)
        _validate_expression_syntax(expression)
        return _CompiledExpression(expression)
    return value


@dataclass(frozen=True)
class _CompiledExpression:
    source: str

    def evaluate(self, variables: Mapping[str, Any]) -> Any:
        return evaluate_expression(self.source, variables)


@dataclass(frozen=True)
class CompiledOptionMap:
    """A validated option map that can be applied to a request body."""

    source: Any
    compiled: Any

    def apply(self, variables: Mapping[str, Any]) -> dict[str, Any]:
        value = _evaluate_compiled(self.compiled, variables)
        if not isinstance(value, dict):
            raise OptionMapError("the top-level option map must evaluate to an object")
        return value


def _evaluate_compiled(compiled: Any, variables: Mapping[str, Any]) -> Any:
    if isinstance(compiled, _CompiledExpression):
        return compiled.evaluate(variables)
    if isinstance(compiled, dict):
        return {key: _evaluate_compiled(value, variables) for key, value in compiled.items()}
    if isinstance(compiled, list):
        return [_evaluate_compiled(value, variables) for value in compiled]
    return compiled


def compile_option_map(specification: Any) -> CompiledOptionMap:
    """Compile a JSON-shaped option map, raising :class:`OptionMapError` on bad input."""
    if not isinstance(specification, dict):
        raise OptionMapError("an option map must be a JSON object")
    compiled = _compile_value(specification)
    return CompiledOptionMap(source=specification, compiled=compiled)


def apply_option_map(specification: Any, variables: Mapping[str, Any]) -> dict[str, Any]:
    """Compile and apply *specification* against *variables*."""
    return compile_option_map(specification).apply(variables)


def apply_patch(target: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge *patch* into a copy of *target*; a ``None`` value deletes the key."""
    result = _deep_copy_dict(target)
    _apply_patch_in_place(result, patch)
    return result


def _deep_copy_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, Mapping):
            copied[key] = _deep_copy_dict(item)
        elif isinstance(item, list):
            copied[key] = [
                _deep_copy_dict(element) if isinstance(element, Mapping) else element
                for element in item
            ]
        else:
            copied[key] = item
    return copied


def _apply_patch_in_place(target: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
            continue
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _apply_patch_in_place(target[key], value)
            continue
        target[key] = _deep_copy_dict(value) if isinstance(value, Mapping) else value


@dataclass
class OptionMapConflict:
    """Two option maps writing the same or a parent/child request-body path."""

    path: str
    other_path: str
    first_map: str
    second_map: str

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.path,
            "other_path": self.other_path,
            "first_map": self.first_map,
            "second_map": self.second_map,
        }


def _leaf_paths(value: Any, prefix: str = "") -> list[str]:
    if isinstance(value, Mapping) and value:
        paths: list[str] = []
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            paths.extend(_leaf_paths(item, child))
        return paths
    return [prefix]


def _paths_conflict(left: str, right: str) -> bool:
    return left == right or left.startswith(right + ".") or right.startswith(left + ".")


@dataclass
class MergedOptionMaps:
    body: dict[str, Any] = field(default_factory=dict)
    conflicts: list[OptionMapConflict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.conflicts

    def to_dict(self) -> dict[str, Any]:
        return {"body": self.body, "conflicts": [item.to_dict() for item in self.conflicts]}


def merge_option_maps(
    option_maps: list[tuple[str, Mapping[str, Any]]],
    *,
    base: Mapping[str, Any] | None = None,
    strict: bool = False,
) -> MergedOptionMaps:
    """Apply ordered ``(name, patch)`` option maps and report path conflicts.

    Later maps win when they collide with an earlier one. ``strict=True`` raises
    :class:`OptionMapError` on the first conflict instead of reporting it.
    """
    merged = MergedOptionMaps(body=_deep_copy_dict(base or {}))
    seen: list[tuple[str, str]] = []
    for name, patch in option_maps:
        if not isinstance(patch, Mapping):
            raise OptionMapError(f"option map {name!r} must produce an object")
        for path in _leaf_paths(patch):
            for other_path, other_name in seen:
                if _paths_conflict(path, other_path):
                    conflict = OptionMapConflict(
                        path=path, other_path=other_path,
                        first_map=other_name, second_map=name,
                    )
                    if strict:
                        raise OptionMapError(
                            f"option map path conflict: {name}.{path} conflicts with "
                            f"{other_name}.{other_path}"
                        )
                    merged.conflicts.append(conflict)
        merged.body = apply_patch(merged.body, patch)
        seen.extend((path, name) for path in _leaf_paths(patch))
    return merged


__all__ = [
    "CompiledOptionMap",
    "MergedOptionMaps",
    "OptionMapConflict",
    "OptionMapError",
    "apply_option_map",
    "apply_patch",
    "compile_option_map",
    "evaluate_expression",
    "merge_option_maps",
]
